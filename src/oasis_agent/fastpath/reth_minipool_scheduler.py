"""Pure-integer, deterministic, fail-closed ``k = 0..8`` multi-minipool greedy batch scheduler.

Paired with Wave 42's capacity-bounded single-FFI Rust ``evaluate_reth_joint_block_size_sweep``
kernel, Wave 43's ``0d/1d/2d`` packed vs ``3d..8d`` struct execution entrypoints, and Wave 44's
Osaka Anvil Mainnet block ``26,742,094`` empirical dual-tier minipool gas curve (``+51,481 gas``
for the 1st minipool = ``44,932`` marginal + ``6,549`` first-minipool cold overhead, and
``+44,932 gas`` marginal for each 2nd+ additional minipool) to target the 35.7% ``3d/4d+``
Ethereum Mainnet multi-minipool sweep volume segment while smoothly spanning ``0d`` through ``8d``
batches.

Design invariants:
- 100% pure Python ``int`` arithmetic (ZERO ``float``, ZERO ``bool``-as-``int``, ZERO ``assert``).
- Exact rational ETH-per-gas greedy ordering via integer cross-multiplication
  (``a.protocol_share_eth_wei * b.gas_cost > b.protocol_share_eth_wei * a.gas_cost``),
  tie-breaking descending on ``protocol_share_eth_wei`` and ascending on normalized ``address``.
- Empirical dual-tier minipool gas accounting: ``0`` at ``k = 0``,
  ``ranked[0].gas_cost + first_minipool_cold_overhead_gas`` at ``k = 1``, and
  ``+ranked[k - 1].gas_cost`` for each additional ``k >= 2`` minipool.
- Fail-closed duplicate detection (case-insensitive across all submitted minipools), zero-address
  rejection, strict uint256 bounds, and exact burnable-capacity enforcement
  (``optimal_burn_size_reth_wei <= (cumulative_collateral_eth_wei * 10**18) // exchange_rate_wad``).
- Zero network, RPC, key, signing, broadcast, or execution authority: every sealed schedule
  permanently locks ``execution_eligible = False``, ``release_permitted = False``,
  ``promotion_evaluated = False``, and ``counts_toward_direct_5bps_gate = False``.
"""

import functools
import itertools
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol

from oasis_agent.fastpath.reth_burn_arbiter import (
    BPS_DENOM,
    DEFAULT_DIRECT_SPLIT_GAS,
    DEFAULT_MAX_BRIBE_SHARE_BPS,
    DEFAULT_MIN_NET_PROFIT_WEI,
    ROUTE_FAMILIES,
    WAD,
    RouteFamily,
)
from oasis_agent.models.common import canonical_json, sha256_hex

type CallStyle = Literal["packed_0d", "packed_1d", "packed_2d", "struct_multi_d"]
type InflowSourceKind = Literal["minipool_v3", "minipool_legacy", "megapool", "node_distributor"]

INFLOW_SOURCE_KINDS: Final[tuple[InflowSourceKind, ...]] = (
    "minipool_v3",
    "minipool_legacy",
    "megapool",
    "node_distributor",
)
_INFLOW_SOURCE_KIND_SET: Final[frozenset[str]] = frozenset(INFLOW_SOURCE_KINDS)
_MINIPOOL_SOURCE_KIND_SET: Final[frozenset[str]] = frozenset({"minipool_v3", "minipool_legacy"})
_SATURN_SCAN_SOURCE_KIND_SET: Final[frozenset[str]] = frozenset({"megapool", "node_distributor"})

MINIPOOL_BATCH_SCHEDULE_SCHEMA: Final[Literal["oasis.reth-minipool-batch-schedule.v1"]] = (
    "oasis.reth-minipool-batch-schedule.v1"
)
HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA: Final[
    Literal["oasis.reth-heterogeneous-inflow-schedule.v1"]
] = "oasis.reth-heterogeneous-inflow-schedule.v1"
PBS_DRILL_SCHEMA: Final[str] = "oasis.reth-dynamic-pbs-drill.v1"
RUST_SIZE_SWEEP_SCHEMA: Final[str] = "oasis.rust-reth-joint-block-size-sweep.v1"
RUST_HETEROGENEOUS_BATCH_SCHEMA: Final[str] = "oasis.rust-reth-heterogeneous-batch.v1"
SATURN_INFLOW_SCAN_SCHEMA: Final[str] = "oasis.reth-saturn-inflow-scan.v1"
ACTIVE_MINIPOOL_SCAN_SCHEMA: Final[str] = "oasis.reth-active-minipool-scan.v1"

# Matches Solidity `_MAX_MINIPOOLS = 8` on both OasisInventoryBurnExecutor and
# OasisAtomicRethBurnExecutor.
MAX_SCHEDULABLE_MINIPOOLS: Final[int] = 8
MAX_HETEROGENEOUS_EXACT_SEARCH_POOL: Final[int] = 12
DEFAULT_HETEROGENEOUS_EXACT_SEARCH_POOL: Final[int] = 12

# Wave 44 Osaka Anvil Mainnet block 26,742,094 empirical dual-tier minipool gas curve:
# 1st minipool = +51,481 gas (44,932 marginal + 6,549 cold overhead); 2nd+ = +44,932 gas each.
DEFAULT_FIRST_MINIPOOL_DISTRIBUTE_GAS: Final[int] = 51_481
DEFAULT_ADDITIONAL_MINIPOOL_DISTRIBUTE_GAS: Final[int] = 44_932
DEFAULT_FIRST_MINIPOOL_COLD_OVERHEAD_GAS: Final[int] = 6_549
DEFAULT_MINIPOOL_DISTRIBUTE_GAS: Final[int] = DEFAULT_ADDITIONAL_MINIPOOL_DISTRIBUTE_GAS
MIN_MINIPOOL_GAS_COST: Final[int] = 1
MAX_MINIPOOL_GAS_COST: Final[int] = 500_000

# Wave 47/48 empirically measured Ethereum Mainnet Osaka Anvil 3-class gas curve (Block 26.74M,
# raw_fallback + 4-way canonical EXTCODEHASH, zero setApprovedMinipool writes):
# - V3 Minipool (distributeBalance(true)): 1d=+49,607 (42,731 marginal + 6,876 cold)
# - Saturn-1 Megapool (distribute()):      1d=+154,142 (99,254 marginal + 54,888 cold)
# - RocketNodeDistributor (distribute()):  1d=+170,405 (118,817 marginal + 51,588 cold)
WAVE47_INVENTORY_0D_RAW_FALLBACK_GAS: Final[int] = 147_104
WAVE47_EKUBO_0D_CANONICAL_GAS: Final[int] = 192_718
WAVE47_WSTETH_0D_CANONICAL_GAS: Final[int] = 264_322
WAVE47_V3_MINIPOOL_1D_GAS: Final[int] = 49_607
WAVE47_V3_MINIPOOL_MARGINAL_GAS: Final[int] = 42_731
WAVE47_V3_MINIPOOL_COLD_OVERHEAD_GAS: Final[int] = 6_876
WAVE47_MEGAPOOL_1D_GAS: Final[int] = 154_142
WAVE48_MEGAPOOL_MARGINAL_GAS: Final[int] = 99_254
WAVE48_MEGAPOOL_COLD_OVERHEAD_GAS: Final[int] = 54_888
WAVE48_NODE_DISTRIBUTOR_1D_GAS: Final[int] = 170_405
WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS: Final[int] = 118_817
WAVE48_NODE_DISTRIBUTOR_COLD_OVERHEAD_GAS: Final[int] = 51_588

# Wave 44 Osaka Anvil empirical 0d baseline gas and Wave 43 packed-to-struct transition overheads.
DEFAULT_INVENTORY_0D_GAS: Final[int] = 147_475
DEFAULT_EKUBO_0D_GAS: Final[int] = 192_766
DEFAULT_WSTETH_0D_GAS: Final[int] = 264_310
DEFAULT_INVENTORY_PACKED_TO_STRUCT_OVERHEAD_GAS: Final[int] = 2_700
DEFAULT_EKUBO_PACKED_TO_STRUCT_OVERHEAD_GAS: Final[int] = 2_599
DEFAULT_WSTETH_PACKED_TO_STRUCT_OVERHEAD_GAS: Final[int] = 7_775

MAX_PROFILE_BASE_GAS: Final[int] = 10_000_000
MAX_PROFILE_OVERHEAD_GAS: Final[int] = 1_000_000
MAX_FIRST_MINIPOOL_GAS_STEP: Final[int] = MAX_MINIPOOL_GAS_COST + MAX_PROFILE_OVERHEAD_GAS
MAX_TOTAL_MINIPOOL_BATCH_GAS: Final[int] = (
    MAX_SCHEDULABLE_MINIPOOLS * MAX_MINIPOOL_GAS_COST + MAX_PROFILE_OVERHEAD_GAS
)

MAX_TOTAL_SWEEP_SIZES: Final[int] = 32
MAX_BASE_SWEEP_SIZES: Final[int] = MAX_TOTAL_SWEEP_SIZES - 1

INT128_BOUND: Final[int] = 1 << 127
UINT64_MAX: Final[int] = (1 << 64) - 1
UINT256_MAX: Final[int] = (1 << 256) - 1

ZERO_ADDRESS: Final[str] = "0x" + "00" * 20

CALL_STYLES: Final[tuple[CallStyle, ...]] = (
    "packed_0d",
    "packed_1d",
    "packed_2d",
    "struct_multi_d",
)
_CALL_STYLE_SET: Final[frozenset[str]] = frozenset(CALL_STYLES)
_ROUTE_FAMILY_SET: Final[frozenset[str]] = frozenset(ROUTE_FAMILIES)
_AUTHORITY_FLAG_NAMES: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)

_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{40}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{64}$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")

_BATCH_GAS_PROFILE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "inventory_0d_gas",
        "ekubo_0d_gas",
        "wsteth_0d_gas",
        "inventory_packed_to_struct_overhead_gas",
        "ekubo_packed_to_struct_overhead_gas",
        "wsteth_packed_to_struct_overhead_gas",
        "first_minipool_cold_overhead_gas",
        "minipool_marginal_gas",
        "megapool_marginal_gas",
        "megapool_cold_overhead_gas",
        "node_distributor_marginal_gas",
        "node_distributor_cold_overhead_gas",
    }
)

_HETEROGENEOUS_EVAL_POINT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "k",
        "selected_addresses",
        "selected_source_kinds",
        "source_kind_counts",
        "cumulative_collateral_eth_wei",
        "max_burnable_reth_wei",
        "extra_inflow_gas",
        "subsets_considered",
        "pareto_subsets_evaluated",
        "has_optimal",
        "optimal_burn_size_reth_wei",
        "optimal_route_family",
        "selected_call_style",
        "expected_net_profit_wei",
        "policy_max_bribe_wei",
        "decision_sha256",
        "capacity_exhausted",
        "unbounded_would_exceed_capacity",
        "greedy_prefix_addresses",
        "greedy_prefix_extra_inflow_gas",
        "greedy_prefix_expected_net_profit_wei",
        "subset_beats_greedy",
    }
)

_HETEROGENEOUS_SCHEDULE_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "schedule_sha256",
        "block_number",
        "existing_collateral_eth_wei",
        "exchange_rate_wad",
        "base_fee_wei",
        "gas_profile",
        "candidates_submitted",
        "candidates_eligible",
        "exact_search_pool_size",
        "max_k_evaluated",
        "total_subsets_considered",
        "total_pareto_subsets_evaluated",
        "has_optimal",
        "optimal_k",
        "selected_addresses",
        "selected_source_kinds",
        "selected_source_kind_counts",
        "selected_call_style",
        "cumulative_collateral_eth_wei",
        "max_burnable_reth_wei",
        "extra_inflow_gas",
        "optimal_burn_size_reth_wei",
        "optimal_route_family",
        "expected_net_profit_wei",
        "policy_max_bribe_wei",
        "decision_sha256",
        "greedy_optimal_k",
        "greedy_expected_net_profit_wei",
        "exact_vs_greedy_profit_gain_wei",
        "skipped_higher_ranked_candidate",
        "evaluations_by_k",
        *_AUTHORITY_FLAG_NAMES,
    }
)

_EVAL_POINT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "k",
        "minipools",
        "cumulative_collateral_eth_wei",
        "max_burnable_reth_wei",
        "extra_minipool_gas",
        "has_optimal",
        "optimal_burn_size_reth_wei",
        "optimal_route_family",
        "selected_call_style",
        "expected_net_profit_wei",
        "marginal_net_profit_delta_wei",
        "policy_max_bribe_wei",
        "decision_sha256",
        "capacity_exhausted",
        "unbounded_would_exceed_capacity",
    }
)

_SCHEDULE_ROOT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "schedule_sha256",
        "block_number",
        "existing_collateral_eth_wei",
        "exchange_rate_wad",
        "base_fee_wei",
        "candidates_submitted",
        "candidates_eligible",
        "max_k_evaluated",
        "has_optimal",
        "optimal_k",
        "selected_minipools",
        "selected_call_style",
        "cumulative_collateral_eth_wei",
        "max_burnable_reth_wei",
        "optimal_burn_size_reth_wei",
        "optimal_route_family",
        "expected_net_profit_wei",
        "policy_max_bribe_wei",
        "decision_sha256",
        "evaluations_by_k",
        *_AUTHORITY_FLAG_NAMES,
    }
)


def _authority_flags() -> dict[str, bool]:
    return {
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _require_strict_int(
    value: object,
    name: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low}, got {value}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}, got {value}")
    return value


def _require_strict_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a strict bool, got {type(value).__name__}")
    return value


