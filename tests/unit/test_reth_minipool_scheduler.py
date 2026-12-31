"""Unit and compiled-Rust E2E tests for ``oasis_agent.fastpath.reth_minipool_scheduler``."""

import copy
import os
import statistics
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath import reth_wsteth_quoter as q2
from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
)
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
    ACTIVE_MINIPOOL_SCAN_SCHEMA,
    DEFAULT_ADDITIONAL_MINIPOOL_DISTRIBUTE_GAS,
    DEFAULT_BATCH_GAS_PROFILE,
    DEFAULT_EKUBO_0D_GAS,
    DEFAULT_EKUBO_PACKED_TO_STRUCT_OVERHEAD_GAS,
    DEFAULT_FIRST_MINIPOOL_COLD_OVERHEAD_GAS,
    DEFAULT_FIRST_MINIPOOL_DISTRIBUTE_GAS,
    DEFAULT_INVENTORY_0D_GAS,
    DEFAULT_INVENTORY_PACKED_TO_STRUCT_OVERHEAD_GAS,
    DEFAULT_MINIPOOL_DISTRIBUTE_GAS,
    DEFAULT_WSTETH_0D_GAS,
    DEFAULT_WSTETH_PACKED_TO_STRUCT_OVERHEAD_GAS,
    HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA,
    INFLOW_SOURCE_KINDS,
    MAX_BASE_SWEEP_SIZES,
    MAX_FIRST_MINIPOOL_GAS_STEP,
    MAX_HETEROGENEOUS_EXACT_SEARCH_POOL,
    MAX_MINIPOOL_GAS_COST,
    MAX_PROFILE_OVERHEAD_GAS,
    MAX_SCHEDULABLE_MINIPOOLS,
    MAX_TOTAL_MINIPOOL_BATCH_GAS,
    MINIPOOL_BATCH_SCHEDULE_SCHEMA,
    PBS_DRILL_SCHEMA,
    RUST_HETEROGENEOUS_BATCH_SCHEMA,
    RUST_SIZE_SWEEP_SCHEMA,
    SATURN_INFLOW_SCAN_SCHEMA,
    WAVE47_EKUBO_0D_CANONICAL_GAS,
    WAVE47_INVENTORY_0D_RAW_FALLBACK_GAS,
    WAVE47_MEGAPOOL_1D_GAS,
    WAVE47_V3_MINIPOOL_1D_GAS,
    WAVE47_V3_MINIPOOL_COLD_OVERHEAD_GAS,
    WAVE47_V3_MINIPOOL_MARGINAL_GAS,
    WAVE47_WSTETH_0D_CANONICAL_GAS,
    WAVE48_CANONICAL_BATCH_GAS_PROFILE,
    WAVE48_MEGAPOOL_COLD_OVERHEAD_GAS,
    WAVE48_MEGAPOOL_MARGINAL_GAS,
    WAVE48_NODE_DISTRIBUTOR_1D_GAS,
    WAVE48_NODE_DISTRIBUTOR_COLD_OVERHEAD_GAS,
    WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS,
    ZERO_ADDRESS,
    BatchEvaluationPoint,
    BatchGasProfile,
    DistributableMinipool,
    HeterogeneousBatchEvaluationPoint,
    HeterogeneousInflowScheduleResult,
    InflowSourceKind,
    MinipoolBatchScheduleResult,
    candidates_from_active_minipool_scan_report,
    candidates_from_saturn_scan_report,
    gas_profile_from_pbs_drill_report,
    make_rust_size_sweep_batch_evaluator,
    rank_distributable_minipools,
    schedule_heterogeneous_inflow_batch,
    schedule_heterogeneous_inflow_batch_rust,
    schedule_minipool_burn_batch,
    select_call_style_for_route_and_k,
    verify_heterogeneous_inflow_schedule,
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
    assert instance._schedule_reth_heterogeneous_batch_fn is not None
    return instance


# ---------------------------------------------------------------------------
# 1. Domain Models, Gas Profile, and Call Style Mapping
# ---------------------------------------------------------------------------


def test_distributable_minipool_validation_and_normalization() -> None:
    assert MAX_SCHEDULABLE_MINIPOOLS == 8
    assert DEFAULT_FIRST_MINIPOOL_DISTRIBUTE_GAS == 51_481
    assert DEFAULT_ADDITIONAL_MINIPOOL_DISTRIBUTE_GAS == 44_932
    assert DEFAULT_FIRST_MINIPOOL_COLD_OVERHEAD_GAS == 6_549
    assert DEFAULT_MINIPOOL_DISTRIBUTE_GAS == DEFAULT_ADDITIONAL_MINIPOOL_DISTRIBUTE_GAS == 44_932
    assert (
        DEFAULT_FIRST_MINIPOOL_DISTRIBUTE_GAS
        == DEFAULT_ADDITIONAL_MINIPOOL_DISTRIBUTE_GAS + DEFAULT_FIRST_MINIPOOL_COLD_OVERHEAD_GAS
    )

    mp = DistributableMinipool(
        address="0xAbCdEf0123456789aBcDeF0123456789AbCdEf01",
        eth_balance_wei=10**18,
        protocol_share_eth_wei=712_500_000_000_000_000,
    )
    assert mp.address == "0xabcdef0123456789abcdef0123456789abcdef01"
    assert mp.gas_cost == DEFAULT_MINIPOOL_DISTRIBUTE_GAS == 44_932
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
    assert profile.wsteth_0d_gas == DEFAULT_WSTETH_0D_GAS == 264_310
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
    assert (
        profile.first_minipool_cold_overhead_gas
        == DEFAULT_FIRST_MINIPOOL_COLD_OVERHEAD_GAS
        == 6_549
    )
    profile_dict = profile.to_dict()
    assert profile_dict["first_minipool_cold_overhead_gas"] == 6_549
    _assert_no_floats(profile_dict)

    assert profile.first_minipool_overhead_for_k(0) == 0
    for k in range(1, MAX_SCHEDULABLE_MINIPOOLS + 1):
        assert profile.first_minipool_overhead_for_k(k) == 6_549

    assert profile.minipool_batch_gas(0, ()) == 0
    assert profile.minipool_batch_gas(1, (44_932,)) == 51_481
    assert profile.minipool_batch_gas(2, (44_932, 44_932)) == 96_413
    assert profile.minipool_batch_gas(3, (44_932, 44_932, 44_932)) == 141_345
    assert profile.minipool_batch_gas(2, (45_000, 44_000)) == 45_000 + 44_000 + 6_549

    with pytest.raises(ValueError, match="length"):
        profile.minipool_batch_gas(2, (44_932,))
    with pytest.raises(TypeError, match="sequence"):
        profile.minipool_batch_gas(1, "44932")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="strict int"):
        profile.minipool_batch_gas(1, (True,))
    with pytest.raises(ValueError, match="per_minipool_gas_costs\\[0\\]"):
        profile.minipool_batch_gas(1, (0,))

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

    assert profile.total_estimated_gas("light_inventory", 0, 0) == 147_475
    assert profile.total_estimated_gas("light_inventory", 1, 51_481) == 198_956
    assert profile.total_estimated_gas("light_inventory", 2, 96_413) == 243_888
    assert profile.total_estimated_gas("light_inventory", 3, 141_345) == 147_475 + 141_345 + 2_700
    assert profile.total_estimated_gas("direct_single", 1, 51_481) == 192_766 + 51_481
    assert profile.total_estimated_gas("direct_single", 2, 96_413) == 192_766 + 96_413 + 2_599
    assert profile.total_estimated_gas("wsteth_two_hop", 2, 96_413) == 264_310 + 96_413 + 7_775
    assert (
        profile.total_estimated_gas("direct_single", 1, MAX_FIRST_MINIPOOL_GAS_STEP)
        == 192_766 + MAX_FIRST_MINIPOOL_GAS_STEP
    )
    with pytest.raises(ValueError, match="extra_minipool_gas"):
        profile.total_estimated_gas("direct_single", 1, MAX_FIRST_MINIPOOL_GAS_STEP + 1)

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
    with pytest.raises(ValueError, match="first_minipool_cold_overhead_gas"):
        BatchGasProfile(first_minipool_cold_overhead_gas=-1)
    with pytest.raises(ValueError, match="first_minipool_cold_overhead_gas"):
        BatchGasProfile(first_minipool_cold_overhead_gas=MAX_PROFILE_OVERHEAD_GAS + 1)
    with pytest.raises(TypeError, match="strict int"):
        BatchGasProfile(first_minipool_cold_overhead_gas=True)


# ---------------------------------------------------------------------------
# 2. Exact Rational Ranking (Zero Float Precision Loss)
# ---------------------------------------------------------------------------


def test_rank_distributable_minipools_exact_rational_ties_filtering_and_duplicates() -> None:
    # Pair with >53-bit shares where IEEE-754 float division collides, proving exact integer
    # cross-multiplication separates them deterministically.
    huge_base = (1 << 60) * DEFAULT_MINIPOOL_DISTRIBUTE_GAS
    assert (
        float(huge_base + 1) / DEFAULT_MINIPOOL_DISTRIBUTE_GAS
        == float(huge_base) / DEFAULT_MINIPOOL_DISTRIBUTE_GAS
    )

    mp_huge_lo = DistributableMinipool(
        address=_mp_addr(1),
        eth_balance_wei=huge_base + 100,
        protocol_share_eth_wei=huge_base,
        gas_cost=DEFAULT_MINIPOOL_DISTRIBUTE_GAS,
    )
    mp_huge_hi = DistributableMinipool(
        address=_mp_addr(2),
        eth_balance_wei=huge_base + 100,
        protocol_share_eth_wei=huge_base + 1,
        gas_cost=DEFAULT_MINIPOOL_DISTRIBUTE_GAS,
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
    base_fee = 2 * GWEI  # 2 Gwei -> 1st mp 51_481 gas = 102.962e12 wei, 2nd+ 44_932 = 89.864e12 wei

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
    assert res_0d.evaluations_by_k[0].extra_minipool_gas == 0
    assert res_0d.evaluations_by_k[1].extra_minipool_gas == 51_481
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
    # 5th dust minipool: 0.005 ETH * 12 bps = 6e12 wei spread < 44_932 * 2 Gwei = 89.864e12 wei!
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
    assert [pt.extra_minipool_gas for pt in res_4d.evaluations_by_k] == [
        0,
        51_481,
        96_413,
        141_345,
        186_277,
        231_209,
    ]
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
    # Spread = 12 bps (max_profitable_reth_wei = 5 rETH) under true 51_481 / 44_932 dual-tier gas:
    # mp1 (4.00 ETH): +4_800e12 spread -> covers 192_766 + 51_481 = 244_247 gas up to ~19.65 Gwei
    # mp2 (0.30 ETH): +360e12 spread   -> marginal breakeven ~7.57 Gwei (44_932 + 2_599 struct)
    # mp3 (0.12 ETH): +144e12 spread   -> marginal breakeven ~3.20 Gwei (44_932 marginal)
    # mp4 (0.04 ETH): +48e12 spread    -> marginal breakeven ~1.07 Gwei (44_932 marginal)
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
        base_fee_wei=2 * GWEI,  # 2 Gwei -> drops mp4
        candidates=candidates,
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=2 * GWEI, max_profitable_reth_wei=5 * WAD
        ),
    )
    res_high = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=5 * GWEI,  # 5 Gwei -> drops mp3 & mp4
        candidates=candidates,
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=5 * GWEI, max_profitable_reth_wei=5 * WAD
        ),
    )
    res_extreme = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=12 * GWEI,  # 12 Gwei -> only mp1 survives (k*=1 packed_1d)
        candidates=candidates,
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=12 * GWEI, max_profitable_reth_wei=5 * WAD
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
    assert [pt.extra_minipool_gas for pt in result.evaluations_by_k] == [
        0,
        51_481,
        96_413,
        141_345,
        186_277,
        231_209,
    ]
    ranked = rank_distributable_minipools(candidates)
    direct_ids = [p["pool_id"].lower() for p in base_req["direct_pools"]]
    wsteth_ids = [p["pool_id"].lower() for p in base_req["wsteth_two_hop"]["v4_pools"]]
    for k_idx, pt in enumerate(result.evaluations_by_k):
        collat = 1 + sum(m.protocol_share_eth_wei for m in ranked[:k_idx])
        extra_gas = gas_profile.minipool_batch_gas(k_idx, [m.gas_cost for m in ranked[:k_idx]])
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

    # 6. Invalid gas step (> MAX_MINIPOOL_GAS_COST on k>=2; > MAX_FIRST_MINIPOOL_GAS_STEP on k=1)
    t_gas = copy.deepcopy(sealed)
    t_gas["evaluations_by_k"][2]["extra_minipool_gas"] = (
        t_gas["evaluations_by_k"][1]["extra_minipool_gas"] + MAX_MINIPOOL_GAS_COST + 1
    )
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(t_gas)) is False

    t_gas_k1_ok = copy.deepcopy(sealed)
    t_gas_k1_ok["evaluations_by_k"][1]["extra_minipool_gas"] = MAX_FIRST_MINIPOOL_GAS_STEP
    t_gas_k1_ok["evaluations_by_k"][2]["extra_minipool_gas"] = (
        MAX_FIRST_MINIPOOL_GAS_STEP + DEFAULT_MINIPOOL_DISTRIBUTE_GAS
    )
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(t_gas_k1_ok)) is True

    t_gas_k1_bad = copy.deepcopy(sealed)
    t_gas_k1_bad["evaluations_by_k"][1]["extra_minipool_gas"] = MAX_FIRST_MINIPOOL_GAS_STEP + 1
    t_gas_k1_bad["evaluations_by_k"][2]["extra_minipool_gas"] = (
        MAX_FIRST_MINIPOOL_GAS_STEP + 1 + DEFAULT_MINIPOOL_DISTRIBUTE_GAS
    )
    assert verify_minipool_batch_schedule(_reseal_schedule_dict(t_gas_k1_bad)) is False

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


# ---------------------------------------------------------------------------
# 5. Wave 45 Dual-Tier Empirical Gas Curve & PBS Drill Profile Loading
# ---------------------------------------------------------------------------


