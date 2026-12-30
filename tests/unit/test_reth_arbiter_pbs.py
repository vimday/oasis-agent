"""Unit and offline local Osaka Anvil E2E tests for dynamic arbiter -> PBS shadow router."""

import copy
import json
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from eth_account import Account
from eth_hash.auto import keccak
from web3 import Web3
from web3.types import RPCEndpoint

from oasis_agent import commands
from oasis_agent.fastpath import reth_arbiter_pbs
from oasis_agent.fastpath import reth_wsteth_quoter as q2
from oasis_agent.fastpath.bridge import FastpathBridge, FastpathUnavailableError
from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import (
    DEFAULT_VENUE_TICK_SPACINGS,
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_tick_probe import (
    UNIV4_C1ACF514_POOL_ID,
    UNIV4_E8CD99D0_POOL_ID,
    UNIV4_STATE_VIEW,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    ekubo_to_fixed_x128,
)
from oasis_agent.fastpath.opportunity_lifecycle import (
    DEFAULT_REVERT_SHARE_OF_MISS_BPS,
    LIFECYCLE_MODEL_SCHEMA,
    OpportunityLifecycleModel,
    PoolBlockObservation,
    apply_lifecycle_to_candidate,
    calibrate_pool_lifecycle,
    verify_lifecycle_model_seal,
)
from oasis_agent.fastpath.pbs_bundle import (
    ATOMIC_EKUBO_BURN_PACKED1_CALLDATA_BYTES,
    ATOMIC_EKUBO_BURN_PACKED1_SELECTOR,
    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
    ATOMIC_EKUBO_PACKED_SELECTOR,
    ATOMIC_WSTETH_TWO_HOP_PACKED1_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR,
    ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR,
    ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MIN_SQRT_PRICE_X96,
    DEFAULT_PBS_BUILDER_CATALOG,
    DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
    DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
    DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
    FORBIDDEN_SUBMISSION_METHODS,
    INVENTORY_BURN_PACKED2_CALLDATA_BYTES,
    INVENTORY_BURN_PACKED2_SELECTOR,
    INVENTORY_PACKED_0D_CALLDATA_BYTES,
    INVENTORY_PACKED_0D_SELECTOR,
    INVENTORY_PACKED_1D_CALLDATA_BYTES,
    INVENTORY_PACKED_1D_SELECTOR,
    AtomicEkuboBurnPackedIntent,
    AtomicWstethTwoHopBurnPackedIntent,
    InventoryBurnPackedIntent,
    PbsBundleEnvelope,
    PbsBundlePolicy,
    PbsExecutorMode,
    build_inventory_packed_bundle_envelope,
    encode_atomic_ekubo_burn_packed_calldata,
    encode_atomic_wsteth_two_hop_packed_calldata,
    encode_inventory_burn_packed_calldata,
)
from oasis_agent.fastpath.reth_arbiter_pbs import (
    CANONICAL_ROCKET_DISTRIBUTE_NOARG_CODEHASHES,
    CANONICAL_ROCKET_INFLOW_CODEHASHES,
    CANONICAL_ROCKET_MINIPOOL_CODEHASHES,
    COMPETING_BLOCK_SCHEMA,
    DEFAULT_FAST_INCLUSION_LAG_BLOCKS,
    DEFAULT_SLOW_INCLUSION_LAG_BLOCKS,
    INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES,
    INVENTORY_RAW_FALLBACK_1D_CALLDATA_BYTES,
    INVENTORY_RAW_FALLBACK_2D_CALLDATA_BYTES,
    INVENTORY_RAW_FALLBACK_MAX_UINT32,
    INVENTORY_RAW_FALLBACK_MAX_UINT64,
    INVENTORY_RAW_FALLBACK_MAX_UINT80,
    LIFECYCLE_REPORT_SCHEMA,
    PACKED_SUPPORTED_EXECUTOR_MODES,
    ROCKET_MEGAPOOL_CODEHASH,
    ROCKET_MINIPOOL_LEGACY_CODEHASH,
    ROCKET_MINIPOOL_V3_CODEHASH,
    ROCKET_NODE_DISTRIBUTOR_CODEHASH,
    RUST_ARBITER_ENGINE_SCHEMA,
    RUST_JOINT_VERDICT_ENGINE_SCHEMA,
    SELECTION_SCHEMA,
    SUBMISSION_LOCKED_REASON,
    SUPPORTED_INVENTORY_CALL_STYLES,
    DualEngineArbitrationMismatchError,
    InsufficientBurnCollateralError,
    PackedBurnIntent,
    RustJointVerdictBridge,
    apply_lifecycle_model_to_candidates,
    build_packed_bundle_envelope_for_decision,
    decode_inventory_burn_raw_fallback_calldata,
    encode_inventory_burn_raw_fallback_calldata,
    load_and_verify_lifecycle_model_json,
    map_route_to_pbs_executor_mode,
    select_and_lock_packed_pbs_route,
    select_and_lock_pbs_route,
    verify_competing_route_blocked,
    verify_decision_with_rust_arbiter,
    verify_decision_with_rust_joint_verdict,
    verify_selection_seal,
)
from oasis_agent.fastpath.reth_burn_arbiter import (
    DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
    DEFAULT_DIRECT_EKUBO_GAS,
    DEFAULT_LIGHT_INVENTORY_GAS,
    DEFAULT_MAX_BRIBE_SHARE_BPS,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_WSTETH_TWO_HOP_GAS,
    AntiSelfBidLedger,
    RethBurnArbitrationDecision,
    RethBurnRouteCandidate,
    arbitrate_reth_burn_routes,
    compute_base_fee_crossover_wei,
)
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_POOL_MANAGER,
    UNIV4_WSTETH_RETH_POOL_ID,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import run_reth_joint_arbiter_shadow as joint_shadow
from scripts.run_pbs_bundle_fork_drill import (
    EKUBO_ETH_WSTETH_POOL_ID,
    ROCKET_TOKEN_RETH_ADDRESS,
    WSTETH_ADDRESS,
    load_atomic_executor_artifact,
    load_executor_artifact,
)
from scripts.run_reth_dynamic_pbs_drill import (
    DRILL_SCHEMA,
    build_arg_parser,
    encode_inventory_burn_exact_calldata,
    init_rust_arbiter_bridge,
    resolve_regime_base_fees,
    run_dynamic_pbs_drill_on_w3,
    run_reth_dynamic_pbs_drill,
    validate_dynamic_drill_params,
)

# Deterministic low-entropy synthetic fixtures (zero real keys or real signed transactions).
_SYNTHETIC_BLOCK_HASH = "0x" + ("ab" * 32)
_SYNTHETIC_TX_1 = "0x02f8" + ("11" * 44)
_SYNTHETIC_TX_2 = "0x02f8" + ("22" * 44)
_SYNTHETIC_TX_3 = "0x02f8" + ("33" * 44)

_EXCHANGE_RATE_WAD = 1_178_000_000_000_000_000
_PROBE_SIZE_WEI = 100_000_000_000_000_000  # 0.1 rETH
_BRIBE_WEI = 100_000_000_000_000  # 0.0001 ETH
_BLOCK_NUMBER = 26_715_160
_TIMESTAMP_S = 1_760_000_000


def _assert_no_floats(value: Any, path: str = "$") -> None:
    assert not isinstance(value, float), f"unexpected float at {path}: {value!r}"
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _resolve_artifacts_dir() -> Path:
    env_out = os.environ.get("CONTRACTS_OUT", "").strip()
    if env_out:
        candidate = Path(env_out)
        if candidate.is_dir():
            return candidate
    return Path("contracts/out")


def _has_local_anvil_and_dynamic_artifacts() -> bool:
    if shutil.which("anvil") is None:
        return False
    artifacts_dir = _resolve_artifacts_dir()
    required = (
        artifacts_dir / "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json",
        artifacts_dir / "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
        artifacts_dir / "OasisAtomicRethBurnExecutor.t.sol/MockWstETH.json",
        artifacts_dir / "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
        artifacts_dir / "PoolManager.sol/PoolManager.json",
        artifacts_dir / "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
    )
    if not all(path.is_file() for path in required):
        return False
    try:
        load_atomic_executor_artifact(artifacts_dir, require_wsteth_two_hop=True)
    except FileNotFoundError, ValueError:
        return False
    return True


def _sample_three_candidates() -> tuple[
    RethBurnRouteCandidate,
    RethBurnRouteCandidate,
    RethBurnRouteCandidate,
]:
    # Eth redeemed for 0.1 rETH @ 1.178 = 117_800_000_000_000_000 wei.
    # Direct Ekubo: 116_020_000_000_000_000 (181,900 gas)
    # Two-hop: 116_011_000_000_000_000 (271,555 gas) -> 9e12 cheaper -> crossover ~0.1004 Gwei
    # Light inventory: 116_011_000_000_000_000 + 5 bps (~58.0055e12 extra) (144,500 gas)
    #   -> vs direct: delta_cost = 49.0055e12, delta_gas = 37,400 -> crossover ~1.310 Gwei
    direct = RethBurnRouteCandidate(
        route_id=f"direct_single:{EKUBO_ETH_RETH_VENUE}",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=_PROBE_SIZE_WEI,
        eth_in_wei=116_020_000_000_000_000,
        gas_used=DEFAULT_DIRECT_EKUBO_GAS,
        bribe_wei=_BRIBE_WEI,
    )
    twohop = RethBurnRouteCandidate(
        route_id="wsteth_two_hop:0xf24af07c",
        route_family="wsteth_two_hop",
        path_tier="slow",
        venue="wsteth_two_hop:0xf24af07c",
        pool_ids=(EKUBO_ETH_WSTETH_POOL_ID, UNIV4_WSTETH_RETH_POOL_ID),
        reth_burn_wei=_PROBE_SIZE_WEI,
        eth_in_wei=116_011_000_000_000_000,
        gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
        bribe_wei=_BRIBE_WEI,
    )
    inventory = RethBurnRouteCandidate(
        route_id="light_inventory",
        route_family="light_inventory",
        path_tier="fast",
        venue="light_inventory",
        pool_ids=(),
        reth_burn_wei=_PROBE_SIZE_WEI,
        eth_in_wei=116_011_000_000_000_000,
        gas_used=DEFAULT_LIGHT_INVENTORY_GAS,
        bribe_wei=_BRIBE_WEI,
        extra_cost_wei=58_005_500_000_000,
        requires_inventory_reth_wei=_PROBE_SIZE_WEI,
    )
    return direct, twohop, inventory


def _make_envelope_builder(
    *,
    raw_tx_hex: str,
    next_base_fee_wei: int,
    override_mode: str | None = None,
    fee_multiplier_bps: int = 11_250,
    bribe_override: int | None = None,
    state_block_override: int | None = None,
    target_block_override: int | None = None,
    max_timestamp_override: int | None = None,
    min_timestamp_override: int | None = None,
) -> Any:
    def _builder(decision_dict: dict[str, Any], executor_mode: str) -> PbsBundleEnvelope:
        selected = decision_dict["selected"]
        state_blk = (
            decision_dict["block_number"] if state_block_override is None else state_block_override
        )
        target_blk = state_blk + 1 if target_block_override is None else target_block_override
        mode = executor_mode if override_mode is None else override_mode
        gross_wei = (
            decision_dict["eth_redeemed_wei"]
            if mode == "inventory"
            else selected["gross_spread_wei"]
        )
        max_fee = max(next_base_fee_wei, (next_base_fee_wei * fee_multiplier_bps) // 10_000)
        bribe = _BRIBE_WEI if bribe_override is None else bribe_override
        min_ts = _TIMESTAMP_S if min_timestamp_override is None else min_timestamp_override
        max_ts = (_TIMESTAMP_S + 24) if max_timestamp_override is None else max_timestamp_override
        return PbsBundleEnvelope(
            chain_id=1,
            target_block=target_blk,
            state_block_number=state_blk,
            min_timestamp=min_ts,
            max_timestamp=max_ts,
            raw_txs=(raw_tx_hex,),
            reverting_tx_hashes=(),
            expected_bribe_wei=bribe,
            expected_gross_wei=gross_wei,
            max_fee_per_gas_wei=max_fee,
            max_priority_fee_per_gas_wei=0,
            gas_limit=1_000_000,
            builder_targets=tuple(ep.name for ep in DEFAULT_PBS_BUILDER_CATALOG),
            shadow_only=True,
            execution_eligible=False,
            release_permitted=False,
            executor_mode=mode,  # type: ignore[arg-type]
        )

    return _builder


def test_map_route_to_pbs_executor_mode_all_families_and_fail_closed() -> None:
    assert map_route_to_pbs_executor_mode("direct_single", EKUBO_ETH_RETH_VENUE) == "atomic_ekubo"
    assert (
        map_route_to_pbs_executor_mode("direct_single", "univ4_eth_reth_c1acf514") == "atomic_univ4"
    )
    assert (
        map_route_to_pbs_executor_mode(
            "direct_split",
            "direct_split:ekubo_eth_reth_964a1828+univ4_eth_reth_c1acf514",
        )
        == "atomic_split_ekubo_univ4"
    )
    assert (
        map_route_to_pbs_executor_mode("direct_split", "direct_split:multi_venue")
        == "atomic_split_ekubo_univ4"
    )
    assert (
        map_route_to_pbs_executor_mode("direct_split", "direct_split:tri_venue")
        == "atomic_tri_split"
    )
    assert map_route_to_pbs_executor_mode("direct_split", "ekubo+univ4+univ3") == "atomic_tri_split"
    assert (
        map_route_to_pbs_executor_mode("direct_split", "univ4+univ3") == "atomic_split_univ4_univ3"
    )
    assert (
        map_route_to_pbs_executor_mode("wsteth_two_hop", "wsteth_two_hop:0xf24af07c")
        == "atomic_wsteth_two_hop"
    )
    assert map_route_to_pbs_executor_mode("light_inventory", "light_inventory") == "inventory"

    for bad_family, bad_venue in (
        ("unknown_family", EKUBO_ETH_RETH_VENUE),
        ("direct_single", "univ3_eth_reth_100"),
        ("direct_single", "ekubo_"),
        ("direct_single", "univ4_"),
        ("direct_split", "curve_balancer"),
        ("wsteth_two_hop", "ekubo_direct_only"),
        ("light_inventory", "ekubo_eth_reth_964a1828"),
        ("", "light_inventory"),
        ("light_inventory", " light_inventory"),
        ("light_inventory", "light_inventory\n"),
    ):
        with pytest.raises(ValueError):
            map_route_to_pbs_executor_mode(bad_family, bad_venue)

    with pytest.raises(ValueError):
        map_route_to_pbs_executor_mode(123, "light_inventory")  # type: ignore[arg-type]


def test_dynamic_regime_switching_and_anti_self_bid_blocking() -> None:
    direct, twohop, inventory = _sample_three_candidates()
    candidates = (direct, twohop, inventory)
    policy = PbsBundlePolicy()

    # Exact crossover verification: ~0.1004 Gwei (direct vs twohop), ~1.310 Gwei (direct vs inv).
    dt = compute_base_fee_crossover_wei(direct, twohop)
    di = compute_base_fee_crossover_wei(direct, inventory)
    assert dt["dominance"] == "crossover"
    assert di["dominance"] == "crossover"
    assert 10_000_000 < dt["crossover_base_fee_wei"] < 200_000_000 < di["crossover_base_fee_wei"]

    # Regime 1: low base fee (0.01 Gwei) -> wsteth_two_hop -> atomic_wsteth_two_hop
    low_fee = 10_000_000
    ledger_low = AntiSelfBidLedger()
    dec_low = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:low",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=low_fee,
        candidates=candidates,
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
    )
    sel_low = select_and_lock_pbs_route(
        dec_low,
        ledger_low,
        policy,
        _make_envelope_builder(raw_tx_hex=_SYNTHETIC_TX_1, next_base_fee_wei=low_fee),
        low_fee,
        _TIMESTAMP_S,
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
        executor_wsteth_before_wei=0,
    )
    assert sel_low.admitted is True
    assert sel_low.ledger_locked is True
    assert sel_low.schema == SELECTION_SCHEMA
    assert sel_low.selected_route_family == "wsteth_two_hop"
    assert sel_low.executor_mode == "atomic_wsteth_two_hop"
    assert sel_low.raw_signed_tx_redacted is True
    assert sel_low.shadow_only is True
    assert sel_low.execution_eligible is False
    assert sel_low.release_permitted is False
    assert sel_low.promotion_evaluated is False
    assert sel_low.counts_toward_direct_5bps_gate is False
    assert verify_selection_seal(sel_low.to_dict()) is True
    _assert_no_floats(sel_low.to_dict())

    # Verify raw signed tx hex is strictly redacted across full canonical JSON.
    raw_low_json = canonical_json(sel_low.to_dict()).lower()
    assert _SYNTHETIC_TX_1.lower().encode("ascii") not in raw_low_json
    assert _SYNTHETIC_TX_1[2:].lower().encode("ascii") not in raw_low_json
    assert sel_low.eth_call_bundle is not None
    assert sel_low.eth_call_bundle["raw_txs_redacted"] is True
    assert sel_low.mev_sim_bundle is not None
    assert sel_low.mev_sim_bundle["raw_txs_redacted"] is True

    # Rival direct_single on the SAME (block_number, collateral_epoch_id) MUST be blocked!
    rival_direct_low = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:low",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=low_fee,
        candidates=(direct,),
    )
    block_check_low = verify_competing_route_blocked(rival_direct_low, ledger_low)
    assert block_check_low.schema == COMPETING_BLOCK_SCHEMA
    assert block_check_low.blocked is True
    assert block_check_low.admitted is False
    assert block_check_low.reason == SUBMISSION_LOCKED_REASON
    assert block_check_low.submitted_locked is True
    assert block_check_low.competing_executor_mode == "atomic_ekubo"
    assert ledger_low.summary()["self_bid_collisions_admitted"] == 0
    assert ledger_low.summary()["self_bid_collisions_prevented"] == 1
    _assert_no_floats(block_check_low.to_dict())

    # Regime 2: normal base fee (0.20 Gwei) -> direct_single -> atomic_ekubo
    normal_fee = 200_000_000
    ledger_norm = AntiSelfBidLedger()
    dec_norm = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:normal",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=normal_fee,
        candidates=candidates,
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
    )
    # Also test passing a concrete PbsBundleEnvelope directly!
    concrete_norm_env = _make_envelope_builder(
        raw_tx_hex=_SYNTHETIC_TX_2,
        next_base_fee_wei=normal_fee,
    )(dec_norm.to_dict(), "atomic_ekubo")
    sel_norm = select_and_lock_pbs_route(
        dec_norm,
        ledger_norm,
        policy,
        concrete_norm_env,
        normal_fee,
        _TIMESTAMP_S,
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
    )
    assert sel_norm.admitted is True
    assert sel_norm.selected_route_family == "direct_single"
    assert sel_norm.executor_mode == "atomic_ekubo"
    assert verify_selection_seal(sel_norm.to_dict()) is True
    assert _SYNTHETIC_TX_2[2:].encode("ascii") not in canonical_json(sel_norm.to_dict()).lower()

    rival_twohop_norm = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:normal",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=normal_fee,
        candidates=(twohop,),
    )
    block_check_norm = verify_competing_route_blocked(rival_twohop_norm, ledger_norm)
    assert block_check_norm.admitted is False
    assert block_check_norm.reason == SUBMISSION_LOCKED_REASON
    assert block_check_norm.competing_executor_mode == "atomic_wsteth_two_hop"
    assert ledger_norm.summary()["self_bid_collisions_admitted"] == 0

    # Regime 3: high base fee (2.00 Gwei) -> light_inventory -> inventory
    high_fee = 2_000_000_000
    ledger_high = AntiSelfBidLedger()
    dec_high = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:high",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=high_fee,
        candidates=candidates,
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
    )
    sel_high = select_and_lock_pbs_route(
        dec_high,
        ledger_high,
        policy,
        _make_envelope_builder(raw_tx_hex=_SYNTHETIC_TX_3, next_base_fee_wei=high_fee),
        high_fee,
        _TIMESTAMP_S,
    )
    assert sel_high.admitted is True
    assert sel_high.selected_route_family == "light_inventory"
    assert sel_high.executor_mode == "inventory"
    assert verify_selection_seal(sel_high.to_dict()) is True
    assert _SYNTHETIC_TX_3[2:].encode("ascii") not in canonical_json(sel_high.to_dict()).lower()

    for rival, expected_mode in (
        (direct, "atomic_ekubo"),
        (twohop, "atomic_wsteth_two_hop"),
    ):
        comp_dec = arbitrate_reth_burn_routes(
            block_number=_BLOCK_NUMBER,
            block_hash=_SYNTHETIC_BLOCK_HASH,
            collateral_epoch_id="epoch:high",
            reth_burn_wei=_PROBE_SIZE_WEI,
            exchange_rate_wad=_EXCHANGE_RATE_WAD,
            base_fee_wei=high_fee,
            candidates=(rival,),
        )
        chk = verify_competing_route_blocked(comp_dec, ledger_high)
        assert chk.admitted is False
        assert chk.reason == SUBMISSION_LOCKED_REASON
        assert chk.competing_executor_mode == expected_mode
    assert ledger_high.summary()["self_bid_collisions_admitted"] == 0
    assert ledger_high.summary()["self_bid_collisions_prevented"] == 2


