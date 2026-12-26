"""Synthetic, in-memory tests for validating synchronous receipt windows."""

from copy import deepcopy
from typing import Any

import pytest

from oasis_agent.fastpath.burn_competition import classify_burners
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.reconstruct_reth_burn_executable_quotes import decode_all_receipt_fills
from scripts.reth_forward_receipts import build_forward_panel, ordered_forward_transactions
from tests.unit import test_reconstruct_reth_burn_executable_quotes as q

HEIGHT = 26_800_110
TX = q._tx(9)
NEXT = q._tx(10)
T0 = 1_700_000_000


def _sample() -> dict[str, Any]:
    header = {
        "number": hex(HEIGHT),
        "hash": q._tx(HEIGHT),
        "parentHash": q._tx(HEIGHT - 1),
        "baseFeePerGas": hex(100),
        "timestamp": hex(T0),
        "transactions": [TX, NEXT],
    }
    preceding = {
        **header,
        "number": hex(HEIGHT - 1),
        "hash": q._tx(HEIGHT - 1),
        "parentHash": q._tx(HEIGHT - 2),
        "baseFeePerGas": hex(99),
        "timestamp": hex(T0 - 12),
        "transactions": [],
    }
    first = q._raw_receipt(
        HEIGHT,
        9,
        q.BOT_V4,
        180_000,
        105,
        [
            q._univ4_log(q.DIRECT_V4_IDS[0], q.BOT_V4, -110, 100, log_index=0),
            q._burn_log(q.BOT_V4, 100, 115, 1),
        ],
    )
    second = q._raw_receipt(
        HEIGHT,
        10,
        q.BOT_OTHER,
        100_000,
        100,
        [q._burn_log(q.BOT_OTHER, 40, 50, 2), q._burn_log(q.BOT_OTHER, 60, 70, 3)],
    )
    for item in (second, *second["logs"]):
        item["transactionIndex"] = "0x1"
    return {
        "source": "https://rpc.example.test",
        "retrieved_at": "2026-12-26T00:00:00Z",
        "headers": {HEIGHT - 1: preceding, HEIGHT: header},
        "logs": deepcopy([first["logs"][1], *second["logs"]]),
        "receipts": {NEXT: second, TX: first},
    }


def test_forward_panel_uses_header_fee_and_decodes_unique_receipts() -> None:
    data = _sample()
    before = deepcopy(data)
    panel = build_forward_panel(**data)
    assert data == before
    assert panel.from_block == HEIGHT - 1
    assert panel.head_block == panel.to_block == HEIGHT
    assert panel.head_block_hash == q._tx(HEIGHT)
    assert panel.source == data["source"] and panel.retrieved_at == data["retrieved_at"]
    assert panel.evidence_count == panel.requests_used == 0
    assert panel.trace_probe.coinbase_transfer_wei is None
    assert [(b.log_index, b.base_fee_wei) for b in panel.burns] == [(1, 100), (2, 100), (3, 100)]
    assert [(r.tx_hash, r.priority_fee_wei) for r in panel.receipts] == [(TX, 5), (NEXT, 0)]
    retained = {
        tx: {
            "raw_receipt": raw,
            "evidence_id": number,
            "response_sha256": sha256_hex(
                canonical_json({"jsonrpc": "2.0", "id": number, "result": raw})
            ),
        }
        for number, (tx, raw) in enumerate(data["receipts"].items(), 1)
    }
    rows = decode_all_receipt_fills(panel, retained, classify_burners(panel))
    assert [row["tx_burn_count"] for row in rows] == [1, 2]
    assert rows[0]["fill_match"] == "exact"
    assert rows[0]["gas_cost_wei"] == str(180_000 * 105)
    assert rows[1]["tx_eth_redeemed_wei"] == "120"


def test_empty_burn_window_and_single_block_both_supported() -> None:
    data = _sample()
    data["headers"].pop(HEIGHT - 1)
    assert len(build_forward_panel(**data).receipts) == 2
    data.update(logs=[], receipts={})
    panel = build_forward_panel(**data)
    assert panel.from_block == panel.to_block == HEIGHT
    assert not panel.burns and not panel.receipts
    assert decode_all_receipt_fills(panel, {}, classify_burners(panel)) == []


def test_receipt_preflight_checks_header_and_order_before_first_read() -> None:
    data = _sample()
    headers, logs = data["headers"], data["logs"]
    assert tuple(ordered_forward_transactions(headers=headers, logs=logs)) == (TX, NEXT)
    assert not ordered_forward_transactions(headers=headers, logs=[])
    logs[0]["transactionHash"], logs[1]["transactionHash"] = NEXT, TX
    logs[0]["transactionIndex"], logs[1]["transactionIndex"] = "0x1", "0x0"
    with pytest.raises(ValueError):
        ordered_forward_transactions(headers=headers, logs=logs)
    headers[HEIGHT]["baseFeePerGas"] = True
    with pytest.raises(ValueError):
        ordered_forward_transactions(headers=headers, logs=[])


