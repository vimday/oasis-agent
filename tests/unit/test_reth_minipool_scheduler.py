"""Unit and compiled-Rust E2E tests for ``oasis_agent.fastpath.reth_minipool_scheduler``."""

import copy
import os
import statistics
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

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
from oasis_agent.fastpath.reth_burn_arbiter import (
    BPS_DENOM,
    DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
    DEFAULT_MAX_BRIBE_SHARE_BPS,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_WSTETH_TWO_HOP_GAS,
    GWEI,
    WAD,
)
from oasis_agent.fastpath.reth_minipool_scheduler import (
    DEFAULT_BATCH_GAS_PROFILE,
    DEFAULT_EKUBO_0D_GAS,
    DEFAULT_EKUBO_PACKED_TO_STRUCT_OVERHEAD_GAS,
    DEFAULT_INVENTORY_0D_GAS,
    DEFAULT_INVENTORY_PACKED_TO_STRUCT_OVERHEAD_GAS,
    DEFAULT_MINIPOOL_DISTRIBUTE_GAS,
    DEFAULT_WSTETH_0D_GAS,
    DEFAULT_WSTETH_PACKED_TO_STRUCT_OVERHEAD_GAS,
    MAX_BASE_SWEEP_SIZES,
    MAX_MINIPOOL_GAS_COST,
    MAX_SCHEDULABLE_MINIPOOLS,
    MINIPOOL_BATCH_SCHEDULE_SCHEMA,
    RUST_SIZE_SWEEP_SCHEMA,
    ZERO_ADDRESS,
    BatchEvaluationPoint,
    BatchGasProfile,
    DistributableMinipool,
    MinipoolBatchScheduleResult,
    make_rust_size_sweep_batch_evaluator,
    rank_distributable_minipools,
    schedule_minipool_burn_batch,
    select_call_style_for_route_and_k,
    verify_minipool_batch_schedule,
)
from oasis_agent.fastpath.reth_wsteth_hop import UNIV4_POOL_MANAGER, WSTETH_TOKEN
from oasis_agent.fastpath.reth_wsteth_hop import ZERO_ADDRESS as HOP_ZERO_ADDRESS
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import run_reth_joint_arbiter_shadow as shadow

# Synthetic deterministic Mainnet-calibrated snapshot parameters (low-entropy block hash).
BLK_NUMBER = 26_734_269
BLK_HASH = f"0x{BLK_NUMBER:064x}"
RATE_WAD = 1_178_627_113_708_307_255
OBS_BASE_FEE_WEI = 1_671_000  # 0.001671 Gwei

# Calibrated Mainnet wstETH two-hop pool states (Ekubo + UniV4 primary/secondary).
BLK_WSTETH_EKUBO_RAW = 37_507_896_968_367_369_079_062_658_470
BLK_WSTETH_EKUBO_FIXED = 304_098_396_362_563_123_369_168_418_422_101_377_024
BLK_WSTETH_EKUBO_TICK = -224_849
BLK_WSTETH_EKUBO_LIQ = 1_280_718_491_661_846_044_347_444

BLK_WSTETH_PRIM_SQRT = 82_344_928_861_601_755_522_932_526_453
BLK_WSTETH_PRIM_TICK = 771
BLK_WSTETH_PRIM_PROTO = 102_425
BLK_WSTETH_PRIM_LIQ = 22_736_421_999_769_337_835_184

BLK_WSTETH_SEC_SQRT = 82_381_538_302_586_703_777_898_095_756
BLK_WSTETH_SEC_TICK = 780
BLK_WSTETH_SEC_PROTO = 1_638_800
BLK_WSTETH_SEC_LIQ = 6_439_470_205_406_877_788_495

DIRECT_V4_C1_TICK = -1_525
DIRECT_V4_C1_SQRT = (
    sqrt_price_at_tick(DIRECT_V4_C1_TICK) + sqrt_price_at_tick(DIRECT_V4_C1_TICK + 1)
) // 2
DIRECT_V4_C1_PROTO = 4_097_000
DIRECT_V4_C1_LIQ = 25_000_000_000_000_000_000_000

DIRECT_V4_E8_TICK = -1_520
DIRECT_V4_E8_SQRT = (
    sqrt_price_at_tick(DIRECT_V4_E8_TICK) + sqrt_price_at_tick(DIRECT_V4_E8_TICK + 1)
) // 2
DIRECT_V4_E8_PROTO = 102_425
DIRECT_V4_E8_LIQ = 60_000_000_000_000_000_000_000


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

BASE_SWEEP_GRID_WEI: tuple[int, ...] = (
    50_000_000_000_000_000,  # 0.05 rETH
    100_000_000_000_000_000,  # 0.10 rETH
    250_000_000_000_000_000,  # 0.25 rETH
    500_000_000_000_000_000,  # 0.50 rETH
    1_000_000_000_000_000_000,  # 1.00 rETH
    2_000_000_000_000_000_000,  # 2.00 rETH
    4_000_000_000_000_000_000,  # 4.00 rETH
)


def _mp_addr(idx: int) -> str:
    return f"0x{idx:040x}"


def _decision_sha(tag: str) -> str:
    return sha256_hex(f"decision:{tag}".encode())


def _assert_no_floats(obj: object, path: str = "$") -> None:
    if isinstance(obj, float):
        raise AssertionError(f"float leaked at {path}: {obj!r}")
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            if isinstance(key, float):
                raise AssertionError(f"float key leaked at {path}: {key!r}")
            _assert_no_floats(value, f"{path}.{key}")
    elif isinstance(obj, list | tuple):
        for idx, item in enumerate(obj):
            _assert_no_floats(item, f"{path}[{idx}]")


def _reseal_schedule_dict(payload: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in payload.items() if k != "schedule_sha256"}
    out = dict(payload)
    out["schedule_sha256"] = sha256_hex(canonical_json(body))
    return out


def _build_direct_pools() -> tuple[dict[str, Any], ...]:
    ekubo_pool: dict[str, Any] = {
        "pool_id": EKUBO_ETH_RETH_POOL_ID,
        "venue": EKUBO_ETH_RETH_VENUE,
        "protocol": "ekubo",
        "address": EKUBO_CORE,
        "orientation": "eth_reth",
        "tick_spacing": DEFAULT_VENUE_TICK_SPACINGS[EKUBO_ETH_RETH_VENUE],
        "fee_u64": EKUBO_ETH_RETH_FEE_U64,
        "tick": DIRECT_EKUBO_TICK,
        "liquidity": DIRECT_EKUBO_LIQ,
        "sqrt_ratio_raw": DIRECT_EKUBO_RAW,
        "fixed_sqrt_ratio_x128": DIRECT_EKUBO_FIXED,
        "usable": True,
        "status": "ok",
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
        "liquidity": DIRECT_V4_C1_LIQ,
        "sqrt_price_x96": DIRECT_V4_C1_SQRT,
        "usable": True,
        "status": "ok",
    }
    e8_swap_fee = calculate_univ4_swap_fee(
        shadow.UNIV4_DIRECT_E8CD99D0_LP_FEE, DIRECT_V4_E8_PROTO, zero_for_one=True
    )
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
        "liquidity": DIRECT_V4_E8_LIQ,
        "sqrt_price_x96": DIRECT_V4_E8_SQRT,
        "usable": True,
        "status": "ok",
    }
    return (ekubo_pool, c1_pool, e8_pool)


def _build_wsteth_states() -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
    ekubo: dict[str, Any] = {
        "pool_id": q2.EKUBO_ETH_WSTETH_POOL_ID,
        "venue": q2.EKUBO_ETH_WSTETH_VENUE,
        "protocol": "ekubo",
        "address": EKUBO_CORE,
        "orientation": "eth_wsteth",
        "token0": HOP_ZERO_ADDRESS,
        "token1": WSTETH_TOKEN,
        "pool_config": q2.EKUBO_ETH_WSTETH_POOL_CONFIG,
        "tick_spacing": q2.EKUBO_ETH_WSTETH_TICK_SPACING,
        "fee_u64": q2.EKUBO_ETH_WSTETH_FEE_U64,
        "sqrt_ratio_raw": BLK_WSTETH_EKUBO_RAW,
        "fixed_sqrt_ratio_x128": BLK_WSTETH_EKUBO_FIXED,
        "tick": BLK_WSTETH_EKUBO_TICK,
        "liquidity": BLK_WSTETH_EKUBO_LIQ,
        "usable": True,
        "status": "ok",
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
        "hooks": HOP_ZERO_ADDRESS,
        "lp_fee_pips": q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        "fee_pips": q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        "protocol_fee": BLK_WSTETH_PRIM_PROTO,
        "swap_fee_pips": prim_swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        "sqrt_price_x96": BLK_WSTETH_PRIM_SQRT,
        "tick": BLK_WSTETH_PRIM_TICK,
        "liquidity": BLK_WSTETH_PRIM_LIQ,
        "usable": True,
        "status": "ok",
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
        "hooks": HOP_ZERO_ADDRESS,
        "lp_fee_pips": q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "fee_pips": q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "protocol_fee": BLK_WSTETH_SEC_PROTO,
        "swap_fee_pips": sec_swap_fee,
        "tick_spacing": q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        "sqrt_price_x96": BLK_WSTETH_SEC_SQRT,
        "tick": BLK_WSTETH_SEC_TICK,
        "liquidity": BLK_WSTETH_SEC_LIQ,
        "usable": True,
        "status": "ok",
    }
    return ekubo, (prim, sec)