def test_fail_closed_tampered_seal_invalid_policy_and_rejection_paths() -> None:
    direct, _, _ = _sample_three_candidates()
    policy = PbsBundlePolicy()
    base_fee = 100_000_000
    dec = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:failclosed",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=base_fee,
        candidates=(direct,),
    )

    # 1. Tampered decision_sha256 rejected fail-closed without touching ledger.
    tampered = replace(dec, decision_sha256="0" * 64)
    ledger = AntiSelfBidLedger()
    with pytest.raises(ValueError, match="decision_sha256"):
        select_and_lock_pbs_route(
            tampered,
            ledger,
            policy,
            _make_envelope_builder(raw_tx_hex=_SYNTHETIC_TX_1, next_base_fee_wei=base_fee),
            base_fee,
            _TIMESTAMP_S,
        )
    assert ledger.summary()["active_reservations"] == 0

    # 2. Invalid PbsBundlePolicy type and bypassed allow_reverting_txs=True rejected fail-closed.
    with pytest.raises(TypeError, match="PbsBundlePolicy"):
        select_and_lock_pbs_route(
            dec,
            ledger,
            {"max_bribe_wei": 1},  # type: ignore[arg-type]
            _make_envelope_builder(raw_tx_hex=_SYNTHETIC_TX_1, next_base_fee_wei=base_fee),
            base_fee,
            _TIMESTAMP_S,
        )

    bypassed_policy = object.__new__(PbsBundlePolicy)
    object.__setattr__(bypassed_policy, "max_bribe_wei", 50_000_000_000_000_000)
    object.__setattr__(bypassed_policy, "max_bribe_share_of_gross_bps", 9_500)
    object.__setattr__(bypassed_policy, "max_priority_fee_wei", 0)
    object.__setattr__(bypassed_policy, "max_base_fee_multiplier_bps", 12_500)
    object.__setattr__(bypassed_policy, "max_slot_window_s", 24)
    object.__setattr__(bypassed_policy, "allow_reverting_txs", True)
    with pytest.raises(ValueError, match="allow_reverting_txs"):
        select_and_lock_pbs_route(
            dec,
            ledger,
            bypassed_policy,
            _make_envelope_builder(raw_tx_hex=_SYNTHETIC_TX_1, next_base_fee_wei=base_fee),
            base_fee,
            _TIMESTAMP_S,
        )

    # 3. Fee-cap explosion (10x) rejects pre-lock and leaves ledger untouched!
    sel_fee_fail = select_and_lock_pbs_route(
        dec,
        ledger,
        policy,
        _make_envelope_builder(
            raw_tx_hex=_SYNTHETIC_TX_1,
            next_base_fee_wei=base_fee,
            fee_multiplier_bps=100_000,
        ),
        base_fee,
        _TIMESTAMP_S,
    )
    assert sel_fee_fail.admitted is False
    assert sel_fee_fail.ledger_locked is False
    assert "fee_cap_exceeds_multiplier" in sel_fee_fail.rejection_reasons
    assert sel_fee_fail.eth_call_bundle is None
    assert sel_fee_fail.mev_sim_bundle is None
    assert verify_selection_seal(sel_fee_fail.to_dict()) is True
    assert ledger.summary()["active_reservations"] == 0

    # 4. Mode mismatch + expired envelope + state block mismatch all reject cleanly without lock.
    sel_bad_env = select_and_lock_pbs_route(
        dec,
        ledger,
        policy,
        _make_envelope_builder(
            raw_tx_hex=_SYNTHETIC_TX_1,
            next_base_fee_wei=base_fee,
            override_mode="atomic_wsteth_two_hop",
            state_block_override=_BLOCK_NUMBER - 5,
            min_timestamp_override=_TIMESTAMP_S - 30,
            max_timestamp_override=_TIMESTAMP_S - 10,
        ),
        base_fee,
        _TIMESTAMP_S,
    )
    assert sel_bad_env.admitted is False
    assert sel_bad_env.ledger_locked is False
    assert "executor_mode_mismatch" in sel_bad_env.rejection_reasons
    assert "envelope_state_block_mismatch" in sel_bad_env.rejection_reasons
    assert "envelope_expired" in sel_bad_env.rejection_reasons
    assert ledger.summary()["active_reservations"] == 0

    # 5. No eligible route returns clean rejected selection without calling builder.
    unprofitable_dec = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:none",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=100_000_000_000,  # 100 Gwei -> unprofitable
        candidates=(direct,),
    )
    called = False

    def _never_called(_d: dict[str, Any], _m: str) -> PbsBundleEnvelope:
        nonlocal called
        called = True
        raise RuntimeError("must not be called")

    sel_none = select_and_lock_pbs_route(
        unprofitable_dec,
        ledger,
        policy,
        _never_called,
        100_000_000_000,
        _TIMESTAMP_S,
    )
    assert called is False
    assert sel_none.admitted is False
    assert sel_none.rejection_reasons == ("no_eligible_route",)
    assert verify_selection_seal(sel_none.to_dict()) is True

    # 6. verify_selection_seal rejects tampered digest, authority flag flip, and floats.
    good_dict = sel_none.to_dict()
    assert verify_selection_seal({**good_dict, "selection_sha256": "f" * 64}) is False
    assert verify_selection_seal({**good_dict, "execution_eligible": True}) is False
    assert verify_selection_seal({**good_dict, "next_base_fee_wei": 1.5}) is False

    # 7. verify_competing_route_blocked fails closed on empty/unlocked ledger and tampered seal.
    with pytest.raises(ValueError, match="no incumbent"):
        verify_competing_route_blocked(dec, ledger)
    assert ledger.summary()["active_reservations"] == 0

    with pytest.raises(ValueError, match="seal verification"):
        verify_competing_route_blocked(tampered, ledger)

    ledger.try_admit(dec, mark_submitted=False)
    with pytest.raises(ValueError, match="not submitted_locked"):
        verify_competing_route_blocked(dec, ledger)


def test_dynamic_drill_cli_validation_auto_bracketing_and_inventory_abi() -> None:
    parser = build_arg_parser()
    args = parser.parse_args(["--out", "/tmp/dynamic-pbs.json"])
    assert args.anvil_backend == "local"
    assert args.hardfork == "osaka"
    assert args.fund_reth_collateral_wei == 200_000_000_000_000_000
    assert args.probe_size_reth_wei == 100_000_000_000_000_000
    assert args.bribe_wei == 100_000_000_000_000
    assert args.inventory_reth_wei == 200_000_000_000_000_000
    assert args.inventory_refill_cost_bps == 5
    assert args.low_base_fee_wei == 10_000_000
    assert args.normal_base_fee_wei == 100_000_000
    assert args.high_base_fee_wei == 2_000_000_000
    assert args.auto_bracket_crossover is True

    args_no_bracket = parser.parse_args(["--no-auto-bracket-crossover", "--out", "/tmp/d.json"])
    assert args_no_bracket.auto_bracket_crossover is False

    for bad_url in ("http://eth.drpc.org", "https://eth.drpc.org?param=1"):
        with pytest.raises(ValueError, match="fork URL"):
            validate_dynamic_drill_params(
                anvil_backend="local",
                hardfork="osaka",
                fork_url=bad_url,
                fork_block=1,
                fund_reth_collateral_wei=0,
                probe_size_reth_wei=_PROBE_SIZE_WEI,
                bribe_wei=_BRIBE_WEI,
                inventory_reth_wei=_PROBE_SIZE_WEI,
                inventory_refill_cost_bps=5,
                low_base_fee_wei=10_000_000,
                normal_base_fee_wei=100_000_000,
                high_base_fee_wei=2_000_000_000,
                auto_bracket_crossover=True,
            )

    # Test auto-bracketing when direct_vs_twohop crossover (~0.279 Gwei) sits above default normal
    # (0.10 Gwei) and strictly below direct_vs_inventory crossover (~0.882 Gwei).
    direct, twohop, inventory = _sample_three_candidates()
    direct_wider = replace(direct, eth_in_wei=116_036_000_000_000_000)
    eth_redeemed = (_PROBE_SIZE_WEI * _EXCHANGE_RATE_WAD) // 10**18
    bracketed = resolve_regime_base_fees(
        low_base_fee_wei=10_000_000,
        normal_base_fee_wei=100_000_000,
        high_base_fee_wei=2_000_000_000,
        auto_bracket_crossover=True,
        direct_candidate=direct_wider,
        twohop_candidate=twohop,
        inventory_candidate=inventory,
        eth_redeemed_wei=eth_redeemed,
    )
    dt = compute_base_fee_crossover_wei(direct_wider, twohop)
    assert bracketed["regime_low_base_fee"]["scenario_base_fee_wei"] < dt["crossover_base_fee_wei"]
    assert (
        bracketed["regime_normal_base_fee"]["scenario_base_fee_wei"] >= dt["crossover_base_fee_wei"]
    )
    assert bracketed["regime_normal_base_fee"]["auto_bracketed"] is True

    # Verify inventory exact-burn pure-integer ABI parity against compiled artifact when available.
    artifacts_dir = _resolve_artifacts_dir()
    if (artifacts_dir / "OasisInventoryBurnExecutor.sol/OasisInventoryBurnExecutor.json").is_file():
        inv_abi, _ = load_executor_artifact(artifacts_dir)
        w3_local = Web3()
        contract = w3_local.eth.contract(abi=inv_abi)
        expected = contract.functions.executeInventoryBurnExact(
            (_TIMESTAMP_S + 600, _PROBE_SIZE_WEI, eth_redeemed, _BRIBE_WEI, 1, [])
        )._encode_transaction_data()
        expected_hex = ("0x" + expected.hex()) if isinstance(expected, bytes) else str(expected)
        actual_hex = encode_inventory_burn_exact_calldata(
            deadline=_TIMESTAMP_S + 600,
            reth_burn_wei=_PROBE_SIZE_WEI,
            min_eth_out_wei=eth_redeemed,
            bribe_wei=_BRIBE_WEI,
            min_net_eth_after_bribe_wei=1,
            minipools=(),
        )
        assert actual_hex == expected_hex.lower()


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_offline_osaka_anvil() -> tuple[subprocess.Popen[bytes], str]:
    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--hardfork",
            "osaka",
            "--chain-id",
            "1",
            "--base-fee",
            "100000000",
            "--silent",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    return proc, rpc_url


def _deploy_contract(
    w3: Web3,
    deployer: Any,
    artifacts_dir: Path,
    rel: str,
    *ctor_args: Any,
) -> Any:
    data = json.loads((artifacts_dir / rel).read_text(encoding="utf-8"))
    factory = w3.eth.contract(abi=data["abi"], bytecode=data["bytecode"]["object"])
    tx = factory.constructor(*ctor_args).build_transaction(
        {
            "chainId": 1,
            "nonce": w3.eth.get_transaction_count(deployer.address),
            "gas": 8_000_000,
            "gasPrice": max(w3.eth.gas_price or 0, 1_000_000_000),
        }
    )
    signed = deployer.sign_transaction(tx)
    rcpt = w3.eth.wait_for_transaction_receipt(
        w3.eth.send_raw_transaction(signed.raw_transaction),
        timeout=15,
    )
    assert rcpt["status"] == 1
    return w3.eth.contract(address=rcpt["contractAddress"], abi=data["abi"])


def _send_call(w3: Web3, deployer: Any, fn_call: Any, *, value: int = 0) -> None:
    tx = fn_call.build_transaction(
        {
            "chainId": 1,
            "nonce": w3.eth.get_transaction_count(deployer.address),
            "gas": 3_000_000,
            "gasPrice": max(w3.eth.gas_price or 0, 1_000_000_000),
            "value": value,
        }
    )
    signed = deployer.sign_transaction(tx)
    rcpt = w3.eth.wait_for_transaction_receipt(
        w3.eth.send_raw_transaction(signed.raw_transaction),
        timeout=15,
    )
    assert rcpt["status"] == 1


@pytest.mark.skipif(
    not _has_local_anvil_and_dynamic_artifacts(),
    reason="requires local `anvil` binary and compiled OasisAtomicRethBurnExecutor + mocks",
)
def test_run_dynamic_pbs_drill_on_w3_offline_local_osaka_anvil_e2e() -> None:
    """Offline Osaka Anvil E2E proving all 3 dynamic regimes, on-chain execution, and 0 self-bid."""
    artifacts_dir = _resolve_artifacts_dir()
    proc, rpc_url = _start_offline_osaka_anvil()
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not w3.is_connected():
            time.sleep(0.05)
        assert w3.is_connected()

        deployer = Account.create()
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [deployer.address, hex(500 * 10**18)]
        )

        # Etch MockAtomicRocketTokenRETH and MockWstETH onto canonical mainnet addresses so
        # pool IDs match `0x964a1828`, `0xb89fdd4f`, and `0xf24af07c` bit-for-bit.
        reth_impl = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            _EXCHANGE_RATE_WAD,
        )
        wsteth_impl = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockWstETH.json",
        )
        reth_cs = Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS)
        wsteth_cs = Web3.to_checksum_address(WSTETH_ADDRESS)
        w3.provider.make_request(
            RPCEndpoint("anvil_setCode"),
            [reth_cs, "0x" + bytes(w3.eth.get_code(reth_impl.address)).hex()],
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setCode"),
            [wsteth_cs, "0x" + bytes(w3.eth.get_code(wsteth_impl.address)).hex()],
        )
        mock_reth = w3.eth.contract(address=reth_cs, abi=reth_impl.abi)
        mock_wsteth = w3.eth.contract(address=wsteth_cs, abi=wsteth_impl.abi)
        _send_call(w3, deployer, mock_reth.functions.setExchangeRateWad(_EXCHANGE_RATE_WAD))

        # Calibrate direct Ekubo price slightly higher (~1.1602 ETH/rETH) than composed two-hop
        # (~1.16011 ETH/rETH) so an exact crossover sits right near ~0.095 Gwei!
        mock_ekubo = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            reth_cs,
            1_160_200_000_000_000_000,
        )
        _send_call(
            w3,
            deployer,
            mock_ekubo.functions.setTwoHopToken(wsteth_cs, 1_220_000_000_000_000_000),
        )
        v4_manager = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "PoolManager.sol/PoolManager.json",
            deployer.address,
        )
        v4_helper = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            reth_cs,
        )
        twohop_pool_key = (
            wsteth_cs,
            reth_cs,
            100,
            1,
            "0x0000000000000000000000000000000000000000",
        )
        _send_call(
            w3,
            deployer,
            v4_manager.functions.initialize(
                twohop_pool_key,
                81_251_299_587_635_446_393_474_000_000,
            ),
        )
        _send_call(w3, deployer, mock_wsteth.functions.mint(v4_helper.address, 400 * 10**18))
        _send_call(w3, deployer, mock_reth.functions.mint(v4_helper.address, 400 * 10**18))
        _send_call(w3, deployer, mock_wsteth.functions.mint(mock_ekubo.address, 200 * 10**18))
        _send_call(w3, deployer, mock_reth.functions.mint(mock_ekubo.address, 200 * 10**18))
        _send_call(
            w3,
            deployer,
            v4_helper.functions.addLiquidity(
                twohop_pool_key,
                (0, 1000, 5_000 * 10**18, b"\x00" * 32),
            ),
        )
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [reth_cs, hex(1)])

        # Run 1: Synthetic collateral (real_state_only=False) across all 3 regimes.
        report = run_dynamic_pbs_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            fund_reth_collateral_wei=200_000_000_000_000_000,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=200_000_000_000_000_000,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=100_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=True,
        )

        assert report["schema"] == DRILL_SCHEMA
        assert report["real_state_only"] is False
        assert report["synthetic_backrun_collateral_wei"] == "200000000000000000"
        assert report["all_scenarios_passed"] is True
        assert report["all_invariants_passed"] is True
        assert report["self_bid_collisions_admitted"] == 0
        assert report["self_bid_collisions_prevented"] == 4
        assert report["raw_signed_tx_redacted"] is True
        assert report["shadow_only"] is True
        assert report["execution_eligible"] is False
        assert report["release_permitted"] is False
        assert report["promotion_evaluated"] is False
        assert report["counts_toward_direct_5bps_gate"] is False

        summary = report["summary"]
        assert summary["dynamic_regime_switching_verified"] is True
        assert summary["both_atomic_paths_executed_onchain"] is True
        assert summary["inventory_regime_validated"] is True
        assert summary["all_competing_routes_blocked"] is True
        assert summary["selected_executor_modes"] == [
            "atomic_wsteth_two_hop",
            "atomic_ekubo",
            "inventory",
        ]

        # Scenario 1: low base fee dynamically picks atomic_wsteth_two_hop and executes on-chain.
        s1 = report["scenarios"]["regime_low_base_fee"]
        assert s1["passed"] is True
        assert s1["pbs_selection"]["executor_mode"] == "atomic_wsteth_two_hop"
        assert s1["execution"]["executed_on_fork"] is True
        assert s1["execution"]["status"] == 1
        assert s1["execution"]["gas_used"] > 0
        assert s1["execution"]["zero_wei_residuals"] is True
        assert s1["execution"]["wsteth_conservation_verified"] is True
        assert s1["execution"]["single_burn_verified"] is True
        assert s1["execution"]["intent_calldata_parity"] is True
        assert s1["execution"]["ekubo_pool_id"] == EKUBO_ETH_WSTETH_POOL_ID
        assert s1["execution"]["univ4_pool_id"] == UNIV4_WSTETH_RETH_POOL_ID
        assert s1["simulation_verdict"]["admitted"] is True
        assert s1["competing_route_checks"][0]["reason"] == SUBMISSION_LOCKED_REASON
        assert s1["competing_route_checks"][0]["competing_executor_mode"] == "atomic_ekubo"

        # Scenario 2: normal base fee dynamically flips to atomic_ekubo and executes on-chain.
        s2 = report["scenarios"]["regime_normal_base_fee"]
        assert s2["passed"] is True
        assert s2["pbs_selection"]["executor_mode"] == "atomic_ekubo"
        assert s2["execution"]["executed_on_fork"] is True
        assert s2["execution"]["status"] == 1
        assert s2["execution"]["gas_used"] > 0
        assert s2["execution"]["zero_wei_residuals"] is True
        assert s2["execution"]["ekubo_swap_event_verified"] is True
        assert s2["execution"]["single_burn_verified"] is True
        assert s2["execution"]["ekubo_pool_id"] == EKUBO_ETH_RETH_POOL_ID
        assert s2["simulation_verdict"]["admitted"] is True
        assert s2["competing_route_checks"][0]["reason"] == SUBMISSION_LOCKED_REASON
        assert s2["competing_route_checks"][0]["competing_executor_mode"] == "atomic_wsteth_two_hop"

        # Scenario 3: high base fee dynamically flips to inventory and blocks BOTH atomic rivals.
        s3 = report["scenarios"]["regime_high_base_fee_inventory"]
        assert s3["passed"] is True
        assert s3["pbs_selection"]["executor_mode"] == "inventory"
        assert s3["execution"]["executed_on_fork"] is False
        assert s3["execution"]["inventory_envelope_validated"] is True
        assert s3["execution"]["state_block_unchanged"] is True
        assert s3["execution"]["both_competing_atomic_routes_blocked"] is True
        assert {c["competing_executor_mode"] for c in s3["competing_route_checks"]} == {
            "atomic_ekubo",
            "atomic_wsteth_two_hop",
        }

        _assert_no_floats(report)
        body = {k: v for k, v in report.items() if k != "report_sha256"}
        assert report["report_sha256"] == sha256_hex(canonical_json(body))

        # Run 2: Pure real-state (fund_reth_collateral_wei=0) marks real_state_only=True and
        # verifies auto-bracketing when crossover (~0.275 Gwei) > default normal (0.10 Gwei)!
        _send_call(
            w3,
            deployer,
            mock_ekubo.functions.setRethPriceWad(1_160_360_000_000_000_000),
        )
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [reth_cs, hex(5 * 10**18)])
        report_real = run_dynamic_pbs_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            fund_reth_collateral_wei=0,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=200_000_000_000_000_000,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=100_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=True,
        )
        assert report_real["real_state_only"] is True
        assert report_real["synthetic_backrun_collateral_wei"] == "0"
        assert report_real["all_scenarios_passed"] is True
        assert report_real["all_invariants_passed"] is True
        assert report_real["scenarios"]["regime_normal_base_fee"]["auto_bracketed"] is True
        assert (
            report_real["scenarios"]["regime_normal_base_fee"]["pbs_selection"]["executor_mode"]
            == "atomic_ekubo"
        )
        assert report_real["summary"]["both_atomic_paths_executed_onchain"] is True
        assert report_real["self_bid_collisions_admitted"] == 0
        _assert_no_floats(report_real)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


def _resolve_compiled_rust_bridge() -> FastpathBridge | None:
    try:
        bridge = init_rust_arbiter_bridge()
    except FastpathUnavailableError:
        return None
    return bridge if isinstance(bridge, FastpathBridge) else None


def _flip_last_hex_bit(digest: str) -> str:
    last_nibble = int(digest[-1], 16) ^ 1
    return digest[:-1] + f"{last_nibble:x}"


class _MockRustArbiterBridge:
    """Deterministic mock Rust arbiter returning a caller-supplied response payload."""

    def __init__(self, response: dict[str, Any]) -> None:
        self._response = response
        self.calls: int = 0

    def arbitrate_reth_burn(self, request: Mapping[str, Any]) -> dict[str, Any]:
        del request
        self.calls += 1
        return copy.deepcopy(self._response)


