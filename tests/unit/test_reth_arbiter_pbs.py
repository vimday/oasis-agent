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
from web3 import Web3
from web3.types import RPCEndpoint

from oasis_agent.fastpath.bridge import FastpathBridge, FastpathUnavailableError
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_VENUE
from oasis_agent.fastpath.pbs_bundle import (
    DEFAULT_PBS_BUILDER_CATALOG,
    PbsBundleEnvelope,
    PbsBundlePolicy,
)
from oasis_agent.fastpath.reth_arbiter_pbs import (
    COMPETING_BLOCK_SCHEMA,
    RUST_ARBITER_ENGINE_SCHEMA,
    SELECTION_SCHEMA,
    SUBMISSION_LOCKED_REASON,
    DualEngineArbitrationMismatchError,
    map_route_to_pbs_executor_mode,
    select_and_lock_pbs_route,
    verify_competing_route_blocked,
    verify_decision_with_rust_arbiter,
    verify_selection_seal,
)
from oasis_agent.fastpath.reth_burn_arbiter import (
    DEFAULT_DIRECT_EKUBO_GAS,
    DEFAULT_LIGHT_INVENTORY_GAS,
    DEFAULT_WSTETH_TWO_HOP_GAS,
    AntiSelfBidLedger,
    RethBurnRouteCandidate,
    arbitrate_reth_burn_routes,
    compute_base_fee_crossover_wei,
)
from oasis_agent.fastpath.reth_wsteth_hop import UNIV4_WSTETH_RETH_POOL_ID
from oasis_agent.models.common import canonical_json, sha256_hex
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