def _build_rust_base_request(
    *,
    base_fee_wei: int = OBS_BASE_FEE_WEI,
    inventory_reth_wei: int = 0,
    inventory_refill_cost_bps: int = 5,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    max_bribe_share_bps: int = DEFAULT_MAX_BRIBE_SHARE_BPS,
    collateral_epoch_id: str = f"block:{BLK_NUMBER}:minipool-batch",
    pool_lifecycle_adjustments: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    direct_pools = _build_direct_pools()
    wsteth_ekubo, wsteth_v4 = _build_wsteth_states()
    req: dict[str, Any] = {
        "block_number": BLK_NUMBER,
        "block_hash": BLK_HASH,
        "collateral_epoch_id": collateral_epoch_id,
        "exchange_rate_wad": RATE_WAD,
        "base_fee_wei": base_fee_wei,
        "inventory_reth_wei": inventory_reth_wei,
        "inventory_refill_cost_bps": inventory_refill_cost_bps,
        "min_net_profit_wei": min_net_profit_wei,
        "max_bribe_share_bps": max_bribe_share_bps,
        "direct_pools": [shadow._rust_cl_depth_pool_input(p) for p in direct_pools],
        "wsteth_two_hop": {
            "ekubo_pool": shadow._rust_ekubo_pool_input(wsteth_ekubo),
            "v4_pools": [shadow._rust_univ4_pool_input(p) for p in wsteth_v4],
            "max_ticks": 4,
            "exchange_rate_wad": RATE_WAD,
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


@pytest.fixture(scope="module")
def rust_bridge() -> FastpathBridge:
    lib_env = (
        os.environ.get("OASIS_CORE_LIB_PATH")
        or os.environ.get("OASIS_CORE_LIB")
        or os.environ.get("OASIS_FASTPATH_LIB")
    )
    if lib_env:
        lib_path = Path(lib_env)
        assert lib_path.is_file(), f"configured liboasis_core path does not exist: {lib_path}"
        instance = FastpathBridge(lib_path=lib_path)
    else:
        try:
            instance = FastpathBridge()
        except FastpathUnavailableError as exc:
            pytest.skip(f"liboasis_core shared library not built: {exc}")
    assert instance._eval_reth_joint_block_size_sweep_fn is not None
    return instance


# ---------------------------------------------------------------------------
# 1. Domain Models, Gas Profile, and Call Style Mapping
# ---------------------------------------------------------------------------


def test_distributable_minipool_validation_and_normalization() -> None:
    assert MAX_SCHEDULABLE_MINIPOOLS == 8

    mp = DistributableMinipool(
        address="0xAbCdEf0123456789aBcDeF0123456789AbCdEf01",
        eth_balance_wei=10**18,
        protocol_share_eth_wei=712_500_000_000_000_000,
    )
    assert mp.address == "0xabcdef0123456789abcdef0123456789abcdef01"
    assert mp.gas_cost == DEFAULT_MINIPOOL_DISTRIBUTE_GAS == 18_500
    assert mp.allowlisted is True
    _assert_no_floats(mp.to_dict())

    # Rejects zero address, malformed addresses, floats, bool-as-int, share > balance, bad gas.
    with pytest.raises(ValueError, match="zero address"):
        DistributableMinipool(address=ZERO_ADDRESS, eth_balance_wei=10, protocol_share_eth_wei=5)
    for bad_addr in ("0x1234", "abcdef" * 7, "0x" + "zz" * 20, 123):
        with pytest.raises(ValueError, match="20-byte"):
            DistributableMinipool(
                address=bad_addr,  # type: ignore[arg-type]
                eth_balance_wei=10,
                protocol_share_eth_wei=5,
            )
    with pytest.raises(TypeError, match="strict int"):
        DistributableMinipool(
            address=_mp_addr(1),
            eth_balance_wei=1.5,  # type: ignore[arg-type]
            protocol_share_eth_wei=1,
        )
    with pytest.raises(TypeError, match="strict int"):
        DistributableMinipool(
            address=_mp_addr(1),
            eth_balance_wei=True,
            protocol_share_eth_wei=0,
        )
    with pytest.raises(ValueError, match="protocol_share_eth_wei"):
        DistributableMinipool(address=_mp_addr(1), eth_balance_wei=100, protocol_share_eth_wei=101)
    with pytest.raises(ValueError, match="gas_cost"):
        DistributableMinipool(
            address=_mp_addr(1), eth_balance_wei=100, protocol_share_eth_wei=50, gas_cost=0
        )
    with pytest.raises(ValueError, match="gas_cost"):
        DistributableMinipool(
            address=_mp_addr(1),
            eth_balance_wei=100,
            protocol_share_eth_wei=50,
            gas_cost=MAX_MINIPOOL_GAS_COST + 1,
        )
    with pytest.raises(TypeError, match="strict bool"):
        DistributableMinipool(
            address=_mp_addr(1),
            eth_balance_wei=100,
            protocol_share_eth_wei=50,
            allowlisted=1,  # type: ignore[arg-type]
        )


def test_batch_gas_profile_and_call_style_mapping() -> None:
    profile = BatchGasProfile()
    assert profile.inventory_0d_gas == DEFAULT_INVENTORY_0D_GAS == 147_475
    assert profile.ekubo_0d_gas == DEFAULT_EKUBO_0D_GAS == 192_766
    assert profile.wsteth_0d_gas == DEFAULT_WSTETH_0D_GAS == 264_346
    assert (
        profile.inventory_packed_to_struct_overhead_gas
        == DEFAULT_INVENTORY_PACKED_TO_STRUCT_OVERHEAD_GAS
        == 2_700
    )
    assert (
        profile.ekubo_packed_to_struct_overhead_gas
        == DEFAULT_EKUBO_PACKED_TO_STRUCT_OVERHEAD_GAS
        == 2_599
    )
    assert (
        profile.wsteth_packed_to_struct_overhead_gas
        == DEFAULT_WSTETH_PACKED_TO_STRUCT_OVERHEAD_GAS
        == 7_775
    )
    _assert_no_floats(profile.to_dict())

    for k in range(MAX_SCHEDULABLE_MINIPOOLS + 1):
        assert profile.packed_to_struct_overhead_for_route("light_inventory", k) == (
            2_700 if k >= 3 else 0
        )
        assert profile.packed_to_struct_overhead_for_route("direct_single", k) == (
            2_599 if k >= 2 else 0
        )
        assert profile.packed_to_struct_overhead_for_route("wsteth_two_hop", k) == (
            7_775 if k >= 2 else 0
        )
        assert profile.packed_to_struct_overhead_for_route("direct_split", k) == 0

    assert profile.total_estimated_gas("light_inventory", 2, 37_000) == 147_475 + 37_000
    assert profile.total_estimated_gas("light_inventory", 3, 55_500) == 147_475 + 55_500 + 2_700
    assert profile.total_estimated_gas("direct_single", 1, 18_500) == 192_766 + 18_500
    assert profile.total_estimated_gas("direct_single", 2, 37_000) == 192_766 + 37_000 + 2_599
    assert profile.total_estimated_gas("wsteth_two_hop", 2, 37_000) == 264_346 + 37_000 + 7_775

    assert [select_call_style_for_route_and_k("light_inventory", k) for k in range(9)] == [
        "packed_0d",
        "packed_1d",
        "packed_2d",
        "struct_multi_d",
        "struct_multi_d",
        "struct_multi_d",
        "struct_multi_d",
        "struct_multi_d",
        "struct_multi_d",
    ]
    for fam in ("direct_single", "wsteth_two_hop"):
        assert [select_call_style_for_route_and_k(fam, k) for k in range(9)] == [
            "packed_0d",
            "packed_1d",
            "struct_multi_d",
            "struct_multi_d",
            "struct_multi_d",
            "struct_multi_d",
            "struct_multi_d",
            "struct_multi_d",
            "struct_multi_d",
        ]
    for other_fam in ("direct_split", "multi_venue_split"):
        assert [select_call_style_for_route_and_k(other_fam, k) for k in range(9)] == [
            "struct_multi_d"
        ] * 9

    with pytest.raises(ValueError, match="k must be"):
        select_call_style_for_route_and_k("light_inventory", 9)
    with pytest.raises(TypeError, match="strict int"):
        select_call_style_for_route_and_k("light_inventory", True)
    with pytest.raises(ValueError, match="non-empty"):
        select_call_style_for_route_and_k("", 0)
    with pytest.raises(TypeError, match="strict int"):
        BatchGasProfile(inventory_0d_gas=147_475.0)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Exact Rational Ranking (Zero Float Precision Loss)
# ---------------------------------------------------------------------------


def test_rank_distributable_minipools_exact_rational_ties_filtering_and_duplicates() -> None:
    # Pair with >53-bit shares where IEEE-754 float division collides, proving exact integer
    # cross-multiplication separates them deterministically.
    huge_base = (1 << 60) * 18_500
    assert float(huge_base + 1) / 18_500 == float(huge_base) / 18_500

    mp_huge_lo = DistributableMinipool(
        address=_mp_addr(1),
        eth_balance_wei=huge_base + 100,
        protocol_share_eth_wei=huge_base,
        gas_cost=18_500,
    )
    mp_huge_hi = DistributableMinipool(
        address=_mp_addr(2),
        eth_balance_wei=huge_base + 100,
        protocol_share_eth_wei=huge_base + 1,
        gas_cost=18_500,
    )
    ranked_huge = rank_distributable_minipools([mp_huge_lo, mp_huge_hi])
    assert [m.address for m in ranked_huge] == [_mp_addr(2), _mp_addr(1)]

    # Variable gas_cost + exact ratio tie-break (descending share, then ascending address) + filter.
    # Ratio 30 wei/gas (smaller total share, cheap gas) beats ratio 25 wei/gas (larger total share).
    mp_best_ratio = DistributableMinipool(
        address=_mp_addr(50),
        eth_balance_wei=300_000,
        protocol_share_eth_wei=300_000,
        gas_cost=10_000,  # 30 wei/gas
    )
    # Exact tie at 20 wei/gas: 400_000/20_000 == 200_000/10_000 -> higher share wins!
    mp_tie_large = DistributableMinipool(
        address=_mp_addr(40),
        eth_balance_wei=400_000,
        protocol_share_eth_wei=400_000,
        gas_cost=20_000,  # 20 wei/gas, share=400k
    )
    mp_tie_small_b = DistributableMinipool(
        address=_mp_addr(30),
        eth_balance_wei=200_000,
        protocol_share_eth_wei=200_000,
        gas_cost=10_000,  # 20 wei/gas, share=200k, addr=30
    )
    mp_tie_small_a = DistributableMinipool(
        address=_mp_addr(20),
        eth_balance_wei=200_000,
        protocol_share_eth_wei=200_000,
        gas_cost=10_000,  # 20 wei/gas, share=200k, addr=20 (beats addr=30)
    )
    mp_unallowlisted = DistributableMinipool(
        address=_mp_addr(90),
        eth_balance_wei=10**20,
        protocol_share_eth_wei=10**20,
        gas_cost=10_000,
        allowlisted=False,
    )
    mp_zero_share = DistributableMinipool(
        address=_mp_addr(91),
        eth_balance_wei=10**18,
        protocol_share_eth_wei=0,
        gas_cost=10_000,
        allowlisted=True,
    )

    ranked = rank_distributable_minipools(
        [
            mp_tie_small_b,
            mp_unallowlisted,
            mp_tie_small_a,
            mp_zero_share,
            mp_tie_large,
            mp_best_ratio,
        ]
    )
    assert [m.address for m in ranked] == [
        _mp_addr(50),
        _mp_addr(40),
        _mp_addr(20),
        _mp_addr(30),
    ]

    # Duplicate addresses rejected fail-closed case-insensitively EVEN IF one would be filtered out!
    dup_a = DistributableMinipool(
        address="0xAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAa",
        eth_balance_wei=10**18,
        protocol_share_eth_wei=10**17,
        allowlisted=True,
    )
    dup_b_filtered = DistributableMinipool(
        address="0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        eth_balance_wei=10**18,
        protocol_share_eth_wei=0,
        allowlisted=False,
    )
    with pytest.raises(ValueError, match="duplicate minipool address"):
        rank_distributable_minipools([dup_a, dup_b_filtered])

    with pytest.raises(TypeError, match="DistributableMinipool"):
        rank_distributable_minipools(["not-a-minipool"])  # type: ignore[list-item]
    with pytest.raises(TypeError, match="sequence"):
        rank_distributable_minipools("0x11")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 3. Greedy Multi-Minipool Scheduling, Cutoff, Regime Switching & Fail-Closed
# ---------------------------------------------------------------------------


def _make_synthetic_concave_sweep_evaluator(
    *,
    block_number: int = BLK_NUMBER,
    base_fee_wei: int,
    exchange_rate_wad: int = RATE_WAD,
    inventory_reth_wei: int = 0,
    inventory_refill_cost_bps: int = 1,
    spread_bps: int = 12,
    max_profitable_reth_wei: int = 2 * WAD,
    gas_profile: BatchGasProfile = DEFAULT_BATCH_GAS_PROFILE,
) -> Any:
    """Deterministic pure-integer synthetic sweep model for unit-testing transitions."""

    def _evaluate(
        cumulative_collateral_eth_wei: int,
        extra_minipool_gas: int,
        k: int,
    ) -> dict[str, Any]:
        max_burn = (cumulative_collateral_eth_wei * WAD) // exchange_rate_wad
        if max_burn == 0:
            return {
                "schema": RUST_SIZE_SWEEP_SCHEMA,
                "block_number": block_number,
                "base_fee_wei": base_fee_wei,
                "capacity_bounded": True,
                "max_collateral_eth_wei": cumulative_collateral_eth_wei,
                "max_burnable_reth_wei": 0,
                "sizes_evaluated": 5,
                "sizes_filtered_by_capacity": 5,
                "has_optimal": False,
                "best_size_reth_wei": None,
                "best_route_family": None,
                "best_expected_net_profit_wei": None,
                "best_policy_max_bribe_wei": None,
                "best_decision_sha256": None,
                "unbounded_would_exceed_capacity": True,
                "execution_eligible": False,
                "release_permitted": False,
                "promotion_evaluated": False,
                "counts_toward_direct_5bps_gate": False,
            }

        burn_q = min(max_burn, max_profitable_reth_wei)
        eth_redeemed = (burn_q * exchange_rate_wad) // WAD
        gross_spread = (eth_redeemed * spread_bps) // BPS_DENOM

        # Evaluate competing families using exact BatchGasProfile + extra_minipool_gas.
        best_fam: str | None = None
        best_profit: int | None = None
        for fam in ("light_inventory", "direct_single", "wsteth_two_hop"):
            if fam == "light_inventory" and burn_q > inventory_reth_wei:
                continue
            refill = (
                (eth_redeemed * inventory_refill_cost_bps) // BPS_DENOM
                if fam == "light_inventory"
                else 0
            )
            total_gas = gas_profile.total_estimated_gas(fam, k, extra_minipool_gas)
            net_profit = gross_spread - refill - total_gas * base_fee_wei
            if net_profit > 0 and (best_profit is None or net_profit > best_profit):
                best_profit = net_profit
                best_fam = fam

        unbounded_exceeds = max_burn < max_profitable_reth_wei
        if best_fam is None or best_profit is None:
            return {
                "schema": RUST_SIZE_SWEEP_SCHEMA,
                "block_number": block_number,
                "base_fee_wei": base_fee_wei,
                "capacity_bounded": True,
                "max_collateral_eth_wei": cumulative_collateral_eth_wei,
                "max_burnable_reth_wei": max_burn,
                "sizes_evaluated": 5,
                "sizes_filtered_by_capacity": 1 if unbounded_exceeds else 0,
                "has_optimal": False,
                "best_size_reth_wei": None,
                "best_route_family": None,
                "best_expected_net_profit_wei": None,
                "best_policy_max_bribe_wei": None,
                "best_decision_sha256": None,
                "unbounded_would_exceed_capacity": unbounded_exceeds,
                "execution_eligible": False,
                "release_permitted": False,
                "promotion_evaluated": False,
                "counts_toward_direct_5bps_gate": False,
            }

        policy_bribe = min(
            max(0, best_profit - DEFAULT_MIN_NET_PROFIT_WEI),
            (best_profit * DEFAULT_MAX_BRIBE_SHARE_BPS) // BPS_DENOM,
        )
        return {
            "schema": RUST_SIZE_SWEEP_SCHEMA,
            "block_number": block_number,
            "base_fee_wei": base_fee_wei,
            "capacity_bounded": True,
            "max_collateral_eth_wei": cumulative_collateral_eth_wei,
            "max_burnable_reth_wei": max_burn,
            "sizes_evaluated": 5,
            "sizes_filtered_by_capacity": 1 if unbounded_exceeds else 0,
            "has_optimal": True,
            "best_size_reth_wei": burn_q,
            "best_route_family": best_fam,
            "best_expected_net_profit_wei": best_profit,
            "best_policy_max_bribe_wei": policy_bribe,
            "best_decision_sha256": _decision_sha(f"{block_number}:{k}:{burn_q}:{best_fam}"),
            "unbounded_would_exceed_capacity": unbounded_exceeds,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }

    return _evaluate


def test_transitions_from_1wei_dust_through_packed_1d_2d_to_struct_4d_and_dust_cutoff() -> None:
    base_fee = 2 * GWEI  # 2 Gwei -> 18_500 gas = 37e12 wei = 0.000037 ETH per minipool

    # 0. Existing collateral with only a dust minipool -> k*=0 packed_0d!
    mp_dust_only = DistributableMinipool(_mp_addr(99), 5_000_000_000_000_000, 3_000_000_000_000_000)
    res_0d = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=600_000_000_000_000_000,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=[mp_dust_only],
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=base_fee, inventory_reth_wei=WAD, inventory_refill_cost_bps=0
        ),
    )
    assert res_0d.has_optimal is True
    assert res_0d.optimal_k == 0
    assert res_0d.selected_call_style == "packed_0d"
    assert res_0d.selected_minipools == ()
    assert res_0d.evaluations_by_k[1].marginal_net_profit_delta_wei is not None
    assert res_0d.evaluations_by_k[1].marginal_net_profit_delta_wei < 0
    assert verify_minipool_batch_schedule(res_0d.to_dict()) is True

    # 1. Single high-yield minipool on a 1-wei dust block -> k=0 exhausted, k*=1 packed_1d.
    mp1 = DistributableMinipool(_mp_addr(1), 500_000_000_000_000_000, 400_000_000_000_000_000)
    res_1d = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=[mp1],
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=base_fee, inventory_reth_wei=WAD, inventory_refill_cost_bps=0
        ),
    )
    assert res_1d.schema == MINIPOOL_BATCH_SCHEDULE_SCHEMA
    assert res_1d.evaluations_by_k[0].capacity_exhausted is True
    assert res_1d.evaluations_by_k[0].has_optimal is False
    assert res_1d.evaluations_by_k[0].marginal_net_profit_delta_wei is None
    assert res_1d.has_optimal is True
    assert res_1d.optimal_k == 1
    assert res_1d.selected_call_style == "packed_1d"
    assert res_1d.selected_minipools == (_mp_addr(1),)
    assert (
        res_1d.evaluations_by_k[1].marginal_net_profit_delta_wei == res_1d.expected_net_profit_wei
    )
    assert verify_minipool_batch_schedule(res_1d.to_dict()) is True

    # 2. Two high-yield minipools with inventory -> k*=2 packed_2d on light_inventory!
    mp2 = DistributableMinipool(_mp_addr(2), 500_000_000_000_000_000, 380_000_000_000_000_000)
    res_2d_inv = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=[mp2, mp1],  # unsorted input; scheduler ranks mp1 ahead of mp2
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=base_fee, inventory_reth_wei=2 * WAD, inventory_refill_cost_bps=0
        ),
    )
    assert res_2d_inv.optimal_k == 2
    assert res_2d_inv.optimal_route_family == "light_inventory"
    assert res_2d_inv.selected_call_style == "packed_2d"
    assert res_2d_inv.selected_minipools == (_mp_addr(1), _mp_addr(2))
    assert verify_minipool_batch_schedule(res_2d_inv.to_dict()) is True

    # Same 2 minipools without inventory -> direct_single transitions to struct_multi_d at k=2!
    res_2d_dir = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=[mp1, mp2],
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=base_fee, inventory_reth_wei=0
        ),
    )
    assert res_2d_dir.optimal_k == 2
    assert res_2d_dir.optimal_route_family == "direct_single"
    assert res_2d_dir.selected_call_style == "struct_multi_d"
    assert verify_minipool_batch_schedule(res_2d_dir.to_dict()) is True

    # 3. 4 high-yield minipools + 5th low-balance dust minipool (gas > marginal profit!)
    #    + 6th unallowlisted + 7th zero-share -> picks k*=4 struct_multi_d and rejects 5th!
    mp3 = DistributableMinipool(_mp_addr(3), 500_000_000_000_000_000, 360_000_000_000_000_000)
    mp4 = DistributableMinipool(_mp_addr(4), 500_000_000_000_000_000, 340_000_000_000_000_000)
    # 5th dust minipool: 0.005 ETH * 12 bps = 6e12 wei spread < 18_500 * 2 Gwei = 37e12 wei gas!
    mp5_dust = DistributableMinipool(_mp_addr(5), 10_000_000_000_000_000, 5_000_000_000_000_000)
    mp6_unallow = DistributableMinipool(_mp_addr(6), 10**19, 10**19, allowlisted=False)
    mp7_zero = DistributableMinipool(_mp_addr(7), 10**18, 0, allowlisted=True)

    res_4d = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=[mp5_dust, mp3, mp7_zero, mp1, mp6_unallow, mp4, mp2],
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=base_fee, inventory_reth_wei=2 * WAD, inventory_refill_cost_bps=0
        ),
    )
    assert res_4d.candidates_submitted == 7
    assert res_4d.candidates_eligible == 5
    assert res_4d.max_k_evaluated == 5
    assert res_4d.has_optimal is True
    assert res_4d.optimal_k == 4
    assert res_4d.selected_call_style == "struct_multi_d"
    assert res_4d.selected_minipools == (_mp_addr(1), _mp_addr(2), _mp_addr(3), _mp_addr(4))
    assert _mp_addr(5) not in res_4d.selected_minipools
    assert res_4d.evaluations_by_k[0].capacity_exhausted is True
    assert res_4d.evaluations_by_k[1].selected_call_style == "packed_1d"
    assert res_4d.evaluations_by_k[2].selected_call_style == "packed_2d"
    assert res_4d.evaluations_by_k[3].selected_call_style == "struct_multi_d"
    assert res_4d.evaluations_by_k[4].selected_call_style == "struct_multi_d"
    for idx in (1, 2, 3, 4):
        delta = res_4d.evaluations_by_k[idx].marginal_net_profit_delta_wei
        assert delta is not None and delta > 0
    # 5th dust minipool strictly reduces net profit!
    delta_5 = res_4d.evaluations_by_k[5].marginal_net_profit_delta_wei
    assert delta_5 is not None and delta_5 < 0
    assert res_4d.execution_eligible is False
    assert res_4d.release_permitted is False
    assert res_4d.promotion_evaluated is False
    assert res_4d.counts_toward_direct_5bps_gate is False
    _assert_no_floats(res_4d.to_dict())
    assert verify_minipool_batch_schedule(res_4d.to_dict()) is True


