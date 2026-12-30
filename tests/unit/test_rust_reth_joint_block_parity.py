"""Differential 0-wei + exact ``decision_sha256`` parity, hostile fail-closed, and release
latency benchmark tests for the unified single-FFI Rust ``reth_joint_block`` kernel
(``oasis_evaluate_reth_joint_block_json`` / ``FastpathBridge.evaluate_reth_joint_block``).
"""

import copy
import ctypes
import json
import statistics
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Final

import pydantic_core
import pytest

from oasis_agent.fastpath import reth_wsteth_quoter as q2
from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
    _decode_reth_joint_block_compact,
    _decode_reth_joint_block_result,
    _decode_reth_joint_block_size_sweep,
    _decode_reth_joint_block_verdict,
    _sanitize_reth_joint_block_value,
)
from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import (
    DEFAULT_PROBE_SIZE_RETH_WEI,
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
from oasis_agent.fastpath.opportunity_lifecycle import apply_lifecycle_to_candidate
from oasis_agent.fastpath.reth_burn_arbiter import (
    DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
    DEFAULT_DIRECT_EKUBO_GAS,
    DEFAULT_DIRECT_UNIV4_GAS,
    DEFAULT_LIGHT_INVENTORY_GAS,
    DEFAULT_MAX_BRIBE_SHARE_BPS,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_WSTETH_TWO_HOP_GAS,
    GWEI,
    RethBurnRouteCandidate,
    arbitrate_reth_burn_routes,
    verify_decision_seal,
)
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI
from oasis_agent.fastpath.reth_wsteth_hop import UNIV4_POOL_MANAGER, WSTETH_TOKEN, ZERO_ADDRESS
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import run_reth_joint_arbiter_shadow as shadow

# Real Ethereum Mainnet block 26,725,708 / 26,734,269 calibrated snapshot parameters
# (low-entropy block hash; canonical mainnet pool IDs imported from existing modules).
BLK_NUMBER = 26_734_269
BLK_HASH = f"0x{BLK_NUMBER:064x}"
RATE_WAD = 1_178_627_113_708_307_255
PROBE_RETH_WEI = DEFAULT_PROBE_SIZE_RETH_WEI  # 0.1 rETH
OBS_BASE_FEE_WEI = 1_671_000  # 0.001671 Gwei

STRESS_BASE_FEES_WEI: tuple[int, ...] = (
    50_000_000,  # 0.05 Gwei
    300_000_000,  # 0.30 Gwei
    600_000_000,  # 0.60 Gwei
    2 * GWEI,  # 2.00 Gwei
)

# Live mainnet block 26,725,708 wstETH two-hop pool states (Ekubo 0xb89fdd4f + UniV4 primary/sec).
BLK_WSTETH_EKUBO_RAW = 37_507_896_968_367_369_079_062_658_470
BLK_WSTETH_EKUBO_FIXED = 304_098_396_362_563_123_369_168_418_422_101_377_024
BLK_WSTETH_EKUBO_TICK = -224_849
BLK_WSTETH_EKUBO_LIQ = 1_280_718_491_661_846_044_347_444

BLK_WSTETH_PRIM_SQRT = 82_344_928_861_601_755_522_932_526_453
BLK_WSTETH_PRIM_TICK = 771
BLK_WSTETH_PRIM_PROTO = 102_425  # zeroForOne = 25 pips -> swapFee = 125 pips
BLK_WSTETH_PRIM_LIQ = 22_736_421_999_769_337_835_184

BLK_WSTETH_SEC_SQRT = 82_381_538_302_586_703_777_898_095_756
BLK_WSTETH_SEC_TICK = 780
BLK_WSTETH_SEC_PROTO = 1_638_800  # zeroForOne = 400 pips -> swapFee = 2899 pips
BLK_WSTETH_SEC_LIQ = 6_439_470_205_406_877_788_495

# Direct ETH/rETH pools (Ekubo 0x964a1828 + UniV4 c1acf514 w/ mainnet protocol_fee + e8cd99d0).
DIRECT_V4_C1_TICK = -1_525
DIRECT_V4_C1_SQRT = (
    sqrt_price_at_tick(DIRECT_V4_C1_TICK) + sqrt_price_at_tick(DIRECT_V4_C1_TICK + 1)
) // 2
DIRECT_V4_C1_PROTO = 4_097_000  # real mainnet packed protocolFee on c1acf514
DIRECT_V4_C1_LIQ = 25_000_000_000_000_000_000_000

DIRECT_V4_E8_TICK = -1_520
DIRECT_V4_E8_SQRT = (
    sqrt_price_at_tick(DIRECT_V4_E8_TICK) + sqrt_price_at_tick(DIRECT_V4_E8_TICK + 1)
) // 2
DIRECT_V4_E8_PROTO = 102_425
DIRECT_V4_E8_DEEP_LIQ = 60_000_000_000_000_000_000_000
DIRECT_V4_E8_SHALLOW_LIQ = 1_000_000_000_000  # forces active-tick multi_tick_boundary at 0.1 rETH


def _encode_ekubo_raw_mid(tick: int) -> tuple[int, int]:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    raw = (bits << 94) | (mid >> shift)
    return raw, ekubo_to_fixed_x128(raw)


DIRECT_EKUBO_TICK = -151_500
DIRECT_EKUBO_RAW, DIRECT_EKUBO_FIXED = _encode_ekubo_raw_mid(DIRECT_EKUBO_TICK)
DIRECT_EKUBO_LIQ = 50_000_000_000_000_000_000_000


@pytest.fixture(scope="module")
def bridge() -> FastpathBridge:
    try:
        instance = FastpathBridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core shared library not built: {exc}")
    if instance._eval_reth_joint_block_fn is None:
        pytest.skip("liboasis_core is missing oasis_evaluate_reth_joint_block_json export")
    return instance


def _assert_no_floats(obj: object, path: str = "$") -> None:
    if isinstance(obj, float):
        raise AssertionError(f"float leaked at {path}: {obj!r}")
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, float):
                raise AssertionError(f"float key leaked at {path}: {k!r}")
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(obj, list | tuple):
        for idx, item in enumerate(obj):
            _assert_no_floats(item, f"{path}[{idx}]")


def _assert_locked_flags(record: Mapping[str, Any]) -> None:
    assert record["execution_eligible"] is False
    assert record["release_permitted"] is False
    assert record["promotion_evaluated"] is False
    assert record["counts_toward_direct_5bps_gate"] is False


def _build_direct_pools(
    *,
    e8_liq: int = DIRECT_V4_E8_DEEP_LIQ,
    e8_usable: bool = True,
    ekubo_usable: bool = True,
    c1_usable: bool = True,
) -> tuple[dict[str, Any], ...]:
    ekubo_pool: dict[str, Any] = {
        "pool_id": EKUBO_ETH_RETH_POOL_ID,
        "venue": EKUBO_ETH_RETH_VENUE,
        "protocol": "ekubo",
        "address": EKUBO_CORE,
        "orientation": "eth_reth",
        "tick_spacing": DEFAULT_VENUE_TICK_SPACINGS[EKUBO_ETH_RETH_VENUE],
        "fee_u64": EKUBO_ETH_RETH_FEE_U64,
        "tick": DIRECT_EKUBO_TICK,
        "liquidity": DIRECT_EKUBO_LIQ if ekubo_usable else 0,
        "sqrt_ratio_raw": DIRECT_EKUBO_RAW,
        "fixed_sqrt_ratio_x128": DIRECT_EKUBO_FIXED,
        "usable": ekubo_usable,
        "status": "ok" if ekubo_usable else "pool_unusable",
    }
    c1_swap_fee = calculate_univ4_swap_fee(
        shadow.UNIV4_DIRECT_C1ACF514_LP_FEE, DIRECT_V4_C1_PROTO, zero_for_one=True
    )
    c1_pool: dict[str, Any] = {
        "pool_id": UNIV4_C1ACF514_POOL_ID,
        "venue": shadow.UNIV4_DIRECT_C1ACF514_VENUE,
        "protocol": "univ4",
        "address": UNIV4_STATE_VIEW,
        "orientation": "eth_reth",
        "tick_spacing": shadow.UNIV4_DIRECT_C1ACF514_TICK_SPACING,
        "lp_fee_pips": shadow.UNIV4_DIRECT_C1ACF514_LP_FEE,
        "fee_pips": shadow.UNIV4_DIRECT_C1ACF514_LP_FEE,
        "protocol_fee": DIRECT_V4_C1_PROTO,
        "swap_fee_pips": c1_swap_fee,
        "tick": DIRECT_V4_C1_TICK,
        "liquidity": DIRECT_V4_C1_LIQ if c1_usable else 0,
        "sqrt_price_x96": DIRECT_V4_C1_SQRT,
        "usable": c1_usable,
        "status": "ok" if c1_usable else "pool_unusable",
    }
    e8_swap_fee = calculate_univ4_swap_fee(
        shadow.UNIV4_DIRECT_E8CD99D0_LP_FEE, DIRECT_V4_E8_PROTO, zero_for_one=True
    )
    e8_eff_usable = e8_usable and e8_liq > 0
    e8_pool: dict[str, Any] = {
        "pool_id": UNIV4_E8CD99D0_POOL_ID,
        "venue": shadow.UNIV4_DIRECT_E8CD99D0_VENUE,
        "protocol": "univ4",
        "address": UNIV4_STATE_VIEW,
        "orientation": "eth_reth",
        "tick_spacing": shadow.UNIV4_DIRECT_E8CD99D0_TICK_SPACING,
        "lp_fee_pips": shadow.UNIV4_DIRECT_E8CD99D0_LP_FEE,
        "fee_pips": shadow.UNIV4_DIRECT_E8CD99D0_LP_FEE,
        "protocol_fee": DIRECT_V4_E8_PROTO,
        "swap_fee_pips": e8_swap_fee,
        "tick": DIRECT_V4_E8_TICK,
        "liquidity": e8_liq if e8_eff_usable else 0,
        "sqrt_price_x96": DIRECT_V4_E8_SQRT,
        "usable": e8_eff_usable,
        "status": "ok" if e8_eff_usable else ("zero_liquidity" if e8_usable else "pool_unusable"),
    }
    # Canonical ascending pool_id order: 0x964a1828, 0xc1acf514, 0xe8cd99d0.
    return (ekubo_pool, c1_pool, e8_pool)


def _build_wsteth_states(
    *, usable: bool = True
) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
    ekubo: dict[str, Any] = {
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
        "sqrt_ratio_raw": BLK_WSTETH_EKUBO_RAW,
        "fixed_sqrt_ratio_x128": BLK_WSTETH_EKUBO_FIXED,
        "tick": BLK_WSTETH_EKUBO_TICK,
        "liquidity": BLK_WSTETH_EKUBO_LIQ if usable else 0,
        "usable": usable,
        "status": "ok" if usable else "pool_unusable",
    }
    prim_swap_fee = calculate_univ4_swap_fee(
        q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, BLK_WSTETH_PRIM_PROTO, zero_for_one=True
    )
    prim: dict[str, Any] = {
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
        "protocol_fee": BLK_WSTETH_PRIM_PROTO,
        "swap_fee_pips": prim_swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        "sqrt_price_x96": BLK_WSTETH_PRIM_SQRT,
        "tick": BLK_WSTETH_PRIM_TICK,
        "liquidity": BLK_WSTETH_PRIM_LIQ if usable else 0,
        "usable": usable,
        "status": "ok" if usable else "pool_unusable",
    }
    sec_swap_fee = calculate_univ4_swap_fee(
        q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE, BLK_WSTETH_SEC_PROTO, zero_for_one=True
    )
    sec: dict[str, Any] = {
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
        "protocol_fee": BLK_WSTETH_SEC_PROTO,
        "swap_fee_pips": sec_swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        "sqrt_price_x96": BLK_WSTETH_SEC_SQRT,
        "tick": BLK_WSTETH_SEC_TICK,
        "liquidity": BLK_WSTETH_SEC_LIQ if usable else 0,
        "usable": usable,
        "status": "ok" if usable else "pool_unusable",
    }
    # Canonical ascending pool_id order: secondary (0x5a28ed79), primary (0xf24af07c).
    return ekubo, (sec, prim)


def _build_joint_request(
    *,
    direct_pools: Sequence[Mapping[str, Any]],
    wsteth_ekubo: Mapping[str, Any],
    wsteth_v4: Sequence[Mapping[str, Any]],
    sizes_wei: Sequence[int] = STANDARD_SIZES_WEI,
    probe_size_reth_wei: int = PROBE_RETH_WEI,
    exchange_rate_wad: int = RATE_WAD,
    base_fee_wei: int = OBS_BASE_FEE_WEI,
    inventory_reth_wei: int = 0,
    inventory_refill_cost_bps: int = 5,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    max_bribe_share_bps: int = DEFAULT_MAX_BRIBE_SHARE_BPS,
    stress_base_fees_wei: Sequence[int] = STRESS_BASE_FEES_WEI,
    include_crossovers: bool = True,
    pool_lifecycle_adjustments: Mapping[str, Mapping[str, Any]] | None = None,
    collateral_epoch_id: str | None = None,
) -> dict[str, Any]:
    epoch = (
        f"block:{BLK_NUMBER}:probe:{probe_size_reth_wei}"
        if collateral_epoch_id is None
        else collateral_epoch_id
    )
    req: dict[str, Any] = {
        "block_number": BLK_NUMBER,
        "block_hash": BLK_HASH,
        "collateral_epoch_id": epoch,
        "probe_size_reth_wei": probe_size_reth_wei,
        "exchange_rate_wad": exchange_rate_wad,
        "base_fee_wei": base_fee_wei,
        "inventory_reth_wei": inventory_reth_wei,
        "inventory_refill_cost_bps": inventory_refill_cost_bps,
        "min_net_profit_wei": min_net_profit_wei,
        "max_bribe_share_bps": max_bribe_share_bps,
        "stress_base_fees_wei": list(stress_base_fees_wei),
        "include_crossovers": include_crossovers,
        "direct_pools": [shadow._rust_cl_depth_pool_input(p) for p in direct_pools],
        "wsteth_two_hop": {
            "ekubo_pool": shadow._rust_ekubo_pool_input(wsteth_ekubo),
            "v4_pools": [shadow._rust_univ4_pool_input(p) for p in wsteth_v4],
            "reth_out_sizes_wei": list(sizes_wei),
            "max_ticks": 4,
            "exchange_rate_wad": exchange_rate_wad,
            "gas_used": DEFAULT_WSTETH_TWO_HOP_GAS,
            "base_fee_wei": base_fee_wei,
            "atomic_gas_used": DEFAULT_WSTETH_TWO_HOP_GAS,
            "competitor_gas_used": DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
        },
    }
    if pool_lifecycle_adjustments is not None:
        req["pool_lifecycle_adjustments"] = {
            k: dict(v) for k, v in pool_lifecycle_adjustments.items()
        }
    return req


def _run_python_reference_pipeline(
    *,
    direct_pools: Sequence[Mapping[str, Any]],
    wsteth_ekubo: Mapping[str, Any],
    wsteth_v4: Sequence[Mapping[str, Any]],
    sizes_wei: Sequence[int] = STANDARD_SIZES_WEI,
    probe_size_reth_wei: int = PROBE_RETH_WEI,
    exchange_rate_wad: int = RATE_WAD,
    base_fee_wei: int = OBS_BASE_FEE_WEI,
    inventory_reth_wei: int = 0,
    inventory_refill_cost_bps: int = 5,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    max_bribe_share_bps: int = DEFAULT_MAX_BRIBE_SHARE_BPS,
    stress_base_fees_wei: Sequence[int] = STRESS_BASE_FEES_WEI,
    include_crossovers: bool = True,
    pool_lifecycle_adjustments: Mapping[str, Mapping[str, Any]] | None = None,
    collateral_epoch_id: str | None = None,
) -> dict[str, Any]:
    """Run the exact canonical Python reference pipeline end-to-end."""
    epoch = (
        f"block:{BLK_NUMBER}:probe:{probe_size_reth_wei}"
        if collateral_epoch_id is None
        else collateral_epoch_id
    )
    direct_quotes = shadow.quote_direct_pools_single_tick(direct_pools, probe_size_reth_wei)
    plan = q2.wsteth_two_hop_ladder_plan(probe_size_reth_wei, sizes_wei, max_ticks_per_pool=4)
    wsteth_ladder = q2.build_wsteth_two_hop_ladder(
        wsteth_ekubo,
        wsteth_v4,
        plan,
        exchange_rate_wad=exchange_rate_wad,
        gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
        base_fee_wei=base_fee_wei,
    )
    raw_candidates = shadow.build_block_route_candidates(
        direct_quotes=direct_quotes,
        wsteth_ladder=wsteth_ladder,
        probe_size_reth_wei=probe_size_reth_wei,
        inventory_reth_wei=inventory_reth_wei,
        inventory_refill_cost_bps=inventory_refill_cost_bps,
    )

    adjusted_keys: set[str] = set()
    if pool_lifecycle_adjustments is not None:
        calibrated: list[RethBurnRouteCandidate] = []
        for cand in raw_candidates:
            key = shadow.lifecycle_pool_key_for_candidate(cand)
            adj = pool_lifecycle_adjustments.get(key)
            if adj is not None:
                adjusted_keys.add(key)
                calibrated.append(
                    RethBurnRouteCandidate(
                        route_id=cand.route_id,
                        route_family=cand.route_family,
                        path_tier=cand.path_tier,
                        venue=cand.venue,
                        pool_ids=cand.pool_ids,
                        reth_burn_wei=cand.reth_burn_wei,
                        eth_in_wei=cand.eth_in_wei,
                        gas_used=cand.gas_used,
                        bribe_wei=cand.bribe_wei,
                        extra_cost_wei=cand.extra_cost_wei,
                        opportunity_cost_wei=int(
                            adj.get("opportunity_cost_wei", cand.opportunity_cost_wei)
                        ),
                        win_prob_bps=int(adj["win_prob_bps"]),
                        revert_prob_bps=int(adj["revert_prob_bps"]),
                        revert_gas_used=int(adj.get("revert_gas_used", cand.revert_gas_used)),
                        requires_inventory_reth_wei=cand.requires_inventory_reth_wei,
                    )
                )
            else:
                calibrated.append(cand)
        candidates: tuple[RethBurnRouteCandidate, ...] = tuple(calibrated)
    else:
        candidates = raw_candidates

    decision = arbitrate_reth_burn_routes(
        block_number=BLK_NUMBER,
        block_hash=BLK_HASH,
        collateral_epoch_id=epoch,
        reth_burn_wei=probe_size_reth_wei,
        exchange_rate_wad=exchange_rate_wad,
        base_fee_wei=base_fee_wei,
        candidates=candidates,
        inventory_reth_wei=inventory_reth_wei,
        min_net_profit_wei=min_net_profit_wei,
        max_bribe_share_bps=max_bribe_share_bps,
    )
    stress_regimes = [
        arbitrate_reth_burn_routes(
            block_number=BLK_NUMBER,
            block_hash=BLK_HASH,
            collateral_epoch_id=epoch,
            reth_burn_wei=probe_size_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            base_fee_wei=stress_bf,
            candidates=candidates,
            inventory_reth_wei=inventory_reth_wei,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
        )
        for stress_bf in stress_base_fees_wei
    ]
    family_crossovers = (
        shadow.compute_block_family_crossovers(candidates) if include_crossovers else {}
    )
    return {
        "direct_quotes": direct_quotes,
        "wsteth_ladder": wsteth_ladder,
        "candidates": candidates,
        "decision": decision,
        "stress_regimes": stress_regimes,
        "family_crossovers": family_crossovers,
        "lifecycle_adjusted_pool_ids": sorted(adjusted_keys),
    }


