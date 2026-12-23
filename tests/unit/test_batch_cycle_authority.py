"""Unit and AF_UNIX integration tests for OasisBatchCycleExecutor authority wiring."""

import json
import os
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import encode
from eth_account import Account
from eth_hash.auto import keccak

from oasis_agent.execution.batch_bundle import (
    BATCH_EXECUTED_TOPIC0,
    EARLY_ABORTED_TOPIC0,
    EXECUTE_BATCH_SELECTOR,
    EXECUTE_BATCH_SIGNATURE,
    EXECUTE_BATCH_TYPE,
    BatchCycleIntent,
    CycleSpec,
    PrecheckGuardSpec,
    SwapLegSpec,
    encode_execute_batch_calldata,
)
from oasis_agent.live.atomic_authority import (
    CYCLE_EXECUTED_TOPIC0,
    AtomicExecutionPolicy,
    DualReceiptObservation,
    DualSimulationProof,
    EnvelopeProposal,
    _proposal_digest,
    admit_atomic_or_intent_proposal,
    reconcile_atomic_or_intent_receipt,
    verify_signed_bytes_match_admission,
)
from oasis_agent.live.atomic_authority_socket import (
    AtomicOrIntentProposal,
    ProfitAuthoritySocketClient,
    ProfitSigningAuthorityServer,
    _decision_from_dict,
    _decision_to_dict,
    _policy_digest,
    envelope_fields_from_proposal,
    load_atomic_execution_policy,
    make_local_key_signer,
)
from oasis_agent.live.dual_rpc_probe import DualRpcQuorumError
from oasis_agent.live.profit_strategy_daemon import (
    DualRpcEnvelopeSimulator,
    _compute_policy_digest,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.risk.revert_budget import (
    AttemptOutcome,
    ReceiptLog,
    RevertBudgetStatus,
    RollingRevertBudgetPolicy,
    RollingRevertBudgetTracker,
)
from oasis_agent.sniping.venues import WETH

EXECUTOR = f"0x{0x11:040x}"
EXECUTOR_CODE_HASH = f"0x{0xAA:064x}"
INTENT_VAULT = f"0x{0x12:040x}"
INTENT_VAULT_CODE_HASH = f"0x{0xBB:064x}"
BATCH_EXECUTOR = f"0x{0x13:040x}"
BATCH_EXECUTOR_CODE_HASH = f"0x{0xCC:064x}"
TOKEN_A = WETH.lower()
TOKEN_B = f"0x{0x33:040x}"
TOKEN_C = f"0x{0x44:040x}"
POOL_V3 = f"0x{0x55:040x}"
POOL_V2 = f"0x{0x66:040x}"
POOL_V3_B = f"0x{0x67:040x}"
ROUTER = f"0x{0x77:040x}"
REACTOR = f"0x{0x88:040x}"
UNLISTED_POOL = f"0x{0x99:040x}"
SIM_BLOCK_HASH = f"0x{0xDE:064x}"
RECEIPT_BLOCK_HASH = f"0x{0xFA:064x}"
TX_HASH = f"0x{0xEF:064x}"
OPERATOR = f"0x{0x04:040x}"
UINT160_SQRT_1 = 1 << 96
NOW_S = 1_750_000_000


def _short_socket_dir() -> tempfile.TemporaryDirectory[str]:
    base = Path(tempfile.gettempdir()).resolve()
    return tempfile.TemporaryDirectory(prefix="oa-b-", dir=base)


def _base_policy(
    *,
    operator_account: str = OPERATOR,
    release_gate_open: bool = True,
    with_batch: bool = True,
    batch_code_hash: str | None = BATCH_EXECUTOR_CODE_HASH,
) -> AtomicExecutionPolicy:
    return AtomicExecutionPolicy(
        chain_id=8453,
        operator_account=operator_account,
        executor_address=EXECUTOR,
        executor_code_hash=EXECUTOR_CODE_HASH,
        intent_vault_address=INTENT_VAULT,
        intent_vault_code_hash=INTENT_VAULT_CODE_HASH,
        batch_executor_address=BATCH_EXECUTOR if with_batch else None,
        batch_executor_code_hash=batch_code_hash if with_batch else None,
        allowed_pools=frozenset({POOL_V3, POOL_V2, POOL_V3_B}),
        allowed_routers=frozenset({ROUTER}),
        allowed_reactors=frozenset({REACTOR}),
        allowed_profit_tokens=frozenset({TOKEN_A}),
        max_gas_limit=900_000,
        max_fee_per_gas_wei=5_000_000_000,
        max_priority_fee_wei=100_000_000,
        max_deadline_horizon_s=24,
        release_gate_open=release_gate_open,
    )


def _two_leg_cycle(
    *,
    initial_amount: int = 10**16,
    pool_a: str = POOL_V3,
    pool_b: str = POOL_V2,
) -> CycleSpec:
    return CycleSpec(
        initial_amount=initial_amount,
        legs=(
            SwapLegSpec(
                pool=pool_a,
                token_in=TOKEN_A,
                token_out=TOKEN_B,
                zero_for_one=True,
                sqrt_price_limit_x96=UINT160_SQRT_1 - 1,
                v2_fee_bps=0,
            ),
            SwapLegSpec(
                pool=pool_b,
                token_in=TOKEN_B,
                token_out=TOKEN_A,
                zero_for_one=False,
                sqrt_price_limit_x96=0,
                v2_fee_bps=30,
            ),
        ),
    )


def _make_batch_intent(
    *,
    cycles: tuple[CycleSpec, ...] | None = None,
    guard: PrecheckGuardSpec | None = None,
    deadline: int = NOW_S + 12,
    min_net_profit: int = 10**14,
) -> BatchCycleIntent:
    chosen_cycles = (
        (_two_leg_cycle(), _two_leg_cycle(initial_amount=2 * 10**16, pool_a=POOL_V3_B))
        if cycles is None
        else cycles
    )
    chosen_guard = (
        PrecheckGuardSpec(
            pool=POOL_V3,
            min_sqrt_price_x96=UINT160_SQRT_1 - 100,
            max_sqrt_price_x96=UINT160_SQRT_1 + 100,
        )
        if guard is None
        else guard
    )
    return BatchCycleIntent(
        chain_id=8453,
        executor_address=BATCH_EXECUTOR,
        executor_code_hash=BATCH_EXECUTOR_CODE_HASH,
        nonce=42,
        deadline=deadline,
        profit_token=TOKEN_A,
        min_net_profit=min_net_profit,
        guard=chosen_guard,
        cycles=chosen_cycles,
    )


def _encode_raw_batch(
    *,
    nonce: int = 42,
    deadline: int = NOW_S + 12,
    profit_token: str = TOKEN_A,
    min_net_profit: int = 10**14,
    guard: tuple[str, int, int] = (POOL_V3, UINT160_SQRT_1 - 100, UINT160_SQRT_1 + 100),
    cycles: list[tuple[int, list[tuple[str, str, str, bool, int, int]]]],
) -> bytes:
    params = (nonce, deadline, profit_token, min_net_profit, guard, cycles)
    return EXECUTE_BATCH_SELECTOR + encode([EXECUTE_BATCH_TYPE], [params])


def _make_batch_proposal(
    *,
    account: str = OPERATOR,
    calldata: bytes | None = None,
    code_hash: str = BATCH_EXECUTOR_CODE_HASH,
    referenced_pools: tuple[str, ...] = (POOL_V3, POOL_V2, POOL_V3_B),
    referenced_reactor: str | None = None,
    nonce: int = 1,
    deadline_s: int = NOW_S + 12,
    min_net_profit_raw: int = 10**14,
) -> EnvelopeProposal:
    if calldata is None:
        calldata, _ = encode_execute_batch_calldata(_make_batch_intent(deadline=deadline_s))
    return EnvelopeProposal(
        chain_id=8453,
        account=account,
        nonce=nonce,
        target=BATCH_EXECUTOR,
        target_observed_code_hash=code_hash,
        value_wei=0,
        calldata=calldata,
        gas_limit=550_000,
        max_fee_per_gas_wei=1_000_000_000,
        max_priority_fee_wei=50_000_000,
        profit_token=TOKEN_A,
        min_net_profit_raw=min_net_profit_raw,
        referenced_pools=referenced_pools,
        referenced_routers=(),
        referenced_reactor=referenced_reactor,
        deadline_s=deadline_s,
    )


def _sample_sim(
    *,
    profit_raw: int = 5 * 10**14,
    gas_used: int = 280_000,
) -> DualSimulationProof:
    return DualSimulationProof(
        block_number=28_000_001,
        block_hash=SIM_BLOCK_HASH,
        primary_source="base-publicnode-archive",
        secondary_source="alchemy-base-archive",
        primary_reverted=False,
        secondary_reverted=False,
        primary_early_aborted=False,
        secondary_early_aborted=False,
        primary_gas_used=gas_used,
        secondary_gas_used=gas_used + 1_000,
        primary_profit_delta_raw=profit_raw,
        secondary_profit_delta_raw=profit_raw,
        l2_gas_fee_wei=200_000_000_000_000,
        l1_data_fee_wei=50_000_000_000_000,
        simulated_profit_value_wei=profit_raw,
    )


def _batch_tracker() -> RollingRevertBudgetTracker:
    return RollingRevertBudgetTracker(
        RollingRevertBudgetPolicy(
            max_hourly_gas_burn_usd_micros=5_000_000,
            max_deep_reverts_per_hour=2,
            max_early_abort_gas=65_000,
            window_seconds=3_600,
        )
    )


def _policy_json_dict(policy: AtomicExecutionPolicy) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "chain_id": policy.chain_id,
        "operator_account": policy.operator_account,
        "executor_address": policy.executor_address,
        "executor_code_hash": policy.executor_code_hash,
        "intent_vault_address": policy.intent_vault_address,
        "intent_vault_code_hash": policy.intent_vault_code_hash,
        "allowed_pools": sorted(policy.allowed_pools),
        "allowed_routers": sorted(policy.allowed_routers),
        "allowed_reactors": sorted(policy.allowed_reactors),
        "allowed_profit_tokens": sorted(policy.allowed_profit_tokens),
        "max_capital_usd_micros": policy.max_capital_usd_micros,
        "max_daily_loss_usd_micros": policy.max_daily_loss_usd_micros,
        "max_cumulative_loss_usd_micros": policy.max_cumulative_loss_usd_micros,
        "max_gas_limit": policy.max_gas_limit,
        "max_fee_per_gas_wei": policy.max_fee_per_gas_wei,
        "max_priority_fee_wei": policy.max_priority_fee_wei,
        "max_deadline_horizon_s": policy.max_deadline_horizon_s,
        "release_gate_open": policy.release_gate_open,
    }
    if policy.batch_executor_address is not None:
        payload["batch_executor_address"] = policy.batch_executor_address
        payload["batch_executor_code_hash"] = policy.batch_executor_code_hash
    return payload