def test_high_base_fee_regime_switching_shrinks_optimal_k() -> None:
    # Graded minipool yields so rising base_fee_wei progressively prices out marginal minipools.
    candidates = [
        DistributableMinipool(_mp_addr(1), 4 * WAD, 4 * WAD),
        DistributableMinipool(_mp_addr(2), 300_000_000_000_000_000, 300_000_000_000_000_000),
        DistributableMinipool(_mp_addr(3), 120_000_000_000_000_000, 120_000_000_000_000_000),
        DistributableMinipool(_mp_addr(4), 40_000_000_000_000_000, 40_000_000_000_000_000),
    ]
    # Spread = 12 bps (max_profitable_reth_wei = 5 rETH):
    # mp1 (4.00 ETH): +4_800e12 spread -> covers base+mp1 gas up to > 22 Gwei
    # mp2 (0.30 ETH): +360e12 spread   -> marginal breakeven ~17.1 Gwei (incl. +2_599 struct)
    # mp3 (0.12 ETH): +144e12 spread   -> marginal breakeven ~7.8 Gwei
    # mp4 (0.04 ETH): +48e12 spread    -> marginal breakeven ~2.6 Gwei
    res_low = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=500_000_000,  # 0.5 Gwei -> all 4 survive
        candidates=candidates,
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=500_000_000, max_profitable_reth_wei=5 * WAD
        ),
    )
    res_mid = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=5 * GWEI,  # 5 Gwei -> drops mp4
        candidates=candidates,
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=5 * GWEI, max_profitable_reth_wei=5 * WAD
        ),
    )
    res_high = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=12 * GWEI,  # 12 Gwei -> drops mp3 & mp4
        candidates=candidates,
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=12 * GWEI, max_profitable_reth_wei=5 * WAD
        ),
    )
    res_extreme = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=20 * GWEI,  # 20 Gwei -> only mp1 survives (k*=1 packed_1d)
        candidates=candidates,
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=20 * GWEI, max_profitable_reth_wei=5 * WAD
        ),
    )

    assert res_low.optimal_k == 4
    assert res_mid.optimal_k == 3
    assert res_high.optimal_k == 2
    assert res_extreme.optimal_k == 1
    assert res_extreme.selected_call_style == "packed_1d"
    for r in (res_low, res_mid, res_high, res_extreme):
        assert verify_minipool_batch_schedule(r.to_dict()) is True