def _assert_full_parity(py_ref: Mapping[str, Any], rust_resp: Mapping[str, Any]) -> None:
    """Assert 0-wei + exact decision_sha256 bit-for-bit parity across all three stages."""
    _assert_no_floats(rust_resp)
    _assert_locked_flags(rust_resp)
    assert rust_resp["schema"] == "oasis.rust-reth-joint-block.v1"

    # Stage 1: Direct quotes 0-wei & exact status parity.
    py_direct = py_ref["direct_quotes"]
    rust_direct = rust_resp["direct_quotes"]
    assert len(rust_direct) == len(py_direct)
    for py_q, rust_q in zip(py_direct, rust_direct, strict=True):
        _assert_locked_flags(rust_q)
        assert rust_q["pool_id"] == str(py_q["pool_id"]).lower()
        assert rust_q["venue"] == str(py_q["venue"])
        assert rust_q["reth_out_wei"] == int(py_q["reth_out_wei"])
        assert rust_q["status"] == str(py_q["status"])
        assert rust_q["eth_in_wei"] == py_q["eth_in_wei"]

    # Stage 2: Full wstETH 2-hop ladder 0-wei parity across every rung & pool.
    py_levels = py_ref["wsteth_ladder"]["levels"]
    rust_wsteth = rust_resp["wsteth_two_hop"]
    _assert_locked_flags(rust_wsteth)
    assert rust_wsteth["schema"] == "oasis.rust-wsteth-two-hop-eval.v1"
    rust_rows = rust_wsteth["results"]
    assert len(rust_rows) == len(py_levels)
    for py_lvl, rust_row in zip(py_levels, rust_rows, strict=True):
        _assert_locked_flags(rust_row)
        assert rust_row["reth_out_wei"] == int(py_lvl["reth_out_wei"])
        assert rust_row["status"] == py_lvl["best_status"]
        assert rust_row["selected_v4_pool_id"] == py_lvl["best_v4_pool_id"]
        assert rust_row["eth_in_wei"] == (
            None if py_lvl["best_eth_in_wei"] is None else int(py_lvl["best_eth_in_wei"])
        )
        assert rust_row["wsteth_intermediate_wei"] == (
            None
            if py_lvl["best_wsteth_intermediate_wei"] is None
            else int(py_lvl["best_wsteth_intermediate_wei"])
        )
        py_by_pid = {str(q["leg2_pool_id"]).lower(): q for q in py_lvl["quotes"]}
        assert set(rust_row["pool_quotes"].keys()) == set(py_by_pid.keys())
        for pid, py_pq in py_by_pid.items():
            rq = rust_row["pool_quotes"][pid]
            _assert_locked_flags(rq)
            assert rq["status"] == py_pq["status"]
            assert rq["failed_leg"] == py_pq["failed_leg"]
            assert rq["eth_in_wei"] == (
                None if py_pq["eth_in_wei"] is None else int(py_pq["eth_in_wei"])
            )
            assert rq["wsteth_intermediate_wei"] == (
                None
                if py_pq["wsteth_intermediate_wei"] is None
                else int(py_pq["wsteth_intermediate_wei"])
            )
            assert rq["leg1_ticks_crossed"] == py_pq["leg1_ticks_crossed"]
            assert rq["leg2_ticks_crossed"] == py_pq["leg2_ticks_crossed"]
            assert rq["total_ticks_crossed"] == py_pq["total_ticks_crossed"]

    # Stage 3: Candidates, primary decision, stress regimes, crossovers, and exact seals.
    py_cands = [c.to_dict() for c in py_ref["candidates"]]
    assert rust_resp["candidates"] == py_cands
    assert rust_resp["lifecycle_adjusted_pool_ids"] == py_ref["lifecycle_adjusted_pool_ids"]

    py_dec = py_ref["decision"]
    rust_dec = rust_resp["decision"]
    _assert_locked_flags(rust_dec)
    assert verify_decision_seal(rust_dec) is True
    assert rust_dec["decision_sha256"] == py_dec.decision_sha256
    assert rust_dec == py_dec.to_dict()

    py_stress = py_ref["stress_regimes"]
    rust_stress = rust_resp["stress_regimes"]
    assert len(rust_stress) == len(py_stress)
    for py_sd, rust_sd in zip(py_stress, rust_stress, strict=True):
        _assert_locked_flags(rust_sd)
        assert verify_decision_seal(rust_sd) is True
        assert rust_sd["decision_sha256"] == py_sd.decision_sha256
        assert rust_sd == py_sd.to_dict()

    assert rust_resp["family_crossovers"] == py_ref["family_crossovers"]


def _call_raw_c_abi(bridge: FastpathBridge, raw_bytes: bytes | None) -> dict[str, Any]:
    raw_fn = bridge._eval_reth_joint_block_fn
    assert raw_fn is not None
    ptr = raw_fn(raw_bytes)
    assert ptr
    try:
        out_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
    finally:
        bridge._free_fn(ptr)
    assert out_bytes is not None
    parsed: Any = json.loads(out_bytes.decode("utf-8"))
    assert isinstance(parsed, dict)
    return parsed


# ---------------------------------------------------------------------------
# 1. Exhaustive 3-Stage 19-Size 0-Wei + Exact decision_sha256 Parity
# ---------------------------------------------------------------------------


def test_joint_block_full_19_size_three_stage_zero_wei_and_sha256_parity(
    bridge: FastpathBridge,
) -> None:
    """Full 3 direct pools (with mainnet protocol_fee) + 19-size wstETH 2-hop + stress + xovers."""
    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()

    py_ref = _run_python_reference_pipeline(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
    )
    req = _build_joint_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
    )
    rust_resp = bridge.evaluate_reth_joint_block(req)

    _assert_full_parity(py_ref, rust_resp)
    assert len(rust_resp["wsteth_two_hop"]["results"]) == 19
    assert len(rust_resp["direct_quotes"]) == 3
    assert all(q["status"] == "quoted" for q in rust_resp["direct_quotes"])
    assert len(rust_resp["candidates"]) == 5
    # Verify exact canonical gas constants from reth_burn_arbiter / run_reth_joint_arbiter_shadow.
    by_id = {c["route_id"]: c for c in rust_resp["candidates"]}
    assert by_id[f"direct_single:{EKUBO_ETH_RETH_VENUE}"]["gas_used"] == DEFAULT_DIRECT_EKUBO_GAS
    assert (
        by_id[f"direct_single:{shadow.UNIV4_DIRECT_C1ACF514_VENUE}"]["gas_used"]
        == DEFAULT_DIRECT_UNIV4_GAS
    )
    assert (
        by_id[f"direct_single:{shadow.UNIV4_DIRECT_E8CD99D0_VENUE}"]["gas_used"]
        == DEFAULT_DIRECT_UNIV4_GAS
    )
    assert by_id["wsteth_two_hop:0xf24af07c"]["gas_used"] == DEFAULT_WSTETH_TWO_HOP_GAS
    assert by_id["wsteth_two_hop:0x5a28ed79"]["gas_used"] == DEFAULT_WSTETH_TWO_HOP_GAS
    assert rust_resp["decision"]["selected_route_id"] == "wsteth_two_hop:0xf24af07c"
    assert "direct_single__vs__wsteth_two_hop" in rust_resp["family_crossovers"]


# ---------------------------------------------------------------------------
# 2. Shallow 0xe8cd99d0 multi_tick_boundary & Unusable Direct Pool Parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("e8_liq", "e8_usable", "expected_status"),
    [
        (DIRECT_V4_E8_SHALLOW_LIQ, True, "multi_tick_boundary"),
        (0, False, "pool_unusable"),
        (0, True, "pool_unusable"),
    ],
)
def test_joint_block_e8cd99d0_boundary_and_unusable_parity(
    bridge: FastpathBridge,
    e8_liq: int,
    e8_usable: bool,
    expected_status: str,
) -> None:
    """Shallow 0xe8cd99d0 crossing boundary and unusable states match Python 100% bit-for-bit."""
    direct_pools = _build_direct_pools(e8_liq=e8_liq, e8_usable=e8_usable)
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()

    py_ref = _run_python_reference_pipeline(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
    )
    req = _build_joint_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
    )
    rust_resp = bridge.evaluate_reth_joint_block(req)

    _assert_full_parity(py_ref, rust_resp)
    e8_q = next(q for q in rust_resp["direct_quotes"] if q["pool_id"] == UNIV4_E8CD99D0_POOL_ID)
    assert e8_q["status"] == expected_status
    assert e8_q["eth_in_wei"] is None
    assert len(rust_resp["candidates"]) == 4


# ---------------------------------------------------------------------------
# 3. Light Inventory Refill Cost, High Base-Fee Winner & Shortfall Parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("inventory_wei", "refill_bps", "base_fee_wei", "expect_light"),
    [
        (PROBE_RETH_WEI, 5, 5 * GWEI, True),
        (PROBE_RETH_WEI, 0, OBS_BASE_FEE_WEI, True),
        (PROBE_RETH_WEI, 17, 2 * GWEI, True),
        (PROBE_RETH_WEI - 1, 5, 5 * GWEI, False),
    ],
)
def test_joint_block_light_inventory_and_refill_cost_parity(
    bridge: FastpathBridge,
    inventory_wei: int,
    refill_bps: int,
    base_fee_wei: int,
    expect_light: bool,
) -> None:
    """Light inventory ceil-div refill cost, gas constant, crossovers & shortfall match Python."""
    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()

    py_ref = _run_python_reference_pipeline(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        base_fee_wei=base_fee_wei,
        inventory_reth_wei=inventory_wei,
        inventory_refill_cost_bps=refill_bps,
    )
    req = _build_joint_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        base_fee_wei=base_fee_wei,
        inventory_reth_wei=inventory_wei,
        inventory_refill_cost_bps=refill_bps,
    )
    rust_resp = bridge.evaluate_reth_joint_block(req)

    _assert_full_parity(py_ref, rust_resp)
    route_ids = [c["route_id"] for c in rust_resp["candidates"]]
    assert ("light_inventory" in route_ids) is expect_light
    if expect_light:
        light = next(c for c in rust_resp["candidates"] if c["route_id"] == "light_inventory")
        assert light["gas_used"] == DEFAULT_LIGHT_INVENTORY_GAS
        assert set(rust_resp["family_crossovers"].keys()) == {
            "direct_single__vs__light_inventory",
            "direct_single__vs__wsteth_two_hop",
            "light_inventory__vs__wsteth_two_hop",
        }
        if base_fee_wei >= 5 * GWEI and refill_bps == 5:
            assert rust_resp["decision"]["selected_route_id"] == "light_inventory"


# ---------------------------------------------------------------------------
# 4. Empirical pool_lifecycle_adjustments Parity Against apply_lifecycle_to_candidate
# ---------------------------------------------------------------------------


def test_joint_block_pool_lifecycle_adjustments_matches_apply_lifecycle_to_candidate_bit_for_bit(
    bridge: FastpathBridge,
) -> None:
    """Lifecycle-calibrated EV arbitration matches apply_lifecycle_to_candidate bit-for-bit."""
    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()

    # Build a synthetic lifecycle profile table and derive exact win/revert probs via Python's
    # canonical `apply_lifecycle_to_candidate` to prove zero drift against the Rust kernel.
    py_raw = _run_python_reference_pipeline(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
    )
    survival_by_key = {
        EKUBO_ETH_RETH_POOL_ID: 9_200,
        UNIV4_C1ACF514_POOL_ID: 4_500,
        UNIV4_E8CD99D0_POOL_ID: 5_000,
        q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: 2_500,
        q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: 2_000,
        "light_inventory": 5_000,
    }

    py_cal_candidates: list[RethBurnRouteCandidate] = []
    rust_adjustments: dict[str, dict[str, Any]] = {}
    for cand in py_raw["candidates"]:
        key = shadow.lifecycle_pool_key_for_candidate(cand)
        lag = 1 if cand.path_tier == "fast" else 2
        profile = {
            "sufficient_samples": True,
            "lag_metrics": {str(lag): {"survival_net_rate_bps": survival_by_key[key]}},
        }
        cal = apply_lifecycle_to_candidate(
            cand,
            profile,
            expected_inclusion_lag_blocks=lag,
            revert_share_of_miss_bps=2_500,
            allow_uncalibrated=False,
        )
        # Also test explicit revert_gas_used & opportunity_cost_wei on Ekubo!
        if key == EKUBO_ETH_RETH_POOL_ID:
            cal = RethBurnRouteCandidate(
                route_id=cal.route_id,
                route_family=cal.route_family,
                path_tier=cal.path_tier,
                venue=cal.venue,
                pool_ids=cal.pool_ids,
                reth_burn_wei=cal.reth_burn_wei,
                eth_in_wei=cal.eth_in_wei,
                gas_used=cal.gas_used,
                bribe_wei=cal.bribe_wei,
                extra_cost_wei=cal.extra_cost_wei,
                opportunity_cost_wei=12_345,
                win_prob_bps=cal.win_prob_bps,
                revert_prob_bps=cal.revert_prob_bps,
                revert_gas_used=95_000,
                requires_inventory_reth_wei=cal.requires_inventory_reth_wei,
            )
            rust_adjustments[key] = {
                "win_prob_bps": cal.win_prob_bps,
                "revert_prob_bps": cal.revert_prob_bps,
                "revert_gas_used": 95_000,
                "opportunity_cost_wei": 12_345,
            }
        else:
            rust_adjustments[key] = {
                "win_prob_bps": cal.win_prob_bps,
                "revert_prob_bps": cal.revert_prob_bps,
            }
        py_cal_candidates.append(cal)

    epoch = f"block:{BLK_NUMBER}:probe:{PROBE_RETH_WEI}:lifecycle"
    py_cal_dec = arbitrate_reth_burn_routes(
        block_number=BLK_NUMBER,
        block_hash=BLK_HASH,
        collateral_epoch_id=epoch,
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=OBS_BASE_FEE_WEI,
        candidates=tuple(py_cal_candidates),
        inventory_reth_wei=PROBE_RETH_WEI,
        min_net_profit_wei=DEFAULT_MIN_NET_PROFIT_WEI,
        max_bribe_share_bps=DEFAULT_MAX_BRIBE_SHARE_BPS,
    )

    req = _build_joint_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
        pool_lifecycle_adjustments=rust_adjustments,
        collateral_epoch_id=epoch,
    )
    rust_resp = bridge.evaluate_reth_joint_block(req)

    _assert_no_floats(rust_resp)
    _assert_locked_flags(rust_resp)
    assert verify_decision_seal(rust_resp["decision"]) is True
    assert rust_resp["decision"]["decision_sha256"] == py_cal_dec.decision_sha256
    assert rust_resp["decision"] == py_cal_dec.to_dict()
    assert rust_resp["decision"]["selected_route_id"] == f"direct_single:{EKUBO_ETH_RETH_VENUE}"
    assert rust_resp["lifecycle_adjusted_pool_ids"] == sorted(survival_by_key.keys())


# ---------------------------------------------------------------------------
# 5. Edge Cases: include_crossovers=False, Empty Stress, All-Unusable Block
# ---------------------------------------------------------------------------


def test_joint_block_edge_cases_no_crossovers_empty_stress_and_zero_candidates(
    bridge: FastpathBridge,
) -> None:
    """include_crossovers=False, empty stress, and all-unusable 0-candidate block match 100%."""
    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()

    py_no_x = _run_python_reference_pipeline(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        stress_base_fees_wei=(),
        include_crossovers=False,
    )
    req_no_x = _build_joint_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        stress_base_fees_wei=(),
        include_crossovers=False,
    )
    rust_no_x = bridge.evaluate_reth_joint_block(req_no_x)
    _assert_full_parity(py_no_x, rust_no_x)
    assert rust_no_x["family_crossovers"] == {}
    assert rust_no_x["stress_regimes"] == []

    # All direct + 2-hop pools unusable -> 0 candidates, light_inventory omitted even w/ inventory!
    dead_direct = _build_direct_pools(ekubo_usable=False, c1_usable=False, e8_usable=False)
    dead_ekubo, dead_v4 = _build_wsteth_states(usable=False)
    py_dead = _run_python_reference_pipeline(
        direct_pools=dead_direct,
        wsteth_ekubo=dead_ekubo,
        wsteth_v4=dead_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
    )
    req_dead = _build_joint_request(
        direct_pools=dead_direct,
        wsteth_ekubo=dead_ekubo,
        wsteth_v4=dead_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
    )
    rust_dead = bridge.evaluate_reth_joint_block(req_dead)
    _assert_full_parity(py_dead, rust_dead)
    assert rust_dead["candidates"] == []
    assert rust_dead["decision"]["has_eligible_route"] is False
    assert rust_dead["decision"]["selected"] is None
    assert rust_dead["family_crossovers"] == {}


# ---------------------------------------------------------------------------
# 6. Compact vs Verbose Equivalence & Hostile Fail-Closed Suite
# ---------------------------------------------------------------------------


