"""Assemble and independently verify a local Iteration 1 Research Desk bundle. Offline only.

Usage:
  python -m scripts.run_research_desk_iteration1 --out /tmp/oasis-desk-iter1
  python -m scripts.run_research_desk_iteration1 --out /tmp/oasis-desk-iter1 \
      --spot-run SPOT_RUN_DIR --spot-plan SPOT_PLAN.json --spot-evidence synthetic

Packages the committed Base retained L2 quote/audit fixtures (and optionally one
pre-registered Spot shadow capture) into a fresh Research Desk directory with:
- `trial_ledger.jsonl` and `plan_registry.jsonl`
- `packages/*.json` and content-addressed `raw/<sha256>.json`
- independent `verify_review_package` outputs and `multiple_testing_gate.json`
- `desk_snapshot.json` verified by `oasis_agent.research.desk.load_desk_snapshot`

Never calls RPC, never touches live journals or keys, and always keeps
`execution_eligible: false`. Exit codes: 0 = every package closed and verified,
3 = all digests verified cleanly while at least one package or gate stays blocked
(the truthful state while owner error bounds / CL fee capture remain unresolved),
2 = refused.
"""

import argparse
import json
import sys
from pathlib import Path

from oasis_agent.fastpath.shadow_review_package import (
    ShadowPackageRefused,
    build_base_retained_review_package,
)
from oasis_agent.launch.spot_capture import ReplayRefused
from oasis_agent.launch.spot_experiment import ExperimentRefused
from oasis_agent.launch.spot_plan import PlanRefused, read_plan
from oasis_agent.launch.spot_research_package import (
    SpotPackageRefused,
    build_spot_review_package,
)
from oasis_agent.models.common import canonical_json
from oasis_agent.research import desk
from oasis_agent.research.input_manifest import InputManifestRefused
from oasis_agent.research.plan_registry import PlanRegistryRefused
from oasis_agent.research.review_package import ReviewPackageRefused
from oasis_agent.research.trial_ledger import TrialLedgerRefused

REFUSED = 2
BLOCKED = 3
REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CORPUS = REPO_ROOT / "docs/verification/fixtures/l2_quote_corpus_20261203.json"
DEFAULT_TABLE = REPO_ROOT / "docs/verification/fixtures/l2_model_error_bound_20261203.json"
DEFAULT_AUDIT = REPO_ROOT / "docs/verification/fixtures/l2_state_audit_20261209.json"


def _write_new_json(path: Path, document: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as handle:
        handle.write(canonical_json(document) + b"\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new desk directory to create")
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument("--error-table", type=Path, default=DEFAULT_TABLE)
    parser.add_argument("--audit", type=Path, default=DEFAULT_AUDIT)
    parser.add_argument("--code-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--spot-run", type=Path, help="optional Spot capture directory")
    parser.add_argument("--spot-plan", type=Path, help="plan JSON for --spot-run")
    parser.add_argument(
        "--spot-evidence",
        choices=("synthetic", "provider_claims", "unknown"),
        default="synthetic",
    )
    args = parser.parse_args()

    if (args.spot_run is None) != (args.spot_plan is None):
        parser.error("--spot-run and --spot-plan must be supplied together")
    if args.out.exists():
        print(f"iteration 1 refused: output directory already exists ({args.out})", file=sys.stderr)
        return REFUSED

    args.out.mkdir(parents=True)
    ledger_path = args.out / desk.LEDGER_FILENAME
    registry_path = args.out / desk.REGISTRY_FILENAME
    packages_dir = args.out / desk.PACKAGES_DIRNAME
    packages_dir.mkdir()

    try:
        base_result = build_base_retained_review_package(
            corpus_path=args.corpus,
            error_table_path=args.error_table,
            audit_path=args.audit,
            raw_root=args.out,
            code_root=args.code_root,
            verifier="scripts/run_research_desk_iteration1.py",
            trial_id="base-retained-20261209",
            trial_class="validation",
            ledger_path=ledger_path,
            registry_path=registry_path,
        )
        _write_new_json(packages_dir / "base-retained-20261209.json", base_result.package)

        if args.spot_run is not None and args.spot_plan is not None:
            spot_plan = read_plan(args.spot_plan)
            spot_result = build_spot_review_package(
                run_dir=args.spot_run,
                plan=spot_plan,
                evidence=args.spot_evidence,
                code_root=args.code_root,
                verifier="scripts/run_research_desk_iteration1.py",
                trial_id="spot-capture-iter1",
                trial_class="validation",
                ledger_path=ledger_path,
                registry_path=registry_path,
            )
            # Stage exact Spot raw files into the shared desk raw/ dir for unified verification.
            raw_dest_dir = args.out / "raw"
            raw_dest_dir.mkdir(parents=True, exist_ok=True)
            for ref in spot_result.package["input_manifest"]["raw_bytes"]:
                src = args.spot_run / ref["path"]
                dst = args.out / ref["path"]
                if not dst.exists():
                    dst.write_bytes(src.read_bytes())
            _write_new_json(packages_dir / "spot-capture-iter1.json", spot_result.package)

        snapshot = desk.load_desk_snapshot(args.out, raw_root=args.out, code_root=args.code_root)
    except (
        ShadowPackageRefused,
        SpotPackageRefused,
        PlanRefused,
        ReplayRefused,
        ExperimentRefused,
        InputManifestRefused,
        ReviewPackageRefused,
        PlanRegistryRefused,
        TrialLedgerRefused,
        desk.ResearchDeskError,
    ) as refused:
        print(f"iteration 1 refused: {refused.category}", file=sys.stderr)
        return REFUSED

    _write_new_json(args.out / "desk_snapshot.json", snapshot)
    print(
        json.dumps(
            {
                "desk_dir": str(args.out),
                "integrity": snapshot["integrity"],
                "snapshot_sha256": snapshot["snapshot_sha256"],
                "trials_total": snapshot["trial_ledger"]["trials_total"],
                "bindings_total": snapshot["plan_registry"]["bindings_total"],
                "packages_summary": snapshot["packages_summary"],
                "gate_status": snapshot["trial_ledger"]["multiple_testing_gate"]["status"],
                "execution_eligible": snapshot["execution_eligible"],
            },
            sort_keys=True,
        )
    )
    if snapshot["integrity"] in ("conflict", "package_refused"):
        return REFUSED
    if snapshot["packages_summary"]["blocked"] > 0 or (
        snapshot["trial_ledger"]["multiple_testing_gate"]["status"] == "not_estimable"
    ):
        return BLOCKED
    return 0


if __name__ == "__main__":
    sys.exit(main())