def test_backwards_compatible_digests_without_batch_executor() -> None:
    policy_without_batch = _base_policy(with_batch=False)
    policy_with_batch = _base_policy(with_batch=True)
    proposal = _make_batch_proposal()
    sim = _sample_sim()
    calldata_sha = sha256_hex(proposal.calldata)

    # Exact legacy policy payload (no batch_executor_* keys) must match bit-for-bit.
    legacy_policy_dict = {
        "chain_id": policy_without_batch.chain_id,
        "operator_account": policy_without_batch.operator_account,
        "executor_address": policy_without_batch.executor_address,
        "executor_code_hash": policy_without_batch.executor_code_hash,
        "intent_vault_address": policy_without_batch.intent_vault_address,
        "intent_vault_code_hash": policy_without_batch.intent_vault_code_hash,
        "max_capital_usd_micros": policy_without_batch.max_capital_usd_micros,
        "max_daily_loss_usd_micros": policy_without_batch.max_daily_loss_usd_micros,
        "max_cumulative_loss_usd_micros": policy_without_batch.max_cumulative_loss_usd_micros,
        "max_gas_limit": policy_without_batch.max_gas_limit,
        "max_fee_per_gas_wei": policy_without_batch.max_fee_per_gas_wei,
        "max_priority_fee_wei": policy_without_batch.max_priority_fee_wei,
        "max_deadline_horizon_s": policy_without_batch.max_deadline_horizon_s,
        "release_gate_open": policy_without_batch.release_gate_open,
    }
    expected_proposal_digest = sha256_hex(
        canonical_json(
            {
                "schema": "oasis.atomic-intent-admission.v1",
                "policy": legacy_policy_dict,
                "proposal": {
                    "chain_id": proposal.chain_id,
                    "account": proposal.account,
                    "nonce": proposal.nonce,
                    "target": proposal.target,
                    "target_observed_code_hash": proposal.target_observed_code_hash,
                    "value_wei": proposal.value_wei,
                    "calldata_sha256": calldata_sha,
                    "gas_limit": proposal.gas_limit,
                    "max_fee_per_gas_wei": proposal.max_fee_per_gas_wei,
                    "max_priority_fee_wei": proposal.max_priority_fee_wei,
                    "profit_token": proposal.profit_token,
                    "min_net_profit_raw": proposal.min_net_profit_raw,
                    "referenced_pools": list(proposal.referenced_pools),
                    "referenced_routers": list(proposal.referenced_routers),
                    "referenced_reactor": proposal.referenced_reactor,
                    "deadline_s": proposal.deadline_s,
                },
                "simulation": {
                    "block_number": sim.block_number,
                    "block_hash": sim.block_hash,
                    "primary_source": sim.primary_source,
                    "secondary_source": sim.secondary_source,
                    "primary_reverted": sim.primary_reverted,
                    "secondary_reverted": sim.secondary_reverted,
                    "primary_early_aborted": sim.primary_early_aborted,
                    "secondary_early_aborted": sim.secondary_early_aborted,
                    "primary_gas_used": sim.primary_gas_used,
                    "secondary_gas_used": sim.secondary_gas_used,
                    "primary_profit_delta_raw": sim.primary_profit_delta_raw,
                    "secondary_profit_delta_raw": sim.secondary_profit_delta_raw,
                    "l2_gas_fee_wei": sim.l2_gas_fee_wei,
                    "l1_data_fee_wei": sim.l1_data_fee_wei,
                    "simulated_profit_value_wei": sim.simulated_profit_value_wei,
                },
                "rehearsal_loopback_anvil": False,
            }
        )
    )
    assert (
        _proposal_digest(
            policy=policy_without_batch,
            proposal=proposal,
            simulation=sim,
            calldata_sha256=calldata_sha,
            rehearsal_loopback_anvil=False,
        )
        == expected_proposal_digest
    )
    assert (
        _proposal_digest(
            policy=policy_with_batch,
            proposal=proposal,
            simulation=sim,
            calldata_sha256=calldata_sha,
            rehearsal_loopback_anvil=False,
        )
        != expected_proposal_digest
    )

    legacy_full_policy = {
        **legacy_policy_dict,
        "allowed_pools": sorted(policy_without_batch.allowed_pools),
        "allowed_routers": sorted(policy_without_batch.allowed_routers),
        "allowed_reactors": sorted(policy_without_batch.allowed_reactors),
        "allowed_profit_tokens": sorted(policy_without_batch.allowed_profit_tokens),
        "rehearsal_only": policy_without_batch.rehearsal_only,
    }
    expected_policy_digest = sha256_hex(canonical_json(legacy_full_policy))
    assert _policy_digest(policy_without_batch) == expected_policy_digest
    assert _compute_policy_digest(policy_without_batch) == expected_policy_digest
    assert _policy_digest(policy_with_batch) == _compute_policy_digest(policy_with_batch)
    assert _policy_digest(policy_with_batch) != expected_policy_digest