def _make_matching_rust_response(decision_dict: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": RUST_ARBITER_ENGINE_SCHEMA,
        "decision": copy.deepcopy(decision_dict),
        "stress_decisions": [],
        "family_crossovers": {},
        "anti_self_bid_audit": None,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _reseal_selection_dict(payload: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in payload.items() if k != "selection_sha256"}
    return {**body, "selection_sha256": sha256_hex(canonical_json(body))}


def test_dual_engine_rust_consensus_all_three_regimes_and_backward_compat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real compiled liboasis_core dual-engine consensus across all 3 regimes + Wave 31 compat."""
    bridge = _resolve_compiled_rust_bridge()
    if bridge is None:
        pytest.skip("compiled liboasis_core with oasis_arbitrate_reth_burn_json not available")

    # Verify OASIS_FASTPATH_LIB-only discovery (without OASIS_CORE_LIB_PATH) works cleanly.
    monkeypatch.delenv("OASIS_CORE_LIB_PATH", raising=False)
    monkeypatch.setenv("OASIS_FASTPATH_LIB", str(bridge.lib_path))
    fastpath_env_bridge = init_rust_arbiter_bridge()
    assert isinstance(fastpath_env_bridge, FastpathBridge)

    direct, twohop, inventory = _sample_three_candidates()
    candidates = (direct, twohop, inventory)
    policy = PbsBundlePolicy()

    regime_specs = (
        ("epoch:rust:low", 10_000_000, "wsteth_two_hop", "atomic_wsteth_two_hop", _SYNTHETIC_TX_1),
        ("epoch:rust:normal", 200_000_000, "direct_single", "atomic_ekubo", _SYNTHETIC_TX_2),
        ("epoch:rust:high", 2_000_000_000, "light_inventory", "inventory", _SYNTHETIC_TX_3),
    )

    for epoch_id, base_fee, expected_family, expected_mode, raw_tx in regime_specs:
        decision = arbitrate_reth_burn_routes(
            block_number=_BLOCK_NUMBER,
            block_hash=_SYNTHETIC_BLOCK_HASH,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=_PROBE_SIZE_WEI,
            exchange_rate_wad=_EXCHANGE_RATE_WAD,
            base_fee_wei=base_fee,
            candidates=candidates,
            inventory_reth_wei=2 * _PROBE_SIZE_WEI,
            min_net_profit_wei=1,
            max_bribe_share_bps=policy.max_bribe_share_of_gross_bps,
        )
        consensus = verify_decision_with_rust_arbiter(
            decision,
            candidates,
            fastpath_env_bridge,
            inventory_reth_wei=2 * _PROBE_SIZE_WEI,
            min_net_profit_wei=1,
            max_bribe_share_bps=policy.max_bribe_share_of_gross_bps,
        )
        assert set(consensus.keys()) == {
            "verified",
            "engine_schema",
            "python_decision_sha256",
            "rust_decision_sha256",
            "rust_arbiter_us",
            "execution_eligible",
            "release_permitted",
            "promotion_evaluated",
            "counts_toward_direct_5bps_gate",
        }
        assert consensus["verified"] is True
        assert consensus["engine_schema"] == RUST_ARBITER_ENGINE_SCHEMA
        assert consensus["python_decision_sha256"] == decision.decision_sha256
        assert consensus["rust_decision_sha256"] == decision.decision_sha256
        assert type(consensus["rust_arbiter_us"]) is int
        assert consensus["rust_arbiter_us"] >= 0
        assert consensus["execution_eligible"] is False
        assert consensus["release_permitted"] is False
        assert consensus["promotion_evaluated"] is False
        assert consensus["counts_toward_direct_5bps_gate"] is False
        _assert_no_floats(consensus)

        # Dual-engine consensus-sealed selection.
        ledger_rust = AntiSelfBidLedger()
        sel_rust = select_and_lock_pbs_route(
            decision,
            ledger_rust,
            policy,
            _make_envelope_builder(raw_tx_hex=raw_tx, next_base_fee_wei=base_fee),
            base_fee,
            _TIMESTAMP_S,
            executor_eth_before_wei=0 if expected_mode != "inventory" else None,
            executor_reth_before_wei=0 if expected_mode != "inventory" else None,
            executor_wsteth_before_wei=0 if expected_mode == "atomic_wsteth_two_hop" else None,
            rust_consensus_check=consensus,
        )
        assert sel_rust.admitted is True
        assert sel_rust.ledger_locked is True
        assert sel_rust.selected_route_family == expected_family
        assert sel_rust.executor_mode == expected_mode
        assert sel_rust.rust_consensus == consensus
        sel_rust_dict = sel_rust.to_dict()
        assert sel_rust_dict["rust_consensus"] == consensus
        assert verify_selection_seal(sel_rust_dict) is True
        _assert_no_floats(sel_rust_dict)
        assert raw_tx[2:].lower().encode("ascii") not in canonical_json(sel_rust_dict).lower()

        # Backward compatibility: default rust_consensus_check=None omits key & keeps Wave 31 hash.
        ledger_legacy = AntiSelfBidLedger()
        sel_legacy = select_and_lock_pbs_route(
            decision,
            ledger_legacy,
            policy,
            _make_envelope_builder(raw_tx_hex=raw_tx, next_base_fee_wei=base_fee),
            base_fee,
            _TIMESTAMP_S,
            executor_eth_before_wei=0 if expected_mode != "inventory" else None,
            executor_reth_before_wei=0 if expected_mode != "inventory" else None,
            executor_wsteth_before_wei=0 if expected_mode == "atomic_wsteth_two_hop" else None,
        )
        sel_legacy_dict = sel_legacy.to_dict()
        assert "rust_consensus" not in sel_legacy_dict
        assert sel_legacy.rust_consensus is None
        assert verify_selection_seal(sel_legacy_dict) is True
        assert sel_legacy.selection_sha256 != sel_rust.selection_sha256
        legacy_without_consensus = {
            k: v
            for k, v in sel_rust_dict.items()
            if k not in ("rust_consensus", "selection_sha256")
        }
        assert sha256_hex(canonical_json(legacy_without_consensus)) == sel_legacy.selection_sha256

    # No-eligible-route decision also reaches exact dual-engine consensus with Rust.
    unprofitable = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:rust:none",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=100_000_000_000,
        candidates=(direct,),
    )
    none_consensus = verify_decision_with_rust_arbiter(unprofitable, (direct,), fastpath_env_bridge)
    assert none_consensus["verified"] is True
    assert none_consensus["rust_decision_sha256"] == unprofitable.decision_sha256
    sel_none_rust = select_and_lock_pbs_route(
        unprofitable,
        AntiSelfBidLedger(),
        policy,
        _make_envelope_builder(raw_tx_hex=_SYNTHETIC_TX_1, next_base_fee_wei=100_000_000_000),
        100_000_000_000,
        _TIMESTAMP_S,
        rust_consensus_check=none_consensus,
    )
    assert sel_none_rust.admitted is False
    assert sel_none_rust.rust_consensus == none_consensus
    assert verify_selection_seal(sel_none_rust.to_dict()) is True


def test_dual_engine_mismatch_fail_closed_leaves_ledger_untouched() -> None:
    """1-bit SHA-256 or 1-wei EV mismatch raises DualEngineArbitrationMismatchError pre-lock."""
    direct, twohop, inventory = _sample_three_candidates()
    candidates = (direct, twohop, inventory)
    policy = PbsBundlePolicy()
    base_fee = 200_000_000
    decision = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:mismatch",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=base_fee,
        candidates=candidates,
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
    )
    base_resp = _make_matching_rust_response(decision.to_dict())

    # Sanity check: exact matching mock response succeeds.
    ok_consensus = verify_decision_with_rust_arbiter(
        decision,
        candidates,
        _MockRustArbiterBridge(base_resp),
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
    )
    assert ok_consensus["verified"] is True

    # 1. 1-bit decision_sha256 divergence.
    resp_bit_flip = copy.deepcopy(base_resp)
    resp_bit_flip["decision"]["decision_sha256"] = _flip_last_hex_bit(decision.decision_sha256)

    # 2. 1-wei EV floor divergence (both un-resealed and re-sealed).
    resp_ev_1wei = copy.deepcopy(base_resp)
    resp_ev_1wei["decision"]["selected"]["ev_floor_wei"] -= 1

    resp_ev_1wei_resealed = copy.deepcopy(resp_ev_1wei)
    ev_body = {k: v for k, v in resp_ev_1wei_resealed["decision"].items() if k != "decision_sha256"}
    resp_ev_1wei_resealed["decision"]["decision_sha256"] = sha256_hex(canonical_json(ev_body))

    # 3. 1-wei max_bid_capacity_wei divergence.
    resp_bid_1wei = copy.deepcopy(base_resp)
    resp_bid_1wei["decision"]["selected"]["max_bid_capacity_wei"] += 1

    # 4. Route ID and route family divergences.
    resp_route_id = copy.deepcopy(base_resp)
    resp_route_id["decision"]["selected_route_id"] = "wsteth_two_hop:0xf24af07c"

    resp_family = copy.deepcopy(base_resp)
    resp_family["decision"]["selected_route_family"] = "wsteth_two_hop"

    # 5. Schema and authority-flag divergences.
    resp_schema = copy.deepcopy(base_resp)
    resp_schema["schema"] = "oasis.rust-reth-arbiter-eval.v999"

    resp_auth = copy.deepcopy(base_resp)
    resp_auth["execution_eligible"] = True

    resp_inner_auth = copy.deepcopy(base_resp)
    resp_inner_auth["decision"]["release_permitted"] = True

    mismatch_cases: tuple[tuple[str, dict[str, Any], str], ...] = (
        ("bit_flip_sha256", resp_bit_flip, "decision_sha256"),
        ("ev_1wei", resp_ev_1wei, "selected_ev_floor_wei"),
        ("ev_1wei_resealed", resp_ev_1wei_resealed, "selected_ev_floor_wei"),
        ("max_bid_1wei", resp_bid_1wei, "selected_max_bid_capacity_wei"),
        ("route_id", resp_route_id, "selected_route_id"),
        ("route_family", resp_family, "selected_route_family"),
        ("schema", resp_schema, "schema"),
        ("top_authority", resp_auth, "execution_eligible"),
        ("inner_authority", resp_inner_auth, "release_permitted"),
    )

    for label, bad_resp, expected_pattern in mismatch_cases:
        ledger = AntiSelfBidLedger()
        builder_called = False

        def _guarded_builder(_d: dict[str, Any], _m: str) -> PbsBundleEnvelope:
            nonlocal builder_called
            builder_called = True
            raise RuntimeError("envelope builder must never run after dual-engine mismatch")

        with pytest.raises(DualEngineArbitrationMismatchError, match=expected_pattern):
            consensus = verify_decision_with_rust_arbiter(
                decision,
                candidates,
                _MockRustArbiterBridge(bad_resp),
                inventory_reth_wei=2 * _PROBE_SIZE_WEI,
            )
            select_and_lock_pbs_route(
                decision,
                ledger,
                policy,
                _guarded_builder,
                base_fee,
                _TIMESTAMP_S,
                rust_consensus_check=consensus,
            )

        assert builder_called is False, f"{label} unexpectedly invoked envelope_builder"
        summary = ledger.summary()
        assert summary["active_reservations"] == 0, f"{label} mutated ledger reservations"
        assert summary["locked_count"] == 0, f"{label} locked ledger"
        assert summary["admitted_count"] == 0, f"{label} admitted ledger entry"

    # 6. Passing tampered rust_consensus_check directly into select_and_lock_pbs_route fails
    # closed BEFORE calling envelope_builder or mutating AntiSelfBidLedger.
    tampered_checks: tuple[dict[str, Any], ...] = (
        {**ok_consensus, "verified": False},
        {**ok_consensus, "rust_decision_sha256": _flip_last_hex_bit(decision.decision_sha256)},
        {**ok_consensus, "python_decision_sha256": _flip_last_hex_bit(decision.decision_sha256)},
        {**ok_consensus, "rust_arbiter_us": -1},
        {**ok_consensus, "rust_arbiter_us": True},
        {**ok_consensus, "rust_arbiter_us": 1.5},
        {**ok_consensus, "execution_eligible": True},
        {**ok_consensus, "release_permitted": True},
        {**ok_consensus, "promotion_evaluated": True},
        {**ok_consensus, "counts_toward_direct_5bps_gate": True},
        {**ok_consensus, "engine_schema": "oasis.wrong.v1"},
        {**ok_consensus, "unexpected_key": 1},
    )
    for bad_check in tampered_checks:
        ledger = AntiSelfBidLedger()
        builder_called = False

        def _never_build(_d: dict[str, Any], _m: str) -> PbsBundleEnvelope:
            nonlocal builder_called
            builder_called = True
            raise RuntimeError("must not be called")

        with pytest.raises(DualEngineArbitrationMismatchError):
            select_and_lock_pbs_route(
                decision,
                ledger,
                policy,
                _never_build,
                base_fee,
                _TIMESTAMP_S,
                rust_consensus_check=bad_check,
            )
        assert builder_called is False
        assert ledger.summary()["active_reservations"] == 0
        assert ledger.summary()["locked_count"] == 0


def test_verify_selection_seal_rejects_tampered_rust_consensus() -> None:
    """verify_selection_seal fails closed on both un-resealed and re-sealed tampered consensus."""
    direct, twohop, inventory = _sample_three_candidates()
    candidates = (direct, twohop, inventory)
    policy = PbsBundlePolicy()
    base_fee = 200_000_000
    decision = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:seal",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=base_fee,
        candidates=candidates,
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
    )
    consensus = verify_decision_with_rust_arbiter(
        decision,
        candidates,
        _MockRustArbiterBridge(_make_matching_rust_response(decision.to_dict())),
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
    )
    sel = select_and_lock_pbs_route(
        decision,
        AntiSelfBidLedger(),
        policy,
        _make_envelope_builder(raw_tx_hex=_SYNTHETIC_TX_2, next_base_fee_wei=base_fee),
        base_fee,
        _TIMESTAMP_S,
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
        rust_consensus_check=consensus,
    )
    good = sel.to_dict()
    assert verify_selection_seal(good) is True

    # Un-resealed mutation fails seal verification.
    mutated_unresealed = copy.deepcopy(good)
    mutated_unresealed["rust_consensus"]["rust_arbiter_us"] += 1
    assert verify_selection_seal(mutated_unresealed) is False

    # Re-sealed forgeries with invalid rust_consensus fields MUST still fail closed!
    forged_consensus_values: tuple[Any, ...] = (
        None,
        "invalid",
        {**consensus, "verified": False},
        {**consensus, "rust_decision_sha256": _flip_last_hex_bit(decision.decision_sha256)},
        {**consensus, "python_decision_sha256": _flip_last_hex_bit(decision.decision_sha256)},
        {**consensus, "rust_arbiter_us": -1},
        {**consensus, "rust_arbiter_us": True},
        {**consensus, "rust_arbiter_us": 2.5},
        {**consensus, "execution_eligible": True},
        {**consensus, "release_permitted": True},
        {**consensus, "promotion_evaluated": True},
        {**consensus, "counts_toward_direct_5bps_gate": True},
        {**consensus, "engine_schema": "oasis.forged.v1"},
        {**consensus, "extra_field": 1},
    )
    for forged_rc in forged_consensus_values:
        forged_payload = _reseal_selection_dict({**good, "rust_consensus": forged_rc})
        assert verify_selection_seal(forged_payload) is False


def test_dynamic_drill_cli_rust_arbiter_verify_flag_and_fail_closed_missing_lib(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """CLI --rust-arbiter-verify defaults False, parses True, and fails closed on missing lib."""
    parser = build_arg_parser()
    args_default = parser.parse_args(["--out", str(tmp_path / "out.json")])
    assert args_default.rust_arbiter_verify is False

    args_enabled = parser.parse_args(["--rust-arbiter-verify", "--out", str(tmp_path / "out.json")])
    assert args_enabled.rust_arbiter_verify is True

    with pytest.raises(TypeError, match="rust_arbiter_verify"):
        validate_dynamic_drill_params(
            anvil_backend="local",
            hardfork="osaka",
            fork_url="https://eth.drpc.org",
            fork_block=1,
            fund_reth_collateral_wei=0,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_PROBE_SIZE_WEI,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=100_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=True,
            rust_arbiter_verify=1,  # type: ignore[arg-type]
        )

    missing_lib = tmp_path / "nonexistent_liboasis_core.dylib"
    monkeypatch.delenv("OASIS_CORE_LIB_PATH", raising=False)
    monkeypatch.setenv("OASIS_FASTPATH_LIB", str(missing_lib))
    with pytest.raises(FastpathUnavailableError):
        init_rust_arbiter_bridge()


@pytest.mark.skipif(
    not _has_local_anvil_and_dynamic_artifacts(),
    reason="requires local `anvil` binary and compiled OasisAtomicRethBurnExecutor + mocks",
)
def test_run_dynamic_pbs_drill_on_w3_offline_local_osaka_anvil_e2e_with_rust_arbiter_verify() -> (
    None
):
    """Offline Osaka Anvil E2E with --rust-arbiter-verify proving 3/3 dual-engine consensus."""
    bridge = _resolve_compiled_rust_bridge()
    if bridge is None:
        pytest.skip("compiled liboasis_core with oasis_arbitrate_reth_burn_json not available")

    artifacts_dir = _resolve_artifacts_dir()
    proc, rpc_url = _start_offline_osaka_anvil()
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not w3.is_connected():
            time.sleep(0.05)
        assert w3.is_connected()

        deployer = Account.create()
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [deployer.address, hex(500 * 10**18)]
        )

        reth_impl = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            _EXCHANGE_RATE_WAD,
        )
        wsteth_impl = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockWstETH.json",
        )
        reth_cs = Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS)
        wsteth_cs = Web3.to_checksum_address(WSTETH_ADDRESS)
        w3.provider.make_request(
            RPCEndpoint("anvil_setCode"),
            [reth_cs, "0x" + bytes(w3.eth.get_code(reth_impl.address)).hex()],
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setCode"),
            [wsteth_cs, "0x" + bytes(w3.eth.get_code(wsteth_impl.address)).hex()],
        )
        mock_reth = w3.eth.contract(address=reth_cs, abi=reth_impl.abi)
        mock_wsteth = w3.eth.contract(address=wsteth_cs, abi=wsteth_impl.abi)
        _send_call(w3, deployer, mock_reth.functions.setExchangeRateWad(_EXCHANGE_RATE_WAD))

        mock_ekubo = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            reth_cs,
            1_160_200_000_000_000_000,
        )
        _send_call(
            w3,
            deployer,
            mock_ekubo.functions.setTwoHopToken(wsteth_cs, 1_220_000_000_000_000_000),
        )
        v4_manager = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "PoolManager.sol/PoolManager.json",
            deployer.address,
        )
        v4_helper = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            reth_cs,
        )
        twohop_pool_key = (
            wsteth_cs,
            reth_cs,
            100,
            1,
            "0x0000000000000000000000000000000000000000",
        )
        _send_call(
            w3,
            deployer,
            v4_manager.functions.initialize(
                twohop_pool_key,
                81_251_299_587_635_446_393_474_000_000,
            ),
        )
        _send_call(w3, deployer, mock_wsteth.functions.mint(v4_helper.address, 400 * 10**18))
        _send_call(w3, deployer, mock_reth.functions.mint(v4_helper.address, 400 * 10**18))
        _send_call(w3, deployer, mock_wsteth.functions.mint(mock_ekubo.address, 200 * 10**18))
        _send_call(w3, deployer, mock_reth.functions.mint(mock_ekubo.address, 200 * 10**18))
        _send_call(
            w3,
            deployer,
            v4_helper.functions.addLiquidity(
                twohop_pool_key,
                (0, 1000, 5_000 * 10**18, b"\x00" * 32),
            ),
        )
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [reth_cs, hex(1)])

        report = run_dynamic_pbs_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            fund_reth_collateral_wei=200_000_000_000_000_000,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=200_000_000_000_000_000,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=100_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=True,
            rust_arbiter_verify=True,
        )

        assert report["all_scenarios_passed"] is True
        assert report["all_invariants_passed"] is True
        assert report["self_bid_collisions_admitted"] == 0
        assert report["self_bid_collisions_prevented"] == 4

        summary = report["summary"]
        assert summary["rust_dual_engine_consensus_passed"] is True
        consensus_summary = summary["rust_dual_engine_consensus"]
        assert consensus_summary["enabled"] is True
        assert consensus_summary["scenarios_verified"] == 3
        assert consensus_summary["all_sha256_matched"] is True
        assert type(consensus_summary["median_rust_arbiter_us"]) is int
        assert consensus_summary["median_rust_arbiter_us"] >= 0

        for scen_name in (
            "regime_low_base_fee",
            "regime_normal_base_fee",
            "regime_high_base_fee_inventory",
        ):
            scen = report["scenarios"][scen_name]
            assert scen["passed"] is True
            assert scen["pbs_selection_seal_verified"] is True
            assert verify_selection_seal(scen["pbs_selection"]) is True
            rc = scen["pbs_selection"]["rust_consensus"]
            assert rc["verified"] is True
            assert rc["engine_schema"] == RUST_ARBITER_ENGINE_SCHEMA
            assert rc["python_decision_sha256"] == scen["arbiter_decision"]["decision_sha256"]
            assert rc["rust_decision_sha256"] == scen["arbiter_decision"]["decision_sha256"]
            assert type(rc["rust_arbiter_us"]) is int
            assert rc["rust_arbiter_us"] >= 0
            assert rc["execution_eligible"] is False
            assert rc["release_permitted"] is False
            assert rc["promotion_evaluated"] is False
            assert rc["counts_toward_direct_5bps_gate"] is False

        _assert_no_floats(report)
        body = {k: v for k, v in report.items() if k != "report_sha256"}
        assert report["report_sha256"] == sha256_hex(canonical_json(body))

        # Fail-closed check: a diverging Rust bridge aborts the drill before locking/broadcasting.
        bad_bridge = _MockRustArbiterBridge(
            {
                "schema": RUST_ARBITER_ENGINE_SCHEMA,
                "decision": {"schema": "oasis.reth-burn-route-arbiter.v1"},
                "execution_eligible": False,
                "release_permitted": False,
                "promotion_evaluated": False,
                "counts_toward_direct_5bps_gate": False,
            }
        )
        with pytest.raises(DualEngineArbitrationMismatchError):
            run_dynamic_pbs_drill_on_w3(
                w3,
                anvil_backend="local",
                fork_url=rpc_url,
                hardfork="osaka",
                artifacts_dir=artifacts_dir,
                reth_address=reth_cs,
                ekubo_core_address=mock_ekubo.address,
                univ4_pool_manager_address=v4_manager.address,
                wsteth_address=wsteth_cs,
                fund_reth_collateral_wei=200_000_000_000_000_000,
                probe_size_reth_wei=_PROBE_SIZE_WEI,
                bribe_wei=_BRIBE_WEI,
                inventory_reth_wei=200_000_000_000_000_000,
                inventory_refill_cost_bps=5,
                low_base_fee_wei=10_000_000,
                normal_base_fee_wei=100_000_000,
                high_base_fee_wei=2_000_000_000,
                auto_bracket_crossover=True,
                rust_arbiter_verify=True,
                rust_bridge=bad_bridge,
            )
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


def _build_sample_lifecycle_model() -> OpportunityLifecycleModel:
    """Build a deterministic sealed lifecycle model with realistic fast vs slow decay.

    - ``EKUBO_ETH_RETH_POOL_ID`` (fast tier): 41 contiguous blocks where blocks 0..39 have
      positive net spread and block 40 drops -> lag-1 net survival is ``39/40 = 9750 bps``
      (non-trivial ``win_prob_bps=9750``, ``revert_prob_bps=62`` at 2500 bps miss revert share).
    - ``UNIV4_WSTETH_RETH_POOL_ID`` (slow tier): 41 contiguous blocks where every 5th block
      (``idx % 5 == 4``) drops -> lag-2 net survival is ``24/32 = 7500 bps``
      (``win_prob_bps=7500``, ``revert_prob_bps=625``).
    """
    observations: list[PoolBlockObservation] = []
    start_block = 26_715_100
    for idx in range(41):
        blk = start_block + idx
        direct_positive = idx < 40
        observations.append(
            PoolBlockObservation(
                block_number=blk,
                pool_id=EKUBO_ETH_RETH_POOL_ID,
                venue=EKUBO_ETH_RETH_VENUE,
                route_family="direct_single",
                price_wad=1_160_200_000_000_000_000 + (idx % 2) * 10**12,
                liquidity=10**22,
                gross_spread_wei=1_780_000_000_000_000 if direct_positive else -(10**14),
                net_before_bribe_wei=1_760_000_000_000_000 if direct_positive else -2 * 10**14,
            )
        )
        twohop_positive = (idx % 5) != 4
        observations.append(
            PoolBlockObservation(
                block_number=blk,
                pool_id=UNIV4_WSTETH_RETH_POOL_ID,
                venue="wsteth_two_hop:0xf24af07c",
                route_family="wsteth_two_hop",
                price_wad=1_160_110_000_000_000_000 + (idx % 3) * 10**12,
                liquidity=5 * 10**21,
                gross_spread_wei=1_789_000_000_000_000 if twohop_positive else -(10**14),
                net_before_bribe_wei=1_761_000_000_000_000 if twohop_positive else -2 * 10**14,
            )
        )
    model = calibrate_pool_lifecycle(observations, lags=(1, 2, 3, 5), min_samples=10)
    assert verify_lifecycle_model_seal(model.to_dict()) is True
    assert model.pools[EKUBO_ETH_RETH_POOL_ID].lag_metrics[1].survival_net_rate_bps == 9_750
    assert model.pools[UNIV4_WSTETH_RETH_POOL_ID].lag_metrics[2].survival_net_rate_bps == 7_500
    return model


def _wrap_as_sealed_lifecycle_report(model_dict: Mapping[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": LIFECYCLE_REPORT_SCHEMA,
        "chain_id": 1,
        "requests_used": 0,
        "merged_blocks_count": 41,
        "lifecycle_model": dict(model_dict),
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def test_apply_lifecycle_model_to_candidates_and_real_rust_dual_engine_consensus() -> None:
    """Lifecycle calibration helper + real liboasis_core.dylib dual-engine Rust consensus."""
    model = _build_sample_lifecycle_model()
    model_dict = model.to_dict()
    report_dict = _wrap_as_sealed_lifecycle_report(model_dict)
    direct, twohop, inventory = _sample_three_candidates()
    raw_candidates = (direct, twohop, inventory)

    # Identical calibration across OpportunityLifecycleModel, raw model dict, and report wrapper.
    cal_from_obj, meta_obj = apply_lifecycle_model_to_candidates(
        raw_candidates,
        model,
        fast_lag_blocks=1,
        slow_lag_blocks=2,
        revert_share_of_miss_bps=2_500,
    )
    cal_from_dict, meta_dict = apply_lifecycle_model_to_candidates(
        raw_candidates,
        model_dict,
        fast_lag_blocks=1,
        slow_lag_blocks=2,
        revert_share_of_miss_bps=2_500,
    )
    cal_from_report, meta_report = apply_lifecycle_model_to_candidates(
        raw_candidates,
        report_dict,
        fast_lag_blocks=1,
        slow_lag_blocks=2,
        revert_share_of_miss_bps=2_500,
    )
    assert cal_from_obj == cal_from_dict == cal_from_report
    assert meta_obj == meta_dict == meta_report
    _assert_no_floats(meta_obj)

    cal_direct, cal_twohop, cal_inventory = cal_from_obj
    expected_direct = apply_lifecycle_to_candidate(
        direct,
        model.pools[EKUBO_ETH_RETH_POOL_ID],
        expected_inclusion_lag_blocks=1,
        revert_share_of_miss_bps=2_500,
    )
    expected_twohop = apply_lifecycle_to_candidate(
        twohop,
        model.pools[UNIV4_WSTETH_RETH_POOL_ID],
        expected_inclusion_lag_blocks=2,
        revert_share_of_miss_bps=2_500,
    )
    assert cal_direct == expected_direct
    assert cal_direct.win_prob_bps == 9_750
    assert cal_direct.revert_prob_bps == 62
    assert cal_twohop == expected_twohop
    assert cal_twohop.win_prob_bps == 7_500
    assert cal_twohop.revert_prob_bps == 625
    # Uncalibrated light_inventory is cleanly preserved unadjusted and tracked explicitly.
    assert cal_inventory == inventory
    assert cal_inventory.win_prob_bps == 10_000
    assert cal_inventory.revert_prob_bps == 0
    assert meta_obj["model_sha256"] == model.model_sha256
    assert meta_obj["calibrated_route_ids"] == [direct.route_id, twohop.route_id]
    assert meta_obj["uncalibrated_route_ids"] == ["light_inventory"]
    assert meta_obj["shadow_only"] is True
    assert meta_obj["execution_eligible"] is False
    assert meta_obj["release_permitted"] is False
    assert meta_obj["promotion_evaluated"] is False
    assert meta_obj["counts_toward_direct_5bps_gate"] is False

    # Fail-closed validation on tampered/invalid model payloads and parameters.
    with pytest.raises(ValueError, match="seal verification failed"):
        apply_lifecycle_model_to_candidates(
            raw_candidates,
            {**model_dict, "model_sha256": _flip_last_hex_bit(model.model_sha256)},
        )
    with pytest.raises(ValueError, match="missing slow_lag_blocks=7"):
        apply_lifecycle_model_to_candidates(raw_candidates, model_dict, slow_lag_blocks=7)
    with pytest.raises(ValueError, match="duplicate route_id"):
        apply_lifecycle_model_to_candidates((direct, direct), model_dict)
    with pytest.raises(TypeError, match="revert_share_of_miss_bps"):
        apply_lifecycle_model_to_candidates(
            raw_candidates,
            model_dict,
            revert_share_of_miss_bps=True,
        )

    # Real compiled liboasis_core.dylib dual-engine consensus on lifecycle-calibrated candidates!
    bridge = _resolve_compiled_rust_bridge()
    if bridge is None:
        pytest.skip("compiled liboasis_core with oasis_arbitrate_reth_burn_json not available")

    policy = PbsBundlePolicy()
    # Low base fee: raw chooses wsteth_two_hop, calibrated flips to direct_single!
    low_fee = 10_000_000
    raw_low_dec = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:lc:raw:low",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=low_fee,
        candidates=raw_candidates,
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
    )
    assert raw_low_dec.selected is not None
    assert raw_low_dec.selected.candidate.route_family == "wsteth_two_hop"

    for epoch_id, base_fee, expected_family, expected_mode, raw_tx in (
        ("epoch:lc:low", 10_000_000, "direct_single", "atomic_ekubo", _SYNTHETIC_TX_1),
        ("epoch:lc:normal", 100_000_000, "direct_single", "atomic_ekubo", _SYNTHETIC_TX_2),
        ("epoch:lc:high", 2_000_000_000, "light_inventory", "inventory", _SYNTHETIC_TX_3),
    ):
        cal_dec = arbitrate_reth_burn_routes(
            block_number=_BLOCK_NUMBER,
            block_hash=_SYNTHETIC_BLOCK_HASH,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=_PROBE_SIZE_WEI,
            exchange_rate_wad=_EXCHANGE_RATE_WAD,
            base_fee_wei=base_fee,
            candidates=cal_from_obj,
            inventory_reth_wei=2 * _PROBE_SIZE_WEI,
            min_net_profit_wei=1,
            max_bribe_share_bps=policy.max_bribe_share_of_gross_bps,
        )
        assert cal_dec.selected is not None
        assert cal_dec.selected.candidate.route_family == expected_family
        if expected_family == "direct_single":
            assert cal_dec.selected.candidate.win_prob_bps == 9_750
            assert cal_dec.selected.candidate.revert_prob_bps == 62

        # Rust reth_arbiter.rs verifies the EXACT lifecycle-calibrated EV & decision_sha256!
        consensus = verify_decision_with_rust_arbiter(
            cal_dec,
            cal_from_obj,
            bridge,
            inventory_reth_wei=2 * _PROBE_SIZE_WEI,
            min_net_profit_wei=1,
            max_bribe_share_bps=policy.max_bribe_share_of_gross_bps,
        )
        assert consensus["verified"] is True
        assert consensus["python_decision_sha256"] == cal_dec.decision_sha256
        assert consensus["rust_decision_sha256"] == cal_dec.decision_sha256

        sel = select_and_lock_pbs_route(
            cal_dec,
            AntiSelfBidLedger(),
            policy,
            _make_envelope_builder(raw_tx_hex=raw_tx, next_base_fee_wei=base_fee),
            base_fee,
            _TIMESTAMP_S,
            executor_eth_before_wei=0 if expected_mode != "inventory" else None,
            executor_reth_before_wei=0 if expected_mode != "inventory" else None,
            rust_consensus_check=consensus,
        )
        assert sel.admitted is True
        assert sel.ledger_locked is True
        assert sel.executor_mode == expected_mode
        assert verify_selection_seal(sel.to_dict()) is True
        _assert_no_floats(sel.to_dict())

    # Single-candidate isolated calibrated two-hop also hits 100% Python/Rust SHA-256 parity!
    isolated_twohop_dec = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:lc:isolated_twohop",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=low_fee,
        candidates=(cal_twohop,),
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
        min_net_profit_wei=1,
        max_bribe_share_bps=policy.max_bribe_share_of_gross_bps,
    )
    assert isolated_twohop_dec.selected is not None
    assert isolated_twohop_dec.selected.candidate.win_prob_bps == 7_500
    assert isolated_twohop_dec.selected.candidate.revert_prob_bps == 625
    iso_consensus = verify_decision_with_rust_arbiter(
        isolated_twohop_dec,
        (cal_twohop,),
        bridge,
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
        min_net_profit_wei=1,
        max_bribe_share_bps=policy.max_bribe_share_of_gross_bps,
    )
    assert iso_consensus["verified"] is True
    assert iso_consensus["rust_decision_sha256"] == isolated_twohop_dec.decision_sha256


def test_lifecycle_model_json_and_cli_flags_fail_closed_before_anvil_startup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Tampered/missing/symlinked/unauthorized --lifecycle-model-json fails before Anvil starts."""
    parser = build_arg_parser()
    args_default = parser.parse_args(["--out", str(tmp_path / "out.json")])
    assert args_default.lifecycle_model_json is None
    assert args_default.fast_inclusion_lag_blocks == DEFAULT_FAST_INCLUSION_LAG_BLOCKS
    assert args_default.slow_inclusion_lag_blocks == DEFAULT_SLOW_INCLUSION_LAG_BLOCKS
    assert args_default.revert_share_of_miss_bps == DEFAULT_REVERT_SHARE_OF_MISS_BPS
    assert args_default.verify_both_atomic_paths is False

    model = _build_sample_lifecycle_model()
    model_dict = model.to_dict()
    report_dict = _wrap_as_sealed_lifecycle_report(model_dict)

    model_path = tmp_path / "lifecycle_model.json"
    model_path.write_bytes(canonical_json(model_dict))
    report_path = tmp_path / "lifecycle_report.json"
    report_path.write_bytes(canonical_json(report_dict))

    args_custom = parser.parse_args(
        [
            "--lifecycle-model-json",
            str(report_path),
            "--fast-inclusion-lag-blocks",
            "1",
            "--slow-inclusion-lag-blocks",
            "3",
            "--revert-share-of-miss-bps",
            "3000",
            "--verify-both-atomic-paths",
            "--out",
            str(tmp_path / "out.json"),
        ]
    )
    assert args_custom.lifecycle_model_json == report_path
    assert args_custom.fast_inclusion_lag_blocks == 1
    assert args_custom.slow_inclusion_lag_blocks == 3
    assert args_custom.revert_share_of_miss_bps == 3000
    assert args_custom.verify_both_atomic_paths is True

    # Both sealed model JSON and sealed report JSON load and produce identical verified dicts.
    loaded_model = load_and_verify_lifecycle_model_json(model_path)
    loaded_report = load_and_verify_lifecycle_model_json(report_path)
    assert loaded_model == loaded_report
    assert loaded_model["schema"] == LIFECYCLE_MODEL_SCHEMA
    assert loaded_model["model_sha256"] == model.model_sha256

    # Guard: Anvil Child process must NEVER be launched for any invalid lifecycle input!
    def _forbid_anvil(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Anvil must never be spawned when validation fails")

    monkeypatch.setattr(commands, "Child", _forbid_anvil)

    # 1. Missing file.
    missing_path = tmp_path / "does_not_exist.json"
    # 2. Direct symlinked file.
    symlink_file = tmp_path / "symlink_model.json"
    symlink_file.symlink_to(model_path)
    # 3. File inside symlinked ancestor directory.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    inner_model = real_dir / "model.json"
    inner_model.write_bytes(canonical_json(model_dict))
    symlink_dir = tmp_path / "sym_dir"
    symlink_dir.symlink_to(real_dir)
    via_symlink_dir = symlink_dir / "model.json"
    # 4. Tampered model_sha256.
    tampered_model_path = tmp_path / "tampered_model.json"
    tampered_model_path.write_bytes(
        canonical_json({**model_dict, "model_sha256": _flip_last_hex_bit(model.model_sha256)})
    )
    # 5. Tampered report_sha256.
    tampered_report_path = tmp_path / "tampered_report.json"
    tampered_report_path.write_bytes(
        canonical_json(
            {**report_dict, "report_sha256": _flip_last_hex_bit(report_dict["report_sha256"])}
        )
    )
    # 6. Float injected into JSON.
    float_path = tmp_path / "float_model.json"
    float_path.write_text(
        json.dumps({**model_dict, "min_samples": 10.5}),
        encoding="utf-8",
    )
    # 7. Duplicate JSON keys.
    dup_key_path = tmp_path / "dup_key.json"
    dup_key_path.write_text('{"schema":"oasis.opportunity-lifecycle-model.v1","schema":"dup"}')
    # 8. Unauthorized execution_eligible=True re-sealed in report.
    unauth_body = {
        k: v for k, v in report_dict.items() if k not in ("report_sha256", "execution_eligible")
    }
    unauth_body["execution_eligible"] = True
    unauth_report_path = tmp_path / "unauth_report.json"
    unauth_report_path.write_bytes(
        canonical_json({**unauth_body, "report_sha256": sha256_hex(canonical_json(unauth_body))})
    )
    # 9. Wrong chain_id re-sealed in report.
    bad_chain_body = {
        k: v for k, v in report_dict.items() if k not in ("report_sha256", "chain_id")
    }
    bad_chain_body["chain_id"] = 8453
    bad_chain_path = tmp_path / "bad_chain_report.json"
    bad_chain_path.write_bytes(
        canonical_json(
            {**bad_chain_body, "report_sha256": sha256_hex(canonical_json(bad_chain_body))}
        )
    )
    # 10. Unsupported schema.
    bad_schema_path = tmp_path / "bad_schema.json"
    bad_schema_path.write_bytes(canonical_json({"schema": "oasis.unknown.v1"}))

    for bad_path in (
        missing_path,
        symlink_file,
        via_symlink_dir,
        tampered_model_path,
        tampered_report_path,
        float_path,
        dup_key_path,
        unauth_report_path,
        bad_chain_path,
        bad_schema_path,
    ):
        with pytest.raises(ValueError):
            run_reth_dynamic_pbs_drill(
                out_path=tmp_path / "should_not_exist.json",
                lifecycle_model_json=bad_path,
            )

    # 11. Missing required lag fails closed before Anvil startup.
    with pytest.raises(ValueError, match="missing slow_lag_blocks=9"):
        run_reth_dynamic_pbs_drill(
            out_path=tmp_path / "should_not_exist.json",
            lifecycle_model_json=model_path,
            slow_inclusion_lag_blocks=9,
        )

    # 12. Oversized file rejected via bounded read before Anvil startup.
    monkeypatch.setattr("oasis_agent.fastpath.reth_arbiter_pbs.MAX_LIFECYCLE_MODEL_BYTES", 64)
    with pytest.raises(ValueError, match="exceeds 64 bytes"):
        run_reth_dynamic_pbs_drill(
            out_path=tmp_path / "should_not_exist.json",
            lifecycle_model_json=model_path,
        )

    # 13. Non-strict types on new flags rejected fail-closed.
    with pytest.raises(TypeError, match="verify_both_atomic_paths"):
        validate_dynamic_drill_params(
            anvil_backend="local",
            hardfork="osaka",
            fork_url="https://eth.drpc.org",
            fork_block=1,
            fund_reth_collateral_wei=0,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_PROBE_SIZE_WEI,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=100_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=True,
            verify_both_atomic_paths=1,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="revert_share_of_miss_bps"):
        validate_dynamic_drill_params(
            anvil_backend="local",
            hardfork="osaka",
            fork_url="https://eth.drpc.org",
            fork_block=1,
            fund_reth_collateral_wei=0,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=_PROBE_SIZE_WEI,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=100_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=True,
            revert_share_of_miss_bps=10_001,
        )
    assert not (tmp_path / "should_not_exist.json").exists()


@pytest.mark.skipif(
    not _has_local_anvil_and_dynamic_artifacts(),
    reason="requires local `anvil` binary and compiled OasisAtomicRethBurnExecutor + mocks",
)
def test_run_dynamic_pbs_drill_on_w3_offline_osaka_anvil_lifecycle_rust_and_dual_atomic(
    tmp_path: Path,
) -> None:
    """Offline Osaka Anvil E2E with --rust-arbiter-verify, --lifecycle-model-json, and
    --verify-both-atomic-paths proving 4/4 consensus, dual atomic execution, and backward compat.
    """
    bridge = _resolve_compiled_rust_bridge()
    if bridge is None:
        pytest.skip("compiled liboasis_core with oasis_arbitrate_reth_burn_json not available")

    model = _build_sample_lifecycle_model()
    report_wrapper_path = tmp_path / "sealed_lifecycle_report.json"
    report_wrapper_path.write_bytes(
        canonical_json(_wrap_as_sealed_lifecycle_report(model.to_dict()))
    )

    artifacts_dir = _resolve_artifacts_dir()
    proc, rpc_url = _start_offline_osaka_anvil()
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not w3.is_connected():
            time.sleep(0.05)
        assert w3.is_connected()

        deployer = Account.create()
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [deployer.address, hex(500 * 10**18)]
        )

        reth_impl = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            _EXCHANGE_RATE_WAD,
        )
        wsteth_impl = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockWstETH.json",
        )
        reth_cs = Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS)
        wsteth_cs = Web3.to_checksum_address(WSTETH_ADDRESS)
        w3.provider.make_request(
            RPCEndpoint("anvil_setCode"),
            [reth_cs, "0x" + bytes(w3.eth.get_code(reth_impl.address)).hex()],
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setCode"),
            [wsteth_cs, "0x" + bytes(w3.eth.get_code(wsteth_impl.address)).hex()],
        )
        mock_reth = w3.eth.contract(address=reth_cs, abi=reth_impl.abi)
        mock_wsteth = w3.eth.contract(address=wsteth_cs, abi=wsteth_impl.abi)
        _send_call(w3, deployer, mock_reth.functions.setExchangeRateWad(_EXCHANGE_RATE_WAD))

        mock_ekubo = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            reth_cs,
            1_160_200_000_000_000_000,
        )
        _send_call(
            w3,
            deployer,
            mock_ekubo.functions.setTwoHopToken(wsteth_cs, 1_220_000_000_000_000_000),
        )
        v4_manager = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "PoolManager.sol/PoolManager.json",
            deployer.address,
        )
        v4_helper = _deploy_contract(
            w3,
            deployer,
            artifacts_dir,
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            reth_cs,
        )
        twohop_pool_key = (
            wsteth_cs,
            reth_cs,
            100,
            1,
            "0x0000000000000000000000000000000000000000",
        )
        _send_call(
            w3,
            deployer,
            v4_manager.functions.initialize(
                twohop_pool_key,
                81_251_299_587_635_446_393_474_000_000,
            ),
        )
        _send_call(w3, deployer, mock_wsteth.functions.mint(v4_helper.address, 400 * 10**18))
        _send_call(w3, deployer, mock_reth.functions.mint(v4_helper.address, 400 * 10**18))
        _send_call(w3, deployer, mock_wsteth.functions.mint(mock_ekubo.address, 200 * 10**18))
        _send_call(w3, deployer, mock_reth.functions.mint(mock_ekubo.address, 200 * 10**18))
        _send_call(
            w3,
            deployer,
            v4_helper.functions.addLiquidity(
                twohop_pool_key,
                (0, 1000, 5_000 * 10**18, b"\x00" * 32),
            ),
        )
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [reth_cs, hex(1)])

        # ------------------------------------------------------------------
        # Case 1: Full Wave 36 combined drill:
        # --rust-arbiter-verify + --lifecycle-model-json + --verify-both-atomic-paths
        # Lifecycle calibration flips regime_low_base_fee from wsteth_two_hop -> atomic_ekubo,
        # so natural regimes execute ['atomic_ekubo', 'atomic_ekubo', 'inventory'] and the
        # 4th isolated scenario executes atomic_wsteth_two_hop with 4/4 Rust consensus!
        # ------------------------------------------------------------------
        report_full = run_dynamic_pbs_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            fund_reth_collateral_wei=200_000_000_000_000_000,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=200_000_000_000_000_000,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=100_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=True,
            rust_arbiter_verify=True,
            rust_bridge=bridge,
            lifecycle_model_json=report_wrapper_path,
            fast_inclusion_lag_blocks=1,
            slow_inclusion_lag_blocks=2,
            revert_share_of_miss_bps=2_500,
            verify_both_atomic_paths=True,
        )

        assert report_full["all_scenarios_passed"] is True
        assert report_full["all_invariants_passed"] is True
        assert report_full["self_bid_collisions_admitted"] == 0
        assert report_full["self_bid_collisions_prevented"] == 5

        summary_full = report_full["summary"]
        assert summary_full["selected_executor_modes"] == [
            "atomic_ekubo",
            "atomic_ekubo",
            "inventory",
            "atomic_wsteth_two_hop",
        ]
        assert summary_full["dynamic_regime_switching_verified"] is True
        assert summary_full["both_atomic_paths_executed_onchain"] is True
        assert summary_full["both_atomic_paths_selected_naturally"] is False
        assert summary_full["inventory_regime_validated"] is True
        assert summary_full["all_competing_routes_blocked"] is True

        # Lifecycle calibration summary verification.
        lc_sum = summary_full["lifecycle_calibration"]
        assert lc_sum["enabled"] is True
        assert lc_sum["model_sha256"] == model.model_sha256
        assert lc_sum["fast_lag_blocks"] == 1
        assert lc_sum["slow_lag_blocks"] == 2
        assert lc_sum["revert_share_of_miss_bps"] == 2_500
        assert lc_sum["scenarios_calibrated"] == 4
        assert lc_sum["raw_vs_calibrated_winner_flips"] == 1
        assert lc_sum["uncalibrated_route_ids"] == ["light_inventory"]
        assert lc_sum["shadow_only"] is True
        assert lc_sum["execution_eligible"] is False
        assert lc_sum["release_permitted"] is False
        assert lc_sum["promotion_evaluated"] is False
        assert lc_sum["counts_toward_direct_5bps_gate"] is False

        # Dual-engine Rust consensus verified ALL 4 scenarios!
        assert summary_full["rust_dual_engine_consensus_passed"] is True
        rc_sum = summary_full["rust_dual_engine_consensus"]
        assert rc_sum["enabled"] is True
        assert rc_sum["scenarios_verified"] == 4
        assert rc_sum["all_sha256_matched"] is True
        assert type(rc_sum["median_rust_arbiter_us"]) is int

        # Secondary atomic verification summary + per-path verified gas.
        sec_ver = summary_full["secondary_atomic_verification"]
        assert sec_ver["needed"] is True
        assert sec_ver["already_covered_naturally"] is False
        assert sec_ver["missing_natural_modes"] == ["atomic_wsteth_two_hop"]
        assert sec_ver["executed_mode"] == "atomic_wsteth_two_hop"
        assert sec_ver["scenario"] == "regime_explicit_secondary_atomic"
        assert sec_ver["explicit_route_isolation"] is True
        assert sec_ver["natural_regime_winner"] is False
        assert sec_ver["live_quote_executable_positive_spread"] is True
        assert sec_ver["passed"] is True

        gas_map = summary_full["executed_atomic_gas_used"]
        assert type(gas_map["atomic_ekubo"]) is int and gas_map["atomic_ekubo"] > 0
        assert (
            type(gas_map["atomic_wsteth_two_hop"]) is int and gas_map["atomic_wsteth_two_hop"] > 0
        )

        # Inspect 4th isolated scenario in detail.
        sec_scen = report_full["scenarios"]["regime_explicit_secondary_atomic"]
        assert sec_scen["passed"] is True
        assert sec_scen["explicit_route_isolation"] is True
        assert sec_scen["natural_regime_winner"] is False
        assert sec_scen["collateral_epoch_id"].endswith(":regime_explicit_secondary_atomic")
        assert sec_scen["pbs_selection"]["executor_mode"] == "atomic_wsteth_two_hop"
        assert sec_scen["pbs_selection_seal_verified"] is True
        assert verify_selection_seal(sec_scen["pbs_selection"]) is True
        assert sec_scen["pbs_selection"]["rust_consensus"]["verified"] is True
        assert (
            sec_scen["pbs_selection"]["rust_consensus"]["rust_decision_sha256"]
            == sec_scen["arbiter_decision"]["decision_sha256"]
        )
        assert sec_scen["arbiter_decision"]["selected"]["candidate"]["win_prob_bps"] == 7_500
        assert sec_scen["arbiter_decision"]["selected"]["candidate"]["revert_prob_bps"] == 625
        # Uses exact real live quote without fabrication!
        assert (
            sec_scen["arbiter_decision"]["selected"]["candidate"]["eth_in_wei"]
            == report_full["live_quotes_and_crossovers"]["wsteth_two_hop_quote"]["eth_in_wei"]
        )
        assert sec_scen["execution"]["executed_on_fork"] is True
        assert sec_scen["execution"]["status"] == 1
        assert sec_scen["execution"]["zero_wei_residuals"] is True
        assert sec_scen["execution"]["wsteth_conservation_verified"] is True
        assert sec_scen["execution"]["single_burn_verified"] is True
        assert sec_scen["competing_route_checks"][0]["reason"] == SUBMISSION_LOCKED_REASON
        assert sec_scen["competing_route_checks"][0]["competing_executor_mode"] == "atomic_ekubo"

        _assert_no_floats(report_full)
        body_full = {k: v for k, v in report_full.items() if k != "report_sha256"}
        assert report_full["report_sha256"] == sha256_hex(canonical_json(body_full))

        # ------------------------------------------------------------------
        # Case 2: Both atomic paths already executed naturally + --verify-both-atomic-paths:
        # Records needed=False, already_covered_naturally=True and keeps 3 scenarios!
        # ------------------------------------------------------------------
        report_natural = run_dynamic_pbs_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            fund_reth_collateral_wei=200_000_000_000_000_000,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=200_000_000_000_000_000,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=100_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=True,
            rust_arbiter_verify=True,
            rust_bridge=bridge,
            verify_both_atomic_paths=True,
        )
        assert report_natural["all_invariants_passed"] is True
        assert list(report_natural["scenarios"].keys()) == [
            "regime_low_base_fee",
            "regime_normal_base_fee",
            "regime_high_base_fee_inventory",
        ]
        sum_nat = report_natural["summary"]
        assert "lifecycle_calibration" not in sum_nat
        assert sum_nat["both_atomic_paths_selected_naturally"] is True
        assert sum_nat["both_atomic_paths_executed_onchain"] is True
        assert sum_nat["secondary_atomic_verification"] == {
            "needed": False,
            "already_covered_naturally": True,
        }
        assert type(sum_nat["executed_atomic_gas_used"]["atomic_ekubo"]) is int
        assert type(sum_nat["executed_atomic_gas_used"]["atomic_wsteth_two_hop"]) is int
        assert sum_nat["rust_dual_engine_consensus"]["scenarios_verified"] == 3
        _assert_no_floats(report_natural)

        # ------------------------------------------------------------------
        # Case 3: Wave 33 mainnet block 26,735,502 dominance condition (Ekubo quote beats
        # wstETH 2-hop even at 0.01 Gwei):
        # 3a. Backward-compatible omission of both flags -> exact Wave 31/33 keys only.
        # 3b. With --verify-both-atomic-paths -> runs 4th scenario for atomic_wsteth_two_hop.
        # ------------------------------------------------------------------
        _send_call(
            w3,
            deployer,
            mock_ekubo.functions.setRethPriceWad(1_158_000_000_000_000_000),
        )
        report_compat = run_dynamic_pbs_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            fund_reth_collateral_wei=200_000_000_000_000_000,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=200_000_000_000_000_000,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=100_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=True,
        )
        assert report_compat["all_invariants_passed"] is True
        sum_compat = report_compat["summary"]
        assert sum_compat["selected_executor_modes"] == [
            "atomic_ekubo",
            "atomic_ekubo",
            "inventory",
        ]
        assert sum_compat["both_atomic_paths_executed_onchain"] is False
        assert "secondary_atomic_verification" not in sum_compat
        assert "executed_atomic_gas_used" not in sum_compat
        assert "both_atomic_paths_selected_naturally" not in sum_compat
        assert "lifecycle_calibration" not in sum_compat
        assert "rust_dual_engine_consensus" not in sum_compat

        report_dual = run_dynamic_pbs_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            fund_reth_collateral_wei=200_000_000_000_000_000,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=200_000_000_000_000_000,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=100_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=True,
            rust_arbiter_verify=True,
            rust_bridge=bridge,
            verify_both_atomic_paths=True,
        )
        assert report_dual["all_invariants_passed"] is True
        sum_dual = report_dual["summary"]
        assert sum_dual["both_atomic_paths_selected_naturally"] is False
        assert sum_dual["both_atomic_paths_executed_onchain"] is True
        assert sum_dual["secondary_atomic_verification"]["executed_mode"] == "atomic_wsteth_two_hop"
        assert sum_dual["rust_dual_engine_consensus"]["scenarios_verified"] == 4
        assert sum_dual["rust_dual_engine_consensus"]["all_sha256_matched"] is True
        assert "lifecycle_calibration" not in sum_dual
        _assert_no_floats(report_dual)

        # ------------------------------------------------------------------
        # Case 4: Symmetric secondary atomic verification (wstETH 2-hop wins both low and
        # normal regimes -> missing atomic_ekubo runs in 4th isolated scenario) + negative
        # live spread check (proving zero quote fabrication when spread <= 0).
        # ------------------------------------------------------------------
        _send_call(
            w3,
            deployer,
            mock_ekubo.functions.setRethPriceWad(1_161_000_000_000_000_000),
        )
        report_sec_ekubo = run_dynamic_pbs_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            fund_reth_collateral_wei=200_000_000_000_000_000,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=200_000_000_000_000_000,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=20_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=False,
            rust_arbiter_verify=True,
            rust_bridge=bridge,
            verify_both_atomic_paths=True,
        )
        assert report_sec_ekubo["all_invariants_passed"] is True
        sum_ek = report_sec_ekubo["summary"]
        assert sum_ek["selected_executor_modes"] == [
            "atomic_wsteth_two_hop",
            "atomic_wsteth_two_hop",
            "inventory",
            "atomic_ekubo",
        ]
        assert sum_ek["both_atomic_paths_selected_naturally"] is False
        assert sum_ek["both_atomic_paths_executed_onchain"] is True
        assert sum_ek["secondary_atomic_verification"]["executed_mode"] == "atomic_ekubo"
        assert sum_ek["secondary_atomic_verification"]["passed"] is True
        assert sum_ek["rust_dual_engine_consensus"]["scenarios_verified"] == 4
        assert type(sum_ek["executed_atomic_gas_used"]["atomic_ekubo"]) is int
        assert type(sum_ek["executed_atomic_gas_used"]["atomic_wsteth_two_hop"]) is int
        _assert_no_floats(report_sec_ekubo)

        # Negative spread on direct Ekubo (1.20 > 1.178 exchange rate): MUST NOT fabricate quote!
        _send_call(
            w3,
            deployer,
            mock_ekubo.functions.setRethPriceWad(1_200_000_000_000_000_000),
        )
        report_neg_spread = run_dynamic_pbs_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            hardfork="osaka",
            artifacts_dir=artifacts_dir,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            fund_reth_collateral_wei=200_000_000_000_000_000,
            probe_size_reth_wei=_PROBE_SIZE_WEI,
            bribe_wei=_BRIBE_WEI,
            inventory_reth_wei=200_000_000_000_000_000,
            inventory_refill_cost_bps=5,
            low_base_fee_wei=10_000_000,
            normal_base_fee_wei=20_000_000,
            high_base_fee_wei=2_000_000_000,
            auto_bracket_crossover=False,
            verify_both_atomic_paths=True,
        )
        assert "regime_explicit_secondary_atomic" not in report_neg_spread["scenarios"]
        sum_neg = report_neg_spread["summary"]
        assert sum_neg["both_atomic_paths_selected_naturally"] is False
        assert sum_neg["both_atomic_paths_executed_onchain"] is False
        assert sum_neg["executed_atomic_gas_used"]["atomic_ekubo"] is None
        assert type(sum_neg["executed_atomic_gas_used"]["atomic_wsteth_two_hop"]) is int
        assert (
            sum_neg["secondary_atomic_verification"]["skipped_reason"]
            == "live_quote_not_executable_positive_spread"
        )
        assert (
            sum_neg["secondary_atomic_verification"]["live_quote_executable_positive_spread"]
            is False
        )
        assert sum_neg["secondary_atomic_verification"]["passed"] is False
        _assert_no_floats(report_neg_spread)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


