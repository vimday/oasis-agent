#!/usr/bin/env python3
"""Offline read-only CLI for multi-run Rocket Pool rETH burn campaign attribution.

Zero network calls, zero RPC requests, zero private keys, zero signing or broadcast authority.
Scans all completed run subdirectories under ``<campaign-dir>/runs/*/panel.json`` (with verified
retained ``runs/*/rpc/`` receipt logs), delegates per-run receipt verification and decoding to
``scripts.analyze_reth_wsteth_hops.analyze_panel``, binds exact per-receipt ``base_fee_wei`` and
``priority_fee_wei`` from each run's ``panel["receipts"]``, deduplicates transactions fail-closed
across runs, and emits pure-integer stratified attribution matrices (including true block
``base_fee_wei`` regimes, per-route bidding channel split, and per-route ``gas_used`` quantiles)
sealed with canonical ``report_sha256`` (``schema: "oasis.reth-campaign-attribution.v1"``).

Every output carries locked non-authority flags:
``execution_eligible: false``, ``release_permitted: false``,
``promotion_evaluated: false``, ``counts_toward_direct_5bps_gate: false``.
"""

import argparse
import json
import os
import re
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, NoReturn

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.analyze_reth_wsteth_hops import analyze_panel

CAMPAIGN_ATTRIBUTION_SCHEMA: Final[str] = "oasis.reth-campaign-attribution.v1"
CHAIN_ID: Final[int] = 1
BPS_SCALE: Final[int] = 10_000
TOP_BURNERS_LIMIT: Final[int] = 10
MAX_DOCUMENT_BYTES: Final[int] = 64 * 1024 * 1024

ROUTE_CLASSES: Final[tuple[str, ...]] = (
    "inventory_only",
    "direct_eth_reth",
    "wsteth_two_hop",
    "other_multi_venue",
    "unverified_conservation",
)
_ROUTE_CLASS_SET: Final[frozenset[str]] = frozenset(ROUTE_CLASSES)

# Half-open [min_wei, max_wei_exclusive) effective gas price regimes in wei.
BASE_FEE_REGIME_BUCKETS: Final[tuple[tuple[str, int, int | None], ...]] = (
    ("lt_0_1_gwei", 0, 100_000_000),
    ("0_1_to_0_3_gwei", 100_000_000, 300_000_000),
    ("0_3_to_0_6_gwei", 300_000_000, 600_000_000),
    ("0_6_to_1_5_gwei", 600_000_000, 1_500_000_000),
    ("gte_1_5_gwei", 1_500_000_000, None),
)

# Half-open [min_wei, max_wei_exclusive) burn sizes in rETH wei.
BURN_SIZE_BUCKETS: Final[tuple[tuple[str, int, int | None], ...]] = (
    ("lt_0_05_reth", 0, 50_000_000_000_000_000),
    ("0_05_to_0_2_reth", 50_000_000_000_000_000, 200_000_000_000_000_000),
    ("0_2_to_1_0_reth", 200_000_000_000_000_000, 1_000_000_000_000_000_000),
    ("gte_1_0_reth", 1_000_000_000_000_000_000, None),
)

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{64}$")
_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{40}$")
_POOL_ID_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{8,64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "chain_id",
        "requests_used",
        "campaign_dir",
        "runs_scanned",
        "raw_logs_verified_runs",
        "from_block",
        "to_block",
        "run_digests",
        "summary",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "report_sha256",
    }
)
_RUN_DIGEST_KEYS: Final[frozenset[str]] = frozenset(
    {
        "run_id",
        "panel_file_sha256",
        "panel_sha256",
        "receipts_count",
        "raw_receipt_logs_available",
    }
)
_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "unique_receipts",
        "conservation_verified_count",
        "route_class_counts",
        "route_class_share_bps",
        "route_class_shares",
        "route_class_reth_burned_wei",
        "total_reth_burned_wei",
        "total_eth_redeemed_wei",
        "direct_pool_counts",
        "wsteth_pool_pair_counts",
        "base_fee_regime_matrix",
        "burn_size_matrix",
        "unknown_burn_size_count",
        "top_burners",
    }
)
_OPTIONAL_WAVE35_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "true_base_fee_regime_matrix",
        "unknown_base_fee_count",
        "bidding_channel_matrix",
        "gas_used_by_route_class",
    }
)
_ALL_SUMMARY_KEYS: Final[frozenset[str]] = _SUMMARY_KEYS | _OPTIONAL_WAVE35_SUMMARY_KEYS
_BUCKET_KEYS: Final[frozenset[str]] = frozenset(
    {
        "min_wei",
        "max_wei_exclusive",
        "total_receipts",
        "route_class_counts",
        "route_class_share_bps",
        "total_reth_burned_wei",
    }
)
_BIDDING_CHANNEL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "known_priority_fee_count",
        "unknown_priority_fee_count",
        "zero_priority_fee_count",
        "positive_priority_fee_count",
        "zero_priority_share_bps",
        "priority_fee_paid_sum_wei",
        "median_priority_fee_wei",
    }
)
_GAS_QUANTILE_KEYS: Final[frozenset[str]] = frozenset({"n", "min", "p25", "median", "p75", "max"})
_SHARE_KEYS: Final[frozenset[str]] = frozenset({"numerator", "denominator", "share_bps"})
_TOP_BURNER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "address",
        "receipt_count",
        "share_bps",
        "total_reth_burned_wei",
        "route_class_counts",
    }
)


