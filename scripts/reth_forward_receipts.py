"""Validate synchronized ETH L1 burn receipts against their pinned shadow headers.

This in-memory projection has no RPC calls or evidence manifest of its own. The caller
verifies chain ID, capture order and raw request/response hashes in the shadow bundle
and passes those original receipt references to decode_all_receipt_fills.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from oasis_agent.fastpath.burn_competition import BurnPanel, load_burn_panel
from scripts import collect_reth_burn_panel as codec


def _quantity(raw: Mapping[str, Any], key: str) -> int:
    text = raw.get(key)
    value = codec._qty(text, key)
    if text != "0x0" and str(text).startswith("0x0"):
        raise ValueError(f"noncanonical {key}")
    return value


def _window(
    headers: Mapping[int, Mapping[str, Any]], logs: Sequence[Mapping[str, Any]]
) -> tuple[dict[int, str], dict[int, int], dict[str, list[dict[str, Any]]]]:
    if (
        not isinstance(headers, Mapping)
        or not isinstance(logs, Sequence)
        or isinstance(logs, str | bytes)
    ):
        raise ValueError("missing header or burn collection")
    if not headers or any(type(h) is not int or h < 0 for h in headers):
        raise ValueError("expected at least one header with an integer height")
    hashes: dict[int, str] = {}
    fees: dict[int, int] = {}
    times: dict[int, int] = {}
    positions: dict[str, tuple[int, int]] = {}
    seen: set[str] = set()
    for height in sorted(headers):
        raw = headers[height]
        if not isinstance(raw, Mapping) or _quantity(raw, "number") != height:
            raise ValueError("header number disagrees with height")
        digest = codec._hash32(raw.get("hash"), "header.hash")
        parent = codec._hash32(raw.get("parentHash"), "header.parentHash")
        timestamp = _quantity(raw, "timestamp")
        if not hashes:
            seen.add(parent)
        elif hashes.get(height - 1) != parent or timestamp <= times[height - 1]:
            raise ValueError("nonconsecutive headers, conflicting parent or timestamp")
        if digest in seen or not 0 < timestamp < 1 << 64:
            raise ValueError("repeated block hash or invalid timestamp")
        seen.add(digest)
        hashes[height] = digest
        times[height] = timestamp
        fees[height] = _quantity(raw, "baseFeePerGas")
        transactions = raw.get("transactions")
        if not isinstance(transactions, list):
            raise ValueError("missing header transaction positions")
        for index, value in enumerate(transactions):
            tx = codec._hash32(value, "header transaction")
            if tx in positions:
                raise ValueError("repeated transaction hash in headers")
            positions[tx] = (height, index)

    grouped: dict[str, list[dict[str, Any]]] = {}
    last_block = last_slot = last_tx = -1
    for item in logs:
        if not isinstance(item, Mapping) or item.get("removed") is not False:
            raise ValueError("missing or removed burn")
        event = codec.decode_tokens_burned_log(dict(item))
        block = _quantity(item, "blockNumber")
        index = _quantity(item, "transactionIndex")
        slot = _quantity(item, "logIndex")
        tx = event["tx_hash"]
        if (
            (block, slot) <= (last_block, last_slot)
            or (block == last_block and index < last_tx)
            or positions.get(tx) != (block, index)
            or hashes.get(block) != event["block_hash"]
            or times.get(block) != event["time"]
            or not event["reth_wei"]
            or not event["eth_wei"]
        ):
            raise ValueError("invalid, unordered or conflicting header and burn evidence")
        last_block, last_slot, last_tx = block, slot, index
        grouped.setdefault(tx, []).append(event)
    return hashes, fees, grouped


def ordered_forward_transactions(
    *,
    headers: Mapping[int, Mapping[str, Any]],
    logs: Sequence[Mapping[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Validate all headers and logs before any receipt request. Values are decoded burns."""
    return _window(headers, logs)[2]


