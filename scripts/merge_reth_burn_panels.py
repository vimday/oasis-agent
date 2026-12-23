"""Merge validated rETH burn panels into one contiguous ``oasis.reth-burn-panel.v1`` panel.

Offline only: no network, no keys. Every input is strictly parsed, validated with
``burn_competition.load_burn_panel``, and its retained evidence bytes are re-hashed. Inputs must
share schema, chain, source, and tracked burner, and their block windows must neither overlap nor
leave gaps (``--allow-gaps`` accepts gaps and lists them). Burns are deduplicated by
``(tx_hash, log_index)`` and receipts by ``tx_hash``; conflicting duplicates fail closed.
The merged panel and ``merge_manifest.json`` are written next to each other and never overwritten.
"""

import argparse
import itertools
import json
import os
import sys
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from oasis_agent.fastpath.burn_competition import (
    BURN_PANEL_SCHEMA,
    MAX_PANEL_BYTES,
    compute_panel_sha256,
    load_burn_panel,
)
from oasis_agent.models.common import canonical_json, sha256_hex

MANIFEST_SCHEMA = "oasis.reth-burn-panel-merge.v1"
MANIFEST_NAME = "merge_manifest.json"
CAMPAIGN_STATE_NAME = "campaign_state.json"
CAMPAIGN_STATE_SCHEMA = "oasis.reth-burn-forward-campaign.v1"
MAX_INPUTS = 10_000
_SHARED_FIELDS = ("schema", "chain_id", "source", "tracked_burner")


class MergeRefused(ValueError):
    """An input or the requested merge failed a fail-closed check."""


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise MergeRefused(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_number(token: str) -> object:
    raise MergeRefused(f"non-integer JSON number {token}")


def _strict_load(raw: bytes) -> Any:
    return json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_number,
        parse_float=_reject_number,
    )


def _read_input(path: Path) -> tuple[dict[str, Any], str]:
    """Read once, strictly parse, validate with ``load_burn_panel``, verify evidence bytes."""
    if path.is_symlink():
        raise MergeRefused(f"refusing symlink panel path: {path}")
    if not path.is_file():
        raise MergeRefused(f"panel file not found: {path}")
    raw = path.read_bytes()
    if len(raw) > MAX_PANEL_BYTES:
        raise MergeRefused(f"{path}: panel exceeds bounded byte limit")
    panel = _strict_load(raw)
    if not isinstance(panel, dict):
        raise MergeRefused(f"{path}: panel root must be an object")
    try:
        load_burn_panel(panel)
    except (TypeError, ValueError) as exc:
        raise MergeRefused(f"{path}: {exc}") from exc
    base = path.parent
    for entry in panel["evidence"]:
        for kind in ("request", "response"):
            relative = entry[f"{kind}_path"]
            target = base / relative
            if Path(relative).is_absolute() or target.is_symlink() or not target.is_file():
                raise MergeRefused(f"{path}: evidence {entry['id']} {kind} file missing")
            if sha256_hex(target.read_bytes()) != entry[f"{kind}_sha256"]:
                raise MergeRefused(f"{path}: evidence {entry['id']} {kind} bytes do not verify")
    return panel, sha256_hex(raw)


def _campaign_panels(campaign_dir: Path) -> list[tuple[Path, str]]:
    """Completed (``ok``) campaign runs in order, with their recorded panel digests."""
    state_path = campaign_dir / CAMPAIGN_STATE_NAME
    if state_path.is_symlink() or not state_path.is_file():
        raise MergeRefused(f"campaign state not found: {state_path}")
    state = _strict_load(state_path.read_bytes())
    if not isinstance(state, dict) or state.get("schema") != CAMPAIGN_STATE_SCHEMA:
        raise MergeRefused("campaign state schema mismatch")
    runs = state.get("runs")
    if not isinstance(runs, list):
        raise MergeRefused("campaign state runs must be a list")
    result = []
    for run in runs:
        if not isinstance(run, dict) or run.get("status") != "ok":
            continue
        relative = run.get("dir")
        digest = run.get("panel_sha256")
        if not isinstance(relative, str) or not isinstance(digest, str):
            raise MergeRefused("campaign run record malformed")
        if Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise MergeRefused(f"campaign run dir escapes the campaign: {relative}")
        result.append((campaign_dir / relative / "panel.json", digest))
    if not result:
        raise MergeRefused("campaign has no completed runs")
    return result


