"""Bind one canonical research plan to one trial id in a plan registry. Research only.

Usage:
  python -m scripts.bind_research_plan --registry REGISTRY.jsonl --plan PLAN.json \
      --trial-id TRIAL_ID
  python -m scripts.bind_research_plan --registry REGISTRY.jsonl --plan PLAN.json --check-only

The plan digest and schema id are derived directly from the plan file's canonical JSON bytes
(exact integers only; floats refuse). A plan digest bound to a trial can never be bound again,
and a trial id can never carry two plans. Exit codes: 0 = bound (or verified in --check-only),
2 = refused. Nothing here selects a trade or permits execution (`execution_eligible: false`).
"""

import argparse
import json
import sys
from pathlib import Path

from oasis_agent.research.plan_registry import (
    PlanRegistryRefused,
    bind_plan,
    planned_trial,
    validate_binding,
)
from oasis_agent.research.review_package import (
    ReviewPackageRefused,
    document_binding,
    read_document,
)

REFUSED = 2


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument(
        "--trial-id", help="trial id to bind this plan to (required unless --check-only)"
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="read-only check: verify the plan is bound in the registry without writing",
    )
    args = parser.parse_args()
    if args.check_only and args.trial_id is not None:
        parser.error("--check-only cannot be combined with --trial-id")
    if not args.check_only and not args.trial_id:
        parser.error("--trial-id is required unless --check-only is set")
    try:
        bound = document_binding(read_document(args.plan))
        if args.check_only:
            entry = planned_trial(args.registry, bound.sha256)
            if entry.plan_schema_id != bound.schema_id:
                raise PlanRegistryRefused("plan_schema_mismatch")
        else:
            entry = bind_plan(
                args.registry,
                validate_binding(
                    {
                        "plan_sha256": bound.sha256,
                        "plan_schema_id": bound.schema_id,
                        "trial_id": args.trial_id,
                    }
                ),
            )
    except (ReviewPackageRefused, PlanRegistryRefused) as refused:
        print(f"plan binding refused: {refused.category}", file=sys.stderr)
        return REFUSED
    print(
        json.dumps(
            {
                "action": "checked" if args.check_only else "bound",
                "sequence": entry.sequence,
                "trial_id": entry.trial_id,
                "plan_schema_id": entry.plan_schema_id,
                "plan_sha256": entry.plan_sha256,
                "entry_sha256": entry.entry_sha256,
                "execution_eligible": entry.execution_eligible,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
