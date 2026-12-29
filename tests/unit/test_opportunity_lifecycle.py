"""Unit and offline CLI tests for pure-integer opportunity lifecycle & decay modeling.

All fixtures and shadow reports are 100% synthetic: zero network calls, zero RPC requests,
zero private keys, and zero floating-point arithmetic anywhere.
"""

import copy
import json
from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.bridge import FastpathBridge, FastpathUnavailableError
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_VENUE
from oasis_agent.fastpath.opportunity_lifecycle import (
    BPS_DENOM,
    LIFECYCLE_MODEL_SCHEMA,
    SCHEDULING_TIERS,
    WAD,
    PoolBlockObservation,
    apply_lifecycle_to_candidate,
    calibrate_pool_lifecycle,
    verify_lifecycle_model_seal,
)
from oasis_agent.fastpath.reth_burn_arbiter import (
    DEFAULT_DIRECT_EKUBO_GAS,
    DEFAULT_WSTETH_TWO_HOP_GAS,
    RethBurnRouteCandidate,
    arbitrate_reth_burn_routes,
    verify_decision_seal,
)
from oasis_agent.fastpath.reth_shadow_monitor import SHADOW_REPORT_SCHEMA as DIRECT_SHADOW_SCHEMA
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.fastpath.reth_wsteth_quoter import (
    EKUBO_ETH_WSTETH_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import analyze_opportunity_lifecycle as cli

PROBE_RETH_WEI = 100_000_000_000_000_000  # 0.1 rETH
EXCHANGE_RATE_WAD = 1_160_000_000_000_000_000  # 1.160 ETH / rETH
ETH_REDEEMED_WEI = (PROBE_RETH_WEI * EXCHANGE_RATE_WAD) // WAD  # 0.116 ETH
BASE_FEE_WEI = 100_000_000  # 0.1 Gwei
BLOCK_BASE = 26_760_000


def _bhash(block_number: int) -> str:
    return f"0x{block_number:064x}"


def _assert_no_floats(value: object, path: str = "$") -> None:
    """Recursively verify ZERO floats exist anywhere in a model or CLI output."""
    assert type(value) is not float, f"unexpected float at {path}: {value!r}"
    if isinstance(value, dict):
        for k, v in value.items():
            assert type(k) is not float, f"unexpected float key at {path}: {k!r}"
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _assert_authority_locked(payload: dict[str, Any]) -> None:
    assert payload["execution_eligible"] is False
    assert payload["release_permitted"] is False
    assert payload["promotion_evaluated"] is False
    assert payload["counts_toward_direct_5bps_gate"] is False


def _seal_ladder(ladder: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in ladder.items() if k != "ladder_sha256"}
    return {**body, "ladder_sha256": sha256_hex(canonical_json(body))}


def _build_direct_shadow(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    return build_shadow_report(
        {
            "schema": DIRECT_SHADOW_SCHEMA,
            "chain_id": 1,
            "source": "https://example.invalid/direct",
            "source_alias": "direct_fixture",
            "stop_reason": "max_blocks_reached",
            "fault": None,
            "requests_used": len(blocks) * 2,
            "request_cap": len(blocks) * 2 + 10,
            "polls_made": len(blocks),
            "rpc_cost_usd": "0",
            "blocks": blocks,
            "evidence": [],
            "execution_eligible": False,
            "release_permitted": False,
        }
    )


def _build_wsteth_shadow(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": cli.WSTETH_SHADOW_SCHEMA,
        "chain_id": 1,
        "source": "https://example.invalid/wsteth",
        "source_alias": "wsteth_fixture",
        "stop_reason": "max_blocks_reached",
        "fault": None,
        "requests_used": len(blocks) * 2,
        "request_cap": len(blocks) * 2 + 10,
        "polls_made": len(blocks),
        "rpc_cost_usd": "0",
        "blocks": blocks,
        "evidence": [],
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _build_joint_shadow(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": cli.JOINT_SHADOW_SCHEMA,
        "chain_id": 1,
        "source": "https://example.invalid/joint",
        "source_alias": "joint_arbiter_fixture",
        "stop_reason": "max_blocks_reached",
        "fault": None,
        "requests_used": len(blocks) * 2,
        "request_cap": len(blocks) * 2 + 10,
        "polls_made": len(blocks),
        "rpc_cost_usd": "0",
        "blocks": blocks,
        "evidence": [],
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _make_direct_block(
    block_number: int,
    *,
    ekubo_eth_in_wei: int,
    univ4_eth_in_wei: int,
    ekubo_liq: int = 50_000_000_000_000_000_000_000,
    univ4_liq: int = 25_000_000_000_000_000_000_000,
    base_fee_wei: int = BASE_FEE_WEI,
    burn_observed: bool = False,
    split_eth_in_wei: int | None = None,
) -> dict[str, Any]:
    quotes = [
        {
            "pool_id": EKUBO_ETH_RETH_POOL_ID,
            "venue": EKUBO_ETH_RETH_VENUE,
            "reth_out_wei": str(PROBE_RETH_WEI),
            "eth_in_wei": str(ekubo_eth_in_wei),
            "status": "quoted",
        },
        {
            "pool_id": UNIV4_C1ACF514_POOL_ID,
            "venue": "univ4_eth_reth_c1acf514",
            "reth_out_wei": str(PROBE_RETH_WEI),
            "eth_in_wei": str(univ4_eth_in_wei),
            "status": "quoted",
        },
        {
            "pool_id": UNIV4_E8CD99D0_POOL_ID,
            "venue": "univ4_eth_reth_e8cd99d0",
            "reth_out_wei": str(PROBE_RETH_WEI),
            "eth_in_wei": None,
            "status": "active_tick_boundary",
        },
    ]
    ladder = _seal_ladder(
        {
            "schema": "reth_direct_multitick_ladder.v1",
            "probe_size_reth_wei": str(PROBE_RETH_WEI),
            "levels": [{"reth_out_wei": str(PROBE_RETH_WEI), "quotes": quotes}],
            "curves": {},
        }
    )
    split_ladder: list[dict[str, Any]] = []
    if split_eth_in_wei is not None:
        split_ladder.append(
            {
                "total_reth_out_wei": str(PROBE_RETH_WEI),
                "total_eth_in_wei": str(split_eth_in_wei),
                "is_split": True,
                "feasible": True,
                "legs": [
                    {"venue": EKUBO_ETH_RETH_VENUE, "reth_out_wei": str(PROBE_RETH_WEI // 2)},
                    {"venue": "univ4_eth_reth_c1acf514", "reth_out_wei": str(PROBE_RETH_WEI // 2)},
                ],
                "execution_eligible": False,
                "release_permitted": False,
            }
        )
    return {
        "block_number": block_number,
        "block_hash": _bhash(block_number),
        "timestamp": 1_798_500_000 + (block_number - BLOCK_BASE) * 12,
        "base_fee_wei": str(base_fee_wei),
        "exchange_rate_wad": str(EXCHANGE_RATE_WAD),
        "observed_burns_count": 1 if burn_observed else 0,
        "pools": [
            {
                "pool_id": EKUBO_ETH_RETH_POOL_ID,
                "venue": EKUBO_ETH_RETH_VENUE,
                "liquidity": str(ekubo_liq),
            },
            {
                "pool_id": UNIV4_C1ACF514_POOL_ID,
                "venue": "univ4_eth_reth_c1acf514",
                "liquidity": str(univ4_liq),
            },
        ],
        "direct_quote_capture": {
            "quoted_at_ms": (1_798_500_000 + (block_number - BLOCK_BASE) * 12) * 1_000 + 250,
            "quotes": quotes,
            "ladder": ladder,
        },
        "split_routing_ladder": split_ladder,
    }


def _make_wsteth_ladder(
    primary_eth_in_wei: int,
    secondary_eth_in_wei: int | None = None,
) -> dict[str, Any]:
    # Deliberately set wsteth_intermediate_wei much lower than eth_in_wei to prove ETH units are
    # never confused with wstETH units.
    quotes: list[dict[str, Any]] = [
        {
            "leg1_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
            "leg2_pool_id": UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
            "leg2_venue": "univ4_wsteth_reth_f24af07c",
            "reth_out_wei": str(PROBE_RETH_WEI),
            "wsteth_intermediate_wei": str(primary_eth_in_wei - 20_000_000_000_000_000),
            "eth_in_wei": str(primary_eth_in_wei),
            "status": "quoted",
            "failed_leg": None,
        }
    ]
    if secondary_eth_in_wei is not None:
        quotes.append(
            {
                "leg1_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
                "leg2_pool_id": UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
                "leg2_venue": "univ4_wsteth_reth_5a28ed79",
                "reth_out_wei": str(PROBE_RETH_WEI),
                "wsteth_intermediate_wei": str(secondary_eth_in_wei - 20_000_000_000_000_000),
                "eth_in_wei": str(secondary_eth_in_wei),
                "status": "quoted",
                "failed_leg": None,
            }
        )
    return _seal_ladder(
        {
            "schema": "reth_wsteth_two_hop_ladder.v1",
            "probe_size_reth_wei": str(PROBE_RETH_WEI),
            "levels": [
                {
                    "reth_out_wei": str(PROBE_RETH_WEI),
                    "best_v4_pool_id": UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                    "best_eth_in_wei": str(primary_eth_in_wei),
                    "best_status": "quoted",
                    "quotes": quotes,
                }
            ],
        }
    )


def _make_wsteth_block(
    block_number: int,
    *,
    primary_eth_in_wei: int,
    secondary_eth_in_wei: int | None = None,
    primary_liq: int = 100_000_000_000_000_000_000_000,
    secondary_liq: int = 6_000_000_000_000_000_000_000,
    base_fee_wei: int = BASE_FEE_WEI,
    burn_observed: bool = False,
) -> dict[str, Any]:
    return {
        "block_number": block_number,
        "block_hash": _bhash(block_number),
        "timestamp": 1_798_500_000 + (block_number - BLOCK_BASE) * 12,
        "quoted_at_ms": (1_798_500_000 + (block_number - BLOCK_BASE) * 12) * 1_000 + 400,
        "base_fee_wei": str(base_fee_wei),
        "exchange_rate_wad": str(EXCHANGE_RATE_WAD),
        "ekubo_pool": {
            "pool_id": EKUBO_ETH_WSTETH_POOL_ID,
            "venue": "ekubo_eth_wsteth",
            "liquidity": "40000000000000000000000",
        },
        "v4_pools": [
            {
                "pool_id": UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                "venue": "univ4_wsteth_reth_f24af07c",
                "liquidity": str(primary_liq),
            },
            {
                "pool_id": UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
                "venue": "univ4_wsteth_reth_5a28ed79",
                "liquidity": str(secondary_liq),
            },
        ],
        "ladder": _make_wsteth_ladder(primary_eth_in_wei, secondary_eth_in_wei),
        "observed_burns": [{"tx_hash": _bhash(block_number)}] if burn_observed else [],
    }


def _make_joint_block(
    block_number: int,
    *,
    ekubo_eth_in_wei: int,
    primary_wsteth_eth_in_wei: int,
    ekubo_liq: int = 50_000_000_000_000_000_000_000,
    primary_wsteth_liq: int = 100_000_000_000_000_000_000_000,
    base_fee_wei: int = BASE_FEE_WEI,
) -> dict[str, Any]:
    return {
        "block_number": block_number,
        "block_hash": _bhash(block_number),
        "parent_hash": _bhash(block_number - 1),
        "timestamp": 1_798_500_000 + (block_number - BLOCK_BASE) * 12,
        "quoted_at_ms": (1_798_500_000 + (block_number - BLOCK_BASE) * 12) * 1_000 + 300,
        "base_fee_wei": str(base_fee_wei),
        "exchange_rate_wad": str(EXCHANGE_RATE_WAD),
        "direct_pools": [
            {
                "pool_id": EKUBO_ETH_RETH_POOL_ID,
                "venue": EKUBO_ETH_RETH_VENUE,
                "liquidity": str(ekubo_liq),
            }
        ],
        "wsteth_ekubo_pool": {
            "pool_id": EKUBO_ETH_WSTETH_POOL_ID,
            "venue": "ekubo_eth_wsteth",
            "liquidity": "40000000000000000000000",
        },
        "wsteth_v4_pools": [
            {
                "pool_id": UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                "venue": "univ4_wsteth_reth_f24af07c",
                "liquidity": str(primary_wsteth_liq),
            }
        ],
        "direct_quotes": [
            {
                "pool_id": EKUBO_ETH_RETH_POOL_ID,
                "venue": EKUBO_ETH_RETH_VENUE,
                "reth_out_wei": str(PROBE_RETH_WEI),
                "eth_in_wei": str(ekubo_eth_in_wei),
                "status": "quoted",
                "execution_eligible": False,
                "release_permitted": False,
                "promotion_evaluated": False,
                "counts_toward_direct_5bps_gate": False,
            }
        ],
        "wsteth_ladder": _make_wsteth_ladder(primary_wsteth_eth_in_wei),
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


# ---------------------------------------------------------------------------
# 1. PoolBlockObservation Fail-Closed Validation Tests
# ---------------------------------------------------------------------------


def test_pool_block_observation_normalization_and_signed_spreads() -> None:
    obs = PoolBlockObservation(
        block_number=100,
        pool_id="0xABCD",
        venue="ekubo_eth_reth",
        route_family="direct_single",
        price_wad=1_158_000_000_000_000_000,
        liquidity=0,
        gross_spread_wei=-500,
        net_before_bribe_wei=-1_500,
        observed_at_ms=1_798_500_000_123,
        burn_observed=True,
    )
    assert obs.pool_id == "0xabcd"
    assert obs.gross_spread_wei == -500
    assert obs.net_before_bribe_wei == -1_500
    assert obs.liquidity == 0
    assert obs.burn_observed is True
    _assert_no_floats(obs.to_dict())


@pytest.mark.parametrize(
    ("field", "bad_value", "exc_type"),
    [
        ("block_number", 0, ValueError),
        ("block_number", -5, ValueError),
        ("block_number", True, TypeError),
        ("block_number", 100.0, TypeError),
        ("pool_id", "", ValueError),
        ("pool_id", " 0xabc ", ValueError),
        ("pool_id", "0xabc\n", ValueError),
        ("venue", "", ValueError),
        ("venue", "  ", ValueError),
        ("route_family", "light_inventory", ValueError),
        ("route_family", "unknown", ValueError),
        ("price_wad", 0, ValueError),
        ("price_wad", -1, ValueError),
        ("price_wad", 1.15, TypeError),
        ("price_wad", True, TypeError),
        ("liquidity", -1, ValueError),
        ("liquidity", 10.5, TypeError),
        ("liquidity", False, TypeError),
        ("gross_spread_wei", 1.5, TypeError),
        ("gross_spread_wei", True, TypeError),
        ("net_before_bribe_wei", -0.5, TypeError),
        ("net_before_bribe_wei", False, TypeError),
        ("observed_at_ms", 0, ValueError),
        ("observed_at_ms", -10, ValueError),
        ("observed_at_ms", 123.4, TypeError),
        ("observed_at_ms", True, TypeError),
        ("burn_observed", 1, TypeError),
        ("burn_observed", 0, TypeError),
    ],
)
def test_pool_block_observation_fail_closed_rejections(
    field: str,
    bad_value: Any,
    exc_type: type[Exception],
) -> None:
    kwargs: dict[str, Any] = {
        "block_number": 100,
        "pool_id": "0x" + "11" * 32,
        "venue": "ekubo_eth_reth",
        "route_family": "direct_single",
        "price_wad": 10**18,
        "liquidity": 1_000,
        "gross_spread_wei": 100,
        "net_before_bribe_wei": 50,
        "observed_at_ms": 1_000,
        "burn_observed": False,
    }
    kwargs[field] = bad_value
    with pytest.raises(exc_type):
        PoolBlockObservation(**kwargs)


# ---------------------------------------------------------------------------
# 2. Exact Contiguous-Pair & Gap Non-Interpolation Tests
# ---------------------------------------------------------------------------


def test_contiguous_pairs_never_interpolate_across_block_gaps() -> None:
    # Two islands separated by an 8-block gap: [100, 101, 102] and [110, 111, 112].
    # Intentionally scramble input order to prove sorting by block_number works deterministically.
    pool_id = "0x" + "aa" * 32
    obs = [
        # Island 2: huge price & liquidity jump across gap 102 -> 110 must NOT be counted!
        PoolBlockObservation(
            block_number=112,
            pool_id=pool_id,
            venue="pool_gap_test",
            route_family="direct_single",
            price_wad=2_000_000_000_000_000_000,
            liquidity=9_000,
            gross_spread_wei=100,
            net_before_bribe_wei=-10,
            burn_observed=False,
        ),
        PoolBlockObservation(
            block_number=110,
            pool_id=pool_id,
            venue="pool_gap_test",
            route_family="direct_single",
            price_wad=2_000_000_000_000_000_000,
            liquidity=9_000,
            gross_spread_wei=100,
            net_before_bribe_wei=100,
            burn_observed=True,
        ),
        PoolBlockObservation(
            block_number=111,
            pool_id=pool_id,
            venue="pool_gap_test",
            route_family="direct_single",
            price_wad=2_020_000_000_000_000_000,  # +100 bps from 110
            liquidity=9_000,
            gross_spread_wei=100,
            net_before_bribe_wei=50,  # 5000 bps retention from 110
            burn_observed=False,
        ),
        # Island 1: 100 -> 101 -> 102
        PoolBlockObservation(
            block_number=101,
            pool_id=pool_id,
            venue="pool_gap_test",
            route_family="direct_single",
            price_wad=1_000_000_000_000_000_000,  # 0 delta from 100
            liquidity=1_000,
            gross_spread_wei=200,
            net_before_bribe_wei=200,  # 10000 bps retention from 100 (clamped)
            burn_observed=False,
        ),
        PoolBlockObservation(
            block_number=100,
            pool_id=pool_id,
            venue="pool_gap_test",
            route_family="direct_single",
            price_wad=1_000_000_000_000_000_000,
            liquidity=1_000,
            gross_spread_wei=100,
            net_before_bribe_wei=100,
            burn_observed=True,
        ),
        PoolBlockObservation(
            block_number=102,
            pool_id=pool_id,
            venue="pool_gap_test",
            route_family="direct_single",
            price_wad=1_050_000_000_000_000_000,  # +500 bps from 101
            liquidity=1_500,  # liquidity change
            gross_spread_wei=-50,
            net_before_bribe_wei=-100,  # 0 bps retention from 101 (clamped)
            burn_observed=False,
        ),
    ]

    model = calibrate_pool_lifecycle(obs, lags=(1, 2, 3, 5), min_samples=10)
    payload = model.to_dict()
    _assert_no_floats(payload)
    _assert_authority_locked(payload)
    assert payload["schema"] == LIFECYCLE_MODEL_SCHEMA
    assert verify_lifecycle_model_seal(payload) is True

    profile = model.pools[pool_id]
    assert profile.observations_count == 6
    assert profile.first_block_number == 100
    assert profile.last_block_number == 112
    assert profile.block_gaps_count == 1
    # Contiguous step pairs are ONLY (100,101), (101,102), (110,111), (111,112) -> 4 (NOT 5!).
    assert profile.contiguous_step_pairs == 4

    # Changing contiguous pairs: (101->102: +500 bps), (110->111: +100 bps), (111->112: -99 bps).
    # Note: 102->110 (+10000 bps) is across a gap and MUST be excluded!
    assert profile.price_change_count == 3
    assert profile.price_change_rate_bps == 7_500
    assert profile.price_change_rate_exact == Fraction(3, 4)
    # Changing deltas: [99 (|2e18 - 2.02e18|*10000 // 2.02e18 = 99), 100, 500]
    assert profile.median_abs_price_delta_bps == 100
    assert profile.p95_abs_price_delta_bps == 500

    # Liquidity changed ONLY on (101->102); (102->110) gap jump is excluded!
    assert profile.liquidity_change_count == 1
    assert profile.liquidity_change_rate_bps == 2_500
    assert profile.liquidity_change_rate_exact == Fraction(1, 4)

    # Burn competition: 2 of 6 blocks (100, 110)
    assert profile.burn_competition_blocks == 2
    assert profile.burn_competition_rate_bps == 3_333
    assert profile.burn_competition_rate_exact == Fraction(1, 3)

    # Lag 1 pairs: (100,101), (101,102), (110,111), (111,112)
    # Gross > 0 at H: 100(->200 ok), 101(->-50 fail), 110(->100 ok), 111(->100 ok) => 3/4 = 7500 bps
    lag1 = profile.lag_metrics[1]
    assert lag1.total_lag_pairs == 4
    assert lag1.positive_spread_opportunities == 4
    assert lag1.survived_gross_count == 3
    assert lag1.survival_gross_rate_bps == 7_500
    assert lag1.survival_gross_exact == Fraction(3, 4)
    # Net > 0 at H: 100(100->200 ok, ret=10000), 101(200->-100 fail, ret=0),
    #               110(100->50 ok, ret=5000), 111(50->-10 fail, ret=0) => 2/4 = 5000 bps
    # Retentions sorted: [0, 0, 5000, 10000] -> floor median = (0 + 5000)//2 = 2500 bps
    assert lag1.positive_net_opportunities == 4
    assert lag1.survived_net_count == 2
    assert lag1.survival_net_rate_bps == 5_000
    assert lag1.survival_net_exact == Fraction(1, 2)
    assert lag1.median_residual_net_retention_bps == 2_500

    # Lag 2 pairs: ONLY (100,102) and (110,112)
    lag2 = profile.lag_metrics[2]
    assert lag2.total_lag_pairs == 2
    assert lag2.positive_spread_opportunities == 2
    assert lag2.survived_gross_count == 1  # (110->112) survived; (100->102) died
    assert lag2.survival_gross_rate_bps == 5_000
    assert lag2.positive_net_opportunities == 2
    assert lag2.survived_net_count == 0
    assert lag2.survival_net_rate_bps == 0
    assert lag2.median_residual_net_retention_bps == 0

    # Lags 3 and 5: ZERO pairs exist (gap of 8 blocks never bridged!)
    for lag_k in (3, 5):
        lag_m = profile.lag_metrics[lag_k]
        assert lag_m.total_lag_pairs == 0
        assert lag_m.positive_spread_opportunities == 0
        assert lag_m.survival_gross_rate_bps is None
        assert lag_m.survival_gross_exact is None
        assert lag_m.positive_net_opportunities == 0
        assert lag_m.survival_net_rate_bps is None
        assert lag_m.survival_net_exact is None
        assert lag_m.median_residual_net_retention_bps is None


def test_single_missing_block_gap_and_zero_price_changes() -> None:
    pool_id = "0x" + "bb" * 32
    # Blocks 200 and 202 (block 201 missing): lag-1 has 0 pairs, lag-2 has 1 exact pair (200, 202).
    obs = [
        PoolBlockObservation(
            block_number=200,
            pool_id=pool_id,
            venue="sparse_pool",
            route_family="other",
            price_wad=10**18,
            liquidity=500,
            gross_spread_wei=100,
            net_before_bribe_wei=80,
        ),
        PoolBlockObservation(
            block_number=202,
            pool_id=pool_id,
            venue="sparse_pool",
            route_family="other",
            price_wad=10**18,
            liquidity=500,
            gross_spread_wei=100,
            net_before_bribe_wei=40,
        ),
    ]
    model = calibrate_pool_lifecycle(obs, lags=(1, 2), min_samples=1)
    profile = model.pools[pool_id]
    assert profile.contiguous_step_pairs == 0
    assert profile.price_change_rate_bps is None
    assert profile.price_change_rate_exact is None
    assert profile.median_abs_price_delta_bps is None
    assert profile.p95_abs_price_delta_bps is None
    assert profile.lag_metrics[1].total_lag_pairs == 0
    assert profile.lag_metrics[2].total_lag_pairs == 1
    assert profile.lag_metrics[2].survival_net_rate_bps == 10_000
    assert profile.lag_metrics[2].median_residual_net_retention_bps == 5_000
    assert profile.scheduling_tier == "insufficient_evidence"
    assert profile.sufficient_samples is False


def test_duplicate_block_conflicting_meta_and_empty_model() -> None:
    pool_id = "0x" + "cc" * 32
    obs_a = PoolBlockObservation(
        block_number=100,
        pool_id=pool_id,
        venue="v1",
        route_family="direct_single",
        price_wad=10**18,
        liquidity=100,
        gross_spread_wei=10,
        net_before_bribe_wei=5,
    )
    with pytest.raises(ValueError, match="duplicate observation"):
        calibrate_pool_lifecycle([obs_a, obs_a])

    obs_conflict_family = PoolBlockObservation(
        block_number=101,
        pool_id=pool_id,
        venue="v1",
        route_family="wsteth_two_hop",
        price_wad=10**18,
        liquidity=100,
        gross_spread_wei=10,
        net_before_bribe_wei=5,
    )
    with pytest.raises(ValueError, match="conflicting route_family"):
        calibrate_pool_lifecycle([obs_a, obs_conflict_family])

    obs_conflict_venue = PoolBlockObservation(
        block_number=101,
        pool_id=pool_id,
        venue="v2",
        route_family="direct_single",
        price_wad=10**18,
        liquidity=100,
        gross_spread_wei=10,
        net_before_bribe_wei=5,
    )
    with pytest.raises(ValueError, match="conflicting venue"):
        calibrate_pool_lifecycle([obs_a, obs_conflict_venue])

    with pytest.raises(ValueError, match="duplicate lag"):
        calibrate_pool_lifecycle([], lags=(1, 1))
    with pytest.raises(ValueError, match="lags must be non-empty"):
        calibrate_pool_lifecycle([], lags=())
    with pytest.raises(ValueError, match="min_samples"):
        calibrate_pool_lifecycle([], min_samples=0)

    empty_model = calibrate_pool_lifecycle([])
    empty_dict = empty_model.to_dict()
    assert empty_model.pool_count == 0
    assert empty_model.total_observations == 0
    assert verify_lifecycle_model_seal(empty_dict) is True
    _assert_no_floats(empty_dict)

    # Seal tamper check
    tampered = dict(empty_dict)
    tampered["min_samples"] = 999
    assert verify_lifecycle_model_seal(tampered) is False


# ---------------------------------------------------------------------------
# 3. All 4 Deterministic Scheduling Tiers + Boundary Verification
# ---------------------------------------------------------------------------


def _make_series(
    *,
    pool_id: str,
    venue: str,
    net_pattern: list[int],
    price_change_flags: list[bool],
    start_block: int = 1_000,
) -> list[PoolBlockObservation]:
    """Build contiguous observations with exact controlled net survival & price churn."""
    assert len(price_change_flags) == len(net_pattern) - 1
    price = 1_000_000_000_000_000_000
    rows: list[PoolBlockObservation] = []
    for idx, net in enumerate(net_pattern):
        if idx > 0 and price_change_flags[idx - 1]:
            price += 1_000_000_000_000_000  # +10 bps step
        rows.append(
            PoolBlockObservation(
                block_number=start_block + idx,
                pool_id=pool_id,
                venue=venue,
                route_family="direct_single",
                price_wad=price,
                liquidity=10_000,
                gross_spread_wei=net + 100,
                net_before_bribe_wei=net,
            )
        )
    return rows


def test_all_four_scheduling_tiers_and_boundaries() -> None:
    # 1) insufficient_evidence: 9 positive-net lag-1 opportunities (< min_samples=10)
    insuff_obs = _make_series(
        pool_id="0x" + "01" * 32,
        venue="pool_insuff",
        net_pattern=[100] * 10,  # 9 contiguous lag-1 pairs
        price_change_flags=[False] * 9,
    )

    # 2) fast_only via low lag-1 survival (< 6000 bps): 5/10 = 5000 bps, 0% price churn
    # Pattern: alternating 10 blocks where 5 positive-net opportunities survive and 5 die:
    # Blocks 0..10: + + + + + + - + - + - + - + - + - (let's construct exact 10 positive-net pairs)
    # Positive at idx 0..4 survive (5), positive at idx 5,7,9,11,13 die (5) => 5/10 = 5000 bps!
    fast_low_surv_pattern = [
        100,
        100,
        100,
        100,
        100,
        100,
        -10,
        100,
        -10,
        100,
        -10,
        100,
        -10,
        100,
        -10,
    ]
    fast_low_surv_obs = _make_series(
        pool_id="0x" + "02" * 32,
        venue="pool_fast_low_surv",
        net_pattern=fast_low_surv_pattern,
        price_change_flags=[False] * (len(fast_low_surv_pattern) - 1),
    )

    # 3) fast_only via high price churn (>= 5000 bps) despite 100% survival!
    fast_high_churn_obs = _make_series(
        pool_id="0x" + "03" * 32,
        venue="pool_fast_high_churn",
        net_pattern=[100] * 11,  # 10/10 = 10000 bps survival
        price_change_flags=[True, False] * 5,  # 5/10 = 5000 bps price churn (exact boundary!)
    )

    # 4) bounded_combo via moderate survival (6000 <= survival < 9000): 7/10 = 7000 bps, 10% churn
    bounded_mod_surv_pattern = [100, 100, 100, 100, 100, 100, 100, 100, -10, 100, -10, 100, -10]
    bounded_mod_surv_obs = _make_series(
        pool_id="0x" + "04" * 32,
        venue="pool_bounded_mod_surv",
        net_pattern=bounded_mod_surv_pattern,
        price_change_flags=[True] + [False] * (len(bounded_mod_surv_pattern) - 2),
    )

    # 5) bounded_combo via high survival (>= 9000) + moderate churn (2500 <= churn < 5000):
    # 10/10 survival, 3/10 = 3000 bps churn -> cannot be deep_combo (< 2500), falls in bounded_combo
    bounded_mod_churn_obs = _make_series(
        pool_id="0x" + "05" * 32,
        venue="pool_bounded_mod_churn",
        net_pattern=[100] * 11,
        price_change_flags=[True] * 3 + [False] * 7,
    )

    # 6) deep_combo: survival >= 9000 bps AND price churn < 2500 bps
    # (10/10 survival, 2/10 = 2000 bps churn).
    deep_combo_obs = _make_series(
        pool_id="0x" + "06" * 32,
        venue="pool_deep_combo",
        net_pattern=[100] * 11,
        price_change_flags=[True, True] + [False] * 8,
    )

    model = calibrate_pool_lifecycle(
        insuff_obs
        + fast_low_surv_obs
        + fast_high_churn_obs
        + bounded_mod_surv_obs
        + bounded_mod_churn_obs
        + deep_combo_obs,
        lags=(1, 2),
        min_samples=10,
    )
    payload = model.to_dict()
    _assert_no_floats(payload)
    assert verify_lifecycle_model_seal(payload) is True
    assert tuple(payload["tier_counts"].keys()) == SCHEDULING_TIERS

    p_insuff = model.pools["0x" + "01" * 32]
    assert p_insuff.scheduling_tier == "insufficient_evidence"
    assert p_insuff.sufficient_samples is False
    assert p_insuff.lag1_positive_net_opportunities == 9

    p_fast_surv = model.pools["0x" + "02" * 32]
    assert p_fast_surv.lag1_positive_net_opportunities == 10
    assert p_fast_surv.lag1_survival_net_rate_bps == 5_000
    assert p_fast_surv.scheduling_tier == "fast_only"
    assert p_fast_surv.sufficient_samples is True
    assert p_fast_surv.classification_reason == "low_lag1_net_survival"

    p_fast_churn = model.pools["0x" + "03" * 32]
    assert p_fast_churn.lag1_survival_net_rate_bps == 10_000
    assert p_fast_churn.price_change_rate_bps == 5_000
    assert p_fast_churn.scheduling_tier == "fast_only"
    assert p_fast_churn.sufficient_samples is True
    assert p_fast_churn.classification_reason == "high_price_churn"

    p_bound_surv = model.pools["0x" + "04" * 32]
    assert p_bound_surv.lag1_positive_net_opportunities == 10
    assert p_bound_surv.lag1_survival_net_rate_bps == 7_000
    assert p_bound_surv.scheduling_tier == "bounded_combo"
    assert p_bound_surv.sufficient_samples is True
    assert p_bound_surv.classification_reason == "moderate_lag1_net_survival"

    p_bound_churn = model.pools["0x" + "05" * 32]
    assert p_bound_churn.lag1_survival_net_rate_bps == 10_000
    assert p_bound_churn.price_change_rate_bps == 3_000
    assert p_bound_churn.scheduling_tier == "bounded_combo"
    assert p_bound_churn.sufficient_samples is True
    assert p_bound_churn.classification_reason == "high_lag1_net_survival_with_moderate_price_churn"

    p_deep = model.pools["0x" + "06" * 32]
    assert p_deep.lag1_survival_net_rate_bps == 10_000
    assert p_deep.price_change_rate_bps == 2_000
    assert p_deep.scheduling_tier == "deep_combo"
    assert p_deep.sufficient_samples is True
    assert p_deep.classification_reason == "high_lag1_net_survival_and_low_price_churn"

    assert model.tier_counts == {
        "fast_only": 2,
        "bounded_combo": 2,
        "deep_combo": 1,
        "insufficient_evidence": 1,
    }


# ---------------------------------------------------------------------------
# 4. Lifecycle-Adjusted EV Adapter + arbitrate_reth_burn_routes Integration
# ---------------------------------------------------------------------------


def test_fast_stable_route_beats_higher_gross_fast_decaying_slow_route_in_arbiter() -> None:
    # Stable fast-path Ekubo direct pool: 100% survival at lag=1.
    fast_obs = _make_series(
        pool_id=EKUBO_ETH_RETH_POOL_ID,
        venue=EKUBO_ETH_RETH_VENUE,
        net_pattern=[80_000_000_000_000] * 14,
        price_change_flags=[False] * 13,
        start_block=BLOCK_BASE,
    )
    # Fast-decaying slow-path wstETH two-hop pool:
    # Every spike collapses by lag=2 (survival_net at lag=2 is low: 2/10 = 2000 bps).
    # Construct exact pattern where lag-1 has >= 10 positive-net opportunities and
    # lag-2 survival is strictly 2000 bps.
    slow_pattern = [
        120_000_000_000_000,
        120_000_000_000_000,
        120_000_000_000_000,  # idx 0->2 ok
        120_000_000_000_000,  # idx 1->3 ok
        -10_000_000_000_000,  # idx 2->4 fail, idx 3->5 ok? let's keep explicit alternating:
        -10_000_000_000_000,
        120_000_000_000_000,
        -10_000_000_000_000,
        -10_000_000_000_000,
        120_000_000_000_000,
        -10_000_000_000_000,
        -10_000_000_000_000,
        120_000_000_000_000,
        -10_000_000_000_000,
        -10_000_000_000_000,
        120_000_000_000_000,
        -10_000_000_000_000,
        -10_000_000_000_000,
        120_000_000_000_000,
        -10_000_000_000_000,
        -10_000_000_000_000,
        120_000_000_000_000,
        -10_000_000_000_000,
        -10_000_000_000_000,
    ]
    slow_obs = [
        PoolBlockObservation(
            block_number=BLOCK_BASE + idx,
            pool_id=UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
            venue="wsteth_two_hop:0xf24af07c",
            route_family="wsteth_two_hop",
            price_wad=1_158_000_000_000_000_000 + (idx % 2) * 5_000_000_000_000_000,
            liquidity=100_000_000_000_000_000_000_000,
            gross_spread_wei=net + DEFAULT_WSTETH_TWO_HOP_GAS * BASE_FEE_WEI,
            net_before_bribe_wei=net,
        )
        for idx, net in enumerate(slow_pattern)
    ]

    model = calibrate_pool_lifecycle(fast_obs + slow_obs, lags=(1, 2, 3, 5), min_samples=10)
    fast_profile = model.pools[EKUBO_ETH_RETH_POOL_ID]
    slow_profile = model.pools[UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]

    assert fast_profile.sufficient_samples is True
    assert fast_profile.lag_metrics[1].survival_net_rate_bps == 10_000
    assert slow_profile.sufficient_samples is True
    assert slow_profile.lag_metrics[2].survival_net_rate_bps == 2_000

    # Fast candidate: gross spread = 100e12 wei, net_before_bribe = 81.81e12 wei
    fast_cand = RethBurnRouteCandidate(
        route_id="direct_single:ekubo_eth_reth",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 100_000_000_000_000,
        gas_used=DEFAULT_DIRECT_EKUBO_GAS,
    )
    # Slow candidate: HIGHER gross spread = 150e12 wei, HIGHER net_before_bribe = 122.8445e12 wei
    slow_cand = RethBurnRouteCandidate(
        route_id="wsteth_two_hop:0xf24af07c",
        route_family="wsteth_two_hop",
        path_tier="slow",
        venue="wsteth_two_hop:0xf24af07c",
        pool_ids=(EKUBO_ETH_WSTETH_POOL_ID, UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 150_000_000_000_000,
        gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
    )

    # 1) Uncalibrated raw arbitration: slow-path WINS on higher gross & net spread!
    raw_decision = arbitrate_reth_burn_routes(
        block_number=BLOCK_BASE + 50,
        block_hash=_bhash(BLOCK_BASE + 50),
        collateral_epoch_id="epoch:raw",
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=EXCHANGE_RATE_WAD,
        base_fee_wei=BASE_FEE_WEI,
        candidates=(fast_cand, slow_cand),
    )
    assert raw_decision.selected is not None
    assert raw_decision.selected.candidate.route_id == slow_cand.route_id
    assert raw_decision.selected.candidate.path_tier == "slow"

    # 2) Lifecycle-calibrated arbitration (fast lag=1, slow lag=2): fast-path DECISIVELY WINS!
    fast_cal = apply_lifecycle_to_candidate(
        fast_cand, fast_profile, expected_inclusion_lag_blocks=1, revert_share_of_miss_bps=2_500
    )
    # Also exercise dict-form profile input on slow_cand!
    slow_cal = apply_lifecycle_to_candidate(
        slow_cand,
        model.to_dict()["pools"][UNIV4_WSTETH_RETH_PRIMARY_POOL_ID],
        expected_inclusion_lag_blocks=2,
        revert_share_of_miss_bps=2_500,
    )
    assert fast_cal.win_prob_bps == 10_000
    assert fast_cal.revert_prob_bps == 0
    assert slow_cal.win_prob_bps == 2_000
    assert slow_cal.revert_prob_bps == ((BPS_DENOM - 2_000) * 2_500) // BPS_DENOM == 2_000
    assert slow_cal.win_prob_bps + slow_cal.revert_prob_bps <= BPS_DENOM

    cal_decision = arbitrate_reth_burn_routes(
        block_number=BLOCK_BASE + 50,
        block_hash=_bhash(BLOCK_BASE + 50),
        collateral_epoch_id="epoch:calibrated",
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=EXCHANGE_RATE_WAD,
        base_fee_wei=BASE_FEE_WEI,
        candidates=(fast_cal, slow_cal),
    )
    assert cal_decision.selected is not None
    assert cal_decision.selected.candidate.route_id == fast_cand.route_id
    assert cal_decision.selected.candidate.path_tier == "fast"
    assert verify_decision_seal(cal_decision.to_dict()) is True
    _assert_no_floats(cal_decision.to_dict())


def test_apply_lifecycle_uncalibrated_conservative_floor_and_errors() -> None:
    insuff_obs = _make_series(
        pool_id=EKUBO_ETH_RETH_POOL_ID,
        venue=EKUBO_ETH_RETH_VENUE,
        net_pattern=[100] * 5,  # only 4 lag-1 pairs < min_samples=10
        price_change_flags=[False] * 4,
    )
    model = calibrate_pool_lifecycle(insuff_obs, lags=(1, 2), min_samples=10)
    profile = model.pools[EKUBO_ETH_RETH_POOL_ID]
    assert profile.sufficient_samples is False
    assert profile.lag_metrics[1].survival_net_rate_bps == 10_000

    cand = RethBurnRouteCandidate(
        route_id="direct_single:ekubo_eth_reth",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 100_000_000_000_000,
        gas_used=DEFAULT_DIRECT_EKUBO_GAS,
    )

    # Default allow_uncalibrated=False conservatively floors win_prob_bps to 0!
    conservative = apply_lifecycle_to_candidate(cand, profile, 1, revert_share_of_miss_bps=2_500)
    assert conservative.win_prob_bps == 0
    assert conservative.revert_prob_bps == 2_500

    decision_conservative = arbitrate_reth_burn_routes(
        block_number=BLOCK_BASE,
        block_hash=_bhash(BLOCK_BASE),
        collateral_epoch_id="epoch:uncal",
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=EXCHANGE_RATE_WAD,
        base_fee_wei=BASE_FEE_WEI,
        candidates=(conservative,),
    )
    assert decision_conservative.has_eligible_route is False

    # Explicit opt-in allow_uncalibrated=True uses observed survival_net_rate_bps
    opted_in = apply_lifecycle_to_candidate(
        cand, profile, 1, revert_share_of_miss_bps=2_500, allow_uncalibrated=True
    )
    assert opted_in.win_prob_bps == 10_000
    assert opted_in.revert_prob_bps == 0

    # Fail-closed errors
    with pytest.raises(ValueError, match="not present in calibrated lags"):
        apply_lifecycle_to_candidate(cand, profile, 5)
    with pytest.raises(ValueError, match="revert_share_of_miss_bps"):
        apply_lifecycle_to_candidate(cand, profile, 1, revert_share_of_miss_bps=10_001)
    with pytest.raises(TypeError, match="allow_uncalibrated"):
        apply_lifecycle_to_candidate(cand, profile, 1, allow_uncalibrated=1)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 5. Offline CLI E2E Ingestion (Direct + wstETH + Joint) & Fail-Closed Tests
# ---------------------------------------------------------------------------


def test_cli_ingests_direct_wsteth_and_joint_reports_and_flips_slow_to_fast(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Build 24 contiguous blocks [BLOCK_BASE .. BLOCK_BASE + 23]:
    # - Direct shadow covers blocks 0..15 (Ekubo stable spread + UniV4 + split + 2 burns).
    # - wstETH shadow covers blocks 0..15 (primary 0xf24af07c fast-decaying: 2-block spikes
    #   with HIGHER gross spread than Ekubo on spike blocks, collapsing over the next 2 blocks).
    # - Joint shadow covers blocks 14..23 (overlapping cleanly on 14..15 and extending 16..23;
    #   overlap blocks share identical headers/prices so cross-source reconciliation merges).
    ekubo_good_eth_in = ETH_REDEEMED_WEI - 90_000_000_000_000  # ~71.8e12 net
    univ4_eth_in = ETH_REDEEMED_WEI - 60_000_000_000_000  # ~39.3e12 net
    split_eth_in = ETH_REDEEMED_WEI - 95_000_000_000_000
    wsteth_spike_eth_in = ETH_REDEEMED_WEI - 150_000_000_000_000  # ~122.8e12 net (BEATS Ekubo raw!)
    wsteth_dead_eth_in = ETH_REDEEMED_WEI + 20_000_000_000_000  # negative spread

    # wstETH primary spike pattern across 16 blocks (0..15):
    # Positive on idx 0, 1, 4, 7, 10, 13 (6 positive-net blocks -> at lag=2, 0/6 survive = 0 bps!)
    # Wait: let's ensure wstETH primary has >= 10 lag-1 positive-net opportunities for calibration
    # while lag-2 survival is low! Let's build 22 contiguous blocks (0..21):
    # Direct: 0..15, wstETH: 0..15, Joint: 14..21 (22 blocks total!)
    # wstETH pattern: pairs of (spike, spike, dead, dead) or (spike, dead) -> wait:
    # For lag-1 positive-net >= 10 AND lag-2 survival = 0 bps:
    # Pattern repeating [spike, spike, dead, dead] -> in each 4-block cycle:
    # idx 0 (spike): lag1=spike (ok), lag2=dead (FAIL)
    # idx 1 (spike): lag1=dead (FAIL), lag2=dead (FAIL)
    # So each 4-block cycle gives 2 lag-1 positive-net opps (50% lag-1 survival -> fast_only!)
    # and 2 lag-2 positive-net opps (0% lag-2 survival -> win_prob_bps=0 at lag=2!).
    # 6 cycles = 24 blocks -> 12 lag-1 positive-net opps (>= min_samples=10)!
    total_blocks = 24
    wsteth_primary_eth_ins = [
        wsteth_spike_eth_in if (idx % 4) in (0, 1) else wsteth_dead_eth_in
        for idx in range(total_blocks)
    ]

    direct_blocks = [
        _make_direct_block(
            BLOCK_BASE + idx,
            ekubo_eth_in_wei=ekubo_good_eth_in,
            univ4_eth_in_wei=univ4_eth_in,
            burn_observed=(idx in (2, 8)),
            split_eth_in_wei=split_eth_in if idx < 16 else None,
        )
        for idx in range(16)
    ]
    wsteth_blocks = [
        _make_wsteth_block(
            BLOCK_BASE + idx,
            primary_eth_in_wei=wsteth_primary_eth_ins[idx],
            secondary_eth_in_wei=ETH_REDEEMED_WEI + 50_000_000_000_000,
            burn_observed=(idx == 5),
        )
        for idx in range(16)
    ]
    joint_blocks = [
        _make_joint_block(
            BLOCK_BASE + idx,
            ekubo_eth_in_wei=ekubo_good_eth_in,
            primary_wsteth_eth_in_wei=wsteth_primary_eth_ins[idx],
        )
        for idx in range(14, total_blocks)
    ]

    direct_path = tmp_path / "direct_shadow_report.json"
    wsteth_path = tmp_path / "wsteth_shadow_report.json"
    joint_path = tmp_path / "joint_shadow_report.json"
    out_path = tmp_path / "lifecycle_report.json"

    direct_path.write_bytes(canonical_json(_build_direct_shadow(direct_blocks)))
    wsteth_path.write_bytes(canonical_json(_build_wsteth_shadow(wsteth_blocks)))
    joint_path.write_bytes(canonical_json(_build_joint_shadow(joint_blocks)))

    rc = cli.main(
        [
            "--direct-shadow",
            str(direct_path),
            "--wsteth-shadow",
            str(wsteth_path),
            "--joint-shadow",
            str(joint_path),
            "--probe-size-reth-wei",
            str(PROBE_RETH_WEI),
            "--lags",
            "1,2,3,5",
            "--min-samples",
            "10",
            "--out",
            str(out_path),
        ]
    )
    assert rc == 0
    stdout_summary = json.loads(capsys.readouterr().out)
    assert stdout_summary["schema"] == cli.LIFECYCLE_REPORT_SCHEMA
    assert stdout_summary["requests_used"] == 0
    _assert_authority_locked(stdout_summary)

    raw_bytes = out_path.read_bytes()
    report = cli.strict_json_loads(raw_bytes)
    assert isinstance(report, dict)
    _assert_no_floats(report)
    _assert_authority_locked(report)

    # Verify report_sha256 seal
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert sha256_hex(canonical_json(body)) == report["report_sha256"]
    assert report["requests_used"] == 0
    assert report["merged_blocks_count"] == total_blocks
    assert report["sources"]["direct_shadow"]["blocks_count"] == 16
    assert report["sources"]["wsteth_shadow"]["blocks_count"] == 16
    assert report["sources"]["joint_shadow"]["blocks_count"] == 10

    # Verify embedded lifecycle model seal & calibrated tiers
    model_dict = report["lifecycle_model"]
    assert verify_lifecycle_model_seal(model_dict) is True
    pools = model_dict["pools"]
    assert EKUBO_ETH_RETH_POOL_ID in pools
    assert UNIV4_C1ACF514_POOL_ID in pools
    assert UNIV4_WSTETH_RETH_PRIMARY_POOL_ID in pools

    ekubo_profile = pools[EKUBO_ETH_RETH_POOL_ID]
    assert ekubo_profile["observations_count"] == total_blocks
    assert ekubo_profile["burn_competition_blocks"] == 2
    assert ekubo_profile["scheduling_tier"] == "deep_combo"
    assert ekubo_profile["lag_metrics"]["1"]["survival_net_rate_bps"] == 10_000

    wsteth_profile = pools[UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]
    assert wsteth_profile["observations_count"] == total_blocks
    assert wsteth_profile["burn_competition_blocks"] == 1
    assert wsteth_profile["sufficient_samples"] is True
    assert wsteth_profile["scheduling_tier"] == "fast_only"
    assert wsteth_profile["lag_metrics"]["1"]["survival_net_rate_bps"] == 5_000
    assert wsteth_profile["lag_metrics"]["2"]["survival_net_rate_bps"] == 0

    # Verify fast (lag=1) vs slow (lag=2) calibrated EV flipped EVERY wstETH spike block to fast!
    ev_cmp = report["fast_vs_slow_ev_comparison"]
    assert ev_cmp["comparison_available"] is True
    assert ev_cmp["blocks_evaluated"] == total_blocks
    assert ev_cmp["raw_winner_tier_counts"]["slow"] == 12  # all 12 wstETH spike blocks won raw!
    assert ev_cmp["calibrated_winner_tier_counts"]["fast"] == total_blocks
    assert ev_cmp["calibrated_winner_tier_counts"]["slow"] == 0
    assert ev_cmp["slow_to_fast_flips"] == 12
    assert ev_cmp["head_to_head_raw_slow_wins"] == 12
    assert ev_cmp["head_to_head_calibrated_fast_wins"] == total_blocks


def test_cli_degrades_gracefully_when_lag2_omitted(tmp_path: Path) -> None:
    joint_blocks = [
        _make_joint_block(
            BLOCK_BASE + idx,
            ekubo_eth_in_wei=ETH_REDEEMED_WEI - 80_000_000_000_000,
            primary_wsteth_eth_in_wei=ETH_REDEEMED_WEI - 90_000_000_000_000,
        )
        for idx in range(5)
    ]
    joint_path = tmp_path / "joint.json"
    out_path = tmp_path / "out.json"
    joint_path.write_bytes(canonical_json(_build_joint_shadow(joint_blocks)))

    rc = cli.main(["--joint-shadow", str(joint_path), "--lags", "1,3", "--out", str(out_path)])
    assert rc == 0
    report = cli.strict_json_loads(out_path.read_bytes())
    assert isinstance(report, dict)
    _assert_no_floats(report)
    assert report["fast_vs_slow_ev_comparison"]["comparison_available"] is False
    assert report["fast_vs_slow_ev_comparison"]["unavailable_reason"] == "lags_missing_1_or_2"


def test_cli_fail_closed_tamper_symlink_float_overwrite_and_conflicts(tmp_path: Path) -> None:
    valid_joint = _build_joint_shadow(
        [
            _make_joint_block(
                BLOCK_BASE,
                ekubo_eth_in_wei=ETH_REDEEMED_WEI - 80_000_000_000_000,
                primary_wsteth_eth_in_wei=ETH_REDEEMED_WEI - 90_000_000_000_000,
            )
        ]
    )
    joint_path = tmp_path / "valid_joint.json"
    joint_path.write_bytes(canonical_json(valid_joint))

    # 1) No inputs -> SystemExit (argparse error)
    with pytest.raises(SystemExit):
        cli.main(["--out", str(tmp_path / "no_input.json")])

    # 2) Tampered report_sha256 -> ValueError
    tampered = dict(valid_joint)
    tampered["requests_used"] = 999
    tampered_path = tmp_path / "tampered_joint.json"
    tampered_path.write_bytes(canonical_json(tampered))
    with pytest.raises(ValueError, match="report_sha256 verification failed"):
        cli.analyze_opportunity_lifecycle(joint_shadow_path=tampered_path)

    # 3) Tampered nested ladder_sha256 (even if outer report_sha256 is re-sealed!) -> ValueError
    bad_ladder_block = _make_joint_block(
        BLOCK_BASE,
        ekubo_eth_in_wei=ETH_REDEEMED_WEI - 80_000_000_000_000,
        primary_wsteth_eth_in_wei=ETH_REDEEMED_WEI - 90_000_000_000_000,
    )
    bad_ladder_block["wsteth_ladder"]["probe_size_reth_wei"] = "999"
    bad_ladder_path = tmp_path / "bad_ladder.json"
    bad_ladder_path.write_bytes(canonical_json(_build_joint_shadow([bad_ladder_block])))
    with pytest.raises(ValueError, match="ladder_sha256 verification failed"):
        cli.analyze_opportunity_lifecycle(joint_shadow_path=bad_ladder_path)

    # 4) Unauthorized authority flag -> ValueError
    unauth_body = {k: v for k, v in valid_joint.items() if k != "report_sha256"}
    unauth_body["execution_eligible"] = True
    unauth_body["report_sha256"] = sha256_hex(canonical_json(unauth_body))
    unauth_path = tmp_path / "unauth.json"
    unauth_path.write_bytes(canonical_json(unauth_body))
    with pytest.raises(ValueError, match="execution_eligible=false"):
        cli.analyze_opportunity_lifecycle(joint_shadow_path=unauth_path)

    # 5) Float in input JSON -> ValueError
    float_path = tmp_path / "float_input.json"
    float_path.write_text('{"schema": "oasis.reth-joint-arbiter-shadow.v1", "x": 1.25}')
    with pytest.raises(ValueError, match="floating-point"):
        cli.analyze_opportunity_lifecycle(joint_shadow_path=float_path)

    # 6) Duplicate JSON key -> ValueError
    dup_path = tmp_path / "dup_key.json"
    dup_path.write_text('{"a": 1, "a": 2}')
    with pytest.raises(ValueError, match="duplicate JSON field"):
        cli.analyze_opportunity_lifecycle(joint_shadow_path=dup_path)

    # 7) Symlink input -> ValueError
    symlink_in = tmp_path / "link_joint.json"
    symlink_in.symlink_to(joint_path)
    with pytest.raises(ValueError, match="refusing symlink"):
        cli.analyze_opportunity_lifecycle(joint_shadow_path=symlink_in)

    # 8) Existing --out file or symlink --out -> FileExistsError / ValueError
    existing_out = tmp_path / "existing.json"
    existing_out.write_text("{}")
    with pytest.raises(FileExistsError, match="refusing to overwrite"):
        cli.main(["--joint-shadow", str(joint_path), "--out", str(existing_out)])

    symlink_out = tmp_path / "link_out.json"
    symlink_out.symlink_to(existing_out)
    with pytest.raises(ValueError, match="refusing symlink"):
        cli.main(["--joint-shadow", str(joint_path), "--out", str(symlink_out)])

    # 9) Conflicting overlapping block observations across direct & joint reports -> ValueError
    direct_conflict = _build_direct_shadow(
        [
            _make_direct_block(
                BLOCK_BASE,
                ekubo_eth_in_wei=ETH_REDEEMED_WEI - 70_000_000_000_000,  # disagrees with 80e12!
                univ4_eth_in_wei=ETH_REDEEMED_WEI - 60_000_000_000_000,
            )
        ]
    )
    direct_conflict_path = tmp_path / "direct_conflict.json"
    direct_conflict_path.write_bytes(canonical_json(direct_conflict))
    with pytest.raises(ValueError, match="conflicting observation"):
        cli.analyze_opportunity_lifecycle(
            direct_shadow_path=direct_conflict_path,
            joint_shadow_path=joint_path,
        )

    # 10) Bad --lags arguments -> ValueError / SystemExit
    for bad_lags in ("", "0", "1,1", "1,2.5", "-1"):
        with pytest.raises(ValueError):
            cli.parse_lags_arg(bad_lags)
    with pytest.raises(SystemExit):
        cli.main(["--joint-shadow", str(joint_path), "--lags", "1,0", "--out", str(tmp_path / "o")])


# ---------------------------------------------------------------------------
# 6. Wave 34 Opt-In Rust Lifecycle Shadow Mode & Repeatable Multi-Archive Merge
# ---------------------------------------------------------------------------


def _load_real_rust_lifecycle_bridge_or_skip() -> FastpathBridge:
    try:
        bridge = cli._load_default_fastpath_bridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core shared library not built: {exc}")
    if bridge._calibrate_opportunity_lifecycle_fn is None:
        pytest.skip("liboasis_core lacks oasis_calibrate_opportunity_lifecycle_json export")
    return bridge


def test_cli_rust_lifecycle_shadow_e2e_real_lib_and_off_byte_identical(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Real liboasis_core.dylib E2E shadow parity + Wave 31/32 off-mode byte-identical check."""
    _load_real_rust_lifecycle_bridge_or_skip()

    ekubo_eth_in = ETH_REDEEMED_WEI - 90_000_000_000_000
    wsteth_spike = ETH_REDEEMED_WEI - 150_000_000_000_000
    wsteth_dead = ETH_REDEEMED_WEI + 20_000_000_000_000
    joint_blocks = [
        _make_joint_block(
            BLOCK_BASE + idx,
            ekubo_eth_in_wei=ekubo_eth_in,
            primary_wsteth_eth_in_wei=wsteth_spike if (idx % 4) in (0, 1) else wsteth_dead,
        )
        for idx in range(24)
    ]
    joint_path = tmp_path / "joint_shadow.json"
    joint_path.write_bytes(canonical_json(_build_joint_shadow(joint_blocks)))

    # 1) Default "off" mode: zero FFI init (succeeds even with broken env vars) and Wave 31 schema.
    out_off_default = tmp_path / "out_off_default.json"
    out_off_explicit = tmp_path / "out_off_explicit.json"
    with monkeypatch.context() as mp:
        mp.setenv("OASIS_CORE_LIB_PATH", str(tmp_path / "does_not_exist.dylib"))
        mp.setenv("OASIS_FASTPATH_LIB", str(tmp_path / "also_missing.dylib"))
        rc_default = cli.main(["--joint-shadow", str(joint_path), "--out", str(out_off_default)])
        stdout_default = json.loads(capsys.readouterr().out)
        rc_explicit = cli.main(
            [
                "--joint-shadow",
                str(joint_path),
                "--rust-lifecycle-mode",
                "off",
                "--out",
                str(out_off_explicit),
            ]
        )
        stdout_explicit = json.loads(capsys.readouterr().out)

    assert rc_default == 0
    assert rc_explicit == 0
    off_bytes = out_off_default.read_bytes()
    assert off_bytes == out_off_explicit.read_bytes()
    off_report = cli.strict_json_loads(off_bytes)
    assert isinstance(off_report, dict)
    assert "rust_lifecycle_shadow" not in off_report
    assert "rust_lifecycle_mode" not in off_report["config"]
    assert set(off_report["sources"]) == {"direct_shadow", "wsteth_shadow", "joint_shadow"}
    assert "rust_lifecycle_exact_sha256_matched" not in stdout_default
    assert "rust_lifecycle_us" not in stdout_default
    assert {k: v for k, v in stdout_default.items() if k != "out"} == {
        k: v for k, v in stdout_explicit.items() if k != "out"
    }

    # 2) Opt-in "shadow" mode against real compiled liboasis_core.dylib.
    out_shadow = tmp_path / "out_shadow.json"
    rc_shadow = cli.main(
        [
            "--joint-shadow",
            str(joint_path),
            "--rust-lifecycle-mode",
            "shadow",
            "--out",
            str(out_shadow),
        ]
    )
    assert rc_shadow == 0
    stdout_shadow = json.loads(capsys.readouterr().out)
    _assert_no_floats(stdout_shadow)
    _assert_authority_locked(stdout_shadow)
    assert stdout_shadow["rust_lifecycle_exact_sha256_matched"] is True
    assert type(stdout_shadow["rust_lifecycle_us"]) is int
    assert stdout_shadow["rust_lifecycle_us"] >= 1

    shadow_report = cli.strict_json_loads(out_shadow.read_bytes())
    assert isinstance(shadow_report, dict)
    _assert_no_floats(shadow_report)
    _assert_authority_locked(shadow_report)

    # Verify outer report_sha256 seal covers rust_lifecycle_shadow and config.rust_lifecycle_mode.
    body = {k: v for k, v in shadow_report.items() if k != "report_sha256"}
    assert sha256_hex(canonical_json(body)) == shadow_report["report_sha256"]
    assert shadow_report["config"]["rust_lifecycle_mode"] == "shadow"

    # Canonical Python lifecycle model & EV comparison must be 100% identical to off mode.
    assert shadow_report["lifecycle_model"] == off_report["lifecycle_model"]
    assert shadow_report["fast_vs_slow_ev_comparison"] == off_report["fast_vs_slow_ev_comparison"]
    assert verify_lifecycle_model_seal(shadow_report["lifecycle_model"]) is True

    # Verify exact rust_lifecycle_shadow schema and invariants.
    rls = shadow_report["rust_lifecycle_shadow"]
    expected_keys = {
        "mode",
        "exact_model_sha256_matched",
        "exact_dict_matched",
        "python_model_sha256",
        "rust_model_sha256",
        "observations_count",
        "pool_count",
        "python_lifecycle_us",
        "rust_lifecycle_us",
        "speedup_ratio",
        "mismatches_count",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
    assert set(rls) == expected_keys
    _assert_authority_locked(rls)
    assert rls["mode"] == "shadow"
    assert rls["exact_model_sha256_matched"] is True
    assert rls["exact_dict_matched"] is True
    assert rls["python_model_sha256"] == off_report["lifecycle_model"]["model_sha256"]
    assert rls["rust_model_sha256"] == rls["python_model_sha256"]
    assert rls["observations_count"] == off_report["lifecycle_model"]["total_observations"] == 48
    assert rls["pool_count"] == off_report["lifecycle_model"]["pool_count"] == 2
    assert type(rls["python_lifecycle_us"]) is int and rls["python_lifecycle_us"] >= 1
    assert type(rls["rust_lifecycle_us"]) is int and rls["rust_lifecycle_us"] >= 1
    assert rls["mismatches_count"] == 0

    ratio = Fraction(rls["python_lifecycle_us"], rls["rust_lifecycle_us"])
    assert rls["speedup_ratio"] == {
        "numerator": ratio.numerator,
        "denominator": ratio.denominator,
    }
    assert rls["speedup_ratio"]["numerator"] >= 1
    assert rls["speedup_ratio"]["denominator"] >= 1

    # 3) Repeatable multi-archive --joint-shadow + --rust-lifecycle-mode shadow with real lib.
    joint_part1 = tmp_path / "joint_part1.json"
    joint_part2 = tmp_path / "joint_part2.json"
    joint_part1.write_bytes(canonical_json(_build_joint_shadow(joint_blocks[:14])))
    joint_part2.write_bytes(canonical_json(_build_joint_shadow(joint_blocks[12:])))
    out_multi_shadow = tmp_path / "out_multi_shadow.json"
    rc_multi_shadow = cli.main(
        [
            "--joint-shadow",
            str(joint_part1),
            "--joint-shadow",
            str(joint_part2),
            "--rust-lifecycle-mode",
            "shadow",
            "--out",
            str(out_multi_shadow),
        ]
    )
    assert rc_multi_shadow == 0
    capsys.readouterr()
    multi_shadow_report = cli.strict_json_loads(out_multi_shadow.read_bytes())
    assert isinstance(multi_shadow_report, dict)
    _assert_no_floats(multi_shadow_report)
    _assert_authority_locked(multi_shadow_report)
    assert multi_shadow_report["merged_blocks_count"] == 24
    assert len(multi_shadow_report["sources"]["all_sources"]) == 2
    assert multi_shadow_report["lifecycle_model"] == off_report["lifecycle_model"]
    assert multi_shadow_report["rust_lifecycle_shadow"]["exact_model_sha256_matched"] is True
    assert multi_shadow_report["rust_lifecycle_shadow"]["exact_dict_matched"] is True
    assert multi_shadow_report["rust_lifecycle_shadow"]["mismatches_count"] == 0


def test_cli_rust_lifecycle_shadow_divergent_mock_records_mismatch_and_exits_3(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Divergent Rust bridge writes honest sealed report, exits 3, never mutates Python model."""
    joint_blocks = [
        _make_joint_block(
            BLOCK_BASE + idx,
            ekubo_eth_in_wei=ETH_REDEEMED_WEI - 90_000_000_000_000,
            primary_wsteth_eth_in_wei=ETH_REDEEMED_WEI - 110_000_000_000_000,
        )
        for idx in range(12)
    ]
    joint_path = tmp_path / "joint.json"
    joint_path.write_bytes(canonical_json(_build_joint_shadow(joint_blocks)))

    canonical_off = cli.analyze_opportunity_lifecycle(joint_shadow_path=joint_path)
    py_model_canonical: dict[str, Any] = canonical_off["lifecycle_model"]

    # Case A: Re-sealed divergent Rust model (changed tier + recomputed SHA-256) that also
    # mutates its input request dict in place to prove isolation.
    class _ResealedDivergentBridge:
        def calibrate_opportunity_lifecycle(self, request: Mapping[str, Any]) -> dict[str, Any]:
            if isinstance(request, dict) and isinstance(request.get("lags"), list):
                request["lags"].append(999)
            mutated = copy.deepcopy(py_model_canonical)
            mutated["pools"][EKUBO_ETH_RETH_POOL_ID]["scheduling_tier"] = "fast_only"
            body = {k: v for k, v in mutated.items() if k != "model_sha256"}
            mutated["model_sha256"] = sha256_hex(canonical_json(body))
            return mutated

    out_div = tmp_path / "out_divergent.json"
    rc_div = cli.main(
        [
            "--joint-shadow",
            str(joint_path),
            "--rust-lifecycle-mode",
            "shadow",
            "--out",
            str(out_div),
        ],
        rust_bridge=_ResealedDivergentBridge(),
    )
    assert rc_div == 3
    stdout_div = json.loads(capsys.readouterr().out)
    assert stdout_div["rust_lifecycle_exact_sha256_matched"] is False
    assert type(stdout_div["rust_lifecycle_us"]) is int and stdout_div["rust_lifecycle_us"] >= 1

    div_report = cli.strict_json_loads(out_div.read_bytes())
    assert isinstance(div_report, dict)
    _assert_no_floats(div_report)
    _assert_authority_locked(div_report)
    div_body = {k: v for k, v in div_report.items() if k != "report_sha256"}
    assert sha256_hex(canonical_json(div_body)) == div_report["report_sha256"]
    # Canonical Python model and config lags were NEVER mutated!
    assert div_report["lifecycle_model"] == py_model_canonical
    assert div_report["config"]["lags"] == [1, 2, 3, 5]

    rls_div = div_report["rust_lifecycle_shadow"]
    _assert_authority_locked(rls_div)
    assert rls_div["exact_model_sha256_matched"] is False
    assert rls_div["exact_dict_matched"] is False
    assert rls_div["python_model_sha256"] == py_model_canonical["model_sha256"]
    assert rls_div["rust_model_sha256"] != rls_div["python_model_sha256"]
    assert rls_div["mismatches_count"] >= 2

    # Case B: Unsealed field mutation (same model_sha256 string, broken seal) -> exit 3!
    class _BrokenSealBridge:
        def calibrate_opportunity_lifecycle(self, request: Mapping[str, Any]) -> dict[str, Any]:
            _ = request
            tampered = copy.deepcopy(py_model_canonical)
            tampered["pools"][EKUBO_ETH_RETH_POOL_ID]["observations_count"] = 999
            return tampered

    out_broken = tmp_path / "out_broken_seal.json"
    rc_broken = cli.main(
        [
            "--joint-shadow",
            str(joint_path),
            "--rust-lifecycle-mode",
            "shadow",
            "--out",
            str(out_broken),
        ],
        rust_bridge=_BrokenSealBridge(),
    )
    assert rc_broken == 3
    capsys.readouterr()
    broken_report = cli.strict_json_loads(out_broken.read_bytes())
    assert isinstance(broken_report, dict)
    assert broken_report["lifecycle_model"] == py_model_canonical
    assert broken_report["rust_lifecycle_shadow"]["exact_model_sha256_matched"] is False
    assert broken_report["rust_lifecycle_shadow"]["exact_dict_matched"] is False
    assert broken_report["rust_lifecycle_shadow"]["mismatches_count"] >= 2

    # Case C: Hostile mock returning float or unauthorized authority flag -> fail-closed ValueError!
    class _FloatLeakBridge:
        def calibrate_opportunity_lifecycle(self, request: Mapping[str, Any]) -> dict[str, Any]:
            _ = request
            bad = copy.deepcopy(py_model_canonical)
            bad["pool_count"] = 2.0
            return bad

    class _AuthorityEscalationBridge:
        def calibrate_opportunity_lifecycle(self, request: Mapping[str, Any]) -> dict[str, Any]:
            _ = request
            bad = copy.deepcopy(py_model_canonical)
            bad["execution_eligible"] = True
            return bad

    out_refused = tmp_path / "should_not_exist.json"
    with pytest.raises(ValueError, match="float leaked"):
        cli.main(
            [
                "--joint-shadow",
                str(joint_path),
                "--rust-lifecycle-mode",
                "shadow",
                "--out",
                str(out_refused),
            ],
            rust_bridge=_FloatLeakBridge(),
        )
    assert not out_refused.exists()

    with pytest.raises(ValueError, match="authority flag"):
        cli.main(
            [
                "--joint-shadow",
                str(joint_path),
                "--rust-lifecycle-mode",
                "shadow",
                "--out",
                str(out_refused),
            ],
            rust_bridge=_AuthorityEscalationBridge(),
        )
    assert not out_refused.exists()


def test_cli_rust_lifecycle_shadow_fail_closed_missing_library_and_bad_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing/bad native library fails closed BEFORE loading input files or writing --out."""
    missing_lib = tmp_path / "missing_liboasis_core.dylib"
    nonexistent_input = tmp_path / "nonexistent_joint.json"
    out_path = tmp_path / "never_created.json"

    with monkeypatch.context() as mp:
        mp.setenv("OASIS_CORE_LIB_PATH", str(missing_lib))
        mp.delenv("OASIS_FASTPATH_LIB", raising=False)
        with pytest.raises(FastpathUnavailableError):
            cli.main(
                [
                    "--joint-shadow",
                    str(nonexistent_input),
                    "--rust-lifecycle-mode",
                    "shadow",
                    "--out",
                    str(out_path),
                ]
            )
    assert not out_path.exists()

    # Invalid mode raises ValueError fail-closed.
    with pytest.raises(ValueError, match="rust_lifecycle_mode"):
        cli.analyze_opportunity_lifecycle(
            joint_shadow_path=nonexistent_input,
            rust_lifecycle_mode="live",
        )

    # Injected bridge lacking calibrate_opportunity_lifecycle fails closed.
    with pytest.raises(FastpathUnavailableError, match="calibrate_opportunity_lifecycle"):
        cli.analyze_opportunity_lifecycle(
            joint_shadow_path=nonexistent_input,
            rust_lifecycle_mode="shadow",
            rust_bridge=object(),  # type: ignore[arg-type]
        )

    # FastpathBridge missing _calibrate_opportunity_lifecycle_fn export fails closed.
    stub_bridge = FastpathBridge.__new__(FastpathBridge)
    stub_bridge._lib_path = missing_lib
    stub_bridge._calibrate_opportunity_lifecycle_fn = None
    with pytest.raises(FastpathUnavailableError, match="oasis_calibrate_opportunity_lifecycle"):
        cli.analyze_opportunity_lifecycle(
            joint_shadow_path=nonexistent_input,
            rust_lifecycle_mode="shadow",
            rust_bridge=stub_bridge,
        )


def test_cli_repeatable_multi_archive_merge_compat_and_conflict_rejection(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Repeatable archive flags merge cleanly, preserve Wave 31 compat, and reject conflicts."""
    ekubo_eth_in = ETH_REDEEMED_WEI - 85_000_000_000_000
    wsteth_eth_in = ETH_REDEEMED_WEI - 110_000_000_000_000

    # Archive 1 (Wave 30): blocks 0..5
    # Archive 2 (Wave 33): overlapping clean block 5, contiguous 6..7, plus gapped island 20..22!
    archive1_blocks = [
        _make_joint_block(
            BLOCK_BASE + idx,
            ekubo_eth_in_wei=ekubo_eth_in,
            primary_wsteth_eth_in_wei=wsteth_eth_in,
        )
        for idx in range(0, 6)
    ]
    archive2_indices = [5, 6, 7, 20, 21, 22]
    archive2_blocks = [
        _make_joint_block(
            BLOCK_BASE + idx,
            ekubo_eth_in_wei=ekubo_eth_in,
            primary_wsteth_eth_in_wei=wsteth_eth_in,
        )
        for idx in archive2_indices
    ]

    p1 = tmp_path / "wave30_joint.json"
    p2 = tmp_path / "wave33_joint.json"
    p1.write_bytes(canonical_json(_build_joint_shadow(archive1_blocks)))
    p2.write_bytes(canonical_json(_build_joint_shadow(archive2_blocks)))

    # 1) Single-path Wave 31/32 backward compatibility: CLI vs direct Path arg byte-identical,
    #    and NO "all_sources" key when <=1 path per kind is supplied.
    out_single = tmp_path / "single.json"
    rc_single = cli.main(["--joint-shadow", str(p1), "--out", str(out_single)])
    assert rc_single == 0
    capsys.readouterr()
    single_cli_report = cli.strict_json_loads(out_single.read_bytes())
    single_api_report = cli.analyze_opportunity_lifecycle(joint_shadow_path=p1)
    assert isinstance(single_cli_report, dict)
    assert single_cli_report == single_api_report
    assert set(single_cli_report["sources"]) == {"direct_shadow", "wsteth_shadow", "joint_shadow"}
    assert "all_sources" not in single_cli_report["sources"]

    # 2) Repeatable --joint-shadow merges both archives in one CLI invocation!
    out_multi = tmp_path / "multi.json"
    rc_multi = cli.main(
        [
            "--joint-shadow",
            str(p1),
            "--joint-shadow",
            str(p2),
            "--out",
            str(out_multi),
        ]
    )
    assert rc_multi == 0
    capsys.readouterr()
    multi_report = cli.strict_json_loads(out_multi.read_bytes())
    assert isinstance(multi_report, dict)
    _assert_no_floats(multi_report)
    _assert_authority_locked(multi_report)
    body = {k: v for k, v in multi_report.items() if k != "report_sha256"}
    assert sha256_hex(canonical_json(body)) == multi_report["report_sha256"]

    # Union of {0..5} U {5,6,7,20,21,22} = 11 unique blocks, 1 gap (7 -> 20).
    assert multi_report["merged_blocks_count"] == 11
    ekubo_prof = multi_report["lifecycle_model"]["pools"][EKUBO_ETH_RETH_POOL_ID]
    assert ekubo_prof["observations_count"] == 11
    assert ekubo_prof["block_gaps_count"] == 1
    # Contiguous pairs: (0..7 => 7 pairs) + (20..22 => 2 pairs) = 9 (gap 7->20 NEVER bridged!).
    assert ekubo_prof["contiguous_step_pairs"] == 9

    # Keep sources["joint_shadow"] as first source; sources["all_sources"] lists every archive.
    sources = multi_report["sources"]
    assert sources["direct_shadow"] is None
    assert sources["wsteth_shadow"] is None
    assert sources["joint_shadow"]["path"] == str(p1)
    assert sources["joint_shadow"]["blocks_count"] == 6
    assert "all_sources" in sources
    assert len(sources["all_sources"]) == 2
    assert sources["all_sources"][0] == sources["joint_shadow"]
    assert sources["all_sources"][1]["path"] == str(p2)
    assert sources["all_sources"][1]["blocks_count"] == 6

    # Python API with Sequence[Path] produces byte-identical output to CLI repeatable flags.
    api_multi = cli.analyze_opportunity_lifecycle(joint_shadow_path=[p1, p2])
    assert api_multi == multi_report

    # Repeatable --direct-shadow and --wsteth-shadow also merge cleanly with --rust-lifecycle-mode.
    d1_path = tmp_path / "direct_1.json"
    d2_path = tmp_path / "direct_2.json"
    w1_path = tmp_path / "wsteth_1.json"
    w2_path = tmp_path / "wsteth_2.json"
    d1_path.write_bytes(
        canonical_json(
            _build_direct_shadow(
                [
                    _make_direct_block(
                        BLOCK_BASE + idx,
                        ekubo_eth_in_wei=ekubo_eth_in,
                        univ4_eth_in_wei=ETH_REDEEMED_WEI - 60_000_000_000_000,
                    )
                    for idx in range(0, 3)
                ]
            )
        )
    )
    d2_path.write_bytes(
        canonical_json(
            _build_direct_shadow(
                [
                    _make_direct_block(
                        BLOCK_BASE + idx,
                        ekubo_eth_in_wei=ekubo_eth_in,
                        univ4_eth_in_wei=ETH_REDEEMED_WEI - 60_000_000_000_000,
                    )
                    for idx in range(3, 6)
                ]
            )
        )
    )
    w1_path.write_bytes(
        canonical_json(
            _build_wsteth_shadow(
                [
                    _make_wsteth_block(BLOCK_BASE + idx, primary_eth_in_wei=wsteth_eth_in)
                    for idx in range(0, 3)
                ]
            )
        )
    )
    w2_path.write_bytes(
        canonical_json(
            _build_wsteth_shadow(
                [
                    _make_wsteth_block(BLOCK_BASE + idx, primary_eth_in_wei=wsteth_eth_in)
                    for idx in range(3, 6)
                ]
            )
        )
    )
    out_all_kinds = tmp_path / "all_kinds_multi.json"
    rc_all_kinds = cli.main(
        [
            "--direct-shadow",
            str(d1_path),
            "--direct-shadow",
            str(d2_path),
            "--wsteth-shadow",
            str(w1_path),
            "--wsteth-shadow",
            str(w2_path),
            "--joint-shadow",
            str(p1),
            "--joint-shadow",
            str(p2),
            "--out",
            str(out_all_kinds),
        ]
    )
    assert rc_all_kinds == 0
    capsys.readouterr()
    all_kinds_report = cli.strict_json_loads(out_all_kinds.read_bytes())
    assert isinstance(all_kinds_report, dict)
    _assert_no_floats(all_kinds_report)
    _assert_authority_locked(all_kinds_report)
    assert all_kinds_report["merged_blocks_count"] == 11
    assert len(all_kinds_report["sources"]["all_sources"]) == 6
    assert all_kinds_report["sources"]["direct_shadow"]["path"] == str(d1_path)
    assert all_kinds_report["sources"]["wsteth_shadow"]["path"] == str(w1_path)
    assert all_kinds_report["sources"]["joint_shadow"]["path"] == str(p1)
    assert "rust_lifecycle_shadow" not in all_kinds_report

    # 3) Cross-archive conflict rejection on overlapping block 5 -> fail-closed ValueError!
    conflict_blocks = [
        _make_joint_block(
            BLOCK_BASE + 5,
            ekubo_eth_in_wei=ekubo_eth_in - 1_000_000_000_000,  # disagrees with p1 block 5!
            primary_wsteth_eth_in_wei=wsteth_eth_in,
        )
    ]
    p_conflict = tmp_path / "conflict_joint.json"
    p_conflict.write_bytes(canonical_json(_build_joint_shadow(conflict_blocks)))
    with pytest.raises(ValueError, match="conflicting observation"):
        cli.main(
            [
                "--joint-shadow",
                str(p1),
                "--joint-shadow",
                str(p_conflict),
                "--out",
                str(tmp_path / "conflict_out.json"),
            ]
        )

    # 4) Reject non-Path entries or empty sequence fail-closed.
    with pytest.raises(TypeError, match="joint_shadow_path"):
        cli.analyze_opportunity_lifecycle(joint_shadow_path="not_a_path")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="at least one of"):
        cli.analyze_opportunity_lifecycle(joint_shadow_path=[])