def _require_nonempty_str(value: object, name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-empty string without leading/trailing whitespace")
    if any(ord(ch) < 32 for ch in value):
        raise ValueError(f"{name} must not contain control characters")
    return value


def _normalize_nonzero_address(value: object, name: str) -> str:
    if type(value) is not str or _ADDR_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 20-byte 0x-prefixed hex address")
    normalized = value.lower()
    if normalized == ZERO_ADDRESS:
        raise ValueError(f"{name} must not be the zero address")
    return normalized


def _normalize_hash32(value: object, name: str) -> str:
    if type(value) is not str or _HASH32_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 32-byte 0x-prefixed hex string")
    return value.lower()


def _require_sha256_hex(value: object, name: str) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 64-character lowercase hex sha256 string")
    return value


def _require_route_family(value: object, name: str) -> RouteFamily:
    if type(value) is not str or value not in _ROUTE_FAMILY_SET:
        raise ValueError(f"{name} must be one of {ROUTE_FAMILIES}, got {value!r}")
    if value == "direct_single":
        return "direct_single"
    if value == "direct_split":
        return "direct_split"
    if value == "wsteth_two_hop":
        return "wsteth_two_hop"
    return "light_inventory"


def _require_call_style(value: object, name: str) -> CallStyle:
    if type(value) is not str or value not in _CALL_STYLE_SET:
        raise ValueError(f"{name} must be one of {CALL_STYLES}, got {value!r}")
    if value == "packed_0d":
        return "packed_0d"
    if value == "packed_1d":
        return "packed_1d"
    if value == "packed_2d":
        return "packed_2d"
    return "struct_multi_d"


def _require_inflow_source_kind(value: object, name: str) -> InflowSourceKind:
    if type(value) is not str or value not in _INFLOW_SOURCE_KIND_SET:
        raise ValueError(f"{name} must be one of {INFLOW_SOURCE_KINDS}, got {value!r}")
    if value == "minipool_v3":
        return "minipool_v3"
    if value == "minipool_legacy":
        return "minipool_legacy"
    if value == "megapool":
        return "megapool"
    return "node_distributor"


def _require_nonneg_int_or_dec_str(
    value: object,
    name: str,
    *,
    low: int = 0,
    high: int | None = UINT256_MAX,
) -> int:
    if type(value) is int:
        parsed = value
    elif type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None:
        parsed = int(value, 10)
    else:
        raise ValueError(
            f"{name} must be a non-negative strict int or canonical decimal string, got {value!r}"
        )
    if parsed < low:
        raise ValueError(f"{name} must be >= {low}, got {parsed}")
    if high is not None and parsed > high:
        raise ValueError(f"{name} must be <= {high}, got {parsed}")
    return parsed


def _source_kind_counts_dict(kinds: Sequence[InflowSourceKind]) -> dict[str, int]:
    counts: dict[str, int] = dict.fromkeys(INFLOW_SOURCE_KINDS, 0)
    for kind in kinds:
        counts[kind] += 1
    return counts


def _reject_floats(value: object, path: str) -> None:
    if type(value) is float:
        raise TypeError(f"{path} must not contain float values, got {value!r}")
    if isinstance(value, Mapping):
        for key, item in value.items():
            if type(key) is float:
                raise TypeError(f"{path} mapping key must not be float, got {key!r}")
            _reject_floats(item, f"{path}.{key}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _reject_floats(item, f"{path}[{idx}]")


def _contains_float(value: object) -> bool:
    if type(value) is float:
        return True
    if isinstance(value, dict):
        return any(type(key) is float or _contains_float(item) for key, item in value.items())
    if isinstance(value, list | tuple):
        return any(_contains_float(item) for item in value)
    if isinstance(value, Mapping):
        return any(type(key) is float or _contains_float(item) for key, item in value.items())
    return False


def _max_burnable_reth_wei(collateral_eth_wei: int, exchange_rate_wad: int) -> int:
    return (collateral_eth_wei * WAD) // exchange_rate_wad


def _require_nested_non_authority(value: object, path: str) -> None:
    if isinstance(value, Mapping):
        for flag in _AUTHORITY_FLAG_NAMES:
            if flag in value and value[flag] is not False:
                raise ValueError(f"{path}.{flag} must be locked to False")
        if "shadow_only" in value and value["shadow_only"] is not True:
            raise ValueError(f"{path}.shadow_only must be locked to True")
        for key, item in value.items():
            _require_nested_non_authority(item, f"{path}.{key}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _require_nested_non_authority(item, f"{path}[{idx}]")


def _verify_benchmark_step_record(
    step: object,
    *,
    expected_gas: int,
    label: str,
) -> None:
    if step is None:
        return
    if not isinstance(step, Mapping):
        raise ValueError(f"{label} must be a mapping or None")
    if "status" in step:
        status = _require_strict_int(step["status"], f"{label}.status", low=0, high=1)
        if status != 1:
            raise ValueError(f"{label}.status must be 1, got {status}")
    if "gas_used" in step:
        gas_used = _require_strict_int(step["gas_used"], f"{label}.gas_used", low=1)
        if gas_used != expected_gas:
            raise ValueError(f"{label}.gas_used ({gas_used}) != expected ({expected_gas})")


def _extract_optional_atomic_0d_gas_measured(
    raw_bench: Mapping[str, Any],
    *,
    section_name: str,
) -> int | None:
    raw_sec = raw_bench.get(section_name)
    if raw_sec is None:
        return None
    if not isinstance(raw_sec, Mapping):
        raise ValueError(f"report.minipool_gas_benchmark.{section_name} must be a mapping or None")
    label = f"report.minipool_gas_benchmark.{section_name}"
    benchmarked = _require_strict_bool(raw_sec.get("benchmarked"), f"{label}.benchmarked")
    passed = _require_strict_bool(raw_sec.get("passed"), f"{label}.passed")
    if not benchmarked:
        if passed:
            raise ValueError(f"{label}.passed cannot be True when benchmarked is False")
        return None
    if not passed:
        raise ValueError(f"{label}.passed must be True when benchmarked is True")

    sec_0d_gas = _require_strict_int(
        raw_sec.get("zero_d_gas"),
        f"{label}.zero_d_gas",
        low=1,
        high=MAX_PROFILE_BASE_GAS,
    )
    _verify_benchmark_step_record(
        raw_sec.get("zero_d"), expected_gas=sec_0d_gas, label=f"{label}.zero_d"
    )
    if "one_d_gas" in raw_sec or "empirical_1d_increment_gas" in raw_sec:
        sec_1d_gas = _require_strict_int(raw_sec.get("one_d_gas"), f"{label}.one_d_gas", low=1)
        sec_emp_1d = _require_strict_int(
            raw_sec.get("empirical_1d_increment_gas"),
            f"{label}.empirical_1d_increment_gas",
        )
        if sec_emp_1d != sec_1d_gas - sec_0d_gas:
            raise ValueError(
                f"{label}.empirical_1d_increment_gas ({sec_emp_1d}) != "
                f"one_d_gas - zero_d_gas ({sec_1d_gas - sec_0d_gas})"
            )
        if sec_emp_1d < MIN_MINIPOOL_GAS_COST:
            raise ValueError(
                f"{label}.empirical_1d_increment_gas must be >= {MIN_MINIPOOL_GAS_COST}, "
                f"got {sec_emp_1d}"
            )
        _verify_benchmark_step_record(
            raw_sec.get("one_d"), expected_gas=sec_1d_gas, label=f"{label}.one_d"
        )
    return sec_0d_gas


def _extract_optional_atomic_0d_gas(
    raw_bench: Mapping[str, Any],
    *,
    section_name: str,
    default_0d_gas: int,
) -> int:
    measured = _extract_optional_atomic_0d_gas_measured(raw_bench, section_name=section_name)
    return default_0d_gas if measured is None else measured


def _verify_pbs_drill_inflow_provenance(
    report: Mapping[str, Any],
    *,
    expected_kinds: frozenset[str],
    label: str,
) -> InflowSourceKind:
    """Fail-closed verify ``fork_provenance.minipools_provenance[0].canonical_inflow_kind``."""
    raw_prov = report.get("fork_provenance")
    if not isinstance(raw_prov, Mapping):
        raise ValueError(f"{label}.fork_provenance must be a mapping")
    if "chain_id" in raw_prov:
        chain_id = _require_strict_int(raw_prov["chain_id"], f"{label}.fork_provenance.chain_id")
        if chain_id != 1:
            raise ValueError(f"{label}.fork_provenance.chain_id must be 1, got {chain_id}")
    raw_mps = raw_prov.get("minipools_provenance")
    if not isinstance(raw_mps, list) or not raw_mps:
        raise ValueError(
            f"{label}.fork_provenance.minipools_provenance must be a non-empty list of mappings"
        )
    first_kind: InflowSourceKind | None = None
    for idx, entry in enumerate(raw_mps):
        if not isinstance(entry, Mapping):
            raise ValueError(
                f"{label}.fork_provenance.minipools_provenance[{idx}] must be a mapping"
            )
        raw_kind = entry.get("canonical_inflow_kind")
        if type(raw_kind) is not str or raw_kind not in expected_kinds:
            raise ValueError(
                f"{label}.fork_provenance.minipools_provenance[{idx}].canonical_inflow_kind "
                f"must be one of {sorted(expected_kinds)}, got {raw_kind!r}"
            )
        checked_kind = _require_inflow_source_kind(
            raw_kind, f"{label}.fork_provenance.minipools_provenance[{idx}].canonical_inflow_kind"
        )
        if first_kind is None:
            first_kind = checked_kind
    if first_kind is None:
        raise ValueError(f"{label}.fork_provenance.minipools_provenance must not be empty")
    return first_kind


def _parse_pbs_drill_gas_profile_detailed(
    report: Mapping[str, Any],
) -> tuple[int, int | None, int | None, int, int]:
    """Fail-closed verify a sealed ``oasis.reth-dynamic-pbs-drill.v1`` report and extract
    empirical ``(inventory_0d_gas, ekubo_0d_gas_or_none, wsteth_0d_gas_or_none,
    cold_overhead_gas, marginal_per_inflow_gas)``.
    """
    if not isinstance(report, Mapping):
        raise TypeError(f"report must be a mapping, got {type(report).__name__}")
    _reject_floats(report, "report")

    if report.get("schema") != PBS_DRILL_SCHEMA:
        raise ValueError(
            f"report.schema must be {PBS_DRILL_SCHEMA!r}, got {report.get('schema')!r}"
        )
    for flag in _AUTHORITY_FLAG_NAMES:
        if report.get(flag) is not False:
            raise ValueError(f"report.{flag} must be locked to False")
    _require_nested_non_authority(report, "report")

    if report.get("raw_signed_tx_redacted") is not True:
        raise ValueError("report.raw_signed_tx_redacted must be True")
    if "all_invariants_passed" in report and report["all_invariants_passed"] is not True:
        raise ValueError("report.all_invariants_passed must be True")

    report_sha = _require_sha256_hex(report.get("report_sha256"), "report.report_sha256")
    unsigned_body = {key: value for key, value in report.items() if key != "report_sha256"}
    if sha256_hex(canonical_json(unsigned_body)) != report_sha:
        raise ValueError("report.report_sha256 mismatch")

    raw_bench = report.get("minipool_gas_benchmark")
    if not isinstance(raw_bench, Mapping):
        raise ValueError("report.minipool_gas_benchmark must be a mapping")
    if raw_bench.get("enabled") is not True:
        raise ValueError("report.minipool_gas_benchmark.enabled must be True")
    if raw_bench.get("passed") is not True:
        raise ValueError("report.minipool_gas_benchmark.passed must be True")

    raw_inv = raw_bench.get("inventory")
    if not isinstance(raw_inv, Mapping):
        raise ValueError("report.minipool_gas_benchmark.inventory must be a mapping")
    if raw_inv.get("benchmarked") is not True:
        raise ValueError("report.minipool_gas_benchmark.inventory.benchmarked must be True")
    if raw_inv.get("passed") is not True:
        raise ValueError("report.minipool_gas_benchmark.inventory.passed must be True")

    inv_label = "report.minipool_gas_benchmark.inventory"
    inv_0d_gas = _require_strict_int(
        raw_inv.get("zero_d_gas"),
        f"{inv_label}.zero_d_gas",
        low=1,
        high=MAX_PROFILE_BASE_GAS,
    )
    inv_1d_gas = _require_strict_int(raw_inv.get("one_d_gas"), f"{inv_label}.one_d_gas", low=1)
    emp_1d = _require_strict_int(
        raw_inv.get("empirical_1d_increment_gas"),
        f"{inv_label}.empirical_1d_increment_gas",
    )
    if emp_1d != inv_1d_gas - inv_0d_gas:
        raise ValueError(
            f"{inv_label}.empirical_1d_increment_gas ({emp_1d}) != "
            f"one_d_gas - zero_d_gas ({inv_1d_gas - inv_0d_gas})"
        )
    if emp_1d < MIN_MINIPOOL_GAS_COST:
        raise ValueError(
            f"{inv_label}.empirical_1d_increment_gas must be >= {MIN_MINIPOOL_GAS_COST}, "
            f"got {emp_1d}"
        )
    _verify_benchmark_step_record(
        raw_inv.get("zero_d"), expected_gas=inv_0d_gas, label=f"{inv_label}.zero_d"
    )
    _verify_benchmark_step_record(
        raw_inv.get("one_d"), expected_gas=inv_1d_gas, label=f"{inv_label}.one_d"
    )

    raw_two_d_gas = raw_inv.get("two_d_gas")
    if raw_two_d_gas is None:
        if raw_inv.get("empirical_2d_increment_gas") is not None:
            raise ValueError(
                f"{inv_label}.empirical_2d_increment_gas must be None when two_d_gas is None"
            )
        if raw_inv.get("marginal_2nd_minipool_gas") is not None:
            raise ValueError(
                f"{inv_label}.marginal_2nd_minipool_gas must be None when two_d_gas is None"
            )
        if raw_inv.get("per_minipool_avg_2d_gas") is not None:
            raise ValueError(
                f"{inv_label}.per_minipool_avg_2d_gas must be None when two_d_gas is None"
            )
        if raw_inv.get("two_d") is not None:
            raise ValueError(f"{inv_label}.two_d must be None when two_d_gas is None")
        if emp_1d > MAX_MINIPOOL_GAS_COST:
            raise ValueError(
                f"{inv_label}.empirical_1d_increment_gas ({emp_1d}) exceeds "
                f"MAX_MINIPOOL_GAS_COST ({MAX_MINIPOOL_GAS_COST})"
            )
        cold_overhead = 0
        marginal_gas = emp_1d
    else:
        inv_2d_gas = _require_strict_int(raw_two_d_gas, f"{inv_label}.two_d_gas", low=1)
        emp_2d = _require_strict_int(
            raw_inv.get("empirical_2d_increment_gas"),
            f"{inv_label}.empirical_2d_increment_gas",
        )
        marginal_2nd = _require_strict_int(
            raw_inv.get("marginal_2nd_minipool_gas"),
            f"{inv_label}.marginal_2nd_minipool_gas",
        )
        if emp_2d != inv_2d_gas - inv_0d_gas:
            raise ValueError(
                f"{inv_label}.empirical_2d_increment_gas ({emp_2d}) != "
                f"two_d_gas - zero_d_gas ({inv_2d_gas - inv_0d_gas})"
            )
        if marginal_2nd != inv_2d_gas - inv_1d_gas:
            raise ValueError(
                f"{inv_label}.marginal_2nd_minipool_gas ({marginal_2nd}) != "
                f"two_d_gas - one_d_gas ({inv_2d_gas - inv_1d_gas})"
            )
        if emp_2d < MIN_MINIPOOL_GAS_COST:
            raise ValueError(
                f"{inv_label}.empirical_2d_increment_gas must be >= {MIN_MINIPOOL_GAS_COST}, "
                f"got {emp_2d}"
            )
        if not MIN_MINIPOOL_GAS_COST <= marginal_2nd <= MAX_MINIPOOL_GAS_COST:
            raise ValueError(
                f"{inv_label}.marginal_2nd_minipool_gas must be in "
                f"{MIN_MINIPOOL_GAS_COST}..{MAX_MINIPOOL_GAS_COST}, got {marginal_2nd}"
            )
        if "per_minipool_avg_2d_gas" in raw_inv and raw_inv["per_minipool_avg_2d_gas"] is not None:
            avg_2d = _require_strict_int(
                raw_inv["per_minipool_avg_2d_gas"],
                f"{inv_label}.per_minipool_avg_2d_gas",
                low=1,
            )
            if avg_2d != emp_2d // 2:
                raise ValueError(
                    f"{inv_label}.per_minipool_avg_2d_gas ({avg_2d}) != "
                    f"empirical_2d_increment_gas // 2 ({emp_2d // 2})"
                )
        _verify_benchmark_step_record(
            raw_inv.get("two_d"), expected_gas=inv_2d_gas, label=f"{inv_label}.two_d"
        )
        cold_overhead = max(0, emp_1d - marginal_2nd)
        if cold_overhead > MAX_PROFILE_OVERHEAD_GAS:
            raise ValueError(
                f"derived first_minipool_cold_overhead_gas ({cold_overhead}) exceeds "
                f"MAX_PROFILE_OVERHEAD_GAS ({MAX_PROFILE_OVERHEAD_GAS})"
            )
        marginal_gas = marginal_2nd

    ekubo_0d_opt = _extract_optional_atomic_0d_gas_measured(
        raw_bench,
        section_name="atomic_ekubo",
    )
    wsteth_0d_opt = _extract_optional_atomic_0d_gas_measured(
        raw_bench,
        section_name="atomic_wsteth_two_hop",
    )
    return (inv_0d_gas, ekubo_0d_opt, wsteth_0d_opt, cold_overhead, marginal_gas)


def _parse_pbs_drill_gas_profile(report: Mapping[str, Any]) -> tuple[int, int, int, int, int]:
    """Fail-closed verify a sealed ``oasis.reth-dynamic-pbs-drill.v1`` report and extract
    empirical ``(inventory_0d_gas, ekubo_0d_gas, wsteth_0d_gas, first_minipool_cold_overhead_gas,
    marginal_per_minipool_gas)``.
    """
    inv_0d, ekubo_0d_opt, wsteth_0d_opt, cold_overhead, marginal_gas = (
        _parse_pbs_drill_gas_profile_detailed(report)
    )
    ekubo_0d_gas = DEFAULT_EKUBO_0D_GAS if ekubo_0d_opt is None else ekubo_0d_opt
    wsteth_0d_gas = DEFAULT_WSTETH_0D_GAS if wsteth_0d_opt is None else wsteth_0d_opt
    return (inv_0d, ekubo_0d_gas, wsteth_0d_gas, cold_overhead, marginal_gas)


# ---------------------------------------------------------------------------
# Strict Pure-Integer Domain Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DistributableMinipool:
    """Immutable Rocket Pool inflow target eligible for pre-burn reward distribution.

    Supports classic Minipools (``minipool_v3``, ``minipool_legacy`` via
    ``distributeBalance(true)``) as well as Wave 47/48 Saturn-1 Megapools (``megapool``) and
    Node Distributors (``node_distributor``) via ``distribute()``.
    """

    address: str
    eth_balance_wei: int
    protocol_share_eth_wei: int
    gas_cost: int = DEFAULT_MINIPOOL_DISTRIBUTE_GAS
    allowlisted: bool = True
    source_kind: InflowSourceKind = "minipool_v3"

    def __post_init__(self) -> None:
        normalized = _normalize_nonzero_address(self.address, "address")
        object.__setattr__(self, "address", normalized)
        eth_balance = _require_strict_int(
            self.eth_balance_wei, "eth_balance_wei", low=0, high=UINT256_MAX
        )
        _require_strict_int(
            self.protocol_share_eth_wei,
            "protocol_share_eth_wei",
            low=0,
            high=eth_balance,
        )
        _require_strict_int(
            self.gas_cost,
            "gas_cost",
            low=MIN_MINIPOOL_GAS_COST,
            high=MAX_MINIPOOL_GAS_COST,
        )
        _require_strict_bool(self.allowlisted, "allowlisted")
        kind = _require_inflow_source_kind(self.source_kind, "source_kind")
        object.__setattr__(self, "source_kind", kind)

    @classmethod
    def for_source_kind(
        cls,
        address: str,
        eth_balance_wei: int,
        protocol_share_eth_wei: int,
        *,
        source_kind: InflowSourceKind,
        gas_profile: BatchGasProfile | None = None,
        allowlisted: bool = True,
    ) -> DistributableMinipool:
        """Construct a candidate with exact empirical marginal gas for ``source_kind``."""
        kind = _require_inflow_source_kind(source_kind, "source_kind")
        profile = BatchGasProfile.wave48_canonical_profile() if gas_profile is None else gas_profile
        if not isinstance(profile, BatchGasProfile):
            raise TypeError(
                f"gas_profile must be a BatchGasProfile or None, got {type(profile).__name__}"
            )
        return cls(
            address=address,
            eth_balance_wei=eth_balance_wei,
            protocol_share_eth_wei=protocol_share_eth_wei,
            gas_cost=profile.marginal_gas_for_source_kind(kind),
            allowlisted=allowlisted,
            source_kind=kind,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "address": self.address,
            "eth_balance_wei": self.eth_balance_wei,
            "protocol_share_eth_wei": self.protocol_share_eth_wei,
            "gas_cost": self.gas_cost,
            "allowlisted": self.allowlisted,
            "source_kind": self.source_kind,
        }


@dataclass(frozen=True, slots=True)
class BatchGasProfile:
    """Pure-integer 0d baseline, 3-class inflow gas curves, and packed-to-struct overheads."""

    inventory_0d_gas: int = DEFAULT_INVENTORY_0D_GAS
    ekubo_0d_gas: int = DEFAULT_EKUBO_0D_GAS
    wsteth_0d_gas: int = DEFAULT_WSTETH_0D_GAS
    inventory_packed_to_struct_overhead_gas: int = DEFAULT_INVENTORY_PACKED_TO_STRUCT_OVERHEAD_GAS
    ekubo_packed_to_struct_overhead_gas: int = DEFAULT_EKUBO_PACKED_TO_STRUCT_OVERHEAD_GAS
    wsteth_packed_to_struct_overhead_gas: int = DEFAULT_WSTETH_PACKED_TO_STRUCT_OVERHEAD_GAS
    first_minipool_cold_overhead_gas: int = DEFAULT_FIRST_MINIPOOL_COLD_OVERHEAD_GAS
    minipool_marginal_gas: int = DEFAULT_ADDITIONAL_MINIPOOL_DISTRIBUTE_GAS
    megapool_marginal_gas: int = WAVE48_MEGAPOOL_MARGINAL_GAS
    megapool_cold_overhead_gas: int = WAVE48_MEGAPOOL_COLD_OVERHEAD_GAS
    node_distributor_marginal_gas: int = WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS
    node_distributor_cold_overhead_gas: int = WAVE48_NODE_DISTRIBUTOR_COLD_OVERHEAD_GAS

    def __post_init__(self) -> None:
        _require_strict_int(
            self.inventory_0d_gas, "inventory_0d_gas", low=1, high=MAX_PROFILE_BASE_GAS
        )
        _require_strict_int(self.ekubo_0d_gas, "ekubo_0d_gas", low=1, high=MAX_PROFILE_BASE_GAS)
        _require_strict_int(self.wsteth_0d_gas, "wsteth_0d_gas", low=1, high=MAX_PROFILE_BASE_GAS)
        _require_strict_int(
            self.inventory_packed_to_struct_overhead_gas,
            "inventory_packed_to_struct_overhead_gas",
            low=0,
            high=MAX_PROFILE_OVERHEAD_GAS,
        )
        _require_strict_int(
            self.ekubo_packed_to_struct_overhead_gas,
            "ekubo_packed_to_struct_overhead_gas",
            low=0,
            high=MAX_PROFILE_OVERHEAD_GAS,
        )
        _require_strict_int(
            self.wsteth_packed_to_struct_overhead_gas,
            "wsteth_packed_to_struct_overhead_gas",
            low=0,
            high=MAX_PROFILE_OVERHEAD_GAS,
        )
        _require_strict_int(
            self.first_minipool_cold_overhead_gas,
            "first_minipool_cold_overhead_gas",
            low=0,
            high=MAX_PROFILE_OVERHEAD_GAS,
        )
        _require_strict_int(
            self.minipool_marginal_gas,
            "minipool_marginal_gas",
            low=MIN_MINIPOOL_GAS_COST,
            high=MAX_MINIPOOL_GAS_COST,
        )
        _require_strict_int(
            self.megapool_marginal_gas,
            "megapool_marginal_gas",
            low=MIN_MINIPOOL_GAS_COST,
            high=MAX_MINIPOOL_GAS_COST,
        )
        _require_strict_int(
            self.megapool_cold_overhead_gas,
            "megapool_cold_overhead_gas",
            low=0,
            high=MAX_PROFILE_OVERHEAD_GAS,
        )
        _require_strict_int(
            self.node_distributor_marginal_gas,
            "node_distributor_marginal_gas",
            low=MIN_MINIPOOL_GAS_COST,
            high=MAX_MINIPOOL_GAS_COST,
        )
        _require_strict_int(
            self.node_distributor_cold_overhead_gas,
            "node_distributor_cold_overhead_gas",
            low=0,
            high=MAX_PROFILE_OVERHEAD_GAS,
        )

    @classmethod
    def wave48_canonical_profile(cls) -> BatchGasProfile:
        """Return exact Wave 47/48 Osaka Anvil 3-class canonical ``EXTCODEHASH`` gas profile.

        All three curves measured empirically on Ethereum Mainnet Osaka Anvil forks (Block 26.74M)
        with ``raw_fallback`` + 4-way canonical ``EXTCODEHASH`` and ZERO ``setApprovedMinipool``
        storage writes:
        - ``minipool_v3``: 42,731 marginal + 6,876 cold = 49,607 (1d)
        - ``megapool``: 99,254 marginal + 54,888 cold = 154,142 (1d)
        - ``node_distributor``: 118,817 marginal + 51,588 cold = 170,405 (1d)
        """
        return cls(
            inventory_0d_gas=WAVE47_INVENTORY_0D_RAW_FALLBACK_GAS,
            ekubo_0d_gas=WAVE47_EKUBO_0D_CANONICAL_GAS,
            wsteth_0d_gas=WAVE47_WSTETH_0D_CANONICAL_GAS,
            first_minipool_cold_overhead_gas=WAVE47_V3_MINIPOOL_COLD_OVERHEAD_GAS,
            minipool_marginal_gas=WAVE47_V3_MINIPOOL_MARGINAL_GAS,
            megapool_marginal_gas=WAVE48_MEGAPOOL_MARGINAL_GAS,
            megapool_cold_overhead_gas=WAVE48_MEGAPOOL_COLD_OVERHEAD_GAS,
            node_distributor_marginal_gas=WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS,
            node_distributor_cold_overhead_gas=WAVE48_NODE_DISTRIBUTOR_COLD_OVERHEAD_GAS,
        )

    def marginal_gas_for_source_kind(self, source_kind: str) -> int:
        """Return the empirical 2nd+ marginal gas cost for ``source_kind``."""
        kind = _require_inflow_source_kind(source_kind, "source_kind")
        if kind in _MINIPOOL_SOURCE_KIND_SET:
            return self.minipool_marginal_gas
        if kind == "megapool":
            return self.megapool_marginal_gas
        return self.node_distributor_marginal_gas

    def cold_overhead_for_source_kind(self, source_kind: str) -> int:
        """Return the one-time first-in-class cold gas overhead for ``source_kind``."""
        kind = _require_inflow_source_kind(source_kind, "source_kind")
        if kind in _MINIPOOL_SOURCE_KIND_SET:
            return self.first_minipool_cold_overhead_gas
        if kind == "megapool":
            return self.megapool_cold_overhead_gas
        return self.node_distributor_cold_overhead_gas

    def first_call_gas_for_source_kind(self, source_kind: str) -> int:
        """Return the exact 1d gas increment (marginal + first-class cold overhead)."""
        kind = _require_inflow_source_kind(source_kind, "source_kind")
        return self.marginal_gas_for_source_kind(kind) + self.cold_overhead_for_source_kind(kind)

    def first_minipool_overhead_for_k(self, k: int) -> int:
        """Return one-time first-minipool cold gas overhead (``0`` for ``k == 0``)."""
        k_val = _require_strict_int(k, "k", low=0, high=MAX_SCHEDULABLE_MINIPOOLS)
        return 0 if k_val == 0 else self.first_minipool_cold_overhead_gas

    def minipool_batch_gas(self, k: int, per_minipool_gas_costs: Sequence[int]) -> int:
        """Return exact dual-tier minipool batch gas for ``k`` minipools.

        Returns ``0`` when ``k == 0``, otherwise
        ``sum(per_minipool_gas_costs) + self.first_minipool_cold_overhead_gas``.
        """
        k_val = _require_strict_int(k, "k", low=0, high=MAX_SCHEDULABLE_MINIPOOLS)
        if isinstance(per_minipool_gas_costs, str | bytes | bytearray | Mapping) or not isinstance(
            per_minipool_gas_costs, Sequence
        ):
            raise TypeError("per_minipool_gas_costs must be a sequence of ints")
        if len(per_minipool_gas_costs) != k_val:
            raise ValueError(
                f"per_minipool_gas_costs length ({len(per_minipool_gas_costs)}) must equal k "
                f"({k_val})"
            )
        total_marginal = 0
        for idx, cost in enumerate(per_minipool_gas_costs):
            total_marginal += _require_strict_int(
                cost,
                f"per_minipool_gas_costs[{idx}]",
                low=MIN_MINIPOOL_GAS_COST,
                high=MAX_MINIPOOL_GAS_COST,
            )
        if k_val == 0:
            return 0
        return total_marginal + self.first_minipool_cold_overhead_gas

    def heterogeneous_batch_gas(self, candidates: Sequence[DistributableMinipool]) -> int:
        """Return exact pure-integer multi-class inflow gas for a heterogeneous candidate subset.

        Each distinct inflow class present in ``candidates`` pays its cold overhead ONCE:
        - ``minipool_v3`` / ``minipool_legacy`` share ``first_minipool_cold_overhead_gas``,
        - ``megapool`` pays ``megapool_cold_overhead_gas``,
        - ``node_distributor`` pays ``node_distributor_cold_overhead_gas``,
        plus ``sum(c.gas_cost for c in candidates)``. When all candidates are ``minipool_v3``,
        this matches :meth:`minipool_batch_gas` identically.
        """
        if isinstance(candidates, str | bytes | bytearray | Mapping) or not isinstance(
            candidates, Sequence
        ):
            raise TypeError("candidates must be a sequence of DistributableMinipool")
        if len(candidates) > MAX_SCHEDULABLE_MINIPOOLS:
            raise ValueError(
                f"candidates length ({len(candidates)}) exceeds MAX_SCHEDULABLE_MINIPOOLS "
                f"({MAX_SCHEDULABLE_MINIPOOLS})"
            )
        if not candidates:
            return 0

        total_marginal = 0
        has_minipool = False
        has_megapool = False
        has_node_distributor = False
        for idx, item in enumerate(candidates):
            if not isinstance(item, DistributableMinipool):
                raise TypeError(
                    f"candidates[{idx}] must be DistributableMinipool, got {type(item).__name__}"
                )
            total_marginal += item.gas_cost
            if item.source_kind in _MINIPOOL_SOURCE_KIND_SET:
                has_minipool = True
            elif item.source_kind == "megapool":
                has_megapool = True
            else:
                has_node_distributor = True

        cold_total = 0
        if has_minipool:
            cold_total += self.first_minipool_cold_overhead_gas
        if has_megapool:
            cold_total += self.megapool_cold_overhead_gas
        if has_node_distributor:
            cold_total += self.node_distributor_cold_overhead_gas
        return total_marginal + cold_total

    @classmethod
    def from_pbs_drill_report(cls, report: Mapping[str, Any]) -> BatchGasProfile:
        """Fail-closed construct a :class:`BatchGasProfile` from a sealed
        ``oasis.reth-dynamic-pbs-drill.v1`` report containing a passing
        ``minipool_gas_benchmark``.
        """
        inv_0d, ekubo_0d, wsteth_0d, cold_overhead, marginal = _parse_pbs_drill_gas_profile(report)
        return cls(
            inventory_0d_gas=inv_0d,
            ekubo_0d_gas=ekubo_0d,
            wsteth_0d_gas=wsteth_0d,
            first_minipool_cold_overhead_gas=cold_overhead,
            minipool_marginal_gas=marginal,
        )

    @classmethod
    def from_pbs_drill_reports(
        cls,
        *,
        minipool_report: Mapping[str, Any] | None = None,
        megapool_report: Mapping[str, Any] | None = None,
        node_distributor_report: Mapping[str, Any] | None = None,
    ) -> BatchGasProfile:
        """Fail-closed compose a unified 3-class :class:`BatchGasProfile` from sealed
        ``oasis.reth-dynamic-pbs-drill.v1`` reports.

        Verifies every supplied report's SHA-256 seal, locked non-authority flags, passing
        ``minipool_gas_benchmark``, and
        ``fork_provenance.minipools_provenance[0].canonical_inflow_kind`` matching its designated
        source class (``minipool_v3``/``minipool_legacy``, ``megapool``, or ``node_distributor``).
        Unsupplied source classes retain Wave 47/48 canonical Osaka curves.
        """
        if minipool_report is None and megapool_report is None and node_distributor_report is None:
            raise ValueError(
                "at least one of minipool_report, megapool_report, or "
                "node_distributor_report must be provided"
            )

        base = cls.wave48_canonical_profile()
        inv_0d_candidates: list[int] = []
        ekubo_0d_candidates: list[int] = []
        wsteth_0d_candidates: list[int] = []

        mp_marginal = base.minipool_marginal_gas
        mp_cold = base.first_minipool_cold_overhead_gas
        mega_marginal = base.megapool_marginal_gas
        mega_cold = base.megapool_cold_overhead_gas
        nd_marginal = base.node_distributor_marginal_gas
        nd_cold = base.node_distributor_cold_overhead_gas

        if minipool_report is not None:
            inv_0d, ek_0d, ws_0d, cold, marg = _parse_pbs_drill_gas_profile_detailed(
                minipool_report
            )
            _verify_pbs_drill_inflow_provenance(
                minipool_report,
                expected_kinds=_MINIPOOL_SOURCE_KIND_SET,
                label="minipool_report",
            )
            inv_0d_candidates.append(inv_0d)
            if ek_0d is not None:
                ekubo_0d_candidates.append(ek_0d)
            if ws_0d is not None:
                wsteth_0d_candidates.append(ws_0d)
            mp_marginal = marg
            mp_cold = cold

        if megapool_report is not None:
            inv_0d, ek_0d, ws_0d, cold, marg = _parse_pbs_drill_gas_profile_detailed(
                megapool_report
            )
            _verify_pbs_drill_inflow_provenance(
                megapool_report,
                expected_kinds=frozenset({"megapool"}),
                label="megapool_report",
            )
            inv_0d_candidates.append(inv_0d)
            if ek_0d is not None:
                ekubo_0d_candidates.append(ek_0d)
            if ws_0d is not None:
                wsteth_0d_candidates.append(ws_0d)
            mega_marginal = marg
            mega_cold = cold

        if node_distributor_report is not None:
            inv_0d, ek_0d, ws_0d, cold, marg = _parse_pbs_drill_gas_profile_detailed(
                node_distributor_report
            )
            _verify_pbs_drill_inflow_provenance(
                node_distributor_report,
                expected_kinds=frozenset({"node_distributor"}),
                label="node_distributor_report",
            )
            inv_0d_candidates.append(inv_0d)
            if ek_0d is not None:
                ekubo_0d_candidates.append(ek_0d)
            if ws_0d is not None:
                wsteth_0d_candidates.append(ws_0d)
            nd_marginal = marg
            nd_cold = cold

        return cls(
            inventory_0d_gas=inv_0d_candidates[0] if inv_0d_candidates else base.inventory_0d_gas,
            ekubo_0d_gas=ekubo_0d_candidates[0] if ekubo_0d_candidates else base.ekubo_0d_gas,
            wsteth_0d_gas=wsteth_0d_candidates[0] if wsteth_0d_candidates else base.wsteth_0d_gas,
            first_minipool_cold_overhead_gas=mp_cold,
            minipool_marginal_gas=mp_marginal,
            megapool_marginal_gas=mega_marginal,
            megapool_cold_overhead_gas=mega_cold,
            node_distributor_marginal_gas=nd_marginal,
            node_distributor_cold_overhead_gas=nd_cold,
        )

    def packed_to_struct_overhead_for_route(self, route_family: str, k: int) -> int:
        """Return exact packed-to-struct transition gas overhead for ``(route_family, k)``."""
        family = _require_route_family(route_family, "route_family")
        k_val = _require_strict_int(k, "k", low=0, high=MAX_SCHEDULABLE_MINIPOOLS)
        if family == "light_inventory":
            return self.inventory_packed_to_struct_overhead_gas if k_val >= 3 else 0
        if family == "direct_single":
            return self.ekubo_packed_to_struct_overhead_gas if k_val >= 2 else 0
        if family == "wsteth_two_hop":
            return self.wsteth_packed_to_struct_overhead_gas if k_val >= 2 else 0
        return 0

    def base_0d_gas_for_route(self, route_family: str) -> int:
        """Return the empirical 0d baseline gas for ``route_family``."""
        family = _require_route_family(route_family, "route_family")
        if family == "light_inventory":
            return self.inventory_0d_gas
        if family == "direct_single":
            return self.ekubo_0d_gas
        if family == "wsteth_two_hop":
            return self.wsteth_0d_gas
        return DEFAULT_DIRECT_SPLIT_GAS

    def total_estimated_gas(self, route_family: str, k: int, extra_minipool_gas: int) -> int:
        """Return total estimated gas = 0d baseline + extra minipool gas + struct overhead."""
        k_val = _require_strict_int(k, "k", low=0, high=MAX_SCHEDULABLE_MINIPOOLS)
        max_extra_for_k = (
            0 if k_val == 0 else k_val * MAX_MINIPOOL_GAS_COST + MAX_PROFILE_OVERHEAD_GAS
        )
        extra_gas = _require_strict_int(
            extra_minipool_gas,
            "extra_minipool_gas",
            low=0,
            high=max_extra_for_k,
        )
        return (
            self.base_0d_gas_for_route(route_family)
            + extra_gas
            + self.packed_to_struct_overhead_for_route(route_family, k_val)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "inventory_0d_gas": self.inventory_0d_gas,
            "ekubo_0d_gas": self.ekubo_0d_gas,
            "wsteth_0d_gas": self.wsteth_0d_gas,
            "inventory_packed_to_struct_overhead_gas": (
                self.inventory_packed_to_struct_overhead_gas
            ),
            "ekubo_packed_to_struct_overhead_gas": self.ekubo_packed_to_struct_overhead_gas,
            "wsteth_packed_to_struct_overhead_gas": self.wsteth_packed_to_struct_overhead_gas,
            "first_minipool_cold_overhead_gas": self.first_minipool_cold_overhead_gas,
            "minipool_marginal_gas": self.minipool_marginal_gas,
            "megapool_marginal_gas": self.megapool_marginal_gas,
            "megapool_cold_overhead_gas": self.megapool_cold_overhead_gas,
            "node_distributor_marginal_gas": self.node_distributor_marginal_gas,
            "node_distributor_cold_overhead_gas": self.node_distributor_cold_overhead_gas,
        }


DEFAULT_BATCH_GAS_PROFILE: Final[BatchGasProfile] = BatchGasProfile()
WAVE48_CANONICAL_BATCH_GAS_PROFILE: Final[BatchGasProfile] = (
    BatchGasProfile.wave48_canonical_profile()
)


def gas_profile_from_pbs_drill_report(
    report: Mapping[str, Any],
) -> tuple[BatchGasProfile, int]:
    """Fail-closed verify a sealed ``oasis.reth-dynamic-pbs-drill.v1`` report and return
    ``(profile, marginal_per_minipool_gas)``.

    When ``minipool_gas_benchmark.inventory.two_d_gas`` is present, ``marginal_per_minipool_gas``
    is ``marginal_2nd_minipool_gas`` and ``profile.first_minipool_cold_overhead_gas`` is
    ``max(0, empirical_1d_increment_gas - marginal_2nd_minipool_gas)``. When only 1d was
    benchmarked, ``marginal_per_minipool_gas`` is ``empirical_1d_increment_gas`` with
    ``first_minipool_cold_overhead_gas = 0``.
    """
    inv_0d, ekubo_0d, wsteth_0d, cold_overhead, marginal_gas = _parse_pbs_drill_gas_profile(report)
    profile = BatchGasProfile(
        inventory_0d_gas=inv_0d,
        ekubo_0d_gas=ekubo_0d,
        wsteth_0d_gas=wsteth_0d,
        first_minipool_cold_overhead_gas=cold_overhead,
        minipool_marginal_gas=marginal_gas,
    )
    return (profile, marginal_gas)


def select_call_style_for_route_and_k(route_family: str, k: int) -> CallStyle:
    """Map ``(route_family, k)`` to its exact Wave 43 fixed-width packed vs struct call style.

    - ``light_inventory``: ``0 -> packed_0d``, ``1 -> packed_1d``, ``2 -> packed_2d``,
      ``3..8 -> struct_multi_d``
    - ``direct_single`` / ``wsteth_two_hop``: ``0 -> packed_0d``, ``1 -> packed_1d``,
      ``2..8 -> struct_multi_d``
    - other / split routes: ``struct_multi_d``
    """
    family = _require_nonempty_str(route_family, "route_family")
    k_val = _require_strict_int(k, "k", low=0, high=MAX_SCHEDULABLE_MINIPOOLS)
    if family == "light_inventory":
        if k_val == 0:
            return "packed_0d"
        if k_val == 1:
            return "packed_1d"
        if k_val == 2:
            return "packed_2d"
        return "struct_multi_d"
    if family in ("direct_single", "wsteth_two_hop"):
        if k_val == 0:
            return "packed_0d"
        if k_val == 1:
            return "packed_1d"
        return "struct_multi_d"
    return "struct_multi_d"


@dataclass(frozen=True, slots=True)
class BatchEvaluationPoint:
    """Per-``k`` pure-integer capacity-bounded batch sweep evaluation result."""

    k: int
    minipools: tuple[str, ...]
    cumulative_collateral_eth_wei: int
    max_burnable_reth_wei: int
    extra_minipool_gas: int
    has_optimal: bool
    optimal_burn_size_reth_wei: int | None
    optimal_route_family: RouteFamily | None
    selected_call_style: CallStyle | None
    expected_net_profit_wei: int | None
    marginal_net_profit_delta_wei: int | None
    policy_max_bribe_wei: int | None
    decision_sha256: str | None
    capacity_exhausted: bool
    unbounded_would_exceed_capacity: bool

    def __post_init__(self) -> None:
        k_val = _require_strict_int(self.k, "k", low=0, high=MAX_SCHEDULABLE_MINIPOOLS)
        if type(self.minipools) is not tuple:
            raise TypeError(f"minipools must be a tuple[str, ...], got {type(self.minipools)}")
        if len(self.minipools) != k_val:
            raise ValueError(f"minipools length ({len(self.minipools)}) must equal k ({k_val})")
        normalized_addrs: list[str] = []
        seen_addrs: set[str] = set()
        for idx, addr in enumerate(self.minipools):
            norm = _normalize_nonzero_address(addr, f"minipools[{idx}]")
            if norm in seen_addrs:
                raise ValueError(f"duplicate minipool address in evaluation point: {norm}")
            seen_addrs.add(norm)
            normalized_addrs.append(norm)
        object.__setattr__(self, "minipools", tuple(normalized_addrs))

        _require_strict_int(
            self.cumulative_collateral_eth_wei,
            "cumulative_collateral_eth_wei",
            low=0,
            high=UINT256_MAX,
        )
        max_burn = _require_strict_int(
            self.max_burnable_reth_wei, "max_burnable_reth_wei", low=0, high=UINT256_MAX
        )
        max_extra_for_k = (
            0 if k_val == 0 else k_val * MAX_MINIPOOL_GAS_COST + MAX_PROFILE_OVERHEAD_GAS
        )
        extra_gas = _require_strict_int(
            self.extra_minipool_gas,
            "extra_minipool_gas",
            low=0,
            high=MAX_TOTAL_MINIPOOL_BATCH_GAS,
        )
        if k_val == 0 and extra_gas != 0:
            raise ValueError(f"extra_minipool_gas must be 0 when k == 0, got {extra_gas}")
        if k_val > 0 and extra_gas < k_val * MIN_MINIPOOL_GAS_COST:
            raise ValueError(f"extra_minipool_gas ({extra_gas}) is below minimum for k={k_val}")
        if k_val > 0 and extra_gas > max_extra_for_k:
            raise ValueError(
                f"extra_minipool_gas ({extra_gas}) exceeds maximum ({max_extra_for_k}) for "
                f"k={k_val}"
            )

        has_opt = _require_strict_bool(self.has_optimal, "has_optimal")
        cap_exh = _require_strict_bool(self.capacity_exhausted, "capacity_exhausted")
        _require_strict_bool(
            self.unbounded_would_exceed_capacity, "unbounded_would_exceed_capacity"
        )
        if max_burn == 0 and not cap_exh:
            raise ValueError("capacity_exhausted must be True when max_burnable_reth_wei == 0")

        if k_val == 0:
            if self.marginal_net_profit_delta_wei is not None:
                raise ValueError("marginal_net_profit_delta_wei must be None when k == 0")
        else:
            _require_strict_int(self.marginal_net_profit_delta_wei, "marginal_net_profit_delta_wei")

        if has_opt:
            if cap_exh:
                raise ValueError("capacity_exhausted cannot be True when has_optimal is True")
            _require_strict_int(
                self.optimal_burn_size_reth_wei,
                "optimal_burn_size_reth_wei",
                low=1,
                high=max_burn,
            )
            fam = _require_route_family(self.optimal_route_family, "optimal_route_family")
            style = _require_call_style(self.selected_call_style, "selected_call_style")
            expected_style = select_call_style_for_route_and_k(fam, k_val)
            if style != expected_style:
                raise ValueError(
                    f"selected_call_style ({style!r}) does not match {expected_style!r} "
                    f"for route_family={fam!r}, k={k_val}"
                )
            _require_strict_int(self.expected_net_profit_wei, "expected_net_profit_wei", low=1)
            _require_strict_int(self.policy_max_bribe_wei, "policy_max_bribe_wei", low=0)
            _require_sha256_hex(self.decision_sha256, "decision_sha256")
        else:
            if (
                self.optimal_burn_size_reth_wei is not None
                or self.optimal_route_family is not None
                or self.selected_call_style is not None
                or self.expected_net_profit_wei is not None
                or self.policy_max_bribe_wei is not None
                or self.decision_sha256 is not None
            ):
                raise ValueError("optimal winner fields must all be None when has_optimal is False")

    def to_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "minipools": list(self.minipools),
            "cumulative_collateral_eth_wei": self.cumulative_collateral_eth_wei,
            "max_burnable_reth_wei": self.max_burnable_reth_wei,
            "extra_minipool_gas": self.extra_minipool_gas,
            "has_optimal": self.has_optimal,
            "optimal_burn_size_reth_wei": self.optimal_burn_size_reth_wei,
            "optimal_route_family": self.optimal_route_family,
            "selected_call_style": self.selected_call_style,
            "expected_net_profit_wei": self.expected_net_profit_wei,
            "marginal_net_profit_delta_wei": self.marginal_net_profit_delta_wei,
            "policy_max_bribe_wei": self.policy_max_bribe_wei,
            "decision_sha256": self.decision_sha256,
            "capacity_exhausted": self.capacity_exhausted,
            "unbounded_would_exceed_capacity": self.unbounded_would_exceed_capacity,
        }


@dataclass(frozen=True, slots=True)
class MinipoolBatchScheduleResult:
    """Sealed, zero-authority, deterministic output of ``schedule_minipool_burn_batch``."""

    schema: Literal["oasis.reth-minipool-batch-schedule.v1"]
    schedule_sha256: str
    block_number: int
    existing_collateral_eth_wei: int
    exchange_rate_wad: int
    base_fee_wei: int
    candidates_submitted: int
    candidates_eligible: int
    max_k_evaluated: int
    has_optimal: bool
    optimal_k: int | None
    selected_minipools: tuple[str, ...]
    selected_call_style: CallStyle | None
    cumulative_collateral_eth_wei: int
    max_burnable_reth_wei: int
    optimal_burn_size_reth_wei: int | None
    optimal_route_family: RouteFamily | None
    expected_net_profit_wei: int | None
    policy_max_bribe_wei: int | None
    decision_sha256: str | None
    evaluations_by_k: tuple[BatchEvaluationPoint, ...]
    execution_eligible: Literal[False] = False
    release_permitted: Literal[False] = False
    promotion_evaluated: Literal[False] = False
    counts_toward_direct_5bps_gate: Literal[False] = False

    def __post_init__(self) -> None:
        if self.schema != MINIPOOL_BATCH_SCHEDULE_SCHEMA:
            raise ValueError(
                f"schema must be {MINIPOOL_BATCH_SCHEDULE_SCHEMA!r}, got {self.schema!r}"
            )
        _require_sha256_hex(self.schedule_sha256, "schedule_sha256")
        _require_strict_int(self.block_number, "block_number", low=0, high=UINT64_MAX)
        _require_strict_int(
            self.existing_collateral_eth_wei,
            "existing_collateral_eth_wei",
            low=0,
            high=UINT256_MAX,
        )
        _require_strict_int(self.exchange_rate_wad, "exchange_rate_wad", low=1, high=UINT256_MAX)
        _require_strict_int(self.base_fee_wei, "base_fee_wei", low=0, high=UINT256_MAX)
        submitted = _require_strict_int(self.candidates_submitted, "candidates_submitted", low=0)
        eligible = _require_strict_int(
            self.candidates_eligible, "candidates_eligible", low=0, high=submitted
        )
        max_k = _require_strict_int(
            self.max_k_evaluated,
            "max_k_evaluated",
            low=0,
            high=min(MAX_SCHEDULABLE_MINIPOOLS, eligible),
        )
        if type(self.evaluations_by_k) is not tuple or len(self.evaluations_by_k) != max_k + 1:
            raise ValueError(
                f"evaluations_by_k must be a tuple of length max_k_evaluated + 1 ({max_k + 1})"
            )
        for idx, pt in enumerate(self.evaluations_by_k):
            if not isinstance(pt, BatchEvaluationPoint):
                raise TypeError(f"evaluations_by_k[{idx}] must be BatchEvaluationPoint")
            if pt.k != idx:
                raise ValueError(f"evaluations_by_k[{idx}].k must equal {idx}, got {pt.k}")

        if type(self.selected_minipools) is not tuple:
            raise TypeError("selected_minipools must be a tuple[str, ...]")
        _require_strict_bool(self.has_optimal, "has_optimal")
        _require_strict_int(
            self.cumulative_collateral_eth_wei,
            "cumulative_collateral_eth_wei",
            low=0,
            high=UINT256_MAX,
        )
        _require_strict_int(
            self.max_burnable_reth_wei, "max_burnable_reth_wei", low=0, high=UINT256_MAX
        )

        if self.execution_eligible is not False:
            raise ValueError("execution_eligible must be locked to False")
        if self.release_permitted is not False:
            raise ValueError("release_permitted must be locked to False")
        if self.promotion_evaluated is not False:
            raise ValueError("promotion_evaluated must be locked to False")
        if self.counts_toward_direct_5bps_gate is not False:
            raise ValueError("counts_toward_direct_5bps_gate must be locked to False")

        expected_opt: BatchEvaluationPoint | None = None
        for idx, pt in enumerate(self.evaluations_by_k):
            if pt.max_burnable_reth_wei != _max_burnable_reth_wei(
                pt.cumulative_collateral_eth_wei, self.exchange_rate_wad
            ):
                raise ValueError(f"evaluations_by_k[{idx}].max_burnable_reth_wei mismatch")
            if idx == 0:
                if pt.cumulative_collateral_eth_wei != self.existing_collateral_eth_wei:
                    raise ValueError(
                        "evaluations_by_k[0].cumulative_collateral_eth_wei must equal "
                        "existing_collateral_eth_wei"
                    )
            else:
                prev = self.evaluations_by_k[idx - 1]
                if pt.minipools[:-1] != prev.minipools:
                    raise ValueError(f"evaluations_by_k[{idx}].minipools breaks prefix chain")
                if pt.cumulative_collateral_eth_wei <= prev.cumulative_collateral_eth_wei:
                    raise ValueError(
                        f"evaluations_by_k[{idx}].cumulative_collateral_eth_wei must increase"
                    )
            if (
                pt.has_optimal
                and pt.expected_net_profit_wei is not None
                and pt.optimal_burn_size_reth_wei is not None
                and (
                    expected_opt is None
                    or (
                        expected_opt.expected_net_profit_wei is not None
                        and expected_opt.optimal_burn_size_reth_wei is not None
                        and (-pt.expected_net_profit_wei, pt.k, pt.optimal_burn_size_reth_wei)
                        < (
                            -expected_opt.expected_net_profit_wei,
                            expected_opt.k,
                            expected_opt.optimal_burn_size_reth_wei,
                        )
                    )
                )
            ):
                expected_opt = pt

        if self.has_optimal is not (expected_opt is not None):
            raise ValueError("has_optimal inconsistent with evaluations_by_k")
        if expected_opt is None:
            if (
                self.optimal_k is not None
                or self.selected_minipools != ()
                or self.selected_call_style is not None
                or self.cumulative_collateral_eth_wei != self.existing_collateral_eth_wei
                or self.max_burnable_reth_wei
                != _max_burnable_reth_wei(self.existing_collateral_eth_wei, self.exchange_rate_wad)
                or self.optimal_burn_size_reth_wei is not None
                or self.optimal_route_family is not None
                or self.expected_net_profit_wei is not None
                or self.policy_max_bribe_wei is not None
                or self.decision_sha256 is not None
            ):
                raise ValueError("summary fields inconsistent with has_optimal=False")
        elif (
            self.optimal_k != expected_opt.k
            or self.selected_minipools != expected_opt.minipools
            or self.selected_call_style != expected_opt.selected_call_style
            or self.cumulative_collateral_eth_wei != expected_opt.cumulative_collateral_eth_wei
            or self.max_burnable_reth_wei != expected_opt.max_burnable_reth_wei
            or self.optimal_burn_size_reth_wei != expected_opt.optimal_burn_size_reth_wei
            or self.optimal_route_family != expected_opt.optimal_route_family
            or self.expected_net_profit_wei != expected_opt.expected_net_profit_wei
            or self.policy_max_bribe_wei != expected_opt.policy_max_bribe_wei
            or self.decision_sha256 != expected_opt.decision_sha256
        ):
            raise ValueError("summary fields inconsistent with argmax evaluation point")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "schedule_sha256": self.schedule_sha256,
            "block_number": self.block_number,
            "existing_collateral_eth_wei": self.existing_collateral_eth_wei,
            "exchange_rate_wad": self.exchange_rate_wad,
            "base_fee_wei": self.base_fee_wei,
            "candidates_submitted": self.candidates_submitted,
            "candidates_eligible": self.candidates_eligible,
            "max_k_evaluated": self.max_k_evaluated,
            "has_optimal": self.has_optimal,
            "optimal_k": self.optimal_k,
            "selected_minipools": list(self.selected_minipools),
            "selected_call_style": self.selected_call_style,
            "cumulative_collateral_eth_wei": self.cumulative_collateral_eth_wei,
            "max_burnable_reth_wei": self.max_burnable_reth_wei,
            "optimal_burn_size_reth_wei": self.optimal_burn_size_reth_wei,
            "optimal_route_family": self.optimal_route_family,
            "expected_net_profit_wei": self.expected_net_profit_wei,
            "policy_max_bribe_wei": self.policy_max_bribe_wei,
            "decision_sha256": self.decision_sha256,
            "evaluations_by_k": [pt.to_dict() for pt in self.evaluations_by_k],
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }


# ---------------------------------------------------------------------------
# Protocols
# ---------------------------------------------------------------------------


class BatchSizeSweepEvaluator(Protocol):
    """Protocol for evaluating a capacity-bounded rETH burn size sweep at batch size ``k``."""

    def __call__(
        self,
        cumulative_collateral_eth_wei: int,
        extra_minipool_gas: int,
        k: int,
        /,
    ) -> Mapping[str, Any]: ...


class RustSizeSweepBridge(Protocol):
    """Protocol satisfied by :class:`oasis_agent.fastpath.bridge.FastpathBridge`."""

    def evaluate_reth_joint_block_size_sweep(
        self, request: Mapping[str, Any]
    ) -> dict[str, Any]: ...


class RustHeterogeneousBatchBridge(Protocol):
    """Protocol satisfied by :class:`oasis_agent.fastpath.bridge.FastpathBridge` for single-FFI
    3-class heterogeneous ``k = 0..8`` batch scheduling."""

    def schedule_reth_heterogeneous_batch(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


# ---------------------------------------------------------------------------
# Pure-Integer Greedy Ranking
# ---------------------------------------------------------------------------


def _compare_minipools(a: DistributableMinipool, b: DistributableMinipool) -> int:
    """Exact rational ETH-per-gas descending comparator via integer cross-multiplication."""
    lhs = a.protocol_share_eth_wei * b.gas_cost
    rhs = b.protocol_share_eth_wei * a.gas_cost
    if lhs != rhs:
        return -1 if lhs > rhs else 1
    if a.protocol_share_eth_wei != b.protocol_share_eth_wei:
        return -1 if a.protocol_share_eth_wei > b.protocol_share_eth_wei else 1
    if a.address != b.address:
        return -1 if a.address < b.address else 1
    return 0


def rank_distributable_minipools(
    minipools: Sequence[DistributableMinipool],
) -> tuple[DistributableMinipool, ...]:
    """Validate, filter, and greedily rank distributable minipools by exact ETH-per-gas.

    - Fails closed on duplicate addresses (case-insensitively) across ALL submitted minipools
      before filtering.
    - Filters to ``allowlisted is True`` and ``protocol_share_eth_wei > 0``.
    - Sorts descending by exact rational ``protocol_share_eth_wei / gas_cost`` using
      integer cross-multiplication (``functools.cmp_to_key``), tie-breaking descending on
      ``protocol_share_eth_wei`` and ascending on normalized ``address``.
    """
    if isinstance(minipools, str | bytes | bytearray | Mapping) or not isinstance(
        minipools, Sequence
    ):
        raise TypeError("minipools must be a sequence of DistributableMinipool")

    seen_addresses: set[str] = set()
    eligible: list[DistributableMinipool] = []
    for idx, item in enumerate(minipools):
        if not isinstance(item, DistributableMinipool):
            raise TypeError(
                f"minipools[{idx}] must be DistributableMinipool, got {type(item).__name__}"
            )
        addr = item.address.lower()
        if addr in seen_addresses:
            raise ValueError(f"duplicate minipool address in candidates: {addr}")
        seen_addresses.add(addr)
        if item.allowlisted and item.protocol_share_eth_wei > 0:
            eligible.append(item)

    eligible.sort(key=functools.cmp_to_key(_compare_minipools))
    return tuple(eligible)


# ---------------------------------------------------------------------------
# Wave 42 Rust Single-FFI Size Sweep Adapter
# ---------------------------------------------------------------------------


def _validate_base_sweep_sizes(sizes: Sequence[int]) -> tuple[int, ...]:
    if isinstance(sizes, str | bytes | bytearray | Mapping) or not isinstance(sizes, Sequence):
        raise TypeError("base_sweep_sizes_wei must be a sequence of positive ints")
    if not 1 <= len(sizes) <= MAX_BASE_SWEEP_SIZES:
        raise ValueError(
            f"base_sweep_sizes_wei must contain 1..{MAX_BASE_SWEEP_SIZES} sizes "
            f"(reserving 1 slot for q_cap injection), got {len(sizes)}"
        )
    seen: set[int] = set()
    for idx, val in enumerate(sizes):
        if type(val) is not int or not 1 <= val < INT128_BOUND:
            raise ValueError(
                f"base_sweep_sizes_wei[{idx}] must be a strict int in 1..2**127-1, got {val!r}"
            )
        if val in seen:
            raise ValueError(f"duplicate size in base_sweep_sizes_wei: {val}")
        seen.add(val)
    return tuple(sorted(seen))


def _extract_pool_ids(
    pools: object,
    label: str,
) -> tuple[str, ...]:
    if isinstance(pools, str | bytes | bytearray | Mapping) or not isinstance(pools, Sequence):
        raise TypeError(f"{label} must be a sequence of pool mappings")
    seen: set[str] = set()
    out: list[str] = []
    for idx, pool in enumerate(pools):
        if not isinstance(pool, Mapping):
            raise TypeError(f"{label}[{idx}] must be a mapping")
        pid = _normalize_hash32(pool.get("pool_id"), f"{label}[{idx}].pool_id")
        if pid in seen:
            raise ValueError(f"duplicate pool_id in {label}: {pid}")
        seen.add(pid)
        out.append(pid)
    return tuple(out)


def _copy_base_lifecycle_adjustments(
    raw_adjustments: object,
) -> dict[str, dict[str, int]]:
    if raw_adjustments is None:
        return {}
    if not isinstance(raw_adjustments, Mapping):
        raise TypeError("base_request.pool_lifecycle_adjustments must be a mapping or None")
    copied: dict[str, dict[str, int]] = {}
    for raw_key, raw_adj in raw_adjustments.items():
        key = _require_nonempty_str(raw_key, "pool_lifecycle_adjustments key")
        if key != key.lower():
            raise ValueError(f"pool_lifecycle_adjustments key {key!r} must be lowercase")
        if not isinstance(raw_adj, Mapping):
            raise TypeError(f"pool_lifecycle_adjustments[{key!r}] must be a mapping")
        win_prob = _require_strict_int(
            raw_adj.get("win_prob_bps"),
            f"pool_lifecycle_adjustments[{key!r}].win_prob_bps",
            low=0,
            high=BPS_DENOM,
        )
        rev_prob = _require_strict_int(
            raw_adj.get("revert_prob_bps"),
            f"pool_lifecycle_adjustments[{key!r}].revert_prob_bps",
            low=0,
            high=BPS_DENOM,
        )
        entry: dict[str, int] = {
            "win_prob_bps": win_prob,
            "revert_prob_bps": rev_prob,
        }
        if "revert_gas_used" in raw_adj and raw_adj["revert_gas_used"] is not None:
            entry["revert_gas_used"] = _require_strict_int(
                raw_adj["revert_gas_used"],
                f"pool_lifecycle_adjustments[{key!r}].revert_gas_used",
                low=0,
                high=UINT64_MAX,
            )
        if "opportunity_cost_wei" in raw_adj and raw_adj["opportunity_cost_wei"] is not None:
            entry["opportunity_cost_wei"] = _require_strict_int(
                raw_adj["opportunity_cost_wei"],
                f"pool_lifecycle_adjustments[{key!r}].opportunity_cost_wei",
                low=0,
                high=UINT256_MAX,
            )
        copied[key] = entry
    return copied


def make_rust_size_sweep_batch_evaluator(
    bridge: RustSizeSweepBridge,
    base_request: Mapping[str, Any],
    *,
    base_sweep_sizes_wei: Sequence[int],
    gas_profile: BatchGasProfile = DEFAULT_BATCH_GAS_PROFILE,
) -> BatchSizeSweepEvaluator:
    """Build a :class:`BatchSizeSweepEvaluator` backed by Wave 42's Rust single-FFI size sweep.

    For each ``(cumulative_collateral_eth_wei, extra_minipool_gas, k)`` evaluation:
    1. Sets ``max_collateral_eth_wei = cumulative_collateral_eth_wei``.
    2. Auto-injects exact burn boundary ``q_cap = min(max_burnable_reth_wei, max(base_sweep))``
       into ``sweep_sizes_reth_wei`` whenever ``1 <= q_cap < 2**127`` and not already present.
    3. Applies exact per-route-family batch gas cost
       ``(extra_minipool_gas + packed_to_struct_overhead(route_family, k)) * base_fee_wei``
       inside Rust's canonical ``pool_lifecycle_adjustments`` so cross-route arbitration
       reflects the asymmetric ``0d/1d/2d`` packed vs ``struct`` gas boundary directly inside
       the compiled Rust kernel.
    4. Bounds ``best_policy_max_bribe_wei`` by post-minipool-gas profit and enforces
       ``min_net_profit_wei`` fail-closed.
    """
    eval_fn = getattr(bridge, "evaluate_reth_joint_block_size_sweep", None)
    if not callable(eval_fn):
        raise TypeError("bridge must expose callable evaluate_reth_joint_block_size_sweep")
    if not isinstance(gas_profile, BatchGasProfile):
        raise TypeError("gas_profile must be a BatchGasProfile")
    if not isinstance(base_request, Mapping):
        raise TypeError("base_request must be a mapping")
    _reject_floats(base_request, "base_request")

    if "compact_wire" in base_request:
        raise ValueError("base_request must not contain unknown field 'compact_wire'")

    _require_strict_int(
        base_request.get("block_number"), "base_request.block_number", low=0, high=UINT64_MAX
    )
    _normalize_hash32(base_request.get("block_hash"), "base_request.block_hash")
    _require_nonempty_str(
        base_request.get("collateral_epoch_id"), "base_request.collateral_epoch_id"
    )
    exchange_rate_wad = _require_strict_int(
        base_request.get("exchange_rate_wad"),
        "base_request.exchange_rate_wad",
        low=1,
        high=UINT256_MAX,
    )
    base_fee_wei = _require_strict_int(
        base_request.get("base_fee_wei"),
        "base_request.base_fee_wei",
        low=0,
        high=UINT256_MAX,
    )
    min_net_profit_wei = _require_strict_int(
        base_request.get("min_net_profit_wei", DEFAULT_MIN_NET_PROFIT_WEI),
        "base_request.min_net_profit_wei",
        low=0,
        high=UINT256_MAX,
    )
    max_bribe_share_bps = _require_strict_int(
        base_request.get("max_bribe_share_bps", DEFAULT_MAX_BRIBE_SHARE_BPS),
        "base_request.max_bribe_share_bps",
        low=0,
        high=BPS_DENOM,
    )

    direct_pool_keys = _extract_pool_ids(
        base_request.get("direct_pools"), "base_request.direct_pools"
    )
    raw_wsteth = base_request.get("wsteth_two_hop")
    if not isinstance(raw_wsteth, Mapping):
        raise TypeError("base_request.wsteth_two_hop must be a mapping")
    if "compact_wire" in raw_wsteth:
        raise ValueError("base_request.wsteth_two_hop must not contain 'compact_wire'")
    wsteth_pool_keys = _extract_pool_ids(
        raw_wsteth.get("v4_pools"), "base_request.wsteth_two_hop.v4_pools"
    )
    overlap = set(direct_pool_keys).intersection(wsteth_pool_keys)
    if overlap:
        raise ValueError(
            f"direct_pools and wsteth_two_hop.v4_pools share pool_id(s): {sorted(overlap)}"
        )

    base_lifecycle = _copy_base_lifecycle_adjustments(
        base_request.get("pool_lifecycle_adjustments")
    )
    sorted_base_sizes = _validate_base_sweep_sizes(base_sweep_sizes_wei)
    base_size_set = frozenset(sorted_base_sizes)
    max_base_size = sorted_base_sizes[-1]

    wsteth_template = {k: v for k, v in raw_wsteth.items() if k != "reth_out_sizes_wei"}
    request_template: dict[str, Any] = {
        k: v
        for k, v in base_request.items()
        if k
        not in (
            "sweep_sizes_reth_wei",
            "max_collateral_eth_wei",
            "pool_lifecycle_adjustments",
            "wsteth_two_hop",
        )
    }
    request_template["wsteth_two_hop"] = wsteth_template

    def _apply_delta(
        adjustments: dict[str, dict[str, int]],
        key: str,
        delta_wei: int,
    ) -> None:
        if delta_wei <= 0:
            return
        if key in adjustments:
            updated = dict(adjustments[key])
            prev_opp = updated.get("opportunity_cost_wei", 0)
            new_opp = prev_opp + delta_wei
            if new_opp > UINT256_MAX:
                raise ValueError(f"adjusted opportunity_cost_wei for {key!r} exceeds uint256")
            updated["opportunity_cost_wei"] = new_opp
            adjustments[key] = updated
        else:
            if delta_wei > UINT256_MAX:
                raise ValueError(f"extra gas cost for {key!r} exceeds uint256")
            adjustments[key] = {
                "win_prob_bps": BPS_DENOM,
                "revert_prob_bps": 0,
                "opportunity_cost_wei": delta_wei,
            }

    def _evaluate(
        cumulative_collateral_eth_wei: int,
        extra_minipool_gas: int,
        k: int,
    ) -> Mapping[str, Any]:
        collat = _require_strict_int(
            cumulative_collateral_eth_wei,
            "cumulative_collateral_eth_wei",
            low=0,
            high=UINT256_MAX,
        )
        k_val = _require_strict_int(k, "k", low=0, high=MAX_SCHEDULABLE_MINIPOOLS)
        max_extra_for_k = (
            0 if k_val == 0 else k_val * MAX_MINIPOOL_GAS_COST + MAX_PROFILE_OVERHEAD_GAS
        )
        extra_gas = _require_strict_int(
            extra_minipool_gas,
            "extra_minipool_gas",
            low=0,
            high=MAX_TOTAL_MINIPOOL_BATCH_GAS,
        )
        if k_val == 0 and extra_gas != 0:
            raise ValueError(f"extra_minipool_gas must be 0 when k == 0, got {extra_gas}")
        if k_val > 0 and extra_gas < k_val * MIN_MINIPOOL_GAS_COST:
            raise ValueError(f"extra_minipool_gas ({extra_gas}) below minimum for k={k_val}")
        if k_val > 0 and extra_gas > max_extra_for_k:
            raise ValueError(
                f"extra_minipool_gas ({extra_gas}) exceeds maximum ({max_extra_for_k}) for "
                f"k={k_val}"
            )

        max_burn = _max_burnable_reth_wei(collat, exchange_rate_wad)
        q_cap = min(max_burn, max_base_size)
        if 1 <= q_cap < INT128_BOUND and q_cap not in base_size_set:
            effective_sizes = sorted((*sorted_base_sizes, q_cap))
        else:
            effective_sizes = list(sorted_base_sizes)

        inv_delta_wei = (
            extra_gas + gas_profile.packed_to_struct_overhead_for_route("light_inventory", k_val)
        ) * base_fee_wei
        dir_delta_wei = (
            extra_gas + gas_profile.packed_to_struct_overhead_for_route("direct_single", k_val)
        ) * base_fee_wei
        wst_delta_wei = (
            extra_gas + gas_profile.packed_to_struct_overhead_for_route("wsteth_two_hop", k_val)
        ) * base_fee_wei

        adjustments = {key: dict(val) for key, val in base_lifecycle.items()}
        _apply_delta(adjustments, "light_inventory", inv_delta_wei)
        for pid in direct_pool_keys:
            _apply_delta(adjustments, pid, dir_delta_wei)
        for pid in wsteth_pool_keys:
            _apply_delta(adjustments, pid, wst_delta_wei)

        req: dict[str, Any] = dict(request_template)
        req["sweep_sizes_reth_wei"] = effective_sizes
        req["max_collateral_eth_wei"] = collat
        if adjustments:
            req["pool_lifecycle_adjustments"] = adjustments

        sweep = bridge.evaluate_reth_joint_block_size_sweep(req)
        out = dict(sweep)
        if out.get("has_optimal") is True:
            best_profit = _require_strict_int(
                out.get("best_expected_net_profit_wei"),
                "sweep.best_expected_net_profit_wei",
            )
            best_bribe = _require_strict_int(
                out.get("best_policy_max_bribe_wei"),
                "sweep.best_policy_max_bribe_wei",
                low=0,
            )
            best_family = _require_route_family(
                out.get("best_route_family"), "sweep.best_route_family"
            )
            best_size = _require_strict_int(
                out.get("best_size_reth_wei"), "sweep.best_size_reth_wei", low=1
            )
            winner_delta_wei = (
                extra_gas + gas_profile.packed_to_struct_overhead_for_route(best_family, k_val)
            ) * base_fee_wei

            net_before_adj: int | None = None
            raw_results = out.get("results")
            if type(raw_results) is list:
                for row in raw_results:
                    if isinstance(row, Mapping) and row.get("size_reth_wei") == best_size:
                        raw_bid_cap = row.get("winner_max_bid_capacity_wei")
                        if type(raw_bid_cap) is int and raw_bid_cap >= 0:
                            net_before_adj = raw_bid_cap + min_net_profit_wei - winner_delta_wei
                        break

            below_net_floor = net_before_adj is not None and net_before_adj < min_net_profit_wei
            if best_profit < min_net_profit_wei or best_profit <= 0 or below_net_floor:
                out["has_optimal"] = False
                out["best_size_reth_wei"] = None
                out["best_decision_sha256"] = None
                out["best_route_family"] = None
                out["best_route_id"] = None
                out["best_expected_net_profit_wei"] = None
                out["best_policy_max_bribe_wei"] = None
            elif winner_delta_wei > 0:
                if net_before_adj is not None:
                    raw_cap = max(0, net_before_adj - min_net_profit_wei)
                    share_cap = (net_before_adj * max_bribe_share_bps) // BPS_DENOM
                    out["best_policy_max_bribe_wei"] = min(best_bribe, raw_cap, share_cap)
                else:
                    raw_cap = max(0, best_profit - min_net_profit_wei)
                    share_cap = (best_profit * max_bribe_share_bps) // BPS_DENOM
                    out["best_policy_max_bribe_wei"] = min(best_bribe, raw_cap, share_cap)
        return out

    return _evaluate


# ---------------------------------------------------------------------------
# Joint (k*, q*) Batch Scheduler
# ---------------------------------------------------------------------------


def _parse_sweep_response_for_k(
    raw_sweep: Mapping[str, Any],
    *,
    k: int,
    block_number: int,
    base_fee_wei: int,
    cumulative_collateral_eth_wei: int,
    exchange_rate_wad: int,
    max_burnable_reth_wei: int,
    min_net_profit_wei: int,
) -> tuple[
    bool,
    int | None,
    RouteFamily | None,
    CallStyle | None,
    int | None,
    int | None,
    str | None,
    bool,
    bool,
]:
    if not isinstance(raw_sweep, Mapping):
        raise TypeError(f"size_sweep_evaluator(k={k}) must return a mapping")
    if _contains_float(raw_sweep):
        _reject_floats(raw_sweep, f"sweep[k={k}]")

    is_rust_sweep = raw_sweep.get("schema") == RUST_SIZE_SWEEP_SCHEMA
    for flag in _AUTHORITY_FLAG_NAMES:
        if (flag in raw_sweep or is_rust_sweep) and raw_sweep.get(flag) is not False:
            raise ValueError(f"sweep[k={k}].{flag} must be locked to False")

    if "block_number" in raw_sweep:
        sweep_blk = _require_strict_int(
            raw_sweep["block_number"], f"sweep[k={k}].block_number", low=0, high=UINT64_MAX
        )
        if sweep_blk != block_number:
            raise ValueError(
                f"sweep[k={k}].block_number ({sweep_blk}) != expected ({block_number})"
            )
    if "base_fee_wei" in raw_sweep:
        sweep_bf = _require_strict_int(
            raw_sweep["base_fee_wei"], f"sweep[k={k}].base_fee_wei", low=0, high=UINT256_MAX
        )
        if sweep_bf != base_fee_wei:
            raise ValueError(f"sweep[k={k}].base_fee_wei ({sweep_bf}) != expected ({base_fee_wei})")
    if "capacity_bounded" in raw_sweep:
        cap_bounded = _require_strict_bool(
            raw_sweep["capacity_bounded"], f"sweep[k={k}].capacity_bounded"
        )
        if not cap_bounded:
            raise ValueError(f"sweep[k={k}].capacity_bounded must be True")
    if "max_collateral_eth_wei" in raw_sweep:
        sweep_collat = _require_strict_int(
            raw_sweep["max_collateral_eth_wei"],
            f"sweep[k={k}].max_collateral_eth_wei",
            low=0,
            high=UINT256_MAX,
        )
        if sweep_collat != cumulative_collateral_eth_wei:
            raise ValueError(
                f"sweep[k={k}].max_collateral_eth_wei ({sweep_collat}) != "
                f"cumulative_collateral_eth_wei ({cumulative_collateral_eth_wei})"
            )
    if "max_burnable_reth_wei" in raw_sweep:
        sweep_max_burn = _require_strict_int(
            raw_sweep["max_burnable_reth_wei"],
            f"sweep[k={k}].max_burnable_reth_wei",
            low=0,
            high=UINT256_MAX,
        )
        if sweep_max_burn != max_burnable_reth_wei:
            raise ValueError(
                f"sweep[k={k}].max_burnable_reth_wei ({sweep_max_burn}) != "
                f"expected ({max_burnable_reth_wei})"
            )

    raw_has_opt = _require_strict_bool(raw_sweep.get("has_optimal"), f"sweep[k={k}].has_optimal")
    unbounded_exceeds = _require_strict_bool(
        raw_sweep.get("unbounded_would_exceed_capacity"),
        f"sweep[k={k}].unbounded_would_exceed_capacity",
    )

    sizes_evaluated: int | None = None
    sizes_filtered: int | None = None
    if "sizes_evaluated" in raw_sweep:
        sizes_evaluated = _require_strict_int(
            raw_sweep["sizes_evaluated"], f"sweep[k={k}].sizes_evaluated", low=1
        )
    if "sizes_filtered_by_capacity" in raw_sweep:
        sizes_filtered = _require_strict_int(
            raw_sweep["sizes_filtered_by_capacity"],
            f"sweep[k={k}].sizes_filtered_by_capacity",
            low=0,
            high=sizes_evaluated,
        )

    has_size_counts = sizes_evaluated is not None and sizes_filtered is not None
    derived_exhausted = (max_burnable_reth_wei == 0) or (
        has_size_counts and sizes_filtered == sizes_evaluated
    )
    if "capacity_exhausted" in raw_sweep:
        explicit_exhausted = _require_strict_bool(
            raw_sweep["capacity_exhausted"], f"sweep[k={k}].capacity_exhausted"
        )
        if max_burnable_reth_wei == 0 and not explicit_exhausted:
            raise ValueError(
                f"sweep[k={k}].capacity_exhausted must be True when max_burnable_reth_wei == 0"
            )
        if has_size_counts and explicit_exhausted is not derived_exhausted:
            raise ValueError(
                f"sweep[k={k}].capacity_exhausted ({explicit_exhausted}) inconsistent with "
                f"sizes_filtered_by_capacity ({sizes_filtered}/{sizes_evaluated})"
            )
        capacity_exhausted = explicit_exhausted
    else:
        capacity_exhausted = derived_exhausted

    if not raw_has_opt:
        for winner_field in (
            "best_size_reth_wei",
            "best_route_family",
            "best_expected_net_profit_wei",
            "best_policy_max_bribe_wei",
            "best_decision_sha256",
        ):
            if winner_field in raw_sweep and raw_sweep[winner_field] is not None:
                raise ValueError(
                    f"sweep[k={k}].{winner_field} must be None when has_optimal is False"
                )
        return (False, None, None, None, None, None, None, capacity_exhausted, unbounded_exceeds)

    if capacity_exhausted:
        raise ValueError(f"sweep[k={k}] returned has_optimal=True while capacity is exhausted")

    burn_size = _require_strict_int(
        raw_sweep.get("best_size_reth_wei"),
        f"sweep[k={k}].best_size_reth_wei",
        low=1,
        high=max_burnable_reth_wei,
    )
    eth_needed = (burn_size * exchange_rate_wad) // WAD
    if eth_needed > cumulative_collateral_eth_wei:
        raise ValueError(
            f"sweep[k={k}].best_size_reth_wei ({burn_size}) redeems {eth_needed} wei > "
            f"cumulative_collateral_eth_wei ({cumulative_collateral_eth_wei})"
        )
    route_family = _require_route_family(
        raw_sweep.get("best_route_family"), f"sweep[k={k}].best_route_family"
    )
    expected_profit = _require_strict_int(
        raw_sweep.get("best_expected_net_profit_wei"),
        f"sweep[k={k}].best_expected_net_profit_wei",
    )
    policy_max_bribe = _require_strict_int(
        raw_sweep.get("best_policy_max_bribe_wei"),
        f"sweep[k={k}].best_policy_max_bribe_wei",
        low=0,
    )
    decision_sha = _require_sha256_hex(
        raw_sweep.get("best_decision_sha256"), f"sweep[k={k}].best_decision_sha256"
    )

    if expected_profit < min_net_profit_wei or expected_profit <= 0:
        return (False, None, None, None, None, None, None, capacity_exhausted, unbounded_exceeds)

    call_style = select_call_style_for_route_and_k(route_family, k)
    return (
        True,
        burn_size,
        route_family,
        call_style,
        expected_profit,
        policy_max_bribe,
        decision_sha,
        capacity_exhausted,
        unbounded_exceeds,
    )


def schedule_minipool_burn_batch(
    *,
    block_number: int,
    existing_collateral_eth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    candidates: Sequence[DistributableMinipool],
    size_sweep_evaluator: BatchSizeSweepEvaluator,
    max_minipools: int = MAX_SCHEDULABLE_MINIPOOLS,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    gas_profile: BatchGasProfile = DEFAULT_BATCH_GAS_PROFILE,
) -> MinipoolBatchScheduleResult:
    """Greedily rank minipools and solve the joint ``(k*, q*)`` burn-batch optimum for ``k = 0..8``.

    Evaluates every prefix ``k = 0, 1, ..., min(max_minipools, len(ranked))`` against
    ``size_sweep_evaluator(cumulative_collateral_eth_wei, extra_minipool_gas, k)`` using
    ``gas_profile``'s dual-tier minipool gas curve (``0`` at ``k = 0``,
    ``ranked[0].gas_cost + gas_profile.first_minipool_cold_overhead_gas`` at ``k = 1``, and
    ``+ranked[k - 1].gas_cost`` for each ``k >= 2``) and selects the unique global optimum
    maximizing ``expected_net_profit_wei`` (meeting ``min_net_profit_wei`` and strictly positive),
    tie-breaking on lowest ``k*`` then lowest ``optimal_burn_size_reth_wei``.
    """
    blk_num = _require_strict_int(block_number, "block_number", low=0, high=UINT64_MAX)
    existing_collat = _require_strict_int(
        existing_collateral_eth_wei,
        "existing_collateral_eth_wei",
        low=0,
        high=UINT256_MAX,
    )
    rate_wad = _require_strict_int(exchange_rate_wad, "exchange_rate_wad", low=1, high=UINT256_MAX)
    base_fee = _require_strict_int(base_fee_wei, "base_fee_wei", low=0, high=UINT256_MAX)
    max_mp = _require_strict_int(
        max_minipools, "max_minipools", low=0, high=MAX_SCHEDULABLE_MINIPOOLS
    )
    min_profit = _require_strict_int(
        min_net_profit_wei, "min_net_profit_wei", low=0, high=UINT256_MAX
    )
    if not callable(size_sweep_evaluator):
        raise TypeError("size_sweep_evaluator must be callable")
    if not isinstance(gas_profile, BatchGasProfile):
        raise TypeError(f"gas_profile must be a BatchGasProfile, got {type(gas_profile).__name__}")

    ranked = rank_distributable_minipools(candidates)
    candidates_submitted = len(candidates)
    candidates_eligible = len(ranked)
    max_k = min(max_mp, candidates_eligible)

    evaluations: list[BatchEvaluationPoint] = []
    cumulative_collat = existing_collat
    extra_gas = 0
    prefix_addrs: list[str] = []
    prev_realized_profit = 0

    for k in range(max_k + 1):
        if k > 0:
            mp = ranked[k - 1]
            cumulative_collat += mp.protocol_share_eth_wei
            if cumulative_collat > UINT256_MAX:
                raise ValueError("cumulative_collateral_eth_wei exceeds uint256")
            prev_extra_gas = extra_gas
            extra_gas = gas_profile.heterogeneous_batch_gas(ranked[:k])
            max_step = MAX_FIRST_MINIPOOL_GAS_STEP if k == 1 else MAX_MINIPOOL_GAS_COST
            if extra_gas - prev_extra_gas > max_step:
                raise ValueError(
                    f"step gas increment ({extra_gas - prev_extra_gas}) at k={k} "
                    f"exceeds maximum ({max_step})"
                )
            prefix_addrs.append(mp.address)

        max_burn = _max_burnable_reth_wei(cumulative_collat, rate_wad)
        raw_sweep = size_sweep_evaluator(cumulative_collat, extra_gas, k)
        (
            has_opt,
            burn_size,
            route_family,
            call_style,
            expected_profit,
            policy_max_bribe,
            decision_sha,
            capacity_exhausted,
            unbounded_exceeds,
        ) = _parse_sweep_response_for_k(
            raw_sweep,
            k=k,
            block_number=blk_num,
            base_fee_wei=base_fee,
            cumulative_collateral_eth_wei=cumulative_collat,
            exchange_rate_wad=rate_wad,
            max_burnable_reth_wei=max_burn,
            min_net_profit_wei=min_profit,
        )

        cur_realized_profit = expected_profit if (has_opt and expected_profit is not None) else 0
        marginal_delta: int | None = (
            None if k == 0 else (cur_realized_profit - prev_realized_profit)
        )
        prev_realized_profit = cur_realized_profit

        evaluations.append(
            BatchEvaluationPoint(
                k=k,
                minipools=tuple(prefix_addrs),
                cumulative_collateral_eth_wei=cumulative_collat,
                max_burnable_reth_wei=max_burn,
                extra_minipool_gas=extra_gas,
                has_optimal=has_opt,
                optimal_burn_size_reth_wei=burn_size,
                optimal_route_family=route_family,
                selected_call_style=call_style,
                expected_net_profit_wei=expected_profit,
                marginal_net_profit_delta_wei=marginal_delta,
                policy_max_bribe_wei=policy_max_bribe,
                decision_sha256=decision_sha,
                capacity_exhausted=capacity_exhausted,
                unbounded_would_exceed_capacity=unbounded_exceeds,
            )
        )

    optimal_point: BatchEvaluationPoint | None = None
    for pt in evaluations:
        if (
            not pt.has_optimal
            or pt.expected_net_profit_wei is None
            or pt.optimal_burn_size_reth_wei is None
        ):
            continue
        if optimal_point is None:
            optimal_point = pt
            continue
        if (
            optimal_point.expected_net_profit_wei is None
            or optimal_point.optimal_burn_size_reth_wei is None
        ):
            optimal_point = pt
            continue
        cand_key = (-pt.expected_net_profit_wei, pt.k, pt.optimal_burn_size_reth_wei)
        best_key = (
            -optimal_point.expected_net_profit_wei,
            optimal_point.k,
            optimal_point.optimal_burn_size_reth_wei,
        )
        if cand_key < best_key:
            optimal_point = pt

    evaluations_tuple = tuple(evaluations)
    has_optimal_any = optimal_point is not None
    if optimal_point is not None:
        optimal_k: int | None = optimal_point.k
        selected_minipools = optimal_point.minipools
        selected_call_style = optimal_point.selected_call_style
        selected_collat = optimal_point.cumulative_collateral_eth_wei
        selected_max_burn = optimal_point.max_burnable_reth_wei
        selected_burn_size = optimal_point.optimal_burn_size_reth_wei
        selected_route_family = optimal_point.optimal_route_family
        selected_profit = optimal_point.expected_net_profit_wei
        selected_bribe = optimal_point.policy_max_bribe_wei
        selected_decision_sha = optimal_point.decision_sha256
    else:
        optimal_k = None
        selected_minipools = ()
        selected_call_style = None
        selected_collat = existing_collat
        selected_max_burn = _max_burnable_reth_wei(existing_collat, rate_wad)
        selected_burn_size = None
        selected_route_family = None
        selected_profit = None
        selected_bribe = None
        selected_decision_sha = None

    unsigned_body: dict[str, Any] = {
        "schema": MINIPOOL_BATCH_SCHEDULE_SCHEMA,
        "block_number": blk_num,
        "existing_collateral_eth_wei": existing_collat,
        "exchange_rate_wad": rate_wad,
        "base_fee_wei": base_fee,
        "candidates_submitted": candidates_submitted,
        "candidates_eligible": candidates_eligible,
        "max_k_evaluated": max_k,
        "has_optimal": has_optimal_any,
        "optimal_k": optimal_k,
        "selected_minipools": list(selected_minipools),
        "selected_call_style": selected_call_style,
        "cumulative_collateral_eth_wei": selected_collat,
        "max_burnable_reth_wei": selected_max_burn,
        "optimal_burn_size_reth_wei": selected_burn_size,
        "optimal_route_family": selected_route_family,
        "expected_net_profit_wei": selected_profit,
        "policy_max_bribe_wei": selected_bribe,
        "decision_sha256": selected_decision_sha,
        "evaluations_by_k": [pt.to_dict() for pt in evaluations_tuple],
        **_authority_flags(),
    }
    schedule_sha256 = sha256_hex(canonical_json(unsigned_body))

    return MinipoolBatchScheduleResult(
        schema=MINIPOOL_BATCH_SCHEDULE_SCHEMA,
        schedule_sha256=schedule_sha256,
        block_number=blk_num,
        existing_collateral_eth_wei=existing_collat,
        exchange_rate_wad=rate_wad,
        base_fee_wei=base_fee,
        candidates_submitted=candidates_submitted,
        candidates_eligible=candidates_eligible,
        max_k_evaluated=max_k,
        has_optimal=has_optimal_any,
        optimal_k=optimal_k,
        selected_minipools=selected_minipools,
        selected_call_style=selected_call_style,
        cumulative_collateral_eth_wei=selected_collat,
        max_burnable_reth_wei=selected_max_burn,
        optimal_burn_size_reth_wei=selected_burn_size,
        optimal_route_family=selected_route_family,
        expected_net_profit_wei=selected_profit,
        policy_max_bribe_wei=selected_bribe,
        decision_sha256=selected_decision_sha,
        evaluations_by_k=evaluations_tuple,
    )


# ---------------------------------------------------------------------------
# Fail-Closed Verifier
# ---------------------------------------------------------------------------


def _is_strict_int_in_range(
    value: object,
    *,
    low: int | None = None,
    high: int | None = None,
) -> bool:
    if type(value) is not int:
        return False
    if low is not None and value < low:
        return False
    return not (high is not None and value > high)


def verify_minipool_batch_schedule(payload: Mapping[str, Any]) -> bool:
    """Fail-closed verifier for a serialized ``oasis.reth-minipool-batch-schedule.v1`` dict.

    Verifies:
    - Strict pure-integer invariant (zero floats anywhere).
    - Exact schema, exact root and per-``k`` keys (no missing or unknown fields).
    - All four non-authority flags locked to ``False``.
    - Monotonic cumulative collateral & minipool gas, strict address prefix chain without
      duplicates or zero addresses, exact ``max_burnable_reth_wei`` floor math, exact
      ``selected_call_style`` mapping, exact ``marginal_net_profit_delta_wei``, capacity bounds,
      and deterministic global argmax consistency.
    - Exact canonical JSON ``schedule_sha256`` seal.
    """
    if not isinstance(payload, Mapping):
        return False
    if _contains_float(payload):
        return False
    if set(payload.keys()) != _SCHEDULE_ROOT_KEYS:
        return False
    if payload["schema"] != MINIPOOL_BATCH_SCHEDULE_SCHEMA:
        return False
    for flag in _AUTHORITY_FLAG_NAMES:
        if payload[flag] is not False:
            return False

    digest = payload["schedule_sha256"]
    if type(digest) is not str or _SHA256_RE.fullmatch(digest) is None:
        return False

    block_number = payload["block_number"]
    existing_collat = payload["existing_collateral_eth_wei"]
    exchange_rate_wad = payload["exchange_rate_wad"]
    base_fee_wei = payload["base_fee_wei"]
    candidates_submitted = payload["candidates_submitted"]
    candidates_eligible = payload["candidates_eligible"]
    max_k_evaluated = payload["max_k_evaluated"]

    if (
        not _is_strict_int_in_range(block_number, low=0, high=UINT64_MAX)
        or not _is_strict_int_in_range(existing_collat, low=0, high=UINT256_MAX)
        or not _is_strict_int_in_range(exchange_rate_wad, low=1, high=UINT256_MAX)
        or not _is_strict_int_in_range(base_fee_wei, low=0, high=UINT256_MAX)
        or not _is_strict_int_in_range(candidates_submitted, low=0)
        or not _is_strict_int_in_range(candidates_eligible, low=0, high=candidates_submitted)
        or not _is_strict_int_in_range(
            max_k_evaluated,
            low=0,
            high=min(MAX_SCHEDULABLE_MINIPOOLS, candidates_eligible),
        )
    ):
        return False

    raw_evals = payload["evaluations_by_k"]
    if type(raw_evals) is not list or len(raw_evals) != max_k_evaluated + 1:
        return False

    prev_minipools: list[str] = []
    prev_collat = existing_collat
    prev_extra_gas = 0
    prev_realized_profit = 0
    expected_opt: Mapping[str, Any] | None = None

    for idx, item in enumerate(raw_evals):
        if not isinstance(item, Mapping) or set(item.keys()) != _EVAL_POINT_KEYS:
            return False
        if type(item["k"]) is not int or item["k"] != idx:
            return False

        mps = item["minipools"]
        if type(mps) is not list or len(mps) != idx:
            return False
        seen_mps: set[str] = set()
        for addr in mps:
            if (
                type(addr) is not str
                or _LOWER_ADDR_RE.fullmatch(addr) is None
                or addr == ZERO_ADDRESS
                or addr in seen_mps
            ):
                return False
            seen_mps.add(addr)

        collat = item["cumulative_collateral_eth_wei"]
        max_burn = item["max_burnable_reth_wei"]
        extra_gas = item["extra_minipool_gas"]
        if (
            not _is_strict_int_in_range(collat, low=0, high=UINT256_MAX)
            or not _is_strict_int_in_range(max_burn, low=0, high=UINT256_MAX)
            or not _is_strict_int_in_range(extra_gas, low=0, high=MAX_TOTAL_MINIPOOL_BATCH_GAS)
        ):
            return False

        if idx == 0:
            if collat != existing_collat or extra_gas != 0:
                return False
        else:
            if mps[:-1] != prev_minipools:
                return False
            if collat <= prev_collat:
                return False
            gas_step = extra_gas - prev_extra_gas
            max_gas_step = MAX_FIRST_MINIPOOL_GAS_STEP if idx == 1 else MAX_MINIPOOL_GAS_COST
            if not MIN_MINIPOOL_GAS_COST <= gas_step <= max_gas_step:
                return False

        if max_burn != _max_burnable_reth_wei(collat, exchange_rate_wad):
            return False

        has_opt = item["has_optimal"]
        cap_exh = item["capacity_exhausted"]
        unbounded_ex = item["unbounded_would_exceed_capacity"]
        if type(has_opt) is not bool or type(cap_exh) is not bool or type(unbounded_ex) is not bool:
            return False
        if max_burn == 0 and cap_exh is not True:
            return False

        burn_size = item["optimal_burn_size_reth_wei"]
        route_fam = item["optimal_route_family"]
        call_style = item["selected_call_style"]
        net_profit = item["expected_net_profit_wei"]
        max_bribe = item["policy_max_bribe_wei"]
        dec_sha = item["decision_sha256"]
        marg_delta = item["marginal_net_profit_delta_wei"]

        if has_opt:
            if cap_exh is not False:
                return False
            if not _is_strict_int_in_range(burn_size, low=1, high=max_burn):
                return False
            if type(route_fam) is not str or route_fam not in _ROUTE_FAMILY_SET:
                return False
            if call_style != select_call_style_for_route_and_k(route_fam, idx):
                return False
            if not _is_strict_int_in_range(net_profit, low=1):
                return False
            if not _is_strict_int_in_range(max_bribe, low=0):
                return False
            if type(dec_sha) is not str or _SHA256_RE.fullmatch(dec_sha) is None:
                return False
            cur_realized_profit = net_profit
            if expected_opt is None:
                expected_opt = item
            else:
                cand_key = (-net_profit, idx, burn_size)
                best_key = (
                    -expected_opt["expected_net_profit_wei"],
                    expected_opt["k"],
                    expected_opt["optimal_burn_size_reth_wei"],
                )
                if cand_key < best_key:
                    expected_opt = item
        else:
            if (
                burn_size is not None
                or route_fam is not None
                or call_style is not None
                or net_profit is not None
                or max_bribe is not None
                or dec_sha is not None
            ):
                return False
            cur_realized_profit = 0

        if idx == 0:
            if marg_delta is not None:
                return False
        else:
            if (
                type(marg_delta) is not int
                or marg_delta != cur_realized_profit - prev_realized_profit
            ):
                return False

        prev_minipools = mps
        prev_collat = collat
        prev_extra_gas = extra_gas
        prev_realized_profit = cur_realized_profit

    has_opt_root = payload["has_optimal"]
    if type(has_opt_root) is not bool or has_opt_root is not (expected_opt is not None):
        return False

    if expected_opt is None:
        if (
            payload["optimal_k"] is not None
            or type(payload["selected_minipools"]) is not list
            or payload["selected_minipools"] != []
            or payload["selected_call_style"] is not None
            or type(payload["cumulative_collateral_eth_wei"]) is not int
            or payload["cumulative_collateral_eth_wei"] != existing_collat
            or type(payload["max_burnable_reth_wei"]) is not int
            or payload["max_burnable_reth_wei"]
            != _max_burnable_reth_wei(existing_collat, exchange_rate_wad)
            or payload["optimal_burn_size_reth_wei"] is not None
            or payload["optimal_route_family"] is not None
            or payload["expected_net_profit_wei"] is not None
            or payload["policy_max_bribe_wei"] is not None
            or payload["decision_sha256"] is not None
        ):
            return False
    else:
        if (
            type(payload["optimal_k"]) is not int
            or payload["optimal_k"] != expected_opt["k"]
            or type(payload["selected_minipools"]) is not list
            or payload["selected_minipools"] != expected_opt["minipools"]
            or payload["selected_call_style"] != expected_opt["selected_call_style"]
            or type(payload["cumulative_collateral_eth_wei"]) is not int
            or payload["cumulative_collateral_eth_wei"]
            != expected_opt["cumulative_collateral_eth_wei"]
            or type(payload["max_burnable_reth_wei"]) is not int
            or payload["max_burnable_reth_wei"] != expected_opt["max_burnable_reth_wei"]
            or type(payload["optimal_burn_size_reth_wei"]) is not int
            or payload["optimal_burn_size_reth_wei"] != expected_opt["optimal_burn_size_reth_wei"]
            or payload["optimal_route_family"] != expected_opt["optimal_route_family"]
            or type(payload["expected_net_profit_wei"]) is not int
            or payload["expected_net_profit_wei"] != expected_opt["expected_net_profit_wei"]
            or type(payload["policy_max_bribe_wei"]) is not int
            or payload["policy_max_bribe_wei"] != expected_opt["policy_max_bribe_wei"]
            or payload["decision_sha256"] != expected_opt["decision_sha256"]
        ):
            return False

    body = {key: value for key, value in payload.items() if key != "schedule_sha256"}
    return sha256_hex(canonical_json(body)) == digest


# ---------------------------------------------------------------------------
# Wave 48 Heterogeneous Multi-Source Exact Subset Scheduler & Scan Loaders
# ---------------------------------------------------------------------------


def _compare_effective_first_call_ratio(
    profile: BatchGasProfile,
    a: DistributableMinipool,
    b: DistributableMinipool,
) -> int:
    """Exact rational descending comparator by ``protocol_share / (gas_cost + class_cold)``."""
    a_gas = a.gas_cost + profile.cold_overhead_for_source_kind(a.source_kind)
    b_gas = b.gas_cost + profile.cold_overhead_for_source_kind(b.source_kind)
    lhs = a.protocol_share_eth_wei * b_gas
    rhs = b.protocol_share_eth_wei * a_gas
    if lhs != rhs:
        return -1 if lhs > rhs else 1
    if a.protocol_share_eth_wei != b.protocol_share_eth_wei:
        return -1 if a.protocol_share_eth_wei > b.protocol_share_eth_wei else 1
    if a.address != b.address:
        return -1 if a.address < b.address else 1
    return 0


def _select_heterogeneous_search_pool(
    ranked: tuple[DistributableMinipool, ...],
    *,
    max_k: int,
    max_pool: int,
    gas_profile: BatchGasProfile,
) -> tuple[DistributableMinipool, ...]:
    if max_pool == 0 or not ranked:
        return ()
    if len(ranked) <= max_pool:
        return ranked
    greedy_keep = min(max_k, max_pool)
    selected: list[DistributableMinipool] = list(ranked[:greedy_keep])
    selected_addrs = {item.address for item in selected}
    remaining = [item for item in ranked[greedy_keep:] if item.address not in selected_addrs]
    remaining.sort(
        key=functools.cmp_to_key(
            lambda x, y: _compare_effective_first_call_ratio(gas_profile, x, y)
        )
    )
    needed = max_pool - len(selected)
    selected.extend(remaining[:needed])
    # Preserve canonical greedy-rank order inside the search pool for deterministic subsets.
    rank_pos = {item.address: idx for idx, item in enumerate(ranked)}
    selected.sort(key=lambda item: rank_pos[item.address])
    return tuple(selected)


def _batch_gas_profile_from_dict(raw: object) -> BatchGasProfile | None:
    if not isinstance(raw, Mapping) or set(raw.keys()) != _BATCH_GAS_PROFILE_KEYS:
        return None
    try:
        return BatchGasProfile(
            inventory_0d_gas=raw["inventory_0d_gas"],
            ekubo_0d_gas=raw["ekubo_0d_gas"],
            wsteth_0d_gas=raw["wsteth_0d_gas"],
            inventory_packed_to_struct_overhead_gas=raw["inventory_packed_to_struct_overhead_gas"],
            ekubo_packed_to_struct_overhead_gas=raw["ekubo_packed_to_struct_overhead_gas"],
            wsteth_packed_to_struct_overhead_gas=raw["wsteth_packed_to_struct_overhead_gas"],
            first_minipool_cold_overhead_gas=raw["first_minipool_cold_overhead_gas"],
            minipool_marginal_gas=raw["minipool_marginal_gas"],
            megapool_marginal_gas=raw["megapool_marginal_gas"],
            megapool_cold_overhead_gas=raw["megapool_cold_overhead_gas"],
            node_distributor_marginal_gas=raw["node_distributor_marginal_gas"],
            node_distributor_cold_overhead_gas=raw["node_distributor_cold_overhead_gas"],
        )
    except TypeError, ValueError:
        return None


@dataclass(frozen=True, slots=True)
class HeterogeneousBatchEvaluationPoint:
    """Per-``k`` exact heterogeneous subset search result vs greedy prefix baseline."""

    k: int
    selected_addresses: tuple[str, ...]
    selected_source_kinds: tuple[InflowSourceKind, ...]
    cumulative_collateral_eth_wei: int
    max_burnable_reth_wei: int
    extra_inflow_gas: int
    subsets_considered: int
    pareto_subsets_evaluated: int
    has_optimal: bool
    optimal_burn_size_reth_wei: int | None
    optimal_route_family: RouteFamily | None
    selected_call_style: CallStyle | None
    expected_net_profit_wei: int | None
    policy_max_bribe_wei: int | None
    decision_sha256: str | None
    capacity_exhausted: bool
    unbounded_would_exceed_capacity: bool
    greedy_prefix_addresses: tuple[str, ...]
    greedy_prefix_extra_inflow_gas: int
    greedy_prefix_expected_net_profit_wei: int | None
    subset_beats_greedy: bool

    def __post_init__(self) -> None:
        k_val = _require_strict_int(self.k, "k", low=0, high=MAX_SCHEDULABLE_MINIPOOLS)
        if type(self.selected_addresses) is not tuple or len(self.selected_addresses) != k_val:
            raise ValueError(
                f"selected_addresses must be a tuple of length {k_val}, "
                f"got {type(self.selected_addresses).__name__}"
            )
        if (
            type(self.selected_source_kinds) is not tuple
            or len(self.selected_source_kinds) != k_val
        ):
            raise ValueError(
                f"selected_source_kinds must be a tuple of length {k_val}, "
                f"got {type(self.selected_source_kinds).__name__}"
            )
        norm_addrs: list[str] = []
        seen_addrs: set[str] = set()
        for idx, addr in enumerate(self.selected_addresses):
            norm = _normalize_nonzero_address(addr, f"selected_addresses[{idx}]")
            if norm in seen_addrs:
                raise ValueError(f"duplicate address in selected_addresses: {norm}")
            seen_addrs.add(norm)
            norm_addrs.append(norm)
        object.__setattr__(self, "selected_addresses", tuple(norm_addrs))

        checked_kinds: list[InflowSourceKind] = [
            _require_inflow_source_kind(kind, f"selected_source_kinds[{idx}]")
            for idx, kind in enumerate(self.selected_source_kinds)
        ]
        object.__setattr__(self, "selected_source_kinds", tuple(checked_kinds))

        if (
            type(self.greedy_prefix_addresses) is not tuple
            or len(self.greedy_prefix_addresses) != k_val
        ):
            raise ValueError(
                f"greedy_prefix_addresses must be a tuple of length {k_val}, "
                f"got {type(self.greedy_prefix_addresses).__name__}"
            )
        norm_greedy: list[str] = []
        seen_greedy: set[str] = set()
        for idx, addr in enumerate(self.greedy_prefix_addresses):
            norm = _normalize_nonzero_address(addr, f"greedy_prefix_addresses[{idx}]")
            if norm in seen_greedy:
                raise ValueError(f"duplicate address in greedy_prefix_addresses: {norm}")
            seen_greedy.add(norm)
            norm_greedy.append(norm)
        object.__setattr__(self, "greedy_prefix_addresses", tuple(norm_greedy))

        _require_strict_int(
            self.cumulative_collateral_eth_wei,
            "cumulative_collateral_eth_wei",
            low=0,
            high=UINT256_MAX,
        )
        max_burn = _require_strict_int(
            self.max_burnable_reth_wei, "max_burnable_reth_wei", low=0, high=UINT256_MAX
        )
        max_extra_for_k = (
            0
            if k_val == 0
            else min(
                MAX_TOTAL_MINIPOOL_BATCH_GAS,
                k_val * MAX_MINIPOOL_GAS_COST + MAX_PROFILE_OVERHEAD_GAS,
            )
        )
        extra_gas = _require_strict_int(
            self.extra_inflow_gas,
            "extra_inflow_gas",
            low=0,
            high=max_extra_for_k,
        )
        greedy_gas = _require_strict_int(
            self.greedy_prefix_extra_inflow_gas,
            "greedy_prefix_extra_inflow_gas",
            low=0,
            high=max_extra_for_k,
        )
        if k_val == 0:
            if extra_gas != 0 or greedy_gas != 0:
                raise ValueError("extra_inflow_gas and greedy_prefix_extra_inflow_gas must be 0")
        else:
            if extra_gas < k_val * MIN_MINIPOOL_GAS_COST:
                raise ValueError(f"extra_inflow_gas ({extra_gas}) below minimum for k={k_val}")
            if greedy_gas < k_val * MIN_MINIPOOL_GAS_COST:
                raise ValueError(
                    f"greedy_prefix_extra_inflow_gas ({greedy_gas}) below minimum for k={k_val}"
                )

        considered = _require_strict_int(self.subsets_considered, "subsets_considered", low=1)
        _require_strict_int(
            self.pareto_subsets_evaluated,
            "pareto_subsets_evaluated",
            low=1,
            high=considered,
        )
        has_opt = _require_strict_bool(self.has_optimal, "has_optimal")
        cap_exh = _require_strict_bool(self.capacity_exhausted, "capacity_exhausted")
        _require_strict_bool(
            self.unbounded_would_exceed_capacity, "unbounded_would_exceed_capacity"
        )
        beats_greedy = _require_strict_bool(self.subset_beats_greedy, "subset_beats_greedy")

        if max_burn == 0 and not cap_exh:
            raise ValueError("capacity_exhausted must be True when max_burnable_reth_wei == 0")

        greedy_profit: int | None = self.greedy_prefix_expected_net_profit_wei
        if greedy_profit is not None:
            _require_strict_int(greedy_profit, "greedy_prefix_expected_net_profit_wei", low=1)

        if has_opt:
            if cap_exh:
                raise ValueError("capacity_exhausted cannot be True when has_optimal is True")
            _require_strict_int(
                self.optimal_burn_size_reth_wei,
                "optimal_burn_size_reth_wei",
                low=1,
                high=max_burn,
            )
            fam = _require_route_family(self.optimal_route_family, "optimal_route_family")
            style = _require_call_style(self.selected_call_style, "selected_call_style")
            expected_style = select_call_style_for_route_and_k(fam, k_val)
            if style != expected_style:
                raise ValueError(
                    f"selected_call_style ({style!r}) != expected {expected_style!r} "
                    f"for route_family={fam!r}, k={k_val}"
                )
            net_profit = _require_strict_int(
                self.expected_net_profit_wei, "expected_net_profit_wei", low=1
            )
            _require_strict_int(self.policy_max_bribe_wei, "policy_max_bribe_wei", low=0)
            _require_sha256_hex(self.decision_sha256, "decision_sha256")
            greedy_realized = 0 if greedy_profit is None else greedy_profit
            if net_profit < greedy_realized:
                raise ValueError(
                    f"expected_net_profit_wei ({net_profit}) < "
                    f"greedy_prefix_expected_net_profit_wei ({greedy_realized})"
                )
            if beats_greedy is not (net_profit > greedy_realized):
                raise ValueError("subset_beats_greedy inconsistent with profit vs greedy prefix")
        else:
            if (
                self.optimal_burn_size_reth_wei is not None
                or self.optimal_route_family is not None
                or self.selected_call_style is not None
                or self.expected_net_profit_wei is not None
                or self.policy_max_bribe_wei is not None
                or self.decision_sha256 is not None
            ):
                raise ValueError("optimal winner fields must all be None when has_optimal is False")
            if greedy_profit is not None:
                raise ValueError(
                    "greedy_prefix_expected_net_profit_wei must be None when has_optimal is False"
                )
            if beats_greedy:
                raise ValueError("subset_beats_greedy must be False when has_optimal is False")

    def to_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "selected_addresses": list(self.selected_addresses),
            "selected_source_kinds": list(self.selected_source_kinds),
            "source_kind_counts": _source_kind_counts_dict(self.selected_source_kinds),
            "cumulative_collateral_eth_wei": self.cumulative_collateral_eth_wei,
            "max_burnable_reth_wei": self.max_burnable_reth_wei,
            "extra_inflow_gas": self.extra_inflow_gas,
            "subsets_considered": self.subsets_considered,
            "pareto_subsets_evaluated": self.pareto_subsets_evaluated,
            "has_optimal": self.has_optimal,
            "optimal_burn_size_reth_wei": self.optimal_burn_size_reth_wei,
            "optimal_route_family": self.optimal_route_family,
            "selected_call_style": self.selected_call_style,
            "expected_net_profit_wei": self.expected_net_profit_wei,
            "policy_max_bribe_wei": self.policy_max_bribe_wei,
            "decision_sha256": self.decision_sha256,
            "capacity_exhausted": self.capacity_exhausted,
            "unbounded_would_exceed_capacity": self.unbounded_would_exceed_capacity,
            "greedy_prefix_addresses": list(self.greedy_prefix_addresses),
            "greedy_prefix_extra_inflow_gas": self.greedy_prefix_extra_inflow_gas,
            "greedy_prefix_expected_net_profit_wei": self.greedy_prefix_expected_net_profit_wei,
            "subset_beats_greedy": self.subset_beats_greedy,
        }


@dataclass(frozen=True, slots=True)
class HeterogeneousInflowScheduleResult:
    """Sealed, zero-authority output of ``schedule_heterogeneous_inflow_batch``."""

    schema: Literal["oasis.reth-heterogeneous-inflow-schedule.v1"]
    schedule_sha256: str
    block_number: int
    existing_collateral_eth_wei: int
    exchange_rate_wad: int
    base_fee_wei: int
    gas_profile: BatchGasProfile
    candidates_submitted: int
    candidates_eligible: int
    exact_search_pool_size: int
    max_k_evaluated: int
    total_subsets_considered: int
    total_pareto_subsets_evaluated: int
    has_optimal: bool
    optimal_k: int | None
    selected_addresses: tuple[str, ...]
    selected_source_kinds: tuple[InflowSourceKind, ...]
    selected_call_style: CallStyle | None
    cumulative_collateral_eth_wei: int
    max_burnable_reth_wei: int
    extra_inflow_gas: int
    optimal_burn_size_reth_wei: int | None
    optimal_route_family: RouteFamily | None
    expected_net_profit_wei: int | None
    policy_max_bribe_wei: int | None
    decision_sha256: str | None
    greedy_optimal_k: int | None
    greedy_expected_net_profit_wei: int | None
    exact_vs_greedy_profit_gain_wei: int
    skipped_higher_ranked_candidate: bool
    evaluations_by_k: tuple[HeterogeneousBatchEvaluationPoint, ...]
    execution_eligible: Literal[False] = False
    release_permitted: Literal[False] = False
    promotion_evaluated: Literal[False] = False
    counts_toward_direct_5bps_gate: Literal[False] = False

    def __post_init__(self) -> None:
        if self.schema != HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA:
            raise ValueError(
                f"schema must be {HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA!r}, got {self.schema!r}"
            )
        _require_sha256_hex(self.schedule_sha256, "schedule_sha256")
        _require_strict_int(self.block_number, "block_number", low=0, high=UINT64_MAX)
        _require_strict_int(
            self.existing_collateral_eth_wei,
            "existing_collateral_eth_wei",
            low=0,
            high=UINT256_MAX,
        )
        _require_strict_int(self.exchange_rate_wad, "exchange_rate_wad", low=1, high=UINT256_MAX)
        _require_strict_int(self.base_fee_wei, "base_fee_wei", low=0, high=UINT256_MAX)
        if not isinstance(self.gas_profile, BatchGasProfile):
            raise TypeError(
                f"gas_profile must be BatchGasProfile, got {type(self.gas_profile).__name__}"
            )
        submitted = _require_strict_int(self.candidates_submitted, "candidates_submitted", low=0)
        eligible = _require_strict_int(
            self.candidates_eligible, "candidates_eligible", low=0, high=submitted
        )
        _require_strict_int(
            self.exact_search_pool_size,
            "exact_search_pool_size",
            low=0,
            high=min(MAX_HETEROGENEOUS_EXACT_SEARCH_POOL, eligible),
        )
        max_k = _require_strict_int(
            self.max_k_evaluated,
            "max_k_evaluated",
            low=0,
            high=min(MAX_SCHEDULABLE_MINIPOOLS, eligible),
        )
        if type(self.evaluations_by_k) is not tuple or len(self.evaluations_by_k) != max_k + 1:
            raise ValueError(
                f"evaluations_by_k must be a tuple of length max_k_evaluated + 1 ({max_k + 1})"
            )

        if self.execution_eligible is not False:
            raise ValueError("execution_eligible must be locked to False")
        if self.release_permitted is not False:
            raise ValueError("release_permitted must be locked to False")
        if self.promotion_evaluated is not False:
            raise ValueError("promotion_evaluated must be locked to False")
        if self.counts_toward_direct_5bps_gate is not False:
            raise ValueError("counts_toward_direct_5bps_gate must be locked to False")

        sum_considered = 0
        sum_pareto = 0
        expected_opt: HeterogeneousBatchEvaluationPoint | None = None
        expected_greedy_k: int | None = None
        expected_greedy_profit: int | None = None

        for idx, pt in enumerate(self.evaluations_by_k):
            if not isinstance(pt, HeterogeneousBatchEvaluationPoint):
                raise TypeError(
                    f"evaluations_by_k[{idx}] must be HeterogeneousBatchEvaluationPoint"
                )
            if pt.k != idx:
                raise ValueError(f"evaluations_by_k[{idx}].k must equal {idx}, got {pt.k}")
            if pt.max_burnable_reth_wei != _max_burnable_reth_wei(
                pt.cumulative_collateral_eth_wei, self.exchange_rate_wad
            ):
                raise ValueError(f"evaluations_by_k[{idx}].max_burnable_reth_wei mismatch")
            if idx == 0:
                if pt.cumulative_collateral_eth_wei != self.existing_collateral_eth_wei:
                    raise ValueError(
                        "evaluations_by_k[0].cumulative_collateral_eth_wei must equal "
                        "existing_collateral_eth_wei"
                    )
            else:
                prev = self.evaluations_by_k[idx - 1]
                if pt.greedy_prefix_addresses[:-1] != prev.greedy_prefix_addresses:
                    raise ValueError(
                        f"evaluations_by_k[{idx}].greedy_prefix_addresses breaks prefix chain"
                    )
            sum_considered += pt.subsets_considered
            sum_pareto += pt.pareto_subsets_evaluated

            if pt.greedy_prefix_expected_net_profit_wei is not None and (
                expected_greedy_profit is None
                or pt.greedy_prefix_expected_net_profit_wei > expected_greedy_profit
            ):
                expected_greedy_profit = pt.greedy_prefix_expected_net_profit_wei
                expected_greedy_k = pt.k

            if (
                pt.has_optimal
                and pt.expected_net_profit_wei is not None
                and pt.optimal_burn_size_reth_wei is not None
            ):
                if expected_opt is None:
                    expected_opt = pt
                elif (
                    expected_opt.expected_net_profit_wei is not None
                    and expected_opt.optimal_burn_size_reth_wei is not None
                ):
                    cand_key = (
                        -pt.expected_net_profit_wei,
                        pt.k,
                        pt.extra_inflow_gas,
                        pt.optimal_burn_size_reth_wei,
                        pt.selected_addresses,
                    )
                    best_key = (
                        -expected_opt.expected_net_profit_wei,
                        expected_opt.k,
                        expected_opt.extra_inflow_gas,
                        expected_opt.optimal_burn_size_reth_wei,
                        expected_opt.selected_addresses,
                    )
                    if cand_key < best_key:
                        expected_opt = pt

        tot_considered = _require_strict_int(
            self.total_subsets_considered, "total_subsets_considered", low=1
        )
        tot_pareto = _require_strict_int(
            self.total_pareto_subsets_evaluated, "total_pareto_subsets_evaluated", low=1
        )
        if tot_considered != sum_considered or tot_pareto != sum_pareto:
            raise ValueError("total subset counters inconsistent with evaluations_by_k")

        _require_strict_bool(self.has_optimal, "has_optimal")
        _require_strict_bool(
            self.skipped_higher_ranked_candidate, "skipped_higher_ranked_candidate"
        )
        if self.has_optimal is not (expected_opt is not None):
            raise ValueError("has_optimal inconsistent with evaluations_by_k")
        if self.greedy_optimal_k != expected_greedy_k or (
            self.greedy_expected_net_profit_wei != expected_greedy_profit
        ):
            raise ValueError("greedy baseline summary inconsistent with evaluations_by_k")

        if expected_opt is None:
            if (
                self.optimal_k is not None
                or self.selected_addresses != ()
                or self.selected_source_kinds != ()
                or self.selected_call_style is not None
                or self.cumulative_collateral_eth_wei != self.existing_collateral_eth_wei
                or self.max_burnable_reth_wei
                != _max_burnable_reth_wei(self.existing_collateral_eth_wei, self.exchange_rate_wad)
                or self.extra_inflow_gas != 0
                or self.optimal_burn_size_reth_wei is not None
                or self.optimal_route_family is not None
                or self.expected_net_profit_wei is not None
                or self.policy_max_bribe_wei is not None
                or self.decision_sha256 is not None
                or self.exact_vs_greedy_profit_gain_wei != 0
                or self.skipped_higher_ranked_candidate is not False
            ):
                raise ValueError("summary fields inconsistent with has_optimal=False")
        else:
            expected_gain = (expected_opt.expected_net_profit_wei or 0) - (
                expected_greedy_profit or 0
            )
            expected_skipped = set(expected_opt.selected_addresses) != set(
                expected_opt.greedy_prefix_addresses
            )
            if (
                self.optimal_k != expected_opt.k
                or self.selected_addresses != expected_opt.selected_addresses
                or self.selected_source_kinds != expected_opt.selected_source_kinds
                or self.selected_call_style != expected_opt.selected_call_style
                or self.cumulative_collateral_eth_wei != expected_opt.cumulative_collateral_eth_wei
                or self.max_burnable_reth_wei != expected_opt.max_burnable_reth_wei
                or self.extra_inflow_gas != expected_opt.extra_inflow_gas
                or self.optimal_burn_size_reth_wei != expected_opt.optimal_burn_size_reth_wei
                or self.optimal_route_family != expected_opt.optimal_route_family
                or self.expected_net_profit_wei != expected_opt.expected_net_profit_wei
                or self.policy_max_bribe_wei != expected_opt.policy_max_bribe_wei
                or self.decision_sha256 != expected_opt.decision_sha256
                or self.exact_vs_greedy_profit_gain_wei != expected_gain
                or self.exact_vs_greedy_profit_gain_wei < 0
                or self.skipped_higher_ranked_candidate is not expected_skipped
            ):
                raise ValueError("summary fields inconsistent with argmax evaluation point")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "schedule_sha256": self.schedule_sha256,
            "block_number": self.block_number,
            "existing_collateral_eth_wei": self.existing_collateral_eth_wei,
            "exchange_rate_wad": self.exchange_rate_wad,
            "base_fee_wei": self.base_fee_wei,
            "gas_profile": self.gas_profile.to_dict(),
            "candidates_submitted": self.candidates_submitted,
            "candidates_eligible": self.candidates_eligible,
            "exact_search_pool_size": self.exact_search_pool_size,
            "max_k_evaluated": self.max_k_evaluated,
            "total_subsets_considered": self.total_subsets_considered,
            "total_pareto_subsets_evaluated": self.total_pareto_subsets_evaluated,
            "has_optimal": self.has_optimal,
            "optimal_k": self.optimal_k,
            "selected_addresses": list(self.selected_addresses),
            "selected_source_kinds": list(self.selected_source_kinds),
            "selected_source_kind_counts": _source_kind_counts_dict(self.selected_source_kinds),
            "selected_call_style": self.selected_call_style,
            "cumulative_collateral_eth_wei": self.cumulative_collateral_eth_wei,
            "max_burnable_reth_wei": self.max_burnable_reth_wei,
            "extra_inflow_gas": self.extra_inflow_gas,
            "optimal_burn_size_reth_wei": self.optimal_burn_size_reth_wei,
            "optimal_route_family": self.optimal_route_family,
            "expected_net_profit_wei": self.expected_net_profit_wei,
            "policy_max_bribe_wei": self.policy_max_bribe_wei,
            "decision_sha256": self.decision_sha256,
            "greedy_optimal_k": self.greedy_optimal_k,
            "greedy_expected_net_profit_wei": self.greedy_expected_net_profit_wei,
            "exact_vs_greedy_profit_gain_wei": self.exact_vs_greedy_profit_gain_wei,
            "skipped_higher_ranked_candidate": self.skipped_higher_ranked_candidate,
            "evaluations_by_k": [pt.to_dict() for pt in self.evaluations_by_k],
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }


