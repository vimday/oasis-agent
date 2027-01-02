"""Deterministic zero-gap pytest shard partitioner and runner for GitHub Actions CI.

Pure standard library implementation: discovers all pytest test files under a root
directory, partitions them deterministically via Longest-Processing-Time-first (LPT)
greedy bin packing weighted by exact integer byte size, verifies exact disjoint
partition invariants before execution, and executes pytest with the selected shard.
"""

import argparse
import asyncio
import hashlib
import json
import os
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

DEFAULT_TESTS_ROOT = Path("tests")
MAX_SHARD_COUNT = 16
REPO_ROOT = Path(__file__).resolve().parents[1]
PARTITION_SCHEMA = "oasis.ci-python-shard-partition.v1"


@dataclass(frozen=True, slots=True)
class ShardSummary:
    """Deterministic summary of a single shard within a verified partition."""

    shard_index: int
    shard_count: int
    shard_file_count: int
    total_file_count: int
    shard_weight_bytes: int
    total_weight_bytes: int
    partition_sha256: str

    def to_dict(self) -> dict[str, int | str]:
        """Serialize the summary into a deterministic JSON-compatible mapping."""
        return {
            "partition_sha256": self.partition_sha256,
            "shard_count": self.shard_count,
            "shard_file_count": self.shard_file_count,
            "shard_index": self.shard_index,
            "shard_weight_bytes": self.shard_weight_bytes,
            "total_file_count": self.total_file_count,
            "total_weight_bytes": self.total_weight_bytes,
        }


def is_pytest_test_filename(name: str) -> bool:
    """Return True if a filename matches pytest's default test_*.py or *_test.py patterns."""
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _validate_positive_int(value: object, *, label: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{label} must be a positive integer, got {value!r}")
    return value


def validate_shard_count(shard_count: int) -> int:
    """Validate that shard_count is an integer within 1..MAX_SHARD_COUNT."""
    count = _validate_positive_int(shard_count, label="shard_count")
    if count > MAX_SHARD_COUNT:
        raise ValueError(f"shard_count must be <= {MAX_SHARD_COUNT}, got {count}")
    return count


def validate_shard_selection(shard_index: int, shard_count: int) -> tuple[int, int]:
    """Validate 1-indexed shard_index against shard_count."""
    count = validate_shard_count(shard_count)
    index = _validate_positive_int(shard_index, label="shard_index")
    if index > count:
        raise ValueError(f"shard_index must be within 1..{count}, got {index}")
    return index, count


def _validate_root_directory(root: Path, *, label: str) -> Path:
    if not isinstance(root, Path):
        raise ValueError(f"{label} must be a Path, got {type(root).__name__}")
    if root.is_symlink():
        raise ValueError(f"{label} must not be a symlink: {root}")
    if not root.exists() or not root.is_dir():
        raise ValueError(f"{label} must be an existing directory: {root}")
    try:
        resolved = root.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"unable to resolve {label}: {root}") from exc
    if not resolved.is_dir():
        raise ValueError(f"{label} resolved path is not a directory: {resolved}")
    return resolved


def _check_no_symlink_components(candidate: Path, *, base: Path) -> None:
    """Reject symlinks at candidate or any intermediate component beneath base."""
    if not candidate.is_relative_to(base):
        return
    relative_parts = candidate.relative_to(base).parts
    cursor = base
    for part in relative_parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError(f"symlink path component refused: {cursor}")


