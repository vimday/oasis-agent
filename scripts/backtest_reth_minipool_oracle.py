#!/usr/bin/env python3
"""Offline zero-RPC backtest CLI for the parent-block EIP-4895 minipool burn-quantity oracle.

Verifies a retained ``shadow_report.json`` and its original ``rpc/`` request/response digests
fail-closed, extracts EIP-4895 ``block[H]["withdrawals"]`` from parent block headers, and
cross-checks predicted burn quantities against child block burn receipts.

Provenance honesty:
- ``onchain_multicall_verified``: parent block ``H``'s retained ``Multicall3.aggregate3`` call
  contains the exact ``(getMinipoolExists, calculateUserShare)`` pairs for parent withdrawals;
  predictions use zero child-receipt data.
- ``offline_protocol_formula_diagnostic``: legacy retained sessions without minipool Multicall3
  subcalls identify parent-withdrawal minipool senders from child receipt ``EtherDeposited``
  events and compute shares strictly via exact known Rocket Pool LEB8 formulas (``57/80`` and
  ``129/200``) on parent withdrawal wei. Clearly labeled non-causal diagnostic provenance.

Zero network, RPC, key, signing, or broadcast authority: writes exclusively to a new non-symlink
``--out`` path with ``requests_used: 0``, ``counts_toward_direct_5bps_gate: false``,
``execution_eligible: false``, ``release_permitted: false``, and ``promotion_evaluated: false``.
"""

import argparse
import json
import os
import re
import sys
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_abi.exceptions import DecodingError

from oasis_agent.fastpath.burn_competition import (
    ETHER_DEPOSITED_TOPIC0,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
)
from oasis_agent.fastpath.reth_minipool_oracle import (
    GET_MINIPOOL_EXISTS_SELECTOR,
    KNOWN_ROCKET_POOL_USER_SHARE_RATIOS,
    MULTICALL3_ADDRESS,
    ROCKET_MINIPOOL_MANAGER,
    decode_minipool_multicall_results,
    evaluate_minipool_oracle_rows,
    extract_block_withdrawals_wei,
    minipool_multicall_subcalls,
    parse_haircut_bps_candidates,
    validate_haircut_bps_candidates,
)
from oasis_agent.fastpath.reth_quote_ladder import parse_ladder_sizes
from oasis_agent.fastpath.reth_shadow_monitor import SHADOW_REPORT_SCHEMA, build_shadow_report
from oasis_agent.models.common import canonical_json, sha256_hex

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import run_reth_burn_live_shadow as shadow
from scripts.collect_reth_burn_panel import decode_tokens_burned_log
from scripts.reth_swap_logs import _hash32, _raw_log_fields, _reth_deposit

BACKTEST_REPORT_SCHEMA: Final[str] = "oasis.reth-minipool-oracle-backtest.v1"
SHARE_SOURCE_ONCHAIN: Final[str] = "onchain_multicall_verified"
SHARE_SOURCE_OFFLINE_DIAGNOSTIC: Final[str] = "offline_protocol_formula_diagnostic"

_MAX_DOCUMENT_BYTES: Final[int] = 64 * 1024 * 1024
_HEX_DATA_RE: Final[re.Pattern[str]] = re.compile(r"0x(?:[0-9a-fA-F]{2})*")
_HEX_QTY_RE: Final[re.Pattern[str]] = re.compile(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,15})")
_DIGEST_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")


def _read_regular_file(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing or symlinked evidence file: {path.name}")
    if path.stat().st_size > limit:
        raise ValueError(f"oversized evidence file: {path.name}")
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"oversized evidence file: {path.name}")
    return raw


def _strict_int(value: object, label: str, *, low: int = 0, high: int = (1 << 64) - 1) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"invalid {label}")
    return value


def _hex_uint64(value: object, label: str) -> int:
    if type(value) is not str or _HEX_QTY_RE.fullmatch(value) is None:
        raise ValueError(f"invalid {label}")
    return int(value, 16)


def _decode_aggregate3_calldata(data_hex: object) -> list[tuple[str, bool, bytes]]:
    if type(data_hex) is not str or _HEX_DATA_RE.fullmatch(data_hex) is None:
        raise ValueError("multicall eth_call data must be 0x-prefixed even-length hex")
    raw = bytes.fromhex(data_hex[2:])
    if len(raw) < 4 or raw[:4] != shadow.SEL_AGGREGATE3:
        raise ValueError("multicall eth_call data does not call aggregate3")
    payload = raw[4:]
    try:
        (items,) = abi_decode(["(address,bool,bytes)[]"], payload)
    except (DecodingError, ValueError, OverflowError) as exc:
        raise ValueError(f"aggregate3 calldata undecodable: {type(exc).__name__}") from exc
    if abi_encode(["(address,bool,bytes)[]"], [list(items)]) != payload:
        raise ValueError("aggregate3 calldata is not canonically encoded")
    return [
        (str(target).lower(), bool(allow_failure), bytes(calldata))
        for target, allow_failure, calldata in items
    ]