def schedule_heterogeneous_inflow_batch(
    *,
    block_number: int,
    existing_collateral_eth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    candidates: Sequence[DistributableMinipool],
    size_sweep_evaluator: BatchSizeSweepEvaluator,
    max_minipools: int = MAX_SCHEDULABLE_MINIPOOLS,
    max_exact_search_pool: int = DEFAULT_HETEROGENEOUS_EXACT_SEARCH_POOL,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    gas_profile: BatchGasProfile | None = None,
) -> HeterogeneousInflowScheduleResult:
    """Solve the exact heterogeneous multi-source ``k = 0..8`` inflow batch optimum.

    Evaluates BOTH:
    1. Every greedy ETH/marginal-gas prefix ``ranked[:k]`` for ``k = 0..max_k``, AND
    2. Exact Pareto-undominated heterogeneous subsets of size ``k`` drawn from the top
       ``M <= max_exact_search_pool`` (``<= 12``) ranked candidates using
       ``gas_profile.heterogeneous_batch_gas(subset)``, where each distinct inflow class
       (``minipool_v3``/``minipool_legacy``, ``megapool``, ``node_distributor``) pays its cold
       first-in-class overhead ONCE.

    Proves cases where skipping a high-gas ``154k`` Saturn-1 Megapool or ``170k`` NodeDistributor
    for a lower-gas Minipool (or pairing two same-class inflows to amortize cold overhead once)
    yields strictly higher net profit than greedy ETH/gas prefix selection.
    """
    blk_num = _require_strict_int(block_number, "block_number", low=0, high=UINT64_MAX)
    existing_collat = _require_strict_int(
        existing_collateral_eth_wei,
        "existing_collateral_eth_wei",
        low=0,
        high=UINT256_MAX,
    )
    rate_wad = _require_strict_int(exchange_rate_wad, "exchange_rate_wad", low=1, high=UINT256_MAX)
    base_fee = _require_strict_int(base_fee_wei, "base_fee_wei", low=0, high=UINT256_MAX)
    max_mp = _require_strict_int(
        max_minipools, "max_minipools", low=0, high=MAX_SCHEDULABLE_MINIPOOLS
    )
    max_pool = _require_strict_int(
        max_exact_search_pool,
        "max_exact_search_pool",
        low=0,
        high=MAX_HETEROGENEOUS_EXACT_SEARCH_POOL,
    )
    min_profit = _require_strict_int(
        min_net_profit_wei, "min_net_profit_wei", low=0, high=UINT256_MAX
    )
    if not callable(size_sweep_evaluator):
        raise TypeError("size_sweep_evaluator must be callable")
    profile = BatchGasProfile.wave48_canonical_profile() if gas_profile is None else gas_profile
    if not isinstance(profile, BatchGasProfile):
        raise TypeError(
            f"gas_profile must be a BatchGasProfile or None, got {type(profile).__name__}"
        )

    ranked = rank_distributable_minipools(candidates)
    candidates_submitted = len(candidates)
    candidates_eligible = len(ranked)
    max_k = min(max_mp, candidates_eligible)
    search_pool = _select_heterogeneous_search_pool(
        ranked,
        max_k=max_k,
        max_pool=max_pool,
        gas_profile=profile,
    )

    type _ParsedSweep = tuple[
        bool,
        int | None,
        RouteFamily | None,
        CallStyle | None,
        int | None,
        int | None,
        str | None,
        bool,
        bool,
    ]
    sweep_cache: dict[tuple[int, int, int], _ParsedSweep] = {}

    def _eval_cached(collat: int, extra_gas: int, k_val: int) -> _ParsedSweep:
        cache_key = (collat, extra_gas, k_val)
        cached = sweep_cache.get(cache_key)
        if cached is not None:
            return cached
        max_extra_for_k = (
            0
            if k_val == 0
            else min(
                MAX_TOTAL_MINIPOOL_BATCH_GAS,
                k_val * MAX_MINIPOOL_GAS_COST + MAX_PROFILE_OVERHEAD_GAS,
            )
        )
        if extra_gas > max_extra_for_k:
            raise ValueError(
                f"extra_inflow_gas ({extra_gas}) exceeds maximum ({max_extra_for_k}) for k={k_val}"
            )
        max_burn = _max_burnable_reth_wei(collat, rate_wad)
        raw_sweep = size_sweep_evaluator(collat, extra_gas, k_val)
        parsed = _parse_sweep_response_for_k(
            raw_sweep,
            k=k_val,
            block_number=blk_num,
            base_fee_wei=base_fee,
            cumulative_collateral_eth_wei=collat,
            exchange_rate_wad=rate_wad,
            max_burnable_reth_wei=max_burn,
            min_net_profit_wei=min_profit,
        )
        sweep_cache[cache_key] = parsed
        return parsed

    evaluations: list[HeterogeneousBatchEvaluationPoint] = []
    total_considered = 0
    total_pareto = 0

    for k in range(max_k + 1):
        greedy_subset = ranked[:k]
        greedy_addrs = tuple(item.address for item in greedy_subset)
        greedy_collat = existing_collat + sum(item.protocol_share_eth_wei for item in greedy_subset)
        if greedy_collat > UINT256_MAX:
            raise ValueError("cumulative_collateral_eth_wei exceeds uint256")
        greedy_gas = profile.heterogeneous_batch_gas(greedy_subset)
        greedy_parsed = _eval_cached(greedy_collat, greedy_gas, k)
        greedy_profit = greedy_parsed[4] if greedy_parsed[0] else None

        if k == 0 or k > len(search_pool):
            subsets_considered = 1
            pareto_evaluated = 1
            best_subset = greedy_subset
            best_collat = greedy_collat
            best_gas = greedy_gas
            best_parsed = greedy_parsed
        else:
            type _SubsetRow = tuple[int, int, tuple[str, ...], tuple[DistributableMinipool, ...]]
            raw_subsets: list[_SubsetRow] = []
            for combo in itertools.combinations(search_pool, k):
                sub_collat = existing_collat + sum(item.protocol_share_eth_wei for item in combo)
                if sub_collat > UINT256_MAX:
                    raise ValueError("cumulative_collateral_eth_wei exceeds uint256")
                sub_gas = profile.heterogeneous_batch_gas(combo)
                sub_addrs = tuple(item.address for item in combo)
                raw_subsets.append((sub_collat, sub_gas, sub_addrs, combo))

            subsets_considered = len(raw_subsets)
            # Exact Pareto frontier over (collateral DESC, extra_gas ASC, canonical addresses ASC).
            raw_subsets.sort(key=lambda row: (-row[0], row[1], row[2]))
            pareto_frontier: list[_SubsetRow] = []
            min_gas_seen: int | None = None
            for row in raw_subsets:
                if min_gas_seen is None or row[1] < min_gas_seen:
                    pareto_frontier.append(row)
                    min_gas_seen = row[1]

            pareto_evaluated = len(pareto_frontier)

            # Seed with greedy prefix so exact search is strictly >= greedy at every k.
            best_subset = greedy_subset
            best_collat = greedy_collat
            best_gas = greedy_gas
            best_parsed = greedy_parsed
            best_key: tuple[int, int, int, tuple[str, ...]] | None = (
                (
                    -greedy_parsed[4],
                    greedy_gas,
                    greedy_parsed[1],
                    greedy_addrs,
                )
                if (
                    greedy_parsed[0]
                    and greedy_parsed[4] is not None
                    and greedy_parsed[1] is not None
                )
                else None
            )

            for sub_collat, sub_gas, sub_addrs, combo in pareto_frontier:
                parsed = _eval_cached(sub_collat, sub_gas, k)
                if parsed[0] and parsed[4] is not None and parsed[1] is not None:
                    cand_key = (-parsed[4], sub_gas, parsed[1], sub_addrs)
                    if best_key is None or cand_key < best_key:
                        best_key = cand_key
                        best_subset = combo
                        best_collat = sub_collat
                        best_gas = sub_gas
                        best_parsed = parsed

        total_considered += subsets_considered
        total_pareto += pareto_evaluated

        best_profit = best_parsed[4] if best_parsed[0] else None
        beats_greedy = (best_profit or 0) > (greedy_profit or 0)
        evaluations.append(
            HeterogeneousBatchEvaluationPoint(
                k=k,
                selected_addresses=tuple(item.address for item in best_subset),
                selected_source_kinds=tuple(item.source_kind for item in best_subset),
                cumulative_collateral_eth_wei=best_collat,
                max_burnable_reth_wei=_max_burnable_reth_wei(best_collat, rate_wad),
                extra_inflow_gas=best_gas,
                subsets_considered=subsets_considered,
                pareto_subsets_evaluated=pareto_evaluated,
                has_optimal=best_parsed[0],
                optimal_burn_size_reth_wei=best_parsed[1],
                optimal_route_family=best_parsed[2],
                selected_call_style=best_parsed[3],
                expected_net_profit_wei=best_parsed[4],
                policy_max_bribe_wei=best_parsed[5],
                decision_sha256=best_parsed[6],
                capacity_exhausted=best_parsed[7],
                unbounded_would_exceed_capacity=best_parsed[8],
                greedy_prefix_addresses=greedy_addrs,
                greedy_prefix_extra_inflow_gas=greedy_gas,
                greedy_prefix_expected_net_profit_wei=greedy_profit,
                subset_beats_greedy=beats_greedy,
            )
        )

    optimal_point: HeterogeneousBatchEvaluationPoint | None = None
    greedy_opt_k: int | None = None
    greedy_opt_profit: int | None = None

    for pt in evaluations:
        if pt.greedy_prefix_expected_net_profit_wei is not None and (
            greedy_opt_profit is None
            or pt.greedy_prefix_expected_net_profit_wei > greedy_opt_profit
        ):
            greedy_opt_profit = pt.greedy_prefix_expected_net_profit_wei
            greedy_opt_k = pt.k

        if (
            not pt.has_optimal
            or pt.expected_net_profit_wei is None
            or pt.optimal_burn_size_reth_wei is None
        ):
            continue
        if optimal_point is None:
            optimal_point = pt
            continue
        if (
            optimal_point.expected_net_profit_wei is None
            or optimal_point.optimal_burn_size_reth_wei is None
        ):
            optimal_point = pt
            continue
        cand_global = (
            -pt.expected_net_profit_wei,
            pt.k,
            pt.extra_inflow_gas,
            pt.optimal_burn_size_reth_wei,
            pt.selected_addresses,
        )
        best_global = (
            -optimal_point.expected_net_profit_wei,
            optimal_point.k,
            optimal_point.extra_inflow_gas,
            optimal_point.optimal_burn_size_reth_wei,
            optimal_point.selected_addresses,
        )
        if cand_global < best_global:
            optimal_point = pt

    evaluations_tuple = tuple(evaluations)
    has_optimal_any = optimal_point is not None
    if optimal_point is not None:
        optimal_k: int | None = optimal_point.k
        selected_addresses = optimal_point.selected_addresses
        selected_source_kinds = optimal_point.selected_source_kinds
        selected_call_style = optimal_point.selected_call_style
        selected_collat = optimal_point.cumulative_collateral_eth_wei
        selected_max_burn = optimal_point.max_burnable_reth_wei
        selected_extra_gas = optimal_point.extra_inflow_gas
        selected_burn_size = optimal_point.optimal_burn_size_reth_wei
        selected_route_family = optimal_point.optimal_route_family
        selected_profit = optimal_point.expected_net_profit_wei
        selected_bribe = optimal_point.policy_max_bribe_wei
        selected_decision_sha = optimal_point.decision_sha256
        exact_gain = (selected_profit or 0) - (greedy_opt_profit or 0)
        skipped_higher = set(selected_addresses) != set(optimal_point.greedy_prefix_addresses)
    else:
        optimal_k = None
        selected_addresses = ()
        selected_source_kinds = ()
        selected_call_style = None
        selected_collat = existing_collat
        selected_max_burn = _max_burnable_reth_wei(existing_collat, rate_wad)
        selected_extra_gas = 0
        selected_burn_size = None
        selected_route_family = None
        selected_profit = None
        selected_bribe = None
        selected_decision_sha = None
        exact_gain = 0
        skipped_higher = False

    unsigned_body: dict[str, Any] = {
        "schema": HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA,
        "block_number": blk_num,
        "existing_collateral_eth_wei": existing_collat,
        "exchange_rate_wad": rate_wad,
        "base_fee_wei": base_fee,
        "gas_profile": profile.to_dict(),
        "candidates_submitted": candidates_submitted,
        "candidates_eligible": candidates_eligible,
        "exact_search_pool_size": len(search_pool),
        "max_k_evaluated": max_k,
        "total_subsets_considered": total_considered,
        "total_pareto_subsets_evaluated": total_pareto,
        "has_optimal": has_optimal_any,
        "optimal_k": optimal_k,
        "selected_addresses": list(selected_addresses),
        "selected_source_kinds": list(selected_source_kinds),
        "selected_source_kind_counts": _source_kind_counts_dict(selected_source_kinds),
        "selected_call_style": selected_call_style,
        "cumulative_collateral_eth_wei": selected_collat,
        "max_burnable_reth_wei": selected_max_burn,
        "extra_inflow_gas": selected_extra_gas,
        "optimal_burn_size_reth_wei": selected_burn_size,
        "optimal_route_family": selected_route_family,
        "expected_net_profit_wei": selected_profit,
        "policy_max_bribe_wei": selected_bribe,
        "decision_sha256": selected_decision_sha,
        "greedy_optimal_k": greedy_opt_k,
        "greedy_expected_net_profit_wei": greedy_opt_profit,
        "exact_vs_greedy_profit_gain_wei": exact_gain,
        "skipped_higher_ranked_candidate": skipped_higher,
        "evaluations_by_k": [pt.to_dict() for pt in evaluations_tuple],
        **_authority_flags(),
    }
    schedule_sha256 = sha256_hex(canonical_json(unsigned_body))

    return HeterogeneousInflowScheduleResult(
        schema=HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA,
        schedule_sha256=schedule_sha256,
        block_number=blk_num,
        existing_collateral_eth_wei=existing_collat,
        exchange_rate_wad=rate_wad,
        base_fee_wei=base_fee,
        gas_profile=profile,
        candidates_submitted=candidates_submitted,
        candidates_eligible=candidates_eligible,
        exact_search_pool_size=len(search_pool),
        max_k_evaluated=max_k,
        total_subsets_considered=total_considered,
        total_pareto_subsets_evaluated=total_pareto,
        has_optimal=has_optimal_any,
        optimal_k=optimal_k,
        selected_addresses=selected_addresses,
        selected_source_kinds=selected_source_kinds,
        selected_call_style=selected_call_style,
        cumulative_collateral_eth_wei=selected_collat,
        max_burnable_reth_wei=selected_max_burn,
        extra_inflow_gas=selected_extra_gas,
        optimal_burn_size_reth_wei=selected_burn_size,
        optimal_route_family=selected_route_family,
        expected_net_profit_wei=selected_profit,
        policy_max_bribe_wei=selected_bribe,
        decision_sha256=selected_decision_sha,
        greedy_optimal_k=greedy_opt_k,
        greedy_expected_net_profit_wei=greedy_opt_profit,
        exact_vs_greedy_profit_gain_wei=exact_gain,
        skipped_higher_ranked_candidate=skipped_higher,
        evaluations_by_k=evaluations_tuple,
    )