def test_max_8_cap_tie_breaking_nonconvex_amortization_and_no_optimal() -> None:
    # 1. Submitting 11 eligible minipools caps evaluation at MAX_SCHEDULABLE_MINIPOOLS == 8.
    twelve = [
        DistributableMinipool(_mp_addr(i), 200_000_000_000_000_000, (12 - i) * 10**16)
        for i in range(1, 12)
    ]
    res_cap8 = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=100_000_000,
        candidates=twelve,
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=100_000_000, max_profitable_reth_wei=10 * WAD
        ),
    )
    assert res_cap8.candidates_submitted == 11
    assert res_cap8.candidates_eligible == 11
    assert res_cap8.max_k_evaluated == 8
    assert len(res_cap8.evaluations_by_k) == 9
    assert res_cap8.optimal_k == 8
    assert verify_minipool_batch_schedule(res_cap8.to_dict()) is True

    # 2. Exact profit tie across k=2 and k=3 -> tie-breaks to lowest k* (2)!
    # Also test non-convex dip at k=1 (lower than k=0) before k=2 peaks!
    profits_by_k = {0: 500, 1: 400, 2: 900, 3: 900}

    def _tie_eval(collat: int, extra_gas: int, k: int) -> dict[str, Any]:
        del extra_gas
        max_burn = (collat * WAD) // RATE_WAD
        return {
            "has_optimal": True,
            "best_size_reth_wei": min(max_burn, 10**16 * (k + 1)),
            "best_route_family": "wsteth_two_hop",
            "best_expected_net_profit_wei": profits_by_k[k],
            "best_policy_max_bribe_wei": profits_by_k[k] - 1,
            "best_decision_sha256": _decision_sha(f"tie:{k}"),
            "unbounded_would_exceed_capacity": False,
        }

    res_tie = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=10**18,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=GWEI,
        candidates=[DistributableMinipool(_mp_addr(i), 10**17, 10**17) for i in range(1, 4)],
        size_sweep_evaluator=_tie_eval,
    )
    assert res_tie.optimal_k == 2
    assert res_tie.expected_net_profit_wei == 900
    assert res_tie.evaluations_by_k[1].marginal_net_profit_delta_wei == -100
    assert res_tie.evaluations_by_k[2].marginal_net_profit_delta_wei == 500
    assert res_tie.evaluations_by_k[3].marginal_net_profit_delta_wei == 0
    assert verify_minipool_batch_schedule(res_tie.to_dict()) is True

    # 3. All k below min_net_profit_wei -> has_optimal=False, sealed and verifiable.
    res_none = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=10**18,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=GWEI,
        candidates=[DistributableMinipool(_mp_addr(1), 10**17, 10**17)],
        size_sweep_evaluator=_tie_eval,
        min_net_profit_wei=10_000,
    )
    assert res_none.has_optimal is False
    assert res_none.optimal_k is None
    assert res_none.selected_minipools == ()
    assert res_none.selected_call_style is None
    assert res_none.cumulative_collateral_eth_wei == 10**18
    assert res_none.max_burnable_reth_wei == (10**18 * WAD) // RATE_WAD
    assert res_none.expected_net_profit_wei is None
    assert res_none.decision_sha256 is None
    assert verify_minipool_batch_schedule(res_none.to_dict()) is True