def _build_sealed_pbs_drill_report(
    *,
    inv_0d: int = 147_475,
    inv_1d: int = 198_956,
    inv_2d: int | None = 243_888,
    ekubo_0d: int = 192_766,
    ekubo_1d: int = 244_312,
    ekubo_benchmarked: bool = True,
    ekubo_passed: bool = True,
    wsteth_0d: int = 264_310,
    wsteth_1d: int = 315_868,
    wsteth_benchmarked: bool = True,
    wsteth_passed: bool = True,
    include_step_records: bool = True,
) -> dict[str, Any]:
    """Build a canonical sealed ``oasis.reth-dynamic-pbs-drill.v1`` report fixture."""
    emp_1d = inv_1d - inv_0d
    emp_2d = None if inv_2d is None else (inv_2d - inv_0d)
    avg_2d = None if emp_2d is None else (emp_2d // 2)
    marginal_2nd = None if inv_2d is None else (inv_2d - inv_1d)

    inv_entry: dict[str, Any] = {
        "benchmarked": True,
        "passed": True,
        "base_fee_wei": 10_000_000,
        "zero_d_gas": inv_0d,
        "one_d_gas": inv_1d,
        "two_d_gas": inv_2d,
        "empirical_1d_increment_gas": emp_1d,
        "empirical_2d_increment_gas": emp_2d,
        "per_minipool_avg_2d_gas": avg_2d,
        "marginal_2nd_minipool_gas": marginal_2nd,
    }
    if include_step_records:
        inv_entry["zero_d"] = {"status": 1, "gas_used": inv_0d, "calldata_bytes": 68}
        inv_entry["one_d"] = {"status": 1, "gas_used": inv_1d, "calldata_bytes": 100}
        inv_entry["two_d"] = (
            None if inv_2d is None else {"status": 1, "gas_used": inv_2d, "calldata_bytes": 132}
        )

    if ekubo_benchmarked:
        ekubo_entry: dict[str, Any] = {
            "benchmarked": True,
            "passed": ekubo_passed,
            "base_fee_wei": 10_000_000,
            "zero_d_gas": ekubo_0d,
            "one_d_gas": ekubo_1d,
            "empirical_1d_increment_gas": ekubo_1d - ekubo_0d,
        }
        if include_step_records:
            ekubo_entry["zero_d"] = {"status": 1, "gas_used": ekubo_0d, "calldata_bytes": 100}
            ekubo_entry["one_d"] = {"status": 1, "gas_used": ekubo_1d, "calldata_bytes": 132}
    else:
        ekubo_entry = {
            "benchmarked": False,
            "passed": ekubo_passed,
            "skipped_reason": "live_quote_not_profitable",
        }

    if wsteth_benchmarked:
        wsteth_entry: dict[str, Any] = {
            "benchmarked": True,
            "passed": wsteth_passed,
            "base_fee_wei": 10_000_000,
            "zero_d_gas": wsteth_0d,
            "one_d_gas": wsteth_1d,
            "empirical_1d_increment_gas": wsteth_1d - wsteth_0d,
        }
        if include_step_records:
            wsteth_entry["zero_d"] = {"status": 1, "gas_used": wsteth_0d, "calldata_bytes": 164}
            wsteth_entry["one_d"] = {"status": 1, "gas_used": wsteth_1d, "calldata_bytes": 196}
    else:
        wsteth_entry = {
            "benchmarked": False,
            "passed": wsteth_passed,
            "skipped_reason": "live_quote_not_profitable",
        }

    flags: dict[str, bool] = {
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    report: dict[str, Any] = {
        "schema": PBS_DRILL_SCHEMA,
        "generated_at_utc": "2026-12-30T00:00:00Z",
        "real_state_only": False,
        "all_scenarios_passed": True,
        "all_invariants_passed": True,
        "raw_signed_tx_redacted": True,
        **flags,
        "minipool_gas_benchmark": {
            "enabled": True,
            "passed": True,
            "snapshot_block_number": 26_742_106,
            "minipool_count": 1 if inv_2d is None else 2,
            "inventory": inv_entry,
            "atomic_ekubo": ekubo_entry,
            "atomic_wsteth_two_hop": wsteth_entry,
            **flags,
        },
    }
    report["report_sha256"] = sha256_hex(canonical_json(report))
    return report


def _reseal_pbs_drill_report(report: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    out = dict(report)
    out["report_sha256"] = sha256_hex(canonical_json(body))
    return out


def test_dual_tier_exact_gas_0d_1d_2d_3d_custom_profile_and_max_bounds() -> None:
    """Verify exact dual-tier 0d/1d/2d/3d extra_minipool_gas (0 / 51,481 / 96,413 / 141,345),
    custom ``gas_profile`` forwarding, and ``k=1`` max overhead boundary handling."""
    base_fee = 1 * GWEI
    mps = [
        DistributableMinipool(_mp_addr(101), 600_000_000_000_000_000, 500_000_000_000_000_000),
        DistributableMinipool(_mp_addr(102), 600_000_000_000_000_000, 450_000_000_000_000_000),
        DistributableMinipool(_mp_addr(103), 600_000_000_000_000_000, 400_000_000_000_000_000),
    ]
    seen_gas_by_k: list[tuple[int, int]] = []
    inner_eval = _make_synthetic_concave_sweep_evaluator(base_fee_wei=base_fee)

    def _recording_eval(collat: int, extra_gas: int, k: int) -> Mapping[str, Any]:
        seen_gas_by_k.append((k, extra_gas))
        return inner_eval(collat, extra_gas, k)

    res = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=mps,
        size_sweep_evaluator=_recording_eval,
    )
    assert seen_gas_by_k == [(0, 0), (1, 51_481), (2, 96_413), (3, 141_345)]
    assert [pt.extra_minipool_gas for pt in res.evaluations_by_k] == [0, 51_481, 96_413, 141_345]
    assert verify_minipool_batch_schedule(res.to_dict()) is True

    # Custom profile with larger cold overhead + max gas_cost exercises MAX_FIRST_MINIPOOL_GAS_STEP.
    max_profile = BatchGasProfile(first_minipool_cold_overhead_gas=MAX_PROFILE_OVERHEAD_GAS)
    max_mp = DistributableMinipool(
        _mp_addr(110),
        2 * WAD,
        2 * WAD,
        gas_cost=MAX_MINIPOOL_GAS_COST,
    )
    max_mp2 = DistributableMinipool(
        _mp_addr(111),
        2 * WAD,
        1_900_000_000_000_000_000,
        gas_cost=MAX_MINIPOOL_GAS_COST,
    )
    res_max = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=100_000,  # tiny base fee so max gas stays profitable
        candidates=[max_mp, max_mp2],
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=100_000, gas_profile=max_profile
        ),
        gas_profile=max_profile,
    )
    assert [pt.extra_minipool_gas for pt in res_max.evaluations_by_k] == [
        0,
        MAX_FIRST_MINIPOOL_GAS_STEP,
        MAX_FIRST_MINIPOOL_GAS_STEP + MAX_MINIPOOL_GAS_COST,
    ]
    assert verify_minipool_batch_schedule(res_max.to_dict()) is True

    # BatchEvaluationPoint accepts MAX_FIRST_MINIPOOL_GAS_STEP at k=1 and rejects +1.
    valid_pt1 = BatchEvaluationPoint(
        k=1,
        minipools=(_mp_addr(110),),
        cumulative_collateral_eth_wei=WAD,
        max_burnable_reth_wei=(WAD * WAD) // RATE_WAD,
        extra_minipool_gas=MAX_FIRST_MINIPOOL_GAS_STEP,
        has_optimal=False,
        optimal_burn_size_reth_wei=None,
        optimal_route_family=None,
        selected_call_style=None,
        expected_net_profit_wei=None,
        marginal_net_profit_delta_wei=0,
        policy_max_bribe_wei=None,
        decision_sha256=None,
        capacity_exhausted=False,
        unbounded_would_exceed_capacity=False,
    )
    assert valid_pt1.extra_minipool_gas == MAX_FIRST_MINIPOOL_GAS_STEP
    assert MAX_TOTAL_MINIPOOL_BATCH_GAS == (
        MAX_SCHEDULABLE_MINIPOOLS * MAX_MINIPOOL_GAS_COST + MAX_PROFILE_OVERHEAD_GAS
    )
    with pytest.raises(ValueError, match="extra_minipool_gas"):
        BatchEvaluationPoint(
            k=1,
            minipools=(_mp_addr(110),),
            cumulative_collateral_eth_wei=WAD,
            max_burnable_reth_wei=(WAD * WAD) // RATE_WAD,
            extra_minipool_gas=MAX_FIRST_MINIPOOL_GAS_STEP + 1,
            has_optimal=False,
            optimal_burn_size_reth_wei=None,
            optimal_route_family=None,
            selected_call_style=None,
            expected_net_profit_wei=None,
            marginal_net_profit_delta_wei=0,
            policy_max_bribe_wei=None,
            decision_sha256=None,
            capacity_exhausted=False,
            unbounded_would_exceed_capacity=False,
        )

    # Non-BatchGasProfile rejected fail-closed by schedule_minipool_burn_batch.
    with pytest.raises(TypeError, match="BatchGasProfile"):
        schedule_minipool_burn_batch(
            block_number=BLK_NUMBER,
            existing_collateral_eth_wei=1,
            exchange_rate_wad=RATE_WAD,
            base_fee_wei=base_fee,
            candidates=mps,
            size_sweep_evaluator=inner_eval,
            gas_profile={"first_minipool_cold_overhead_gas": 0},  # type: ignore[arg-type]
        )

    # make_rust_size_sweep_batch_evaluator accepts MAX_FIRST_MINIPOOL_GAS_STEP on k=1 and
    # rejects +1 fail-closed.
    class _StubBridge:
        def evaluate_reth_joint_block_size_sweep(
            self, request: Mapping[str, Any]
        ) -> dict[str, Any]:
            return {
                "has_optimal": False,
                "unbounded_would_exceed_capacity": False,
                "max_collateral_eth_wei": request["max_collateral_eth_wei"],
            }

    rust_ev = make_rust_size_sweep_batch_evaluator(
        _StubBridge(),
        _build_rust_base_request(base_fee_wei=base_fee),
        base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
        gas_profile=max_profile,
    )
    ok_resp = rust_ev(WAD, MAX_FIRST_MINIPOOL_GAS_STEP, 1)
    assert ok_resp["has_optimal"] is False
    with pytest.raises(ValueError, match="extra_minipool_gas"):
        rust_ev(WAD, MAX_FIRST_MINIPOOL_GAS_STEP + 1, 1)


def test_dust_minipool_cutoff_under_true_515k_vs_old_185k_gas() -> None:
    """Prove true Osaka dual-tier gas (+51,481 1st / +44,932 2nd+) rejects dust minipools that
    Wave 44's optimistic flat 18,500 assumption would have mistakenly admitted at a loss."""
    base_fee = 1 * GWEI
    legacy_flat_profile = BatchGasProfile(
        wsteth_0d_gas=264_346,
        first_minipool_cold_overhead_gas=0,
    )
    true_profile = BatchGasProfile()

    # Case A: 1st-minipool cutoff (existing 0.60 ETH collateral + 0.030 ETH dust minipool).
    # At 12 bps spread, +0.030 ETH yields +36.0e12 wei spread:
    # - Under old flat 18,500 gas (18.5e12 wei cost): +17.5e12 wei -> admits k*=1!
    # - Under true 51,481 gas (51.481e12 wei cost): -15.481e12 wei -> cuts off at k*=0!
    dust_share = 30_000_000_000_000_000  # 0.030 ETH
    legacy_1st = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=600_000_000_000_000_000,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=[DistributableMinipool(_mp_addr(201), dust_share, dust_share, gas_cost=18_500)],
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=base_fee,
            inventory_reth_wei=WAD,
            inventory_refill_cost_bps=0,
            gas_profile=legacy_flat_profile,
        ),
        gas_profile=legacy_flat_profile,
    )
    true_1st = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=600_000_000_000_000_000,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=[DistributableMinipool(_mp_addr(201), dust_share, dust_share)],
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=base_fee,
            inventory_reth_wei=WAD,
            inventory_refill_cost_bps=0,
            gas_profile=true_profile,
        ),
        gas_profile=true_profile,
    )
    assert legacy_1st.optimal_k == 1
    assert legacy_1st.evaluations_by_k[1].extra_minipool_gas == 18_500
    assert true_1st.optimal_k == 0
    assert true_1st.selected_call_style == "packed_0d"
    assert true_1st.evaluations_by_k[1].extra_minipool_gas == 51_481
    assert true_1st.evaluations_by_k[1].marginal_net_profit_delta_wei is not None
    assert true_1st.evaluations_by_k[1].marginal_net_profit_delta_wei < 0

    # Case B: Exact cold-overhead separation! A 0.040 ETH minipool yields +48.0e12 wei at 12 bps:
    # - Standing alone as 1st minipool (51,481 gas = 51.481e12 wei): REJECTED (k*=0)!
    # - As 2nd minipool behind a 0.60 ETH anchor (44,932 marginal gas = 44.932e12 wei): ADMITTED!
    mid_share = 40_000_000_000_000_000  # 0.040 ETH -> +48.0e12 wei spread
    anchor_share = 600_000_000_000_000_000
    res_alone = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=anchor_share,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=[DistributableMinipool(_mp_addr(202), mid_share, mid_share)],
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=base_fee,
            inventory_reth_wei=2 * WAD,
            inventory_refill_cost_bps=0,
            gas_profile=true_profile,
        ),
        gas_profile=true_profile,
    )
    assert res_alone.optimal_k == 0
    assert res_alone.evaluations_by_k[1].marginal_net_profit_delta_wei is not None
    assert res_alone.evaluations_by_k[1].marginal_net_profit_delta_wei < 0

    res_second = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=[
            DistributableMinipool(_mp_addr(203), anchor_share, anchor_share),
            DistributableMinipool(_mp_addr(202), mid_share, mid_share),
        ],
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=base_fee,
            inventory_reth_wei=2 * WAD,
            inventory_refill_cost_bps=0,
            gas_profile=true_profile,
        ),
        gas_profile=true_profile,
    )
    assert res_second.optimal_k == 2
    assert res_second.selected_call_style == "packed_2d"
    assert res_second.evaluations_by_k[2].extra_minipool_gas == 96_413
    assert res_second.evaluations_by_k[2].marginal_net_profit_delta_wei is not None
    assert res_second.evaluations_by_k[2].marginal_net_profit_delta_wei > 0
    for r in (legacy_1st, true_1st, res_alone, res_second):
        assert verify_minipool_batch_schedule(r.to_dict()) is True


def test_pbs_drill_report_gas_profile_wave44_osaka_happy_paths_and_e2e() -> None:
    """Verify Wave 44 Osaka Anvil block 26,742,094 PBS drill report loads into the exact
    default dual-tier ``BatchGasProfile`` and ``44,932`` marginal gas, plus 1d-only, skipped
    atomic routes, and cold-overhead clamping."""
    # 1. Wave 44 Osaka block 26,742,094 full 0d/1d/2d report -> matches defaults bit-for-bit!
    osaka_report = _build_sealed_pbs_drill_report()
    profile, marginal_gas = gas_profile_from_pbs_drill_report(osaka_report)
    assert profile == DEFAULT_BATCH_GAS_PROFILE
    assert profile.inventory_0d_gas == 147_475
    assert profile.ekubo_0d_gas == 192_766
    assert profile.wsteth_0d_gas == 264_310
    assert profile.first_minipool_cold_overhead_gas == 6_549
    assert marginal_gas == 44_932
    assert BatchGasProfile.from_pbs_drill_report(osaka_report) == profile
    _assert_no_floats(profile.to_dict())

    # Feed loaded (profile, marginal_gas) end-to-end into schedule_minipool_burn_batch.
    mps = [
        DistributableMinipool(
            _mp_addr(300 + i),
            600_000_000_000_000_000,
            (50 - i * 5) * 10**16,
            gas_cost=marginal_gas,
        )
        for i in range(3)
    ]
    sched = schedule_minipool_burn_batch(
        block_number=26_742_106,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=1 * GWEI,
        candidates=mps,
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            block_number=26_742_106,
            base_fee_wei=1 * GWEI,
            gas_profile=profile,
        ),
        gas_profile=profile,
    )
    assert [pt.extra_minipool_gas for pt in sched.evaluations_by_k] == [0, 51_481, 96_413, 141_345]
    assert verify_minipool_batch_schedule(sched.to_dict()) is True

    # 2. 1d-only report (two_d_gas is None) -> cold_overhead=0, marginal_gas=emp_1d.
    report_1d = _build_sealed_pbs_drill_report(inv_0d=150_000, inv_1d=201_481, inv_2d=None)
    prof_1d, marg_1d = gas_profile_from_pbs_drill_report(report_1d)
    assert prof_1d.inventory_0d_gas == 150_000
    assert prof_1d.first_minipool_cold_overhead_gas == 0
    assert marg_1d == 51_481

    # 3. Skipped/omitted atomic routes retain defaults while benchmarked inventory overrides 0d.
    report_partial = _build_sealed_pbs_drill_report(
        inv_0d=148_000,
        inv_1d=199_000,
        inv_2d=243_500,
        ekubo_benchmarked=False,
        ekubo_passed=False,
        wsteth_0d=265_000,
        wsteth_1d=316_500,
    )
    prof_partial, marg_partial = gas_profile_from_pbs_drill_report(report_partial)
    assert prof_partial.inventory_0d_gas == 148_000
    assert prof_partial.ekubo_0d_gas == DEFAULT_EKUBO_0D_GAS
    assert prof_partial.wsteth_0d_gas == 265_000
    assert prof_partial.first_minipool_cold_overhead_gas == (51_000 - 44_500) == 6_500
    assert marg_partial == 44_500

    # 4. Positive emp_1d < positive marginal_2nd clamps cold_overhead to 0.
    report_clamp = _build_sealed_pbs_drill_report(
        inv_0d=147_475,
        inv_1d=192_475,  # emp_1d = 45_000
        inv_2d=238_475,  # marginal_2nd = 46_000
    )
    prof_clamp, marg_clamp = gas_profile_from_pbs_drill_report(report_clamp)
    assert prof_clamp.first_minipool_cold_overhead_gas == 0
    assert marg_clamp == 46_000