def _sum_cost(values: Sequence[str]) -> str:
    total = Decimal(0)
    for value in values:
        if not isinstance(value, str) or not value or value.strip() != value:
            raise MergeRefused("rpc_cost_usd must be a decimal string")
        try:
            amount = Decimal(value)
        except InvalidOperation as exc:
            raise MergeRefused(f"rpc_cost_usd not decimal: {value!r}") from exc
        if not amount.is_finite() or amount < 0:
            raise MergeRefused(f"rpc_cost_usd invalid: {value!r}")
        total += amount
    text = format(total, "f")
    return "0" if total == 0 else text


def _dedupe(
    rows: list[dict[str, Any]], key_fields: tuple[str, ...], label: str
) -> list[dict[str, Any]]:
    seen: dict[tuple[Any, ...], dict[str, Any]] = {}
    result = []
    for row in rows:
        key = tuple(row[field] for field in key_fields)
        previous = seen.get(key)
        if previous is None:
            seen[key] = row
            result.append(row)
        elif canonical_json(previous) != canonical_json(row):
            raise MergeRefused(f"conflicting duplicate {label} {key}")
    return result


def merge_panels(
    inputs: Sequence[tuple[Path, dict[str, Any], str]], out_path: Path, *, allow_gaps: bool
) -> tuple[dict[str, Any], list[dict[str, int]]]:
    """Return ``(merged_panel, gaps)`` for validated inputs ``(path, panel, file_sha256)``."""
    if not inputs:
        raise MergeRefused("at least one input panel required")
    first = inputs[0][1]
    for path, panel, _ in inputs:
        for field in _SHARED_FIELDS:
            if panel[field] != first[field]:
                raise MergeRefused(f"{path}: {field} differs from the first input")
    ordered = sorted(inputs, key=lambda item: (item[1]["from_block"], item[1]["to_block"]))

    burns = _dedupe(
        [row for _, panel, _ in ordered for row in panel["burns"]],
        ("tx_hash", "log_index"),
        "burn",
    )
    receipts = _dedupe(
        [row for _, panel, _ in ordered for row in panel["receipts"]], ("tx_hash",), "receipt"
    )

    gaps: list[dict[str, int]] = []
    for (prev_path, prev, _), (path, panel, _) in itertools.pairwise(ordered):
        if panel["from_block"] <= prev["to_block"]:
            raise MergeRefused(
                f"overlapping windows: {prev_path} [{prev['from_block']}, {prev['to_block']}] "
                f"and {path} [{panel['from_block']}, {panel['to_block']}]"
            )
        if panel["from_block"] > prev["to_block"] + 1:
            gaps.append({"from_block": prev["to_block"] + 1, "to_block": panel["from_block"] - 1})
    if gaps and not allow_gaps:
        raise MergeRefused(f"gapped windows (use --allow-gaps to accept and list them): {gaps}")

    heads: dict[int, str] = {}
    for path, panel, _ in ordered:
        known = heads.setdefault(panel["head_block"], panel["head_block_hash"])
        if known != panel["head_block_hash"]:
            raise MergeRefused(f"{path}: conflicting head_block_hash for one head (reorg)")
    head_block = max(heads)

    faulted = [(path, panel["fault"]) for path, panel, _ in ordered if panel["fault"] is not None]
    fault = None
    if faulted:
        listed = "; ".join(
            f"{path.name}: {item['stage']}/{item['error_type']}" for path, item in faulted
        )
        fault = {
            "stage": "merge",
            "error_type": "InputFaulted",
            "detail": f"{len(faulted)} input panel(s) faulted: {listed}",
        }

    trace_probe = next(
        (
            panel["trace_probe"]
            for _, panel, _ in ordered
            if panel["trace_probe"]["status"] == "supported"
        ),
        {
            "status": "skipped",
            "tx_hash": None,
            "coinbase_transfer_wei": None,
            "detail": "no supported trace probe in merged inputs",
        },
    )

    out_dir = out_path.resolve().parent
    evidence: list[dict[str, Any]] = []
    for path, panel, _ in ordered:
        base = path.resolve().parent
        for entry in panel["evidence"]:
            renumbered = dict(entry)
            renumbered["id"] = len(evidence) + 1
            for kind in ("request_path", "response_path"):
                resolved_target = (base / entry[kind]).resolve()
                renumbered[kind] = Path(os.path.relpath(resolved_target, out_dir)).as_posix()
            evidence.append(renumbered)

    sorted_burns = sorted(burns, key=lambda row: (row["block_number"], row["log_index"]))
    tx_order: dict[str, int] = {}
    for row in sorted_burns:
        tx_order.setdefault(row["tx_hash"], len(tx_order))
    sorted_receipts = sorted(receipts, key=lambda row: tx_order.get(row["tx_hash"], len(tx_order)))

    body = {
        "schema": BURN_PANEL_SCHEMA,
        "chain_id": first["chain_id"],
        "source": first["source"],
        "head_block": head_block,
        "head_block_hash": heads[head_block],
        "from_block": ordered[0][1]["from_block"],
        "to_block": max(panel["to_block"] for _, panel, _ in ordered),
        "retrieved_at": max(panel["retrieved_at"] for _, panel, _ in ordered),
        "requests_used": sum(panel["requests_used"] for _, panel, _ in ordered),
        "rpc_cost_usd": _sum_cost([panel["rpc_cost_usd"] for _, panel, _ in ordered]),
        "fault": fault,
        "tracked_burner": first["tracked_burner"],
        "burns": sorted_burns,
        "receipts": sorted_receipts,
        "trace_probe": trace_probe,
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
    }
    merged = {**body, "panel_sha256": compute_panel_sha256(body)}
    try:
        load_burn_panel(merged)
    except (TypeError, ValueError) as exc:
        raise MergeRefused(f"merged panel failed validation: {exc}") from exc
    return merged, gaps


