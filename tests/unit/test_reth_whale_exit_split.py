"""Deterministic zero-RPC unit tests for Wave 48 0d whale exit split analyzer & CLI."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath import reth_wsteth_quoter as q2
from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import (
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_multitick_router import optimize_multivenue_split_exact_out
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE, ekubo_to_fixed_x128
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA,
    compute_probe_report_sha256,
    parse_probe_orderbook,
)
from oasis_agent.fastpath.reth_whale_exit_split import (
    DEFAULT_BRIBE_SHARE_BPS,
    DEFAULT_DIRECT_V3V4_0D_GAS,
    DEFAULT_EKUBO_0D_GAS,
    DEFAULT_INCREMENTAL_LEG_GAS,
    DEFAULT_INVENTORY_0D_GAS,
    DEFAULT_WSTETH_0D_GAS,
    INFLOW_TAXONOMY_SCHEMA,
    PBS_DRILL_SCHEMA,
    REPORT_SCHEMA,
    STRATEGIES,
    STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT,
    STRATEGY_LIGHT_INVENTORY_0D,
    STRATEGY_MULTIVENUE_CL_SPLIT,
    STRATEGY_SINGLE_VENUE_DIRECT,
    STRATEGY_WSTETH_TWO_HOP_ATOMIC,
    WINNER_NONE_PROFITABLE,
    WSTETH_FORWARD_SHADOW_SCHEMA,
    WSTETH_QUOTE_TABLE_SCHEMA,
    GasSchedule0d,
    _ClRouteCache,
    analyze_whale_exit_splits,
    parse_decimal_scaled_int,
    parse_decimal_sweep,
    parse_inflow_taxonomy_full_exits,
    parse_pbs_drill_gas_profile,
    parse_uint_wei_list,
    parse_wsteth_two_hop_quotes,
    render_whale_exit_split_markdown,
    seal_wsteth_quote_table,
    verify_whale_exit_split_report,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_POOL_MANAGER,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import analyze_reth_whale_exit_split as cli

WAD = 10**18
GWEI = 10**9
WAVE47_EXCHANGE_RATE_WAD = 1_178_845_000_000_000_000
WAVE47_WHALE_DEPOSIT_WEI = 24_004_459_000_000_000_000
PROBE_BLOCK = 26_744_162
PROBE_BLOCK_HASH = "0x" + "14" * 32


def _addr(index: int) -> str:
    return f"0x{index:040x}"


def _make_cl_probe(
    *,
    exchange_rate_wad: int = WAVE47_EXCHANGE_RATE_WAD,
    pools: list[dict[str, Any]] | None = None,
    tick_deltas_by_venue: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Build a Wave-14/Wave-47-calibrated CL tick-bitmap probe report."""
    default_pools: list[dict[str, Any]] = [
        {
            "address": "0x553e9c493678d8606d6a5ba284643db2110df823",
            "effective_cost_wad": "1170225758251795544",
            "fee_pips": 100,
            "liquidity": "207231076146990996711",
            "orientation": "reth_weth",
            "spot_rate_wad": "1170108735675970363",
            "sqrt_price_x96": "85702342881059841580779280873",
            "status": "ok",
            "tick": 1571,
            "tick_spacing": 1,
            "usable": True,
            "venue": "univ3_100",
        },
        {
            "address": "0xa4e0faa58465a2d369aa21b3e42d43374c6f9613",
            "effective_cost_wad": "1169998155239737082",
            "fee_pips": 500,
            "liquidity": "37547080933288728225",
            "orientation": "reth_weth",
            "spot_rate_wad": "1169413156162117213",
            "sqrt_price_x96": "85676865908652619632824780235",
            "status": "ok",
            "tick": 1565,
            "tick_spacing": 10,
            "usable": True,
            "venue": "univ3_500",
        },
        {
            "address": "0x7ffe42c4a5deea5b0fec41c94c136cf115597227",
            "effective_cost_wad": "1170649276612330982",
            "fee_pips": 20500,
            "liquidity": "3644117579514972831030",
            "orientation": "eth_reth",
            "pool_id": "0xc1acf514a3d683d0ea55067995c26db8a8f1b87cb110bb24c1e30d3cd8387741",
            "spot_rate_wad": "1146650966441778195",
            "sqrt_price_x96": "73988455748230334615423663893",
            "status": "ok",
            "tick": -1369,
            "tick_spacing": 205,
            "usable": True,
            "venue": "univ4_eth_reth_c1acf514",
        },
        {
            "address": "0x7ffe42c4a5deea5b0fec41c94c136cf115597227",
            "effective_cost_wad": "1169734295779851845",
            "fee_pips": 500,
            "liquidity": "12664809691715895223",
            "orientation": "eth_reth",
            "pool_id": "0xe8cd99d03f69ff1b14b27c1974d2665693d2d8cf3f4b0e3f9133241e02c00d23",
            "spot_rate_wad": "1169149428631961918",
            "sqrt_price_x96": "73273101186649378996118074412",
            "status": "ok",
            "tick": -1563,
            "tick_spacing": 10,
            "usable": True,
            "venue": "univ4_eth_reth_e8cd99d0",
        },
        {
            "address": "0x00000000000014aa86c5d3c41765bb24e11bd701",
            "effective_cost_wad": "1171956018363864356",
            "fee_u64": "9223372036854775",
            "fixed_sqrt_ratio_x128": "314407131969620132676481290300135833600",
            "liquidity": "2998579885061731080014",
            "orientation": "eth_reth",
            "pool_id": "0x964a1828ae0e55c939c302b3647a65d77f93f950f14723c0ddbc9e7479758116",
            "spot_rate_wad": "1171370040354682423",
            "sqrt_ratio_raw": "38107944355029531064202071734",
            "status": "ok",
            "tick": -158175,
            "tick_spacing": 1000,
            "usable": True,
            "venue": "ekubo_eth_reth_964a1828",
        },
    ]
    default_deltas: dict[str, list[dict[str, Any]]] = {
        "ekubo_eth_reth_964a1828": [
            {"tick": -166000, "liquidity_net": "0"},
            {"tick": -165000, "liquidity_net": "663471091074101103983"},
            {"tick": -164000, "liquidity_net": "1231518171624183143352"},
            {"tick": -163000, "liquidity_net": "44800224225427293606"},
            {"tick": -162000, "liquidity_net": "107122770778636906343"},
            {"tick": -161000, "liquidity_net": "0"},
            {"tick": -160000, "liquidity_net": "0"},
            {"tick": -159000, "liquidity_net": "0"},
        ],
        "univ3_100": [
            {"tick": 1572, "liquidity_net": "-207230842049758324360"},
            {"tick": 1604, "liquidity_net": "467414764884382081086822"},
            {"tick": 1609, "liquidity_net": "-467414764884382081086822"},
            {"tick": 1612, "liquidity_net": "41018424576100028816951"},
            {"tick": 1616, "liquidity_net": "43326871069278439063297"},
            {"tick": 1618, "liquidity_net": "46140120558218580558699"},
            {"tick": 1619, "liquidity_net": "897680878300143488732965"},
            {"tick": 1620, "liquidity_net": "20818451687712353092153"},
        ],
        "univ3_500": [
            {"tick": 1590, "liquidity_net": "145184812197075760684"},
            {"tick": 1690, "liquidity_net": "-145184812197075760684"},
            {"tick": 1930, "liquidity_net": "-30746583760054322625"},
            {"tick": 2870, "liquidity_net": "-6787419675110510402"},
        ],
        "univ4_eth_reth_c1acf514": [
            {"tick": -1435, "liquidity_net": "3644117579514972831030"},
        ],
        "univ4_eth_reth_e8cd99d0": [
            {"tick": -3570, "liquidity_net": "12090889806664868265"},
            {"tick": -1830, "liquidity_net": "410327087092509836"},
            {"tick": -1660, "liquidity_net": "163592797958517122"},
        ],
    }
    doc: dict[str, Any] = {
        "schema": PROBE_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "fault": None,
        "block": {
            "block_number": PROBE_BLOCK,
            "block_hash": PROBE_BLOCK_HASH,
            "parent_hash": "0x" + "cd" * 32,
            "base_fee_wei": "180903106",
            "timestamp": 1798133015,
        },
        "exchange_rate_wad": str(exchange_rate_wad),
        "pools": default_pools if pools is None else pools,
        "tick_deltas_by_venue": (
            default_deltas if tick_deltas_by_venue is None else tick_deltas_by_venue
        ),
    }
    doc["report_sha256"] = compute_probe_report_sha256(doc)
    return doc