def test_pbs_drill_report_gas_profile_fail_closed_tamper_vectors() -> None:
    """Exhaustively verify fail-closed rejection of tampered or malformed PBS drill reports."""
    base = _build_sealed_pbs_drill_report()

    # Non-mapping input
    with pytest.raises(TypeError, match="mapping"):
        gas_profile_from_pbs_drill_report("not-a-dict")  # type: ignore[arg-type]

    # Float anywhere (even resealed)
    float_rep = copy.deepcopy(base)
    float_rep["minipool_gas_benchmark"]["inventory"]["zero_d_gas"] = 147_475.0
    with pytest.raises(TypeError, match="float"):
        gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(float_rep))

    # Bad schema (even resealed)
    bad_schema = copy.deepcopy(base)
    bad_schema["schema"] = "oasis.reth-dynamic-pbs-drill.v999"
    with pytest.raises(ValueError, match="schema"):
        BatchGasProfile.from_pbs_drill_report(_reseal_pbs_drill_report(bad_schema))

    # All 4 non-authority flags unlocked at root or nested inside minipool_gas_benchmark
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        root_bad = copy.deepcopy(base)
        root_bad[flag] = True
        with pytest.raises(ValueError, match=flag):
            gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(root_bad))

        nested_bad = copy.deepcopy(base)
        nested_bad["minipool_gas_benchmark"][flag] = True
        with pytest.raises(ValueError, match=flag):
            gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(nested_bad))

    # shadow_only=False (root or nested)
    shadow_bad = copy.deepcopy(base)
    shadow_bad["minipool_gas_benchmark"]["shadow_only"] = False
    with pytest.raises(ValueError, match="shadow_only"):
        gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(shadow_bad))

    # raw_signed_tx_redacted=False
    unredacted = copy.deepcopy(base)
    unredacted["raw_signed_tx_redacted"] = False
    with pytest.raises(ValueError, match="raw_signed_tx_redacted"):
        gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(unredacted))

    # all_invariants_passed=False
    failed_inv = copy.deepcopy(base)
    failed_inv["all_invariants_passed"] = False
    with pytest.raises(ValueError, match="all_invariants_passed"):
        gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(failed_inv))

    # Tampered report_sha256 or modified body without resealing
    bad_sha = copy.deepcopy(base)
    bad_sha["report_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="report_sha256 mismatch"):
        gas_profile_from_pbs_drill_report(bad_sha)

    unsealed_mod = copy.deepcopy(base)
    unsealed_mod["minipool_gas_benchmark"]["inventory"]["zero_d_gas"] = 147_476
    with pytest.raises(ValueError, match="report_sha256 mismatch"):
        gas_profile_from_pbs_drill_report(unsealed_mod)

    # Missing/disabled/failed minipool_gas_benchmark
    no_bench = copy.deepcopy(base)
    del no_bench["minipool_gas_benchmark"]
    with pytest.raises(ValueError, match="minipool_gas_benchmark"):
        gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(no_bench))

    for bench_field in ("enabled", "passed"):
        bad_bench = copy.deepcopy(base)
        bad_bench["minipool_gas_benchmark"][bench_field] = False
        with pytest.raises(ValueError, match=bench_field):
            gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(bad_bench))

    for inv_field in ("benchmarked", "passed"):
        bad_inv = copy.deepcopy(base)
        bad_inv["minipool_gas_benchmark"]["inventory"][inv_field] = False
        with pytest.raises(ValueError, match=inv_field):
            gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(bad_inv))

    # Tampered empirical_1d_increment_gas != one_d_gas - zero_d_gas
    bad_1d_inc = copy.deepcopy(base)
    bad_1d_inc["minipool_gas_benchmark"]["inventory"]["empirical_1d_increment_gas"] = 51_480
    with pytest.raises(ValueError, match="empirical_1d_increment_gas"):
        gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(bad_1d_inc))

    # Negative 1d increment (one_d_gas < zero_d_gas)
    neg_1d = _build_sealed_pbs_drill_report(inv_0d=200_000, inv_1d=190_000, inv_2d=None)
    with pytest.raises(ValueError, match="empirical_1d_increment_gas"):
        gas_profile_from_pbs_drill_report(neg_1d)

    # Tampered empirical_2d_increment_gas != two_d_gas - zero_d_gas
    bad_2d_inc = copy.deepcopy(base)
    bad_2d_inc["minipool_gas_benchmark"]["inventory"]["empirical_2d_increment_gas"] = 96_412
    with pytest.raises(ValueError, match="empirical_2d_increment_gas"):
        gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(bad_2d_inc))

    # Tampered marginal_2nd_minipool_gas != two_d_gas - one_d_gas
    bad_m2 = copy.deepcopy(base)
    bad_m2["minipool_gas_benchmark"]["inventory"]["marginal_2nd_minipool_gas"] = 44_931
    with pytest.raises(ValueError, match="marginal_2nd_minipool_gas"):
        gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(bad_m2))

    # Negative 2nd marginal increment (two_d_gas <= one_d_gas)
    neg_2d = _build_sealed_pbs_drill_report(inv_0d=147_475, inv_1d=198_956, inv_2d=198_956)
    with pytest.raises(ValueError, match="marginal_2nd_minipool_gas"):
        gas_profile_from_pbs_drill_report(neg_2d)

    # Inconsistent 2d fields when two_d_gas is None
    half_2d = _build_sealed_pbs_drill_report(inv_0d=147_475, inv_1d=198_956, inv_2d=None)
    half_2d["minipool_gas_benchmark"]["inventory"]["marginal_2nd_minipool_gas"] = 44_932
    with pytest.raises(ValueError, match="marginal_2nd_minipool_gas"):
        gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(half_2d))

    # Tampered per_minipool_avg_2d_gas
    bad_avg = copy.deepcopy(base)
    bad_avg["minipool_gas_benchmark"]["inventory"]["per_minipool_avg_2d_gas"] = 48_207
    with pytest.raises(ValueError, match="per_minipool_avg_2d_gas"):
        gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(bad_avg))

    # Step record gas_used mismatch or status != 1
    bad_step_gas = copy.deepcopy(base)
    bad_step_gas["minipool_gas_benchmark"]["inventory"]["one_d"]["gas_used"] = 198_957
    with pytest.raises(ValueError, match="gas_used"):
        gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(bad_step_gas))

    bad_step_status = copy.deepcopy(base)
    bad_step_status["minipool_gas_benchmark"]["inventory"]["two_d"]["status"] = 0
    with pytest.raises(ValueError, match="status"):
        gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(bad_step_status))

    # Atomic section benchmarked=True, passed=False or tampered 1d increment
    bad_ekubo_fail = _build_sealed_pbs_drill_report(ekubo_benchmarked=True, ekubo_passed=False)
    with pytest.raises(ValueError, match="atomic_ekubo\\.passed"):
        gas_profile_from_pbs_drill_report(bad_ekubo_fail)

    bad_ekubo_inc = copy.deepcopy(base)
    bad_ekubo_inc["minipool_gas_benchmark"]["atomic_ekubo"]["empirical_1d_increment_gas"] = 1
    with pytest.raises(ValueError, match="atomic_ekubo\\.empirical_1d_increment_gas"):
        gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(bad_ekubo_inc))

    # Bool disguised as int
    bool_gas = copy.deepcopy(base)
    bool_gas["minipool_gas_benchmark"]["inventory"]["zero_d_gas"] = True
    with pytest.raises(TypeError, match="strict int"):
        gas_profile_from_pbs_drill_report(_reseal_pbs_drill_report(bool_gas))

    # Excessively large cold overhead > MAX_PROFILE_OVERHEAD_GAS
    huge_cold = _build_sealed_pbs_drill_report(
        inv_0d=147_475,
        inv_1d=147_475 + 44_932 + MAX_PROFILE_OVERHEAD_GAS + 1,
        inv_2d=147_475 + 2 * 44_932 + MAX_PROFILE_OVERHEAD_GAS + 1,
    )
    with pytest.raises(ValueError, match="first_minipool_cold_overhead_gas"):
        gas_profile_from_pbs_drill_report(huge_cold)


def test_real_rust_bridge_dual_tier_cutoff_vs_legacy_18500(
    rust_bridge: FastpathBridge,
) -> None:
    """Real compiled Rust FFI comparison proving true Wave 45 dual-tier gas (+51,481 / +44,932)
    prunes a marginal 2nd minipool that Wave 44's flat 18,500 estimate wrongly admitted."""
    base_fee_wei = 20 * GWEI
    anchor_share = 900_000_000_000_000_000  # 0.90 ETH anchor
    # Marginal 2nd minipool (0.050 ETH): ~0.000805 ETH spread covers 18_500 * 20 Gwei
    # (0.000370 ETH) under the old model, but loses money vs true 44_932 * 20 Gwei (0.000899 ETH)!
    marginal_share = 50_000_000_000_000_000

    legacy_profile = BatchGasProfile(
        wsteth_0d_gas=264_346,
        first_minipool_cold_overhead_gas=0,
    )
    true_profile = BatchGasProfile()

    base_req = _build_rust_base_request(
        base_fee_wei=base_fee_wei,
        inventory_reth_wei=WAD,
        inventory_refill_cost_bps=2,
        collateral_epoch_id=f"block:{BLK_NUMBER}:rust-dual-vs-legacy",
    )
    legacy_res = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee_wei,
        candidates=[
            DistributableMinipool(_mp_addr(401), anchor_share, anchor_share, gas_cost=18_500),
            DistributableMinipool(_mp_addr(402), marginal_share, marginal_share, gas_cost=18_500),
        ],
        size_sweep_evaluator=make_rust_size_sweep_batch_evaluator(
            rust_bridge,
            base_req,
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
            gas_profile=legacy_profile,
        ),
        gas_profile=legacy_profile,
    )
    true_res = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee_wei,
        candidates=[
            DistributableMinipool(_mp_addr(401), anchor_share, anchor_share),
            DistributableMinipool(_mp_addr(402), marginal_share, marginal_share),
        ],
        size_sweep_evaluator=make_rust_size_sweep_batch_evaluator(
            rust_bridge,
            base_req,
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
            gas_profile=true_profile,
        ),
        gas_profile=true_profile,
    )

    assert legacy_res.has_optimal is True
    assert legacy_res.optimal_k == 2
    assert [pt.extra_minipool_gas for pt in legacy_res.evaluations_by_k] == [0, 18_500, 37_000]

    assert true_res.has_optimal is True
    assert true_res.optimal_k == 1
    assert true_res.selected_call_style == "packed_1d"
    assert [pt.extra_minipool_gas for pt in true_res.evaluations_by_k] == [0, 51_481, 96_413]
    assert true_res.evaluations_by_k[2].marginal_net_profit_delta_wei is not None
    assert true_res.evaluations_by_k[2].marginal_net_profit_delta_wei < 0
    assert verify_minipool_batch_schedule(legacy_res.to_dict()) is True
    assert verify_minipool_batch_schedule(true_res.to_dict()) is True


# ---------------------------------------------------------------------------
# 6. Wave 48 Heterogeneous 3-Class Gas Curve, Exact Subset Search & Scan Loaders
# ---------------------------------------------------------------------------


def _build_sealed_wave48_pbs_drill_report(
    *,
    inflow_kind: InflowSourceKind | None,
    inv_0d: int,
    inv_1d: int,
    inv_2d: int | None,
    ekubo_0d: int = WAVE47_EKUBO_0D_CANONICAL_GAS,
    ekubo_benchmarked: bool = True,
    wsteth_0d: int = WAVE47_WSTETH_0D_CANONICAL_GAS,
    wsteth_benchmarked: bool = True,
    extra_provenance_kinds: Sequence[str | None] = (),
) -> dict[str, Any]:
    emp_1d = inv_1d - inv_0d
    base = _build_sealed_pbs_drill_report(
        inv_0d=inv_0d,
        inv_1d=inv_1d,
        inv_2d=inv_2d,
        ekubo_0d=ekubo_0d,
        ekubo_1d=ekubo_0d + emp_1d,
        ekubo_benchmarked=ekubo_benchmarked,
        ekubo_passed=ekubo_benchmarked,
        wsteth_0d=wsteth_0d,
        wsteth_1d=wsteth_0d + emp_1d,
        wsteth_benchmarked=wsteth_benchmarked,
        wsteth_passed=wsteth_benchmarked,
    )
    prov_entries: list[dict[str, Any]] = [
        {
            "address": _mp_addr(900),
            "canonical_inflow_kind": inflow_kind,
            "is_canonical_rocket_inflow": inflow_kind is not None,
            "uses_distribute_noarg": inflow_kind in ("megapool", "node_distributor"),
        }
    ]
    if inv_2d is not None and not extra_provenance_kinds:
        prov_entries.append(
            {
                "address": _mp_addr(901),
                "canonical_inflow_kind": inflow_kind,
                "is_canonical_rocket_inflow": inflow_kind is not None,
                "uses_distribute_noarg": inflow_kind in ("megapool", "node_distributor"),
            }
        )
    for offset, extra_kind in enumerate(extra_provenance_kinds, start=1):
        prov_entries.append(
            {
                "address": _mp_addr(910 + offset),
                "canonical_inflow_kind": extra_kind,
                "is_canonical_rocket_inflow": extra_kind is not None,
                "uses_distribute_noarg": extra_kind in ("megapool", "node_distributor"),
            }
        )
    base["fork_provenance"] = {
        "chain_id": 1,
        "hardfork": "osaka",
        "fork_block_number": 26_744_310,
        "minipools_provenance": prov_entries,
    }
    return _reseal_pbs_drill_report(base)


