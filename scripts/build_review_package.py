"""Assemble one review package from retained research artifacts. Research only.

Usage:
  python -m scripts.build_review_package --plan PLAN.json --input-manifest MANIFEST.json \
      --config CONFIG.json --data DATA.json --results RESULTS.json \
      --code src/oasis_agent/research/review_package.py=src/oasis_agent/research/review_package.py \
      --verifier "scripts/verify_research_package.py" --verification-scope "package digests" \
      --check digests --verdict consistent \
      --close-status closed --close-recovery recompute_from_retained_bytes \
      --close-reason "every input is retained" --out PACKAGE.json

Every digest in the package is derived here from the bytes that were read; none is copied
from an argument. The input manifest is validated as a whole, the plan, configuration,
dataset and results documents must be canonical JSON with exact integers only, and the
code identity hashes the module files named by `--code NAME=PATH` (NAME is the module path
relative to the code root a verifier will use).

Writes a new file outside the directories that hold the inputs and the code, and never
overwrites an existing one. Exit codes: 0 = the package is closed and its verification
record is consistent, 2 = refused (an input, an argument or the output path), 3 = blocked
(the package was written but is not closed, or its verification record refuses it).
"""

import argparse
import json
import sys
from pathlib import Path

from oasis_agent.models.common import canonical_json
from oasis_agent.research.input_manifest import InputManifestRefused, read_manifest
from oasis_agent.research.review_package import (
    DOCUMENT_FILE_LIMIT,
    INDEPENDENCE,
    INDEPENDENT_TIME_PROOF,
    CloseSemantics,
    ReviewPackageRefused,
    VerificationRecord,
    build_review_package,
    code_identity,
    document_binding,
    read_document,
)

REFUSED = 2
BLOCKED = 3


def _code_pair(value: str) -> tuple[str, Path]:
    name, separator, path = value.partition("=")
    if not separator or not name or not path:
        raise argparse.ArgumentTypeError("--code takes NAME=PATH")
    return name, Path(path)


def _read_module(path: Path) -> bytes:
    try:
        with path.open("rb") as handle:
            raw = handle.read(DOCUMENT_FILE_LIMIT + 1)
    except OSError as error:
        raise ReviewPackageRefused("code_module_unreadable") from error
    if len(raw) > DOCUMENT_FILE_LIMIT:
        raise ReviewPackageRefused("code_module_too_large")
    return raw


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--input-manifest", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument(
        "--code",
        action="append",
        type=_code_pair,
        required=True,
        metavar="NAME=PATH",
        help="module path relative to the code root, and the file whose bytes it names",
    )
    parser.add_argument("--verifier", required=True)
    parser.add_argument("--verification-scope", required=True)
    parser.add_argument("--check", action="append", required=True)
    parser.add_argument("--verdict", choices=("consistent", "refused"), required=True)
    parser.add_argument("--reason", action="append", default=[])
    parser.add_argument(
        "--close-status", choices=("closed", "open_prefix", "unresolved"), required=True
    )
    parser.add_argument(
        "--close-recovery",
        choices=("recompute_from_retained_bytes", "unresolved_no_recovery"),
        required=True,
    )
    parser.add_argument("--close-reason", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    inputs = [args.plan, args.input_manifest, args.config, args.data, args.results]
    directories = {path.resolve().parent for path in inputs}
    directories |= {path.resolve().parent for _, path in args.code}
    out = args.out.resolve()
    if any(out.is_relative_to(directory) for directory in directories):
        parser.error("--out must be outside the directories that hold the inputs and the code")
    try:
        modules: dict[str, bytes] = {}
        for name, path in args.code:
            if name in modules:
                raise ReviewPackageRefused("code_module_repeated")
            modules[name] = _read_module(path)
        package = build_review_package(
            plan=document_binding(read_document(args.plan)),
            input_manifest=read_manifest(args.input_manifest),
            code=code_identity(modules),
            config=document_binding(read_document(args.config)),
            data=document_binding(read_document(args.data)),
            results=document_binding(read_document(args.results)),
            verification=VerificationRecord(
                scope=args.verification_scope,
                verifier=args.verifier,
                checks=list(args.check),
                verdict=args.verdict,
                reasons=list(args.reason),
                independence=INDEPENDENCE,
                independent_time_proof=INDEPENDENT_TIME_PROOF,
            ),
            close=CloseSemantics(
                status=args.close_status,
                recovery=args.close_recovery,
                reason=args.close_reason,
            ),
        )
    except (InputManifestRefused, ReviewPackageRefused) as refused:
        print(f"review package refused: {refused.category}", file=sys.stderr)
        return REFUSED
    try:
        with args.out.open("xb") as handle:
            handle.write(canonical_json(package) + b"\n")
    except OSError as error:
        print(f"review package refused: {error.strerror or 'unwritable'}", file=sys.stderr)
        return REFUSED
    blocked = args.verdict != "consistent" or args.close_status != "closed"
    print(
        json.dumps(
            {
                "package_sha256": package["package_sha256"],
                "input_manifest_sha256": package["input_manifest_sha256"],
                "code_sha256": package["code_sha256"],
                "close_status": package["close"]["status"],
                "verdict": package["verification"]["verdict"],
                "status": "blocked" if blocked else "ok",
                "execution_eligible": package["execution_eligible"],
            },
            sort_keys=True,
        )
    )
    return BLOCKED if blocked else 0


if __name__ == "__main__":
    sys.exit(main())