def verify_heterogeneous_inflow_schedule(payload: Mapping[str, Any]) -> bool:
    """Fail-closed verifier for serialized ``oasis.reth-heterogeneous-inflow-schedule.v1``."""
    if not isinstance(payload, Mapping) or _contains_float(payload):
        return False
    if set(payload.keys()) != _HETEROGENEOUS_SCHEDULE_ROOT_KEYS:
        return False
    if payload["schema"] != HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA:
        return False
    for flag in _AUTHORITY_FLAG_NAMES:
        if payload[flag] is not False:
            return False

    digest = payload["schedule_sha256"]
    if type(digest) is not str or _SHA256_RE.fullmatch(digest) is None:
        return False

    profile = _batch_gas_profile_from_dict(payload["gas_profile"])
    if profile is None:
        return False

    block_number = payload["block_number"]
    existing_collat = payload["existing_collateral_eth_wei"]
    exchange_rate_wad = payload["exchange_rate_wad"]
    base_fee_wei = payload["base_fee_wei"]
    candidates_submitted = payload["candidates_submitted"]
    candidates_eligible = payload["candidates_eligible"]
    exact_search_pool_size = payload["exact_search_pool_size"]
    max_k_evaluated = payload["max_k_evaluated"]
    total_considered = payload["total_subsets_considered"]
    total_pareto = payload["total_pareto_subsets_evaluated"]

    if (
        not _is_strict_int_in_range(block_number, low=0, high=UINT64_MAX)
        or not _is_strict_int_in_range(existing_collat, low=0, high=UINT256_MAX)
        or not _is_strict_int_in_range(exchange_rate_wad, low=1, high=UINT256_MAX)
        or not _is_strict_int_in_range(base_fee_wei, low=0, high=UINT256_MAX)
        or not _is_strict_int_in_range(candidates_submitted, low=0)
        or not _is_strict_int_in_range(candidates_eligible, low=0, high=candidates_submitted)
        or not _is_strict_int_in_range(
            exact_search_pool_size,
            low=0,
            high=min(MAX_HETEROGENEOUS_EXACT_SEARCH_POOL, candidates_eligible),
        )
        or not _is_strict_int_in_range(
            max_k_evaluated,
            low=0,
            high=min(MAX_SCHEDULABLE_MINIPOOLS, candidates_eligible),
        )
        or not _is_strict_int_in_range(total_considered, low=1)
        or not _is_strict_int_in_range(total_pareto, low=1, high=total_considered)
    ):
        return False

    raw_evals = payload["evaluations_by_k"]
    if type(raw_evals) is not list or len(raw_evals) != max_k_evaluated + 1:
        return False

    prev_greedy: list[str] = []
    sum_considered = 0
    sum_pareto = 0
    expected_opt: Mapping[str, Any] | None = None
    expected_greedy_k: int | None = None
    expected_greedy_profit: int | None = None

    for idx, item in enumerate(raw_evals):
        if not isinstance(item, Mapping) or set(item.keys()) != _HETEROGENEOUS_EVAL_POINT_KEYS:
            return False
        if type(item["k"]) is not int or item["k"] != idx:
            return False

        sel_addrs = item["selected_addresses"]
        sel_kinds = item["selected_source_kinds"]
        kind_counts = item["source_kind_counts"]
        greedy_addrs = item["greedy_prefix_addresses"]
        if (
            type(sel_addrs) is not list
            or len(sel_addrs) != idx
            or type(sel_kinds) is not list
            or len(sel_kinds) != idx
            or not isinstance(kind_counts, Mapping)
            or set(kind_counts.keys()) != _INFLOW_SOURCE_KIND_SET
            or type(greedy_addrs) is not list
            or len(greedy_addrs) != idx
        ):
            return False

        seen_sel: set[str] = set()
        for addr in sel_addrs:
            if (
                type(addr) is not str
                or _LOWER_ADDR_RE.fullmatch(addr) is None
                or addr == ZERO_ADDRESS
                or addr in seen_sel
            ):
                return False
            seen_sel.add(addr)

        checked_kinds: list[InflowSourceKind] = []
        for raw_kind in sel_kinds:
            if type(raw_kind) is not str or raw_kind not in _INFLOW_SOURCE_KIND_SET:
                return False
            checked_kinds.append(_require_inflow_source_kind(raw_kind, "selected_source_kinds"))
        expected_counts = _source_kind_counts_dict(checked_kinds)
        for kind_name, expected_cnt in expected_counts.items():
            if type(kind_counts[kind_name]) is not int or kind_counts[kind_name] != expected_cnt:
                return False

        seen_greedy: set[str] = set()
        for addr in greedy_addrs:
            if (
                type(addr) is not str
                or _LOWER_ADDR_RE.fullmatch(addr) is None
                or addr == ZERO_ADDRESS
                or addr in seen_greedy
            ):
                return False
            seen_greedy.add(addr)
        if idx > 0 and greedy_addrs[:-1] != prev_greedy:
            return False
        prev_greedy = greedy_addrs

        collat = item["cumulative_collateral_eth_wei"]
        max_burn = item["max_burnable_reth_wei"]
        extra_gas = item["extra_inflow_gas"]
        greedy_gas = item["greedy_prefix_extra_inflow_gas"]
        considered = item["subsets_considered"]
        pareto = item["pareto_subsets_evaluated"]
        max_extra_for_k = (
            0
            if idx == 0
            else min(
                MAX_TOTAL_MINIPOOL_BATCH_GAS,
                idx * MAX_MINIPOOL_GAS_COST + MAX_PROFILE_OVERHEAD_GAS,
            )
        )
        if (
            not _is_strict_int_in_range(collat, low=0, high=UINT256_MAX)
            or not _is_strict_int_in_range(max_burn, low=0, high=UINT256_MAX)
            or max_burn != _max_burnable_reth_wei(collat, exchange_rate_wad)
            or not _is_strict_int_in_range(extra_gas, low=0, high=max_extra_for_k)
            or not _is_strict_int_in_range(greedy_gas, low=0, high=max_extra_for_k)
            or not _is_strict_int_in_range(considered, low=1)
            or not _is_strict_int_in_range(pareto, low=1, high=considered)
        ):
            return False
        if idx == 0:
            if collat != existing_collat or extra_gas != 0 or greedy_gas != 0:
                return False
        elif extra_gas < idx * MIN_MINIPOOL_GAS_COST or greedy_gas < idx * MIN_MINIPOOL_GAS_COST:
            return False

        sum_considered += considered
        sum_pareto += pareto

        has_opt = item["has_optimal"]
        cap_exh = item["capacity_exhausted"]
        unbounded_ex = item["unbounded_would_exceed_capacity"]
        beats_greedy = item["subset_beats_greedy"]
        if (
            type(has_opt) is not bool
            or type(cap_exh) is not bool
            or type(unbounded_ex) is not bool
            or type(beats_greedy) is not bool
        ):
            return False
        if max_burn == 0 and cap_exh is not True:
            return False

        greedy_profit = item["greedy_prefix_expected_net_profit_wei"]
        if greedy_profit is not None:
            if not _is_strict_int_in_range(greedy_profit, low=1):
                return False
            if expected_greedy_profit is None or greedy_profit > expected_greedy_profit:
                expected_greedy_profit = greedy_profit
                expected_greedy_k = idx

        burn_size = item["optimal_burn_size_reth_wei"]
        route_fam = item["optimal_route_family"]
        call_style = item["selected_call_style"]
        net_profit = item["expected_net_profit_wei"]
        max_bribe = item["policy_max_bribe_wei"]
        dec_sha = item["decision_sha256"]

        if has_opt:
            if cap_exh is not False:
                return False
            if not _is_strict_int_in_range(burn_size, low=1, high=max_burn):
                return False
            if type(route_fam) is not str or route_fam not in _ROUTE_FAMILY_SET:
                return False
            if call_style != select_call_style_for_route_and_k(route_fam, idx):
                return False
            if not _is_strict_int_in_range(net_profit, low=1):
                return False
            if not _is_strict_int_in_range(max_bribe, low=0):
                return False
            if type(dec_sha) is not str or _SHA256_RE.fullmatch(dec_sha) is None:
                return False
            greedy_realized = 0 if greedy_profit is None else greedy_profit
            if net_profit < greedy_realized or beats_greedy is not (net_profit > greedy_realized):
                return False
            if expected_opt is None:
                expected_opt = item
            else:
                cand_key = (-net_profit, idx, extra_gas, burn_size, tuple(sel_addrs))
                best_key = (
                    -expected_opt["expected_net_profit_wei"],
                    expected_opt["k"],
                    expected_opt["extra_inflow_gas"],
                    expected_opt["optimal_burn_size_reth_wei"],
                    tuple(expected_opt["selected_addresses"]),
                )
                if cand_key < best_key:
                    expected_opt = item
        else:
            if (
                burn_size is not None
                or route_fam is not None
                or call_style is not None
                or net_profit is not None
                or max_bribe is not None
                or dec_sha is not None
                or greedy_profit is not None
                or beats_greedy is not False
            ):
                return False

    if total_considered != sum_considered or total_pareto != sum_pareto:
        return False

    if expected_greedy_k is None:
        if payload["greedy_optimal_k"] is not None:
            return False
    elif type(payload["greedy_optimal_k"]) is not int or (
        payload["greedy_optimal_k"] != expected_greedy_k
    ):
        return False

    if expected_greedy_profit is None:
        if payload["greedy_expected_net_profit_wei"] is not None:
            return False
    elif type(payload["greedy_expected_net_profit_wei"]) is not int or (
        payload["greedy_expected_net_profit_wei"] != expected_greedy_profit
    ):
        return False

    has_opt_root = payload["has_optimal"]
    skipped_root = payload["skipped_higher_ranked_candidate"]
    gain_root = payload["exact_vs_greedy_profit_gain_wei"]
    sel_counts_root = payload["selected_source_kind_counts"]
    if (
        type(has_opt_root) is not bool
        or type(skipped_root) is not bool
        or not _is_strict_int_in_range(gain_root, low=0)
        or not isinstance(sel_counts_root, Mapping)
        or set(sel_counts_root.keys()) != _INFLOW_SOURCE_KIND_SET
        or any(type(sel_counts_root[k]) is not int for k in INFLOW_SOURCE_KINDS)
    ):
        return False
    if has_opt_root is not (expected_opt is not None):
        return False

    if expected_opt is None:
        zero_counts = _source_kind_counts_dict(())
        if (
            payload["optimal_k"] is not None
            or payload["selected_addresses"] != []
            or payload["selected_source_kinds"] != []
            or dict(sel_counts_root) != zero_counts
            or payload["selected_call_style"] is not None
            or type(payload["cumulative_collateral_eth_wei"]) is not int
            or payload["cumulative_collateral_eth_wei"] != existing_collat
            or type(payload["max_burnable_reth_wei"]) is not int
            or payload["max_burnable_reth_wei"]
            != _max_burnable_reth_wei(existing_collat, exchange_rate_wad)
            or type(payload["extra_inflow_gas"]) is not int
            or payload["extra_inflow_gas"] != 0
            or payload["optimal_burn_size_reth_wei"] is not None
            or payload["optimal_route_family"] is not None
            or payload["expected_net_profit_wei"] is not None
            or payload["policy_max_bribe_wei"] is not None
            or payload["decision_sha256"] is not None
            or gain_root != 0
            or skipped_root is not False
        ):
            return False
    else:
        expected_gain = expected_opt["expected_net_profit_wei"] - (expected_greedy_profit or 0)
        expected_skipped = set(expected_opt["selected_addresses"]) != set(
            expected_opt["greedy_prefix_addresses"]
        )
        if (
            type(payload["optimal_k"]) is not int
            or payload["optimal_k"] != expected_opt["k"]
            or payload["selected_addresses"] != expected_opt["selected_addresses"]
            or payload["selected_source_kinds"] != expected_opt["selected_source_kinds"]
            or dict(sel_counts_root) != dict(expected_opt["source_kind_counts"])
            or payload["selected_call_style"] != expected_opt["selected_call_style"]
            or type(payload["cumulative_collateral_eth_wei"]) is not int
            or payload["cumulative_collateral_eth_wei"]
            != expected_opt["cumulative_collateral_eth_wei"]
            or type(payload["max_burnable_reth_wei"]) is not int
            or payload["max_burnable_reth_wei"] != expected_opt["max_burnable_reth_wei"]
            or type(payload["extra_inflow_gas"]) is not int
            or payload["extra_inflow_gas"] != expected_opt["extra_inflow_gas"]
            or type(payload["optimal_burn_size_reth_wei"]) is not int
            or payload["optimal_burn_size_reth_wei"] != expected_opt["optimal_burn_size_reth_wei"]
            or payload["optimal_route_family"] != expected_opt["optimal_route_family"]
            or type(payload["expected_net_profit_wei"]) is not int
            or payload["expected_net_profit_wei"] != expected_opt["expected_net_profit_wei"]
            or type(payload["policy_max_bribe_wei"]) is not int
            or payload["policy_max_bribe_wei"] != expected_opt["policy_max_bribe_wei"]
            or payload["decision_sha256"] != expected_opt["decision_sha256"]
            or gain_root != expected_gain
            or skipped_root is not expected_skipped
        ):
            return False

    body = {key: value for key, value in payload.items() if key != "schedule_sha256"}
    return sha256_hex(canonical_json(body)) == digest