def _authority_flags() -> dict[str, bool]:
    return {
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


# ---------------------------------------------------------------------------
# Strict JSON, zero-float & safe filesystem helpers
# ---------------------------------------------------------------------------


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON field: {key!r}")
        result[key] = value
    return result


def _reject_number(_: str) -> NoReturn:
    raise ValueError("nonstandard or floating-point JSON number")


def strict_json_loads(raw: bytes) -> object:
    """Parse UTF-8 JSON while rejecting duplicate keys, floats, and NaN/Infinity."""
    try:
        return json.loads(
            raw,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_number,
            parse_float=_reject_number,
        )
    except UnicodeDecodeError as exc:
        raise ValueError(f"invalid UTF-8 JSON: {type(exc).__name__}") from exc


def _contains_float(value: object) -> bool:
    if isinstance(value, float):
        return True
    if isinstance(value, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(_contains_float(item) for item in value)
    return False


def _reject_floats(value: object, label: str = "$") -> None:
    if isinstance(value, float):
        raise ValueError(f"float leaked into {label}")
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, float):
                raise ValueError(f"float key leaked into {label}")
            _reject_floats(item, f"{label}.{key}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _reject_floats(item, f"{label}[{idx}]")


def _is_macos_system_alias(part: Path) -> bool:
    return (
        sys.platform == "darwin"
        and part.parent == Path("/")
        and part.name in {"var", "tmp"}
        and part.resolve() == Path("/private") / part.name
    )


def _reject_symlink_ancestors(path: Path, label: str) -> None:
    for part in (path, *path.absolute().parents):
        if part.is_symlink() and not _is_macos_system_alias(part):
            raise ValueError(f"refusing symlink component in {label}: {part}")


def _read_bounded_file(path: Path, label: str, limit: int = MAX_DOCUMENT_BYTES) -> bytes:
    _reject_symlink_ancestors(path, label)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} not found or not a regular file: {path}")
    if path.stat().st_size > limit:
        raise ValueError(f"{label} exceeds bounded byte limit ({limit} bytes)")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{label} exceeds bounded byte limit ({limit} bytes)")
    return data


def write_exclusive_canonical_json(out_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write canonical JSON (0644) to a new path; refuse symlinks and overwrites."""
    _reject_floats(payload, "report")
    _reject_symlink_ancestors(out_path, "--out")
    if out_path.is_symlink() or out_path.exists():
        raise FileExistsError(f"refusing to overwrite existing path or symlink: {out_path}")
    parent = out_path.parent
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_ancestors(parent, "--out parent")
    if not parent.is_dir():
        raise ValueError(f"--out parent is not a directory: {parent}")

    encoded = canonical_json(payload)
    with tempfile.NamedTemporaryFile(
        dir=parent, prefix=".tmp-campaign-attr-", suffix=".json"
    ) as staged:
        staged.write(encoded)
        staged.flush()
        os.fchmod(staged.fileno(), 0o644)
        os.fsync(staged.fileno())
        os.link(staged.name, out_path)


# ---------------------------------------------------------------------------
# Strict field parsers & pure-integer math helpers
# ---------------------------------------------------------------------------


def _require_strict_int(value: object, label: str, *, low: int = 0) -> int:
    if type(value) is not int:
        raise ValueError(f"{label} must be a strict int, got {type(value).__name__}")
    if value < low:
        raise ValueError(f"{label} must be >= {low}, got {value}")
    return value


def _require_bool(value: object, label: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{label} must be a strict bool, got {type(value).__name__}")
    return value


def _require_sha256(value: object, label: str) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 64-character lowercase hex SHA-256")
    return value


def _require_hash32(value: object, label: str) -> str:
    if type(value) is not str or _HASH32_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 32-byte 0x-prefixed hex string")
    return value.lower()


def _require_address(value: object, label: str) -> str:
    if type(value) is not str or _ADDR_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 20-byte 0x-prefixed hex address")
    return value.lower()


def _parse_optional_pool_id(value: object, label: str) -> str | None:
    if value is None:
        return None
    if type(value) is not str or _POOL_ID_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be None or a 0x-prefixed hex pool identifier")
    return value.lower()


def _parse_nonneg_int_or_decimal(value: object, label: str) -> int:
    if type(value) is int:
        if value < 0:
            raise ValueError(f"{label} must be >= 0, got {value}")
        return value
    if type(value) is str:
        if _NONNEG_DEC_RE.fullmatch(value) is None:
            raise ValueError(f"{label} must be a canonical non-negative decimal string")
        return int(value, 10)
    raise ValueError(f"{label} must be a non-negative int or decimal string")


def _parse_optional_nonneg_int_or_decimal(value: object, label: str) -> int | None:
    if value is None:
        return None
    return _parse_nonneg_int_or_decimal(value, label)


def _share_bps(count: int, total: int) -> int:
    if total == 0:
        return 0
    return (count * BPS_SCALE) // total


def _reduced_share(count: int, total: int) -> dict[str, int]:
    if total == 0:
        return {"numerator": 0, "denominator": 1, "share_bps": 0}
    ratio = Fraction(count, total)
    return {
        "numerator": ratio.numerator,
        "denominator": ratio.denominator,
        "share_bps": (count * BPS_SCALE) // total,
    }


def _classify_bucket(value: int, buckets: Sequence[tuple[str, int, int | None]]) -> str:
    for name, min_wei, max_wei_exclusive in buckets:
        if value >= min_wei and (max_wei_exclusive is None or value < max_wei_exclusive):
            return name
    raise ValueError(f"value {value} did not match any configured bucket")


def _nearest_rank(sorted_values: Sequence[int], percentile: int) -> int:
    """Exact integer nearest-rank percentile: ``sorted[ceil(p * n / 100) - 1]``."""
    rank = max(1, -(-(percentile * len(sorted_values)) // 100))
    return sorted_values[rank - 1]


def _integer_quantiles(values: Sequence[int]) -> dict[str, int | None]:
    """Return exact integer nearest-rank quantile stats (zero floats)."""
    ordered = sorted(values)
    if not ordered:
        return {
            "n": 0,
            "min": None,
            "p25": None,
            "median": None,
            "p75": None,
            "max": None,
        }
    return {
        "n": len(ordered),
        "min": ordered[0],
        "p25": _nearest_rank(ordered, 25),
        "median": _nearest_rank(ordered, 50),
        "p75": _nearest_rank(ordered, 75),
        "max": ordered[-1],
    }


# ---------------------------------------------------------------------------
# Normalized attribution record & cross-run deduplication
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _PanelReceiptFee:
    """Fail-closed per-receipt fee decomposition extracted from ``panel["receipts"]``."""

    effective_gas_price_wei: int
    gas_used: int
    base_fee_wei: int | None
    priority_fee_wei: int | None


@dataclass(frozen=True, slots=True)
class _NormalizedReceipt:
    """Strictly typed, immutable subset of one verified receipt attribution row."""

    tx_hash: str
    block_number: int
    tx_index: int
    route_class: str
    reth_burned_wei: int | None
    eth_redeemed_wei: int | None
    effective_gas_price_wei: int
    gas_used: int
    conservation_verified: bool
    burner: str | None
    from_address: str
    leg1_pool_id: str | None
    leg2_pool_id: str | None
    base_fee_wei: int | None = None
    priority_fee_wei: int | None = None

    def critical_signature(self) -> tuple[object, ...]:
        """Tuple of critical cross-run fields that must agree identically per tx_hash."""
        return (
            self.block_number,
            self.route_class,
            self.reth_burned_wei,
            self.eth_redeemed_wei,
            self.effective_gas_price_wei,
            self.gas_used,
            self.conservation_verified,
            self.burner,
            self.from_address,
            self.leg1_pool_id,
            self.leg2_pool_id,
            self.base_fee_wei,
            self.priority_fee_wei,
        )

    def burner_address(self) -> str:
        return self.burner if self.burner is not None else self.from_address


_CRITICAL_FIELD_NAMES: Final[tuple[str, ...]] = (
    "block_number",
    "route_class",
    "reth_burned_wei",
    "eth_redeemed_wei",
    "effective_gas_price_wei",
    "gas_used",
    "conservation_verified",
    "burner",
    "from_address",
    "leg1_pool_id",
    "leg2_pool_id",
    "base_fee_wei",
    "priority_fee_wei",
)


def _extract_panel_receipt_fees(
    raw_panel: Mapping[str, Any], label: str
) -> dict[str, _PanelReceiptFee] | None:
    """Index ``panel["receipts"]`` by lowercase ``tx_hash`` with fail-closed fee checks."""
    if "receipts" not in raw_panel:
        return None
    raw_receipts = raw_panel["receipts"]
    if not isinstance(raw_receipts, list):
        raise ValueError(f"{label}.receipts must be a list")

    indexed: dict[str, _PanelReceiptFee] = {}
    for idx, item in enumerate(raw_receipts):
        item_label = f"{label}.receipts[{idx}]"
        if not isinstance(item, Mapping):
            raise ValueError(f"{item_label} must be a mapping")
        tx_hash = _require_hash32(item.get("tx_hash"), f"{item_label}.tx_hash")
        if tx_hash in indexed:
            raise ValueError(f"{item_label} duplicates tx_hash {tx_hash}")

        effective_gas_price_wei = _parse_nonneg_int_or_decimal(
            item.get("effective_gas_price_wei"), f"{item_label}.effective_gas_price_wei"
        )
        gas_used = _require_strict_int(item.get("gas_used"), f"{item_label}.gas_used")
        raw_base_fee = _parse_optional_nonneg_int_or_decimal(
            item.get("base_fee_wei"), f"{item_label}.base_fee_wei"
        )
        raw_priority_fee = _parse_optional_nonneg_int_or_decimal(
            item.get("priority_fee_wei"), f"{item_label}.priority_fee_wei"
        )

        if raw_base_fee is None:
            if raw_priority_fee is not None and raw_priority_fee > effective_gas_price_wei:
                raise ValueError(
                    f"{item_label}.priority_fee_wei ({raw_priority_fee}) exceeds "
                    f"effective_gas_price_wei ({effective_gas_price_wei})"
                )
            base_fee_wei: int | None = None
            priority_fee_wei: int | None = None
        elif raw_priority_fee is not None:
            if raw_base_fee + raw_priority_fee != effective_gas_price_wei:
                raise ValueError(
                    f"{item_label} fee mismatch: base_fee_wei ({raw_base_fee}) + "
                    f"priority_fee_wei ({raw_priority_fee}) != "
                    f"effective_gas_price_wei ({effective_gas_price_wei})"
                )
            base_fee_wei = raw_base_fee
            priority_fee_wei = raw_priority_fee
        else:
            if effective_gas_price_wei < raw_base_fee:
                raise ValueError(
                    f"{item_label} fee mismatch: effective_gas_price_wei "
                    f"({effective_gas_price_wei}) < base_fee_wei ({raw_base_fee})"
                )
            base_fee_wei = raw_base_fee
            priority_fee_wei = effective_gas_price_wei - raw_base_fee

        indexed[tx_hash] = _PanelReceiptFee(
            effective_gas_price_wei=effective_gas_price_wei,
            gas_used=gas_used,
            base_fee_wei=base_fee_wei,
            priority_fee_wei=priority_fee_wei,
        )
    return indexed


def _normalize_attribution_row(
    raw: object,
    label: str,
    *,
    panel_receipt_fees: Mapping[str, _PanelReceiptFee] | None = None,
) -> _NormalizedReceipt:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{label} must be a mapping")
    _reject_floats(raw, label)
    if (
        raw.get("execution_eligible") is not False
        or raw.get("release_permitted") is not False
        or raw.get("counts_toward_direct_5bps_gate") is not False
    ):
        raise ValueError(f"{label} violates locked non-authority flags")

    tx_hash = _require_hash32(raw.get("tx_hash"), f"{label}.tx_hash")
    block_number = _require_strict_int(raw.get("block_number"), f"{label}.block_number")
    tx_index = _require_strict_int(raw.get("tx_index", 0), f"{label}.tx_index")
    route_class = raw.get("route_class")
    if type(route_class) is not str or route_class not in _ROUTE_CLASS_SET:
        raise ValueError(f"{label}.route_class invalid: {route_class!r}")
    reth_burned_wei = _parse_optional_nonneg_int_or_decimal(
        raw.get("reth_burned_wei"), f"{label}.reth_burned_wei"
    )
    eth_redeemed_wei = _parse_optional_nonneg_int_or_decimal(
        raw.get("eth_redeemed_wei"), f"{label}.eth_redeemed_wei"
    )
    effective_gas_price_wei = _parse_nonneg_int_or_decimal(
        raw.get("effective_gas_price_wei"), f"{label}.effective_gas_price_wei"
    )
    gas_used = _require_strict_int(raw.get("gas_used"), f"{label}.gas_used")
    conservation_verified = _require_bool(
        raw.get("conservation_verified"), f"{label}.conservation_verified"
    )
    raw_burner = raw.get("burner")
    burner = None if raw_burner is None else _require_address(raw_burner, f"{label}.burner")
    from_address = _require_address(raw.get("from_address"), f"{label}.from_address")
    leg1_pool_id = _parse_optional_pool_id(raw.get("leg1_pool_id"), f"{label}.leg1_pool_id")
    leg2_pool_id = _parse_optional_pool_id(raw.get("leg2_pool_id"), f"{label}.leg2_pool_id")

    base_fee_wei: int | None = None
    priority_fee_wei: int | None = None
    if panel_receipt_fees is not None:
        fee = panel_receipt_fees.get(tx_hash)
        if fee is None:
            raise ValueError(f"{label} tx {tx_hash} missing from panel.json receipts")
        if fee.effective_gas_price_wei != effective_gas_price_wei:
            raise ValueError(
                f"{label} panel receipt effective_gas_price_wei ({fee.effective_gas_price_wei}) "
                f"disagrees with attribution ({effective_gas_price_wei})"
            )
        if fee.gas_used != gas_used:
            raise ValueError(
                f"{label} panel receipt gas_used ({fee.gas_used}) "
                f"disagrees with attribution ({gas_used})"
            )
        base_fee_wei = fee.base_fee_wei
        priority_fee_wei = fee.priority_fee_wei

    return _NormalizedReceipt(
        tx_hash=tx_hash,
        block_number=block_number,
        tx_index=tx_index,
        route_class=route_class,
        reth_burned_wei=reth_burned_wei,
        eth_redeemed_wei=eth_redeemed_wei,
        effective_gas_price_wei=effective_gas_price_wei,
        gas_used=gas_used,
        conservation_verified=conservation_verified,
        burner=burner,
        from_address=from_address,
        leg1_pool_id=leg1_pool_id,
        leg2_pool_id=leg2_pool_id,
        base_fee_wei=base_fee_wei,
        priority_fee_wei=priority_fee_wei,
    )


def _describe_conflict(
    first: _NormalizedReceipt,
    second: _NormalizedReceipt,
    *,
    first_run_id: str,
    second_run_id: str,
) -> str:
    diffs: list[str] = []
    for name, left, right in zip(
        _CRITICAL_FIELD_NAMES,
        first.critical_signature(),
        second.critical_signature(),
        strict=True,
    ):
        if left != right or type(left) is not type(right):
            diffs.append(f"{name}: {left!r} ({first_run_id}) != {right!r} ({second_run_id})")
    return "; ".join(diffs)


# ---------------------------------------------------------------------------
# Pure-integer stratification & report sealing / verification
# ---------------------------------------------------------------------------


def _build_bucket_matrix(
    rows: Sequence[_NormalizedReceipt],
    buckets: Sequence[tuple[str, int, int | None]],
    extract_value: Callable[[_NormalizedReceipt], int | None],
) -> tuple[dict[str, dict[str, Any]], int]:
    grouped: dict[str, list[_NormalizedReceipt]] = {name: [] for name, _, _ in buckets}
    unknown_count = 0
    for row in rows:
        metric = extract_value(row)
        if metric is None:
            unknown_count += 1
            continue
        bucket_name = _classify_bucket(metric, buckets)
        grouped[bucket_name].append(row)

    matrix: dict[str, dict[str, Any]] = {}
    for name, min_wei, max_wei_exclusive in buckets:
        bucket_rows = grouped[name]
        total = len(bucket_rows)
        counts = Counter(r.route_class for r in bucket_rows)
        route_counts = {rc: counts[rc] for rc in ROUTE_CLASSES}
        route_share_bps = {rc: _share_bps(route_counts[rc], total) for rc in ROUTE_CLASSES}
        burned_sum = sum(r.reth_burned_wei for r in bucket_rows if r.reth_burned_wei is not None)
        matrix[name] = {
            "min_wei": str(min_wei),
            "max_wei_exclusive": None if max_wei_exclusive is None else str(max_wei_exclusive),
            "total_receipts": total,
            "route_class_counts": route_counts,
            "route_class_share_bps": route_share_bps,
            "total_reth_burned_wei": str(burned_sum),
        }
    return matrix, unknown_count


def _build_bidding_channel_matrix(
    rows_by_class: Mapping[str, Sequence[_NormalizedReceipt]],
) -> dict[str, dict[str, Any]]:
    matrix: dict[str, dict[str, Any]] = {}
    for rc in ROUTE_CLASSES:
        rc_rows = rows_by_class[rc]
        known_fees = sorted(r.priority_fee_wei for r in rc_rows if r.priority_fee_wei is not None)
        known_count = len(known_fees)
        unknown_count = len(rc_rows) - known_count
        zero_count = sum(1 for fee in known_fees if fee == 0)
        positive_count = known_count - zero_count
        paid_sum_wei = sum(
            r.gas_used * r.priority_fee_wei for r in rc_rows if r.priority_fee_wei is not None
        )
        median_fee = None if known_count == 0 else known_fees[(known_count - 1) // 2]
        matrix[rc] = {
            "known_priority_fee_count": known_count,
            "unknown_priority_fee_count": unknown_count,
            "zero_priority_fee_count": zero_count,
            "positive_priority_fee_count": positive_count,
            "zero_priority_share_bps": _share_bps(zero_count, known_count),
            "priority_fee_paid_sum_wei": str(paid_sum_wei),
            "median_priority_fee_wei": median_fee,
        }
    return matrix


def _build_gas_used_by_route_class(
    rows_by_class: Mapping[str, Sequence[_NormalizedReceipt]],
) -> dict[str, dict[str, int | None]]:
    return {rc: _integer_quantiles([r.gas_used for r in rows_by_class[rc]]) for rc in ROUTE_CLASSES}


def _summarize_normalized_receipts(rows: Sequence[_NormalizedReceipt]) -> dict[str, Any]:
    total = len(rows)
    conservation_verified_count = sum(1 for r in rows if r.conservation_verified)

    route_counter: Counter[str] = Counter(r.route_class for r in rows)
    route_class_counts = {rc: route_counter[rc] for rc in ROUTE_CLASSES}
    route_class_share_bps = {rc: _share_bps(route_class_counts[rc], total) for rc in ROUTE_CLASSES}
    route_class_shares = {rc: _reduced_share(route_class_counts[rc], total) for rc in ROUTE_CLASSES}

    burned_by_class: dict[str, int] = dict.fromkeys(ROUTE_CLASSES, 0)
    rows_by_class: dict[str, list[_NormalizedReceipt]] = {rc: [] for rc in ROUTE_CLASSES}
    total_reth_burned = 0
    total_eth_redeemed = 0
    direct_pools: Counter[str] = Counter()
    wsteth_pairs: Counter[str] = Counter()
    burner_rows: dict[str, list[_NormalizedReceipt]] = defaultdict(list)

    for row in rows:
        rows_by_class[row.route_class].append(row)
        if row.reth_burned_wei is not None:
            burned_by_class[row.route_class] += row.reth_burned_wei
            total_reth_burned += row.reth_burned_wei
        if row.eth_redeemed_wei is not None:
            total_eth_redeemed += row.eth_redeemed_wei
        if row.route_class == "direct_eth_reth" and row.leg1_pool_id is not None:
            direct_pools[row.leg1_pool_id] += 1
        elif (
            row.route_class == "wsteth_two_hop"
            and row.leg1_pool_id is not None
            and row.leg2_pool_id is not None
        ):
            pair_key = f"{row.leg1_pool_id[:10]}->{row.leg2_pool_id[:10]}"
            wsteth_pairs[pair_key] += 1
        burner_rows[row.burner_address()].append(row)

    base_fee_matrix, _ = _build_bucket_matrix(
        rows, BASE_FEE_REGIME_BUCKETS, lambda r: r.effective_gas_price_wei
    )
    true_base_fee_matrix, unknown_base_fee_count = _build_bucket_matrix(
        rows, BASE_FEE_REGIME_BUCKETS, lambda r: r.base_fee_wei
    )
    burn_size_matrix, unknown_burn_size_count = _build_bucket_matrix(
        rows, BURN_SIZE_BUCKETS, lambda r: r.reth_burned_wei
    )
    bidding_channel_matrix = _build_bidding_channel_matrix(rows_by_class)
    gas_used_by_route_class = _build_gas_used_by_route_class(rows_by_class)

    burner_entries: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
    for address, addr_rows in burner_rows.items():
        receipt_count = len(addr_rows)
        addr_burned = sum(r.reth_burned_wei for r in addr_rows if r.reth_burned_wei is not None)
        addr_rc = Counter(r.route_class for r in addr_rows)
        burner_entries.append(
            (
                (-receipt_count, -addr_burned, address),
                {
                    "address": address,
                    "receipt_count": receipt_count,
                    "share_bps": _share_bps(receipt_count, total),
                    "total_reth_burned_wei": str(addr_burned),
                    "route_class_counts": {rc: addr_rc[rc] for rc in ROUTE_CLASSES},
                },
            )
        )
    burner_entries.sort(key=lambda item: item[0])
    top_burners = [entry for _, entry in burner_entries[:TOP_BURNERS_LIMIT]]

    return {
        "unique_receipts": total,
        "conservation_verified_count": conservation_verified_count,
        "route_class_counts": route_class_counts,
        "route_class_share_bps": route_class_share_bps,
        "route_class_shares": route_class_shares,
        "route_class_reth_burned_wei": {rc: str(burned_by_class[rc]) for rc in ROUTE_CLASSES},
        "total_reth_burned_wei": str(total_reth_burned),
        "total_eth_redeemed_wei": str(total_eth_redeemed),
        "direct_pool_counts": dict(sorted(direct_pools.items())),
        "wsteth_pool_pair_counts": dict(sorted(wsteth_pairs.items())),
        "base_fee_regime_matrix": base_fee_matrix,
        "true_base_fee_regime_matrix": true_base_fee_matrix,
        "unknown_base_fee_count": unknown_base_fee_count,
        "burn_size_matrix": burn_size_matrix,
        "unknown_burn_size_count": unknown_burn_size_count,
        "bidding_channel_matrix": bidding_channel_matrix,
        "gas_used_by_route_class": gas_used_by_route_class,
        "top_burners": top_burners,
    }


def seal_campaign_attribution_report(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Attach deterministic canonical ``report_sha256`` over all fields except ``report_sha256``."""
    body = {k: v for k, v in fields.items() if k != "report_sha256"}
    _reject_floats(body, "report")
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _verify_nonneg_decimal_str(value: object) -> int | None:
    if type(value) is not str or _NONNEG_DEC_RE.fullmatch(value) is None:
        return None
    return int(value, 10)


def _verify_route_class_counts(counts: object) -> tuple[dict[str, int], int] | None:
    if not isinstance(counts, Mapping) or set(counts) != _ROUTE_CLASS_SET:
        return None
    parsed: dict[str, int] = {}
    total = 0
    for rc in ROUTE_CLASSES:
        val = counts[rc]
        if type(val) is not int or val < 0:
            return None
        parsed[rc] = val
        total += val
    return parsed, total


def _verify_bucket_matrix(
    matrix: object,
    buckets: Sequence[tuple[str, int, int | None]],
    *,
    expected_receipts: int,
    expected_burned_wei: int,
    exact_burned_match: bool = True,
    expected_route_counts: Mapping[str, int] | None = None,
    exact_route_counts: bool = True,
) -> dict[str, int] | None:
    if not isinstance(matrix, Mapping):
        return None
    expected_keys = {name for name, _, _ in buckets}
    if set(matrix) != expected_keys:
        return None
    total_receipts = 0
    total_burned = 0
    rc_totals: dict[str, int] = dict.fromkeys(ROUTE_CLASSES, 0)
    for name, min_wei, max_wei_exclusive in buckets:
        entry = matrix[name]
        if not isinstance(entry, Mapping) or set(entry) != _BUCKET_KEYS:
            return None
        if entry["min_wei"] != str(min_wei):
            return None
        expected_max = None if max_wei_exclusive is None else str(max_wei_exclusive)
        if entry["max_wei_exclusive"] != expected_max:
            return None
        bucket_total = entry["total_receipts"]
        if type(bucket_total) is not int or bucket_total < 0:
            return None
        parsed_counts = _verify_route_class_counts(entry["route_class_counts"])
        if parsed_counts is None:
            return None
        counts_map, counts_sum = parsed_counts
        if counts_sum != bucket_total:
            return None
        share_bps = entry["route_class_share_bps"]
        if not isinstance(share_bps, Mapping) or set(share_bps) != _ROUTE_CLASS_SET:
            return None
        for rc in ROUTE_CLASSES:
            bps = share_bps[rc]
            if type(bps) is not int or bps != _share_bps(counts_map[rc], bucket_total):
                return None
            rc_totals[rc] += counts_map[rc]
        burned = _verify_nonneg_decimal_str(entry["total_reth_burned_wei"])
        if burned is None:
            return None
        if bucket_total == 0 and burned != 0:
            return None
        total_receipts += bucket_total
        total_burned += burned
    if total_receipts != expected_receipts:
        return None
    if exact_burned_match:
        if total_burned != expected_burned_wei:
            return None
    elif total_burned > expected_burned_wei:
        return None
    if expected_route_counts is not None:
        if exact_route_counts:
            if any(rc_totals[rc] != expected_route_counts[rc] for rc in ROUTE_CLASSES):
                return None
        elif any(rc_totals[rc] > expected_route_counts[rc] for rc in ROUTE_CLASSES):
            return None
    return rc_totals


def _verify_bidding_channel_matrix(
    matrix: object,
    route_counts: Mapping[str, int],
) -> tuple[dict[str, int], int] | None:
    if not isinstance(matrix, Mapping) or set(matrix) != _ROUTE_CLASS_SET:
        return None
    known_by_rc: dict[str, int] = {}
    total_unknown = 0
    for rc in ROUTE_CLASSES:
        entry = matrix[rc]
        if not isinstance(entry, Mapping) or set(entry) != _BIDDING_CHANNEL_KEYS:
            return None
        known = entry["known_priority_fee_count"]
        unknown = entry["unknown_priority_fee_count"]
        zero = entry["zero_priority_fee_count"]
        positive = entry["positive_priority_fee_count"]
        share_bps = entry["zero_priority_share_bps"]
        if (
            type(known) is not int
            or known < 0
            or type(unknown) is not int
            or unknown < 0
            or type(zero) is not int
            or zero < 0
            or type(positive) is not int
            or positive < 0
            or type(share_bps) is not int
        ):
            return None
        if known + unknown != route_counts[rc] or zero + positive != known:
            return None
        if share_bps != _share_bps(zero, known):
            return None
        paid_sum = _verify_nonneg_decimal_str(entry["priority_fee_paid_sum_wei"])
        if paid_sum is None:
            return None
        if positive == 0 and paid_sum != 0:
            return None
        median = entry["median_priority_fee_wei"]
        if known == 0:
            if median is not None:
                return None
        else:
            if type(median) is not int or median < 0:
                return None
            lower_median_is_zero = zero >= (known + 1) // 2
            if (median == 0) != lower_median_is_zero:
                return None
        known_by_rc[rc] = known
        total_unknown += unknown
    return known_by_rc, total_unknown


def _verify_gas_used_by_route_class(
    stats_map: object,
    route_counts: Mapping[str, int],
) -> bool:
    if not isinstance(stats_map, Mapping) or set(stats_map) != _ROUTE_CLASS_SET:
        return False
    for rc in ROUTE_CLASSES:
        entry = stats_map[rc]
        if not isinstance(entry, Mapping) or set(entry) != _GAS_QUANTILE_KEYS:
            return False
        n = entry["n"]
        if type(n) is not int or n != route_counts[rc]:
            return False
        q_min = entry["min"]
        q_p25 = entry["p25"]
        q_med = entry["median"]
        q_p75 = entry["p75"]
        q_max = entry["max"]
        if n == 0:
            if any(q is not None for q in (q_min, q_p25, q_med, q_p75, q_max)):
                return False
        else:
            if (
                type(q_min) is not int
                or q_min < 0
                or type(q_p25) is not int
                or q_p25 < 0
                or type(q_med) is not int
                or q_med < 0
                or type(q_p75) is not int
                or q_p75 < 0
                or type(q_max) is not int
                or q_max < 0
            ):
                return False
            if not (q_min <= q_p25 <= q_med <= q_p75 <= q_max):
                return False
            if n == 1 and q_min != q_max:
                return False
    return True


def _verify_summary(summary: object) -> bool:
    if not isinstance(summary, Mapping):
        return False
    summary_keys = set(summary)
    if not _SUMMARY_KEYS.issubset(summary_keys) or not summary_keys.issubset(_ALL_SUMMARY_KEYS):
        return False
    has_true_base_fee = "true_base_fee_regime_matrix" in summary
    has_unknown_base_fee = "unknown_base_fee_count" in summary
    if has_true_base_fee != has_unknown_base_fee:
        return False
    unique_receipts = summary["unique_receipts"]
    conservation_verified = summary["conservation_verified_count"]
    unknown_burn_size = summary["unknown_burn_size_count"]
    if (
        type(unique_receipts) is not int
        or unique_receipts < 0
        or type(conservation_verified) is not int
        or not (0 <= conservation_verified <= unique_receipts)
        or type(unknown_burn_size) is not int
        or not (0 <= unknown_burn_size <= unique_receipts)
    ):
        return False

    parsed_counts = _verify_route_class_counts(summary["route_class_counts"])
    if parsed_counts is None:
        return False
    counts_map, counts_sum = parsed_counts
    if counts_sum != unique_receipts:
        return False

    share_bps = summary["route_class_share_bps"]
    shares = summary["route_class_shares"]
    burned_by_rc = summary["route_class_reth_burned_wei"]
    if (
        not isinstance(share_bps, Mapping)
        or set(share_bps) != _ROUTE_CLASS_SET
        or not isinstance(shares, Mapping)
        or set(shares) != _ROUTE_CLASS_SET
        or not isinstance(burned_by_rc, Mapping)
        or set(burned_by_rc) != _ROUTE_CLASS_SET
    ):
        return False

    total_burned = _verify_nonneg_decimal_str(summary["total_reth_burned_wei"])
    total_eth = _verify_nonneg_decimal_str(summary["total_eth_redeemed_wei"])
    if total_burned is None or total_eth is None:
        return False

    rc_burned_sum = 0
    for rc in ROUTE_CLASSES:
        expected_bps = _share_bps(counts_map[rc], unique_receipts)
        if type(share_bps[rc]) is not int or share_bps[rc] != expected_bps:
            return False
        share_obj = shares[rc]
        expected_share = _reduced_share(counts_map[rc], unique_receipts)
        if (
            not isinstance(share_obj, Mapping)
            or set(share_obj) != _SHARE_KEYS
            or any(type(share_obj[k]) is not int for k in _SHARE_KEYS)
            or dict(share_obj) != expected_share
        ):
            return False
        rc_burned = _verify_nonneg_decimal_str(burned_by_rc[rc])
        if rc_burned is None:
            return False
        rc_burned_sum += rc_burned
    if rc_burned_sum != total_burned:
        return False

    for pool_key, upper_bound in (
        ("direct_pool_counts", counts_map["direct_eth_reth"]),
        ("wsteth_pool_pair_counts", counts_map["wsteth_two_hop"]),
    ):
        pool_map = summary[pool_key]
        if not isinstance(pool_map, Mapping):
            return False
        pool_total = 0
        for key, val in pool_map.items():
            if type(key) is not str or not key or type(val) is not int or val < 0:
                return False
            pool_total += val
        if pool_total > upper_bound:
            return False

    if (
        _verify_bucket_matrix(
            summary["base_fee_regime_matrix"],
            BASE_FEE_REGIME_BUCKETS,
            expected_receipts=unique_receipts,
            expected_burned_wei=total_burned,
            exact_burned_match=True,
            expected_route_counts=counts_map,
            exact_route_counts=True,
        )
        is None
    ):
        return False
    if (
        _verify_bucket_matrix(
            summary["burn_size_matrix"],
            BURN_SIZE_BUCKETS,
            expected_receipts=unique_receipts - unknown_burn_size,
            expected_burned_wei=total_burned,
            exact_burned_match=True,
            expected_route_counts=counts_map,
            exact_route_counts=unknown_burn_size == 0,
        )
        is None
    ):
        return False

    unknown_base_fee: int | None = None
    tbf_rc_totals: dict[str, int] | None = None
    if has_true_base_fee:
        raw_ubf = summary["unknown_base_fee_count"]
        if type(raw_ubf) is not int or not (0 <= raw_ubf <= unique_receipts):
            return False
        unknown_base_fee = raw_ubf
        tbf_rc_totals = _verify_bucket_matrix(
            summary["true_base_fee_regime_matrix"],
            BASE_FEE_REGIME_BUCKETS,
            expected_receipts=unique_receipts - unknown_base_fee,
            expected_burned_wei=total_burned,
            exact_burned_match=unknown_base_fee == 0,
            expected_route_counts=counts_map,
            exact_route_counts=unknown_base_fee == 0,
        )
        if tbf_rc_totals is None:
            return False

    if "bidding_channel_matrix" in summary:
        bidding_parsed = _verify_bidding_channel_matrix(
            summary["bidding_channel_matrix"],
            counts_map,
        )
        if bidding_parsed is None:
            return False
        known_by_rc, total_unknown_priority = bidding_parsed
        if unknown_base_fee is not None and total_unknown_priority != unknown_base_fee:
            return False
        if tbf_rc_totals is not None and known_by_rc != tbf_rc_totals:
            return False

    if "gas_used_by_route_class" in summary and not _verify_gas_used_by_route_class(
        summary["gas_used_by_route_class"],
        counts_map,
    ):
        return False

    top_burners = summary["top_burners"]
    if not isinstance(top_burners, list) or len(top_burners) > TOP_BURNERS_LIMIT:
        return False
    if (unique_receipts == 0) != (len(top_burners) == 0):
        return False
    prev_sort_key: tuple[int, int, str] | None = None
    seen_addresses: set[str] = set()
    top_receipts_sum = 0
    top_burned_sum = 0
    for item in top_burners:
        if not isinstance(item, Mapping) or set(item) != _TOP_BURNER_KEYS:
            return False
        addr = item["address"]
        if type(addr) is not str or _ADDR_RE.fullmatch(addr) is None or addr != addr.lower():
            return False
        if addr in seen_addresses:
            return False
        seen_addresses.add(addr)
        rcount = item["receipt_count"]
        if type(rcount) is not int or rcount < 1 or rcount > unique_receipts:
            return False
        bps = item["share_bps"]
        if type(bps) is not int or bps != _share_bps(rcount, unique_receipts):
            return False
        burned_val = _verify_nonneg_decimal_str(item["total_reth_burned_wei"])
        if burned_val is None:
            return False
        parsed_burner_rc = _verify_route_class_counts(item["route_class_counts"])
        if parsed_burner_rc is None or parsed_burner_rc[1] != rcount:
            return False
        sort_key = (-rcount, -burned_val, addr)
        if prev_sort_key is not None and sort_key < prev_sort_key:
            return False
        prev_sort_key = sort_key
        top_receipts_sum += rcount
        top_burned_sum += burned_val
    return top_receipts_sum <= unique_receipts and top_burned_sum <= total_burned


def verify_campaign_attribution_report(report: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-campaign-attribution.v1`` schema, sums, and seal."""
    if not isinstance(report, Mapping) or _contains_float(report):
        return False
    if set(report) != _REPORT_KEYS:
        return False
    if report["schema"] != CAMPAIGN_ATTRIBUTION_SCHEMA:
        return False
    if type(report["chain_id"]) is not int or report["chain_id"] != CHAIN_ID:
        return False
    if type(report["requests_used"]) is not int or report["requests_used"] != 0:
        return False
    if type(report["campaign_dir"]) is not str or not report["campaign_dir"]:
        return False
    for flag, expected in _authority_flags().items():
        if report[flag] is not expected:
            return False

    runs_scanned = report["runs_scanned"]
    raw_verified = report["raw_logs_verified_runs"]
    if (
        type(runs_scanned) is not int
        or runs_scanned < 1
        or type(raw_verified) is not int
        or not (0 <= raw_verified <= runs_scanned)
    ):
        return False

    from_block = report["from_block"]
    to_block = report["to_block"]
    if not (
        (from_block is None and to_block is None)
        or (type(from_block) is int and type(to_block) is int and 0 <= from_block <= to_block)
    ):
        return False

    run_digests = report["run_digests"]
    if not isinstance(run_digests, list) or len(run_digests) != runs_scanned:
        return False
    verified_digest_runs = 0
    seen_run_ids: set[str] = set()
    for digest in run_digests:
        if not isinstance(digest, Mapping) or set(digest) != _RUN_DIGEST_KEYS:
            return False
        run_id = digest["run_id"]
        if type(run_id) is not str or not run_id or run_id in seen_run_ids:
            return False
        seen_run_ids.add(run_id)
        if (
            type(digest["panel_file_sha256"]) is not str
            or _SHA256_RE.fullmatch(digest["panel_file_sha256"]) is None
            or type(digest["panel_sha256"]) is not str
            or _SHA256_RE.fullmatch(digest["panel_sha256"]) is None
        ):
            return False
        if type(digest["receipts_count"]) is not int or digest["receipts_count"] < 0:
            return False
        if type(digest["raw_receipt_logs_available"]) is not bool:
            return False
        if digest["raw_receipt_logs_available"]:
            verified_digest_runs += 1
    if verified_digest_runs != raw_verified:
        return False

    if not _verify_summary(report["summary"]):
        return False

    declared_sha = report["report_sha256"]
    if type(declared_sha) is not str or _SHA256_RE.fullmatch(declared_sha) is None:
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    return sha256_hex(canonical_json(body)) == declared_sha


# ---------------------------------------------------------------------------
# Campaign discovery & fail-closed multi-run aggregation
# ---------------------------------------------------------------------------


def discover_campaign_runs(campaign_dir: Path) -> list[Path]:
    """Return sorted run directories containing ``panel.json`` under ``<campaign_dir>/runs/``."""
    _reject_symlink_ancestors(campaign_dir, "--campaign-dir")
    if campaign_dir.is_symlink() or not campaign_dir.is_dir():
        raise ValueError(f"--campaign-dir is missing or not a directory: {campaign_dir}")

    runs_dir = campaign_dir / "runs"
    _reject_symlink_ancestors(runs_dir, "runs/")
    if runs_dir.is_symlink() or not runs_dir.is_dir():
        raise ValueError(f"campaign runs/ directory missing or not a directory: {runs_dir}")

    discovered: list[Path] = []
    for entry in sorted(runs_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink():
            raise ValueError(f"refusing symlink entry inside runs/: {entry}")
        if not entry.is_dir():
            continue
        panel_path = entry / "panel.json"
        if panel_path.is_symlink():
            raise ValueError(f"refusing symlink panel.json in run {entry.name}: {panel_path}")
        if not panel_path.exists():
            continue
        if not panel_path.is_file():
            raise ValueError(f"panel.json is not a regular file in run {entry.name}: {panel_path}")
        rpc_dir = entry / "rpc"
        if rpc_dir.is_symlink():
            raise ValueError(f"refusing symlink rpc/ directory in run {entry.name}: {rpc_dir}")
        if rpc_dir.exists() and not rpc_dir.is_dir():
            raise ValueError(f"rpc path is not a directory in run {entry.name}: {rpc_dir}")
        discovered.append(entry)

    if not discovered:
        raise ValueError(f"no run directories containing panel.json found under {runs_dir}")
    return discovered


def _extract_panel_block_bounds(raw_panel: Mapping[str, Any], label: str) -> tuple[int, int] | None:
    raw_from = raw_panel.get("from_block")
    raw_to = raw_panel.get("to_block")
    if raw_from is None and raw_to is None:
        return None
    from_block = _require_strict_int(raw_from, f"{label}.from_block")
    to_block = _require_strict_int(raw_to, f"{label}.to_block")
    if from_block > to_block:
        raise ValueError(f"{label} has from_block ({from_block}) > to_block ({to_block})")
    return from_block, to_block


def analyze_campaign_attribution(
    campaign_dir: Path,
    *,
    allow_summary_only: bool = False,
) -> dict[str, Any]:
    """Verify, deduplicate, and stratify all burn receipts across a multi-run campaign."""
    run_dirs = discover_campaign_runs(campaign_dir)

    run_digests: list[dict[str, Any]] = []
    raw_logs_verified_runs = 0
    seen_receipts: dict[str, tuple[str, _NormalizedReceipt]] = {}
    from_candidates: list[int] = []
    to_candidates: list[int] = []

    for run_dir in run_dirs:
        run_id = run_dir.name
        panel_path = run_dir / "panel.json"
        rpc_dir = run_dir / "rpc"

        panel_bytes = _read_bounded_file(panel_path, f"run {run_id} panel.json")
        panel_file_sha256 = sha256_hex(panel_bytes)
        raw_panel = strict_json_loads(panel_bytes)
        if not isinstance(raw_panel, dict):
            raise ValueError(f"run {run_id} panel.json root must be a JSON object")
        panel_bounds = _extract_panel_block_bounds(raw_panel, f"run {run_id} panel.json")

        rpc_override: Path | None = rpc_dir if rpc_dir.is_dir() else None
        analysis = analyze_panel(panel_path, rpc_dir_override=rpc_override)
        if not isinstance(analysis, Mapping):
            raise ValueError(f"run {run_id} analyze_panel returned non-mapping")
        _reject_floats(analysis, f"run {run_id} analysis")

        if (
            analysis.get("chain_id") != CHAIN_ID
            or analysis.get("requests_used") != 0
            or analysis.get("execution_eligible") is not False
            or analysis.get("release_permitted") is not False
            or analysis.get("counts_toward_direct_5bps_gate") is not False
        ):
            raise ValueError(f"run {run_id} analysis failed chain/authority checks")

        input_file_sha = _require_sha256(
            analysis.get("input_file_sha256"), f"run {run_id} input_file_sha256"
        )
        if input_file_sha != panel_file_sha256:
            raise ValueError(
                f"run {run_id} panel.json changed concurrently during read (SHA-256 mismatch)"
            )
        panel_sha256 = _require_sha256(
            analysis.get("input_declared_sha256"), f"run {run_id} input_declared_sha256"
        )

        verification = analysis.get("input_verification")
        if (
            not isinstance(verification, Mapping)
            or verification.get("self_hash_verified") is not True
        ):
            raise ValueError(f"run {run_id} panel self-hash verification did not pass")
        raw_logs_available = _require_bool(
            verification.get("raw_receipt_logs_available"),
            f"run {run_id} raw_receipt_logs_available",
        )

        attributions = analysis.get("attributions")
        if not isinstance(attributions, list):
            raise ValueError(f"run {run_id} attributions must be a list")
        receipts_count = len(attributions)

        if receipts_count >= 1 and not raw_logs_available and not allow_summary_only:
            raise ValueError(
                f"run {run_id} has {receipts_count} receipt(s) without verified raw rpc/ logs "
                "(strict fail-closed default; pass --allow-summary-only to override)"
            )

        if raw_logs_available:
            raw_logs_verified_runs += 1

        run_digests.append(
            {
                "run_id": run_id,
                "panel_file_sha256": panel_file_sha256,
                "panel_sha256": panel_sha256,
                "receipts_count": receipts_count,
                "raw_receipt_logs_available": raw_logs_available,
            }
        )

        panel_receipt_fees = _extract_panel_receipt_fees(raw_panel, f"run {run_id} panel.json")

        run_receipt_blocks: list[int] = []
        for idx, raw_row in enumerate(attributions):
            norm = _normalize_attribution_row(
                raw_row,
                f"run {run_id} attributions[{idx}]",
                panel_receipt_fees=panel_receipt_fees,
            )
            run_receipt_blocks.append(norm.block_number)
            prior = seen_receipts.get(norm.tx_hash)
            if prior is None:
                seen_receipts[norm.tx_hash] = (run_id, norm)
            else:
                prior_run_id, prior_norm = prior
                if prior_norm.critical_signature() != norm.critical_signature():
                    detail = _describe_conflict(
                        prior_norm,
                        norm,
                        first_run_id=prior_run_id,
                        second_run_id=run_id,
                    )
                    raise ValueError(f"cross-run conflict for tx {norm.tx_hash}: {detail}")

        if panel_bounds is not None:
            from_candidates.append(panel_bounds[0])
            to_candidates.append(panel_bounds[1])
        elif run_receipt_blocks:
            from_candidates.append(min(run_receipt_blocks))
            to_candidates.append(max(run_receipt_blocks))

    ordered_receipts = sorted(
        (norm for _, norm in seen_receipts.values()),
        key=lambda r: (r.block_number, r.tx_index, r.tx_hash),
    )
    from_block = min(from_candidates) if from_candidates else None
    to_block = max(to_candidates) if to_candidates else None

    summary = _summarize_normalized_receipts(ordered_receipts)
    report = seal_campaign_attribution_report(
        {
            "schema": CAMPAIGN_ATTRIBUTION_SCHEMA,
            "chain_id": CHAIN_ID,
            "requests_used": 0,
            "campaign_dir": str(campaign_dir),
            "runs_scanned": len(run_dirs),
            "raw_logs_verified_runs": raw_logs_verified_runs,
            "from_block": from_block,
            "to_block": to_block,
            "run_digests": run_digests,
            "summary": summary,
            **_authority_flags(),
        }
    )
    if not verify_campaign_attribution_report(report):
        raise ValueError("internal self-verification of campaign attribution report failed")
    return report


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline read-only aggregator & stratifier for Rocket Pool rETH burn campaign "
            "receipts across runs/*/panel.json + runs/*/rpc/ (pure integer, zero RPC, zero keys)."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--campaign-dir",
        type=Path,
        required=True,
        help="Path to multi-run campaign directory containing runs/*/panel.json and runs/*/rpc/",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Output path for canonical JSON report (must not exist; refuses symlinks/overwrites)",
    )
    parser.add_argument(
        "--allow-summary-only",
        action="store_true",
        default=False,
        help=(
            "Allow runs with >= 1 receipts whose panel.json lacks verified raw rpc/ receipt logs "
            "(default: strict fail-closed refusal)."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze_campaign_attribution(
            args.campaign_dir,
            allow_summary_only=args.allow_summary_only,
        )
        write_exclusive_canonical_json(args.out, report)
    except (OSError, ValueError, TypeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    summary = report["summary"]
    print(
        json.dumps(
            {
                "schema": report["schema"],
                "out": str(args.out),
                "runs_scanned": report["runs_scanned"],
                "raw_logs_verified_runs": report["raw_logs_verified_runs"],
                "from_block": report["from_block"],
                "to_block": report["to_block"],
                "unique_receipts": summary["unique_receipts"],
                "conservation_verified_count": summary["conservation_verified_count"],
                "route_class_counts": summary["route_class_counts"],
                "total_reth_burned_wei": summary["total_reth_burned_wei"],
                "report_sha256": report["report_sha256"],
                "requests_used": 0,
                **_authority_flags(),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