def test_joint_block_compact_vs_verbose_equivalence_and_hostile_fail_closed(
    bridge: FastpathBridge,
) -> None:
    """Compact & verbose wires decode identically; hostile inputs & tampered seals fail closed."""
    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()
    valid_req = _build_joint_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
    )

    # 6a. Exact equivalence between verbose wire and compact wire.
    san = _sanitize_reth_joint_block_value(valid_req, "request")
    assert isinstance(san, dict)
    raw_verbose = _call_raw_c_abi(bridge, pydantic_core.to_json(san))
    assert raw_verbose["ok"] is True
    assert raw_verbose["result"]["schema"] == "oasis.rust-reth-joint-block.v1"

    raw_compact = _call_raw_c_abi(bridge, pydantic_core.to_json({**san, "compact_wire": True}))
    assert raw_compact["ok"] is True
    assert raw_compact["result"]["schema"] == "oasis.rust-reth-joint-block.compact.v1"

    dec_verbose = _decode_reth_joint_block_result(raw_verbose["result"])
    dec_compact = _decode_reth_joint_block_compact(raw_compact["result"])
    assert dec_compact == dec_verbose
    assert bridge.evaluate_reth_joint_block(valid_req) == dec_verbose

    # 6b. Python sanitizer rejections (floats, disallowed bools, Decimal, non-mapping).
    with pytest.raises(TypeError):
        bridge.evaluate_reth_joint_block(["not", "a", "mapping"])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="float"):
        bridge.evaluate_reth_joint_block({**valid_req, "probe_size_reth_wei": 1.5})
    with pytest.raises(TypeError, match="float"):
        bridge.evaluate_reth_joint_block({**valid_req, "base_fee_wei": 0.5})
    with pytest.raises(TypeError, match="bool"):
        bridge.evaluate_reth_joint_block({**valid_req, "probe_size_reth_wei": True})
    with pytest.raises(TypeError, match="bool"):
        bridge.evaluate_reth_joint_block({**valid_req, "inventory_refill_cost_bps": False})
    with pytest.raises(TypeError):
        bridge.evaluate_reth_joint_block({**valid_req, "exchange_rate_wad": Decimal(RATE_WAD)})

    # 6c. Caller-supplied internal compact_wire flag rejected fail-closed at root and nested.
    with pytest.raises(FastpathCallError, match="compact_wire"):
        bridge.evaluate_reth_joint_block({**valid_req, "compact_wire": True})
    bad_nested_cw = copy.deepcopy(valid_req)
    bad_nested_cw["wsteth_two_hop"]["compact_wire"] = True
    with pytest.raises(FastpathCallError, match="compact_wire"):
        bridge.evaluate_reth_joint_block(bad_nested_cw)

    # 6d. Interior NUL byte rejected before C-ABI call.
    with pytest.raises(FastpathCallError, match="NUL"):
        bridge.evaluate_reth_joint_block({**valid_req, "collateral_epoch_id": "epoch\x00evil"})

    # 6e. Unknown fields, missing fields, invalid lifecycle & mismatched exchange rate rejected.
    with pytest.raises(FastpathCallError, match="unknown field"):
        bridge.evaluate_reth_joint_block({**valid_req, "rogue_key": 1})

    missing_field = dict(valid_req)
    missing_field.pop("base_fee_wei")
    with pytest.raises(FastpathCallError, match="base_fee_wei"):
        bridge.evaluate_reth_joint_block(missing_field)

    bad_rate = copy.deepcopy(valid_req)
    bad_rate["wsteth_two_hop"]["exchange_rate_wad"] = RATE_WAD + 1
    with pytest.raises(FastpathCallError, match="exchange_rate_wad"):
        bridge.evaluate_reth_joint_block(bad_rate)

    bad_probe = copy.deepcopy(valid_req)
    bad_probe["wsteth_two_hop"]["reth_out_sizes_wei"] = [10_000_000_000_000_000]
    with pytest.raises(FastpathCallError, match="probe_size_reth_wei"):
        bridge.evaluate_reth_joint_block(bad_probe)

    with pytest.raises(FastpathCallError, match="10000"):
        bridge.evaluate_reth_joint_block(
            {
                **valid_req,
                "pool_lifecycle_adjustments": {
                    EKUBO_ETH_RETH_POOL_ID: {"win_prob_bps": 6_000, "revert_prob_bps": 4_001}
                },
            }
        )

    with pytest.raises(FastpathCallError, match="lowercase"):
        bridge.evaluate_reth_joint_block(
            {
                **valid_req,
                "pool_lifecycle_adjustments": {
                    EKUBO_ETH_RETH_POOL_ID.upper(): {
                        "win_prob_bps": 5_000,
                        "revert_prob_bps": 1_000,
                    }
                },
            }
        )

    # 6f. Raw C-ABI null pointer, empty string, and malformed JSON fail closed.
    assert _call_raw_c_abi(bridge, None)["ok"] is False
    assert _call_raw_c_abi(bridge, b"")["ok"] is False
    assert _call_raw_c_abi(bridge, b"{not-json")["ok"] is False

    # 6g. Tampered authority flags, schemas, unknown keys, and bad seals rejected in BOTH decoders!
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        with pytest.raises(FastpathCallError, match=flag):
            _decode_reth_joint_block_compact({**raw_compact["result"], flag: True})
        with pytest.raises(FastpathCallError, match=flag):
            _decode_reth_joint_block_result({**raw_verbose["result"], flag: True})

    with pytest.raises(FastpathCallError, match="schema"):
        _decode_reth_joint_block_compact({**raw_compact["result"], "schema": "tampered.v1"})
    with pytest.raises(FastpathCallError, match="schema"):
        _decode_reth_joint_block_result({**raw_verbose["result"], "schema": "tampered.v1"})
    with pytest.raises(FastpathCallError, match="key mismatch"):
        _decode_reth_joint_block_compact({**raw_compact["result"], "rogue": 1})
    with pytest.raises(FastpathCallError, match="key mismatch"):
        _decode_reth_joint_block_result({**raw_verbose["result"], "rogue": 1})

    # Tampered primary decision_sha256 (wrong digest AND non-hex) fails closed!
    bad_compact_sha = copy.deepcopy(raw_compact["result"])
    bad_compact_sha["arbiter"][2][0][4] = "0" * 64
    with pytest.raises(FastpathCallError, match="decision_sha256 verification failed"):
        _decode_reth_joint_block_compact(bad_compact_sha)

    bad_compact_hex = copy.deepcopy(raw_compact["result"])
    bad_compact_hex["arbiter"][2][0][4] = "not-a-sha256"
    with pytest.raises(FastpathCallError, match="invalid decision_sha256"):
        _decode_reth_joint_block_compact(bad_compact_hex)

    bad_verbose_sha = copy.deepcopy(raw_verbose["result"])
    bad_verbose_sha["decision"]["decision_sha256"] = "f" * 64
    with pytest.raises(FastpathCallError, match="decision_sha256 verification failed"):
        _decode_reth_joint_block_result(bad_verbose_sha)

    # Tampered stress_regimes[0] decision_sha256 fails closed!
    bad_stress_sha = copy.deepcopy(raw_compact["result"])
    bad_stress_sha["arbiter"][2][1][4] = "a" * 64
    with pytest.raises(FastpathCallError, match="stress_regimes\\[0\\] decision_sha256"):
        _decode_reth_joint_block_compact(bad_stress_sha)

    # Mutated EV payload (both native int and canonical str) with original sha256 fails closed!
    bad_ev_tamper_int = copy.deepcopy(raw_compact["result"])
    orig_ev = int(bad_ev_tamper_int["arbiter"][4][0])
    bad_ev_tamper_int["arbiter"][4][0] = orig_ev + 1
    with pytest.raises(FastpathCallError, match="decision_sha256 verification failed"):
        _decode_reth_joint_block_compact(bad_ev_tamper_int)

    bad_ev_tamper_str = copy.deepcopy(raw_compact["result"])
    bad_ev_tamper_str["arbiter"][4][0] = str(orig_ev + 1)
    with pytest.raises(FastpathCallError, match="decision_sha256 verification failed"):
        _decode_reth_joint_block_compact(bad_ev_tamper_str)

    # 6h. Missing C-ABI export fails closed cleanly.
    saved = bridge._eval_reth_joint_block_fn
    try:
        bridge._eval_reth_joint_block_fn = None
        with pytest.raises(FastpathCallError, match="oasis_evaluate_reth_joint_block_json"):
            bridge.evaluate_reth_joint_block(valid_req)
    finally:
        bridge._eval_reth_joint_block_fn = saved


def test_joint_block_compact_wire_hostile_corruption_and_parity_edge_cases(
    bridge: FastpathBridge,
) -> None:
    """Exhaustive hostile compact-wire corruption (arity, strtab, float, bool, authority, sha256)
    and compact == verbose bit-for-bit parity across boundary, unusable, and lifecycle blocks."""
    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()
    valid_req = _build_joint_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
        pool_lifecycle_adjustments={
            EKUBO_ETH_RETH_POOL_ID: {
                "win_prob_bps": 9_000,
                "revert_prob_bps": 500,
                "revert_gas_used": 95_000,
                "opportunity_cost_wei": 12_345,
            }
        },
        collateral_epoch_id='epoch:quoted"26734269\\é',
    )

    # Bit-for-bit equivalence on lifecycle + escaped/non-ASCII epoch_id + all-unusable + no-xover.
    for case_req in (
        valid_req,
        _build_joint_request(
            direct_pools=_build_direct_pools(e8_liq=DIRECT_V4_E8_SHALLOW_LIQ),
            wsteth_ekubo=wsteth_ekubo,
            wsteth_v4=wsteth_v4,
            include_crossovers=False,
            stress_base_fees_wei=(),
        ),
        _build_joint_request(
            direct_pools=_build_direct_pools(ekubo_usable=False, c1_usable=False, e8_usable=False),
            wsteth_ekubo=_build_wsteth_states(usable=False)[0],
            wsteth_v4=_build_wsteth_states(usable=False)[1],
            inventory_reth_wei=PROBE_RETH_WEI,
        ),
    ):
        san = _sanitize_reth_joint_block_value(case_req, "request")
        assert isinstance(san, dict)
        raw_v = _call_raw_c_abi(bridge, pydantic_core.to_json(san))
        raw_c = _call_raw_c_abi(bridge, pydantic_core.to_json({**san, "compact_wire": True}))
        assert raw_v["ok"] is True and raw_c["ok"] is True
        dec_v = _decode_reth_joint_block_result(raw_v["result"])
        dec_c = _decode_reth_joint_block_compact(raw_c["result"])
        assert dec_c == dec_v
        _assert_no_floats(dec_c)

    # Base compact payload for hostile mutation tests.
    san = _sanitize_reth_joint_block_value(valid_req, "request")
    assert isinstance(san, dict)
    base_compact: dict[str, Any] = _call_raw_c_abi(
        bridge, pydantic_core.to_json({**san, "compact_wire": True})
    )["result"]
    assert _decode_reth_joint_block_compact(base_compact)["execution_eligible"] is False

    # 1. Wrong tuple arities & flat buffer truncation/overlength fail closed.
    bad_meta = copy.deepcopy(base_compact)
    bad_meta["meta"].pop()
    with pytest.raises(FastpathCallError, match="11-element"):
        _decode_reth_joint_block_compact(bad_meta)

    bad_dq = copy.deepcopy(base_compact)
    bad_dq["direct_quotes"][0].pop()
    with pytest.raises(FastpathCallError, match="10-element"):
        _decode_reth_joint_block_compact(bad_dq)

    bad_wst = copy.deepcopy(base_compact)
    bad_wst["wsteth_two_hop"].pop()
    with pytest.raises(FastpathCallError, match="18-element"):
        _decode_reth_joint_block_compact(bad_wst)

    bad_wrm = copy.deepcopy(base_compact)
    bad_wrm["wsteth_two_hop"][12].pop()
    with pytest.raises(FastpathCallError, match="w_rm"):
        _decode_reth_joint_block_compact(bad_wrm)

    bad_wmode = copy.deepcopy(base_compact)
    bad_wmode["wsteth_two_hop"][12][3] = 9
    with pytest.raises(FastpathCallError, match="invalid pool mode"):
        _decode_reth_joint_block_compact(bad_wmode)

    # Truncated and trailing-element flat buffers in wsteth_two_hop fail closed!
    for buf_idx in (13, 14, 15, 16, 17):
        if base_compact["wsteth_two_hop"][buf_idx]:
            trunc_w = copy.deepcopy(base_compact)
            trunc_w["wsteth_two_hop"][buf_idx].pop()
            with pytest.raises(FastpathCallError, match="truncated flat buffer"):
                _decode_reth_joint_block_compact(trunc_w)
        over_w = copy.deepcopy(base_compact)
        over_w["wsteth_two_hop"][buf_idx].append(0)
        with pytest.raises(FastpathCallError, match="flat buffer length mismatch"):
            _decode_reth_joint_block_compact(over_w)

    bad_arb = copy.deepcopy(base_compact)
    bad_arb["arbiter"].pop()
    with pytest.raises(FastpathCallError, match="7-element"):
        _decode_reth_joint_block_compact(bad_arb)

    bad_cand = copy.deepcopy(base_compact)
    bad_cand["arbiter"][0][0].pop()
    with pytest.raises(FastpathCallError, match="17-element"):
        _decode_reth_joint_block_compact(bad_cand)

    bad_xover = copy.deepcopy(base_compact)
    bad_xover["arbiter"][1][0].pop()
    with pytest.raises(FastpathCallError, match="8-element"):
        _decode_reth_joint_block_compact(bad_xover)

    bad_dec = copy.deepcopy(base_compact)
    bad_dec["arbiter"][2][0].pop()
    with pytest.raises(FastpathCallError, match="5-element"):
        _decode_reth_joint_block_compact(bad_dec)

    bad_empty_decs = copy.deepcopy(base_compact)
    bad_empty_decs["arbiter"][2] = []
    with pytest.raises(FastpathCallError, match="section types invalid"):
        _decode_reth_joint_block_compact(bad_empty_decs)

    # Truncated and trailing-element flat buffers in arbiter fail closed!
    for arb_idx in (3, 4):
        trunc_a = copy.deepcopy(base_compact)
        trunc_a["arbiter"][arb_idx].pop()
        with pytest.raises(FastpathCallError, match="truncated flat buffer"):
            _decode_reth_joint_block_compact(trunc_a)

        over_a = copy.deepcopy(base_compact)
        over_a["arbiter"][arb_idx].append(0)
        with pytest.raises(FastpathCallError, match="flat buffer length mismatch"):
            _decode_reth_joint_block_compact(over_a)

    bad_aef_odd = copy.deepcopy(base_compact)
    bad_aef_odd["arbiter"][5].pop()
    with pytest.raises(FastpathCallError, match="a_ef"):
        _decode_reth_joint_block_compact(bad_aef_odd)

    bad_aef_over = copy.deepcopy(base_compact)
    bad_aef_over["arbiter"][5].extend([7, -1])
    with pytest.raises(FastpathCallError, match="flat buffer length mismatch"):
        _decode_reth_joint_block_compact(bad_aef_over)

    bad_aef_flag = copy.deepcopy(base_compact)
    bad_aef_flag["arbiter"][5][0] = 8
    with pytest.raises(FastpathCallError, match="invalid flags"):
        _decode_reth_joint_block_compact(bad_aef_flag)

    bad_aef_rej = copy.deepcopy(base_compact)
    bad_aef_rej["arbiter"][5][1] = len(base_compact["strs"])
    with pytest.raises(FastpathCallError, match="string table index"):
        _decode_reth_joint_block_compact(bad_aef_rej)

    # Invalid crossover table index (OOB, negative, bool, float) fails closed!
    for bad_xi in (len(base_compact["arbiter"][1]), -1, True, 0.0, "0"):
        bad_dec_xi = copy.deepcopy(base_compact)
        bad_dec_xi["arbiter"][2][0][3] = bad_xi
        with pytest.raises(FastpathCallError, match="crossover table index"):
            _decode_reth_joint_block_compact(bad_dec_xi)

        bad_fx_xi = copy.deepcopy(base_compact)
        bad_fx_xi["arbiter"][6][0][1] = bad_xi
        with pytest.raises(FastpathCallError, match="crossover table index"):
            _decode_reth_joint_block_compact(bad_fx_xi)

    # 2. Invalid string table & invalid string table indices (OOB, neg, bool, float, empty str).
    bad_strtab_empty = copy.deepcopy(base_compact)
    bad_strtab_empty["strs"][0] = ""
    with pytest.raises(FastpathCallError, match="strs"):
        _decode_reth_joint_block_compact(bad_strtab_empty)

    for bad_idx in (len(base_compact["strs"]), -1, True, 0.0, "0", None):
        bad_meta_si = copy.deepcopy(base_compact)
        bad_meta_si["meta"][1] = bad_idx
        with pytest.raises(FastpathCallError, match="string table index"):
            _decode_reth_joint_block_compact(bad_meta_si)

        bad_dq_si = copy.deepcopy(base_compact)
        bad_dq_si["direct_quotes"][0][0] = bad_idx
        with pytest.raises(FastpathCallError, match="string table index"):
            _decode_reth_joint_block_compact(bad_dq_si)

        bad_cand_si = copy.deepcopy(base_compact)
        bad_cand_si["arbiter"][0][0][0] = bad_idx
        with pytest.raises(FastpathCallError, match="string table index"):
            _decode_reth_joint_block_compact(bad_cand_si)

        bad_adj_si = copy.deepcopy(base_compact)
        bad_adj_si["lifecycle_adjusted_pool_ids"][0] = bad_idx
        with pytest.raises(FastpathCallError, match="string table index"):
            _decode_reth_joint_block_compact(bad_adj_si)

    # 3. Float injection, bool injection & None-in-nonnull into numeric flat slots fail closed!
    for bad_num in (1.0, 1.5, True, False, "01", "-0", "+5", " 5", -1, None):
        bad_probe = copy.deepcopy(base_compact)
        bad_probe["meta"][3] = bad_num
        with pytest.raises(FastpathCallError, match="unsigned integer"):
            _decode_reth_joint_block_compact(bad_probe)

        bad_wst_u = copy.deepcopy(base_compact)
        bad_wst_u["wsteth_two_hop"][13][1] = bad_num
        with pytest.raises(FastpathCallError, match="unsigned integer"):
            _decode_reth_joint_block_compact(bad_wst_u)

        bad_arb_u = copy.deepcopy(base_compact)
        bad_arb_u["arbiter"][3][1] = bad_num
        with pytest.raises(FastpathCallError, match="unsigned integer"):
            _decode_reth_joint_block_compact(bad_arb_u)

    for bad_ou in (1.0, True, False, "01", -1):
        bad_wst_ou = copy.deepcopy(base_compact)
        bad_wst_ou["wsteth_two_hop"][14][0] = bad_ou
        with pytest.raises(FastpathCallError, match="unsigned integer"):
            _decode_reth_joint_block_compact(bad_wst_ou)

    for bad_signed in (1.0, True, False, "01", "-0", "+5", " -1", None):
        bad_evf = copy.deepcopy(base_compact)
        bad_evf["arbiter"][4][0] = bad_signed
        with pytest.raises(FastpathCallError, match="signed integer"):
            _decode_reth_joint_block_compact(bad_evf)

        bad_c_gs = copy.deepcopy(base_compact)
        bad_c_gs["arbiter"][0][0][15] = bad_signed
        with pytest.raises(FastpathCallError, match="signed integer"):
            _decode_reth_joint_block_compact(bad_c_gs)

        bad_ws = copy.deepcopy(base_compact)
        bad_ws["wsteth_two_hop"][15][0] = bad_signed
        with pytest.raises(FastpathCallError, match="signed integer"):
            _decode_reth_joint_block_compact(bad_ws)

    # Canonical decimal strings inside flat buffers still decode identically via strict slow path!
    str_encoded = copy.deepcopy(base_compact)
    str_encoded["wsteth_two_hop"][13][0] = str(str_encoded["wsteth_two_hop"][13][0])
    str_encoded["arbiter"][3][1] = str(str_encoded["arbiter"][3][1])
    str_encoded["arbiter"][4][0] = str(str_encoded["arbiter"][4][0])
    assert _decode_reth_joint_block_compact(str_encoded) == _decode_reth_joint_block_compact(
        base_compact
    )

    bad_c_gs_seal = copy.deepcopy(base_compact)
    bad_c_gs_seal["arbiter"][0][0][15] = int(bad_c_gs_seal["arbiter"][0][0][15]) + 1
    with pytest.raises(FastpathCallError, match="decision_sha256 verification failed"):
        _decode_reth_joint_block_compact(bad_c_gs_seal)

    bad_c_inv = copy.deepcopy(base_compact)
    bad_c_inv["arbiter"][0][0][16] = 1
    with pytest.raises(FastpathCallError, match="scalar/enum check failed"):
        _decode_reth_joint_block_compact(bad_c_inv)

    # 4. Tampered authority flags and mismatched decision base_fee_wei fail closed!
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        with pytest.raises(FastpathCallError, match=flag):
            _decode_reth_joint_block_compact({**base_compact, flag: True})

    bad_bf_mismatch = copy.deepcopy(base_compact)
    bad_bf_mismatch["arbiter"][2][0][0] = int(bad_bf_mismatch["meta"][5]) + 1
    with pytest.raises(FastpathCallError, match="disagrees with root context"):
        _decode_reth_joint_block_compact(bad_bf_mismatch)

    # 5. Duplicate family_crossovers key fails closed!
    bad_dup_fx = copy.deepcopy(base_compact)
    bad_dup_fx["arbiter"][6].append(copy.deepcopy(bad_dup_fx["arbiter"][6][0]))
    with pytest.raises(FastpathCallError, match="duplicate family_crossovers"):
        _decode_reth_joint_block_compact(bad_dup_fx)