class _MockRustJointVerdictBridge:
    """Deterministic mock Rust slim-verdict bridge returning a caller-supplied payload."""

    def __init__(self, response: Any) -> None:
        self._response = response
        self.calls: int = 0

    def evaluate_reth_joint_block_verdict(self, request: Mapping[str, Any]) -> dict[str, Any]:
        del request
        self.calls += 1
        return copy.deepcopy(self._response)


def _make_matching_joint_verdict(
    decision: RethBurnArbitrationDecision,
) -> dict[str, Any]:
    """Construct a canonical matching `oasis.rust-reth-joint-block-verdict.v1` dict."""
    winner: dict[str, Any] | None = None
    if decision.selected is not None:
        sel = decision.selected
        winner = {
            "route_family": sel.candidate.route_family,
            "route_id": sel.candidate.route_id,
            "venue": sel.candidate.venue,
            "path_tier": sel.candidate.path_tier,
            "gross_profit_wei": sel.gross_spread_wei,
            "gas_cost_wei": sel.gas_cost_wei,
            "expected_net_profit_wei": sel.ev_floor_wei,
            "max_bid_capacity_wei": sel.max_bid_capacity_wei,
            "policy_max_bribe_wei": sel.policy_max_bribe_wei,
            "estimated_gas": sel.candidate.gas_used,
            "is_eligible": sel.eligible,
            "lifecycle_calibrated": False,
        }
    return {
        "schema": RUST_JOINT_VERDICT_ENGINE_SCHEMA,
        "chain_id": 1,
        "block_number": decision.block_number,
        "base_fee_wei": decision.base_fee_wei,
        "probe_size_reth_wei": decision.reth_burn_wei,
        "decision_sha256": decision.decision_sha256,
        "has_winner": decision.has_eligible_route,
        "winner": winner,
        "winning_quote": {
            "direct_best_pool_id": EKUBO_ETH_RETH_POOL_ID.lower(),
            "direct_best_eth_in_wei": 116_600_000_000_000_000,
            "direct_pools_quoted": 1,
            "two_hop_probe_eth_in_wei": 116_450_000_000_000_000,
            "two_hop_probe_wsteth_wei": 100_000_000_000_000_000,
            "two_hop_rungs_quoted": 7,
            "eth_redeemed_wei": decision.eth_redeemed_wei,
        },
        "stress_verdicts": [],
        "crossovers": [
            {
                "family_a": "direct_single",
                "family_b": "light_inventory",
                "crossover_base_fee_wei": {"numerator": 450_000_000, "denominator": 1},
            }
        ],
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _build_real_joint_block_case(
    *,
    base_fee_wei: int,
    inventory_reth_wei: int,
    epoch_id: str,
) -> tuple[RethBurnArbitrationDecision, dict[str, Any]]:
    """Build a real Ethereum mainnet-calibrated joint-block request + matching Python decision."""
    block_number = 26_734_269
    block_hash = f"0x{block_number:064x}"
    rate_wad = 1_178_627_113_708_307_255
    probe_size = _PROBE_SIZE_WEI

    ekubo_tick = -151_500
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(ekubo_tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(ekubo_tick + 1)
    mid = (lo + hi) // 2
    ekubo_raw = (1 << 94) | (mid >> 34)
    ekubo_fixed = ekubo_to_fixed_x128(ekubo_raw)

    c1_tick = -1_525
    c1_sqrt = (sqrt_price_at_tick(c1_tick) + sqrt_price_at_tick(c1_tick + 1)) // 2
    c1_proto = 4_097_000
    e8_tick = -1_520
    e8_sqrt = (sqrt_price_at_tick(e8_tick) + sqrt_price_at_tick(e8_tick + 1)) // 2
    e8_proto = 102_425

    direct_pools: tuple[dict[str, Any], ...] = (
        {
            "pool_id": EKUBO_ETH_RETH_POOL_ID,
            "venue": EKUBO_ETH_RETH_VENUE,
            "protocol": "ekubo",
            "address": EKUBO_CORE,
            "orientation": "eth_reth",
            "tick_spacing": DEFAULT_VENUE_TICK_SPACINGS[EKUBO_ETH_RETH_VENUE],
            "fee_u64": EKUBO_ETH_RETH_FEE_U64,
            "tick": ekubo_tick,
            "liquidity": 50_000_000_000_000_000_000_000,
            "sqrt_ratio_raw": ekubo_raw,
            "fixed_sqrt_ratio_x128": ekubo_fixed,
            "usable": True,
            "status": "ok",
        },
        {
            "pool_id": UNIV4_C1ACF514_POOL_ID,
            "venue": joint_shadow.UNIV4_DIRECT_C1ACF514_VENUE,
            "protocol": "univ4",
            "address": UNIV4_STATE_VIEW,
            "orientation": "eth_reth",
            "tick_spacing": joint_shadow.UNIV4_DIRECT_C1ACF514_TICK_SPACING,
            "lp_fee_pips": joint_shadow.UNIV4_DIRECT_C1ACF514_LP_FEE,
            "fee_pips": joint_shadow.UNIV4_DIRECT_C1ACF514_LP_FEE,
            "protocol_fee": c1_proto,
            "swap_fee_pips": calculate_univ4_swap_fee(
                joint_shadow.UNIV4_DIRECT_C1ACF514_LP_FEE, c1_proto, zero_for_one=True
            ),
            "tick": c1_tick,
            "liquidity": 25_000_000_000_000_000_000_000,
            "sqrt_price_x96": c1_sqrt,
            "usable": True,
            "status": "ok",
        },
        {
            "pool_id": UNIV4_E8CD99D0_POOL_ID,
            "venue": joint_shadow.UNIV4_DIRECT_E8CD99D0_VENUE,
            "protocol": "univ4",
            "address": UNIV4_STATE_VIEW,
            "orientation": "eth_reth",
            "tick_spacing": joint_shadow.UNIV4_DIRECT_E8CD99D0_TICK_SPACING,
            "lp_fee_pips": joint_shadow.UNIV4_DIRECT_E8CD99D0_LP_FEE,
            "fee_pips": joint_shadow.UNIV4_DIRECT_E8CD99D0_LP_FEE,
            "protocol_fee": e8_proto,
            "swap_fee_pips": calculate_univ4_swap_fee(
                joint_shadow.UNIV4_DIRECT_E8CD99D0_LP_FEE, e8_proto, zero_for_one=True
            ),
            "tick": e8_tick,
            "liquidity": 60_000_000_000_000_000_000_000,
            "sqrt_price_x96": e8_sqrt,
            "usable": True,
            "status": "ok",
        },
    )

    wsteth_ekubo: dict[str, Any] = {
        "pool_id": q2.EKUBO_ETH_WSTETH_POOL_ID,
        "venue": q2.EKUBO_ETH_WSTETH_VENUE,
        "protocol": "ekubo",
        "address": EKUBO_CORE,
        "orientation": "eth_wsteth",
        "token0": ZERO_ADDRESS,
        "token1": WSTETH_TOKEN,
        "pool_config": q2.EKUBO_ETH_WSTETH_POOL_CONFIG,
        "tick_spacing": q2.EKUBO_ETH_WSTETH_TICK_SPACING,
        "fee_u64": q2.EKUBO_ETH_WSTETH_FEE_U64,
        "sqrt_ratio_raw": 37_507_896_968_367_369_079_062_658_470,
        "fixed_sqrt_ratio_x128": 304_098_396_362_563_123_369_168_418_422_101_377_024,
        "tick": -224_849,
        "liquidity": 1_280_718_491_661_846_044_347_444,
        "usable": True,
        "status": "ok",
    }
    prim_proto = 102_425
    sec_proto = 1_638_800
    wsteth_v4: tuple[dict[str, Any], ...] = (
        {
            "pool_id": q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
            "venue": q2.UNIV4_WSTETH_RETH_SECONDARY_VENUE,
            "protocol": "univ4",
            "address": UNIV4_POOL_MANAGER,
            "orientation": "wsteth_reth",
            "currency0": WSTETH_TOKEN,
            "currency1": RETH_TOKEN,
            "token0": WSTETH_TOKEN,
            "token1": RETH_TOKEN,
            "hooks": ZERO_ADDRESS,
            "lp_fee_pips": q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
            "fee_pips": q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
            "protocol_fee": sec_proto,
            "swap_fee_pips": calculate_univ4_swap_fee(
                q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE, sec_proto, zero_for_one=True
            ),
            "tick_spacing": q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
            "sqrt_price_x96": 82_381_538_302_586_703_777_898_095_756,
            "tick": 780,
            "liquidity": 6_439_470_205_406_877_788_495,
            "usable": True,
            "status": "ok",
        },
        {
            "pool_id": q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
            "venue": q2.UNIV4_WSTETH_RETH_PRIMARY_VENUE,
            "protocol": "univ4",
            "address": UNIV4_POOL_MANAGER,
            "orientation": "wsteth_reth",
            "currency0": WSTETH_TOKEN,
            "currency1": RETH_TOKEN,
            "token0": WSTETH_TOKEN,
            "token1": RETH_TOKEN,
            "hooks": ZERO_ADDRESS,
            "lp_fee_pips": q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
            "fee_pips": q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
            "protocol_fee": prim_proto,
            "swap_fee_pips": calculate_univ4_swap_fee(
                q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, prim_proto, zero_for_one=True
            ),
            "tick_spacing": q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
            "sqrt_price_x96": 82_344_928_861_601_755_522_932_526_453,
            "tick": 771,
            "liquidity": 22_736_421_999_769_337_835_184,
            "usable": True,
            "status": "ok",
        },
    )

    direct_quotes = joint_shadow.quote_direct_pools_single_tick(direct_pools, probe_size)
    plan = q2.wsteth_two_hop_ladder_plan(probe_size, STANDARD_SIZES_WEI, max_ticks_per_pool=4)
    wsteth_ladder = q2.build_wsteth_two_hop_ladder(
        wsteth_ekubo,
        wsteth_v4,
        plan,
        exchange_rate_wad=rate_wad,
        gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
        base_fee_wei=base_fee_wei,
    )
    candidates = joint_shadow.build_block_route_candidates(
        direct_quotes=direct_quotes,
        wsteth_ladder=wsteth_ladder,
        probe_size_reth_wei=probe_size,
        inventory_reth_wei=inventory_reth_wei,
        inventory_refill_cost_bps=5,
    )
    decision = arbitrate_reth_burn_routes(
        block_number=block_number,
        block_hash=block_hash,
        collateral_epoch_id=epoch_id,
        reth_burn_wei=probe_size,
        exchange_rate_wad=rate_wad,
        base_fee_wei=base_fee_wei,
        candidates=candidates,
        inventory_reth_wei=inventory_reth_wei,
        min_net_profit_wei=DEFAULT_MIN_NET_PROFIT_WEI,
        max_bribe_share_bps=DEFAULT_MAX_BRIBE_SHARE_BPS,
    )

    joint_req: dict[str, Any] = {
        "block_number": block_number,
        "block_hash": block_hash,
        "collateral_epoch_id": epoch_id,
        "probe_size_reth_wei": probe_size,
        "exchange_rate_wad": rate_wad,
        "base_fee_wei": base_fee_wei,
        "inventory_reth_wei": inventory_reth_wei,
        "inventory_refill_cost_bps": 5,
        "min_net_profit_wei": DEFAULT_MIN_NET_PROFIT_WEI,
        "max_bribe_share_bps": DEFAULT_MAX_BRIBE_SHARE_BPS,
        "stress_base_fees_wei": [50_000_000, 2_000_000_000],
        "include_crossovers": True,
        "direct_pools": [joint_shadow._rust_cl_depth_pool_input(p) for p in direct_pools],
        "wsteth_two_hop": {
            "ekubo_pool": joint_shadow._rust_ekubo_pool_input(wsteth_ekubo),
            "v4_pools": [joint_shadow._rust_univ4_pool_input(p) for p in wsteth_v4],
            "reth_out_sizes_wei": list(STANDARD_SIZES_WEI),
            "max_ticks": 4,
            "exchange_rate_wad": rate_wad,
            "gas_used": DEFAULT_WSTETH_TWO_HOP_GAS,
            "base_fee_wei": base_fee_wei,
            "atomic_gas_used": DEFAULT_WSTETH_TWO_HOP_GAS,
            "competitor_gas_used": DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
        },
    }
    return decision, joint_req


def test_rust_joint_verdict_consensus_real_compiled_e2e_and_select_and_lock() -> None:
    """Real compiled liboasis_core slim-verdict consensus gates PBS selection & packed inventory."""
    bridge = _resolve_compiled_rust_bridge()
    if bridge is None or bridge._eval_reth_joint_block_verdict_fn is None:
        pytest.skip(
            "compiled liboasis_core with oasis_evaluate_reth_joint_block_verdict_json unavailable"
        )
    assert isinstance(bridge, RustJointVerdictBridge)

    policy = PbsBundlePolicy()

    # 1. Low base fee (1.671 Mwei) -> real Rust slim-verdict exact parity + PBS lock.
    dec_low, req_low = _build_real_joint_block_case(
        base_fee_wei=1_671_000,
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
        epoch_id="epoch:joint-verdict:low",
    )
    assert dec_low.has_eligible_route is True
    assert dec_low.selected is not None
    consensus_low = verify_decision_with_rust_joint_verdict(
        dec_low,
        joint_block_request=req_low,
        rust_bridge=bridge,
    )
    assert set(consensus_low.keys()) == {
        "verified",
        "engine_schema",
        "python_decision_sha256",
        "rust_decision_sha256",
        "rust_verdict_us",
        "winning_quote",
        "crossovers",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
    assert consensus_low["verified"] is True
    assert consensus_low["engine_schema"] == RUST_JOINT_VERDICT_ENGINE_SCHEMA
    assert consensus_low["python_decision_sha256"] == dec_low.decision_sha256
    assert consensus_low["rust_decision_sha256"] == dec_low.decision_sha256
    assert type(consensus_low["rust_verdict_us"]) is int and consensus_low["rust_verdict_us"] >= 0
    assert consensus_low["winning_quote"]["eth_redeemed_wei"] == dec_low.eth_redeemed_wei
    assert isinstance(consensus_low["crossovers"], list)
    assert consensus_low["execution_eligible"] is False
    assert consensus_low["release_permitted"] is False
    assert consensus_low["promotion_evaluated"] is False
    assert consensus_low["counts_toward_direct_5bps_gate"] is False
    _assert_no_floats(consensus_low)

    # Gate select_and_lock_pbs_route directly via (rust_joint_verdict_bridge, request).
    mode_low = map_route_to_pbs_executor_mode(
        dec_low.selected.candidate.route_family,
        dec_low.selected.candidate.venue,
    )
    ledger_direct = AntiSelfBidLedger()
    sel_direct = select_and_lock_pbs_route(
        dec_low,
        ledger_direct,
        policy,
        _make_envelope_builder(raw_tx_hex=_SYNTHETIC_TX_1, next_base_fee_wei=1_671_000),
        1_671_000,
        _TIMESTAMP_S,
        executor_eth_before_wei=0 if mode_low != "inventory" else None,
        executor_reth_before_wei=0 if mode_low != "inventory" else None,
        executor_wsteth_before_wei=0 if mode_low == "atomic_wsteth_two_hop" else None,
        rust_joint_verdict_bridge=bridge,
        rust_joint_block_request=req_low,
    )
    assert sel_direct.admitted is True
    assert sel_direct.ledger_locked is True
    assert sel_direct.rust_consensus is not None
    assert sel_direct.rust_consensus["engine_schema"] == RUST_JOINT_VERDICT_ENGINE_SCHEMA
    assert sel_direct.rust_consensus["rust_decision_sha256"] == dec_low.decision_sha256
    sel_direct_dict = sel_direct.to_dict()
    assert verify_selection_seal(sel_direct_dict) is True
    _assert_no_floats(sel_direct_dict)
    assert (
        _SYNTHETIC_TX_1[2:].lower().encode("ascii") not in canonical_json(sel_direct_dict).lower()
    )

    # Pre-verified slim-verdict consensus also accepted via rust_consensus_check=.
    sel_preverified = select_and_lock_pbs_route(
        dec_low,
        AntiSelfBidLedger(),
        policy,
        _make_envelope_builder(raw_tx_hex=_SYNTHETIC_TX_1, next_base_fee_wei=1_671_000),
        1_671_000,
        _TIMESTAMP_S,
        executor_eth_before_wei=0 if mode_low != "inventory" else None,
        executor_reth_before_wei=0 if mode_low != "inventory" else None,
        executor_wsteth_before_wei=0 if mode_low == "atomic_wsteth_two_hop" else None,
        rust_consensus_check=consensus_low,
    )
    assert sel_preverified.admitted is True
    assert sel_preverified.rust_consensus == consensus_low
    assert verify_selection_seal(sel_preverified.to_dict()) is True

    # 2. High base fee (2 Gwei) w/ inventory -> light_inventory + packed inventory PBS envelope.
    dec_inv, req_inv = _build_real_joint_block_case(
        base_fee_wei=2_000_000_000,
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
        epoch_id="epoch:joint-verdict:high-inventory",
    )
    assert dec_inv.has_eligible_route is True
    assert dec_inv.selected is not None
    assert dec_inv.selected.candidate.route_family == "light_inventory"

    packed_intent = InventoryBurnPackedIntent(
        deadline=_TIMESTAMP_S + 24,
        reth_burn_amount_wei=_PROBE_SIZE_WEI,
        min_eth_out_wei=117_000_000_000_000_000,
        bribe_wei=min(_BRIBE_WEI, dec_inv.selected.policy_max_bribe_wei),
        min_net_eth_after_bribe_wei=116_000_000_000_000_000,
    )
    packed_env = build_inventory_packed_bundle_envelope(
        packed_intent,
        raw_txs=(_SYNTHETIC_TX_3,),
        target_block=dec_inv.block_number + 1,
        state_block_number=dec_inv.block_number,
        min_timestamp=_TIMESTAMP_S,
        max_timestamp=_TIMESTAMP_S + 24,
        expected_gross_wei=dec_inv.selected.gross_spread_wei,
        max_fee_per_gas_wei=(2_000_000_000 * 11_250) // 10_000,
        policy=policy,
    )
    ledger_inv = AntiSelfBidLedger()
    sel_inv = select_and_lock_pbs_route(
        dec_inv,
        ledger_inv,
        policy,
        packed_env,
        2_000_000_000,
        _TIMESTAMP_S,
        rust_joint_verdict_bridge=bridge,
        rust_joint_block_request=req_inv,
    )
    assert sel_inv.admitted is True
    assert sel_inv.ledger_locked is True
    assert sel_inv.executor_mode == "inventory"
    assert sel_inv.rust_consensus is not None
    assert sel_inv.rust_consensus["engine_schema"] == RUST_JOINT_VERDICT_ENGINE_SCHEMA
    assert verify_selection_seal(sel_inv.to_dict()) is True

    # 3. No-eligible-route (100 Gwei, 0 inventory) -> exact Rust has_winner=False consensus.
    dec_none, req_none = _build_real_joint_block_case(
        base_fee_wei=100_000_000_000,
        inventory_reth_wei=0,
        epoch_id="epoch:joint-verdict:none",
    )
    assert dec_none.has_eligible_route is False
    assert dec_none.selected is None
    ledger_none = AntiSelfBidLedger()
    sel_none = select_and_lock_pbs_route(
        dec_none,
        ledger_none,
        policy,
        _make_envelope_builder(raw_tx_hex=_SYNTHETIC_TX_2, next_base_fee_wei=100_000_000_000),
        100_000_000_000,
        _TIMESTAMP_S,
        rust_joint_verdict_bridge=bridge,
        rust_joint_block_request=req_none,
    )
    assert sel_none.admitted is False
    assert sel_none.ledger_locked is False
    assert sel_none.rejection_reasons == ("no_eligible_route",)
    assert sel_none.rust_consensus is not None
    assert sel_none.rust_consensus["verified"] is True
    assert sel_none.rust_consensus["rust_decision_sha256"] == dec_none.decision_sha256
    assert verify_selection_seal(sel_none.to_dict()) is True
    assert ledger_none.summary()["active_reservations"] == 0


def test_rust_joint_verdict_mismatch_fail_closed_leaves_ledger_untouched() -> None:
    """Any slim-verdict divergence raises DualEngineArbitrationMismatchError pre-lock."""
    direct, twohop, inventory = _sample_three_candidates()
    candidates = (direct, twohop, inventory)
    policy = PbsBundlePolicy()
    base_fee = 200_000_000
    decision = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:joint-mismatch",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=base_fee,
        candidates=candidates,
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
    )
    base_verdict = _make_matching_joint_verdict(decision)
    dummy_req: dict[str, Any] = {"block_number": _BLOCK_NUMBER}

    # Sanity check: exact matching mock verdict succeeds.
    ok_consensus = verify_decision_with_rust_joint_verdict(
        decision,
        joint_block_request=dummy_req,
        rust_bridge=_MockRustJointVerdictBridge(base_verdict),
    )
    assert ok_consensus["verified"] is True
    assert ok_consensus["engine_schema"] == RUST_JOINT_VERDICT_ENGINE_SCHEMA

    # Build exhaustive adversarial mismatch cases.
    mismatch_cases: list[tuple[str, Any, str]] = []

    def _case(label: str, mutator: Any, pattern: str) -> None:
        bad = copy.deepcopy(base_verdict)
        mutator(bad)
        mismatch_cases.append((label, bad, pattern))

    mismatch_cases.append(("non_mapping", ["bad"], "non-mapping"))
    _case("schema", lambda d: d.__setitem__("schema", "oasis.wrong.v1"), "schema")
    _case("chain_id", lambda d: d.__setitem__("chain_id", 8453), "chain_id")
    _case(
        "block_number", lambda d: d.__setitem__("block_number", _BLOCK_NUMBER + 1), "block_number"
    )
    _case("base_fee_wei", lambda d: d.__setitem__("base_fee_wei", base_fee + 1), "base_fee_wei")
    _case(
        "probe_size",
        lambda d: d.__setitem__("probe_size_reth_wei", _PROBE_SIZE_WEI + 1),
        "probe_size_reth_wei",
    )
    _case(
        "sha256_bit_flip",
        lambda d: d.__setitem__("decision_sha256", _flip_last_hex_bit(decision.decision_sha256)),
        "decision_sha256",
    )
    _case("has_winner_false", lambda d: d.__setitem__("has_winner", False), "has_winner")
    _case("winner_none", lambda d: d.__setitem__("winner", None), "winner")
    _case(
        "winner_route_family",
        lambda d: d["winner"].__setitem__("route_family", "wsteth_two_hop"),
        "route_family",
    )
    _case(
        "winner_route_id",
        lambda d: d["winner"].__setitem__("route_id", "other_route"),
        "route_id",
    )
    _case("winner_venue", lambda d: d["winner"].__setitem__("venue", "other_venue"), "venue")
    _case("winner_path_tier", lambda d: d["winner"].__setitem__("path_tier", "slow"), "path_tier")
    _case(
        "winner_gross_1wei",
        lambda d: d["winner"].__setitem__("gross_profit_wei", d["winner"]["gross_profit_wei"] - 1),
        "gross_profit_wei",
    )
    _case(
        "winner_gross_bool",
        lambda d: d["winner"].__setitem__("gross_profit_wei", True),
        "gross_profit_wei",
    )
    _case(
        "winner_gas_cost",
        lambda d: d["winner"].__setitem__("gas_cost_wei", d["winner"]["gas_cost_wei"] + 1),
        "gas_cost_wei",
    )
    _case(
        "winner_net_1wei",
        lambda d: d["winner"].__setitem__(
            "expected_net_profit_wei", d["winner"]["expected_net_profit_wei"] - 1
        ),
        "expected_net_profit_wei",
    )
    _case(
        "winner_max_bid_1wei",
        lambda d: d["winner"].__setitem__(
            "max_bid_capacity_wei", d["winner"]["max_bid_capacity_wei"] + 1
        ),
        "max_bid_capacity_wei",
    )
    _case(
        "winner_policy_bribe_1wei",
        lambda d: d["winner"].__setitem__(
            "policy_max_bribe_wei", d["winner"]["policy_max_bribe_wei"] + 1
        ),
        "policy_max_bribe_wei",
    )
    _case(
        "winner_estimated_gas",
        lambda d: d["winner"].__setitem__("estimated_gas", d["winner"]["estimated_gas"] + 1),
        "estimated_gas",
    )
    _case(
        "winner_is_eligible_false",
        lambda d: d["winner"].__setitem__("is_eligible", False),
        "is_eligible",
    )
    _case(
        "winner_extra_key",
        lambda d: d["winner"].__setitem__("unexpected", 1),
        "winner key mismatch",
    )
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        _case(f"top_{flag}", lambda d, f=flag: d.__setitem__(f, True), flag)
    _case(
        "nested_authority",
        lambda d: d["stress_verdicts"].append({"execution_eligible": True}),
        "execution_eligible",
    )
    _case(
        "float_in_winner",
        lambda d: d["winner"].__setitem__("gross_profit_wei", 1.5),
        "pure-integer",
    )
    _case(
        "float_in_stress",
        lambda d: d["stress_verdicts"].append({"latency_ms": 0.09}),
        "pure-integer",
    )
    _case(
        "eth_redeemed_mismatch",
        lambda d: d["winning_quote"].__setitem__(
            "eth_redeemed_wei", d["winning_quote"]["eth_redeemed_wei"] - 1
        ),
        "eth_redeemed_wei",
    )
    _case(
        "crossover_zero_denom",
        lambda d: d["crossovers"][0]["crossover_base_fee_wei"].__setitem__("denominator", 0),
        "denominator",
    )

    for label, bad_verdict, expected_pattern in mismatch_cases:
        ledger = AntiSelfBidLedger()
        builder_called = False

        def _guarded_builder(_d: dict[str, Any], _m: str) -> PbsBundleEnvelope:
            nonlocal builder_called
            builder_called = True
            raise RuntimeError("envelope_builder must never run on slim-verdict mismatch")

        with pytest.raises(DualEngineArbitrationMismatchError, match=expected_pattern):
            select_and_lock_pbs_route(
                decision,
                ledger,
                policy,
                _guarded_builder,
                base_fee,
                _TIMESTAMP_S,
                rust_joint_verdict_bridge=_MockRustJointVerdictBridge(bad_verdict),
                rust_joint_block_request=dummy_req,
            )
        assert builder_called is False, f"{label} unexpectedly invoked envelope_builder"
        summary = ledger.summary()
        assert summary["active_reservations"] == 0, f"{label} mutated ledger reservations"
        assert summary["locked_count"] == 0, f"{label} locked ledger"
        assert summary["admitted_count"] == 0, f"{label} admitted ledger entry"

    # Tampered Python decision seal fails BEFORE invoking the Rust slim-verdict bridge.
    tampered_dec = replace(decision, decision_sha256=_flip_last_hex_bit(decision.decision_sha256))
    mock_uncalled = _MockRustJointVerdictBridge(base_verdict)
    with pytest.raises(ValueError, match="decision seal"):
        verify_decision_with_rust_joint_verdict(
            tampered_dec,
            joint_block_request=dummy_req,
            rust_bridge=mock_uncalled,
        )
    assert mock_uncalled.calls == 0

    # Float in joint_block_request fails BEFORE invoking the Rust slim-verdict bridge.
    with pytest.raises(TypeError, match="float"):
        verify_decision_with_rust_joint_verdict(
            decision,
            joint_block_request={"base_fee_gwei": 0.2},
            rust_bridge=mock_uncalled,
        )
    assert mock_uncalled.calls == 0

    # Half-provided or mutually exclusive consensus kwargs fail closed pre-lock.
    for extra_kwargs in (
        {"rust_joint_verdict_bridge": mock_uncalled},
        {"rust_joint_block_request": dummy_req},
        {
            "rust_consensus_check": ok_consensus,
            "rust_joint_verdict_bridge": mock_uncalled,
            "rust_joint_block_request": dummy_req,
        },
    ):
        ledger = AntiSelfBidLedger()
        with pytest.raises(ValueError):
            select_and_lock_pbs_route(
                decision,
                ledger,
                policy,
                _make_envelope_builder(raw_tx_hex=_SYNTHETIC_TX_1, next_base_fee_wei=base_fee),
                base_fee,
                _TIMESTAMP_S,
                **extra_kwargs,
            )
        assert ledger.summary()["active_reservations"] == 0
    assert mock_uncalled.calls == 0


def test_verify_selection_seal_rejects_tampered_rust_joint_verdict_consensus() -> None:
    """verify_selection_seal fails closed on un-resealed & re-sealed slim-verdict forgeries."""
    direct, twohop, inventory = _sample_three_candidates()
    candidates = (direct, twohop, inventory)
    policy = PbsBundlePolicy()
    base_fee = 200_000_000
    decision = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:joint-seal",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=base_fee,
        candidates=candidates,
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
    )
    consensus = verify_decision_with_rust_joint_verdict(
        decision,
        joint_block_request={"block_number": _BLOCK_NUMBER},
        rust_bridge=_MockRustJointVerdictBridge(_make_matching_joint_verdict(decision)),
    )
    sel = select_and_lock_pbs_route(
        decision,
        AntiSelfBidLedger(),
        policy,
        _make_envelope_builder(raw_tx_hex=_SYNTHETIC_TX_2, next_base_fee_wei=base_fee),
        base_fee,
        _TIMESTAMP_S,
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
        rust_consensus_check=consensus,
    )
    good = sel.to_dict()
    assert verify_selection_seal(good) is True

    # Un-resealed mutation fails seal check.
    mutated = copy.deepcopy(good)
    mutated["rust_consensus"]["rust_verdict_us"] += 1
    assert verify_selection_seal(mutated) is False

    mutated_wq = copy.deepcopy(good)
    mutated_wq["rust_consensus"]["winning_quote"]["eth_redeemed_wei"] += 1
    assert verify_selection_seal(mutated_wq) is False

    # Re-sealed forgeries with invalid slim-verdict fields MUST fail closed.
    bad_wq_half_null = {
        **consensus["winning_quote"],
        "two_hop_probe_eth_in_wei": None,
    }
    bad_xover_dup = [
        consensus["crossovers"][0],
        consensus["crossovers"][0],
    ]
    forged_values: tuple[Any, ...] = (
        {**consensus, "verified": False},
        {**consensus, "rust_decision_sha256": _flip_last_hex_bit(decision.decision_sha256)},
        {**consensus, "python_decision_sha256": _flip_last_hex_bit(decision.decision_sha256)},
        {**consensus, "rust_verdict_us": -1},
        {**consensus, "rust_verdict_us": True},
        {**consensus, "rust_verdict_us": 0.5},
        {**consensus, "execution_eligible": True},
        {**consensus, "release_permitted": True},
        {**consensus, "promotion_evaluated": True},
        {**consensus, "counts_toward_direct_5bps_gate": True},
        {**consensus, "winning_quote": bad_wq_half_null},
        {**consensus, "crossovers": bad_xover_dup},
        {**consensus, "rust_arbiter_us": 5},
    )
    for forged_rc in forged_values:
        forged_payload = _reseal_selection_dict({**good, "rust_consensus": forged_rc})
        assert verify_selection_seal(forged_payload) is False


_DIRECT_EKUBO_PACKED_POOL_CONFIG = (
    "0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8"
)
_SAMPLE_SQRT_RATIO_LIMIT = int("0x00000000400065a8177fae27", 16)


def _build_packed_intent_for_decision(
    decision: RethBurnArbitrationDecision,
    *,
    deadline: int = _TIMESTAMP_S + 24,
    bribe_override: int | None = None,
    minipool: str | None = None,
    minipools: tuple[str, ...] = (),
) -> PackedBurnIntent:
    assert decision.selected is not None
    winner = decision.selected
    family = winner.candidate.route_family
    bribe = (
        min(_BRIBE_WEI, winner.policy_max_bribe_wei) if bribe_override is None else bribe_override
    )
    if family == "light_inventory":
        return InventoryBurnPackedIntent(
            deadline=deadline,
            reth_burn_amount_wei=decision.reth_burn_wei,
            min_eth_out_wei=decision.eth_redeemed_wei,
            bribe_wei=bribe,
            min_net_eth_after_bribe_wei=max(1, decision.eth_redeemed_wei - bribe),
            minipool=minipool,
            minipools=minipools,
        )
    if family == "direct_single":
        return AtomicEkuboBurnPackedIntent(
            pool_config=_DIRECT_EKUBO_PACKED_POOL_CONFIG,
            abs_swap_amount_wei=decision.reth_burn_wei,
            sqrt_ratio_limit=_SAMPLE_SQRT_RATIO_LIMIT,
            bribe_wei=bribe,
            min_reth_out_wei=decision.reth_burn_wei,
            deadline=deadline,
            min_net_eth_after_bribe_wei=1,
            skip_ahead=0,
            minipools=minipools,
        )
    if family == "wsteth_two_hop":
        return AtomicWstethTwoHopBurnPackedIntent(
            ekubo_pool_config=DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
            univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
            univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
            reth_out_wei=decision.reth_burn_wei,
            ekubo_sqrt_ratio_limit=_SAMPLE_SQRT_RATIO_LIMIT,
            bribe_wei=bribe,
            max_eth_owed_wei=winner.candidate.eth_in_wei,
            min_reth_out_wei=decision.reth_burn_wei,
            deadline=deadline,
            univ4_sqrt_price_limit_x96=ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MIN_SQRT_PRICE_X96 + 1,
            min_net_eth_after_bribe_wei=1,
            ekubo_skip_ahead=0,
            intermediate_token=WSTETH_ADDRESS,
            minipools=minipools,
            reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        )
    raise AssertionError(f"unexpected route_family {family!r}")


def test_build_packed_bundle_envelope_for_decision_all_3_routes_and_fail_closed_guards() -> None:
    """Unified 3-route packed dispatch covers 68B/100B inventory, 100B Ekubo, 164B 2-hop."""
    assert (
        frozenset({"inventory", "atomic_ekubo", "atomic_wsteth_two_hop"})
        == PACKED_SUPPORTED_EXECUTOR_MODES
    )
    direct, twohop, inventory = _sample_three_candidates()
    candidates = (direct, twohop, inventory)
    policy = PbsBundlePolicy()

    regime_specs = (
        ("low-2hop", 10_000_000, "wsteth_two_hop", "atomic_wsteth_two_hop"),
        ("normal-ekubo", 500_000_000, "direct_single", "atomic_ekubo"),
        ("high-inventory", 2_000_000_000, "light_inventory", "inventory"),
    )
    decisions: dict[str, RethBurnArbitrationDecision] = {}
    intents: dict[str, PackedBurnIntent] = {}

    for label, base_fee, expected_family, expected_mode in regime_specs:
        dec = arbitrate_reth_burn_routes(
            block_number=_BLOCK_NUMBER,
            block_hash=_SYNTHETIC_BLOCK_HASH,
            collateral_epoch_id=f"epoch:packed:{label}",
            reth_burn_wei=_PROBE_SIZE_WEI,
            exchange_rate_wad=_EXCHANGE_RATE_WAD,
            base_fee_wei=base_fee,
            candidates=candidates,
            inventory_reth_wei=2 * _PROBE_SIZE_WEI,
        )
        assert dec.has_eligible_route is True
        assert dec.selected is not None
        assert dec.selected.candidate.route_family == expected_family
        intent = _build_packed_intent_for_decision(dec)
        decisions[expected_mode] = dec
        intents[expected_mode] = intent

        # Verify canonical packed calldata size & selector per executor family.
        if isinstance(intent, InventoryBurnPackedIntent):
            cd_0d = encode_inventory_burn_packed_calldata(intent)
            assert len(cd_0d) == INVENTORY_PACKED_0D_CALLDATA_BYTES == 68
            assert cd_0d[:4] == INVENTORY_PACKED_0D_SELECTOR
            intent_1d = _build_packed_intent_for_decision(
                dec,
                minipool="0x000000000000000000000000000000000000bEEF",
            )
            assert isinstance(intent_1d, InventoryBurnPackedIntent)
            cd_1d = encode_inventory_burn_packed_calldata(intent_1d)
            assert len(cd_1d) == INVENTORY_PACKED_1D_CALLDATA_BYTES == 100
            assert cd_1d[:4] == INVENTORY_PACKED_1D_SELECTOR
        elif isinstance(intent, AtomicEkuboBurnPackedIntent):
            cd_ek = encode_atomic_ekubo_burn_packed_calldata(intent)
            assert len(cd_ek) == ATOMIC_EKUBO_PACKED_CALLDATA_BYTES == 100
            assert cd_ek[:4] == ATOMIC_EKUBO_PACKED_SELECTOR
        else:
            cd_2h = encode_atomic_wsteth_two_hop_packed_calldata(intent)
            assert len(cd_2h) == ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES == 164
            assert cd_2h[:4] == ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR

        # Exact-boundary available_collateral_eth_wei == eth_redeemed_wei MUST pass.
        env = build_packed_bundle_envelope_for_decision(
            dec,
            intent,
            raw_txs=(_SYNTHETIC_TX_1,),
            min_timestamp=_TIMESTAMP_S,
            max_timestamp=_TIMESTAMP_S + 24,
            max_fee_per_gas_wei=(base_fee * 11_250) // 10_000,
            policy=policy,
            simulation_method="eth_callBundle",
            available_collateral_eth_wei=dec.eth_redeemed_wei,
        )
        assert env.executor_mode == expected_mode
        assert env.state_block_number == dec.block_number
        assert env.target_block == dec.block_number + 1
        assert env.expected_bribe_wei == intent.bribe_wei
        assert env.expected_gross_wei == dec.selected.gross_spread_wei
        assert env.reverting_tx_hashes == ()
        assert env.shadow_only is True
        assert env.execution_eligible is False
        assert env.release_permitted is False

    # 1. Fail-closed on unsupported route families (direct_split and direct_single UniV4).
    split_cand = RethBurnRouteCandidate(
        route_id="direct_split:ekubo+univ4",
        route_family="direct_split",
        path_tier="fast",
        venue="direct_split:ekubo+univ4",
        pool_ids=(EKUBO_ETH_RETH_POOL_ID, UNIV4_C1ACF514_POOL_ID),
        reth_burn_wei=_PROBE_SIZE_WEI,
        eth_in_wei=115_900_000_000_000_000,
        gas_used=265_000,
        bribe_wei=_BRIBE_WEI,
    )
    univ4_cand = RethBurnRouteCandidate(
        route_id="direct_single:univ4_c1acf514",
        route_family="direct_single",
        path_tier="fast",
        venue="univ4_c1acf514",
        pool_ids=(UNIV4_C1ACF514_POOL_ID,),
        reth_burn_wei=_PROBE_SIZE_WEI,
        eth_in_wei=115_900_000_000_000_000,
        gas_used=207_000,
        bribe_wei=_BRIBE_WEI,
    )
    for unsupported_cand in (split_cand, univ4_cand):
        dec_unsup = arbitrate_reth_burn_routes(
            block_number=_BLOCK_NUMBER,
            block_hash=_SYNTHETIC_BLOCK_HASH,
            collateral_epoch_id="epoch:unsupported",
            reth_burn_wei=_PROBE_SIZE_WEI,
            exchange_rate_wad=_EXCHANGE_RATE_WAD,
            base_fee_wei=100_000_000,
            candidates=(unsupported_cand,),
        )
        with pytest.raises(ValueError, match="unsupported route family / executor mode"):
            build_packed_bundle_envelope_for_decision(
                dec_unsup,
                intents["atomic_ekubo"],
                raw_txs=(_SYNTHETIC_TX_1,),
                min_timestamp=_TIMESTAMP_S,
                max_timestamp=_TIMESTAMP_S + 24,
                max_fee_per_gas_wei=112_500_000,
                policy=policy,
            )

    # 2. Fail-closed on every cross-route intent class mismatch.
    for mode, dec in decisions.items():
        for wrong_mode, wrong_intent in intents.items():
            if wrong_mode == mode:
                continue
            with pytest.raises(ValueError, match="mismatched packed intent"):
                build_packed_bundle_envelope_for_decision(
                    dec,
                    wrong_intent,
                    raw_txs=(_SYNTHETIC_TX_1,),
                    min_timestamp=_TIMESTAMP_S,
                    max_timestamp=_TIMESTAMP_S + 24,
                    max_fee_per_gas_wei=2_250_000_000,
                    policy=policy,
                )

    # 3. Fail-closed on mismatched amounts, bribe > policy_max_bribe, and expired intent deadline.
    dec_inv = decisions["inventory"]
    dec_ek = decisions["atomic_ekubo"]
    dec_2h = decisions["atomic_wsteth_two_hop"]
    assert dec_inv.selected is not None
    assert dec_ek.selected is not None
    assert dec_2h.selected is not None

    bad_intent_cases: list[tuple[RethBurnArbitrationDecision, PackedBurnIntent, str]] = [
        (
            dec_inv,
            replace(
                intents["inventory"],  # type: ignore[arg-type]
                reth_burn_amount_wei=_PROBE_SIZE_WEI - 1,
            ),
            "reth_burn_amount_wei",
        ),
        (
            dec_inv,
            replace(
                intents["inventory"],  # type: ignore[arg-type]
                min_eth_out_wei=dec_inv.eth_redeemed_wei + 1,
            ),
            "min_eth_out_wei",
        ),
        (
            dec_inv,
            replace(
                intents["inventory"],  # type: ignore[arg-type]
                bribe_wei=dec_inv.selected.policy_max_bribe_wei + 1,
            ),
            "policy_max_bribe_wei",
        ),
        (
            dec_ek,
            replace(
                intents["atomic_ekubo"],  # type: ignore[arg-type]
                abs_swap_amount_wei=_PROBE_SIZE_WEI + 1,
            ),
            "abs_swap_amount_wei",
        ),
        (
            dec_ek,
            replace(
                intents["atomic_ekubo"],  # type: ignore[arg-type]
                min_reth_out_wei=_PROBE_SIZE_WEI + 1,
            ),
            "min_reth_out_wei",
        ),
        (
            dec_ek,
            replace(
                intents["atomic_ekubo"],  # type: ignore[arg-type]
                bribe_wei=dec_ek.selected.policy_max_bribe_wei + 1,
            ),
            "policy_max_bribe_wei",
        ),
        (
            dec_ek,
            replace(
                intents["atomic_ekubo"],  # type: ignore[arg-type]
                min_net_eth_after_bribe_wei=dec_ek.selected.gross_spread_wei,
            ),
            "gross_spread_wei",
        ),
        (
            dec_2h,
            replace(
                intents["atomic_wsteth_two_hop"],  # type: ignore[arg-type]
                reth_out_wei=_PROBE_SIZE_WEI - 1,
            ),
            "reth_out_wei",
        ),
        (
            dec_2h,
            replace(
                intents["atomic_wsteth_two_hop"],  # type: ignore[arg-type]
                max_eth_owed_wei=dec_2h.selected.candidate.eth_in_wei - 1,
            ),
            "max_eth_owed_wei",
        ),
        (
            dec_2h,
            replace(
                intents["atomic_wsteth_two_hop"],  # type: ignore[arg-type]
                bribe_wei=dec_2h.selected.policy_max_bribe_wei + 1,
            ),
            "policy_max_bribe_wei",
        ),
        (
            dec_2h,
            replace(
                intents["atomic_wsteth_two_hop"],  # type: ignore[arg-type]
                deadline=_TIMESTAMP_S - 1,
            ),
            "precedes min_timestamp",
        ),
    ]
    for dec_case, bad_intent, pattern in bad_intent_cases:
        with pytest.raises(ValueError, match=pattern):
            build_packed_bundle_envelope_for_decision(
                dec_case,
                bad_intent,
                raw_txs=(_SYNTHETIC_TX_1,),
                min_timestamp=_TIMESTAMP_S,
                max_timestamp=_TIMESTAMP_S + 24,
                max_fee_per_gas_wei=2_250_000_000,
                policy=policy,
            )

    # 4. Fail-closed on InsufficientBurnCollateralError (including 1-wei dust block!).
    for dust_avail in (0, 1, dec_ek.eth_redeemed_wei - 1):
        with pytest.raises(InsufficientBurnCollateralError) as exc_info:
            build_packed_bundle_envelope_for_decision(
                dec_ek,
                intents["atomic_ekubo"],
                raw_txs=(_SYNTHETIC_TX_1,),
                min_timestamp=_TIMESTAMP_S,
                max_timestamp=_TIMESTAMP_S + 24,
                max_fee_per_gas_wei=600_000_000,
                policy=policy,
                available_collateral_eth_wei=dust_avail,
            )
        assert isinstance(exc_info.value, ValueError)
        assert exc_info.value.required_eth_wei == dec_ek.eth_redeemed_wei
        assert exc_info.value.available_collateral_eth_wei == dust_avail

    # 5. Forbidden submission methods, non-authority flags, tampered seal, and non-int collateral.
    for forbidden_method in sorted(FORBIDDEN_SUBMISSION_METHODS):
        with pytest.raises(ValueError, match="forbidden"):
            build_packed_bundle_envelope_for_decision(
                dec_ek,
                intents["atomic_ekubo"],
                raw_txs=(_SYNTHETIC_TX_1,),
                min_timestamp=_TIMESTAMP_S,
                max_timestamp=_TIMESTAMP_S + 24,
                max_fee_per_gas_wei=600_000_000,
                policy=policy,
                simulation_method=forbidden_method,  # type: ignore[arg-type]
            )
    for bad_collat in (True, 1.5, "100"):
        with pytest.raises(TypeError):
            build_packed_bundle_envelope_for_decision(
                dec_ek,
                intents["atomic_ekubo"],
                raw_txs=(_SYNTHETIC_TX_1,),
                min_timestamp=_TIMESTAMP_S,
                max_timestamp=_TIMESTAMP_S + 24,
                max_fee_per_gas_wei=600_000_000,
                policy=policy,
                available_collateral_eth_wei=bad_collat,  # type: ignore[arg-type]
            )
    with pytest.raises(ValueError, match="available_collateral_eth_wei"):
        build_packed_bundle_envelope_for_decision(
            dec_ek,
            intents["atomic_ekubo"],
            raw_txs=(_SYNTHETIC_TX_1,),
            min_timestamp=_TIMESTAMP_S,
            max_timestamp=_TIMESTAMP_S + 24,
            max_fee_per_gas_wei=600_000_000,
            policy=policy,
            available_collateral_eth_wei=-1,
        )
    tampered_ek = replace(dec_ek, decision_sha256=_flip_last_hex_bit(dec_ek.decision_sha256))
    with pytest.raises(ValueError, match="decision seal"):
        build_packed_bundle_envelope_for_decision(
            tampered_ek,
            intents["atomic_ekubo"],
            raw_txs=(_SYNTHETIC_TX_1,),
            min_timestamp=_TIMESTAMP_S,
            max_timestamp=_TIMESTAMP_S + 24,
            max_fee_per_gas_wei=600_000_000,
            policy=policy,
        )


def test_select_and_lock_packed_pbs_route_3_routes_e2e_zero_self_bid_and_guards() -> None:
    """E2E 3-route packed pipeline: 68B inv, 100B Ekubo, 164B 2-hop, 0 self-bids, fail-closed."""
    direct, twohop, inventory = _sample_three_candidates()
    candidates = (direct, twohop, inventory)
    policy = PbsBundlePolicy()
    dummy_req = {"block_number": _BLOCK_NUMBER, "reth_burn_wei": _PROBE_SIZE_WEI}

    regimes = (
        (
            "low-2hop",
            10_000_000,
            "wsteth_two_hop",
            "atomic_wsteth_two_hop",
            _SYNTHETIC_TX_1,
            direct,
        ),
        ("normal-ekubo", 500_000_000, "direct_single", "atomic_ekubo", _SYNTHETIC_TX_2, twohop),
        ("high-inv", 2_000_000_000, "light_inventory", "inventory", _SYNTHETIC_TX_3, direct),
    )
    self_bid_collisions = 0

    for label, base_fee, expected_family, expected_mode, tx_hex, rival_cand in regimes:
        epoch_id = f"epoch:packed-e2e:{label}"
        dec = arbitrate_reth_burn_routes(
            block_number=_BLOCK_NUMBER,
            block_hash=_SYNTHETIC_BLOCK_HASH,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=_PROBE_SIZE_WEI,
            exchange_rate_wad=_EXCHANGE_RATE_WAD,
            base_fee_wei=base_fee,
            candidates=candidates,
            inventory_reth_wei=2 * _PROBE_SIZE_WEI,
        )
        assert dec.selected is not None
        assert dec.selected.candidate.route_family == expected_family

        # 1. Fail-closed on 1-wei dust block BEFORE invoking intent provider or locking ledger.
        ledger_dust = AntiSelfBidLedger()
        provider_calls = 0

        def _guarded_intent_provider(
            _dec_dict: dict[str, Any],
            _mode: PbsExecutorMode,
            _dec: RethBurnArbitrationDecision = dec,
        ) -> PackedBurnIntent:
            nonlocal provider_calls
            provider_calls += 1
            return _build_packed_intent_for_decision(_dec)

        for dust_collateral in (0, 1, dec.eth_redeemed_wei - 1):
            with pytest.raises(InsufficientBurnCollateralError):
                select_and_lock_packed_pbs_route(
                    dec,
                    ledger_dust,
                    policy,
                    _guarded_intent_provider,
                    (tx_hex,),
                    base_fee,
                    _TIMESTAMP_S,
                    available_collateral_eth_wei=dust_collateral,
                    rust_joint_verdict_bridge=_MockRustJointVerdictBridge(
                        _make_matching_joint_verdict(dec)
                    ),
                    rust_joint_block_request=dummy_req,
                )
        assert provider_calls == 0
        assert ledger_dust.summary()["active_reservations"] == 0
        assert ledger_dust.summary()["locked_count"] == 0
        assert ledger_dust.summary()["admitted_count"] == 0

        # 2. Fail-closed on Rust consensus mismatch BEFORE collateral/intent/ledger mutation.
        bad_verdict = copy.deepcopy(_make_matching_joint_verdict(dec))
        bad_verdict["decision_sha256"] = _flip_last_hex_bit(dec.decision_sha256)
        with pytest.raises(DualEngineArbitrationMismatchError):
            select_and_lock_packed_pbs_route(
                dec,
                ledger_dust,
                policy,
                _guarded_intent_provider,
                (tx_hex,),
                base_fee,
                _TIMESTAMP_S,
                available_collateral_eth_wei=dec.eth_redeemed_wei * 2,
                rust_joint_verdict_bridge=_MockRustJointVerdictBridge(bad_verdict),
                rust_joint_block_request=dummy_req,
            )
        assert provider_calls == 0
        assert ledger_dust.summary()["active_reservations"] == 0
        assert ledger_dust.summary()["locked_count"] == 0
        assert ledger_dust.summary()["admitted_count"] == 0

        # 3. Happy path on the SAME clean ledger with exact sufficient collateral & Rust verdict.
        sel = select_and_lock_packed_pbs_route(
            dec,
            ledger_dust,
            policy,
            _guarded_intent_provider,
            lambda _d, _m, _i, _tx=tx_hex: (_tx,),
            base_fee,
            _TIMESTAMP_S,
            executor_eth_before_wei=0 if expected_mode != "inventory" else None,
            executor_reth_before_wei=0 if expected_mode != "inventory" else None,
            executor_wsteth_before_wei=0 if expected_mode == "atomic_wsteth_two_hop" else None,
            available_collateral_eth_wei=dec.eth_redeemed_wei,
            simulation_method="mev_simBundle",
            rust_joint_verdict_bridge=_MockRustJointVerdictBridge(
                _make_matching_joint_verdict(dec)
            ),
            rust_joint_block_request=dummy_req,
        )
        assert provider_calls == 1
        assert sel.admitted is True
        assert sel.ledger_locked is True
        assert sel.executor_mode == expected_mode
        assert sel.selected_route_family == expected_family
        assert sel.shadow_only is True
        assert sel.execution_eligible is False
        assert sel.release_permitted is False
        assert sel.promotion_evaluated is False
        assert sel.counts_toward_direct_5bps_gate is False
        assert sel.rust_consensus is not None
        assert sel.rust_consensus["verified"] is True
        assert sel.rust_consensus["engine_schema"] == RUST_JOINT_VERDICT_ENGINE_SCHEMA
        assert sel.eth_call_bundle is not None and sel.mev_sim_bundle is not None
        sel_dict = sel.to_dict()
        assert verify_selection_seal(sel_dict) is True
        _assert_no_floats(sel_dict)
        assert tx_hex[2:].lower().encode("ascii") not in canonical_json(sel_dict).lower()

        # 4. Prove competing route on same locked epoch is blocked with 0 self-bid collisions.
        rival_dec = arbitrate_reth_burn_routes(
            block_number=_BLOCK_NUMBER,
            block_hash=_SYNTHETIC_BLOCK_HASH,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=_PROBE_SIZE_WEI,
            exchange_rate_wad=_EXCHANGE_RATE_WAD,
            base_fee_wei=base_fee,
            candidates=(rival_cand,),
            inventory_reth_wei=2 * _PROBE_SIZE_WEI,
        )
        block_check = verify_competing_route_blocked(rival_dec, ledger_dust)
        assert block_check.blocked is True
        assert block_check.admitted is False
        assert block_check.reason == SUBMISSION_LOCKED_REASON

        sel_rival = select_and_lock_packed_pbs_route(
            rival_dec,
            ledger_dust,
            policy,
            _build_packed_intent_for_decision(rival_dec),
            (_SYNTHETIC_TX_1,),
            base_fee,
            _TIMESTAMP_S,
            available_collateral_eth_wei=rival_dec.eth_redeemed_wei,
        )
        if sel_rival.admitted:
            self_bid_collisions += 1
        assert sel_rival.admitted is False
        assert sel_rival.ledger_locked is True
        assert sel_rival.rejection_reasons == (SUBMISSION_LOCKED_REASON,)
        assert verify_selection_seal(sel_rival.to_dict()) is True

    assert self_bid_collisions == 0

    # 5. Also verify select_and_lock_pbs_route enforces available_collateral_eth_wei fail-closed.
    dec_direct = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:legacy-dust-guard",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=500_000_000,
        candidates=candidates,
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
    )
    ledger_direct = AntiSelfBidLedger()
    legacy_builder_called = False

    def _never_called(_d: dict[str, Any], _m: str) -> PbsBundleEnvelope:
        nonlocal legacy_builder_called
        legacy_builder_called = True
        raise RuntimeError("must not run on 1-wei dust block")

    with pytest.raises(InsufficientBurnCollateralError):
        select_and_lock_pbs_route(
            dec_direct,
            ledger_direct,
            policy,
            _never_called,
            500_000_000,
            _TIMESTAMP_S,
            available_collateral_eth_wei=1,
        )
    assert legacy_builder_called is False
    assert ledger_direct.summary()["active_reservations"] == 0
    assert ledger_direct.summary()["locked_count"] == 0


