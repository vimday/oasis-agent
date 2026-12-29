"""Unit & CLI tests for unified cross-venue rETH burn route arbiter and offline analyzer.

All test inputs, shadow reports, and ladders are 100% synthetic — zero network calls, zero RPC
requests, zero private keys, and zero floating-point arithmetic.
"""

import json
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_VENUE
from oasis_agent.fastpath.reth_burn_arbiter import (
    ARBITER_DECISION_SCHEMA,
    DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
    DEFAULT_DIRECT_EKUBO_GAS,
    DEFAULT_DIRECT_SPLIT_GAS,
    DEFAULT_DIRECT_UNIV4_GAS,
    DEFAULT_LIGHT_INVENTORY_GAS,
    DEFAULT_WSTETH_TWO_HOP_GAS,
    GWEI,
    ROUTE_FAMILIES,
    WAD,
    AntiSelfBidLedger,
    RethBurnRouteCandidate,
    arbitrate_reth_burn_routes,
    compute_base_fee_crossover_wei,
    evaluate_route_candidate,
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
from scripts import analyze_reth_route_arbiter as cli

PROBE_RETH_WEI = 100_000_000_000_000_000  # 0.1 rETH
EXCHANGE_RATE_WAD = 1_158_000_000_000_000_000  # 1.158 ETH / rETH
ETH_REDEEMED_WEI = (PROBE_RETH_WEI * EXCHANGE_RATE_WAD) // WAD  # 0.1158 ETH
BLOCK_BASE = 26_750_000


def _block_hash(block_number: int) -> str:
    return f"0x{block_number:064x}"


def _assert_no_floats(value: object, path: str = "$") -> None:
    """Recursively verify that no float appears anywhere in an arbiter or CLI output."""
    assert not isinstance(value, float), f"unexpected float at {path}: {value!r}"
    if isinstance(value, dict):
        for k, v in value.items():
            assert not isinstance(k, float), f"unexpected float key at {path}: {k!r}"
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _seal_ladder(ladder: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in ladder.items() if k != "ladder_sha256"}
    return {**body, "ladder_sha256": sha256_hex(canonical_json(body))}


def _build_direct_shadow_report(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    return build_shadow_report(
        {
            "schema": DIRECT_SHADOW_SCHEMA,
            "chain_id": 1,
            "source": "https://example.invalid/direct",
            "source_alias": "direct_fixture",
            "stop_reason": "max_blocks_reached",
            "fault": None,
            "requests_used": len(blocks) * 3,
            "request_cap": len(blocks) * 3 + 10,
            "polls_made": len(blocks),
            "rpc_cost_usd": "0",
            "blocks": blocks,
            "evidence": [],
            "execution_eligible": False,
            "release_permitted": False,
        }
    )


def _build_wsteth_shadow_report(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": cli.WSTETH_SHADOW_SCHEMA,
        "chain_id": 1,
        "source": "https://example.invalid/wsteth",
        "source_alias": "wsteth_forward",
        "stop_reason": "max_blocks_reached",
        "fault": None,
        "requests_used": len(blocks) * 3,
        "request_cap": len(blocks) * 3 + 10,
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


def _direct_block(
    block_number: int,
    *,
    base_fee_wei: int,
    ekubo_eth_in_wei: int,
    univ4_eth_in_wei: int,
    split_eth_in_wei: int | None = None,
    exchange_rate_wad: int = EXCHANGE_RATE_WAD,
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
                "total_extra_gas_wei": "0",
                "total_all_in_cost_wei": str(split_eth_in_wei),
                "effective_cost_wad": str((split_eth_in_wei * WAD) // PROBE_RETH_WEI),
                "spread_bps": 10,
                "legs": [
                    {
                        "venue": EKUBO_ETH_RETH_VENUE,
                        "protocol": "ekubo",
                        "reth_out_wei": str(PROBE_RETH_WEI // 2),
                        "eth_in_wei": str(split_eth_in_wei // 2),
                        "effective_cost_wad": str((split_eth_in_wei * WAD) // PROBE_RETH_WEI),
                        "marginal_gas_wei": "0",
                        "ticks_crossed": 0,
                    },
                    {
                        "venue": "univ4_eth_reth_c1acf514",
                        "protocol": "univ4",
                        "reth_out_wei": str(PROBE_RETH_WEI // 2),
                        "eth_in_wei": str(split_eth_in_wei - (split_eth_in_wei // 2)),
                        "effective_cost_wad": str((split_eth_in_wei * WAD) // PROBE_RETH_WEI),
                        "marginal_gas_wei": "0",
                        "ticks_crossed": 0,
                    },
                ],
                "best_single_venue": EKUBO_ETH_RETH_VENUE,
                "best_single_all_in_cost_wei": str(ekubo_eth_in_wei),
                "savings_vs_best_single_wei": str(max(0, ekubo_eth_in_wei - split_eth_in_wei)),
                "is_split": True,
                "feasible": True,
                "reasons": [],
                "execution_eligible": False,
                "release_permitted": False,
            }
        )
    return {
        "block_number": block_number,
        "block_hash": _block_hash(block_number),
        "base_fee_wei": str(base_fee_wei),
        "exchange_rate_wad": str(exchange_rate_wad),
        "direct_quote_capture": {
            "quotes": quotes,
            "ladder": ladder,
        },
        "split_routing_ladder": split_ladder,
    }


def _wsteth_block(
    block_number: int,
    *,
    base_fee_wei: int,
    primary_eth_in_wei: int,
    secondary_eth_in_wei: int | None = None,
    exchange_rate_wad: int = EXCHANGE_RATE_WAD,
) -> dict[str, Any]:
    # Deliberately set wsteth_intermediate_wei much lower than eth_in_wei (since 1 wstETH > 1 ETH)
    # to prove the analyzer NEVER misreads wstETH units as ETH wei!
    bogus_wsteth_intermediate = primary_eth_in_wei - 20_000_000_000_000_000
    quotes: list[dict[str, Any]] = [
        {
            "leg1_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
            "leg2_pool_id": UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
            "leg2_venue": "univ4_wsteth_reth_f24af07c",
            "reth_out_wei": str(PROBE_RETH_WEI),
            "wsteth_intermediate_wei": str(bogus_wsteth_intermediate),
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
    ladder = _seal_ladder(
        {
            "schema": "reth_wsteth_two_hop_ladder.v1",
            "probe_size_reth_wei": str(PROBE_RETH_WEI),
            "levels": [
                {
                    "reth_out_wei": str(PROBE_RETH_WEI),
                    "best_v4_pool_id": UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                    "best_eth_in_wei": str(primary_eth_in_wei),
                    "best_wsteth_intermediate_wei": str(bogus_wsteth_intermediate),
                    "best_status": "quoted",
                    "quotes": quotes,
                }
            ],
        }
    )
    return {
        "block_number": block_number,
        "block_hash": _block_hash(block_number),
        "base_fee_wei": str(base_fee_wei),
        "exchange_rate_wad": str(exchange_rate_wad),
        "ladder": ladder,
    }


# ---------------------------------------------------------------------------
# 1. Exact Pure-Integer EV, Bid Capacity, Tie-Breaking & Sealing Tests
# ---------------------------------------------------------------------------


def test_canonical_constants_and_zero_float_evaluation() -> None:
    assert ARBITER_DECISION_SCHEMA == "oasis.reth-burn-route-arbiter.v1"
    assert ROUTE_FAMILIES == ("direct_single", "direct_split", "wsteth_two_hop", "light_inventory")
    assert DEFAULT_LIGHT_INVENTORY_GAS == 144_500
    assert DEFAULT_DIRECT_EKUBO_GAS == 181_900
    assert DEFAULT_DIRECT_UNIV4_GAS == 207_000
    assert DEFAULT_DIRECT_SPLIT_GAS == 265_000
    assert DEFAULT_WSTETH_TWO_HOP_GAS == 271_555
    assert DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS == 419_655

    base_fee_wei = 100_000_000  # 0.1 Gwei
    cand = RethBurnRouteCandidate(
        route_id="direct_ekubo",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID.upper(),),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 100_000_000_000_000,  # 100e12 wei gross spread
        gas_used=DEFAULT_DIRECT_EKUBO_GAS,
        bribe_wei=10_000_000_000_000,
        extra_cost_wei=5_000_000_000_000,
        opportunity_cost_wei=1_000_000_000_000,
        win_prob_bps=7_500,
        revert_prob_bps=1_500,
        revert_gas_used=0,  # defaults to gas_used when revert_prob_bps > 0
    )
    # Pool IDs are normalized to lowercase.
    assert cand.pool_ids == (EKUBO_ETH_RETH_POOL_ID.lower(),)
    assert cand.effective_revert_gas_used == DEFAULT_DIRECT_EKUBO_GAS

    ev = evaluate_route_candidate(
        cand,
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=EXCHANGE_RATE_WAD,
        base_fee_wei=base_fee_wei,
        min_net_profit_wei=1,
        max_bribe_share_bps=9_500,
    )
    expected_gas_cost = DEFAULT_DIRECT_EKUBO_GAS * base_fee_wei
    expected_net_before = 100_000_000_000_000 - expected_gas_cost - 5_000_000_000_000
    expected_net_after = expected_net_before - 10_000_000_000_000
    expected_raw_bid = expected_net_before - 1
    expected_policy_bribe = min(expected_raw_bid, (expected_net_before * 9_500) // 10_000)
    expected_ev_exact = (
        Fraction(7_500, 10_000) * expected_net_after
        - Fraction(1_500, 10_000) * expected_gas_cost
        - 1_000_000_000_000
    )

    assert ev.eth_redeemed_wei == ETH_REDEEMED_WEI
    assert ev.gross_spread_wei == 100_000_000_000_000
    assert ev.gas_cost_wei == expected_gas_cost
    assert ev.net_before_bribe_wei == expected_net_before
    assert ev.net_after_bribe_wei == expected_net_after
    assert ev.raw_max_bid_capacity_wei == expected_raw_bid
    assert ev.max_bid_capacity_wei == expected_raw_bid
    assert ev.policy_max_bribe_wei == expected_policy_bribe
    assert ev.bribe_within_policy_cap is True
    assert ev.effective_revert_gas_used == DEFAULT_DIRECT_EKUBO_GAS
    assert ev.ev_exact == expected_ev_exact
    assert ev.ev_floor_wei == expected_ev_exact.numerator // expected_ev_exact.denominator
    assert ev.eligible is True
    assert ev.rejection_reason is None
    _assert_no_floats(ev.to_dict())


def test_exact_ev_floor_rounding_and_explicit_revert_gas() -> None:
    # Fractional EV = +1/2 wei -> floor is 0 -> rejected with non_positive_ev.
    half_wei_cand = RethBurnRouteCandidate(
        route_id="half_wei",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 1,
        gas_used=1,
        win_prob_bps=5_000,
        revert_prob_bps=0,
    )
    ev_half = evaluate_route_candidate(
        half_wei_cand,
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=EXCHANGE_RATE_WAD,
        base_fee_wei=0,
        min_net_profit_wei=1,
    )
    assert ev_half.ev_exact == Fraction(1, 2)
    assert ev_half.ev_floor_wei == 0
    assert ev_half.eligible is False
    assert ev_half.rejection_reason == "non_positive_ev"

    # Negative fractional EV = -1/2 wei -> floor is -1 (never truncated toward 0).
    neg_half_cand = RethBurnRouteCandidate(
        route_id="neg_half",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 10,
        gas_used=100,
        win_prob_bps=5_000,
        revert_prob_bps=5_000,
        revert_gas_used=11,  # explicit revert gas overrides gas_used
    )
    ev_neg = evaluate_route_candidate(
        neg_half_cand,
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=EXCHANGE_RATE_WAD,
        base_fee_wei=1,
        min_net_profit_wei=0,
    )
    # net_before = 10 - 100 = -90; ev = 0.5*(-90) - 0.5*11 = -50.5 -> floor -51
    assert ev_neg.effective_revert_gas_used == 11
    assert ev_neg.ev_exact == Fraction(-101, 2)
    assert ev_neg.ev_floor_wei == -51
    assert ev_neg.raw_max_bid_capacity_wei == 0
    assert ev_neg.policy_max_bribe_wei == 0
    assert ev_neg.eligible is False
    assert ev_neg.rejection_reason == "net_before_bribe_below_minimum"


def test_deterministic_tie_breaking_and_sealed_decision_verification() -> None:
    # Two candidates with identical ev_floor_wei (500) where exact Fraction breaks tie:
    # cand_a: net=1001, win_prob=5000 -> ev_exact = 500.5, floor = 500
    # cand_b: net=1000, win_prob=5000 -> ev_exact = 500.0, floor = 500
    cand_a = RethBurnRouteCandidate(
        route_id="z_exact_frac_winner",
        route_family="direct_single",
        path_tier="slow",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 1_001,
        gas_used=DEFAULT_DIRECT_UNIV4_GAS,
        win_prob_bps=5_000,
    )
    cand_b = RethBurnRouteCandidate(
        route_id="a_exact_int_loser",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 1_000,
        gas_used=DEFAULT_DIRECT_EKUBO_GAS,
        win_prob_bps=5_000,
    )
    decision = arbitrate_reth_burn_routes(
        block_number=BLOCK_BASE,
        block_hash=_block_hash(BLOCK_BASE),
        collateral_epoch_id="epoch:tiebreak:1",
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=EXCHANGE_RATE_WAD,
        base_fee_wei=0,
        candidates=[cand_b, cand_a],
    )
    assert decision.selected is not None
    assert decision.selected.candidate.route_id == "z_exact_frac_winner"
    payload = decision.to_dict()
    _assert_no_floats(payload)
    assert verify_decision_seal(payload) is True
    assert payload["execution_eligible"] is False
    assert payload["release_permitted"] is False
    assert payload["promotion_evaluated"] is False
    assert payload["counts_toward_direct_5bps_gate"] is False

    # Tampering with any field or authority flag fails verification fail-closed.
    tampered = dict(payload)
    tampered["base_fee_wei"] = 1
    assert verify_decision_seal(tampered) is False
    tampered_auth = dict(payload)
    tampered_auth["execution_eligible"] = True
    assert verify_decision_seal(tampered_auth) is False

    # Now tie EV & bid capacity & gas -> "fast" beats "slow", then lexicographical route_id.
    c_slow = RethBurnRouteCandidate(
        route_id="a_slow",
        route_family="direct_single",
        path_tier="slow",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 1_000,
        gas_used=DEFAULT_DIRECT_EKUBO_GAS,
    )
    c_fast_b = RethBurnRouteCandidate(
        route_id="b_fast",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 1_000,
        gas_used=DEFAULT_DIRECT_EKUBO_GAS,
    )
    c_fast_a = RethBurnRouteCandidate(
        route_id="a_fast",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 1_000,
        gas_used=DEFAULT_DIRECT_EKUBO_GAS,
    )
    dec2 = arbitrate_reth_burn_routes(
        block_number=BLOCK_BASE,
        block_hash=_block_hash(BLOCK_BASE),
        collateral_epoch_id="epoch:tiebreak:2",
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=EXCHANGE_RATE_WAD,
        base_fee_wei=0,
        candidates=[c_slow, c_fast_b, c_fast_a],
    )
    assert [item.candidate.route_id for item in dec2.ranked_eligible] == [
        "a_fast",
        "b_fast",
        "a_slow",
    ]


# ---------------------------------------------------------------------------
# 2. Real Gas-War Base-Fee Crossover Physics Tests
# ---------------------------------------------------------------------------


def test_gas_war_crossover_physics_direct_vs_wsteth_89655_gas() -> None:
    """Real gas delta 89,655 (271,555 vs 181,900): wstETH wins at 0.05 Gwei, Ekubo at 0.6 Gwei."""
    direct_ekubo = RethBurnRouteCandidate(
        route_id="direct_single:ekubo",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 200_000_000_000_000,  # 200e12 wei spread
        gas_used=DEFAULT_DIRECT_EKUBO_GAS,  # 181,900
    )
    wsteth_two_hop = RethBurnRouteCandidate(
        route_id="wsteth_two_hop:0xf24af07c",
        route_family="wsteth_two_hop",
        path_tier="slow",
        venue="wsteth_two_hop:0xf24af07c",
        pool_ids=(EKUBO_ETH_WSTETH_POOL_ID, UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 230_000_000_000_000,  # 30e12 wei better pre-gas price
        gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,  # 271,555 (delta = 89,655)
    )

    xover = compute_base_fee_crossover_wei(direct_ekubo, wsteth_two_hop)
    xover_rev = compute_base_fee_crossover_wei(wsteth_two_hop, direct_ekubo)
    _assert_no_floats(xover)
    _assert_no_floats(xover_rev)

    assert xover["dominance"] == "crossover"
    assert xover["lower_gas_route_id"] == "direct_single:ekubo"
    assert xover["higher_gas_route_id"] == "wsteth_two_hop:0xf24af07c"
    assert xover_rev["dominance"] == "crossover"
    assert xover_rev["crossover_base_fee_wei"] == xover["crossover_base_fee_wei"]
    assert xover_rev["crossover_exact_wei"] == xover["crossover_exact_wei"]

    exact = Fraction(
        xover["crossover_exact_wei"]["numerator"], xover["crossover_exact_wei"]["denominator"]
    )
    assert exact == Fraction(30_000_000_000_000, 89_655)
    # Verify exact rational identity: net(A; f*) == net(B; f*).
    net_a_exact = (ETH_REDEEMED_WEI - direct_ekubo.eth_in_wei) - direct_ekubo.gas_used * exact
    net_b_exact = (ETH_REDEEMED_WEI - wsteth_two_hop.eth_in_wei) - wsteth_two_hop.gas_used * exact
    assert net_a_exact == net_b_exact

    c_wei: int = xover["crossover_base_fee_wei"]
    assert 300_000_000 < c_wei < 400_000_000  # ~0.3346 Gwei

    # At 0.05 Gwei and at (crossover - 1 wei): higher-gas wstETH wins!
    for bf in (50_000_000, c_wei - 1):
        dec = arbitrate_reth_burn_routes(
            block_number=BLOCK_BASE,
            block_hash=_block_hash(BLOCK_BASE),
            collateral_epoch_id=f"epoch:bf:{bf}",
            reth_burn_wei=PROBE_RETH_WEI,
            exchange_rate_wad=EXCHANGE_RATE_WAD,
            base_fee_wei=bf,
            candidates=[direct_ekubo, wsteth_two_hop],
        )
        assert dec.selected is not None
        assert dec.selected.candidate.route_id == "wsteth_two_hop:0xf24af07c"

    # At crossover_base_fee_wei and at 0.60 Gwei: lower-gas direct Ekubo overtakes!
    for bf in (c_wei, 600_000_000):
        dec = arbitrate_reth_burn_routes(
            block_number=BLOCK_BASE,
            block_hash=_block_hash(BLOCK_BASE),
            collateral_epoch_id=f"epoch:bf:{bf}",
            reth_burn_wei=PROBE_RETH_WEI,
            exchange_rate_wad=EXCHANGE_RATE_WAD,
            base_fee_wei=bf,
            candidates=[direct_ekubo, wsteth_two_hop],
        )
        assert dec.selected is not None
        assert dec.selected.candidate.route_id == "direct_single:ekubo"


def test_gas_war_crossover_physics_35000_gas_and_dominance_modes() -> None:
    """Exact 35,000 gas delta crossover at 0.40 Gwei plus always_a/always_b/identical checks."""
    light_inv = RethBurnRouteCandidate(
        route_id="light_inventory",
        route_family="light_inventory",
        path_tier="fast",
        venue="light_inventory",
        pool_ids=(),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 200_000_000_000_000,
        gas_used=DEFAULT_LIGHT_INVENTORY_GAS,  # 144,500
        extra_cost_wei=14_000_000_000_000,  # 14e12 wei refill/hedge cost
        requires_inventory_reth_wei=PROBE_RETH_WEI,
    )
    direct_fast = RethBurnRouteCandidate(
        route_id="direct_179500",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 200_000_000_000_000,
        gas_used=DEFAULT_LIGHT_INVENTORY_GAS + 35_000,  # delta_gas = 35,000
    )
    xover = compute_base_fee_crossover_wei(direct_fast, light_inv)
    assert xover["dominance"] == "crossover"
    assert xover["crossover_base_fee_wei"] == 400_000_000  # Exact 0.40 Gwei
    assert xover["crossover_exact_wei"] == {"numerator": 400_000_000, "denominator": 1}

    # 0.30 Gwei -> direct wins; exact 0.40 Gwei (gas tiebreak) & 0.60 Gwei -> light wins.
    dec_low = arbitrate_reth_burn_routes(
        block_number=BLOCK_BASE,
        block_hash=_block_hash(BLOCK_BASE),
        collateral_epoch_id="epoch:35k:low",
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=EXCHANGE_RATE_WAD,
        base_fee_wei=300_000_000,
        candidates=[direct_fast, light_inv],
        inventory_reth_wei=PROBE_RETH_WEI,
    )
    assert dec_low.selected is not None
    assert dec_low.selected.candidate.route_id == "direct_179500"

    for high_bf in (400_000_000, 600_000_000):
        dec_hi = arbitrate_reth_burn_routes(
            block_number=BLOCK_BASE,
            block_hash=_block_hash(BLOCK_BASE),
            collateral_epoch_id=f"epoch:35k:{high_bf}",
            reth_burn_wei=PROBE_RETH_WEI,
            exchange_rate_wad=EXCHANGE_RATE_WAD,
            base_fee_wei=high_bf,
            candidates=[direct_fast, light_inv],
            inventory_reth_wei=PROBE_RETH_WEI,
        )
        assert dec_hi.selected is not None
        assert dec_hi.selected.candidate.route_id == "light_inventory"

    # Dominance branches: always_a, always_b, identical (both unequal gas and equal gas).
    cheaper_and_lower_gas = RethBurnRouteCandidate(
        route_id="dom_a",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 250_000_000_000_000,
        gas_used=170_000,  # strictly lower than direct_fast (179,500)
    )
    assert compute_base_fee_crossover_wei(cheaper_and_lower_gas, direct_fast)["dominance"] == (
        "always_a"
    )
    assert compute_base_fee_crossover_wei(direct_fast, cheaper_and_lower_gas)["dominance"] == (
        "always_b"
    )
    same_gas_worse = RethBurnRouteCandidate(
        route_id="same_gas_b",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - 100_000_000_000_000,
        gas_used=170_000,
    )
    assert compute_base_fee_crossover_wei(cheaper_and_lower_gas, same_gas_worse)["dominance"] == (
        "always_a"
    )
    assert compute_base_fee_crossover_wei(same_gas_worse, cheaper_and_lower_gas)["dominance"] == (
        "always_b"
    )
    assert compute_base_fee_crossover_wei(cheaper_and_lower_gas, cheaper_and_lower_gas)[
        "dominance"
    ] == ("identical")


# ---------------------------------------------------------------------------
# 3. Bidirectional Anti-Self-Bidding Ledger Tests
# ---------------------------------------------------------------------------


def _make_decision(
    *,
    block_number: int,
    epoch_id: str,
    route_id: str,
    route_family: str = "direct_single",
    path_tier: str = "fast",
    pool_ids: tuple[str, ...] = (EKUBO_ETH_RETH_POOL_ID,),
    spread_wei: int = 200_000_000_000_000,
    gas_used: int = DEFAULT_DIRECT_EKUBO_GAS,
    base_fee_wei: int = 50_000_000,
    inventory_reth_wei: int = PROBE_RETH_WEI,
) -> Any:
    req_inv = PROBE_RETH_WEI if route_family == "light_inventory" else 0
    cand = RethBurnRouteCandidate(
        route_id=route_id,
        route_family=route_family,  # type: ignore[arg-type]
        path_tier=path_tier,  # type: ignore[arg-type]
        venue=route_id,
        pool_ids=pool_ids,
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=ETH_REDEEMED_WEI - spread_wei,
        gas_used=gas_used,
        requires_inventory_reth_wei=req_inv,
    )
    return arbitrate_reth_burn_routes(
        block_number=block_number,
        block_hash=_block_hash(block_number),
        collateral_epoch_id=epoch_id,
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=EXCHANGE_RATE_WAD,
        base_fee_wei=base_fee_wei,
        candidates=[cand],
        inventory_reth_wei=inventory_reth_wei,
    )


def test_anti_self_bid_bidirectional_unlocked_replacement_and_pool_swap() -> None:
    ledger = AntiSelfBidLedger(min_replacement_gain_wei=1)

    # Fast arrives first (unlocked) on pool Ekubo.
    fast_dec = _make_decision(
        block_number=BLOCK_BASE,
        epoch_id="epoch:1",
        route_id="fast_ekubo",
        path_tier="fast",
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        spread_wei=200_000_000_000_000,
    )
    adm1 = ledger.try_admit(fast_dec)
    assert adm1.admitted is True
    assert adm1.action == "admitted"
    assert adm1.submitted_locked is False

    # Same route duplicate is rejected.
    dup = ledger.try_admit(fast_dec)
    assert dup.admitted is False
    assert dup.reason == "duplicate_collateral_epoch"

    # Slow challenger with LOWER EV is rejected.
    slow_worse = _make_decision(
        block_number=BLOCK_BASE,
        epoch_id="epoch:1",
        route_id="slow_wsteth_worse",
        route_family="wsteth_two_hop",
        path_tier="slow",
        pool_ids=(EKUBO_ETH_WSTETH_POOL_ID, UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
        spread_wei=150_000_000_000_000,
        gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
    )
    rej_low = ledger.try_admit(slow_worse)
    assert rej_low.admitted is False
    assert rej_low.reason == "lower_or_equal_ev_than_incumbent"

    # Slow challenger with HIGHER EV atomically replaces fast incumbent and frees Ekubo pool!
    slow_better = _make_decision(
        block_number=BLOCK_BASE,
        epoch_id="epoch:1",
        route_id="slow_wsteth_better",
        route_family="wsteth_two_hop",
        path_tier="slow",
        pool_ids=(EKUBO_ETH_WSTETH_POOL_ID, UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
        spread_wei=300_000_000_000_000,
        gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
    )
    rep = ledger.try_admit(slow_better)
    assert rep.admitted is True
    assert rep.action == "replaced"
    assert rep.replaced_route_id == "fast_ekubo"
    assert rep.route_id == "slow_wsteth_better"

    # Old pool (Ekubo ETH/rETH) was released, so a DIFFERENT epoch in same block can now use it!
    other_epoch = _make_decision(
        block_number=BLOCK_BASE,
        epoch_id="epoch:2",
        route_id="epoch2_ekubo",
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        spread_wei=200_000_000_000_000,
    )
    adm2 = ledger.try_admit(other_epoch)
    assert adm2.admitted is True

    # Symmetric reverse direction: slow-first (unlocked) on epoch:3 replaced by superior fast!
    slow_first = _make_decision(
        block_number=BLOCK_BASE + 1,
        epoch_id="epoch:3",
        route_id="slow_first",
        route_family="wsteth_two_hop",
        path_tier="slow",
        pool_ids=(EKUBO_ETH_WSTETH_POOL_ID, UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
        spread_wei=200_000_000_000_000,
        gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
    )
    assert ledger.try_admit(slow_first).admitted is True

    fast_better = _make_decision(
        block_number=BLOCK_BASE + 1,
        epoch_id="epoch:3",
        route_id="fast_better",
        route_family="direct_single",
        path_tier="fast",
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        spread_wei=250_000_000_000_000,
        gas_used=DEFAULT_DIRECT_EKUBO_GAS,
    )
    rep2 = ledger.try_admit(fast_better)
    assert rep2.admitted is True
    assert rep2.action == "replaced"
    assert rep2.replaced_route_id == "slow_first"
    _assert_no_floats(ledger.summary())


def test_anti_self_bid_bidirectional_inflight_lock_and_shared_pool_contention() -> None:
    ledger = AntiSelfBidLedger()

    # Fast-first locked immediately -> superior slow MUST be rejected.
    fast_dec = _make_decision(
        block_number=BLOCK_BASE,
        epoch_id="epoch:fast_locked",
        route_id="fast_locked",
        path_tier="fast",
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        spread_wei=200_000_000_000_000,
    )
    assert ledger.try_admit(fast_dec, mark_submitted=True).submitted_locked is True

    slow_huge = _make_decision(
        block_number=BLOCK_BASE,
        epoch_id="epoch:fast_locked",
        route_id="slow_huge",
        route_family="wsteth_two_hop",
        path_tier="slow",
        pool_ids=(EKUBO_ETH_WSTETH_POOL_ID, UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
        spread_wei=900_000_000_000_000,
        gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
    )
    rej_fast_locked = ledger.try_admit(slow_huge)
    assert rej_fast_locked.admitted is False
    assert rej_fast_locked.reason == "submission_in_flight_locked"

    # Slow-first admitted then locked via lock_submitted() -> superior fast MUST be rejected.
    slow_dec = _make_decision(
        block_number=BLOCK_BASE,
        epoch_id="epoch:slow_locked",
        route_id="slow_locked",
        route_family="wsteth_two_hop",
        path_tier="slow",
        pool_ids=(EKUBO_ETH_WSTETH_POOL_ID, UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
        spread_wei=200_000_000_000_000,
        gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
    )
    assert ledger.try_admit(slow_dec).admitted is True
    locked_res = ledger.lock_submitted(BLOCK_BASE, "epoch:slow_locked")
    assert locked_res.submitted_locked is True

    # Double-lock fails closed.
    with pytest.raises(ValueError, match="already submitted_locked"):
        ledger.lock_submitted(BLOCK_BASE, "epoch:slow_locked")

    fast_huge = _make_decision(
        block_number=BLOCK_BASE,
        epoch_id="epoch:slow_locked",
        route_id="fast_huge",
        path_tier="fast",
        pool_ids=(UNIV4_C1ACF514_POOL_ID,),
        spread_wei=900_000_000_000_000,
    )
    rej_slow_locked = ledger.try_admit(fast_huge)
    assert rej_slow_locked.admitted is False
    assert rej_slow_locked.reason == "submission_in_flight_locked"

    # Cross-epoch shared pool contention in the SAME block is blocked.
    cross_epoch = _make_decision(
        block_number=BLOCK_BASE,
        epoch_id="epoch:third",
        route_id="steal_ekubo",
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        spread_wei=500_000_000_000_000,
    )
    rej_pool = ledger.try_admit(cross_epoch)
    assert rej_pool.admitted is False
    assert rej_pool.reason == "shared_pool_contention"
    assert rej_pool.conflicting_pool_ids == (EKUBO_ETH_RETH_POOL_ID,)

    # Atomic replacement failure on foreign pool contention leaves incumbent intact.
    unlocked_epoch = _make_decision(
        block_number=BLOCK_BASE,
        epoch_id="epoch:unlocked_u4",
        route_id="u4_incumbent",
        pool_ids=(UNIV4_C1ACF514_POOL_ID,),
        spread_wei=200_000_000_000_000,
    )
    assert ledger.try_admit(unlocked_epoch).admitted is True
    split_conflict = _make_decision(
        block_number=BLOCK_BASE,
        epoch_id="epoch:unlocked_u4",
        route_id="split_stealing_ekubo",
        route_family="direct_split",
        path_tier="slow",
        pool_ids=(UNIV4_C1ACF514_POOL_ID, EKUBO_ETH_RETH_POOL_ID),
        spread_wei=800_000_000_000_000,
        gas_used=DEFAULT_DIRECT_SPLIT_GAS,
    )
    rej_atomic = ledger.try_admit(split_conflict)
    assert rej_atomic.admitted is False
    assert rej_atomic.reason == "shared_pool_contention"
    # Incumbent remains intact!
    inc = ledger.get_reservation(BLOCK_BASE, "epoch:unlocked_u4")
    assert inc is not None
    assert inc.route_id == "u4_incumbent"

    # Ineligible decision is rejected with no_eligible_route without mutating state.
    ineligible_dec = arbitrate_reth_burn_routes(
        block_number=BLOCK_BASE,
        block_hash=_block_hash(BLOCK_BASE),
        collateral_epoch_id="epoch:none",
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=EXCHANGE_RATE_WAD,
        base_fee_wei=50_000_000,
        candidates=[],
    )
    rej_inelig = ledger.try_admit(ineligible_dec)
    assert rej_inelig.admitted is False
    assert rej_inelig.reason == "no_eligible_route"

    # Unknown lock / release fail closed; valid release frees pool for reuse.
    with pytest.raises(ValueError, match="unknown reservation"):
        ledger.lock_submitted(BLOCK_BASE, "epoch:missing")
    with pytest.raises(ValueError, match="unknown reservation"):
        ledger.release(BLOCK_BASE, "epoch:missing")

    released = ledger.release(BLOCK_BASE, "epoch:fast_locked")
    assert released.route_id == "fast_locked"
    assert ledger.try_admit(cross_epoch).admitted is True

    # light_inventory (pool_ids=()) reserves its epoch without locking DEX pools.
    inv_dec = _make_decision(
        block_number=BLOCK_BASE + 2,
        epoch_id="epoch:inv",
        route_id="light_inventory",
        route_family="light_inventory",
        path_tier="fast",
        pool_ids=(),
        gas_used=DEFAULT_LIGHT_INVENTORY_GAS,
        spread_wei=200_000_000_000_000,
    )
    assert ledger.try_admit(inv_dec, mark_submitted=True).admitted is True
    # Same-epoch self-bid against locked light_inventory is still blocked.
    same_epoch_dex = _make_decision(
        block_number=BLOCK_BASE + 2,
        epoch_id="epoch:inv",
        route_id="late_ekubo",
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        spread_wei=500_000_000_000_000,
    )
    rej_inv_self = ledger.try_admit(same_epoch_dex)
    assert rej_inv_self.admitted is False
    assert rej_inv_self.reason == "submission_in_flight_locked"
    # Distinct epoch in the same block can still use Ekubo freely.
    other_epoch_dex = _make_decision(
        block_number=BLOCK_BASE + 2,
        epoch_id="epoch:other",
        route_id="other_ekubo",
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        spread_wei=200_000_000_000_000,
    )
    assert ledger.try_admit(other_epoch_dex).admitted is True

    summary = ledger.summary()
    assert summary["self_bid_collisions_admitted"] == 0
    assert summary["self_bid_collisions_prevented"] == 5
    _assert_no_floats(summary)


# ---------------------------------------------------------------------------
# 4. Hostile Fail-Closed Validation Tests
# ---------------------------------------------------------------------------


def test_hostile_fail_closed_validation() -> None:
    base_kwargs: dict[str, Any] = {
        "route_id": "valid_route",
        "route_family": "direct_single",
        "path_tier": "fast",
        "venue": EKUBO_ETH_RETH_VENUE,
        "pool_ids": (EKUBO_ETH_RETH_POOL_ID,),
        "reth_burn_wei": PROBE_RETH_WEI,
        "eth_in_wei": ETH_REDEEMED_WEI - 10_000_000_000_000,
        "gas_used": DEFAULT_DIRECT_EKUBO_GAS,
    }

    # Bools and floats rejected on numeric fields.
    for field_name in (
        "reth_burn_wei",
        "eth_in_wei",
        "gas_used",
        "bribe_wei",
        "extra_cost_wei",
        "opportunity_cost_wei",
        "win_prob_bps",
        "revert_prob_bps",
        "revert_gas_used",
        "requires_inventory_reth_wei",
    ):
        with pytest.raises(TypeError):
            RethBurnRouteCandidate(**{**base_kwargs, field_name: True})
        with pytest.raises(TypeError):
            RethBurnRouteCandidate(**{**base_kwargs, field_name: 1.0})

    # Negative costs rejected.
    for neg_field in ("bribe_wei", "extra_cost_wei", "opportunity_cost_wei", "revert_gas_used"):
        with pytest.raises(ValueError):
            RethBurnRouteCandidate(**{**base_kwargs, neg_field: -1})

    # win_prob + revert_prob > 10_000 rejected.
    with pytest.raises(ValueError, match="must be <="):
        RethBurnRouteCandidate(**{**base_kwargs, "win_prob_bps": 6_000, "revert_prob_bps": 4_001})

    # Unknown family, unknown tier, empty pool_ids on non-inventory, duplicate pool_ids rejected.
    with pytest.raises(ValueError, match="route_family"):
        RethBurnRouteCandidate(**{**base_kwargs, "route_family": "unknown_family"})
    with pytest.raises(ValueError, match="path_tier"):
        RethBurnRouteCandidate(**{**base_kwargs, "path_tier": "medium"})
    with pytest.raises(ValueError, match="requires non-empty pool_ids"):
        RethBurnRouteCandidate(**{**base_kwargs, "pool_ids": ()})
    with pytest.raises(ValueError, match="duplicate pool_id"):
        RethBurnRouteCandidate(
            **{**base_kwargs, "pool_ids": (EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_POOL_ID.upper())}
        )
    with pytest.raises(ValueError, match="light_inventory"):
        RethBurnRouteCandidate(
            **{
                **base_kwargs,
                "route_family": "light_inventory",
                "pool_ids": (),
                "requires_inventory_reth_wei": PROBE_RETH_WEI - 1,
            }
        )

    # Insufficient inventory marks route ineligible with exact reason.
    light_cand = RethBurnRouteCandidate(
        **{
            **base_kwargs,
            "route_id": "inv_route",
            "route_family": "light_inventory",
            "pool_ids": (),
            "requires_inventory_reth_wei": PROBE_RETH_WEI,
        }
    )
    ev_no_inv = evaluate_route_candidate(
        light_cand,
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=EXCHANGE_RATE_WAD,
        base_fee_wei=50_000_000,
        inventory_reth_wei=PROBE_RETH_WEI - 1,
    )
    assert ev_no_inv.inventory_ok is False
    assert ev_no_inv.eligible is False
    assert ev_no_inv.rejection_reason == "insufficient_reth_inventory"

    # Mismatched burn size fails closed.
    valid_cand = RethBurnRouteCandidate(**base_kwargs)
    with pytest.raises(ValueError, match="does not match arbitration reth_burn_wei"):
        evaluate_route_candidate(
            valid_cand,
            reth_burn_wei=PROBE_RETH_WEI + 1,
            exchange_rate_wad=EXCHANGE_RATE_WAD,
            base_fee_wei=50_000_000,
        )
    other_size = RethBurnRouteCandidate(**{**base_kwargs, "reth_burn_wei": PROBE_RETH_WEI * 2})
    with pytest.raises(ValueError, match="mismatched reth_burn_wei"):
        compute_base_fee_crossover_wei(valid_cand, other_size)

    # Duplicate route_id in arbitration fails closed.
    with pytest.raises(ValueError, match="duplicate route_id"):
        arbitrate_reth_burn_routes(
            block_number=BLOCK_BASE,
            block_hash=_block_hash(BLOCK_BASE),
            collateral_epoch_id="epoch:dup",
            reth_burn_wei=PROBE_RETH_WEI,
            exchange_rate_wad=EXCHANGE_RATE_WAD,
            base_fee_wei=50_000_000,
            candidates=[valid_cand, valid_cand],
        )


# ---------------------------------------------------------------------------
# 5. Offline CLI (scripts/analyze_reth_route_arbiter.py) End-to-End Tests
# ---------------------------------------------------------------------------


def test_cli_overlapping_direct_and_wsteth_with_gas_regime_shifts(tmp_path: Path) -> None:
    # Overlapping blocks 26_750_000 and 26_750_001:
    # - wstETH two-hop (271,555 gas) is 30e12 wei cheaper pre-gas than direct Ekubo (181,900 gas)
    #   -> crossover ~0.3346 Gwei (wstETH wins at 0.05 & 0.3 Gwei, Ekubo wins at 0.6 Gwei!).
    # - With light_inventory (144,500 gas, 5 bps refill ~57.8e12 wei over best DEX):
    #   vs Ekubo (delta_gas = 37,400): crossover ~0.74 Gwei (light_inventory overtakes at 2.0 Gwei!)
    # Non-overlapping block 26_750_002 (direct only) and 26_750_003 (wsteth only).
    direct_report = _build_direct_shadow_report(
        [
            _direct_block(
                BLOCK_BASE,
                base_fee_wei=50_000_000,  # 0.05 Gwei
                ekubo_eth_in_wei=ETH_REDEEMED_WEI - 500_000_000_000_000,
                univ4_eth_in_wei=ETH_REDEEMED_WEI - 450_000_000_000_000,
                split_eth_in_wei=ETH_REDEEMED_WEI - 505_000_000_000_000,
            ),
            _direct_block(
                BLOCK_BASE + 1,
                base_fee_wei=50_000_000,
                ekubo_eth_in_wei=ETH_REDEEMED_WEI - 500_000_000_000_000,
                univ4_eth_in_wei=ETH_REDEEMED_WEI - 440_000_000_000_000,
            ),
            _direct_block(
                BLOCK_BASE + 2,
                base_fee_wei=600_000_000,
                ekubo_eth_in_wei=ETH_REDEEMED_WEI - 500_000_000_000_000,
                univ4_eth_in_wei=ETH_REDEEMED_WEI - 440_000_000_000_000,
            ),
        ]
    )
    wsteth_report = _build_wsteth_shadow_report(
        [
            _wsteth_block(
                BLOCK_BASE,
                base_fee_wei=50_000_000,
                primary_eth_in_wei=ETH_REDEEMED_WEI - 530_000_000_000_000,
                secondary_eth_in_wei=ETH_REDEEMED_WEI - 480_000_000_000_000,
            ),
            _wsteth_block(
                BLOCK_BASE + 1,
                base_fee_wei=50_000_000,
                primary_eth_in_wei=ETH_REDEEMED_WEI - 530_000_000_000_000,
            ),
            _wsteth_block(
                BLOCK_BASE + 3,
                base_fee_wei=50_000_000,
                primary_eth_in_wei=ETH_REDEEMED_WEI - 530_000_000_000_000,
            ),
        ]
    )

    direct_path = tmp_path / "direct_shadow_report.json"
    wsteth_path = tmp_path / "wsteth_shadow_report.json"
    out_path = tmp_path / "arbiter_analysis.json"
    direct_path.write_bytes(canonical_json(direct_report))
    wsteth_path.write_bytes(canonical_json(wsteth_report))

    rc = cli.main(
        [
            "--direct-shadow",
            str(direct_path),
            "--wsteth-shadow",
            str(wsteth_path),
            "--probe-size-reth-wei",
            str(PROBE_RETH_WEI),
            "--inventory-reth-wei",
            str(PROBE_RETH_WEI),
            "--inventory-refill-cost-bps",
            "5",
            "--stress-base-fees-gwei",
            "0.05,0.3,0.6,2.0",
            "--out",
            str(out_path),
        ]
    )
    assert rc == 0
    raw_out = out_path.read_bytes()
    data = cli.strict_json_loads(raw_out)
    assert isinstance(data, dict)
    _assert_no_floats(data)

    # Verify schema, authority locks, requests_used, and report_sha256 seal.
    assert data["schema"] == "oasis.reth-route-arbiter-analysis.v1"
    assert data["requests_used"] == 0
    assert data["execution_eligible"] is False
    assert data["release_permitted"] is False
    assert data["promotion_evaluated"] is False
    assert data["counts_toward_direct_5bps_gate"] is False
    body = {k: v for k, v in data.items() if k != "report_sha256"}
    assert sha256_hex(canonical_json(body)) == data["report_sha256"]

    # Verify alignment: 2 overlapping blocks + 2 single-source blocks = 4 total.
    assert data["overlap_blocks_count"] == 2
    assert data["overlap_block_numbers"] == [BLOCK_BASE, BLOCK_BASE + 1]
    assert data["summary"]["blocks_evaluated"] == 4
    assert data["anti_self_bid_ledger"]["self_bid_collisions_admitted"] == 0
    assert data["anti_self_bid_ledger"]["self_bid_collisions_prevented"] == 0
    assert data["anti_self_bid_ledger"]["admitted_count"] == 4

    # Verify regime shifts on the aligned overlap blocks:
    # 0.05 Gwei -> wsteth_two_hop wins both;
    # 0.6 Gwei -> direct_single overtakes both;
    # 2.0 Gwei -> light_inventory overtakes both!
    overlap_sweep = {
        row["base_fee_gwei"]: row
        for row in data["aligned_overlap_summary"]["base_fee_regime_sweep"]
    }
    assert overlap_sweep["0.05"]["route_win_counts"]["wsteth_two_hop"] == 2
    assert overlap_sweep["0.3"]["route_win_counts"]["wsteth_two_hop"] == 2
    assert overlap_sweep["0.6"]["route_win_counts"]["direct_single"] == 2
    assert overlap_sweep["2.0"]["route_win_counts"]["light_inventory"] == 2
    assert overlap_sweep["0.6"]["winner_shifts_vs_previous_family"] == 2
    assert overlap_sweep["2.0"]["winner_shifts_vs_previous_family"] == 2
    assert isinstance(overlap_sweep["0.05"]["median_max_bid_capacity_wei"], int)

    # Verify exact crossover between direct_single and wsteth_two_hop is recorded.
    crossovers = data["aligned_overlap_summary"]["family_crossovers"]
    pair = crossovers["direct_single__vs__wsteth_two_hop"]
    assert pair["crossover_blocks"] == 2
    assert pair["median_crossover_gwei_decimal"].startswith("0.33461602")

    # Verify per-source summaries exist for both files.
    assert data["per_source_summaries"]["direct_shadow"]["blocks_evaluated"] == 3
    assert data["per_source_summaries"]["wsteth_shadow"]["blocks_evaluated"] == 3


def test_cli_single_source_modes_and_fail_closed_guards(tmp_path: Path) -> None:
    direct_report = _build_direct_shadow_report(
        [
            _direct_block(
                BLOCK_BASE,
                base_fee_wei=50_000_000,
                ekubo_eth_in_wei=ETH_REDEEMED_WEI - 200_000_000_000_000,
                univ4_eth_in_wei=ETH_REDEEMED_WEI - 180_000_000_000_000,
            )
        ]
    )
    direct_path = tmp_path / "direct_only.json"
    direct_path.write_bytes(canonical_json(direct_report))

    out_direct = tmp_path / "out_direct.json"
    assert cli.main(["--direct-shadow", str(direct_path), "--out", str(out_direct)]) == 0
    parsed = cli.strict_json_loads(out_direct.read_bytes())
    assert isinstance(parsed, dict)
    assert parsed["sources"]["direct_shadow"] is not None
    assert parsed["sources"]["wsteth_shadow"] is None
    assert parsed["summary"]["route_win_counts"]["direct_single"] == 1
    _assert_no_floats(parsed)

    # Single-source --wsteth-shadow mode also succeeds cleanly and uses ETH wei (not wstETH).
    wsteth_only_report = _build_wsteth_shadow_report(
        [
            _wsteth_block(
                BLOCK_BASE,
                base_fee_wei=50_000_000,
                primary_eth_in_wei=ETH_REDEEMED_WEI - 250_000_000_000_000,
            )
        ]
    )
    wsteth_only_path = tmp_path / "wsteth_only.json"
    wsteth_only_path.write_bytes(canonical_json(wsteth_only_report))
    out_wsteth = tmp_path / "out_wsteth.json"
    assert cli.main(["--wsteth-shadow", str(wsteth_only_path), "--out", str(out_wsteth)]) == 0
    parsed_w = cli.strict_json_loads(out_wsteth.read_bytes())
    assert isinstance(parsed_w, dict)
    assert parsed_w["sources"]["direct_shadow"] is None
    assert parsed_w["sources"]["wsteth_shadow"] is not None
    assert parsed_w["summary"]["route_win_counts"]["wsteth_two_hop"] == 1
    # Verify spread uses eth_in_wei (~250e12 wei), NOT bogus wsteth_intermediate_wei (~20e15).
    block_row = parsed_w["observed_blocks"][0]
    assert block_row["winner_ev_floor_wei"] == 250_000_000_000_000 - (
        DEFAULT_WSTETH_TWO_HOP_GAS * 50_000_000
    )
    _assert_no_floats(parsed_w)

    # Existing output path is refused.
    with pytest.raises(FileExistsError):
        cli.main(["--direct-shadow", str(direct_path), "--out", str(out_direct)])

    # Symlink output path is refused.
    symlink_out = tmp_path / "symlink_out.json"
    symlink_out.symlink_to(tmp_path / "target_nonexistent.json")
    with pytest.raises(ValueError, match="symlink"):
        cli.main(["--direct-shadow", str(direct_path), "--out", str(symlink_out)])

    # Symlink input path is refused.
    symlink_in = tmp_path / "symlink_in.json"
    symlink_in.symlink_to(direct_path)
    with pytest.raises(ValueError, match="symlink"):
        cli.main(["--direct-shadow", str(symlink_in), "--out", str(tmp_path / "out_sym.json")])

    # Neither --direct-shadow nor --wsteth-shadow exits with CLI usage error.
    with pytest.raises(SystemExit):
        cli.main(["--out", str(tmp_path / "out_missing.json")])

    # Tampered report_sha256 fails closed.
    tampered = dict(direct_report)
    tampered["requests_used"] = 999
    tampered_path = tmp_path / "tampered.json"
    tampered_path.write_bytes(canonical_json(tampered))
    with pytest.raises(ValueError, match="report_sha256 verification failed"):
        cli.analyze_shadow_reports(direct_shadow_path=tampered_path, wsteth_shadow_path=None)

    # Floating-point JSON number in input fails closed.
    float_path = tmp_path / "float_in.json"
    float_path.write_text(json.dumps({"schema": DIRECT_SHADOW_SCHEMA, "x": 1.5}), encoding="utf-8")
    with pytest.raises(ValueError, match="floating-point"):
        cli.analyze_shadow_reports(direct_shadow_path=float_path, wsteth_shadow_path=None)

    # Conflicting block_hash across overlapping direct & wsteth reports fails closed.
    conflict_wsteth = _build_wsteth_shadow_report(
        [
            {
                **_wsteth_block(
                    BLOCK_BASE,
                    base_fee_wei=50_000_000,
                    primary_eth_in_wei=ETH_REDEEMED_WEI - 250_000_000_000_000,
                ),
                "block_hash": _block_hash(BLOCK_BASE + 999),
            }
        ]
    )
    conflict_path = tmp_path / "conflict_wsteth.json"
    conflict_path.write_bytes(canonical_json(conflict_wsteth))
    with pytest.raises(ValueError, match="conflicting block_hash"):
        cli.analyze_shadow_reports(
            direct_shadow_path=direct_path,
            wsteth_shadow_path=conflict_path,
        )

    # Exact stress Gwei parsing validation (no float, rejects >9 decimals or duplicates).
    assert cli.parse_stress_base_fees_gwei("0.05,0.3,0.6,2.0") == (
        ("0.05", 50_000_000),
        ("0.3", 300_000_000),
        ("0.6", 600_000_000),
        ("2.0", 2 * GWEI),
    )
    with pytest.raises(ValueError, match="invalid Gwei value"):
        cli.parse_stress_base_fees_gwei("0.0000000001")
    with pytest.raises(ValueError, match="duplicate stress base fee"):
        cli.parse_stress_base_fees_gwei("0.3,0.30")
