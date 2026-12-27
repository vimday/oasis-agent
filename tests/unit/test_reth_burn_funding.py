"""Synthetic rETH funding events. No external receipt or balance data."""

from copy import deepcopy
from typing import Any

import pytest

from oasis_agent.fastpath.burn_competition import ETHER_DEPOSITED_TOPIC0, RETH_TOKEN, WETH
from scripts.reth_burn_funding import burn_funding_diagnostic
from scripts.reth_size_opportunities import burn_size_opportunities
from tests.unit import test_reconstruct_reth_burn_executable_quotes as q

_TIME = 1_700_000_000


def _deposit(amount: int, emitter: str = RETH_TOKEN) -> dict[str, Any]:
    return {
        "address": emitter,
        "topics": [ETHER_DEPOSITED_TOPIC0, q._address_topic(q.BOT_OTHER)],
        "data": "0x" + (q._word(amount) + q._word(_TIME)).hex(),
        "removed": False,
    }


def _fixture(
    *, parent: int | None = 7, redeemed: int = 11, multi: bool = False, later: bool = False
) -> tuple[dict[str, Any], dict[str, Any]]:
    rows, receipts = [], {}
    offset = 5
    for i in range(1, 2 + int(later)):
        logs = [
            _deposit(2),
            _deposit(80, WETH),
            _deposit(3),
            q._burn_log(q.BOT_V4, 10, redeemed),
            _deposit(1_000),
        ]
        if multi:
            logs.append(q._burn_log(q.BOT_V4, 1, 1))
        for j, log in enumerate(logs):
            log.update(logIndex=hex(offset + j), transactionIndex=hex(i))
        offset += len(logs)
        raw = q._raw_receipt(101, i, q.BOT_V4, 200_000, 100, logs)
        raw["transactionIndex"] = hex(i)
        receipts[q._tx(i)] = {"raw_receipt": raw}
        rows.append(
            {
                "tx_hash": q._tx(i),
                "block_number": 101,
                "tx_index": i,
                "tx_reth_burned_wei": str(10 + int(multi)),
                "parent_collateral_wei": None if parent is None else str(parent),
                "parent_exchange_rate_wad": None if parent is None else str(12 * 10**17),
            }
        )
    return burn_size_opportunities(rows, (10, 20)), receipts


@pytest.mark.parametrize("redeemed", [11, 12, 13])
def test_only_ordered_same_receipt_reth_deposits_explain_the_burn(redeemed: int) -> None:
    sizes, receipts = _fixture(redeemed=redeemed)
    original = deepcopy((sizes, receipts))
    report = burn_funding_diagnostic(sizes, receipts)
    assert original == (sizes, receipts)
    assert report["transactions"] == report["compared_transactions"] == 1
    assert report["parent_floor_matches"] == 0 and report["funded_floor_matches"] == 1
    assert report["exclusions"] == {}
    assert report["counts_toward_threshold"] is report["counts_toward_direct_5bps_gate"] is False
    assert report["post_burn_explanation_only"] is True
    (row,) = report["comparisons"]
    assert row["status"] == "compared"
    assert row["deposits_before_burn_wei"] == "5" and row["deposits_after_burn_wei"] == "1000"
    assert row["parent_floor_reth_wei"] == "5" and row["funded_floor_reth_wei"] == "10"
    assert row["redeemed_eth_wei"] == str(redeemed)
    assert row["residual_eth_wei"] == str(redeemed - 12)
    assert row["parent_floor_match"] is False and row["funded_floor_match"] is True
    assert row["burn_log_index"] == 8 and row["deposit_log_indices_before_burn"] == [5, 7]


def test_no_improvement_assumed_and_zero_deposit_is_known() -> None:
    sizes, receipts = _fixture(parent=12)
    topup = receipts[q._tx(1)]["raw_receipt"]["logs"][0]
    topup["data"] = _deposit(0)["data"]
    report = burn_funding_diagnostic(sizes, receipts)
    assert report["parent_floor_matches"] == 1 and report["funded_floor_matches"] == 0
    assert report["comparisons"][0]["deposits_before_burn_wei"] == "3"