@pytest.mark.parametrize(
    "defect",
    [
        "missing_receipt",
        "unrelated_receipt",
        "extra_burn",
        "missing_burn",
        "unordered_burns",
        "duplicate_burn",
        "header_gap",
        "missing_headers",
        "duplicate_tx",
        "replayed_tx",
        "header_parent",
        "header_number",
        "bad_header_time",
        "time_both",
        "missing_base_fee",
        "bad_tx_order",
        "block_hash_both",
        "wrong_burner",
        "wrong_amount",
        "wrong_time",
        "wrong_redeemed",
        "receipt_key",
        "receipt_failure",
        "receipt_lower_price",
        "zero_gas",
        "bad_index",
        "missing_data",
        "log_gap",
        "log_conflict",
        "duplicate_log",
        "removed",
        "missing_removed",
        "nonburn_block",
        "nonburn_tx",
        "nonburn_tx_index",
        "malformed_topic",
        "oversized_topics",
        "malformed_quantity",
        "bad_retrieval",
        "bad_source",
    ],
)
def test_inconsistent_or_incomplete_forward_receipts_fail_closed(defect: str) -> None:
    data = _sample()
    headers, receipts, events = data["headers"], data["receipts"], data["logs"]
    head = headers[HEIGHT]
    first = receipts[TX]
    swap, burn = first["logs"]
    if defect == "missing_receipt":
        del receipts[TX]
    elif defect == "unrelated_receipt":
        receipts[q._tx(17)] = first
    elif defect == "extra_burn":
        events.pop()
    elif defect == "missing_burn":
        receipts[NEXT]["logs"].pop()
    elif defect == "unordered_burns":
        events.reverse()
    elif defect == "duplicate_burn":
        events.append(deepcopy(events[-1]))
    elif defect == "header_gap":
        previous = headers.pop(HEIGHT - 1)
        previous["number"] = hex(HEIGHT - 2)
        headers[HEIGHT - 2] = previous
    elif defect == "missing_headers":
        headers.clear()
    elif defect == "duplicate_tx":
        head["transactions"].append(TX)
    elif defect == "replayed_tx":
        headers[HEIGHT - 1]["transactions"] = [TX]
    elif defect == "header_parent":
        head["parentHash"] = q._tx(17)
    elif defect == "header_number":
        head["number"] = hex(HEIGHT + 1)
    elif defect == "bad_header_time":
        headers[HEIGHT - 1]["timestamp"] = hex(T0)
    elif defect == "time_both":
        head["timestamp"] = hex(T0 + 1)
    elif defect == "missing_base_fee":
        del head["baseFeePerGas"]
    elif defect == "bad_tx_order":
        head["transactions"].reverse()
    elif defect == "block_hash_both":
        for obj in (first, swap, burn, events[0]):
            obj["blockHash"] = q._tx(17)
    elif defect == "wrong_burner":
        burn["topics"][1] = q._address_topic(q.BOT_OTHER)
    elif defect in ("wrong_amount", "wrong_time", "wrong_redeemed"):
        word = {"wrong_amount": 0, "wrong_time": 2, "wrong_redeemed": 1}[defect]
        idx = 2 + 64 * word
        burn["data"] = burn["data"][:idx] + q._word(999).hex() + burn["data"][idx + 64 :]
    elif defect == "receipt_key":
        receipts[TX], receipts[NEXT] = receipts[NEXT], receipts[TX]
    elif defect == "receipt_failure":
        first["status"] = "0x0"
    elif defect == "receipt_lower_price":
        first["effectiveGasPrice"] = "0x1"
    elif defect == "zero_gas":
        first["gasUsed"] = "0x0"
    elif defect == "bad_index":
        first["transactionIndex"] = "0x1"
    elif defect == "missing_data":
        del swap["data"]
    elif defect == "log_gap":
        for obj in (burn, events[0]):
            obj["logIndex"] = "0x6"
        events[:] = events[:1]
        del receipts[NEXT]
    elif defect == "log_conflict":
        receipts[NEXT]["logs"].insert(
            0, {**swap, "transactionHash": NEXT, "transactionIndex": "0x1", "logIndex": "0x1"}
        )
    elif defect == "duplicate_log":
        first["logs"].insert(0, deepcopy(swap))
    elif defect == "removed":
        swap["removed"] = True
    elif defect == "missing_removed":
        del events[0]["removed"]
    elif defect == "nonburn_block":
        swap["blockHash"] = q._tx(17)
    elif defect == "nonburn_tx":
        swap["transactionHash"] = NEXT
    elif defect == "nonburn_tx_index":
        swap["transactionIndex"] = "0x1"
    elif defect == "malformed_topic":
        swap["topics"][-1] = "0x0"
    elif defect == "oversized_topics":
        swap["topics"] *= 2
    elif defect == "malformed_quantity":
        first["transactionIndex"] = "0x00"
    elif defect == "bad_retrieval":
        data["retrieved_at"] = "2026-12-26"
    elif defect == "bad_source":
        data["source"] = "https://rpc.example.test?unexpected"
    with pytest.raises(ValueError):
        build_forward_panel(**data)