# ---------------------------------------------------------------------------
# 7. Release Latency Benchmark (Single-FFI vs Full Python Reference Pipeline)
# ---------------------------------------------------------------------------


def test_reth_joint_block_single_ffi_release_latency(bridge: FastpathBridge) -> None:
    """Measure full 3-direct + 19-size wstETH + arbiter + 4-stress + xovers single-FFI latency."""
    if "release" not in bridge.lib_path.parts:
        pytest.skip(f"release binary required for latency assertion; loaded {bridge.lib_path}")

    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()
    req = _build_joint_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
    )

    # Warmup 20 calls.
    for _ in range(20):
        resp = bridge.evaluate_reth_joint_block(req)
        assert resp["execution_eligible"] is False
        assert len(resp["wsteth_two_hop"]["results"]) == 19
        assert len(resp["stress_regimes"]) == 4

    # Measure 200 end-to-end single-FFI calls via FastpathBridge.evaluate_reth_joint_block.
    total_ns: list[int] = []
    for _ in range(200):
        t0 = time.perf_counter_ns()
        resp = bridge.evaluate_reth_joint_block(req)
        total_ns.append(time.perf_counter_ns() - t0)
        assert resp["release_permitted"] is False

    # Measure phase breakdown (py_enc, ffi, py_dec).
    raw_fn = bridge._eval_reth_joint_block_fn
    assert raw_fn is not None
    enc_ns: list[int] = []
    ffi_ns: list[int] = []
    dec_ns: list[int] = []
    for _ in range(200):
        t0 = time.perf_counter_ns()
        sanitized = _sanitize_reth_joint_block_value(req, "request")
        assert isinstance(sanitized, dict)
        encoded = pydantic_core.to_json({**sanitized, "compact_wire": True})
        t1 = time.perf_counter_ns()
        ptr = raw_fn(encoded)
        assert ptr
        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            bridge._free_fn(ptr)
        assert raw_bytes is not None
        t2 = time.perf_counter_ns()
        parsed: Any = pydantic_core.from_json(raw_bytes, allow_inf_nan=False, cache_strings="none")
        decoded = _decode_reth_joint_block_compact(parsed["result"])
        t3 = time.perf_counter_ns()
        assert decoded["release_permitted"] is False
        enc_ns.append(t1 - t0)
        ffi_ns.append(t2 - t1)
        dec_ns.append(t3 - t2)

    # Measure full Python reference pipeline (30 runs after 3 warmups).
    for _ in range(3):
        _run_python_reference_pipeline(
            direct_pools=direct_pools,
            wsteth_ekubo=wsteth_ekubo,
            wsteth_v4=wsteth_v4,
            inventory_reth_wei=PROBE_RETH_WEI,
        )
    py_ns: list[int] = []
    for _ in range(30):
        t0 = time.perf_counter_ns()
        py_out = _run_python_reference_pipeline(
            direct_pools=direct_pools,
            wsteth_ekubo=wsteth_ekubo,
            wsteth_v4=wsteth_v4,
            inventory_reth_wei=PROBE_RETH_WEI,
        )
        py_ns.append(time.perf_counter_ns() - t0)
        assert py_out["decision"].execution_eligible is False

    total_ns.sort()
    p50_ms = statistics.median(total_ns) / 1_000_000.0
    p95_ms = total_ns[189] / 1_000_000.0
    py_enc_ms = statistics.median(enc_ns) / 1_000_000.0
    ffi_ms = statistics.median(ffi_ns) / 1_000_000.0
    py_dec_ms = statistics.median(dec_ns) / 1_000_000.0
    py_p50_ms = statistics.median(py_ns) / 1_000_000.0
    speedup = py_p50_ms / p50_ms if p50_ms > 0 else 0.0

    print(
        f"reth_joint_block_single_ffi_release_latency: "
        f"py_enc_ms={py_enc_ms:.4f}ms ffi_ms={ffi_ms:.4f}ms py_dec_ms={py_dec_ms:.4f}ms "
        f"total_p50_ms={p50_ms:.4f}ms total_p95_ms={p95_ms:.4f}ms "
        f"py_p50_ms={py_p50_ms:.4f}ms speedup_vs_python={speedup:.2f}x"
    )
    assert p50_ms < 2.0, f"expected release p50 < 2.0ms, got p50={p50_ms:.4f}ms p95={p95_ms:.4f}ms"


# ---------------------------------------------------------------------------
# 8. Hot-Path Slim-Verdict Kernel Parity, Hostile Fail-Closed & Sub-150us Benchmark
# ---------------------------------------------------------------------------


def _call_raw_verdict_c_abi(
    bridge: FastpathBridge, raw_bytes: bytes | None, length: int | None = None
) -> dict[str, Any]:
    raw_fn = bridge._eval_reth_joint_block_verdict_fn
    assert raw_fn is not None
    req_len = 0 if raw_bytes is None else (len(raw_bytes) if length is None else length)
    ptr = raw_fn(raw_bytes, req_len)
    assert ptr
    try:
        out_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
    finally:
        bridge._free_fn(ptr)
    assert out_bytes is not None
    parsed: Any = json.loads(out_bytes.decode("utf-8"))
    assert isinstance(parsed, dict)
    return parsed


def _assert_verdict_full_and_python_parity(
    py_ref: Mapping[str, Any],
    full_resp: Mapping[str, Any],
    verdict: Mapping[str, Any],
) -> None:
    """Assert 0-wei + exact decision_sha256 bit-for-bit parity of the slim verdict against
    BOTH the full Rust `evaluate_reth_joint_block` output AND the Python reference pipeline."""
    _assert_no_floats(verdict)
    _assert_locked_flags(verdict)
    assert verdict["schema"] == "oasis.rust-reth-joint-block-verdict.v1"
    assert verdict["chain_id"] == 1
    assert verdict["block_number"] == full_resp["block_number"]
    assert verdict["base_fee_wei"] == full_resp["base_fee_wei"]
    assert verdict["probe_size_reth_wei"] == full_resp["probe_size_reth_wei"]

    py_dec = py_ref["decision"]
    full_dec = full_resp["decision"]
    assert verdict["decision_sha256"] == full_dec["decision_sha256"] == py_dec.decision_sha256
    assert verdict["has_winner"] == full_dec["has_eligible_route"] == py_dec.has_eligible_route

    # 1. Winner parity (12 fields).
    if not verdict["has_winner"]:
        assert verdict["winner"] is None
        assert full_dec["selected"] is None
        assert py_dec.selected is None
    else:
        w = verdict["winner"]
        full_sel = full_dec["selected"]
        py_sel = py_dec.selected
        assert w is not None and full_sel is not None and py_sel is not None
        py_sel_d = py_sel.to_dict()
        assert w["route_family"] == full_sel["route_family"] == py_sel_d["route_family"]
        assert w["route_id"] == full_sel["route_id"] == py_sel_d["route_id"]
        assert w["venue"] == full_sel["venue"] == py_sel_d["venue"]
        assert w["path_tier"] == full_sel["path_tier"] == py_sel_d["path_tier"]
        assert w["gross_profit_wei"] == full_sel["gross_spread_wei"] == py_sel_d["gross_spread_wei"]
        assert w["gas_cost_wei"] == full_sel["gas_cost_wei"] == py_sel_d["gas_cost_wei"]
        assert w["expected_net_profit_wei"] == full_sel["ev_floor_wei"] == py_sel_d["ev_floor_wei"]
        assert (
            w["max_bid_capacity_wei"]
            == full_sel["max_bid_capacity_wei"]
            == py_sel_d["max_bid_capacity_wei"]
        )
        assert (
            w["policy_max_bribe_wei"]
            == full_sel["policy_max_bribe_wei"]
            == py_sel_d["policy_max_bribe_wei"]
        )
        assert w["estimated_gas"] == full_sel["candidate"]["gas_used"] == py_sel.candidate.gas_used
        assert w["is_eligible"] is True
        assert full_sel["eligible"] is True and py_sel.eligible is True
        win_key = shadow.lifecycle_pool_key_for_candidate(py_sel.candidate)
        expected_cal = win_key in set(full_resp["lifecycle_adjusted_pool_ids"])
        assert w["lifecycle_calibrated"] is expected_cal

    # 2. Winning quote parity (7 fields).
    wq = verdict["winning_quote"]
    quoted_direct = [
        dq
        for dq in full_resp["direct_quotes"]
        if dq["status"] == "quoted" and dq["eth_in_wei"] is not None
    ]
    assert wq["direct_pools_quoted"] == len(quoted_direct)
    if not quoted_direct:
        assert wq["direct_best_pool_id"] is None
        assert wq["direct_best_eth_in_wei"] is None
    else:
        best_dq = min(quoted_direct, key=lambda dq: (dq["eth_in_wei"], dq["pool_id"]))
        assert wq["direct_best_pool_id"] == best_dq["pool_id"]
        assert wq["direct_best_eth_in_wei"] == best_dq["eth_in_wei"]

    probe_size = full_resp["probe_size_reth_wei"]
    rust_rows = full_resp["wsteth_two_hop"]["results"]
    probe_row = next(r for r in rust_rows if r["reth_out_wei"] == probe_size)
    py_probe_lvl = next(
        lvl for lvl in py_ref["wsteth_ladder"]["levels"] if int(lvl["reth_out_wei"]) == probe_size
    )
    assert wq["two_hop_probe_eth_in_wei"] == probe_row["eth_in_wei"]
    assert wq["two_hop_probe_eth_in_wei"] == (
        None if py_probe_lvl["best_eth_in_wei"] is None else int(py_probe_lvl["best_eth_in_wei"])
    )
    assert wq["two_hop_probe_wsteth_wei"] == probe_row["wsteth_intermediate_wei"]
    assert wq["two_hop_probe_wsteth_wei"] == (
        None
        if py_probe_lvl["best_wsteth_intermediate_wei"] is None
        else int(py_probe_lvl["best_wsteth_intermediate_wei"])
    )
    assert wq["two_hop_rungs_quoted"] == sum(1 for r in rust_rows if r["status"] == "quoted")
    assert wq["two_hop_rungs_quoted"] == sum(
        1 for lvl in py_ref["wsteth_ladder"]["levels"] if lvl["best_status"] == "quoted"
    )
    assert wq["eth_redeemed_wei"] == full_dec["eth_redeemed_wei"] == py_dec.eth_redeemed_wei

    # 3. Stress verdicts parity (exact order).
    sv_list = verdict["stress_verdicts"]
    assert len(sv_list) == len(full_resp["stress_regimes"]) == len(py_ref["stress_regimes"])
    for sv, full_sr, py_sr in zip(
        sv_list, full_resp["stress_regimes"], py_ref["stress_regimes"], strict=True
    ):
        py_sr_d = py_sr.to_dict()
        assert sv["base_fee_wei"] == full_sr["base_fee_wei"] == py_sr_d["base_fee_wei"]
        assert sv["decision_sha256"] == full_sr["decision_sha256"] == py_sr_d["decision_sha256"]
        assert (
            sv["winner_route_family"]
            == full_sr["selected_route_family"]
            == py_sr_d["selected_route_family"]
        )
        assert sv["winner_route_id"] == full_sr["selected_route_id"] == py_sr_d["selected_route_id"]
        if full_sr["selected"] is None:
            assert py_sr_d["selected"] is None
            assert sv["winner_expected_net_profit_wei"] is None
            assert sv["winner_policy_max_bribe_wei"] is None
        else:
            assert py_sr_d["selected"] is not None
            assert (
                sv["winner_expected_net_profit_wei"]
                == full_sr["selected"]["ev_floor_wei"]
                == py_sr_d["selected"]["ev_floor_wei"]
            )
            assert (
                sv["winner_policy_max_bribe_wei"]
                == full_sr["selected"]["policy_max_bribe_wei"]
                == py_sr_d["selected"]["policy_max_bribe_wei"]
            )

    # 4. Crossovers parity (exact {numerator, denominator} or null).
    xv_list = verdict["crossovers"]
    assert len(xv_list) == len(full_resp["family_crossovers"]) == len(py_ref["family_crossovers"])
    expected_keys = sorted(full_resp["family_crossovers"].keys())
    actual_keys = [f"{x['family_a']}__vs__{x['family_b']}" for x in xv_list]
    assert actual_keys == expected_keys
    for xv, pk in zip(xv_list, expected_keys, strict=True):
        assert (
            xv["crossover_base_fee_wei"]
            == full_resp["family_crossovers"][pk]["crossover_exact_wei"]
            == py_ref["family_crossovers"][pk]["crossover_exact_wei"]
        )


def test_joint_block_verdict_full_and_python_parity_across_regimes(
    bridge: FastpathBridge,
) -> None:
    """Slim verdict matches full Rust evaluate_reth_joint_block AND Python bit-for-bit across
    0-wei inventory, light inventory, shallow/unusable pools, no crossovers, and zero-winner."""
    assert bridge._eval_reth_joint_block_verdict_fn is not None
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()

    # Case A: 0-wei inventory, all 3 direct pools deep, 19 two-hop rungs, 4 stress regimes.
    direct_deep = _build_direct_pools()
    req_zero = _build_joint_request(
        direct_pools=direct_deep,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=0,
    )
    py_zero = _run_python_reference_pipeline(
        direct_pools=direct_deep,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=0,
    )
    full_zero = bridge.evaluate_reth_joint_block(req_zero)
    verdict_zero = bridge.evaluate_reth_joint_block_verdict(req_zero)
    _assert_verdict_full_and_python_parity(py_zero, full_zero, verdict_zero)
    assert verdict_zero["has_winner"] is True
    assert verdict_zero["winning_quote"]["direct_pools_quoted"] == 3
    assert len(full_zero["wsteth_two_hop"]["results"]) == 19
    assert verdict_zero["winning_quote"]["two_hop_rungs_quoted"] == 13
    assert len(verdict_zero["stress_verdicts"]) == 4

    # Case A2: Large >u64 probe size (25 rETH = 25e18 > 2^64-1) preserves exact bigints (0 floats!).
    big_probe = 25 * 10**18
    req_big = _build_joint_request(
        direct_pools=direct_deep,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sizes_wei=(PROBE_RETH_WEI, big_probe),
        probe_size_reth_wei=big_probe,
        inventory_reth_wei=big_probe,
    )
    py_big = _run_python_reference_pipeline(
        direct_pools=direct_deep,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sizes_wei=(PROBE_RETH_WEI, big_probe),
        probe_size_reth_wei=big_probe,
        inventory_reth_wei=big_probe,
    )
    full_big = bridge.evaluate_reth_joint_block(req_big)
    verdict_big = bridge.evaluate_reth_joint_block_verdict(req_big)
    _assert_verdict_full_and_python_parity(py_big, full_big, verdict_big)
    assert verdict_big["probe_size_reth_wei"] == big_probe
    assert verdict_big["winning_quote"]["eth_redeemed_wei"] > (1 << 64)

    # Case B: Light inventory enabled -> 3 families & 3 pairwise crossovers.
    req_inv = _build_joint_request(
        direct_pools=direct_deep,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
        inventory_refill_cost_bps=5,
    )
    py_inv = _run_python_reference_pipeline(
        direct_pools=direct_deep,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
        inventory_refill_cost_bps=5,
    )
    full_inv = bridge.evaluate_reth_joint_block(req_inv)
    verdict_inv = bridge.evaluate_reth_joint_block_verdict(req_inv)
    _assert_verdict_full_and_python_parity(py_inv, full_inv, verdict_inv)
    assert len(verdict_inv["crossovers"]) == 3

    # Case C: Shallow e8cd99d0 boundary + no crossovers + empty stress regimes.
    direct_shallow = _build_direct_pools(e8_liq=DIRECT_V4_E8_SHALLOW_LIQ)
    req_shallow = _build_joint_request(
        direct_pools=direct_shallow,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        stress_base_fees_wei=(),
        include_crossovers=False,
    )
    py_shallow = _run_python_reference_pipeline(
        direct_pools=direct_shallow,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        stress_base_fees_wei=(),
        include_crossovers=False,
    )
    full_shallow = bridge.evaluate_reth_joint_block(req_shallow)
    verdict_shallow = bridge.evaluate_reth_joint_block_verdict(req_shallow)
    _assert_verdict_full_and_python_parity(py_shallow, full_shallow, verdict_shallow)
    assert verdict_shallow["winning_quote"]["direct_pools_quoted"] == 2
    assert verdict_shallow["stress_verdicts"] == []
    assert verdict_shallow["crossovers"] == []

    # Case D: All direct + wstETH pools unusable -> 0 candidates, has_winner=False.
    direct_unusable = [
        {**p, "usable": False, "liquidity": 0, "status": "pool_unusable"} for p in direct_deep
    ]
    unusable_ekubo = {**wsteth_ekubo, "usable": False, "liquidity": 0, "status": "pool_unusable"}
    unusable_v4 = [
        {**p, "usable": False, "liquidity": 0, "status": "pool_unusable"} for p in wsteth_v4
    ]
    req_empty = _build_joint_request(
        direct_pools=direct_unusable,
        wsteth_ekubo=unusable_ekubo,
        wsteth_v4=unusable_v4,
        sizes_wei=(PROBE_RETH_WEI, 2 * PROBE_RETH_WEI),
        stress_base_fees_wei=(50_000_000,),
        include_crossovers=True,
    )
    py_empty = _run_python_reference_pipeline(
        direct_pools=direct_unusable,
        wsteth_ekubo=unusable_ekubo,
        wsteth_v4=unusable_v4,
        sizes_wei=(PROBE_RETH_WEI, 2 * PROBE_RETH_WEI),
        stress_base_fees_wei=(50_000_000,),
        include_crossovers=True,
    )
    full_empty = bridge.evaluate_reth_joint_block(req_empty)
    verdict_empty = bridge.evaluate_reth_joint_block_verdict(req_empty)
    _assert_verdict_full_and_python_parity(py_empty, full_empty, verdict_empty)
    assert verdict_empty["has_winner"] is False
    assert verdict_empty["winner"] is None
    assert verdict_empty["winning_quote"]["direct_pools_quoted"] == 0
    assert verdict_empty["winning_quote"]["direct_best_pool_id"] is None
    assert verdict_empty["winning_quote"]["direct_best_eth_in_wei"] is None
    assert verdict_empty["winning_quote"]["two_hop_probe_eth_in_wei"] is None
    assert verdict_empty["winning_quote"]["two_hop_probe_wsteth_wei"] is None
    assert verdict_empty["winning_quote"]["two_hop_rungs_quoted"] == 0
    assert verdict_empty["stress_verdicts"][0]["winner_route_id"] is None