def test_receipt_pointers_and_same_block_order_are_bound() -> None:
    sizes, receipts = _fixture(later=True)
    for i, entry in enumerate(receipts.values(), start=1):
        entry.update(evidence_id=i, request_sha256="a" * 64, response_sha256="b" * 64)
    report = burn_funding_diagnostic(sizes, receipts)
    assert report["comparisons"][1]["receipt_evidence_id"] == 2
    assert report["comparisons"][0]["receipt_request_sha256"] == "a" * 64
    for change in ({"evidence_id": 1}, {"evidence_id": True}, {"response_sha256": "bad"}):
        altered = deepcopy(receipts)
        altered[q._tx(2)].update(change)
        with pytest.raises(ValueError):
            burn_funding_diagnostic(sizes, altered)
    for log in receipts[q._tx(2)]["raw_receipt"]["logs"]:
        log["logIndex"] = hex(int(log["logIndex"], 16) - 1)
    with pytest.raises(ValueError, match="conflicting block receipts"):
        burn_funding_diagnostic(sizes, receipts)


def test_exclusions_never_reuse_or_infer_parent_collateral() -> None:
    for args, reason in (
        ({"multi": True}, "multiple_burns"),
        ({"parent": None}, "missing_parent"),
        ({"later": True}, "shared_parent_balance"),
    ):
        sizes, receipts = _fixture(**args)
        report = burn_funding_diagnostic(sizes, receipts)
        assert report["exclusions"] == {reason: 1}
        assert (
            report["compared_transactions"]
            == report["funded_floor_matches"]
            == int("later" in args)
        )
        excluded = report["comparisons"][-1]
        assert excluded["status"] == reason
        assert excluded["funded_floor_reth_wei"] is excluded["residual_eth_wei"] is None
    empty = burn_funding_diagnostic(burn_size_opportunities([], (1, 2)), {})
    assert empty["transactions"] == empty["compared_transactions"] == 0
    assert empty["comparisons"] == []


@pytest.mark.parametrize(
    "defect",
    [
        "missing",
        "extra",
        "tampered_size",
        "tampered_parent_floor",
        "amount",
        "contract",
        "bad_topic",
        "zero_sender",
        "no_sender",
        "wrong_time",
        "truncated",
        "post_time",
        "overflow",
        "removed",
        "wrong_tx",
        "position",
        "reordered",
        "bad_block",
        "failed",
        "no_data",
        "different_timestamp",
    ],
)
def test_reject_conflicting_or_malformed_evidence(defect: str) -> None:
    sizes, receipts = _fixture()
    raw = receipts[q._tx(1)]["raw_receipt"]
    deposit, _, second, burn, after = raw["logs"]
    if defect == "missing":
        receipts.clear()
    elif defect == "extra":
        receipts[q._tx(2)] = receipts[q._tx(1)]
    elif defect == "tampered_size":
        sizes["comparisons"][0]["parent_collateral_wei"] = "42"
    elif defect == "tampered_parent_floor":
        sizes["comparisons"][0]["parent_floor"]["exact"] = True
    elif defect == "amount":
        burn["data"] = q._burn_log(q.BOT_V4, 11, 11)["data"]
    elif defect == "contract":
        burn["address"] = WETH
    elif defect == "bad_topic":
        deposit["topics"][1] = q._tx(1 << 160)
    elif defect == "zero_sender":
        deposit["topics"][1] = q._tx(0)
    elif defect == "no_sender":
        deposit["topics"].pop()
    elif defect == "wrong_time":
        deposit["data"] = deposit["data"][:-64] + q._word(_TIME + 1).hex()
    elif defect == "post_time":
        after["data"] = after["data"][:-64] + q._word(_TIME - 1).hex()
    elif defect == "truncated":
        second["data"] = second["data"][:-2]
    elif defect == "overflow":
        deposit["data"] = _deposit((1 << 256) - 1)["data"]
    elif defect == "removed":
        deposit["removed"] = True
    elif defect == "wrong_tx":
        raw["transactionHash"] = q._tx(2)
    elif defect == "position":
        burn["logIndex"] = "0x9"
    elif defect == "reordered":
        raw["logs"].reverse()
    elif defect == "bad_block":
        raw["blockNumber"] = "0x66"
    elif defect == "failed":
        raw["status"] = "0x0"
    elif defect == "no_data":
        deposit.pop("data")
    else:
        burn["data"] = burn["data"][:-64] + q._word(_TIME + 1).hex()
    with pytest.raises(ValueError):
        burn_funding_diagnostic(sizes, receipts)