def _receipt_range(
    raw: Mapping[str, Any], tx: str, index: int, expected: Sequence[dict[str, Any]]
) -> tuple[int, int]:
    """Account for every log, including non-burn logs, before decoding fills."""
    if "to" not in raw or _quantity(raw, "transactionIndex") != index:
        raise ValueError("missing receipt destination or conflicting transaction position")
    gas = _quantity(raw, "gasUsed")
    price = _quantity(raw, "effectiveGasPrice")
    if _quantity(raw, "status") != 1 or not 0 < gas < 1 << 64 or gas * price >= 1 << 256:
        raise ValueError("failed receipt or invalid gas cost")
    number = _quantity(raw, "blockNumber")
    block_hash = codec._hash32(raw.get("blockHash"), "receipt.blockHash")
    first = None
    actual = []
    for pos, log in enumerate(raw["logs"]):
        slot = _quantity(log, "logIndex")
        if first is None:
            first = slot
        if (
            slot != first + pos
            or log.get("removed") is not False
            or _quantity(log, "blockNumber") != number
            or codec._hash32(log.get("blockHash"), "log.blockHash") != block_hash
            or _quantity(log, "transactionIndex") != index
            or codec._hash32(log.get("transactionHash"), "log.transactionHash") != tx
        ):
            raise ValueError("conflicting or incomplete receipt log position")
        topics = log["topics"]
        data = log.get("data")
        if (
            len(topics) > 4
            or not isinstance(data, str)
            or not re.fullmatch("0x[0-9a-fA-F]*", data)
            or len(data) % 2
        ):
            raise ValueError("invalid receipt log topics or data")
        for topic in topics:
            codec._hash32(topic, "receipt log topic")
        if (
            log["address"].lower() == codec.RETH_ADDRESS
            and topics
            and topics[0].lower() == codec.TOKENS_BURNED_TOPIC0
        ):
            actual.append(codec.decode_tokens_burned_log(log))
    if first is None or actual != expected:
        raise ValueError("receipt TokensBurned sequence differs from eth_getLogs")
    return first, first + len(raw["logs"]) - 1


def build_forward_panel(
    *,
    source: str,
    retrieved_at: str,
    headers: Mapping[int, Mapping[str, Any]],
    logs: Sequence[Mapping[str, Any]],
    receipts: Mapping[str, Mapping[str, Any]],
) -> BurnPanel:
    """Build a complete panel for one contiguous window, including zero-burn windows."""
    if not isinstance(source, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", source):
        codec.validate_rpc_url(source)
    if not isinstance(retrieved_at, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)",
        retrieved_at,
    ):
        raise ValueError("expected a UTC retrieval timestamp")
    datetime.fromisoformat(retrieved_at)
    if not isinstance(receipts, Mapping):
        raise ValueError("missing receipt collection")
    hashes, fees, grouped = _window(headers, logs)
    burns = [
        {
            "block_number": event["block_number"],
            "tx_hash": event["tx_hash"],
            "tx_index": event["tx_index"],
            "log_index": event["log_index"],
            "burner": event["burner"],
            "reth_wei": str(event["reth_wei"]),
            "eth_wei": str(event["eth_wei"]),
            "base_fee_wei": str(fees[event["block_number"]]),
        }
        for events in grouped.values()
        for event in events
    ]
    if receipts.keys() != grouped.keys():
        raise ValueError("receipt set differs from unique burn transactions")
    parsed = []
    previous_block, previous_index, end = -1, -1, -1
    for tx, events in grouped.items():
        block, index = events[0]["block_number"], events[0]["tx_index"]
        receipt = receipts[tx]
        if not isinstance(receipt, Mapping):
            raise ValueError("missing receipt result")
        parsed.append(codec._parse_receipt(dict(receipt), tx, block, hashes, fees))
        start, stop = _receipt_range(receipt, tx, index, events)
        if block == previous_block and (
            index <= previous_index
            or start <= end
            or (index == previous_index + 1 and start != end + 1)
        ):
            raise ValueError("conflicting block-wide transaction or log order")
        previous_block, previous_index, end = block, index, stop

    head = max(headers)
    return load_burn_panel(
        codec.build_panel(
            {
                "schema": codec.SCHEMA,
                "chain_id": codec.CHAIN_ID,
                "source": source,
                "head_block": head,
                "head_block_hash": hashes[head],
                "from_block": min(headers),
                "to_block": head,
                "retrieved_at": retrieved_at,
                "requests_used": 0,
                "rpc_cost_usd": "0",
                "fault": None,
                "tracked_burner": codec.TRACKED_BURNER,
                "burns": burns,
                "receipts": parsed,
                "trace_probe": {
                    "status": "skipped",
                    "tx_hash": None,
                    "coinbase_transfer_wei": None,
                    "detail": "Forward receipt projection without trace evidence",
                },
                "evidence": [],
                "execution_eligible": False,
                "release_permitted": False,
            }
        )
    )
