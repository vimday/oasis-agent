"""Offline read-only CLI for canonical ETH -> wstETH -> rETH 2-hop burn receipt attribution.

Zero network calls, zero RPC requests, zero private keys, zero signing or broadcast authority.
Reads either:
- ``--forward-shadow <path/to/shadow_report.json>`` (Wave 21 synchronous forward shadow bundle
  with retained ``rpc/`` receipt files), OR
- ``--panel <path/to/panel.json>`` (retained ``oasis.reth-burn-panel.v1`` panel with optional
  retained ``rpc/`` receipt files).

Verifies input self-hash (``report_sha256`` / ``panel_sha256``) and every retained ``rpc/``
file SHA-256 fail-closed, refuses symlinks and output overwrites, and emits deterministic
canonical JSON (``schema: "oasis.reth-wsteth-hop-analysis.v1"``) with
``counts_toward_direct_5bps_gate: false``, ``execution_eligible: false``, and
``release_permitted: false``.
"""

import argparse
import json
import os
import re
import sys
import tempfile
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.burn_competition import (
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    BurnRecord,
    ReceiptRecord,
    load_burn_panel,
)
from oasis_agent.fastpath.reth_shadow_monitor import SHADOW_REPORT_SCHEMA, build_shadow_report
from oasis_agent.fastpath.reth_wsteth_hop import (
    ROUTE_CLASS_INVENTORY_ONLY,
    ROUTE_CLASS_UNVERIFIED_CONSERVATION,
    WSTETH_HOP_ANALYSIS_SCHEMA,
    WstethTwoHopAttribution,
    decode_wsteth_two_hop_burn_receipt,
    summarize_wsteth_hop_attributions,
)
from oasis_agent.models.common import canonical_json, sha256_hex

CHAIN_ID = 1
MAX_DOCUMENT_BYTES = 64 * 1024 * 1024

_HASH32_RE = re.compile(r"0x[0-9a-fA-F]{64}")
_QTY_RE = re.compile(r"0x[0-9a-fA-F]{1,64}")
_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


# ---------------------------------------------------------------------------
# Strict JSON & safe filesystem helpers
# ---------------------------------------------------------------------------


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _reject_number(_: str) -> NoReturn:
    raise ValueError("nonstandard or floating-point JSON number")


class _OpaqueFloatToken(str):
    """Opaque marker for ignored non-financial float fields (e.g. feeHistory gasUsedRatio)."""

    __slots__ = ()


def _strict_json_loads(raw: bytes, *, allow_opaque_float: bool = False) -> object:
    try:
        return json.loads(
            raw,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_number,
            parse_float=_OpaqueFloatToken if allow_opaque_float else _reject_number,
        )
    except ValueError:
        raise
    except UnicodeDecodeError as exc:
        raise ValueError(f"invalid UTF-8 JSON: {type(exc).__name__}") from exc


def _is_macos_system_alias(part: Path) -> bool:
    return (
        sys.platform == "darwin"
        and part.parent == Path("/")
        and part.name in {"var", "tmp"}
        and part.resolve() == Path("/private") / part.name
    )


def _reject_symlink_ancestors(path: Path, label: str) -> None:
    for part in (path, *path.absolute().parents):
        if part.is_symlink() and not _is_macos_system_alias(part):
            raise ValueError(f"refusing symlink component in {label}: {part}")


def _read_bounded_file(path: Path, label: str, limit: int = MAX_DOCUMENT_BYTES) -> bytes:
    _reject_symlink_ancestors(path, label)
    if not path.is_file():
        raise ValueError(f"{label} not found or not a regular file: {path}")
    if path.stat().st_size > limit:
        raise ValueError(f"{label} exceeds bounded byte limit ({limit} bytes)")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{label} exceeds bounded byte limit ({limit} bytes)")
    return data


