"""Merge validated rETH burn bribe trace files into one ``oasis.reth-burn-bribe-traces.v1`` dataset.

Strictly offline: zero network, zero keys, zero floats. Every input ``bribe_traces.json`` is
strictly parsed (no floats, no NaN/Inf, no duplicate keys), validated via
``oasis_agent.fastpath.burn_bribe_model.load_bribe_traces`` (verifying schema, chain_id=1,
accounting invariants, and ``trace_sha256``), and every raw evidence file referenced in
``input["evidence"]`` is checked to exist inside that input's directory (no path escape, no
symlinks) and match its recorded SHA-256 digest.

Traces are deduplicated by ``tx_hash`` (and blocks by ``block_number``) with strict canonical
equality checks on duplicates (conflicting duplicates fail closed), then sorted deterministically
by ``(block_number, tx_index, tx_hash)``. Outputs ``bribe_traces.json`` and
``merge_manifest.json`` are written atomically into a new or empty ``--out-dir`` with
``execution_eligible: false`` and ``release_permitted: false``.
"""

import argparse
import contextlib
import json
import os
import sys
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final

from oasis_agent.fastpath.burn_bribe_model import (
    BRIBE_TRACES_SCHEMA,
    MAX_TRACES_BYTES,
    BribeTraceDataset,
    compute_trace_sha256,
    load_bribe_traces,
)
from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    MAINNET_CHAIN_ID,
    BurnerClass,
)
from oasis_agent.models.common import canonical_json, sha256_hex

TRACES_SCHEMA: Final[str] = BRIBE_TRACES_SCHEMA
MANIFEST_SCHEMA: Final[str] = "oasis.reth-burn-bribe-traces-merge.v1"
TRACES_NAME: Final[str] = "bribe_traces.json"
MANIFEST_NAME: Final[str] = "merge_manifest.json"
HIGH_BASE_FEE_THRESHOLD_WEI: Final[int] = 200_000_000  # 0.2 Gwei (Phase 1 Gate #3)
MAX_INPUTS: Final[int] = 10_000


class TraceMergeRefused(ValueError):
    """An input or merge invariant failed a fail-closed check."""


# --------------------------------------------------------------------------- strict JSON & I/O


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise TraceMergeRefused(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_non_integer_number(token: str) -> object:
    raise TraceMergeRefused(f"non-integer JSON number or constant {token!r}; integers only")


def _strict_load(raw: bytes, label: str) -> Any:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TraceMergeRefused(f"{label}: invalid UTF-8: {exc}") from exc
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_integer_number,
            parse_float=_reject_non_integer_number,
        )
    except json.JSONDecodeError as exc:
        raise TraceMergeRefused(f"{label}: malformed JSON: {exc}") from exc


def _assert_no_floats(value: object, path: str = "root") -> None:
    if isinstance(value, float):
        raise TraceMergeRefused(f"{path} contains float value; strict integers only")
    if isinstance(value, Mapping):
        for key, item in value.items():
            _assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _write_atomic_new(path: Path, payload: bytes) -> None:
    """Atomically write and fsync a new file; refuse overwriting an existing destination."""
    if path.is_symlink() or path.exists():
        raise FileExistsError(f"refusing to overwrite existing output: {path}")
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(tmp_path, path)
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink()


def _validate_out_dir(out_dir: Path) -> None:
    if out_dir.is_symlink():
        raise TraceMergeRefused(f"refusing symlink output directory: {out_dir}")
    if out_dir.exists():
        if not out_dir.is_dir():
            raise TraceMergeRefused(f"output path exists and is not a directory: {out_dir}")
        if any(out_dir.iterdir()):
            raise FileExistsError(f"output directory must be new or empty: {out_dir}")


# --------------------------------------------------------------------------- input loading


