"""Differential 0-wei parity, fail-closed, and release-latency tests for the compiled Rust
checked-integer ``reth_burn_arbiter`` + ``compute_base_fee_crossover_wei`` + bidirectional
``AntiSelfBidLedger`` kernel (``oasis_arbitrate_reth_burn_json`` /
``FastpathBridge.arbitrate_reth_burn``).
"""

import copy
import ctypes
import json
import statistics
import time
from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import Any

import pydantic_core
import pytest

from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
    _decode_reth_arbiter_compact,
    _decode_reth_arbiter_result,
    _decode_reth_arbiter_result_inplace,
    _sanitize_reth_arbiter_value,
)
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_VENUE
from oasis_agent.fastpath.reth_burn_arbiter import (
    ARBITER_DECISION_SCHEMA,
    DEFAULT_DIRECT_SPLIT_GAS,
    DEFAULT_DIRECT_UNIV4_GAS,
    DEFAULT_LIGHT_INVENTORY_GAS,
    GWEI,
    WAD,
    AntiSelfBidLedger,
    RethBurnRouteCandidate,
    arbitrate_reth_burn_routes,
    compute_base_fee_crossover_wei,
    verify_decision_seal,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    EKUBO_ETH_WSTETH_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
)

# Real Wave 30/31 Aleph Ethereum Mainnet block 26,734,269 Osaka Anvil drill numbers.
BLK_26734269 = 26_734_269
BLK_26734269_HASH = "0x034365810000000000000000000000000000000000000000000000000000646f"
PROBE_RETH_WEI = 100_000_000_000_000_000  # 0.1 rETH
BLK_26734269_RATE_WAD = 1_178_627_113_708_307_255
BLK_26734269_REDEEMED_WEI = (PROBE_RETH_WEI * BLK_26734269_RATE_WAD) // WAD

# Measured Osaka Anvil gas & gross spreads at block 26,734,269.
BLK_26734269_EKUBO_GAS = 195_113
BLK_26734269_EKUBO_SPREAD_WEI = 2_416_345_525_004_241
BLK_26734269_WSTETH_GAS = 272_428
BLK_26734269_WSTETH_SPREAD_WEI = 2_416_645_092_157_277  # +299.567e9 wei over direct Ekubo
BLK_26734269_SPLIT_GAS = DEFAULT_DIRECT_SPLIT_GAS  # 265,000
BLK_26734269_SPLIT_SPREAD_WEI = 2_416_380_000_000_000
BLK_26734269_LIGHT_GAS = DEFAULT_LIGHT_INVENTORY_GAS  # 144,500
# Crossover vs Ekubo (delta_gas = 50,613): extra_cost = 77,720,000,000,000 -> ~1.535574 Gwei
BLK_26734269_LIGHT_EXTRA_COST_WEI = 77_720_000_000_000

# Exact 7 base-fee regimes requested across Wave 30/31:
# 0.001671, 0.05, 0.10, 0.45, 0.60, 1.54, 2.00 Gwei
STRESS_REGIMES_WEI: tuple[int, ...] = (
    1_671_000,  # 0.001671 Gwei (observed block 26,734,269 low regime -> wsteth_two_hop)
    50_000_000,  # 0.05 Gwei -> direct_single
    100_000_000,  # 0.10 Gwei -> direct_single
    450_000_000,  # 0.45 Gwei -> direct_single
    600_000_000,  # 0.60 Gwei -> direct_single
    1_540_000_000,  # 1.54 Gwei (above 1.535574 Gwei crossover -> light_inventory)
    2_000_000_000,  # 2.00 Gwei -> light_inventory
)


@pytest.fixture(scope="module")
def bridge() -> FastpathBridge:
    try:
        instance = FastpathBridge()
    except FastpathUnavailableError as exc:
        pytest.skip(f"liboasis_core shared library not built: {exc}")
    if instance._arbitrate_reth_burn_fn is None:
        pytest.skip("liboasis_core is missing oasis_arbitrate_reth_burn_json export")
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


def _candidate_to_req_dict(cand: RethBurnRouteCandidate) -> dict[str, Any]:
    return {
        "route_id": cand.route_id,
        "route_family": cand.route_family,
        "path_tier": cand.path_tier,
        "venue": cand.venue,
        "pool_ids": list(cand.pool_ids),
        "reth_burn_wei": cand.reth_burn_wei,
        "eth_in_wei": cand.eth_in_wei,
        "gas_used": cand.gas_used,
        "bribe_wei": cand.bribe_wei,
        "extra_cost_wei": cand.extra_cost_wei,
        "opportunity_cost_wei": cand.opportunity_cost_wei,
        "win_prob_bps": cand.win_prob_bps,
        "revert_prob_bps": cand.revert_prob_bps,
        "revert_gas_used": cand.revert_gas_used,
        "requires_inventory_reth_wei": cand.requires_inventory_reth_wei,
    }