def schedule_heterogeneous_inflow_batch_rust(
    bridge: RustHeterogeneousBatchBridge,
    base_request: Mapping[str, Any],
    *,
    base_sweep_sizes_wei: Sequence[int],
    existing_collateral_eth_wei: int,
    candidates: Sequence[DistributableMinipool],
    max_minipools: int = MAX_SCHEDULABLE_MINIPOOLS,
    max_subset_candidates: int = DEFAULT_HETEROGENEOUS_EXACT_SEARCH_POOL,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    gas_profile: BatchGasProfile | None = None,
) -> HeterogeneousInflowScheduleResult:
    """Execute the Wave 48 3-class heterogeneous ``k = 0..8`` batch subset optimizer in ONE
    compiled Rust FFI call with 0-wei and canonical ``schedule_sha256`` parity against Python.

    Sends the block snapshot, base sweep grid, candidates, and 12-field 3-class gas profile to
    ``bridge.schedule_reth_heterogeneous_batch`` in a single FFI round-trip, reconstructs the
    exact sealed :class:`HeterogeneousInflowScheduleResult`, and fail-closed verifies its
    canonical SHA-256 seal via :func:`verify_heterogeneous_inflow_schedule`.
    """
    sched_fn = getattr(bridge, "schedule_reth_heterogeneous_batch", None)
    if not callable(sched_fn):
        raise TypeError("bridge must expose callable schedule_reth_heterogeneous_batch")
    if not isinstance(base_request, Mapping):
        raise TypeError("base_request must be a mapping")
    _reject_floats(base_request, "base_request")
    if "compact_wire" in base_request:
        raise ValueError("base_request must not contain unknown field 'compact_wire'")

    blk_num = _require_strict_int(
        base_request.get("block_number"), "base_request.block_number", low=0, high=UINT64_MAX
    )
    _normalize_hash32(base_request.get("block_hash"), "base_request.block_hash")
    _require_nonempty_str(
        base_request.get("collateral_epoch_id"), "base_request.collateral_epoch_id"
    )
    exchange_rate_wad = _require_strict_int(
        base_request.get("exchange_rate_wad"),
        "base_request.exchange_rate_wad",
        low=1,
        high=UINT256_MAX,
    )
    base_fee_wei = _require_strict_int(
        base_request.get("base_fee_wei"),
        "base_request.base_fee_wei",
        low=0,
        high=UINT256_MAX,
    )
    _require_strict_int(
        base_request.get("min_net_profit_wei", DEFAULT_MIN_NET_PROFIT_WEI),
        "base_request.min_net_profit_wei",
        low=0,
        high=UINT256_MAX,
    )
    _require_strict_int(
        base_request.get("max_bribe_share_bps", DEFAULT_MAX_BRIBE_SHARE_BPS),
        "base_request.max_bribe_share_bps",
        low=0,
        high=BPS_DENOM,
    )

    direct_pool_keys = _extract_pool_ids(
        base_request.get("direct_pools"), "base_request.direct_pools"
    )
    raw_wsteth = base_request.get("wsteth_two_hop")
    if not isinstance(raw_wsteth, Mapping):
        raise TypeError("base_request.wsteth_two_hop must be a mapping")
    if "compact_wire" in raw_wsteth:
        raise ValueError("base_request.wsteth_two_hop must not contain 'compact_wire'")
    wsteth_pool_keys = _extract_pool_ids(
        raw_wsteth.get("v4_pools"), "base_request.wsteth_two_hop.v4_pools"
    )
    overlap = set(direct_pool_keys).intersection(wsteth_pool_keys)
    if overlap:
        raise ValueError(
            f"direct_pools and wsteth_two_hop.v4_pools share pool_id(s): {sorted(overlap)}"
        )
    base_lifecycle = _copy_base_lifecycle_adjustments(
        base_request.get("pool_lifecycle_adjustments")
    )

    sorted_base_sizes = _validate_base_sweep_sizes(base_sweep_sizes_wei)
    existing_collat = _require_strict_int(
        existing_collateral_eth_wei,
        "existing_collateral_eth_wei",
        low=0,
        high=UINT256_MAX,
    )
    max_mp = _require_strict_int(
        max_minipools, "max_minipools", low=0, high=MAX_SCHEDULABLE_MINIPOOLS
    )
    max_pool = _require_strict_int(
        max_subset_candidates,
        "max_subset_candidates",
        low=0,
        high=MAX_HETEROGENEOUS_EXACT_SEARCH_POOL,
    )
    min_profit = _require_strict_int(
        min_net_profit_wei, "min_net_profit_wei", low=0, high=UINT256_MAX
    )
    profile = BatchGasProfile.wave48_canonical_profile() if gas_profile is None else gas_profile
    if not isinstance(profile, BatchGasProfile):
        raise TypeError(
            f"gas_profile must be a BatchGasProfile or None, got {type(gas_profile).__name__}"
        )

    if isinstance(candidates, str | bytes | bytearray | Mapping) or not isinstance(
        candidates, Sequence
    ):
        raise TypeError("candidates must be a sequence of DistributableMinipool")
    seen_addrs: set[str] = set()
    wire_candidates: list[dict[str, Any]] = []
    for idx, item in enumerate(candidates):
        if not isinstance(item, DistributableMinipool):
            raise TypeError(
                f"candidates[{idx}] must be DistributableMinipool, got {type(item).__name__}"
            )
        addr = item.address.lower()
        if addr in seen_addrs:
            raise ValueError(f"duplicate minipool address in candidates: {addr}")
        seen_addrs.add(addr)
        wire_candidates.append(item.to_dict())

    wsteth_template = {k: v for k, v in raw_wsteth.items() if k != "reth_out_sizes_wei"}
    clean_base_request: dict[str, Any] = {
        k: v
        for k, v in base_request.items()
        if k
        not in (
            "sweep_sizes_reth_wei",
            "max_collateral_eth_wei",
            "pool_lifecycle_adjustments",
            "wsteth_two_hop",
        )
    }
    clean_base_request["wsteth_two_hop"] = wsteth_template
    if base_lifecycle:
        clean_base_request["pool_lifecycle_adjustments"] = base_lifecycle

    wire_request: dict[str, Any] = {
        "base_request": clean_base_request,
        "base_sweep_sizes_reth_wei": list(sorted_base_sizes),
        "existing_collateral_eth_wei": existing_collat,
        "candidates": wire_candidates,
        "gas_profile": profile.to_dict(),
        "max_minipools": max_mp,
        "max_subset_candidates": max_pool,
        "min_net_profit_wei": min_profit,
    }

    raw_resp = bridge.schedule_reth_heterogeneous_batch(wire_request)
    if not isinstance(raw_resp, Mapping):
        raise TypeError("bridge.schedule_reth_heterogeneous_batch must return a mapping")
    if _contains_float(raw_resp):
        _reject_floats(raw_resp, "rust_hetero_batch")
    if raw_resp.get("schema") != RUST_HETEROGENEOUS_BATCH_SCHEMA:
        raise ValueError(
            f"rust heterogeneous batch schema mismatch: got {raw_resp.get('schema')!r}"
        )
    if raw_resp.get("schedule_schema") != HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA:
        raise ValueError(
            f"rust heterogeneous batch schedule_schema mismatch: "
            f"got {raw_resp.get('schedule_schema')!r}"
        )
    for flag in _AUTHORITY_FLAG_NAMES:
        if raw_resp.get(flag) is not False:
            raise ValueError(f"rust heterogeneous batch {flag} must be locked to False")

    if (
        raw_resp.get("block_number") != blk_num
        or raw_resp.get("existing_collateral_eth_wei") != existing_collat
        or raw_resp.get("exchange_rate_wad") != exchange_rate_wad
        or raw_resp.get("base_fee_wei") != base_fee_wei
        or raw_resp.get("candidates_submitted") != len(wire_candidates)
    ):
        raise ValueError("rust heterogeneous batch response context disagrees with request inputs")

    resp_profile = _batch_gas_profile_from_dict(raw_resp.get("gas_profile"))
    if resp_profile != profile:
        raise ValueError("rust heterogeneous batch gas_profile disagrees with request gas_profile")

    raw_evals = raw_resp.get("evaluations_by_k")
    if type(raw_evals) is not list:
        raise ValueError("rust heterogeneous batch evaluations_by_k must be a list")

    eval_points: list[HeterogeneousBatchEvaluationPoint] = []
    for idx, pt in enumerate(raw_evals):
        if not isinstance(pt, Mapping):
            raise ValueError(f"rust heterogeneous batch evaluations_by_k[{idx}] must be a mapping")
        pt_has_opt = _require_strict_bool(
            pt.get("has_optimal"), f"evaluations_by_k[{idx}].has_optimal"
        )
        raw_sel_addrs = pt.get("selected_addresses")
        raw_sel_kinds = pt.get("selected_source_kinds")
        raw_greedy_addrs = pt.get("greedy_prefix_addresses")
        if (
            type(raw_sel_addrs) is not list
            or type(raw_sel_kinds) is not list
            or type(raw_greedy_addrs) is not list
        ):
            raise ValueError(
                f"rust heterogeneous batch evaluations_by_k[{idx}] address/kind arrays invalid"
            )
        eval_points.append(
            HeterogeneousBatchEvaluationPoint(
                k=_require_strict_int(pt.get("k"), f"evaluations_by_k[{idx}].k", low=0, high=8),
                selected_addresses=tuple(raw_sel_addrs),
                selected_source_kinds=tuple(
                    _require_inflow_source_kind(
                        kind, f"evaluations_by_k[{idx}].selected_source_kinds[{k_i}]"
                    )
                    for k_i, kind in enumerate(raw_sel_kinds)
                ),
                cumulative_collateral_eth_wei=_require_strict_int(
                    pt.get("cumulative_collateral_eth_wei"),
                    f"evaluations_by_k[{idx}].cumulative_collateral_eth_wei",
                    low=0,
                    high=UINT256_MAX,
                ),
                max_burnable_reth_wei=_require_strict_int(
                    pt.get("max_burnable_reth_wei"),
                    f"evaluations_by_k[{idx}].max_burnable_reth_wei",
                    low=0,
                    high=UINT256_MAX,
                ),
                extra_inflow_gas=_require_strict_int(
                    pt.get("extra_inflow_gas"),
                    f"evaluations_by_k[{idx}].extra_inflow_gas",
                    low=0,
                ),
                subsets_considered=_require_strict_int(
                    pt.get("subsets_considered"),
                    f"evaluations_by_k[{idx}].subsets_considered",
                    low=1,
                ),
                pareto_subsets_evaluated=_require_strict_int(
                    pt.get("pareto_subsets_evaluated"),
                    f"evaluations_by_k[{idx}].pareto_subsets_evaluated",
                    low=1,
                ),
                has_optimal=pt_has_opt,
                optimal_burn_size_reth_wei=pt.get("optimal_burn_size_reth_wei"),
                optimal_route_family=(
                    None
                    if pt.get("optimal_route_family") is None
                    else _require_route_family(
                        pt.get("optimal_route_family"),
                        f"evaluations_by_k[{idx}].optimal_route_family",
                    )
                ),
                selected_call_style=(
                    None
                    if pt.get("selected_call_style") is None
                    else _require_call_style(
                        pt.get("selected_call_style"),
                        f"evaluations_by_k[{idx}].selected_call_style",
                    )
                ),
                expected_net_profit_wei=pt.get("expected_net_profit_wei"),
                policy_max_bribe_wei=pt.get("policy_max_bribe_wei"),
                decision_sha256=pt.get("decision_sha256"),
                capacity_exhausted=_require_strict_bool(
                    pt.get("capacity_exhausted"),
                    f"evaluations_by_k[{idx}].capacity_exhausted",
                ),
                unbounded_would_exceed_capacity=_require_strict_bool(
                    pt.get("unbounded_would_exceed_capacity"),
                    f"evaluations_by_k[{idx}].unbounded_would_exceed_capacity",
                ),
                greedy_prefix_addresses=tuple(raw_greedy_addrs),
                greedy_prefix_extra_inflow_gas=_require_strict_int(
                    pt.get("greedy_prefix_extra_inflow_gas"),
                    f"evaluations_by_k[{idx}].greedy_prefix_extra_inflow_gas",
                    low=0,
                ),
                greedy_prefix_expected_net_profit_wei=pt.get(
                    "greedy_prefix_expected_net_profit_wei"
                ),
                subset_beats_greedy=_require_strict_bool(
                    pt.get("subset_beats_greedy"),
                    f"evaluations_by_k[{idx}].subset_beats_greedy",
                ),
            )
        )

    raw_root_addrs = raw_resp.get("selected_addresses")
    raw_root_kinds = raw_resp.get("selected_source_kinds")
    if type(raw_root_addrs) is not list or type(raw_root_kinds) is not list:
        raise ValueError("rust heterogeneous batch root selected_addresses/kinds must be lists")

    result = HeterogeneousInflowScheduleResult(
        schema=HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA,
        schedule_sha256=_require_sha256_hex(
            raw_resp.get("schedule_sha256"), "rust_hetero_batch.schedule_sha256"
        ),
        block_number=blk_num,
        existing_collateral_eth_wei=existing_collat,
        exchange_rate_wad=exchange_rate_wad,
        base_fee_wei=base_fee_wei,
        gas_profile=profile,
        candidates_submitted=len(wire_candidates),
        candidates_eligible=_require_strict_int(
            raw_resp.get("candidates_eligible"), "candidates_eligible", low=0
        ),
        exact_search_pool_size=_require_strict_int(
            raw_resp.get("exact_search_pool_size"), "exact_search_pool_size", low=0
        ),
        max_k_evaluated=_require_strict_int(
            raw_resp.get("max_k_evaluated"), "max_k_evaluated", low=0
        ),
        total_subsets_considered=_require_strict_int(
            raw_resp.get("total_subsets_considered"), "total_subsets_considered", low=1
        ),
        total_pareto_subsets_evaluated=_require_strict_int(
            raw_resp.get("total_pareto_subsets_evaluated"),
            "total_pareto_subsets_evaluated",
            low=1,
        ),
        has_optimal=_require_strict_bool(raw_resp.get("has_optimal"), "has_optimal"),
        optimal_k=raw_resp.get("optimal_k"),
        selected_addresses=tuple(raw_root_addrs),
        selected_source_kinds=tuple(
            _require_inflow_source_kind(kind, f"selected_source_kinds[{idx}]")
            for idx, kind in enumerate(raw_root_kinds)
        ),
        selected_call_style=(
            None
            if raw_resp.get("selected_call_style") is None
            else _require_call_style(raw_resp.get("selected_call_style"), "selected_call_style")
        ),
        cumulative_collateral_eth_wei=_require_strict_int(
            raw_resp.get("cumulative_collateral_eth_wei"),
            "cumulative_collateral_eth_wei",
            low=0,
            high=UINT256_MAX,
        ),
        max_burnable_reth_wei=_require_strict_int(
            raw_resp.get("max_burnable_reth_wei"),
            "max_burnable_reth_wei",
            low=0,
            high=UINT256_MAX,
        ),
        extra_inflow_gas=_require_strict_int(
            raw_resp.get("extra_inflow_gas"), "extra_inflow_gas", low=0
        ),
        optimal_burn_size_reth_wei=raw_resp.get("optimal_burn_size_reth_wei"),
        optimal_route_family=(
            None
            if raw_resp.get("optimal_route_family") is None
            else _require_route_family(raw_resp.get("optimal_route_family"), "optimal_route_family")
        ),
        expected_net_profit_wei=raw_resp.get("expected_net_profit_wei"),
        policy_max_bribe_wei=raw_resp.get("policy_max_bribe_wei"),
        decision_sha256=raw_resp.get("decision_sha256"),
        greedy_optimal_k=raw_resp.get("greedy_optimal_k"),
        greedy_expected_net_profit_wei=raw_resp.get("greedy_expected_net_profit_wei"),
        exact_vs_greedy_profit_gain_wei=_require_strict_int(
            raw_resp.get("exact_vs_greedy_profit_gain_wei"),
            "exact_vs_greedy_profit_gain_wei",
            low=0,
        ),
        skipped_higher_ranked_candidate=_require_strict_bool(
            raw_resp.get("skipped_higher_ranked_candidate"),
            "skipped_higher_ranked_candidate",
        ),
        evaluations_by_k=tuple(eval_points),
    )

    if not verify_heterogeneous_inflow_schedule(result.to_dict()):
        raise ValueError(
            "rust heterogeneous batch canonical schedule_sha256 / integrity verification failed"
        )
    return result


