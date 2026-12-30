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

MINIPOOL_BATCH_SCHEDULE_SCHEMA: Final[Literal["oasis.reth-minipool-batch-schedule.v1"]] = (
    "oasis.reth-minipool-batch-schedule.v1"
)
PBS_DRILL_SCHEMA: Final[str] = "oasis.reth-dynamic-pbs-drill.v1"
RUST_SIZE_SWEEP_SCHEMA: Final[str] = "oasis.rust-reth-joint-block-size-sweep.v1"

# Matches Solidity `_MAX_MINIPOOLS = 8` on both OasisInventoryBurnExecutor and
# OasisAtomicRethBurnExecutor.
MAX_SCHEDULABLE_MINIPOOLS: Final[int] = 8

# Wave 44 Osaka Anvil Mainnet block 26,742,094 empirical dual-tier minipool gas curve:
# 1st minipool = +51,481 gas (44,932 marginal + 6,549 cold overhead); 2nd+ = +44,932 gas each.
DEFAULT_FIRST_MINIPOOL_DISTRIBUTE_GAS: Final[int] = 51_481
DEFAULT_ADDITIONAL_MINIPOOL_DISTRIBUTE_GAS: Final[int] = 44_932
DEFAULT_FIRST_MINIPOOL_COLD_OVERHEAD_GAS: Final[int] = 6_549
DEFAULT_MINIPOOL_DISTRIBUTE_GAS: Final[int] = DEFAULT_ADDITIONAL_MINIPOOL_DISTRIBUTE_GAS
MIN_MINIPOOL_GAS_COST: Final[int] = 1
MAX_MINIPOOL_GAS_COST: Final[int] = 500_000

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


def _extract_optional_atomic_0d_gas(
    raw_bench: Mapping[str, Any],
    *,
    section_name: str,
    default_0d_gas: int,
) -> int:
    raw_sec = raw_bench.get(section_name)
    if raw_sec is None:
        return default_0d_gas
    if not isinstance(raw_sec, Mapping):
        raise ValueError(f"report.minipool_gas_benchmark.{section_name} must be a mapping or None")
    label = f"report.minipool_gas_benchmark.{section_name}"
    benchmarked = _require_strict_bool(raw_sec.get("benchmarked"), f"{label}.benchmarked")
    passed = _require_strict_bool(raw_sec.get("passed"), f"{label}.passed")
    if not benchmarked:
        if passed:
            raise ValueError(f"{label}.passed cannot be True when benchmarked is False")
        return default_0d_gas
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


