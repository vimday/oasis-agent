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

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Final, Literal, cast

from oasis_agent.fastpath.pbs_bundle import (
    ALLOWED_EXECUTOR_MODES,
    DEFAULT_PBS_BUILDER_CATALOG,
    BundleValidationVerdict,
    PbsBuilderEndpoint,
    PbsBundleEnvelope,
    PbsBundlePolicy,
    PbsExecutorMode,
    build_eth_call_bundle_payload,
    build_mev_sim_bundle_payload,
    summarize_simulation_payload_redacted,
    validate_pbs_bundle_envelope,
)
from oasis_agent.fastpath.reth_burn_arbiter import (
    AntiSelfBidAdmission,
    AntiSelfBidLedger,
    RethBurnArbitrationDecision,
    RouteFamily,
    verify_decision_seal,
)
from oasis_agent.models.common import canonical_json, sha256_hex

type EnvelopeBuilder = Callable[[dict[str, Any], str], PbsBundleEnvelope]

SELECTION_SCHEMA: Final[str] = "oasis.reth-arbiter-pbs-selection.v1"
COMPETING_BLOCK_SCHEMA: Final[str] = "oasis.reth-arbiter-pbs-competing-block.v1"
SUBMISSION_LOCKED_REASON: Final[str] = "submission_in_flight_locked"

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")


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

    def _unsigned_body(self) -> dict[str, Any]:
        return {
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
) -> ArbiterPbsSelection:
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
) -> ArbiterPbsSelection:
    """Validate an arbiter decision, build & check its shadow PBS envelope, and lock the ledger.

    Fail-closed invariants:
    1. Rejects tampered ``decision_sha256``, invalid ``PbsBundlePolicy``, non-integer inputs, or
       unknown route family / venue immediately with ``TypeError`` / ``ValueError``.
    2. If the decision has no eligible winner, returns a sealed rejected selection without calling
       ``envelope_builder`` or mutating ``ledger``.
    3. Validates the constructed shadow ``PbsBundleEnvelope`` against ``policy``, expected
       ``executor_mode``, block binding, timestamp window, and zero-authority flags BEFORE calling
       ``ledger.try_admit(decision, mark_submitted=True)``.
    4. Builds redacted ``eth_callBundle`` & ``mev_simBundle`` summaries (never exposing raw signed
       tx hex), atomically locks ``(block_number, collateral_epoch_id)`` in ``ledger``, and seals
       the output with ``selection_sha256``.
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
    if not isinstance(envelope_builder, PbsBundleEnvelope) and not callable(envelope_builder):
        raise TypeError(
            "envelope_builder must be a PbsBundleEnvelope or callable(decision_dict, executor_mode)"
        )

    decision_dict = decision.to_dict()
    _assert_no_floats(decision_dict, "decision")
    if not verify_decision_seal(decision_dict):
        raise ValueError("decision seal verification failed: tampered or invalid decision_sha256")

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
    """Verify schema, pure-integer invariant, locked authority flags, and ``selection_sha256``."""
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
    digest = payload.get("selection_sha256")
    if type(digest) is not str or _SHA256_RE.fullmatch(digest) is None:
        return False
    body = {key: value for key, value in payload.items() if key != "selection_sha256"}
    return sha256_hex(canonical_json(body)) == digest


__all__ = [
    "COMPETING_BLOCK_SCHEMA",
    "SELECTION_SCHEMA",
    "SUBMISSION_LOCKED_REASON",
    "ArbiterPbsSelection",
    "CompetingRouteBlockCheck",
    "EnvelopeBuilder",
    "map_route_to_pbs_executor_mode",
    "select_and_lock_pbs_route",
    "verify_competing_route_blocked",
    "verify_selection_seal",
]
