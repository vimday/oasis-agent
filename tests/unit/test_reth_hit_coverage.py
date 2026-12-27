"""Offline event-level quantity coverage for pinned rETH ladders."""

from typing import Any

import pytest

from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID
from oasis_agent.fastpath.reth_direct_multitick import multitick_ladder_plan
from oasis_agent.fastpath.reth_quote_ladder import NATURAL_SIZES_WEI, STANDARD_SIZES_WEI
from scripts.reth_hit_coverage import hit_coverage

BASE = 10**17
EXTRA = 6 * 10**15


def _event(
    pos: int,
    amount: int = BASE,
    *,
    quote: str = "available",
    status: str = "matched",
    burn: bool = False,
    pool: str = EKUBO_ETH_RETH_POOL_ID,
) -> dict[str, Any]:
    return {
        "pool_id": pool,
        "tx_hash": f"0x{1000 + pos:064x}",
        "block_number": 100,
        "log_index": pos,
        "direction": "eth_to_reth",
        "burn_in_receipt": burn,
        "reth_out_wei": str(amount),
        "fixed_quote_status": quote,
        "status": status,
        "event_status": "candidate" if status != "multiple_swaps" else status,
        "counts_toward_threshold": status == "matched",
        "quote_kind": "preissued" if status == "matched" else None,
        "predeclared_reth_out_wei": str(amount) if status == "matched" else None,
        "depth_status": "quoted" if status == "matched" else None,
        "fill_match": "exact" if status == "matched" else None,
    }


def test_plan_and_three_stages_keep_every_known_forward_event() -> None:
    assert len(NATURAL_SIZES_WEI) == 32 and set(STANDARD_SIZES_WEI) <= set(NATURAL_SIZES_WEI)
    plan = multitick_ladder_plan(BASE, NATURAL_SIZES_WEI, max_ticks_per_pool=16)
    assert list(map(int, plan["sizes_wei"])) == list(NATURAL_SIZES_WEI)
    rows = [
        _event(0, burn=True),
        _event(1, EXTRA, pool=UNIV4_C1ACF514_POOL_ID),
        _event(2, EXTRA, status="multiple_swaps"),
        _event(3, BASE, status="multiple_swaps"),
        _event(4, EXTRA + 1, quote="amount_not_preissued", status="curve_paired"),
        *[
            _event(i, EXTRA, quote=reason, status=reason)
            for i, reason in enumerate(
                ("late_quote", "missing_parent_capture", "unpriced", "bitmap_not_revalidated"), 5
            )
        ],
    ]
    rows[3]["tx_hash"] = rows[2]["tx_hash"]
    rows.extend(
        _event(i, quote="other_direction", status="invalid_direction")
        | {"direction": direction, "reth_out_wei": None}
        for i, direction in enumerate(("reth_to_eth", "unknown"), 9)
    )
    result = hit_coverage(rows, NATURAL_SIZES_WEI)
    assert result["covers_full_baseline"] and result["fixed_hits_improved"] is True
    assert result["events"] == 11 and result["unique_transactions"] == 10
    assert result["forward_events"] == 9 and result["non_burn_events"] == 10
    assert result["direction_counts"] == {"eth_to_reth": 9, "reth_to_eth": 1, "unknown": 1}
    assert result["by_burn"]["non_burn"]["combined"]["fixed_matches"] == 1
    for key, expected in (
        ("baseline", (2, 2, 1)),
        ("additional", (6, 2, 1)),
        ("combined", (8, 4, 2)),
    ):
        part = result[key]
        for name, count in zip(
            ("amount_hits", "available_quotes", "fixed_matches"), expected, strict=True
        ):
            assert part[name] == count
            assert part[name + "_bps"] == count * 10_000 // 9
    assert result["combined"]["quote_blockers"] == {
        "late_quote": 1,
        "missing_parent_capture": 1,
        "unpriced": 1,
        "bitmap_not_revalidated": 1,
    }
    assert result["combined"]["match_blockers"] == {"multiple_swaps": 2}
    assert result["by_pool"][UNIV4_C1ACF514_POOL_ID]["additional"]["fixed_matches"] == 1
    assert result["by_pool"][UNIV4_E8CD99D0_POOL_ID]["combined"]["fixed_matches_bps"] is None
    assert result["counts_toward_threshold"] is result["counts_toward_direct_5bps_gate"] is False


def test_partial_plan_does_not_invent_baseline_or_improvement() -> None:
    rows = [
        _event(0, EXTRA),
        _event(1, BASE, quote="amount_not_preissued", status="missing_parent_capture"),
    ]
    result = hit_coverage(rows, [EXTRA, BASE * 2])
    assert not result["covers_full_baseline"] and result["fixed_hits_improved"] is None
    assert result["baseline"]["amount_hits"] == 0
    assert result["additional"]["amount_hits_bps"] == 5_000
    assert result["combined"]["median_nearest_quantity_gap"] == {
        "numerator": 47,
        "denominator": 100,
    }
    assert hit_coverage([_event(0)], STANDARD_SIZES_WEI)["fixed_hits_improved"] is False


def test_empty_has_no_shares_or_inferred_price_signal() -> None:
    result = hit_coverage([], NATURAL_SIZES_WEI)
    assert result["fixed_hits_improved"] is None
    for group in ("baseline", "additional", "combined"):
        assert result[group]["amount_hits_bps"] is result[group]["fixed_matches_bps"] is None
        assert result[group]["median_nearest_quantity_gap"] is None


def test_on_time_extra_quote_without_a_verified_fill_is_not_an_improvement() -> None:
    result = hit_coverage(
        [_event(1, EXTRA, status="multiple_swaps"), _event(2, BASE)],
        NATURAL_SIZES_WEI,
    )
    assert result["fixed_hits_improved"] is False
    assert result["additional"]["available_quotes"] == 1
    assert result["additional"]["fixed_matches"] == 0
    assert result["additional"]["amount_blockers"] == {"other_group": 1}
    assert result["combined"]["fixed_matches"] == result["baseline"]["fixed_matches"] == 1
    assert len(result["additional_sizes_wei"]) == 13


@pytest.mark.parametrize(
    "sizes",
    [[], [1], [1, 1], [2, 1], [True, 2], [1, 2.0], [0, 2], [1, 1 << 127], list(range(1, 34))],
)
def test_invalid_plan_rejected(sizes: list[Any]) -> None:
    with pytest.raises(ValueError):
        hit_coverage([], sizes)


@pytest.mark.parametrize(
    "change",
    [
        {"fixed_quote_status": "late_quote"},
        {"fixed_quote_status": "extra"},
        {"fixed_quote_status": "amount_not_preissued"},
        {"fixed_quote_status": "other_direction"},
        {"counts_toward_threshold": 1},
        {"quote_kind": "frozen_curve"},
        {"status": "curve_paired"},
        {"event_status": "multiple_swaps"},
        {"burn_in_receipt": 0},
        {"pool_id": "unknown"},
        {"reth_out_wei": "01"},
        {"reth_out_wei": True},
        {"reth_out_wei": str(BASE + 1)},
    ],
)
def test_inconsistent_comparison_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        hit_coverage([_event(0) | change], NATURAL_SIZES_WEI)


def test_duplicate_event_cannot_inflate_lift() -> None:
    with pytest.raises(ValueError):
        hit_coverage([_event(0, EXTRA)] * 2, NATURAL_SIZES_WEI)
    with pytest.raises(ValueError):
        hit_coverage([_event(0), _event(0, burn=True) | {"log_index": 1}], NATURAL_SIZES_WEI)
