"""Natural target-pool swaps over synthetic sealed multi-tick parent states."""

from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest

from oasis_agent.fastpath import reth_direct_multitick as mt
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID as C1
from oasis_agent.fastpath.cl_tick_probe import UNIV4_E8CD99D0_POOL_ID as E8
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID as EK
from oasis_agent.fastpath.reth_direct_quotes import direct_quotes_for_size
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI
from scripts.replay_reth_direct_quotes import Frame
from scripts.reth_natural_gate import check_closing_prices, compare_natural_block, natural_gate
from scripts.reth_natural_receipts import validate_natural_receipt
from tests.unit import test_reth_natural_receipts as receipt_fixture
from tests.unit.test_reth_direct_multitick import (
    _c1_gap_ticks,
    _e8_unlocking_ticks,
    _ekubo_adjacent_ticks,
    _mainnet_like_pools,
)


def _hash(number: int) -> str:
    return f"0x{number:064x}"


@pytest.fixture
def parent() -> Frame:
    pools = _mainnet_like_pools()
    ticks: dict[str, list[TickLiquidityDelta] | list[dict[str, Any]]] = {
        EK: _ekubo_adjacent_ticks(pools[EK]),
        C1: _c1_gap_ticks(pools[C1]),
        E8: _e8_unlocking_ticks(),
    }
    plan = mt.multitick_ladder_plan(10**17, STANDARD_SIZES_WEI, max_ticks_per_pool=8)
    ladder = mt.build_multitick_pool_ladder(list(pools.values()), ticks, plan)
    return Frame(
        number=100,
        block_hash=_hash(100),
        parent_hash=_hash(99),
        timestamp=1000,
        base_fee=1,
        quoted_at_ms=1_001_000,
        size=10**17,
        pools=[],
        quotes={},
        ladder=ladder,
        state_id=3,
        burns={},
        report_hash="b" * 64,
        header_digests={},
        state_digests={},
        tick_id=4,
    )


@pytest.fixture
def child(parent: Frame) -> Frame:
    # No child ladder is needed to evaluate an earlier quote.
    return replace(
        parent,
        number=101,
        block_hash=_hash(101),
        parent_hash=_hash(100),
        timestamp=1012,
        quoted_at_ms=1_013_000,
        ladder=None,
    )


def _event(parent: Frame, pid: str, pos: int, amount: int = 10**17) -> dict[str, Any]:
    assert parent.ladder is not None
    amount_in = mt.evaluate_frozen_multitick_curve(pid, parent.ladder["curves"][pid], amount)
    return {
        "pool_id": pid,
        "tx_hash": _hash(1000 + pos),
        "block_number": 101,
        "block_hash": _hash(101),
        "tx_index": pos,
        "log_index": pos,
        "venue": "ekubo" if pid == EK else "univ4",
        "direction": "eth_to_reth",
        "reth_out_wei": str(amount),
        "realized_eth_in_wei": str(amount_in),
        "status": "candidate",
        "burn_in_receipt": False,
        "receipt_evidence_id": 10 + pos,
    }


def _all(parent: Frame) -> list[dict[str, Any]]:
    return [_event(parent, pid, i) for i, pid in enumerate((EK, C1, E8), 1)]