def _extract_onchain_minipool_shares(
    subcalls: Sequence[tuple[str, bool, bytes]],
    decoded_results: Sequence[tuple[bool, bytes]],
    parent_withdrawals: tuple[tuple[str, int], ...],
) -> dict[str, Any] | None:
    """Detect and fail-closed decode retained minipool Multicall3 subcalls if present."""
    has_exists_probe = any(
        target == ROCKET_MINIPOOL_MANAGER and calldata[:4] == GET_MINIPOOL_EXISTS_SELECTOR
        for target, _, calldata in subcalls
    )
    if not parent_withdrawals:
        if has_exists_probe:
            raise ValueError("unexpected minipool subcalls on parent block with zero withdrawals")
        return None

    expected = list(minipool_multicall_subcalls(parent_withdrawals))
    span = len(expected)
    matches = [
        pos
        for pos in range(len(subcalls) - span + 1)
        if list(subcalls[pos : pos + span]) == expected
    ]
    if not matches:
        if has_exists_probe:
            raise ValueError("incomplete or mismatched minipool multicall subcalls in parent state")
        return None
    if len(matches) != 1:
        raise ValueError("duplicate minipool multicall subcall sequence in parent state")
    start = matches[0]
    return decode_minipool_multicall_results(
        parent_withdrawals,
        decoded_results[start : start + span],
    )


def _verify_shadow_evidence(
    shadow_path: Path,
) -> tuple[dict[str, Any], str, dict[int, tuple[dict[str, Any], dict[str, Any] | None]]]:
    """Verify shadow_report.json and every retained rpc/ request & response digest."""
    if shadow_path.is_symlink() or not shadow_path.is_file():
        raise ValueError("missing or symlinked shadow_report.json")
    root = shadow_path.parent
    rpc_dir = root / "rpc"
    if root.is_symlink() or rpc_dir.is_symlink() or not rpc_dir.is_dir():
        raise ValueError("missing or symlinked shadow rpc directory")

    raw_report = _read_regular_file(shadow_path, _MAX_DOCUMENT_BYTES)
    report_obj = shadow.strict_json_loads(raw_report)
    if not isinstance(report_obj, dict) or report_obj.get("schema") != SHADOW_REPORT_SCHEMA:
        raise ValueError("invalid shadow_report.json schema")
    if (
        report_obj.get("execution_eligible") is not False
        or report_obj.get("release_permitted") is not False
        or _strict_int(report_obj.get("chain_id"), "chain_id") != shadow.CHAIN_ID
        or build_shadow_report(report_obj) != report_obj
    ):
        raise ValueError("unsealed, tampered, or unsafe shadow_report.json")

    entries = report_obj.get("evidence")
    if not isinstance(entries, list) or not entries:
        raise ValueError("missing shadow RPC evidence list")
    requests_used = _strict_int(report_obj.get("requests_used"), "requests_used", high=1_000_000)
    if requests_used != len(entries):
        raise ValueError("shadow requests_used disagrees with evidence count")

    expected_rpc_files: set[str] = set()
    parsed_entries: dict[int, tuple[dict[str, Any], dict[str, Any] | None]] = {}
    for expected_id, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"evidence[{expected_id}] must be an object")
        ident = _strict_int(entry.get("id"), "evidence id", low=1)
        method = entry.get("method")
        status_code = _strict_int(entry.get("status_code"), "status_code", low=100, high=599)
        if ident != expected_id or type(method) is not str or not method:
            raise ValueError(f"invalid evidence id or method at index {expected_id}")

        req_rel = f"rpc/{expected_id:03d}-{method}.request"
        resp_rel = f"rpc/{expected_id:03d}-{method}.response"
        if entry.get("request_path") != req_rel or entry.get("response_path") != resp_rel:
            raise ValueError(f"invalid rpc path for evidence {expected_id}")
        req_digest = entry.get("request_sha256")
        resp_digest = entry.get("response_sha256")
        if (
            type(req_digest) is not str
            or _DIGEST_RE.fullmatch(req_digest) is None
            or type(resp_digest) is not str
            or _DIGEST_RE.fullmatch(resp_digest) is None
        ):
            raise ValueError(f"invalid evidence digest format at {expected_id}")

        req_bytes = _read_regular_file(root / req_rel, shadow.MAX_RESPONSE_BYTES)
        resp_bytes = _read_regular_file(root / resp_rel, shadow.MAX_RESPONSE_BYTES)
        if sha256_hex(req_bytes) != req_digest:
            raise ValueError(f"request_sha256 mismatch for {req_rel}")
        if sha256_hex(resp_bytes) != resp_digest:
            raise ValueError(f"response_sha256 mismatch for {resp_rel}")
        expected_rpc_files.add(req_rel)
        expected_rpc_files.add(resp_rel)

        req_json = shadow.strict_json_loads(req_bytes)
        if (
            not isinstance(req_json, dict)
            or req_json.get("jsonrpc") != "2.0"
            or _strict_int(req_json.get("id"), "request id", low=1) != expected_id
            or req_json.get("method") != method
            or not isinstance(req_json.get("params"), list)
        ):
            raise ValueError(f"malformed retained request JSON at {req_rel}")

        resp_json: dict[str, Any] | None = None
        if status_code == 200:
            loaded_resp = shadow.strict_json_loads(resp_bytes)
            if (
                not isinstance(loaded_resp, dict)
                or loaded_resp.get("jsonrpc") != "2.0"
                or _strict_int(loaded_resp.get("id"), "response id", low=1) != expected_id
                or "error" in loaded_resp
                or "result" not in loaded_resp
            ):
                raise ValueError(f"malformed retained response JSON at {resp_rel}")
            resp_json = loaded_resp
        parsed_entries[expected_id] = (req_json, resp_json)

    actual_rpc_files: set[str] = set()
    for item in rpc_dir.iterdir():
        if item.is_symlink() or not item.is_file():
            raise ValueError(f"symlink or non-file inside rpc/: {item.name}")
        actual_rpc_files.add(f"rpc/{item.name}")
    if actual_rpc_files != expected_rpc_files:
        raise ValueError("unaccounted or missing files in rpc/ directory")

    first_req, first_resp = parsed_entries[1]
    if first_req["method"] != "eth_chainId" or first_resp is None or first_resp["result"] != "0x1":
        raise ValueError("shadow evidence must begin with eth_chainId == 0x1")

    return report_obj, sha256_hex(raw_report), parsed_entries


