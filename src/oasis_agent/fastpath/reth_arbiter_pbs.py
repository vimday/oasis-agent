"""Fail-closed pure-integer bridge from cross-venue rETH burn route arbitration to PBS bundles.

Connects ``oasis_agent.fastpath.reth_burn_arbiter`` (deterministic pure-integer/rational
cross-venue route selection and bidirectional ``AntiSelfBidLedger``) to
``oasis_agent.fastpath.pbs_bundle`` (Ethereum L1 shadow PBS bundle envelopes, hard pre-simulation
fee/bribe/zero-revert policy gates, and redacted ``eth_callBundle`` / ``mev_simBundle`` payloads).

Design invariants:
- 100% pure Python ``int`` and ``fractions.Fraction`` arithmetic (ZERO ``float``, ZERO
  ``bool``-as-``int`` anywhere in calculations, envelopes, or serialized outputs).
- Fail-closed route-family + venue mapping to canonical ``ALLOWED_EXECUTOR_MODES``.
- Strict seal verification (``verify_decision_seal``) before touching any envelope or ledger.
- Atomic validate-then-lock admission: an invalid, expired, mismatched, or policy-rejected PBS
  envelope NEVER mutates or locks ``AntiSelfBidLedger``.
- Redaction guarantee: raw signed transaction hex is hashed inside canonical simulation payloads
  and completely stripped from every returned object and sealed digest.
- Zero signing, broadcast, or execution authority: every output locks ``shadow_only = True``,
  ``execution_eligible = False``, ``release_permitted = False``, ``promotion_evaluated = False``,
  and ``counts_toward_direct_5bps_gate = False``.
"""

import copy
import json
import os
import re
import stat
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, Literal, NoReturn, Protocol, cast, runtime_checkable

from oasis_agent.fastpath.opportunity_lifecycle import (
    DEFAULT_REVERT_SHARE_OF_MISS_BPS,
    LIFECYCLE_MODEL_SCHEMA,
    OpportunityLifecycleModel,
    apply_lifecycle_to_candidate,
    verify_lifecycle_model_seal,
)
from oasis_agent.fastpath.pbs_bundle import (
    ALLOWED_EXECUTOR_MODES,
    ALLOWED_SIMULATION_METHODS,
    DEFAULT_PBS_BUILDER_CATALOG,
    FORBIDDEN_SUBMISSION_METHODS,
    AtomicEkuboBurnPackedIntent,
    AtomicWstethTwoHopBurnPackedIntent,
    BundleValidationVerdict,
    InventoryBurnPackedIntent,
    PbsBuilderEndpoint,
    PbsBundleEnvelope,
    PbsBundlePolicy,
    PbsExecutorMode,
    PbsSimulationProtocol,
    build_atomic_ekubo_packed_bundle_envelope,
    build_atomic_wsteth_two_hop_packed_bundle_envelope,
    build_eth_call_bundle_payload,
    build_inventory_packed_bundle_envelope,
    build_mev_sim_bundle_payload,
    pack_atomic_ekubo_burn_words,
    pack_atomic_wsteth_two_hop_words,
    pack_inventory_burn_words,
    summarize_simulation_payload_redacted,
    validate_pbs_bundle_envelope,
)
from oasis_agent.fastpath.reth_burn_arbiter import (
    BPS_DENOM,
    ROUTE_FAMILIES,
    AntiSelfBidAdmission,
    AntiSelfBidLedger,
    RethBurnArbitrationDecision,
    RethBurnRouteCandidate,
    RouteFamily,
    verify_decision_seal,
)
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex

type InventoryCallStyle = Literal["exact", "packed", "raw_fallback"]
type EnvelopeBuilder = Callable[[dict[str, Any], str], PbsBundleEnvelope]
type PackedBurnIntent = (
    InventoryBurnPackedIntent | AtomicEkuboBurnPackedIntent | AtomicWstethTwoHopBurnPackedIntent
)
type PackedIntentProvider = (
    PackedBurnIntent | Callable[[dict[str, Any], PbsExecutorMode], PackedBurnIntent]
)
type PackedRawTxsProvider = (
    tuple[str, ...] | Callable[[dict[str, Any], PbsExecutorMode, PackedBurnIntent], tuple[str, ...]]
)

SUPPORTED_INVENTORY_CALL_STYLES: Final[tuple[InventoryCallStyle, ...]] = (
    "exact",
    "packed",
    "raw_fallback",
)
_PACKED_DISPATCH_INVENTORY_CALL_STYLES: Final[frozenset[str]] = frozenset(
    {"packed", "raw_fallback"}
)

INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES: Final[int] = 33
INVENTORY_RAW_FALLBACK_1D_CALLDATA_BYTES: Final[int] = 53
INVENTORY_RAW_FALLBACK_2D_CALLDATA_BYTES: Final[int] = 73
INVENTORY_RAW_FALLBACK_MAX_UINT80: Final[int] = (1 << 80) - 1
INVENTORY_RAW_FALLBACK_MAX_UINT64: Final[int] = (1 << 64) - 1
INVENTORY_RAW_FALLBACK_MAX_UINT32: Final[int] = (1 << 32) - 1
ROCKET_MINIPOOL_V3_CODEHASH: Final[str] = (
    "0x26d864293ab640d5742c797a7a66b01cfea8120ebc91dcb773099e5c7dfbb543"
)
ROCKET_MINIPOOL_LEGACY_CODEHASH: Final[str] = (
    "0x1d30a769f76826622a936e725cb5d8eb20fa652d4253065a04e652b80656bea1"
)
CANONICAL_ROCKET_MINIPOOL_CODEHASHES: Final[frozenset[str]] = frozenset(
    {
        ROCKET_MINIPOOL_V3_CODEHASH,
        ROCKET_MINIPOOL_LEGACY_CODEHASH,
    }
)
ROCKET_MEGAPOOL_CODEHASH: Final[str] = (
    "0xe8d97189e33a5a6c83d266e9d6c44cdaa1d95c32db285f27291e091f1f5c74e9"
)
ROCKET_NODE_DISTRIBUTOR_CODEHASH: Final[str] = (
    "0x3b1aaa01cac7fbe54249b003e6e10ec7ba7c6c7247e8fd18220e455b62a20ea3"
)
CANONICAL_ROCKET_DISTRIBUTE_NOARG_CODEHASHES: Final[frozenset[str]] = frozenset(
    {
        ROCKET_MEGAPOOL_CODEHASH,
        ROCKET_NODE_DISTRIBUTOR_CODEHASH,
    }
)
CANONICAL_ROCKET_INFLOW_CODEHASHES: Final[frozenset[str]] = frozenset(
    {
        ROCKET_MINIPOOL_V3_CODEHASH,
        ROCKET_MINIPOOL_LEGACY_CODEHASH,
        ROCKET_MEGAPOOL_CODEHASH,
        ROCKET_NODE_DISTRIBUTOR_CODEHASH,
    }
)
_INVENTORY_RAW_FALLBACK_LEN_BY_MODE: Final[dict[int, int]] = {
    0: INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES,
    1: INVENTORY_RAW_FALLBACK_1D_CALLDATA_BYTES,
    2: INVENTORY_RAW_FALLBACK_2D_CALLDATA_BYTES,
}
_ZERO_ADDRESS: Final[str] = "0x0000000000000000000000000000000000000000"
_CALLDATA_HEX_RE: Final[re.Pattern[str]] = re.compile(r"\A0x(?:[0-9a-fA-F]{2})+\Z")

PACKED_SUPPORTED_EXECUTOR_MODES: Final[frozenset[PbsExecutorMode]] = frozenset(
    {
        "inventory",
        "atomic_ekubo",
        "atomic_wsteth_two_hop",
    }
)
_PACKED_DEFAULT_GAS_LIMIT_BY_MODE: Final[dict[PbsExecutorMode, int]] = {
    "inventory": 300_000,
    "atomic_ekubo": 500_000,
    "atomic_wsteth_two_hop": 1_000_000,
}

SELECTION_SCHEMA: Final[str] = "oasis.reth-arbiter-pbs-selection.v1"
COMPETING_BLOCK_SCHEMA: Final[str] = "oasis.reth-arbiter-pbs-competing-block.v1"
RUST_ARBITER_ENGINE_SCHEMA: Final[str] = "oasis.rust-reth-arbiter-eval.v1"
RUST_JOINT_VERDICT_ENGINE_SCHEMA: Final[str] = "oasis.rust-reth-joint-block-verdict.v1"
LIFECYCLE_REPORT_SCHEMA: Final[str] = "oasis.opportunity-lifecycle-report.v1"
SUBMISSION_LOCKED_REASON: Final[str] = "submission_in_flight_locked"
DEFAULT_FAST_INCLUSION_LAG_BLOCKS: Final[int] = 1
DEFAULT_SLOW_INCLUSION_LAG_BLOCKS: Final[int] = 2
MAX_LIFECYCLE_MODEL_BYTES: Final[int] = 32 * 1024 * 1024

_ETHEREUM_MAINNET_CHAIN_ID: Final[int] = 1
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HEX32_LOWER_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_ROUTE_FAMILY_SET: Final[frozenset[str]] = frozenset(ROUTE_FAMILIES)
_RUST_ARBITER_AUTHORITY_FLAGS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)
_RUST_CONSENSUS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "verified",
        "engine_schema",
        "python_decision_sha256",
        "rust_decision_sha256",
        "rust_arbiter_us",
        *_RUST_ARBITER_AUTHORITY_FLAGS,
    }
)
_RUST_JOINT_VERDICT_CONSENSUS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "verified",
        "engine_schema",
        "python_decision_sha256",
        "rust_decision_sha256",
        "rust_verdict_us",
        "winning_quote",
        "crossovers",
        *_RUST_ARBITER_AUTHORITY_FLAGS,
    }
)
_JOINT_VERDICT_WINNER_REQUIRED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "route_family",
        "route_id",
        "venue",
        "path_tier",
        "gross_profit_wei",
        "gas_cost_wei",
        "expected_net_profit_wei",
        "max_bid_capacity_wei",
        "policy_max_bribe_wei",
        "estimated_gas",
        "is_eligible",
    }
)
_JOINT_VERDICT_WINNER_ALLOWED_KEYS: Final[frozenset[str]] = _JOINT_VERDICT_WINNER_REQUIRED_KEYS | {
    "lifecycle_calibrated"
}
_JOINT_VERDICT_WINNING_QUOTE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "direct_best_pool_id",
        "direct_best_eth_in_wei",
        "direct_pools_quoted",
        "two_hop_probe_eth_in_wei",
        "two_hop_probe_wsteth_wei",
        "two_hop_rungs_quoted",
        "eth_redeemed_wei",
    }
)
_JOINT_VERDICT_CROSSOVER_KEYS: Final[frozenset[str]] = frozenset(
    {"family_a", "family_b", "crossover_base_fee_wei"}
)
_RATIONAL_KEYS: Final[frozenset[str]] = frozenset({"numerator", "denominator"})


class DualEngineArbitrationMismatchError(ValueError):
    """Raised fail-closed when Python and compiled Rust rETH arbiter decisions diverge."""


class InsufficientBurnCollateralError(ValueError):
    """Raised fail-closed when available rETH burn collateral cannot cover `eth_redeemed_wei`."""

    def __init__(
        self,
        message: str,
        *,
        required_eth_wei: int | None = None,
        available_collateral_eth_wei: int | None = None,
    ) -> None:
        super().__init__(message)
        self.required_eth_wei = required_eth_wei
        self.available_collateral_eth_wei = available_collateral_eth_wei