def test_policy_and_loader_batch_executor_validation(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="both be set or both None"):
        AtomicExecutionPolicy(
            operator_account=OPERATOR,
            executor_address=EXECUTOR,
            executor_code_hash=EXECUTOR_CODE_HASH,
            intent_vault_address=INTENT_VAULT,
            intent_vault_code_hash=INTENT_VAULT_CODE_HASH,
            batch_executor_address=BATCH_EXECUTOR,
            batch_executor_code_hash=None,
            allowed_pools=frozenset({POOL_V3}),
            allowed_routers=frozenset({ROUTER}),
            allowed_reactors=frozenset({REACTOR}),
            allowed_profit_tokens=frozenset({TOKEN_A}),
        )

    with pytest.raises(ValueError, match="must differ"):
        AtomicExecutionPolicy(
            operator_account=OPERATOR,
            executor_address=EXECUTOR,
            executor_code_hash=EXECUTOR_CODE_HASH,
            intent_vault_address=INTENT_VAULT,
            intent_vault_code_hash=INTENT_VAULT_CODE_HASH,
            batch_executor_address=EXECUTOR,
            batch_executor_code_hash=BATCH_EXECUTOR_CODE_HASH,
            allowed_pools=frozenset({POOL_V3}),
            allowed_routers=frozenset({ROUTER}),
            allowed_reactors=frozenset({REACTOR}),
            allowed_profit_tokens=frozenset({TOKEN_A}),
        )

    with pytest.raises(ValueError, match="must differ"):
        AtomicExecutionPolicy(
            operator_account=OPERATOR,
            executor_address=EXECUTOR,
            executor_code_hash=EXECUTOR_CODE_HASH,
            intent_vault_address=INTENT_VAULT,
            intent_vault_code_hash=INTENT_VAULT_CODE_HASH,
            batch_executor_address=INTENT_VAULT,
            batch_executor_code_hash=BATCH_EXECUTOR_CODE_HASH,
            allowed_pools=frozenset({POOL_V3}),
            allowed_routers=frozenset({ROUTER}),
            allowed_reactors=frozenset({REACTOR}),
            allowed_profit_tokens=frozenset({TOKEN_A}),
        )

    # Loader: omitted keeps None.
    no_batch_path = tmp_path / "no_batch.json"
    no_batch_path.write_text(json.dumps(_policy_json_dict(_base_policy(with_batch=False))))
    loaded_none = load_atomic_execution_policy(no_batch_path)
    assert loaded_none.policy.batch_executor_address is None
    assert loaded_none.policy.batch_executor_code_hash is None

    # Loader: both present succeeds.
    with_batch_path = tmp_path / "with_batch.json"
    with_batch_path.write_text(json.dumps(_policy_json_dict(_base_policy(with_batch=True))))
    loaded_batch = load_atomic_execution_policy(with_batch_path)
    assert loaded_batch.policy.batch_executor_address == BATCH_EXECUTOR
    assert loaded_batch.policy.batch_executor_code_hash == BATCH_EXECUTOR_CODE_HASH

    # Loader: only one supplied fails closed.
    half_path = tmp_path / "half.json"
    half_dict = _policy_json_dict(_base_policy(with_batch=True))
    del half_dict["batch_executor_code_hash"]
    half_path.write_text(json.dumps(half_dict))
    with pytest.raises(ValueError, match="both be provided or omitted"):
        load_atomic_execution_policy(half_path)


