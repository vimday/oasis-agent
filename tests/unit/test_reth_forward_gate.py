"""Aggregate replayed trades, including deliberately mixed forward windows."""

from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from scripts.replay_reth_direct_quotes import POOL_IDS
from scripts.reth_forward_gate import forward_gate
from tests.unit.test_reth_direct_replay import COST, OUT, _fixtures, _replay


def _row(tx: int, pool: int, difference: int = 0, paid: int = 10_000) -> dict[str, Any]:
    error = Fraction(abs(difference) * 10_000, paid)
    return {
        "tx_hash": f"0x{tx:064x}",
        "pool_id": POOL_IDS[pool],
        "status": "matched",
        "quote_kind": "preissued",
        "depth_status": "quoted",
        "fill_match": "exact",
        "reth_out_wei": "101",
        "predeclared_reth_out_wei": "101",
        "realized_eth_in_wei": str(paid),
        "quoted_eth_in_wei": str(paid + difference),
        "difference_wei": str(difference),
        "absolute_error_bps": {
            "numerator": str(error.numerator),
            "denominator": str(error.denominator),
        },
    }


def test_empty_gate_preserves_unknown_and_missing_pool_counts() -> None:
    result = forward_gate([])
    assert result["status"] == "insufficient_evidence"
    assert result["within_threshold"] is None
    assert result["median_exact_bps"] is None
    assert result["missing_pool_samples"] == 3
    for pool in result["by_pool"].values():
        assert pool["reason"] == "missing_sample"
        assert pool["missing_samples"] == 1
        assert pool["within_threshold"] is None


def test_recompute_each_transaction_instead_of_averaging_window_medians() -> None:
    # One window contains a 100 bps outlier. The three later observations are
    # pooled at the transaction level, producing the exact inclusive 5 bps cutoff.
    first = [_row(1, 0, 100)]
    later = [_row(2, 0, -6), _row(3, 0, 4), _row(4, 0, 3), _row(5, 1, 5), _row(6, 2, 5)]
    result = forward_gate(first + later)
    assert result == forward_gate(later + first)
    assert result["unique_transactions"] == result["matched_quotes"] == 6
    assert result["status"] == "within_threshold"
    assert result["within_threshold"] is True
    assert result["missing_pool_samples"] == 0
    assert result["by_pool"][POOL_IDS[0]]["median_exact_bps"] == {
        "numerator": "5",
        "denominator": "1",
    }


def test_pooled_success_cannot_hide_a_pool_beyond_threshold_or_missing_samples() -> None:
    rows = [_row(1, 0, 1, 1999), _row(2, 1), _row(3, 1)]
    result = forward_gate(rows)
    assert result["status"] == "outside_threshold"
    assert result["within_threshold"] is False
    assert result["pooled_within_threshold"] is True
    assert result["missing_pool_samples"] == 1
    pool = result["by_pool"][POOL_IDS[0]]
    assert pool["reason"] == "median_above_threshold"
    assert pool["median_exact_bps"] == {"numerator": "10000", "denominator": "1999"}
    assert result["by_pool"][POOL_IDS[2]]["reason"] == "missing_sample"


@pytest.mark.parametrize(
    ("cost", "status"),
    [(15_216_174_895_909_846, "within_threshold"), (COST[2], "outside_threshold")],
)
def test_actual_replay_depth_limit_only_counts_in_combined_diagnostic(
    tmp_path: Path, cost: int, status: str
) -> None:
    # Final safe e8 size and its integer ETH cost for the block 26694373 vector.
    paths = _fixtures(
        tmp_path,
        sizes=(OUT, 100 * OUT),
        amounts=(OUT, OUT, 13_056_920_320_108_661),
        costs=(COST[0], COST[1], cost),
    )
    rows = _replay(tmp_path, *paths)["comparisons"]
    result = forward_gate(rows)
    assert result["status"] == "insufficient_evidence"
    assert result["matched_quotes"] == 2
    assert result["blockers"] == {"curve_paired": 1}
    diagnostic = result["combined_diagnostic"]
    assert diagnostic["matched_quotes"] == 3
    assert diagnostic["status"] == status
    assert diagnostic["counts_toward_threshold"] is False
    assert diagnostic["missing_pool_samples"] == 0


@pytest.mark.parametrize(
    "status", ["resized_after_fill", "late_quote", "unpriced", "missing_receipt"]
)
def test_unmatched_transaction_blocks_both_results(status: str) -> None:
    rows = [_row(n + 1, n) for n in range(3)]
    result = forward_gate([*rows, {"tx_hash": f"0x{9:064x}", "status": status}])
    for summary in (result, result["combined_diagnostic"]):
        assert summary["status"] == "insufficient_evidence"
        assert summary["within_threshold"] is None
        assert summary["pooled_within_threshold"] is True
        assert summary["blockers"] == {status: 1}
        assert summary["missing_pool_samples"] == 0


@pytest.mark.parametrize("other_pool", [0, 1])
def test_even_identical_repeated_transactions_are_rejected(other_pool: int) -> None:
    with pytest.raises(ValueError, match="duplicate"):
        forward_gate([_row(1, 0), _row(1, other_pool)])


@pytest.mark.parametrize(
    "change",
    [
        {"tx_hash": "0xabc"},
        {"pool_id": "outside"},
        {"fill_match": "dust_1wei"},
        {"depth_status": "unpriced"},
        {"quote_kind": "frozen_curve"},
        {"predeclared_reth_out_wei": "102"},
        {"realized_eth_in_wei": "0"},
        {"quoted_eth_in_wei": "010000"},
        {"quoted_eth_in_wei": True},
        {"quoted_eth_in_wei": str(1 << 127)},
        {"difference_wei": "-1"},
        {"absolute_error_bps": {"numerator": "1", "denominator": "1"}},
    ],
)
def test_conflicting_or_malformed_paired_evidence_fails_closed(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        forward_gate([_row(1, 0) | change])
