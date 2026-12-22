"""Unit tests for EIP-1153 multi-cycle batch bundle ABI encoding and validity specs."""

import json
import os
import shutil
import subprocess
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode
from eth_hash.auto import keccak

from oasis_agent.execution.batch_bundle import (
    BATCH_EXECUTED_TOPIC0,
    EARLY_ABORTED_TOPIC0,
    EXECUTE_BATCH_SELECTOR,
    EXECUTE_BATCH_SIGNATURE,
    EXECUTE_BATCH_TYPE,
    BaseValidityPredicate,
    BatchCycleIntent,
    CycleSpec,
    PrecheckGuardSpec,
    StoragePredicate,
    SwapLegSpec,
    encode_execute_batch_calldata,
)
from oasis_agent.models.common import ZERO_ADDRESS, sha256_hex

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPILED_BATCH_EXECUTOR_ABI = (
    REPO_ROOT / "contracts" / "out" / "OasisBatchCycleExecutor.sol" / "OasisBatchCycleExecutor.json"
)

EXECUTOR = "0x" + "11" * 20
EXECUTOR_CODE_HASH = "0x" + "aa" * 32
TOKEN_A = "0x" + "22" * 20
TOKEN_B = "0x" + "33" * 20
TOKEN_C = "0x" + "44" * 20
POOL_V3 = "0x" + "55" * 20
POOL_V2 = "0x" + "66" * 20
POOL_V3_ALT = "0x" + "77" * 20
SLOT_0 = "0x" + "00" * 32
SLOT_VAL = "0x" + "01" * 32
UINT160_SQRT_1 = 1 << 96


def _canonical_param_type(param: dict[str, Any]) -> str:
    raw_type: str = param["type"]
    if not raw_type.startswith("tuple"):
        return raw_type
    suffix = raw_type[len("tuple") :]
    inner = ",".join(_canonical_param_type(c) for c in param["components"])
    return f"({inner}){suffix}"


def _two_hop_cycle(initial_amount: int = 10**18) -> CycleSpec:
    return CycleSpec(
        initial_amount=initial_amount,
        legs=(
            SwapLegSpec(
                pool=POOL_V3,
                token_in=TOKEN_A,
                token_out=TOKEN_B,
                zero_for_one=True,
                sqrt_price_limit_x96=UINT160_SQRT_1 - 1,
                v2_fee_bps=0,
            ),
            SwapLegSpec(
                pool=POOL_V2,
                token_in=TOKEN_B,
                token_out=TOKEN_A,
                zero_for_one=False,
                sqrt_price_limit_x96=0,
                v2_fee_bps=30,
            ),
        ),
    )


def _sample_batch_intent() -> BatchCycleIntent:
    three_hop = CycleSpec(
        initial_amount=2 * 10**18,
        legs=(
            SwapLegSpec(
                pool=POOL_V3,
                token_in=TOKEN_A,
                token_out=TOKEN_B,
                zero_for_one=True,
                sqrt_price_limit_x96=UINT160_SQRT_1 - 1,
                v2_fee_bps=0,
            ),
            SwapLegSpec(
                pool=POOL_V3_ALT,
                token_in=TOKEN_B,
                token_out=TOKEN_C,
                zero_for_one=False,
                sqrt_price_limit_x96=UINT160_SQRT_1 + 1,
                v2_fee_bps=0,
            ),
            SwapLegSpec(
                pool=POOL_V2,
                token_in=TOKEN_C,
                token_out=TOKEN_A,
                zero_for_one=True,
                sqrt_price_limit_x96=0,
                v2_fee_bps=30,
            ),
        ),
    )
    return BatchCycleIntent(
        chain_id=8453,
        executor_address=EXECUTOR,
        executor_code_hash=EXECUTOR_CODE_HASH,
        nonce=9,
        deadline=1_700_000_060,
        profit_token=TOKEN_A,
        min_net_profit=10**16,
        guard=PrecheckGuardSpec(
            pool=POOL_V3,
            min_sqrt_price_x96=UINT160_SQRT_1 - 100,
            max_sqrt_price_x96=UINT160_SQRT_1 + 100,
        ),
        cycles=(_two_hop_cycle(10**18), three_hop),
        validity=BaseValidityPredicate(
            block_number_max=25_000_123,
            storage_predicates=(
                StoragePredicate(address=POOL_V3, slot=SLOT_0, expected_value=SLOT_VAL),
            ),
        ),
    )


