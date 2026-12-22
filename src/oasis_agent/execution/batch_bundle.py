"""Pure ABI encoding and typed intent specs for OasisBatchCycleExecutor batches.

This module has no RPC, key, signing, or broadcast surface. It binds multi-cycle
batch intents to explicit chain, executor address, executor runtime code hash,
optional Base Denim validity bounds, strict cycle path continuity, and exact
Solidity ABI calldata plus SHA-256 commitment.
"""

from dataclasses import asdict, dataclass

from eth_abi.abi import encode
from eth_hash.auto import keccak

from ..models.common import (
    canonical_json,
    normalize_hash32,
    sha256_hex,
)
from .atomic_bundle import (
    BPS_DENOMINATOR,
    UINT64_MAX,
    UINT160_MAX,
    UINT256_MAX,
    PrecheckGuardSpec,
    SwapLegSpec,
    _require_int_range,
    _require_nonzero_address,
)

MAX_CYCLES = 8
MIN_LEGS_PER_CYCLE = 2
MAX_LEGS_PER_CYCLE = 6
MAX_TOTAL_LEGS = 16

SWAP_LEG_TYPE = "(address,address,address,bool,uint160,uint24)"
CYCLE_SPEC_TYPE = f"(uint256,{SWAP_LEG_TYPE}[])"
EXECUTE_BATCH_TYPE = (
    f"(uint64,uint64,address,uint256,(address,uint160,uint160),{CYCLE_SPEC_TYPE}[])"
)
EXECUTE_BATCH_SIGNATURE = f"executeBatch({EXECUTE_BATCH_TYPE})"
EXECUTE_BATCH_SELECTOR: bytes = keccak(EXECUTE_BATCH_SIGNATURE.encode())[:4]

BATCH_EXECUTED_TOPIC0: str = (
    "0x" + keccak(b"BatchExecuted(uint64,address,uint8,uint256,address)").hex()
)
EARLY_ABORTED_TOPIC0: str = "0x" + keccak(b"EarlyAborted(uint64,address,uint160)").hex()


@dataclass(frozen=True, slots=True)
class StoragePredicate:
    """Read-only storage-slot equality predicate for Base Denim validity bounds."""

    address: str
    slot: str
    expected_value: str

    def __post_init__(self) -> None:
        address = _require_nonzero_address(self.address, "address")
        slot = normalize_hash32(self.slot, "slot")
        expected_value = normalize_hash32(self.expected_value, "expected_value")
        object.__setattr__(self, "address", address)
        object.__setattr__(self, "slot", slot)
        object.__setattr__(self, "expected_value", expected_value)


@dataclass(frozen=True, slots=True)
class BaseValidityPredicate:
    """Read-only intent spec for Base Denim `base_sendRawTransactionValidity` bounds."""

    block_number_max: int
    storage_predicates: tuple[StoragePredicate, ...] = ()

    def __post_init__(self) -> None:
        _require_int_range(self.block_number_max, "block_number_max", low=1, high=UINT64_MAX)
        preds = tuple(self.storage_predicates)
        if any(not isinstance(pred, StoragePredicate) for pred in preds):
            raise TypeError("every storage predicate must be a StoragePredicate")
        seen: set[tuple[str, str]] = set()
        for pred in preds:
            key = (pred.address, pred.slot)
            if key in seen:
                raise ValueError(f"duplicate storage predicate for {pred.address}:{pred.slot}")
            seen.add(key)
        object.__setattr__(self, "storage_predicates", preds)


@dataclass(frozen=True, slots=True)
class CycleSpec:
    """Single bounded arbitrage cycle inside a multi-cycle atomic batch."""

    initial_amount: int
    legs: tuple[SwapLegSpec, ...]

    def __post_init__(self) -> None:
        _require_int_range(self.initial_amount, "initial_amount", low=1, high=UINT256_MAX)
        legs = tuple(self.legs)
        if not MIN_LEGS_PER_CYCLE <= len(legs) <= MAX_LEGS_PER_CYCLE:
            raise ValueError(
                f"cycle requires between {MIN_LEGS_PER_CYCLE} and {MAX_LEGS_PER_CYCLE} swap legs"
            )
        if any(not isinstance(leg, SwapLegSpec) for leg in legs):
            raise TypeError("every leg must be a SwapLegSpec")
        if legs[0].token_in != legs[-1].token_out:
            raise ValueError("cycle legs must begin and end with the same token")
        for idx in range(len(legs) - 1):
            if legs[idx].token_out != legs[idx + 1].token_in:
                raise ValueError("cycle legs must form a contiguous token path")
        object.__setattr__(self, "legs", legs)