def test_select_and_lock_packed_pbs_route_real_rust_joint_verdict_when_available() -> None:
    """When liboasis_core is available, verify real Rust joint verdict + packed 3-route pipeline."""
    bridge = _resolve_compiled_rust_bridge()
    if bridge is None or not hasattr(bridge, "evaluate_reth_joint_block_verdict"):
        pytest.skip("compiled liboasis_core with oasis_evaluate_reth_joint_block_verdict_json")

    policy = PbsBundlePolicy()
    for base_fee, inv_reth, epoch_id in (
        (1_671_000, 0, "epoch:real-rust-packed:low"),
        (2_000_000_000, 2 * _PROBE_SIZE_WEI, "epoch:real-rust-packed:high-inv"),
    ):
        dec, req = _build_real_joint_block_case(
            base_fee_wei=base_fee,
            inventory_reth_wei=inv_reth,
            epoch_id=epoch_id,
        )
        assert dec.has_eligible_route is True
        assert dec.selected is not None
        mode = map_route_to_pbs_executor_mode(
            dec.selected.candidate.route_family,
            dec.selected.candidate.venue,
        )
        if mode not in PACKED_SUPPORTED_EXECUTOR_MODES:
            continue

        # Dust block (1 wei) fails closed with 0 ledger lock even with real Rust consensus passing.
        ledger = AntiSelfBidLedger()
        with pytest.raises(InsufficientBurnCollateralError):
            select_and_lock_packed_pbs_route(
                dec,
                ledger,
                policy,
                _build_packed_intent_for_decision(dec),
                (_SYNTHETIC_TX_1,),
                base_fee,
                _TIMESTAMP_S,
                available_collateral_eth_wei=1,
                rust_joint_verdict_bridge=bridge,
                rust_joint_block_request=req,
            )
        assert ledger.summary()["active_reservations"] == 0

        # Sufficient collateral locks cleanly with verified real Rust slim verdict.
        sel = select_and_lock_packed_pbs_route(
            dec,
            ledger,
            policy,
            _build_packed_intent_for_decision(dec),
            (_SYNTHETIC_TX_2,),
            base_fee,
            _TIMESTAMP_S,
            executor_eth_before_wei=0 if mode != "inventory" else None,
            executor_reth_before_wei=0 if mode != "inventory" else None,
            executor_wsteth_before_wei=0 if mode == "atomic_wsteth_two_hop" else None,
            available_collateral_eth_wei=dec.eth_redeemed_wei,
            rust_joint_verdict_bridge=bridge,
            rust_joint_block_request=req,
        )
        assert sel.admitted is True
        assert sel.ledger_locked is True
        assert sel.rust_consensus is not None
        assert sel.rust_consensus["verified"] is True
        assert sel.rust_consensus["engine_schema"] == RUST_JOINT_VERDICT_ENGINE_SCHEMA
        assert sel.execution_eligible is False
        assert sel.release_permitted is False
        assert sel.counts_toward_direct_5bps_gate is False
        assert verify_selection_seal(sel.to_dict()) is True