def _load_compiled_abi_or_build(artifact_path: Path) -> dict[str, Any]:
    if not artifact_path.is_file():
        if os.environ.get("OASIS_REQUIRE_FOUNDRY_ARTIFACTS") == "1":
            raise FileNotFoundError(artifact_path)
        forge_bin = shutil.which("forge")
        if forge_bin is None:
            pytest.skip("Foundry absent in Python-only container; verified in contracts job")
        subprocess.run([forge_bin, "build", "--root", str(REPO_ROOT / "contracts")], check=True)
    loaded: dict[str, Any] = json.loads(artifact_path.read_text())
    return loaded


def test_compiled_abi_matches_execute_batch_selector_and_events() -> None:
    artifact = _load_compiled_abi_or_build(COMPILED_BATCH_EXECUTOR_ABI)
    abi = artifact["abi"]

    fn_entry = next(
        item for item in abi if item["type"] == "function" and item["name"] == "executeBatch"
    )
    compiled_sig = f"executeBatch({','.join(_canonical_param_type(p) for p in fn_entry['inputs'])})"
    assert compiled_sig == EXECUTE_BATCH_SIGNATURE
    compiled_selector = keccak(compiled_sig.encode())[:4]
    assert compiled_selector == EXECUTE_BATCH_SELECTOR
    assert artifact["methodIdentifiers"][compiled_sig] == EXECUTE_BATCH_SELECTOR.hex()

    early_entry = next(
        item for item in abi if item["type"] == "event" and item["name"] == "EarlyAborted"
    )
    early_sig = f"EarlyAborted({','.join(_canonical_param_type(p) for p in early_entry['inputs'])})"
    assert "0x" + keccak(early_sig.encode()).hex() == EARLY_ABORTED_TOPIC0

    exec_entry = next(
        item for item in abi if item["type"] == "event" and item["name"] == "BatchExecuted"
    )
    exec_sig = f"BatchExecuted({','.join(_canonical_param_type(p) for p in exec_entry['inputs'])})"
    assert "0x" + keccak(exec_sig.encode()).hex() == BATCH_EXECUTED_TOPIC0


def test_encode_execute_batch_calldata_round_trip_and_hash() -> None:
    intent = _sample_batch_intent()
    raw, digest = encode_execute_batch_calldata(intent)

    assert raw[:4] == EXECUTE_BATCH_SELECTOR
    assert digest == sha256_hex(raw)
    assert len(digest) == 64

    (decoded,) = decode([EXECUTE_BATCH_TYPE], raw[4:])
    nonce, deadline, profit_token, min_net_profit, guard, cycles = decoded
    assert nonce == intent.nonce
    assert deadline == intent.deadline
    assert profit_token.lower() == intent.profit_token
    assert min_net_profit == intent.min_net_profit
    assert guard == (
        intent.guard.pool,
        intent.guard.min_sqrt_price_x96,
        intent.guard.max_sqrt_price_x96,
    )
    assert len(cycles) == 2
    assert cycles[0][0] == 10**18
    assert len(cycles[0][1]) == 2
    assert cycles[1][0] == 2 * 10**18
    assert len(cycles[1][1]) == 3
    assert cycles[1][1][2][0].lower() == POOL_V2
    assert cycles[1][1][2][5] == 30