def _block_26734269_candidates() -> tuple[RethBurnRouteCandidate, ...]:
    direct_ekubo = RethBurnRouteCandidate(
        route_id="direct_single:ekubo_eth_reth_964a1828",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - BLK_26734269_EKUBO_SPREAD_WEI,
        gas_used=BLK_26734269_EKUBO_GAS,
    )
    direct_split = RethBurnRouteCandidate(
        route_id="direct_split:ekubo+univ4",
        route_family="direct_split",
        path_tier="slow",
        venue="direct_split:ekubo_eth_reth_964a1828+univ4_eth_reth_c1acf514",
        pool_ids=(EKUBO_ETH_RETH_POOL_ID, UNIV4_C1ACF514_POOL_ID),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - BLK_26734269_SPLIT_SPREAD_WEI,
        gas_used=BLK_26734269_SPLIT_GAS,
    )
    wsteth_two_hop = RethBurnRouteCandidate(
        route_id="wsteth_two_hop:0xf24af07c",
        route_family="wsteth_two_hop",
        path_tier="slow",
        venue="wsteth_two_hop:0xf24af07c",
        pool_ids=(EKUBO_ETH_WSTETH_POOL_ID, UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - BLK_26734269_WSTETH_SPREAD_WEI,
        gas_used=BLK_26734269_WSTETH_GAS,
    )
    light_inventory = RethBurnRouteCandidate(
        route_id="light_inventory",
        route_family="light_inventory",
        path_tier="fast",
        venue="light_inventory",
        pool_ids=(),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - BLK_26734269_EKUBO_SPREAD_WEI,
        gas_used=BLK_26734269_LIGHT_GAS,
        extra_cost_wei=BLK_26734269_LIGHT_EXTRA_COST_WEI,
        requires_inventory_reth_wei=PROBE_RETH_WEI,
    )
    return (direct_ekubo, direct_split, wsteth_two_hop, light_inventory)


def _best_by_family_py(
    candidates: Sequence[RethBurnRouteCandidate],
) -> dict[str, RethBurnRouteCandidate]:
    best: dict[str, RethBurnRouteCandidate] = {}
    for cand in candidates:
        existing = best.get(cand.route_family)
        if existing is None or (
            cand.eth_in_wei + cand.extra_cost_wei,
            cand.gas_used,
            cand.route_id,
        ) < (
            existing.eth_in_wei + existing.extra_cost_wei,
            existing.gas_used,
            existing.route_id,
        ):
            best[cand.route_family] = cand
    return best


def _call_raw_c_abi(bridge: FastpathBridge, raw_bytes: bytes | None) -> dict[str, Any]:
    raw_fn = bridge._arbitrate_reth_burn_fn
    assert raw_fn is not None
    ptr = raw_fn(raw_bytes)
    assert ptr
    try:
        out_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
    finally:
        bridge._free_fn(ptr)
    assert out_bytes is not None
    decoded = json.loads(out_bytes.decode("utf-8"))
    assert isinstance(decoded, dict)
    _assert_no_floats(decoded)
    return decoded


# ---------------------------------------------------------------------------
# 1. Real Mainnet Block 26,734,269 All-4-Family 7-Regime 0-Wei Parity
# ---------------------------------------------------------------------------


def test_mainnet_block_26734269_four_families_seven_regimes_zero_wei_parity(
    bridge: FastpathBridge,
) -> None:
    """0-wei + exact decision_sha256 parity across all 4 families & 7 base-fee regimes."""
    candidates = _block_26734269_candidates()
    epoch_id = "epoch:block:26734269:wave32"
    req: dict[str, Any] = {
        "block_number": BLK_26734269,
        "block_hash": BLK_26734269_HASH.upper().replace("0X", "0x"),
        "collateral_epoch_id": epoch_id,
        "reth_burn_wei": PROBE_RETH_WEI,
        "exchange_rate_wad": BLK_26734269_RATE_WAD,
        "base_fee_wei": STRESS_REGIMES_WEI[0],
        "inventory_reth_wei": PROBE_RETH_WEI,
        "min_net_profit_wei": 1,
        "max_bribe_share_bps": 9_500,
        "candidates": [_candidate_to_req_dict(c) for c in candidates],
        "stress_base_fees_wei": list(STRESS_REGIMES_WEI),
        "anti_self_bid_audit": {
            "min_replacement_gain_wei": 1,
            "run_bidirectional_audit": True,
        },
    }

    rust_resp = bridge.arbitrate_reth_burn(req)
    _assert_no_floats(rust_resp)
    _assert_locked_flags(rust_resp)
    assert rust_resp["schema"] == "oasis.rust-reth-arbiter-eval.v1"

    # 1a. Primary decision exact 0-wei + SHA-256 seal parity.
    py_primary = arbitrate_reth_burn_routes(
        block_number=BLK_26734269,
        block_hash=BLK_26734269_HASH,
        collateral_epoch_id=epoch_id,
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=BLK_26734269_RATE_WAD,
        base_fee_wei=STRESS_REGIMES_WEI[0],
        candidates=candidates,
        inventory_reth_wei=PROBE_RETH_WEI,
        min_net_profit_wei=1,
        max_bribe_share_bps=9_500,
    )
    assert rust_resp["decision"] == py_primary.to_dict()
    assert verify_decision_seal(rust_resp["decision"]) is True
    assert rust_resp["decision"]["schema"] == ARBITER_DECISION_SCHEMA
    assert rust_resp["decision"]["selected_route_family"] == "wsteth_two_hop"

    # 1b. All 7 stress regimes exact 0-wei + SHA-256 seal parity!
    assert len(rust_resp["stress_decisions"]) == len(STRESS_REGIMES_WEI)
    expected_families = (
        "wsteth_two_hop",  # 0.001671 Gwei
        "direct_single",  # 0.05 Gwei
        "direct_single",  # 0.10 Gwei
        "direct_single",  # 0.45 Gwei
        "direct_single",  # 0.60 Gwei
        "light_inventory",  # 1.54 Gwei
        "light_inventory",  # 2.00 Gwei
    )
    for rust_dec, bf_wei, exp_fam in zip(
        rust_resp["stress_decisions"], STRESS_REGIMES_WEI, expected_families, strict=True
    ):
        py_dec = arbitrate_reth_burn_routes(
            block_number=BLK_26734269,
            block_hash=BLK_26734269_HASH,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=PROBE_RETH_WEI,
            exchange_rate_wad=BLK_26734269_RATE_WAD,
            base_fee_wei=bf_wei,
            candidates=candidates,
            inventory_reth_wei=PROBE_RETH_WEI,
            min_net_profit_wei=1,
            max_bribe_share_bps=9_500,
        )
        assert rust_dec == py_dec.to_dict(), f"mismatch at base_fee_wei={bf_wei}"
        assert verify_decision_seal(rust_dec) is True
        assert rust_dec["selected_route_family"] == exp_fam

    # 1c. All 6 pairwise family crossovers match Python compute_base_fee_crossover_wei bit-for-bit!
    by_fam = _best_by_family_py(candidates)
    fams = sorted(by_fam)
    expected_pairs: dict[str, dict[str, Any]] = {}
    for i in range(len(fams)):
        for j in range(i + 1, len(fams)):
            key = f"{fams[i]}__vs__{fams[j]}"
            expected_pairs[key] = compute_base_fee_crossover_wei(by_fam[fams[i]], by_fam[fams[j]])
    assert len(expected_pairs) == 6
    assert rust_resp["family_crossovers"] == expected_pairs

    # 1d. Exact crossover boundary flips (c - 1 wei vs c wei) on both switches!
    x_ekubo_wsteth = rust_resp["family_crossovers"]["direct_single__vs__wsteth_two_hop"]
    assert x_ekubo_wsteth["dominance"] == "crossover"
    c1 = x_ekubo_wsteth["crossover_base_fee_wei"]
    assert 3_800_000 < c1 < 3_900_000  # ~0.003875 Gwei

    x_ekubo_light = rust_resp["family_crossovers"]["direct_single__vs__light_inventory"]
    assert x_ekubo_light["dominance"] == "crossover"
    c2 = x_ekubo_light["crossover_base_fee_wei"]
    assert 1_535_000_000 < c2 < 1_536_000_000  # ~1.535574 Gwei

    boundary_req = {
        **req,
        "stress_base_fees_wei": [c1 - 1, c1, c2 - 1, c2],
        "anti_self_bid_audit": None,
    }
    boundary_resp = bridge.arbitrate_reth_burn(boundary_req)
    assert [d["selected_route_family"] for d in boundary_resp["stress_decisions"]] == [
        "wsteth_two_hop",
        "direct_single",
        "direct_single",
        "light_inventory",
    ]


# ---------------------------------------------------------------------------
# 2. Negative EV Floor Rounding, Bribe/Revert/Inventory Edge Cases & Wide U256
# ---------------------------------------------------------------------------


def test_negative_ev_floor_rounding_and_all_rejection_reasons_parity(
    bridge: FastpathBridge,
) -> None:
    """Verify exact mathematical floor vs truncation on negative Fraction EVs and all rejections."""
    # Craft candidates covering every negative/positive fractional rounding edge:
    # - +1/2 wei -> floor 0 (rejected: non_positive_ev)
    # - -1/2 wei -> floor -1 (NOT 0!)
    # - -101/2 wei -> floor -51 (explicit revert_gas_used override)
    # - -100/2 = -50/1 -> floor -50 (exact integer, NOT -51!)
    # - -1/10_000 -> floor -1; -9_999/10_000 -> floor -1; -10_001/10_000 -> floor -2
    # - insufficient_reth_inventory, net_before_bribe_below_minimum, net_after_bribe_below_minimum
    # - eligible route with bribe > policy_max_bribe_wei (bribe_within_policy_cap == False)
    cands = (
        RethBurnRouteCandidate(
            route_id="pos_half_wei",
            route_family="direct_single",
            path_tier="fast",
            venue=EKUBO_ETH_RETH_VENUE,
            pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
            reth_burn_wei=PROBE_RETH_WEI,
            eth_in_wei=BLK_26734269_REDEEMED_WEI - 1,
            gas_used=1,
            win_prob_bps=5_000,
        ),
        RethBurnRouteCandidate(
            route_id="neg_half_wei",
            route_family="direct_single",
            path_tier="fast",
            venue=EKUBO_ETH_RETH_VENUE,
            pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
            reth_burn_wei=PROBE_RETH_WEI,
            eth_in_wei=BLK_26734269_REDEEMED_WEI + 1,
            gas_used=1,
            win_prob_bps=5_000,
        ),
        RethBurnRouteCandidate(
            route_id="neg_101_half_explicit_revert",
            route_family="direct_single",
            path_tier="fast",
            venue=EKUBO_ETH_RETH_VENUE,
            pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
            reth_burn_wei=PROBE_RETH_WEI,
            eth_in_wei=BLK_26734269_REDEEMED_WEI - 10,
            gas_used=100,
            win_prob_bps=5_000,
            revert_prob_bps=5_000,
            revert_gas_used=11,
        ),
        RethBurnRouteCandidate(
            route_id="neg_exact_int_50",
            route_family="direct_single",
            path_tier="fast",
            venue=EKUBO_ETH_RETH_VENUE,
            pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
            reth_burn_wei=PROBE_RETH_WEI,
            eth_in_wei=BLK_26734269_REDEEMED_WEI,
            gas_used=100,
            win_prob_bps=5_000,
            revert_prob_bps=0,
        ),
        RethBurnRouteCandidate(
            route_id="neg_1_bps_of_1",
            route_family="direct_single",
            path_tier="fast",
            venue=EKUBO_ETH_RETH_VENUE,
            pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
            reth_burn_wei=PROBE_RETH_WEI,
            eth_in_wei=BLK_26734269_REDEEMED_WEI,
            gas_used=1,
            win_prob_bps=0,
            revert_prob_bps=1,
        ),
        RethBurnRouteCandidate(
            route_id="neg_10001_bps",
            route_family="direct_single",
            path_tier="fast",
            venue=EKUBO_ETH_RETH_VENUE,
            pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
            reth_burn_wei=PROBE_RETH_WEI,
            eth_in_wei=BLK_26734269_REDEEMED_WEI,
            gas_used=10_001,
            win_prob_bps=0,
            revert_prob_bps=1,
        ),
        RethBurnRouteCandidate(
            route_id="insufficient_inv",
            route_family="light_inventory",
            path_tier="fast",
            venue="light_inventory",
            pool_ids=(),
            reth_burn_wei=PROBE_RETH_WEI,
            eth_in_wei=BLK_26734269_REDEEMED_WEI - 1_000_000,
            gas_used=DEFAULT_LIGHT_INVENTORY_GAS,
            requires_inventory_reth_wei=PROBE_RETH_WEI,
        ),
        RethBurnRouteCandidate(
            route_id="bribe_eats_profit",
            route_family="direct_single",
            path_tier="fast",
            venue=EKUBO_ETH_RETH_VENUE,
            pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
            reth_burn_wei=PROBE_RETH_WEI,
            eth_in_wei=BLK_26734269_REDEEMED_WEI - 1_000,
            gas_used=10,
            bribe_wei=990,
        ),
        RethBurnRouteCandidate(
            route_id="eligible_above_policy_bribe",
            route_family="direct_single",
            path_tier="fast",
            venue=EKUBO_ETH_RETH_VENUE,
            pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
            reth_burn_wei=PROBE_RETH_WEI,
            eth_in_wei=BLK_26734269_REDEEMED_WEI - 1_000,
            gas_used=10,
            bribe_wei=980,  # net_before = 990; policy_cap (95%) = 940; net_after = 10 >= 1!
            opportunity_cost_wei=3,
            win_prob_bps=7_500,
            revert_prob_bps=1_500,
        ),
    )

    for base_fee_wei, min_profit in ((0, 1), (1, 0), (1, 1)):
        req = {
            "block_number": BLK_26734269,
            "block_hash": BLK_26734269_HASH,
            "collateral_epoch_id": f"epoch:neg:{base_fee_wei}:{min_profit}",
            "reth_burn_wei": PROBE_RETH_WEI,
            "exchange_rate_wad": BLK_26734269_RATE_WAD,
            "base_fee_wei": base_fee_wei,
            "inventory_reth_wei": PROBE_RETH_WEI - 1,
            "min_net_profit_wei": min_profit,
            "max_bribe_share_bps": 9_500,
            "candidates": [_candidate_to_req_dict(c) for c in cands],
        }
        rust_resp = bridge.arbitrate_reth_burn(req)
        py_dec = arbitrate_reth_burn_routes(
            block_number=BLK_26734269,
            block_hash=BLK_26734269_HASH,
            collateral_epoch_id=f"epoch:neg:{base_fee_wei}:{min_profit}",
            reth_burn_wei=PROBE_RETH_WEI,
            exchange_rate_wad=BLK_26734269_RATE_WAD,
            base_fee_wei=base_fee_wei,
            candidates=cands,
            inventory_reth_wei=PROBE_RETH_WEI - 1,
            min_net_profit_wei=min_profit,
            max_bribe_share_bps=9_500,
        )
        assert rust_resp["decision"] == py_dec.to_dict()
        assert verify_decision_seal(rust_resp["decision"]) is True

        by_id = {
            e["route_id"]: e
            for e in (*rust_resp["decision"]["ranked_eligible"], *rust_resp["decision"]["rejected"])
        }
        if base_fee_wei == 1 and min_profit == 1:
            assert by_id["neg_101_half_explicit_revert"]["ev_exact"] == {
                "numerator": -101,
                "denominator": 2,
            }
            assert by_id["neg_101_half_explicit_revert"]["ev_floor_wei"] == -51
            assert by_id["neg_exact_int_50"]["ev_exact"] == {"numerator": -50, "denominator": 1}
            assert by_id["neg_exact_int_50"]["ev_floor_wei"] == -50
            assert by_id["neg_1_bps_of_1"]["ev_floor_wei"] == -1
            assert by_id["neg_10001_bps"]["ev_floor_wei"] == -2
            assert by_id["insufficient_inv"]["rejection_reason"] == "insufficient_reth_inventory"
            assert by_id["bribe_eats_profit"]["rejection_reason"] == "net_after_bribe_below_minimum"
            assert by_id["eligible_above_policy_bribe"]["eligible"] is True
            assert by_id["eligible_above_policy_bribe"]["bribe_within_policy_cap"] is False
        if base_fee_wei == 0 and min_profit == 1:
            assert by_id["pos_half_wei"]["ev_exact"] == {"numerator": 1, "denominator": 2}
            assert by_id["pos_half_wei"]["ev_floor_wei"] == 0
            assert by_id["pos_half_wei"]["rejection_reason"] == "non_positive_ev"
            assert by_id["neg_half_wei"]["ev_exact"] == {"numerator": -1, "denominator": 2}
            assert by_id["neg_half_wei"]["ev_floor_wei"] == -1

    # Wide >u128::MAX U256 inputs + empty candidate list parity.
    whale_burn = 10**40
    whale_redeemed = (whale_burn * BLK_26734269_RATE_WAD) // WAD
    whale_cand = RethBurnRouteCandidate(
        route_id="whale_u256",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=whale_burn,
        eth_in_wei=whale_redeemed - 10**30,
        gas_used=200_000,
        bribe_wei=10**25,
        opportunity_cost_wei=777,
        win_prob_bps=8_333,
        revert_prob_bps=1_111,
        revert_gas_used=123_456,
    )
    whale_req = {
        "block_number": BLK_26734269,
        "block_hash": BLK_26734269_HASH,
        "collateral_epoch_id": "epoch:whale",
        "reth_burn_wei": whale_burn,
        "exchange_rate_wad": BLK_26734269_RATE_WAD,
        "base_fee_wei": 10**12,
        "candidates": [_candidate_to_req_dict(whale_cand)],
    }
    whale_rust = bridge.arbitrate_reth_burn(whale_req)
    whale_py = arbitrate_reth_burn_routes(
        block_number=BLK_26734269,
        block_hash=BLK_26734269_HASH,
        collateral_epoch_id="epoch:whale",
        reth_burn_wei=whale_burn,
        exchange_rate_wad=BLK_26734269_RATE_WAD,
        base_fee_wei=10**12,
        candidates=[whale_cand],
    )
    assert whale_rust["decision"] == whale_py.to_dict()
    assert verify_decision_seal(whale_rust["decision"]) is True

    empty_req = {
        "block_number": BLK_26734269,
        "block_hash": BLK_26734269_HASH,
        "collateral_epoch_id": "epoch:empty",
        "reth_burn_wei": PROBE_RETH_WEI,
        "exchange_rate_wad": BLK_26734269_RATE_WAD,
        "base_fee_wei": 50_000_000,
        "candidates": [],
    }
    empty_rust = bridge.arbitrate_reth_burn(empty_req)
    empty_py = arbitrate_reth_burn_routes(
        block_number=BLK_26734269,
        block_hash=BLK_26734269_HASH,
        collateral_epoch_id="epoch:empty",
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=BLK_26734269_RATE_WAD,
        base_fee_wei=50_000_000,
        candidates=[],
    )
    assert empty_rust["decision"] == empty_py.to_dict()
    assert verify_decision_seal(empty_rust["decision"]) is True


# ---------------------------------------------------------------------------
# 3. Exact Tie-Break Ranking Order Parity
# ---------------------------------------------------------------------------


def test_deterministic_tiebreak_ranking_all_levels_parity(bridge: FastpathBridge) -> None:
    """Verify exact tiebreak: ev_exact -> max_bid_capacity -> gas_used -> fast/slow -> route_id."""
    # Level 1: same ev_floor_wei (500), higher exact Fraction (500.5 vs 500.0) wins.
    c_frac_win = RethBurnRouteCandidate(
        route_id="z_frac_500_5",
        route_family="direct_single",
        path_tier="slow",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - 1_001,
        gas_used=300_000,
        win_prob_bps=5_000,
    )
    # Level 2: exact EV == 500/1; higher raw_max_bid_capacity_wei (1999 vs 999) wins!
    # c_bid_win: net_before=2000, bribe=1000 -> net_after=1000, win=5000 -> ev=500/1, bid_cap=1999
    c_bid_win = RethBurnRouteCandidate(
        route_id="y_higher_bid_cap",
        route_family="direct_single",
        path_tier="slow",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - 2_000,
        gas_used=250_000,
        bribe_wei=1_000,
        win_prob_bps=5_000,
    )
    # Level 3: exact EV == 500/1, bid_cap == 999; lower gas_used (180_000 vs 200_000) wins!
    c_gas_win = RethBurnRouteCandidate(
        route_id="x_lower_gas",
        route_family="direct_single",
        path_tier="slow",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - 1_000,
        gas_used=180_000,
        win_prob_bps=5_000,
    )
    # Level 4 & 5: exact EV == 500/1, bid_cap == 999, gas == 200_000 -> fast before slow, then id.
    c_fast_a = RethBurnRouteCandidate(
        route_id="a_fast",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - 1_000,
        gas_used=200_000,
        win_prob_bps=5_000,
    )
    c_fast_b = RethBurnRouteCandidate(
        route_id="b_fast",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - 1_000,
        gas_used=200_000,
        win_prob_bps=5_000,
    )
    c_slow_a = RethBurnRouteCandidate(
        route_id="a_slow",
        route_family="direct_single",
        path_tier="slow",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - 1_000,
        gas_used=200_000,
        win_prob_bps=5_000,
    )

    # Deliberately pass in reversed/scrambled input order!
    scrambled = [c_slow_a, c_fast_b, c_gas_win, c_fast_a, c_bid_win, c_frac_win]
    req = {
        "block_number": BLK_26734269,
        "block_hash": BLK_26734269_HASH,
        "collateral_epoch_id": "epoch:tiebreak:all",
        "reth_burn_wei": PROBE_RETH_WEI,
        "exchange_rate_wad": BLK_26734269_RATE_WAD,
        "base_fee_wei": 0,
        "candidates": [_candidate_to_req_dict(c) for c in scrambled],
    }
    rust_resp = bridge.arbitrate_reth_burn(req)
    py_dec = arbitrate_reth_burn_routes(
        block_number=BLK_26734269,
        block_hash=BLK_26734269_HASH,
        collateral_epoch_id="epoch:tiebreak:all",
        reth_burn_wei=PROBE_RETH_WEI,
        exchange_rate_wad=BLK_26734269_RATE_WAD,
        base_fee_wei=0,
        candidates=scrambled,
    )
    assert rust_resp["decision"] == py_dec.to_dict()
    assert verify_decision_seal(rust_resp["decision"]) is True
    assert [e["route_id"] for e in rust_resp["decision"]["ranked_eligible"]] == [
        "z_frac_500_5",
        "y_higher_bid_cap",
        "x_lower_gas",
        "a_fast",
        "b_fast",
        "a_slow",
    ]


# ---------------------------------------------------------------------------
# 4. Exact Crossover Dominance Cases Parity (always_a, always_b, crossover, identical)
# ---------------------------------------------------------------------------


def test_crossover_all_dominance_modes_and_symmetry_parity(bridge: FastpathBridge) -> None:
    """Verify exact 0-wei parity across always_a, always_b, crossover, and identical."""
    c_dom = RethBurnRouteCandidate(
        route_id="dom_cheaper_low_gas",
        route_family="direct_single",
        path_tier="fast",
        venue=EKUBO_ETH_RETH_VENUE,
        pool_ids=(EKUBO_ETH_RETH_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - 250_000_000_000_000,
        gas_used=170_000,
    )
    c_worse_hi_gas = RethBurnRouteCandidate(
        route_id="worse_high_gas",
        route_family="direct_split",
        path_tier="slow",
        venue="direct_split",
        pool_ids=(EKUBO_ETH_RETH_POOL_ID, UNIV4_C1ACF514_POOL_ID),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - 200_000_000_000_000,
        gas_used=179_500,
    )
    c_same_gas_worse = RethBurnRouteCandidate(
        route_id="same_gas_worse",
        route_family="direct_single",
        path_tier="fast",
        venue="univ4",
        pool_ids=(UNIV4_C1ACF514_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - 100_000_000_000_000,
        gas_used=170_000,
    )
    c_xover_hi = RethBurnRouteCandidate(
        route_id="xover_high_gas",
        route_family="wsteth_two_hop",
        path_tier="slow",
        venue="wsteth_two_hop:0xf24af07c",
        pool_ids=(EKUBO_ETH_WSTETH_POOL_ID, UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - 280_000_000_000_000,  # +30e12 better
        gas_used=259_655,  # delta_gas = 89,655 -> exact non-integer crossover!
    )
    c_xover_exact_int = RethBurnRouteCandidate(
        route_id="xover_exact_0_4_gwei",
        route_family="light_inventory",
        path_tier="fast",
        venue="light_inventory",
        pool_ids=(),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - 200_000_000_000_000,
        gas_used=DEFAULT_LIGHT_INVENTORY_GAS,  # 144,500 (delta vs 179,500 = 35,000)
        extra_cost_wei=14_000_000_000_000,  # exact 0.40 Gwei crossover
        requires_inventory_reth_wei=PROBE_RETH_WEI,
    )

    cands = [c_dom, c_worse_hi_gas, c_same_gas_worse, c_xover_hi, c_xover_exact_int]
    by_id = {c.route_id: c for c in cands}
    pairs = [
        ["dom_cheaper_low_gas", "worse_high_gas"],  # always_a (unequal gas)
        ["worse_high_gas", "dom_cheaper_low_gas"],  # always_b (unequal gas)
        ["dom_cheaper_low_gas", "same_gas_worse"],  # always_a (equal gas)
        ["same_gas_worse", "dom_cheaper_low_gas"],  # always_b (equal gas)
        ["dom_cheaper_low_gas", "dom_cheaper_low_gas"],  # identical
        ["dom_cheaper_low_gas", "xover_high_gas"],  # crossover (delta_gas < 0)
        ["xover_high_gas", "dom_cheaper_low_gas"],  # crossover (delta_gas > 0)
        ["worse_high_gas", "xover_exact_0_4_gwei"],  # exact integer crossover 400_000_000 wei
    ]

    req = {
        "block_number": BLK_26734269,
        "block_hash": BLK_26734269_HASH,
        "collateral_epoch_id": "epoch:dom",
        "reth_burn_wei": PROBE_RETH_WEI,
        "exchange_rate_wad": BLK_26734269_RATE_WAD,
        "base_fee_wei": 50_000_000,
        "inventory_reth_wei": PROBE_RETH_WEI,
        "candidates": [_candidate_to_req_dict(c) for c in cands],
        "crossover_pairs": pairs,
    }
    rust_resp = bridge.arbitrate_reth_burn(req)
    assert len(rust_resp["pair_crossovers"]) == len(pairs)

    expected_doms = (
        "always_a",
        "always_b",
        "always_a",
        "always_b",
        "identical",
        "crossover",
        "crossover",
        "crossover",
    )
    for entry, (id_a, id_b), exp_dom in zip(
        rust_resp["pair_crossovers"], pairs, expected_doms, strict=True
    ):
        assert entry["route_id_a"] == id_a
        assert entry["route_id_b"] == id_b
        py_x = compute_base_fee_crossover_wei(by_id[id_a], by_id[id_b])
        assert entry["crossover"] == py_x
        assert entry["crossover"]["dominance"] == exp_dom

    # Exact rational identity check on non-integer crossover:
    x_non_int = rust_resp["pair_crossovers"][5]["crossover"]
    exact_f = Fraction(
        x_non_int["crossover_exact_wei"]["numerator"],
        x_non_int["crossover_exact_wei"]["denominator"],
    )
    assert exact_f == Fraction(30_000_000_000_000, 89_655)
    assert x_non_int["crossover_base_fee_wei"] == 334_616_029
    # Exact integer crossover check:
    x_int = rust_resp["pair_crossovers"][7]["crossover"]
    assert x_int["crossover_base_fee_wei"] == 400_000_000
    assert x_int["crossover_exact_wei"] == {"numerator": 400_000_000, "denominator": 1}


# ---------------------------------------------------------------------------
# 5. Bidirectional AntiSelfBidLedger Differential Parity
# ---------------------------------------------------------------------------


def test_bidirectional_anti_self_bid_ledger_full_parity(bridge: FastpathBridge) -> None:
    """Bit-for-bit parity with Python AntiSelfBidLedger on bidirectional & multi-epoch replay."""
    cands = _block_26734269_candidates()
    by_id = {c.route_id: c for c in cands}

    # 5a. Built-in bidirectional audit in BOTH regimes:
    # Low base fee (0.001671 Gwei): slow (wsteth_two_hop) beats fast (direct_single).
    # Normal base fee (0.10 Gwei): fast (direct_single) beats slow (wsteth_two_hop).
    for bf_wei in (STRESS_REGIMES_WEI[0], STRESS_REGIMES_WEI[2]):
        epoch_id = f"epoch:bidir:{bf_wei}"
        req = {
            "block_number": BLK_26734269,
            "block_hash": BLK_26734269_HASH,
            "collateral_epoch_id": epoch_id,
            "reth_burn_wei": PROBE_RETH_WEI,
            "exchange_rate_wad": BLK_26734269_RATE_WAD,
            "base_fee_wei": bf_wei,
            "inventory_reth_wei": PROBE_RETH_WEI,
            "candidates": [_candidate_to_req_dict(c) for c in cands],
            "anti_self_bid_audit": {
                "min_replacement_gain_wei": 1,
                "run_bidirectional_audit": True,
            },
        }
        rust_resp = bridge.arbitrate_reth_burn(req)
        audit = rust_resp["anti_self_bid_audit"]
        assert audit is not None
        _assert_locked_flags(audit)
        bidir = audit["bidirectional"]
        assert bidir is not None
        _assert_locked_flags(bidir)
        assert bidir["all_locked_self_bids_blocked"] is True

        # Independently replay identical 4 scenarios in Python AntiSelfBidLedger!
        py_primary = arbitrate_reth_burn_routes(
            block_number=BLK_26734269,
            block_hash=BLK_26734269_HASH,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=PROBE_RETH_WEI,
            exchange_rate_wad=BLK_26734269_RATE_WAD,
            base_fee_wei=bf_wei,
            candidates=cands,
            inventory_reth_wei=PROBE_RETH_WEI,
        )
        best_fast = next(e for e in py_primary.ranked_eligible if e.candidate.path_tier == "fast")
        best_slow = next(e for e in py_primary.ranked_eligible if e.candidate.path_tier == "slow")
        assert bidir["fast_route_id"] == best_fast.candidate.route_id
        assert bidir["slow_route_id"] == best_slow.candidate.route_id

        fast_dec = arbitrate_reth_burn_routes(
            block_number=BLK_26734269,
            block_hash=BLK_26734269_HASH,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=PROBE_RETH_WEI,
            exchange_rate_wad=BLK_26734269_RATE_WAD,
            base_fee_wei=bf_wei,
            candidates=[best_fast.candidate],
            inventory_reth_wei=PROBE_RETH_WEI,
        )
        slow_dec = arbitrate_reth_burn_routes(
            block_number=BLK_26734269,
            block_hash=BLK_26734269_HASH,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=PROBE_RETH_WEI,
            exchange_rate_wad=BLK_26734269_RATE_WAD,
            base_fee_wei=bf_wei,
            candidates=[best_slow.candidate],
            inventory_reth_wei=PROBE_RETH_WEI,
        )

        for key, d1, d2, locked in (
            ("fast_first_unlocked", fast_dec, slow_dec, False),
            ("slow_first_unlocked", slow_dec, fast_dec, False),
            ("fast_first_locked", fast_dec, slow_dec, True),
            ("slow_first_locked", slow_dec, fast_dec, True),
        ):
            py_ledger = AntiSelfBidLedger(min_replacement_gain_wei=1)
            adm1 = py_ledger.try_admit(d1, mark_submitted=locked)
            adm2 = py_ledger.try_admit(d2, mark_submitted=False)
            assert bidir[key] == {
                "applicable": True,
                "first_admission": adm1.to_dict(),
                "challenger_admission": adm2.to_dict(),
                "summary": py_ledger.summary(),
            }, f"mismatch in {key} at base_fee={bf_wei}"

    # 5b. Full multi-epoch, multi-block AntiSelfBidLedger event replay parity!
    # Covers: admitted, duplicate_collateral_epoch, lower_or_equal_ev_than_incumbent,
    # fractional EV gain < 1 wei rejected, unlocked replacement + pool release,
    # lock_submitted -> submission_in_flight_locked, shared_pool_contention across epochs,
    # atomic replacement rollback on foreign pool contention, no_eligible_route,
    # release freeing pools, and light_inventory zero-pool reservation!
    ekubo_id = "direct_single:ekubo_eth_reth_964a1828"
    split_id = "direct_split:ekubo+univ4"
    wsteth_id = "wsteth_two_hop:0xf24af07c"
    light_id = "light_inventory"

    # Add an extra candidate on UniV4 alone (distinct pool from Ekubo) & a fractional-gain cand.
    u4_cand = RethBurnRouteCandidate(
        route_id="direct_single:univ4",
        route_family="direct_single",
        path_tier="fast",
        venue="univ4_eth_reth_c1acf514",
        pool_ids=(UNIV4_C1ACF514_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - 2_000_000_000_000_000,
        gas_used=DEFAULT_DIRECT_UNIV4_GAS,
    )
    frac_base = RethBurnRouteCandidate(
        route_id="frac_base",
        route_family="direct_single",
        path_tier="fast",
        venue="univ4_frac_a",
        pool_ids=(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - 1_000,
        gas_used=1,
        win_prob_bps=5_000,  # ev = 500.0 at base_fee=0
    )
    frac_plus_half = RethBurnRouteCandidate(
        route_id="frac_plus_half",
        route_family="direct_single",
        path_tier="slow",
        venue="univ4_frac_b",
        pool_ids=(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,),
        reth_burn_wei=PROBE_RETH_WEI,
        eth_in_wei=BLK_26734269_REDEEMED_WEI - 1_001,
        gas_used=1,
        win_prob_bps=5_000,  # ev = 500.5 -> gain = 0.5 < 1 wei -> MUST be rejected!
    )
    all_cands = [*cands, u4_cand, frac_base, frac_plus_half]
    by_id = {c.route_id: c for c in all_cands}

    events: list[dict[str, Any]] = [
        # 0. Admit fast Ekubo unlocked on epoch:1 (at 0.001671 Gwei)
        {"op": "try_admit", "collateral_epoch_id": "epoch:1", "route_ids": [ekubo_id]},
        # 1. Duplicate same route on epoch:1 -> duplicate_collateral_epoch
        {"op": "try_admit", "collateral_epoch_id": "epoch:1", "route_ids": [ekubo_id]},
        # 2. Worse challenger on epoch:1 -> lower_or_equal_ev_than_incumbent
        {"op": "try_admit", "collateral_epoch_id": "epoch:1", "route_ids": [u4_cand.route_id]},
        # 3. Superior slow wstETH replaces fast Ekubo atomically and frees Ekubo pool!
        {"op": "try_admit", "collateral_epoch_id": "epoch:1", "route_ids": [wsteth_id]},
        # 4. Now epoch:2 can freely take the freed Ekubo pool (locked)!
        {
            "op": "try_admit",
            "collateral_epoch_id": "epoch:2",
            "route_ids": [ekubo_id],
            "mark_submitted": True,
        },
        # 5. Locked epoch:2 blocks superior wstETH -> submission_in_flight_locked!
        {"op": "try_admit", "collateral_epoch_id": "epoch:2", "route_ids": [wsteth_id]},
        # 6. epoch:3 tries to steal Ekubo pool -> shared_pool_contention!
        {"op": "try_admit", "collateral_epoch_id": "epoch:3", "route_ids": [ekubo_id]},
        # 7. epoch:3 admits UniV4 unlocked
        {"op": "try_admit", "collateral_epoch_id": "epoch:3", "route_ids": [u4_cand.route_id]},
        # 8. epoch:3 tries atomic replacement with split (UniV4 + Ekubo) -> foreign pool contention,
        #    leaving epoch:3 incumbent (UniV4) intact!
        {"op": "try_admit", "collateral_epoch_id": "epoch:3", "route_ids": [split_id]},
        # 9. Lock epoch:1 via lock_submitted, then challenge with Ekubo -> locked!
        {"op": "lock_submitted", "collateral_epoch_id": "epoch:1"},
        {"op": "try_admit", "collateral_epoch_id": "epoch:1", "route_ids": [ekubo_id]},
        # 10. Ineligible decision (empty routes) -> no_eligible_route without mutating state!
        {"op": "try_admit", "collateral_epoch_id": "epoch:none", "route_ids": []},
        # 11. Release epoch:2 (frees Ekubo pool), then epoch:3 split replacement succeeds!
        {"op": "release", "collateral_epoch_id": "epoch:2"},
        {"op": "try_admit", "collateral_epoch_id": "epoch:3", "route_ids": [split_id]},
        # 12. Block+1: light_inventory (pool_ids=[]) locked blocks same-epoch DEX self-bid,
        #     while distinct epoch in block+1 still uses Ekubo freely!
        {
            "op": "try_admit",
            "block_number": BLK_26734269 + 1,
            "collateral_epoch_id": "epoch:inv",
            "route_ids": [light_id],
            "mark_submitted": True,
        },
        {
            "op": "try_admit",
            "block_number": BLK_26734269 + 1,
            "collateral_epoch_id": "epoch:inv",
            "route_ids": [ekubo_id],
        },
        {
            "op": "try_admit",
            "block_number": BLK_26734269 + 1,
            "collateral_epoch_id": "epoch:other",
            "route_ids": [ekubo_id],
        },
        # 13. Block+2: exact fractional +0.5 wei EV gain < 1 wei min_replacement_gain -> rejected!
        {
            "op": "try_admit",
            "block_number": BLK_26734269 + 2,
            "collateral_epoch_id": "epoch:frac",
            "route_ids": ["frac_base"],
            "base_fee_wei": 0,
        },
        {
            "op": "try_admit",
            "block_number": BLK_26734269 + 2,
            "collateral_epoch_id": "epoch:frac",
            "route_ids": ["frac_plus_half"],
            "base_fee_wei": 0,
        },
    ]

    replay_req = {
        "block_number": BLK_26734269,
        "block_hash": BLK_26734269_HASH,
        "collateral_epoch_id": "epoch:1",
        "reth_burn_wei": PROBE_RETH_WEI,
        "exchange_rate_wad": BLK_26734269_RATE_WAD,
        "base_fee_wei": STRESS_REGIMES_WEI[0],
        "inventory_reth_wei": PROBE_RETH_WEI,
        "candidates": [_candidate_to_req_dict(c) for c in all_cands],
        "anti_self_bid_audit": {
            "min_replacement_gain_wei": 1,
            "run_bidirectional_audit": False,
            "events": events,
        },
    }
    rust_replay_resp = bridge.arbitrate_reth_burn(replay_req)
    _assert_no_floats(rust_replay_resp)
    rust_replay = rust_replay_resp["anti_self_bid_audit"]["events_replay"]
    assert rust_replay is not None
    _assert_locked_flags(rust_replay)
    assert len(rust_replay["steps"]) == len(events)

    # Mirror EVERY step in Python AntiSelfBidLedger and assert literal equality!
    py_ledger = AntiSelfBidLedger(min_replacement_gain_wei=1)
    for idx, (ev, rust_step) in enumerate(zip(events, rust_replay["steps"], strict=True)):
        blk = ev.get("block_number", BLK_26734269)
        epoch = ev.get("collateral_epoch_id", "epoch:1")
        op = ev["op"]
        assert rust_step["op"] == op
        if op == "try_admit":
            subset = [by_id[rid] for rid in ev["route_ids"]]
            dec = arbitrate_reth_burn_routes(
                block_number=blk,
                block_hash=BLK_26734269_HASH,
                collateral_epoch_id=epoch,
                reth_burn_wei=PROBE_RETH_WEI,
                exchange_rate_wad=BLK_26734269_RATE_WAD,
                base_fee_wei=ev.get("base_fee_wei", STRESS_REGIMES_WEI[0]),
                candidates=subset,
                inventory_reth_wei=PROBE_RETH_WEI,
            )
            py_adm = py_ledger.try_admit(
                dec,
                mark_submitted=ev.get("mark_submitted", False),
                min_replacement_gain_wei=ev.get("min_replacement_gain_wei"),
            )
            assert rust_step["admission"] == py_adm.to_dict(), f"step {idx} mismatch"
            assert rust_step["reservation"] is None
        elif op == "lock_submitted":
            py_res = py_ledger.lock_submitted(blk, epoch)
            assert rust_step["reservation"] == py_res.to_dict(), f"step {idx} mismatch"
            assert rust_step["admission"] is None
        elif op == "release":
            py_res = py_ledger.release(blk, epoch)
            assert rust_step["reservation"] == py_res.to_dict(), f"step {idx} mismatch"
            assert rust_step["admission"] is None

    assert rust_replay["active_reservations"] == [
        r.to_dict() for r in py_ledger.active_reservations()
    ]
    assert rust_replay["summary"] == py_ledger.summary()
    assert rust_replay["summary"]["self_bid_collisions_admitted"] == 0
    assert rust_replay["summary"]["self_bid_collisions_prevented"] == 8

    # 5c. Bidirectional audit with only one tier eligible -> applicable=False.
    only_fast_req = {
        "block_number": BLK_26734269,
        "block_hash": BLK_26734269_HASH,
        "collateral_epoch_id": "epoch:only_fast",
        "reth_burn_wei": PROBE_RETH_WEI,
        "exchange_rate_wad": BLK_26734269_RATE_WAD,
        "base_fee_wei": STRESS_REGIMES_WEI[0],
        "candidates": [_candidate_to_req_dict(cands[0])],
        "anti_self_bid_audit": {"min_replacement_gain_wei": 1, "run_bidirectional_audit": True},
    }
    only_fast_resp = bridge.arbitrate_reth_burn(only_fast_req)
    bidir_only_fast = only_fast_resp["anti_self_bid_audit"]["bidirectional"]
    assert bidir_only_fast["fast_route_id"] == cands[0].route_id
    assert bidir_only_fast["slow_route_id"] is None
    assert bidir_only_fast["fast_first_unlocked"]["applicable"] is False
    assert bidir_only_fast["all_locked_self_bids_blocked"] is True


# ---------------------------------------------------------------------------
# 6. Hostile Fail-Closed Bridge, Serde & C-ABI Tests
# ---------------------------------------------------------------------------


def test_hostile_fail_closed_bridge_and_ffi(bridge: FastpathBridge) -> None:
    """Every malformed input, float, bool, unknown key, and tampered flag fails closed."""
    base_cand = _candidate_to_req_dict(_block_26734269_candidates()[0])
    valid_req: dict[str, Any] = {
        "block_number": BLK_26734269,
        "block_hash": BLK_26734269_HASH,
        "collateral_epoch_id": "epoch:hostile",
        "reth_burn_wei": PROBE_RETH_WEI,
        "exchange_rate_wad": BLK_26734269_RATE_WAD,
        "base_fee_wei": STRESS_REGIMES_WEI[0],
        "inventory_reth_wei": PROBE_RETH_WEI,
        "candidates": [base_cand],
    }

    # 6a. Raw C-ABI null / empty / invalid UTF-8 / malformed JSON / float / bool / unknown field.
    assert _call_raw_c_abi(bridge, None)["ok"] is False
    assert _call_raw_c_abi(bridge, b"")["ok"] is False
    assert _call_raw_c_abi(bridge, b"\xff\xfe")["ok"] is False
    assert _call_raw_c_abi(bridge, b"{not json")["ok"] is False
    assert (
        _call_raw_c_abi(bridge, json.dumps({**valid_req, "base_fee_wei": 1.5}).encode())["ok"]
        is False
    )
    assert (
        _call_raw_c_abi(bridge, json.dumps({**valid_req, "block_number": True}).encode())["ok"]
        is False
    )
    assert _call_raw_c_abi(bridge, json.dumps({**valid_req, "rogue": 1}).encode())["ok"] is False
    assert (
        _call_raw_c_abi(bridge, json.dumps({**valid_req, "base_fee_wei": "0100"}).encode())["ok"]
        is False
    )
    assert (
        _call_raw_c_abi(bridge, json.dumps({**valid_req, "base_fee_wei": "-1"}).encode())["ok"]
        is False
    )

    # 6b. Bridge sanitizer rejects floats, disallowed bools, non-mapping, interior NUL.
    with pytest.raises(TypeError, match="mapping"):
        bridge.arbitrate_reth_burn("not_a_mapping")  # type: ignore[arg-type]

    for num_field in ("block_number", "reth_burn_wei", "exchange_rate_wad", "base_fee_wei"):
        with pytest.raises(TypeError, match="float"):
            bridge.arbitrate_reth_burn({**valid_req, num_field: 1.5})
        with pytest.raises(TypeError, match="boolean"):
            bridge.arbitrate_reth_burn({**valid_req, num_field: True})

    for cand_num in (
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
        with pytest.raises(TypeError, match="float"):
            bridge.arbitrate_reth_burn({**valid_req, "candidates": [{**base_cand, cand_num: 1.0}]})
        with pytest.raises(TypeError, match="boolean"):
            bridge.arbitrate_reth_burn({**valid_req, "candidates": [{**base_cand, cand_num: True}]})

    with pytest.raises(FastpathCallError, match="control"):
        bridge.arbitrate_reth_burn({**valid_req, "collateral_epoch_id": "epoch\x00bad"})

    with pytest.raises(FastpathCallError, match="compact_wire"):
        bridge.arbitrate_reth_burn({**valid_req, "compact_wire": True})
    with pytest.raises(FastpathCallError, match="compact_wire"):
        bridge.arbitrate_reth_burn({**valid_req, "compact_wire": False})

    # 6c. Domain validation failures in Rust kernel.
    bad_requests: list[tuple[dict[str, Any], str]] = [
        ({**valid_req, "rogue_root": 1}, "unknown field"),
        ({**valid_req, "candidates": [{**base_cand, "rogue_cand": 1}]}, "unknown field"),
        ({**valid_req, "block_hash": "0X" + "0" * 64}, "block_hash"),
        ({**valid_req, "block_hash": "0x1234"}, "block_hash"),
        ({**valid_req, "collateral_epoch_id": " leading"}, "collateral_epoch_id"),
        ({**valid_req, "collateral_epoch_id": "bad\nctrl"}, "control"),
        ({**valid_req, "max_bribe_share_bps": 10_001}, "max_bribe_share_bps"),
        (
            {
                **valid_req,
                "candidates": [{**base_cand, "win_prob_bps": 6_000, "revert_prob_bps": 4_001}],
            },
            "must be <=",
        ),
        (
            {**valid_req, "candidates": [{**base_cand, "route_family": "unknown_family"}]},
            "route_family",
        ),
        (
            {**valid_req, "candidates": [{**base_cand, "path_tier": "medium"}]},
            "path_tier",
        ),
        (
            {**valid_req, "candidates": [{**base_cand, "pool_ids": []}]},
            "requires non-empty pool_ids",
        ),
        (
            {
                **valid_req,
                "candidates": [
                    {
                        **base_cand,
                        "pool_ids": [EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_POOL_ID.upper()],
                    }
                ],
            },
            "duplicate pool_id",
        ),
        (
            {
                **valid_req,
                "candidates": [
                    {
                        **base_cand,
                        "route_family": "light_inventory",
                        "pool_ids": [],
                        "requires_inventory_reth_wei": PROBE_RETH_WEI - 1,
                    }
                ],
            },
            "light_inventory",
        ),
        (
            {**valid_req, "candidates": [{**base_cand, "reth_burn_wei": PROBE_RETH_WEI + 1}]},
            "does not match arbitration reth_burn_wei",
        ),
        (
            {**valid_req, "candidates": [base_cand, base_cand]},
            "duplicate route_id",
        ),
        (
            {**valid_req, "crossover_pairs": [[base_cand["route_id"], "missing_route"]]},
            "unknown route_id",
        ),
        (
            {
                **valid_req,
                "anti_self_bid_audit": {
                    "min_replacement_gain_wei": 1,
                    "run_bidirectional_audit": False,
                    "events": [{"op": "lock_submitted", "collateral_epoch_id": "missing"}],
                },
            },
            "unknown reservation",
        ),
        (
            {
                **valid_req,
                "anti_self_bid_audit": {
                    "min_replacement_gain_wei": 1,
                    "run_bidirectional_audit": False,
                    "events": [
                        {
                            "op": "try_admit",
                            "collateral_epoch_id": "ep",
                            "route_ids": [base_cand["route_id"]],
                            "mark_submitted": True,
                        },
                        {"op": "lock_submitted", "collateral_epoch_id": "ep"},
                    ],
                },
            },
            "already submitted_locked",
        ),
        (
            {
                **valid_req,
                "anti_self_bid_audit": {
                    "min_replacement_gain_wei": 1,
                    "run_bidirectional_audit": False,
                    "events": [{"op": "release", "collateral_epoch_id": "missing"}],
                },
            },
            "unknown reservation",
        ),
    ]
    for bad_req, expected_substr in bad_requests:
        with pytest.raises(FastpathCallError, match=expected_substr):
            bridge.arbitrate_reth_burn(bad_req)

    # 6d. Response decoder fail-closed checks on tampered authority flags, keys, decimals, counts!
    full_req = {
        **valid_req,
        "candidates": [_candidate_to_req_dict(c) for c in _block_26734269_candidates()[:2]],
        "stress_base_fees_wei": [50_000_000],
        "anti_self_bid_audit": {"min_replacement_gain_wei": 1, "run_bidirectional_audit": True},
    }
    encoded_full = pydantic_core.to_json(_sanitize_reth_arbiter_value(full_req, "request"))
    good_raw = _call_raw_c_abi(bridge, encoded_full)["result"]
    assert _decode_reth_arbiter_result(good_raw)["execution_eligible"] is False
    assert _decode_reth_arbiter_result_inplace(
        copy.deepcopy(good_raw)
    ) == _decode_reth_arbiter_result(good_raw)

    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        # Root tampered
        tampered_root = {**good_raw, flag: True}
        assert _decode_reth_arbiter_result_inplace(copy.deepcopy(tampered_root)) is None
        with pytest.raises(FastpathCallError, match=flag):
            _decode_reth_arbiter_result(tampered_root)

        # Nested decision tampered
        tampered_dec = copy.deepcopy(good_raw)
        tampered_dec["decision"][flag] = True
        assert _decode_reth_arbiter_result_inplace(copy.deepcopy(tampered_dec)) is None
        with pytest.raises(FastpathCallError, match=flag):
            _decode_reth_arbiter_result(tampered_dec)

        # Nested admission tampered
        tampered_adm = copy.deepcopy(good_raw)
        tampered_adm["anti_self_bid_audit"]["bidirectional"]["fast_first_locked"][
            "challenger_admission"
        ][flag] = True
        assert _decode_reth_arbiter_result_inplace(copy.deepcopy(tampered_adm)) is None
        with pytest.raises(FastpathCallError, match=flag):
            _decode_reth_arbiter_result(tampered_adm)

    # Tampered self_bid_collisions_admitted > 0 fails closed!
    tampered_coll = copy.deepcopy(good_raw)
    tampered_coll["anti_self_bid_audit"]["bidirectional"]["fast_first_locked"]["summary"][
        "self_bid_collisions_admitted"
    ] = 1
    assert _decode_reth_arbiter_result_inplace(copy.deepcopy(tampered_coll)) is None
    with pytest.raises(FastpathCallError, match="self_bid_collisions_admitted"):
        _decode_reth_arbiter_result(tampered_coll)

    # Tampered schema, extra key, non-canonical decimal, zero denominator fail closed!
    with pytest.raises(FastpathCallError, match="schema"):
        _decode_reth_arbiter_result({**good_raw, "schema": "tampered.v1"})
    with pytest.raises(FastpathCallError, match="key mismatch"):
        _decode_reth_arbiter_result({**good_raw, "extra": 1})
    bad_dec_str = copy.deepcopy(good_raw)
    bad_dec_str["decision"]["reth_burn_wei"] = "0100"
    assert _decode_reth_arbiter_result_inplace(copy.deepcopy(bad_dec_str)) is None
    with pytest.raises(FastpathCallError, match="invalid integer string"):
        _decode_reth_arbiter_result(bad_dec_str)
    bad_den = copy.deepcopy(good_raw)
    bad_den["decision"]["ranked_eligible"][0]["ev_exact"]["denominator"] = "0"
    assert _decode_reth_arbiter_result_inplace(copy.deepcopy(bad_den)) is None
    with pytest.raises(FastpathCallError, match="denominator"):
        _decode_reth_arbiter_result(bad_den)

    # 6d-ii. Compact wire matches verbose bit-for-bit and rejects tampered payloads fail-closed!
    compact_san = _sanitize_reth_arbiter_value(full_req, "request")
    assert isinstance(compact_san, dict)
    encoded_compact = pydantic_core.to_json({**compact_san, "compact_wire": True})
    good_compact = _call_raw_c_abi(bridge, encoded_compact)["result"]
    assert _decode_reth_arbiter_compact(good_compact) == _decode_reth_arbiter_result(good_raw)
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        with pytest.raises(FastpathCallError, match=flag):
            _decode_reth_arbiter_compact({**good_compact, flag: True})
    with pytest.raises(FastpathCallError, match="schema"):
        _decode_reth_arbiter_compact({**good_compact, "schema": "tampered.compact.v1"})
    with pytest.raises(FastpathCallError, match="key mismatch"):
        _decode_reth_arbiter_compact({**good_compact, "rogue": 1})
    bad_compact_idx = copy.deepcopy(good_compact)
    bad_compact_idx["decision"][1][0][0] = 999
    with pytest.raises(FastpathCallError, match="field check"):
        _decode_reth_arbiter_compact(bad_compact_idx)

    # 6e. Missing C-ABI symbol fails closed cleanly.
    saved = bridge._arbitrate_reth_burn_fn
    try:
        bridge._arbitrate_reth_burn_fn = None
        with pytest.raises(FastpathCallError, match="oasis_arbitrate_reth_burn_json"):
            bridge.arbitrate_reth_burn(valid_req)
    finally:
        bridge._arbitrate_reth_burn_fn = saved


# ---------------------------------------------------------------------------
# 7. Release Latency Benchmark (< 0.5 ms p50, target < 0.15 ms)
# ---------------------------------------------------------------------------


def test_reth_arbiter_four_route_four_regime_crossover_release_latency(
    bridge: FastpathBridge,
) -> None:
    """Verify single-FFI 4-route arbitration + 4-regime stress sweep + crossovers p50 < 0.5 ms."""
    if "release" not in bridge.lib_path.parts:
        pytest.skip(f"release binary required for latency assertion; loaded {bridge.lib_path}")

    candidates = _block_26734269_candidates()
    req: dict[str, Any] = {
        "block_number": BLK_26734269,
        "block_hash": BLK_26734269_HASH,
        "collateral_epoch_id": "epoch:latency:26734269",
        "reth_burn_wei": PROBE_RETH_WEI,
        "exchange_rate_wad": BLK_26734269_RATE_WAD,
        "base_fee_wei": 1_671_000,  # 0.001671 Gwei
        "inventory_reth_wei": PROBE_RETH_WEI,
        "min_net_profit_wei": 1,
        "max_bribe_share_bps": 9_500,
        "candidates": [_candidate_to_req_dict(c) for c in candidates],
        "stress_base_fees_wei": [50_000_000, 100_000_000, 600_000_000, 2 * GWEI],
    }

    # Warmup 20 calls.
    for _ in range(20):
        resp = bridge.arbitrate_reth_burn(req)
        assert resp["execution_eligible"] is False
        assert len(resp["stress_decisions"]) == 4
        assert len(resp["family_crossovers"]) == 6

    # Measure 200 end-to-end calls through FastpathBridge.arbitrate_reth_burn.
    timings_ns: list[int] = []
    for _ in range(200):
        t0 = time.perf_counter_ns()
        resp = bridge.arbitrate_reth_burn(req)
        timings_ns.append(time.perf_counter_ns() - t0)
        assert resp["release_permitted"] is False

    # Also measure phase breakdown (py_enc, ffi, py_dec).
    raw_fn = bridge._arbitrate_reth_burn_fn
    assert raw_fn is not None
    enc_ns: list[int] = []
    ffi_ns: list[int] = []
    dec_ns: list[int] = []
    for _ in range(200):
        t0 = time.perf_counter_ns()
        sanitized = _sanitize_reth_arbiter_value(req, "request")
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
        parsed: Any = pydantic_core.from_json(raw_bytes, allow_inf_nan=False, cache_strings="all")
        decoded = _decode_reth_arbiter_compact(parsed["result"])
        t3 = time.perf_counter_ns()
        assert decoded["release_permitted"] is False
        enc_ns.append(t1 - t0)
        ffi_ns.append(t2 - t1)
        dec_ns.append(t3 - t2)

    timings_ns.sort()
    p50_ms = statistics.median(timings_ns) / 1_000_000.0
    p95_ms = timings_ns[189] / 1_000_000.0
    py_enc_ms = statistics.median(enc_ns) / 1_000_000.0
    ffi_ms = statistics.median(ffi_ns) / 1_000_000.0
    py_dec_ms = statistics.median(dec_ns) / 1_000_000.0
    print(
        f"reth_arbiter_4route_4regime_release_latency: "
        f"py_enc_ms={py_enc_ms:.4f}ms ffi_ms={ffi_ms:.4f}ms py_dec_ms={py_dec_ms:.4f}ms "
        f"total_p50_ms={p50_ms:.4f}ms total_p95_ms={p95_ms:.4f}ms"
    )
    assert p50_ms < 0.5, f"expected release p50 < 0.5ms, got p50={p50_ms:.4f}ms p95={p95_ms:.4f}ms"