def test_select_and_lock_packed_pbs_route_1d_2d_all_3_routes_dust_refusal_and_forged_guards() -> (
    None
):
    """3-route 1d/2d packed dispatch (132B Ekubo 1d, 196B 2-hop 1d, 132B Inventory 2d) + guards."""
    direct, twohop, inventory = _sample_three_candidates()
    candidates = (direct, twohop, inventory)
    policy = PbsBundlePolicy()
    mp0 = "0xCc9EE9483f662091a1de4795249E24aC0aC2630f"
    mp1 = "0x1BeE69b7dFFfA4E2d53C2a2Df135C388AD25dCD2"
    zero_addr = "0x" + "00" * 20

    route_cases: tuple[
        tuple[str, int, str, PbsExecutorMode, tuple[str, ...], bytes, int, RethBurnRouteCandidate],
        ...,
    ] = (
        (
            "low-2hop-1d",
            10_000_000,
            "wsteth_two_hop",
            "atomic_wsteth_two_hop",
            (mp0,),
            ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR,
            ATOMIC_WSTETH_TWO_HOP_PACKED1_CALLDATA_BYTES,
            direct,
        ),
        (
            "normal-ekubo-1d",
            500_000_000,
            "direct_single",
            "atomic_ekubo",
            (mp0,),
            ATOMIC_EKUBO_BURN_PACKED1_SELECTOR,
            ATOMIC_EKUBO_BURN_PACKED1_CALLDATA_BYTES,
            twohop,
        ),
        (
            "high-inventory-2d",
            2_000_000_000,
            "light_inventory",
            "inventory",
            (mp0, mp1),
            INVENTORY_BURN_PACKED2_SELECTOR,
            INVENTORY_BURN_PACKED2_CALLDATA_BYTES,
            direct,
        ),
    )

    dummy_req: dict[str, Any] = {"block_number": _BLOCK_NUMBER, "candidates": []}
    self_bid_collisions = 0

    for (
        label,
        base_fee,
        expected_family,
        expected_mode,
        mps,
        expected_sel,
        expected_cd_len,
        rival_cand,
    ) in route_cases:
        epoch_id = f"epoch:packed-1d-2d:{label}"
        dec = arbitrate_reth_burn_routes(
            block_number=_BLOCK_NUMBER,
            block_hash=_SYNTHETIC_BLOCK_HASH,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=_PROBE_SIZE_WEI,
            exchange_rate_wad=_EXCHANGE_RATE_WAD,
            base_fee_wei=base_fee,
            candidates=candidates,
            inventory_reth_wei=2 * _PROBE_SIZE_WEI,
        )
        assert dec.has_eligible_route is True
        assert dec.selected is not None
        assert dec.selected.candidate.route_family == expected_family

        intent = _build_packed_intent_for_decision(dec, minipools=mps)
        if isinstance(intent, InventoryBurnPackedIntent):
            cd = encode_inventory_burn_packed_calldata(intent)
        elif isinstance(intent, AtomicEkuboBurnPackedIntent):
            cd = encode_atomic_ekubo_burn_packed_calldata(intent)
        else:
            cd = encode_atomic_wsteth_two_hop_packed_calldata(intent)
        assert len(cd) == expected_cd_len
        assert cd[:4] == expected_sel

        # 1. Direct envelope builder works cleanly for 1d/2d intents.
        env = build_packed_bundle_envelope_for_decision(
            dec,
            intent,
            raw_txs=(_SYNTHETIC_TX_1,),
            min_timestamp=_TIMESTAMP_S,
            max_timestamp=_TIMESTAMP_S + 24,
            max_fee_per_gas_wei=(base_fee * 11_250) // 10_000,
            policy=policy,
            simulation_method="eth_callBundle",
            available_collateral_eth_wei=dec.eth_redeemed_wei,
        )
        assert env.executor_mode == expected_mode
        assert env.shadow_only is True
        assert env.execution_eligible is False
        assert env.release_permitted is False

        # 2. 1-wei dust refusal fails closed BEFORE intent provider or ledger lock.
        ledger = AntiSelfBidLedger()
        provider_calls = 0

        def _intent_provider(
            _d: dict[str, Any],
            _m: PbsExecutorMode,
            _built: PackedBurnIntent = intent,
        ) -> PackedBurnIntent:
            nonlocal provider_calls
            provider_calls += 1
            return _built

        with pytest.raises(InsufficientBurnCollateralError):
            select_and_lock_packed_pbs_route(
                dec,
                ledger,
                policy,
                _intent_provider,
                (_SYNTHETIC_TX_1,),
                base_fee,
                _TIMESTAMP_S,
                available_collateral_eth_wei=1,
                rust_joint_verdict_bridge=_MockRustJointVerdictBridge(
                    _make_matching_joint_verdict(dec)
                ),
                rust_joint_block_request=dummy_req,
            )
        assert provider_calls == 0
        assert ledger.summary()["active_reservations"] == 0
        assert ledger.summary()["locked_count"] == 0

        # 3. Forged invalid 1d/2d minipools fail closed BEFORE ledger mutation.
        forged_intent = copy.copy(intent)
        if isinstance(forged_intent, InventoryBurnPackedIntent):
            object.__setattr__(forged_intent, "minipools", (mp0.lower(), mp0.lower()))
        else:
            object.__setattr__(forged_intent, "minipools", (zero_addr,))
        with pytest.raises(ValueError, match=r"duplicate|zero address"):
            select_and_lock_packed_pbs_route(
                dec,
                ledger,
                policy,
                forged_intent,
                (_SYNTHETIC_TX_1,),
                base_fee,
                _TIMESTAMP_S,
                available_collateral_eth_wei=dec.eth_redeemed_wei,
            )
        assert ledger.summary()["active_reservations"] == 0
        assert ledger.summary()["locked_count"] == 0

        # 4. Happy-path 1d/2d lock with verified Rust joint verdict + zero self-bid rival check.
        sel = select_and_lock_packed_pbs_route(
            dec,
            ledger,
            policy,
            _intent_provider,
            (_SYNTHETIC_TX_2,),
            base_fee,
            _TIMESTAMP_S,
            executor_eth_before_wei=0 if expected_mode != "inventory" else None,
            executor_reth_before_wei=0 if expected_mode != "inventory" else None,
            executor_wsteth_before_wei=0 if expected_mode == "atomic_wsteth_two_hop" else None,
            available_collateral_eth_wei=dec.eth_redeemed_wei,
            simulation_method="mev_simBundle",
            rust_joint_verdict_bridge=_MockRustJointVerdictBridge(
                _make_matching_joint_verdict(dec)
            ),
            rust_joint_block_request=dummy_req,
        )
        assert provider_calls == 1
        assert sel.admitted is True
        assert sel.ledger_locked is True
        assert sel.executor_mode == expected_mode
        assert sel.shadow_only is True
        assert sel.execution_eligible is False
        assert sel.release_permitted is False
        assert sel.counts_toward_direct_5bps_gate is False
        assert verify_selection_seal(sel.to_dict()) is True
        _assert_no_floats(sel.to_dict())

        rival_dec = arbitrate_reth_burn_routes(
            block_number=_BLOCK_NUMBER,
            block_hash=_SYNTHETIC_BLOCK_HASH,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=_PROBE_SIZE_WEI,
            exchange_rate_wad=_EXCHANGE_RATE_WAD,
            base_fee_wei=base_fee,
            candidates=(rival_cand,),
            inventory_reth_wei=2 * _PROBE_SIZE_WEI,
        )
        sel_rival = select_and_lock_packed_pbs_route(
            rival_dec,
            ledger,
            policy,
            _build_packed_intent_for_decision(rival_dec),
            (_SYNTHETIC_TX_1,),
            base_fee,
            _TIMESTAMP_S,
            available_collateral_eth_wei=rival_dec.eth_redeemed_wei,
        )
        if sel_rival.admitted:
            self_bid_collisions += 1
        assert sel_rival.admitted is False
        assert sel_rival.ledger_locked is True
        assert sel_rival.rejection_reasons == (SUBMISSION_LOCKED_REASON,)
        assert verify_selection_seal(sel_rival.to_dict()) is True

    assert self_bid_collisions == 0