def test_joint_block_verdict_lifecycle_adjustments_and_winner_flip_parity(
    bridge: FastpathBridge,
) -> None:
    """Slim verdict with pool_lifecycle_adjustments matches full Rust & Python bit-for-bit,
    including winner flip cases and calibrated vs uncalibrated winner flags."""
    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()

    # Baseline (uncalibrated) winner at observed low base fee.
    req_base = _build_joint_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
    )
    base_verdict = bridge.evaluate_reth_joint_block_verdict(req_base)
    assert base_verdict["has_winner"] is True
    assert base_verdict["winner"] is not None
    assert base_verdict["winner"]["lifecycle_calibrated"] is False
    base_winner_id = base_verdict["winner"]["route_id"]

    # Lifecycle adjustments penalize wstETH two-hop & light inventory so Ekubo direct wins!
    adjustments: dict[str, dict[str, Any]] = {
        EKUBO_ETH_RETH_POOL_ID: {
            "win_prob_bps": 9_200,
            "revert_prob_bps": 200,
            "revert_gas_used": 95_000,
            "opportunity_cost_wei": 12_345,
        },
        UNIV4_C1ACF514_POOL_ID: {"win_prob_bps": 4_500, "revert_prob_bps": 1_375},
        UNIV4_E8CD99D0_POOL_ID: {"win_prob_bps": 5_000, "revert_prob_bps": 1_250},
        q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: {"win_prob_bps": 2_500, "revert_prob_bps": 1_875},
        q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: {"win_prob_bps": 2_000, "revert_prob_bps": 2_000},
        "light_inventory": {"win_prob_bps": 5_000, "revert_prob_bps": 1_250},
    }
    epoch = f"block:{BLK_NUMBER}:probe:{PROBE_RETH_WEI}:verdict-flip"
    req_cal = _build_joint_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
        pool_lifecycle_adjustments=adjustments,
        collateral_epoch_id=epoch,
    )
    py_cal = _run_python_reference_pipeline(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
        pool_lifecycle_adjustments=adjustments,
        collateral_epoch_id=epoch,
    )
    full_cal = bridge.evaluate_reth_joint_block(req_cal)
    verdict_cal = bridge.evaluate_reth_joint_block_verdict(req_cal)
    _assert_verdict_full_and_python_parity(py_cal, full_cal, verdict_cal)
    assert verdict_cal["winner"] is not None
    assert verdict_cal["winner"]["route_id"] == f"direct_single:{EKUBO_ETH_RETH_VENUE}"
    assert verdict_cal["winner"]["route_id"] != base_winner_id
    assert verdict_cal["winner"]["lifecycle_calibrated"] is True
    assert verdict_cal["decision_sha256"] != base_verdict["decision_sha256"]

    # Partial lifecycle adjustment on a non-winning pool leaves winner.lifecycle_calibrated=False.
    partial_adj = {UNIV4_C1ACF514_POOL_ID: {"win_prob_bps": 1_000, "revert_prob_bps": 500}}
    req_partial = _build_joint_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
        pool_lifecycle_adjustments=partial_adj,
    )
    py_partial = _run_python_reference_pipeline(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
        pool_lifecycle_adjustments=partial_adj,
    )
    full_partial = bridge.evaluate_reth_joint_block(req_partial)
    verdict_partial = bridge.evaluate_reth_joint_block_verdict(req_partial)
    _assert_verdict_full_and_python_parity(py_partial, full_partial, verdict_partial)
    assert verdict_partial["winner"] is not None
    assert verdict_partial["winner"]["lifecycle_calibrated"] is False


def test_joint_block_verdict_fail_closed_hostile_and_decoder_rejections(
    bridge: FastpathBridge,
) -> None:
    """Hostile C-ABI inputs, bad bridge requests, and tampered verdict payloads fail closed."""
    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()
    req = _build_joint_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
    )
    valid_verdict = bridge.evaluate_reth_joint_block_verdict(req)

    # 1. Raw C-ABI fail-closed checks.
    assert _call_raw_verdict_c_abi(bridge, None, 10)["ok"] is False
    assert _call_raw_verdict_c_abi(bridge, b"{}", 0)["ok"] is False
    assert _call_raw_verdict_c_abi(bridge, b'{"a":\x00}')["ok"] is False
    assert _call_raw_verdict_c_abi(bridge, b"\xff\xfe\xfd\xfc")["ok"] is False
    assert _call_raw_verdict_c_abi(bridge, b'{"probe_size_reth_wei": 1.5}')["ok"] is False
    assert _call_raw_verdict_c_abi(bridge, b'{"rogue": 1}')["ok"] is False

    # 2. Bridge request fail-closed checks.
    with pytest.raises(TypeError, match="mapping"):
        bridge.evaluate_reth_joint_block_verdict(["not-a-dict"])  # type: ignore[arg-type]
    with pytest.raises(FastpathCallError, match="compact_wire"):
        bridge.evaluate_reth_joint_block_verdict({**req, "compact_wire": True})
    with pytest.raises(FastpathCallError, match="compact_wire"):
        bridge.evaluate_reth_joint_block_verdict(
            {**req, "wsteth_two_hop": {**req["wsteth_two_hop"], "compact_wire": True}}
        )
    with pytest.raises(TypeError, match="float"):
        bridge.evaluate_reth_joint_block_verdict({**req, "probe_size_reth_wei": 1.5})
    with pytest.raises(FastpathCallError, match="unknown field"):
        bridge.evaluate_reth_joint_block_verdict({**req, "rogue_field": 1})
    with pytest.raises(FastpathCallError, match="interior NUL"):
        bridge.evaluate_reth_joint_block_verdict({**req, "collateral_epoch_id": "bad\x00epoch"})

    # 3. Decoder fail-closed checks on tampered verdict payloads.
    with pytest.raises(FastpathCallError, match="schema"):
        _decode_reth_joint_block_verdict({**valid_verdict, "schema": "oasis.wrong.v1"})
    with pytest.raises(FastpathCallError, match="key mismatch"):
        _decode_reth_joint_block_verdict({**valid_verdict, "rogue_key": 1})
    with pytest.raises(FastpathCallError, match="chain_id"):
        _decode_reth_joint_block_verdict({**valid_verdict, "chain_id": 8453})
    with pytest.raises(FastpathCallError, match="chain_id"):
        _decode_reth_joint_block_verdict({**valid_verdict, "chain_id": True})
    with pytest.raises(FastpathCallError, match="decision_sha256"):
        _decode_reth_joint_block_verdict({**valid_verdict, "decision_sha256": "Z" * 64})
    with pytest.raises(FastpathCallError, match="winner must be null"):
        _decode_reth_joint_block_verdict({**valid_verdict, "has_winner": False})
    with pytest.raises(FastpathCallError, match="winner must be a JSON object"):
        _decode_reth_joint_block_verdict({**valid_verdict, "has_winner": True, "winner": None})

    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        with pytest.raises(FastpathCallError, match=flag):
            _decode_reth_joint_block_verdict({**valid_verdict, flag: True})

    # Winner tampered fields (float, bool, ineligible, zero gas).
    for bad_w in (
        {**valid_verdict["winner"], "is_eligible": False},
        {**valid_verdict["winner"], "expected_net_profit_wei": 1.5},
        {**valid_verdict["winner"], "gas_cost_wei": True},
        {**valid_verdict["winner"], "estimated_gas": 0},
        {**valid_verdict["winner"], "route_family": "unknown_family"},
        {**valid_verdict["winner"], "rogue": 1},
    ):
        with pytest.raises(FastpathCallError):
            _decode_reth_joint_block_verdict({**valid_verdict, "winner": bad_w})

    # Winning quote tampered fields.
    for bad_wq in (
        {**valid_verdict["winning_quote"], "direct_pools_quoted": 0},
        {**valid_verdict["winning_quote"], "two_hop_probe_wsteth_wei": None},
        {**valid_verdict["winning_quote"], "two_hop_rungs_quoted": 0},
        {**valid_verdict["winning_quote"], "eth_redeemed_wei": 1.25},
        {**valid_verdict["winning_quote"], "direct_best_pool_id": "0x1234"},
    ):
        with pytest.raises(FastpathCallError):
            _decode_reth_joint_block_verdict({**valid_verdict, "winning_quote": bad_wq})

    # Stress verdicts tampered fields.
    bad_stress = copy.deepcopy(valid_verdict["stress_verdicts"])
    bad_stress[0]["winner_route_id"] = None
    with pytest.raises(FastpathCallError, match="partially null"):
        _decode_reth_joint_block_verdict({**valid_verdict, "stress_verdicts": bad_stress})

    bad_stress_float = copy.deepcopy(valid_verdict["stress_verdicts"])
    bad_stress_float[0]["winner_expected_net_profit_wei"] = 1.0
    with pytest.raises(FastpathCallError):
        _decode_reth_joint_block_verdict({**valid_verdict, "stress_verdicts": bad_stress_float})

    # Crossovers tampered fields (self-pair, duplicate pair, zero denominator, float).
    bad_x_self = [
        {"family_a": "direct_single", "family_b": "direct_single", "crossover_base_fee_wei": None}
    ]
    with pytest.raises(FastpathCallError, match="invalid family pair"):
        _decode_reth_joint_block_verdict({**valid_verdict, "crossovers": bad_x_self})

    bad_x_dup = [
        {
            "family_a": "direct_single",
            "family_b": "light_inventory",
            "crossover_base_fee_wei": None,
        },
        {
            "family_a": "direct_single",
            "family_b": "light_inventory",
            "crossover_base_fee_wei": None,
        },
    ]
    with pytest.raises(FastpathCallError, match="duplicate family pair"):
        _decode_reth_joint_block_verdict({**valid_verdict, "crossovers": bad_x_dup})

    bad_x_den0 = [
        {
            "family_a": "direct_single",
            "family_b": "light_inventory",
            "crossover_base_fee_wei": {"numerator": 100, "denominator": 0},
        }
    ]
    with pytest.raises(FastpathCallError, match="denominator"):
        _decode_reth_joint_block_verdict({**valid_verdict, "crossovers": bad_x_den0})

    # Canonical decimal string fallback decodes identically without mutating caller input.
    str_verdict = copy.deepcopy(valid_verdict)
    str_verdict["base_fee_wei"] = str(str_verdict["base_fee_wei"])
    str_verdict["probe_size_reth_wei"] = str(str_verdict["probe_size_reth_wei"])
    str_verdict["winner"]["expected_net_profit_wei"] = str(
        str_verdict["winner"]["expected_net_profit_wei"]
    )
    str_verdict["winning_quote"]["eth_redeemed_wei"] = str(
        str_verdict["winning_quote"]["eth_redeemed_wei"]
    )
    str_verdict["stress_verdicts"][0]["base_fee_wei"] = str(
        str_verdict["stress_verdicts"][0]["base_fee_wei"]
    )
    snapshot_before = copy.deepcopy(str_verdict)
    decoded_str = _decode_reth_joint_block_verdict(str_verdict)
    assert decoded_str == valid_verdict
    assert str_verdict == snapshot_before


def test_reth_joint_block_verdict_release_latency(bridge: FastpathBridge) -> None:
    """Measure hot-path slim-verdict release latency (target < 0.15ms / sub-150us) vs full 1-FFI
    and full Python reference pipeline."""
    if "release" not in bridge.lib_path.parts:
        pytest.skip(f"release binary required for latency assertion; loaded {bridge.lib_path}")

    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()
    req = _build_joint_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        inventory_reth_wei=PROBE_RETH_WEI,
    )

    # Warmup 30 calls.
    for _ in range(30):
        v = bridge.evaluate_reth_joint_block_verdict(req)
        assert v["execution_eligible"] is False
        assert v["has_winner"] is True
        assert len(v["stress_verdicts"]) == 4

    # Measure 300 end-to-end slim-verdict calls.
    total_ns: list[int] = []
    for _ in range(300):
        t0 = time.perf_counter_ns()
        v = bridge.evaluate_reth_joint_block_verdict(req)
        total_ns.append(time.perf_counter_ns() - t0)
        assert v["release_permitted"] is False

    # Measure phase breakdown (py_enc, ffi, py_dec) + exact wire byte count.
    raw_fn = bridge._eval_reth_joint_block_verdict_fn
    assert raw_fn is not None
    enc_ns: list[int] = []
    ffi_ns: list[int] = []
    dec_ns: list[int] = []
    verdict_wire_bytes = 0
    for _ in range(300):
        t0 = time.perf_counter_ns()
        sanitized = _sanitize_reth_joint_block_value(req, "request")
        assert isinstance(sanitized, dict)
        encoded = pydantic_core.to_json(sanitized)
        t1 = time.perf_counter_ns()
        ptr = raw_fn(encoded, len(encoded))
        assert ptr
        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            bridge._free_fn(ptr)
        assert raw_bytes is not None
        verdict_wire_bytes = len(raw_bytes)
        t2 = time.perf_counter_ns()
        parsed: Any = pydantic_core.from_json(raw_bytes, allow_inf_nan=False, cache_strings="keys")
        decoded = _decode_reth_joint_block_verdict(parsed["result"])
        t3 = time.perf_counter_ns()
        assert decoded["release_permitted"] is False
        enc_ns.append(t1 - t0)
        ffi_ns.append(t2 - t1)
        dec_ns.append(t3 - t2)

    # Measure full 1-FFI compact path (100 calls after 10 warmups).
    for _ in range(10):
        bridge.evaluate_reth_joint_block(req)
    full_1ffi_ns: list[int] = []
    for _ in range(100):
        t0 = time.perf_counter_ns()
        full_resp = bridge.evaluate_reth_joint_block(req)
        full_1ffi_ns.append(time.perf_counter_ns() - t0)
        assert full_resp["release_permitted"] is False

    # Measure full Python reference pipeline (30 runs after 3 warmups).
    for _ in range(3):
        _run_python_reference_pipeline(
            direct_pools=direct_pools,
            wsteth_ekubo=wsteth_ekubo,
            wsteth_v4=wsteth_v4,
            inventory_reth_wei=PROBE_RETH_WEI,
        )
    py_ns: list[int] = []
    for _ in range(30):
        t0 = time.perf_counter_ns()
        py_out = _run_python_reference_pipeline(
            direct_pools=direct_pools,
            wsteth_ekubo=wsteth_ekubo,
            wsteth_v4=wsteth_v4,
            inventory_reth_wei=PROBE_RETH_WEI,
        )
        py_ns.append(time.perf_counter_ns() - t0)
        assert py_out["decision"].execution_eligible is False

    total_ns.sort()
    p50_ms = statistics.median(total_ns) / 1_000_000.0
    p95_ms = total_ns[int(len(total_ns) * 0.95) - 1] / 1_000_000.0
    py_enc_ms = statistics.median(enc_ns) / 1_000_000.0
    ffi_ms = statistics.median(ffi_ns) / 1_000_000.0
    py_dec_ms = statistics.median(dec_ns) / 1_000_000.0
    full_1ffi_p50_ms = statistics.median(full_1ffi_ns) / 1_000_000.0
    py_p50_ms = statistics.median(py_ns) / 1_000_000.0
    speedup_vs_python = py_p50_ms / p50_ms if p50_ms > 0 else 0.0
    speedup_vs_full_1ffi = full_1ffi_p50_ms / p50_ms if p50_ms > 0 else 0.0

    print(
        f"reth_joint_block_verdict_release_latency: "
        f"py_enc_ms={py_enc_ms:.4f}ms ffi_ms={ffi_ms:.4f}ms py_dec_ms={py_dec_ms:.4f}ms "
        f"total_p50_ms={p50_ms:.4f}ms total_p95_ms={p95_ms:.4f}ms "
        f"verdict_wire_bytes={verdict_wire_bytes} "
        f"full_1ffi_p50_ms={full_1ffi_p50_ms:.4f}ms py_p50_ms={py_p50_ms:.4f}ms "
        f"speedup_vs_python={speedup_vs_python:.2f}x "
        f"speedup_vs_full_1ffi={speedup_vs_full_1ffi:.2f}x"
    )
    # Hardware-invariant performance regression gates (Mac 0.11ms / Aleph 0.09ms / CI VM 0.21ms):
    assert p50_ms < 1.0, (
        f"expected slim-verdict release p50 < 1.0ms, got p50={p50_ms:.4f}ms p95={p95_ms:.4f}ms"
    )
    assert speedup_vs_full_1ffi >= 1.8, (
        f"expected slim-verdict >= 1.8x faster than full 1-FFI, got {speedup_vs_full_1ffi:.2f}x"
    )
    assert speedup_vs_python >= 25.0, (
        f"expected slim-verdict >= 25.0x faster than Python, got {speedup_vs_python:.2f}x"
    )
    assert verdict_wire_bytes <= 4096, (
        f"expected slim-verdict wire <= 4096 bytes, got {verdict_wire_bytes}"
    )


# ---------------------------------------------------------------------------
# 9. Single-FFI Multi-Size Optimal Burn-Size & Route Sweep Kernel
#    (oasis_evaluate_reth_joint_block_size_sweep_json)
# ---------------------------------------------------------------------------

SWEEP_7_SIZES_WEI: tuple[int, ...] = (
    10_000_000_000_000_000,  # 0.01 rETH (<= inventory)
    50_000_000_000_000_000,  # 0.05 rETH (<= inventory)
    100_000_000_000_000_000,  # 0.10 rETH (== inventory)
    137_421_900_000_000_000,  # custom EIP-4895 predicted burn size (> inventory)
    250_000_000_000_000_000,  # 0.25 rETH (> inventory)
    500_000_000_000_000_000,  # 0.50 rETH (> inventory)
    1_000_000_000_000_000_000,  # 1.00 rETH (> inventory)
)


def _call_raw_size_sweep_c_abi(
    bridge: FastpathBridge, raw_bytes: bytes | None, length: int | None = None
) -> dict[str, Any]:
    raw_fn = bridge._eval_reth_joint_block_size_sweep_fn
    assert raw_fn is not None
    req_len = 0 if raw_bytes is None else (len(raw_bytes) if length is None else length)
    ptr = raw_fn(raw_bytes, req_len)
    assert ptr
    try:
        out_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
    finally:
        bridge._free_fn(ptr)
    assert out_bytes is not None
    parsed: Any = json.loads(out_bytes.decode("utf-8"))
    assert isinstance(parsed, dict)
    return parsed