def _parse_pbs_drill_gas_profile(report: Mapping[str, Any]) -> tuple[int, int, int, int, int]:
    """Fail-closed verify a sealed ``oasis.reth-dynamic-pbs-drill.v1`` report and extract
    empirical ``(inventory_0d_gas, ekubo_0d_gas, wsteth_0d_gas, first_minipool_cold_overhead_gas,
    marginal_per_minipool_gas)``.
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

    ekubo_0d_gas = _extract_optional_atomic_0d_gas(
        raw_bench,
        section_name="atomic_ekubo",
        default_0d_gas=DEFAULT_EKUBO_0D_GAS,
    )
    wsteth_0d_gas = _extract_optional_atomic_0d_gas(
        raw_bench,
        section_name="atomic_wsteth_two_hop",
        default_0d_gas=DEFAULT_WSTETH_0D_GAS,
    )
    return (inv_0d_gas, ekubo_0d_gas, wsteth_0d_gas, cold_overhead, marginal_gas)


# ---------------------------------------------------------------------------
# Strict Pure-Integer Domain Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DistributableMinipool:
    """Immutable Rocket Pool minipool eligible for ``distributeBalance(true)`` pre-burn funding."""

    address: str
    eth_balance_wei: int
    protocol_share_eth_wei: int
    gas_cost: int = DEFAULT_MINIPOOL_DISTRIBUTE_GAS
    allowlisted: bool = True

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

    def to_dict(self) -> dict[str, Any]:
        return {
            "address": self.address,
            "eth_balance_wei": self.eth_balance_wei,
            "protocol_share_eth_wei": self.protocol_share_eth_wei,
            "gas_cost": self.gas_cost,
            "allowlisted": self.allowlisted,
        }


@dataclass(frozen=True, slots=True)
class BatchGasProfile:
    """Pure-integer 0d baseline, dual-tier minipool cold overhead, and struct overheads."""

    inventory_0d_gas: int = DEFAULT_INVENTORY_0D_GAS
    ekubo_0d_gas: int = DEFAULT_EKUBO_0D_GAS
    wsteth_0d_gas: int = DEFAULT_WSTETH_0D_GAS
    inventory_packed_to_struct_overhead_gas: int = DEFAULT_INVENTORY_PACKED_TO_STRUCT_OVERHEAD_GAS
    ekubo_packed_to_struct_overhead_gas: int = DEFAULT_EKUBO_PACKED_TO_STRUCT_OVERHEAD_GAS
    wsteth_packed_to_struct_overhead_gas: int = DEFAULT_WSTETH_PACKED_TO_STRUCT_OVERHEAD_GAS
    first_minipool_cold_overhead_gas: int = DEFAULT_FIRST_MINIPOOL_COLD_OVERHEAD_GAS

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

    @classmethod
    def from_pbs_drill_report(cls, report: Mapping[str, Any]) -> BatchGasProfile:
        """Fail-closed construct a :class:`BatchGasProfile` from a sealed
        ``oasis.reth-dynamic-pbs-drill.v1`` report containing a passing
        ``minipool_gas_benchmark``.
        """
        inv_0d, ekubo_0d, wsteth_0d, cold_overhead, _marginal = _parse_pbs_drill_gas_profile(report)
        return cls(
            inventory_0d_gas=inv_0d,
            ekubo_0d_gas=ekubo_0d,
            wsteth_0d_gas=wsteth_0d,
            first_minipool_cold_overhead_gas=cold_overhead,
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
        }


DEFAULT_BATCH_GAS_PROFILE: Final[BatchGasProfile] = BatchGasProfile()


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
            if k == 1:
                extra_gas = mp.gas_cost + gas_profile.first_minipool_cold_overhead_gas
            else:
                extra_gas += mp.gas_cost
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


__all__ = [
    "CALL_STYLES",
    "DEFAULT_ADDITIONAL_MINIPOOL_DISTRIBUTE_GAS",
    "DEFAULT_BATCH_GAS_PROFILE",
    "DEFAULT_EKUBO_0D_GAS",
    "DEFAULT_EKUBO_PACKED_TO_STRUCT_OVERHEAD_GAS",
    "DEFAULT_FIRST_MINIPOOL_COLD_OVERHEAD_GAS",
    "DEFAULT_FIRST_MINIPOOL_DISTRIBUTE_GAS",
    "DEFAULT_INVENTORY_0D_GAS",
    "DEFAULT_INVENTORY_PACKED_TO_STRUCT_OVERHEAD_GAS",
    "DEFAULT_MINIPOOL_DISTRIBUTE_GAS",
    "DEFAULT_WSTETH_0D_GAS",
    "DEFAULT_WSTETH_PACKED_TO_STRUCT_OVERHEAD_GAS",
    "MAX_BASE_SWEEP_SIZES",
    "MAX_FIRST_MINIPOOL_GAS_STEP",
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
    "ZERO_ADDRESS",
    "BatchEvaluationPoint",
    "BatchGasProfile",
    "BatchSizeSweepEvaluator",
    "CallStyle",
    "DistributableMinipool",
    "MinipoolBatchScheduleResult",
    "RustSizeSweepBridge",
    "gas_profile_from_pbs_drill_report",
    "make_rust_size_sweep_batch_evaluator",
    "rank_distributable_minipools",
    "schedule_minipool_burn_batch",
    "select_call_style_for_route_and_k",
    "verify_minipool_batch_schedule",
]