def _make_inflow_taxonomy(
    full_exit_deposits: list[int],
    *,
    extra_residual_events: int = 0,
    extra_residual_eth_wei: int = 0,
) -> dict[str, Any]:
    """Build a valid sealed ``oasis.reth-inflow-taxonomy-probe.v1`` report."""
    ordered = sorted(full_exit_deposits, reverse=True)
    top_senders: list[dict[str, Any]] = []
    for idx, amount in enumerate(ordered, start=1):
        top_senders.append(
            {
                "address": _addr(0xA000 + idx),
                "source_class": "minipool_full_exit",
                "events_count": 1,
                "total_eth_wei": str(amount),
                "same_tx_burn_bundled_count": 0,
                "max_event_eth_wei": str(amount),
            }
        )
    # Include a non-full-exit megapool sender if room remains to ensure class filtering works.
    if len(top_senders) < 20:
        top_senders.append(
            {
                "address": _addr(0xBEEF),
                "source_class": "megapool",
                "events_count": 5,
                "total_eth_wei": str(5 * 10**17),
                "same_tx_burn_bundled_count": 5,
                "max_event_eth_wei": str(10**17),
            }
        )

    total_full_exit_count = len(ordered) + extra_residual_events
    total_full_exit_eth = sum(ordered) + extra_residual_eth_wei
    body: dict[str, Any] = {
        "schema": INFLOW_TAXONOMY_SCHEMA,
        "provenance": {
            "chain_id": 1,
            "from_block": 26_738_170,
            "to_block": 26_744_169,
            "to_block_hash": "0x" + "05" * 32,
        },
        "summary": {
            "total_ether_deposited_events": total_full_exit_count,
            "total_deposited_eth_wei": str(total_full_exit_eth),
        },
        "by_source_class": {
            "minipool_full_exit": {
                "events_count": total_full_exit_count,
                "unique_senders": total_full_exit_count,
                "total_eth_wei": str(total_full_exit_eth),
                "same_tx_burn_bundled_count": 0,
                "same_block_burn_count": total_full_exit_count,
                "max_event_eth_wei": str(max(ordered)) if ordered else "0",
            },
            "megapool": {
                "events_count": 5,
                "unique_senders": 1,
                "total_eth_wei": str(5 * 10**17),
                "same_tx_burn_bundled_count": 5,
                "same_block_burn_count": 5,
                "max_event_eth_wei": str(10**17),
            },
        },
        "top_senders": top_senders,
        "evidence": {"evidence_digest_sha256": "a" * 64},
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    body["report_sha256"] = sha256_hex(canonical_json(body))
    return body


def _make_pbs_drill(
    *,
    inv_gas: int = 147_104,
    ekubo_gas: int = 192_718,
    wsteth_gas: int = 264_322,
    use_benchmark: bool = True,
    all_passed: bool = True,
) -> dict[str, Any]:
    """Build a valid sealed ``oasis.reth-dynamic-pbs-drill.v1`` report."""
    body: dict[str, Any] = {
        "schema": PBS_DRILL_SCHEMA,
        "all_scenarios_passed": all_passed,
        "all_invariants_passed": all_passed,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        "fork_provenance": {
            "hardfork": "osaka",
            "state_block_number": PROBE_BLOCK,
            "state_block_hash": PROBE_BLOCK_HASH,
        },
        "summary": {
            "executed_inventory_gas_used": inv_gas + 100,
            "executed_atomic_gas_used": {
                "atomic_ekubo": ekubo_gas + 100,
                "atomic_wsteth_two_hop": wsteth_gas + 100,
            },
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        },
    }
    if use_benchmark:
        body["minipool_gas_benchmark"] = {
            "enabled": True,
            "passed": True,
            "inventory": {"benchmarked": True, "passed": True, "zero_d_gas": inv_gas},
            "atomic_ekubo": {"benchmarked": True, "passed": True, "zero_d_gas": ekubo_gas},
            "atomic_wsteth_two_hop": {
                "benchmarked": True,
                "passed": True,
                "zero_d_gas": wsteth_gas,
            },
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }
    body["report_sha256"] = sha256_hex(canonical_json(body))
    return body


def _make_wsteth_quote_table(*, cheap_bps_discount: int = 85) -> dict[str, Any]:
    """Build a sealed ``oasis.reth-wsteth-quote-table.v1`` across 1..20 rETH."""
    quotes: list[dict[str, Any]] = []
    for reth_units in (1, 2, 5, 8, 10, 12, 15, 18, 20):
        reth_wei = reth_units * WAD
        redeem_eth = (reth_wei * WAVE47_EXCHANGE_RATE_WAD) // WAD
        # Add mild convex slippage as size grows so small/medium sizes stay strongly profitable.
        eff_discount_bps = max(5, cheap_bps_discount - 2 * reth_units)
        eth_in = (redeem_eth * (10_000 - eff_discount_bps)) // 10_000
        quotes.append(
            {
                "reth_out_wei": str(reth_wei),
                "eth_in_wei": str(eth_in),
                "wsteth_intermediate_wei": str((reth_wei * 94) // 100),
                "leg2_venue": q2.UNIV4_WSTETH_RETH_PRIMARY_VENUE,
            }
        )
    return seal_wsteth_quote_table(quotes, source_label="unit_test_wsteth_curve")


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


def _make_real_wsteth_ladder() -> dict[str, Any]:
    """Build a real sealed ``reth_wsteth_two_hop_ladder.v1`` via ``build_wsteth_two_hop_ladder``."""
    ekubo_tick = -216_750
    ekubo_raw = _encode_ekubo_raw_mid(ekubo_tick)
    ekubo_fixed = ekubo_to_fixed_x128(ekubo_raw)
    ekubo_state = {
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
        "sqrt_ratio_raw": ekubo_raw,
        "fixed_sqrt_ratio_x128": ekubo_fixed,
        "tick": ekubo_tick,
        "liquidity": 400_000_000_000_000_000_000_000,
        "usable": True,
        "status": "ok",
    }
    p_proto = 102_425
    v4_primary = {
        "pool_id": q2.UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
        "venue": q2.UNIV4_WSTETH_RETH_PRIMARY_VENUE,
        "protocol": "univ4",
        "address": UNIV4_POOL_MANAGER,
        "orientation": "wsteth_reth",
        "currency0": WSTETH_TOKEN,
        "currency1": RETH_TOKEN,
        "hooks": ZERO_ADDRESS,
        "lp_fee_pips": q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        "fee_pips": q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        "protocol_fee": p_proto,
        "swap_fee_pips": calculate_univ4_swap_fee(
            q2.UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, p_proto, zero_for_one=True
        ),
        "tick_spacing": q2.UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        "sqrt_price_x96": 81_864_668_802_076_715_727_670_314_381,
        "tick": 654,
        "liquidity": 400_000_000_000_000_000_000_000,
        "usable": True,
        "status": "ok",
    }
    s_proto = 1_638_800
    v4_secondary = {
        "pool_id": q2.UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
        "venue": q2.UNIV4_WSTETH_RETH_SECONDARY_VENUE,
        "protocol": "univ4",
        "address": UNIV4_POOL_MANAGER,
        "orientation": "wsteth_reth",
        "currency0": WSTETH_TOKEN,
        "currency1": RETH_TOKEN,
        "hooks": ZERO_ADDRESS,
        "lp_fee_pips": q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "fee_pips": q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        "protocol_fee": s_proto,
        "swap_fee_pips": calculate_univ4_swap_fee(
            q2.UNIV4_WSTETH_RETH_SECONDARY_LP_FEE, s_proto, zero_for_one=True
        ),
        "tick_spacing": q2.UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        "sqrt_price_x96": 81_878_401_383_083_203_901_138_180_977,
        "tick": 658,
        "liquidity": 64_000_000_000_000_000_000_000,
        "usable": True,
        "status": "ok",
    }
    plan = q2.wsteth_two_hop_ladder_plan(
        10**18,
        (10**17, 10**18, 2 * 10**18, 5 * 10**18),
        max_ticks_per_pool=4,
    )
    return q2.build_wsteth_two_hop_ladder(
        ekubo_state,
        (v4_primary, v4_secondary),
        plan,
        exchange_rate_wad=WAVE47_EXCHANGE_RATE_WAD,
        gas_used=DEFAULT_WSTETH_0D_GAS,
        base_fee_wei=200_000_000,
    )


def _make_wsteth_forward_shadow(ladder: dict[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": WSTETH_FORWARD_SHADOW_SCHEMA,
        "chain_id": 1,
        "fault": None,
        "blocks": [{"block_number": PROBE_BLOCK, "ladder": ladder}],
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    body["report_sha256"] = sha256_hex(canonical_json(body))
    return body


# ---------------------------------------------------------------------------
# Pure-integer decimal & wei parsing tests
# ---------------------------------------------------------------------------


def test_parse_decimal_scaled_int_and_sweeps_exact() -> None:
    assert parse_decimal_scaled_int("0", decimals=9, name="fee") == 0
    assert parse_decimal_scaled_int("0.05", decimals=9, name="fee") == 50_000_000
    assert parse_decimal_scaled_int("2.0", decimals=9, name="fee") == 2_000_000_000
    assert parse_decimal_scaled_int("1.23", decimals=18, name="cap") == 1_230_000_000_000_000_000

    assert parse_decimal_sweep("2.0,0.05,0.5", decimals=9, name="fees") == (
        50_000_000,
        500_000_000,
        2_000_000_000,
    )
    assert parse_decimal_sweep("25,1.23,10,5", decimals=18, name="caps") == (
        1_230_000_000_000_000_000,
        5 * WAD,
        10 * WAD,
        25 * WAD,
    )
    assert parse_uint_wei_list(f"{24 * WAD},{16 * WAD}", name="deps") == (24 * WAD, 16 * WAD)


@pytest.mark.parametrize(
    "bad",
    ["", "-1", "1e-2", "0.1234567890", "NaN", "inf", "1..2", "01"],
)
def test_parse_decimal_scaled_int_rejects_malformed(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_decimal_scaled_int(bad, decimals=9, name="fee")


def test_parse_sweeps_reject_duplicates_and_non_positive_deposits() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        parse_decimal_sweep("0.5,0.50", decimals=9, name="fees")
    with pytest.raises(ValueError, match="positive"):
        parse_uint_wei_list("0", name="deps")


# ---------------------------------------------------------------------------
# Fail-closed input parsers (taxonomy, PBS drill, wstETH 3 schemas)
# ---------------------------------------------------------------------------


def test_parse_inflow_taxonomy_exact_20_exits_and_residual_conservation() -> None:
    deposits = [WAVE47_WHALE_DEPOSIT_WEI - idx * 10**14 for idx in range(20)]
    tax = _make_inflow_taxonomy(deposits)
    parsed = parse_inflow_taxonomy_full_exits(tax)
    assert parsed.exact_full_exit_coverage is True
    assert parsed.top_sender_events_extracted == 20
    assert parsed.residual_synthetic_events_added == 0
    assert len(parsed.events) == 20
    assert sum(e.deposit_eth_wei for e in parsed.events) == sum(deposits)

    # Residual synthetic batch when class has more events than top_senders.
    tax_res = _make_inflow_taxonomy(
        deposits[:3],
        extra_residual_events=2,
        extra_residual_eth_wei=48 * WAD + 1,
    )
    parsed_res = parse_inflow_taxonomy_full_exits(tax_res)
    assert parsed_res.exact_full_exit_coverage is False
    assert parsed_res.top_sender_events_extracted == 3
    assert parsed_res.residual_synthetic_events_added == 2
    assert len(parsed_res.events) == 5
    assert sum(e.deposit_eth_wei for e in parsed_res.events) == sum(deposits[:3]) + 48 * WAD + 1

    # Tampered SHA-256 fails closed.
    tampered = copy.deepcopy(tax)
    tampered["top_senders"][0]["total_eth_wei"] = str(deposits[0] + 1)
    with pytest.raises(ValueError, match="report_sha256"):
        parse_inflow_taxonomy_full_exits(tampered)

    # Unlocked authority flag fails closed.
    unlocked = copy.deepcopy(tax)
    unlocked["execution_eligible"] = True
    unlocked["report_sha256"] = sha256_hex(
        canonical_json({k: v for k, v in unlocked.items() if k != "report_sha256"})
    )
    with pytest.raises(ValueError, match="execution_eligible"):
        parse_inflow_taxonomy_full_exits(unlocked)


def test_parse_pbs_drill_auto_calibration_and_fail_closed() -> None:
    drill = _make_pbs_drill(inv_gas=147_104, ekubo_gas=192_718, wsteth_gas=264_322)
    profile = parse_pbs_drill_gas_profile(drill)
    assert profile.inventory_0d_gas == 147_104
    assert profile.ekubo_0d_gas == 192_718
    assert profile.wsteth_0d_gas == 264_322
    assert profile.source_section == "minipool_gas_benchmark"

    # Fallback to summary when minipool_gas_benchmark is omitted.
    drill_summary = _make_pbs_drill(
        inv_gas=148_000, ekubo_gas=193_000, wsteth_gas=265_000, use_benchmark=False
    )
    profile_sum = parse_pbs_drill_gas_profile(drill_summary)
    assert profile_sum.source_section == "summary"
    assert profile_sum.inventory_0d_gas == 148_100
    assert profile_sum.ekubo_0d_gas == 193_100
    assert profile_sum.wsteth_0d_gas == 265_100

    # Failed drill fails closed.
    failed = _make_pbs_drill(all_passed=False)
    with pytest.raises(ValueError, match="did not pass"):
        parse_pbs_drill_gas_profile(failed)


def test_parse_wsteth_all_three_schemas_and_tamper_rejection() -> None:
    table = _make_wsteth_quote_table()
    oracle_t = parse_wsteth_two_hop_quotes(table)
    assert oracle_t.source_schema == WSTETH_QUOTE_TABLE_SCHEMA
    pt = oracle_t.quote_exact_out(5 * WAD)
    assert pt is not None
    assert pt.reth_out_wei == 5 * WAD
    # Zero interpolation between table entries.
    assert oracle_t.quote_exact_out(3 * WAD) is None

    ladder = _make_real_wsteth_ladder()
    oracle_l = parse_wsteth_two_hop_quotes(ladder)
    assert oracle_l.source_schema == q2.WSTETH_TWO_HOP_LADDER_SCHEMA
    assert oracle_l.quote_exact_out(WAD) is not None
    # Intermediate point evaluated strictly via frozen curve.
    mid_pt = oracle_l.quote_exact_out(15 * 10**17)
    assert mid_pt is not None
    assert mid_pt.eth_in_wei > 0

    shadow = _make_wsteth_forward_shadow(ladder)
    oracle_s = parse_wsteth_two_hop_quotes(shadow)
    assert oracle_s.source_schema == WSTETH_FORWARD_SHADOW_SCHEMA
    assert oracle_s.quote_exact_out(2 * WAD) is not None

    # Tampered quote table fails closed.
    bad_table = copy.deepcopy(table)
    bad_table["quotes"][0]["eth_in_wei"] = "1"
    with pytest.raises(ValueError, match="report_sha256"):
        parse_wsteth_two_hop_quotes(bad_table)


# ---------------------------------------------------------------------------
# Core economics, split dominance, hybrid vs inventory, breakeven, and verifier
# ---------------------------------------------------------------------------


def test_whale_exit_split_analysis_wave47_cl_only_invariants() -> None:
    probe = _make_cl_probe()
    tax = _make_inflow_taxonomy([WAVE47_WHALE_DEPOSIT_WEI, 24 * WAD])
    drill = _make_pbs_drill(inv_gas=147_104, ekubo_gas=192_718, wsteth_gas=264_322)

    report = analyze_whale_exit_splits(
        cl_probe=probe,
        inflow_taxonomy=tax,
        pbs_drill=drill,
        base_fees_wei=(50_000_000, 500_000_000, 2_000_000_000),
        inventory_caps_reth_wei=(0, 1_230_000_000_000_000_000, 5 * WAD, 25 * WAD),
        bribe_share_bps=DEFAULT_BRIBE_SHARE_BPS,
        min_net_profit_wei=1,
    )

    assert verify_whale_exit_split_report(report) is True
    assert report["schema"] == REPORT_SCHEMA
    assert report["shadow_only"] is True
    assert report["rpc_cost_usd_micros"] == 0
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False

    # Verify PBS drill auto-calibrated gas.
    gas = report["parameters"]["gas_schedule_0d"]
    assert gas["inventory_0d_gas"] == DEFAULT_INVENTORY_0D_GAS
    assert gas["ekubo_0d_gas"] == DEFAULT_EKUBO_0D_GAS
    assert gas["direct_v3v4_0d_gas"] == DEFAULT_DIRECT_V3V4_0D_GAS
    assert gas["incremental_leg_gas"] == DEFAULT_INCREMENTAL_LEG_GAS
    assert gas["wsteth_0d_gas"] == DEFAULT_WSTETH_0D_GAS
    assert report["parameters"]["gas_calibration_source"]["inventory_0d_gas"] == (
        "pbs_drill_calibrated"
    )

    # Exact max_burnable_reth_wei on 24.004459 ETH exit.
    ev0 = report["per_event_results"][0]
    exp_max_burn = (WAVE47_WHALE_DEPOSIT_WEI * WAD) // WAVE47_EXCHANGE_RATE_WAD
    assert int(ev0["max_burnable_reth_wei"], 10) == exp_max_burn
    assert (exp_max_burn * WAVE47_EXCHANGE_RATE_WAD) // WAD <= WAVE47_WHALE_DEPOSIT_WEI

    # Check every cell's invariants:
    # 1. multivenue_cl_split ALWAYS >= single_venue_direct (zero-loss dominance).
    # 2. At 0 inventory cap: light_inventory_0d & hybrid infeasible, cap efficiency is None.
    # 3. At 1.23 rETH cap: hybrid strictly beats light_inventory_0d (unlocks remaining exit!).
    # 4. Under shared-book CL-only (no wstETH): hybrid never fabricates profit above single-tx
    #    multivenue_cl_split.
    saw_split_beats_single = False
    saw_hybrid_beats_inv = False
    for cell in report["regime_matrix"]:
        split_gain = int(cell["multivenue_split_gain_vs_single_wei"], 10)
        assert split_gain >= 0
        if split_gain > 0:
            saw_split_beats_single = True
        cap = int(cell["inventory_cap_reth_wei"], 10)
        if cap == 0:
            assert cell["capital_efficiency_bps_per_reth_deployed"] is None
            assert (
                cell["per_strategy_totals"][STRATEGY_LIGHT_INVENTORY_0D]["profitable_events"] == 0
            )
            assert (
                cell["per_strategy_totals"][STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT][
                    "profitable_events"
                ]
                == 0
            )
        if cap == 1_230_000_000_000_000_000:
            hyb_gain = int(cell["hybrid_gain_vs_inventory_only_wei"], 10)
            if hyb_gain > 0:
                saw_hybrid_beats_inv = True
            # Shared-book no-double-counting: hybrid without wstETH cannot beat single-tx split.
            hyb_net = int(
                cell["per_strategy_totals"][STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT][
                    "total_net_profit_wei"
                ],
                10,
            )
            split_net = int(
                cell["per_strategy_totals"][STRATEGY_MULTIVENUE_CL_SPLIT]["total_net_profit_wei"],
                10,
            )
            assert hyb_net <= split_net

    assert saw_split_beats_single is True
    assert saw_hybrid_beats_inv is True

    # Ensure wsteth_two_hop_atomic cleanly marked unavailable when omitted.
    first_reg = ev0["regimes"][0]
    assert first_reg["strategies"][STRATEGY_WSTETH_TWO_HOP_ATOMIC]["available"] is False
    assert first_reg["strategies"][STRATEGY_WSTETH_TWO_HOP_ATOMIC]["feasible"] is False
    assert first_reg["strategies"][STRATEGY_WSTETH_TWO_HOP_ATOMIC]["profitable"] is False


def test_whale_exit_hybrid_with_disjoint_wsteth_beats_all_single_tx_strategies() -> None:
    """With disjoint wstETH two-hop liquidity, 2-tx hybrid combines direct CL + wstETH depth."""
    probe = _make_cl_probe()
    wsteth_table = _make_wsteth_quote_table(cheap_bps_discount=85)

    report = analyze_whale_exit_splits(
        cl_probe=probe,
        exit_deposits_eth_wei=(WAVE47_WHALE_DEPOSIT_WEI,),
        wsteth_quotes=wsteth_table,
        base_fees_wei=(50_000_000, 200_000_000),
        inventory_caps_reth_wei=(5 * WAD, 10 * WAD),
        bribe_share_bps=9_000,
        min_net_profit_wei=1,
    )
    assert verify_whale_exit_split_report(report) is True
    assert report["summary"]["wsteth_two_hop_enabled"] is True

    # At low baseFee (0.05 Gwei) & 5..10 rETH cap, hybrid(direct CL inventory + disjoint wstETH)
    # should strictly beat every single-tx strategy.
    low_fee_cells = [c for c in report["regime_matrix"] if c["base_fee_wei"] == "50000000"]
    assert any(
        c["dominant_strategy"] == STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT for c in low_fee_cells
    )
    for ev_reg in report["per_event_results"][0]["regimes"]:
        hyb = ev_reg["strategies"][STRATEGY_HYBRID_INVENTORY_PLUS_SPLIT]
        assert hyb["feasible"] is True
        assert hyb["residual_strategy"] == STRATEGY_WSTETH_TWO_HOP_ATOMIC
        assert int(hyb["inventory_leg_reth_wei"], 10) + int(hyb["residual_leg_reth_wei"], 10) == (
            int(hyb["optimal_burn_size_reth_wei"], 10)
        )


def test_breakeven_base_fee_exact_boundary_and_high_fee_wipeout() -> None:
    """Profitable at exact breakeven_base_fee_wei, unprofitable at breakeven + 1."""
    probe = _make_cl_probe()
    # First run at low baseFee to read exact single-venue breakeven.
    low_report = analyze_whale_exit_splits(
        cl_probe=probe,
        exit_deposits_eth_wei=(WAVE47_WHALE_DEPOSIT_WEI,),
        base_fees_wei=(50_000_000,),
        inventory_caps_reth_wei=(5 * WAD,),
        min_net_profit_wei=1,
    )
    inv_strat = low_report["per_event_results"][0]["regimes"][0]["strategies"][
        STRATEGY_LIGHT_INVENTORY_0D
    ]
    assert inv_strat["profitable"] is True
    be_fee = int(inv_strat["breakeven_base_fee_wei"], 10)
    assert be_fee > 0

    # Evaluate at exact breakeven and breakeven + 1 (plus extreme wipeout fee).
    extreme_fee = be_fee * 10 + 1_000_000_000_000
    boundary_report = analyze_whale_exit_splits(
        cl_probe=probe,
        exit_deposits_eth_wei=(WAVE47_WHALE_DEPOSIT_WEI,),
        base_fees_wei=(be_fee, be_fee + 1, extreme_fee),
        inventory_caps_reth_wei=(5 * WAD,),
        min_net_profit_wei=1,
    )
    assert verify_whale_exit_split_report(boundary_report) is True

    regs = boundary_report["per_event_results"][0]["regimes"]
    # At exact breakeven: profitable!
    assert regs[0]["strategies"][STRATEGY_LIGHT_INVENTORY_0D]["profitable"] is True
    # At extreme fee: every strategy unprofitable -> none_profitable!
    assert regs[2]["winner_strategy"] == WINNER_NONE_PROFITABLE
    assert regs[2]["winner_net_profit_wei"] == "0"
    assert regs[2]["winner_policy_max_bribe_wei"] == "0"


def test_inventory_refill_cost_bps_reduces_inventory_net_monotonically() -> None:
    probe = _make_cl_probe()
    r0 = analyze_whale_exit_splits(
        cl_probe=probe,
        exit_deposits_eth_wei=(WAVE47_WHALE_DEPOSIT_WEI,),
        base_fees_wei=(200_000_000,),
        inventory_caps_reth_wei=(5 * WAD,),
        inventory_refill_cost_bps=0,
    )
    r50 = analyze_whale_exit_splits(
        cl_probe=probe,
        exit_deposits_eth_wei=(WAVE47_WHALE_DEPOSIT_WEI,),
        base_fees_wei=(200_000_000,),
        inventory_caps_reth_wei=(5 * WAD,),
        inventory_refill_cost_bps=50,
    )
    assert verify_whale_exit_split_report(r0) is True
    assert verify_whale_exit_split_report(r50) is True
    net0 = int(
        r0["per_event_results"][0]["regimes"][0]["strategies"][STRATEGY_LIGHT_INVENTORY_0D][
            "net_profit_wei"
        ],
        10,
    )
    net50 = int(
        r50["per_event_results"][0]["regimes"][0]["strategies"][STRATEGY_LIGHT_INVENTORY_0D][
            "net_profit_wei"
        ],
        10,
    )
    assert net50 < net0


def test_verifier_rejects_tampering_even_when_resealed() -> None:
    probe = _make_cl_probe()
    report = analyze_whale_exit_splits(
        cl_probe=probe,
        exit_deposits_eth_wei=(WAVE47_WHALE_DEPOSIT_WEI,),
        base_fees_wei=(200_000_000,),
        inventory_caps_reth_wei=(1_230_000_000_000_000_000, 10 * WAD),
    )
    assert verify_whale_exit_split_report(report) is True

    def _reseal(doc: dict[str, Any]) -> dict[str, Any]:
        body = {k: v for k, v in doc.items() if k != "report_sha256"}
        return {**body, "report_sha256": sha256_hex(canonical_json(body))}

    # 1. Bad report_sha256 (not resealed).
    bad_sha = copy.deepcopy(report)
    bad_sha["summary"]["events_modeled"] = 99
    assert verify_whale_exit_split_report(bad_sha) is False

    # 2. Unlocked authority flag (even resealed).
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        bad_auth = copy.deepcopy(report)
        bad_auth[flag] = True
        assert verify_whale_exit_split_report(_reseal(bad_auth)) is False

    # 3. Non-zero rpc_cost_usd_micros or shadow_only=False (even resealed).
    bad_rpc = copy.deepcopy(report)
    bad_rpc["rpc_cost_usd_micros"] = 1
    assert verify_whale_exit_split_report(_reseal(bad_rpc)) is False

    bad_shadow = copy.deepcopy(report)
    bad_shadow["shadow_only"] = False
    assert verify_whale_exit_split_report(_reseal(bad_shadow)) is False

    # 4. Float injection.
    bad_float = copy.deepcopy(report)
    bad_float["parameters"]["bribe_share_bps"] = 9000.0
    assert verify_whale_exit_split_report(bad_float) is False

    # 5. Tampered net_profit_wei (even resealed -> arithmetic identity fails!).
    bad_math = copy.deepcopy(report)
    s = bad_math["per_event_results"][0]["regimes"][0]["strategies"][STRATEGY_SINGLE_VENUE_DIRECT]
    s["net_profit_wei"] = str(int(s["net_profit_wei"], 10) + 1)
    assert verify_whale_exit_split_report(_reseal(bad_math)) is False

    # 6. Tampered regime_matrix total (even resealed -> recomputation mismatch!).
    bad_mat = copy.deepcopy(report)
    bad_mat["regime_matrix"][0]["total_net_profit_wei"] = "999999999999999999999"
    assert verify_whale_exit_split_report(_reseal(bad_mat)) is False

    # 7. Tampered nested authority flag.
    bad_nested = copy.deepcopy(report)
    bad_nested["provenance"]["execution_eligible"] = True
    assert verify_whale_exit_split_report(_reseal(bad_nested)) is False


def test_markdown_renderer_is_deterministic_and_zero_float() -> None:
    probe = _make_cl_probe()
    report = analyze_whale_exit_splits(
        cl_probe=probe,
        exit_deposits_eth_wei=(WAVE47_WHALE_DEPOSIT_WEI,),
        base_fees_wei=(50_000_000, 1_000_000_000),
        inventory_caps_reth_wei=(1_230_000_000_000_000_000, 10 * WAD),
    )
    md1 = render_whale_exit_split_markdown(report)
    md2 = render_whale_exit_split_markdown(report)
    assert md1 == md2
    assert REPORT_SCHEMA in md1
    assert report["report_sha256"] in md1
    assert "execution_eligible=false" in md1
    assert "rpc_cost_usd_micros=0" in md1
    for strat in (
        STRATEGY_SINGLE_VENUE_DIRECT,
        STRATEGY_MULTIVENUE_CL_SPLIT,
        STRATEGY_WSTETH_TWO_HOP_ATOMIC,
        STRATEGY_LIGHT_INVENTORY_0D,
    ):
        assert strat in md1


# ---------------------------------------------------------------------------
# End-to-end CLI tests (atomic write, symlink/overwrite refusal, all inputs)
# ---------------------------------------------------------------------------


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.write_bytes(canonical_json(payload) + b"\n")
    return path


def test_cli_end_to_end_with_all_sealed_inputs_and_markdown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    probe_path = _write_json(tmp_path / "cl_probe.json", _make_cl_probe())
    tax_path = _write_json(
        tmp_path / "taxonomy.json",
        _make_inflow_taxonomy([WAVE47_WHALE_DEPOSIT_WEI, 24 * WAD]),
    )
    drill_path = _write_json(tmp_path / "pbs_drill.json", _make_pbs_drill())
    wsteth_path = _write_json(
        tmp_path / "wsteth_shadow.json",
        _make_wsteth_forward_shadow(_make_real_wsteth_ladder()),
    )
    out_json = tmp_path / "out" / "whale_report.json"
    out_md = tmp_path / "out" / "whale_report.md"

    rc = cli.main(
        [
            "--cl-probe-json",
            str(probe_path),
            "--inflow-taxonomy-json",
            str(tax_path),
            "--pbs-drill-json",
            str(drill_path),
            "--wsteth-forward-json",
            str(wsteth_path),
            "--base-fees-gwei",
            "0.05,0.5,2.0",
            "--inventory-caps-reth",
            "1.23,5,25",
            "--bribe-share-bps",
            "9000",
            "--min-net-profit-wei",
            "1",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    assert out_json.exists()
    assert out_md.exists()

    loaded = json.loads(out_json.read_text(encoding="utf-8"))
    assert verify_whale_exit_split_report(loaded) is True
    assert loaded["provenance"]["cl_probe_file_sha256"] is not None
    assert loaded["provenance"]["inflow_taxonomy_file_sha256"] is not None
    assert loaded["provenance"]["pbs_drill_file_sha256"] is not None
    assert loaded["provenance"]["wsteth_file_sha256"] is not None
    assert loaded["summary"]["wsteth_two_hop_enabled"] is True
    assert loaded["summary"]["events_modeled"] == 2
    assert len(loaded["regime_matrix"]) == 9

    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["report_sha256"] == loaded["report_sha256"]
    assert stdout_doc["execution_eligible"] is False
    assert stdout_doc["rpc_cost_usd_micros"] == 0

    # Refuses overwrite on existing --output-json.
    rc_overwrite = cli.main(
        [
            "--cl-probe-json",
            str(probe_path),
            "--exit-deposits-eth-wei",
            str(24 * WAD),
            "--output-json",
            str(out_json),
        ]
    )
    assert rc_overwrite == 2


def test_cli_explicit_deposits_and_symlink_refusal(tmp_path: Path) -> None:
    probe_path = _write_json(tmp_path / "cl_probe.json", _make_cl_probe())
    out_json = tmp_path / "explicit.json"

    rc = cli.main(
        [
            "--cl-probe-json",
            str(probe_path),
            "--exit-deposits-eth-wei",
            f"{24 * WAD},{16 * WAD}",
            "--exchange-rate-wad",
            str(WAVE47_EXCHANGE_RATE_WAD),
            "--base-fees-gwei",
            "0.2",
            "--inventory-caps-reth",
            "1.23,10",
            "--output-json",
            str(out_json),
        ]
    )
    assert rc == 0
    loaded = json.loads(out_json.read_text(encoding="utf-8"))
    assert verify_whale_exit_split_report(loaded) is True
    assert loaded["provenance"]["exchange_rate_overridden"] is True
    assert loaded["provenance"]["exit_input_mode"] == "explicit_exit_deposits"
    assert len(loaded["per_event_results"]) == 2
    for ev in loaded["per_event_results"]:
        for reg in ev["regimes"]:
            assert set(reg["strategies"]) == set(STRATEGIES)

    # Refuse symlink output directory.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_dir"
    sym_dir.symlink_to(real_dir)
    rc_sym = cli.main(
        [
            "--cl-probe-json",
            str(probe_path),
            "--exit-deposits-eth-wei",
            str(24 * WAD),
            "--output-json",
            str(sym_dir / "blocked.json"),
        ]
    )
    assert rc_sym == 2
    assert not (real_dir / "blocked.json").exists()

    # Refuse symlink input file.
    sym_probe = tmp_path / "sym_probe.json"
    sym_probe.symlink_to(probe_path)
    rc_sym_in = cli.main(
        [
            "--cl-probe-json",
            str(sym_probe),
            "--exit-deposits-eth-wei",
            str(24 * WAD),
            "--output-json",
            str(tmp_path / "blocked_in.json"),
        ]
    )
    assert rc_sym_in == 2


def test_multi_size_optimizer_stops_before_steep_cl_cliff() -> None:
    """On a 24 ETH exit with a steep CL liquidity cliff, q* stops well below 100% capacity."""
    base_probe = _make_cl_probe()
    # Restrict to Ekubo with a sharp liquidity cliff just below the active tick so burning
    # full 20.36 rETH suffers severe price impact while ~5..8 rETH stays profitable.
    ekubo_only = [p for p in base_probe["pools"] if p["venue"] == "ekubo_eth_reth_964a1828"]
    # Reduce liquidity to create a ~5 rETH sweet spot followed by steep price impact.
    ekubo_only[0] = {**ekubo_only[0], "liquidity": str(800 * WAD)}
    shallow_probe = _make_cl_probe(
        pools=ekubo_only,
        tick_deltas_by_venue={
            "ekubo_eth_reth_964a1828": [
                {"tick": -165000, "liquidity_net": "0"},
                {"tick": -162000, "liquidity_net": str(780 * WAD)},
                {"tick": -159000, "liquidity_net": "0"},
            ]
        },
    )
    report = analyze_whale_exit_splits(
        cl_probe=shallow_probe,
        exit_deposits_eth_wei=(WAVE47_WHALE_DEPOSIT_WEI,),
        base_fees_wei=(100_000_000,),
        inventory_caps_reth_wei=(5 * WAD,),
        max_legs=1,
    )
    assert verify_whale_exit_split_report(report) is True
    ev = report["per_event_results"][0]
    max_burn = int(ev["max_burnable_reth_wei"], 10)
    s = ev["regimes"][0]["strategies"][STRATEGY_SINGLE_VENUE_DIRECT]
    assert s["profitable"] is True
    opt_q = int(s["optimal_burn_size_reth_wei"], 10)
    assert 0 < opt_q < max_burn
    assert s["capacity_utilization_bps"] < 10_000


def test_pareto_cache_matches_direct_multivenue_router_zero_wei() -> None:
    """Base-fee-invariant Pareto leg caching matches direct router to 0 wei across base fees."""
    book = parse_probe_orderbook(_make_cl_probe())
    rg = GasSchedule0d().route_gas()
    cache = _ClRouteCache(
        book, exchange_rate_wad=WAVE47_EXCHANGE_RATE_WAD, route_gas=rg, max_legs=3
    )
    pools = [dict(p) for p in book.pools]

    for fee in (50_000_000, 500_000_000, 2_000_000_000):
        for size in (WAD, 5 * WAD, 15 * WAD):
            direct = optimize_multivenue_split_exact_out(
                pools,
                size,
                WAVE47_EXCHANGE_RATE_WAD,
                base_fee_wei=fee,
                route_gas=rg,
                max_legs=3,
                tick_deltas_by_venue=book.tick_deltas_by_venue,
            )
            cached = cache.get_split_best(size, fee)
            assert direct.feasible is True
            assert cached is not None
            swap_wei, gas_used, _legs, _venues = cached
            assert swap_wei + gas_used * fee == direct.total_all_in_cost_wei