def _resolve_contained_file(base_dir: Path, relative: str, label: str) -> Path:
    """Resolve ``base_dir / relative`` with no path escape and no symlinks inside ``base_dir``."""
    rel_path = Path(relative)
    if not relative or rel_path.is_absolute() or ".." in rel_path.parts:
        raise TraceMergeRefused(f"{label}: path escapes input directory: {relative!r}")
    cursor = base_dir
    for part in rel_path.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise TraceMergeRefused(f"{label}: path contains symlink: {relative!r}")
    if not cursor.is_file():
        raise TraceMergeRefused(f"{label}: evidence file missing: {relative!r}")
    resolved = cursor.resolve()
    if not resolved.is_relative_to(base_dir.resolve()):
        raise TraceMergeRefused(f"{label}: path escapes input directory: {relative!r}")
    return resolved


def _is_partial_dataset(dataset: BribeTraceDataset) -> bool:
    return (
        dataset.fault is not None
        or dataset.fetched_traces < dataset.selected_traces
        or dataset.fetched_blocks < dataset.selected_blocks
    )


def _read_input_traces(
    path: Path, *, allow_partial: bool
) -> tuple[dict[str, Any], BribeTraceDataset, str]:
    """Read once, parse strictly, run ``load_bribe_traces``, and verify every evidence file."""
    if path.is_symlink():
        raise TraceMergeRefused(f"refusing symlink traces path: {path}")
    if not path.is_file():
        raise TraceMergeRefused(f"traces file not found: {path}")
    raw = path.read_bytes()
    if len(raw) > MAX_TRACES_BYTES:
        raise TraceMergeRefused(f"{path}: file exceeds bounded byte limit")
    parsed = _strict_load(raw, str(path))
    if not isinstance(parsed, dict):
        raise TraceMergeRefused(f"{path}: root must be a JSON object")
    if parsed.get("partial_dataset") is True and not allow_partial:
        raise TraceMergeRefused(f"{path}: input marked partial_dataset=true (pass --allow-partial)")
    if parsed.get("schema") != TRACES_SCHEMA:
        raise TraceMergeRefused(f"{path}: unsupported schema {parsed.get('schema')!r}")
    if parsed.get("chain_id") != MAINNET_CHAIN_ID:
        raise TraceMergeRefused(f"{path}: chain_id must be {MAINNET_CHAIN_ID}")
    try:
        dataset = load_bribe_traces(parsed)
    except (TypeError, ValueError) as exc:
        raise TraceMergeRefused(f"{path}: {exc}") from exc

    if _is_partial_dataset(dataset) and not allow_partial:
        detail = (
            f"fault {dataset.fault.stage}/{dataset.fault.error_type}"
            if dataset.fault is not None
            else f"fetched {dataset.fetched_traces}/{dataset.selected_traces} traces"
        )
        raise TraceMergeRefused(
            f"{path}: refusing partial/faulted trace dataset ({detail}); pass --allow-partial"
        )

    base_dir = path.parent
    for entry in parsed["evidence"]:
        entry_id = entry["id"]
        for kind in ("request", "response"):
            resolved = _resolve_contained_file(
                base_dir,
                entry[f"{kind}_path"],
                f"{path} evidence[{entry_id}].{kind}_path",
            )
            actual_sha = sha256_hex(resolved.read_bytes())
            if actual_sha != entry[f"{kind}_sha256"]:
                raise TraceMergeRefused(
                    f"{path}: evidence {entry_id} {kind} SHA-256 mismatch "
                    f"(expected {entry[f'{kind}_sha256']}, got {actual_sha})"
                )
    return parsed, dataset, sha256_hex(raw)


