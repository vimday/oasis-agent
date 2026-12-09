"""Re-derive every digest of one review package from its own contents. Research only.

Usage:
  python -m scripts.verify_research_package --package PACKAGE.json --out VERIFICATION.json
  python -m scripts.verify_research_package --package PACKAGE.json \
      --raw-root RAW_DIR --code-root REPO_ROOT --out VERIFICATION.json

The package's own bytes are the only evidence used for the internal checks: the plan,
configuration, dataset and results digests, the input manifest digest and the code
identity digest are recomputed from the documents the package carries, and the package
digest is recomputed over everything but itself. `--raw-root` and `--code-root` add what
the package alone cannot prove: the retained bytes and the module files are re-hashed and
compared with what the package declares.

Writes a new verification record outside the package directory and outside the supplied
roots, and never overwrites an existing file. Exit codes: 0 = every digest re-derived and
the package is closed, 2 = refused (a digest, a claim, a structure or the output path),
3 = blocked (the package is internally consistent but is not closed). An empty reason list
is not a release permit, an edge claim or an execution permit, and it does not establish
that the plan or the dataset existed before the window they describe.
"""

import argparse
import json
import sys
from pathlib import Path

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.research.review_package import (
    INDEPENDENCE,
    INDEPENDENT_TIME_PROOF,
    VERIFICATION_SCHEMA,
    ReviewPackageRefused,
    read_document,
    validate_package,
    verify_review_package,
)

REFUSED = 2
BLOCKED = 3


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--raw-root", type=Path, help="re-hash the retained bytes under this root")
    parser.add_argument("--code-root", type=Path, help="re-hash the code modules under this root")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    directories = {args.package.resolve().parent}
    for root in (args.raw_root, args.code_root):
        if root is not None:
            directories.add(root.resolve())
    if any(args.out.resolve().is_relative_to(directory) for directory in directories):
        parser.error("--out must be outside the package directory and the supplied roots")
    try:
        document = read_document(args.package)
    except ReviewPackageRefused as refused:
        print(f"review package refused: {refused.category}", file=sys.stderr)
        return REFUSED
    reasons = verify_review_package(document, raw_root=args.raw_root, code_root=args.code_root)
    status = "refused"
    if not reasons:
        try:
            package = validate_package(document)
        except ReviewPackageRefused as refused:
            reasons = [refused.category]
        else:
            status = "verified" if package.close.status == "closed" else "blocked"
    record: dict[str, object] = {
        "schema": VERIFICATION_SCHEMA,
        "execution_eligible": False,
        "status": status,
        "reasons": reasons,
        "package_sha256": document.get("package_sha256"),
        "raw_root_supplied": args.raw_root is not None,
        "code_root_supplied": args.code_root is not None,
        "independence": INDEPENDENCE,
        "independent_time_proof": INDEPENDENT_TIME_PROOF,
    }
    record["verification_sha256"] = sha256_hex(canonical_json(record))
    try:
        with args.out.open("xb") as handle:
            handle.write(canonical_json(record) + b"\n")
    except OSError as error:
        print(f"verification record refused: {error.strerror or 'unwritable'}", file=sys.stderr)
        return REFUSED
    print(json.dumps(record, sort_keys=True))
    if status == "refused":
        return REFUSED
    return BLOCKED if status == "blocked" else 0


if __name__ == "__main__":
    sys.exit(main())