_OMIT_CAPACITY: Final[object] = object()


def _build_size_sweep_request(
    *,
    direct_pools: Sequence[Mapping[str, Any]],
    wsteth_ekubo: Mapping[str, Any],
    wsteth_v4: Sequence[Mapping[str, Any]],
    sweep_sizes_reth_wei: Sequence[int] = SWEEP_7_SIZES_WEI,
    exchange_rate_wad: int = RATE_WAD,
    base_fee_wei: int = OBS_BASE_FEE_WEI,
    inventory_reth_wei: int = 0,
    inventory_refill_cost_bps: int = 5,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    max_bribe_share_bps: int = DEFAULT_MAX_BRIBE_SHARE_BPS,
    pool_lifecycle_adjustments: Mapping[str, Mapping[str, Any]] | None = None,
    collateral_epoch_id: str = f"block:{BLK_NUMBER}:sweep",
    include_wsteth_sizes: bool = False,
    max_collateral_eth_wei: object = _OMIT_CAPACITY,
) -> dict[str, Any]:
    wsteth_payload: dict[str, Any] = {
        "ekubo_pool": shadow._rust_ekubo_pool_input(wsteth_ekubo),
        "v4_pools": [shadow._rust_univ4_pool_input(p) for p in wsteth_v4],
        "max_ticks": 4,
        "exchange_rate_wad": exchange_rate_wad,
        "gas_used": DEFAULT_WSTETH_TWO_HOP_GAS,
        "base_fee_wei": base_fee_wei,
        "atomic_gas_used": DEFAULT_WSTETH_TWO_HOP_GAS,
        "competitor_gas_used": DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
    }
    if include_wsteth_sizes:
        wsteth_payload["reth_out_sizes_wei"] = list(sweep_sizes_reth_wei)
    req: dict[str, Any] = {
        "block_number": BLK_NUMBER,
        "block_hash": BLK_HASH,
        "collateral_epoch_id": collateral_epoch_id,
        "sweep_sizes_reth_wei": list(sweep_sizes_reth_wei),
        "exchange_rate_wad": exchange_rate_wad,
        "base_fee_wei": base_fee_wei,
        "inventory_reth_wei": inventory_reth_wei,
        "inventory_refill_cost_bps": inventory_refill_cost_bps,
        "min_net_profit_wei": min_net_profit_wei,
        "max_bribe_share_bps": max_bribe_share_bps,
        "direct_pools": [shadow._rust_cl_depth_pool_input(p) for p in direct_pools],
        "wsteth_two_hop": wsteth_payload,
    }
    if pool_lifecycle_adjustments is not None:
        req["pool_lifecycle_adjustments"] = {
            k: dict(v) for k, v in pool_lifecycle_adjustments.items()
        }
    if max_collateral_eth_wei is not _OMIT_CAPACITY:
        req["max_collateral_eth_wei"] = max_collateral_eth_wei
    return req


def _assert_size_sweep_verdict_and_python_parity(
    bridge: FastpathBridge,
    sweep: Mapping[str, Any],
    *,
    direct_pools: Sequence[Mapping[str, Any]],
    wsteth_ekubo: Mapping[str, Any],
    wsteth_v4: Sequence[Mapping[str, Any]],
    sweep_sizes_reth_wei: Sequence[int],
    exchange_rate_wad: int = RATE_WAD,
    base_fee_wei: int = OBS_BASE_FEE_WEI,
    inventory_reth_wei: int = 0,
    inventory_refill_cost_bps: int = 5,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    max_bribe_share_bps: int = DEFAULT_MAX_BRIBE_SHARE_BPS,
    pool_lifecycle_adjustments: Mapping[str, Mapping[str, Any]] | None = None,
    collateral_epoch_id: str = f"block:{BLK_NUMBER}:sweep",
    max_collateral_eth_wei: int | None = None,
) -> None:
    """Assert 0-wei + exact decision_sha256 bit-for-bit parity of EVERY entry in the multi-size
    sweep against BOTH single-size Rust `evaluate_reth_joint_block_verdict` AND full Python
    `_run_python_reference_pipeline`, plus exact capacity-bounded & unbounded argmax parity."""
    _assert_no_floats(sweep)
    _assert_locked_flags(sweep)
    sorted_sizes = sorted(sweep_sizes_reth_wei)
    assert sweep["schema"] == "oasis.rust-reth-joint-block-size-sweep.v1"
    assert sweep["chain_id"] == 1
    assert sweep["block_number"] == BLK_NUMBER
    assert sweep["base_fee_wei"] == base_fee_wei
    assert sweep["sizes_evaluated"] == len(sorted_sizes)
    assert sweep["capacity_bounded"] is (max_collateral_eth_wei is not None)
    assert sweep["max_collateral_eth_wei"] == max_collateral_eth_wei
    expected_max_burn = (
        None
        if max_collateral_eth_wei is None
        else (max_collateral_eth_wei * 10**18) // exchange_rate_wad
    )
    assert sweep["max_burnable_reth_wei"] == expected_max_burn
    results = sweep["results"]
    assert len(results) == len(sorted_sizes)

    unbounded_winners: list[Mapping[str, Any]] = []
    eligible_entries: list[Mapping[str, Any]] = []
    expected_filtered = 0
    for entry, size_q in zip(results, sorted_sizes, strict=True):
        assert entry["size_reth_wei"] == size_q

        single_req = _build_joint_request(
            direct_pools=direct_pools,
            wsteth_ekubo=wsteth_ekubo,
            wsteth_v4=wsteth_v4,
            sizes_wei=(size_q,),
            probe_size_reth_wei=size_q,
            exchange_rate_wad=exchange_rate_wad,
            base_fee_wei=base_fee_wei,
            inventory_reth_wei=inventory_reth_wei,
            inventory_refill_cost_bps=inventory_refill_cost_bps,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
            stress_base_fees_wei=(),
            include_crossovers=False,
            pool_lifecycle_adjustments=pool_lifecycle_adjustments,
            collateral_epoch_id=collateral_epoch_id,
        )
        verdict = bridge.evaluate_reth_joint_block_verdict(single_req)
        py_sizes = tuple(sorted_sizes) if len(sorted_sizes) >= 2 else (size_q, size_q + 1)
        py_ref = _run_python_reference_pipeline(
            direct_pools=direct_pools,
            wsteth_ekubo=wsteth_ekubo,
            wsteth_v4=wsteth_v4,
            sizes_wei=py_sizes,
            probe_size_reth_wei=size_q,
            exchange_rate_wad=exchange_rate_wad,
            base_fee_wei=base_fee_wei,
            inventory_reth_wei=inventory_reth_wei,
            inventory_refill_cost_bps=inventory_refill_cost_bps,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
            stress_base_fees_wei=(),
            include_crossovers=False,
            pool_lifecycle_adjustments=pool_lifecycle_adjustments,
            collateral_epoch_id=collateral_epoch_id,
        )

        py_dec = py_ref["decision"]
        assert entry["decision_sha256"] == verdict["decision_sha256"] == py_dec.decision_sha256
        assert entry["has_winner"] == verdict["has_winner"] == py_dec.has_eligible_route

        wq = verdict["winning_quote"]
        quoted_direct = [
            dq
            for dq in py_ref["direct_quotes"]
            if dq["status"] == "quoted" and dq["eth_in_wei"] is not None
        ]
        py_best_direct = (
            None if not quoted_direct else min(dq["eth_in_wei"] for dq in quoted_direct)
        )
        py_lvl = next(
            lvl for lvl in py_ref["wsteth_ladder"]["levels"] if int(lvl["reth_out_wei"]) == size_q
        )
        py_two_hop = None if py_lvl["best_eth_in_wei"] is None else int(py_lvl["best_eth_in_wei"])
        assert entry["direct_best_eth_in_wei"] == wq["direct_best_eth_in_wei"] == py_best_direct
        assert entry["two_hop_eth_in_wei"] == wq["two_hop_probe_eth_in_wei"] == py_two_hop
        assert entry["eth_redeemed_wei"] == wq["eth_redeemed_wei"] == py_dec.eth_redeemed_wei

        exp_cap_elig = (
            True
            if max_collateral_eth_wei is None
            else (entry["eth_redeemed_wei"] <= max_collateral_eth_wei)
        )
        assert entry["capacity_eligible"] is exp_cap_elig
        if not exp_cap_elig:
            expected_filtered += 1

        if not entry["has_winner"]:
            assert verdict["winner"] is None and py_dec.selected is None
            assert entry["winner_route_family"] is None
            assert entry["winner_route_id"] is None
            assert entry["winner_venue"] is None
            assert entry["winner_expected_net_profit_wei"] is None
            assert entry["winner_max_bid_capacity_wei"] is None
            assert entry["winner_policy_max_bribe_wei"] is None
            assert entry["winner_estimated_gas"] is None
        else:
            vw = verdict["winner"]
            py_sel = py_dec.selected
            assert vw is not None and py_sel is not None
            py_sel_d = py_sel.to_dict()
            assert entry["winner_route_family"] == vw["route_family"] == py_sel_d["route_family"]
            assert entry["winner_route_id"] == vw["route_id"] == py_sel_d["route_id"]
            assert entry["winner_venue"] == vw["venue"] == py_sel_d["venue"]
            assert (
                entry["winner_expected_net_profit_wei"]
                == vw["expected_net_profit_wei"]
                == py_sel_d["ev_floor_wei"]
            )
            assert (
                entry["winner_max_bid_capacity_wei"]
                == vw["max_bid_capacity_wei"]
                == py_sel_d["max_bid_capacity_wei"]
            )
            assert (
                entry["winner_policy_max_bribe_wei"]
                == vw["policy_max_bribe_wei"]
                == py_sel_d["policy_max_bribe_wei"]
            )
            assert entry["winner_estimated_gas"] == vw["estimated_gas"] == py_sel.candidate.gas_used
            unbounded_winners.append(entry)
            if exp_cap_elig:
                eligible_entries.append(entry)

    assert sweep["sizes_filtered_by_capacity"] == expected_filtered
    assert sweep["eligible_sizes_count"] == len(eligible_entries)
    assert sweep["has_optimal"] is (len(eligible_entries) > 0)
    if not eligible_entries:
        assert sweep["best_size_reth_wei"] is None
        assert sweep["best_decision_sha256"] is None
        assert sweep["best_route_family"] is None
        assert sweep["best_route_id"] is None
        assert sweep["best_expected_net_profit_wei"] is None
        assert sweep["best_policy_max_bribe_wei"] is None
    else:
        best = min(
            eligible_entries,
            key=lambda e: (
                -int(e["winner_expected_net_profit_wei"]),
                -int(e["winner_max_bid_capacity_wei"]),
                int(e["size_reth_wei"]),
                str(e["winner_route_id"]),
            ),
        )
        assert sweep["best_size_reth_wei"] == best["size_reth_wei"]
        assert sweep["best_decision_sha256"] == best["decision_sha256"]
        assert sweep["best_route_family"] == best["winner_route_family"]
        assert sweep["best_route_id"] == best["winner_route_id"]
        assert sweep["best_expected_net_profit_wei"] == best["winner_expected_net_profit_wei"]
        assert sweep["best_policy_max_bribe_wei"] == best["winner_policy_max_bribe_wei"]

    if not unbounded_winners:
        assert sweep["unbounded_best_size_reth_wei"] is None
        assert sweep["unbounded_best_expected_net_profit_wei"] is None
        assert sweep["unbounded_would_exceed_capacity"] is False
    else:
        ub_best = min(
            unbounded_winners,
            key=lambda e: (
                -int(e["winner_expected_net_profit_wei"]),
                -int(e["winner_max_bid_capacity_wei"]),
                int(e["size_reth_wei"]),
                str(e["winner_route_id"]),
            ),
        )
        assert sweep["unbounded_best_size_reth_wei"] == ub_best["size_reth_wei"]
        assert (
            sweep["unbounded_best_expected_net_profit_wei"]
            == ub_best["winner_expected_net_profit_wei"]
        )
        assert sweep["unbounded_would_exceed_capacity"] is (
            max_collateral_eth_wei is not None
            and ub_best["eth_redeemed_wei"] > max_collateral_eth_wei
        )


def test_joint_block_size_sweep_7size_parity_route_switching_and_lifecycle(
    bridge: FastpathBridge,
) -> None:
    """7-size single-FFI sweep (including custom EIP-4895 predicted burn size and sizes
    straddling inventory) matches single-size Rust verdict AND full Python pipeline bit-for-bit,
    with route-family transitions across light_inventory / direct_single / wsteth_two_hop,
    optional pool_lifecycle_adjustments, permutation invariance, >u64 bigints, and zero-optimal."""
    assert bridge._eval_reth_joint_block_size_sweep_fn is not None
    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()

    # Case 1: 7-size grid with 0.10 rETH inventory at elevated base fee (8.0 Gwei) so winners
    # naturally switch across ALL THREE families + ineligible dust on ONE block:
    # 0.01/0.05 rETH -> ineligible (gas > spread), 0.10 rETH -> light_inventory,
    # 0.1374219 rETH (custom EIP-4895 predicted burn) -> direct_single,
    # 0.25/0.50/1.00 rETH -> wsteth_two_hop!
    inv_cap = 100_000_000_000_000_000  # 0.10 rETH
    switching_base_fee = 8_000_000_000  # 8.0 Gwei
    req_switch = _build_size_sweep_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=SWEEP_7_SIZES_WEI,
        base_fee_wei=switching_base_fee,
        inventory_reth_wei=inv_cap,
        inventory_refill_cost_bps=5,
        collateral_epoch_id=f"block:{BLK_NUMBER}:sweep-switch",
    )
    sweep_switch = bridge.evaluate_reth_joint_block_size_sweep(req_switch)
    _assert_size_sweep_verdict_and_python_parity(
        bridge,
        sweep_switch,
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=SWEEP_7_SIZES_WEI,
        base_fee_wei=switching_base_fee,
        inventory_reth_wei=inv_cap,
        inventory_refill_cost_bps=5,
        collateral_epoch_id=f"block:{BLK_NUMBER}:sweep-switch",
    )
    winning_families = {
        e["winner_route_family"] for e in sweep_switch["results"] if e["has_winner"]
    }
    assert winning_families == {"light_inventory", "direct_single", "wsteth_two_hop"}, (
        f"expected all 3 route families across the 7-size curve, got {winning_families}"
    )
    assert any(not e["has_winner"] for e in sweep_switch["results"])
    # Verify custom EIP-4895 predicted burn size was evaluated exactly and won via direct_single.
    eip4895_entry = next(
        e for e in sweep_switch["results"] if e["size_reth_wei"] == 137_421_900_000_000_000
    )
    assert eip4895_entry["winner_route_family"] == "direct_single"

    # Verify unsorted input permutation + explicit wsteth_two_hop.reth_out_sizes_wei produce
    # byte-identical canonical results.
    permuted_sizes = tuple(reversed(SWEEP_7_SIZES_WEI))
    req_perm = _build_size_sweep_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=permuted_sizes,
        base_fee_wei=switching_base_fee,
        inventory_reth_wei=inv_cap,
        inventory_refill_cost_bps=5,
        collateral_epoch_id=f"block:{BLK_NUMBER}:sweep-switch",
        include_wsteth_sizes=True,
    )
    assert bridge.evaluate_reth_joint_block_size_sweep(req_perm) == sweep_switch

    # Case 2: Observed low base fee + pool_lifecycle_adjustments causing direct_single to win at
    # sizes above inventory while light_inventory/direct compete across the 7-size grid.
    adjustments: dict[str, dict[str, Any]] = {
        EKUBO_ETH_RETH_POOL_ID: {
            "win_prob_bps": 9_200,
            "revert_prob_bps": 200,
            "revert_gas_used": 95_000,
            "opportunity_cost_wei": 12_345,
        },
        UNIV4_C1ACF514_POOL_ID: {"win_prob_bps": 4_500, "revert_prob_bps": 1_375},
        UNIV4_E8CD99D0_POOL_ID: {"win_prob_bps": 5_000, "revert_prob_bps": 1_250},
        q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: {"win_prob_bps": 2_500, "revert_prob_bps": 1_875},
        q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: {"win_prob_bps": 2_000, "revert_prob_bps": 2_000},
        "light_inventory": {"win_prob_bps": 9_500, "revert_prob_bps": 100},
    }
    req_cal = _build_size_sweep_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=SWEEP_7_SIZES_WEI,
        base_fee_wei=OBS_BASE_FEE_WEI,
        inventory_reth_wei=inv_cap,
        inventory_refill_cost_bps=5,
        pool_lifecycle_adjustments=adjustments,
        collateral_epoch_id=f"block:{BLK_NUMBER}:sweep-cal",
    )
    sweep_cal = bridge.evaluate_reth_joint_block_size_sweep(req_cal)
    _assert_size_sweep_verdict_and_python_parity(
        bridge,
        sweep_cal,
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=SWEEP_7_SIZES_WEI,
        base_fee_wei=OBS_BASE_FEE_WEI,
        inventory_reth_wei=inv_cap,
        inventory_refill_cost_bps=5,
        pool_lifecycle_adjustments=adjustments,
        collateral_epoch_id=f"block:{BLK_NUMBER}:sweep-cal",
    )
    cal_families = {e["winner_route_family"] for e in sweep_cal["results"] if e["has_winner"]}
    assert {"light_inventory", "direct_single"}.issubset(cal_families), (
        "expected both light_inventory and direct_single under lifecycle calibration, "
        f"got {cal_families}"
    )

    # Case 3: >u64 bigint sizes (25 rETH > 2^64-1) preserve exact Python ints with zero floats.
    big_sizes = (PROBE_RETH_WEI, 25 * 10**18)
    req_big = _build_size_sweep_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=big_sizes,
        inventory_reth_wei=25 * 10**18,
        collateral_epoch_id=f"block:{BLK_NUMBER}:sweep-big",
    )
    sweep_big = bridge.evaluate_reth_joint_block_size_sweep(req_big)
    _assert_size_sweep_verdict_and_python_parity(
        bridge,
        sweep_big,
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=big_sizes,
        inventory_reth_wei=25 * 10**18,
        collateral_epoch_id=f"block:{BLK_NUMBER}:sweep-big",
    )
    assert sweep_big["results"][1]["eth_redeemed_wei"] > (1 << 64)

    # Case 4: Zero-optimal block (all pools unusable) -> eligible_sizes_count=0, has_optimal=False.
    direct_unusable = [
        {**p, "usable": False, "liquidity": 0, "status": "pool_unusable"} for p in direct_pools
    ]
    unusable_ekubo = {**wsteth_ekubo, "usable": False, "liquidity": 0, "status": "pool_unusable"}
    unusable_v4 = [
        {**p, "usable": False, "liquidity": 0, "status": "pool_unusable"} for p in wsteth_v4
    ]
    req_none = _build_size_sweep_request(
        direct_pools=direct_unusable,
        wsteth_ekubo=unusable_ekubo,
        wsteth_v4=unusable_v4,
        sweep_sizes_reth_wei=(PROBE_RETH_WEI, 2 * PROBE_RETH_WEI),
        collateral_epoch_id=f"block:{BLK_NUMBER}:sweep-none",
    )
    sweep_none = bridge.evaluate_reth_joint_block_size_sweep(req_none)
    _assert_size_sweep_verdict_and_python_parity(
        bridge,
        sweep_none,
        direct_pools=direct_unusable,
        wsteth_ekubo=unusable_ekubo,
        wsteth_v4=unusable_v4,
        sweep_sizes_reth_wei=(PROBE_RETH_WEI, 2 * PROBE_RETH_WEI),
        collateral_epoch_id=f"block:{BLK_NUMBER}:sweep-none",
    )
    assert sweep_none["eligible_sizes_count"] == 0
    assert sweep_none["has_optimal"] is False
    assert sweep_none["best_size_reth_wei"] is None