def _read_traces_list(list_path: Path) -> list[Path]:
    """Read input paths from a newline-delimited file or strict JSON string list."""
    if list_path.is_symlink():
        raise TraceMergeRefused(f"refusing symlink traces-list path: {list_path}")
    if not list_path.is_file():
        raise TraceMergeRefused(f"traces-list file not found: {list_path}")
    raw = list_path.read_bytes()
    if len(raw) > MAX_TRACES_BYTES:
        raise TraceMergeRefused(f"{list_path}: traces-list exceeds bounded byte limit")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TraceMergeRefused(f"{list_path}: invalid UTF-8: {exc}") from exc
    stripped = text.lstrip()
    paths: list[Path] = []
    if stripped.startswith("["):
        parsed = _strict_load(raw, str(list_path))
        if not isinstance(parsed, list):
            raise TraceMergeRefused(f"{list_path}: JSON traces-list must be a list of paths")
        for idx, item in enumerate(parsed):
            if not isinstance(item, str) or not item.strip():
                raise TraceMergeRefused(f"{list_path}: entry[{idx}] must be a non-empty string")
            paths.append(Path(item.strip()))
    else:
        for line in text.splitlines():
            item = line.strip()
            if not item or item.startswith("#"):
                continue
            paths.append(Path(item))
    if not paths:
        raise TraceMergeRefused(f"{list_path}: traces-list contains no paths")
    return paths


# --------------------------------------------------------------------------- merging & summaries


def _sum_cost(values: Sequence[str]) -> str:
    total = Decimal(0)
    for value in values:
        if not isinstance(value, str) or not value or value.strip() != value:
            raise TraceMergeRefused("rpc_cost_usd must be a decimal string")
        try:
            amount = Decimal(value)
        except InvalidOperation as exc:
            raise TraceMergeRefused(f"rpc_cost_usd not decimal: {value!r}") from exc
        if not amount.is_finite() or amount < 0:
            raise TraceMergeRefused(f"rpc_cost_usd invalid: {value!r}")
        total += amount
    return "0" if total == 0 else format(total, "f")


def _dedupe_rows(
    rows: Sequence[dict[str, Any]], key_field: str, label: str
) -> tuple[list[dict[str, Any]], int]:
    """Deduplicate dicts by ``key_field``; fail closed on any canonical mismatch."""
    seen: dict[Any, dict[str, Any]] = {}
    unique: list[dict[str, Any]] = []
    duplicates = 0
    for row in rows:
        key = row[key_field]
        previous = seen.get(key)
        if previous is None:
            seen[key] = row
            unique.append(row)
        elif canonical_json(previous) != canonical_json(row):
            raise TraceMergeRefused(f"conflicting duplicate {label} {key}")
        else:
            duplicates += 1
    return unique, duplicates