def test_scheduler_rejects_malformed_or_hostile_evaluator_outputs() -> None:
    mp = [DistributableMinipool(_mp_addr(1), 10**18, 10**18)]

    def _run_with(payload: dict[str, Any]) -> None:
        schedule_minipool_burn_batch(
            block_number=BLK_NUMBER,
            existing_collateral_eth_wei=10**18,
            exchange_rate_wad=RATE_WAD,
            base_fee_wei=GWEI,
            candidates=mp,
            size_sweep_evaluator=lambda _c, _g, _k: payload,
        )

    base_ok: dict[str, Any] = {
        "has_optimal": True,
        "best_size_reth_wei": 10**17,
        "best_route_family": "direct_single",
        "best_expected_net_profit_wei": 1000,
        "best_policy_max_bribe_wei": 900,
        "best_decision_sha256": _decision_sha("ok"),
        "unbounded_would_exceed_capacity": False,
    }
    # Float in sweep response
    with pytest.raises(TypeError, match="float"):
        _run_with({**base_ok, "best_expected_net_profit_wei": 1000.0})
    # Unlocked authority flag
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        with pytest.raises(ValueError, match=flag):
            _run_with({**base_ok, flag: True})
    # Burn size exceeds max_burnable_reth_wei (would revert on-chain!)
    too_big = ((10**18 * WAD) // RATE_WAD) + 1
    with pytest.raises(ValueError, match="best_size_reth_wei"):
        _run_with({**base_ok, "best_size_reth_wei": too_big})
    # Unbounded sweep rejected fail-closed
    with pytest.raises(ValueError, match="capacity_bounded"):
        _run_with({**base_ok, "capacity_bounded": False})
    # Mismatched block_number or base_fee_wei
    with pytest.raises(ValueError, match="block_number"):
        _run_with({**base_ok, "block_number": BLK_NUMBER + 1})
    with pytest.raises(ValueError, match="base_fee_wei"):
        _run_with({**base_ok, "base_fee_wei": GWEI + 1})
    # has_optimal=True while capacity_exhausted=True
    with pytest.raises(ValueError, match="capacity is exhausted"):
        _run_with({**base_ok, "capacity_exhausted": True})
    # has_optimal=False with non-None winner field
    with pytest.raises(ValueError, match="must be None"):
        _run_with({**base_ok, "has_optimal": False})


def test_make_rust_evaluator_input_validation_and_immutability() -> None:
    class _DummyBridge:
        def evaluate_reth_joint_block_size_sweep(
            self, request: Mapping[str, Any]
        ) -> dict[str, Any]:
            return dict(request)

    base_req = _build_rust_base_request()
    snapshot = copy.deepcopy(base_req)

    # > 31 base sweep sizes rejected (must reserve 1 slot of 32 for q_cap).
    with pytest.raises(ValueError, match=f"1\\.\\.{MAX_BASE_SWEEP_SIZES}"):
        make_rust_size_sweep_batch_evaluator(
            _DummyBridge(),
            base_req,
            base_sweep_sizes_wei=tuple(range(1, 33)),
        )
    # Duplicate base sweep sizes rejected.
    with pytest.raises(ValueError, match="duplicate"):
        make_rust_size_sweep_batch_evaluator(
            _DummyBridge(), base_req, base_sweep_sizes_wei=(100, 100)
        )
    # Float in base_request rejected.
    with pytest.raises(TypeError, match="float"):
        make_rust_size_sweep_batch_evaluator(
            _DummyBridge(),
            {**base_req, "base_fee_wei": 1.0},
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
        )
    # compact_wire rejected.
    with pytest.raises(ValueError, match="compact_wire"):
        make_rust_size_sweep_batch_evaluator(
            _DummyBridge(),
            {**base_req, "compact_wire": True},
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
        )
    # Non-callable bridge rejected.
    with pytest.raises(TypeError, match="evaluate_reth_joint_block_size_sweep"):
        make_rust_size_sweep_batch_evaluator(
            object(),  # type: ignore[arg-type]
            base_req,
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
        )
    # Caller base_request was never mutated.
    assert base_req == snapshot


# ---------------------------------------------------------------------------
# 4. Real Compiled Rust FastpathBridge E2E Integration & Latency Benchmark
# ---------------------------------------------------------------------------


def test_real_rust_bridge_k0_to_k5_e2e_parity_latency_and_tamper_verification(
    rust_bridge: FastpathBridge,
) -> None:
    """Real compiled ``liboasis_core.dylib`` E2E test over k=0..5 verifying:
    - 1-wei dust k=0 exhaustion -> k=1 packed_1d -> k=2..4 struct_multi_d -> k=5 dust cutoff,
    - 0-wei + exact ``decision_sha256`` parity against direct single-FFI Rust calls for every k,
    - full k=0..5 sweep latency < 2 ms,
    - fail-closed ``verify_minipool_batch_schedule`` rejection of tampers, floats, and
      unlocked flags.
    """
    # Use 6 Gwei so 18_500 gas = 111e12 wei/minipool clearly separates productive minipools from
    # a 5th marginal dust minipool while keeping k=1..4 strongly profitable.
    base_fee_wei = 6 * GWEI
    gas_profile = BatchGasProfile()
    base_req = _build_rust_base_request(
        base_fee_wei=base_fee_wei,
        inventory_reth_wei=0,
        collateral_epoch_id=f"block:{BLK_NUMBER}:rust-e2e-k0-5",
    )
    base_req_snapshot = copy.deepcopy(base_req)

    # 4 high-yield minipools (0.45..0.60 ETH protocol share) + 1 dust minipool (0.005 ETH share)
    # + 1 unallowlisted + 1 zero-share.
    candidates = [
        DistributableMinipool(_mp_addr(5), 10_000_000_000_000_000, 5_000_000_000_000_000),
        DistributableMinipool(_mp_addr(3), 700_000_000_000_000_000, 500_000_000_000_000_000),
        DistributableMinipool(_mp_addr(1), 850_000_000_000_000_000, 600_000_000_000_000_000),
        DistributableMinipool(_mp_addr(6), 5 * WAD, 5 * WAD, allowlisted=False),
        DistributableMinipool(_mp_addr(4), 650_000_000_000_000_000, 450_000_000_000_000_000),
        DistributableMinipool(_mp_addr(7), WAD, 0, allowlisted=True),
        DistributableMinipool(_mp_addr(2), 750_000_000_000_000_000, 550_000_000_000_000_000),
    ]

    evaluator = make_rust_size_sweep_batch_evaluator(
        rust_bridge,
        base_req,
        base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
        gas_profile=gas_profile,
    )
    result = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee_wei,
        candidates=candidates,
        size_sweep_evaluator=evaluator,
    )

    assert base_req == base_req_snapshot
    assert result.schema == MINIPOOL_BATCH_SCHEDULE_SCHEMA
    assert result.candidates_submitted == 7
    assert result.candidates_eligible == 5
    assert result.max_k_evaluated == 5
    assert len(result.evaluations_by_k) == 6

    # k=0: 1-wei dust block -> capacity_exhausted=True, has_optimal=False!
    pt0 = result.evaluations_by_k[0]
    assert pt0.capacity_exhausted is True
    assert pt0.has_optimal is False
    assert pt0.unbounded_would_exceed_capacity is True
    assert pt0.marginal_net_profit_delta_wei is None

    # k=1..4: profitable transitions; k=1 packed_1d, k>=2 struct_multi_d (no inventory).
    assert result.evaluations_by_k[1].has_optimal is True
    assert result.evaluations_by_k[1].selected_call_style == "packed_1d"
    assert result.evaluations_by_k[1].capacity_exhausted is False
    for k_idx in (2, 3, 4):
        pt = result.evaluations_by_k[k_idx]
        assert pt.has_optimal is True
        assert pt.selected_call_style == "struct_multi_d"
        assert pt.marginal_net_profit_delta_wei is not None
        assert pt.marginal_net_profit_delta_wei > 0

    # k=5: 5th dust minipool gas (111e12 wei) > marginal spread -> strictly negative delta!
    pt5 = result.evaluations_by_k[5]
    assert pt5.marginal_net_profit_delta_wei is not None
    assert pt5.marginal_net_profit_delta_wei < 0

    # Global optimum is k*=4 (excludes 5th dust minipool)!
    assert result.has_optimal is True
    assert result.optimal_k == 4
    assert result.selected_call_style == "struct_multi_d"
    assert result.selected_minipools == (_mp_addr(1), _mp_addr(2), _mp_addr(3), _mp_addr(4))
    assert result.optimal_burn_size_reth_wei is not None
    assert result.optimal_burn_size_reth_wei <= result.max_burnable_reth_wei
    assert (
        result.optimal_burn_size_reth_wei * RATE_WAD
    ) // WAD <= result.cumulative_collateral_eth_wei

    # 0-wei + exact decision_sha256 parity against direct Rust FFI calls for EVERY k=0..5!
    ranked = rank_distributable_minipools(candidates)
    direct_ids = [p["pool_id"].lower() for p in base_req["direct_pools"]]
    wsteth_ids = [p["pool_id"].lower() for p in base_req["wsteth_two_hop"]["v4_pools"]]
    for k_idx, pt in enumerate(result.evaluations_by_k):
        collat = 1 + sum(m.protocol_share_eth_wei for m in ranked[:k_idx])
        extra_gas = sum(m.gas_cost for m in ranked[:k_idx])
        assert pt.cumulative_collateral_eth_wei == collat
        assert pt.extra_minipool_gas == extra_gas
        max_burn = (collat * WAD) // RATE_WAD
        assert pt.max_burnable_reth_wei == max_burn
        q_cap = min(max_burn, max(BASE_SWEEP_GRID_WEI))
        expected_sizes = (
            sorted((*BASE_SWEEP_GRID_WEI, q_cap))
            if (q_cap >= 1 and q_cap not in BASE_SWEEP_GRID_WEI)
            else list(BASE_SWEEP_GRID_WEI)
        )
        direct_req = copy.deepcopy(base_req)
        direct_req["sweep_sizes_reth_wei"] = expected_sizes
        direct_req["max_collateral_eth_wei"] = collat
        if k_idx > 0:
            inv_d = (
                extra_gas
                + gas_profile.packed_to_struct_overhead_for_route("light_inventory", k_idx)
            ) * base_fee_wei
            dir_d = (
                extra_gas + gas_profile.packed_to_struct_overhead_for_route("direct_single", k_idx)
            ) * base_fee_wei
            wst_d = (
                extra_gas + gas_profile.packed_to_struct_overhead_for_route("wsteth_two_hop", k_idx)
            ) * base_fee_wei
            adj: dict[str, dict[str, int]] = {
                "light_inventory": {
                    "win_prob_bps": BPS_DENOM,
                    "revert_prob_bps": 0,
                    "opportunity_cost_wei": inv_d,
                }
            }
            for pid in direct_ids:
                adj[pid] = {
                    "win_prob_bps": BPS_DENOM,
                    "revert_prob_bps": 0,
                    "opportunity_cost_wei": dir_d,
                }
            for pid in wsteth_ids:
                adj[pid] = {
                    "win_prob_bps": BPS_DENOM,
                    "revert_prob_bps": 0,
                    "opportunity_cost_wei": wst_d,
                }
            direct_req["pool_lifecycle_adjustments"] = adj

        raw_rust = rust_bridge.evaluate_reth_joint_block_size_sweep(direct_req)
        assert pt.has_optimal is raw_rust["has_optimal"]
        assert pt.optimal_burn_size_reth_wei == raw_rust["best_size_reth_wei"]
        assert pt.optimal_route_family == raw_rust["best_route_family"]
        assert pt.expected_net_profit_wei == raw_rust["best_expected_net_profit_wei"]
        assert pt.decision_sha256 == raw_rust["best_decision_sha256"]
        assert pt.unbounded_would_exceed_capacity is raw_rust["unbounded_would_exceed_capacity"]
        if pt.has_optimal:
            assert pt.expected_net_profit_wei is not None
            assert pt.policy_max_bribe_wei is not None
            assert pt.policy_max_bribe_wei <= pt.expected_net_profit_wei

    # Real Rust k=0..5 latency check (hardware-invariant < 10.0 ms ceiling across CI VMs;
    # ~1.2-1.5 ms on Aleph/Mac vs ~150 ms pure Python).
    for _ in range(3):
        schedule_minipool_burn_batch(
            block_number=BLK_NUMBER,
            existing_collateral_eth_wei=1,
            exchange_rate_wad=RATE_WAD,
            base_fee_wei=base_fee_wei,
            candidates=candidates,
            size_sweep_evaluator=evaluator,
        )
    timings_ns: list[int] = []
    for _ in range(15):
        t0 = time.perf_counter_ns()
        schedule_minipool_burn_batch(
            block_number=BLK_NUMBER,
            existing_collateral_eth_wei=1,
            exchange_rate_wad=RATE_WAD,
            base_fee_wei=base_fee_wei,
            candidates=candidates,
            size_sweep_evaluator=evaluator,
        )
        timings_ns.append(time.perf_counter_ns() - t0)
    median_ms = statistics.median(timings_ns) / 1_000_000
    assert median_ms < 10.0, f"k=0..5 Rust sweep median latency {median_ms:.3f} ms >= 10.0 ms"

    # Full fail-closed tamper, float, authority-unlock, and invariant verification!
    sealed = result.to_dict()
    _assert_no_floats(sealed)
    assert verify_minipool_batch_schedule(sealed) is True

    # 1. Tampered schedule_sha256
    bad_hash = copy.deepcopy(sealed)
    bad_hash["schedule_sha256"] = "0" * 64
    assert verify_minipool_batch_schedule(bad_hash) is False

    # 2. Tampered field without reseal
    bad_profit = copy.deepcopy(sealed)
    bad_profit["expected_net_profit_wei"] = sealed["expected_net_profit_wei"] + 1
    assert verify_minipool_batch_schedule(bad_profit) is False

    # 3. Tampered authority flags (EVEN WITH resealed schedule_sha256!)
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        unlocked = copy.deepcopy(sealed)
        unlocked[flag] = True
        assert verify_minipool_batch_schedule(_reseal_schedule_dict(unlocked)) is False

    # 4. Injected float (even with resealed schedule_sha256!)
    float_doc = copy.deepcopy(sealed)
    float_doc["base_fee_wei"] = 6_000_000_000.0
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(float_doc)) is False

    # 5. Tampered optimal_k / selected_call_style / burn_size > max_burnable (even resealed!)
    wrong_k = copy.deepcopy(sealed)
    wrong_k["optimal_k"] = 3
    wrong_k["selected_minipools"] = sealed["evaluations_by_k"][3]["minipools"]
    wrong_k["cumulative_collateral_eth_wei"] = sealed["evaluations_by_k"][3][
        "cumulative_collateral_eth_wei"
    ]
    wrong_k["max_burnable_reth_wei"] = sealed["evaluations_by_k"][3]["max_burnable_reth_wei"]
    wrong_k["optimal_burn_size_reth_wei"] = sealed["evaluations_by_k"][3][
        "optimal_burn_size_reth_wei"
    ]
    wrong_k["optimal_route_family"] = sealed["evaluations_by_k"][3]["optimal_route_family"]
    wrong_k["expected_net_profit_wei"] = sealed["evaluations_by_k"][3]["expected_net_profit_wei"]
    wrong_k["policy_max_bribe_wei"] = sealed["evaluations_by_k"][3]["policy_max_bribe_wei"]
    wrong_k["decision_sha256"] = sealed["evaluations_by_k"][3]["decision_sha256"]
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(wrong_k)) is False

    wrong_style = copy.deepcopy(sealed)
    wrong_style["evaluations_by_k"][4]["selected_call_style"] = "packed_2d"
    wrong_style["selected_call_style"] = "packed_2d"
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(wrong_style)) is False

    wrong_delta = copy.deepcopy(sealed)
    wrong_delta["evaluations_by_k"][5]["marginal_net_profit_delta_wei"] = 0
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(wrong_delta)) is False

    over_cap = copy.deepcopy(sealed)
    over_cap["evaluations_by_k"][4]["optimal_burn_size_reth_wei"] = (
        over_cap["evaluations_by_k"][4]["max_burnable_reth_wei"] + 1
    )
    over_cap["optimal_burn_size_reth_wei"] = over_cap["evaluations_by_k"][4][
        "optimal_burn_size_reth_wei"
    ]
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(over_cap)) is False

    rogue_key = copy.deepcopy(sealed)
    rogue_key["rogue"] = 1
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(rogue_key)) is False

    assert verify_minipool_batch_schedule("not-a-mapping") is False  # type: ignore[arg-type]