def _validate_regular_file_under_root(
    file_path: Path,
    *,
    root: Path,
    resolved_root: Path,
) -> tuple[Path, str, int]:
    """Validate a test file is a non-symlink regular file strictly inside resolved_root."""
    if not isinstance(file_path, Path):
        raise ValueError(f"test path must be a Path, got {type(file_path).__name__}")
    if not file_path.is_absolute():
        if ".." in file_path.parts:
            raise ValueError(f"path traversal refused in test file: {file_path}")
        raw_candidate = root / file_path
    else:
        raw_candidate = file_path

    if raw_candidate.is_symlink():
        raise ValueError(f"symlink test file refused: {file_path}")
    _check_no_symlink_components(raw_candidate, base=root)
    _check_no_symlink_components(raw_candidate, base=resolved_root)

    try:
        entry_stat = raw_candidate.lstat()
    except OSError as exc:
        raise ValueError(f"test file missing or unreadable: {file_path}") from exc
    if stat.S_ISLNK(entry_stat.st_mode):
        raise ValueError(f"symlink test file refused: {file_path}")
    if not stat.S_ISREG(entry_stat.st_mode):
        raise ValueError(f"test path is not a regular file: {file_path}")

    try:
        resolved = raw_candidate.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"unable to resolve test file: {file_path}") from exc
    if not resolved.is_relative_to(resolved_root):
        raise ValueError(f"test file escapes root {resolved_root}: {file_path}")
    if not resolved.is_file():
        raise ValueError(f"resolved test path is not a regular file: {resolved}")

    size_bytes = entry_stat.st_size
    if type(size_bytes) is not int or size_bytes < 0:
        raise ValueError(f"invalid byte weight for {file_path}: {size_bytes!r}")

    rel_posix = resolved.relative_to(resolved_root).as_posix()
    return resolved, rel_posix, size_bytes


def discover_pytest_files(tests_root: Path) -> tuple[Path, ...]:
    """Discover all pytest test files under tests_root in deterministic POSIX path order.

    Matches pytest's default patterns (``test_*.py`` and ``*_test.py``), skips
    ``__pycache__`` directories, and refuses symlinks or paths escaping ``tests_root``.
    """
    resolved_root = _validate_root_directory(tests_root, label="tests_root")
    discovered: list[tuple[str, Path]] = []

    for dirpath_str, dirnames, filenames in os.walk(resolved_root, topdown=True, followlinks=False):
        current_dir = Path(dirpath_str)
        dirnames.sort()
        filenames.sort()

        kept_dirs: list[str] = []
        for dirname in dirnames:
            sub_path = current_dir / dirname
            if sub_path.is_symlink():
                raise ValueError(f"symlink directory refused under tests_root: {sub_path}")
            if dirname == "__pycache__":
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in filenames:
            file_path = current_dir / filename
            if file_path.is_symlink() and filename.endswith(".py"):
                raise ValueError(f"symlink Python file refused under tests_root: {file_path}")
            if not is_pytest_test_filename(filename):
                continue
            resolved_file, rel_posix, _ = _validate_regular_file_under_root(
                file_path,
                root=resolved_root,
                resolved_root=resolved_root,
            )
            discovered.append((rel_posix, resolved_file))

    if not discovered:
        raise ValueError(f"no pytest test files found under {tests_root}")

    discovered.sort(key=lambda item: item[0])
    return tuple(path for _, path in discovered)


def _inspect_partition_inputs(
    files: Sequence[Path],
    *,
    repo_root: Path,
) -> tuple[Path, list[tuple[str, Path, Path, int]]]:
    """Validate repo_root and every input file, rejecting duplicates, symlinks, and escapes."""
    resolved_repo = _validate_root_directory(repo_root, label="repo_root")
    if not files:
        raise ValueError("cannot partition empty test file sequence")

    seen_rel_paths: set[str] = set()
    entries: list[tuple[str, Path, Path, int]] = []
    for file_path in files:
        resolved_file, rel_posix, size_bytes = _validate_regular_file_under_root(
            file_path,
            root=repo_root,
            resolved_root=resolved_repo,
        )
        if rel_posix in seen_rel_paths:
            raise ValueError(f"duplicate test file in partition input: {rel_posix}")
        seen_rel_paths.add(rel_posix)
        entries.append((rel_posix, file_path, resolved_file, size_bytes))
    return resolved_repo, entries


