#!/usr/bin/env python3
"""Offline zero-RPC pure-integer Rocket Pool rETH inflow-event (0d-4+d) backtest engine.

Consumes a retained sealed ``oasis.reth-burn-panel.v1`` ``panel.json`` (plus optional verified
``oasis.reth-campaign-attribution.v1`` and ``oasis.reth-dynamic-pbs-drill.v1`` artifacts),
counts bundled ``minipool.distributeBalance()`` inflow events per burn receipt via canonical
``RocketTokenRETH`` ``EtherDeposited(address,uint256,uint256)`` logs, stratifies receipts into
``0d / 1d / 2d / 3d / 4d_plus`` buckets, measures burn clustering and block-position telemetry
across all panel burns, and runs a counterfactual pure-integer packed-executor gas-edge model
over ``0d / 1d / 2d`` receipts.

Security & authority invariants:
- ZERO network calls, ZERO RPC requests (``requests_used: 0``), ZERO private keys.
- 100% pure Python ``int`` arithmetic (ZERO ``float``, ZERO ``assert``).
- Explicitly labels the packed gas model as a counterfactual gas-cost comparison assuming
  identical route and inflow state, NOT an executable profit guarantee.
- Every output carries locked non-authority flags:
  ``execution_eligible: false``, ``release_permitted: false``,
  ``promotion_evaluated: false``, ``counts_toward_direct_5bps_gate: false``.
- Refuses symlinks, symlink ancestors, and output overwrites; seals output with canonical
  ``report_sha256`` (``schema: "oasis.reth-inflow-event-backtest.v1"``).
"""

import argparse
import json
import os
import re
import stat
import sys
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NoReturn

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.burn_competition import (
    ETHER_DEPOSITED_TOPIC0,
    RETH_TOKEN,
    BurnPanel,
    ReceiptRecord,
    load_burn_panel,
)
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE
from oasis_agent.fastpath.reth_minipool_scheduler import (
    WAVE47_EKUBO_0D_CANONICAL_GAS,
    WAVE47_INVENTORY_0D_RAW_FALLBACK_GAS,
    WAVE47_MEGAPOOL_1D_GAS,
    WAVE47_V3_MINIPOOL_1D_GAS,
    WAVE47_V3_MINIPOOL_MARGINAL_GAS,
    WAVE47_WSTETH_0D_CANONICAL_GAS,
    WAVE48_MEGAPOOL_MARGINAL_GAS,
    WAVE48_NODE_DISTRIBUTOR_1D_GAS,
    WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV3_SWAP_TOPIC0,
    UNIV4_POOL_MANAGER,
    WSTETH_TOKEN,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.analyze_reth_campaign_attribution import (
    CAMPAIGN_ATTRIBUTION_SCHEMA,
    verify_campaign_attribution_report,
)

INFLOW_EVENT_BACKTEST_SCHEMA: Final[str] = "oasis.reth-inflow-event-backtest.v1"
HETEROGENEOUS_GAS_COMPARISON_SCHEMA: Final[str] = "oasis.reth-heterogeneous-gas-comparison.v1"
BURN_PANEL_SCHEMA: Final[str] = "oasis.reth-burn-panel.v1"
PBS_DRILL_SCHEMA: Final[str] = "oasis.reth-dynamic-pbs-drill.v1"
CHAIN_ID: Final[int] = 1
BPS_SCALE: Final[int] = 10_000
ELEVATED_BASE_FEE_WEI: Final[int] = 300_000_000
MAX_DOCUMENT_BYTES: Final[int] = 64 * 1024 * 1024

DEFAULT_INVENTORY_0D_GAS: Final[int] = 147_475
DEFAULT_EKUBO_0D_GAS: Final[int] = 192_766
DEFAULT_WSTETH_0D_GAS: Final[int] = 264_310
DEFAULT_MINIPOOL_GAS_INCREMENT: Final[int] = 51_481
DEFAULT_ADDITIONAL_MINIPOOL_GAS_INCREMENT: Final[int] = 44_932

INFLOW_SOURCE_PROFILES: Final[tuple[str, ...]] = (
    "auto_from_drill",
    "minipool_v3",
    "megapool",
    "node_distributor",
)
_INFLOW_SOURCE_PROFILE_SET: Final[frozenset[str]] = frozenset(INFLOW_SOURCE_PROFILES)
COMPARISON_SOURCE_PROFILES: Final[tuple[str, ...]] = (
    "minipool_v3",
    "megapool",
    "node_distributor",
)
_COMPARISON_SOURCE_PROFILE_SET: Final[frozenset[str]] = frozenset(COMPARISON_SOURCE_PROFILES)
_MINIPOOL_PROVENANCE_KINDS: Final[frozenset[str]] = frozenset({"minipool_v3", "minipool_legacy"})
_COMPARISON_CALIBRATION_SOURCES: Final[frozenset[str]] = frozenset(
    {"pbs_drill", "wave48_canonical_default"}
)

# Exact Wave 47/48 empirically measured Ethereum Mainnet Osaka Anvil 3-class gas curves
# (inv_0d, ekubo_0d, wsteth_0d, first_inflow_gas_increment, additional_inflow_gas_increment).
WAVE48_SOURCE_PROFILE_GAS_DEFAULTS: Final[dict[str, tuple[int, int, int, int, int]]] = {
    "minipool_v3": (
        WAVE47_INVENTORY_0D_RAW_FALLBACK_GAS,
        WAVE47_EKUBO_0D_CANONICAL_GAS,
        WAVE47_WSTETH_0D_CANONICAL_GAS,
        WAVE47_V3_MINIPOOL_1D_GAS,
        WAVE47_V3_MINIPOOL_MARGINAL_GAS,
    ),
    "megapool": (
        WAVE47_INVENTORY_0D_RAW_FALLBACK_GAS,
        WAVE47_EKUBO_0D_CANONICAL_GAS,
        WAVE47_WSTETH_0D_CANONICAL_GAS,
        WAVE47_MEGAPOOL_1D_GAS,
        WAVE48_MEGAPOOL_MARGINAL_GAS,
    ),
    "node_distributor": (
        WAVE47_INVENTORY_0D_RAW_FALLBACK_GAS,
        WAVE47_EKUBO_0D_CANONICAL_GAS,
        WAVE47_WSTETH_0D_CANONICAL_GAS,
        WAVE48_NODE_DISTRIBUTOR_1D_GAS,
        WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS,
    ),
}

MINIPOOL_BUCKETS: Final[tuple[str, ...]] = ("0d", "1d", "2d", "3d", "4d_plus")
_MINIPOOL_BUCKET_SET: Final[frozenset[str]] = frozenset(MINIPOOL_BUCKETS)
PACKED_EVALUATED_BUCKETS: Final[tuple[str, ...]] = ("0d", "1d", "2d")
_PACKED_EVALUATED_BUCKET_SET: Final[frozenset[str]] = frozenset(PACKED_EVALUATED_BUCKETS)
COUNTERFACTUAL_ROUTE_CLASSES: Final[tuple[str, ...]] = (
    "inventory_only",
    "direct_eth_reth",
    "wsteth_two_hop",
)
_COUNTERFACTUAL_ROUTE_CLASS_SET: Final[frozenset[str]] = frozenset(COUNTERFACTUAL_ROUTE_CLASSES)

_GAS_0D_SOURCES: Final[frozenset[str]] = frozenset({"default", "pbs_drill", "cli_override"})
_GAS_INCREMENT_SOURCES: Final[frozenset[str]] = frozenset({"default", "pbs_drill", "cli_override"})
_PBS_ATOMIC_MODES: Final[tuple[str, ...]] = ("atomic_ekubo", "atomic_wsteth_two_hop")
_PBS_EXECUTOR_MODES: Final[tuple[str, ...]] = (
    "atomic_ekubo",
    "atomic_wsteth_two_hop",
    "inventory",
)

COUNTERFACTUAL_CAVEAT: Final[str] = (
    "Counterfactual gas-cost comparison assuming identical route, swap execution, and bundled "
    "minipool inflow state; not an executable profit guarantee and confers zero trading authority."
)

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^-?(?:0|[1-9][0-9]*)$")

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "chain_id",
        "requests_used",
        "from_block",
        "to_block",
        "block_span",
        "panel_sha256",
        "input_digests",
        "gas_model",
        "inflow_dominance",
        "inflow_buckets",
        "burn_clustering",
        "counterfactual_packed_gas_edge",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "report_sha256",
    }
)
_INPUT_DIGESTS_KEYS: Final[frozenset[str]] = frozenset({"panel", "attribution", "pbs_drill"})
_PANEL_DIGEST_KEYS: Final[frozenset[str]] = frozenset(
    {"filename", "schema", "file_sha256", "panel_sha256"}
)
_ATTRIBUTION_DIGEST_KEYS: Final[frozenset[str]] = frozenset(
    {
        "filename",
        "schema",
        "file_sha256",
        "report_sha256",
        "from_block",
        "to_block",
        "unique_receipts",
        "exact_block_range_match",
    }
)
_PBS_DIGEST_KEYS: Final[frozenset[str]] = frozenset(
    {
        "filename",
        "schema",
        "file_sha256",
        "report_sha256",
        "hardfork",
        "fork_block_number",
    }
)
_GAS_MODEL_LEGACY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "inventory_0d_gas",
        "ekubo_0d_gas",
        "wsteth_0d_gas",
        "minipool_gas_increment",
        "inventory_0d_gas_source",
        "ekubo_0d_gas_source",
        "wsteth_0d_gas_source",
        "minipool_gas_increment_source",
        "elevated_base_fee_threshold_wei",
        "counterfactual_caveat",
    }
)
_GAS_MODEL_DUAL_TIER_EXTRA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "additional_minipool_gas_increment",
        "additional_minipool_gas_increment_source",
    }
)
_GAS_MODEL_KEYS: Final[frozenset[str]] = _GAS_MODEL_LEGACY_KEYS | _GAS_MODEL_DUAL_TIER_EXTRA_KEYS
_INFLOW_DOMINANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "total_receipts",
        "zero_minipool_receipts",
        "zero_minipool_share_bps",
        "bundled_minipool_receipts",
        "bundled_minipool_share_bps",
        "single_minipool_receipts",
        "single_minipool_share_bps",
        "packed_0d_1d_coverage_receipts",
        "packed_0d_1d_coverage_bps",
        "packed_0d_1d_2d_coverage_receipts",
        "packed_0d_1d_2d_coverage_bps",
        "dominant_minipool_bucket",
    }
)
_INFLOW_BUCKET_KEYS: Final[frozenset[str]] = frozenset(
    {
        "receipts_count",
        "share_bps",
        "total_reth_burned_wei",
        "total_eth_redeemed_wei",
        "gas_used_stats",
        "median_base_fee_wei",
        "median_priority_fee_wei",
        "total_priority_fee_wei",
        "top_of_block_tx_index_0_count",
        "early_block_tx_index_le_3_count",
    }
)
_GAS_QUANTILE_KEYS: Final[frozenset[str]] = frozenset({"n", "min", "p25", "median", "p75", "max"})
_BURN_CLUSTERING_KEYS: Final[frozenset[str]] = frozenset(
    {
        "total_burns",
        "unique_burn_blocks",
        "multi_burn_blocks",
        "tx_index_0_count",
        "tx_index_1_to_3_count",
        "tx_index_4_to_10_count",
        "tx_index_gt_10_count",
        "block_span",
        "burns_per_1000_blocks_bps",
    }
)
_COUNTERFACTUAL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "is_counterfactual",
        "executable_profit_guarantee",
        "disclaimer",
        "elevated_base_fee_threshold_wei",
        "route_class_evaluated_counts",
        "by_bucket",
        "0d_to_2d_total",
    }
)
_COUNTERFACTUAL_ENTRY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "receipts_evaluated",
        "gas_beats_observed_count",
        "gas_beats_observed_share_bps",
        "median_gas_delta",
        "total_base_fee_savings_wei",
        "total_effective_fee_savings_wei",
        "elevated_base_fee_ge_0_3_gwei_savings_wei",
    }
)
_COMPARISON_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "chain_id",
        "requests_used",
        "from_block",
        "to_block",
        "block_span",
        "panel_sha256",
        "input_digests",
        "is_counterfactual",
        "executable_profit_guarantee",
        "disclaimer",
        "elevated_base_fee_threshold_wei",
        "total_panel_receipts",
        "packed_0d_to_2d_receipts_evaluated",
        "route_class_evaluated_counts",
        "profiles",
        "cross_profile_deltas_vs_minipool_v3",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "report_sha256",
    }
)
_COMPARISON_INPUT_DIGESTS_KEYS: Final[frozenset[str]] = frozenset(
    {"panel", "minipool_drill", "megapool_drill", "node_distributor_drill"}
)
_COMPARISON_PROFILE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "source_kind",
        "calibration_source",
        "inventory_0d_gas",
        "ekubo_0d_gas",
        "wsteth_0d_gas",
        "first_inflow_gas_increment",
        "additional_inflow_gas_increment",
        "cold_first_overhead_gas",
        "by_bucket",
        "0d_to_2d_total",
    }
)
_COMPARISON_DELTA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "first_inflow_gas_gap",
        "additional_inflow_gas_gap",
        "two_inflow_cumulative_gas_gap",
        "win_count_delta_0d_to_2d",
        "win_share_bps_delta_0d_to_2d",
        "win_count_delta_1d",
        "win_share_bps_delta_1d",
        "win_count_delta_2d",
        "win_share_bps_delta_2d",
        "median_gas_delta_gap_1d",
        "median_gas_delta_gap_2d",
        "base_fee_savings_delta_wei_0d_to_2d",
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
# Strict JSON, zero-float, non-authority & safe filesystem helpers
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


def strict_json_loads(raw: bytes, label: str = "document") -> object:
    """Parse UTF-8 JSON while rejecting duplicate keys, floats, and NaN/Infinity."""
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_number,
            parse_float=_reject_number,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"{label} invalid strict JSON: {exc}") from exc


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
        raise ValueError(f"floating-point value forbidden at {label}")
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, float):
                raise ValueError(f"floating-point key forbidden at {label}")
            _reject_floats(item, f"{label}.{key}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _reject_floats(item, f"{label}[{idx}]")


def _has_unlocked_nested_authority(obj: object) -> bool:
    if isinstance(obj, Mapping):
        for flag in (
            "execution_eligible",
            "release_permitted",
            "promotion_evaluated",
            "counts_toward_direct_5bps_gate",
        ):
            if flag in obj and obj[flag] is not False:
                return True
        return any(_has_unlocked_nested_authority(child) for child in obj.values())
    if isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(child) for child in obj)
    return False


