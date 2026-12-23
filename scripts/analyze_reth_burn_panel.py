#!/usr/bin/env python3
"""Offline rETH burn competition analytics over a retained ``oasis.reth-burn-panel.v1`` panel.

Reads ``panel.json`` written by ``scripts/collect_reth_burn_panel.py``, validates it fail-closed
(schema, chain, addresses, decimal strings, duplicates, ``panel_sha256``), and writes an
``oasis.reth-burn-competition.v1`` report with integer competition statistics plus receipt-
calibrated gas profiles for minipool counts ``0..8``.

Zero network, zero keys, zero signing. Output carries ``execution_eligible: false`` and
``release_permitted: false`` and a ``report_sha256`` over every other key.
"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from oasis_agent.fastpath.burn_competition import (
    BURN_COMPETITION_SCHEMA,
    calibrate_gas_profile_from_panel,
    compute_competition_report,
    load_burn_panel,
)
from oasis_agent.fastpath.inventory_regime import MAX_MINIPOOL_COUNT, GasProfile
from oasis_agent.models.common import canonical_json, sha256_hex


def _profile_payload(profile: GasProfile | None) -> dict[str, int] | None:
    if profile is None:
        return None
    return {
        "atomic_gas": profile.atomic_gas,
        "inventory_gas": profile.inventory_gas,
        "gas_delta": profile.gas_delta,
        "replenish_swap_gas": profile.replenish_swap_gas,
        "dust_sentinel_saved_gas": profile.dust_sentinel_saved_gas,
    }


def build_competition_output(panel_path: Path) -> dict[str, Any]:
    """Load, validate, and analyze a panel; return the hashed output document."""
    panel = load_burn_panel(panel_path)
    body: dict[str, Any] = {
        "schema": BURN_COMPETITION_SCHEMA,
        "panel_sha256": panel.panel_sha256,
        "report": compute_competition_report(panel),
        "calibrated_gas_profiles": {
            str(minipools): _profile_payload(calibrate_gas_profile_from_panel(panel, minipools))
            for minipools in range(MAX_MINIPOOL_COUNT + 1)
        },
        "execution_eligible": False,
        "release_permitted": False,
    }
    body["report_sha256"] = sha256_hex(canonical_json(body))
    return body


def _write_new(path: Path, payload: bytes) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symlink output path: {path}")
    if path.exists():
        raise ValueError(f"refusing to overwrite existing output: {path}")
    with path.open("xb") as handle:
        handle.write(payload)


def _summary_lines(output: dict[str, Any]) -> list[str]:
    report = output["report"]
    totals = report["totals"]
    lines = [
        f"panel_sha256={output['panel_sha256']}",
        f"report_sha256={output['report_sha256']}",
        (
            f"burns={totals['burns']} unique_burners={totals['unique_burners']} "
            f"receipts={totals['receipts_sampled']} hhi_bps={report['hhi_bps']} "
            f"missing_base_fee={report['burns_missing_base_fee']} "
            f"partial={report['partial_panel']}"
        ),
    ]
    lines.extend(
        f"top{entry['rank']} {entry['burner']} burns={entry['burns']} "
        f"share_bps={entry['share']['share_bps']} class={entry['class']}"
        for entry in report["top_burners"][:5]
    )
    lines.extend(
        f"gas_gap mp={gap['minipool_count']} inv_n={gap['inventory_n']} "
        f"atomic_n={gap['atomic_n']} gap={gap['atomic_minus_inventory_gas']}"
        for gap in report["gas_gap_by_minipool"]
    )
    calibrated = sorted(
        key for key, value in output["calibrated_gas_profiles"].items() if value is not None
    )
    lines.append(f"calibrated_minipool_counts={','.join(calibrated) or 'none'}")
    lines.append("execution_eligible=false release_permitted=false")
    return lines


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--panel", type=Path, required=True, help="panel.json to analyze")
    parser.add_argument("--out", type=Path, required=True, help="new report path (no overwrite)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    out_path: Path = args.out
    try:
        if out_path.is_symlink() or out_path.exists():
            raise ValueError(f"refusing to overwrite existing or symlink output: {out_path}")
        output = build_competition_output(args.panel)
        _write_new(out_path, canonical_json(output))
    except (OSError, TypeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for line in _summary_lines(output):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