def _verify_sealed_scan_envelope(
    report: Mapping[str, Any],
    *,
    expected_schema: str,
    label: str,
) -> Mapping[str, Any]:
    if not isinstance(report, Mapping):
        raise TypeError(f"{label} must be a mapping, got {type(report).__name__}")
    _reject_floats(report, label)
    if report.get("schema") != expected_schema:
        raise ValueError(
            f"{label}.schema must be {expected_schema!r}, got {report.get('schema')!r}"
        )
    for flag in _AUTHORITY_FLAG_NAMES:
        if report.get(flag) is not False:
            raise ValueError(f"{label}.{flag} must be locked to False")
    _require_nested_non_authority(report, label)

    report_sha = _require_sha256_hex(report.get("report_sha256"), f"{label}.report_sha256")
    unsigned_body = {key: value for key, value in report.items() if key != "report_sha256"}
    if sha256_hex(canonical_json(unsigned_body)) != report_sha:
        raise ValueError(f"{label}.report_sha256 mismatch")

    prov = report.get("provenance")
    if not isinstance(prov, Mapping):
        raise ValueError(f"{label}.provenance must be a mapping")
    chain_id = _require_strict_int(prov.get("chain_id"), f"{label}.provenance.chain_id")
    if chain_id != 1:
        raise ValueError(f"{label}.provenance.chain_id must be 1, got {chain_id}")
    rpc_cost = _require_strict_int(
        prov.get("rpc_cost_usd_micros"), f"{label}.provenance.rpc_cost_usd_micros", low=0
    )
    if rpc_cost != 0:
        raise ValueError(f"{label}.provenance.rpc_cost_usd_micros must be 0, got {rpc_cost}")
    _require_strict_int(
        prov.get("block_number"), f"{label}.provenance.block_number", low=0, high=UINT64_MAX
    )
    block_hash = _normalize_hash32(prov.get("block_hash"), f"{label}.provenance.block_hash")
    if block_hash == "0x" + "00" * 32:
        raise ValueError(f"{label}.provenance.block_hash must not be zero")

    if "evidence" in report or "evidence_digest_sha256" in prov or "evidence_count" in prov:
        raw_evidence = report.get("evidence")
        if not isinstance(raw_evidence, list):
            raise ValueError(f"{label}.evidence must be a list")
        ev_count = _require_strict_int(
            prov.get("evidence_count"), f"{label}.provenance.evidence_count", low=0
        )
        if len(raw_evidence) != ev_count:
            raise ValueError(
                f"{label}.provenance.evidence_count ({ev_count}) != len(evidence) "
                f"({len(raw_evidence)})"
            )
        ev_digest = _require_sha256_hex(
            prov.get("evidence_digest_sha256"), f"{label}.provenance.evidence_digest_sha256"
        )
        if sha256_hex(canonical_json(raw_evidence)) != ev_digest:
            raise ValueError(f"{label}.provenance.evidence_digest_sha256 mismatch")

    return prov