def test_real_rust_bridge_packed_2d_inventory_and_high_base_fee_shrink(
    rust_bridge: FastpathBridge,
) -> None:
    """Verify real compiled Rust kernel selects ``packed_2d`` on ``light_inventory`` at k=2
    and shrinks optimal ``k*`` under high ``base_fee_wei`` regime switching."""
    # 1. With 1.0 rETH inventory at 8 Gwei, light_inventory wins at k=2 -> packed_2d!
    inv_base_fee = 8 * GWEI
    inv_req = _build_rust_base_request(
        base_fee_wei=inv_base_fee,
        inventory_reth_wei=WAD,
        inventory_refill_cost_bps=2,
        collateral_epoch_id=f"block:{BLK_NUMBER}:rust-inv-2d",
    )
    inv_mps = [
        DistributableMinipool(_mp_addr(11), 500_000_000_000_000_000, 450_000_000_000_000_000),
        DistributableMinipool(_mp_addr(12), 500_000_000_000_000_000, 450_000_000_000_000_000),
    ]
    inv_res = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=inv_base_fee,
        candidates=inv_mps,
        size_sweep_evaluator=make_rust_size_sweep_batch_evaluator(
            rust_bridge,
            inv_req,
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
        ),
    )
    assert inv_res.has_optimal is True
    assert inv_res.optimal_k == 2
    assert inv_res.optimal_route_family == "light_inventory"
    assert inv_res.selected_call_style == "packed_2d"
    assert verify_minipool_batch_schedule(inv_res.to_dict()) is True

    # 2. High base_fee_wei regime switching on REAL compiled Rust kernel shrinks optimal k*!
    graded_mps = [
        DistributableMinipool(_mp_addr(21), 1_200_000_000_000_000_000, 1_000_000_000_000_000_000),
        DistributableMinipool(_mp_addr(22), 500_000_000_000_000_000, 400_000_000_000_000_000),
        DistributableMinipool(_mp_addr(23), 120_000_000_000_000_000, 80_000_000_000_000_000),
        DistributableMinipool(_mp_addr(24), 40_000_000_000_000_000, 20_000_000_000_000_000),
    ]
    low_bf = 200_000_000  # 0.2 Gwei -> all 4 minipools profitable
    high_bf = 60 * GWEI  # 60 Gwei -> marginal gas = 1_110e12 wei/minipool prunes smaller ones

    low_res = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=low_bf,
        candidates=graded_mps,
        size_sweep_evaluator=make_rust_size_sweep_batch_evaluator(
            rust_bridge,
            _build_rust_base_request(
                base_fee_wei=low_bf, collateral_epoch_id=f"block:{BLK_NUMBER}:rust-low-bf"
            ),
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
        ),
    )
    high_res = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=high_bf,
        candidates=graded_mps,
        size_sweep_evaluator=make_rust_size_sweep_batch_evaluator(
            rust_bridge,
            _build_rust_base_request(
                base_fee_wei=high_bf, collateral_epoch_id=f"block:{BLK_NUMBER}:rust-high-bf"
            ),
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
        ),
    )
    assert low_res.has_optimal is True
    assert high_res.has_optimal is True
    assert low_res.optimal_k is not None
    assert high_res.optimal_k is not None
    assert low_res.optimal_k == 4
    assert high_res.optimal_k < low_res.optimal_k
    assert verify_minipool_batch_schedule(low_res.to_dict()) is True
    assert verify_minipool_batch_schedule(high_res.to_dict()) is True