def _band_breakdown(traces: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {
        band: {
            "total": 0,
            BurnerClass.INVENTORY_LIKE.value: 0,
            BurnerClass.ATOMIC_LIKE.value: 0,
            BurnerClass.UNKNOWN.value: 0,
        }
        for band in BASE_FEE_BAND_LABELS
    }
    for row in traces:
        band = str(row["base_fee_band"])
        cls = str(row["burner_class"])
        counts[band]["total"] += 1
        counts[band][cls] += 1
    return counts


def _high_base_fee_counts(traces: Sequence[Mapping[str, Any]]) -> tuple[int, int, int]:
    total = 0
    inventory = 0
    atomic = 0
    for row in traces:
        if int(row["base_fee_wei"]) >= HIGH_BASE_FEE_THRESHOLD_WEI:
            total += 1
            cls = row["burner_class"]
            if cls == BurnerClass.INVENTORY_LIKE.value:
                inventory += 1
            elif cls == BurnerClass.ATOMIC_LIKE.value:
                atomic += 1
    return total, inventory, atomic


def merge_bribe_traces(
    inputs: Sequence[tuple[Path, dict[str, Any], BribeTraceDataset, str]],
    out_dir: Path,
    *,
    allow_partial: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build validated ``(merged_bribe_traces, merge_manifest)`` for verified inputs."""
    if len(inputs) < 2:
        raise TraceMergeRefused("at least 2 input bribe_traces.json files are required")

    ordered = sorted(
        inputs,
        key=lambda item: (
            item[1]["window"]["from_block"],
            item[1]["window"]["to_block"],
            item[1]["retrieved_at"],
            item[1]["trace_sha256"],
        ),
    )

    first_tracer = canonical_json(ordered[0][1]["tracer_config"])
    for path, doc, _, _ in ordered[1:]:
        if canonical_json(doc["tracer_config"]) != first_tracer:
            raise TraceMergeRefused(f"{path}: tracer_config differs from first input")

    all_blocks = [block for _, doc, _, _ in ordered for block in doc["blocks"]]
    merged_blocks, _ = _dedupe_rows(all_blocks, "block_number", "block")
    merged_blocks.sort(key=lambda row: row["block_number"])

    all_traces = [trace for _, doc, _, _ in ordered for trace in doc["traces"]]
    merged_traces, deduplicated_traces = _dedupe_rows(all_traces, "tx_hash", "trace")
    merged_traces.sort(key=lambda row: (row["block_number"], row["tx_index"], row["tx_hash"]))

    traced_hashes = [row["tx_hash"] for row in merged_traces]
    traced_set = set(traced_hashes)
    extra_selected = sorted(
        {
            tx_hash
            for _, doc, _, _ in ordered
            for tx_hash in doc["selected_tx_hashes"]
            if tx_hash not in traced_set
        }
    )
    selected_tx_hashes = [*traced_hashes, *extra_selected]

    faulted = [(path, doc["fault"]) for path, doc, _, _ in ordered if doc["fault"] is not None]
    incomplete = [path for path, _, dataset, _ in ordered if _is_partial_dataset(dataset)]
    is_partial = bool(faulted or incomplete)
    if is_partial and not allow_partial:
        raise TraceMergeRefused("refusing partial/faulted inputs without --allow-partial")

    fault: dict[str, str] | None = None
    if faulted:
        listed = "; ".join(
            f"{path.name}: {item['stage']}/{item['error_type']}" for path, item in faulted
        )
        fault = {
            "stage": "merge",
            "error_type": "InputFaulted",
            "detail": f"{len(faulted)} input trace file(s) faulted: {listed}",
        }
    elif incomplete:
        fault = {
            "stage": "merge",
            "error_type": "InputIncomplete",
            "detail": f"{len(incomplete)} input trace file(s) had fetched < selected",
        }

    unique_sources = sorted({doc["source"] for _, doc, _, _ in ordered})
    unique_aliases = sorted({doc["source_alias"] for _, doc, _, _ in ordered})
    unique_panels = sorted({doc["panel_sha256"] for _, doc, _, _ in ordered})
    merged_source = unique_sources[0] if len(unique_sources) == 1 else ",".join(unique_sources)
    merged_alias = unique_aliases[0] if len(unique_aliases) == 1 else "+".join(unique_aliases)
    merged_panel_sha = (
        unique_panels[0] if len(unique_panels) == 1 else sha256_hex(canonical_json(unique_panels))
    )

    out_dir_resolved = out_dir.resolve()
    evidence: list[dict[str, Any]] = []
    for path, doc, _, _ in ordered:
        base_resolved = path.resolve().parent
        for entry in doc["evidence"]:
            renumbered = dict(entry)
            renumbered["id"] = len(evidence) + 1
            for kind in ("request_path", "response_path"):
                resolved_target = (base_resolved / entry[kind]).resolve()
                rel_posix = Path(os.path.relpath(resolved_target, out_dir_resolved)).as_posix()
                renumbered[kind] = rel_posix
            evidence.append(renumbered)

    requests_used = sum(doc["requests_used"] for _, doc, _, _ in ordered)
    request_cap = max(1, sum(doc["request_cap"] for _, doc, _, _ in ordered), requests_used)
    untraced_selected = len(extra_selected)
    traced_block_count = len({row["block_number"] for row in merged_traces})
    selected_blocks = min(
        len(selected_tx_hashes),
        max(len(merged_blocks), traced_block_count + untraced_selected),
    )

    body: dict[str, Any] = {
        "schema": TRACES_SCHEMA,
        "chain_id": MAINNET_CHAIN_ID,
        "source": merged_source,
        "source_alias": merged_alias,
        "panel_sha256": merged_panel_sha,
        "window": {
            "from_block": min(doc["window"]["from_block"] for _, doc, _, _ in ordered),
            "to_block": max(doc["window"]["to_block"] for _, doc, _, _ in ordered),
            "panel_receipts": max(doc["window"]["panel_receipts"] for _, doc, _, _ in ordered),
            "max_traces": max(
                1,
                sum(doc["window"]["max_traces"] for _, doc, _, _ in ordered),
                len(selected_tx_hashes),
            ),
            "selected_traces": len(selected_tx_hashes),
            "selected_blocks": selected_blocks,
            "fetched_blocks": len(merged_blocks),
            "fetched_traces": len(merged_traces),
        },
        "retrieved_at": max(doc["retrieved_at"] for _, doc, _, _ in ordered),
        "requests_used": requests_used,
        "request_cap": request_cap,
        "replayed_responses": sum(doc["replayed_responses"] for _, doc, _, _ in ordered),
        "rpc_cost_usd": _sum_cost([doc["rpc_cost_usd"] for _, doc, _, _ in ordered]),
        "fault": fault,
        "tracer_config": ordered[0][1]["tracer_config"],
        "selected_tx_hashes": selected_tx_hashes,
        "blocks": merged_blocks,
        "traces": merged_traces,
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
    }
    merged = {**body, "trace_sha256": compute_trace_sha256(body)}
    _assert_no_floats(merged, TRACES_NAME)
    try:
        load_bribe_traces(merged)
    except (TypeError, ValueError) as exc:
        raise TraceMergeRefused(f"merged bribe traces failed validation: {exc}") from exc

    high_total, high_inv, high_atm = _high_base_fee_counts(merged_traces)
    by_band = _band_breakdown(merged_traces)
    input_summaries: list[dict[str, Any]] = []
    for path, doc, _, file_sha in ordered:
        in_high_total, in_high_inv, in_high_atm = _high_base_fee_counts(doc["traces"])
        input_summaries.append(
            {
                "path": Path(os.path.relpath(path.resolve(), out_dir_resolved)).as_posix(),
                "file_sha256": file_sha,
                "trace_sha256": doc["trace_sha256"],
                "panel_sha256": doc["panel_sha256"],
                "source": doc["source"],
                "source_alias": doc["source_alias"],
                "from_block": doc["window"]["from_block"],
                "to_block": doc["window"]["to_block"],
                "traces": len(doc["traces"]),
                "high_base_fee_traces": in_high_total,
                "high_base_fee_inventory_traces": in_high_inv,
                "high_base_fee_atomic_traces": in_high_atm,
                "by_base_fee_band": _band_breakdown(doc["traces"]),
                "requests_used": doc["requests_used"],
                "evidence_records": len(doc["evidence"]),
                "fault": doc["fault"],
            }
        )

    manifest_body: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "merged_traces": TRACES_NAME,
        "merged_trace_sha256": merged["trace_sha256"],
        "merged_panel_sha256": merged["panel_sha256"],
        "from_block": merged["window"]["from_block"],
        "to_block": merged["window"]["to_block"],
        "input_count": len(ordered),
        "input_traces_total": len(all_traces),
        "traces": len(merged_traces),
        "deduplicated_traces": deduplicated_traces,
        "blocks": len(merged_blocks),
        "requests_used": merged["requests_used"],
        "evidence_records": len(evidence),
        "allow_partial": allow_partial,
        "partial_dataset": is_partial,
        "fault": fault,
        "high_base_fee_threshold_wei": str(HIGH_BASE_FEE_THRESHOLD_WEI),
        "high_base_fee_traces": high_total,
        "high_base_fee_inventory_traces": high_inv,
        "high_base_fee_atomic_traces": high_atm,
        "by_base_fee_band": by_band,
        "inputs": input_summaries,
        "execution_eligible": False,
        "release_permitted": False,
    }
    manifest = {
        **manifest_body,
        "manifest_sha256": sha256_hex(canonical_json(manifest_body)),
    }
    _assert_no_floats(manifest, MANIFEST_NAME)
    return merged, manifest


def run_merge(
    out_dir: Path,
    *,
    traces_paths: Sequence[Path] = (),
    traces_list: Path | None = None,
    allow_partial: bool = False,
) -> dict[str, Any]:
    """Validate and merge inputs into ``out_dir/{bribe_traces,merge_manifest}.json``."""
    if type(allow_partial) is not bool:
        raise TraceMergeRefused(f"allow_partial must be a bool, got {type(allow_partial).__name__}")
    _validate_out_dir(out_dir)

    sources: list[Path] = list(traces_paths)
    if traces_list is not None:
        sources.extend(_read_traces_list(traces_list))
    if len(sources) < 2:
        raise TraceMergeRefused("provide at least 2 input paths via --traces and/or --traces-list")
    if len(sources) > MAX_INPUTS:
        raise TraceMergeRefused(f"too many inputs (max {MAX_INPUTS})")

    resolved_sources = [path.resolve() for path in sources]
    if len(set(resolved_sources)) != len(resolved_sources):
        raise TraceMergeRefused("the same input bribe_traces.json path was provided more than once")
    resolved_out = out_dir.resolve()
    for src_resolved in resolved_sources:
        if src_resolved.is_relative_to(resolved_out):
            raise TraceMergeRefused(f"input path must not reside inside --out-dir: {src_resolved}")

    loaded: list[tuple[Path, dict[str, Any], BribeTraceDataset, str]] = []
    seen_digests: set[str] = set()
    for path in sources:
        doc, dataset, file_sha = _read_input_traces(path, allow_partial=allow_partial)
        if dataset.trace_sha256 in seen_digests:
            raise TraceMergeRefused(f"{path}: duplicate input trace_sha256 {dataset.trace_sha256}")
        seen_digests.add(dataset.trace_sha256)
        loaded.append((path, doc, dataset, file_sha))

    merged, manifest = merge_bribe_traces(loaded, out_dir, allow_partial=allow_partial)
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_atomic_new(out_dir / TRACES_NAME, canonical_json(merged))
    _write_atomic_new(
        out_dir / MANIFEST_NAME,
        json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8") + b"\n",
    )
    return manifest


# --------------------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--traces",
        type=Path,
        action="append",
        default=[],
        help="path to an oasis.reth-burn-bribe-traces.v1 JSON file (repeat >= 2 times)",
    )
    parser.add_argument(
        "--traces-list",
        type=Path,
        default=None,
        help="file listing input bribe_traces.json paths (newline-delimited or JSON list)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        required=True,
        help="new or empty output directory for merged bribe_traces.json and merge_manifest.json",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        default=False,
        help="allow merging faulted/partial trace inputs (default: fail closed)",
    )
    return parser


def _stdout_summary(manifest: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "traces": manifest["traces"],
        "deduplicated_traces": manifest["deduplicated_traces"],
        "inputs": manifest["input_count"],
        "high_base_fee_traces": manifest["high_base_fee_traces"],
        "high_base_fee_inventory_traces": manifest["high_base_fee_inventory_traces"],
        "by_base_fee_band": manifest["by_base_fee_band"],
        "trace_sha256": manifest["merged_trace_sha256"],
        "execution_eligible": False,
        "release_permitted": False,
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(list(argv) if argv is not None else None)
    try:
        manifest = run_merge(
            args.out_dir,
            traces_paths=args.traces,
            traces_list=args.traces_list,
            allow_partial=args.allow_partial,
        )
    except (FileExistsError, OSError, TraceMergeRefused, TypeError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(_stdout_summary(manifest), sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