def _safe_rpc_child(rpc_dir: Path, rel_path: object, label: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path or rel_path.startswith("/"):
        raise ValueError(f"{label} must be a relative path inside rpc/")
    parts = Path(rel_path).parts
    if len(parts) < 2 or parts[0] != "rpc" or ".." in parts:
        raise ValueError(f"{label} escapes rpc/: {rel_path!r}")
    if rpc_dir.is_symlink() or not rpc_dir.is_dir():
        raise ValueError(f"missing or symlinked rpc/ directory for {label}")
    resolved_rpc = rpc_dir.resolve()
    cur = rpc_dir
    for part in parts[1:]:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"{label} refuses symlink component: {rel_path}")
    resolved = cur.resolve()
    if not resolved.is_relative_to(resolved_rpc) or not resolved.is_file():
        raise ValueError(f"{label} escapes rpc/ or is missing: {rel_path}")
    return resolved


def write_exclusive_canonical_json(out_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write canonical JSON to a brand-new path, refusing symlinks and overwrites."""
    _reject_symlink_ancestors(out_path, "--out")
    if out_path.is_symlink() or out_path.exists():
        raise FileExistsError(f"refusing to overwrite existing path or symlink: {out_path}")
    parent = out_path.parent
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_ancestors(parent, "--out parent")
    if not parent.is_dir():
        raise ValueError(f"--out parent is not a directory: {parent}")

    encoded = canonical_json(payload)
    with tempfile.NamedTemporaryFile(dir=parent) as staged:
        staged.write(encoded)
        staged.flush()
        os.fsync(staged.fileno())
        os.link(staged.name, out_path)


def _check_sha256_field(value: object, label: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 64-character lowercase hex SHA-256")
    return value


def _check_hash32(value: object, label: str) -> str:
    if not isinstance(value, str) or _HASH32_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 32-byte 0x-prefixed hex string")
    return value.lower()


def _check_qty(value: object, label: str) -> int:
    if not isinstance(value, str) or _QTY_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 0x-prefixed hex quantity")
    return int(value, 16)


def _check_address(value: object, label: str) -> str:
    if not isinstance(value, str) or _ADDR_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 20-byte 0x-prefixed hex address")
    return value.lower()


def _verify_evidence_rpc_pair(
    rpc_dir: Path, entry: Mapping[str, Any], *, allow_fee_history_float: bool
) -> tuple[int, str, int, list[Any], object | None, str, str]:
    """Verify one ``evidence[]`` entry's raw request/response files against declared SHA-256."""
    call_id = entry.get("id")
    method = entry.get("method")
    status_code = entry.get("status_code")
    if type(call_id) is not int or call_id < 1:
        raise ValueError("evidence entry id must be a positive integer")
    if not isinstance(method, str) or not method:
        raise ValueError(f"evidence[{call_id}] missing method")
    if type(status_code) is not int:
        raise ValueError(f"evidence[{call_id}] status_code must be an integer")

    req_sha = _check_sha256_field(
        entry.get("request_sha256"), f"evidence[{call_id}].request_sha256"
    )
    resp_sha = _check_sha256_field(
        entry.get("response_sha256"), f"evidence[{call_id}].response_sha256"
    )
    req_path = _safe_rpc_child(rpc_dir, entry.get("request_path"), f"evidence[{call_id}].request")
    resp_path = _safe_rpc_child(
        rpc_dir, entry.get("response_path"), f"evidence[{call_id}].response"
    )
    req_bytes = _read_bounded_file(req_path, f"evidence[{call_id}].request")
    resp_bytes = _read_bounded_file(resp_path, f"evidence[{call_id}].response")
    if sha256_hex(req_bytes) != req_sha:
        raise ValueError(f"evidence[{call_id}] request_sha256 mismatch")
    if sha256_hex(resp_bytes) != resp_sha:
        raise ValueError(f"evidence[{call_id}] response_sha256 mismatch")

    req_env = _strict_json_loads(req_bytes)
    if (
        not isinstance(req_env, dict)
        or req_env.get("jsonrpc") != "2.0"
        or type(req_env.get("id")) is not int
        or req_env["id"] != call_id
        or req_env.get("method") != method
        or not isinstance(req_env.get("params"), list)
    ):
        raise ValueError(f"evidence[{call_id}] retained request envelope disagrees with metadata")
    params = req_env["params"]
    if status_code != 200:
        return call_id, method, status_code, params, None, req_sha, resp_sha

    resp_env = _strict_json_loads(
        resp_bytes, allow_opaque_float=allow_fee_history_float and method == "eth_feeHistory"
    )
    if (
        not isinstance(resp_env, dict)
        or resp_env.get("jsonrpc") != "2.0"
        or type(resp_env.get("id")) is not int
        or resp_env["id"] != call_id
        or ("error" in resp_env) == ("result" in resp_env)
    ):
        raise ValueError(f"evidence[{call_id}] retained response envelope invalid")
    result = None if "error" in resp_env else resp_env["result"]
    return call_id, method, status_code, params, result, req_sha, resp_sha


def _extract_receipt_entry(
    call_id: int,
    params: Sequence[Any],
    result: object,
    req_sha: str,
    resp_sha: str,
    receipts: dict[str, dict[str, Any]],
) -> None:
    if len(params) != 1:
        raise ValueError(f"evidence[{call_id}] eth_getTransactionReceipt params invalid")
    req_tx = _check_hash32(params[0], f"evidence[{call_id}].params[0]")
    if not isinstance(result, dict):
        raise ValueError(f"evidence[{call_id}] receipt result must be a JSON object")
    resp_tx = _check_hash32(result.get("transactionHash"), f"evidence[{call_id}].transactionHash")
    if resp_tx != req_tx:
        raise ValueError(f"evidence[{call_id}] receipt tx_hash disagrees with request")
    prior = receipts.get(req_tx)
    if prior is not None and prior["response_sha256"] != resp_sha:
        raise ValueError(f"conflicting retained receipts for tx {req_tx}")
    receipts[req_tx] = {
        "evidence_id": call_id,
        "request_sha256": req_sha,
        "response_sha256": resp_sha,
        "raw_receipt": result,
    }


# ---------------------------------------------------------------------------
# Forward-shadow mode (--forward-shadow)
# ---------------------------------------------------------------------------


def analyze_forward_shadow(shadow_path: Path) -> dict[str, Any]:
    """Load, verify, and attribute all synchronous receipts from a Wave 21 forward shadow report."""
    raw_bytes = _read_bounded_file(shadow_path, "--forward-shadow")
    file_sha256 = sha256_hex(raw_bytes)
    report = _strict_json_loads(raw_bytes)
    if not isinstance(report, dict) or report.get("schema") != SHADOW_REPORT_SCHEMA:
        raise ValueError("input is not a valid oasis.reth-burn-live-shadow.v1 report")
    if (
        report.get("chain_id") != CHAIN_ID
        or report.get("execution_eligible") is not False
        or report.get("release_permitted") is not False
        or report.get("fault", True) is not None
    ):
        raise ValueError("forward shadow report has invalid chain, fault, or authority flags")
    declared_sha = _check_sha256_field(report.get("report_sha256"), "report_sha256")
    if build_shadow_report(report) != report:
        raise ValueError("forward shadow report_sha256 self-hash verification failed")

    config = report.get("config")
    evidence = report.get("evidence")
    if not isinstance(config, dict) or not isinstance(evidence, list):
        raise ValueError("forward shadow report missing config or evidence list")
    if config.get("capture_burn_receipts") is not True:
        raise ValueError("forward shadow report does not have capture_burn_receipts=true")
    if type(report.get("requests_used")) is not int or report["requests_used"] != len(evidence):
        raise ValueError("forward shadow requests_used disagrees with evidence entry count")

    rpc_dir = shadow_path.parent / "rpc"
    if rpc_dir.is_symlink() or not rpc_dir.is_dir():
        raise ValueError("forward shadow missing non-symlink rpc/ directory")

    retained_receipts: dict[str, dict[str, Any]] = {}
    burn_log_txs: set[str] = set()
    verified_entries = 0
    expected_rpc_files: set[str] = set()

    for entry in evidence:
        if not isinstance(entry, dict):
            raise ValueError("malformed forward shadow evidence entry")
        call_id, method, status_code, params, result, req_sha, resp_sha = _verify_evidence_rpc_pair(
            rpc_dir, entry, allow_fee_history_float=False
        )
        expected_rpc_files.add(str(entry["request_path"]))
        expected_rpc_files.add(str(entry["response_path"]))
        verified_entries += 1
        if status_code != 200 or result is None:
            continue
        if method == "eth_chainId":
            if result != "0x1":
                raise ValueError(f"retained eth_chainId mismatch: {result!r}")
        elif method == "eth_getLogs":
            if not isinstance(result, list):
                raise ValueError(f"evidence[{call_id}] eth_getLogs result must be a list")
            for raw_log in result:
                if not isinstance(raw_log, dict):
                    raise ValueError(f"evidence[{call_id}] malformed eth_getLogs entry")
                if "removed" in raw_log and raw_log["removed"] is not False:
                    raise ValueError(f"evidence[{call_id}] eth_getLogs contains removed log")
                if (
                    _check_address(raw_log.get("address"), "log.address") == RETH_TOKEN
                    and isinstance(raw_log.get("topics"), list)
                    and raw_log["topics"]
                    and _check_hash32(raw_log["topics"][0], "log.topic0") == TOKENS_BURNED_TOPIC0
                ):
                    burn_log_txs.add(_check_hash32(raw_log.get("transactionHash"), "log.txHash"))
        elif method == "eth_getTransactionReceipt":
            _extract_receipt_entry(call_id, params, result, req_sha, resp_sha, retained_receipts)

    actual_rpc_files = {f"rpc/{p.name}" for p in rpc_dir.iterdir()}
    if actual_rpc_files != expected_rpc_files:
        raise ValueError("forward shadow rpc/ directory contains unaccounted files")

    if burn_log_txs != set(retained_receipts):
        raise ValueError(
            "synchronous forward shadow receipts do not match eth_getLogs burn transactions"
        )

    attributions_with_prov: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
    for tx_hash, item in retained_receipts.items():
        attr = decode_wsteth_two_hop_burn_receipt(item["raw_receipt"])
        if attr.tx_hash != tx_hash:
            raise ValueError(f"decoded receipt tx_hash mismatch for {tx_hash}")
        row = attr.to_dict()
        row["evidence_id"] = item["evidence_id"]
        row["receipt_request_sha256"] = item["request_sha256"]
        row["receipt_response_sha256"] = item["response_sha256"]
        attributions_with_prov.append(((attr.block_number, attr.tx_index, attr.tx_hash), row))

    attributions_with_prov.sort(key=lambda pair: pair[0])
    ordered_rows = [row for _, row in attributions_with_prov]

    return _build_analysis_report(
        input_mode="forward_shadow",
        input_file_sha256=file_sha256,
        input_declared_sha256=declared_sha,
        input_verification={
            "self_hash_verified": True,
            "evidence_entries_verified": verified_entries,
            "receipt_files_verified": len(retained_receipts),
            "raw_receipt_logs_available": True,
        },
        attributions=ordered_rows,
    )


# ---------------------------------------------------------------------------
# Panel mode (--panel)
# ---------------------------------------------------------------------------


def _verify_panel_raw_receipt_consistency(
    receipt: ReceiptRecord,
    raw_receipt: Mapping[str, Any],
    tx_burns: Sequence[BurnRecord],
) -> None:
    if _check_hash32(raw_receipt.get("transactionHash"), "raw.txHash") != receipt.tx_hash:
        raise ValueError(f"retained receipt tx_hash mismatch for {receipt.tx_hash}")
    if _check_qty(raw_receipt.get("blockNumber"), "raw.blockNumber") != receipt.block_number:
        raise ValueError(f"retained receipt blockNumber mismatch for {receipt.tx_hash}")
    if _check_qty(raw_receipt.get("status"), "raw.status") != receipt.status:
        raise ValueError(f"retained receipt status mismatch for {receipt.tx_hash}")
    if _check_address(raw_receipt.get("from"), "raw.from") != receipt.from_address:
        raise ValueError(f"retained receipt from mismatch for {receipt.tx_hash}")
    raw_to = raw_receipt.get("to")
    norm_to = None if raw_to is None else _check_address(raw_to, "raw.to")
    if norm_to != receipt.to_address:
        raise ValueError(f"retained receipt to mismatch for {receipt.tx_hash}")
    if _check_qty(raw_receipt.get("gasUsed"), "raw.gasUsed") != receipt.gas_used:
        raise ValueError(f"retained receipt gasUsed mismatch for {receipt.tx_hash}")
    if (
        _check_qty(raw_receipt.get("effectiveGasPrice"), "raw.effectiveGasPrice")
        != receipt.effective_gas_price_wei
    ):
        raise ValueError(f"retained receipt effectiveGasPrice mismatch for {receipt.tx_hash}")
    raw_logs = raw_receipt.get("logs")
    if not isinstance(raw_logs, list) or len(raw_logs) != len(receipt.logs):
        raise ValueError(f"retained receipt log count mismatch for {receipt.tx_hash}")
    tx_index = _check_qty(raw_receipt.get("transactionIndex"), "raw.transactionIndex")
    if any(b.tx_index != tx_index for b in tx_burns):
        raise ValueError(f"retained receipt transactionIndex mismatch for {receipt.tx_hash}")
    for raw_log, panel_log in zip(raw_logs, receipt.logs, strict=True):
        if not isinstance(raw_log, dict):
            raise ValueError(f"retained receipt log must be an object for {receipt.tx_hash}")
        addr = _check_address(raw_log.get("address"), "raw.log.address")
        topics = raw_log.get("topics")
        if not isinstance(topics, list):
            raise ValueError(f"retained receipt log topics must be a list for {receipt.tx_hash}")
        topic0 = _check_hash32(topics[0], "raw.log.topic0") if topics else None
        if addr != panel_log.address or topic0 != panel_log.topic0:
            raise ValueError(f"retained receipt log disagrees with panel for {receipt.tx_hash}")


def _summary_only_panel_attribution(
    receipt: ReceiptRecord, tx_burns: Sequence[BurnRecord], head_block_hash: str
) -> WstethTwoHopAttribution:
    """Fail-closed attribution when a panel has zero retained ``rpc/`` evidence files."""
    tx_index = tx_burns[0].tx_index if tx_burns else 0
    gas_cost = receipt.gas_used * receipt.effective_gas_price_wei
    burner = tx_burns[0].burner if len(tx_burns) == 1 else None
    reth_burned = sum(b.reth_wei for b in tx_burns) if tx_burns else None
    eth_redeemed = sum(b.eth_wei for b in tx_burns) if tx_burns else None

    if receipt.status != 1:
        route_class = ROUTE_CLASS_UNVERIFIED_CONSERVATION
        route_detail = "panel_summary_without_rpc"
        conservation_verified = False
        conservation_error: str | None = "reverted_transaction"
    elif not tx_burns:
        route_class = ROUTE_CLASS_UNVERIFIED_CONSERVATION
        route_detail = "panel_summary_without_rpc"
        conservation_verified = False
        conservation_error = "missing_tokens_burned_event"
    elif all(log.address == RETH_TOKEN for log in receipt.logs):
        route_class = ROUTE_CLASS_INVENTORY_ONLY
        route_detail = "panel_summary_no_non_reth_logs"
        conservation_verified = True
        conservation_error = None
    else:
        route_class = ROUTE_CLASS_UNVERIFIED_CONSERVATION
        route_detail = "panel_summary_without_rpc"
        conservation_verified = False
        conservation_error = "missing_raw_receipt_logs"

    return WstethTwoHopAttribution(
        tx_hash=receipt.tx_hash,
        block_number=receipt.block_number,
        block_hash=head_block_hash,
        tx_index=tx_index,
        status=receipt.status,
        from_address=receipt.from_address,
        to_address=receipt.to_address,
        gas_used=receipt.gas_used,
        effective_gas_price_wei=receipt.effective_gas_price_wei,
        effective_gas_cost_wei=gas_cost,
        route_class=route_class,
        route_detail=route_detail,
        conservation_verified=conservation_verified,
        conservation_error=conservation_error,
        burner=burner,
        burn_count=len(tx_burns),
        reth_burned_wei=reth_burned,
        eth_redeemed_wei=eth_redeemed,
    )


def analyze_panel(panel_path: Path, *, rpc_dir_override: Path | None = None) -> dict[str, Any]:
    """Load, verify, and attribute receipts from a retained ``oasis.reth-burn-panel.v1`` panel."""
    raw_bytes = _read_bounded_file(panel_path, "--panel")
    file_sha256 = sha256_hex(raw_bytes)
    raw_panel = _strict_json_loads(raw_bytes)
    if not isinstance(raw_panel, dict):
        raise ValueError("panel root must be a JSON object")
    panel = load_burn_panel(raw_panel)
    if panel.fault is not None:
        raise ValueError("panel carries a collector fault; refusing partial panel")

    evidence = raw_panel.get("evidence")
    if not isinstance(evidence, list):
        raise ValueError("panel evidence must be a list")

    tx_burns: dict[str, list[BurnRecord]] = defaultdict(list)
    for burn in sorted(panel.burns, key=lambda b: (b.block_number, b.log_index)):
        tx_burns[burn.tx_hash].append(burn)

    rpc_dir = rpc_dir_override if rpc_dir_override is not None else panel_path.parent / "rpc"
    if rpc_dir_override is not None:
        _reject_symlink_ancestors(rpc_dir_override, "--rpc-dir")
        if not rpc_dir_override.is_dir():
            raise ValueError(f"--rpc-dir is not a directory: {rpc_dir_override}")

    retained_receipts: dict[str, dict[str, Any]] = {}
    verified_entries = 0
    if evidence:
        if rpc_dir.is_symlink() or not rpc_dir.is_dir():
            raise ValueError("panel declares evidence files but rpc/ directory is missing")
        for entry in evidence:
            if not isinstance(entry, dict):
                raise ValueError("malformed panel evidence entry")
            call_id, method, status_code, params, result, req_sha, resp_sha = (
                _verify_evidence_rpc_pair(rpc_dir, entry, allow_fee_history_float=True)
            )
            verified_entries += 1
            if status_code == 200 and result is not None and method == "eth_getTransactionReceipt":
                _extract_receipt_entry(
                    call_id, params, result, req_sha, resp_sha, retained_receipts
                )

    raw_logs_available = bool(evidence)
    ordered_receipts = sorted(
        panel.receipts,
        key=lambda r: (
            r.block_number,
            tx_burns[r.tx_hash][0].tx_index if tx_burns.get(r.tx_hash) else 0,
            r.tx_hash,
        ),
    )

    rows: list[dict[str, Any]] = []
    for receipt in ordered_receipts:
        burns = tx_burns.get(receipt.tx_hash, [])
        if raw_logs_available:
            matched = retained_receipts.get(receipt.tx_hash)
            if matched is None:
                raise ValueError(
                    f"panel receipt {receipt.tx_hash} missing retained rpc/ response file"
                )
            _verify_panel_raw_receipt_consistency(receipt, matched["raw_receipt"], burns)
            attr = decode_wsteth_two_hop_burn_receipt(matched["raw_receipt"])
            row = attr.to_dict()
            row["evidence_id"] = matched["evidence_id"]
            row["receipt_request_sha256"] = matched["request_sha256"]
            row["receipt_response_sha256"] = matched["response_sha256"]
            rows.append(row)
        else:
            attr = _summary_only_panel_attribution(receipt, burns, panel.head_block_hash)
            row = attr.to_dict()
            row["evidence_id"] = None
            row["receipt_request_sha256"] = None
            row["receipt_response_sha256"] = None
            rows.append(row)

    if raw_logs_available and len(retained_receipts) != len(ordered_receipts):
        raise ValueError("retained rpc/ receipt count disagrees with panel.receipts")

    return _build_analysis_report(
        input_mode="panel",
        input_file_sha256=file_sha256,
        input_declared_sha256=panel.panel_sha256,
        input_verification={
            "self_hash_verified": True,
            "evidence_entries_verified": verified_entries,
            "receipt_files_verified": len(retained_receipts),
            "raw_receipt_logs_available": raw_logs_available,
        },
        attributions=rows,
    )


def _build_analysis_report(
    *,
    input_mode: str,
    input_file_sha256: str,
    input_declared_sha256: str,
    input_verification: Mapping[str, Any],
    attributions: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    summary = summarize_wsteth_hop_attributions(attributions)
    body: dict[str, Any] = {
        "schema": WSTETH_HOP_ANALYSIS_SCHEMA,
        "chain_id": CHAIN_ID,
        "input_mode": input_mode,
        "input_file_sha256": input_file_sha256,
        "input_declared_sha256": input_declared_sha256,
        "input_verification": dict(input_verification),
        "requests_used": 0,
        "summary": summary,
        "attributions": list(attributions),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
    }
    body["report_sha256"] = sha256_hex(canonical_json(body))
    return body


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline read-only attribution & conservation verifier for ETH -> wstETH -> rETH "
            "2-hop Rocket Pool burn receipts (zero network calls, zero keys)."
        ),
        allow_abbrev=False,
    )
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument(
        "--forward-shadow",
        type=Path,
        help="Path to Wave 21 synchronous forward shadow_report.json (with adjacent rpc/ dir)",
    )
    source_group.add_argument(
        "--panel",
        type=Path,
        help="Path to retained oasis.reth-burn-panel.v1 panel.json (with optional rpc/ dir)",
    )
    parser.add_argument(
        "--rpc-dir",
        type=Path,
        default=None,
        help="Optional explicit rpc/ directory override for --panel mode",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Output path for canonical JSON report (must not exist; refuses symlinks/overwrites)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.forward_shadow is not None:
            if args.rpc_dir is not None:
                raise ValueError("--rpc-dir is only supported with --panel")
            report = analyze_forward_shadow(args.forward_shadow)
        else:
            report = analyze_panel(args.panel, rpc_dir_override=args.rpc_dir)
        write_exclusive_canonical_json(args.out, report)
    except (OSError, ValueError, TypeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    summary = report["summary"]
    print(
        json.dumps(
            {
                "schema": report["schema"],
                "report_sha256": report["report_sha256"],
                "input_mode": report["input_mode"],
                "total_receipts": summary["total_receipts"],
                "route_class_counts": summary["route_class_counts"],
                "verified_wsteth_two_hop_count": summary["verified_wsteth_two_hop_count"],
                "conservation_failure_count": summary["conservation_failure_count"],
                "counts_toward_direct_5bps_gate": False,
                "execution_eligible": False,
                "release_permitted": False,
                "requests_used": 0,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