def test_admit_valid_two_cycle_megapack_and_verify_signed_bytes() -> None:
    acct = Account.create()
    policy = _base_policy(operator_account=acct.address)
    proposal = _make_batch_proposal(account=acct.address)
    decision = admit_atomic_or_intent_proposal(
        policy=policy,
        proposal=proposal,
        simulation=_sample_sim(),
        now_s=NOW_S,
        daily_loss_usd_micros=0,
        cumulative_loss_usd_micros=0,
        revert_budget_status=RevertBudgetStatus.ACTIVE,
    )
    assert decision.admitted is True
    assert decision.target_kind == "batch_cycle_executor"
    assert decision.execution_eligible is True
    assert decision.reasons == ()
    assert EXECUTE_BATCH_SIGNATURE.startswith("executeBatch(")

    # Round-trip decision serialization accepts batch_cycle_executor.
    assert _decision_from_dict(_decision_to_dict(decision)) == decision

    tx_dict = {
        "type": 2,
        "chainId": proposal.chain_id,
        "nonce": proposal.nonce,
        "to": proposal.target,
        "value": proposal.value_wei,
        "data": proposal.calldata,
        "gas": proposal.gas_limit,
        "maxFeePerGas": proposal.max_fee_per_gas_wei,
        "maxPriorityFeePerGas": proposal.max_priority_fee_wei,
    }
    raw_signed = bytes(acct.sign_transaction(tx_dict).raw_transaction)
    submitted = verify_signed_bytes_match_admission(raw_signed, decision)
    assert submitted.target == BATCH_EXECUTOR
    assert submitted.account == acct.address.lower()


