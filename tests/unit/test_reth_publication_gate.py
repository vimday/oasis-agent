"""Use a post-write reservation to bound publication of the parent quote."""

from dataclasses import replace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from oasis_agent.fastpath.burn_competition import BurnRecord
from oasis_agent.fastpath.ekubo_math import EKUBO_ETH_RETH_POOL_ID as EK
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI
from scripts.replay_reth_direct_quotes import Frame, _match_row
from scripts.reth_forward_gate import forward_gate
from scripts.reth_hit_coverage import hit_coverage
from scripts.reth_natural_gate import compare_natural_block, natural_gate
from tests.unit import test_reth_natural_gate as fixture

parent = fixture.parent
child = fixture.child


def _delivered(prior: Frame, amount: int) -> dict[str, Any]:
    return fixture._event(prior, EK, 1, amount) | {
        "pool_leg_diagnostic": {
            "status": "delivered",
            "delivery": "direct",
            "transfer_log_index": 2,
        }
    }


@pytest.mark.parametrize(
    ("generated", "published", "reason"),
    [
        (-2, None, None),  # legacy direct captures
        (-2, -2, None),
        (-2, -1, None),
        (-2, 0, "publication_unconfirmed"),
        (-2, 1, "publication_unconfirmed"),
        (0, 1, "late_quote"),
    ],
)
def test_generation_and_publication_must_both_precede_child(
    parent: Frame, child: Frame, generated: int, published: int | None, reason: str | None
) -> None:
    cutoff = child.timestamp * 1000
    bound = None if published is None else cutoff + published
    prior = replace(parent, quoted_at_ms=cutoff + generated, published_by_ms=bound)
    assert prior.publication_bound_ms == (prior.quoted_at_ms if bound is None else bound)
    assert prior.publication_status(child.timestamp) == reason

    (row,) = compare_natural_block(prior, child, [_delivered(prior, prior.size)])
    for comparison in (row, row["pool_leg_diagnostic"]):
        assert comparison["quoted_at_ms"] == cutoff + generated
        assert comparison.get("published_by_ms") == bound
        assert ("published_by_ms" in comparison) is (bound is not None)
        assert comparison["status"] == (reason or "matched")
    assert row["counts_toward_threshold"] is (reason is None)
    assert natural_gate([row])["matched_quotes"] == int(reason is None)
    row["fixed_quote_status"] = reason or "available"
    stats = hit_coverage([row], STANDARD_SIZES_WEI)["combined"]
    assert stats["amount_hits"] == 1
    assert stats["available_quotes"] == stats["fixed_matches"] == int(reason is None)
    assert stats["quote_blockers"] == ({reason: 1} if reason else {})


@pytest.mark.parametrize("offset", [0, 1])
def test_publication_bound_blocks_direct_fixed_and_curve_observations(
    parent: Frame, child: Frame, offset: int
) -> None:
    prior = replace(parent, published_by_ms=child.timestamp * 1000)
    event = fixture._event(parent, EK, 1, parent.size + offset)
    burn = BurnRecord(child.number, event["tx_hash"], 1, 4, "burner", parent.size + offset, 1, 1)
    fill = {
        "fill_pool_id_or_address": event["pool_id"],
        "fill_match": "exact",
        "eth_paid_wei": event["realized_eth_in_wei"],
        "receipt_response_sha256": "b" * 64,
        "receipt_evidence_id": 9,
    }
    receipts = {burn.tx_hash: {"request_sha256": "a" * 64, "raw_receipt": {}}}
    evidence = Mock(multitick=True, config={"capture_burn_receipts": True})
    with patch("scripts.replay_reth_direct_quotes._fill_reason", return_value=None):
        row, error = _match_row(evidence, burn, child, prior, fill, receipts)
        timely = replace(prior, published_by_ms=child.timestamp * 1000 - 1)
        ok, exact_error = _match_row(evidence, burn, child, timely, fill, receipts)
    assert ok["status"] == ("curve_paired" if offset else "matched")
    assert exact_error == 0
    assert row["quoted_at_ms"] == prior.quoted_at_ms
    assert row["published_by_ms"] == child.timestamp * 1000
    assert row["status"] == "publication_unconfirmed" and error is None
    assert forward_gate([row])["combined_diagnostic"]["matched_quotes"] == 0


@pytest.mark.parametrize("target", ["forward", "natural", "leg"])
@pytest.mark.parametrize("offset", [0, 1])
def test_recompute_rejects_forged_publication(
    target: str, offset: int, parent: Frame, child: Frame
) -> None:
    cutoff = child.timestamp * 1000
    prior = replace(parent, published_by_ms=cutoff - 1)
    (row,) = compare_natural_block(prior, child, [_delivered(prior, prior.size + offset)])
    gate = forward_gate if target == "forward" else natural_gate
    assert gate([row])["combined_diagnostic"]["matched_quotes"] == 1
    selected = row["pool_leg_diagnostic"] if target == "leg" else row
    for invalid in (cutoff, prior.quoted_at_ms - 1, None, True, str(cutoff - 1)):
        selected["published_by_ms"] = invalid
        with pytest.raises(ValueError):
            gate([row])