def test_real_rust_bridge_preserves_existing_lifecycle_adjustments(
    rust_bridge: FastpathBridge,
) -> None:
    """Verify pre-existing ``pool_lifecycle_adjustments`` are preserved and combined with
    per-k minipool + packed-to-struct gas cost without mutating caller state."""
    base_fee_wei = 2 * GWEI
    existing_adj = {
        "light_inventory": {
            "win_prob_bps": 9_000,
            "revert_prob_bps": 200,
            "revert_gas_used": 60_000,
            "opportunity_cost_wei": 10_000_000_000_000,
        }
    }
    base_req = _build_rust_base_request(
        base_fee_wei=base_fee_wei,
        inventory_reth_wei=WAD,
        pool_lifecycle_adjustments=existing_adj,
        collateral_epoch_id=f"block:{BLK_NUMBER}:rust-lifecycle-preserve",
    )
    snap = copy.deepcopy(base_req)
    res = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=500_000_000_000_000_000,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee_wei,
        candidates=[
            DistributableMinipool(_mp_addr(31), 500_000_000_000_000_000, 400_000_000_000_000_000)
        ],
        size_sweep_evaluator=make_rust_size_sweep_batch_evaluator(
            rust_bridge,
            base_req,
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
        ),
    )
    assert base_req == snap
    assert res.has_optimal is True
    # At k=0, delta_wei == 0 so policy_max_bribe_wei matches direct Rust call identically!
    k0_direct = copy.deepcopy(base_req)
    q_cap_0 = (500_000_000_000_000_000 * WAD) // RATE_WAD
    k0_direct["sweep_sizes_reth_wei"] = sorted((*BASE_SWEEP_GRID_WEI, q_cap_0))
    k0_direct["max_collateral_eth_wei"] = 500_000_000_000_000_000
    k0_rust = rust_bridge.evaluate_reth_joint_block_size_sweep(k0_direct)
    assert res.evaluations_by_k[0].decision_sha256 == k0_rust["best_decision_sha256"]
    assert res.evaluations_by_k[0].policy_max_bribe_wei == k0_rust["best_policy_max_bribe_wei"]
    assert verify_minipool_batch_schedule(res.to_dict()) is True


def test_dataclass_direct_construction_guards() -> None:
    """Ensure ``BatchEvaluationPoint`` and ``MinipoolBatchScheduleResult`` fail closed on direct
    malformed construction."""
    with pytest.raises(ValueError, match="length"):
        BatchEvaluationPoint(
            k=1,
            minipools=(),
            cumulative_collateral_eth_wei=100,
            max_burnable_reth_wei=0,
            extra_minipool_gas=18_500,
            has_optimal=False,
            optimal_burn_size_reth_wei=None,
            optimal_route_family=None,
            selected_call_style=None,
            expected_net_profit_wei=None,
            marginal_net_profit_delta_wei=0,
            policy_max_bribe_wei=None,
            decision_sha256=None,
            capacity_exhausted=True,
            unbounded_would_exceed_capacity=False,
        )

    with pytest.raises(ValueError, match="selected_call_style"):
        BatchEvaluationPoint(
            k=2,
            minipools=(_mp_addr(1), _mp_addr(2)),
            cumulative_collateral_eth_wei=10**18,
            max_burnable_reth_wei=(10**18 * WAD) // RATE_WAD,
            extra_minipool_gas=37_000,
            has_optimal=True,
            optimal_burn_size_reth_wei=10**17,
            optimal_route_family="direct_single",
            selected_call_style="packed_2d",
            expected_net_profit_wei=1000,
            marginal_net_profit_delta_wei=500,
            policy_max_bribe_wei=900,
            decision_sha256=_decision_sha("bad-style"),
            capacity_exhausted=False,
            unbounded_would_exceed_capacity=False,
        )

    pt0 = BatchEvaluationPoint(
        k=0,
        minipools=(),
        cumulative_collateral_eth_wei=1,
        max_burnable_reth_wei=0,
        extra_minipool_gas=0,
        has_optimal=False,
        optimal_burn_size_reth_wei=None,
        optimal_route_family=None,
        selected_call_style=None,
        expected_net_profit_wei=None,
        marginal_net_profit_delta_wei=None,
        policy_max_bribe_wei=None,
        decision_sha256=None,
        capacity_exhausted=True,
        unbounded_would_exceed_capacity=False,
    )
    with pytest.raises(ValueError, match="execution_eligible"):
        MinipoolBatchScheduleResult(
            schema=MINIPOOL_BATCH_SCHEDULE_SCHEMA,
            schedule_sha256="a" * 64,
            block_number=BLK_NUMBER,
            existing_collateral_eth_wei=1,
            exchange_rate_wad=RATE_WAD,
            base_fee_wei=GWEI,
            candidates_submitted=0,
            candidates_eligible=0,
            max_k_evaluated=0,
            has_optimal=False,
            optimal_k=None,
            selected_minipools=(),
            selected_call_style=None,
            cumulative_collateral_eth_wei=1,
            max_burnable_reth_wei=0,
            optimal_burn_size_reth_wei=None,
            optimal_route_family=None,
            expected_net_profit_wei=None,
            policy_max_bribe_wei=None,
            decision_sha256=None,
            evaluations_by_k=(pt0,),
            execution_eligible=True,  # type: ignore[arg-type]
        )