def _verify_parent_multicall(
    req_json: Mapping[str, Any],
    resp_json: Mapping[str, Any] | None,
    *,
    block_number: int,
    block_hash: str,
    expected_rate_wad: int,
    expected_collateral_wei: int,
    parent_withdrawals: tuple[tuple[str, int], ...],
) -> dict[str, Any] | None:
    if req_json["method"] != "eth_call" or resp_json is None:
        raise ValueError("missing status-200 eth_call for block state")
    params = req_json["params"]
    if len(params) != 2 or not isinstance(params[0], Mapping):
        raise ValueError("malformed eth_call params")
    target = params[0].get("to")
    if type(target) is not str or target.lower() != MULTICALL3_ADDRESS:
        raise ValueError("state eth_call does not target Multicall3")
    block_pin = params[1]
    if isinstance(block_pin, Mapping):
        pin_hash = block_pin.get("blockHash")
        if type(pin_hash) is not str or pin_hash.lower() != block_hash:
            raise ValueError("state eth_call blockHash disagrees with header")
    elif type(block_pin) is str:
        if _hex_uint64(block_pin, "eth_call block tag") != block_number:
            raise ValueError("state eth_call block number disagrees with header")
    else:
        raise ValueError("unsupported eth_call block pin")

    subcalls = _decode_aggregate3_calldata(params[0].get("data"))
    if len(subcalls) < 3:
        raise ValueError("state Multicall3 batch has fewer than 3 core subcalls")
    decoded_results = shadow.decode_aggregate3_raw(resp_json["result"], len(subcalls))

    expected_core = (
        (MULTICALL3_ADDRESS, False, shadow.SEL_GET_BLOCK_NUMBER),
        (RETH_TOKEN, False, shadow.SEL_GET_EXCHANGE_RATE),
        (RETH_TOKEN, False, shadow.SEL_GET_TOTAL_COLLATERAL),
    )
    if tuple(subcalls[:3]) != expected_core:
        raise ValueError("state Multicall3 prefix subcalls mismatch")
    for idx, (label, expected_val) in enumerate(
        (
            ("getBlockNumber", block_number),
            ("getExchangeRate", expected_rate_wad),
            ("getTotalCollateral", expected_collateral_wei),
        )
    ):
        ok, raw_word = decoded_results[idx]
        if not ok or len(raw_word) != 32 or int.from_bytes(raw_word, "big") != expected_val:
            raise ValueError(f"state Multicall3 {label} disagrees with shadow block")

    return _extract_onchain_minipool_shares(subcalls, decoded_results, parent_withdrawals)