def _write_new(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def run_merge(
    out_path: Path,
    *,
    campaign_dir: Path | None = None,
    panel_paths: Sequence[Path] = (),
    allow_gaps: bool = False,
) -> dict[str, Any]:
    """Merge inputs into ``out_path`` and its sibling manifest; return the manifest."""
    manifest_path = out_path.parent / MANIFEST_NAME
    for target in (out_path, manifest_path):
        if target.exists() or target.is_symlink():
            raise FileExistsError(f"refusing to overwrite {target}")
    if out_path.name == MANIFEST_NAME:
        raise MergeRefused(f"--out must not be named {MANIFEST_NAME}")
    sources: list[tuple[Path, str | None]] = []
    if campaign_dir is not None:
        sources.extend(_campaign_panels(campaign_dir))
    sources.extend((path, None) for path in panel_paths)
    if not sources:
        raise MergeRefused("provide --campaign-dir and/or --panel")
    if len(sources) > MAX_INPUTS:
        raise MergeRefused(f"too many inputs (max {MAX_INPUTS})")
    resolved = [path.resolve() for path, _ in sources]
    if len(set(resolved)) != len(resolved):
        raise MergeRefused("the same input panel was given more than once")
    if out_path.resolve() in resolved:
        raise MergeRefused("--out must not be an input panel")

    inputs = []
    for path, recorded in sources:
        panel, file_sha = _read_input(path)
        if recorded is not None and panel["panel_sha256"] != recorded:
            raise MergeRefused(f"{path}: panel_sha256 differs from the campaign state record")
        inputs.append((path, panel, file_sha))
    digests = [panel["panel_sha256"] for _, panel, _ in inputs]
    if len(set(digests)) != len(digests):
        raise MergeRefused("duplicate input panel content")

    merged, gaps = merge_panels(inputs, out_path, allow_gaps=allow_gaps)
    out_dir = out_path.resolve().parent
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "merged_panel": out_path.name,
        "merged_panel_sha256": merged["panel_sha256"],
        "from_block": merged["from_block"],
        "to_block": merged["to_block"],
        "burns": len(merged["burns"]),
        "receipts": len(merged["receipts"]),
        "requests_used": merged["requests_used"],
        "fault": merged["fault"],
        "allow_gaps": allow_gaps,
        "gaps": gaps,
        "inputs": [
            {
                "path": Path(os.path.relpath(path.resolve(), out_dir)).as_posix(),
                "file_sha256": file_sha,
                "panel_sha256": panel["panel_sha256"],
                "from_block": panel["from_block"],
                "to_block": panel["to_block"],
                "head_block": panel["head_block"],
                "requests_used": panel["requests_used"],
                "fault": panel["fault"],
            }
            for path, panel, file_sha in sorted(
                inputs, key=lambda item: (item[1]["from_block"], item[1]["to_block"])
            )
        ],
        "execution_eligible": False,
        "release_permitted": False,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    _write_new(out_path, canonical_json(merged))
    _write_new(manifest_path, json.dumps(manifest, indent=2, sort_keys=True).encode() + b"\n")
    return manifest


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--campaign-dir", type=Path, default=None)
    parser.add_argument("--panel", type=Path, nargs="+", default=[])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--allow-gaps", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        manifest = run_merge(
            args.out,
            campaign_dir=args.campaign_dir,
            panel_paths=args.panel,
            allow_gaps=args.allow_gaps,
        )
    except (FileExistsError, MergeRefused, OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    summary = {
        key: manifest[key]
        for key in (
            "merged_panel_sha256",
            "from_block",
            "to_block",
            "burns",
            "receipts",
            "requests_used",
            "gaps",
            "fault",
        )
    }
    summary["inputs"] = len(manifest["inputs"])
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