@runtime_checkable
class RustArbiterBridge(Protocol):
    """Subset of :class:`FastpathBridge` used for dual-engine rETH arbitration verification."""

    def arbitrate_reth_burn(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


@runtime_checkable
class RustJointVerdictBridge(Protocol):
    """Subset of :class:`FastpathBridge` used for sub-100us full-block slim-verdict verification."""

    def evaluate_reth_joint_block_verdict(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


def _authority_flags() -> dict[str, bool]:
    return {
        "shadow_only": True,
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


def _fraction_to_dict(value: Fraction) -> dict[str, int]:
    return {"numerator": value.numerator, "denominator": value.denominator}


def _assert_no_floats(value: object, path: str = "$") -> None:
    if isinstance(value, float):
        raise TypeError(f"pure-integer invariant violated: float at {path}")
    if isinstance(value, Mapping):
        for key, item in value.items():
            _assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _assert_no_raw_tx_leak(serialized_bytes: bytes, raw_txs: tuple[str, ...]) -> None:
    lower_bytes = serialized_bytes.lower()
    for tx_hex in raw_txs:
        tx_norm = tx_hex.lower().encode("ascii")
        if tx_norm in lower_bytes or tx_norm[2:] in lower_bytes:
            raise RuntimeError("redaction invariant violated: raw signed tx hex leaked in output")


def _revalidate_policy(policy: PbsBundlePolicy) -> None:
    """Defense-in-depth re-validation guarding against bypassed dataclass construction."""
    if not isinstance(policy, PbsBundlePolicy):
        raise TypeError(f"policy must be a PbsBundlePolicy, got {type(policy).__name__}")
    PbsBundlePolicy(
        max_bribe_wei=policy.max_bribe_wei,
        max_bribe_share_of_gross_bps=policy.max_bribe_share_of_gross_bps,
        max_priority_fee_wei=policy.max_priority_fee_wei,
        max_base_fee_multiplier_bps=policy.max_base_fee_multiplier_bps,
        max_slot_window_s=policy.max_slot_window_s,
        allow_reverting_txs=policy.allow_reverting_txs,
    )


def _serialize_validation_verdict(verdict: BundleValidationVerdict | None) -> dict[str, Any] | None:
    if verdict is None:
        return None
    return {
        "admitted": verdict.admitted,
        "rejection_reasons": list(verdict.rejection_reasons),
        "max_allowed_fee_per_gas_wei": verdict.max_allowed_fee_per_gas_wei,
        "max_allowed_bribe_wei": verdict.max_allowed_bribe_wei,
        "execution_eligible": verdict.execution_eligible,
        "release_permitted": verdict.release_permitted,
    }


def _candidate_to_rust_request(candidate: RethBurnRouteCandidate) -> dict[str, Any]:
    return {
        "route_id": candidate.route_id,
        "route_family": candidate.route_family,
        "path_tier": candidate.path_tier,
        "venue": candidate.venue,
        "pool_ids": list(candidate.pool_ids),
        "reth_burn_wei": candidate.reth_burn_wei,
        "eth_in_wei": candidate.eth_in_wei,
        "gas_used": candidate.gas_used,
        "bribe_wei": candidate.bribe_wei,
        "extra_cost_wei": candidate.extra_cost_wei,
        "opportunity_cost_wei": candidate.opportunity_cost_wei,
        "win_prob_bps": candidate.win_prob_bps,
        "revert_prob_bps": candidate.revert_prob_bps,
        "revert_gas_used": candidate.revert_gas_used,
        "requires_inventory_reth_wei": candidate.requires_inventory_reth_wei,
    }


def _verify_rust_authority_flags(record: Mapping[str, Any], label: str) -> None:
    for flag in _RUST_ARBITER_AUTHORITY_FLAGS:
        if record.get(flag) is not False:
            raise DualEngineArbitrationMismatchError(
                f"{label} violated locked authority invariant: {flag} must be False, "
                f"got {record.get(flag)!r}"
            )


def _require_nested_non_authority(obj: object, label: str) -> None:
    """Recursively fail closed if any nested authority flag is not strictly ``False``."""
    if isinstance(obj, Mapping):
        for flag in _RUST_ARBITER_AUTHORITY_FLAGS:
            if flag in obj and obj[flag] is not False:
                raise ValueError(f"{label} nested {flag} must be False, got {obj[flag]!r}")
        for child in obj.values():
            _require_nested_non_authority(child, label)
    elif isinstance(obj, list | tuple):
        for child in obj:
            _require_nested_non_authority(child, label)


def _is_macos_system_alias(part: Path) -> bool:
    return (
        sys.platform == "darwin"
        and part.parent == Path("/")
        and part.name in {"var", "tmp"}
        and part.resolve() == Path("/private") / part.name
    )


def _reject_symlink_ancestors(path: Path, label: str) -> None:
    """Refuse symlinks on ``path`` or any ancestor (allowing macOS ``/var`` and ``/tmp``)."""
    abs_path = path.absolute()
    for part in (path, abs_path, *abs_path.parents):
        if part.is_symlink() and not _is_macos_system_alias(part):
            raise ValueError(f"refusing symlink component in {label}: {part}")


def _unique_json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key rejected: {key!r}")
        result[key] = value
    return result


def _reject_json_float_or_const(token: str) -> NoReturn:
    raise ValueError(f"non-integer or nonstandard JSON number rejected: {token!r}")


def _strict_json_loads(raw: bytes) -> object:
    """Parse JSON bytes strictly, rejecting floats, NaN/Infinity, and duplicate keys."""
    try:
        return json.loads(
            raw,
            object_pairs_hook=_unique_json_pairs,
            parse_constant=_reject_json_float_or_const,
            parse_float=_reject_json_float_or_const,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"invalid lifecycle JSON: {exc}") from exc


def lifecycle_pool_key_for_candidate(candidate: RethBurnRouteCandidate) -> str:
    """Resolve the canonical lifecycle-model pool key for one ``RethBurnRouteCandidate``."""
    if not isinstance(candidate, RethBurnRouteCandidate):
        raise TypeError(
            f"candidate must be a RethBurnRouteCandidate, got {type(candidate).__name__}"
        )
    if candidate.route_family == "direct_single" and len(candidate.pool_ids) == 1:
        return candidate.pool_ids[0]
    if candidate.route_family == "wsteth_two_hop" and candidate.pool_ids:
        return candidate.pool_ids[-1]
    if candidate.route_family == "direct_split" and candidate.pool_ids:
        return "direct_split:" + "+".join(sorted(candidate.pool_ids))
    if candidate.route_family == "light_inventory":
        return "light_inventory"
    return candidate.pool_ids[-1] if candidate.pool_ids else candidate.route_id


def verify_lifecycle_model_payload(
    raw_model: object,
    *,
    fast_lag_blocks: int = DEFAULT_FAST_INCLUSION_LAG_BLOCKS,
    slow_lag_blocks: int = DEFAULT_SLOW_INCLUSION_LAG_BLOCKS,
    label: str = "lifecycle_model",
) -> dict[str, Any]:
    """Fail-closed verification of a sealed ``oasis.opportunity-lifecycle-model.v1`` mapping."""
    checked_fast = _require_strict_int(fast_lag_blocks, "fast_lag_blocks", low=1)
    checked_slow = _require_strict_int(slow_lag_blocks, "slow_lag_blocks", low=1)
    model_obj: object = (
        raw_model.to_dict() if isinstance(raw_model, OpportunityLifecycleModel) else raw_model
    )
    if not isinstance(model_obj, Mapping):
        raise ValueError(f"{label} must be a mapping or OpportunityLifecycleModel")
    model_dict = dict(model_obj)
    try:
        _assert_no_floats(model_dict, label)
    except TypeError as exc:
        raise ValueError(str(exc)) from exc
    _require_nested_non_authority(model_dict, label)
    if not verify_lifecycle_model_seal(model_dict):
        raise ValueError(f"{label} seal verification failed")

    raw_lags = model_dict.get("lags")
    if not isinstance(raw_lags, list) or not raw_lags:
        raise ValueError(f"{label}.lags must be a non-empty list of positive ints")
    validated_lags: set[int] = set()
    for idx, entry in enumerate(raw_lags):
        try:
            lag_val = _require_strict_int(entry, f"{label}.lags[{idx}]", low=1)
        except TypeError as exc:
            raise ValueError(str(exc)) from exc
        if lag_val in validated_lags:
            raise ValueError(f"{label}.lags contains duplicate lag {lag_val}")
        validated_lags.add(lag_val)
    if checked_fast not in validated_lags:
        raise ValueError(
            f"{label}.lags ({sorted(validated_lags)}) missing fast_lag_blocks={checked_fast}"
        )
    if checked_slow not in validated_lags:
        raise ValueError(
            f"{label}.lags ({sorted(validated_lags)}) missing slow_lag_blocks={checked_slow}"
        )

    raw_pools = model_dict.get("pools")
    if not isinstance(raw_pools, Mapping):
        raise ValueError(f"{label}.pools must be a mapping")
    raw_pool_count = model_dict.get("pool_count")
    if type(raw_pool_count) is not int or raw_pool_count != len(raw_pools):
        raise ValueError(f"{label}.pool_count disagrees with pools length")

    required_lags = tuple(sorted({checked_fast, checked_slow}))
    for pool_id, profile in raw_pools.items():
        if type(pool_id) is not str or not pool_id or pool_id != pool_id.lower():
            raise ValueError(f"{label}.pools contains invalid pool_id key {pool_id!r}")
        if not isinstance(profile, Mapping):
            raise ValueError(f"{label}.pools[{pool_id!r}] must be a mapping")
        if type(profile.get("sufficient_samples")) is not bool:
            raise ValueError(f"{label}.pools[{pool_id!r}].sufficient_samples must be a strict bool")
        lag_metrics = profile.get("lag_metrics")
        if not isinstance(lag_metrics, Mapping):
            raise ValueError(f"{label}.pools[{pool_id!r}].lag_metrics must be a mapping")
        for req_lag in required_lags:
            lag_entry: object = lag_metrics.get(str(req_lag))
            if lag_entry is None:
                lag_entry = lag_metrics.get(req_lag)
            if not isinstance(lag_entry, Mapping):
                raise ValueError(
                    f"{label}.pools[{pool_id!r}].lag_metrics missing required lag {req_lag}"
                )
            raw_rate = lag_entry.get("survival_net_rate_bps")
            if raw_rate is not None and (
                type(raw_rate) is not int or not 0 <= raw_rate <= BPS_DENOM
            ):
                raise ValueError(
                    f"{label}.pools[{pool_id!r}].lag_metrics[{req_lag}].survival_net_rate_bps "
                    f"must be None or strict int in 0..{BPS_DENOM}"
                )
    return model_dict


def _verify_and_unwrap_lifecycle_report(
    parsed: Mapping[str, Any],
    *,
    fast_lag_blocks: int,
    slow_lag_blocks: int,
    label: str = "lifecycle_report",
) -> dict[str, Any]:
    try:
        _assert_no_floats(parsed, label)
    except TypeError as exc:
        raise ValueError(str(exc)) from exc
    _require_nested_non_authority(parsed, label)
    for flag in _RUST_ARBITER_AUTHORITY_FLAGS:
        if parsed.get(flag) is not False:
            raise ValueError(f"{label} carries unauthorized flag {flag!r}: {parsed.get(flag)!r}")
    if type(parsed.get("chain_id")) is not int or parsed["chain_id"] != _ETHEREUM_MAINNET_CHAIN_ID:
        raise ValueError(f"{label} chain_id must be {_ETHEREUM_MAINNET_CHAIN_ID}")
    recorded_sha = parsed.get("report_sha256")
    if type(recorded_sha) is not str or _SHA256_RE.fullmatch(recorded_sha) is None:
        raise ValueError(f"{label} missing valid report_sha256")
    body = {k: v for k, v in parsed.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != recorded_sha:
        raise ValueError(f"{label} report_sha256 verification failed")
    return verify_lifecycle_model_payload(
        parsed.get("lifecycle_model"),
        fast_lag_blocks=fast_lag_blocks,
        slow_lag_blocks=slow_lag_blocks,
        label=f"{label}.lifecycle_model",
    )


def resolve_verified_lifecycle_model(
    lifecycle_model: OpportunityLifecycleModel | Mapping[str, Any],
    *,
    fast_lag_blocks: int = DEFAULT_FAST_INCLUSION_LAG_BLOCKS,
    slow_lag_blocks: int = DEFAULT_SLOW_INCLUSION_LAG_BLOCKS,
) -> dict[str, Any]:
    """Verify and unwrap either a sealed lifecycle model or sealed lifecycle report mapping."""
    checked_fast = _require_strict_int(fast_lag_blocks, "fast_lag_blocks", low=1)
    checked_slow = _require_strict_int(slow_lag_blocks, "slow_lag_blocks", low=1)
    if isinstance(lifecycle_model, OpportunityLifecycleModel):
        return verify_lifecycle_model_payload(
            lifecycle_model.to_dict(),
            fast_lag_blocks=checked_fast,
            slow_lag_blocks=checked_slow,
            label="lifecycle_model",
        )
    if not isinstance(lifecycle_model, Mapping):
        raise TypeError(
            "lifecycle_model must be an OpportunityLifecycleModel or Mapping, "
            f"got {type(lifecycle_model).__name__}"
        )
    schema = lifecycle_model.get("schema")
    if schema == LIFECYCLE_MODEL_SCHEMA:
        return verify_lifecycle_model_payload(
            lifecycle_model,
            fast_lag_blocks=checked_fast,
            slow_lag_blocks=checked_slow,
            label="lifecycle_model",
        )
    if schema == LIFECYCLE_REPORT_SCHEMA:
        return _verify_and_unwrap_lifecycle_report(
            lifecycle_model,
            fast_lag_blocks=checked_fast,
            slow_lag_blocks=checked_slow,
            label="lifecycle_report",
        )
    raise ValueError(
        f"unsupported lifecycle model schema {schema!r}: expected "
        f"{LIFECYCLE_MODEL_SCHEMA!r} or {LIFECYCLE_REPORT_SCHEMA!r}"
    )


def load_and_verify_lifecycle_model_json(
    path: Path,
    *,
    fast_lag_blocks: int = DEFAULT_FAST_INCLUSION_LAG_BLOCKS,
    slow_lag_blocks: int = DEFAULT_SLOW_INCLUSION_LAG_BLOCKS,
) -> dict[str, Any]:
    """Load & verify a sealed lifecycle model or report JSON fail-closed (no symlinks, bounded)."""
    checked_fast = _require_strict_int(fast_lag_blocks, "fast_lag_blocks", low=1)
    checked_slow = _require_strict_int(slow_lag_blocks, "slow_lag_blocks", low=1)
    if not isinstance(path, Path):
        raise TypeError(f"lifecycle_model_json must be a Path, got {type(path).__name__}")
    _reject_symlink_ancestors(path, "--lifecycle-model-json")
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing or symlinked lifecycle model JSON: {path}")
    info = path.lstat()
    if info.st_size > MAX_LIFECYCLE_MODEL_BYTES:
        raise ValueError(
            f"lifecycle model JSON exceeds {MAX_LIFECYCLE_MODEL_BYTES} bytes: {path.name}"
        )

    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, open_flags)
    except OSError as exc:
        raise ValueError(f"failed to open lifecycle model JSON safely: {path}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"lifecycle model JSON must be a regular file: {path}")
        if st.st_size > MAX_LIFECYCLE_MODEL_BYTES:
            raise ValueError(
                f"lifecycle model JSON exceeds {MAX_LIFECYCLE_MODEL_BYTES} bytes: {path.name}"
            )
    except Exception:
        os.close(fd)
        raise

    with os.fdopen(fd, "rb") as handle:
        raw = handle.read(MAX_LIFECYCLE_MODEL_BYTES + 1)
    if len(raw) > MAX_LIFECYCLE_MODEL_BYTES:
        raise ValueError(
            f"lifecycle model JSON exceeds {MAX_LIFECYCLE_MODEL_BYTES} bytes: {path.name}"
        )

    parsed = _strict_json_loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("lifecycle model JSON must be a JSON object")
    try:
        _assert_no_floats(parsed, "lifecycle_model_json")
    except TypeError as exc:
        raise ValueError(str(exc)) from exc
    _require_nested_non_authority(parsed, "lifecycle_model_json")

    return resolve_verified_lifecycle_model(
        parsed,
        fast_lag_blocks=checked_fast,
        slow_lag_blocks=checked_slow,
    )


def apply_lifecycle_model_to_candidates(
    candidates: Sequence[RethBurnRouteCandidate],
    lifecycle_model: OpportunityLifecycleModel | Mapping[str, Any],
    *,
    fast_lag_blocks: int = DEFAULT_FAST_INCLUSION_LAG_BLOCKS,
    slow_lag_blocks: int = DEFAULT_SLOW_INCLUSION_LAG_BLOCKS,
    revert_share_of_miss_bps: int = DEFAULT_REVERT_SHARE_OF_MISS_BPS,
    allow_uncalibrated: bool = False,
) -> tuple[tuple[RethBurnRouteCandidate, ...], dict[str, Any]]:
    """Pure-integer lifecycle calibration over route candidates before arbitration & Rust verify.

    Calibrates every candidate whose canonical pool key exists in ``lifecycle_model["pools"]``
    via :func:`oasis_agent.fastpath.opportunity_lifecycle.apply_lifecycle_to_candidate`, using
    ``fast_lag_blocks`` for ``path_tier == "fast"`` and ``slow_lag_blocks`` for ``"slow"``.
    Uncalibrated route families (such as ``light_inventory``) are preserved unadjusted while
    explicitly tracked in ``metadata["uncalibrated_route_ids"]``.
    """
    if isinstance(candidates, str | bytes | bytearray | Mapping) or not isinstance(
        candidates, Sequence
    ):
        raise TypeError("candidates must be a sequence of RethBurnRouteCandidate")
    seen_route_ids: set[str] = set()
    for idx, cand in enumerate(candidates):
        if not isinstance(cand, RethBurnRouteCandidate):
            raise TypeError(
                f"candidates[{idx}] must be a RethBurnRouteCandidate, got {type(cand).__name__}"
            )
        if cand.route_id in seen_route_ids:
            raise ValueError(f"duplicate route_id {cand.route_id!r} in candidates")
        seen_route_ids.add(cand.route_id)

    checked_fast = _require_strict_int(fast_lag_blocks, "fast_lag_blocks", low=1)
    checked_slow = _require_strict_int(slow_lag_blocks, "slow_lag_blocks", low=1)
    checked_revert_share = _require_strict_int(
        revert_share_of_miss_bps,
        "revert_share_of_miss_bps",
        low=0,
        high=BPS_DENOM,
    )
    checked_allow_uncalibrated = _require_strict_bool(allow_uncalibrated, "allow_uncalibrated")

    verified_model = resolve_verified_lifecycle_model(
        lifecycle_model,
        fast_lag_blocks=checked_fast,
        slow_lag_blocks=checked_slow,
    )
    pools_map: Mapping[str, Any] = verified_model["pools"]

    calibrated_candidates: list[RethBurnRouteCandidate] = []
    calibrated_route_ids: list[str] = []
    uncalibrated_route_ids: list[str] = []
    route_calibrations: dict[str, dict[str, Any]] = {}

    for cand in candidates:
        pool_key = lifecycle_pool_key_for_candidate(cand)
        lag_blocks = checked_fast if cand.path_tier == "fast" else checked_slow
        profile = pools_map.get(pool_key)
        if profile is not None:
            cal_cand = apply_lifecycle_to_candidate(
                cand,
                profile,
                expected_inclusion_lag_blocks=lag_blocks,
                revert_share_of_miss_bps=checked_revert_share,
                allow_uncalibrated=checked_allow_uncalibrated,
            )
            calibrated_candidates.append(cal_cand)
            calibrated_route_ids.append(cand.route_id)
            route_calibrations[cand.route_id] = {
                "calibrated": True,
                "pool_key": pool_key,
                "path_tier": cand.path_tier,
                "lag_blocks": lag_blocks,
                "sufficient_samples": bool(profile["sufficient_samples"]),
                "scheduling_tier": profile.get("scheduling_tier"),
                "raw_win_prob_bps": cand.win_prob_bps,
                "raw_revert_prob_bps": cand.revert_prob_bps,
                "calibrated_win_prob_bps": cal_cand.win_prob_bps,
                "calibrated_revert_prob_bps": cal_cand.revert_prob_bps,
            }
        else:
            calibrated_candidates.append(cand)
            uncalibrated_route_ids.append(cand.route_id)
            route_calibrations[cand.route_id] = {
                "calibrated": False,
                "pool_key": pool_key,
                "path_tier": cand.path_tier,
                "lag_blocks": lag_blocks,
                "sufficient_samples": None,
                "scheduling_tier": None,
                "raw_win_prob_bps": cand.win_prob_bps,
                "raw_revert_prob_bps": cand.revert_prob_bps,
                "calibrated_win_prob_bps": cand.win_prob_bps,
                "calibrated_revert_prob_bps": cand.revert_prob_bps,
            }

    metadata: dict[str, Any] = {
        "model_sha256": verified_model["model_sha256"],
        "fast_lag_blocks": checked_fast,
        "slow_lag_blocks": checked_slow,
        "revert_share_of_miss_bps": checked_revert_share,
        "allow_uncalibrated": checked_allow_uncalibrated,
        "calibrated_route_ids": calibrated_route_ids,
        "uncalibrated_route_ids": uncalibrated_route_ids,
        "route_calibrations": route_calibrations,
        **_authority_flags(),
    }
    _assert_no_floats(metadata, "lifecycle_calibration")
    return tuple(calibrated_candidates), metadata


def _validate_joint_verdict_winning_quote(
    raw_wq: object,
    label: str,
    *,
    expected_eth_redeemed_wei: int | None = None,
) -> dict[str, Any]:
    """Fail-closed validation and deep copy of a slim-verdict `winning_quote` mapping."""
    if not isinstance(raw_wq, Mapping):
        raise DualEngineArbitrationMismatchError(
            f"{label} must be a mapping, got {type(raw_wq).__name__}"
        )
    keys = frozenset(raw_wq.keys())
    if keys != _JOINT_VERDICT_WINNING_QUOTE_KEYS:
        missing = sorted(_JOINT_VERDICT_WINNING_QUOTE_KEYS - keys)
        extra = sorted(keys - _JOINT_VERDICT_WINNING_QUOTE_KEYS)
        raise DualEngineArbitrationMismatchError(
            f"{label} key mismatch: missing={missing!r} extra={extra!r}"
        )

    direct_pools_quoted = raw_wq["direct_pools_quoted"]
    if type(direct_pools_quoted) is not int or direct_pools_quoted < 0:
        raise DualEngineArbitrationMismatchError(
            f"{label}.direct_pools_quoted must be a strict int >= 0, got {direct_pools_quoted!r}"
        )
    two_hop_rungs_quoted = raw_wq["two_hop_rungs_quoted"]
    if type(two_hop_rungs_quoted) is not int or two_hop_rungs_quoted < 0:
        raise DualEngineArbitrationMismatchError(
            f"{label}.two_hop_rungs_quoted must be a strict int >= 0, got {two_hop_rungs_quoted!r}"
        )

    direct_best_pool_id = raw_wq["direct_best_pool_id"]
    direct_best_eth_in_wei = raw_wq["direct_best_eth_in_wei"]
    if direct_pools_quoted == 0:
        if direct_best_pool_id is not None or direct_best_eth_in_wei is not None:
            raise DualEngineArbitrationMismatchError(
                f"{label} direct_best_* must be None when direct_pools_quoted == 0"
            )
    else:
        if (
            type(direct_best_pool_id) is not str
            or _HEX32_LOWER_RE.fullmatch(direct_best_pool_id) is None
        ):
            raise DualEngineArbitrationMismatchError(
                f"{label}.direct_best_pool_id must be a lowercase 32-byte hex string, "
                f"got {direct_best_pool_id!r}"
            )
        if type(direct_best_eth_in_wei) is not int or direct_best_eth_in_wei <= 0:
            raise DualEngineArbitrationMismatchError(
                f"{label}.direct_best_eth_in_wei must be a strict int > 0, "
                f"got {direct_best_eth_in_wei!r}"
            )

    two_hop_probe_eth_in_wei = raw_wq["two_hop_probe_eth_in_wei"]
    two_hop_probe_wsteth_wei = raw_wq["two_hop_probe_wsteth_wei"]
    if two_hop_probe_eth_in_wei is None and two_hop_probe_wsteth_wei is None:
        pass
    elif two_hop_probe_eth_in_wei is not None and two_hop_probe_wsteth_wei is not None:
        if two_hop_rungs_quoted <= 0:
            raise DualEngineArbitrationMismatchError(
                f"{label}.two_hop_rungs_quoted must be >= 1 when two_hop probe is populated"
            )
        if type(two_hop_probe_eth_in_wei) is not int or two_hop_probe_eth_in_wei <= 0:
            raise DualEngineArbitrationMismatchError(
                f"{label}.two_hop_probe_eth_in_wei must be a strict int > 0, "
                f"got {two_hop_probe_eth_in_wei!r}"
            )
        if type(two_hop_probe_wsteth_wei) is not int or two_hop_probe_wsteth_wei <= 0:
            raise DualEngineArbitrationMismatchError(
                f"{label}.two_hop_probe_wsteth_wei must be a strict int > 0, "
                f"got {two_hop_probe_wsteth_wei!r}"
            )
    else:
        raise DualEngineArbitrationMismatchError(
            f"{label} two_hop_probe_eth_in_wei and two_hop_probe_wsteth_wei must both be set "
            "or both be None"
        )

    eth_redeemed_wei = raw_wq["eth_redeemed_wei"]
    if type(eth_redeemed_wei) is not int or eth_redeemed_wei < 0:
        raise DualEngineArbitrationMismatchError(
            f"{label}.eth_redeemed_wei must be a strict int >= 0, got {eth_redeemed_wei!r}"
        )
    if expected_eth_redeemed_wei is not None and eth_redeemed_wei != expected_eth_redeemed_wei:
        raise DualEngineArbitrationMismatchError(
            f"{label}.eth_redeemed_wei mismatch: "
            f"python={expected_eth_redeemed_wei} rust={eth_redeemed_wei}"
        )

    return {
        "direct_best_pool_id": direct_best_pool_id,
        "direct_best_eth_in_wei": direct_best_eth_in_wei,
        "direct_pools_quoted": direct_pools_quoted,
        "two_hop_probe_eth_in_wei": two_hop_probe_eth_in_wei,
        "two_hop_probe_wsteth_wei": two_hop_probe_wsteth_wei,
        "two_hop_rungs_quoted": two_hop_rungs_quoted,
        "eth_redeemed_wei": eth_redeemed_wei,
    }


def _validate_joint_verdict_crossovers(raw_crossovers: object, label: str) -> list[dict[str, Any]]:
    """Fail-closed validation and deep copy of a slim-verdict `crossovers` list."""
    if type(raw_crossovers) is not list:
        raise DualEngineArbitrationMismatchError(
            f"{label} must be a list, got {type(raw_crossovers).__name__}"
        )
    validated: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for idx, entry in enumerate(raw_crossovers):
        item_label = f"{label}[{idx}]"
        if not isinstance(entry, Mapping):
            raise DualEngineArbitrationMismatchError(
                f"{item_label} must be a mapping, got {type(entry).__name__}"
            )
        keys = frozenset(entry.keys())
        if keys != _JOINT_VERDICT_CROSSOVER_KEYS:
            missing = sorted(_JOINT_VERDICT_CROSSOVER_KEYS - keys)
            extra = sorted(keys - _JOINT_VERDICT_CROSSOVER_KEYS)
            raise DualEngineArbitrationMismatchError(
                f"{item_label} key mismatch: missing={missing!r} extra={extra!r}"
            )
        family_a = entry["family_a"]
        family_b = entry["family_b"]
        if (
            type(family_a) is not str
            or family_a not in _ROUTE_FAMILY_SET
            or type(family_b) is not str
            or family_b not in _ROUTE_FAMILY_SET
            or family_a == family_b
        ):
            raise DualEngineArbitrationMismatchError(
                f"{item_label} has invalid family pair: ({family_a!r}, {family_b!r})"
            )
        pair = (family_a, family_b)
        if pair in seen_pairs:
            raise DualEngineArbitrationMismatchError(
                f"{item_label} contains duplicate family pair: {pair!r}"
            )
        seen_pairs.add(pair)

        raw_cb = entry["crossover_base_fee_wei"]
        cb_out: dict[str, int] | None
        if raw_cb is None:
            cb_out = None
        else:
            if not isinstance(raw_cb, Mapping):
                raise DualEngineArbitrationMismatchError(
                    f"{item_label}.crossover_base_fee_wei must be None or a mapping, "
                    f"got {type(raw_cb).__name__}"
                )
            cb_keys = frozenset(raw_cb.keys())
            if cb_keys != _RATIONAL_KEYS:
                raise DualEngineArbitrationMismatchError(
                    f"{item_label}.crossover_base_fee_wei keys must be {sorted(_RATIONAL_KEYS)}, "
                    f"got {sorted(cb_keys)}"
                )
            num = raw_cb["numerator"]
            den = raw_cb["denominator"]
            if type(num) is not int or type(den) is not int or den <= 0:
                raise DualEngineArbitrationMismatchError(
                    f"{item_label}.crossover_base_fee_wei must have strict int numerator and "
                    f"strict int denominator > 0, got numerator={num!r}, denominator={den!r}"
                )
            cb_out = {"numerator": num, "denominator": den}
        validated.append(
            {
                "family_a": family_a,
                "family_b": family_b,
                "crossover_base_fee_wei": cb_out,
            }
        )
    return validated


def _validate_rust_consensus_check(
    rust_consensus_check: Mapping[str, Any],
    expected_decision_sha256: str,
) -> dict[str, Any]:
    """Fail-closed validation of a dual-engine Rust consensus provenance dict."""
    if not isinstance(rust_consensus_check, Mapping):
        raise DualEngineArbitrationMismatchError(
            f"rust_consensus_check must be a mapping, got {type(rust_consensus_check).__name__}"
        )
    try:
        _assert_no_floats(rust_consensus_check, "rust_consensus_check")
    except TypeError as exc:
        raise DualEngineArbitrationMismatchError(
            f"rust_consensus_check violated pure-integer invariant: {exc}"
        ) from exc

    engine_schema = rust_consensus_check.get("engine_schema")
    if engine_schema == RUST_ARBITER_ENGINE_SCHEMA:
        expected_keys = _RUST_CONSENSUS_KEYS
    elif engine_schema == RUST_JOINT_VERDICT_ENGINE_SCHEMA:
        expected_keys = _RUST_JOINT_VERDICT_CONSENSUS_KEYS
    else:
        raise DualEngineArbitrationMismatchError(
            "rust_consensus_check.engine_schema must be "
            f"{RUST_ARBITER_ENGINE_SCHEMA!r} or {RUST_JOINT_VERDICT_ENGINE_SCHEMA!r}, "
            f"got {engine_schema!r}"
        )

    keys = frozenset(rust_consensus_check.keys())
    if keys != expected_keys:
        missing = sorted(expected_keys - keys)
        extra = sorted(keys - expected_keys)
        raise DualEngineArbitrationMismatchError(
            f"rust_consensus_check key mismatch: missing={missing!r} extra={extra!r}"
        )

    if rust_consensus_check.get("verified") is not True:
        raise DualEngineArbitrationMismatchError(
            "rust_consensus_check.verified must be True, "
            f"got {rust_consensus_check.get('verified')!r}"
        )

    py_sha = rust_consensus_check.get("python_decision_sha256")
    if type(py_sha) is not str or _SHA256_RE.fullmatch(py_sha) is None:
        raise DualEngineArbitrationMismatchError(
            f"rust_consensus_check.python_decision_sha256 is invalid: {py_sha!r}"
        )
    if py_sha != expected_decision_sha256:
        raise DualEngineArbitrationMismatchError(
            "rust_consensus_check.python_decision_sha256 does not match decision_sha256: "
            f"expected={expected_decision_sha256} got={py_sha}"
        )

    rust_sha = rust_consensus_check.get("rust_decision_sha256")
    if type(rust_sha) is not str or _SHA256_RE.fullmatch(rust_sha) is None:
        raise DualEngineArbitrationMismatchError(
            f"rust_consensus_check.rust_decision_sha256 is invalid: {rust_sha!r}"
        )
    if rust_sha != expected_decision_sha256:
        raise DualEngineArbitrationMismatchError(
            "rust_consensus_check.rust_decision_sha256 does not match decision_sha256: "
            f"expected={expected_decision_sha256} got={rust_sha}"
        )

    _verify_rust_authority_flags(rust_consensus_check, "rust_consensus_check")
    try:
        _require_nested_non_authority(rust_consensus_check, "rust_consensus_check")
    except ValueError as exc:
        raise DualEngineArbitrationMismatchError(str(exc)) from exc

    if engine_schema == RUST_ARBITER_ENGINE_SCHEMA:
        rust_us = rust_consensus_check.get("rust_arbiter_us")
        if type(rust_us) is not int or rust_us < 0:
            raise DualEngineArbitrationMismatchError(
                "rust_consensus_check.rust_arbiter_us must be a strict non-negative int, "
                f"got {rust_us!r} ({type(rust_us).__name__})"
            )
        return {
            "verified": True,
            "engine_schema": RUST_ARBITER_ENGINE_SCHEMA,
            "python_decision_sha256": py_sha,
            "rust_decision_sha256": rust_sha,
            "rust_arbiter_us": rust_us,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }

    rust_verdict_us = rust_consensus_check.get("rust_verdict_us")
    if type(rust_verdict_us) is not int or rust_verdict_us < 0:
        raise DualEngineArbitrationMismatchError(
            "rust_consensus_check.rust_verdict_us must be a strict non-negative int, "
            f"got {rust_verdict_us!r} ({type(rust_verdict_us).__name__})"
        )
    winning_quote = _validate_joint_verdict_winning_quote(
        rust_consensus_check.get("winning_quote"),
        "rust_consensus_check.winning_quote",
    )
    crossovers = _validate_joint_verdict_crossovers(
        rust_consensus_check.get("crossovers"),
        "rust_consensus_check.crossovers",
    )
    return {
        "verified": True,
        "engine_schema": RUST_JOINT_VERDICT_ENGINE_SCHEMA,
        "python_decision_sha256": py_sha,
        "rust_decision_sha256": rust_sha,
        "rust_verdict_us": rust_verdict_us,
        "winning_quote": winning_quote,
        "crossovers": crossovers,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def verify_decision_with_rust_arbiter(
    decision: RethBurnArbitrationDecision,
    candidates: Sequence[RethBurnRouteCandidate],
    bridge: RustArbiterBridge,
    *,
    inventory_reth_wei: int | None = None,
    min_net_profit_wei: int | None = None,
    max_bribe_share_bps: int | None = None,
) -> dict[str, Any]:
    """Verify a sealed Python arbiter decision bit-for-bit against compiled Rust ``reth_arbiter``.

    Fail-closed dual-engine consensus gate:
    1. Validates the Python ``decision`` seal and pure-integer inputs BEFORE calling FFI.
    2. Invokes ``bridge.arbitrate_reth_burn(...)`` and measures ``rust_arbiter_us`` in strict
       integer microseconds via ``time.perf_counter_ns() // 1000``.
    3. Enforces exact ``oasis.rust-reth-arbiter-eval.v1`` schema, locked non-authority flags, and
       bit-for-bit equality of ``selected_route_id``, ``selected_route_family``,
       ``selected_ev_floor_wei``, ``selected_max_bid_capacity_wei``, and ``decision_sha256``.
    4. Raises :class:`DualEngineArbitrationMismatchError` if even a single wei or hash bit
       diverges, ensuring no PBS envelope is built or ledger epoch locked on disagreement.
    """
    if not isinstance(decision, RethBurnArbitrationDecision):
        raise TypeError(
            f"decision must be a RethBurnArbitrationDecision, got {type(decision).__name__}"
        )
    if isinstance(candidates, str | bytes | bytearray | Mapping) or not isinstance(
        candidates, Sequence
    ):
        raise TypeError("candidates must be a sequence of RethBurnRouteCandidate")
    for idx, cand in enumerate(candidates):
        if not isinstance(cand, RethBurnRouteCandidate):
            raise TypeError(
                f"candidates[{idx}] must be a RethBurnRouteCandidate, got {type(cand).__name__}"
            )
    if not callable(getattr(bridge, "arbitrate_reth_burn", None)):
        raise TypeError(
            f"bridge must expose callable arbitrate_reth_burn(request), got {type(bridge).__name__}"
        )

    inv_reth = (
        decision.inventory_reth_wei
        if inventory_reth_wei is None
        else _require_strict_int(inventory_reth_wei, "inventory_reth_wei", low=0)
    )
    min_profit = (
        decision.min_net_profit_wei
        if min_net_profit_wei is None
        else _require_strict_int(min_net_profit_wei, "min_net_profit_wei", low=0)
    )
    max_share_bps = (
        decision.max_bribe_share_bps
        if max_bribe_share_bps is None
        else _require_strict_int(
            max_bribe_share_bps,
            "max_bribe_share_bps",
            low=0,
            high=BPS_DENOM,
        )
    )

    decision_dict = decision.to_dict()
    _assert_no_floats(decision_dict, "decision")
    if not verify_decision_seal(decision_dict):
        raise ValueError("decision seal verification failed: tampered or invalid decision_sha256")

    request_payload: dict[str, Any] = {
        "block_number": decision.block_number,
        "block_hash": decision.block_hash,
        "collateral_epoch_id": decision.collateral_epoch_id,
        "reth_burn_wei": decision.reth_burn_wei,
        "exchange_rate_wad": decision.exchange_rate_wad,
        "base_fee_wei": decision.base_fee_wei,
        "inventory_reth_wei": inv_reth,
        "min_net_profit_wei": min_profit,
        "max_bribe_share_bps": max_share_bps,
        "candidates": [_candidate_to_rust_request(cand) for cand in candidates],
    }

    t0_ns = time.perf_counter_ns()
    rust_resp = bridge.arbitrate_reth_burn(request_payload)
    elapsed_ns = time.perf_counter_ns() - t0_ns
    rust_arbiter_us = 0 if elapsed_ns <= 0 else elapsed_ns // 1000

    if not isinstance(rust_resp, Mapping):
        raise DualEngineArbitrationMismatchError(
            f"Rust arbiter returned non-mapping response: {type(rust_resp).__name__}"
        )
    try:
        _assert_no_floats(rust_resp, "rust_resp")
    except TypeError as exc:
        raise DualEngineArbitrationMismatchError(
            f"Rust arbiter response violated pure-integer invariant: {exc}"
        ) from exc

    if rust_resp.get("schema") != RUST_ARBITER_ENGINE_SCHEMA:
        raise DualEngineArbitrationMismatchError(
            f"Rust arbiter schema mismatch: expected {RUST_ARBITER_ENGINE_SCHEMA!r}, "
            f"got {rust_resp.get('schema')!r}"
        )
    _verify_rust_authority_flags(rust_resp, "rust_resp")

    rust_decision = rust_resp.get("decision")
    if not isinstance(rust_decision, Mapping):
        raise DualEngineArbitrationMismatchError(
            f"Rust arbiter response missing decision mapping: got {type(rust_decision).__name__}"
        )
    if rust_decision.get("schema") != decision.schema:
        raise DualEngineArbitrationMismatchError(
            f"Rust arbiter decision schema mismatch: expected {decision.schema!r}, "
            f"got {rust_decision.get('schema')!r}"
        )
    _verify_rust_authority_flags(rust_decision, "rust_resp.decision")

    rust_has_eligible = rust_decision.get("has_eligible_route")
    if type(rust_has_eligible) is not bool or rust_has_eligible is not decision.has_eligible_route:
        raise DualEngineArbitrationMismatchError(
            "dual-engine has_eligible_route mismatch: "
            f"python={decision.has_eligible_route!r} rust={rust_has_eligible!r}"
        )

    py_route_id = None if decision.selected is None else decision.selected.candidate.route_id
    py_route_family = (
        None if decision.selected is None else decision.selected.candidate.route_family
    )
    py_ev_floor_wei = None if decision.selected is None else decision.selected.ev_floor_wei
    py_max_bid_capacity_wei = (
        None if decision.selected is None else decision.selected.max_bid_capacity_wei
    )

    rust_route_id = rust_decision.get("selected_route_id")
    if type(rust_route_id) is not type(py_route_id) or rust_route_id != py_route_id:
        raise DualEngineArbitrationMismatchError(
            f"dual-engine selected_route_id mismatch: python={py_route_id!r} rust={rust_route_id!r}"
        )

    rust_route_family = rust_decision.get("selected_route_family")
    if type(rust_route_family) is not type(py_route_family) or rust_route_family != py_route_family:
        raise DualEngineArbitrationMismatchError(
            "dual-engine selected_route_family mismatch: "
            f"python={py_route_family!r} rust={rust_route_family!r}"
        )

    rust_selected = rust_decision.get("selected")
    if decision.selected is None:
        if rust_selected is not None:
            raise DualEngineArbitrationMismatchError(
                f"dual-engine selected mismatch: python=None rust={rust_selected!r}"
            )
    else:
        if not isinstance(rust_selected, Mapping):
            raise DualEngineArbitrationMismatchError(
                "dual-engine selected must be a mapping when eligible, "
                f"got {type(rust_selected).__name__}"
            )
        if rust_selected.get("route_id") != py_route_id:
            raise DualEngineArbitrationMismatchError(
                "dual-engine selected.route_id mismatch: "
                f"python={py_route_id!r} rust={rust_selected.get('route_id')!r}"
            )
        if rust_selected.get("route_family") != py_route_family:
            raise DualEngineArbitrationMismatchError(
                "dual-engine selected.route_family mismatch: "
                f"python={py_route_family!r} rust={rust_selected.get('route_family')!r}"
            )
        rust_ev_floor = rust_selected.get("ev_floor_wei")
        if type(rust_ev_floor) is not int or rust_ev_floor != py_ev_floor_wei:
            raise DualEngineArbitrationMismatchError(
                "dual-engine selected_ev_floor_wei mismatch: "
                f"python={py_ev_floor_wei!r} rust={rust_ev_floor!r}"
            )
        rust_max_bid = rust_selected.get("max_bid_capacity_wei")
        if type(rust_max_bid) is not int or rust_max_bid != py_max_bid_capacity_wei:
            raise DualEngineArbitrationMismatchError(
                "dual-engine selected_max_bid_capacity_wei mismatch: "
                f"python={py_max_bid_capacity_wei!r} rust={rust_max_bid!r}"
            )

    rust_decision_sha256 = rust_decision.get("decision_sha256")
    if type(rust_decision_sha256) is not str or _SHA256_RE.fullmatch(rust_decision_sha256) is None:
        raise DualEngineArbitrationMismatchError(
            f"Rust arbiter returned invalid decision_sha256: {rust_decision_sha256!r}"
        )
    if rust_decision_sha256 != decision.decision_sha256:
        raise DualEngineArbitrationMismatchError(
            "dual-engine decision_sha256 mismatch: "
            f"python={decision.decision_sha256} rust={rust_decision_sha256}"
        )
    if not verify_decision_seal(rust_decision):
        raise DualEngineArbitrationMismatchError(
            "Rust arbiter decision failed verify_decision_seal integrity check"
        )

    return {
        "verified": True,
        "engine_schema": RUST_ARBITER_ENGINE_SCHEMA,
        "python_decision_sha256": decision.decision_sha256,
        "rust_decision_sha256": rust_decision_sha256,
        "rust_arbiter_us": rust_arbiter_us,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def verify_decision_with_rust_joint_verdict(
    decision: RethBurnArbitrationDecision,
    *,
    joint_block_request: Mapping[str, Any],
    rust_bridge: RustJointVerdictBridge,
) -> dict[str, Any]:
    """Verify a sealed Python arbiter decision against compiled Rust full-block slim verdict.

    Fail-closed sub-100us dual-engine consensus gate:
    1. Validates the Python ``decision`` seal and pure-integer request inputs BEFORE calling FFI.
    2. Invokes ``rust_bridge.evaluate_reth_joint_block_verdict(joint_block_request)`` and records
       ``rust_verdict_us`` in strict integer microseconds via ``max(0, (t1 - t0) // 1000)``.
    3. Strictly validates ``oasis.rust-reth-joint-block-verdict.v1`` schema, all 4 locked
       non-authority flags (top-level and nested), zero floats, header binding
       (``chain_id``, ``block_number``, ``base_fee_wei``, ``probe_size_reth_wei``), bit-for-bit
       ``decision_sha256`` equality, exact ``has_winner`` and all 11 ``winner`` fields, and
       validated ``winning_quote`` / ``crossovers`` provenance.
    4. Raises :class:`DualEngineArbitrationMismatchError` on ANY mismatch before any PBS
       envelope is built or :class:`AntiSelfBidLedger` is mutated.
    """
    if not isinstance(decision, RethBurnArbitrationDecision):
        raise TypeError(
            f"decision must be a RethBurnArbitrationDecision, got {type(decision).__name__}"
        )
    if not isinstance(joint_block_request, Mapping):
        raise TypeError(
            f"joint_block_request must be a mapping, got {type(joint_block_request).__name__}"
        )
    _assert_no_floats(joint_block_request, "joint_block_request")
    if not callable(getattr(rust_bridge, "evaluate_reth_joint_block_verdict", None)):
        raise TypeError(
            "rust_bridge must expose callable evaluate_reth_joint_block_verdict(request), "
            f"got {type(rust_bridge).__name__}"
        )

    decision_dict = decision.to_dict()
    _assert_no_floats(decision_dict, "decision")
    if not verify_decision_seal(decision_dict):
        raise ValueError("decision seal verification failed: tampered or invalid decision_sha256")

    t0_ns = time.perf_counter_ns()
    rust_verdict = rust_bridge.evaluate_reth_joint_block_verdict(joint_block_request)
    t1_ns = time.perf_counter_ns()
    rust_verdict_us = max(0, (t1_ns - t0_ns) // 1000)

    if not isinstance(rust_verdict, Mapping):
        raise DualEngineArbitrationMismatchError(
            f"Rust joint verdict returned non-mapping response: {type(rust_verdict).__name__}"
        )
    try:
        _assert_no_floats(rust_verdict, "rust_verdict")
    except TypeError as exc:
        raise DualEngineArbitrationMismatchError(
            f"Rust joint verdict violated pure-integer invariant: {exc}"
        ) from exc

    if rust_verdict.get("schema") != RUST_JOINT_VERDICT_ENGINE_SCHEMA:
        raise DualEngineArbitrationMismatchError(
            f"Rust joint verdict schema mismatch: expected {RUST_JOINT_VERDICT_ENGINE_SCHEMA!r}, "
            f"got {rust_verdict.get('schema')!r}"
        )
    _verify_rust_authority_flags(rust_verdict, "rust_verdict")
    try:
        _require_nested_non_authority(rust_verdict, "rust_verdict")
    except ValueError as exc:
        raise DualEngineArbitrationMismatchError(str(exc)) from exc

    for header_field, expected_val in (
        ("chain_id", _ETHEREUM_MAINNET_CHAIN_ID),
        ("block_number", decision.block_number),
        ("base_fee_wei", decision.base_fee_wei),
        ("probe_size_reth_wei", decision.reth_burn_wei),
    ):
        actual_val = rust_verdict.get(header_field)
        if type(actual_val) is not int or actual_val != expected_val:
            raise DualEngineArbitrationMismatchError(
                f"dual-engine joint-verdict {header_field} mismatch: "
                f"python={expected_val!r} rust={actual_val!r}"
            )

    rust_decision_sha256 = rust_verdict.get("decision_sha256")
    if type(rust_decision_sha256) is not str or _SHA256_RE.fullmatch(rust_decision_sha256) is None:
        raise DualEngineArbitrationMismatchError(
            f"Rust joint verdict returned invalid decision_sha256: {rust_decision_sha256!r}"
        )
    if rust_decision_sha256 != decision.decision_sha256:
        raise DualEngineArbitrationMismatchError(
            "dual-engine joint-verdict decision_sha256 mismatch: "
            f"python={decision.decision_sha256} rust={rust_decision_sha256}"
        )

    rust_has_winner = rust_verdict.get("has_winner")
    if type(rust_has_winner) is not bool or rust_has_winner is not decision.has_eligible_route:
        raise DualEngineArbitrationMismatchError(
            "dual-engine joint-verdict has_winner mismatch: "
            f"python={decision.has_eligible_route!r} rust={rust_has_winner!r}"
        )

    rust_winner = rust_verdict.get("winner")
    if decision.selected is None:
        if rust_winner is not None:
            raise DualEngineArbitrationMismatchError(
                f"dual-engine joint-verdict winner mismatch: python=None rust={rust_winner!r}"
            )
    else:
        if not isinstance(rust_winner, Mapping):
            raise DualEngineArbitrationMismatchError(
                "dual-engine joint-verdict winner must be a mapping when has_winner is True, "
                f"got {type(rust_winner).__name__}"
            )
        winner_keys = frozenset(rust_winner.keys())
        missing_winner = sorted(_JOINT_VERDICT_WINNER_REQUIRED_KEYS - winner_keys)
        extra_winner = sorted(winner_keys - _JOINT_VERDICT_WINNER_ALLOWED_KEYS)
        if missing_winner or extra_winner:
            raise DualEngineArbitrationMismatchError(
                "dual-engine joint-verdict winner key mismatch: "
                f"missing={missing_winner!r} extra={extra_winner!r}"
            )
        if (
            "lifecycle_calibrated" in rust_winner
            and type(rust_winner["lifecycle_calibrated"]) is not bool
        ):
            raise DualEngineArbitrationMismatchError(
                "dual-engine joint-verdict winner.lifecycle_calibrated must be a strict bool, "
                f"got {rust_winner['lifecycle_calibrated']!r}"
            )
        py_sel = decision.selected
        expected_winner_fields: tuple[tuple[str, type[Any], Any], ...] = (
            ("route_family", str, py_sel.candidate.route_family),
            ("route_id", str, py_sel.candidate.route_id),
            ("venue", str, py_sel.candidate.venue),
            ("path_tier", str, py_sel.candidate.path_tier),
            ("gross_profit_wei", int, py_sel.gross_spread_wei),
            ("gas_cost_wei", int, py_sel.gas_cost_wei),
            ("expected_net_profit_wei", int, py_sel.ev_floor_wei),
            ("max_bid_capacity_wei", int, py_sel.max_bid_capacity_wei),
            ("policy_max_bribe_wei", int, py_sel.policy_max_bribe_wei),
            ("estimated_gas", int, py_sel.candidate.gas_used),
            ("is_eligible", bool, py_sel.eligible),
        )
        for field_name, expected_type, py_value in expected_winner_fields:
            rust_value = rust_winner.get(field_name)
            if type(rust_value) is not expected_type or rust_value != py_value:
                raise DualEngineArbitrationMismatchError(
                    f"dual-engine joint-verdict winner.{field_name} mismatch: "
                    f"python={py_value!r} rust={rust_value!r}"
                )
        if rust_winner["is_eligible"] is not True:
            raise DualEngineArbitrationMismatchError(
                "dual-engine joint-verdict winner.is_eligible must be True when has_winner is True"
            )

    winning_quote = _validate_joint_verdict_winning_quote(
        rust_verdict.get("winning_quote"),
        "rust_verdict.winning_quote",
        expected_eth_redeemed_wei=decision.eth_redeemed_wei,
    )
    crossovers = _validate_joint_verdict_crossovers(
        rust_verdict.get("crossovers"),
        "rust_verdict.crossovers",
    )

    return {
        "verified": True,
        "engine_schema": RUST_JOINT_VERDICT_ENGINE_SCHEMA,
        "python_decision_sha256": decision.decision_sha256,
        "rust_decision_sha256": rust_decision_sha256,
        "rust_verdict_us": rust_verdict_us,
        "winning_quote": winning_quote,
        "crossovers": crossovers,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def map_route_to_pbs_executor_mode(route_family: str, venue: str) -> PbsExecutorMode:
    """Map a canonical arbiter ``(route_family, venue)`` pair to a PBS ``PbsExecutorMode``.

    Mapping rules (strictly fail-closed on any unknown family or venue):
    - ``direct_single`` + ``ekubo_*`` -> ``"atomic_ekubo"``
    - ``direct_single`` + ``univ4_*`` -> ``"atomic_univ4"``
    - ``direct_split`` -> ``"atomic_tri_split"`` if ``"tri"`` in venue (or all 3 venues present),
      ``"atomic_split_univ4_univ3"`` if UniV4+UniV3 without Ekubo, or
      ``"atomic_split_ekubo_univ4"`` for Ekubo+UniV4 / canonical multi-venue split
    - ``wsteth_two_hop`` -> ``"atomic_wsteth_two_hop"``
    - ``light_inventory`` -> ``"inventory"``
    """
    family = _require_nonempty_str(route_family, "route_family")
    clean_venue = _require_nonempty_str(venue, "venue")
    venue_lower = clean_venue.lower()

    mode: str
    if family == "direct_single":
        if venue_lower.startswith("ekubo_") and len(venue_lower) > len("ekubo_"):
            mode = "atomic_ekubo"
        elif venue_lower.startswith("univ4_") and len(venue_lower) > len("univ4_"):
            mode = "atomic_univ4"
        else:
            raise ValueError(
                f"unsupported venue {clean_venue!r} for route_family 'direct_single'; "
                "expected 'ekubo_*' or 'univ4_*'"
            )
    elif family == "direct_split":
        has_ekubo = "ekubo" in venue_lower
        has_univ4 = "univ4" in venue_lower
        has_univ3 = "univ3" in venue_lower
        if "tri" in venue_lower or (has_ekubo and has_univ4 and has_univ3):
            mode = "atomic_tri_split"
        elif has_univ4 and has_univ3 and not has_ekubo:
            mode = "atomic_split_univ4_univ3"
        elif (has_ekubo and has_univ4) or venue_lower in {
            "direct_split",
            "direct_split:multi_venue",
        }:
            mode = "atomic_split_ekubo_univ4"
        else:
            raise ValueError(f"unsupported venue {clean_venue!r} for route_family 'direct_split'")
    elif family == "wsteth_two_hop":
        if "wsteth" in venue_lower or "two_hop" in venue_lower:
            mode = "atomic_wsteth_two_hop"
        else:
            raise ValueError(f"unsupported venue {clean_venue!r} for route_family 'wsteth_two_hop'")
    elif family == "light_inventory":
        if (
            venue_lower == "light_inventory"
            or venue_lower.startswith("light_inventory:")
            or venue_lower == "inventory"
        ):
            mode = "inventory"
        else:
            raise ValueError(
                f"unsupported venue {clean_venue!r} for route_family 'light_inventory'"
            )
    else:
        raise ValueError(f"unsupported route_family: {family!r}")

    if mode not in ALLOWED_EXECUTOR_MODES:
        raise ValueError(f"resolved executor mode {mode!r} is not in ALLOWED_EXECUTOR_MODES")
    return cast(PbsExecutorMode, mode)


@dataclass(frozen=True, slots=True)
class ArbiterPbsSelection:
    """Sealed, redacted dynamic arbiter -> PBS shadow envelope selection and ledger lock result."""

    schema: str
    admitted: bool
    ledger_locked: bool
    rejection_reasons: tuple[str, ...]
    block_number: int
    block_hash: str
    target_block: int | None
    collateral_epoch_id: str
    decision_sha256: str
    selected_route_id: str | None
    selected_route_family: RouteFamily | None
    selected_venue: str | None
    selected_pool_ids: tuple[str, ...]
    executor_mode: PbsExecutorMode | None
    next_base_fee_wei: int
    current_timestamp_s: int
    expected_bribe_wei: int | None
    expected_gross_wei: int | None
    max_fee_per_gas_wei: int | None
    max_priority_fee_per_gas_wei: int | None
    gas_limit: int | None
    builder_targets: tuple[str, ...]
    ev_exact: Fraction | None
    ev_floor_wei: int | None
    validation_verdict: BundleValidationVerdict | None
    ledger_admission: AntiSelfBidAdmission | None
    eth_call_bundle: dict[str, Any] | None
    mev_sim_bundle: dict[str, Any] | None
    selection_sha256: str
    raw_signed_tx_redacted: Literal[True] = True
    shadow_only: Literal[True] = True
    execution_eligible: Literal[False] = False
    release_permitted: Literal[False] = False
    promotion_evaluated: Literal[False] = False
    counts_toward_direct_5bps_gate: Literal[False] = False
    rust_consensus: dict[str, Any] | None = None

    def _unsigned_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "schema": self.schema,
            "admitted": self.admitted,
            "ledger_locked": self.ledger_locked,
            "rejection_reasons": list(self.rejection_reasons),
            "block_number": self.block_number,
            "block_hash": self.block_hash,
            "target_block": self.target_block,
            "collateral_epoch_id": self.collateral_epoch_id,
            "decision_sha256": self.decision_sha256,
            "selected_route_id": self.selected_route_id,
            "selected_route_family": self.selected_route_family,
            "selected_venue": self.selected_venue,
            "selected_pool_ids": list(self.selected_pool_ids),
            "executor_mode": self.executor_mode,
            "next_base_fee_wei": self.next_base_fee_wei,
            "current_timestamp_s": self.current_timestamp_s,
            "expected_bribe_wei": self.expected_bribe_wei,
            "expected_gross_wei": self.expected_gross_wei,
            "max_fee_per_gas_wei": self.max_fee_per_gas_wei,
            "max_priority_fee_per_gas_wei": self.max_priority_fee_per_gas_wei,
            "gas_limit": self.gas_limit,
            "builder_targets": list(self.builder_targets),
            "ev_exact": None if self.ev_exact is None else _fraction_to_dict(self.ev_exact),
            "ev_floor_wei": self.ev_floor_wei,
            "validation_verdict": _serialize_validation_verdict(self.validation_verdict),
            "ledger_admission": (
                None if self.ledger_admission is None else self.ledger_admission.to_dict()
            ),
            "eth_call_bundle": self.eth_call_bundle,
            "mev_sim_bundle": self.mev_sim_bundle,
            "raw_signed_tx_redacted": self.raw_signed_tx_redacted,
            **_authority_flags(),
        }
        if self.rust_consensus is not None:
            body["rust_consensus"] = copy.deepcopy(self.rust_consensus)
        return body

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_body(), "selection_sha256": self.selection_sha256}


@dataclass(frozen=True, slots=True)
class CompetingRouteBlockCheck:
    """Fail-closed proof that a competing route on a locked epoch was rejected by the ledger."""

    schema: str
    blocked: Literal[True]
    admitted: Literal[False]
    action: Literal["rejected"]
    reason: Literal["submission_in_flight_locked"]
    submitted_locked: Literal[True]
    block_number: int
    collateral_epoch_id: str
    incumbent_route_id: str
    incumbent_route_family: RouteFamily
    competing_route_id: str
    competing_route_family: RouteFamily
    competing_executor_mode: PbsExecutorMode
    competing_decision_sha256: str
    shadow_only: Literal[True] = True
    execution_eligible: Literal[False] = False
    release_permitted: Literal[False] = False
    promotion_evaluated: Literal[False] = False
    counts_toward_direct_5bps_gate: Literal[False] = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "blocked": self.blocked,
            "admitted": self.admitted,
            "action": self.action,
            "reason": self.reason,
            "submitted_locked": self.submitted_locked,
            "block_number": self.block_number,
            "collateral_epoch_id": self.collateral_epoch_id,
            "incumbent_route_id": self.incumbent_route_id,
            "incumbent_route_family": self.incumbent_route_family,
            "competing_route_id": self.competing_route_id,
            "competing_route_family": self.competing_route_family,
            "competing_executor_mode": self.competing_executor_mode,
            "competing_decision_sha256": self.competing_decision_sha256,
            **_authority_flags(),
        }


def _seal_selection(
    *,
    admitted: bool,
    ledger_locked: bool,
    rejection_reasons: tuple[str, ...],
    decision: RethBurnArbitrationDecision,
    target_block: int | None,
    selected_route_id: str | None,
    selected_route_family: RouteFamily | None,
    selected_venue: str | None,
    selected_pool_ids: tuple[str, ...],
    executor_mode: PbsExecutorMode | None,
    next_base_fee_wei: int,
    current_timestamp_s: int,
    envelope: PbsBundleEnvelope | None,
    ev_exact: Fraction | None,
    ev_floor_wei: int | None,
    validation_verdict: BundleValidationVerdict | None,
    ledger_admission: AntiSelfBidAdmission | None,
    eth_call_bundle: dict[str, Any] | None,
    mev_sim_bundle: dict[str, Any] | None,
    rust_consensus: dict[str, Any] | None = None,
) -> ArbiterPbsSelection:
    consensus_copy = None if rust_consensus is None else copy.deepcopy(rust_consensus)
    unsigned_body: dict[str, Any] = {
        "schema": SELECTION_SCHEMA,
        "admitted": admitted,
        "ledger_locked": ledger_locked,
        "rejection_reasons": list(rejection_reasons),
        "block_number": decision.block_number,
        "block_hash": decision.block_hash,
        "target_block": target_block,
        "collateral_epoch_id": decision.collateral_epoch_id,
        "decision_sha256": decision.decision_sha256,
        "selected_route_id": selected_route_id,
        "selected_route_family": selected_route_family,
        "selected_venue": selected_venue,
        "selected_pool_ids": list(selected_pool_ids),
        "executor_mode": executor_mode,
        "next_base_fee_wei": next_base_fee_wei,
        "current_timestamp_s": current_timestamp_s,
        "expected_bribe_wei": None if envelope is None else envelope.expected_bribe_wei,
        "expected_gross_wei": None if envelope is None else envelope.expected_gross_wei,
        "max_fee_per_gas_wei": None if envelope is None else envelope.max_fee_per_gas_wei,
        "max_priority_fee_per_gas_wei": (
            None if envelope is None else envelope.max_priority_fee_per_gas_wei
        ),
        "gas_limit": None if envelope is None else envelope.gas_limit,
        "builder_targets": [] if envelope is None else list(envelope.builder_targets),
        "ev_exact": None if ev_exact is None else _fraction_to_dict(ev_exact),
        "ev_floor_wei": ev_floor_wei,
        "validation_verdict": _serialize_validation_verdict(validation_verdict),
        "ledger_admission": None if ledger_admission is None else ledger_admission.to_dict(),
        "eth_call_bundle": eth_call_bundle,
        "mev_sim_bundle": mev_sim_bundle,
        "raw_signed_tx_redacted": True,
        **_authority_flags(),
    }
    if consensus_copy is not None:
        unsigned_body["rust_consensus"] = copy.deepcopy(consensus_copy)
    _assert_no_floats(unsigned_body)
    canonical_bytes = canonical_json(unsigned_body)
    if envelope is not None:
        _assert_no_raw_tx_leak(canonical_bytes, envelope.raw_txs)
    digest = sha256_hex(canonical_bytes)

    return ArbiterPbsSelection(
        schema=SELECTION_SCHEMA,
        admitted=admitted,
        ledger_locked=ledger_locked,
        rejection_reasons=rejection_reasons,
        block_number=decision.block_number,
        block_hash=decision.block_hash,
        target_block=target_block,
        collateral_epoch_id=decision.collateral_epoch_id,
        decision_sha256=decision.decision_sha256,
        selected_route_id=selected_route_id,
        selected_route_family=selected_route_family,
        selected_venue=selected_venue,
        selected_pool_ids=selected_pool_ids,
        executor_mode=executor_mode,
        next_base_fee_wei=next_base_fee_wei,
        current_timestamp_s=current_timestamp_s,
        expected_bribe_wei=None if envelope is None else envelope.expected_bribe_wei,
        expected_gross_wei=None if envelope is None else envelope.expected_gross_wei,
        max_fee_per_gas_wei=None if envelope is None else envelope.max_fee_per_gas_wei,
        max_priority_fee_per_gas_wei=(
            None if envelope is None else envelope.max_priority_fee_per_gas_wei
        ),
        gas_limit=None if envelope is None else envelope.gas_limit,
        builder_targets=() if envelope is None else envelope.builder_targets,
        ev_exact=ev_exact,
        ev_floor_wei=ev_floor_wei,
        validation_verdict=validation_verdict,
        ledger_admission=ledger_admission,
        eth_call_bundle=eth_call_bundle,
        mev_sim_bundle=mev_sim_bundle,
        selection_sha256=digest,
        rust_consensus=consensus_copy,
    )


def _enforce_burn_collateral_capacity(
    decision: RethBurnArbitrationDecision,
    available_collateral_eth_wei: int | None,
) -> int | None:
    """Fail closed before envelope creation or ledger locking if collateral cannot cover burn."""
    if available_collateral_eth_wei is None:
        return None
    available = _require_strict_int(
        available_collateral_eth_wei,
        "available_collateral_eth_wei",
        low=0,
    )
    required = _require_strict_int(
        decision.eth_redeemed_wei,
        "decision.eth_redeemed_wei",
        low=1,
    )
    if required > available:
        shortfall = required - available
        raise InsufficientBurnCollateralError(
            f"insufficient rETH burn collateral: required eth_redeemed_wei ({required}) "
            f"exceeds available_collateral_eth_wei ({available}) by {shortfall} wei",
            required_eth_wei=required,
            available_collateral_eth_wei=available,
        )
    return available


def _validate_packed_simulation_method(
    simulation_method: PbsSimulationProtocol | None,
) -> None:
    if simulation_method is None:
        return
    if type(simulation_method) is not str:
        raise TypeError(f"simulation_method must be a str, got {type(simulation_method).__name__}")
    if simulation_method in FORBIDDEN_SUBMISSION_METHODS:
        raise ValueError(
            f"simulation_method {simulation_method!r} is forbidden (zero submission authority)"
        )
    if simulation_method not in ALLOWED_SIMULATION_METHODS:
        raise ValueError(
            f"simulation_method must be one of {sorted(ALLOWED_SIMULATION_METHODS)}, "
            f"got {simulation_method!r}"
        )


def _validate_packed_non_authority_flags(
    *,
    shadow_only: bool,
    execution_eligible: bool,
    release_permitted: bool,
    counts_toward_direct_5bps_gate: bool,
) -> None:
    if _require_strict_bool(shadow_only, "shadow_only") is not True:
        raise ValueError("shadow_only must be True (bundle submission is forbidden)")
    if _require_strict_bool(execution_eligible, "execution_eligible") is not False:
        raise ValueError("execution_eligible must be False")
    if _require_strict_bool(release_permitted, "release_permitted") is not False:
        raise ValueError("release_permitted must be False")
    if (
        _require_strict_bool(counts_toward_direct_5bps_gate, "counts_toward_direct_5bps_gate")
        is not False
    ):
        raise ValueError("counts_toward_direct_5bps_gate must be False")


def _validate_packed_inventory_call_style(
    inventory_call_style: object,
) -> Literal["packed", "raw_fallback"]:
    if (
        type(inventory_call_style) is not str
        or inventory_call_style not in _PACKED_DISPATCH_INVENTORY_CALL_STYLES
    ):
        raise ValueError(
            f"unsupported inventory_call_style for packed PBS dispatch: {inventory_call_style!r}; "
            "expected 'packed' or 'raw_fallback'"
        )
    return cast(Literal["packed", "raw_fallback"], inventory_call_style)


def encode_inventory_burn_raw_fallback_calldata(
    *,
    deadline: int,
    reth_burn_wei: int,
    min_eth_out_wei: int,
    bribe_wei: int,
    min_net_eth_after_bribe_wei: int = 0,
    minipools: Sequence[str] = (),
) -> str:
    """Encode Wave 46 ultra-compact raw-bytes ``fallback()`` calldata (33B 0d / 53B 1d / 73B 2d).

    Wire layout (big-endian unsigned integers, zero ABI padding):
    - Byte  ``[0]``      (1 B): mode ``0x00`` (0d), ``0x01`` (1d), ``0x02`` (2d)
    - Bytes ``[1..10]``  (10 B, ``uint80``): ``reth_burn_wei`` (``1 .. UINT80_MAX``)
    - Bytes ``[11..20]`` (10 B, ``uint80``): ``min_eth_out_wei`` (``bribe_wei .. UINT80_MAX``)
    - Bytes ``[21..28]`` (8 B,  ``uint64``): ``bribe_wei`` (``0 .. UINT64_MAX``)
    - Bytes ``[29..32]`` (4 B,  ``uint32``): ``deadline`` (``0 .. UINT32_MAX``)
    - Bytes ``[33..52]`` (20 B, mode >= 1): raw ``minipools[0]`` (non-zero)
    - Bytes ``[53..72]`` (20 B, mode == 2): raw ``minipools[1]`` (non-zero, distinct)
    """
    reth_burn = _require_strict_int(
        reth_burn_wei,
        "reth_burn_wei",
        low=1,
        high=INVENTORY_RAW_FALLBACK_MAX_UINT80,
    )
    min_eth_out = _require_strict_int(
        min_eth_out_wei,
        "min_eth_out_wei",
        low=0,
        high=INVENTORY_RAW_FALLBACK_MAX_UINT80,
    )
    bribe = _require_strict_int(
        bribe_wei,
        "bribe_wei",
        low=0,
        high=INVENTORY_RAW_FALLBACK_MAX_UINT64,
    )
    min_net = _require_strict_int(
        min_net_eth_after_bribe_wei,
        "min_net_eth_after_bribe_wei",
        low=0,
        high=INVENTORY_RAW_FALLBACK_MAX_UINT80,
    )
    dl = _require_strict_int(
        deadline,
        "deadline",
        low=0,
        high=INVENTORY_RAW_FALLBACK_MAX_UINT32,
    )
    if min_eth_out < bribe:
        raise ValueError(f"min_eth_out_wei ({min_eth_out}) must be >= bribe_wei ({bribe})")
    if min_eth_out - bribe < min_net:
        raise ValueError(
            f"min_eth_out_wei - bribe_wei ({min_eth_out - bribe}) must be >= "
            f"min_net_eth_after_bribe_wei ({min_net})"
        )

    if isinstance(minipools, str | bytes | bytearray | Mapping) or not isinstance(
        minipools, Sequence
    ):
        raise TypeError("minipools must be a sequence of addresses, not str/bytes/mapping")
    if len(minipools) > 2:
        raise ValueError(
            f"raw_fallback inventory burn supports at most 2 minipools (0d/1d/2d); "
            f"got {len(minipools)}"
        )

    normalized_mps: list[str] = []
    for idx, raw_mp in enumerate(minipools):
        if type(raw_mp) is not str:
            raise TypeError(f"minipools[{idx}] must be a str, got {type(raw_mp).__name__}")
        mp = normalize_address(raw_mp)
        if mp == _ZERO_ADDRESS:
            raise ValueError(f"minipools[{idx}] must not be the zero address")
        normalized_mps.append(mp)
    if len(normalized_mps) == 2 and normalized_mps[0] == normalized_mps[1]:
        raise ValueError(f"minipools must not contain duplicate addresses: {normalized_mps[0]}")

    mode = len(normalized_mps)
    mp_bytes = b"".join(bytes.fromhex(addr[2:]) for addr in normalized_mps)
    payload = (
        bytes([mode])
        + reth_burn.to_bytes(10, "big")
        + min_eth_out.to_bytes(10, "big")
        + bribe.to_bytes(8, "big")
        + dl.to_bytes(4, "big")
        + mp_bytes
    )
    expected_len = _INVENTORY_RAW_FALLBACK_LEN_BY_MODE[mode]
    if len(payload) != expected_len:
        raise RuntimeError(
            f"unexpected raw_fallback calldata length: {len(payload)} (expected {expected_len})"
        )
    return "0x" + payload.hex()


def decode_inventory_burn_raw_fallback_calldata(calldata_hex: str) -> dict[str, Any]:
    """Fail-closed decoder for Wave 46 raw-bytes ``fallback()`` calldata (33B / 53B / 73B)."""
    if type(calldata_hex) is not str:
        raise TypeError(f"calldata_hex must be a str, got {type(calldata_hex).__name__}")
    if _CALLDATA_HEX_RE.fullmatch(calldata_hex) is None:
        raise ValueError("calldata_hex must be a non-empty even-length 0x-prefixed hex string")

    raw = bytes.fromhex(calldata_hex[2:])
    mode = raw[0]
    expected_len = _INVENTORY_RAW_FALLBACK_LEN_BY_MODE.get(mode)
    if expected_len is None:
        raise ValueError(f"unsupported raw_fallback mode byte: 0x{mode:02x}")
    if len(raw) != expected_len:
        raise ValueError(
            f"raw_fallback mode 0x{mode:02x} requires exactly {expected_len} bytes, got {len(raw)}"
        )

    reth_burn_wei = int.from_bytes(raw[1:11], "big")
    min_eth_out_wei = int.from_bytes(raw[11:21], "big")
    bribe_wei = int.from_bytes(raw[21:29], "big")
    deadline = int.from_bytes(raw[29:33], "big")

    if reth_burn_wei < 1:
        raise ValueError("raw_fallback reth_burn_wei must be >= 1")
    if min_eth_out_wei < bribe_wei:
        raise ValueError(
            f"raw_fallback min_eth_out_wei ({min_eth_out_wei}) must be >= bribe_wei ({bribe_wei})"
        )

    minipools: tuple[str, ...]
    if mode == 0:
        minipools = ()
    elif mode == 1:
        mp0 = "0x" + raw[33:53].hex()
        if mp0 == _ZERO_ADDRESS:
            raise ValueError("raw_fallback minipools[0] must not be the zero address")
        minipools = (mp0,)
    else:
        mp0 = "0x" + raw[33:53].hex()
        mp1 = "0x" + raw[53:73].hex()
        if mp0 == _ZERO_ADDRESS or mp1 == _ZERO_ADDRESS:
            raise ValueError("raw_fallback minipools must not contain the zero address")
        if mp0 == mp1:
            raise ValueError(f"raw_fallback minipools must not contain duplicate addresses: {mp0}")
        minipools = (mp0, mp1)

    return {
        "mode": mode,
        "reth_burn_wei": reth_burn_wei,
        "min_eth_out_wei": min_eth_out_wei,
        "bribe_wei": bribe_wei,
        "implied_min_net_eth_after_bribe_wei": min_eth_out_wei - bribe_wei,
        "deadline": deadline,
        "minipools": minipools,
        "calldata_bytes": len(raw),
    }


def build_packed_bundle_envelope_for_decision(
    decision: RethBurnArbitrationDecision,
    intent: PackedBurnIntent,
    *,
    raw_txs: tuple[str, ...],
    min_timestamp: int,
    max_timestamp: int,
    max_fee_per_gas_wei: int,
    max_priority_fee_per_gas_wei: int = 0,
    expected_gross_wei: int | None = None,
    gas_limit: int | None = None,
    builder_targets: tuple[str, ...] | None = None,
    chain_id: int = _ETHEREUM_MAINNET_CHAIN_ID,
    policy: PbsBundlePolicy | None = None,
    simulation_method: PbsSimulationProtocol | None = None,
    available_collateral_eth_wei: int | None = None,
    inventory_call_style: InventoryCallStyle = "packed",
    shadow_only: bool = True,
    execution_eligible: bool = False,
    release_permitted: bool = False,
    counts_toward_direct_5bps_gate: bool = False,
) -> PbsBundleEnvelope:
    """Dispatch a sealed arbiter decision to its canonical 3-executor packed shadow PBS envelope.

    Supports the 3 production packed executor families across 0d/1d/2d minipool depths:
    - ``light_inventory`` (``inventory``) -> 68B/100B/132B (0d/1d/2d)
      ``build_inventory_packed_bundle_envelope``
    - ``direct_single`` Ekubo (``atomic_ekubo``) -> 100B/132B (0d/1d)
      ``build_atomic_ekubo_packed_bundle_envelope``
    - ``wsteth_two_hop`` (``atomic_wsteth_two_hop``) -> 164B/196B (0d/1d)
      ``build_atomic_wsteth_two_hop_packed_bundle_envelope``

    Fails closed on tampered decision seals, insufficient burn collateral
    (``InsufficientBurnCollateralError``), unsupported route family/venue, mismatched intent class
    or amounts, invalid/duplicate/excess minipools, bribe caps (``selected.policy_max_bribe_wei``
    or ``policy.max_bribe_wei``), forbidden submission methods, or non-authority flag violations.
    """
    if not isinstance(decision, RethBurnArbitrationDecision):
        raise TypeError(
            f"decision must be a RethBurnArbitrationDecision, got {type(decision).__name__}"
        )
    if not isinstance(
        intent,
        InventoryBurnPackedIntent
        | AtomicEkuboBurnPackedIntent
        | AtomicWstethTwoHopBurnPackedIntent,
    ):
        raise TypeError(
            "intent must be an InventoryBurnPackedIntent, AtomicEkuboBurnPackedIntent, "
            f"or AtomicWstethTwoHopBurnPackedIntent, got {type(intent).__name__}"
        )
    _validate_packed_non_authority_flags(
        shadow_only=shadow_only,
        execution_eligible=execution_eligible,
        release_permitted=release_permitted,
        counts_toward_direct_5bps_gate=counts_toward_direct_5bps_gate,
    )
    _validate_packed_simulation_method(simulation_method)
    resolved_inv_call_style = _validate_packed_inventory_call_style(inventory_call_style)
    if policy is not None:
        _revalidate_policy(policy)

    min_ts = _require_strict_int(min_timestamp, "min_timestamp", low=0)
    max_ts = _require_strict_int(max_timestamp, "max_timestamp", low=0)
    max_fee = _require_strict_int(max_fee_per_gas_wei, "max_fee_per_gas_wei", low=0)
    max_prio = _require_strict_int(
        max_priority_fee_per_gas_wei,
        "max_priority_fee_per_gas_wei",
        low=0,
    )
    resolved_chain_id = _require_strict_int(chain_id, "chain_id", low=1)
    if available_collateral_eth_wei is not None:
        _require_strict_int(available_collateral_eth_wei, "available_collateral_eth_wei", low=0)
    if expected_gross_wei is not None:
        _require_strict_int(expected_gross_wei, "expected_gross_wei", low=1)
    if gas_limit is not None:
        _require_strict_int(gas_limit, "gas_limit", low=1)

    decision_dict = decision.to_dict()
    _assert_no_floats(decision_dict, "decision")
    if not verify_decision_seal(decision_dict):
        raise ValueError("decision seal verification failed: tampered or invalid decision_sha256")

    _enforce_burn_collateral_capacity(decision, available_collateral_eth_wei)

    if not decision.has_eligible_route or decision.selected is None:
        raise ValueError("cannot build packed PBS envelope: decision has no eligible route")

    winner = decision.selected
    route_family = winner.candidate.route_family
    executor_mode = map_route_to_pbs_executor_mode(route_family, winner.candidate.venue)
    if executor_mode not in PACKED_SUPPORTED_EXECUTOR_MODES:
        raise ValueError(
            "unsupported route family / executor mode for packed PBS dispatch: "
            f"route_family={route_family!r}, venue={winner.candidate.venue!r}, "
            f"executor_mode={executor_mode!r}"
        )

    gross_upper_bound = (
        decision.eth_redeemed_wei if executor_mode == "inventory" else winner.gross_spread_wei
    )
    resolved_gross_wei = (
        winner.gross_spread_wei if expected_gross_wei is None else expected_gross_wei
    )
    if resolved_gross_wei > gross_upper_bound:
        raise ValueError(
            f"expected_gross_wei ({resolved_gross_wei}) exceeds decision bound "
            f"({gross_upper_bound}) for executor_mode={executor_mode!r}"
        )

    resolved_gas_limit = (
        max(_PACKED_DEFAULT_GAS_LIMIT_BY_MODE[executor_mode], winner.candidate.gas_used)
        if gas_limit is None
        else gas_limit
    )
    state_block = decision.block_number
    target_block = decision.block_number + 1

    if executor_mode == "inventory":
        if not isinstance(intent, InventoryBurnPackedIntent):
            raise ValueError(
                "mismatched packed intent for winning route 'light_inventory' ('inventory'): "
                f"expected InventoryBurnPackedIntent, got {type(intent).__name__}"
            )
        # Revalidate intent via canonical word packer before numeric comparisons.
        pack_inventory_burn_words(intent)
        if resolved_inv_call_style == "raw_fallback":
            # Fail-closed enforce stricter Wave 46 uint80/uint64/uint32 & min_eth_out >= bribe
            # wire invariants before building any shadow PBS bundle envelope.
            encode_inventory_burn_raw_fallback_calldata(
                deadline=intent.deadline,
                reth_burn_wei=intent.reth_burn_amount_wei,
                min_eth_out_wei=intent.min_eth_out_wei,
                bribe_wei=intent.bribe_wei,
                min_net_eth_after_bribe_wei=intent.min_net_eth_after_bribe_wei,
                minipools=intent.minipools,
            )
        if intent.reth_burn_amount_wei != decision.reth_burn_wei:
            raise ValueError(
                f"intent.reth_burn_amount_wei ({intent.reth_burn_amount_wei}) does not match "
                f"decision.reth_burn_wei ({decision.reth_burn_wei})"
            )
        if intent.reth_burn_amount_wei > decision.inventory_reth_wei:
            raise ValueError(
                f"intent.reth_burn_amount_wei ({intent.reth_burn_amount_wei}) exceeds "
                f"decision.inventory_reth_wei ({decision.inventory_reth_wei})"
            )
        if intent.min_eth_out_wei > decision.eth_redeemed_wei:
            raise ValueError(
                f"intent.min_eth_out_wei ({intent.min_eth_out_wei}) exceeds "
                f"decision.eth_redeemed_wei ({decision.eth_redeemed_wei})"
            )
        if intent.bribe_wei > winner.policy_max_bribe_wei:
            raise ValueError(
                f"intent.bribe_wei ({intent.bribe_wei}) exceeds "
                f"selected policy_max_bribe_wei ({winner.policy_max_bribe_wei})"
            )
        if intent.min_net_eth_after_bribe_wei + intent.bribe_wei > decision.eth_redeemed_wei:
            raise ValueError(
                "intent.min_net_eth_after_bribe_wei + intent.bribe_wei "
                f"({intent.min_net_eth_after_bribe_wei + intent.bribe_wei}) exceeds "
                f"decision.eth_redeemed_wei ({decision.eth_redeemed_wei})"
            )
        if intent.deadline < min_ts:
            raise ValueError(
                f"intent.deadline ({intent.deadline}) precedes min_timestamp ({min_ts})"
            )
        return build_inventory_packed_bundle_envelope(
            intent,
            raw_txs=raw_txs,
            target_block=target_block,
            state_block_number=state_block,
            min_timestamp=min_ts,
            max_timestamp=max_ts,
            expected_gross_wei=resolved_gross_wei,
            max_fee_per_gas_wei=max_fee,
            max_priority_fee_per_gas_wei=max_prio,
            gas_limit=resolved_gas_limit,
            builder_targets=builder_targets,
            chain_id=resolved_chain_id,
            policy=policy,
            simulation_method=simulation_method,
            shadow_only=True,
            execution_eligible=False,
            release_permitted=False,
            counts_toward_direct_5bps_gate=False,
        )

    if executor_mode == "atomic_ekubo":
        if not isinstance(intent, AtomicEkuboBurnPackedIntent):
            raise ValueError(
                "mismatched packed intent for winning route 'direct_single' ('atomic_ekubo'): "
                f"expected AtomicEkuboBurnPackedIntent, got {type(intent).__name__}"
            )
        pack_atomic_ekubo_burn_words(intent)
        if intent.abs_swap_amount_wei != decision.reth_burn_wei:
            raise ValueError(
                f"intent.abs_swap_amount_wei ({intent.abs_swap_amount_wei}) does not match "
                f"decision.reth_burn_wei ({decision.reth_burn_wei})"
            )
        if intent.min_reth_out_wei > decision.reth_burn_wei:
            raise ValueError(
                f"intent.min_reth_out_wei ({intent.min_reth_out_wei}) exceeds "
                f"decision.reth_burn_wei ({decision.reth_burn_wei})"
            )
        if intent.bribe_wei > winner.policy_max_bribe_wei:
            raise ValueError(
                f"intent.bribe_wei ({intent.bribe_wei}) exceeds "
                f"selected policy_max_bribe_wei ({winner.policy_max_bribe_wei})"
            )
        if intent.min_net_eth_after_bribe_wei + intent.bribe_wei > winner.gross_spread_wei:
            raise ValueError(
                "intent.min_net_eth_after_bribe_wei + intent.bribe_wei "
                f"({intent.min_net_eth_after_bribe_wei + intent.bribe_wei}) exceeds "
                f"selected gross_spread_wei ({winner.gross_spread_wei})"
            )
        if intent.deadline < min_ts:
            raise ValueError(
                f"intent.deadline ({intent.deadline}) precedes min_timestamp ({min_ts})"
            )
        return build_atomic_ekubo_packed_bundle_envelope(
            intent,
            raw_txs=raw_txs,
            target_block=target_block,
            state_block_number=state_block,
            min_timestamp=min_ts,
            max_timestamp=max_ts,
            expected_gross_wei=resolved_gross_wei,
            max_fee_per_gas_wei=max_fee,
            max_priority_fee_per_gas_wei=max_prio,
            gas_limit=resolved_gas_limit,
            builder_targets=builder_targets,
            chain_id=resolved_chain_id,
            policy=policy,
            simulation_method=simulation_method,
            shadow_only=True,
            execution_eligible=False,
            release_permitted=False,
            counts_toward_direct_5bps_gate=False,
        )

    # executor_mode == "atomic_wsteth_two_hop"
    if not isinstance(intent, AtomicWstethTwoHopBurnPackedIntent):
        raise ValueError(
            "mismatched packed intent for winning route 'wsteth_two_hop' "
            "('atomic_wsteth_two_hop'): expected AtomicWstethTwoHopBurnPackedIntent, "
            f"got {type(intent).__name__}"
        )
    pack_atomic_wsteth_two_hop_words(intent)
    if intent.reth_out_wei != decision.reth_burn_wei:
        raise ValueError(
            f"intent.reth_out_wei ({intent.reth_out_wei}) does not match "
            f"decision.reth_burn_wei ({decision.reth_burn_wei})"
        )
    if intent.min_reth_out_wei > decision.reth_burn_wei:
        raise ValueError(
            f"intent.min_reth_out_wei ({intent.min_reth_out_wei}) exceeds "
            f"decision.reth_burn_wei ({decision.reth_burn_wei})"
        )
    if intent.max_eth_owed_wei < winner.candidate.eth_in_wei:
        raise ValueError(
            f"intent.max_eth_owed_wei ({intent.max_eth_owed_wei}) is below "
            f"selected candidate eth_in_wei ({winner.candidate.eth_in_wei})"
        )
    if intent.bribe_wei > winner.policy_max_bribe_wei:
        raise ValueError(
            f"intent.bribe_wei ({intent.bribe_wei}) exceeds "
            f"selected policy_max_bribe_wei ({winner.policy_max_bribe_wei})"
        )
    if intent.min_net_eth_after_bribe_wei + intent.bribe_wei > winner.gross_spread_wei:
        raise ValueError(
            "intent.min_net_eth_after_bribe_wei + intent.bribe_wei "
            f"({intent.min_net_eth_after_bribe_wei + intent.bribe_wei}) exceeds "
            f"selected gross_spread_wei ({winner.gross_spread_wei})"
        )
    if intent.deadline < min_ts:
        raise ValueError(f"intent.deadline ({intent.deadline}) precedes min_timestamp ({min_ts})")
    return build_atomic_wsteth_two_hop_packed_bundle_envelope(
        intent,
        raw_txs=raw_txs,
        target_block=target_block,
        state_block_number=state_block,
        min_timestamp=min_ts,
        max_timestamp=max_ts,
        expected_gross_wei=resolved_gross_wei,
        max_fee_per_gas_wei=max_fee,
        max_priority_fee_per_gas_wei=max_prio,
        gas_limit=resolved_gas_limit,
        builder_targets=builder_targets,
        chain_id=resolved_chain_id,
        policy=policy,
        simulation_method=simulation_method,
        shadow_only=True,
        execution_eligible=False,
        release_permitted=False,
        counts_toward_direct_5bps_gate=False,
    )


def select_and_lock_pbs_route(
    decision: RethBurnArbitrationDecision,
    ledger: AntiSelfBidLedger,
    policy: PbsBundlePolicy,
    envelope_builder: EnvelopeBuilder | PbsBundleEnvelope,
    next_base_fee_wei: int,
    current_timestamp_s: int,
    *,
    builder_catalog: Sequence[PbsBuilderEndpoint] | None = DEFAULT_PBS_BUILDER_CATALOG,
    executor_eth_before_wei: int | None = None,
    executor_reth_before_wei: int | None = None,
    executor_wsteth_before_wei: int | None = None,
    request_id_base: int = 1,
    rust_consensus_check: Mapping[str, Any] | None = None,
    rust_joint_verdict_bridge: RustJointVerdictBridge | None = None,
    rust_joint_block_request: Mapping[str, Any] | None = None,
    available_collateral_eth_wei: int | None = None,
) -> ArbiterPbsSelection:
    """Validate an arbiter decision, build & check its shadow PBS envelope, and lock the ledger.

    Fail-closed invariants:
    1. Rejects tampered ``decision_sha256``, invalid ``PbsBundlePolicy``, non-integer inputs,
       tampered ``rust_consensus_check``, mismatched or malformed slim-verdict consensus via
       ``(rust_joint_verdict_bridge, rust_joint_block_request)``, or unknown route family / venue
       immediately with ``TypeError`` / ``ValueError`` / ``DualEngineArbitrationMismatchError``
       before touching ``envelope_builder`` or ``ledger``.
    2. If the decision has no eligible winner, returns a sealed rejected selection without calling
       ``envelope_builder`` or mutating ``ledger``.
    3. Validates the constructed shadow ``PbsBundleEnvelope`` against ``policy``, expected
       ``executor_mode``, block binding, timestamp window, and zero-authority flags BEFORE calling
       ``ledger.try_admit(decision, mark_submitted=True)``.
    4. Builds redacted ``eth_callBundle`` & ``mev_simBundle`` summaries (never exposing raw signed
       tx hex), atomically locks ``(block_number, collateral_epoch_id)`` in ``ledger``, and seals
       the output with ``selection_sha256`` (embedding ``rust_consensus`` when provided while
       staying 100% byte-identical to Wave 31 when all Rust consensus args are ``None``).
    """
    if not isinstance(decision, RethBurnArbitrationDecision):
        raise TypeError(
            f"decision must be a RethBurnArbitrationDecision, got {type(decision).__name__}"
        )
    if not isinstance(ledger, AntiSelfBidLedger):
        raise TypeError(f"ledger must be an AntiSelfBidLedger, got {type(ledger).__name__}")
    _revalidate_policy(policy)
    base_fee = _require_strict_int(next_base_fee_wei, "next_base_fee_wei", low=0)
    now_ts = _require_strict_int(current_timestamp_s, "current_timestamp_s", low=1)
    req_base = _require_strict_int(request_id_base, "request_id_base", low=1)
    if available_collateral_eth_wei is not None:
        _require_strict_int(available_collateral_eth_wei, "available_collateral_eth_wei", low=0)
    if not isinstance(envelope_builder, PbsBundleEnvelope) and not callable(envelope_builder):
        raise TypeError(
            "envelope_builder must be a PbsBundleEnvelope or callable(decision_dict, executor_mode)"
        )
    if (rust_joint_verdict_bridge is None) != (rust_joint_block_request is None):
        raise ValueError(
            "rust_joint_verdict_bridge and rust_joint_block_request must both be provided "
            "or both be None"
        )
    if rust_consensus_check is not None and rust_joint_verdict_bridge is not None:
        raise ValueError(
            "rust_consensus_check and rust_joint_verdict_bridge are mutually exclusive; "
            "pass either a pre-verified rust_consensus_check or "
            "(rust_joint_verdict_bridge, rust_joint_block_request)"
        )

    decision_dict = decision.to_dict()
    _assert_no_floats(decision_dict, "decision")
    if not verify_decision_seal(decision_dict):
        raise ValueError("decision seal verification failed: tampered or invalid decision_sha256")

    validated_consensus: dict[str, Any] | None = None
    if rust_consensus_check is not None:
        validated_consensus = _validate_rust_consensus_check(
            rust_consensus_check,
            decision.decision_sha256,
        )
    elif rust_joint_verdict_bridge is not None and rust_joint_block_request is not None:
        joint_consensus = verify_decision_with_rust_joint_verdict(
            decision,
            joint_block_request=rust_joint_block_request,
            rust_bridge=rust_joint_verdict_bridge,
        )
        validated_consensus = _validate_rust_consensus_check(
            joint_consensus,
            decision.decision_sha256,
        )

    _enforce_burn_collateral_capacity(decision, available_collateral_eth_wei)

    if not decision.has_eligible_route or decision.selected is None:
        return _seal_selection(
            admitted=False,
            ledger_locked=False,
            rejection_reasons=("no_eligible_route",),
            decision=decision,
            target_block=None,
            selected_route_id=None,
            selected_route_family=None,
            selected_venue=None,
            selected_pool_ids=(),
            executor_mode=None,
            next_base_fee_wei=base_fee,
            current_timestamp_s=now_ts,
            envelope=None,
            ev_exact=None,
            ev_floor_wei=None,
            validation_verdict=None,
            ledger_admission=None,
            eth_call_bundle=None,
            mev_sim_bundle=None,
            rust_consensus=validated_consensus,
        )

    winner = decision.selected
    executor_mode = map_route_to_pbs_executor_mode(
        winner.candidate.route_family,
        winner.candidate.venue,
    )

    if isinstance(envelope_builder, PbsBundleEnvelope):
        envelope = envelope_builder
    else:
        built = envelope_builder(decision_dict, executor_mode)
        if not isinstance(built, PbsBundleEnvelope):
            raise TypeError(
                f"envelope_builder must return a PbsBundleEnvelope, got {type(built).__name__}"
            )
        envelope = built

    if (
        envelope.shadow_only is not True
        or envelope.execution_eligible is not False
        or envelope.release_permitted is not False
    ):
        raise ValueError(
            "PBS envelope violates locked shadow zero-authority invariants "
            "(shadow_only=True, execution_eligible=False, release_permitted=False required)"
        )

    validation = validate_pbs_bundle_envelope(
        envelope,
        base_fee,
        policy,
        builder_catalog=builder_catalog,
        executor_mode=executor_mode,
        executor_eth_before_wei=executor_eth_before_wei,
        executor_reth_before_wei=executor_reth_before_wei,
        executor_wsteth_before_wei=executor_wsteth_before_wei,
    )
    pre_lock_reasons = list(validation.rejection_reasons)
    if envelope.state_block_number != decision.block_number:
        pre_lock_reasons.append("envelope_state_block_mismatch")
    if envelope.target_block != decision.block_number + 1:
        pre_lock_reasons.append("envelope_target_block_mismatch")
    if envelope.max_timestamp < now_ts:
        pre_lock_reasons.append("envelope_expired")
    if envelope.min_timestamp > now_ts + policy.max_slot_window_s:
        pre_lock_reasons.append("envelope_min_timestamp_too_far_future")

    if pre_lock_reasons:
        return _seal_selection(
            admitted=False,
            ledger_locked=False,
            rejection_reasons=tuple(pre_lock_reasons),
            decision=decision,
            target_block=envelope.target_block,
            selected_route_id=winner.candidate.route_id,
            selected_route_family=winner.candidate.route_family,
            selected_venue=winner.candidate.venue,
            selected_pool_ids=winner.candidate.pool_ids,
            executor_mode=executor_mode,
            next_base_fee_wei=base_fee,
            current_timestamp_s=now_ts,
            envelope=envelope,
            ev_exact=winner.ev_exact,
            ev_floor_wei=winner.ev_floor_wei,
            validation_verdict=validation,
            ledger_admission=None,
            eth_call_bundle=None,
            mev_sim_bundle=None,
            rust_consensus=validated_consensus,
        )

    # Construct and redact BOTH canonical simulation payloads BEFORE locking the ledger so any
    # malformed payload fails cleanly without stranding a locked epoch.
    eth_call_summary = summarize_simulation_payload_redacted(
        build_eth_call_bundle_payload(envelope, request_id=req_base)
    )
    mev_sim_summary = summarize_simulation_payload_redacted(
        build_mev_sim_bundle_payload(envelope, request_id=req_base + 1)
    )

    admission = ledger.try_admit(decision, mark_submitted=True)
    if not admission.admitted:
        rej_reason = admission.reason if admission.reason is not None else "ledger_rejected"
        return _seal_selection(
            admitted=False,
            ledger_locked=admission.submitted_locked,
            rejection_reasons=(rej_reason,),
            decision=decision,
            target_block=envelope.target_block,
            selected_route_id=winner.candidate.route_id,
            selected_route_family=winner.candidate.route_family,
            selected_venue=winner.candidate.venue,
            selected_pool_ids=winner.candidate.pool_ids,
            executor_mode=executor_mode,
            next_base_fee_wei=base_fee,
            current_timestamp_s=now_ts,
            envelope=envelope,
            ev_exact=winner.ev_exact,
            ev_floor_wei=winner.ev_floor_wei,
            validation_verdict=validation,
            ledger_admission=admission,
            eth_call_bundle=None,
            mev_sim_bundle=None,
            rust_consensus=validated_consensus,
        )

    if admission.submitted_locked is not True:
        raise RuntimeError(
            "AntiSelfBidLedger admitted route without submitted_locked=True invariant"
        )

    return _seal_selection(
        admitted=True,
        ledger_locked=True,
        rejection_reasons=(),
        decision=decision,
        target_block=envelope.target_block,
        selected_route_id=winner.candidate.route_id,
        selected_route_family=winner.candidate.route_family,
        selected_venue=winner.candidate.venue,
        selected_pool_ids=winner.candidate.pool_ids,
        executor_mode=executor_mode,
        next_base_fee_wei=base_fee,
        current_timestamp_s=now_ts,
        envelope=envelope,
        ev_exact=winner.ev_exact,
        ev_floor_wei=winner.ev_floor_wei,
        validation_verdict=validation,
        ledger_admission=admission,
        eth_call_bundle=eth_call_summary,
        mev_sim_bundle=mev_sim_summary,
        rust_consensus=validated_consensus,
    )


def select_and_lock_packed_pbs_route(
    decision: RethBurnArbitrationDecision,
    ledger: AntiSelfBidLedger,
    policy: PbsBundlePolicy,
    intent: PackedIntentProvider,
    raw_txs: PackedRawTxsProvider,
    next_base_fee_wei: int,
    current_timestamp_s: int,
    *,
    max_fee_per_gas_wei: int | None = None,
    max_priority_fee_per_gas_wei: int = 0,
    min_timestamp: int | None = None,
    max_timestamp: int | None = None,
    expected_gross_wei: int | None = None,
    gas_limit: int | None = None,
    builder_targets: tuple[str, ...] | None = None,
    builder_catalog: Sequence[PbsBuilderEndpoint] | None = DEFAULT_PBS_BUILDER_CATALOG,
    chain_id: int = _ETHEREUM_MAINNET_CHAIN_ID,
    simulation_method: PbsSimulationProtocol | None = None,
    executor_eth_before_wei: int | None = None,
    executor_reth_before_wei: int | None = None,
    executor_wsteth_before_wei: int | None = None,
    request_id_base: int = 1,
    rust_consensus_check: Mapping[str, Any] | None = None,
    rust_joint_verdict_bridge: RustJointVerdictBridge | None = None,
    rust_joint_block_request: Mapping[str, Any] | None = None,
    available_collateral_eth_wei: int | None = None,
    inventory_call_style: InventoryCallStyle = "packed",
    shadow_only: bool = True,
    execution_eligible: bool = False,
    release_permitted: bool = False,
    counts_toward_direct_5bps_gate: bool = False,
) -> ArbiterPbsSelection:
    """Atomic 3-executor 0d/1d/2d packed shadow pipeline: Rust -> collateral -> envelope -> lock.

    Dispatches 0d/1d/2d ``inventory`` (68B/100B/132B), 0d/1d ``atomic_ekubo`` (100B/132B), and
    0d/1d ``atomic_wsteth_two_hop`` (164B/196B) packed envelopes and guarantees zero
    ``AntiSelfBidLedger`` lock pollution on:
    - tampered decision seals or malformed inputs,
    - Rust joint-verdict consensus divergence (``DualEngineArbitrationMismatchError``),
    - insufficient Rocket Pool burn collateral (``InsufficientBurnCollateralError``, including
      1-wei dust blocks),
    - unsupported route family, mismatched packed intent/amounts, invalid/duplicate/excess
      minipools, bribe cap breach, forbidden submission method, or pre-simulation PBS envelope
      policy rejection.
    """
    _revalidate_policy(policy)
    _validate_packed_non_authority_flags(
        shadow_only=shadow_only,
        execution_eligible=execution_eligible,
        release_permitted=release_permitted,
        counts_toward_direct_5bps_gate=counts_toward_direct_5bps_gate,
    )
    _validate_packed_simulation_method(simulation_method)
    resolved_inv_call_style = _validate_packed_inventory_call_style(inventory_call_style)

    if not isinstance(
        intent,
        InventoryBurnPackedIntent
        | AtomicEkuboBurnPackedIntent
        | AtomicWstethTwoHopBurnPackedIntent,
    ) and not callable(intent):
        raise TypeError(
            "intent must be a packed burn intent or callable(decision_dict, executor_mode)"
        )
    if type(raw_txs) is not tuple and not callable(raw_txs):
        raise TypeError(
            "raw_txs must be a tuple[str, ...] or callable(decision_dict, executor_mode, intent)"
        )

    base_fee = _require_strict_int(next_base_fee_wei, "next_base_fee_wei", low=0)
    now_ts = _require_strict_int(current_timestamp_s, "current_timestamp_s", low=1)
    resolved_min_ts = (
        now_ts
        if min_timestamp is None
        else _require_strict_int(min_timestamp, "min_timestamp", low=0)
    )
    resolved_max_ts = (
        resolved_min_ts + policy.max_slot_window_s
        if max_timestamp is None
        else _require_strict_int(max_timestamp, "max_timestamp", low=0)
    )
    resolved_max_fee = (
        (base_fee * policy.max_base_fee_multiplier_bps) // BPS_DENOM
        if max_fee_per_gas_wei is None
        else _require_strict_int(max_fee_per_gas_wei, "max_fee_per_gas_wei", low=0)
    )
    resolved_max_prio = _require_strict_int(
        max_priority_fee_per_gas_wei,
        "max_priority_fee_per_gas_wei",
        low=0,
    )
    resolved_chain_id = _require_strict_int(chain_id, "chain_id", low=1)
    if expected_gross_wei is not None:
        _require_strict_int(expected_gross_wei, "expected_gross_wei", low=1)
    if gas_limit is not None:
        _require_strict_int(gas_limit, "gas_limit", low=1)

    def _packed_envelope_builder(
        decision_dict: dict[str, Any],
        executor_mode_str: str,
    ) -> PbsBundleEnvelope:
        mode = cast(PbsExecutorMode, executor_mode_str)
        resolved_intent: PackedBurnIntent = (
            intent(decision_dict, mode) if callable(intent) else intent
        )
        resolved_raw_txs: tuple[str, ...] = (
            raw_txs(decision_dict, mode, resolved_intent) if callable(raw_txs) else raw_txs
        )
        return build_packed_bundle_envelope_for_decision(
            decision,
            resolved_intent,
            raw_txs=resolved_raw_txs,
            min_timestamp=resolved_min_ts,
            max_timestamp=resolved_max_ts,
            max_fee_per_gas_wei=resolved_max_fee,
            max_priority_fee_per_gas_wei=resolved_max_prio,
            expected_gross_wei=expected_gross_wei,
            gas_limit=gas_limit,
            builder_targets=builder_targets,
            chain_id=resolved_chain_id,
            policy=policy,
            simulation_method=simulation_method,
            available_collateral_eth_wei=available_collateral_eth_wei,
            inventory_call_style=resolved_inv_call_style,
            shadow_only=True,
            execution_eligible=False,
            release_permitted=False,
            counts_toward_direct_5bps_gate=False,
        )

    return select_and_lock_pbs_route(
        decision,
        ledger,
        policy,
        _packed_envelope_builder,
        base_fee,
        now_ts,
        builder_catalog=builder_catalog,
        executor_eth_before_wei=executor_eth_before_wei,
        executor_reth_before_wei=executor_reth_before_wei,
        executor_wsteth_before_wei=executor_wsteth_before_wei,
        request_id_base=request_id_base,
        rust_consensus_check=rust_consensus_check,
        rust_joint_verdict_bridge=rust_joint_verdict_bridge,
        rust_joint_block_request=rust_joint_block_request,
        available_collateral_eth_wei=available_collateral_eth_wei,
    )


def verify_competing_route_blocked(
    competing_decision: RethBurnArbitrationDecision,
    ledger: AntiSelfBidLedger,
) -> CompetingRouteBlockCheck:
    """Attempt ``ledger.try_admit`` for a rival route on a locked epoch and enforce fail-closed.

    Verifies the competing decision's seal, confirms a locked incumbent exists for the same
    ``(block_number, collateral_epoch_id)``, attempts admission, and raises ``RuntimeError`` unless
    the ledger rejects with ``admitted is False`` and ``reason == "submission_in_flight_locked"``.
    """
    if not isinstance(competing_decision, RethBurnArbitrationDecision):
        raise TypeError(
            "competing_decision must be a RethBurnArbitrationDecision, "
            f"got {type(competing_decision).__name__}"
        )
    if not isinstance(ledger, AntiSelfBidLedger):
        raise TypeError(f"ledger must be an AntiSelfBidLedger, got {type(ledger).__name__}")

    competing_dict = competing_decision.to_dict()
    _assert_no_floats(competing_dict, "competing_decision")
    if not verify_decision_seal(competing_dict):
        raise ValueError("competing_decision seal verification failed")
    if not competing_decision.has_eligible_route or competing_decision.selected is None:
        raise ValueError("competing_decision must contain an eligible route candidate")

    competing_selected = competing_decision.selected
    competing_mode = map_route_to_pbs_executor_mode(
        competing_selected.candidate.route_family,
        competing_selected.candidate.venue,
    )

    incumbent = ledger.get_reservation(
        competing_decision.block_number,
        competing_decision.collateral_epoch_id,
    )
    if incumbent is None:
        raise ValueError(
            f"no incumbent reservation locked for block={competing_decision.block_number}, "
            f"collateral_epoch={competing_decision.collateral_epoch_id!r}"
        )
    if not incumbent.submitted_locked:
        raise ValueError(
            f"incumbent reservation for block={competing_decision.block_number}, "
            f"collateral_epoch={competing_decision.collateral_epoch_id!r} is not submitted_locked"
        )

    admission = ledger.try_admit(competing_decision, mark_submitted=False)
    if (
        admission.admitted is not False
        or admission.action != "rejected"
        or admission.reason != SUBMISSION_LOCKED_REASON
        or admission.submitted_locked is not True
    ):
        raise RuntimeError(
            "anti-self-bid invariant violated: competing route was not blocked with "
            f"submission_in_flight_locked (admitted={admission.admitted}, "
            f"action={admission.action!r}, reason={admission.reason!r})"
        )

    return CompetingRouteBlockCheck(
        schema=COMPETING_BLOCK_SCHEMA,
        blocked=True,
        admitted=False,
        action="rejected",
        reason="submission_in_flight_locked",
        submitted_locked=True,
        block_number=competing_decision.block_number,
        collateral_epoch_id=competing_decision.collateral_epoch_id,
        incumbent_route_id=incumbent.route_id,
        incumbent_route_family=incumbent.route_family,
        competing_route_id=competing_selected.candidate.route_id,
        competing_route_family=competing_selected.candidate.route_family,
        competing_executor_mode=competing_mode,
        competing_decision_sha256=competing_decision.decision_sha256,
    )


def verify_selection_seal(payload: Mapping[str, Any]) -> bool:
    """Verify schema, pure-integer invariant, authority flags, optional Rust consensus, and seal."""
    if not isinstance(payload, Mapping):
        return False
    try:
        _assert_no_floats(payload)
    except TypeError:
        return False
    if payload.get("schema") != SELECTION_SCHEMA:
        return False
    if payload.get("raw_signed_tx_redacted") is not True:
        return False
    for flag, expected in _authority_flags().items():
        if payload.get(flag) is not expected:
            return False
    if "rust_consensus" in payload:
        decision_sha = payload.get("decision_sha256")
        if type(decision_sha) is not str or _SHA256_RE.fullmatch(decision_sha) is None:
            return False
        raw_consensus = payload["rust_consensus"]
        if not isinstance(raw_consensus, Mapping):
            return False
        try:
            _validate_rust_consensus_check(raw_consensus, decision_sha)
        except ValueError, TypeError:
            return False
    digest = payload.get("selection_sha256")
    if type(digest) is not str or _SHA256_RE.fullmatch(digest) is None:
        return False
    body = {key: value for key, value in payload.items() if key != "selection_sha256"}
    return sha256_hex(canonical_json(body)) == digest


__all__ = [
    "CANONICAL_ROCKET_DISTRIBUTE_NOARG_CODEHASHES",
    "CANONICAL_ROCKET_INFLOW_CODEHASHES",
    "CANONICAL_ROCKET_MINIPOOL_CODEHASHES",
    "COMPETING_BLOCK_SCHEMA",
    "DEFAULT_FAST_INCLUSION_LAG_BLOCKS",
    "DEFAULT_SLOW_INCLUSION_LAG_BLOCKS",
    "INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES",
    "INVENTORY_RAW_FALLBACK_1D_CALLDATA_BYTES",
    "INVENTORY_RAW_FALLBACK_2D_CALLDATA_BYTES",
    "INVENTORY_RAW_FALLBACK_MAX_UINT32",
    "INVENTORY_RAW_FALLBACK_MAX_UINT64",
    "INVENTORY_RAW_FALLBACK_MAX_UINT80",
    "LIFECYCLE_REPORT_SCHEMA",
    "MAX_LIFECYCLE_MODEL_BYTES",
    "PACKED_SUPPORTED_EXECUTOR_MODES",
    "ROCKET_MEGAPOOL_CODEHASH",
    "ROCKET_MINIPOOL_LEGACY_CODEHASH",
    "ROCKET_MINIPOOL_V3_CODEHASH",
    "ROCKET_NODE_DISTRIBUTOR_CODEHASH",
    "RUST_ARBITER_ENGINE_SCHEMA",
    "RUST_JOINT_VERDICT_ENGINE_SCHEMA",
    "SELECTION_SCHEMA",
    "SUBMISSION_LOCKED_REASON",
    "SUPPORTED_INVENTORY_CALL_STYLES",
    "ArbiterPbsSelection",
    "CompetingRouteBlockCheck",
    "DualEngineArbitrationMismatchError",
    "EnvelopeBuilder",
    "InsufficientBurnCollateralError",
    "InventoryCallStyle",
    "PackedBurnIntent",
    "PackedIntentProvider",
    "PackedRawTxsProvider",
    "RustArbiterBridge",
    "RustJointVerdictBridge",
    "apply_lifecycle_model_to_candidates",
    "build_packed_bundle_envelope_for_decision",
    "decode_inventory_burn_raw_fallback_calldata",
    "encode_inventory_burn_raw_fallback_calldata",
    "lifecycle_pool_key_for_candidate",
    "load_and_verify_lifecycle_model_json",
    "map_route_to_pbs_executor_mode",
    "resolve_verified_lifecycle_model",
    "select_and_lock_packed_pbs_route",
    "select_and_lock_pbs_route",
    "verify_competing_route_blocked",
    "verify_decision_with_rust_arbiter",
    "verify_decision_with_rust_joint_verdict",
    "verify_lifecycle_model_payload",
    "verify_selection_seal",
]