def test_joint_block_size_sweep_capacity_bounded_parity_and_boundaries(
    bridge: FastpathBridge,
) -> None:
    """Capacity-bounded single-FFI size sweep enforces exact on-chain Rocket Pool burn capacity
    math (pure integer U256/U512, zero floats) across None, 1-wei dust, 1.5 ETH + injected q_cap,
    100 ETH, U256::MAX, and zero-optimal blocks with bit-for-bit Python parity."""
    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()
    inv_cap = 100_000_000_000_000_000  # 0.10 rETH

    # 1. max_collateral_eth_wei=None (both omitted and explicit None) -> 100% Wave 40 parity.
    req_omitted = _build_size_sweep_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=SWEEP_7_SIZES_WEI,
        inventory_reth_wei=inv_cap,
        collateral_epoch_id=f"block:{BLK_NUMBER}:cap-none",
    )
    req_explicit_none = _build_size_sweep_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=SWEEP_7_SIZES_WEI,
        inventory_reth_wei=inv_cap,
        collateral_epoch_id=f"block:{BLK_NUMBER}:cap-none",
        max_collateral_eth_wei=None,
    )
    sweep_omitted = bridge.evaluate_reth_joint_block_size_sweep(req_omitted)
    sweep_explicit_none = bridge.evaluate_reth_joint_block_size_sweep(req_explicit_none)
    assert sweep_explicit_none == sweep_omitted
    _assert_size_sweep_verdict_and_python_parity(
        bridge,
        sweep_omitted,
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=SWEEP_7_SIZES_WEI,
        inventory_reth_wei=inv_cap,
        collateral_epoch_id=f"block:{BLK_NUMBER}:cap-none",
        max_collateral_eth_wei=None,
    )
    assert sweep_omitted["capacity_bounded"] is False
    assert sweep_omitted["max_collateral_eth_wei"] is None
    assert sweep_omitted["max_burnable_reth_wei"] is None
    assert sweep_omitted["sizes_filtered_by_capacity"] == 0
    assert sweep_omitted["unbounded_would_exceed_capacity"] is False
    assert sweep_omitted["unbounded_best_size_reth_wei"] == sweep_omitted["best_size_reth_wei"]
    assert (
        sweep_omitted["unbounded_best_expected_net_profit_wei"]
        == sweep_omitted["best_expected_net_profit_wei"]
    )
    assert all(e["capacity_eligible"] is True for e in sweep_omitted["results"])

    # 2. Real Mainnet 1-wei dust block (and 0-wei block): all 7 sizes capacity_eligible=False,
    #    sizes_filtered_by_capacity=7, eligible_sizes_count=0, has_optimal=False,
    #    best_size_reth_wei=None, unbounded_would_exceed_capacity=True, max_burnable_reth_wei=0.
    for dust_cap in (0, 1):
        req_dust = _build_size_sweep_request(
            direct_pools=direct_pools,
            wsteth_ekubo=wsteth_ekubo,
            wsteth_v4=wsteth_v4,
            sweep_sizes_reth_wei=SWEEP_7_SIZES_WEI,
            inventory_reth_wei=inv_cap,
            collateral_epoch_id=f"block:{BLK_NUMBER}:cap-dust-{dust_cap}",
            max_collateral_eth_wei=dust_cap,
        )
        sweep_dust = bridge.evaluate_reth_joint_block_size_sweep(req_dust)
        _assert_size_sweep_verdict_and_python_parity(
            bridge,
            sweep_dust,
            direct_pools=direct_pools,
            wsteth_ekubo=wsteth_ekubo,
            wsteth_v4=wsteth_v4,
            sweep_sizes_reth_wei=SWEEP_7_SIZES_WEI,
            inventory_reth_wei=inv_cap,
            collateral_epoch_id=f"block:{BLK_NUMBER}:cap-dust-{dust_cap}",
            max_collateral_eth_wei=dust_cap,
        )
        assert sweep_dust["capacity_bounded"] is True
        assert sweep_dust["max_collateral_eth_wei"] == dust_cap
        assert sweep_dust["max_burnable_reth_wei"] == 0
        assert sweep_dust["sizes_evaluated"] == 7
        assert len(sweep_dust["results"]) == 7
        assert all(e["capacity_eligible"] is False for e in sweep_dust["results"])
        assert sweep_dust["sizes_filtered_by_capacity"] == 7
        assert sweep_dust["eligible_sizes_count"] == 0
        assert sweep_dust["has_optimal"] is False
        assert sweep_dust["best_size_reth_wei"] is None
        assert sweep_dust["best_decision_sha256"] is None
        assert sweep_dust["unbounded_would_exceed_capacity"] is True
        assert (
            sweep_dust["unbounded_best_size_reth_wei"]
            == sweep_omitted["unbounded_best_size_reth_wei"]
        )
        assert (
            sweep_dust["unbounded_best_expected_net_profit_wei"]
            == sweep_omitted["unbounded_best_expected_net_profit_wei"]
        )

    # 3. 1.5 ETH collateral cap with exact injected q_cap = (cap * 10**18) // RATE_WAD
    #    on a grid spanning 0.10..5.00 rETH: filters 2.0/3.0/5.0 rETH, selects non-reverting
    #    q* <= q_cap matching Python bit-for-bit, unbounded_would_exceed_capacity=True.
    cap_1_5_eth = 1_500_000_000_000_000_000
    q_cap = (cap_1_5_eth * 10**18) // RATE_WAD
    assert (q_cap * RATE_WAD) // 10**18 <= cap_1_5_eth
    wide_grid_with_qcap: tuple[int, ...] = (
        100_000_000_000_000_000,  # 0.10 rETH
        250_000_000_000_000_000,  # 0.25 rETH
        500_000_000_000_000_000,  # 0.50 rETH
        1_000_000_000_000_000_000,  # 1.00 rETH
        q_cap,  # ~1.272667 rETH (exact burn boundary)
        2_000_000_000_000_000_000,  # 2.00 rETH (> 1.5 ETH)
        3_000_000_000_000_000_000,  # 3.00 rETH (> 1.5 ETH)
        5_000_000_000_000_000_000,  # 5.00 rETH (> 1.5 ETH)
    )
    req_wide_unbounded = _build_size_sweep_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=wide_grid_with_qcap,
        inventory_reth_wei=inv_cap,
        collateral_epoch_id=f"block:{BLK_NUMBER}:cap-1p5eth",
    )
    sweep_wide_unbounded = bridge.evaluate_reth_joint_block_size_sweep(req_wide_unbounded)

    req_1_5_eth = _build_size_sweep_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=wide_grid_with_qcap,
        inventory_reth_wei=inv_cap,
        collateral_epoch_id=f"block:{BLK_NUMBER}:cap-1p5eth",
        max_collateral_eth_wei=cap_1_5_eth,
    )
    sweep_1_5_eth = bridge.evaluate_reth_joint_block_size_sweep(req_1_5_eth)
    _assert_size_sweep_verdict_and_python_parity(
        bridge,
        sweep_1_5_eth,
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=wide_grid_with_qcap,
        inventory_reth_wei=inv_cap,
        collateral_epoch_id=f"block:{BLK_NUMBER}:cap-1p5eth",
        max_collateral_eth_wei=cap_1_5_eth,
    )
    assert sweep_1_5_eth["capacity_bounded"] is True
    assert sweep_1_5_eth["max_collateral_eth_wei"] == cap_1_5_eth
    assert sweep_1_5_eth["max_burnable_reth_wei"] == q_cap
    assert sweep_1_5_eth["sizes_filtered_by_capacity"] == 3
    assert sweep_1_5_eth["has_optimal"] is True
    assert sweep_1_5_eth["best_size_reth_wei"] is not None
    assert sweep_1_5_eth["best_size_reth_wei"] <= q_cap
    assert sweep_1_5_eth["unbounded_would_exceed_capacity"] is True
    assert (
        sweep_1_5_eth["unbounded_best_size_reth_wei"] == sweep_wide_unbounded["best_size_reth_wei"]
    )
    assert (
        sweep_1_5_eth["unbounded_best_expected_net_profit_wei"]
        == sweep_wide_unbounded["best_expected_net_profit_wei"]
    )
    best_row_1_5 = next(
        e
        for e in sweep_1_5_eth["results"]
        if e["size_reth_wei"] == sweep_1_5_eth["best_size_reth_wei"]
    )
    assert best_row_1_5["capacity_eligible"] is True
    assert best_row_1_5["eth_redeemed_wei"] <= cap_1_5_eth
    # Permutation invariance holds under capacity bound too.
    req_1_5_perm = _build_size_sweep_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=tuple(reversed(wide_grid_with_qcap)),
        inventory_reth_wei=inv_cap,
        collateral_epoch_id=f"block:{BLK_NUMBER}:cap-1p5eth",
        max_collateral_eth_wei=cap_1_5_eth,
    )
    assert bridge.evaluate_reth_joint_block_size_sweep(req_1_5_perm) == sweep_1_5_eth

    # 4. 100 ETH collateral cap (> u64::MAX): matches unbounded winner bit-for-bit,
    #    sizes_filtered_by_capacity=0, unbounded_would_exceed_capacity=False.
    cap_100_eth = 100_000_000_000_000_000_000
    req_100_eth = _build_size_sweep_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=wide_grid_with_qcap,
        inventory_reth_wei=inv_cap,
        collateral_epoch_id=f"block:{BLK_NUMBER}:cap-1p5eth",
        max_collateral_eth_wei=cap_100_eth,
    )
    sweep_100_eth = bridge.evaluate_reth_joint_block_size_sweep(req_100_eth)
    _assert_size_sweep_verdict_and_python_parity(
        bridge,
        sweep_100_eth,
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=wide_grid_with_qcap,
        inventory_reth_wei=inv_cap,
        collateral_epoch_id=f"block:{BLK_NUMBER}:cap-1p5eth",
        max_collateral_eth_wei=cap_100_eth,
    )
    assert sweep_100_eth["capacity_bounded"] is True
    assert sweep_100_eth["max_collateral_eth_wei"] == cap_100_eth
    assert sweep_100_eth["max_burnable_reth_wei"] == (cap_100_eth * 10**18) // RATE_WAD
    assert sweep_100_eth["sizes_filtered_by_capacity"] == 0
    assert sweep_100_eth["unbounded_would_exceed_capacity"] is False
    for key in (
        "eligible_sizes_count",
        "has_optimal",
        "best_size_reth_wei",
        "best_decision_sha256",
        "best_route_family",
        "best_route_id",
        "best_expected_net_profit_wei",
        "best_policy_max_bribe_wei",
        "unbounded_best_size_reth_wei",
        "unbounded_best_expected_net_profit_wei",
        "results",
    ):
        assert sweep_100_eth[key] == sweep_wide_unbounded[key]

    # 5. U256::MAX collateral cap passes full FFI + U512 floor division with zero floats.
    u256_max = (1 << 256) - 1
    req_u256_max = _build_size_sweep_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=(PROBE_RETH_WEI, 2 * PROBE_RETH_WEI),
        inventory_reth_wei=inv_cap,
        collateral_epoch_id=f"block:{BLK_NUMBER}:cap-u256max",
        max_collateral_eth_wei=u256_max,
    )
    sweep_u256_max = bridge.evaluate_reth_joint_block_size_sweep(req_u256_max)
    _assert_no_floats(sweep_u256_max)
    assert sweep_u256_max["capacity_bounded"] is True
    assert sweep_u256_max["max_collateral_eth_wei"] == u256_max
    assert sweep_u256_max["max_burnable_reth_wei"] == (u256_max * 10**18) // RATE_WAD
    assert sweep_u256_max["sizes_filtered_by_capacity"] == 0
    assert sweep_u256_max["unbounded_would_exceed_capacity"] is False

    # 6. Zero-optimal block with 1-wei cap -> unbounded_would_exceed_capacity=False.
    direct_unusable = [
        {**p, "usable": False, "liquidity": 0, "status": "pool_unusable"} for p in direct_pools
    ]
    unusable_ekubo = {**wsteth_ekubo, "usable": False, "liquidity": 0, "status": "pool_unusable"}
    unusable_v4 = [
        {**p, "usable": False, "liquidity": 0, "status": "pool_unusable"} for p in wsteth_v4
    ]
    req_none_dust = _build_size_sweep_request(
        direct_pools=direct_unusable,
        wsteth_ekubo=unusable_ekubo,
        wsteth_v4=unusable_v4,
        sweep_sizes_reth_wei=(PROBE_RETH_WEI, 2 * PROBE_RETH_WEI),
        collateral_epoch_id=f"block:{BLK_NUMBER}:cap-none-dust",
        max_collateral_eth_wei=1,
    )
    sweep_none_dust = bridge.evaluate_reth_joint_block_size_sweep(req_none_dust)
    _assert_size_sweep_verdict_and_python_parity(
        bridge,
        sweep_none_dust,
        direct_pools=direct_unusable,
        wsteth_ekubo=unusable_ekubo,
        wsteth_v4=unusable_v4,
        sweep_sizes_reth_wei=(PROBE_RETH_WEI, 2 * PROBE_RETH_WEI),
        collateral_epoch_id=f"block:{BLK_NUMBER}:cap-none-dust",
        max_collateral_eth_wei=1,
    )
    assert sweep_none_dust["sizes_filtered_by_capacity"] == 2
    assert sweep_none_dust["unbounded_best_size_reth_wei"] is None
    assert sweep_none_dust["unbounded_would_exceed_capacity"] is False