def candidates_from_saturn_scan_report(
    report: Mapping[str, Any],
    *,
    gas_profile: BatchGasProfile | None = None,
) -> tuple[DistributableMinipool, ...]:
    """Fail-closed verify ``oasis.reth-saturn-inflow-scan.v1`` and extract heterogeneous
    ``megapool`` and ``node_distributor`` candidates for the batch scheduler.
    """
    profile = BatchGasProfile.wave48_canonical_profile() if gas_profile is None else gas_profile
    if not isinstance(profile, BatchGasProfile):
        raise TypeError(
            f"gas_profile must be a BatchGasProfile or None, got {type(profile).__name__}"
        )

    _verify_sealed_scan_envelope(
        report,
        expected_schema=SATURN_INFLOW_SCAN_SCHEMA,
        label="saturn_scan",
    )

    summary = report.get("summary")
    if not isinstance(summary, Mapping):
        raise ValueError("saturn_scan.summary must be a mapping")
    raw_candidates = report.get("candidates")
    if not isinstance(raw_candidates, list):
        raise ValueError("saturn_scan.candidates must be a list")
    if "total_distributable_candidates" in summary:
        declared_total = _require_strict_int(
            summary["total_distributable_candidates"],
            "saturn_scan.summary.total_distributable_candidates",
            low=0,
        )
        if len(raw_candidates) > declared_total:
            raise ValueError(
                f"saturn_scan.candidates length ({len(raw_candidates)}) exceeds "
                f"summary.total_distributable_candidates ({declared_total})"
            )

    seen_addrs: set[str] = set()
    out: list[DistributableMinipool] = []
    for idx, row in enumerate(raw_candidates):
        row_label = f"saturn_scan.candidates[{idx}]"
        if not isinstance(row, Mapping):
            raise ValueError(f"{row_label} must be a mapping")
        addr = _normalize_nonzero_address(row.get("address"), f"{row_label}.address")
        if addr in seen_addrs:
            raise ValueError(f"duplicate candidate address in saturn_scan: {addr}")
        seen_addrs.add(addr)

        if "node_address" in row and row["node_address"] is not None:
            _normalize_nonzero_address(row["node_address"], f"{row_label}.node_address")

        raw_kind = row.get("source_kind")
        if type(raw_kind) is not str or raw_kind not in _SATURN_SCAN_SOURCE_KIND_SET:
            raise ValueError(
                f"{row_label}.source_kind must be 'megapool' or 'node_distributor', "
                f"got {raw_kind!r}"
            )
        kind = _require_inflow_source_kind(raw_kind, f"{row_label}.source_kind")

        eth_balance_wei = _require_nonneg_int_or_dec_str(
            row.get("eth_balance_wei"), f"{row_label}.eth_balance_wei"
        )
        if "distributable_balance_wei" in row and row["distributable_balance_wei"] is not None:
            distributable_wei = _require_nonneg_int_or_dec_str(
                row["distributable_balance_wei"],
                f"{row_label}.distributable_balance_wei",
                high=eth_balance_wei,
            )
        else:
            distributable_wei = eth_balance_wei

        protocol_share_wei = _require_nonneg_int_or_dec_str(
            row.get("protocol_share_eth_wei"),
            f"{row_label}.protocol_share_eth_wei",
            high=distributable_wei,
        )
        if "gas_cost" in row and row["gas_cost"] is not None:
            _require_strict_int(
                row["gas_cost"],
                f"{row_label}.gas_cost",
                low=MIN_MINIPOOL_GAS_COST,
                high=MAX_MINIPOOL_GAS_COST,
            )
        if "exiting_validator_count" in row and row["exiting_validator_count"] is not None:
            exiting_val = _require_strict_int(
                row["exiting_validator_count"],
                f"{row_label}.exiting_validator_count",
                low=0,
            )
            if exiting_val != 0:
                raise ValueError(
                    f"{row_label}.exiting_validator_count must be 0 for callable candidates, "
                    f"got {exiting_val}"
                )
        allowlisted = (
            _require_strict_bool(row["allowlisted"], f"{row_label}.allowlisted")
            if "allowlisted" in row
            else True
        )
        if protocol_share_wei == 0:
            continue
        out.append(
            DistributableMinipool.for_source_kind(
                address=addr,
                eth_balance_wei=distributable_wei,
                protocol_share_eth_wei=protocol_share_wei,
                source_kind=kind,
                gas_profile=profile,
                allowlisted=allowlisted,
            )
        )

    if "exit_locked_megapools" in report:
        raw_exit_locked = report["exit_locked_megapools"]
        if not isinstance(raw_exit_locked, list):
            raise ValueError("saturn_scan.exit_locked_megapools must be a list")
        if "megapools_exit_locked" in summary:
            declared_locked = _require_strict_int(
                summary["megapools_exit_locked"],
                "saturn_scan.summary.megapools_exit_locked",
                low=0,
            )
            if len(raw_exit_locked) != declared_locked:
                raise ValueError(
                    f"saturn_scan.exit_locked_megapools length ({len(raw_exit_locked)}) != "
                    f"summary.megapools_exit_locked ({declared_locked})"
                )
        for idx, row in enumerate(raw_exit_locked):
            row_label = f"saturn_scan.exit_locked_megapools[{idx}]"
            if not isinstance(row, Mapping):
                raise ValueError(f"{row_label} must be a mapping")
            addr = _normalize_nonzero_address(row.get("address"), f"{row_label}.address")
            if addr in seen_addrs:
                raise ValueError(f"duplicate or colliding exit_locked megapool address: {addr}")
            seen_addrs.add(addr)
            _require_strict_int(
                row.get("exiting_validator_count"),
                f"{row_label}.exiting_validator_count",
                low=1,
            )
            if row.get("lock_reason") != "pending_validator_exit":
                raise ValueError(
                    f"{row_label}.lock_reason must be 'pending_validator_exit', "
                    f"got {row.get('lock_reason')!r}"
                )

    return tuple(out)