def _require_nested_non_authority(obj: object, label: str) -> None:
    if _has_unlocked_nested_authority(obj):
        raise ValueError(f"{label} contains unlocked authority or direct-gate flag")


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
    """Read a non-symlink regular file up to ``limit`` bytes with ``O_NOFOLLOW``."""
    _reject_symlink_ancestors(path, label)
    if path.is_symlink():
        raise ValueError(f"refusing symlink {label}: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"unable to open {label} {path}: {exc}") from exc
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{label} is not a regular file: {path}")
        if st.st_size > limit:
            raise ValueError(f"{label} exceeds bounded byte limit ({limit} bytes)")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{label} exceeds bounded byte limit ({limit} bytes)")
    return data


def _preflight_exclusive_output(out_path: Path, label: str) -> Path:
    _reject_symlink_ancestors(out_path, label)
    if out_path.is_symlink() or out_path.exists():
        raise FileExistsError(
            f"refusing to overwrite existing path or symlink ({label}): {out_path}"
        )
    parent = out_path.parent
    if parent.exists():
        _reject_symlink_ancestors(parent, f"{label} parent")
        if not parent.is_dir():
            raise ValueError(f"{label} parent is not a directory: {parent}")
    return parent


def _write_exclusive_bytes(out_path: Path, encoded: bytes, *, label: str, suffix: str) -> None:
    parent = _preflight_exclusive_output(out_path, label)
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_ancestors(parent, f"{label} parent")
    if not parent.is_dir():
        raise ValueError(f"{label} parent is not a directory: {parent}")

    with tempfile.NamedTemporaryFile(
        dir=parent, prefix=".tmp-inflow-backtest-", suffix=suffix
    ) as staged:
        staged.write(encoded)
        staged.flush()
        os.fchmod(staged.fileno(), 0o644)
        os.fsync(staged.fileno())
        os.link(staged.name, out_path)


def write_exclusive_canonical_json(
    out_path: Path,
    payload: Mapping[str, Any],
    *,
    label: str = "--out",
) -> None:
    """Atomically write canonical JSON (0644) to a new path; refuse symlinks and overwrites."""
    _reject_floats(payload, "report")
    encoded = canonical_json(payload) + b"\n"
    _write_exclusive_bytes(out_path, encoded, label=label, suffix=".json")


def write_exclusive_markdown(out_path: Path, content: str) -> None:
    """Atomically write UTF-8 Markdown (0644) to a new path; refuse symlinks and overwrites."""
    encoded = content.encode("utf-8")
    _write_exclusive_bytes(out_path, encoded, label="--markdown-out", suffix=".md")


# ---------------------------------------------------------------------------
# Pure-integer scalar validators & math helpers
# ---------------------------------------------------------------------------


def _require_strict_int(value: object, label: str, *, low: int = 0) -> int:
    if type(value) is not int:
        raise ValueError(f"{label} must be a strict int, got {type(value).__name__}")
    if value < low:
        raise ValueError(f"{label} must be >= {low}, got {value}")
    return value


def _require_opt_strict_int(value: object, label: str, *, low: int = 0) -> int | None:
    if value is None:
        return None
    return _require_strict_int(value, label, low=low)


def _require_bool(value: object, label: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{label} must be a strict bool, got {type(value).__name__}")
    return value


def _require_nonempty_str(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _require_sha256(value: object, label: str) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 64-character lowercase hex SHA-256")
    return value


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _is_nonneg_int(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_pos_int(value: object) -> bool:
    return type(value) is int and value >= 1


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _is_signed_dec_str(value: object) -> bool:
    return type(value) is str and _SIGNED_DEC_RE.fullmatch(value) is not None


def _share_bps(count: int, total: int) -> int:
    if total == 0:
        return 0
    return (count * BPS_SCALE) // total


def _burns_per_1000_blocks_bps(total_burns: int, block_span: int) -> int:
    return (total_burns * 1_000 * BPS_SCALE) // block_span


def _nearest_rank(sorted_values: Sequence[int], percentile: int) -> int:
    """Exact integer nearest-rank percentile: ``sorted[ceil(p * n / 100) - 1]``."""
    rank = max(1, -(-(percentile * len(sorted_values)) // 100))
    return sorted_values[rank - 1]


def _lower_median(values: Sequence[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    return _nearest_rank(ordered, 50)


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
# Fail-closed verified input loaders
# ---------------------------------------------------------------------------


def load_verified_panel(path: Path) -> tuple[BurnPanel, dict[str, Any]]:
    """Load and fail-closed verify an ``oasis.reth-burn-panel.v1`` JSON file."""
    raw_bytes = _read_bounded_file(path, "--panel-json")
    file_sha = sha256_hex(raw_bytes)
    parsed = strict_json_loads(raw_bytes, "--panel-json")
    if not isinstance(parsed, Mapping):
        raise ValueError("--panel-json root must be a JSON object")
    _reject_floats(parsed, "--panel-json")
    _require_nested_non_authority(parsed, "--panel-json")
    panel = load_burn_panel(parsed)
    digest_entry: dict[str, Any] = {
        "filename": path.name,
        "schema": BURN_PANEL_SCHEMA,
        "file_sha256": file_sha,
        "panel_sha256": panel.panel_sha256,
    }
    return panel, digest_entry


def load_verified_attribution(
    path: Path, *, panel: BurnPanel
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load, verify ``report_sha256``, and cross-check chain/block range against ``panel``."""
    raw_bytes = _read_bounded_file(path, "--attribution-json")
    file_sha = sha256_hex(raw_bytes)
    parsed = strict_json_loads(raw_bytes, "--attribution-json")
    if not isinstance(parsed, Mapping):
        raise ValueError("--attribution-json root must be a JSON object")
    _reject_floats(parsed, "--attribution-json")
    _require_nested_non_authority(parsed, "--attribution-json")
    if not verify_campaign_attribution_report(parsed):
        raise ValueError(
            "--attribution-json failed verify_campaign_attribution_report "
            "(schema, SHA-256 seal, authority flags, or internal sums invalid)"
        )

    doc = dict(parsed)
    if doc["chain_id"] != panel.chain_id:
        raise ValueError(
            f"--attribution-json chain_id ({doc['chain_id']}) conflicts with "
            f"panel ({panel.chain_id})"
        )

    attr_from = doc["from_block"]
    attr_to = doc["to_block"]
    if attr_from is None or attr_to is None:
        if attr_from is not None or attr_to is not None or len(panel.receipts) > 0:
            raise ValueError(
                "--attribution-json has null block bounds while panel contains receipts"
            )
        exact_match = False
    else:
        if not (panel.from_block <= attr_from <= attr_to <= panel.to_block):
            raise ValueError(
                f"--attribution-json block range [{attr_from}, {attr_to}] lies outside "
                f"panel block range [{panel.from_block}, {panel.to_block}]"
            )
        exact_match = attr_from == panel.from_block and attr_to == panel.to_block

    digest_entry: dict[str, Any] = {
        "filename": path.name,
        "schema": CAMPAIGN_ATTRIBUTION_SCHEMA,
        "file_sha256": file_sha,
        "report_sha256": doc["report_sha256"],
        "from_block": attr_from,
        "to_block": attr_to,
        "unique_receipts": doc["summary"]["unique_receipts"],
        "exact_block_range_match": exact_match,
    }
    return doc, digest_entry


def _verify_pbs_benchmark_step(
    step: object,
    *,
    expected_gas: int,
    expected_minipools: int,
    require_dust: bool,
    require_wsteth_conservation: bool,
    label: str,
) -> None:
    if not isinstance(step, Mapping):
        raise ValueError(f"{label} must be a JSON object")
    status = _require_strict_int(step.get("status"), f"{label}.status")
    if status != 1:
        raise ValueError(f"{label}.status must be 1, got {status}")
    gas_used = _require_strict_int(step.get("gas_used"), f"{label}.gas_used", low=1)
    if gas_used != expected_gas:
        raise ValueError(f"{label}.gas_used ({gas_used}) mismatches declared gas ({expected_gas})")
    if "minipools" in step:
        raw_step_mps = step["minipools"]
        if not isinstance(raw_step_mps, list) or len(raw_step_mps) != expected_minipools:
            raise ValueError(f"{label}.minipools must be a list of length {expected_minipools}")
        for idx, mp_addr in enumerate(raw_step_mps):
            _require_nonempty_str(mp_addr, f"{label}.minipools[{idx}]")
    if _require_bool(step.get("zero_wei_residuals"), f"{label}.zero_wei_residuals") is not True:
        raise ValueError(f"{label}.zero_wei_residuals must be true")
    if (
        require_dust
        and "dust_sentinel_preserved" in step
        and _require_bool(
            step["dust_sentinel_preserved"],
            f"{label}.dust_sentinel_preserved",
        )
        is not True
    ):
        raise ValueError(f"{label}.dust_sentinel_preserved must be true")
    if (
        "simulation_admitted" in step
        and _require_bool(step["simulation_admitted"], f"{label}.simulation_admitted") is not True
    ):
        raise ValueError(f"{label}.simulation_admitted must be true")
    if (
        require_wsteth_conservation
        and "wsteth_conservation_verified" in step
        and _require_bool(
            step["wsteth_conservation_verified"],
            f"{label}.wsteth_conservation_verified",
        )
        is not True
    ):
        raise ValueError(f"{label}.wsteth_conservation_verified must be true")


def _extract_verified_minipool_gas_benchmark(
    raw_bench: object,
) -> tuple[dict[str, int | None], int, int]:
    """Fail-closed verify Wave 44 ``minipool_gas_benchmark`` and extract 0d/1d/2d gas."""
    label = "pbs_drill.minipool_gas_benchmark"
    if not isinstance(raw_bench, Mapping):
        raise ValueError(f"{label} must be a JSON object")
    for flag, expected in _authority_flags().items():
        if raw_bench.get(flag) is not expected:
            raise ValueError(f"{label}.{flag} must be {expected!r}")
    if "shadow_only" in raw_bench and raw_bench["shadow_only"] is not True:
        raise ValueError(f"{label}.shadow_only must be true")
    if _require_bool(raw_bench.get("enabled"), f"{label}.enabled") is not True:
        raise ValueError(f"{label}.enabled must be true")
    if _require_bool(raw_bench.get("passed"), f"{label}.passed") is not True:
        raise ValueError(f"{label}.passed must be true")

    raw_inv = raw_bench.get("inventory")
    inv_label = f"{label}.inventory"
    if not isinstance(raw_inv, Mapping):
        raise ValueError(f"{inv_label} must be a JSON object")
    if _require_bool(raw_inv.get("benchmarked"), f"{inv_label}.benchmarked") is not True:
        raise ValueError(f"{inv_label}.benchmarked must be true")
    if _require_bool(raw_inv.get("passed"), f"{inv_label}.passed") is not True:
        raise ValueError(f"{inv_label}.passed must be true")

    inv_0d = _require_strict_int(raw_inv.get("zero_d_gas"), f"{inv_label}.zero_d_gas", low=1)
    inv_1d = _require_strict_int(raw_inv.get("one_d_gas"), f"{inv_label}.one_d_gas", low=inv_0d)
    emp_1d = _require_strict_int(
        raw_inv.get("empirical_1d_increment_gas"),
        f"{inv_label}.empirical_1d_increment_gas",
        low=0,
    )
    if emp_1d != inv_1d - inv_0d:
        raise ValueError(
            f"{inv_label}.empirical_1d_increment_gas ({emp_1d}) != "
            f"one_d_gas - zero_d_gas ({inv_1d - inv_0d})"
        )
    if "zero_d" in raw_inv:
        _verify_pbs_benchmark_step(
            raw_inv["zero_d"],
            expected_gas=inv_0d,
            expected_minipools=0,
            require_dust=True,
            require_wsteth_conservation=False,
            label=f"{inv_label}.zero_d",
        )
    if "one_d" in raw_inv:
        _verify_pbs_benchmark_step(
            raw_inv["one_d"],
            expected_gas=inv_1d,
            expected_minipools=1,
            require_dust=True,
            require_wsteth_conservation=False,
            label=f"{inv_label}.one_d",
        )

    inv_2d = _require_opt_strict_int(raw_inv.get("two_d_gas"), f"{inv_label}.two_d_gas", low=inv_1d)
    if inv_2d is None:
        for null_key in (
            "empirical_2d_increment_gas",
            "marginal_2nd_minipool_gas",
            "per_minipool_avg_2d_gas",
            "two_d",
        ):
            if null_key in raw_inv and raw_inv[null_key] is not None:
                raise ValueError(f"{inv_label}.{null_key} must be null when two_d_gas is null")
        mp_add_inc = emp_1d
    else:
        emp_2d = _require_strict_int(
            raw_inv.get("empirical_2d_increment_gas"),
            f"{inv_label}.empirical_2d_increment_gas",
            low=0,
        )
        if emp_2d != inv_2d - inv_0d:
            raise ValueError(
                f"{inv_label}.empirical_2d_increment_gas ({emp_2d}) != "
                f"two_d_gas - zero_d_gas ({inv_2d - inv_0d})"
            )
        marg_2d = _require_strict_int(
            raw_inv.get("marginal_2nd_minipool_gas"),
            f"{inv_label}.marginal_2nd_minipool_gas",
            low=0,
        )
        if marg_2d != inv_2d - inv_1d:
            raise ValueError(
                f"{inv_label}.marginal_2nd_minipool_gas ({marg_2d}) != "
                f"two_d_gas - one_d_gas ({inv_2d - inv_1d})"
            )
        if "per_minipool_avg_2d_gas" in raw_inv:
            avg_2d = _require_strict_int(
                raw_inv["per_minipool_avg_2d_gas"],
                f"{inv_label}.per_minipool_avg_2d_gas",
                low=0,
            )
            if avg_2d != emp_2d // 2:
                raise ValueError(
                    f"{inv_label}.per_minipool_avg_2d_gas ({avg_2d}) != "
                    f"empirical_2d_increment_gas // 2 ({emp_2d // 2})"
                )
        if "two_d" in raw_inv:
            _verify_pbs_benchmark_step(
                raw_inv["two_d"],
                expected_gas=inv_2d,
                expected_minipools=2,
                require_dust=True,
                require_wsteth_conservation=False,
                label=f"{inv_label}.two_d",
            )
        mp_add_inc = marg_2d

    min_mp_count = 2 if inv_2d is not None else 1
    declared_mp_count: int | None = None
    if "minipool_count" in raw_bench:
        declared_mp_count = _require_strict_int(
            raw_bench["minipool_count"], f"{label}.minipool_count", low=min_mp_count
        )
    if "minipools" in raw_bench:
        raw_mps = raw_bench["minipools"]
        if not isinstance(raw_mps, list) or len(raw_mps) < min_mp_count:
            raise ValueError(f"{label}.minipools must be a list of >= {min_mp_count} addresses")
        for idx, mp_addr in enumerate(raw_mps):
            _require_nonempty_str(mp_addr, f"{label}.minipools[{idx}]")
        if declared_mp_count is not None and len(raw_mps) != declared_mp_count:
            raise ValueError(
                f"{label}.minipool_count ({declared_mp_count}) != len(minipools) ({len(raw_mps)})"
            )

    bench_0d: dict[str, int | None] = {
        "inventory": inv_0d,
        "atomic_ekubo": None,
        "atomic_wsteth_two_hop": None,
    }
    for mode in _PBS_ATOMIC_MODES:
        raw_sec = raw_bench.get(mode)
        if raw_sec is None:
            continue
        sec_label = f"{label}.{mode}"
        if not isinstance(raw_sec, Mapping):
            raise ValueError(f"{sec_label} must be a JSON object or null")
        sec_benchmarked = _require_bool(raw_sec.get("benchmarked"), f"{sec_label}.benchmarked")
        sec_passed = _require_bool(raw_sec.get("passed"), f"{sec_label}.passed")
        if not sec_benchmarked:
            if sec_passed:
                raise ValueError(f"{sec_label}.passed cannot be true when benchmarked is false")
            continue
        if not sec_passed:
            raise ValueError(f"{sec_label}.passed must be true when benchmarked is true")
        a_0d = _require_strict_int(raw_sec.get("zero_d_gas"), f"{sec_label}.zero_d_gas", low=1)
        a_1d = _require_strict_int(raw_sec.get("one_d_gas"), f"{sec_label}.one_d_gas", low=a_0d)
        a_emp_1d = _require_strict_int(
            raw_sec.get("empirical_1d_increment_gas"),
            f"{sec_label}.empirical_1d_increment_gas",
            low=0,
        )
        if a_emp_1d != a_1d - a_0d:
            raise ValueError(
                f"{sec_label}.empirical_1d_increment_gas ({a_emp_1d}) != "
                f"one_d_gas - zero_d_gas ({a_1d - a_0d})"
            )
        require_wsteth = mode == "atomic_wsteth_two_hop"
        if "zero_d" in raw_sec:
            _verify_pbs_benchmark_step(
                raw_sec["zero_d"],
                expected_gas=a_0d,
                expected_minipools=0,
                require_dust=False,
                require_wsteth_conservation=require_wsteth,
                label=f"{sec_label}.zero_d",
            )
        if "one_d" in raw_sec:
            _verify_pbs_benchmark_step(
                raw_sec["one_d"],
                expected_gas=a_1d,
                expected_minipools=1,
                require_dust=False,
                require_wsteth_conservation=require_wsteth,
                label=f"{sec_label}.one_d",
            )
        bench_0d[mode] = a_0d

    return bench_0d, emp_1d, mp_add_inc


def _extract_drill_canonical_inflow_kind(
    provenance: Mapping[str, Any],
    *,
    label: str,
    expected_inflow_kinds: Sequence[str] | None,
) -> str | None:
    raw_mps = provenance.get("minipools_provenance")
    if raw_mps is None:
        if expected_inflow_kinds is not None:
            raise ValueError(
                f"{label} fork_provenance.minipools_provenance is required to verify "
                f"canonical_inflow_kind in {tuple(expected_inflow_kinds)}"
            )
        return None
    if not isinstance(raw_mps, list) or not raw_mps:
        if expected_inflow_kinds is not None:
            raise ValueError(
                f"{label} fork_provenance.minipools_provenance must be a non-empty list"
            )
        return None

    kinds: list[str | None] = []
    for idx, entry in enumerate(raw_mps):
        if not isinstance(entry, Mapping):
            raise ValueError(
                f"{label} fork_provenance.minipools_provenance[{idx}] must be a JSON object"
            )
        raw_kind = entry.get("canonical_inflow_kind")
        if raw_kind is not None and type(raw_kind) is not str:
            raise ValueError(
                f"{label} fork_provenance.minipools_provenance[{idx}].canonical_inflow_kind "
                "must be a string or null"
            )
        kinds.append(raw_kind)

    if expected_inflow_kinds is not None:
        allowed = frozenset(expected_inflow_kinds)
        for idx, kind in enumerate(kinds):
            if kind is None or kind not in allowed:
                raise ValueError(
                    f"{label} fork_provenance.minipools_provenance[{idx}].canonical_inflow_kind "
                    f"must be one of {sorted(allowed)}, got {kind!r}"
                )
        return kinds[0]

    unique_nonnull = {k for k in kinds if k is not None}
    if len(unique_nonnull) == 1 and len(kinds) == sum(1 for k in kinds if k is not None):
        return kinds[0]
    return None


def _load_verified_pbs_drill_with_kind(
    path: Path,
    *,
    label: str = "--pbs-drill-json",
    expected_inflow_kinds: Sequence[str] | None = None,
) -> tuple[dict[str, int | None], dict[str, Any], str | None]:
    """Load, verify ``report_sha256``, and extract verified Osaka packed 0d/1d/2d gas + kind."""
    raw_bytes = _read_bounded_file(path, label)
    file_sha = sha256_hex(raw_bytes)
    parsed = strict_json_loads(raw_bytes, label)
    if not isinstance(parsed, Mapping):
        raise ValueError(f"{label} root must be a JSON object")
    _reject_floats(parsed, label)
    _require_nested_non_authority(parsed, label)

    if parsed.get("schema") != PBS_DRILL_SCHEMA:
        raise ValueError(f"{label} schema must be {PBS_DRILL_SCHEMA!r}")
    for flag, expected in _authority_flags().items():
        if parsed.get(flag) is not expected:
            raise ValueError(f"{label} {flag} must be {expected!r}")
    if parsed.get("raw_signed_tx_redacted") is not True:
        raise ValueError(f"{label} raw_signed_tx_redacted must be true")

    report_sha = _require_sha256(parsed.get("report_sha256"), "pbs_drill.report_sha256")
    body = {k: v for k, v in parsed.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report_sha:
        raise ValueError(f"{label} report_sha256 mismatch")

    provenance = parsed.get("fork_provenance")
    summary = parsed.get("summary")
    scenarios = parsed.get("scenarios")
    if not isinstance(provenance, Mapping):
        raise ValueError(f"{label} fork_provenance must be a JSON object")
    if not isinstance(summary, Mapping):
        raise ValueError(f"{label} summary must be a JSON object")
    if not isinstance(scenarios, Mapping) or not scenarios:
        raise ValueError(f"{label} scenarios must be a non-empty JSON object")

    chain_id = _require_strict_int(provenance.get("chain_id"), "pbs_drill.fork_provenance.chain_id")
    if chain_id != CHAIN_ID:
        raise ValueError(f"{label} chain_id must be {CHAIN_ID}, got {chain_id}")
    hardfork = _require_nonempty_str(
        provenance.get("hardfork"), "pbs_drill.fork_provenance.hardfork"
    )
    fork_block_number = _require_strict_int(
        provenance.get("fork_block_number"),
        "pbs_drill.fork_provenance.fork_block_number",
        low=0,
    )
    detected_kind = _extract_drill_canonical_inflow_kind(
        provenance,
        label=label,
        expected_inflow_kinds=expected_inflow_kinds,
    )

    all_scenarios_passed = _require_bool(
        parsed.get("all_scenarios_passed"), "pbs_drill.all_scenarios_passed"
    )
    all_invariants_passed = _require_bool(
        parsed.get("all_invariants_passed"), "pbs_drill.all_invariants_passed"
    )
    collisions_admitted = _require_strict_int(
        parsed.get("self_bid_collisions_admitted"), "pbs_drill.self_bid_collisions_admitted"
    )
    if not all_scenarios_passed or not all_invariants_passed or collisions_admitted != 0:
        raise ValueError(f"{label} must pass all scenarios/invariants with 0 self-bid collisions")
    if summary.get("all_scenarios_passed") is not True:
        raise ValueError(f"{label} summary.all_scenarios_passed must be true")
    if summary.get("all_invariants_passed") is not True:
        raise ValueError(f"{label} summary.all_invariants_passed must be true")
    if summary.get("self_bid_collisions_admitted") != 0:
        raise ValueError(f"{label} summary.self_bid_collisions_admitted must be 0")

    verified_gas_samples: dict[str, list[int]] = {mode: [] for mode in _PBS_EXECUTOR_MODES}
    inventory_scenario_gas: int | None = None

    for scen_name, scen in sorted(scenarios.items()):
        clean_name = _require_nonempty_str(scen_name, "pbs_drill.scenarios key")
        if not isinstance(scen, Mapping):
            raise ValueError(f"pbs_drill.scenarios[{clean_name!r}] must be a JSON object")
        if scen.get("passed") is not True:
            raise ValueError(f"pbs_drill.scenarios[{clean_name!r}].passed must be true")
        selection = scen.get("pbs_selection")
        execution = scen.get("execution")
        if not isinstance(selection, Mapping) or not isinstance(execution, Mapping):
            raise ValueError(
                f"pbs_drill.scenarios[{clean_name!r}] missing pbs_selection or execution object"
            )
        raw_mode = selection.get("executor_mode")
        if raw_mode is not None and type(raw_mode) is not str:
            raise ValueError(
                f"pbs_drill.scenarios[{clean_name!r}].pbs_selection.executor_mode invalid"
            )

        scen_exec_executed = (
            _require_bool(
                scen["execution_executed"],
                f"pbs_drill.scenarios[{clean_name!r}].execution_executed",
            )
            if "execution_executed" in scen
            else None
        )
        exec_on_fork = (
            _require_bool(
                execution["executed_on_fork"],
                f"pbs_drill.scenarios[{clean_name!r}].execution.executed_on_fork",
            )
            if "executed_on_fork" in execution
            else None
        )
        if (
            scen_exec_executed is not None
            and exec_on_fork is not None
            and scen_exec_executed is not exec_on_fork
        ):
            raise ValueError(
                f"pbs_drill.scenarios[{clean_name!r}] execution_executed conflicts with "
                "execution.executed_on_fork"
            )
        if raw_mode == "inventory":
            if exec_on_fork is None and scen_exec_executed is None:
                raise ValueError(
                    f"pbs_drill.scenarios[{clean_name!r}] missing execution.executed_on_fork"
                )
            executed_on_fork = (
                exec_on_fork if exec_on_fork is not None else bool(scen_exec_executed)
            )
        else:
            executed_on_fork = _require_bool(
                execution.get("executed_on_fork"),
                f"pbs_drill.scenarios[{clean_name!r}].execution.executed_on_fork",
            )

        if not executed_on_fork:
            if execution.get("gas_used") is not None:
                raise ValueError(
                    f"pbs_drill.scenarios[{clean_name!r}].execution.gas_used set without execution"
                )
            continue

        status = _require_strict_int(
            execution.get("status"), f"pbs_drill.scenarios[{clean_name!r}].execution.status"
        )
        gas_used = _require_strict_int(
            execution.get("gas_used"),
            f"pbs_drill.scenarios[{clean_name!r}].execution.gas_used",
            low=1,
        )
        if raw_mode == "inventory":
            raw_zero_res = (
                _require_bool(
                    execution["zero_wei_residuals"],
                    f"pbs_drill.scenarios[{clean_name!r}].execution.zero_wei_residuals",
                )
                if "zero_wei_residuals" in execution
                else None
            )
            map_all_zero: bool | None = None
            if "residuals_wei" in execution:
                raw_res_map = execution["residuals_wei"]
                if not isinstance(raw_res_map, Mapping) or not raw_res_map:
                    raise ValueError(
                        f"pbs_drill.scenarios[{clean_name!r}].execution.residuals_wei invalid"
                    )
                res_vals: list[int] = []
                for r_key, r_val in raw_res_map.items():
                    _require_nonempty_str(
                        r_key, f"pbs_drill.scenarios[{clean_name!r}].execution.residuals_wei key"
                    )
                    if type(r_val) is int:
                        res_vals.append(r_val)
                    elif type(r_val) is str and _SIGNED_DEC_RE.fullmatch(r_val) is not None:
                        res_vals.append(int(r_val, 10))
                    else:
                        raise ValueError(
                            f"pbs_drill.scenarios[{clean_name!r}].execution.residuals_wei"
                            f"[{r_key!r}] invalid"
                        )
                map_all_zero = all(val == 0 for val in res_vals)
            if (
                raw_zero_res is not None
                and map_all_zero is not None
                and raw_zero_res is not map_all_zero
            ):
                raise ValueError(
                    f"pbs_drill.scenarios[{clean_name!r}].execution.zero_wei_residuals conflicts"
                )
            if raw_zero_res is None and map_all_zero is None:
                raise ValueError(
                    f"pbs_drill.scenarios[{clean_name!r}].execution missing residuals check"
                )
            zero_res = raw_zero_res if raw_zero_res is not None else bool(map_all_zero)
            dust_ok = (
                _require_bool(
                    execution["dust_sentinel_preserved"],
                    f"pbs_drill.scenarios[{clean_name!r}].execution.dust_sentinel_preserved",
                )
                if "dust_sentinel_preserved" in execution
                else True
            )
            if status == 1 and zero_res and dust_ok:
                verified_gas_samples["inventory"].append(gas_used)
                if clean_name == "regime_high_base_fee_inventory":
                    inventory_scenario_gas = gas_used
        else:
            zero_res = _require_bool(
                execution.get("zero_wei_residuals"),
                f"pbs_drill.scenarios[{clean_name!r}].execution.zero_wei_residuals",
            )
            if raw_mode in _PBS_ATOMIC_MODES and status == 1 and zero_res:
                verified_gas_samples[raw_mode].append(gas_used)

    extracted: dict[str, int | None] = {
        "inventory": None,
        "atomic_ekubo": None,
        "atomic_wsteth_two_hop": None,
        "minipool_gas_increment": None,
        "additional_minipool_gas_increment": None,
    }
    declared_atomic = summary.get("executed_atomic_gas_used")
    if declared_atomic is not None:
        if not isinstance(declared_atomic, Mapping) or set(declared_atomic) != set(
            _PBS_ATOMIC_MODES
        ):
            raise ValueError(
                "pbs_drill.summary.executed_atomic_gas_used must carry exact atomic mode keys"
            )
        for mode in _PBS_ATOMIC_MODES:
            declared_val = _require_opt_strict_int(
                declared_atomic[mode],
                f"pbs_drill.summary.executed_atomic_gas_used.{mode}",
                low=1,
            )
            observed = verified_gas_samples[mode]
            if declared_val is None:
                if observed:
                    raise ValueError(
                        f"pbs_drill.summary.executed_atomic_gas_used.{mode} is null despite "
                        "verified scenario execution"
                    )
            elif declared_val not in observed:
                raise ValueError(
                    f"pbs_drill.summary.executed_atomic_gas_used.{mode} ({declared_val}) does not "
                    "match any verified scenario execution"
                )
            extracted[mode] = declared_val
    else:
        for mode in _PBS_ATOMIC_MODES:
            extracted[mode] = _lower_median(verified_gas_samples[mode])

    observed_inv = verified_gas_samples["inventory"]
    if "executed_inventory_gas_used" in summary:
        declared_inv = _require_opt_strict_int(
            summary["executed_inventory_gas_used"],
            "pbs_drill.summary.executed_inventory_gas_used",
            low=1,
        )
        if declared_inv is None:
            if observed_inv:
                raise ValueError(
                    "pbs_drill.summary.executed_inventory_gas_used is null despite verified "
                    "inventory scenario execution"
                )
        else:
            if not observed_inv or declared_inv not in observed_inv:
                raise ValueError(
                    f"pbs_drill.summary.executed_inventory_gas_used ({declared_inv}) does not "
                    "match any verified inventory scenario execution"
                )
            if inventory_scenario_gas is not None and declared_inv != inventory_scenario_gas:
                raise ValueError(
                    f"pbs_drill.summary.executed_inventory_gas_used ({declared_inv}) mismatches "
                    f"regime_high_base_fee_inventory gas_used ({inventory_scenario_gas})"
                )
        extracted["inventory"] = declared_inv
    elif inventory_scenario_gas is not None:
        extracted["inventory"] = inventory_scenario_gas
    else:
        extracted["inventory"] = _lower_median(observed_inv)

    if "minipool_gas_benchmark" in parsed:
        bench_0d, emp_1d, mp_add_inc = _extract_verified_minipool_gas_benchmark(
            parsed["minipool_gas_benchmark"]
        )
        extracted["minipool_gas_increment"] = emp_1d
        extracted["additional_minipool_gas_increment"] = mp_add_inc
        for mode in _PBS_EXECUTOR_MODES:
            if bench_0d[mode] is not None:
                extracted[mode] = bench_0d[mode]
    elif expected_inflow_kinds is not None:
        raise ValueError(
            f"{label} must contain a passing minipool_gas_benchmark for source-class calibration"
        )

    digest_entry: dict[str, Any] = {
        "filename": path.name,
        "schema": PBS_DRILL_SCHEMA,
        "file_sha256": file_sha,
        "report_sha256": report_sha,
        "hardfork": hardfork,
        "fork_block_number": fork_block_number,
    }
    return extracted, digest_entry, detected_kind


def load_verified_pbs_drill(
    path: Path,
    *,
    label: str = "--pbs-drill-json",
    expected_inflow_kinds: Sequence[str] | None = None,
) -> tuple[dict[str, int | None], dict[str, Any]]:
    """Load, verify ``report_sha256``, and extract verified Osaka packed 0d/1d/2d gas."""
    extracted, digest_entry, _kind = _load_verified_pbs_drill_with_kind(
        path,
        label=label,
        expected_inflow_kinds=expected_inflow_kinds,
    )
    return extracted, digest_entry


# ---------------------------------------------------------------------------
# Pure-integer inflow-event stratification & counterfactual packed gas model
# ---------------------------------------------------------------------------


def count_minipool_inflows(receipt: ReceiptRecord) -> int:
    """Count bundled ``minipool.distributeBalance()`` inflows via ``rETH.EtherDeposited`` logs."""
    return sum(
        1
        for log in receipt.logs
        if log.address == RETH_TOKEN and log.topic0 == ETHER_DEPOSITED_TOPIC0
    )


def minipool_bucket_name(minipool_count: int) -> str:
    """Map non-negative integer ``minipool_count`` into ``0d / 1d / 2d / 3d / 4d_plus``."""
    checked = _require_strict_int(minipool_count, "minipool_count", low=0)
    if checked == 0:
        return "0d"
    if checked == 1:
        return "1d"
    if checked == 2:
        return "2d"
    if checked == 3:
        return "3d"
    return "4d_plus"


def classify_receipt_route(receipt: ReceiptRecord) -> str:
    """Classify one panel receipt using canonical Ekubo, UniV4, UniV3, and wstETH log markers."""
    has_wsteth = False
    has_direct_dex = False
    for log in receipt.logs:
        if log.address == WSTETH_TOKEN:
            has_wsteth = True
        elif (
            log.address == EKUBO_CORE
            or log.address == UNIV4_POOL_MANAGER
            or log.topic0 == UNIV3_SWAP_TOPIC0
        ):
            has_direct_dex = True
    if has_wsteth:
        return "wsteth_two_hop"
    if has_direct_dex:
        return "direct_eth_reth"
    return "inventory_only"


def _resolve_gas_parameter(
    *,
    explicit_value: int | None,
    pbs_value: int | None,
    default_value: int,
    label: str,
    low: int = 1,
) -> tuple[int, str]:
    if explicit_value is not None:
        return _require_strict_int(explicit_value, label, low=low), "cli_override"
    if pbs_value is not None:
        return _require_strict_int(pbs_value, label, low=low), "pbs_drill"
    return default_value, "default"


def compute_packed_counterfactual_gas(
    base_0d_gas: int,
    minipool_count: int,
    *,
    minipool_gas_increment: int,
    additional_minipool_gas_increment: int,
) -> int:
    """Compute pure-integer dual-tier packed gas for ``0d / 1d / 2d+`` minipools."""
    base_0d = _require_strict_int(base_0d_gas, "base_0d_gas", low=1)
    mp_count = _require_strict_int(minipool_count, "minipool_count", low=0)
    first_inc = _require_strict_int(minipool_gas_increment, "minipool_gas_increment", low=0)
    add_inc = _require_strict_int(
        additional_minipool_gas_increment,
        "additional_minipool_gas_increment",
        low=0,
    )
    if mp_count == 0:
        return base_0d
    if mp_count == 1:
        return base_0d + first_inc
    return base_0d + first_inc + (mp_count - 1) * add_inc


def _summarize_counterfactual_entries(
    rows: Sequence[tuple[int, int, int, int | None]],
) -> dict[str, Any]:
    """Summarize ``(observed_gas, our_gas, effective_gas_price_wei, base_fee_wei)`` tuples."""
    evaluated = len(rows)
    beats = 0
    deltas: list[int] = []
    base_fee_savings = 0
    effective_fee_savings = 0
    elevated_savings = 0

    for observed_gas, our_gas, effective_price, base_fee in rows:
        delta = our_gas - observed_gas
        deltas.append(delta)
        if our_gas < observed_gas:
            beats += 1
            saved_gas = observed_gas - our_gas
            effective_fee_savings += saved_gas * effective_price
            if base_fee is not None:
                bf_saving = saved_gas * base_fee
                base_fee_savings += bf_saving
                if base_fee >= ELEVATED_BASE_FEE_WEI:
                    elevated_savings += bf_saving

    return {
        "receipts_evaluated": evaluated,
        "gas_beats_observed_count": beats,
        "gas_beats_observed_share_bps": _share_bps(beats, evaluated),
        "median_gas_delta": _lower_median(deltas),
        "total_base_fee_savings_wei": str(base_fee_savings),
        "total_effective_fee_savings_wei": str(effective_fee_savings),
        "elevated_base_fee_ge_0_3_gwei_savings_wei": str(elevated_savings),
    }


def seal_inflow_event_backtest_report(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    body = {k: v for k, v in fields.items() if k != "report_sha256"}
    _reject_floats(body, "report")
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def build_inflow_event_backtest(
    *,
    panel_json: Path,
    attribution_json: Path | None = None,
    pbs_drill_json: Path | None = None,
    megapool_drill_json: Path | None = None,
    node_distributor_drill_json: Path | None = None,
    inflow_source_profile: str = "auto_from_drill",
    inventory_0d_gas: int | None = None,
    ekubo_0d_gas: int | None = None,
    wsteth_0d_gas: int | None = None,
    minipool_gas_increment: int | None = None,
    additional_minipool_gas_increment: int | None = None,
) -> dict[str, Any]:
    """Run zero-RPC pure-integer inflow-event stratification and counterfactual packed backtest."""
    if type(inflow_source_profile) is not str or (
        inflow_source_profile not in _INFLOW_SOURCE_PROFILE_SET
    ):
        raise ValueError(
            f"--inflow-source-profile must be one of {INFLOW_SOURCE_PROFILES}, "
            f"got {inflow_source_profile!r}"
        )

    panel, panel_digest = load_verified_panel(panel_json)

    attribution_digest: dict[str, Any] | None = None
    if attribution_json is not None:
        _, attribution_digest = load_verified_attribution(attribution_json, panel=panel)

    empty_pbs_gas: dict[str, int | None] = {
        "inventory": None,
        "atomic_ekubo": None,
        "atomic_wsteth_two_hop": None,
        "minipool_gas_increment": None,
        "additional_minipool_gas_increment": None,
    }

    primary_pbs: tuple[dict[str, int | None], dict[str, Any], str | None] | None = None
    if pbs_drill_json is not None:
        primary_pbs = _load_verified_pbs_drill_with_kind(pbs_drill_json, label="--pbs-drill-json")

    megapool_pbs: tuple[dict[str, int | None], dict[str, Any], str | None] | None = None
    if megapool_drill_json is not None:
        megapool_pbs = _load_verified_pbs_drill_with_kind(
            megapool_drill_json,
            label="--megapool-drill-json",
            expected_inflow_kinds=("megapool",),
        )

    nd_pbs: tuple[dict[str, int | None], dict[str, Any], str | None] | None = None
    if node_distributor_drill_json is not None:
        nd_pbs = _load_verified_pbs_drill_with_kind(
            node_distributor_drill_json,
            label="--node-distributor-drill-json",
            expected_inflow_kinds=("node_distributor",),
        )

    if inflow_source_profile == "auto_from_drill":
        def_inv_0d = DEFAULT_INVENTORY_0D_GAS
        def_ekubo_0d = DEFAULT_EKUBO_0D_GAS
        def_wsteth_0d = DEFAULT_WSTETH_0D_GAS
        def_first_inc = DEFAULT_MINIPOOL_GAS_INCREMENT
        def_add_inc = DEFAULT_ADDITIONAL_MINIPOOL_GAS_INCREMENT
        if primary_pbs is not None:
            pbs_gas, pbs_digest = primary_pbs[0], primary_pbs[1]
        elif megapool_pbs is not None and nd_pbs is None:
            pbs_gas, pbs_digest = megapool_pbs[0], megapool_pbs[1]
        elif nd_pbs is not None and megapool_pbs is None:
            pbs_gas, pbs_digest = nd_pbs[0], nd_pbs[1]
        else:
            pbs_gas, pbs_digest = empty_pbs_gas, None
    elif inflow_source_profile == "minipool_v3":
        (
            def_inv_0d,
            def_ekubo_0d,
            def_wsteth_0d,
            def_first_inc,
            def_add_inc,
        ) = WAVE48_SOURCE_PROFILE_GAS_DEFAULTS["minipool_v3"]
        if primary_pbs is not None:
            if primary_pbs[2] is not None and primary_pbs[2] not in _MINIPOOL_PROVENANCE_KINDS:
                raise ValueError(
                    f"--pbs-drill-json canonical_inflow_kind ({primary_pbs[2]!r}) conflicts "
                    "with --inflow-source-profile 'minipool_v3'"
                )
            pbs_gas, pbs_digest = primary_pbs[0], primary_pbs[1]
        else:
            pbs_gas, pbs_digest = empty_pbs_gas, None
    elif inflow_source_profile == "megapool":
        (
            def_inv_0d,
            def_ekubo_0d,
            def_wsteth_0d,
            def_first_inc,
            def_add_inc,
        ) = WAVE48_SOURCE_PROFILE_GAS_DEFAULTS["megapool"]
        if megapool_pbs is not None:
            pbs_gas, pbs_digest = megapool_pbs[0], megapool_pbs[1]
        elif primary_pbs is not None:
            if primary_pbs[2] != "megapool":
                raise ValueError(
                    f"--pbs-drill-json canonical_inflow_kind ({primary_pbs[2]!r}) conflicts "
                    "with --inflow-source-profile 'megapool'; pass --megapool-drill-json"
                )
            pbs_gas, pbs_digest = primary_pbs[0], primary_pbs[1]
        else:
            pbs_gas, pbs_digest = empty_pbs_gas, None
    else:
        (
            def_inv_0d,
            def_ekubo_0d,
            def_wsteth_0d,
            def_first_inc,
            def_add_inc,
        ) = WAVE48_SOURCE_PROFILE_GAS_DEFAULTS["node_distributor"]
        if nd_pbs is not None:
            pbs_gas, pbs_digest = nd_pbs[0], nd_pbs[1]
        elif primary_pbs is not None:
            if primary_pbs[2] != "node_distributor":
                raise ValueError(
                    f"--pbs-drill-json canonical_inflow_kind ({primary_pbs[2]!r}) conflicts "
                    "with --inflow-source-profile 'node_distributor'; pass "
                    "--node-distributor-drill-json"
                )
            pbs_gas, pbs_digest = primary_pbs[0], primary_pbs[1]
        else:
            pbs_gas, pbs_digest = empty_pbs_gas, None

    inv_0d, inv_src = _resolve_gas_parameter(
        explicit_value=inventory_0d_gas,
        pbs_value=pbs_gas["inventory"],
        default_value=def_inv_0d,
        label="--inventory-0d-gas",
    )
    ekubo_0d, ekubo_src = _resolve_gas_parameter(
        explicit_value=ekubo_0d_gas,
        pbs_value=pbs_gas["atomic_ekubo"],
        default_value=def_ekubo_0d,
        label="--ekubo-0d-gas",
    )
    wsteth_0d, wsteth_src = _resolve_gas_parameter(
        explicit_value=wsteth_0d_gas,
        pbs_value=pbs_gas["atomic_wsteth_two_hop"],
        default_value=def_wsteth_0d,
        label="--wsteth-0d-gas",
    )
    mp_inc, mp_inc_src = _resolve_gas_parameter(
        explicit_value=minipool_gas_increment,
        pbs_value=pbs_gas["minipool_gas_increment"],
        default_value=def_first_inc,
        label="--minipool-gas-increment",
        low=0,
    )
    if additional_minipool_gas_increment is not None:
        mp_add_inc = _require_strict_int(
            additional_minipool_gas_increment,
            "--additional-minipool-gas-increment",
            low=0,
        )
        mp_add_inc_src = "cli_override"
    elif minipool_gas_increment is not None:
        mp_add_inc = mp_inc
        mp_add_inc_src = "cli_override"
    elif pbs_gas["additional_minipool_gas_increment"] is not None:
        mp_add_inc = _require_strict_int(
            pbs_gas["additional_minipool_gas_increment"],
            "--additional-minipool-gas-increment",
            low=0,
        )
        mp_add_inc_src = "pbs_drill"
    else:
        mp_add_inc = def_add_inc
        mp_add_inc_src = "default"

    gas_model: dict[str, Any] = {
        "inventory_0d_gas": inv_0d,
        "ekubo_0d_gas": ekubo_0d,
        "wsteth_0d_gas": wsteth_0d,
        "minipool_gas_increment": mp_inc,
        "additional_minipool_gas_increment": mp_add_inc,
        "inventory_0d_gas_source": inv_src,
        "ekubo_0d_gas_source": ekubo_src,
        "wsteth_0d_gas_source": wsteth_src,
        "minipool_gas_increment_source": mp_inc_src,
        "additional_minipool_gas_increment_source": mp_add_inc_src,
        "elevated_base_fee_threshold_wei": ELEVATED_BASE_FEE_WEI,
        "counterfactual_caveat": COUNTERFACTUAL_CAVEAT,
    }

    # Index burns by tx_hash for exact tx_index, summed rETH/ETH amounts, and fallback base_fee.
    tx_index_by_hash: dict[str, int] = {}
    reth_sum_by_hash: Counter[str] = Counter()
    eth_sum_by_hash: Counter[str] = Counter()
    burn_base_fee_by_hash: dict[str, int | None] = {}
    burns_per_block: Counter[int] = Counter()

    tx_index_0 = 0
    tx_index_1_to_3 = 0
    tx_index_4_to_10 = 0
    tx_index_gt_10 = 0

    for burn in panel.burns:
        tx_index_by_hash[burn.tx_hash] = burn.tx_index
        reth_sum_by_hash[burn.tx_hash] += burn.reth_wei
        eth_sum_by_hash[burn.tx_hash] += burn.eth_wei
        if burn.tx_hash not in burn_base_fee_by_hash or burn_base_fee_by_hash[burn.tx_hash] is None:
            burn_base_fee_by_hash[burn.tx_hash] = burn.base_fee_wei
        burns_per_block[burn.block_number] += 1
        if burn.tx_index == 0:
            tx_index_0 += 1
        elif burn.tx_index <= 3:
            tx_index_1_to_3 += 1
        elif burn.tx_index <= 10:
            tx_index_4_to_10 += 1
        else:
            tx_index_gt_10 += 1

    block_span = panel.to_block - panel.from_block + 1
    total_burns = len(panel.burns)
    unique_burn_blocks = len(burns_per_block)
    multi_burn_blocks = sum(1 for count in burns_per_block.values() if count >= 2)

    burn_clustering: dict[str, Any] = {
        "total_burns": total_burns,
        "unique_burn_blocks": unique_burn_blocks,
        "multi_burn_blocks": multi_burn_blocks,
        "tx_index_0_count": tx_index_0,
        "tx_index_1_to_3_count": tx_index_1_to_3,
        "tx_index_4_to_10_count": tx_index_4_to_10,
        "tx_index_gt_10_count": tx_index_gt_10,
        "block_span": block_span,
        "burns_per_1000_blocks_bps": _burns_per_1000_blocks_bps(total_burns, block_span),
    }

    # Stratify receipts by minipool inflow count and evaluate counterfactual packed gas edge.
    bucket_gas_used: dict[str, list[int]] = {b: [] for b in MINIPOOL_BUCKETS}
    bucket_base_fees: dict[str, list[int]] = {b: [] for b in MINIPOOL_BUCKETS}
    bucket_priority_fees: dict[str, list[int]] = {b: [] for b in MINIPOOL_BUCKETS}
    bucket_reth_burned: dict[str, int] = dict.fromkeys(MINIPOOL_BUCKETS, 0)
    bucket_eth_redeemed: dict[str, int] = dict.fromkeys(MINIPOOL_BUCKETS, 0)
    bucket_total_priority_paid: dict[str, int] = dict.fromkeys(MINIPOOL_BUCKETS, 0)
    bucket_tx0_count: dict[str, int] = dict.fromkeys(MINIPOOL_BUCKETS, 0)
    bucket_tx_le3_count: dict[str, int] = dict.fromkeys(MINIPOOL_BUCKETS, 0)

    cf_rows_by_bucket: dict[str, list[tuple[int, int, int, int | None]]] = {
        b: [] for b in PACKED_EVALUATED_BUCKETS
    }
    cf_rows_all: list[tuple[int, int, int, int | None]] = []
    cf_route_counts: dict[str, int] = dict.fromkeys(COUNTERFACTUAL_ROUTE_CLASSES, 0)

    base_0d_gas_by_route: dict[str, int] = {
        "inventory_only": inv_0d,
        "direct_eth_reth": ekubo_0d,
        "wsteth_two_hop": wsteth_0d,
    }

    for receipt in panel.receipts:
        minipool_count = count_minipool_inflows(receipt)
        bucket = minipool_bucket_name(minipool_count)
        tx_index = tx_index_by_hash[receipt.tx_hash]

        base_fee = (
            receipt.base_fee_wei
            if receipt.base_fee_wei is not None
            else burn_base_fee_by_hash.get(receipt.tx_hash)
        )
        if base_fee is not None and receipt.effective_gas_price_wei < base_fee:
            raise ValueError(
                f"receipt {receipt.tx_hash} effective_gas_price_wei "
                f"({receipt.effective_gas_price_wei}) < base_fee_wei ({base_fee})"
            )
        priority_fee: int | None
        if receipt.priority_fee_wei is not None:
            if (
                base_fee is not None
                and base_fee + receipt.priority_fee_wei != receipt.effective_gas_price_wei
            ):
                raise ValueError(
                    f"receipt {receipt.tx_hash} base_fee_wei ({base_fee}) + priority_fee_wei "
                    f"({receipt.priority_fee_wei}) != effective_gas_price_wei "
                    f"({receipt.effective_gas_price_wei})"
                )
            priority_fee = receipt.priority_fee_wei
        elif base_fee is not None:
            priority_fee = receipt.effective_gas_price_wei - base_fee
        else:
            priority_fee = None

        bucket_gas_used[bucket].append(receipt.gas_used)
        bucket_reth_burned[bucket] += reth_sum_by_hash[receipt.tx_hash]
        bucket_eth_redeemed[bucket] += eth_sum_by_hash[receipt.tx_hash]
        if base_fee is not None:
            bucket_base_fees[bucket].append(base_fee)
        if priority_fee is not None:
            bucket_priority_fees[bucket].append(priority_fee)
            bucket_total_priority_paid[bucket] += receipt.gas_used * priority_fee
        if tx_index == 0:
            bucket_tx0_count[bucket] += 1
        if tx_index <= 3:
            bucket_tx_le3_count[bucket] += 1

        if bucket in _PACKED_EVALUATED_BUCKET_SET:
            route_class = classify_receipt_route(receipt)
            cf_route_counts[route_class] += 1
            our_gas = compute_packed_counterfactual_gas(
                base_0d_gas_by_route[route_class],
                minipool_count,
                minipool_gas_increment=mp_inc,
                additional_minipool_gas_increment=mp_add_inc,
            )
            row = (receipt.gas_used, our_gas, receipt.effective_gas_price_wei, base_fee)
            cf_rows_by_bucket[bucket].append(row)
            cf_rows_all.append(row)

    total_receipts = len(panel.receipts)
    inflow_buckets: dict[str, dict[str, Any]] = {}
    for bucket in MINIPOOL_BUCKETS:
        rcount = len(bucket_gas_used[bucket])
        inflow_buckets[bucket] = {
            "receipts_count": rcount,
            "share_bps": _share_bps(rcount, total_receipts),
            "total_reth_burned_wei": str(bucket_reth_burned[bucket]),
            "total_eth_redeemed_wei": str(bucket_eth_redeemed[bucket]),
            "gas_used_stats": _integer_quantiles(bucket_gas_used[bucket]),
            "median_base_fee_wei": _lower_median(bucket_base_fees[bucket]),
            "median_priority_fee_wei": _lower_median(bucket_priority_fees[bucket]),
            "total_priority_fee_wei": str(bucket_total_priority_paid[bucket]),
            "top_of_block_tx_index_0_count": bucket_tx0_count[bucket],
            "early_block_tx_index_le_3_count": bucket_tx_le3_count[bucket],
        }

    c0 = inflow_buckets["0d"]["receipts_count"]
    c1 = inflow_buckets["1d"]["receipts_count"]
    c2 = inflow_buckets["2d"]["receipts_count"]
    bundled = total_receipts - c0
    cov_0d_1d = c0 + c1
    cov_0d_1d_2d = c0 + c1 + c2
    dominant_bucket: str | None = (
        None
        if total_receipts == 0
        else max(MINIPOOL_BUCKETS, key=lambda b: inflow_buckets[b]["receipts_count"])
    )

    inflow_dominance: dict[str, Any] = {
        "total_receipts": total_receipts,
        "zero_minipool_receipts": c0,
        "zero_minipool_share_bps": _share_bps(c0, total_receipts),
        "bundled_minipool_receipts": bundled,
        "bundled_minipool_share_bps": _share_bps(bundled, total_receipts),
        "single_minipool_receipts": c1,
        "single_minipool_share_bps": _share_bps(c1, total_receipts),
        "packed_0d_1d_coverage_receipts": cov_0d_1d,
        "packed_0d_1d_coverage_bps": _share_bps(cov_0d_1d, total_receipts),
        "packed_0d_1d_2d_coverage_receipts": cov_0d_1d_2d,
        "packed_0d_1d_2d_coverage_bps": _share_bps(cov_0d_1d_2d, total_receipts),
        "dominant_minipool_bucket": dominant_bucket,
    }

    counterfactual_packed_gas_edge: dict[str, Any] = {
        "is_counterfactual": True,
        "executable_profit_guarantee": False,
        "disclaimer": COUNTERFACTUAL_CAVEAT,
        "elevated_base_fee_threshold_wei": ELEVATED_BASE_FEE_WEI,
        "route_class_evaluated_counts": cf_route_counts,
        "by_bucket": {
            b: _summarize_counterfactual_entries(cf_rows_by_bucket[b])
            for b in PACKED_EVALUATED_BUCKETS
        },
        "0d_to_2d_total": _summarize_counterfactual_entries(cf_rows_all),
    }

    report = seal_inflow_event_backtest_report(
        {
            "schema": INFLOW_EVENT_BACKTEST_SCHEMA,
            "chain_id": CHAIN_ID,
            "requests_used": 0,
            "from_block": panel.from_block,
            "to_block": panel.to_block,
            "block_span": block_span,
            "panel_sha256": panel.panel_sha256,
            "input_digests": {
                "panel": panel_digest,
                "attribution": attribution_digest,
                "pbs_drill": pbs_digest,
            },
            "gas_model": gas_model,
            "inflow_dominance": inflow_dominance,
            "inflow_buckets": inflow_buckets,
            "burn_clustering": burn_clustering,
            "counterfactual_packed_gas_edge": counterfactual_packed_gas_edge,
            **_authority_flags(),
        }
    )
    if not verify_reth_inflow_backtest_report(report):
        raise ValueError("internal self-verification of inflow-event backtest report failed")
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier for ``oasis.reth-inflow-event-backtest.v1``
# ---------------------------------------------------------------------------


def _verify_gas_quantiles(raw: object, expected_n: int) -> bool:
    if not isinstance(raw, Mapping) or set(raw) != _GAS_QUANTILE_KEYS:
        return False
    n = raw["n"]
    if type(n) is not int or n != expected_n:
        return False
    raw_vals: list[object] = [raw[k] for k in ("min", "p25", "median", "p75", "max")]
    if n == 0:
        return all(v is None for v in raw_vals)
    parsed: list[int] = []
    for v in raw_vals:
        if type(v) is not int or v < 1:
            return False
        parsed.append(v)
    return parsed[0] <= parsed[1] <= parsed[2] <= parsed[3] <= parsed[4]


def _verify_input_digests(
    raw: object,
    *,
    expected_panel_sha256: str,
    from_block: int,
    to_block: int,
) -> bool:
    if not isinstance(raw, Mapping) or set(raw) != _INPUT_DIGESTS_KEYS:
        return False
    panel_dig = raw["panel"]
    if (
        not isinstance(panel_dig, Mapping)
        or set(panel_dig) != _PANEL_DIGEST_KEYS
        or type(panel_dig["filename"]) is not str
        or not panel_dig["filename"].strip()
        or panel_dig["schema"] != BURN_PANEL_SCHEMA
        or not _is_sha256(panel_dig["file_sha256"])
        or panel_dig["panel_sha256"] != expected_panel_sha256
    ):
        return False

    attr_dig = raw["attribution"]
    if attr_dig is not None:
        if (
            not isinstance(attr_dig, Mapping)
            or set(attr_dig) != _ATTRIBUTION_DIGEST_KEYS
            or type(attr_dig["filename"]) is not str
            or not attr_dig["filename"].strip()
            or attr_dig["schema"] != CAMPAIGN_ATTRIBUTION_SCHEMA
            or not _is_sha256(attr_dig["file_sha256"])
            or not _is_sha256(attr_dig["report_sha256"])
            or not _is_nonneg_int(attr_dig["unique_receipts"])
            or type(attr_dig["exact_block_range_match"]) is not bool
        ):
            return False
        af, at = attr_dig["from_block"], attr_dig["to_block"]
        if af is None or at is None:
            if af is not None or at is not None or attr_dig["exact_block_range_match"]:
                return False
        else:
            if (
                not _is_nonneg_int(af)
                or not _is_nonneg_int(at)
                or not (from_block <= af <= at <= to_block)
            ):
                return False
            if attr_dig["exact_block_range_match"] is not (af == from_block and at == to_block):
                return False

    pbs_dig = raw["pbs_drill"]
    if pbs_dig is None:
        return True
    return (
        isinstance(pbs_dig, Mapping)
        and set(pbs_dig) == _PBS_DIGEST_KEYS
        and type(pbs_dig["filename"]) is str
        and bool(pbs_dig["filename"].strip())
        and pbs_dig["schema"] == PBS_DRILL_SCHEMA
        and _is_sha256(pbs_dig["file_sha256"])
        and _is_sha256(pbs_dig["report_sha256"])
        and type(pbs_dig["hardfork"]) is str
        and bool(pbs_dig["hardfork"].strip())
        and _is_nonneg_int(pbs_dig["fork_block_number"])
    )


def _verify_gas_model(raw: object) -> bool:
    if not isinstance(raw, Mapping):
        return False
    keys = set(raw)
    if keys == _GAS_MODEL_LEGACY_KEYS:
        has_dual_tier = False
    elif keys == _GAS_MODEL_KEYS:
        has_dual_tier = True
    else:
        return False
    base_ok = (
        _is_pos_int(raw["inventory_0d_gas"])
        and _is_pos_int(raw["ekubo_0d_gas"])
        and _is_pos_int(raw["wsteth_0d_gas"])
        and _is_nonneg_int(raw["minipool_gas_increment"])
        and raw["inventory_0d_gas_source"] in _GAS_0D_SOURCES
        and raw["ekubo_0d_gas_source"] in _GAS_0D_SOURCES
        and raw["wsteth_0d_gas_source"] in _GAS_0D_SOURCES
        and raw["minipool_gas_increment_source"] in _GAS_INCREMENT_SOURCES
        and type(raw["elevated_base_fee_threshold_wei"]) is int
        and raw["elevated_base_fee_threshold_wei"] == ELEVATED_BASE_FEE_WEI
        and type(raw["counterfactual_caveat"]) is str
        and bool(raw["counterfactual_caveat"].strip())
    )
    if not base_ok:
        return False
    if has_dual_tier:
        return (
            _is_nonneg_int(raw["additional_minipool_gas_increment"])
            and raw["additional_minipool_gas_increment_source"] in _GAS_INCREMENT_SOURCES
        )
    return True


def _verify_counterfactual_entry(raw: object) -> tuple[int, int, int, int, int] | None:
    if not isinstance(raw, Mapping) or set(raw) != _COUNTERFACTUAL_ENTRY_KEYS:
        return None
    evaluated = raw["receipts_evaluated"]
    beats = raw["gas_beats_observed_count"]
    share_bps = raw["gas_beats_observed_share_bps"]
    median_delta = raw["median_gas_delta"]
    bf_str = raw["total_base_fee_savings_wei"]
    eff_str = raw["total_effective_fee_savings_wei"]
    elev_str = raw["elevated_base_fee_ge_0_3_gwei_savings_wei"]

    if (
        not _is_nonneg_int(evaluated)
        or not _is_nonneg_int(beats)
        or beats > evaluated
        or type(share_bps) is not int
        or share_bps != _share_bps(beats, evaluated)
        or not _is_nonneg_dec_str(bf_str)
        or not _is_nonneg_dec_str(eff_str)
        or not _is_nonneg_dec_str(elev_str)
    ):
        return None
    if evaluated == 0:
        if median_delta is not None:
            return None
    elif type(median_delta) is not int:
        return None

    bf_val = int(bf_str, 10)
    eff_val = int(eff_str, 10)
    elev_val = int(elev_str, 10)
    if not (0 <= elev_val <= bf_val <= eff_val):
        return None
    if beats == 0 and (bf_val != 0 or eff_val != 0 or elev_val != 0):
        return None
    return evaluated, beats, bf_val, eff_val, elev_val


def verify_reth_inflow_backtest_report(report: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-inflow-event-backtest.v1`` schema, sums, and seal."""
    if not isinstance(report, Mapping) or _contains_float(report):
        return False
    if _has_unlocked_nested_authority(report):
        return False
    if set(report) != _REPORT_KEYS:
        return False
    if report["schema"] != INFLOW_EVENT_BACKTEST_SCHEMA:
        return False
    if type(report["chain_id"]) is not int or report["chain_id"] != CHAIN_ID:
        return False
    if type(report["requests_used"]) is not int or report["requests_used"] != 0:
        return False
    for flag, expected in _authority_flags().items():
        if report[flag] is not expected:
            return False

    report_sha = report["report_sha256"]
    panel_sha = report["panel_sha256"]
    if not _is_sha256(report_sha) or not _is_sha256(panel_sha):
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report_sha:
        return False

    from_block = report["from_block"]
    to_block = report["to_block"]
    block_span = report["block_span"]
    if (
        not _is_nonneg_int(from_block)
        or not _is_nonneg_int(to_block)
        or not _is_pos_int(block_span)
        or from_block > to_block
        or block_span != to_block - from_block + 1
    ):
        return False

    if not _verify_input_digests(
        report["input_digests"],
        expected_panel_sha256=panel_sha,
        from_block=from_block,
        to_block=to_block,
    ):
        return False
    if not _verify_gas_model(report["gas_model"]):
        return False

    # Verify inflow_dominance & inflow_buckets cross-consistency.
    dom = report["inflow_dominance"]
    buckets = report["inflow_buckets"]
    if (
        not isinstance(dom, Mapping)
        or set(dom) != _INFLOW_DOMINANCE_KEYS
        or not isinstance(buckets, Mapping)
        or set(buckets) != _MINIPOOL_BUCKET_SET
    ):
        return False
    total_receipts = dom["total_receipts"]
    if not _is_nonneg_int(total_receipts):
        return False

    bucket_counts: dict[str, int] = {}
    for b_name in MINIPOOL_BUCKETS:
        b = buckets[b_name]
        if not isinstance(b, Mapping) or set(b) != _INFLOW_BUCKET_KEYS:
            return False
        rcount = b["receipts_count"]
        share = b["share_bps"]
        tx0 = b["top_of_block_tx_index_0_count"]
        tx_le3 = b["early_block_tx_index_le_3_count"]
        med_bf = b["median_base_fee_wei"]
        med_pf = b["median_priority_fee_wei"]
        if (
            not _is_nonneg_int(rcount)
            or type(share) is not int
            or share != _share_bps(rcount, total_receipts)
            or not _is_nonneg_dec_str(b["total_reth_burned_wei"])
            or not _is_nonneg_dec_str(b["total_eth_redeemed_wei"])
            or not _is_nonneg_dec_str(b["total_priority_fee_wei"])
            or not _verify_gas_quantiles(b["gas_used_stats"], rcount)
            or not (med_bf is None or _is_nonneg_int(med_bf))
            or not (med_pf is None or _is_nonneg_int(med_pf))
            or not _is_nonneg_int(tx0)
            or not _is_nonneg_int(tx_le3)
            or not (0 <= tx0 <= tx_le3 <= rcount)
        ):
            return False
        if rcount == 0 and (
            b["total_reth_burned_wei"] != "0"
            or b["total_eth_redeemed_wei"] != "0"
            or b["total_priority_fee_wei"] != "0"
            or med_bf is not None
            or med_pf is not None
        ):
            return False
        bucket_counts[b_name] = rcount

    c0 = bucket_counts["0d"]
    c1 = bucket_counts["1d"]
    c2 = bucket_counts["2d"]
    c3 = bucket_counts["3d"]
    c4 = bucket_counts["4d_plus"]
    if c0 + c1 + c2 + c3 + c4 != total_receipts:
        return False

    bundled = total_receipts - c0
    cov_01 = c0 + c1
    cov_012 = c0 + c1 + c2
    expected_dom_bucket = (
        None if total_receipts == 0 else max(MINIPOOL_BUCKETS, key=lambda b: bucket_counts[b])
    )
    if (
        type(dom["zero_minipool_receipts"]) is not int
        or dom["zero_minipool_receipts"] != c0
        or type(dom["zero_minipool_share_bps"]) is not int
        or dom["zero_minipool_share_bps"] != _share_bps(c0, total_receipts)
        or type(dom["bundled_minipool_receipts"]) is not int
        or dom["bundled_minipool_receipts"] != bundled
        or type(dom["bundled_minipool_share_bps"]) is not int
        or dom["bundled_minipool_share_bps"] != _share_bps(bundled, total_receipts)
        or type(dom["single_minipool_receipts"]) is not int
        or dom["single_minipool_receipts"] != c1
        or type(dom["single_minipool_share_bps"]) is not int
        or dom["single_minipool_share_bps"] != _share_bps(c1, total_receipts)
        or type(dom["packed_0d_1d_coverage_receipts"]) is not int
        or dom["packed_0d_1d_coverage_receipts"] != cov_01
        or type(dom["packed_0d_1d_coverage_bps"]) is not int
        or dom["packed_0d_1d_coverage_bps"] != _share_bps(cov_01, total_receipts)
        or type(dom["packed_0d_1d_2d_coverage_receipts"]) is not int
        or dom["packed_0d_1d_2d_coverage_receipts"] != cov_012
        or type(dom["packed_0d_1d_2d_coverage_bps"]) is not int
        or dom["packed_0d_1d_2d_coverage_bps"] != _share_bps(cov_012, total_receipts)
        or dom["dominant_minipool_bucket"] != expected_dom_bucket
    ):
        return False

    # Verify burn_clustering.
    cl = report["burn_clustering"]
    if not isinstance(cl, Mapping) or set(cl) != _BURN_CLUSTERING_KEYS:
        return False
    tb = cl["total_burns"]
    ub = cl["unique_burn_blocks"]
    mb = cl["multi_burn_blocks"]
    ti0 = cl["tx_index_0_count"]
    ti13 = cl["tx_index_1_to_3_count"]
    ti410 = cl["tx_index_4_to_10_count"]
    tigt10 = cl["tx_index_gt_10_count"]
    cl_span = cl["block_span"]
    rate_bps = cl["burns_per_1000_blocks_bps"]
    if (
        not _is_nonneg_int(tb)
        or tb < total_receipts
        or not _is_nonneg_int(ub)
        or not _is_nonneg_int(mb)
        or not _is_nonneg_int(ti0)
        or not _is_nonneg_int(ti13)
        or not _is_nonneg_int(ti410)
        or not _is_nonneg_int(tigt10)
        or type(cl_span) is not int
        or cl_span != block_span
        or ub > tb
        or ub > block_span
        or mb > ub
        or ub + mb > tb
        or (tb > ub) != (mb > 0)
        or ti0 + ti13 + ti410 + tigt10 != tb
        or type(rate_bps) is not int
        or rate_bps != _burns_per_1000_blocks_bps(tb, block_span)
    ):
        return False

    # Verify counterfactual_packed_gas_edge.
    cf = report["counterfactual_packed_gas_edge"]
    if not isinstance(cf, Mapping) or set(cf) != _COUNTERFACTUAL_KEYS:
        return False
    if (
        cf["is_counterfactual"] is not True
        or cf["executable_profit_guarantee"] is not False
        or type(cf["disclaimer"]) is not str
        or not cf["disclaimer"].strip()
        or type(cf["elevated_base_fee_threshold_wei"]) is not int
        or cf["elevated_base_fee_threshold_wei"] != ELEVATED_BASE_FEE_WEI
    ):
        return False

    rc_counts = cf["route_class_evaluated_counts"]
    if not isinstance(rc_counts, Mapping) or set(rc_counts) != _COUNTERFACTUAL_ROUTE_CLASS_SET:
        return False
    if any(not _is_nonneg_int(rc_counts[rc]) for rc in COUNTERFACTUAL_ROUTE_CLASSES):
        return False
    rc_sum = sum(rc_counts[rc] for rc in COUNTERFACTUAL_ROUTE_CLASSES)

    by_bucket = cf["by_bucket"]
    if not isinstance(by_bucket, Mapping) or set(by_bucket) != _PACKED_EVALUATED_BUCKET_SET:
        return False
    sum_eval = 0
    sum_beats = 0
    sum_bf = 0
    sum_eff = 0
    sum_elev = 0
    for b_name in PACKED_EVALUATED_BUCKETS:
        parsed_entry = _verify_counterfactual_entry(by_bucket[b_name])
        if parsed_entry is None:
            return False
        ev, bt, bf, eff, elev = parsed_entry
        if ev != bucket_counts[b_name]:
            return False
        sum_eval += ev
        sum_beats += bt
        sum_bf += bf
        sum_eff += eff
        sum_elev += elev

    parsed_total = _verify_counterfactual_entry(cf["0d_to_2d_total"])
    if parsed_total is None:
        return False
    tot_ev, tot_bt, tot_bf, tot_eff, tot_elev = parsed_total
    return (
        tot_ev == cov_012
        and tot_ev == sum_eval
        and tot_ev == rc_sum
        and tot_bt == sum_beats
        and tot_bf == sum_bf
        and tot_eff == sum_eff
        and tot_elev == sum_elev
    )


# ---------------------------------------------------------------------------
# Deterministic zero-float Markdown executive summary renderer
# ---------------------------------------------------------------------------


def _fmt_bps_pct(bps: int) -> str:
    sign = "-" if bps < 0 else ""
    mag = abs(bps)
    return f"{sign}{mag // 100}.{mag % 100:02d}% ({bps} bps)"


def _fmt_wei_eth(wei_str: str, *, display_decimals: int = 6) -> str:
    wei = int(wei_str, 10)
    scale = 10 ** (18 - display_decimals)
    scaled = wei // scale
    unit = 10**display_decimals
    return f"{scaled // unit:,}.{scaled % unit:0{display_decimals}d}"


def _fmt_gwei_or_na(wei: int | None) -> str:
    if wei is None:
        return "N/A"
    # Exact 3-decimal Gwei formatting using integer arithmetic only (zero floats).
    milli_gwei = wei // 1_000_000
    return f"{milli_gwei // 1_000:,}.{milli_gwei % 1_000:03d} Gwei"


def _fmt_int_or_na(value: int | None) -> str:
    return "N/A" if value is None else f"{value:,}"


def _fmt_signed_int_or_na(value: int | None) -> str:
    if value is None:
        return "N/A"
    if value > 0:
        return f"+{value:,}"
    return f"{value:,}"


def _fmt_rate_per_1000_blocks(rate_bps: int) -> str:
    return f"{rate_bps // BPS_SCALE:,}.{(rate_bps % BPS_SCALE) // 100:02d} ({rate_bps:,} bps)"


def render_inflow_event_backtest_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic zero-float Markdown executive summary from a verified report."""
    if not verify_reth_inflow_backtest_report(report):
        raise ValueError("refusing to render Markdown for unverified inflow-event backtest report")

    dom = report["inflow_dominance"]
    buckets = report["inflow_buckets"]
    cl = report["burn_clustering"]
    gm = report["gas_model"]
    cf = report["counterfactual_packed_gas_edge"]
    cf_tot = cf["0d_to_2d_total"]
    digests = report["input_digests"]

    dom_bucket = dom["dominant_minipool_bucket"]
    dom_bucket_str = "N/A" if dom_bucket is None else f"`{dom_bucket}`"

    lines: list[str] = [
        "# Rocket Pool rETH Inflow-Event (0d-4+d) Stratification & Counterfactual Gas Backtest",
        "",
        (
            f"- Schema: `{report['schema']}` | Chain ID: `{report['chain_id']}` | "
            f"Requests Used: `{report['requests_used']}` (Zero-RPC Offline)"
        ),
        (
            f"- Block Window: `{report['from_block']:,}` .. `{report['to_block']:,}` "
            f"(span: `{report['block_span']:,}` blocks)"
        ),
        f"- Report SHA-256: `{report['report_sha256']}`",
        f"- Panel SHA-256: `{report['panel_sha256']}`",
        (
            "- Authority & Gate Boundary: `execution_eligible=false` | `release_permitted=false` | "
            "`promotion_evaluated=false` | `counts_toward_direct_5bps_gate=false`"
        ),
        f"- Counterfactual Disclaimer: {cf['disclaimer']}",
        "",
        "## 1. Headline Inflow-Event Dominance",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Total Sampled Burn Receipts | `{dom['total_receipts']:,}` |",
        (
            f"| Zero-Minipool (`0d`) Receipts | `{dom['zero_minipool_receipts']:,}` — "
            f"{_fmt_bps_pct(dom['zero_minipool_share_bps'])} |"
        ),
        (
            f"| Bundled Minipool Dominance (`1d+`) | `{dom['bundled_minipool_receipts']:,}` — "
            f"{_fmt_bps_pct(dom['bundled_minipool_share_bps'])} |"
        ),
        (
            f"| Single-Minipool (`1d`) Receipts | `{dom['single_minipool_receipts']:,}` — "
            f"{_fmt_bps_pct(dom['single_minipool_share_bps'])} |"
        ),
        (
            f"| Packed `0d + 1d` Coverage | `{dom['packed_0d_1d_coverage_receipts']:,}` — "
            f"{_fmt_bps_pct(dom['packed_0d_1d_coverage_bps'])} |"
        ),
        (
            f"| Packed `0d + 1d + 2d` Coverage | `{dom['packed_0d_1d_2d_coverage_receipts']:,}` — "
            f"{_fmt_bps_pct(dom['packed_0d_1d_2d_coverage_bps'])} |"
        ),
        f"| Dominant Minipool Bucket | {dom_bucket_str} |",
        "",
        "## 2. Inflow-Event Bucket Stratification (`0d / 1d / 2d / 3d / 4d_plus`)",
        "",
        (
            "| Bucket | Receipts | Share | rETH Burned | ETH Redeemed | Gas Min / Med / Max | "
            "Med BaseFee | Med PriorityFee | Total Priority Paid (ETH) | "
            "`tx_index=0` | `tx_index<=3` |"
        ),
        "| --- | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |",
    ]

    for b_name in MINIPOOL_BUCKETS:
        b = buckets[b_name]
        gs = b["gas_used_stats"]
        gas_range = (
            f"{_fmt_int_or_na(gs['min'])} / {_fmt_int_or_na(gs['median'])} / "
            f"{_fmt_int_or_na(gs['max'])}"
        )
        lines.append(
            f"| `{b_name}` | {b['receipts_count']:,} | {_fmt_bps_pct(b['share_bps'])} | "
            f"{_fmt_wei_eth(b['total_reth_burned_wei'], display_decimals=4)} | "
            f"{_fmt_wei_eth(b['total_eth_redeemed_wei'], display_decimals=4)} | "
            f"{gas_range} | {_fmt_gwei_or_na(b['median_base_fee_wei'])} | "
            f"{_fmt_gwei_or_na(b['median_priority_fee_wei'])} | "
            f"{_fmt_wei_eth(b['total_priority_fee_wei'], display_decimals=6)} | "
            f"{b['top_of_block_tx_index_0_count']:,} | "
            f"{b['early_block_tx_index_le_3_count']:,} |"
        )

    mp_gas_summary = (
        f"`minipool_gas_increment={gm['minipool_gas_increment']:,}` "
        f"(1st, `{gm['minipool_gas_increment_source']}`), "
        f"`additional_minipool_gas_increment={gm['additional_minipool_gas_increment']:,}` "
        f"(2nd+, `{gm['additional_minipool_gas_increment_source']}`)"
        if "additional_minipool_gas_increment" in gm
        else (
            f"`minipool_gas_increment={gm['minipool_gas_increment']:,}` "
            f"(`{gm['minipool_gas_increment_source']}`)"
        )
    )

    lines.extend(
        [
            "",
            "## 3. Burn Clustering & Block-Position Telemetry (All Panel Burns)",
            "",
            "| Metric | Value |",
            "| --- | --- |",
            f"| Total Burns (`TokensBurned`) | `{cl['total_burns']:,}` |",
            f"| Unique Burn Blocks | `{cl['unique_burn_blocks']:,}` |",
            f"| Multi-Burn Blocks (`>= 2` burns) | `{cl['multi_burn_blocks']:,}` |",
            f"| `tx_index == 0` | `{cl['tx_index_0_count']:,}` |",
            f"| `tx_index` in `1..3` | `{cl['tx_index_1_to_3_count']:,}` |",
            f"| `tx_index` in `4..10` | `{cl['tx_index_4_to_10_count']:,}` |",
            f"| `tx_index > 10` | `{cl['tx_index_gt_10_count']:,}` |",
            f"| Block Span | `{cl['block_span']:,}` |",
            (
                "| Burns per 1,000 Blocks | "
                f"{_fmt_rate_per_1000_blocks(cl['burns_per_1000_blocks_bps'])} |"
            ),
            "",
            "## 4. Counterfactual Packed-Executor Gas-Edge Model (`0d / 1d / 2d`)",
            "",
            (
                f"- Packed Gas Parameters: `inventory_0d={gm['inventory_0d_gas']:,}` "
                f"(`{gm['inventory_0d_gas_source']}`), `ekubo_0d={gm['ekubo_0d_gas']:,}` "
                f"(`{gm['ekubo_0d_gas_source']}`), `wsteth_0d={gm['wsteth_0d_gas']:,}` "
                f"(`{gm['wsteth_0d_gas_source']}`), {mp_gas_summary}"
            ),
            (
                f"- Route Class Mix (`0d-2d`): "
                f"`inventory_only={cf['route_class_evaluated_counts']['inventory_only']:,}`, "
                f"`direct_eth_reth={cf['route_class_evaluated_counts']['direct_eth_reth']:,}`, "
                f"`wsteth_two_hop={cf['route_class_evaluated_counts']['wsteth_two_hop']:,}`"
            ),
            "",
            (
                "| Bucket | Evaluated | Gas Beats Observed | Share | Median Gas Delta | "
                "BaseFee Savings (ETH) | Effective Fee Savings (ETH) | "
                "Elevated (`>= 0.3 Gwei`) BaseFee Savings (ETH) |"
            ),
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )

    for b_name in PACKED_EVALUATED_BUCKETS:
        entry = cf["by_bucket"][b_name]
        bf_eth = _fmt_wei_eth(entry["total_base_fee_savings_wei"], display_decimals=6)
        eff_eth = _fmt_wei_eth(entry["total_effective_fee_savings_wei"], display_decimals=6)
        elev_eth = _fmt_wei_eth(
            entry["elevated_base_fee_ge_0_3_gwei_savings_wei"], display_decimals=6
        )
        lines.append(
            f"| `{b_name}` | {entry['receipts_evaluated']:,} | "
            f"{entry['gas_beats_observed_count']:,} | "
            f"{_fmt_bps_pct(entry['gas_beats_observed_share_bps'])} | "
            f"{_fmt_signed_int_or_na(entry['median_gas_delta'])} | "
            f"{bf_eth} | {eff_eth} | {elev_eth} |"
        )

    tot_bf_eth = _fmt_wei_eth(cf_tot["total_base_fee_savings_wei"], display_decimals=6)
    tot_eff_eth = _fmt_wei_eth(cf_tot["total_effective_fee_savings_wei"], display_decimals=6)
    tot_elev_eth = _fmt_wei_eth(
        cf_tot["elevated_base_fee_ge_0_3_gwei_savings_wei"], display_decimals=6
    )
    lines.append(
        f"| **`0d_to_2d_total`** | **{cf_tot['receipts_evaluated']:,}** | "
        f"**{cf_tot['gas_beats_observed_count']:,}** | "
        f"**{_fmt_bps_pct(cf_tot['gas_beats_observed_share_bps'])}** | "
        f"**{_fmt_signed_int_or_na(cf_tot['median_gas_delta'])}** | "
        f"**{tot_bf_eth}** | **{tot_eff_eth}** | **{tot_elev_eth}** |"
    )

    lines.extend(
        [
            "",
            "## 5. Sealed Input Artifact Digests",
            "",
            "| Artifact | Schema | File SHA-256 | Declared Seal SHA-256 |",
            "| --- | --- | --- | --- |",
            (
                f"| `panel` ({digests['panel']['filename']}) | `{digests['panel']['schema']}` | "
                f"`{digests['panel']['file_sha256']}` | `{digests['panel']['panel_sha256']}` |"
            ),
        ]
    )
    if digests["attribution"] is not None:
        ad = digests["attribution"]
        lines.append(
            f"| `attribution` ({ad['filename']}) | `{ad['schema']}` | "
            f"`{ad['file_sha256']}` | `{ad['report_sha256']}` |"
        )
    if digests["pbs_drill"] is not None:
        pd = digests["pbs_drill"]
        lines.append(
            f"| `pbs_drill` ({pd['filename']}) | `{pd['schema']}` | "
            f"`{pd['file_sha256']}` | `{pd['report_sha256']}` |"
        )

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Wave 48 3-Class Heterogeneous Source Profile Gas Comparison Engine
# ---------------------------------------------------------------------------


def _evaluate_panel_0d_to_2d_for_curve(
    panel: BurnPanel,
    *,
    inventory_0d_gas: int,
    ekubo_0d_gas: int,
    wsteth_0d_gas: int,
    first_inflow_gas_increment: int,
    additional_inflow_gas_increment: int,
) -> tuple[dict[str, int], dict[str, dict[str, Any]], dict[str, Any]]:
    burn_base_fee_by_hash: dict[str, int | None] = {}
    for burn in panel.burns:
        if burn.tx_hash not in burn_base_fee_by_hash or burn_base_fee_by_hash[burn.tx_hash] is None:
            burn_base_fee_by_hash[burn.tx_hash] = burn.base_fee_wei

    base_0d_by_route: dict[str, int] = {
        "inventory_only": inventory_0d_gas,
        "direct_eth_reth": ekubo_0d_gas,
        "wsteth_two_hop": wsteth_0d_gas,
    }
    cf_rows_by_bucket: dict[str, list[tuple[int, int, int, int | None]]] = {
        b: [] for b in PACKED_EVALUATED_BUCKETS
    }
    cf_rows_all: list[tuple[int, int, int, int | None]] = []
    route_counts: dict[str, int] = dict.fromkeys(COUNTERFACTUAL_ROUTE_CLASSES, 0)

    for receipt in panel.receipts:
        minipool_count = count_minipool_inflows(receipt)
        bucket = minipool_bucket_name(minipool_count)
        base_fee = (
            receipt.base_fee_wei
            if receipt.base_fee_wei is not None
            else burn_base_fee_by_hash.get(receipt.tx_hash)
        )
        if base_fee is not None and receipt.effective_gas_price_wei < base_fee:
            raise ValueError(
                f"receipt {receipt.tx_hash} effective_gas_price_wei "
                f"({receipt.effective_gas_price_wei}) < base_fee_wei ({base_fee})"
            )
        if (
            receipt.priority_fee_wei is not None
            and base_fee is not None
            and base_fee + receipt.priority_fee_wei != receipt.effective_gas_price_wei
        ):
            raise ValueError(
                f"receipt {receipt.tx_hash} base_fee_wei ({base_fee}) + priority_fee_wei "
                f"({receipt.priority_fee_wei}) != effective_gas_price_wei "
                f"({receipt.effective_gas_price_wei})"
            )
        if bucket not in _PACKED_EVALUATED_BUCKET_SET:
            continue
        route_class = classify_receipt_route(receipt)
        route_counts[route_class] += 1
        our_gas = compute_packed_counterfactual_gas(
            base_0d_by_route[route_class],
            minipool_count,
            minipool_gas_increment=first_inflow_gas_increment,
            additional_minipool_gas_increment=additional_inflow_gas_increment,
        )
        row = (receipt.gas_used, our_gas, receipt.effective_gas_price_wei, base_fee)
        cf_rows_by_bucket[bucket].append(row)
        cf_rows_all.append(row)

    by_bucket = {
        b: _summarize_counterfactual_entries(cf_rows_by_bucket[b]) for b in PACKED_EVALUATED_BUCKETS
    }
    total_entry = _summarize_counterfactual_entries(cf_rows_all)
    return route_counts, by_bucket, total_entry


def heterogeneous_source_gas_comparison(
    *,
    panel_json: Path,
    pbs_drill_json: Path | None = None,
    megapool_drill_json: Path | None = None,
    node_distributor_drill_json: Path | None = None,
    inventory_0d_gas: int | None = None,
    ekubo_0d_gas: int | None = None,
    wsteth_0d_gas: int | None = None,
) -> dict[str, Any]:
    """Compare pure-integer counterfactual win rates & gas gaps across all 3 Rocket Pool
    inflow classes (``minipool_v3``, ``megapool``, ``node_distributor``) over a sealed burn panel.

    Emits a separate sealed ``oasis.reth-heterogeneous-gas-comparison.v1`` report without altering
    any key of ``oasis.reth-inflow-event-backtest.v1``.
    """
    panel, panel_digest = load_verified_panel(panel_json)

    minipool_drill: tuple[dict[str, int | None], dict[str, Any]] | None = None
    megapool_drill: tuple[dict[str, int | None], dict[str, Any]] | None = None
    nd_drill: tuple[dict[str, int | None], dict[str, Any]] | None = None

    if megapool_drill_json is not None:
        mp_gas, mp_dig, _ = _load_verified_pbs_drill_with_kind(
            megapool_drill_json,
            label="--megapool-drill-json",
            expected_inflow_kinds=("megapool",),
        )
        megapool_drill = (mp_gas, mp_dig)

    if node_distributor_drill_json is not None:
        nd_gas, nd_dig, _ = _load_verified_pbs_drill_with_kind(
            node_distributor_drill_json,
            label="--node-distributor-drill-json",
            expected_inflow_kinds=("node_distributor",),
        )
        nd_drill = (nd_gas, nd_dig)

    if pbs_drill_json is not None:
        p_gas, p_dig, p_kind = _load_verified_pbs_drill_with_kind(
            pbs_drill_json,
            label="--pbs-drill-json",
        )
        if p_kind == "megapool":
            if megapool_drill is not None:
                raise ValueError(
                    "--pbs-drill-json has canonical_inflow_kind='megapool' which duplicates "
                    "--megapool-drill-json"
                )
            megapool_drill = (p_gas, p_dig)
        elif p_kind == "node_distributor":
            if nd_drill is not None:
                raise ValueError(
                    "--pbs-drill-json has canonical_inflow_kind='node_distributor' which "
                    "duplicates --node-distributor-drill-json"
                )
            nd_drill = (p_gas, p_dig)
        else:
            minipool_drill = (p_gas, p_dig)

    drills_by_kind: dict[str, tuple[dict[str, int | None], dict[str, Any]] | None] = {
        "minipool_v3": minipool_drill,
        "megapool": megapool_drill,
        "node_distributor": nd_drill,
    }

    override_inv = (
        _require_strict_int(inventory_0d_gas, "--inventory-0d-gas", low=1)
        if inventory_0d_gas is not None
        else None
    )
    override_ekubo = (
        _require_strict_int(ekubo_0d_gas, "--ekubo-0d-gas", low=1)
        if ekubo_0d_gas is not None
        else None
    )
    override_wsteth = (
        _require_strict_int(wsteth_0d_gas, "--wsteth-0d-gas", low=1)
        if wsteth_0d_gas is not None
        else None
    )

    profiles_out: dict[str, dict[str, Any]] = {}
    route_counts_ref: dict[str, int] | None = None

    for source_kind in COMPARISON_SOURCE_PROFILES:
        def_inv, def_ek, def_ws, def_1st, def_add = WAVE48_SOURCE_PROFILE_GAS_DEFAULTS[source_kind]
        drill = drills_by_kind[source_kind]
        if drill is not None:
            d_gas = drill[0]
            inv_0d = (
                override_inv
                if override_inv is not None
                else (d_gas["inventory"] if d_gas["inventory"] is not None else def_inv)
            )
            ek_0d = (
                override_ekubo
                if override_ekubo is not None
                else (d_gas["atomic_ekubo"] if d_gas["atomic_ekubo"] is not None else def_ek)
            )
            ws_0d = (
                override_wsteth
                if override_wsteth is not None
                else (
                    d_gas["atomic_wsteth_two_hop"]
                    if d_gas["atomic_wsteth_two_hop"] is not None
                    else def_ws
                )
            )
            if d_gas["minipool_gas_increment"] is not None:
                first_inc = d_gas["minipool_gas_increment"]
                add_inc = (
                    d_gas["additional_minipool_gas_increment"]
                    if d_gas["additional_minipool_gas_increment"] is not None
                    else first_inc
                )
            else:
                first_inc = def_1st
                add_inc = def_add
            cal_src = "pbs_drill"
        else:
            inv_0d = def_inv if override_inv is None else override_inv
            ek_0d = def_ek if override_ekubo is None else override_ekubo
            ws_0d = def_ws if override_wsteth is None else override_wsteth
            first_inc = def_1st
            add_inc = def_add
            cal_src = "wave48_canonical_default"

        route_counts, by_bucket, total_entry = _evaluate_panel_0d_to_2d_for_curve(
            panel,
            inventory_0d_gas=inv_0d,
            ekubo_0d_gas=ek_0d,
            wsteth_0d_gas=ws_0d,
            first_inflow_gas_increment=first_inc,
            additional_inflow_gas_increment=add_inc,
        )
        if route_counts_ref is None:
            route_counts_ref = route_counts

        profiles_out[source_kind] = {
            "source_kind": source_kind,
            "calibration_source": cal_src,
            "inventory_0d_gas": inv_0d,
            "ekubo_0d_gas": ek_0d,
            "wsteth_0d_gas": ws_0d,
            "first_inflow_gas_increment": first_inc,
            "additional_inflow_gas_increment": add_inc,
            "cold_first_overhead_gas": max(0, first_inc - add_inc),
            "by_bucket": by_bucket,
            "0d_to_2d_total": total_entry,
        }

    v3 = profiles_out["minipool_v3"]
    v3_tot = v3["0d_to_2d_total"]
    v3_1d = v3["by_bucket"]["1d"]
    v3_2d = v3["by_bucket"]["2d"]
    v3_bf_wei = int(v3_tot["total_base_fee_savings_wei"], 10)

    cross_deltas: dict[str, dict[str, Any]] = {}
    for other_kind in ("megapool", "node_distributor"):
        op = profiles_out[other_kind]
        o_tot = op["0d_to_2d_total"]
        o_1d = op["by_bucket"]["1d"]
        o_2d = op["by_bucket"]["2d"]
        med_gap_1d: int | None = (
            None
            if o_1d["median_gas_delta"] is None or v3_1d["median_gas_delta"] is None
            else (o_1d["median_gas_delta"] - v3_1d["median_gas_delta"])
        )
        med_gap_2d: int | None = (
            None
            if o_2d["median_gas_delta"] is None or v3_2d["median_gas_delta"] is None
            else (o_2d["median_gas_delta"] - v3_2d["median_gas_delta"])
        )
        cross_deltas[other_kind] = {
            "first_inflow_gas_gap": (
                op["first_inflow_gas_increment"] - v3["first_inflow_gas_increment"]
            ),
            "additional_inflow_gas_gap": (
                op["additional_inflow_gas_increment"] - v3["additional_inflow_gas_increment"]
            ),
            "two_inflow_cumulative_gas_gap": (
                (op["first_inflow_gas_increment"] + op["additional_inflow_gas_increment"])
                - (v3["first_inflow_gas_increment"] + v3["additional_inflow_gas_increment"])
            ),
            "win_count_delta_0d_to_2d": (
                o_tot["gas_beats_observed_count"] - v3_tot["gas_beats_observed_count"]
            ),
            "win_share_bps_delta_0d_to_2d": (
                o_tot["gas_beats_observed_share_bps"] - v3_tot["gas_beats_observed_share_bps"]
            ),
            "win_count_delta_1d": (
                o_1d["gas_beats_observed_count"] - v3_1d["gas_beats_observed_count"]
            ),
            "win_share_bps_delta_1d": (
                o_1d["gas_beats_observed_share_bps"] - v3_1d["gas_beats_observed_share_bps"]
            ),
            "win_count_delta_2d": (
                o_2d["gas_beats_observed_count"] - v3_2d["gas_beats_observed_count"]
            ),
            "win_share_bps_delta_2d": (
                o_2d["gas_beats_observed_share_bps"] - v3_2d["gas_beats_observed_share_bps"]
            ),
            "median_gas_delta_gap_1d": med_gap_1d,
            "median_gas_delta_gap_2d": med_gap_2d,
            "base_fee_savings_delta_wei_0d_to_2d": str(
                int(o_tot["total_base_fee_savings_wei"], 10) - v3_bf_wei
            ),
        }

    block_span = panel.to_block - panel.from_block + 1
    packed_eval_count = v3_tot["receipts_evaluated"]
    report = seal_inflow_event_backtest_report(
        {
            "schema": HETEROGENEOUS_GAS_COMPARISON_SCHEMA,
            "chain_id": CHAIN_ID,
            "requests_used": 0,
            "from_block": panel.from_block,
            "to_block": panel.to_block,
            "block_span": block_span,
            "panel_sha256": panel.panel_sha256,
            "input_digests": {
                "panel": panel_digest,
                "minipool_drill": None if minipool_drill is None else minipool_drill[1],
                "megapool_drill": None if megapool_drill is None else megapool_drill[1],
                "node_distributor_drill": None if nd_drill is None else nd_drill[1],
            },
            "is_counterfactual": True,
            "executable_profit_guarantee": False,
            "disclaimer": COUNTERFACTUAL_CAVEAT,
            "elevated_base_fee_threshold_wei": ELEVATED_BASE_FEE_WEI,
            "total_panel_receipts": len(panel.receipts),
            "packed_0d_to_2d_receipts_evaluated": packed_eval_count,
            "route_class_evaluated_counts": (
                route_counts_ref
                if route_counts_ref is not None
                else dict.fromkeys(COUNTERFACTUAL_ROUTE_CLASSES, 0)
            ),
            "profiles": profiles_out,
            "cross_profile_deltas_vs_minipool_v3": cross_deltas,
            **_authority_flags(),
        }
    )
    if not verify_heterogeneous_gas_comparison_report(report):
        raise ValueError("internal self-verification of heterogeneous gas comparison failed")
    return report


def _verify_optional_pbs_digest(raw: object) -> bool:
    if raw is None:
        return True
    return (
        isinstance(raw, Mapping)
        and set(raw) == _PBS_DIGEST_KEYS
        and type(raw["filename"]) is str
        and bool(raw["filename"].strip())
        and raw["schema"] == PBS_DRILL_SCHEMA
        and _is_sha256(raw["file_sha256"])
        and _is_sha256(raw["report_sha256"])
        and type(raw["hardfork"]) is str
        and bool(raw["hardfork"].strip())
        and _is_nonneg_int(raw["fork_block_number"])
    )


def verify_heterogeneous_gas_comparison_report(report: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-heterogeneous-gas-comparison.v1`` reports."""
    if not isinstance(report, Mapping) or _contains_float(report):
        return False
    if _has_unlocked_nested_authority(report):
        return False
    if set(report) != _COMPARISON_REPORT_KEYS:
        return False
    if report["schema"] != HETEROGENEOUS_GAS_COMPARISON_SCHEMA:
        return False
    if type(report["chain_id"]) is not int or report["chain_id"] != CHAIN_ID:
        return False
    if type(report["requests_used"]) is not int or report["requests_used"] != 0:
        return False
    for flag, expected in _authority_flags().items():
        if report[flag] is not expected:
            return False

    report_sha = report["report_sha256"]
    panel_sha = report["panel_sha256"]
    if not _is_sha256(report_sha) or not _is_sha256(panel_sha):
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report_sha:
        return False

    from_block = report["from_block"]
    to_block = report["to_block"]
    block_span = report["block_span"]
    if (
        not _is_nonneg_int(from_block)
        or not _is_nonneg_int(to_block)
        or not _is_pos_int(block_span)
        or from_block > to_block
        or block_span != to_block - from_block + 1
    ):
        return False

    digests = report["input_digests"]
    if not isinstance(digests, Mapping) or set(digests) != _COMPARISON_INPUT_DIGESTS_KEYS:
        return False
    p_dig = digests["panel"]
    if (
        not isinstance(p_dig, Mapping)
        or set(p_dig) != _PANEL_DIGEST_KEYS
        or type(p_dig["filename"]) is not str
        or not p_dig["filename"].strip()
        or p_dig["schema"] != BURN_PANEL_SCHEMA
        or not _is_sha256(p_dig["file_sha256"])
        or p_dig["panel_sha256"] != panel_sha
    ):
        return False
    if not (
        _verify_optional_pbs_digest(digests["minipool_drill"])
        and _verify_optional_pbs_digest(digests["megapool_drill"])
        and _verify_optional_pbs_digest(digests["node_distributor_drill"])
    ):
        return False

    if (
        report["is_counterfactual"] is not True
        or report["executable_profit_guarantee"] is not False
        or type(report["disclaimer"]) is not str
        or not report["disclaimer"].strip()
        or type(report["elevated_base_fee_threshold_wei"]) is not int
        or report["elevated_base_fee_threshold_wei"] != ELEVATED_BASE_FEE_WEI
    ):
        return False

    total_panel = report["total_panel_receipts"]
    packed_eval = report["packed_0d_to_2d_receipts_evaluated"]
    if (
        not _is_nonneg_int(total_panel)
        or not _is_nonneg_int(packed_eval)
        or packed_eval > total_panel
    ):
        return False

    rc_counts = report["route_class_evaluated_counts"]
    if not isinstance(rc_counts, Mapping) or set(rc_counts) != _COUNTERFACTUAL_ROUTE_CLASS_SET:
        return False
    if any(not _is_nonneg_int(rc_counts[rc]) for rc in COUNTERFACTUAL_ROUTE_CLASSES):
        return False
    if sum(rc_counts[rc] for rc in COUNTERFACTUAL_ROUTE_CLASSES) != packed_eval:
        return False

    profiles = report["profiles"]
    if not isinstance(profiles, Mapping) or set(profiles) != _COMPARISON_SOURCE_PROFILE_SET:
        return False

    bucket_eval_ref: dict[str, int] | None = None
    for kind in COMPARISON_SOURCE_PROFILES:
        prof = profiles[kind]
        if not isinstance(prof, Mapping) or set(prof) != _COMPARISON_PROFILE_KEYS:
            return False
        if prof["source_kind"] != kind:
            return False
        if prof["calibration_source"] not in _COMPARISON_CALIBRATION_SOURCES:
            return False
        if not (
            _is_pos_int(prof["inventory_0d_gas"])
            and _is_pos_int(prof["ekubo_0d_gas"])
            and _is_pos_int(prof["wsteth_0d_gas"])
            and _is_nonneg_int(prof["first_inflow_gas_increment"])
            and _is_nonneg_int(prof["additional_inflow_gas_increment"])
            and _is_nonneg_int(prof["cold_first_overhead_gas"])
            and prof["cold_first_overhead_gas"]
            == max(0, prof["first_inflow_gas_increment"] - prof["additional_inflow_gas_increment"])
        ):
            return False

        by_bucket = prof["by_bucket"]
        if not isinstance(by_bucket, Mapping) or set(by_bucket) != _PACKED_EVALUATED_BUCKET_SET:
            return False
        sum_ev = 0
        sum_bt = 0
        sum_bf = 0
        sum_eff = 0
        sum_elev = 0
        cur_bucket_eval: dict[str, int] = {}
        for b_name in PACKED_EVALUATED_BUCKETS:
            parsed = _verify_counterfactual_entry(by_bucket[b_name])
            if parsed is None:
                return False
            ev, bt, bf, eff, elev = parsed
            cur_bucket_eval[b_name] = ev
            sum_ev += ev
            sum_bt += bt
            sum_bf += bf
            sum_eff += eff
            sum_elev += elev

        if bucket_eval_ref is None:
            bucket_eval_ref = cur_bucket_eval
        elif cur_bucket_eval != bucket_eval_ref:
            return False

        parsed_tot = _verify_counterfactual_entry(prof["0d_to_2d_total"])
        if parsed_tot is None:
            return False
        tot_ev, tot_bt, tot_bf, tot_eff, tot_elev = parsed_tot
        if not (
            tot_ev == packed_eval
            and tot_ev == sum_ev
            and tot_bt == sum_bt
            and tot_bf == sum_bf
            and tot_eff == sum_eff
            and tot_elev == sum_elev
        ):
            return False

    cross = report["cross_profile_deltas_vs_minipool_v3"]
    if not isinstance(cross, Mapping) or set(cross) != {"megapool", "node_distributor"}:
        return False

    v3 = profiles["minipool_v3"]
    v3_tot = v3["0d_to_2d_total"]
    v3_1d = v3["by_bucket"]["1d"]
    v3_2d = v3["by_bucket"]["2d"]
    v3_bf_wei = int(v3_tot["total_base_fee_savings_wei"], 10)

    for other_kind in ("megapool", "node_distributor"):
        d = cross[other_kind]
        if not isinstance(d, Mapping) or set(d) != _COMPARISON_DELTA_KEYS:
            return False
        op = profiles[other_kind]
        o_tot = op["0d_to_2d_total"]
        o_1d = op["by_bucket"]["1d"]
        o_2d = op["by_bucket"]["2d"]
        exp_med_1d = (
            None
            if o_1d["median_gas_delta"] is None or v3_1d["median_gas_delta"] is None
            else (o_1d["median_gas_delta"] - v3_1d["median_gas_delta"])
        )
        exp_med_2d = (
            None
            if o_2d["median_gas_delta"] is None or v3_2d["median_gas_delta"] is None
            else (o_2d["median_gas_delta"] - v3_2d["median_gas_delta"])
        )
        if (
            type(d["first_inflow_gas_gap"]) is not int
            or d["first_inflow_gas_gap"]
            != op["first_inflow_gas_increment"] - v3["first_inflow_gas_increment"]
            or type(d["additional_inflow_gas_gap"]) is not int
            or d["additional_inflow_gas_gap"]
            != op["additional_inflow_gas_increment"] - v3["additional_inflow_gas_increment"]
            or type(d["two_inflow_cumulative_gas_gap"]) is not int
            or d["two_inflow_cumulative_gas_gap"]
            != (op["first_inflow_gas_increment"] + op["additional_inflow_gas_increment"])
            - (v3["first_inflow_gas_increment"] + v3["additional_inflow_gas_increment"])
            or type(d["win_count_delta_0d_to_2d"]) is not int
            or d["win_count_delta_0d_to_2d"]
            != o_tot["gas_beats_observed_count"] - v3_tot["gas_beats_observed_count"]
            or type(d["win_share_bps_delta_0d_to_2d"]) is not int
            or d["win_share_bps_delta_0d_to_2d"]
            != o_tot["gas_beats_observed_share_bps"] - v3_tot["gas_beats_observed_share_bps"]
            or type(d["win_count_delta_1d"]) is not int
            or d["win_count_delta_1d"]
            != o_1d["gas_beats_observed_count"] - v3_1d["gas_beats_observed_count"]
            or type(d["win_share_bps_delta_1d"]) is not int
            or d["win_share_bps_delta_1d"]
            != o_1d["gas_beats_observed_share_bps"] - v3_1d["gas_beats_observed_share_bps"]
            or type(d["win_count_delta_2d"]) is not int
            or d["win_count_delta_2d"]
            != o_2d["gas_beats_observed_count"] - v3_2d["gas_beats_observed_count"]
            or type(d["win_share_bps_delta_2d"]) is not int
            or d["win_share_bps_delta_2d"]
            != o_2d["gas_beats_observed_share_bps"] - v3_2d["gas_beats_observed_share_bps"]
            or (exp_med_1d is None and d["median_gas_delta_gap_1d"] is not None)
            or (
                exp_med_1d is not None
                and (
                    type(d["median_gas_delta_gap_1d"]) is not int
                    or d["median_gas_delta_gap_1d"] != exp_med_1d
                )
            )
            or (exp_med_2d is None and d["median_gas_delta_gap_2d"] is not None)
            or (
                exp_med_2d is not None
                and (
                    type(d["median_gas_delta_gap_2d"]) is not int
                    or d["median_gas_delta_gap_2d"] != exp_med_2d
                )
            )
            or not _is_signed_dec_str(d["base_fee_savings_delta_wei_0d_to_2d"])
            or d["base_fee_savings_delta_wei_0d_to_2d"]
            != str(int(o_tot["total_base_fee_savings_wei"], 10) - v3_bf_wei)
        ):
            return False

    return True


def render_heterogeneous_gas_comparison_markdown(report: Mapping[str, Any]) -> str:
    """Render deterministic zero-float Markdown for heterogeneous gas comparison reports."""
    if not verify_heterogeneous_gas_comparison_report(report):
        raise ValueError(
            "refusing to render Markdown for unverified heterogeneous gas comparison report"
        )
    profiles = report["profiles"]
    cross = report["cross_profile_deltas_vs_minipool_v3"]
    lines: list[str] = [
        "# Rocket Pool rETH 3-Class Heterogeneous Inflow Gas Comparison",
        "",
        (
            f"- Schema: `{report['schema']}` | Chain ID: `{report['chain_id']}` | "
            f"Requests Used: `{report['requests_used']}` (Zero-RPC Offline)"
        ),
        (
            f"- Block Window: `{report['from_block']:,}` .. `{report['to_block']:,}` "
            f"(span: `{report['block_span']:,}` blocks, "
            f"0d-2d evaluated: `{report['packed_0d_to_2d_receipts_evaluated']:,}` / "
            f"`{report['total_panel_receipts']:,}`)"
        ),
        f"- Report SHA-256: `{report['report_sha256']}`",
        (
            "- Authority & Gate Boundary: `execution_eligible=false` | `release_permitted=false` | "
            "`promotion_evaluated=false` | `counts_toward_direct_5bps_gate=false`"
        ),
        "",
        (
            "| Source Class | Calibration | 1st Gas | 2nd+ Gas | Cold Overhead | "
            "0d-2d Win Rate | 1d Med Delta | 2d Med Delta | BaseFee Savings (ETH) |"
        ),
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for kind in COMPARISON_SOURCE_PROFILES:
        p = profiles[kind]
        tot = p["0d_to_2d_total"]
        b1 = p["by_bucket"]["1d"]
        b2 = p["by_bucket"]["2d"]
        lines.append(
            f"| `{kind}` | `{p['calibration_source']}` | "
            f"{p['first_inflow_gas_increment']:,} | {p['additional_inflow_gas_increment']:,} | "
            f"{p['cold_first_overhead_gas']:,} | "
            f"{tot['gas_beats_observed_count']:,}/{tot['receipts_evaluated']:,} "
            f"({_fmt_bps_pct(tot['gas_beats_observed_share_bps'])}) | "
            f"{_fmt_signed_int_or_na(b1['median_gas_delta'])} | "
            f"{_fmt_signed_int_or_na(b2['median_gas_delta'])} | "
            f"{_fmt_wei_eth(tot['total_base_fee_savings_wei'], display_decimals=6)} |"
        )

    lines.extend(
        [
            "",
            "## Cross-Profile Gas & Win-Rate Gap vs `minipool_v3`",
            "",
            (
                "| Source Class | 1st Gas Gap | 2nd+ Gas Gap | 2d Cumulative Gap | "
                "0d-2d Win Delta | 1d Win Delta | 2d Win Delta |"
            ),
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for kind in ("megapool", "node_distributor"):
        d = cross[kind]
        lines.append(
            f"| `{kind}` | {_fmt_signed_int_or_na(d['first_inflow_gas_gap'])} | "
            f"{_fmt_signed_int_or_na(d['additional_inflow_gas_gap'])} | "
            f"{_fmt_signed_int_or_na(d['two_inflow_cumulative_gas_gap'])} | "
            f"{_fmt_signed_int_or_na(d['win_count_delta_0d_to_2d'])} "
            f"({_fmt_bps_pct(d['win_share_bps_delta_0d_to_2d'])}) | "
            f"{_fmt_signed_int_or_na(d['win_count_delta_1d'])} "
            f"({_fmt_bps_pct(d['win_share_bps_delta_1d'])}) | "
            f"{_fmt_signed_int_or_na(d['win_count_delta_2d'])} "
            f"({_fmt_bps_pct(d['win_share_bps_delta_2d'])}) |"
        )

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline zero-RPC pure-integer Rocket Pool rETH inflow-event (0d-4+d) stratification "
            "and counterfactual packed-executor gas-edge backtest engine."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--panel-json",
        type=Path,
        required=True,
        help="Path to sealed oasis.reth-burn-panel.v1 panel.json (panel_sha256 verified).",
    )
    parser.add_argument(
        "--attribution-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed oasis.reth-campaign-attribution.v1 JSON "
            "(report_sha256 and chain/block range verified)."
        ),
    )
    parser.add_argument(
        "--pbs-drill-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed oasis.reth-dynamic-pbs-drill.v1 JSON "
            "(report_sha256 verified; overrides default 0d gas and Wave 44 minipool_gas_benchmark "
            "1st/2nd+ increments unless explicit CLI gas flags are set)."
        ),
    )
    parser.add_argument(
        "--megapool-drill-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed oasis.reth-dynamic-pbs-drill.v1 JSON for Saturn-1 Megapool "
            "(report_sha256 and canonical_inflow_kind='megapool' verified)."
        ),
    )
    parser.add_argument(
        "--node-distributor-drill-json",
        type=Path,
        default=None,
        help=(
            "Optional sealed oasis.reth-dynamic-pbs-drill.v1 JSON for RocketNodeDistributor "
            "(report_sha256 and canonical_inflow_kind='node_distributor' verified)."
        ),
    )
    parser.add_argument(
        "--inflow-source-profile",
        choices=INFLOW_SOURCE_PROFILES,
        default="auto_from_drill",
        help=(
            "Inflow source gas curve profile for the primary backtest report "
            "(default: auto_from_drill, preserving exact Wave 46 behavior)."
        ),
    )
    parser.add_argument(
        "--inventory-0d-gas",
        type=int,
        default=None,
        help=(
            f"Explicit packed inventory 0d gas override (default {DEFAULT_INVENTORY_0D_GAS}; "
            "overrides --pbs-drill-json when specified)."
        ),
    )
    parser.add_argument(
        "--ekubo-0d-gas",
        type=int,
        default=None,
        help=(
            f"Explicit packed Ekubo direct 0d gas override (default {DEFAULT_EKUBO_0D_GAS}; "
            "overrides --pbs-drill-json when specified)."
        ),
    )
    parser.add_argument(
        "--wsteth-0d-gas",
        type=int,
        default=None,
        help=(
            f"Explicit packed wstETH two-hop 0d gas override (default {DEFAULT_WSTETH_0D_GAS}; "
            "overrides --pbs-drill-json when specified)."
        ),
    )
    parser.add_argument(
        "--minipool-gas-increment",
        type=int,
        default=None,
        help=(
            f"Gas increment for the 1st bundled minipool distributeBalance() call "
            f"(default {DEFAULT_MINIPOOL_GAS_INCREMENT}; also applies flat to 2nd+ minipools "
            "when --additional-minipool-gas-increment is omitted)."
        ),
    )
    parser.add_argument(
        "--additional-minipool-gas-increment",
        type=int,
        default=None,
        help=(
            f"Marginal gas increment for each 2nd+ bundled minipool distributeBalance() call "
            f"(default {DEFAULT_ADDITIONAL_MINIPOOL_GAS_INCREMENT}; overrides --pbs-drill-json "
            "minipool_gas_benchmark marginal 2nd-minipool gas when specified)."
        ),
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON report (refuses overwrite & symlinks).",
    )
    parser.add_argument(
        "--markdown-out",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown executive summary.",
    )
    parser.add_argument(
        "--compare-source-profiles-out",
        type=Path,
        default=None,
        help=(
            "Optional new output path for a separate sealed "
            "oasis.reth-heterogeneous-gas-comparison.v1 JSON report comparing minipool_v3, "
            "megapool, and node_distributor win rates & gas gaps."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        # Preflight output paths before computation so overwrite/symlink refusals leave no partial
        # files behind.
        _preflight_exclusive_output(args.out, "--out")
        out_resolved = args.out.resolve(strict=False)
        if args.markdown_out is not None:
            if args.markdown_out.resolve(strict=False) == out_resolved:
                raise ValueError("--markdown-out must differ from --out")
            _preflight_exclusive_output(args.markdown_out, "--markdown-out")
        if args.compare_source_profiles_out is not None:
            cmp_resolved = args.compare_source_profiles_out.resolve(strict=False)
            if cmp_resolved == out_resolved:
                raise ValueError("--compare-source-profiles-out must differ from --out")
            if args.markdown_out is not None and cmp_resolved == args.markdown_out.resolve(
                strict=False
            ):
                raise ValueError("--compare-source-profiles-out must differ from --markdown-out")
            _preflight_exclusive_output(
                args.compare_source_profiles_out, "--compare-source-profiles-out"
            )

        report = build_inflow_event_backtest(
            panel_json=args.panel_json,
            attribution_json=args.attribution_json,
            pbs_drill_json=args.pbs_drill_json,
            megapool_drill_json=args.megapool_drill_json,
            node_distributor_drill_json=args.node_distributor_drill_json,
            inflow_source_profile=args.inflow_source_profile,
            inventory_0d_gas=args.inventory_0d_gas,
            ekubo_0d_gas=args.ekubo_0d_gas,
            wsteth_0d_gas=args.wsteth_0d_gas,
            minipool_gas_increment=args.minipool_gas_increment,
            additional_minipool_gas_increment=args.additional_minipool_gas_increment,
        )
        markdown_text = (
            render_inflow_event_backtest_markdown(report) if args.markdown_out is not None else None
        )
        comparison_report: dict[str, Any] | None = (
            heterogeneous_source_gas_comparison(
                panel_json=args.panel_json,
                pbs_drill_json=args.pbs_drill_json,
                megapool_drill_json=args.megapool_drill_json,
                node_distributor_drill_json=args.node_distributor_drill_json,
                inventory_0d_gas=args.inventory_0d_gas,
                ekubo_0d_gas=args.ekubo_0d_gas,
                wsteth_0d_gas=args.wsteth_0d_gas,
            )
            if args.compare_source_profiles_out is not None
            else None
        )
        write_exclusive_canonical_json(args.out, report)
        if args.markdown_out is not None and markdown_text is not None:
            write_exclusive_markdown(args.markdown_out, markdown_text)
        if args.compare_source_profiles_out is not None and comparison_report is not None:
            write_exclusive_canonical_json(
                args.compare_source_profiles_out,
                comparison_report,
                label="--compare-source-profiles-out",
            )
    except (OSError, ValueError, TypeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    dom = report["inflow_dominance"]
    cf_tot = report["counterfactual_packed_gas_edge"]["0d_to_2d_total"]
    stdout_summary: dict[str, Any] = {
        "schema": report["schema"],
        "out": str(args.out),
        "markdown_out": None if args.markdown_out is None else str(args.markdown_out),
        "from_block": report["from_block"],
        "to_block": report["to_block"],
        "total_receipts": dom["total_receipts"],
        "bundled_minipool_share_bps": dom["bundled_minipool_share_bps"],
        "packed_0d_1d_2d_coverage_bps": dom["packed_0d_1d_2d_coverage_bps"],
        "dominant_minipool_bucket": dom["dominant_minipool_bucket"],
        "gas_beats_observed_count": cf_tot["gas_beats_observed_count"],
        "total_base_fee_savings_wei": cf_tot["total_base_fee_savings_wei"],
        "report_sha256": report["report_sha256"],
        "requests_used": 0,
        **_authority_flags(),
    }
    if args.compare_source_profiles_out is not None and comparison_report is not None:
        stdout_summary["compare_source_profiles_out"] = str(args.compare_source_profiles_out)
        stdout_summary["compare_report_sha256"] = comparison_report["report_sha256"]
    print(json.dumps(stdout_summary, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