def test_inventory_burn_raw_fallback_constants_and_0d_1d_2d_roundtrip() -> None:
    """Wave 46 raw-bytes fallback() constants and bit-exact big-endian 0d/1d/2d roundtrips."""
    assert INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES == 33
    assert INVENTORY_RAW_FALLBACK_1D_CALLDATA_BYTES == 53
    assert INVENTORY_RAW_FALLBACK_2D_CALLDATA_BYTES == 73
    assert INVENTORY_RAW_FALLBACK_MAX_UINT80 == (1 << 80) - 1
    assert INVENTORY_RAW_FALLBACK_MAX_UINT64 == (1 << 64) - 1
    assert INVENTORY_RAW_FALLBACK_MAX_UINT32 == (1 << 32) - 1
    assert (
        ROCKET_MINIPOOL_V3_CODEHASH
        == "0x26d864293ab640d5742c797a7a66b01cfea8120ebc91dcb773099e5c7dfbb543"
    )
    assert (
        ROCKET_MINIPOOL_LEGACY_CODEHASH
        == "0x1d30a769f76826622a936e725cb5d8eb20fa652d4253065a04e652b80656bea1"
    )
    assert {ROCKET_MINIPOOL_V3_CODEHASH, ROCKET_MINIPOOL_LEGACY_CODEHASH} == set(
        CANONICAL_ROCKET_MINIPOOL_CODEHASHES
    )
    assert SUPPORTED_INVENTORY_CALL_STYLES == ("exact", "packed", "raw_fallback")
    # Collision-freedom against standard 4 + 32*n Solidity ABI lengths.
    for size in (
        INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES,
        INVENTORY_RAW_FALLBACK_1D_CALLDATA_BYTES,
        INVENTORY_RAW_FALLBACK_2D_CALLDATA_BYTES,
    ):
        assert (size - 4) % 32 != 0

    mp0 = "0x000000000000000000000000000000000000bEEF"
    mp1 = "0x000000000000000000000000000000000000cAFE"
    eth_redeemed = (_PROBE_SIZE_WEI * _EXCHANGE_RATE_WAD) // 10**18

    cases = (
        # Realistic mainnet burn parameters
        (_PROBE_SIZE_WEI, eth_redeemed, _BRIBE_WEI, eth_redeemed - _BRIBE_WEI, _TIMESTAMP_S + 600),
        # Lower boundary (min burn = 1, zero bribe, zero deadline, zero min_eth_out)
        (1, 0, 0, 0, 0),
        # Tight bribe boundary (min_eth_out == bribe == UINT64_MAX)
        (1, INVENTORY_RAW_FALLBACK_MAX_UINT64, INVENTORY_RAW_FALLBACK_MAX_UINT64, 0, 1),
        # Upper boundary (max uint80 / uint64 / uint32)
        (
            INVENTORY_RAW_FALLBACK_MAX_UINT80,
            INVENTORY_RAW_FALLBACK_MAX_UINT80,
            INVENTORY_RAW_FALLBACK_MAX_UINT64,
            INVENTORY_RAW_FALLBACK_MAX_UINT80 - INVENTORY_RAW_FALLBACK_MAX_UINT64,
            INVENTORY_RAW_FALLBACK_MAX_UINT32,
        ),
    )
    depth_specs: tuple[tuple[int, tuple[str, ...], int], ...] = (
        (0, (), INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES),
        (1, (mp0,), INVENTORY_RAW_FALLBACK_1D_CALLDATA_BYTES),
        (2, (mp0, mp1), INVENTORY_RAW_FALLBACK_2D_CALLDATA_BYTES),
    )

    for burn, min_eth, bribe, min_net, dl in cases:
        for expected_mode, mps, expected_bytes in depth_specs:
            encoded = encode_inventory_burn_raw_fallback_calldata(
                deadline=dl,
                reth_burn_wei=burn,
                min_eth_out_wei=min_eth,
                bribe_wei=bribe,
                min_net_eth_after_bribe_wei=min_net,
                minipools=mps,
            )
            assert encoded == encoded.lower()
            assert encoded.startswith("0x")
            assert len(encoded) == 2 + 2 * expected_bytes

            raw = bytes.fromhex(encoded[2:])
            assert len(raw) == expected_bytes
            assert raw[0] == expected_mode
            assert raw[1:11] == burn.to_bytes(10, "big")
            assert raw[11:21] == min_eth.to_bytes(10, "big")
            assert raw[21:29] == bribe.to_bytes(8, "big")
            assert raw[29:33] == dl.to_bytes(4, "big")
            if expected_mode >= 1:
                assert raw[33:53] == bytes.fromhex(mp0.lower()[2:])
            if expected_mode == 2:
                assert raw[53:73] == bytes.fromhex(mp1.lower()[2:])

            decoded = decode_inventory_burn_raw_fallback_calldata(encoded)
            assert decoded == {
                "mode": expected_mode,
                "reth_burn_wei": burn,
                "min_eth_out_wei": min_eth,
                "bribe_wei": bribe,
                "implied_min_net_eth_after_bribe_wei": min_eth - bribe,
                "deadline": dl,
                "minipools": tuple(addr.lower() for addr in mps),
                "calldata_bytes": expected_bytes,
            }
            # Decoder also accepts uppercase hex payload and normalizes addresses to lowercase.
            upper_hex = "0x" + encoded[2:].upper()
            assert decode_inventory_burn_raw_fallback_calldata(upper_hex) == decoded