def _verify_partition_invariants(
    files: Sequence[Path],
    shards: tuple[tuple[Path, ...], ...],
    *,
    shard_count: int,
    expected_rel_paths: set[str],
    resolved_repo: Path,
    repo_root: Path,
) -> None:
    """Explicitly verify exact zero-gap, zero-overlap partition invariants without assert."""
    if len(shards) != shard_count:
        raise ValueError(f"expected {shard_count} shards, got {len(shards)}")
    if len(files) >= shard_count and any(len(shard) == 0 for shard in shards):
        raise ValueError(
            f"every shard must be non-empty when file count ({len(files)}) >= "
            f"shard_count ({shard_count})"
        )

    total_assigned = sum(len(shard) for shard in shards)
    if total_assigned != len(files):
        raise ValueError(
            f"partition file count mismatch: assigned {total_assigned} != input {len(files)}"
        )

    shard_path_sets: list[set[Path]] = []
    shard_rel_sets: list[set[str]] = []
    for shard in shards:
        path_set = set(shard)
        if len(path_set) != len(shard):
            raise ValueError("duplicate file detected within a single shard")
        rel_set: set[str] = set()
        for file_path in shard:
            _, rel_posix, _ = _validate_regular_file_under_root(
                file_path,
                root=repo_root,
                resolved_root=resolved_repo,
            )
            if rel_posix in rel_set:
                raise ValueError(f"duplicate canonical path within shard: {rel_posix}")
            rel_set.add(rel_posix)
        shard_path_sets.append(path_set)
        shard_rel_sets.append(rel_set)

    for left_idx in range(shard_count):
        for right_idx in range(left_idx + 1, shard_count):
            if shard_path_sets[left_idx] & shard_path_sets[right_idx]:
                raise ValueError(
                    f"shards {left_idx + 1} and {right_idx + 1} share overlapping Path entries"
                )
            if shard_rel_sets[left_idx] & shard_rel_sets[right_idx]:
                raise ValueError(
                    f"shards {left_idx + 1} and {right_idx + 1} share overlapping canonical paths"
                )

    union_paths: set[Path] = set().union(*shard_path_sets)
    if union_paths != set(files):
        raise ValueError("partition union does not equal input Path set")

    union_rel_paths: set[str] = set().union(*shard_rel_sets)
    if union_rel_paths != expected_rel_paths:
        raise ValueError("partition canonical path union does not equal input set")


def partition_test_files(
    files: Sequence[Path],
    shard_count: int,
    *,
    repo_root: Path,
) -> tuple[tuple[Path, ...], ...]:
    """Partition test files across shard_count shards via deterministic LPT bin packing.

    Weights are exact integer file sizes in bytes. Items are ordered by descending byte
    size with lexicographic normalized POSIX relative path tie-breaking, and assigned
    greedily to the shard with lowest total byte weight (tie-breaking by fewest assigned
    files, then lowest shard index). Each returned shard is sorted canonically by its
    normalized POSIX relative path.
    """
    count = validate_shard_count(shard_count)
    resolved_repo, entries = _inspect_partition_inputs(files, repo_root=repo_root)

    ordered = sorted(entries, key=lambda item: (-item[3], item[0]))
    shard_loads: list[int] = [0] * count
    buckets: list[list[tuple[str, Path, int]]] = [[] for _ in range(count)]

    for rel_posix, original_path, _, size_bytes in ordered:
        target_idx = min(
            range(count),
            key=lambda idx: (shard_loads[idx], len(buckets[idx]), idx),
        )
        buckets[target_idx].append((rel_posix, original_path, size_bytes))
        shard_loads[target_idx] += size_bytes

    shards = tuple(
        tuple(item[1] for item in sorted(bucket, key=lambda entry: entry[0])) for bucket in buckets
    )
    _verify_partition_invariants(
        files,
        shards,
        shard_count=count,
        expected_rel_paths={entry[0] for entry in entries},
        resolved_repo=resolved_repo,
        repo_root=repo_root,
    )
    return shards


