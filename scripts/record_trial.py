"""Append one verified trial record to a trial ledger (and optional plan registry). Research only.

Usage:
  python -m scripts.record_trial --ledger LEDGER.jsonl --registry REGISTRY.jsonl \
      --trial-id TRIAL_ID --plan PLAN.json --data DATA.json --config CONFIG.json \
      --trial-class validation --outcome completed \
      --sample-unit cycles --sample-denominator 14 --independent-windows 1 \
      --unresolved-samples 0 --correction-method none \
      --correction-reason "single fixed comparator"

Digests for plan, dataset and parameters are derived from canonical JSON bytes of the supplied
documents (exact integers only). When --registry is passed, the plan is bound before the ledger
entry is written, and any duplicate plan digest or trial id refuses. Always records
`edge_claim: "not_supported"` and `execution_eligible: false`. Exit codes: 0 = recorded,
2 = refused.
"""

import argparse
import json
import sys
from pathlib import Path

from oasis_agent.research.desk import record_trial_with_plan
from oasis_agent.research.plan_registry import PlanRegistryRefused
from oasis_agent.research.review_package import (
    ReviewPackageRefused,
    document_binding,
    read_document,
)
from oasis_agent.research.trial_ledger import (
    TRIAL_CLASSES,
    TrialLedgerRefused,
    validate_record,
)

REFUSED = 2


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument(
        "--registry",
        type=Path,
        help="optional cross-experiment plan registry to bind the plan atomically first",
    )
    parser.add_argument("--trial-id", required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--trial-class", choices=TRIAL_CLASSES, required=True)
    parser.add_argument(
        "--outcome",
        choices=("not_evaluated", "completed", "blocked", "inconclusive", "discarded"),
        required=True,
    )
    parser.add_argument("--sample-unit", required=True)
    parser.add_argument("--sample-denominator", type=int, required=True)
    parser.add_argument("--independent-windows", type=int, required=True)
    parser.add_argument("--unresolved-samples", type=int, required=True)
    parser.add_argument(
        "--correction-method",
        choices=("none", "bonferroni", "holm", "benjamini_hochberg"),
        required=True,
    )
    parser.add_argument("--correction-reason", required=True)
    args = parser.parse_args()
    try:
        plan_binding = document_binding(read_document(args.plan))
        data_binding = document_binding(read_document(args.data))
        config_binding = document_binding(read_document(args.config))
        record = validate_record(
            {
                "trial_id": args.trial_id,
                "plan_sha256": plan_binding.sha256,
                "dataset_sha256": data_binding.sha256,
                "trial_class": args.trial_class,
                "outcome": args.outcome,
                "parameters_sha256": config_binding.sha256,
                "denominators": {
                    "sample_unit": args.sample_unit,
                    "sample_denominator": args.sample_denominator,
                    "independent_windows": args.independent_windows,
                    "unresolved_samples": args.unresolved_samples,
                },
                "edge_claim": "not_supported",
                "correction": {
                    "method": args.correction_method,
                    "reason": args.correction_reason,
                },
            }
        )
        registry_entry, ledger_entry = record_trial_with_plan(
            ledger_path=args.ledger,
            registry_path=args.registry,
            record=record,
            plan_schema_id=plan_binding.schema_id if args.registry is not None else None,
        )
    except (ReviewPackageRefused, PlanRegistryRefused, TrialLedgerRefused) as refused:
        print(f"trial record refused: {refused.category}", file=sys.stderr)
        return REFUSED
    print(
        json.dumps(
            {
                "trial_id": ledger_entry.trial_id,
                "ledger_sequence": ledger_entry.sequence,
                "ledger_entry_sha256": ledger_entry.entry_sha256,
                "registry_sequence": None if registry_entry is None else registry_entry.sequence,
                "registry_entry_sha256": (
                    None if registry_entry is None else registry_entry.entry_sha256
                ),
                "plan_sha256": ledger_entry.plan_sha256,
                "edge_claim": ledger_entry.edge_claim,
                "execution_eligible": ledger_entry.execution_eligible,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