@pytest.mark.parametrize("pid", [EK, C1, E8])
def test_last_swap_must_explain_price_movement(parent: Frame, child: Frame, pid: str) -> None:
    pools = _mainnet_like_pools()
    parent = replace(parent, pools=list(pools.values()))
    key = "sqrt_ratio_raw" if pid == EK else "sqrt_price_x96"
    price = pools[pid][key] - 1
    pools[pid] = pools[pid] | {key: price}
    child = replace(child, pools=list(pools.values()))
    event = {
        "pool_id": pid,
        "direction": "eth_to_reth",
        "post_swap_tick": pools[pid]["tick"],
        "post_swap_" + key: str(price),
        "log_index": 2,
    }
    first = event | {
        "direction": "reth_to_eth",
        "post_swap_" + key: str(price + 2),
        "log_index": 1,
    }
    check_closing_prices(parent, child, [event, first])
    with pytest.raises(ValueError, match="closing price"):
        check_closing_prices(parent, child, [])
    with pytest.raises(ValueError, match="closing price"):
        check_closing_prices(None, child, [first])
    # The last event matches the closing slot, but the first buy moved the wrong way.
    with pytest.raises(ValueError, match="direction"):
        check_closing_prices(parent, child, [event, first | {"direction": "eth_to_reth"}])
    # No parent at the start of a window. The second swap still has a known starting price.
    with pytest.raises(ValueError, match="direction"):
        check_closing_prices(None, child, [event | {"direction": "reth_to_eth"}, first])


def test_receipt_matching_parent_quote_cannot_explain_rising_v4_price(
    parent: Frame, child: Frame
) -> None:
    f = receipt_fixture
    paid = int(_event(parent, E8, 0)["realized_eth_in_wei"])
    receipt = f._fixture(paid=paid, out=10**17)
    (event,) = validate_natural_receipt(f.HEAD, receipt["logs"][:1], f.TX, receipt)
    assert event["status"] == "candidate"
    pools = _mainnet_like_pools()
    parent = replace(
        parent, number=f.HEIGHT - 1, block_hash=f.HEAD["parentHash"], pools=list(pools.values())
    )
    pools[E8] = pools[E8] | {"tick": 0, "sqrt_price_x96": 1 << 96}
    child = replace(
        child,
        number=f.HEIGHT,
        block_hash=f.HEAD["hash"],
        parent_hash=parent.block_hash,
        pools=list(pools.values()),
    )
    assert compare_natural_block(parent, child, [event])[0]["difference_wei"] == "0"
    with pytest.raises(ValueError, match="direction"):
        check_closing_prices(parent, child, [event])


@pytest.mark.parametrize("pid", [EK, C1, E8])
@pytest.mark.parametrize("direction", ["eth_to_reth", "reth_to_eth", "unknown"])
def test_unchanged_swap_price_allows_compact_rounding_and_unknown_direction(
    parent: Frame, child: Frame, pid: str, direction: str
) -> None:
    pools = _mainnet_like_pools()
    parent = replace(parent, pools=list(pools.values()))
    child = replace(child, pools=list(pools.values()))
    key = "sqrt_ratio_raw" if pid == EK else "sqrt_price_x96"
    event = {
        "pool_id": pid,
        "direction": direction,
        "post_swap_tick": pools[pid]["tick"],
        "post_swap_" + key: str(pools[pid][key]),
        "log_index": 1,
    }
    if pid == EK or direction == "unknown":
        check_closing_prices(parent, child, [event])
    else:
        with pytest.raises(ValueError, match="direction"):
            check_closing_prices(parent, child, [event])