def test_batch_executor_fail_closed_rejections() -> None:
    policy = _base_policy()
    sim = _sample_sim()

    # Code hash mismatch.
    bad_hash = admit_atomic_or_intent_proposal(
        policy=policy,
        proposal=_make_batch_proposal(code_hash=EXECUTOR_CODE_HASH),
        simulation=sim,
        now_s=NOW_S,
        daily_loss_usd_micros=0,
        cumulative_loss_usd_micros=0,
        revert_budget_status=RevertBudgetStatus.ACTIVE,
    )
    assert not bad_hash.admitted
    assert "batch_executor_code_hash_mismatch" in bad_hash.reasons

    # Non-canonical calldata (extra trailing zero byte).
    canonical_calldata, _ = encode_execute_batch_calldata(_make_batch_intent())
    non_canonical = admit_atomic_or_intent_proposal(
        policy=policy,
        proposal=_make_batch_proposal(calldata=canonical_calldata + b"\x00"),
        simulation=sim,
        now_s=NOW_S,
        daily_loss_usd_micros=0,
        cumulative_loss_usd_micros=0,
        revert_budget_status=RevertBudgetStatus.ACTIVE,
    )
    assert not non_canonical.admitted
    assert non_canonical.reasons == ("noncanonical_execute_batch_calldata",)

    # >8 cycles.
    two_leg = [(POOL_V3, TOKEN_A, TOKEN_B, True, 0, 0), (POOL_V2, TOKEN_B, TOKEN_A, False, 0, 30)]
    nine_cycles = [(10**16, two_leg) for _ in range(9)]
    too_many_cycles = admit_atomic_or_intent_proposal(
        policy=policy,
        proposal=_make_batch_proposal(calldata=_encode_raw_batch(cycles=nine_cycles)),
        simulation=sim,
        now_s=NOW_S,
        daily_loss_usd_micros=0,
        cumulative_loss_usd_micros=0,
        revert_budget_status=RevertBudgetStatus.ACTIVE,
    )
    assert not too_many_cycles.admitted
    assert "invalid_batch_cycle_count" in too_many_cycles.reasons

    # >16 total legs (3 cycles x 6 legs = 18 legs).
    six_leg = [
        (POOL_V3, TOKEN_A, TOKEN_B, True, 0, 0),
        (POOL_V2, TOKEN_B, TOKEN_C, False, 0, 30),
        (POOL_V3_B, TOKEN_C, TOKEN_A, True, 0, 0),
        (POOL_V3, TOKEN_A, TOKEN_B, True, 0, 0),
        (POOL_V2, TOKEN_B, TOKEN_C, False, 0, 30),
        (POOL_V3_B, TOKEN_C, TOKEN_A, True, 0, 0),
    ]
    too_many_legs = admit_atomic_or_intent_proposal(
        policy=policy,
        proposal=_make_batch_proposal(
            calldata=_encode_raw_batch(cycles=[(10**16, six_leg) for _ in range(3)])
        ),
        simulation=sim,
        now_s=NOW_S,
        daily_loss_usd_micros=0,
        cumulative_loss_usd_micros=0,
        revert_budget_status=RevertBudgetStatus.ACTIVE,
    )
    assert not too_many_legs.admitted
    assert "batch_exceeds_max_total_legs" in too_many_legs.reasons

    # Unallowlisted pool inside a cycle leg.
    unlisted_leg = [
        (UNLISTED_POOL, TOKEN_A, TOKEN_B, True, 0, 0),
        (POOL_V2, TOKEN_B, TOKEN_A, False, 0, 30),
    ]
    unlisted_decision = admit_atomic_or_intent_proposal(
        policy=policy,
        proposal=_make_batch_proposal(
            calldata=_encode_raw_batch(cycles=[(10**16, unlisted_leg)]),
            referenced_pools=(POOL_V3, POOL_V2),
        ),
        simulation=sim,
        now_s=NOW_S,
        daily_loss_usd_micros=0,
        cumulative_loss_usd_micros=0,
        revert_budget_status=RevertBudgetStatus.ACTIVE,
    )
    assert not unlisted_decision.admitted
    assert "calldata_pool_not_allowlisted" in unlisted_decision.reasons

    # Bad guard bounds (min > max).
    bad_guard_decision = admit_atomic_or_intent_proposal(
        policy=policy,
        proposal=_make_batch_proposal(
            calldata=_encode_raw_batch(
                guard=(POOL_V3, UINT160_SQRT_1 + 100, UINT160_SQRT_1 - 100),
                cycles=[(10**16, two_leg)],
            )
        ),
        simulation=sim,
        now_s=NOW_S,
        daily_loss_usd_micros=0,
        cumulative_loss_usd_micros=0,
        revert_budget_status=RevertBudgetStatus.ACTIVE,
    )
    assert not bad_guard_decision.admitted
    assert "invalid_guard_bounds" in bad_guard_decision.reasons

    # Reactor passed to batch executor.
    reactor_decision = admit_atomic_or_intent_proposal(
        policy=policy,
        proposal=_make_batch_proposal(referenced_reactor=REACTOR),
        simulation=sim,
        now_s=NOW_S,
        daily_loss_usd_micros=0,
        cumulative_loss_usd_micros=0,
        revert_budget_status=RevertBudgetStatus.ACTIVE,
    )
    assert not reactor_decision.admitted
    assert "unexpected_reactor_for_batch_cycle_executor" in reactor_decision.reasons

    # Closed release gate.
    closed_decision = admit_atomic_or_intent_proposal(
        policy=_base_policy(release_gate_open=False),
        proposal=_make_batch_proposal(),
        simulation=sim,
        now_s=NOW_S,
        daily_loss_usd_micros=0,
        cumulative_loss_usd_micros=0,
        revert_budget_status=RevertBudgetStatus.ACTIVE,
    )
    assert not closed_decision.admitted
    assert "release_gate_closed" in closed_decision.reasons