def _decode_burn_receipt_deposits(
    receipt: Mapping[str, Any],
    *,
    tx_hash: str,
    block_number: int,
    expected_reth_burned_wei: int,
) -> tuple[list[tuple[str, int]], int]:
    """Verify burn receipt and return pre-burn rETH ``(sender, amount_wei)`` deposits."""
    if (
        not isinstance(receipt, Mapping)
        or _hash32(receipt.get("transactionHash"), "receipt tx hash") != tx_hash
        or _hex_uint64(receipt.get("blockNumber"), "receipt blockNumber") != block_number
        or receipt.get("status") != "0x1"
        or not isinstance(receipt.get("logs"), list)
    ):
        raise ValueError(f"invalid or conflicting burn receipt for {tx_hash}")

    burns: list[dict[str, Any]] = []
    deposits: list[tuple[int, str, int]] = []
    for pos, log in enumerate(receipt["logs"]):
        address, topics, data, log_index = _raw_log_fields(log, pos)
        if address != RETH_TOKEN or not topics:
            continue
        if topics[0] == TOKENS_BURNED_TOPIC0:
            burns.append(decode_tokens_burned_log(log))
        elif topics[0] == ETHER_DEPOSITED_TOPIC0:
            decoded_dep = _reth_deposit(address, topics, data)
            if decoded_dep is None:
                raise ValueError(f"malformed EtherDeposited log in receipt {tx_hash}")
            amount_wei, _timestamp = decoded_dep
            sender_topic = topics[1]
            if sender_topic[2:26] != "0" * 24:
                raise ValueError(f"non-canonical EtherDeposited sender topic in {tx_hash}")
            sender = "0x" + sender_topic[26:].lower()
            deposits.append((log_index, sender, amount_wei))

    if not burns or sum(int(b["reth_wei"]) for b in burns) != expected_reth_burned_wei:
        raise ValueError(f"receipt TokensBurned sum disagrees with shadow burn for {tx_hash}")
    first_burn_log_index = min(int(b["log_index"]) for b in burns)
    pre_burn = [
        (sender, amount)
        for log_index, sender, amount in deposits
        if log_index < first_burn_log_index
    ]
    return pre_burn, len(burns)


def _match_offline_protocol_formula_shares(
    pre_burn_deposits: Sequence[tuple[str, int]],
    parent_withdrawals_map: Mapping[str, int],
) -> tuple[list[int], Counter[str], int, int]:
    """Match verified parent-withdrawal addresses using exact 57/80 and 129/200 formulas."""
    aggregated_by_sender: dict[str, int] = {}
    for sender, amount in pre_burn_deposits:
        aggregated_by_sender[sender] = aggregated_by_sender.get(sender, 0) + amount

    matched_shares: list[int] = []
    ratio_counts: Counter[str] = Counter()
    non_parent_deposits = 0
    unmatched_parent_deposits = 0

    for sender, deposited_wei in sorted(aggregated_by_sender.items()):
        w_wei = parent_withdrawals_map.get(sender)
        if w_wei is None:
            non_parent_deposits += 1
            continue
        matched = False
        for ratio_label, ratio in KNOWN_ROCKET_POOL_USER_SHARE_RATIOS:
            expected_share = (w_wei * ratio.numerator) // ratio.denominator
            if deposited_wei == expected_share:
                matched_shares.append(expected_share)
                ratio_counts[ratio_label] += 1
                matched = True
                break
        if not matched:
            unmatched_parent_deposits += 1

    return matched_shares, ratio_counts, non_parent_deposits, unmatched_parent_deposits


def write_exclusive_canonical_json(out_path: Path, record: Mapping[str, Any]) -> None:
    """Atomically write canonical JSON to a new non-symlink file, never overwriting."""
    if out_path.is_symlink() or out_path.exists():
        raise OSError(f"refusing existing or symlinked output path: {out_path}")
    parent = out_path.parent
    if parent.is_symlink() or not parent.is_dir():
        raise OSError(f"refusing missing or symlinked output directory: {parent}")
    with tempfile.NamedTemporaryFile(dir=parent) as staged:
        staged.write(canonical_json(record))
        staged.flush()
        os.fsync(staged.fileno())
        os.link(staged.name, out_path)