def test_cached_v4_bitmap_can_miss_a_new_tick_even_with_zero_crossings(
    parent: Frame, child: Frame
) -> None:
    pools = _mainnet_like_pools()
    e8 = pools[E8]
    # A new range below the current tick leaves slot0 and active liquidity unchanged.
    old = [TickLiquidityDelta(-1560, e8["liquidity"])]
    fresh = [TickLiquidityDelta(-1530, -(10**22)), TickLiquidityDelta(-1550, 10**22), *old]
    plan = mt.multitick_ladder_plan(parent.size, STANDARD_SIZES_WEI, max_ticks_per_pool=8)
    states = list(pools.values())
    stale_quote = mt.quote_pool_multitick_exact_out(e8, old, 2 * 10**16)
    actual_quote = mt.quote_pool_multitick_exact_out(e8, fresh, 2 * 10**16)
    assert stale_quote["ticks_crossed"] == 0 and actual_quote["ticks_crossed"] == 1
    assert stale_quote["eth_in_wei"] == 23_350_696_197_533_405
    assert actual_quote["eth_in_wei"] == 23_320_306_360_339_010
    cached = replace(
        parent,
        pools=states,
        cached_bitmap=True,
        ladder=mt.build_multitick_pool_ladder(states, {E8: old}, plan),
    )
    refreshed = replace(
        parent,
        pools=states,
        cached_bitmap=False,
        ladder=mt.build_multitick_pool_ladder(states, {E8: fresh}, plan),
    )
    for offset, status in ((0, "matched"), (1, "curve_paired")):
        big = _event(refreshed, E8, 1, 2 * 10**16 - offset)
        blocked = compare_natural_block(cached, child, [big])[0]
        assert blocked["status"] == "bitmap_not_revalidated"
        assert blocked["counts_toward_threshold"] is False
        assert natural_gate([blocked])["combined_diagnostic"]["matched_quotes"] == 0
        restored = compare_natural_block(refreshed, child, [big])[0]
        assert restored["status"] == status and restored["difference_wei"] == "0"

        small = _event(refreshed, E8, 2, 10**15 + offset)
        direct = next(
            q for q in direct_quotes_for_size(states, 10**15 + offset) if q["pool_id"] == E8
        )
        allowed = compare_natural_block(cached, child, [small])[0]
        assert allowed["status"] == status
        assert allowed["quoted_eth_in_wei"] == direct["eth_in_wei"] is not None
        # A successful single-tick quote alone is insufficient when its cost differs.
        changed = replace(cached, pools=[e8 | {"liquidity": e8["liquidity"] * 2}])
        different = next(
            q for q in direct_quotes_for_size(changed.pools, 10**15 + offset) if q["pool_id"] == E8
        )
        assert different["status"] == "quoted" and different["eth_in_wei"] != direct["eth_in_wei"]
        assert (
            compare_natural_block(changed, child, [small])[0]["status"] == "bitmap_not_revalidated"
        )


def test_cross_tick_fixed_levels_reverse_and_prior_transactions(
    parent: Frame, child: Frame
) -> None:
    reverse = _event(parent, E8, 0) | {
        "direction": "reth_to_eth",
        "status": "reverse",
        "reth_out_wei": None,
        "realized_eth_in_wei": None,
    }
    events = [*_all(parent), reverse]
    events[0]["burn_in_receipt"] = True
    rows = compare_natural_block(parent, child, events)
    assert [r["status"] for r in rows] == ["reverse", "matched", "matched", "matched"]
    assert rows[-1]["ticks_crossed"] >= 1
    assert rows[-1]["prior_same_pool_transactions"] == 1
    assert rows[-1]["receipt_evidence_id"] == 13
    assert all(r["counts_toward_direct_5bps_gate"] is False for r in rows)
    result = natural_gate(rows)
    assert result["status"] == "within_threshold" and result["matched_quotes"] == 3
    assert result["counts_toward_direct_5bps_gate"] is False
    assert result["flow"]["events"] == 4
    assert result["flow"]["burn_receipt_events"] == 1
    assert result["flow"]["by_pool"][E8]["with_prior_same_pool_transaction"] == 1
    timing = result["order_diagnostic"]["by_pool"][E8]
    assert timing["first_transaction"]["median_exact_bps"] is None
    assert timing["after_other_transaction"]["matched_quotes"] == 1
    assert events[0]["status"] == "candidate"