@dataclass(frozen=True, slots=True)
class BatchCycleIntent:
    """Validated, code-hash-pinned multi-cycle atomic arbitrage batch intent."""

    chain_id: int
    executor_address: str
    executor_code_hash: str
    nonce: int
    deadline: int
    profit_token: str
    min_net_profit: int
    guard: PrecheckGuardSpec
    cycles: tuple[CycleSpec, ...]
    validity: BaseValidityPredicate | None = None

    def __post_init__(self) -> None:
        _require_int_range(self.chain_id, "chain_id", low=1, high=UINT256_MAX)
        executor_address = _require_nonzero_address(self.executor_address, "executor_address")
        executor_code_hash = normalize_hash32(self.executor_code_hash, "executor_code_hash")
        if int(executor_code_hash, 16) == 0:
            raise ValueError("executor_code_hash must be nonzero")
        _require_int_range(self.nonce, "nonce", low=1, high=UINT64_MAX)
        _require_int_range(self.deadline, "deadline", low=1, high=UINT64_MAX)
        profit_token = _require_nonzero_address(self.profit_token, "profit_token")
        _require_int_range(self.min_net_profit, "min_net_profit", low=0, high=UINT256_MAX)
        if not isinstance(self.guard, PrecheckGuardSpec):
            raise TypeError("guard must be a PrecheckGuardSpec")
        if self.validity is not None and not isinstance(self.validity, BaseValidityPredicate):
            raise TypeError("validity must be a BaseValidityPredicate or None")

        cycles = tuple(self.cycles)
        if not 1 <= len(cycles) <= MAX_CYCLES:
            raise ValueError(f"batch requires between 1 and {MAX_CYCLES} cycles")
        if any(not isinstance(cycle, CycleSpec) for cycle in cycles):
            raise TypeError("every cycle must be a CycleSpec")

        total_legs = 0
        for cycle in cycles:
            total_legs += len(cycle.legs)
            if cycle.legs[0].token_in != profit_token or cycle.legs[-1].token_out != profit_token:
                raise ValueError("every cycle must begin and end with profit_token")
        if total_legs > MAX_TOTAL_LEGS:
            raise ValueError(f"batch exceeds max total legs ({MAX_TOTAL_LEGS})")

        object.__setattr__(self, "executor_address", executor_address)
        object.__setattr__(self, "executor_code_hash", executor_code_hash)
        object.__setattr__(self, "profit_token", profit_token)
        object.__setattr__(self, "cycles", cycles)

    @property
    def intent_hash(self) -> str:
        """Deterministic SHA-256 commitment over chain, pinned runtime, validity, and cycles."""
        return sha256_hex(canonical_json(asdict(self)))


def encode_execute_batch_calldata(intent: BatchCycleIntent) -> tuple[bytes, str]:
    """Encode `OasisBatchCycleExecutor.executeBatch` calldata and return `(calldata, sha256)`."""
    if not isinstance(intent, BatchCycleIntent):
        raise TypeError("intent must be a BatchCycleIntent")

    guard_tuple = (
        intent.guard.pool,
        intent.guard.min_sqrt_price_x96,
        intent.guard.max_sqrt_price_x96,
    )
    cycles_tuples = [
        (
            cycle.initial_amount,
            [
                (
                    leg.pool,
                    leg.token_in,
                    leg.token_out,
                    leg.zero_for_one,
                    leg.sqrt_price_limit_x96,
                    leg.v2_fee_bps,
                )
                for leg in cycle.legs
            ],
        )
        for cycle in intent.cycles
    ]
    batch_params = (
        intent.nonce,
        intent.deadline,
        intent.profit_token,
        intent.min_net_profit,
        guard_tuple,
        cycles_tuples,
    )
    raw_calldata = EXECUTE_BATCH_SELECTOR + encode([EXECUTE_BATCH_TYPE], [batch_params])
    return raw_calldata, sha256_hex(raw_calldata)


__all__ = [
    "BATCH_EXECUTED_TOPIC0",
    "BPS_DENOMINATOR",
    "CYCLE_SPEC_TYPE",
    "EARLY_ABORTED_TOPIC0",
    "EXECUTE_BATCH_SELECTOR",
    "EXECUTE_BATCH_SIGNATURE",
    "EXECUTE_BATCH_TYPE",
    "MAX_CYCLES",
    "MAX_LEGS_PER_CYCLE",
    "MAX_TOTAL_LEGS",
    "MIN_LEGS_PER_CYCLE",
    "SWAP_LEG_TYPE",
    "UINT64_MAX",
    "UINT160_MAX",
    "UINT256_MAX",
    "BaseValidityPredicate",
    "BatchCycleIntent",
    "CycleSpec",
    "PrecheckGuardSpec",
    "StoragePredicate",
    "SwapLegSpec",
    "encode_execute_batch_calldata",
]