def test_batch_bundle_specs_normalize_and_enforce_invariants() -> None:
    intent = _sample_batch_intent()
    assert len(intent.intent_hash) == 64

    with pytest.raises(FrozenInstanceError):
        intent.nonce = 10  # type: ignore[misc]

    # Uppercase normalization on StoragePredicate.
    pred = StoragePredicate(
        address="0x" + "AB" * 20,
        slot="0x" + "CD" * 32,
        expected_value="0x" + "EF" * 32,
    )
    assert pred.address == "0x" + "ab" * 20
    assert pred.slot == "0x" + "cd" * 32
    assert pred.expected_value == "0x" + "ef" * 32

    # Duplicate storage predicate slot rejected.
    with pytest.raises(ValueError, match="duplicate storage predicate"):
        BaseValidityPredicate(block_number_max=100, storage_predicates=(pred, pred))

    # Zero block_number_max rejected.
    with pytest.raises(ValueError, match="block_number_max"):
        BaseValidityPredicate(block_number_max=0)

    # 0 cycles rejected.
    with pytest.raises(ValueError, match="1 and 8 cycles"):
        BatchCycleIntent(
            chain_id=8453,
            executor_address=EXECUTOR,
            executor_code_hash=EXECUTOR_CODE_HASH,
            nonce=1,
            deadline=100,
            profit_token=TOKEN_A,
            min_net_profit=0,
            guard=PrecheckGuardSpec(pool=ZERO_ADDRESS),
            cycles=(),
        )

    # 9 cycles rejected.
    with pytest.raises(ValueError, match="1 and 8 cycles"):
        BatchCycleIntent(
            chain_id=8453,
            executor_address=EXECUTOR,
            executor_code_hash=EXECUTOR_CODE_HASH,
            nonce=1,
            deadline=100,
            profit_token=TOKEN_A,
            min_net_profit=0,
            guard=PrecheckGuardSpec(pool=ZERO_ADDRESS),
            cycles=tuple(_two_hop_cycle() for _ in range(9)),
        )

    # 1 leg or 7 legs rejected.
    with pytest.raises(ValueError, match="2 and 6 swap legs"):
        CycleSpec(
            initial_amount=100,
            legs=(
                SwapLegSpec(pool=POOL_V3, token_in=TOKEN_A, token_out=TOKEN_B, zero_for_one=True),
            ),
        )

    seven_legs = (
        SwapLegSpec(pool=POOL_V3, token_in=TOKEN_A, token_out=TOKEN_B, zero_for_one=True),
        SwapLegSpec(pool=POOL_V2, token_in=TOKEN_B, token_out=TOKEN_A, zero_for_one=False),
        SwapLegSpec(pool=POOL_V3, token_in=TOKEN_A, token_out=TOKEN_B, zero_for_one=True),
        SwapLegSpec(pool=POOL_V2, token_in=TOKEN_B, token_out=TOKEN_A, zero_for_one=False),
        SwapLegSpec(pool=POOL_V3, token_in=TOKEN_A, token_out=TOKEN_B, zero_for_one=True),
        SwapLegSpec(pool=POOL_V2, token_in=TOKEN_B, token_out=TOKEN_A, zero_for_one=False),
        SwapLegSpec(pool=POOL_V3, token_in=TOKEN_A, token_out=TOKEN_B, zero_for_one=True),
    )
    with pytest.raises(ValueError, match="2 and 6 swap legs"):
        CycleSpec(initial_amount=100, legs=seven_legs)

    # > 16 total legs rejected (3 cycles * 6 legs = 18).
    six_leg_cycle = CycleSpec(initial_amount=100, legs=seven_legs[:6])
    with pytest.raises(ValueError, match="max total legs"):
        BatchCycleIntent(
            chain_id=8453,
            executor_address=EXECUTOR,
            executor_code_hash=EXECUTOR_CODE_HASH,
            nonce=1,
            deadline=100,
            profit_token=TOKEN_A,
            min_net_profit=0,
            guard=PrecheckGuardSpec(pool=ZERO_ADDRESS),
            cycles=(six_leg_cycle, six_leg_cycle, six_leg_cycle),
        )

    # Wrong profit token mismatch rejected.
    with pytest.raises(ValueError, match="profit_token"):
        BatchCycleIntent(
            chain_id=8453,
            executor_address=EXECUTOR,
            executor_code_hash=EXECUTOR_CODE_HASH,
            nonce=1,
            deadline=100,
            profit_token=TOKEN_C,
            min_net_profit=0,
            guard=PrecheckGuardSpec(pool=ZERO_ADDRESS),
            cycles=(_two_hop_cycle(),),
        )

    # Discontiguous path rejected.
    with pytest.raises(ValueError, match="contiguous"):
        CycleSpec(
            initial_amount=100,
            legs=(
                SwapLegSpec(pool=POOL_V3, token_in=TOKEN_A, token_out=TOKEN_B, zero_for_one=True),
                SwapLegSpec(pool=POOL_V2, token_in=TOKEN_C, token_out=TOKEN_A, zero_for_one=False),
            ),
        )