def test_batch_receipt_reconciliation_success_early_abort_and_legacy_ignored() -> None:
    policy = _base_policy()
    decision = admit_atomic_or_intent_proposal(
        policy=policy,
        proposal=_make_batch_proposal(),
        simulation=_sample_sim(),
        now_s=NOW_S,
        daily_loss_usd_micros=0,
        cumulative_loss_usd_micros=0,
        revert_budget_status=RevertBudgetStatus.ACTIVE,
    )
    assert decision.admitted is True and decision.target_kind == "batch_cycle_executor"

    def make_obs(
        source: str, gas_used: int, logs: tuple[ReceiptLog, ...]
    ) -> DualReceiptObservation:
        return DualReceiptObservation(
            source=source,
            tx_hash=TX_HASH,
            block_number=28_000_010,
            block_hash=RECEIPT_BLOCK_HASH,
            status=1,
            gas_used=gas_used,
            effective_gas_price_wei=1_000_000_000,
            l1_fee_wei=10_000_000_000_000,
            logs=logs,
        )

    # 1. BatchExecuted (4 topics) -> SUCCESS.
    batch_log = ReceiptLog(
        address=BATCH_EXECUTOR,
        topics=(
            BATCH_EXECUTED_TOPIC0,
            f"0x{42:064x}",
            "0x" + "00" * 12 + TOKEN_A[2:],
            "0x" + "00" * 12 + OPERATOR[2:],
        ),
        data="0x",
    )
    gas_used = 280_000
    expected_spend = gas_used * 1_000_000_000 + 10_000_000_000_000
    succ = reconcile_atomic_or_intent_receipt(
        decision=decision,
        primary_receipt=make_obs("rpc-a", gas_used, (batch_log,)),
        secondary_receipt=make_obs("rpc-b", gas_used, (batch_log,)),
        native_balance_before_wei=10**18,
        native_balance_after_wei=10**18 - expected_spend,
        profit_token_balance_before_raw=10**17,
        profit_token_balance_after_raw=10**17 + 5 * 10**14,
        gas_cost_usd_micros=50_000,
        realized_profit_usd_micros=500_000,
        tracker=_batch_tracker(),
        timestamp_s=NOW_S + 5,
    )
    assert succ.reconciled is True
    assert succ.halt_latch is False
    assert succ.outcome is AttemptOutcome.SUCCESS

    # 2. EarlyAborted within max_early_abort_gas (65_000) -> EARLY_ABORT_PROBE.
    abort_log = ReceiptLog(
        address=BATCH_EXECUTOR,
        topics=(
            EARLY_ABORTED_TOPIC0,
            f"0x{42:064x}",
            "0x" + "00" * 12 + POOL_V3[2:],
        ),
        data="0x",
    )
    abort_gas = 42_000
    abort_spend = abort_gas * 1_000_000_000 + 10_000_000_000_000
    abort = reconcile_atomic_or_intent_receipt(
        decision=decision,
        primary_receipt=make_obs("rpc-a", abort_gas, (abort_log,)),
        secondary_receipt=make_obs("rpc-b", abort_gas, (abort_log,)),
        native_balance_before_wei=10**18,
        native_balance_after_wei=10**18 - abort_spend,
        profit_token_balance_before_raw=10**17,
        profit_token_balance_after_raw=10**17,
        gas_cost_usd_micros=20_000,
        realized_profit_usd_micros=0,
        tracker=_batch_tracker(),
        timestamp_s=NOW_S + 6,
    )
    assert abort.reconciled is True
    assert abort.halt_latch is False
    assert abort.outcome is AttemptOutcome.EARLY_ABORT_PROBE

    # 3. Legacy CycleExecuted from batch target is ignored -> AMBIGUOUS_HALT.
    legacy_log = ReceiptLog(
        address=BATCH_EXECUTOR,
        topics=(CYCLE_EXECUTED_TOPIC0,),
        data="0x",
    )
    ambig = reconcile_atomic_or_intent_receipt(
        decision=decision,
        primary_receipt=make_obs("rpc-a", gas_used, (legacy_log,)),
        secondary_receipt=make_obs("rpc-b", gas_used, (legacy_log,)),
        native_balance_before_wei=10**18,
        native_balance_after_wei=10**18 - expected_spend,
        profit_token_balance_before_raw=10**17,
        profit_token_balance_after_raw=10**17 + 5 * 10**14,
        gas_cost_usd_micros=50_000,
        realized_profit_usd_micros=500_000,
        tracker=_batch_tracker(),
        timestamp_s=NOW_S + 7,
    )
    assert ambig.reconciled is False
    assert ambig.halt_latch is True
    assert ambig.outcome is AttemptOutcome.AMBIGUOUS_HALT


