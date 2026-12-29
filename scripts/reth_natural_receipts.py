"""Validate pinned Core and PoolManager event streams against natural swap receipts."""

import re
from collections import Counter
from collections.abc import Mapping
from typing import Any

from eth_hash.auto import keccak

from oasis_agent.fastpath.burn_competition import RETH_TOKEN, TOKENS_BURNED_TOPIC0
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE, EKUBO_ETH_RETH_POOL_ID
from oasis_agent.fastpath.reth_direct_quotes import valid_direct_swap_state
from scripts import collect_reth_burn_panel as codec
from scripts import reth_swap_logs
from scripts.reth_forward_receipts import _quantity, _receipt_range, _window
from scripts.reth_swap_logs import (
    DEFAULT_UNIV4_POOL_IDS,
    EKUBO_SWAP_DATA_BYTES,
    UNIV4_SWAP_TOPIC0,
    decode_ekubo_swap_log,
    decode_univ4_swap_log,
)

UNIV4_POOL_MANAGER = reth_swap_logs.UNIV4_POOL_MANAGER
_MANAGERS = (EKUBO_CORE, UNIV4_POOL_MANAGER)
_TRANSFER = "0x" + keccak(b"Transfer(address,address,uint256)").hex()
_ZERO = "0x" + "00" * 20
type _Move = tuple[str, str, int, int]


def natural_filter(block_hash: str) -> dict[str, Any]:
    """Core emits anonymous swaps, so filtering by topic would drop its entire stream."""
    return {"blockHash": codec._hash32(block_hash, "block hash"), "address": list(_MANAGERS)}


def _manager_event(log: Mapping[str, Any]) -> tuple[str, tuple[str, ...], bytes]:
    address = codec._address(log.get("address"), "manager")
    topics = log.get("topics")
    data = log.get("data")
    if (
        address not in _MANAGERS
        or not isinstance(topics, list)
        or len(topics) > 4
        or not isinstance(data, str)
        or len(data) % 2
        or not re.fullmatch("0x[0-9a-fA-F]*", data)
    ):
        raise ValueError("invalid manager log")
    return address, tuple(codec._hash32(t, "topic") for t in topics), bytes.fromhex(data[2:])


def _swap(log: Mapping[str, Any], position: int) -> dict[str, Any] | None:
    address, topics, data = _manager_event(log)
    if address == EKUBO_CORE:
        if topics:
            return None
        if len(data) != EKUBO_SWAP_DATA_BYTES:
            if "0x" + data[20:52].hex() == EKUBO_ETH_RETH_POOL_ID:
                raise ValueError("malformed target Core swap")
            return None
    elif not topics or topics[0] != UNIV4_SWAP_TOPIC0:
        return None
    if address == EKUBO_CORE:
        return decode_ekubo_swap_log(log, position)
    return decode_univ4_swap_log(log, position)


def _target(swap: Mapping[str, Any]) -> bool:
    if "delta0" in swap:
        return bool(swap["pool_id"] == EKUBO_ETH_RETH_POOL_ID)
    return swap["pool_id"] in DEFAULT_UNIV4_POOL_IDS


def extract_targets(receipt: Mapping[str, Any]) -> bool:
    """Identify target swaps in a separately verified burn receipt."""
    raw = receipt.get("logs")
    if not isinstance(raw, list):
        raise ValueError("missing receipt logs")
    for i, log in enumerate(raw):
        if not isinstance(log, Mapping):
            raise ValueError("invalid receipt log")
        if codec._address(log.get("address"), "receipt log") in _MANAGERS:
            swap = _swap(log, i)
            if swap and _target(swap):
                return True
    return False


def _scan(header: Mapping[str, Any], logs: object) -> dict[str, list[Mapping[str, Any]]]:
    if not isinstance(header, Mapping) or not isinstance(logs, list):
        raise ValueError("expected raw header and manager log list")
    height = _quantity(header, "number")
    hashes, _, _ = _window({height: header}, [])
    txs = header["transactions"]
    slots = {}
    for log in logs:
        if not isinstance(log, Mapping):
            raise ValueError("missing manager log")
        slot = _quantity(log, "logIndex")
        index = _quantity(log, "transactionIndex")
        tx = codec._hash32(log.get("transactionHash"), "manager tx")
        if (
            slot in slots
            or log.get("removed") is not False
            or _quantity(log, "blockNumber") != height
            or codec._hash32(log.get("blockHash"), "manager block") != hashes[height]
            or index >= len(txs)
            or txs[index].lower() != tx
        ):
            raise ValueError("duplicate or conflicting manager log")
        slots[slot] = index, tx, log
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    last = -1
    for _, (index, tx, log) in sorted(slots.items()):
        if index < last:
            raise ValueError("reversed manager log positions")
        last = index
        _manager_event(log)
        grouped.setdefault(tx, []).append(log)
    return grouped