def candidates_from_active_minipool_scan_report(
    report: Mapping[str, Any],
    *,
    gas_profile: BatchGasProfile | None = None,
    source_kind: InflowSourceKind = "minipool_v3",
) -> tuple[DistributableMinipool, ...]:
    """Fail-closed verify ``oasis.reth-active-minipool-scan.v1`` and extract minipool candidates."""
    profile = BatchGasProfile.wave48_canonical_profile() if gas_profile is None else gas_profile
    if not isinstance(profile, BatchGasProfile):
        raise TypeError(
            f"gas_profile must be a BatchGasProfile or None, got {type(profile).__name__}"
        )
    kind = _require_inflow_source_kind(source_kind, "source_kind")
    if kind not in _MINIPOOL_SOURCE_KIND_SET:
        raise ValueError(
            f"source_kind for active minipool scan must be 'minipool_v3' or 'minipool_legacy', "
            f"got {kind!r}"
        )

    prov = _verify_sealed_scan_envelope(
        report,
        expected_schema=ACTIVE_MINIPOOL_SCAN_SCHEMA,
        label="active_minipool_scan",
    )
    requests_used = _require_strict_int(
        prov.get("requests_used"), "active_minipool_scan.provenance.requests_used", low=1
    )
    if prov.get("evidence_count") != requests_used:
        raise ValueError("active_minipool_scan.provenance.evidence_count must equal requests_used")

    network_state = report.get("network_state")
    if not isinstance(network_state, Mapping):
        raise ValueError("active_minipool_scan.network_state must be a mapping")
    _require_nonneg_int_or_dec_str(
        network_state.get("exchange_rate_wad"),
        "active_minipool_scan.network_state.exchange_rate_wad",
        low=1,
    )

    scan_summary = report.get("scan_summary")
    if not isinstance(scan_summary, Mapping):
        raise ValueError("active_minipool_scan.scan_summary must be a mapping")
    eligible_count = _require_strict_int(
        scan_summary.get("eligible_rewards_only_count"),
        "active_minipool_scan.scan_summary.eligible_rewards_only_count",
        low=0,
    )

    raw_top = report.get("top_candidates")
    if not isinstance(raw_top, list):
        raise ValueError("active_minipool_scan.top_candidates must be a list")
    if len(raw_top) > eligible_count:
        raise ValueError(
            f"active_minipool_scan.top_candidates length ({len(raw_top)}) exceeds "
            f"scan_summary.eligible_rewards_only_count ({eligible_count})"
        )

    seen_addrs: set[str] = set()
    out: list[DistributableMinipool] = []
    for idx, row in enumerate(raw_top):
        row_label = f"active_minipool_scan.top_candidates[{idx}]"
        if not isinstance(row, Mapping):
            raise ValueError(f"{row_label} must be a mapping")
        addr = _normalize_nonzero_address(row.get("address"), f"{row_label}.address")
        if addr in seen_addrs:
            raise ValueError(f"duplicate candidate address in active_minipool_scan: {addr}")
        seen_addrs.add(addr)

        eth_balance_wei = _require_nonneg_int_or_dec_str(
            row.get("eth_balance_wei"), f"{row_label}.eth_balance_wei", low=1
        )
        refund_wei = _require_nonneg_int_or_dec_str(
            row.get("node_refund_balance_wei"),
            f"{row_label}.node_refund_balance_wei",
            high=eth_balance_wei,
        )
        distributable_wei = _require_nonneg_int_or_dec_str(
            row.get("distributable_balance_wei"),
            f"{row_label}.distributable_balance_wei",
            low=1,
            high=eth_balance_wei,
        )
        if distributable_wei != eth_balance_wei - refund_wei:
            raise ValueError(
                f"{row_label}.distributable_balance_wei ({distributable_wei}) != "
                f"eth_balance_wei - node_refund_balance_wei ({eth_balance_wei - refund_wei})"
            )
        protocol_share_wei = _require_nonneg_int_or_dec_str(
            row.get("protocol_share_eth_wei"),
            f"{row_label}.protocol_share_eth_wei",
            high=distributable_wei,
        )
        if protocol_share_wei == 0:
            continue
        out.append(
            DistributableMinipool.for_source_kind(
                address=addr,
                eth_balance_wei=distributable_wei,
                protocol_share_eth_wei=protocol_share_wei,
                source_kind=kind,
                gas_profile=profile,
                allowlisted=True,
            )
        )
    return tuple(out)


__all__ = [
    "ACTIVE_MINIPOOL_SCAN_SCHEMA",
    "CALL_STYLES",
    "DEFAULT_ADDITIONAL_MINIPOOL_DISTRIBUTE_GAS",
    "DEFAULT_BATCH_GAS_PROFILE",
    "DEFAULT_EKUBO_0D_GAS",
    "DEFAULT_EKUBO_PACKED_TO_STRUCT_OVERHEAD_GAS",
    "DEFAULT_FIRST_MINIPOOL_COLD_OVERHEAD_GAS",
    "DEFAULT_FIRST_MINIPOOL_DISTRIBUTE_GAS",
    "DEFAULT_HETEROGENEOUS_EXACT_SEARCH_POOL",
    "DEFAULT_INVENTORY_0D_GAS",
    "DEFAULT_INVENTORY_PACKED_TO_STRUCT_OVERHEAD_GAS",
    "DEFAULT_MINIPOOL_DISTRIBUTE_GAS",
    "DEFAULT_WSTETH_0D_GAS",
    "DEFAULT_WSTETH_PACKED_TO_STRUCT_OVERHEAD_GAS",
    "HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA",
    "INFLOW_SOURCE_KINDS",
    "MAX_BASE_SWEEP_SIZES",
    "MAX_FIRST_MINIPOOL_GAS_STEP",
    "MAX_HETEROGENEOUS_EXACT_SEARCH_POOL",
    "MAX_MINIPOOL_GAS_COST",
    "MAX_PROFILE_BASE_GAS",
    "MAX_PROFILE_OVERHEAD_GAS",
    "MAX_SCHEDULABLE_MINIPOOLS",
    "MAX_TOTAL_MINIPOOL_BATCH_GAS",
    "MAX_TOTAL_SWEEP_SIZES",
    "MINIPOOL_BATCH_SCHEDULE_SCHEMA",
    "MIN_MINIPOOL_GAS_COST",
    "PBS_DRILL_SCHEMA",
    "RUST_SIZE_SWEEP_SCHEMA",
    "SATURN_INFLOW_SCAN_SCHEMA",
    "WAVE47_EKUBO_0D_CANONICAL_GAS",
    "WAVE47_INVENTORY_0D_RAW_FALLBACK_GAS",
    "WAVE47_MEGAPOOL_1D_GAS",
    "WAVE47_V3_MINIPOOL_1D_GAS",
    "WAVE47_V3_MINIPOOL_COLD_OVERHEAD_GAS",
    "WAVE47_V3_MINIPOOL_MARGINAL_GAS",
    "WAVE47_WSTETH_0D_CANONICAL_GAS",
    "WAVE48_CANONICAL_BATCH_GAS_PROFILE",
    "WAVE48_MEGAPOOL_COLD_OVERHEAD_GAS",
    "WAVE48_MEGAPOOL_MARGINAL_GAS",
    "WAVE48_NODE_DISTRIBUTOR_1D_GAS",
    "WAVE48_NODE_DISTRIBUTOR_COLD_OVERHEAD_GAS",
    "WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS",
    "ZERO_ADDRESS",
    "BatchEvaluationPoint",
    "BatchGasProfile",
    "BatchSizeSweepEvaluator",
    "CallStyle",
    "DistributableMinipool",
    "HeterogeneousBatchEvaluationPoint",
    "HeterogeneousInflowScheduleResult",
    "InflowSourceKind",
    "MinipoolBatchScheduleResult",
    "RustSizeSweepBridge",
    "candidates_from_active_minipool_scan_report",
    "candidates_from_saturn_scan_report",
    "gas_profile_from_pbs_drill_report",
    "make_rust_size_sweep_batch_evaluator",
    "rank_distributable_minipools",
    "schedule_heterogeneous_inflow_batch",
    "schedule_minipool_burn_batch",
    "select_call_style_for_route_and_k",
    "verify_heterogeneous_inflow_schedule",
    "verify_minipool_batch_schedule",
]
