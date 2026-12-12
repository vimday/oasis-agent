"""Verify one append-only trial ledger and run the multiple-testing gate. Research only.

Usage:
  python -m scripts.check_trial_ledger --ledger LEDGER.jsonl --out GATE.json
  python -m scripts.check_trial_ledger --ledger LEDGER.jsonl \
      --minimum-independent-holdout-windows N --out GATE.json

The whole chain is re-derived from the retained bytes: every line must already be
canonical, the strict model must accept it unchanged, the sequence and link must continue
the chain, the entry digest must match and no `trial_id` may repeat. The gate then counts
the independent final-holdout windows the ledger declares and compares them with a
pre-registered minimum. An unset minimum stays unset: it is an `OWNER DECISION`, never a
default invented here.

Writes a new file outside the ledger's directory (which holds original evidence) and
never overwrites an existing one. Exit codes: 0 = the ledger verified and the gate
produced a statistic, 2 = refused (the ledger, a record or the arguments), 3 = blocked
(the ledger verified but the gate answered `not_estimable`). While no estimator is
implemented in `trial_ledger`, a requested gate is always blocked: exit 0 is unreachable
for it, and no number is ever printed in its place.
"""

import argparse
import json
import sys
from pathlib import Path

from oasis_agent.models.common import canonical_json
from oasis_agent.research.statistics import StatisticsRefused, read_stats_input
from oasis_agent.research.trial_ledger import (
    ChainRefused,
    TrialLedgerRefused,
    multiple_testing_gate,
    read_ledger,
)

REFUSED = 2
BLOCKED = 3


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument(
        "--minimum-independent-holdout-windows",
        type=int,
        help="pre-registered minimum of independent final-holdout windows; unset is an "
        "OWNER DECISION and stays unset",
    )
    parser.add_argument(
        "--stats-input",
        type=Path,
        default=None,
        help="optional oasis.multiple-testing-stats-input.v1 JSON file for DSR/PBO/cluster CI",
    )
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.out.resolve().is_relative_to(args.ledger.resolve().parent):
        parser.error("--out must be outside the ledger directory (it holds original evidence)")
    try:
        stats_input = None if args.stats_input is None else read_stats_input(args.stats_input)
        document = multiple_testing_gate(
            read_ledger(args.ledger),
            minimum_independent_holdout_windows=args.minimum_independent_holdout_windows,
            stats_input=stats_input,
        )
    except (ChainRefused, TrialLedgerRefused, StatisticsRefused) as refused:
        print(f"trial ledger refused: {refused.category}", file=sys.stderr)
        return REFUSED
    try:
        with args.out.open("xb") as handle:
            handle.write(canonical_json(document) + b"\n")
    except OSError as error:
        print(f"gate report refused: {error.strerror or 'unwritable'}", file=sys.stderr)
        return REFUSED
    print(
        json.dumps(
            {
                "gate_sha256": document["gate_sha256"],
                "status": document["status"],
                "estimators": document["estimators"],
                "reasons": document["reasons"],
                "trials_total": document["trials_total"],
                "independent_final_holdout_windows": document["independent_final_holdout_windows"],
                "execution_eligible": document["execution_eligible"],
            },
            sort_keys=True,
        )
    )
    return BLOCKED if document["status"] == "not_estimable" else 0


if __name__ == "__main__":
    sys.exit(main())