def _check_manager_logs(
    grouped: Mapping[str, list[Mapping[str, Any]]],
    tx: str,
    actual: list[Mapping[str, Any]],
    index: int,
    first: int,
    last: int,
) -> None:
    expected = grouped.get(tx, [])
    if len(actual) != len(expected) or any(
        _quantity(a, "logIndex") != _quantity(b, "logIndex")
        or _manager_event(a) != _manager_event(b)
        for a, b in zip(actual, expected, strict=True)
    ):
        raise ValueError("manager logs disagree with receipt")
    for other, events in grouped.items():
        if other == tx:
            continue
        if _quantity(events[0], "transactionIndex") < index:
            if _quantity(events[-1], "logIndex") >= first:
                raise ValueError("receipt overlaps an earlier transaction")
        elif _quantity(events[0], "logIndex") <= last:
            raise ValueError("receipt overlaps a later transaction")


def scan_managers(
    header: Mapping[str, Any],
    logs: object,
    *,
    burn_receipts: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[tuple[str, ...], Counter[str]]:
    """Distinguish an empty response from active managers with no target swaps."""
    result = []
    counts: Counter[str] = Counter()
    grouped = _scan(header, logs)
    # Even a burn with no target swap constrains the manager census. All known
    # burn receipts have already passed the synchronous receipt verifier.
    if burn_receipts:
        for tx, receipt in burn_receipts.items():
            entries = receipt.get("logs")
            if (
                not isinstance(entries, list)
                or not entries
                or not all(isinstance(log, Mapping) for log in entries)
            ):
                raise ValueError("missing burn receipt logs")
            actual = [
                log
                for log in entries
                if codec._address(log.get("address"), "receipt log address") in _MANAGERS
            ]
            _check_manager_logs(
                grouped,
                tx,
                actual,
                _quantity(receipt, "transactionIndex"),
                _quantity(entries[0], "logIndex"),
                _quantity(entries[-1], "logIndex"),
            )
    for tx, items in grouped.items():
        counts["logs"] += len(items)
        found = False
        traded = False
        for i, log in enumerate(items):
            swap = _swap(log, i)
            if swap is None:
                continue
            traded = True
            counts["ekubo_swaps" if "delta0" in swap else "univ4_swaps"] += 1
            if _target(swap):
                counts["target_swaps"] += 1
                found = True
        if found:
            result.append(tx)
        if traded:
            counts["swap_transactions"] += 1
    counts["blocks_with_swaps"] = int(bool(counts["swap_transactions"]))
    counts["blocks_with_targets"] = int(bool(result))
    return tuple(result), counts


def natural_transactions(
    header: Mapping[str, Any],
    logs: object,
    *,
    burn_receipts: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[str, ...]:
    """Return each transaction once, in first-log order, including reverse-direction swaps."""
    return scan_managers(header, logs, burn_receipts=burn_receipts)[0]


def _classify(
    swap: Mapping[str, Any],
    swaps: int,
    manager_swaps: int,
    eth_in: int,
    out: int,
    receipt: Mapping[str, Any],
    burns: list[dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """Keep the strict route result separate from evidence for a single pool leg."""
    if eth_in < 0 < out or out < 0 < eth_in or not out or not eth_in:
        return "invalid_direction", {"status": "invalid_direction"}
    if out < 0:
        return "reverse_direction", {"status": "reverse_direction"}

    def exclude(reason: str) -> tuple[str, dict[str, Any]]:
        return ("multiple_swaps" if swaps != 1 else reason), {"status": reason}

    raw = receipt["logs"][swap["receipt_log_position"]]
    manager = raw["address"].lower()
    normalized = {
        k: str(v)
        if k in ("delta0", "delta1", "amount0", "amount1", "sqrt_price_x96", "liquidity")
        else v
        for k, v in swap.items()
    }
    if swap["sender"] == _ZERO or not valid_direct_swap_state(
        swap["pool_id"], normalized, bytes.fromhex(raw["data"][2:])
    ):
        return exclude("invalid_swap_state")
    # One manager can net many swaps in a single settlement. Never assign a
    # transfer to any one of them, even when its exact amount appears unique.
    if manager_swaps != 1:
        return exclude("multiple_manager_swaps")
    moves: list[_Move] = []
    for log in receipt["logs"]:
        topics = [s.lower() for s in log["topics"]]
        if not topics or topics[0] != _TRANSFER:
            continue
        if log["address"].lower() != RETH_TOKEN:
            if any(t[26:] == manager[2:] for t in topics[1:3]):
                return exclude("foreign_manager_transfer")
            continue
        if (
            len(topics) != 3
            or any(t[2:26] != "0" * 24 for t in topics[1:])
            or len(log["data"]) != 66
        ):
            return exclude("malformed_reth_transfer")
        moves.append(
            (
                "0x" + topics[1][26:],
                "0x" + topics[2][26:],
                int(log["data"], 16),
                _quantity(log, "logIndex"),
            )
        )
    actors = (swap["sender"], receipt["from"].lower(), (receipt["to"] or "").lower())
    strict = "multiple_swaps" if swaps != 1 else _status(swap, manager, out, actors, burns, moves)
    return strict, _delivery(swap, manager, out, actors, burns, moves)


def _status(
    swap: Mapping[str, Any],
    manager: str,
    out: int,
    actors: tuple[str, ...],
    burns: list[dict[str, Any]],
    moves: list[_Move],
) -> str:
    if not moves:
        return "missing_reth_transfer"
    src, dst, amount, pos = moves[0]
    if src != manager or dst in (_ZERO, *_MANAGERS) or pos <= swap["log_index"] or amount != out:
        return "unverified_reth_transfer"
    if not burns:
        if dst not in actors:
            return "unverified_recipient"
        return "candidate" if len(moves) == 1 else "ambiguous_reth_flow"
    if len(burns) != 1 or len(moves) != 2:
        return "ambiguous_burn_flow"
    burn = burns[0]
    if (
        dst != swap["sender"]
        or dst != burn["burner"]
        or out != burn["reth_wei"]
        or moves[1][:3] != (dst, _ZERO, out)
        or not pos < moves[1][3] < burn["log_index"]
    ):
        return "unverified_burn_flow"
    return "candidate"


def _delivery(
    swap: Mapping[str, Any],
    manager: str,
    out: int,
    actors: tuple[str, ...],
    burns: list[dict[str, Any]],
    moves: list[_Move],
) -> dict[str, Any]:
    """Identify an ordered, equal rETH payout without inferring final ownership."""
    touched = [m for m in moves if manager in m[:2]]
    if not touched:
        return {"status": "missing_reth_transfer"}
    if len(touched) != 1:
        return {"status": "ambiguous_reth_flow"}
    src, dst, amount, pos = touched[0]
    if src != manager or dst in (_ZERO, *_MANAGERS) or pos <= swap["log_index"] or amount != out:
        return {"status": "unverified_reth_transfer"}
    result = {
        "status": "delivered",
        "delivery": "direct" if dst in actors else "third_party",
        "transfer_log_index": pos,
        "recipient": dst,
    }
    related = [m for m in moves if dst in m[:2] and m[3] != pos]
    if not related:
        return result
    sender, downstream, value, index = related[0]
    if len(related) != 1 or sender != dst or downstream == dst or value != out or index <= pos:
        return {"status": "ambiguous_reth_flow"}
    if downstream == _ZERO and not any(
        b["burner"] == dst and b["reth_wei"] == out and b["log_index"] > index for b in burns
    ):
        return {"status": "ambiguous_reth_flow"}
    return {
        **result,
        "delivery": "burned" if downstream == _ZERO else "forwarded",
        "downstream": downstream,
        "downstream_log_index": index,
    }


def validate_natural_receipt(
    header: Mapping[str, Any], logs: object, tx_hash: str, receipt: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Reconcile all manager logs and classify each target swap without inferring net flows."""
    grouped = _scan(header, logs)
    tx = codec._hash32(tx_hash, "requested transaction")
    expected = grouped.get(tx)
    if (
        not expected
        or not isinstance(receipt, Mapping)
        or not isinstance(receipt.get("logs"), list)
    ):
        raise ValueError("missing natural transaction or receipt")
    index = _quantity(expected[0], "transactionIndex")
    number = _quantity(header, "number")
    digest = header["hash"].lower()
    if (
        codec._hash32(receipt.get("transactionHash"), "receipt.tx") != tx
        or codec._hash32(receipt.get("blockHash"), "receipt.block") != digest
        or _quantity(receipt, "blockNumber") != number
        or _quantity(receipt, "effectiveGasPrice") < _quantity(header, "baseFeePerGas")
    ):
        raise ValueError("receipt disagrees with header")
    codec._address(receipt.get("from"), "receipt.from")
    if receipt.get("to") is not None:
        codec._address(receipt["to"], "receipt.to")
    actual: list[Mapping[str, Any]] = []
    swaps = []
    burns = []
    for pos, log in enumerate(receipt["logs"]):
        if not isinstance(log, dict) or not isinstance(log.get("topics"), list):
            raise ValueError("malformed receipt log")
        address = codec._address(log.get("address"), "receipt log address")
        if address in _MANAGERS:
            actual.append(log)
            if swap := _swap(log, pos):
                swaps.append(swap)
        elif (
            address == RETH_TOKEN
            and log["topics"]
            and codec._hash32(log["topics"][0], "rETH topic") == TOKENS_BURNED_TOPIC0
        ):
            burn = codec.decode_tokens_burned_log(log)
            if burn["time"] != _quantity(header, "timestamp") or not burn["eth_wei"]:
                raise ValueError("conflicting burn time or redemption")
            burns.append(burn)
    first, last = _receipt_range(receipt, tx, index, burns)
    _check_manager_logs(grouped, tx, actual, index, first, last)
    manager_counts = Counter("delta0" in swap for swap in swaps)
    rows = []
    for swap in swaps:
        if not _target(swap):
            continue
        ekubo = "delta0" in swap
        if ekubo:
            packed = bytes.fromhex(receipt["logs"][swap["receipt_log_position"]]["data"][2:])
            price = int.from_bytes(packed[84:96], "big")
            tick = int.from_bytes(packed[96:100], "big", signed=True)
        else:
            price, tick = swap["sqrt_price_x96"], swap["tick"]
        eth_in, out = (
            (swap["delta0"], -swap["delta1"]) if ekubo else (-swap["amount0"], swap["amount1"])
        )
        forward = eth_in > 0 and out > 0
        status, leg = _classify(
            swap, len(swaps), manager_counts[ekubo], eth_in, out, receipt, burns
        )
        rows.append(
            {
                "pool_id": swap["pool_id"],
                "tx_hash": tx,
                "block_number": number,
                "block_hash": digest,
                "tx_index": index,
                "log_index": swap["log_index"],
                "venue": "ekubo" if ekubo else "univ4",
                "post_swap_tick": tick,
                "post_swap_sqrt_ratio_raw" if ekubo else "post_swap_sqrt_price_x96": str(price),
                "direction": "eth_to_reth"
                if forward
                else "reth_to_eth"
                if eth_in < 0 and out < 0
                else "unknown",
                "reth_out_wei": str(out) if forward else None,
                "realized_eth_in_wei": str(eth_in) if forward else None,
                "status": status,
                "pool_leg_diagnostic": {
                    **leg,
                    "counts_toward_threshold": False,
                    "counts_toward_direct_5bps_gate": False,
                },
                "burn_in_receipt": bool(burns),
            }
        )
    if not rows:
        raise ValueError("receipt lacks a target swap")
    return rows


def validate_block_receipt_ranges(receipts: Mapping[str, Mapping[str, Any]]) -> None:
    """Check the union of individually verified burn and swap receipts for one block."""
    ranges = []
    for receipt in receipts.values():
        logs = receipt.get("logs")
        if not isinstance(logs, list) or not logs:
            raise ValueError("missing logs for burn or swap receipt")
        ranges.append(
            (
                _quantity(receipt, "transactionIndex"),
                _quantity(logs[0], "logIndex"),
                _quantity(logs[-1], "logIndex"),
            )
        )
    previous_index = previous_end = -1
    for index, start, end in sorted(ranges):
        if index == previous_index or start <= previous_end:
            raise ValueError("duplicate transaction or overlapping receipt log positions")
        # Only an unobserved transaction between two receipts can account for a hole.
        if previous_index >= 0 and index == previous_index + 1 and start != previous_end + 1:
            raise ValueError("gap in log positions between adjacent transaction receipts")
        previous_index, previous_end = index, end