def backtest_shadow_minipool_oracle(
    shadow_path: Path,
    *,
    static_sizes_wei: Sequence[int] | None = None,
    haircut_bps_candidates: Sequence[int] = (),
) -> dict[str, Any]:
    """Run fail-closed offline zero-RPC minipool burn-quantity backtest on a shadow capture."""
    validated_haircuts = validate_haircut_bps_candidates(haircut_bps_candidates)
    report, shadow_file_sha256, parsed_entries = _verify_shadow_evidence(shadow_path)
    blocks = report.get("blocks")
    summary = report.get("summary")
    if (
        not isinstance(blocks, list)
        or not blocks
        or not isinstance(summary, dict)
        or _strict_int(summary.get("blocks_observed"), "blocks_observed", low=1) != len(blocks)
    ):
        raise ValueError("invalid or incomplete shadow blocks list")

    # Index all verified burn receipts by lowercase tx_hash (rejecting duplicates).
    receipts_by_tx: dict[str, dict[str, Any]] = {}
    for req_json, resp_json in parsed_entries.values():
        if req_json["method"] != "eth_getTransactionReceipt" or resp_json is None:
            continue
        params = req_json["params"]
        if len(params) != 1:
            raise ValueError("malformed eth_getTransactionReceipt params")
        tx_hash = _hash32(params[0], "receipt request tx hash")
        raw_rcpt = resp_json["result"]
        if not isinstance(raw_rcpt, dict):
            raise ValueError(f"missing receipt result for {tx_hash}")
        if tx_hash in receipts_by_tx:
            raise ValueError(f"duplicate eth_getTransactionReceipt evidence for {tx_hash}")
        receipts_by_tx[tx_hash] = raw_rcpt

    verified_blocks: list[dict[str, Any]] = []
    seen_block_hashes: set[str] = set()
    seen_capture_ids: set[int] = set()
    blocks_with_withdrawals = 0
    total_parent_withdrawals = 0
    any_onchain_multicall = False

    for blk in blocks:
        if not isinstance(blk, dict):
            raise ValueError("shadow block entry must be an object")
        if blk.get("execution_eligible") is not False or blk.get("release_permitted") is not False:
            raise ValueError("shadow block violates read-only authority lock")
        capture = blk.get("direct_quote_capture")
        if not isinstance(capture, dict):
            raise ValueError("missing direct_quote_capture in shadow block")

        block_number = _strict_int(blk.get("block_number"), "block_number", low=1)
        block_hash = _hash32(blk.get("block_hash"), "block_hash")
        rate_wad = _parse_strict_decimal(
            blk.get("exchange_rate_wad"), "exchange_rate_wad", allow_zero=False
        )
        collateral_wei = _parse_strict_decimal(
            blk.get("reth_total_collateral_wei"), "reth_total_collateral_wei", allow_zero=True
        )

        header_id = _strict_int(capture.get("header_evidence_id"), "header_evidence_id", low=1)
        state_id = _strict_int(capture.get("state_evidence_id"), "state_evidence_id", low=1)
        logs_id = _strict_int(capture.get("logs_evidence_id"), "logs_evidence_id", low=1)
        if (
            header_id not in parsed_entries
            or state_id not in parsed_entries
            or logs_id not in parsed_entries
        ):
            raise ValueError("block capture references missing evidence id")
        if len({header_id, state_id, logs_id}) != 3 or any(
            eid in seen_capture_ids for eid in (header_id, state_id, logs_id)
        ):
            raise ValueError("reused or colliding block capture evidence id")
        seen_capture_ids.update((header_id, state_id, logs_id))
        if block_hash in seen_block_hashes or (
            verified_blocks and block_number <= verified_blocks[-1]["block_number"]
        ):
            raise ValueError(f"duplicate or non-increasing shadow block {block_number}")
        seen_block_hashes.add(block_hash)

        hdr_req, hdr_resp = parsed_entries[header_id]
        if (
            hdr_req["method"] != "eth_getBlockByNumber"
            or hdr_resp is None
            or not isinstance(hdr_resp["result"], dict)
        ):
            raise ValueError(f"invalid header evidence {header_id}")
        raw_header = hdr_resp["result"]
        decoded_header = shadow.decode_block_header(raw_header)
        if (
            decoded_header["block_number"] != block_number
            or decoded_header["block_hash"] != block_hash
            or decoded_header["timestamp"] != _strict_int(blk.get("timestamp"), "timestamp")
            or str(decoded_header["base_fee_wei"]) != blk.get("base_fee_wei")
        ):
            raise ValueError(f"shadow block {block_number} disagrees with raw RPC header")

        withdrawals_wei = extract_block_withdrawals_wei(raw_header)
        if withdrawals_wei:
            blocks_with_withdrawals += 1
            total_parent_withdrawals += len(withdrawals_wei)

        state_req, state_resp = parsed_entries[state_id]
        onchain_decoded = _verify_parent_multicall(
            state_req,
            state_resp,
            block_number=block_number,
            block_hash=block_hash,
            expected_rate_wad=rate_wad,
            expected_collateral_wei=collateral_wei,
            parent_withdrawals=withdrawals_wei,
        )
        if onchain_decoded is not None:
            any_onchain_multicall = True

        # Cross-check block burn_comparisons against raw eth_getLogs TokensBurned events.
        logs_req, logs_resp = parsed_entries[logs_id]
        if (
            logs_req["method"] != "eth_getLogs"
            or logs_resp is None
            or not isinstance(logs_resp["result"], list)
            or len(logs_req["params"]) != 1
            or not isinstance(logs_req["params"][0], Mapping)
        ):
            raise ValueError(f"invalid burn logs evidence {logs_id}")
        logs_filter = logs_req["params"][0]
        filter_addr = logs_filter.get("address")
        filter_topics = logs_filter.get("topics")
        if (
            type(filter_addr) is not str
            or filter_addr.lower() != RETH_TOKEN
            or filter_topics != [TOKENS_BURNED_TOPIC0]
        ):
            raise ValueError(f"burn logs filter does not query rETH TokensBurned at {block_number}")
        if "blockHash" in logs_filter:
            if (
                type(logs_filter["blockHash"]) is not str
                or logs_filter["blockHash"].lower() != block_hash
            ):
                raise ValueError(f"burn logs blockHash filter mismatch at {block_number}")
        else:
            if (
                _hex_uint64(logs_filter.get("fromBlock"), "logs fromBlock") != block_number
                or _hex_uint64(logs_filter.get("toBlock"), "logs toBlock") != block_number
            ):
                raise ValueError(f"burn logs block range filter mismatch at {block_number}")
        raw_burns = [decode_tokens_burned_log(item) for item in logs_resp["result"]]
        for burn in raw_burns:
            if burn["block_number"] != block_number or burn["block_hash"] != block_hash:
                raise ValueError(f"burn log disagrees with block {block_number}")
        raw_burns.sort(key=lambda item: int(item["log_index"]))
        comparisons = blk.get("burn_comparisons")
        if not isinstance(comparisons, list) or len(comparisons) != len(raw_burns):
            raise ValueError(
                f"burn_comparisons count disagrees with raw logs at block {block_number}"
            )
        for comp, truth in zip(comparisons, raw_burns, strict=True):
            if (
                not isinstance(comp, dict)
                or comp.get("tx_hash") != truth["tx_hash"]
                or comp.get("tx_index") != truth["tx_index"]
                or comp.get("log_index") != truth["log_index"]
                or comp.get("reth_wei") != str(truth["reth_wei"])
                or comp.get("eth_wei") != str(truth["eth_wei"])
            ):
                raise ValueError(
                    f"burn_comparisons disagrees with raw burn log at block {block_number}"
                )

        verified_blocks.append(
            {
                "block_number": block_number,
                "block_hash": block_hash,
                "parent_hash": decoded_header["parent_hash"],
                "collateral_wei": collateral_wei,
                "exchange_rate_wad": rate_wad,
                "withdrawals_wei": withdrawals_wei,
                "onchain_minipools": onchain_decoded,
                "raw_burns": raw_burns,
            }
        )

    eval_rows: list[dict[str, Any]] = []
    row_provenance: list[dict[str, Any]] = []
    share_source_counts: Counter[str] = Counter()
    ratio_totals: Counter[str] = Counter()
    total_pre_burn_deposits = 0
    matched_parent_withdrawal_deposits = 0
    non_parent_withdrawal_deposits = 0
    unmatched_parent_withdrawal_deposits = 0

    for idx, child in enumerate(verified_blocks):
        if not child["raw_burns"]:
            continue
        parent = (
            verified_blocks[idx - 1]
            if idx > 0
            and verified_blocks[idx - 1]["block_number"] + 1 == child["block_number"]
            and verified_blocks[idx - 1]["block_hash"] == child["parent_hash"]
            else None
        )
        tx_totals: dict[tuple[int, str], int] = {}
        for burn in child["raw_burns"]:
            key = (int(burn["tx_index"]), str(burn["tx_hash"]))
            tx_totals[key] = tx_totals.get(key, 0) + int(burn["reth_wei"])

        for (tx_index, tx_hash), burned_wei in sorted(tx_totals.items()):
            if parent is None:
                eval_rows.append(
                    {
                        "tx_hash": tx_hash,
                        "block_number": child["block_number"],
                        "tx_index": tx_index,
                        "tx_reth_burned_wei": str(burned_wei),
                        "parent_collateral_wei": None,
                        "parent_exchange_rate_wad": None,
                        "parent_minipool_user_shares_wei": None,
                    }
                )
                row_provenance.append(
                    {
                        "tx_hash": tx_hash,
                        "block_number": child["block_number"],
                        "share_source": "missing_parent",
                        "strictly_causal_onchain_verified": False,
                        "parent_withdrawal_count": 0,
                    }
                )
                share_source_counts["missing_parent"] += 1
                continue

            parent_withdrawals_map = dict(parent["withdrawals_wei"])
            onchain = parent["onchain_minipools"]
            receipt = receipts_by_tx.get(tx_hash)
            pre_burn_deposits: list[tuple[str, int]] = []
            if receipt is not None:
                pre_burn_deposits, _ = _decode_burn_receipt_deposits(
                    receipt,
                    tx_hash=tx_hash,
                    block_number=child["block_number"],
                    expected_reth_burned_wei=burned_wei,
                )

            if onchain is not None or (not parent_withdrawals_map and any_onchain_multicall):
                shares_list = (
                    [int(m["user_share_wei"]) for m in onchain["minipools"]]
                    if onchain is not None
                    else []
                )
                row_share_source = SHARE_SOURCE_ONCHAIN
                strictly_causal = True
                if pre_burn_deposits:
                    total_pre_burn_deposits += len(pre_burn_deposits)
                    for sender, _amt in pre_burn_deposits:
                        if sender in parent_withdrawals_map:
                            matched_parent_withdrawal_deposits += 1
                        else:
                            non_parent_withdrawal_deposits += 1
            else:
                if receipt is None:
                    raise ValueError(
                        f"burn tx {tx_hash} lacks both retained minipool Multicall3 data and "
                        f"child receipt evidence"
                    )
                shares_list, ratios, non_parent, unmatched_parent = (
                    _match_offline_protocol_formula_shares(
                        pre_burn_deposits, parent_withdrawals_map
                    )
                )
                matched_count = sum(ratios.values())
                total_pre_burn_deposits += matched_count + non_parent + unmatched_parent
                matched_parent_withdrawal_deposits += matched_count
                non_parent_withdrawal_deposits += non_parent
                unmatched_parent_withdrawal_deposits += unmatched_parent
                ratio_totals.update(ratios)
                row_share_source = SHARE_SOURCE_OFFLINE_DIAGNOSTIC
                strictly_causal = False

            eval_rows.append(
                {
                    "tx_hash": tx_hash,
                    "block_number": child["block_number"],
                    "tx_index": tx_index,
                    "tx_reth_burned_wei": str(burned_wei),
                    "parent_collateral_wei": str(parent["collateral_wei"]),
                    "parent_exchange_rate_wad": str(parent["exchange_rate_wad"]),
                    "parent_minipool_user_shares_wei": [str(s) for s in shares_list],
                }
            )
            row_provenance.append(
                {
                    "tx_hash": tx_hash,
                    "block_number": child["block_number"],
                    "share_source": row_share_source,
                    "strictly_causal_onchain_verified": strictly_causal,
                    "parent_withdrawal_count": len(parent_withdrawals_map),
                    "matched_minipool_shares_count": len(shares_list),
                }
            )
            share_source_counts[row_share_source] += 1

    evaluation = evaluate_minipool_oracle_rows(
        eval_rows,
        static_sizes_wei=static_sizes_wei,
        haircut_bps_candidates=validated_haircuts,
    )
    for comp, prov in zip(evaluation["comparisons"], row_provenance, strict=True):
        comp["share_source"] = prov["share_source"]
        comp["strictly_causal_onchain_verified"] = prov["strictly_causal_onchain_verified"]
        comp["parent_withdrawal_count"] = prov["parent_withdrawal_count"]

    active_sources = {src for src in share_source_counts if src != "missing_parent"}
    if active_sources == {SHARE_SOURCE_ONCHAIN}:
        overall_share_source = SHARE_SOURCE_ONCHAIN
    elif active_sources == {SHARE_SOURCE_OFFLINE_DIAGNOSTIC}:
        overall_share_source = SHARE_SOURCE_OFFLINE_DIAGNOSTIC
    elif not active_sources:
        overall_share_source = (
            SHARE_SOURCE_ONCHAIN if any_onchain_multicall else SHARE_SOURCE_OFFLINE_DIAGNOSTIC
        )
    else:
        overall_share_source = "mixed"

    data: dict[str, Any] = {
        "schema": BACKTEST_REPORT_SCHEMA,
        "chain_id": shadow.CHAIN_ID,
        "shadow_report_sha256": report["report_sha256"],
        "shadow_file_sha256": shadow_file_sha256,
        "session_status": "complete" if report.get("fault") is None else "interrupted",
        **({"haircut_bps_candidates": list(validated_haircuts)} if validated_haircuts else {}),
        "blocks_observed": len(verified_blocks),
        "blocks_with_withdrawals": blocks_with_withdrawals,
        "total_parent_withdrawals": total_parent_withdrawals,
        "share_source": overall_share_source,
        "share_source_counts": dict(sorted(share_source_counts.items())),
        "strictly_causal_onchain_verified": (
            overall_share_source == SHARE_SOURCE_ONCHAIN
            and share_source_counts.get("missing_parent", 0) == 0
        ),
        "parent_withdrawal_deposit_coverage": {
            "total_pre_burn_deposits": total_pre_burn_deposits,
            "matched_parent_withdrawal_deposits": matched_parent_withdrawal_deposits,
            "matched_parent_withdrawal_share_bps": (
                matched_parent_withdrawal_deposits * 10_000 // total_pre_burn_deposits
                if total_pre_burn_deposits
                else None
            ),
            "matched_by_ratio": dict(sorted(ratio_totals.items())),
            "non_parent_withdrawal_deposits": non_parent_withdrawal_deposits,
            "unmatched_parent_withdrawal_deposits": unmatched_parent_withdrawal_deposits,
        },
        "evaluation": evaluation,
        "requests_used": 0,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    return {**data, "report_sha256": sha256_hex(canonical_json(data))}


def _parse_strict_decimal(value: object, label: str, *, allow_zero: bool) -> int:
    if type(value) is not str or not re.fullmatch(r"0|[1-9][0-9]{0,77}", value):
        raise ValueError(f"invalid decimal {label}")
    parsed = int(value)
    if parsed == 0 and not allow_zero:
        raise ValueError(f"{label} must be positive")
    if parsed >= 1 << 256:
        raise ValueError(f"{label} exceeds uint256")
    return parsed


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--shadow",
        type=Path,
        required=True,
        help="Path to retained shadow_report.json whose sibling rpc/ directory will be verified",
    )
    parser.add_argument(
        "--static-sizes",
        default=None,
        help="Optional static ladder name ('standard', 'natural32') or comma-separated wei sizes",
    )
    parser.add_argument(
        "--haircut-bps",
        default="",
        help=(
            "Optional comma-separated safety haircut bps candidates in 1..500 "
            "(e.g. '10' or '10,25'); empty disables haircut candidates"
        ),
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="New JSON output path (refuses existing files and symlinks)",
    )
    args = parser.parse_args(argv)
    try:
        static_sizes = (
            parse_ladder_sizes(args.static_sizes) if args.static_sizes is not None else None
        )
        haircut_bps = parse_haircut_bps_candidates(args.haircut_bps)
        result = backtest_shadow_minipool_oracle(
            args.shadow,
            static_sizes_wei=static_sizes,
            haircut_bps_candidates=haircut_bps,
        )
        write_exclusive_canonical_json(args.out, result)
    except (OSError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    ev = result["evaluation"]
    print(
        json.dumps(
            {
                "schema": result["schema"],
                "report_sha256": result["report_sha256"],
                "share_source": result["share_source"],
                "strictly_causal_onchain_verified": result["strictly_causal_onchain_verified"],
                **({"haircut_bps_candidates": list(haircut_bps)} if haircut_bps else {}),
                "transactions": ev["transactions"],
                "floor_exact_hits": ev["floor"]["exact_hits"],
                "upper_exact_hits": ev["upper"]["exact_hits"],
                "any_candidate_exact_hits": ev["any_candidate"]["exact_hits"],
                "within_1_wei_hits": ev["any_candidate"]["within_1_wei_hits"],
                "within_1_bps_hits": ev["any_candidate"]["within_1_bps_hits"],
                "within_15_bps_hits": ev["any_candidate"]["within_15_bps_hits"],
                "standard_19_exact_hits": ev["standard_19"]["exact_hits"],
                "natural_32_exact_hits": ev["natural_32"]["exact_hits"],
                "requests_used": 0,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