def test_permutation_invariance_empty_candidates_and_max_minipools_bounds() -> None:
    """Shuffling candidates produces bit-for-bit identical schedule_sha256; empty/0d bounds hold."""
    base_fee = 2 * GWEI
    mps = [
        DistributableMinipool(_mp_addr(1), 500_000_000_000_000_000, 400_000_000_000_000_000),
        DistributableMinipool(_mp_addr(2), 500_000_000_000_000_000, 350_000_000_000_000_000),
        DistributableMinipool(_mp_addr(3), 500_000_000_000_000_000, 300_000_000_000_000_000),
        DistributableMinipool(_mp_addr(4), 10_000_000_000_000_000, 4_000_000_000_000_000),
    ]
    ev = _make_synthetic_concave_sweep_evaluator(base_fee_wei=base_fee)
    r_fwd = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=mps,
        size_sweep_evaluator=ev,
    )
    r_rev = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=list(reversed(mps)),
        size_sweep_evaluator=ev,
    )
    assert r_fwd.schedule_sha256 == r_rev.schedule_sha256
    assert r_fwd.to_dict() == r_rev.to_dict()

    # Empty candidates with 0 collateral -> k=0 only, capacity_exhausted=True, has_optimal=False.
    r_empty = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=0,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=(),
        size_sweep_evaluator=ev,
    )
    assert r_empty.candidates_submitted == 0
    assert r_empty.candidates_eligible == 0
    assert r_empty.max_k_evaluated == 0
    assert r_empty.has_optimal is False
    assert r_empty.evaluations_by_k[0].capacity_exhausted is True
    assert verify_minipool_batch_schedule(r_empty.to_dict()) is True

    # max_minipools=0 forces 0d-only even when eligible candidates exist.
    r_zero_max = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=500_000_000_000_000_000,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=mps,
        size_sweep_evaluator=ev,
        max_minipools=0,
    )
    assert r_zero_max.candidates_eligible == 4
    assert r_zero_max.max_k_evaluated == 0
    assert r_zero_max.optimal_k == 0
    assert r_zero_max.selected_call_style == "packed_0d"
    assert verify_minipool_batch_schedule(r_zero_max.to_dict()) is True

    # Out-of-range max_minipools, zero exchange_rate_wad, and uint256 overflow fail closed.
    with pytest.raises(ValueError, match="max_minipools"):
        schedule_minipool_burn_batch(
            block_number=BLK_NUMBER,
            existing_collateral_eth_wei=1,
            exchange_rate_wad=RATE_WAD,
            base_fee_wei=base_fee,
            candidates=(),
            size_sweep_evaluator=ev,
            max_minipools=MAX_SCHEDULABLE_MINIPOOLS + 1,
        )
    with pytest.raises(ValueError, match="exchange_rate_wad"):
        schedule_minipool_burn_batch(
            block_number=BLK_NUMBER,
            existing_collateral_eth_wei=1,
            exchange_rate_wad=0,
            base_fee_wei=base_fee,
            candidates=(),
            size_sweep_evaluator=ev,
        )
    with pytest.raises(ValueError, match="exceeds uint256"):
        schedule_minipool_burn_batch(
            block_number=BLK_NUMBER,
            existing_collateral_eth_wei=(1 << 256) - 10,
            exchange_rate_wad=RATE_WAD,
            base_fee_wei=base_fee,
            candidates=[DistributableMinipool(_mp_addr(1), 100, 100)],
            size_sweep_evaluator=ev,
        )


def test_verify_minipool_batch_schedule_exhaustive_invariant_tampers() -> None:
    """Test every structural tamper vector on ``verify_minipool_batch_schedule`` (even resealed)."""
    base_fee = 2 * GWEI
    mps = [
        DistributableMinipool(_mp_addr(0xAA), 500_000_000_000_000_000, 400_000_000_000_000_000),
        DistributableMinipool(_mp_addr(0xAB), 500_000_000_000_000_000, 350_000_000_000_000_000),
    ]
    sealed = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=mps,
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(base_fee_wei=base_fee),
    ).to_dict()
    assert verify_minipool_batch_schedule(sealed) is True

    # 1. Non-monotonic collateral at k=2
    t_collat = copy.deepcopy(sealed)
    t_collat["evaluations_by_k"][2]["cumulative_collateral_eth_wei"] = t_collat["evaluations_by_k"][
        1
    ]["cumulative_collateral_eth_wei"]
    t_collat["evaluations_by_k"][2]["max_burnable_reth_wei"] = t_collat["evaluations_by_k"][1][
        "max_burnable_reth_wei"
    ]
    t_collat["cumulative_collateral_eth_wei"] = t_collat["evaluations_by_k"][2][
        "cumulative_collateral_eth_wei"
    ]
    t_collat["max_burnable_reth_wei"] = t_collat["evaluations_by_k"][2]["max_burnable_reth_wei"]
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(t_collat)) is False

    # 2. Broken minipool prefix chain (k=2 first addr != k=1 addr)
    t_prefix = copy.deepcopy(sealed)
    t_prefix["evaluations_by_k"][2]["minipools"] = [_mp_addr(0xCC), _mp_addr(0xAB)]
    t_prefix["selected_minipools"] = [_mp_addr(0xCC), _mp_addr(0xAB)]
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(t_prefix)) is False

    # 3. Duplicate minipool address in k=2
    t_dup = copy.deepcopy(sealed)
    t_dup["evaluations_by_k"][2]["minipools"] = [_mp_addr(0xAA), _mp_addr(0xAA)]
    t_dup["selected_minipools"] = [_mp_addr(0xAA), _mp_addr(0xAA)]
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(t_dup)) is False

    # 4. Zero address in minipools
    t_zero = copy.deepcopy(sealed)
    t_zero["evaluations_by_k"][2]["minipools"] = [_mp_addr(0xAA), ZERO_ADDRESS]
    t_zero["selected_minipools"] = [_mp_addr(0xAA), ZERO_ADDRESS]
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(t_zero)) is False

    # 5. Uppercase address in minipools
    t_upper = copy.deepcopy(sealed)
    upper_mp2 = "0x" + _mp_addr(0xAB)[2:].upper()
    assert upper_mp2 != _mp_addr(0xAB)
    t_upper["evaluations_by_k"][2]["minipools"] = [_mp_addr(0xAA), upper_mp2]
    t_upper["selected_minipools"] = [_mp_addr(0xAA), upper_mp2]
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(t_upper)) is False

    # 6. Invalid gas step (> MAX_MINIPOOL_GAS_COST)
    t_gas = copy.deepcopy(sealed)
    t_gas["evaluations_by_k"][2]["extra_minipool_gas"] = (
        t_gas["evaluations_by_k"][1]["extra_minipool_gas"] + MAX_MINIPOOL_GAS_COST + 1
    )
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(t_gas)) is False

    # 7. capacity_exhausted=False when max_burnable_reth_wei == 0
    t_exh = copy.deepcopy(sealed)
    t_exh["evaluations_by_k"][0]["capacity_exhausted"] = False
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(t_exh)) is False

    # 8. Bool disguised as int
    t_bool = copy.deepcopy(sealed)
    t_bool["block_number"] = True
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(t_bool)) is False

    # 9. Tampered schema
    t_schema = copy.deepcopy(sealed)
    t_schema["schema"] = "oasis.reth-minipool-batch-schedule.v999"
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(t_schema)) is False

    # 10. Missing key in evaluation point
    t_missing = copy.deepcopy(sealed)
    del t_missing["evaluations_by_k"][0]["capacity_exhausted"]
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(t_missing)) is False


def test_real_rust_bridge_full_k0_to_k8_and_qcap_boundary_cases(
    rust_bridge: FastpathBridge,
) -> None:
    """Verify full k=0..8 (MAX_SCHEDULABLE_MINIPOOLS=8) sweep on real compiled Rust library
    including q_cap == max(base_sweep) (no duplicate size) and custom min_net_profit_wei gate."""
    base_fee_wei = 1 * GWEI
    base_req = _build_rust_base_request(
        base_fee_wei=base_fee_wei,
        min_net_profit_wei=1_000_000_000_000_000,  # 0.001 ETH floor
        collateral_epoch_id=f"block:{BLK_NUMBER}:rust-k0-8-full",
    )
    # 9 eligible minipools -> capped at MAX_SCHEDULABLE_MINIPOOLS == 8, spanning past 4 rETH max
    # (sum of top 8 shares = 5.28 ETH > 4 rETH * 1.178627 = 4.7145 ETH).
    nine_mps = [
        DistributableMinipool(_mp_addr(40 + i), 900_000_000_000_000_000, (80 - i * 4) * 10**16)
        for i in range(9)
    ]
    evaluator = make_rust_size_sweep_batch_evaluator(
        rust_bridge,
        base_req,
        base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
    )
    res = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee_wei,
        candidates=nine_mps,
        size_sweep_evaluator=evaluator,
        min_net_profit_wei=1_000_000_000_000_000,
    )
    assert res.candidates_submitted == 9
    assert res.candidates_eligible == 9
    assert res.max_k_evaluated == MAX_SCHEDULABLE_MINIPOOLS == 8
    assert len(res.evaluations_by_k) == 9
    assert res.has_optimal is True
    assert res.optimal_k is not None
    assert res.expected_net_profit_wei is not None
    assert res.expected_net_profit_wei >= 1_000_000_000_000_000
    assert res.policy_max_bribe_wei is not None
    assert res.policy_max_bribe_wei <= res.expected_net_profit_wei - 1_000_000_000_000_000
    # Once cumulative collateral exceeds 4 rETH * RATE_WAD (~4.71 ETH, reached by k=8),
    # unbounded_would_exceed_capacity becomes False and q_cap == max(BASE_SWEEP_GRID_WEI) cleanly!
    assert res.evaluations_by_k[8].unbounded_would_exceed_capacity is False
    assert verify_minipool_batch_schedule(res.to_dict()) is True