def _build_sealed_saturn_scan_report(
    candidates: list[dict[str, Any]],
    *,
    total_override: int | None = None,
) -> dict[str, Any]:
    evidence = [
        {
            "id": 1,
            "stage": "phase0_head",
            "method": "eth_chainId",
            "status_code": 200,
            "request_sha256": sha256_hex(b"req:1"),
            "response_sha256": sha256_hex(b"resp:1"),
        }
    ]
    body: dict[str, Any] = {
        "schema": SATURN_INFLOW_SCAN_SCHEMA,
        "provenance": {
            "chain_id": 1,
            "block_number": 26_744_310,
            "block_hash": "0x" + "ab" * 32,
            "block_timestamp": 1_798_000_000,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "requests_used": 1,
            "rpc_cost_usd_micros": 0,
            "evidence_count": len(evidence),
            "evidence_digest_sha256": sha256_hex(canonical_json(evidence)),
            "scan_mode": "all",
            "megapool_gas_cost": WAVE47_MEGAPOOL_1D_GAS,
            "node_distributor_gas_cost": WAVE48_NODE_DISTRIBUTOR_1D_GAS,
        },
        "protocol_state": {
            "reth_total_collateral_wei": str(10**18),
            "reth_exchange_rate_wad": str(RATE_WAD),
            "deposit_pool_balance_wei": "0",
            "deposit_pool_excess_wei": "0",
            "total_nodes_onchain": 4_177,
            "nodes_scanned": 4_177,
        },
        "summary": {
            "total_distributable_candidates": (
                len(candidates) if total_override is None else total_override
            ),
            "total_protocol_share_eth_wei": str(
                sum(int(str(c["protocol_share_eth_wei"]), 10) for c in candidates)
            ),
        },
        "candidates": candidates,
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _build_sealed_active_minipool_scan_report(
    top_candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    evidence = [
        {
            "id": 1,
            "stage": "chain_id",
            "method": "eth_chainId",
            "status_code": 200,
            "request_sha256": sha256_hex(b"mp_req:1"),
            "response_sha256": sha256_hex(b"mp_resp:1"),
        }
    ]
    body: dict[str, Any] = {
        "schema": ACTIVE_MINIPOOL_SCAN_SCHEMA,
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "block_number": 26_744_310,
            "block_hash": "0x" + "cd" * 32,
            "block_timestamp": 1_798_000_000,
            "requests_used": 1,
            "rpc_cost_usd_micros": 0,
            "evidence_count": 1,
            "evidence_digest_sha256": sha256_hex(canonical_json(evidence)),
        },
        "network_state": {
            "total_minipools_on_chain": 20_000,
            "staking_minipools_on_chain": 15_000,
            "exchange_rate_wad": str(RATE_WAD),
        },
        "scan_summary": {
            "eligible_rewards_only_count": len(top_candidates),
        },
        "top_candidates": top_candidates,
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def test_wave48_empirical_constants_source_kinds_and_heterogeneous_batch_gas() -> None:
    """Verify exact Wave 47/48 Osaka 3-class gas constants, ``for_source_kind``, and
    ``BatchGasProfile.heterogeneous_batch_gas`` single-payment cold-overhead accounting."""
    assert INFLOW_SOURCE_KINDS == ("minipool_v3", "minipool_legacy", "megapool", "node_distributor")
    assert WAVE47_INVENTORY_0D_RAW_FALLBACK_GAS == 147_104
    assert WAVE47_EKUBO_0D_CANONICAL_GAS == 192_718
    assert WAVE47_WSTETH_0D_CANONICAL_GAS == 264_322
    assert WAVE47_V3_MINIPOOL_1D_GAS == 49_607
    assert WAVE47_V3_MINIPOOL_MARGINAL_GAS == 42_731
    assert WAVE47_V3_MINIPOOL_COLD_OVERHEAD_GAS == 6_876
    assert WAVE47_V3_MINIPOOL_MARGINAL_GAS + WAVE47_V3_MINIPOOL_COLD_OVERHEAD_GAS == 49_607
    assert WAVE47_MEGAPOOL_1D_GAS == 154_142
    assert WAVE48_MEGAPOOL_MARGINAL_GAS == 99_254
    assert WAVE48_MEGAPOOL_COLD_OVERHEAD_GAS == 54_888
    assert WAVE48_MEGAPOOL_MARGINAL_GAS + WAVE48_MEGAPOOL_COLD_OVERHEAD_GAS == 154_142
    assert WAVE48_NODE_DISTRIBUTOR_1D_GAS == 170_405
    assert WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS == 118_817
    assert WAVE48_NODE_DISTRIBUTOR_COLD_OVERHEAD_GAS == 51_588
    assert WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS + WAVE48_NODE_DISTRIBUTOR_COLD_OVERHEAD_GAS == (
        170_405
    )

    profile = BatchGasProfile.wave48_canonical_profile()
    assert profile == WAVE48_CANONICAL_BATCH_GAS_PROFILE
    assert profile.inventory_0d_gas == 147_104
    assert profile.ekubo_0d_gas == 192_718
    assert profile.wsteth_0d_gas == 264_322
    assert profile.marginal_gas_for_source_kind("minipool_v3") == 42_731
    assert profile.cold_overhead_for_source_kind("minipool_v3") == 6_876
    assert profile.first_call_gas_for_source_kind("minipool_v3") == 49_607
    assert profile.marginal_gas_for_source_kind("minipool_legacy") == 42_731
    assert profile.cold_overhead_for_source_kind("minipool_legacy") == 6_876
    assert profile.marginal_gas_for_source_kind("megapool") == 99_254
    assert profile.cold_overhead_for_source_kind("megapool") == 54_888
    assert profile.first_call_gas_for_source_kind("megapool") == 154_142
    assert profile.marginal_gas_for_source_kind("node_distributor") == 118_817
    assert profile.cold_overhead_for_source_kind("node_distributor") == 51_588
    assert profile.first_call_gas_for_source_kind("node_distributor") == 170_405
    _assert_no_floats(profile.to_dict())

    v3_a = DistributableMinipool.for_source_kind(
        _mp_addr(501), WAD, 500_000_000_000_000_000, source_kind="minipool_v3"
    )
    v3_b = DistributableMinipool.for_source_kind(
        _mp_addr(502), WAD, 400_000_000_000_000_000, source_kind="minipool_legacy"
    )
    mp_a = DistributableMinipool.for_source_kind(
        _mp_addr(503), WAD, 600_000_000_000_000_000, source_kind="megapool"
    )
    mp_b = DistributableMinipool.for_source_kind(
        _mp_addr(504), WAD, 550_000_000_000_000_000, source_kind="megapool"
    )
    nd_a = DistributableMinipool.for_source_kind(
        _mp_addr(505), WAD, 700_000_000_000_000_000, source_kind="node_distributor"
    )
    nd_b = DistributableMinipool.for_source_kind(
        _mp_addr(506), WAD, 650_000_000_000_000_000, source_kind="node_distributor"
    )
    assert v3_a.gas_cost == 42_731 and v3_a.source_kind == "minipool_v3"
    assert v3_b.gas_cost == 42_731 and v3_b.source_kind == "minipool_legacy"
    assert mp_a.gas_cost == 99_254 and mp_a.source_kind == "megapool"
    assert nd_a.gas_cost == 118_817 and nd_a.source_kind == "node_distributor"
    assert v3_a.to_dict()["source_kind"] == "minipool_v3"
    assert mp_a.to_dict()["source_kind"] == "megapool"

    # Empty batch = 0
    assert profile.heterogeneous_batch_gas(()) == 0
    # Homogeneous minipool_v3 matches minipool_batch_gas identically
    assert (
        profile.heterogeneous_batch_gas((v3_a,))
        == 49_607
        == profile.minipool_batch_gas(1, (v3_a.gas_cost,))
    )
    # minipool_v3 + minipool_legacy share first_minipool_cold_overhead_gas ONCE
    assert profile.heterogeneous_batch_gas((v3_a, v3_b)) == 42_731 + 42_731 + 6_876 == 92_338
    assert profile.heterogeneous_batch_gas((v3_a, v3_b)) == profile.minipool_batch_gas(
        2, (v3_a.gas_cost, v3_b.gas_cost)
    )
    # 1d & 2d Megapool exact Osaka measurements (154,142 -> 253,396)
    assert profile.heterogeneous_batch_gas((mp_a,)) == 154_142
    assert profile.heterogeneous_batch_gas((mp_a, mp_b)) == 154_142 + 99_254 == 253_396
    # 1d & 2d NodeDistributor exact Osaka measurements (170,405 -> 289,222)
    assert profile.heterogeneous_batch_gas((nd_a,)) == 170_405
    assert profile.heterogeneous_batch_gas((nd_a, nd_b)) == 170_405 + 118_817 == 289_222
    # 3-class mixed batch pays each class's cold overhead exactly ONCE
    assert profile.heterogeneous_batch_gas((v3_a, mp_a, nd_a)) == 49_607 + 154_142 + 170_405
    # 2 of each class pays each cold overhead ONCE + 6 marginals
    assert profile.heterogeneous_batch_gas((v3_a, v3_b, mp_a, mp_b, nd_a, nd_b)) == (
        92_338 + 253_396 + 289_222
    )

    # Validation guards
    with pytest.raises(ValueError, match="source_kind"):
        DistributableMinipool(
            _mp_addr(510),
            WAD,
            WAD,
            source_kind="smoothing_pool",  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="BatchGasProfile"):
        DistributableMinipool.for_source_kind(
            _mp_addr(510),
            WAD,
            WAD,
            source_kind="megapool",
            gas_profile={"megapool_marginal_gas": 99_254},  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="sequence"):
        profile.heterogeneous_batch_gas("bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="MAX_SCHEDULABLE_MINIPOOLS"):
        profile.heterogeneous_batch_gas(tuple(v3_a for _ in range(9)))
    with pytest.raises(TypeError, match="DistributableMinipool"):
        profile.heterogeneous_batch_gas(["bad"])  # type: ignore[list-item]


def test_batch_gas_profile_from_pbs_drill_reports_composition_and_fail_closed() -> None:
    """Compose all 3 empirical Osaka Anvil drills into one unified ``BatchGasProfile`` and
    verify fail-closed rejection on wrong/missing/mixed ``canonical_inflow_kind``."""
    v3_drill = _build_sealed_wave48_pbs_drill_report(
        inflow_kind="minipool_v3",
        inv_0d=147_104,
        inv_1d=196_711,  # +49_607
        inv_2d=239_442,  # +42_731 marginal, cold 6_876
        ekubo_0d=192_718,
        wsteth_0d=264_322,
    )
    mp_drill = _build_sealed_wave48_pbs_drill_report(
        inflow_kind="megapool",
        inv_0d=147_873,
        inv_1d=302_015,  # +154_142
        inv_2d=401_269,  # +99_254 marginal, cold 54_888
        ekubo_0d=192_750,
        wsteth_0d=264_350,
    )
    nd_drill = _build_sealed_wave48_pbs_drill_report(
        inflow_kind="node_distributor",
        inv_0d=147_873,
        inv_1d=318_278,  # +170_405
        inv_2d=437_095,  # +118_817 marginal, cold 51_588
        ekubo_0d=192_780,
        wsteth_0d=264_380,
    )

    unified = BatchGasProfile.from_pbs_drill_reports(
        minipool_report=v3_drill,
        megapool_report=mp_drill,
        node_distributor_report=nd_drill,
    )
    assert unified == BatchGasProfile.wave48_canonical_profile()

    # Partial composition: megapool 1d-only + v3 skipped ekubo falls back to megapool's ekubo 0d
    v3_skip_ek = _build_sealed_wave48_pbs_drill_report(
        inflow_kind="minipool_v3",
        inv_0d=147_104,
        inv_1d=196_711,
        inv_2d=239_442,
        ekubo_benchmarked=False,
        wsteth_0d=264_322,
    )
    mp_1d_only = _build_sealed_wave48_pbs_drill_report(
        inflow_kind="megapool",
        inv_0d=147_104,
        inv_1d=301_246,  # +154_142
        inv_2d=None,
        ekubo_0d=192_799,
    )
    partial = BatchGasProfile.from_pbs_drill_reports(
        minipool_report=v3_skip_ek,
        megapool_report=mp_1d_only,
    )
    assert partial.inventory_0d_gas == 147_104
    assert partial.ekubo_0d_gas == 192_799
    assert partial.wsteth_0d_gas == 264_322
    assert partial.megapool_marginal_gas == 154_142
    assert partial.megapool_cold_overhead_gas == 0
    # Unprovided node_distributor retains Wave 48 canonical curve
    assert partial.node_distributor_marginal_gas == 118_817
    assert partial.node_distributor_cold_overhead_gas == 51_588

    # Fail-closed rejections:
    with pytest.raises(ValueError, match="at least one"):
        BatchGasProfile.from_pbs_drill_reports()
    with pytest.raises(ValueError, match="canonical_inflow_kind"):
        BatchGasProfile.from_pbs_drill_reports(megapool_report=v3_drill)
    with pytest.raises(ValueError, match="canonical_inflow_kind"):
        BatchGasProfile.from_pbs_drill_reports(node_distributor_report=mp_drill)
    with pytest.raises(ValueError, match="canonical_inflow_kind"):
        BatchGasProfile.from_pbs_drill_reports(minipool_report=nd_drill)

    # Missing fork_provenance rejected
    no_prov = _build_sealed_pbs_drill_report()
    with pytest.raises(ValueError, match="fork_provenance"):
        BatchGasProfile.from_pbs_drill_reports(minipool_report=no_prov)

    # Mixed provenance inside a single report rejected
    mixed = _build_sealed_wave48_pbs_drill_report(
        inflow_kind="megapool",
        inv_0d=147_873,
        inv_1d=302_015,
        inv_2d=401_269,
        extra_provenance_kinds=("minipool_v3",),
    )
    with pytest.raises(ValueError, match="canonical_inflow_kind"):
        BatchGasProfile.from_pbs_drill_reports(megapool_report=mixed)

    # Non-mainnet chain_id rejected
    bad_chain = copy.deepcopy(mp_drill)
    bad_chain["fork_provenance"]["chain_id"] = 8453
    with pytest.raises(ValueError, match="chain_id"):
        BatchGasProfile.from_pbs_drill_reports(megapool_report=_reseal_pbs_drill_report(bad_chain))


def test_schedule_minipool_burn_batch_with_heterogeneous_prefix_gas() -> None:
    """Verify ``schedule_minipool_burn_batch`` uses ``heterogeneous_batch_gas`` seamlessly
    when submitted candidates span all 3 Rocket Pool inflow classes."""
    profile = BatchGasProfile.wave48_canonical_profile()
    base_fee = 500_000_000  # 0.5 Gwei
    # Ranked order by protocol_share / marginal_gas:
    # 1. v3_1 (0.50 ETH / 42_731) -> extra_gas = 49_607
    # 2. mp_1 (0.90 ETH / 99_254) -> extra_gas = 49_607 + 154_142 = 203_749
    # 3. mp_2 (0.80 ETH / 99_254) -> extra_gas = 203_749 + 99_254 = 303_003 (cold amortized!)
    # 4. nd_1 (0.90 ETH / 118_817) -> extra_gas = 303_003 + 170_405 = 473_408
    # 5. nd_2 (0.80 ETH / 118_817) -> extra_gas = 473_408 + 118_817 = 592_225 (nd cold amortized!)
    cands = [
        DistributableMinipool.for_source_kind(
            _mp_addr(601), WAD, 500_000_000_000_000_000, source_kind="minipool_v3"
        ),
        DistributableMinipool.for_source_kind(
            _mp_addr(602), WAD, 900_000_000_000_000_000, source_kind="megapool"
        ),
        DistributableMinipool.for_source_kind(
            _mp_addr(603), WAD, 800_000_000_000_000_000, source_kind="megapool"
        ),
        DistributableMinipool.for_source_kind(
            _mp_addr(604), WAD, 900_000_000_000_000_000, source_kind="node_distributor"
        ),
        DistributableMinipool.for_source_kind(
            _mp_addr(605), WAD, 800_000_000_000_000_000, source_kind="node_distributor"
        ),
    ]
    res = schedule_minipool_burn_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=list(reversed(cands)),
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=base_fee,
            max_profitable_reth_wei=5 * WAD,
            gas_profile=profile,
        ),
        gas_profile=profile,
    )
    assert [pt.extra_minipool_gas for pt in res.evaluations_by_k] == [
        0,
        49_607,
        203_749,
        303_003,
        473_408,
        592_225,
    ]
    assert verify_minipool_batch_schedule(res.to_dict()) is True


def test_schedule_heterogeneous_inflow_batch_beats_greedy_and_verifies() -> None:
    """Prove exact subset search beats greedy ETH/marginal-gas prefix selection in BOTH:
    1) Skipping a high-cold-overhead 154k Megapool for a cheaper 49.6k V3 Minipool, AND
    2) Pairing two same-class inflows (amortizing 51.6k NodeDistributor cold overhead ONCE)
       over a mixed [NodeDistributor, Megapool] greedy prefix."""
    profile = BatchGasProfile.wave48_canonical_profile()

    # Case 1: Skipping a high-cold-overhead 154k Megapool for a cheaper 49.6k V3 Minipool!
    # Existing 0.50 ETH collateral (inventory covers up to 1 rETH, 12 bps spread, 2.5 Gwei).
    # - Megapool A: 0.25 ETH share, marginal 99_254 -> marginal ratio 2.519e12 wei/gas (RANK #1!)
    #   BUT 1st-call gas is 154_142 -> marginal cost = 154_142 * 2.5 Gwei = 385.355e12 wei
    #   > spread 0.25 ETH * 12 bps = 300.0e12 wei -> LOSES -85.355e12 wei vs k=0!
    # - Minipool B: 0.105 ETH share, marginal 42_731 -> marginal ratio 2.457e12 wei/gas (RANK #2!)
    #   1st-call gas is ONLY 49_607 -> marginal cost = 49_607 * 2.5 Gwei = 124.0175e12 wei
    #   < spread 0.105 ETH * 12 bps = 126.0e12 wei -> GAINS +1.9825e12 wei over k=0!
    base_fee_1 = 2_500_000_000  # 2.5 Gwei
    mp_megapool = DistributableMinipool.for_source_kind(
        _mp_addr(701), WAD, 250_000_000_000_000_000, source_kind="megapool"
    )
    mp_v3 = DistributableMinipool.for_source_kind(
        _mp_addr(702), WAD, 105_000_000_000_000_000, source_kind="minipool_v3"
    )
    ranked_1 = rank_distributable_minipools([mp_v3, mp_megapool])
    assert [c.address for c in ranked_1] == [_mp_addr(701), _mp_addr(702)]

    ev_1 = _make_synthetic_concave_sweep_evaluator(
        base_fee_wei=base_fee_1,
        inventory_reth_wei=2 * WAD,
        inventory_refill_cost_bps=0,
        spread_bps=12,
        max_profitable_reth_wei=2 * WAD,
        gas_profile=profile,
    )
    res_1 = schedule_heterogeneous_inflow_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=500_000_000_000_000_000,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee_1,
        candidates=[mp_v3, mp_megapool],
        size_sweep_evaluator=ev_1,
        gas_profile=profile,
    )
    assert res_1.schema == HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA
    assert res_1.has_optimal is True
    assert res_1.greedy_optimal_k == 0  # Greedy prefix k=1 (Megapool) is worse than k=0!
    assert res_1.optimal_k == 1
    assert res_1.selected_addresses == (_mp_addr(702),)  # Skipped Megapool #701 for V3 #702!
    assert res_1.selected_source_kinds == ("minipool_v3",)
    assert res_1.extra_inflow_gas == 49_607
    assert res_1.skipped_higher_ranked_candidate is True
    assert res_1.exact_vs_greedy_profit_gain_wei > 0
    assert res_1.evaluations_by_k[1].subset_beats_greedy is True
    assert res_1.evaluations_by_k[1].greedy_prefix_addresses == (_mp_addr(701),)
    assert res_1.evaluations_by_k[1].greedy_prefix_extra_inflow_gas == 154_142
    assert res_1.execution_eligible is False
    assert res_1.release_permitted is False
    assert res_1.promotion_evaluated is False
    assert res_1.counts_toward_direct_5bps_gate is False
    _assert_no_floats(res_1.to_dict())
    assert verify_heterogeneous_inflow_schedule(res_1.to_dict()) is True

    # Permutation invariance: reversed input produces bit-for-bit identical schedule_sha256!
    res_1_rev = schedule_heterogeneous_inflow_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=500_000_000_000_000_000,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee_1,
        candidates=[mp_megapool, mp_v3],
        size_sweep_evaluator=ev_1,
        gas_profile=profile,
    )
    assert res_1.schedule_sha256 == res_1_rev.schedule_sha256
    assert res_1.to_dict() == res_1_rev.to_dict()

    # Case 2: Same-class cold-overhead amortization!
    # At max_minipools=2, base_fee=3 Gwei, 12 bps spread:
    # - ND1: 0.70 ETH (ratio 5.89e12 -> RANK #1)
    # - MP1: 0.50 ETH (ratio 5.04e12 -> RANK #2) -> greedy k=2 [ND1, MP1]: 1.20 ETH, gas=324_547
    # - ND2: 0.58 ETH (ratio 4.88e12 -> RANK #3) -> exact k=2 [ND1, ND2]: 1.28 ETH, gas=289_222!
    # Exact k=2 [ND1, ND2] has BOTH +0.08 ETH MORE collateral AND -35,325 LESS gas than greedy!
    base_fee_2 = 3 * GWEI
    nd_1 = DistributableMinipool.for_source_kind(
        _mp_addr(711), WAD, 700_000_000_000_000_000, source_kind="node_distributor"
    )
    mp_1 = DistributableMinipool.for_source_kind(
        _mp_addr(712), WAD, 500_000_000_000_000_000, source_kind="megapool"
    )
    nd_2 = DistributableMinipool.for_source_kind(
        _mp_addr(713), WAD, 580_000_000_000_000_000, source_kind="node_distributor"
    )
    ev_2 = _make_synthetic_concave_sweep_evaluator(
        base_fee_wei=base_fee_2,
        inventory_reth_wei=3 * WAD,
        inventory_refill_cost_bps=0,
        spread_bps=12,
        max_profitable_reth_wei=3 * WAD,
        gas_profile=profile,
    )
    res_2 = schedule_heterogeneous_inflow_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee_2,
        candidates=[nd_2, mp_1, nd_1],
        size_sweep_evaluator=ev_2,
        max_minipools=2,
        gas_profile=profile,
    )
    assert res_2.optimal_k == 2
    assert res_2.selected_addresses == (_mp_addr(711), _mp_addr(713))
    assert res_2.selected_source_kinds == ("node_distributor", "node_distributor")
    assert res_2.extra_inflow_gas == 289_222
    assert res_2.evaluations_by_k[2].greedy_prefix_addresses == (_mp_addr(711), _mp_addr(712))
    assert res_2.evaluations_by_k[2].greedy_prefix_extra_inflow_gas == 324_547
    assert res_2.evaluations_by_k[2].subset_beats_greedy is True
    assert res_2.skipped_higher_ranked_candidate is True
    assert res_2.exact_vs_greedy_profit_gain_wei > 0
    assert verify_heterogeneous_inflow_schedule(res_2.to_dict()) is True

    # Case 3: Large M=12 heterogeneous pool proves Pareto pruning keeps sweep calls lean!
    twelve_mixed = [
        DistributableMinipool.for_source_kind(
            _mp_addr(720 + i),
            2 * WAD,
            (15 + i * 3) * 10**16,
            source_kind=("minipool_v3", "megapool", "node_distributor")[i % 3],
        )
        for i in range(12)
    ]
    sweep_call_count = 0
    inner_12 = _make_synthetic_concave_sweep_evaluator(
        base_fee_wei=GWEI,
        inventory_reth_wei=5 * WAD,
        inventory_refill_cost_bps=0,
        max_profitable_reth_wei=5 * WAD,
        gas_profile=profile,
    )

    def _counting_eval(collat: int, extra_gas: int, k: int) -> Mapping[str, Any]:
        nonlocal sweep_call_count
        sweep_call_count += 1
        return inner_12(collat, extra_gas, k)

    res_12 = schedule_heterogeneous_inflow_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=GWEI,
        candidates=twelve_mixed,
        size_sweep_evaluator=_counting_eval,
        max_minipools=MAX_SCHEDULABLE_MINIPOOLS,
        max_exact_search_pool=MAX_HETEROGENEOUS_EXACT_SEARCH_POOL,
        gas_profile=profile,
    )
    assert res_12.exact_search_pool_size == 12
    assert res_12.max_k_evaluated == 8
    assert res_12.total_subsets_considered == 3_797
    assert res_12.total_pareto_subsets_evaluated < 250
    assert sweep_call_count <= res_12.total_pareto_subsets_evaluated + 9
    assert verify_heterogeneous_inflow_schedule(res_12.to_dict()) is True

    # Empty candidates / no-optimal case seals and verifies cleanly
    res_empty = schedule_heterogeneous_inflow_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=0,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee_1,
        candidates=(),
        size_sweep_evaluator=ev_1,
        gas_profile=profile,
    )
    assert res_empty.has_optimal is False
    assert res_empty.optimal_k is None
    assert res_empty.exact_vs_greedy_profit_gain_wei == 0
    assert res_empty.skipped_higher_ranked_candidate is False
    assert verify_heterogeneous_inflow_schedule(res_empty.to_dict()) is True