def _canonical_shard_records(
    shards: Sequence[Sequence[Path]],
    *,
    repo_root: Path,
) -> tuple[list[dict[str, object]], int, int]:
    """Build canonical per-shard metadata records and exact integer totals."""
    shard_count = validate_shard_count(len(shards))
    resolved_repo = _validate_root_directory(repo_root, label="repo_root")

    records: list[dict[str, object]] = []
    total_files = 0
    total_weight_bytes = 0
    seen_rel_paths: set[str] = set()

    for idx in range(shard_count):
        shard = shards[idx]
        shard_rel_paths: list[str] = []
        shard_weight_bytes = 0
        for file_path in shard:
            _, rel_posix, size_bytes = _validate_regular_file_under_root(
                file_path,
                root=repo_root,
                resolved_root=resolved_repo,
            )
            if rel_posix in seen_rel_paths:
                raise ValueError(f"duplicate file across shards: {rel_posix}")
            seen_rel_paths.add(rel_posix)
            shard_rel_paths.append(rel_posix)
            shard_weight_bytes += size_bytes

        shard_rel_paths.sort()
        total_files += len(shard_rel_paths)
        total_weight_bytes += shard_weight_bytes
        records.append(
            {
                "file_count": len(shard_rel_paths),
                "files": shard_rel_paths,
                "shard_index": idx + 1,
                "weight_bytes": shard_weight_bytes,
            }
        )

    return records, total_files, total_weight_bytes