def test_independent_curve_diagnostic_preserves_distinct_swaps_in_one_tx(
    parent: Frame, child: Frame
) -> None:
    events = _all(parent)
    events[2] = _event(parent, E8, 3, 10**17 + 1)
    events.append(_event(parent, E8, 4) | {"tx_hash": events[2]["tx_hash"], "tx_index": 3})
    rows = compare_natural_block(parent, child, events)
    assert rows[2]["status"] == "curve_paired"
    assert rows[3]["prior_same_pool_swaps"] == 1
    assert rows[3]["prior_same_pool_transactions"] == 0
    result = natural_gate(rows)
    assert result["within_threshold"] is None
    assert result["blockers"] == {"curve_paired": 1}
    assert result["combined_diagnostic"]["within_threshold"] is True
    assert result["combined_diagnostic"]["counts_toward_threshold"] is False
    assert result["flow"]["unique_transactions"] == 3


def test_relabeling_an_unpaired_buy_as_reverse_cannot_hide_it(parent: Frame, child: Frame) -> None:
    events = [*_all(parent), _event(parent, EK, 4) | {"status": "invalid_swap_state"}]
    rows = compare_natural_block(parent, child, events)
    rows[-1]["direction"] = "reth_to_eth"
    with pytest.raises(ValueError):
        natural_gate(rows)


def test_no_repricing_from_a_missing_or_wrong_parent_ladder(parent: Frame, child: Frame) -> None:
    for ladder in (None, {"schema": "single_tick"}):
        rows = compare_natural_block(replace(parent, ladder=ladder), child, _all(parent))
        assert natural_gate(rows)["blockers"] == {"missing_multitick_ladder": 3}


def test_duplicate_or_inconsistent_transaction_order_rejected(parent: Frame, child: Frame) -> None:
    events = _all(parent)
    with pytest.raises(ValueError):
        compare_natural_block(parent, child, [*events, events[0]])
    with pytest.raises(ValueError):
        compare_natural_block(parent, child, [*events, _event(parent, EK, 4) | {"tx_index": 1}])


@pytest.mark.parametrize("direction", ["eth_to_reth", "unknown"])
def test_unknown_or_unmatched_blocks_even_if_three_pools_match(
    parent: Frame, child: Frame, direction: str
) -> None:
    blocked = _event(parent, EK, 4) | {"direction": direction, "status": "bad_state"}
    result = natural_gate(compare_natural_block(parent, child, [*_all(parent), blocked]))
    assert result["blockers"] == {"bad_state": 1}
    assert result["within_threshold"] is None
    assert result["combined_diagnostic"]["within_threshold"] is None


def test_missing_or_late_parent_or_outside_ladder_preserves_evidence(
    parent: Frame, child: Frame
) -> None:
    event = _event(parent, E8, 3)
    for previous in (None, replace(parent, number=99)):
        assert (
            compare_natural_block(previous, child, [event])[0]["status"] == "missing_parent_capture"
        )
    late = replace(parent, quoted_at_ms=child.timestamp * 1000)
    assert compare_natural_block(late, child, [event])[0]["status"] == "late_quote"
    row = compare_natural_block(parent, child, [event | {"reth_out_wei": "1"}])[0]
    assert row["status"] == "unpriced" and row["depth_status"] == "outside_ladder"
    assert natural_gate([])["within_threshold"] is None


def test_one_pool_breach_and_duplicate_cannot_hide_in_pooled_success(
    parent: Frame, child: Frame
) -> None:
    events = _all(parent)
    events[0]["realized_eth_in_wei"] = str(int(events[0]["realized_eth_in_wei"]) * 2)
    rows = compare_natural_block(parent, child, events)
    result = natural_gate(rows)
    assert result["pooled_within_threshold"] is True and result["within_threshold"] is False
    assert result["by_pool"][EK]["median_exact_bps"] == {"numerator": "5000", "denominator": "1"}
    with pytest.raises(ValueError):
        natural_gate([*rows, rows[0]])
    with pytest.raises(ValueError):
        natural_gate([rows[0] | {"difference_wei": "0"}])