def test_verify_heterogeneous_inflow_schedule_tamper_matrix() -> None:
    """Exhaustively verify fail-closed rejection of tampered heterogeneous schedules."""
    profile = BatchGasProfile.wave48_canonical_profile()
    base_fee = 2_500_000_000
    cands = [
        DistributableMinipool.for_source_kind(
            _mp_addr(751), WAD, 250_000_000_000_000_000, source_kind="megapool"
        ),
        DistributableMinipool.for_source_kind(
            _mp_addr(752), WAD, 105_000_000_000_000_000, source_kind="minipool_v3"
        ),
    ]
    res = schedule_heterogeneous_inflow_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=500_000_000_000_000_000,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee,
        candidates=cands,
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            base_fee_wei=base_fee,
            inventory_reth_wei=2 * WAD,
            inventory_refill_cost_bps=0,
            spread_bps=12,
            max_profitable_reth_wei=2 * WAD,
            gas_profile=profile,
        ),
        gas_profile=profile,
    )
    sealed = res.to_dict()
    assert verify_heterogeneous_inflow_schedule(sealed) is True

    # 1. Bad sha256
    t = copy.deepcopy(sealed)
    t["schedule_sha256"] = "0" * 64
    assert verify_heterogeneous_inflow_schedule(t) is False

    # 2. Bad schema (even resealed)
    t = copy.deepcopy(sealed)
    t["schema"] = "oasis.reth-heterogeneous-inflow-schedule.v999"
    assert verify_heterogeneous_inflow_schedule(_reseal_schedule_dict(t)) is False

    # 3. Unlocked authority flags
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        t = copy.deepcopy(sealed)
        t[flag] = True
        assert verify_heterogeneous_inflow_schedule(_reseal_schedule_dict(t)) is False

    # 4. Float injection
    t = copy.deepcopy(sealed)
    t["gas_profile"]["megapool_marginal_gas"] = 99_254.0
    assert verify_heterogeneous_inflow_schedule(_reseal_schedule_dict(t)) is False

    # 5. Bool disguised as int in selected_source_kind_counts
    t = copy.deepcopy(sealed)
    t["selected_source_kind_counts"]["minipool_v3"] = True
    assert verify_heterogeneous_inflow_schedule(_reseal_schedule_dict(t)) is False

    # 6. Tampered source_kind_counts mismatch
    t = copy.deepcopy(sealed)
    t["evaluations_by_k"][1]["source_kind_counts"]["megapool"] = 1
    assert verify_heterogeneous_inflow_schedule(_reseal_schedule_dict(t)) is False

    # 7. Tampered exact_vs_greedy_profit_gain_wei
    t = copy.deepcopy(sealed)
    t["exact_vs_greedy_profit_gain_wei"] += 1
    assert verify_heterogeneous_inflow_schedule(_reseal_schedule_dict(t)) is False

    # 8. Tampered skipped_higher_ranked_candidate
    t = copy.deepcopy(sealed)
    t["skipped_higher_ranked_candidate"] = False
    assert verify_heterogeneous_inflow_schedule(_reseal_schedule_dict(t)) is False

    # 9. Tampered subset_beats_greedy
    t = copy.deepcopy(sealed)
    t["evaluations_by_k"][1]["subset_beats_greedy"] = False
    assert verify_heterogeneous_inflow_schedule(_reseal_schedule_dict(t)) is False

    # 10. Broken greedy_prefix_addresses chain
    t = copy.deepcopy(sealed)
    t["evaluations_by_k"][2]["greedy_prefix_addresses"] = [_mp_addr(752), _mp_addr(751)]
    assert verify_heterogeneous_inflow_schedule(_reseal_schedule_dict(t)) is False

    # 11. Tampered total_subsets_considered
    t = copy.deepcopy(sealed)
    t["total_subsets_considered"] += 1
    assert verify_heterogeneous_inflow_schedule(_reseal_schedule_dict(t)) is False

    # 12. Direct dataclass construction guards
    with pytest.raises(ValueError, match="selected_addresses"):
        HeterogeneousBatchEvaluationPoint(
            k=1,
            selected_addresses=(),
            selected_source_kinds=("megapool",),
            cumulative_collateral_eth_wei=WAD,
            max_burnable_reth_wei=(WAD * WAD) // RATE_WAD,
            extra_inflow_gas=154_142,
            subsets_considered=1,
            pareto_subsets_evaluated=1,
            has_optimal=False,
            optimal_burn_size_reth_wei=None,
            optimal_route_family=None,
            selected_call_style=None,
            expected_net_profit_wei=None,
            policy_max_bribe_wei=None,
            decision_sha256=None,
            capacity_exhausted=False,
            unbounded_would_exceed_capacity=False,
            greedy_prefix_addresses=(_mp_addr(751),),
            greedy_prefix_extra_inflow_gas=154_142,
            greedy_prefix_expected_net_profit_wei=None,
            subset_beats_greedy=False,
        )
    with pytest.raises(ValueError, match="execution_eligible"):
        HeterogeneousInflowScheduleResult(
            schema=HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA,
            schedule_sha256="a" * 64,
            block_number=BLK_NUMBER,
            existing_collateral_eth_wei=0,
            exchange_rate_wad=RATE_WAD,
            base_fee_wei=GWEI,
            gas_profile=profile,
            candidates_submitted=0,
            candidates_eligible=0,
            exact_search_pool_size=0,
            max_k_evaluated=0,
            total_subsets_considered=1,
            total_pareto_subsets_evaluated=1,
            has_optimal=False,
            optimal_k=None,
            selected_addresses=(),
            selected_source_kinds=(),
            selected_call_style=None,
            cumulative_collateral_eth_wei=0,
            max_burnable_reth_wei=0,
            extra_inflow_gas=0,
            optimal_burn_size_reth_wei=None,
            optimal_route_family=None,
            expected_net_profit_wei=None,
            policy_max_bribe_wei=None,
            decision_sha256=None,
            greedy_optimal_k=None,
            greedy_expected_net_profit_wei=None,
            exact_vs_greedy_profit_gain_wei=0,
            skipped_higher_ranked_candidate=False,
            evaluations_by_k=res.evaluations_by_k[:1],
            execution_eligible=True,  # type: ignore[arg-type]
        )