def test_dual_rpc_simulator_validates_batch_executor_policy_code_hash() -> None:
    runtime_code = b"\x60\x00\x60\x00\xf3"
    runtime_code_hash = "0x" + keccak(runtime_code).hex()
    policy = replace(_base_policy(), batch_executor_code_hash=runtime_code_hash)
    good_env = _make_batch_proposal(code_hash=runtime_code_hash)
    bad_env = _make_batch_proposal(code_hash=BATCH_EXECUTOR_CODE_HASH)

    def fake_transport(url: str, body: bytes, timeout_s: float) -> bytes:
        del url, timeout_s
        req = json.loads(body)
        method = req["method"]
        if method == "eth_chainId":
            result: Any = hex(8453)
        elif method == "eth_blockNumber":
            result = hex(28_000_005)
        elif method == "eth_getBlockByNumber":
            result = {
                "number": hex(28_000_001),
                "hash": SIM_BLOCK_HASH,
                "parentHash": f"0x{0x12:064x}",
                "stateRoot": f"0x{0x34:064x}",
            }
        elif method == "eth_getCode":
            result = "0x" + runtime_code.hex()
        elif method == "eth_call":
            if req["params"][0]["to"].lower() == BATCH_EXECUTOR.lower():
                result = "0x" + encode(["bool", "uint256"], [True, 5 * 10**14]).hex()
            else:
                result = "0x" + encode(["uint256"], [10_000_000_000_000]).hex()
        elif method == "eth_estimateGas":
            result = hex(280_000)
        else:
            raise AssertionError(f"unexpected RPC method: {method}")
        return json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}).encode()

    sim = DualRpcEnvelopeSimulator(
        primary_rpc_url="https://primary.example",
        primary_source="primary-rpc",
        secondary_rpc_url="https://secondary.example",
        secondary_source="secondary-rpc",
        pinned_block_number=28_000_001,
        transport=fake_transport,
        policy=policy,
    )
    proof = sim(good_env)
    assert proof.primary_profit_delta_raw == 5 * 10**14
    assert proof.primary_reverted is False
    assert proof.primary_early_aborted is False

    with pytest.raises(DualRpcQuorumError, match="batch_executor_code_hash"):
        sim(bad_env)


