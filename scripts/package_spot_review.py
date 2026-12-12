"""Package one pre-registered Spot shadow capture into a Research Desk review package.

Usage:
  python -m scripts.package_spot_review --run RUN_DIR --plan PLAN.json \
      --evidence {synthetic,provider_claims,unknown} --out PACKAGE.json
  python -m scripts.package_spot_review --run RUN_DIR --plan PLAN.json \
      --evidence synthetic --trial-id spot-trial-001 \
      --ledger DESK/trial_ledger.jsonl --registry DESK/plan_registry.jsonl \
      --out DESK/packages/spot-trial-001.json

Offline and read-only on RUN_DIR. Never overwrites an existing output package.
Exit codes: 0 = package verified and closed, 2 = refused, 3 = package written but blocked.
"""

import argparse
import json
import sys
from pathlib import Path

from oasis_agent.launch.spot_capture import ReplayRefused
from oasis_agent.launch.spot_experiment import ExperimentRefused
from oasis_agent.launch.spot_plan import PlanRefused, read_plan
from oasis_agent.launch.spot_research_package import (
    SpotPackageRefused,
    build_spot_review_package,
)
from oasis_agent.models.common import canonical_json
from oasis_agent.research.input_manifest import InputManifestRefused
from oasis_agent.research.plan_registry import PlanRegistryRefused
from oasis_agent.research.review_package import ReviewPackageRefused
from oasis_agent.research.trial_ledger import TRIAL_CLASSES, TrialLedgerRefused

REFUSED = 2
BLOCKED = 3


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--session")
    parser.add_argument(
        "--evidence", choices=("synthetic", "provider_claims", "unknown"), required=True
    )
    parser.add_argument(
        "--code-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="repository root holding src/oasis_agent/launch modules",
    )
    parser.add_argument("--trial-id", help="trial id when recording into --ledger / --registry")
    parser.add_argument("--trial-class", choices=TRIAL_CLASSES, default="validation")
    parser.add_argument("--ledger", type=Path, help="optional trial_ledger.jsonl to append to")
    parser.add_argument(
        "--registry", type=Path, help="optional plan_registry.jsonl to bind the plan into"
    )
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    out = args.out.resolve()
    if out.is_relative_to(args.run.resolve()):
        parser.error("--out must be outside --run (it holds original capture evidence)")
    if args.registry is not None and args.ledger is None:
        parser.error("--registry requires --ledger and --trial-id")
    if args.ledger is not None and not args.trial_id:
        parser.error("--ledger requires --trial-id")

    try:
        plan = read_plan(args.plan)
        result = build_spot_review_package(
            run_dir=args.run,
            plan=plan,
            evidence=args.evidence,
            code_root=args.code_root,
            session_id=args.session,
            verifier="scripts/package_spot_review.py",
            trial_id=args.trial_id,
            trial_class=args.trial_class,
            ledger_path=args.ledger,
            registry_path=args.registry,
        )
    except (
        PlanRefused,
        ReplayRefused,
        ExperimentRefused,
        SpotPackageRefused,
        InputManifestRefused,
        ReviewPackageRefused,
        PlanRegistryRefused,
        TrialLedgerRefused,
    ) as refused:
        print(f"spot review package refused: {refused.category}", file=sys.stderr)
        return REFUSED

    try:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("xb") as handle:
            handle.write(canonical_json(result.package) + b"\n")
    except OSError as error:
        print(f"spot review package refused: {error.strerror or 'unwritable'}", file=sys.stderr)
        return REFUSED

    print(
        json.dumps(
            {
                "package_sha256": result.package["package_sha256"],
                "plan_sha256": result.package["plan"]["sha256"],
                "input_manifest_sha256": result.package["input_manifest_sha256"],
                "acceptance_status": result.acceptance["status"],
                "blocking": result.acceptance["blocking"],
                "close_status": result.package["close"]["status"],
                "status": "blocked" if result.blocked else "ok",
                "execution_eligible": result.package["execution_eligible"],
            },
            sort_keys=True,
        )
    )
    return BLOCKED if result.blocked else 0


if __name__ == "__main__":
    sys.exit(main())