def test_inventory_burn_raw_fallback_encode_and_decode_fail_closed() -> None:
    """Exhaustive boundary, type, net-ETH, mode/length, and minipool fail-closed rejections."""
    mp0 = "0x000000000000000000000000000000000000bEEF"
    mp1 = "0x000000000000000000000000000000000000cAFE"
    mp2 = "0x000000000000000000000000000000000000dEaD"
    eth_redeemed = (_PROBE_SIZE_WEI * _EXCHANGE_RATE_WAD) // 10**18
    valid: dict[str, Any] = {
        "deadline": _TIMESTAMP_S + 600,
        "reth_burn_wei": _PROBE_SIZE_WEI,
        "min_eth_out_wei": eth_redeemed,
        "bribe_wei": _BRIBE_WEI,
        "min_net_eth_after_bribe_wei": eth_redeemed - _BRIBE_WEI,
    }

    # 1. Strict int type checks (reject bool, float, str, None on every numeric field).
    for field in (
        "deadline",
        "reth_burn_wei",
        "min_eth_out_wei",
        "bribe_wei",
        "min_net_eth_after_bribe_wei",
    ):
        for bad_val in (True, False, 1.0, "1", None):
            with pytest.raises(TypeError):
                encode_inventory_burn_raw_fallback_calldata(**{**valid, field: bad_val})

    # 2. Numeric range bounds (uint80 / uint64 / uint32 / positive burn).
    for field, out_of_range in (
        ("reth_burn_wei", 0),
        ("reth_burn_wei", -1),
        ("reth_burn_wei", 1 << 80),
        ("min_eth_out_wei", -1),
        ("min_eth_out_wei", 1 << 80),
        ("bribe_wei", -1),
        ("bribe_wei", 1 << 64),
        ("min_net_eth_after_bribe_wei", -1),
        ("min_net_eth_after_bribe_wei", 1 << 80),
        ("deadline", -1),
        ("deadline", 1 << 32),
    ):
        with pytest.raises(ValueError):
            encode_inventory_burn_raw_fallback_calldata(**{**valid, field: out_of_range})

    # 3. Fail-closed bribe & net-ETH invariants (NEVER clamp/inflate min_eth_out_wei).
    with pytest.raises(ValueError, match=r"min_eth_out_wei.*must be >= bribe_wei"):
        encode_inventory_burn_raw_fallback_calldata(
            deadline=_TIMESTAMP_S + 600,
            reth_burn_wei=_PROBE_SIZE_WEI,
            min_eth_out_wei=_BRIBE_WEI - 1,
            bribe_wei=_BRIBE_WEI,
            min_net_eth_after_bribe_wei=0,
        )
    with pytest.raises(ValueError, match="min_net_eth_after_bribe_wei"):
        encode_inventory_burn_raw_fallback_calldata(
            deadline=_TIMESTAMP_S + 600,
            reth_burn_wei=_PROBE_SIZE_WEI,
            min_eth_out_wei=eth_redeemed,
            bribe_wei=_BRIBE_WEI,
            min_net_eth_after_bribe_wei=(eth_redeemed - _BRIBE_WEI) + 1,
        )

    # 4. Minipool sequence type, length, zero-address, duplicate, and format checks.
    for bad_mps in (mp0, b"\x11" * 20, {mp0: True}, 123, (123,)):
        with pytest.raises(TypeError):
            encode_inventory_burn_raw_fallback_calldata(**valid, minipools=bad_mps)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="at most 2 minipools"):
        encode_inventory_burn_raw_fallback_calldata(**valid, minipools=(mp0, mp1, mp2))
    with pytest.raises(ValueError, match="zero address"):
        encode_inventory_burn_raw_fallback_calldata(**valid, minipools=(ZERO_ADDRESS,))
    with pytest.raises(ValueError, match="zero address"):
        encode_inventory_burn_raw_fallback_calldata(**valid, minipools=(mp0, ZERO_ADDRESS))
    with pytest.raises(ValueError, match="duplicate"):
        encode_inventory_burn_raw_fallback_calldata(**valid, minipools=(mp0, mp0.lower()))
    for bad_addr in ("1234", "0x1234", "0X" + "11" * 20, "0x" + "zz" * 20):
        with pytest.raises(ValueError):
            encode_inventory_burn_raw_fallback_calldata(**valid, minipools=(bad_addr,))

    # 5. Decoder fail-closed checks (type, hex format, mode/length mismatch, zero/bribe/mp guards).
    for bad_type in (b"\x00" * 33, 123, None):
        with pytest.raises(TypeError):
            decode_inventory_burn_raw_fallback_calldata(bad_type)  # type: ignore[arg-type]

    valid_0d = encode_inventory_burn_raw_fallback_calldata(**valid)
    valid_1d = encode_inventory_burn_raw_fallback_calldata(**valid, minipools=(mp0,))
    valid_2d = encode_inventory_burn_raw_fallback_calldata(**valid, minipools=(mp0, mp1))

    for bad_hex in (
        "",
        "0x",
        valid_0d[2:],
        "0X" + valid_0d[2:],
        valid_0d + "a",
        valid_0d[:-2] + "gg",
        " " + valid_0d,
        valid_0d + "\n",
    ):
        with pytest.raises(ValueError):
            decode_inventory_burn_raw_fallback_calldata(bad_hex)

    # Bad mode byte
    for bad_mode in (0x03, 0x10, 0xFF):
        tampered = "0x" + f"{bad_mode:02x}" + valid_0d[4:]
        with pytest.raises(ValueError, match="unsupported raw_fallback mode byte"):
            decode_inventory_burn_raw_fallback_calldata(tampered)

    # Length mismatches for modes 0x00, 0x01, 0x02 (and standard 68B ABI calldata)
    for bad_len_hex in (
        valid_0d[:-2],  # 32B
        valid_0d + "00",  # 34B
        "0x00" + valid_1d[4:],  # mode 0x00 with 53B
        "0x01" + valid_0d[4:],  # mode 0x01 with 33B
        valid_1d[:-2],  # 52B
        valid_1d + "00",  # 54B
        "0x02" + valid_1d[4:],  # mode 0x02 with 53B
        valid_2d[:-2],  # 72B
        valid_2d + "00",  # 74B
        "0x00" + "11" * 67,  # 68B ABI length
    ):
        with pytest.raises(ValueError, match="requires exactly"):
            decode_inventory_burn_raw_fallback_calldata(bad_len_hex)

    # Zero burn amount in raw bytes
    zero_burn_raw = (
        bytes([0])
        + (0).to_bytes(10, "big")
        + (100).to_bytes(10, "big")
        + (0).to_bytes(8, "big")
        + (1).to_bytes(4, "big")
    )
    with pytest.raises(ValueError, match="reth_burn_wei must be >= 1"):
        decode_inventory_burn_raw_fallback_calldata("0x" + zero_burn_raw.hex())

    # min_eth_out_wei < bribe_wei in raw bytes
    bad_bribe_raw = (
        bytes([0])
        + (10).to_bytes(10, "big")
        + (99).to_bytes(10, "big")
        + (100).to_bytes(8, "big")
        + (1).to_bytes(4, "big")
    )
    with pytest.raises(ValueError, match=r"min_eth_out_wei.*must be >= bribe_wei"):
        decode_inventory_burn_raw_fallback_calldata("0x" + bad_bribe_raw.hex())

    # Zero minipool in 1d and 2d, plus duplicate minipools in 2d
    raw_hdr_1d = bytes([1]) + bytes.fromhex(valid_0d[4:])
    with pytest.raises(ValueError, match="zero address"):
        decode_inventory_burn_raw_fallback_calldata("0x" + (raw_hdr_1d + b"\x00" * 20).hex())
    raw_hdr_2d = bytes([2]) + bytes.fromhex(valid_0d[4:])
    mp0_bytes = bytes.fromhex(mp0.lower()[2:])
    with pytest.raises(ValueError, match="zero address"):
        decode_inventory_burn_raw_fallback_calldata(
            "0x" + (raw_hdr_2d + mp0_bytes + b"\x00" * 20).hex()
        )
    with pytest.raises(ValueError, match="duplicate"):
        decode_inventory_burn_raw_fallback_calldata(
            "0x" + (raw_hdr_2d + mp0_bytes + mp0_bytes).hex()
        )


def test_select_and_lock_packed_pbs_route_raw_fallback_dispatch_and_fail_closed() -> None:
    """`select_and_lock_packed_pbs_route(..., inventory_call_style='raw_fallback')` e2e & guards."""
    policy = PbsBundlePolicy()
    mp0 = "0x000000000000000000000000000000000000bEEF"
    mp1 = "0x000000000000000000000000000000000000cAFE"
    high_base_fee = 2_000_000_000
    low_base_fee = 10_000_000

    direct, twohop, inventory = _sample_three_candidates()
    candidates = (direct, twohop, inventory)
    inv_dec = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:wave46-raw-fallback",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=high_base_fee,
        candidates=candidates,
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
    )
    assert inv_dec.selected is not None
    assert inv_dec.selected.candidate.route_family == "light_inventory"

    # 1. Happy paths across 0d/1d/2d lock cleanly with raw_fallback validation and zero authority.
    for depth_idx, mps in enumerate(((), (mp0,), (mp0, mp1))):
        ledger = AntiSelfBidLedger()
        intent = _build_packed_intent_for_decision(inv_dec, minipools=mps)
        assert isinstance(intent, InventoryBurnPackedIntent)
        cd = encode_inventory_burn_raw_fallback_calldata(
            deadline=intent.deadline,
            reth_burn_wei=intent.reth_burn_amount_wei,
            min_eth_out_wei=intent.min_eth_out_wei,
            bribe_wei=intent.bribe_wei,
            min_net_eth_after_bribe_wei=intent.min_net_eth_after_bribe_wei,
            minipools=intent.minipools,
        )
        assert decode_inventory_burn_raw_fallback_calldata(cd)["mode"] == depth_idx
        sel = select_and_lock_packed_pbs_route(
            inv_dec,
            ledger,
            policy,
            intent,
            (_SYNTHETIC_TX_1,),
            high_base_fee,
            _TIMESTAMP_S,
            available_collateral_eth_wei=inv_dec.eth_redeemed_wei,
            inventory_call_style="raw_fallback",
        )
        assert sel.admitted is True
        assert sel.ledger_locked is True
        assert sel.executor_mode == "inventory"
        assert sel.shadow_only is True
        assert sel.execution_eligible is False
        assert sel.release_permitted is False
        assert sel.promotion_evaluated is False
        assert sel.counts_toward_direct_5bps_gate is False
        assert verify_selection_seal(sel.to_dict()) is True

    # 2. Invalid inventory_call_style fails closed BEFORE mutating ledger.
    ledger_guard = AntiSelfBidLedger()
    valid_intent = _build_packed_intent_for_decision(inv_dec, minipools=(mp0,))
    for bad_style in ("exact", "legacy", "", None, 1):
        with pytest.raises(ValueError, match="unsupported inventory_call_style"):
            select_and_lock_packed_pbs_route(
                inv_dec,
                ledger_guard,
                policy,
                valid_intent,
                (_SYNTHETIC_TX_1,),
                high_base_fee,
                _TIMESTAMP_S,
                inventory_call_style=bad_style,  # type: ignore[arg-type]
            )
    assert ledger_guard.summary()["active_reservations"] == 0
    assert ledger_guard.summary()["locked_count"] == 0

    # 3. Stricter uint32 deadline and min_eth_out >= bribe bounds reject BEFORE locking ledger,
    #    while default inventory_call_style='packed' stays backward-compatible for uint64 deadline.
    uint64_only_deadline_intent = InventoryBurnPackedIntent(
        deadline=(1 << 32) + 10,
        reth_burn_amount_wei=_PROBE_SIZE_WEI,
        min_eth_out_wei=inv_dec.eth_redeemed_wei,
        bribe_wei=_BRIBE_WEI,
        min_net_eth_after_bribe_wei=inv_dec.eth_redeemed_wei - _BRIBE_WEI,
        minipools=(mp0,),
    )
    with pytest.raises(ValueError, match="deadline must be <="):
        select_and_lock_packed_pbs_route(
            inv_dec,
            ledger_guard,
            policy,
            uint64_only_deadline_intent,
            (_SYNTHETIC_TX_1,),
            high_base_fee,
            _TIMESTAMP_S,
            inventory_call_style="raw_fallback",
        )
    assert ledger_guard.summary()["active_reservations"] == 0
    assert ledger_guard.summary()["locked_count"] == 0

    bad_net_intent = InventoryBurnPackedIntent(
        deadline=_TIMESTAMP_S + 600,
        reth_burn_amount_wei=_PROBE_SIZE_WEI,
        min_eth_out_wei=_BRIBE_WEI - 1,
        bribe_wei=_BRIBE_WEI,
        min_net_eth_after_bribe_wei=0,
        minipools=(),
    )
    with pytest.raises(ValueError, match=r"min_eth_out_wei.*must be >= bribe_wei"):
        build_packed_bundle_envelope_for_decision(
            inv_dec,
            bad_net_intent,
            raw_txs=(_SYNTHETIC_TX_1,),
            min_timestamp=_TIMESTAMP_S,
            max_timestamp=_TIMESTAMP_S + 24,
            max_fee_per_gas_wei=(high_base_fee * 11_250) // 10_000,
            policy=policy,
            inventory_call_style="raw_fallback",
        )

    # Default 'packed' accepts uint64 deadline (100% backward compat).
    sel_packed_default = select_and_lock_packed_pbs_route(
        inv_dec,
        ledger_guard,
        policy,
        uint64_only_deadline_intent,
        (_SYNTHETIC_TX_1,),
        high_base_fee,
        _TIMESTAMP_S,
    )
    assert sel_packed_default.admitted is True
    assert sel_packed_default.ledger_locked is True

    # 4. Atomic route winners succeed seamlessly when inventory_call_style='raw_fallback' is set.
    atomic_dec = arbitrate_reth_burn_routes(
        block_number=_BLOCK_NUMBER,
        block_hash=_SYNTHETIC_BLOCK_HASH,
        collateral_epoch_id="epoch:wave46-atomic-passthrough",
        reth_burn_wei=_PROBE_SIZE_WEI,
        exchange_rate_wad=_EXCHANGE_RATE_WAD,
        base_fee_wei=low_base_fee,
        candidates=candidates,
        inventory_reth_wei=2 * _PROBE_SIZE_WEI,
    )
    assert atomic_dec.selected is not None
    assert atomic_dec.selected.candidate.route_family == "wsteth_two_hop"
    atomic_ledger = AntiSelfBidLedger()
    sel_atomic = select_and_lock_packed_pbs_route(
        atomic_dec,
        atomic_ledger,
        policy,
        _build_packed_intent_for_decision(atomic_dec),
        (_SYNTHETIC_TX_2,),
        low_base_fee,
        _TIMESTAMP_S,
        executor_eth_before_wei=0,
        executor_reth_before_wei=0,
        executor_wsteth_before_wei=0,
        inventory_call_style="raw_fallback",
    )
    assert sel_atomic.admitted is True
    assert sel_atomic.executor_mode == "atomic_wsteth_two_hop"
    assert verify_selection_seal(sel_atomic.to_dict()) is True


def test_wave47_canonical_rocket_inflow_codehash_constants_and_exports() -> None:
    """Wave 47 4-way canonical Rocket Pool EXTCODEHASH constants, partition, and exports."""
    assert (
        ROCKET_MINIPOOL_V3_CODEHASH
        == "0x26d864293ab640d5742c797a7a66b01cfea8120ebc91dcb773099e5c7dfbb543"
    )
    assert (
        ROCKET_MINIPOOL_LEGACY_CODEHASH
        == "0x1d30a769f76826622a936e725cb5d8eb20fa652d4253065a04e652b80656bea1"
    )
    assert (
        ROCKET_MEGAPOOL_CODEHASH
        == "0xe8d97189e33a5a6c83d266e9d6c44cdaa1d95c32db285f27291e091f1f5c74e9"
    )
    assert (
        ROCKET_NODE_DISTRIBUTOR_CODEHASH
        == "0x3b1aaa01cac7fbe54249b003e6e10ec7ba7c6c7247e8fd18220e455b62a20ea3"
    )

    # Verify canonical 45-byte Saturn-1 Megapool EIP-1167 runtime proxy bytecode hashes exactly.
    saturn1_megapool_impl = "0x1b389d76a04d01026c5f5b0a125d4ccf26f9cd51"
    saturn1_megapool_proxy = (
        bytes.fromhex("36 3d 3d 37 3d 3d 3d 36 3d 73")
        + bytes.fromhex(saturn1_megapool_impl[2:])
        + bytes.fromhex("5a f4 3d 82 80 3e 90 3d 91 60 2b 57 fd 5b f3")
    )
    assert len(saturn1_megapool_proxy) == 45
    assert "0x" + keccak(saturn1_megapool_proxy).hex() == ROCKET_MEGAPOOL_CODEHASH

    # Strict 32-byte lowercase hex formatting and 4-way disjointness.
    all_four = (
        ROCKET_MINIPOOL_V3_CODEHASH,
        ROCKET_MINIPOOL_LEGACY_CODEHASH,
        ROCKET_MEGAPOOL_CODEHASH,
        ROCKET_NODE_DISTRIBUTOR_CODEHASH,
    )
    for codehash in all_four:
        assert type(codehash) is str
        assert len(codehash) == 66
        assert codehash.startswith("0x")
        assert codehash == codehash.lower()
        assert len(bytes.fromhex(codehash[2:])) == 32
    assert len(set(all_four)) == 4

    # Exact disjoint partition: classic Minipools (distributeBalance(bool)) vs Saturn-1 no-arg
    # distribute() contracts (Megapools + Node Distributors).
    assert (
        frozenset({ROCKET_MINIPOOL_V3_CODEHASH, ROCKET_MINIPOOL_LEGACY_CODEHASH})
        == CANONICAL_ROCKET_MINIPOOL_CODEHASHES
    )
    assert (
        frozenset({ROCKET_MEGAPOOL_CODEHASH, ROCKET_NODE_DISTRIBUTOR_CODEHASH})
        == CANONICAL_ROCKET_DISTRIBUTE_NOARG_CODEHASHES
    )
    assert CANONICAL_ROCKET_MINIPOOL_CODEHASHES.isdisjoint(
        CANONICAL_ROCKET_DISTRIBUTE_NOARG_CODEHASHES
    )
    assert CANONICAL_ROCKET_INFLOW_CODEHASHES == (
        CANONICAL_ROCKET_MINIPOOL_CODEHASHES | CANONICAL_ROCKET_DISTRIBUTE_NOARG_CODEHASHES
    )
    assert len(CANONICAL_ROCKET_INFLOW_CODEHASHES) == 4

    # All 4 new constants plus existing Wave 46 constants must be exported in __all__.
    exported = set(reth_arbiter_pbs.__all__)
    for symbol in (
        "ROCKET_MINIPOOL_V3_CODEHASH",
        "ROCKET_MINIPOOL_LEGACY_CODEHASH",
        "CANONICAL_ROCKET_MINIPOOL_CODEHASHES",
        "ROCKET_MEGAPOOL_CODEHASH",
        "ROCKET_NODE_DISTRIBUTOR_CODEHASH",
        "CANONICAL_ROCKET_DISTRIBUTE_NOARG_CODEHASHES",
        "CANONICAL_ROCKET_INFLOW_CODEHASHES",
    ):
        assert symbol in exported