@pytest.mark.parametrize(
    "changes",
    [
        {"pool_id": _hash(901)},
        {"venue": "ekubo"},
        {"block_number": True},
        {"block_hash": _hash(9)},
        {"tx_index": 0.0},
        {"log_index": False},
        {"burn_in_receipt": 0},
        {"direction": "buy"},
        {"status": "matched"},
    ],
)
def test_malformed_event_cannot_replace_target(
    parent: Frame, child: Frame, changes: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        compare_natural_block(parent, child, [_event(parent, E8, 0) | changes])


def test_conflicting_parent_or_quote_commitment_refused(parent: Frame, child: Frame) -> None:
    events = _all(parent)
    with pytest.raises(ValueError):
        compare_natural_block(parent, replace(child, parent_hash=_hash(5)), events)
    assert parent.ladder is not None
    parent.ladder["ladder_sha256"] = "0" * 64
    with pytest.raises(ValueError):
        compare_natural_block(parent, child, events)


@pytest.mark.parametrize(("offset", "expected"), [(0, "matched"), (1, "curve_paired")])
def test_delivered_pool_leg_does_not_promote_the_route(
    parent: Frame, child: Frame, offset: int, expected: str
) -> None:
    f = receipt_fixture
    amount = 10**17 + offset
    paid = int(_event(parent, E8, 0, amount)["realized_eth_in_wei"])
    receipt = f._fixture(paid=paid, out=amount, forward=True)
    (event,) = validate_natural_receipt(f.HEAD, receipt["logs"][:1], f.TX, receipt)
    parent = replace(parent, number=f.HEIGHT - 1, block_hash=f.HEAD["parentHash"])
    child = replace(
        child, number=f.HEIGHT, block_hash=f.HEAD["hash"], parent_hash=parent.block_hash
    )
    direct = f._fixture(paid=paid, out=amount)
    candidates = validate_natural_receipt(f.HEAD, direct["logs"][:1], f.TX, direct)
    with patch(
        "scripts.reth_natural_gate.compare_multitick_quote_to_fill",
        wraps=mt.compare_multitick_quote_to_fill,
    ) as price:
        original = compare_natural_block(parent, child, candidates)
        price.assert_called_once()
    assert original[0]["status"] == original[0]["pool_leg_diagnostic"]["status"] == expected
    assert natural_gate(original)["pool_leg_diagnostic"]["additional_pairs"] == 0
    rows = compare_natural_block(parent, child, [event])
    gate = natural_gate(rows)
    assert gate["blockers"] == {"ambiguous_reth_flow": 1}
    assert gate["combined_diagnostic"]["matched_quotes"] == gate["flow"]["fixed_matches"] == 0
    leg = rows[0]["pool_leg_diagnostic"]
    assert leg["status"] == expected and leg["difference_wei"] == "0"
    assert leg["quote_block_hash"] == parent.block_hash
    report = gate["pool_leg_diagnostic"]
    for obj in (leg, report, report["by_pool"][E8]):
        assert obj["counts_toward_threshold"] is obj["counts_toward_direct_5bps_gate"] is False
    assert report["by_pool"][E8]["matched_quotes"] == report["matched_quotes"] == 1
    assert report["additional_pairs"] == 1
    assert report["fixed_matches"] == (1 - offset) and report["curve_pairs"] == offset
    assert report["median_exact_bps"] == {"numerator": "0", "denominator": "1"}
    for previous, reason in (
        (None, "missing_parent_capture"),
        (replace(parent, quoted_at_ms=child.timestamp * 1000), "late_quote"),
        (replace(parent, cached_bitmap=True), "bitmap_not_revalidated"),
    ):
        blocked = compare_natural_block(previous, child, [event])
        assert blocked[0]["status"] == "ambiguous_reth_flow"
        diag = natural_gate(blocked)["pool_leg_diagnostic"]
        assert diag["exclusions"] == {reason: 1}
        assert diag["matched_quotes"] == 0 and diag["median_exact_bps"] is None
    leg["difference_wei"] = "1"
    with pytest.raises(ValueError):
        natural_gate(rows)