def test_af_unix_end_to_end_sign_and_settle_batch_cycle_executor() -> None:
    acct = Account.create()
    policy = _base_policy(operator_account=acct.address)
    signer_cb = make_local_key_signer(bytes(acct.key), acct.address)

    with _short_socket_dir() as td:
        root = Path(td)
        os.chmod(root, 0o700)
        state_dir = root / "st"
        state_dir.mkdir(mode=0o700)
        endpoint = root / "b.sock"

        with ProfitSigningAuthorityServer(
            policy=policy,
            state_dir=state_dir,
            endpoint=endpoint,
            key_signer=signer_cb,
            max_signatures=3,
            ttl_seconds=30,
            now_fn=lambda: NOW_S,
        ) as server:
            worker = threading.Thread(target=lambda: server.serve(max_requests=3))
            worker.start()
            try:
                client = ProfitAuthoritySocketClient(endpoint, acct.address, policy, timeout=5.0)
                st = client.status()
                assert st["signatures_used"] == 0

                envelope = _make_batch_proposal(account=acct.address, nonce=1)
                proposal = AtomicOrIntentProposal(
                    envelope=envelope,
                    simulation=_sample_sim(),
                    now_s=NOW_S,
                )
                fields = envelope_fields_from_proposal(proposal)
                raw_signed = client.sign_admitted_proposal(proposal, fields)
                decision = admit_atomic_or_intent_proposal(
                    policy=policy,
                    proposal=envelope,
                    simulation=proposal.simulation,
                    now_s=NOW_S,
                    daily_loss_usd_micros=0,
                    cumulative_loss_usd_micros=0,
                    revert_budget_status=RevertBudgetStatus.ACTIVE,
                )
                submitted = verify_signed_bytes_match_admission(raw_signed, decision)
                assert submitted.target == BATCH_EXECUTOR

                gas_used = 280_000
                gas_price = 1_000_000_000
                l1_fee = 10_000_000_000_000
                expected_spend = gas_used * gas_price + l1_fee
                batch_log = {
                    "address": BATCH_EXECUTOR,
                    "topics": [
                        BATCH_EXECUTED_TOPIC0,
                        f"0x{42:064x}",
                        "0x" + "00" * 12 + TOKEN_A[2:],
                        "0x" + "00" * 12 + acct.address.lower()[2:],
                    ],
                    "data": "0x",
                }

                def receipt(source: str) -> dict[str, Any]:
                    return {
                        "source": source,
                        "tx_hash": submitted.transaction_hash,
                        "block_number": 28_000_010,
                        "block_hash": RECEIPT_BLOCK_HASH,
                        "status": 1,
                        "gas_used": gas_used,
                        "effective_gas_price_wei": gas_price,
                        "l1_fee_wei": l1_fee,
                        "logs": [batch_log],
                    }

                settlement = client.record_settlement(
                    {
                        "tx_hash": submitted.transaction_hash,
                        "primary_receipt": receipt("base-publicnode-archive"),
                        "secondary_receipt": receipt("alchemy-base-archive"),
                        "native_balance_before_wei": 10**18,
                        "native_balance_after_wei": 10**18 - expected_spend,
                        "profit_token_balance_before_raw": 10**17,
                        "profit_token_balance_after_raw": 10**17 + 5 * 10**14,
                        "gas_cost_usd_micros": 50_000,
                        "realized_profit_usd_micros": 500_000,
                        "timestamp_s": NOW_S + 5,
                    }
                )
                assert settlement["reconciled"] is True
                assert settlement["halted"] is False
                assert settlement["outcome"] == AttemptOutcome.SUCCESS.value
            finally:
                worker.join(timeout=5.0)