def test_candidates_from_saturn_and_active_minipool_scan_reports_and_fail_closed() -> None:
    """Verify fail-closed extraction from both ``oasis.reth-saturn-inflow-scan.v1`` and
    ``oasis.reth-active-minipool-scan.v1``, unified 3-class scheduling, and tamper rejection."""
    saturn_report = _build_sealed_saturn_scan_report(
        [
            {
                "address": _mp_addr(801),
                "node_address": _mp_addr(851),
                "source_kind": "megapool",
                "eth_balance_wei": str(2 * WAD),
                "distributable_balance_wei": str(WAD),
                "protocol_share_eth_wei": str(600_000_000_000_000_000),
                "gas_cost": WAVE47_MEGAPOOL_1D_GAS,
                "allowlisted": True,
            },
            {
                "address": _mp_addr(802),
                "node_address": _mp_addr(852),
                "source_kind": "node_distributor",
                "eth_balance_wei": 800_000_000_000_000_000,
                "distributable_balance_wei": 800_000_000_000_000_000,
                "protocol_share_eth_wei": 500_000_000_000_000_000,
                "gas_cost": WAVE48_NODE_DISTRIBUTOR_1D_GAS,
                "allowlisted": True,
            },
            {
                "address": _mp_addr(803),
                "node_address": _mp_addr(853),
                "source_kind": "megapool",
                "eth_balance_wei": "1000",
                "distributable_balance_wei": "1000",
                "protocol_share_eth_wei": "0",  # skipped cleanly
                "gas_cost": WAVE47_MEGAPOOL_1D_GAS,
                "allowlisted": True,
            },
        ]
    )
    saturn_cands = candidates_from_saturn_scan_report(saturn_report)
    assert len(saturn_cands) == 2
    assert saturn_cands[0].address == _mp_addr(801)
    assert saturn_cands[0].source_kind == "megapool"
    assert saturn_cands[0].eth_balance_wei == WAD
    assert saturn_cands[0].protocol_share_eth_wei == 600_000_000_000_000_000
    assert saturn_cands[0].gas_cost == WAVE48_MEGAPOOL_MARGINAL_GAS == 99_254
    assert saturn_cands[1].address == _mp_addr(802)
    assert saturn_cands[1].source_kind == "node_distributor"
    assert saturn_cands[1].gas_cost == WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS == 118_817

    active_mp_report = _build_sealed_active_minipool_scan_report(
        [
            {
                "index": 0,
                "address": _mp_addr(804),
                "eth_balance_wei": str(2 * WAD),
                "node_refund_balance_wei": str(WAD),
                "distributable_balance_wei": str(WAD),
                "protocol_share_eth_wei": str(450_000_000_000_000_000),
            },
        ]
    )
    mp_cands = candidates_from_active_minipool_scan_report(active_mp_report)
    assert len(mp_cands) == 1
    assert mp_cands[0].address == _mp_addr(804)
    assert mp_cands[0].source_kind == "minipool_v3"
    assert mp_cands[0].eth_balance_wei == WAD
    assert mp_cands[0].gas_cost == WAVE47_V3_MINIPOOL_MARGINAL_GAS == 42_731

    # Combine candidates from BOTH scanners seamlessly into a 3-class heterogeneous schedule!
    profile = BatchGasProfile.wave48_canonical_profile()
    combined = (*saturn_cands, *mp_cands)
    sched = schedule_heterogeneous_inflow_batch(
        block_number=26_744_310,
        existing_collateral_eth_wei=1,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=500_000_000,
        candidates=combined,
        size_sweep_evaluator=_make_synthetic_concave_sweep_evaluator(
            block_number=26_744_310,
            base_fee_wei=500_000_000,
            max_profitable_reth_wei=5 * WAD,
            gas_profile=profile,
        ),
        gas_profile=profile,
    )
    assert sched.has_optimal is True
    assert sched.optimal_k == 3
    assert set(sched.selected_source_kinds) == {"minipool_v3", "megapool", "node_distributor"}
    assert sched.extra_inflow_gas == 49_607 + 154_142 + 170_405
    assert verify_heterogeneous_inflow_schedule(sched.to_dict()) is True

    # Fail-closed tamper vectors for saturn scan loader:
    def _reseal(doc: dict[str, Any]) -> dict[str, Any]:
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        return {**body, "report_sha256": sha256_hex(canonical_json(body))}

    bad_sha = copy.deepcopy(saturn_report)
    bad_sha["report_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="report_sha256 mismatch"):
        candidates_from_saturn_scan_report(bad_sha)

    bad_schema = copy.deepcopy(saturn_report)
    bad_schema["schema"] = "oasis.reth-saturn-inflow-scan.v99"
    with pytest.raises(ValueError, match="schema"):
        candidates_from_saturn_scan_report(_reseal(bad_schema))

    bad_flag = copy.deepcopy(saturn_report)
    bad_flag["execution_eligible"] = True
    with pytest.raises(ValueError, match="execution_eligible"):
        candidates_from_saturn_scan_report(_reseal(bad_flag))

    bad_kind = copy.deepcopy(saturn_report)
    bad_kind["candidates"][0]["source_kind"] = "minipool_v3"
    with pytest.raises(ValueError, match="source_kind"):
        candidates_from_saturn_scan_report(_reseal(bad_kind))

    bad_dup = copy.deepcopy(saturn_report)
    bad_dup["candidates"][1]["address"] = bad_dup["candidates"][0]["address"]
    with pytest.raises(ValueError, match="duplicate"):
        candidates_from_saturn_scan_report(_reseal(bad_dup))

    bad_share = copy.deepcopy(saturn_report)
    bad_share["candidates"][0]["protocol_share_eth_wei"] = str(2 * WAD)
    with pytest.raises(ValueError, match="protocol_share_eth_wei"):
        candidates_from_saturn_scan_report(_reseal(bad_share))

    bad_rpc_cost = copy.deepcopy(saturn_report)
    bad_rpc_cost["provenance"]["rpc_cost_usd_micros"] = 1
    with pytest.raises(ValueError, match="rpc_cost_usd_micros"):
        candidates_from_saturn_scan_report(_reseal(bad_rpc_cost))

    bad_ev = copy.deepcopy(saturn_report)
    bad_ev["provenance"]["evidence_digest_sha256"] = "f" * 64
    with pytest.raises(ValueError, match="evidence_digest_sha256"):
        candidates_from_saturn_scan_report(_reseal(bad_ev))

    # Full exit-locked schema compatibility: callable candidates extract cleanly,
    # exit_locked_megapools are never admitted, and tamper fails closed.
    saturn_with_exit_locked = copy.deepcopy(saturn_report)
    for row in saturn_with_exit_locked["candidates"]:
        row["exiting_validator_count"] = 0
    saturn_with_exit_locked["summary"]["megapools_exit_locked"] = 1
    saturn_with_exit_locked["summary"]["megapool_exit_locked_distributable_eth_wei"] = str(4 * WAD)
    saturn_with_exit_locked["summary"]["megapool_exit_locked_protocol_share_eth_wei"] = str(3 * WAD)
    saturn_with_exit_locked["exit_locked_megapools"] = [
        {
            "address": _mp_addr(899),
            "node_address": _mp_addr(898),
            "source_kind": "megapool",
            "eth_balance_wei": str(4 * WAD),
            "distributable_balance_wei": str(4 * WAD),
            "protocol_share_eth_wei": str(3 * WAD),
            "refund_value_wei": "0",
            "active_validator_count": 50,
            "exiting_validator_count": 50,
            "debt_wei": "0",
            "gas_cost": WAVE47_MEGAPOOL_1D_GAS,
            "breakeven_base_fee_wei": str((3 * WAD * 100) // (10_000 * WAVE47_MEGAPOOL_1D_GAS)),
            "lock_reason": "pending_validator_exit",
        }
    ]
    extracted_locked_compat = candidates_from_saturn_scan_report(_reseal(saturn_with_exit_locked))
    assert len(extracted_locked_compat) == 2
    assert _mp_addr(899) not in {c.address for c in extracted_locked_compat}

    bad_cand_exiting = copy.deepcopy(saturn_with_exit_locked)
    bad_cand_exiting["candidates"][0]["exiting_validator_count"] = 1
    with pytest.raises(ValueError, match="exiting_validator_count"):
        candidates_from_saturn_scan_report(_reseal(bad_cand_exiting))

    bad_locked_exiting = copy.deepcopy(saturn_with_exit_locked)
    bad_locked_exiting["exit_locked_megapools"][0]["exiting_validator_count"] = 0
    with pytest.raises(ValueError, match="exiting_validator_count"):
        candidates_from_saturn_scan_report(_reseal(bad_locked_exiting))

    bad_locked_reason = copy.deepcopy(saturn_with_exit_locked)
    bad_locked_reason["exit_locked_megapools"][0]["lock_reason"] = "other"
    with pytest.raises(ValueError, match="lock_reason"):
        candidates_from_saturn_scan_report(_reseal(bad_locked_reason))

    bad_locked_collision = copy.deepcopy(saturn_with_exit_locked)
    bad_locked_collision["exit_locked_megapools"][0]["address"] = _mp_addr(801)
    with pytest.raises(ValueError, match="duplicate or colliding"):
        candidates_from_saturn_scan_report(_reseal(bad_locked_collision))

    # Fail-closed tamper vectors for active minipool scan loader:
    with pytest.raises(ValueError, match="source_kind"):
        candidates_from_active_minipool_scan_report(active_mp_report, source_kind="megapool")

    bad_mp_diff = copy.deepcopy(active_mp_report)
    bad_mp_diff["top_candidates"][0]["distributable_balance_wei"] = str(WAD + 1)
    with pytest.raises(ValueError, match="distributable_balance_wei"):
        candidates_from_active_minipool_scan_report(_reseal(bad_mp_diff))

    bad_mp_sha = copy.deepcopy(active_mp_report)
    bad_mp_sha["report_sha256"] = "1" * 64
    with pytest.raises(ValueError, match="report_sha256 mismatch"):
        candidates_from_active_minipool_scan_report(bad_mp_sha)


def test_real_rust_bridge_heterogeneous_inflow_batch_skips_megapool_for_v3(
    rust_bridge: FastpathBridge,
) -> None:
    """Real compiled Rust FFI E2E test proving exact heterogeneous subset search skips a
    greedily higher-ranked 154k Saturn-1 Megapool in favor of a cheaper 49.6k V3 Minipool."""
    profile = BatchGasProfile.wave48_canonical_profile()
    base_fee_wei = 30 * GWEI
    base_req = _build_rust_base_request(
        base_fee_wei=base_fee_wei,
        inventory_reth_wei=2 * WAD,
        inventory_refill_cost_bps=2,
        collateral_epoch_id=f"block:{BLK_NUMBER}:rust-hetero-skip-megapool",
    )
    mp_megapool = DistributableMinipool.for_source_kind(
        _mp_addr(881), WAD, 250_000_000_000_000_000, source_kind="megapool"
    )
    mp_v3 = DistributableMinipool.for_source_kind(
        _mp_addr(882), WAD, 105_000_000_000_000_000, source_kind="minipool_v3"
    )
    # Confirm greedy marginal-ratio ordering puts Megapool #881 ahead of V3 Minipool #882.
    assert [c.address for c in rank_distributable_minipools([mp_v3, mp_megapool])] == [
        _mp_addr(881),
        _mp_addr(882),
    ]

    evaluator = make_rust_size_sweep_batch_evaluator(
        rust_bridge,
        base_req,
        base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
        gas_profile=profile,
    )
    res = schedule_heterogeneous_inflow_batch(
        block_number=BLK_NUMBER,
        existing_collateral_eth_wei=600_000_000_000_000_000,
        exchange_rate_wad=RATE_WAD,
        base_fee_wei=base_fee_wei,
        candidates=[mp_v3, mp_megapool],
        size_sweep_evaluator=evaluator,
        gas_profile=profile,
    )
    assert res.has_optimal is True
    assert res.greedy_optimal_k == 0
    assert res.optimal_k == 1
    assert res.selected_addresses == (_mp_addr(882),)
    assert res.selected_source_kinds == ("minipool_v3",)
    assert res.extra_inflow_gas == 49_607
    assert res.skipped_higher_ranked_candidate is True
    assert res.exact_vs_greedy_profit_gain_wei > 0
    assert res.evaluations_by_k[1].subset_beats_greedy is True
    assert verify_heterogeneous_inflow_schedule(res.to_dict()) is True


# ---------------------------------------------------------------------------
# Wave 49 Track 2: Compiled Rust Single-FFI Heterogeneous Batch Kernel Parity
# ---------------------------------------------------------------------------


def _assert_hetero_schedule_bit_exact_parity(
    py_res: HeterogeneousInflowScheduleResult,
    rust_res: HeterogeneousInflowScheduleResult,
) -> None:
    """Assert 0-wei / bit-exact parity across every field and canonical ``schedule_sha256``."""
    assert verify_heterogeneous_inflow_schedule(py_res.to_dict()) is True
    assert verify_heterogeneous_inflow_schedule(rust_res.to_dict()) is True
    _assert_no_floats(rust_res.to_dict())

    assert rust_res.schedule_sha256 == py_res.schedule_sha256
    assert rust_res.optimal_k == py_res.optimal_k
    assert rust_res.selected_addresses == py_res.selected_addresses
    assert rust_res.selected_source_kinds == py_res.selected_source_kinds
    assert rust_res.expected_net_profit_wei == py_res.expected_net_profit_wei
    assert rust_res.optimal_burn_size_reth_wei == py_res.optimal_burn_size_reth_wei
    assert rust_res.optimal_route_family == py_res.optimal_route_family
    assert rust_res.selected_call_style == py_res.selected_call_style
    assert rust_res.policy_max_bribe_wei == py_res.policy_max_bribe_wei
    assert rust_res.decision_sha256 == py_res.decision_sha256
    assert rust_res.greedy_optimal_k == py_res.greedy_optimal_k
    assert rust_res.greedy_expected_net_profit_wei == py_res.greedy_expected_net_profit_wei
    assert rust_res.exact_vs_greedy_profit_gain_wei == py_res.exact_vs_greedy_profit_gain_wei
    assert rust_res.skipped_higher_ranked_candidate is py_res.skipped_higher_ranked_candidate
    assert rust_res.evaluations_by_k == py_res.evaluations_by_k
    assert rust_res == py_res
    assert rust_res.to_dict() == py_res.to_dict()

    assert rust_res.execution_eligible is False
    assert rust_res.release_permitted is False
    assert rust_res.promotion_evaluated is False
    assert rust_res.counts_toward_direct_5bps_gate is False


def _run_py_vs_rust_hetero_parity(
    rust_bridge: FastpathBridge,
    base_req: Mapping[str, Any],
    *,
    base_sweep_sizes_wei: Sequence[int] = BASE_SWEEP_GRID_WEI,
    existing_collateral_eth_wei: int,
    candidates: Sequence[DistributableMinipool],
    max_minipools: int = MAX_SCHEDULABLE_MINIPOOLS,
    max_subset_candidates: int = MAX_HETEROGENEOUS_EXACT_SEARCH_POOL,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    gas_profile: BatchGasProfile | None = None,
) -> tuple[HeterogeneousInflowScheduleResult, HeterogeneousInflowScheduleResult]:
    profile = BatchGasProfile.wave48_canonical_profile() if gas_profile is None else gas_profile
    evaluator = make_rust_size_sweep_batch_evaluator(
        rust_bridge,
        base_req,
        base_sweep_sizes_wei=base_sweep_sizes_wei,
        gas_profile=profile,
    )
    py_res = schedule_heterogeneous_inflow_batch(
        block_number=base_req["block_number"],
        existing_collateral_eth_wei=existing_collateral_eth_wei,
        exchange_rate_wad=base_req["exchange_rate_wad"],
        base_fee_wei=base_req["base_fee_wei"],
        candidates=candidates,
        size_sweep_evaluator=evaluator,
        max_minipools=max_minipools,
        max_exact_search_pool=max_subset_candidates,
        min_net_profit_wei=min_net_profit_wei,
        gas_profile=profile,
    )
    rust_res = schedule_heterogeneous_inflow_batch_rust(
        rust_bridge,
        base_req,
        base_sweep_sizes_wei=base_sweep_sizes_wei,
        existing_collateral_eth_wei=existing_collateral_eth_wei,
        candidates=candidates,
        max_minipools=max_minipools,
        max_subset_candidates=max_subset_candidates,
        min_net_profit_wei=min_net_profit_wei,
        gas_profile=gas_profile,
    )
    _assert_hetero_schedule_bit_exact_parity(py_res, rust_res)
    return py_res, rust_res


def test_real_rust_single_ffi_heterogeneous_batch_bit_exact_parity_matrix(
    rust_bridge: FastpathBridge,
) -> None:
    """Verify 0-wei and canonical ``schedule_sha256`` bit-exact parity between Python
    ``schedule_heterogeneous_inflow_batch`` and single-FFI Rust
    ``schedule_heterogeneous_inflow_batch_rust`` across homogeneous, 3-class heterogeneous,
    greedy-beating, capacity-exhausted, >12-candidate pool selection, lifecycle-adjusted, and
    edge-case fixtures."""
    profile = BatchGasProfile.wave48_canonical_profile()

    # 1. Homogeneous V3 + legacy minipools (k=0..5)
    base_low = _build_rust_base_request(
        base_fee_wei=OBS_BASE_FEE_WEI,
        inventory_reth_wei=4 * WAD,
        inventory_refill_cost_bps=2,
        collateral_epoch_id=f"block:{BLK_NUMBER}:parity-homogeneous",
    )
    homo_cands = [
        DistributableMinipool.for_source_kind(
            _mp_addr(901 + i),
            WAD,
            (120 + i * 35) * (WAD // 1000),
            source_kind="minipool_v3" if i % 2 == 0 else "minipool_legacy",
        )
        for i in range(5)
    ]
    _, rust_homo = _run_py_vs_rust_hetero_parity(
        rust_bridge,
        base_low,
        existing_collateral_eth_wei=150_000_000_000_000_000,
        candidates=homo_cands,
        gas_profile=profile,
    )
    assert rust_homo.has_optimal is True
    assert rust_homo.candidates_eligible == 5

    # 2. Greedy-beating 3-class (Megapool + NodeDistributor outrank V3 on marginal ETH/gas,
    #    yet exact Rust subset skips both for V3 at 30 Gwei) + permutation invariance.
    base_30g = _build_rust_base_request(
        base_fee_wei=30 * GWEI,
        inventory_reth_wei=2 * WAD,
        inventory_refill_cost_bps=2,
        collateral_epoch_id=f"block:{BLK_NUMBER}:parity-greedy-beat",
    )
    cands_beat = [
        DistributableMinipool.for_source_kind(
            _mp_addr(911), WAD, 250_000_000_000_000_000, source_kind="megapool"
        ),
        DistributableMinipool.for_source_kind(
            _mp_addr(912), WAD, 295_000_000_000_000_000, source_kind="node_distributor"
        ),
        DistributableMinipool.for_source_kind(
            _mp_addr(913), WAD, 105_000_000_000_000_000, source_kind="minipool_v3"
        ),
    ]
    _, rust_beat = _run_py_vs_rust_hetero_parity(
        rust_bridge,
        base_30g,
        existing_collateral_eth_wei=600_000_000_000_000_000,
        candidates=cands_beat,
    )
    assert rust_beat.has_optimal is True
    assert rust_beat.optimal_k == 1
    assert rust_beat.selected_addresses == (_mp_addr(913),)
    assert rust_beat.selected_source_kinds == ("minipool_v3",)
    assert rust_beat.skipped_higher_ranked_candidate is True
    assert rust_beat.exact_vs_greedy_profit_gain_wei > 0

    # Reversed candidate order produces identical schedule_sha256.
    rust_beat_rev = schedule_heterogeneous_inflow_batch_rust(
        rust_bridge,
        base_30g,
        base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
        existing_collateral_eth_wei=600_000_000_000_000_000,
        candidates=list(reversed(cands_beat)),
    )
    assert rust_beat_rev == rust_beat
    assert rust_beat_rev.schedule_sha256 == rust_beat.schedule_sha256

    # 3. 3-class mixed with pool_lifecycle_adjustments + q_cap auto-injection +
    #    base_request.min_net_profit_wei != scheduler min_net_profit_wei.
    base_lc = _build_rust_base_request(
        base_fee_wei=5 * GWEI,
        inventory_reth_wei=3 * WAD,
        inventory_refill_cost_bps=3,
        min_net_profit_wei=100,
        collateral_epoch_id=f"block:{BLK_NUMBER}:parity-lifecycle",
        pool_lifecycle_adjustments={
            "light_inventory": {
                "win_prob_bps": 9_400,
                "revert_prob_bps": 150,
                "revert_gas_used": 75_000,
                "opportunity_cost_wei": 250_000_000_000,
            },
            EKUBO_ETH_RETH_POOL_ID: {
                "win_prob_bps": 9_700,
                "revert_prob_bps": 50,
                "opportunity_cost_wei": 50_000_000_000,
            },
        },
    )
    mixed_6 = [
        DistributableMinipool.for_source_kind(
            _mp_addr(921), WAD, 160_000_000_000_000_000, source_kind="minipool_v3"
        ),
        DistributableMinipool.for_source_kind(
            _mp_addr(922), WAD, 140_000_000_000_000_000, source_kind="minipool_legacy"
        ),
        DistributableMinipool.for_source_kind(
            _mp_addr(923), 2 * WAD, 390_000_000_000_000_000, source_kind="megapool"
        ),
        DistributableMinipool.for_source_kind(
            _mp_addr(924), 2 * WAD, 360_000_000_000_000_000, source_kind="megapool"
        ),
        DistributableMinipool.for_source_kind(
            _mp_addr(925), 2 * WAD, 430_000_000_000_000_000, source_kind="node_distributor"
        ),
        DistributableMinipool.for_source_kind(
            _mp_addr(926),
            2 * WAD,
            400_000_000_000_000_000,
            source_kind="node_distributor",
            allowlisted=False,
        ),
        DistributableMinipool.for_source_kind(
            _mp_addr(927), WAD, 0, source_kind="minipool_v3", allowlisted=True
        ),
    ]
    _, rust_mixed = _run_py_vs_rust_hetero_parity(
        rust_bridge,
        base_lc,
        existing_collateral_eth_wei=333_333_333_333_333_333,
        candidates=mixed_6,
        min_net_profit_wei=10_000,
        gas_profile=profile,
    )
    assert rust_mixed.candidates_submitted == 7
    assert rust_mixed.candidates_eligible == 5

    # 4. Capacity-exhausted (0 existing collateral + no eligible candidates) + empty candidates
    _, rust_exh = _run_py_vs_rust_hetero_parity(
        rust_bridge,
        base_low,
        existing_collateral_eth_wei=0,
        candidates=[
            DistributableMinipool.for_source_kind(_mp_addr(931), WAD, 0, source_kind="minipool_v3"),
            DistributableMinipool.for_source_kind(
                _mp_addr(932), WAD, WAD, source_kind="megapool", allowlisted=False
            ),
        ],
    )
    assert rust_exh.has_optimal is False
    assert rust_exh.evaluations_by_k[0].capacity_exhausted is True

    _, rust_empty = _run_py_vs_rust_hetero_parity(
        rust_bridge,
        base_low,
        existing_collateral_eth_wei=500_000_000_000_000_000,
        candidates=[],
    )
    assert rust_empty.candidates_submitted == 0
    assert rust_empty.max_k_evaluated == 0

    # 5. Edge cases: max_minipools=0, max_subset_candidates=0,
    #    max_subset_candidates < max_minipools, >12 candidates (15 mixed -> effective
    #    first-call ratio pool selection), and high min_net_profit_wei floor.
    _run_py_vs_rust_hetero_parity(
        rust_bridge,
        base_low,
        existing_collateral_eth_wei=500_000_000_000_000_000,
        candidates=mixed_6,
        max_minipools=0,
    )
    _run_py_vs_rust_hetero_parity(
        rust_bridge,
        base_30g,
        existing_collateral_eth_wei=600_000_000_000_000_000,
        candidates=cands_beat,
        max_minipools=3,
        max_subset_candidates=0,
    )
    _run_py_vs_rust_hetero_parity(
        rust_bridge,
        base_low,
        existing_collateral_eth_wei=200_000_000_000_000_000,
        candidates=mixed_6,
        max_minipools=5,
        max_subset_candidates=3,
    )

    cands_15: list[DistributableMinipool] = []
    for idx in range(15):
        kind: InflowSourceKind
        if idx % 3 == 0:
            kind = "megapool"
            share_milli = 310 + idx * 10
        elif idx % 3 == 1:
            kind = "node_distributor"
            share_milli = 360 + idx * 10
        else:
            kind = "minipool_v3"
            share_milli = 115 + idx * 5
        cands_15.append(
            DistributableMinipool.for_source_kind(
                _mp_addr(940 + idx),
                2 * WAD,
                share_milli * (WAD // 1000),
                source_kind=kind,
            )
        )
    _, rust_15 = _run_py_vs_rust_hetero_parity(
        rust_bridge,
        base_lc,
        existing_collateral_eth_wei=100_000_000_000_000_000,
        candidates=cands_15,
        max_minipools=4,
        max_subset_candidates=12,
    )
    assert rust_15.candidates_submitted == 15
    assert rust_15.candidates_eligible == 15
    assert rust_15.exact_search_pool_size == 12

    _, rust_high_floor = _run_py_vs_rust_hetero_parity(
        rust_bridge,
        base_low,
        existing_collateral_eth_wei=500_000_000_000_000_000,
        candidates=cands_beat,
        min_net_profit_wei=10 * WAD,
    )
    assert rust_high_floor.has_optimal is False
    assert rust_high_floor.optimal_k is None


def test_real_rust_single_ffi_heterogeneous_batch_12_candidate_k0_to_k8_parity_and_speedup(
    rust_bridge: FastpathBridge,
) -> None:
    """Full 12-candidate 3-class ``k = 0..8`` (3,797 subsets, Pareto-pruned) bit-exact parity
    and single-FFI Rust latency speedup benchmark vs multi-FFI Python loop."""
    profile = BatchGasProfile.wave48_canonical_profile()
    base_req = _build_rust_base_request(
        base_fee_wei=10 * GWEI,
        inventory_reth_wei=4 * WAD,
        inventory_refill_cost_bps=2,
        collateral_epoch_id=f"block:{BLK_NUMBER}:parity-12cand-k0-k8",
    )
    cands_12: list[DistributableMinipool] = []
    for i in range(12):
        kind: InflowSourceKind
        if i % 3 == 0:
            kind = "minipool_v3"
            share_milli = 120 + i * 15
        elif i % 3 == 1:
            kind = "megapool"
            share_milli = 280 + i * 20
        else:
            kind = "node_distributor"
            share_milli = 320 + i * 18
        cands_12.append(
            DistributableMinipool.for_source_kind(
                _mp_addr(960 + i),
                2 * WAD,
                share_milli * (WAD // 1000),
                source_kind=kind,
            )
        )

    py_res, rust_res = _run_py_vs_rust_hetero_parity(
        rust_bridge,
        base_req,
        existing_collateral_eth_wei=200_000_000_000_000_000,
        candidates=cands_12,
        max_minipools=8,
        max_subset_candidates=12,
        gas_profile=profile,
    )
    assert rust_res.total_subsets_considered == 3_797
    assert rust_res.total_pareto_subsets_evaluated < 500
    assert rust_res.schedule_sha256 == py_res.schedule_sha256

    # Direct bridge wire check verifies schema, subsets_pruned_by_dominance, and locked flags.
    direct_wire = rust_bridge.schedule_reth_heterogeneous_batch(
        {
            "base_request": base_req,
            "base_sweep_sizes_reth_wei": list(BASE_SWEEP_GRID_WEI),
            "existing_collateral_eth_wei": 200_000_000_000_000_000,
            "candidates": [c.to_dict() for c in cands_12],
            "gas_profile": profile.to_dict(),
            "max_minipools": 8,
            "max_subset_candidates": 12,
            "min_net_profit_wei": DEFAULT_MIN_NET_PROFIT_WEI,
        }
    )
    assert direct_wire["schema"] == RUST_HETEROGENEOUS_BATCH_SCHEMA
    assert direct_wire["schedule_schema"] == HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA
    assert direct_wire["schedule_sha256"] == rust_res.schedule_sha256
    assert direct_wire["subsets_pruned_by_dominance"] == (
        direct_wire["total_subsets_considered"] - direct_wire["total_pareto_subsets_evaluated"]
    )
    assert direct_wire["subsets_pruned_by_dominance"] > 3_000
    assert direct_wire["execution_eligible"] is False
    assert direct_wire["release_permitted"] is False
    assert direct_wire["promotion_evaluated"] is False
    assert direct_wire["counts_toward_direct_5bps_gate"] is False
    _assert_no_floats(direct_wire)

    # Latency benchmark: single-FFI Rust vs multi-FFI Python loop (5 measured runs).
    evaluator = make_rust_size_sweep_batch_evaluator(
        rust_bridge,
        base_req,
        base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
        gas_profile=profile,
    )
    py_times_ns: list[int] = []
    rust_times_ns: list[int] = []
    for _ in range(5):
        t0 = time.perf_counter_ns()
        schedule_heterogeneous_inflow_batch(
            block_number=BLK_NUMBER,
            existing_collateral_eth_wei=200_000_000_000_000_000,
            exchange_rate_wad=RATE_WAD,
            base_fee_wei=10 * GWEI,
            candidates=cands_12,
            size_sweep_evaluator=evaluator,
            max_minipools=8,
            max_exact_search_pool=12,
            gas_profile=profile,
        )
        py_times_ns.append(time.perf_counter_ns() - t0)

        t1 = time.perf_counter_ns()
        schedule_heterogeneous_inflow_batch_rust(
            rust_bridge,
            base_req,
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
            existing_collateral_eth_wei=200_000_000_000_000_000,
            candidates=cands_12,
            max_minipools=8,
            max_subset_candidates=12,
            gas_profile=profile,
        )
        rust_times_ns.append(time.perf_counter_ns() - t1)

    py_med_ms = statistics.median(py_times_ns) / 1_000_000
    rust_med_ms = statistics.median(rust_times_ns) / 1_000_000
    assert rust_med_ms < py_med_ms, (
        f"single-FFI Rust ({rust_med_ms:.3f} ms) should beat multi-FFI Python ({py_med_ms:.3f} ms)"
    )
    assert rust_med_ms < 250.0, f"12-cand k=0..8 Rust median {rust_med_ms:.3f} ms exceeded budget"


def test_rust_heterogeneous_batch_bridge_and_scheduler_fail_closed(
    rust_bridge: FastpathBridge,
) -> None:
    """Verify strict fail-closed validation on both FastpathBridge and
    ``schedule_heterogeneous_inflow_batch_rust`` (floats, unknown fields, duplicates,
    zero addresses, out-of-range caps, and tampered responses)."""
    profile = BatchGasProfile.wave48_canonical_profile()
    base_req = _build_rust_base_request(
        base_fee_wei=OBS_BASE_FEE_WEI,
        inventory_reth_wei=WAD,
        collateral_epoch_id=f"block:{BLK_NUMBER}:fail-closed",
    )
    valid_wire: dict[str, Any] = {
        "base_request": base_req,
        "base_sweep_sizes_reth_wei": list(BASE_SWEEP_GRID_WEI),
        "existing_collateral_eth_wei": 500_000_000_000_000_000,
        "candidates": [
            DistributableMinipool.for_source_kind(
                _mp_addr(991), WAD, 200_000_000_000_000_000, source_kind="minipool_v3"
            ).to_dict()
        ],
        "gas_profile": profile.to_dict(),
        "max_minipools": 8,
        "max_subset_candidates": 12,
        "min_net_profit_wei": 1,
    }

    # Bridge-level rejections:
    with pytest.raises(TypeError, match="mapping"):
        rust_bridge.schedule_reth_heterogeneous_batch("bad")  # type: ignore[arg-type]

    for bad_key in ("compact_wire", "rogue_field"):
        bad_req = copy.deepcopy(valid_wire)
        bad_req[bad_key] = True if bad_key == "compact_wire" else 1
        with pytest.raises(FastpathCallError):
            rust_bridge.schedule_reth_heterogeneous_batch(bad_req)

    bad_base_cw = copy.deepcopy(valid_wire)
    bad_base_cw["base_request"]["compact_wire"] = True
    with pytest.raises(FastpathCallError, match="compact_wire"):
        rust_bridge.schedule_reth_heterogeneous_batch(bad_base_cw)

    bad_wst_cw = copy.deepcopy(valid_wire)
    bad_wst_cw["base_request"]["wsteth_two_hop"]["compact_wire"] = True
    with pytest.raises(FastpathCallError, match="compact_wire"):
        rust_bridge.schedule_reth_heterogeneous_batch(bad_wst_cw)

    bad_float = copy.deepcopy(valid_wire)
    bad_float["existing_collateral_eth_wei"] = 1.5
    with pytest.raises(TypeError, match="float"):
        rust_bridge.schedule_reth_heterogeneous_batch(bad_float)

    bad_zero = copy.deepcopy(valid_wire)
    bad_zero["candidates"][0]["address"] = ZERO_ADDRESS
    with pytest.raises(FastpathCallError, match="zero address"):
        rust_bridge.schedule_reth_heterogeneous_batch(bad_zero)

    bad_dup = copy.deepcopy(valid_wire)
    bad_dup["candidates"].append(
        {**valid_wire["candidates"][0], "address": _mp_addr(991).upper().replace("0X", "0x")}
    )
    with pytest.raises(FastpathCallError, match="duplicate"):
        rust_bridge.schedule_reth_heterogeneous_batch(bad_dup)

    bad_kind = copy.deepcopy(valid_wire)
    bad_kind["candidates"][0]["source_kind"] = "smoothing_pool"
    with pytest.raises(FastpathCallError):
        rust_bridge.schedule_reth_heterogeneous_batch(bad_kind)

    bad_k = copy.deepcopy(valid_wire)
    bad_k["max_minipools"] = 9
    with pytest.raises(FastpathCallError):
        rust_bridge.schedule_reth_heterogeneous_batch(bad_k)

    bad_m = copy.deepcopy(valid_wire)
    bad_m["max_subset_candidates"] = 13
    with pytest.raises(FastpathCallError):
        rust_bridge.schedule_reth_heterogeneous_batch(bad_m)

    # Scheduler wrapper fail-closed on tampered bridge responses:
    good_resp = rust_bridge.schedule_reth_heterogeneous_batch(valid_wire)

    class _TamperBridge:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def schedule_reth_heterogeneous_batch(self, request: Mapping[str, Any]) -> dict[str, Any]:
            return copy.deepcopy(self._payload)

    cand = DistributableMinipool.for_source_kind(
        _mp_addr(991), WAD, 200_000_000_000_000_000, source_kind="minipool_v3"
    )
    # 1. Tampered schedule_sha256 rejected fail-closed
    bad_sha_resp = copy.deepcopy(good_resp)
    bad_sha_resp["schedule_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="schedule_sha256"):
        schedule_heterogeneous_inflow_batch_rust(
            _TamperBridge(bad_sha_resp),
            base_req,
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
            existing_collateral_eth_wei=500_000_000_000_000_000,
            candidates=[cand],
            gas_profile=profile,
        )

    # 2. Unlocked authority flag rejected fail-closed
    bad_flag_resp = copy.deepcopy(good_resp)
    bad_flag_resp["execution_eligible"] = True
    with pytest.raises(ValueError, match="execution_eligible"):
        schedule_heterogeneous_inflow_batch_rust(
            _TamperBridge(bad_flag_resp),
            base_req,
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
            existing_collateral_eth_wei=500_000_000_000_000_000,
            candidates=[cand],
            gas_profile=profile,
        )

    # 3. Wrong schema rejected fail-closed
    bad_schema_resp = copy.deepcopy(good_resp)
    bad_schema_resp["schema"] = "oasis.rust-reth-heterogeneous-batch.v99"
    with pytest.raises(ValueError, match="schema"):
        schedule_heterogeneous_inflow_batch_rust(
            _TamperBridge(bad_schema_resp),
            base_req,
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
            existing_collateral_eth_wei=500_000_000_000_000_000,
            candidates=[cand],
            gas_profile=profile,
        )

    # 4. Duplicate candidate rejected before FFI call
    with pytest.raises(ValueError, match="duplicate"):
        schedule_heterogeneous_inflow_batch_rust(
            rust_bridge,
            base_req,
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
            existing_collateral_eth_wei=500_000_000_000_000_000,
            candidates=[cand, cand],
            gas_profile=profile,
        )


# ---------------------------------------------------------------------------
# Wave 50 Track 2: Pre-Parsed & Size-Cached Rust Hot-Path Parity & Benchmarks
# ---------------------------------------------------------------------------


def _make_wave50_hetero_candidates(
    count: int, *, addr_offset: int = 960
) -> list[DistributableMinipool]:
    """Build deterministic 3-class heterogeneous candidates matching the Wave 49/50 benchmark."""
    cands: list[DistributableMinipool] = []
    for i in range(count):
        kind: InflowSourceKind
        if i % 3 == 0:
            kind = "minipool_v3"
            share_milli = 120 + i * 15
        elif i % 3 == 1:
            kind = "megapool"
            share_milli = 280 + i * 20
        else:
            kind = "node_distributor"
            share_milli = 320 + i * 18
        cands.append(
            DistributableMinipool.for_source_kind(
                _mp_addr(addr_offset + i),
                2 * WAD,
                share_milli * (WAD // 1000),
                source_kind=kind,
            )
        )
    return cands


def test_wave50_rust_preparsed_batch_qcap_and_lifecycle_bit_exact_parity(
    rust_bridge: FastpathBridge,
) -> None:
    """Prove 100% bit-exact ``schedule_sha256`` and 0-wei parity between Python
    ``schedule_heterogeneous_inflow_batch`` and accelerated pre-parsed/size-cached Rust
    ``schedule_heterogeneous_inflow_batch_rust`` across repeated distinct ``q_cap`` injections
    and non-trivial ``pool_lifecycle_adjustments`` (``win_prob_bps < 10000``,
    ``revert_prob_bps > 0``, explicit & fallback ``revert_gas_used``, and non-zero
    ``opportunity_cost_wei`` across all three route families)."""
    profile = BatchGasProfile.wave48_canonical_profile()
    cands_9 = _make_wave50_hetero_candidates(9, addr_offset=1400)

    lifecycle_cases: list[tuple[str, dict[str, dict[str, int]] | None]] = [
        ("no_lifecycle", None),
        (
            "all_three_families_revert_and_win_prob",
            {
                "light_inventory": {
                    "win_prob_bps": 9_150,
                    "revert_prob_bps": 225,
                    "revert_gas_used": 72_500,
                    "opportunity_cost_wei": 180_000_000_000,
                },
                EKUBO_ETH_RETH_POOL_ID: {
                    "win_prob_bps": 9_550,
                    "revert_prob_bps": 120,
                    # Omit revert_gas_used to exercise fallback to route gas_used.
                    "opportunity_cost_wei": 95_000_000_000,
                },
                q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: {
                    "win_prob_bps": 8_750,
                    "revert_prob_bps": 350,
                    "revert_gas_used": 115_000,
                    "opportunity_cost_wei": 420_000_000_000,
                },
            },
        ),
        (
            "heavy_inventory_penalty_forces_dex_switch",
            {
                "light_inventory": {
                    "win_prob_bps": 7_500,
                    "revert_prob_bps": 800,
                    "revert_gas_used": 90_000,
                    "opportunity_cost_wei": 2_500_000_000_000_000,
                },
                EKUBO_ETH_RETH_POOL_ID: {
                    "win_prob_bps": 9_800,
                    "revert_prob_bps": 40,
                    "revert_gas_used": 85_000,
                    "opportunity_cost_wei": 40_000_000_000,
                },
            },
        ),
    ]

    # Distinct existing collateral values exercising different q_cap injection points across k=0..6.
    collateral_points = (
        177_777_777_777_777_777,
        412_345_678_901_234_567,
        1_123_456_789_012_345_678,
    )

    seen_shas: set[str] = set()
    for label, lc in lifecycle_cases:
        base_req = _build_rust_base_request(
            base_fee_wei=12 * GWEI,
            inventory_reth_wei=4 * WAD,
            inventory_refill_cost_bps=3,
            min_net_profit_wei=500,
            collateral_epoch_id=f"block:{BLK_NUMBER}:wave50-{label}",
            pool_lifecycle_adjustments=lc,
        )
        for existing_collat in collateral_points:
            py_res, rust_res = _run_py_vs_rust_hetero_parity(
                rust_bridge,
                base_req,
                existing_collateral_eth_wei=existing_collat,
                candidates=cands_9,
                max_minipools=6,
                max_subset_candidates=12,
                min_net_profit_wei=2_500,
                gas_profile=profile,
            )
            assert rust_res.schedule_sha256 == py_res.schedule_sha256
            seen_shas.add(rust_res.schedule_sha256)

            # Reversed candidate order produces bit-exact schedule_sha256.
            rust_rev = schedule_heterogeneous_inflow_batch_rust(
                rust_bridge,
                base_req,
                base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
                existing_collateral_eth_wei=existing_collat,
                candidates=list(reversed(cands_9)),
                max_minipools=6,
                max_subset_candidates=12,
                min_net_profit_wei=2_500,
                gas_profile=profile,
            )
            assert rust_rev == rust_res
            assert rust_rev.schedule_sha256 == rust_res.schedule_sha256

    assert len(seen_shas) == len(lifecycle_cases) * len(collateral_points)


def test_wave50_rust_preparsed_batch_3_6_12_cand_parity_and_latency_regression(
    rust_bridge: FastpathBridge,
) -> None:
    """Verify bit-exact parity and median latency speedup across ``3cand_k3``, ``6cand_k6``,
    and ``12cand_k8`` for the Wave 50 pre-parsed, size-cached Rust batch kernel."""
    profile = BatchGasProfile.wave48_canonical_profile()
    base_req = _build_rust_base_request(
        base_fee_wei=10 * GWEI,
        inventory_reth_wei=4 * WAD,
        inventory_refill_cost_bps=2,
        collateral_epoch_id=f"block:{BLK_NUMBER}:wave50-bench",
    )

    benchmarks: dict[str, tuple[float, float]] = {}
    for label, n_cands, max_k in (("3cand_k3", 3, 3), ("6cand_k6", 6, 6), ("12cand_k8", 12, 8)):
        cands = _make_wave50_hetero_candidates(n_cands, addr_offset=960)
        py_res, rust_res = _run_py_vs_rust_hetero_parity(
            rust_bridge,
            base_req,
            existing_collateral_eth_wei=200_000_000_000_000_000,
            candidates=cands,
            max_minipools=max_k,
            max_subset_candidates=12,
            gas_profile=profile,
        )
        assert rust_res.schedule_sha256 == py_res.schedule_sha256

        evaluator = make_rust_size_sweep_batch_evaluator(
            rust_bridge,
            base_req,
            base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
            gas_profile=profile,
        )
        py_times_ns: list[int] = []
        rust_times_ns: list[int] = []
        for _ in range(5):
            t0 = time.perf_counter_ns()
            schedule_heterogeneous_inflow_batch(
                block_number=BLK_NUMBER,
                existing_collateral_eth_wei=200_000_000_000_000_000,
                exchange_rate_wad=RATE_WAD,
                base_fee_wei=10 * GWEI,
                candidates=cands,
                size_sweep_evaluator=evaluator,
                max_minipools=max_k,
                max_exact_search_pool=12,
                gas_profile=profile,
            )
            py_times_ns.append(time.perf_counter_ns() - t0)

            t1 = time.perf_counter_ns()
            schedule_heterogeneous_inflow_batch_rust(
                rust_bridge,
                base_req,
                base_sweep_sizes_wei=BASE_SWEEP_GRID_WEI,
                existing_collateral_eth_wei=200_000_000_000_000_000,
                candidates=cands,
                max_minipools=max_k,
                max_subset_candidates=12,
                gas_profile=profile,
            )
            rust_times_ns.append(time.perf_counter_ns() - t1)

        py_med_ms = statistics.median(py_times_ns) / 1_000_000
        rust_med_ms = statistics.median(rust_times_ns) / 1_000_000
        benchmarks[label] = (py_med_ms, rust_med_ms)
        assert rust_med_ms < py_med_ms, (
            f"{label}: Rust ({rust_med_ms:.3f} ms) should beat Python ({py_med_ms:.3f} ms)"
        )

    assert benchmarks["12cand_k8"][1] < 100.0, (
        f"12cand_k8 Rust wrapper median {benchmarks['12cand_k8'][1]:.3f} ms exceeded test budget"
    )