def test_joint_block_size_sweep_fail_closed_hostile_and_decoder_rejections(
    bridge: FastpathBridge,
) -> None:
    """Hostile C-ABI inputs, bad sweep requests, and tampered sweep payloads fail closed."""
    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()
    req = _build_size_sweep_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=SWEEP_7_SIZES_WEI,
        inventory_reth_wei=PROBE_RETH_WEI,
    )
    valid_sweep = bridge.evaluate_reth_joint_block_size_sweep(req)

    # 1. Raw C-ABI fail-closed checks.
    assert _call_raw_size_sweep_c_abi(bridge, None, 10)["ok"] is False
    assert _call_raw_size_sweep_c_abi(bridge, b"{}", 0)["ok"] is False
    assert _call_raw_size_sweep_c_abi(bridge, b'{"a":\x00}')["ok"] is False
    assert _call_raw_size_sweep_c_abi(bridge, b"\xff\xfe\xfd\xfc")["ok"] is False
    assert _call_raw_size_sweep_c_abi(bridge, b'{"sweep_sizes_reth_wei": [1.5]}')["ok"] is False
    assert _call_raw_size_sweep_c_abi(bridge, b'{"rogue": 1}')["ok"] is False

    # 2. Bridge request fail-closed checks (empty, duplicate, >32, zero, >=2^127, float, rogue).
    with pytest.raises(TypeError, match="mapping"):
        bridge.evaluate_reth_joint_block_size_sweep(["not-a-dict"])  # type: ignore[arg-type]
    with pytest.raises(FastpathCallError, match="compact_wire"):
        bridge.evaluate_reth_joint_block_size_sweep({**req, "compact_wire": True})
    with pytest.raises(FastpathCallError, match="compact_wire"):
        bridge.evaluate_reth_joint_block_size_sweep(
            {**req, "wsteth_two_hop": {**req["wsteth_two_hop"], "compact_wire": True}}
        )
    with pytest.raises(FastpathCallError, match=r"1\.\.=32"):
        bridge.evaluate_reth_joint_block_size_sweep({**req, "sweep_sizes_reth_wei": []})
    with pytest.raises(FastpathCallError, match="duplicate"):
        bridge.evaluate_reth_joint_block_size_sweep(
            {**req, "sweep_sizes_reth_wei": [PROBE_RETH_WEI, PROBE_RETH_WEI]}
        )
    with pytest.raises(FastpathCallError, match=r"1\.\.=32"):
        bridge.evaluate_reth_joint_block_size_sweep(
            {**req, "sweep_sizes_reth_wei": [i * 10**16 for i in range(1, 34)]}
        )
    with pytest.raises(FastpathCallError, match=r"1\.\.2\^127"):
        bridge.evaluate_reth_joint_block_size_sweep({**req, "sweep_sizes_reth_wei": [0]})
    with pytest.raises(FastpathCallError, match=r"1\.\.2\^127"):
        bridge.evaluate_reth_joint_block_size_sweep({**req, "sweep_sizes_reth_wei": [1 << 127]})
    with pytest.raises(TypeError, match="float"):
        bridge.evaluate_reth_joint_block_size_sweep({**req, "sweep_sizes_reth_wei": [1.5]})
    with pytest.raises(FastpathCallError, match="unknown field"):
        bridge.evaluate_reth_joint_block_size_sweep({**req, "rogue_field": 1})
    with pytest.raises(FastpathCallError, match="interior NUL"):
        bridge.evaluate_reth_joint_block_size_sweep({**req, "collateral_epoch_id": "bad\x00epoch"})

    # 2b. Invalid max_collateral_eth_wei (negative, float, bool, string, >U256::MAX).
    for bad_cap in (-1, -(1 << 100), 1.5, 1.0, True, False, "100", "abc", "", 1 << 256):
        with pytest.raises(FastpathCallError, match="max_collateral_eth_wei"):
            bridge.evaluate_reth_joint_block_size_sweep({**req, "max_collateral_eth_wei": bad_cap})

    # Raw C-ABI rejects invalid max_collateral_eth_wei JSON payloads directly too.
    for bad_raw_cap in (b"-1", b"1.5", b"true", b'"abc"', b'"-1"', b'"01"', b'"1.5"', b'"0x10"'):
        raw_req_bytes = json.dumps({**req}).encode("utf-8")
        # Inject max_collateral_eth_wei before closing brace.
        patched = raw_req_bytes[:-1] + b',"max_collateral_eth_wei":' + bad_raw_cap + b"}"
        assert _call_raw_size_sweep_c_abi(bridge, patched)["ok"] is False

    # 3. Decoder fail-closed checks on tampered sweep payloads.
    with pytest.raises(FastpathCallError, match="schema"):
        _decode_reth_joint_block_size_sweep({**valid_sweep, "schema": "oasis.wrong.v1"})
    with pytest.raises(FastpathCallError, match="key mismatch"):
        _decode_reth_joint_block_size_sweep({**valid_sweep, "rogue_key": 1})
    with pytest.raises(FastpathCallError, match="chain_id"):
        _decode_reth_joint_block_size_sweep({**valid_sweep, "chain_id": 8453})
    with pytest.raises(FastpathCallError, match="chain_id"):
        _decode_reth_joint_block_size_sweep({**valid_sweep, "chain_id": True})

    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        with pytest.raises(FastpathCallError, match=flag):
            _decode_reth_joint_block_size_sweep({**valid_sweep, flag: True})

    # Tampered best_* selection (size, sha256, route_id, profit, bribe) MUST fail closed!
    other_size = next(
        e["size_reth_wei"]
        for e in valid_sweep["results"]
        if e["size_reth_wei"] != valid_sweep["best_size_reth_wei"]
    )
    with pytest.raises(FastpathCallError, match="inconsistent"):
        _decode_reth_joint_block_size_sweep({**valid_sweep, "best_size_reth_wei": other_size})
    with pytest.raises(FastpathCallError, match="inconsistent"):
        _decode_reth_joint_block_size_sweep({**valid_sweep, "best_decision_sha256": "0" * 64})
    with pytest.raises(FastpathCallError, match="inconsistent"):
        _decode_reth_joint_block_size_sweep(
            {**valid_sweep, "best_route_id": "direct_single:tampered"}
        )
    with pytest.raises(FastpathCallError, match="inconsistent"):
        _decode_reth_joint_block_size_sweep(
            {
                **valid_sweep,
                "best_expected_net_profit_wei": valid_sweep["best_expected_net_profit_wei"] + 1,
            }
        )
    with pytest.raises(FastpathCallError, match="inconsistent"):
        _decode_reth_joint_block_size_sweep(
            {
                **valid_sweep,
                "best_policy_max_bribe_wei": valid_sweep["best_policy_max_bribe_wei"] + 1,
            }
        )

    # Tampered counts & ordering & entry fields.
    with pytest.raises(FastpathCallError, match="eligible_sizes_count"):
        _decode_reth_joint_block_size_sweep(
            {**valid_sweep, "eligible_sizes_count": valid_sweep["eligible_sizes_count"] - 1}
        )
    with pytest.raises(FastpathCallError, match="has_optimal"):
        _decode_reth_joint_block_size_sweep({**valid_sweep, "has_optimal": False})
    with pytest.raises(FastpathCallError, match="strictly ascending"):
        swapped = copy.deepcopy(valid_sweep)
        swapped["results"][0], swapped["results"][1] = swapped["results"][1], swapped["results"][0]
        _decode_reth_joint_block_size_sweep(swapped)
    with pytest.raises(FastpathCallError, match="strictly ascending"):
        duped = copy.deepcopy(valid_sweep)
        duped["results"][1]["size_reth_wei"] = duped["results"][0]["size_reth_wei"]
        _decode_reth_joint_block_size_sweep(duped)
    with pytest.raises(FastpathCallError):
        float_entry = copy.deepcopy(valid_sweep)
        float_entry["results"][0]["winner_expected_net_profit_wei"] = 1.5
        _decode_reth_joint_block_size_sweep(float_entry)
    with pytest.raises(FastpathCallError, match="must be null"):
        half_null = copy.deepcopy(valid_sweep)
        half_null["results"][0]["has_winner"] = False
        _decode_reth_joint_block_size_sweep(half_null)

    # Tampered capacity fields on unbounded payload MUST fail closed.
    with pytest.raises(FastpathCallError, match="capacity_bounded"):
        _decode_reth_joint_block_size_sweep({**valid_sweep, "capacity_bounded": 1})
    with pytest.raises(FastpathCallError, match="must be null"):
        _decode_reth_joint_block_size_sweep({**valid_sweep, "max_collateral_eth_wei": 1})
    with pytest.raises(FastpathCallError, match="must be null"):
        _decode_reth_joint_block_size_sweep({**valid_sweep, "max_burnable_reth_wei": 1})
    with pytest.raises(FastpathCallError, match="sizes_filtered_by_capacity"):
        _decode_reth_joint_block_size_sweep({**valid_sweep, "sizes_filtered_by_capacity": 1})
    with pytest.raises(FastpathCallError, match="unbounded_would_exceed_capacity"):
        _decode_reth_joint_block_size_sweep(
            {**valid_sweep, "unbounded_would_exceed_capacity": True}
        )
    with pytest.raises(FastpathCallError, match="unbounded_best"):
        _decode_reth_joint_block_size_sweep(
            {**valid_sweep, "unbounded_best_size_reth_wei": other_size}
        )
    with pytest.raises(FastpathCallError, match="unbounded_best"):
        _decode_reth_joint_block_size_sweep(
            {
                **valid_sweep,
                "unbounded_best_expected_net_profit_wei": (
                    valid_sweep["unbounded_best_expected_net_profit_wei"] + 1
                ),
            }
        )
    with pytest.raises(FastpathCallError, match="capacity_eligible"):
        bad_elig = copy.deepcopy(valid_sweep)
        bad_elig["results"][0]["capacity_eligible"] = False
        _decode_reth_joint_block_size_sweep(bad_elig)

    # Tampered capacity fields on capacity-bounded payload MUST fail closed.
    # 0.50 ETH filters 0.50 & 1.00 rETH on SWEEP_7_SIZES_WEI.
    bounded_cap = 500_000_000_000_000_000
    valid_bounded = bridge.evaluate_reth_joint_block_size_sweep(
        {**req, "max_collateral_eth_wei": bounded_cap}
    )
    assert valid_bounded["capacity_bounded"] is True
    assert valid_bounded["sizes_filtered_by_capacity"] > 0
    assert valid_bounded["unbounded_would_exceed_capacity"] is True
    with pytest.raises(FastpathCallError, match="must be non-null"):
        _decode_reth_joint_block_size_sweep({**valid_bounded, "max_collateral_eth_wei": None})
    with pytest.raises(FastpathCallError, match="must be non-null"):
        _decode_reth_joint_block_size_sweep({**valid_bounded, "max_burnable_reth_wei": None})
    with pytest.raises(FastpathCallError):
        _decode_reth_joint_block_size_sweep({**valid_bounded, "max_collateral_eth_wei": 1.5})
    with pytest.raises(FastpathCallError):
        _decode_reth_joint_block_size_sweep({**valid_bounded, "max_burnable_reth_wei": True})
    with pytest.raises(FastpathCallError, match="sizes_filtered_by_capacity"):
        _decode_reth_joint_block_size_sweep(
            {
                **valid_bounded,
                "sizes_filtered_by_capacity": valid_bounded["sizes_filtered_by_capacity"] - 1,
            }
        )
    with pytest.raises(FastpathCallError, match="unbounded_would_exceed_capacity"):
        _decode_reth_joint_block_size_sweep(
            {**valid_bounded, "unbounded_would_exceed_capacity": False}
        )
    with pytest.raises(FastpathCallError, match="capacity_eligible"):
        flip_cap = copy.deepcopy(valid_bounded)
        flip_cap["results"][-1]["capacity_eligible"] = True
        _decode_reth_joint_block_size_sweep(flip_cap)
    with pytest.raises(FastpathCallError, match="key mismatch"):
        missing_key = dict(valid_bounded)
        del missing_key["max_burnable_reth_wei"]
        _decode_reth_joint_block_size_sweep(missing_key)

    # Canonical decimal string fallback decodes identically without mutating caller input.
    str_sweep = copy.deepcopy(valid_sweep)
    str_sweep["base_fee_wei"] = str(str_sweep["base_fee_wei"])
    str_sweep["best_size_reth_wei"] = str(str_sweep["best_size_reth_wei"])
    str_sweep["best_expected_net_profit_wei"] = str(str_sweep["best_expected_net_profit_wei"])
    str_sweep["best_policy_max_bribe_wei"] = str(str_sweep["best_policy_max_bribe_wei"])
    str_sweep["unbounded_best_size_reth_wei"] = str(str_sweep["unbounded_best_size_reth_wei"])
    str_sweep["unbounded_best_expected_net_profit_wei"] = str(
        str_sweep["unbounded_best_expected_net_profit_wei"]
    )
    str_sweep["results"][0]["size_reth_wei"] = str(str_sweep["results"][0]["size_reth_wei"])
    str_sweep["results"][0]["eth_redeemed_wei"] = str(str_sweep["results"][0]["eth_redeemed_wei"])
    snapshot_before = copy.deepcopy(str_sweep)
    decoded_str = _decode_reth_joint_block_size_sweep(str_sweep)
    assert decoded_str == valid_sweep
    assert str_sweep == snapshot_before

    str_bounded = copy.deepcopy(valid_bounded)
    str_bounded["max_collateral_eth_wei"] = str(str_bounded["max_collateral_eth_wei"])
    str_bounded["max_burnable_reth_wei"] = str(str_bounded["max_burnable_reth_wei"])
    str_bounded["unbounded_best_size_reth_wei"] = str(str_bounded["unbounded_best_size_reth_wei"])
    str_bounded["unbounded_best_expected_net_profit_wei"] = str(
        str_bounded["unbounded_best_expected_net_profit_wei"]
    )
    bounded_snap = copy.deepcopy(str_bounded)
    assert _decode_reth_joint_block_size_sweep(str_bounded) == valid_bounded
    assert str_bounded == bounded_snap


def test_reth_joint_block_size_sweep_release_latency(bridge: FastpathBridge) -> None:
    """Measure 7-size single-FFI sweep release latency vs 7x individual Rust verdict calls
    and 7x full Python reference pipeline calls."""
    if "release" not in bridge.lib_path.parts:
        pytest.skip(f"release binary required for latency assertion; loaded {bridge.lib_path}")

    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()
    inv_cap = 100_000_000_000_000_000  # 0.10 rETH
    sweep_req = _build_size_sweep_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=SWEEP_7_SIZES_WEI,
        inventory_reth_wei=inv_cap,
    )
    single_reqs = [
        _build_joint_request(
            direct_pools=direct_pools,
            wsteth_ekubo=wsteth_ekubo,
            wsteth_v4=wsteth_v4,
            sizes_wei=(size_q,),
            probe_size_reth_wei=size_q,
            inventory_reth_wei=inv_cap,
            stress_base_fees_wei=(),
            include_crossovers=False,
            collateral_epoch_id=f"block:{BLK_NUMBER}:sweep",
        )
        for size_q in SWEEP_7_SIZES_WEI
    ]

    # Warmup 30 sweep calls.
    for _ in range(30):
        sw = bridge.evaluate_reth_joint_block_size_sweep(sweep_req)
        assert sw["execution_eligible"] is False
        assert sw["sizes_evaluated"] == 7
        assert sw["has_optimal"] is True

    # Measure 300 end-to-end 7-size single-FFI sweep calls.
    sweep_ns: list[int] = []
    for _ in range(300):
        t0 = time.perf_counter_ns()
        sw = bridge.evaluate_reth_joint_block_size_sweep(sweep_req)
        sweep_ns.append(time.perf_counter_ns() - t0)
        assert sw["release_permitted"] is False

    # Measure phase breakdown (py_enc, ffi, py_dec) + exact wire byte count.
    raw_fn = bridge._eval_reth_joint_block_size_sweep_fn
    assert raw_fn is not None
    enc_ns: list[int] = []
    ffi_ns: list[int] = []
    dec_ns: list[int] = []
    sweep_wire_bytes = 0
    for _ in range(300):
        t0 = time.perf_counter_ns()
        sanitized = _sanitize_reth_joint_block_value(sweep_req, "request")
        assert isinstance(sanitized, dict)
        encoded = pydantic_core.to_json(sanitized)
        t1 = time.perf_counter_ns()
        ptr = raw_fn(encoded, len(encoded))
        assert ptr
        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            bridge._free_fn(ptr)
        assert raw_bytes is not None
        sweep_wire_bytes = len(raw_bytes)
        t2 = time.perf_counter_ns()
        parsed: Any = pydantic_core.from_json(raw_bytes, allow_inf_nan=False, cache_strings="keys")
        decoded = _decode_reth_joint_block_size_sweep(parsed["result"])
        t3 = time.perf_counter_ns()
        assert decoded["release_permitted"] is False
        enc_ns.append(t1 - t0)
        ffi_ns.append(t2 - t1)
        dec_ns.append(t3 - t2)

    # Measure 7x individual Rust verdict calls (100 sweeps after 10 warmups).
    for _ in range(10):
        for sr in single_reqs:
            bridge.evaluate_reth_joint_block_verdict(sr)
    verdict_7x_ns: list[int] = []
    for _ in range(100):
        t0 = time.perf_counter_ns()
        for sr in single_reqs:
            v = bridge.evaluate_reth_joint_block_verdict(sr)
            assert v["release_permitted"] is False
        verdict_7x_ns.append(time.perf_counter_ns() - t0)

    # Measure 7x full Python reference pipeline calls (15 sweeps after 2 warmups).
    for _ in range(2):
        for size_q in SWEEP_7_SIZES_WEI:
            _run_python_reference_pipeline(
                direct_pools=direct_pools,
                wsteth_ekubo=wsteth_ekubo,
                wsteth_v4=wsteth_v4,
                sizes_wei=SWEEP_7_SIZES_WEI,
                probe_size_reth_wei=size_q,
                inventory_reth_wei=inv_cap,
                stress_base_fees_wei=(),
                include_crossovers=False,
                collateral_epoch_id=f"block:{BLK_NUMBER}:sweep",
            )
    py_7x_ns: list[int] = []
    for _ in range(15):
        t0 = time.perf_counter_ns()
        for size_q in SWEEP_7_SIZES_WEI:
            py_out = _run_python_reference_pipeline(
                direct_pools=direct_pools,
                wsteth_ekubo=wsteth_ekubo,
                wsteth_v4=wsteth_v4,
                sizes_wei=SWEEP_7_SIZES_WEI,
                probe_size_reth_wei=size_q,
                inventory_reth_wei=inv_cap,
                stress_base_fees_wei=(),
                include_crossovers=False,
                collateral_epoch_id=f"block:{BLK_NUMBER}:sweep",
            )
            assert py_out["decision"].execution_eligible is False
        py_7x_ns.append(time.perf_counter_ns() - t0)

    sweep_ns.sort()
    p50_ms = statistics.median(sweep_ns) / 1_000_000.0
    p95_ms = sweep_ns[int(len(sweep_ns) * 0.95) - 1] / 1_000_000.0
    py_enc_ms = statistics.median(enc_ns) / 1_000_000.0
    ffi_ms = statistics.median(ffi_ns) / 1_000_000.0
    py_dec_ms = statistics.median(dec_ns) / 1_000_000.0
    verdict_7x_p50_ms = statistics.median(verdict_7x_ns) / 1_000_000.0
    py_7x_p50_ms = statistics.median(py_7x_ns) / 1_000_000.0
    speedup_vs_python = py_7x_p50_ms / p50_ms if p50_ms > 0 else 0.0
    speedup_vs_7x_verdict = verdict_7x_p50_ms / p50_ms if p50_ms > 0 else 0.0

    print(
        f"reth_joint_block_size_sweep_7size_release_latency: "
        f"py_enc_ms={py_enc_ms:.4f}ms ffi_ms={ffi_ms:.4f}ms py_dec_ms={py_dec_ms:.4f}ms "
        f"total_p50_ms={p50_ms:.4f}ms total_p95_ms={p95_ms:.4f}ms "
        f"sweep_wire_bytes={sweep_wire_bytes} "
        f"7x_verdict_p50_ms={verdict_7x_p50_ms:.4f}ms 7x_py_p50_ms={py_7x_p50_ms:.4f}ms "
        f"speedup_vs_7x_verdict={speedup_vs_7x_verdict:.2f}x "
        f"speedup_vs_python={speedup_vs_python:.2f}x"
    )
    assert p50_ms < 2.0, (
        f"expected 7-size sweep release p50 < 2.0ms, got p50={p50_ms:.4f}ms p95={p95_ms:.4f}ms"
    )
    assert speedup_vs_python >= 30.0, (
        f"expected 7-size sweep >= 30.0x faster than 7x Python, got {speedup_vs_python:.2f}x"
    )
    assert speedup_vs_7x_verdict >= 1.5, (
        f"expected 7-size sweep >= 1.5x faster than 7x verdict calls, "
        f"got {speedup_vs_7x_verdict:.2f}x"
    )

    # Also verify capacity-bounded 7-size sweep (1.5 ETH cap + injected q_cap) release latency.
    cap_1_5_eth = 1_500_000_000_000_000_000
    q_cap = (cap_1_5_eth * 10**18) // RATE_WAD
    bounded_7_sizes: tuple[int, ...] = (
        100_000_000_000_000_000,
        250_000_000_000_000_000,
        500_000_000_000_000_000,
        1_000_000_000_000_000_000,
        q_cap,
        2_000_000_000_000_000_000,
        5_000_000_000_000_000_000,
    )
    bounded_req = _build_size_sweep_request(
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sweep_sizes_reth_wei=bounded_7_sizes,
        inventory_reth_wei=inv_cap,
        max_collateral_eth_wei=cap_1_5_eth,
    )
    for _ in range(30):
        sw_cap = bridge.evaluate_reth_joint_block_size_sweep(bounded_req)
        assert sw_cap["capacity_bounded"] is True
        assert sw_cap["sizes_filtered_by_capacity"] == 2
        assert sw_cap["has_optimal"] is True
        assert sw_cap["release_permitted"] is False
    cap_sweep_ns: list[int] = []
    for _ in range(300):
        t0 = time.perf_counter_ns()
        sw_cap = bridge.evaluate_reth_joint_block_size_sweep(bounded_req)
        cap_sweep_ns.append(time.perf_counter_ns() - t0)
        assert sw_cap["unbounded_would_exceed_capacity"] is True
    cap_sweep_ns.sort()
    cap_p50_ms = statistics.median(cap_sweep_ns) / 1_000_000.0
    cap_p95_ms = cap_sweep_ns[int(len(cap_sweep_ns) * 0.95) - 1] / 1_000_000.0
    cap_speedup_vs_python = py_7x_p50_ms / cap_p50_ms if cap_p50_ms > 0 else 0.0
    print(
        f"reth_joint_block_size_sweep_7size_capacity_bounded_release_latency: "
        f"p50_ms={cap_p50_ms:.4f}ms p95_ms={cap_p95_ms:.4f}ms "
        f"speedup_vs_python={cap_speedup_vs_python:.2f}x"
    )
    assert cap_p50_ms < 2.0, (
        f"expected capacity-bounded 7-size sweep p50 < 2.0ms, got p50={cap_p50_ms:.4f}ms"
    )
    assert cap_speedup_vs_python >= 30.0, (
        f"expected capacity-bounded 7-size sweep >= 30.0x faster than Python, "
        f"got {cap_speedup_vs_python:.2f}x"
    )