def compute_partition_sha256(
    shards: Sequence[Sequence[Path]],
    *,
    repo_root: Path,
) -> str:
    """Compute a deterministic SHA-256 digest over the canonical shard assignment."""
    records, total_files, total_weight_bytes = _canonical_shard_records(shards, repo_root=repo_root)
    payload = {
        "schema": PARTITION_SCHEMA,
        "shard_count": len(shards),
        "shards": records,
        "total_file_count": total_files,
        "total_weight_bytes": total_weight_bytes,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def build_shard_summary(
    shards: Sequence[Sequence[Path]],
    *,
    shard_index: int,
    repo_root: Path,
) -> ShardSummary:
    """Build a verified ShardSummary for a 1-indexed shard within shards."""
    index, count = validate_shard_selection(shard_index, len(shards))
    records, total_files, total_weight_bytes = _canonical_shard_records(shards, repo_root=repo_root)
    payload = {
        "schema": PARTITION_SCHEMA,
        "shard_count": count,
        "shards": records,
        "total_file_count": total_files,
        "total_weight_bytes": total_weight_bytes,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    partition_sha256 = hashlib.sha256(encoded).hexdigest()
    selected = records[index - 1]
    shard_file_count = selected["file_count"]
    shard_weight_bytes = selected["weight_bytes"]
    if type(shard_file_count) is not int or type(shard_weight_bytes) is not int:
        raise ValueError("shard summary metrics must be exact integers")

    return ShardSummary(
        shard_index=index,
        shard_count=count,
        shard_file_count=shard_file_count,
        total_file_count=total_files,
        shard_weight_bytes=shard_weight_bytes,
        total_weight_bytes=total_weight_bytes,
        partition_sha256=partition_sha256,
    )


def verify_all_shards(
    tests_root: Path,
    shard_count: int,
    *,
    repo_root: Path,
    shard_index: int = 1,
) -> dict[str, object]:
    """Verify full zero-gap, zero-overlap, deterministic coverage across 1..shard_count."""
    index, count = validate_shard_selection(shard_index, shard_count)
    discovered = discover_pytest_files(tests_root)
    shards_first = partition_test_files(discovered, count, repo_root=repo_root)
    shards_second = partition_test_files(discovered, count, repo_root=repo_root)
    if shards_first != shards_second:
        raise ValueError("non-deterministic shard partitioning detected")

    summary_first = build_shard_summary(shards_first, shard_index=index, repo_root=repo_root)
    summary_second = build_shard_summary(shards_second, shard_index=index, repo_root=repo_root)
    if summary_first.partition_sha256 != summary_second.partition_sha256:
        raise ValueError("non-deterministic partition_sha256 detected")

    shard_details: list[dict[str, int]] = []
    sum_files = 0
    sum_weight = 0
    for idx in range(1, count + 1):
        shard_summary = build_shard_summary(shards_first, shard_index=idx, repo_root=repo_root)
        if shard_summary.partition_sha256 != summary_first.partition_sha256:
            raise ValueError(f"partition_sha256 diverged on shard {idx}")
        sum_files += shard_summary.shard_file_count
        sum_weight += shard_summary.shard_weight_bytes
        shard_details.append(
            {
                "shard_file_count": shard_summary.shard_file_count,
                "shard_index": idx,
                "shard_weight_bytes": shard_summary.shard_weight_bytes,
            }
        )

    if sum_files != len(discovered) or sum_files != summary_first.total_file_count:
        raise ValueError(
            f"verified shard file sum ({sum_files}) != discovered count ({len(discovered)})"
        )
    if sum_weight != summary_first.total_weight_bytes:
        raise ValueError(
            f"verified shard weight sum ({sum_weight}) != "
            f"total ({summary_first.total_weight_bytes})"
        )

    report: dict[str, object] = dict(summary_first.to_dict())
    report["shards"] = shard_details
    report["verified_all_shards"] = True
    return report


def build_pytest_command(
    shard_files: Sequence[Path],
    *,
    repo_root: Path,
    extra_args: Sequence[str] = (),
    python_executable: str | None = None,
) -> tuple[str, ...]:
    """Build the pinned pytest argument vector for a non-empty shard."""
    if not shard_files:
        raise ValueError("cannot build pytest command for an empty shard")
    resolved_repo = _validate_root_directory(repo_root, label="repo_root")
    executable = sys.executable if python_executable is None else python_executable
    if not isinstance(executable, str) or not executable or "\0" in executable:
        raise ValueError("invalid Python executable path")

    rel_targets: list[str] = []
    for file_path in shard_files:
        _, rel_posix, _ = _validate_regular_file_under_root(
            file_path,
            root=repo_root,
            resolved_root=resolved_repo,
        )
        rel_targets.append(rel_posix)

    validated_extra: list[str] = []
    for arg in extra_args:
        if not isinstance(arg, str) or "\0" in arg:
            raise ValueError("invalid extra pytest argument")
        validated_extra.append(arg)

    return (executable, "-m", "pytest", *rel_targets, *validated_extra)


async def _run_command_async(command: tuple[str, ...], *, cwd: Path | None) -> int:
    process = await asyncio.create_subprocess_exec(*command, cwd=cwd)
    try:
        return await process.wait()
    except BaseException:
        if process.returncode is None:
            process.terminate()
            await process.wait()
        raise


def run_pytest_command(command: Sequence[str], *, cwd: Path | None = None) -> int:
    """Execute a validated pytest argument vector without a shell and return its exit code."""
    if isinstance(command, str) or len(command) < 4:
        raise ValueError("pytest command must include executable, -m, pytest, and target files")
    validated: list[str] = []
    for item in command:
        if not isinstance(item, str) or not item or "\0" in item:
            raise ValueError("invalid argument in pytest command vector")
        validated.append(item)
    if validated[1] != "-m" or validated[2] != "pytest":
        raise ValueError("command must invoke `-m pytest`")
    return asyncio.run(_run_command_async(tuple(validated), cwd=cwd))


def _resolve_roots(tests_root_arg: Path, repo_root_arg: Path | None) -> tuple[Path, Path]:
    """Resolve effective (repo_root, tests_root) while refusing symlink roots."""
    if repo_root_arg is not None:
        resolved_repo = _validate_root_directory(repo_root_arg, label="repo_root")
        effective_tests = (
            tests_root_arg if tests_root_arg.is_absolute() else (resolved_repo / tests_root_arg)
        )
        if effective_tests.is_symlink():
            raise ValueError(f"tests_root must not be a symlink: {effective_tests}")
        resolved_tests = _validate_root_directory(effective_tests, label="tests_root")
        if not resolved_tests.is_relative_to(resolved_repo):
            raise ValueError(f"tests_root {resolved_tests} escapes repo_root {resolved_repo}")
        return resolved_repo, resolved_tests

    if tests_root_arg.is_absolute():
        if tests_root_arg.is_symlink():
            raise ValueError(f"tests_root must not be a symlink: {tests_root_arg}")
        resolved_tests = _validate_root_directory(tests_root_arg, label="tests_root")
        if resolved_tests.is_relative_to(REPO_ROOT):
            return REPO_ROOT, resolved_tests
        return resolved_tests.parent, resolved_tests

    if ".." in tests_root_arg.parts:
        raise ValueError(f"path traversal refused in tests_root: {tests_root_arg}")

    cwd = Path.cwd()
    cwd_candidate = cwd / tests_root_arg
    if cwd_candidate.is_symlink():
        raise ValueError(f"tests_root must not be a symlink: {cwd_candidate}")
    if cwd_candidate.exists():
        resolved_repo = _validate_root_directory(cwd, label="repo_root")
        resolved_tests = _validate_root_directory(cwd_candidate, label="tests_root")
        if not resolved_tests.is_relative_to(resolved_repo):
            raise ValueError(f"tests_root {resolved_tests} escapes repo_root {resolved_repo}")
        return resolved_repo, resolved_tests

    repo_candidate = REPO_ROOT / tests_root_arg
    if repo_candidate.is_symlink():
        raise ValueError(f"tests_root must not be a symlink: {repo_candidate}")
    resolved_tests = _validate_root_directory(repo_candidate, label="tests_root")
    if not resolved_tests.is_relative_to(REPO_ROOT):
        raise ValueError(f"tests_root {resolved_tests} escapes repo_root {REPO_ROOT}")
    return REPO_ROOT, resolved_tests


def parse_cli_args(
    argv: Sequence[str] | None = None,
) -> tuple[argparse.Namespace, tuple[str, ...]]:
    """Parse CLI flags, passing all arguments after `--` verbatim to pytest."""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if "--" in raw_args:
        split_idx = raw_args.index("--")
        cli_tokens = raw_args[:split_idx]
        extra_args = tuple(raw_args[split_idx + 1 :])
    else:
        cli_tokens = raw_args
        extra_args = ()

    parser = argparse.ArgumentParser(
        description=(
            "Deterministically partition pytest files by exact byte size and run one CI shard."
        )
    )
    parser.add_argument(
        "--shard-index",
        type=int,
        required=True,
        help="1-indexed shard number (1..shard-count).",
    )
    parser.add_argument(
        "--shard-count",
        type=int,
        required=True,
        help=f"Total number of shards (1..{MAX_SHARD_COUNT}).",
    )
    parser.add_argument(
        "--tests-root",
        type=Path,
        default=DEFAULT_TESTS_ROOT,
        help="Root directory containing pytest files (default: tests).",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root for relative POSIX path normalization.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print deterministic partition summary JSON and exit 0 without running pytest.",
    )
    parser.add_argument(
        "--verify-all-shards",
        action="store_true",
        help="Verify exact zero-gap partition coverage across 1..shard-count and exit 0.",
    )
    return parser.parse_args(cli_tokens), extra_args


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for deterministic CI pytest sharding."""
    args, extra_args = parse_cli_args(argv)
    try:
        shard_index, shard_count = validate_shard_selection(args.shard_index, args.shard_count)
        repo_root, tests_root = _resolve_roots(args.tests_root, args.repo_root)

        if args.verify_all_shards:
            report = verify_all_shards(
                tests_root,
                shard_count,
                repo_root=repo_root,
                shard_index=shard_index,
            )
            print(json.dumps(report, sort_keys=True), flush=True)
            return 0

        discovered = discover_pytest_files(tests_root)
        shards = partition_test_files(discovered, shard_count, repo_root=repo_root)
        summary = build_shard_summary(shards, shard_index=shard_index, repo_root=repo_root)
        print(json.dumps(summary.to_dict(), sort_keys=True), flush=True)

        if args.dry_run:
            return 0

        selected_shard = shards[shard_index - 1]
        if not selected_shard:
            return 0

        command = build_pytest_command(
            selected_shard,
            repo_root=repo_root,
            extra_args=extra_args,
        )
        return run_pytest_command(command, cwd=repo_root)
    except (ValueError, OSError) as exc:
        print(f"ci-python-shard error: {exc}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
