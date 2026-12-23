"""Pure-integer offline competition analytics for Rocket Pool rETH ``TokensBurned`` panels.

Consumes a retained ``oasis.reth-burn-panel.v1`` panel (written by
``scripts/collect_reth_burn_panel.py``) and answers, without any network access:

- who wins rETH burns, at which base fee and at which burn size,
- how concentrated the competition is (integer HHI),
- whether winners look like resting-inventory burners or pure-atomic swap-and-burn bots,
- how much gas each style spends per minipool count, and how they bid priority fees.

It can also derive a :class:`GasProfile` for the regime engine from real receipts.

All wei, gas, and bps values are strict ``int``. Shares are floored and always reported with
their exact numerator and denominator. Malformed panels fail closed with ``ValueError`` or
``TypeError``. Zero network, key, signing, or broadcast authority: every output carries
``execution_eligible = False`` and ``release_permitted = False``.
"""

import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from eth_hash.auto import keccak

from oasis_agent.fastpath.inventory_regime import DEFAULT_REPLENISH_SWAP_GAS, GasProfile
from oasis_agent.models.common import canonical_json, sha256_hex

BURN_PANEL_SCHEMA: Final[str] = "oasis.reth-burn-panel.v1"
BURN_COMPETITION_SCHEMA: Final[str] = "oasis.reth-burn-competition.v1"
MAINNET_CHAIN_ID: Final[int] = 1

RETH_TOKEN: Final[str] = "0xae78736cd615f374d3085123a210448e74fc6393"
WETH: Final[str] = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
ETHER_DEPOSITED_TOPIC0: Final[str] = "0x" + keccak(b"EtherDeposited(address,uint256,uint256)").hex()
TOKENS_BURNED_TOPIC0: Final[str] = (
    "0x" + keccak(b"TokensBurned(address,uint256,uint256,uint256)").hex()
)

BPS_SCALE: Final[int] = 10_000
GWEI: Final[int] = 10**9
GAS_GAP_MIN_SAMPLES: Final[int] = 3
TOP_BURNERS_LIMIT: Final[int] = 20
MAX_PANEL_BYTES: Final[int] = 64 * 1024 * 1024

# Half-open [lower, upper) base-fee bands in wei; ``None`` is an unbounded upper edge.
BASE_FEE_BANDS_WEI: Final[tuple[tuple[int, int | None], ...]] = (
    (0, 50_000_000),
    (50_000_000, 100_000_000),
    (100_000_000, 200_000_000),
    (200_000_000, 400_000_000),
    (400_000_000, 800_000_000),
    (800_000_000, None),
)
BASE_FEE_BAND_LABELS: Final[tuple[str, ...]] = (
    "0-0.05gwei",
    "0.05-0.1gwei",
    "0.1-0.2gwei",
    "0.2-0.4gwei",
    "0.4-0.8gwei",
    "0.8gwei+",
)
# Half-open [lower, upper) burn-size buckets in rETH wei.
SIZE_BUCKETS_WEI: Final[tuple[tuple[int, int | None], ...]] = (
    (0, 10**16),
    (10**16, 10**17),
    (10**17, 10**18),
    (10**18, 10**19),
    (10**19, None),
)
SIZE_BUCKET_LABELS: Final[tuple[str, ...]] = (
    "0-0.01reth",
    "0.01-0.1reth",
    "0.1-1reth",
    "1-10reth",
    "10reth+",
)

_TOP_LEVEL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "chain_id",
        "source",
        "head_block",
        "head_block_hash",
        "from_block",
        "to_block",
        "retrieved_at",
        "requests_used",
        "rpc_cost_usd",
        "fault",
        "tracked_burner",
        "burns",
        "receipts",
        "trace_probe",
        "evidence",
        "execution_eligible",
        "release_permitted",
        "panel_sha256",
    }
)
_BURN_KEYS: Final[frozenset[str]] = frozenset(
    {
        "block_number",
        "tx_hash",
        "tx_index",
        "log_index",
        "burner",
        "reth_wei",
        "eth_wei",
        "base_fee_wei",
    }
)
_RECEIPT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "tx_hash",
        "block_number",
        "status",
        "from",
        "to",
        "gas_used",
        "effective_gas_price_wei",
        "base_fee_wei",
        "priority_fee_wei",
        "logs",
    }
)
_LOG_KEYS: Final[frozenset[str]] = frozenset({"address", "topic0"})
_FAULT_KEYS: Final[frozenset[str]] = frozenset({"stage", "error_type", "detail"})
_TRACE_KEYS: Final[frozenset[str]] = frozenset(
    {"status", "tx_hash", "coinbase_transfer_wei", "detail"}
)
_TRACE_STATUSES: Final[frozenset[str]] = frozenset({"skipped", "supported", "unsupported"})
_EVIDENCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "method",
        "status_code",
        "request_sha256",
        "response_sha256",
        "request_path",
        "response_path",
    }
)

_ADDRESS_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-f]{40}")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-f]{64}")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"0|[1-9][0-9]*")


class BurnerClass(StrEnum):
    """Structural execution style inferred from sampled burn receipts."""

    INVENTORY_LIKE = "inventory_like"
    ATOMIC_LIKE = "atomic_like"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class BurnRecord:
    """One decoded ``TokensBurned`` log from the rETH token contract."""

    block_number: int
    tx_hash: str
    tx_index: int
    log_index: int
    burner: str
    reth_wei: int
    eth_wei: int
    base_fee_wei: int | None


@dataclass(frozen=True, slots=True)
class ReceiptLog:
    """Address and topic0 of one receipt log."""

    address: str
    topic0: str | None


@dataclass(frozen=True, slots=True)
class ReceiptRecord:
    """One sampled burn transaction receipt."""

    tx_hash: str
    block_number: int
    status: int
    from_address: str
    to_address: str | None
    gas_used: int
    effective_gas_price_wei: int
    base_fee_wei: int | None
    priority_fee_wei: int | None
    logs: tuple[ReceiptLog, ...]


@dataclass(frozen=True, slots=True)
class PanelFault:
    """One-shot collector stop reason retained on a partial panel."""

    stage: str
    error_type: str
    detail: str


@dataclass(frozen=True, slots=True)
class TraceProbe:
    """Result of the optional single ``debug_traceTransaction`` probe."""

    status: str
    tx_hash: str | None
    coinbase_transfer_wei: int | None
    detail: str


@dataclass(frozen=True, slots=True)
class BurnPanel:
    """Validated, immutable ``oasis.reth-burn-panel.v1`` panel."""

    schema: str
    chain_id: int
    source: str
    head_block: int
    head_block_hash: str
    from_block: int
    to_block: int
    retrieved_at: str
    requests_used: int
    rpc_cost_usd: str
    fault: PanelFault | None
    tracked_burner: str
    burns: tuple[BurnRecord, ...]
    receipts: tuple[ReceiptRecord, ...]
    trace_probe: TraceProbe
    evidence_count: int
    panel_sha256: str


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _require_mapping(value: object, name: str, keys: frozenset[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be an object")
    actual = set(value)
    if not all(isinstance(key, str) for key in actual):
        raise TypeError(f"{name} keys must be strings")
    missing = sorted(keys - actual)
    unknown = sorted(actual - keys)
    if missing:
        raise ValueError(f"{name} missing keys: {missing}")
    if unknown:
        raise ValueError(f"{name} has unknown keys: {unknown}")
    return value


def _require_list(value: object, name: str) -> list[Any]:
    if not isinstance(value, list):
        raise TypeError(f"{name} must be a list")
    return value


def _require_int(value: object, name: str, *, positive: bool = False) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    if positive and value == 0:
        raise ValueError(f"{name} must be positive")
    return value


def _require_str(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    return value


def _require_bool_false(value: object, name: str) -> None:
    if value is not False:
        raise ValueError(f"{name} must be false")


def _require_address(value: object, name: str) -> str:
    text = _require_str(value, name)
    if _ADDRESS_RE.fullmatch(text) is None:
        raise ValueError(f"{name} must be a lowercase 0x-prefixed 20-byte address")
    return text


def _require_hash32(value: object, name: str) -> str:
    text = _require_str(value, name)
    if _HASH32_RE.fullmatch(text) is None:
        raise ValueError(f"{name} must be a lowercase 0x-prefixed 32-byte hash")
    return text


def _require_decimal(value: object, name: str) -> int:
    text = _require_str(value, name)
    if _DECIMAL_RE.fullmatch(text) is None:
        raise ValueError(f"{name} must be a canonical non-negative decimal string")
    return int(text)


def _optional_decimal(value: object, name: str) -> int | None:
    return None if value is None else _require_decimal(value, name)


def _reject_json_constant(token: str) -> object:
    raise ValueError(f"panel contains non-finite JSON constant {token}")


def _reject_json_float(token: str) -> object:
    raise ValueError(f"panel contains float literal {token}; integers only")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"panel contains duplicate JSON key {key!r}")
        result[key] = value
    return result


def compute_panel_sha256(raw: Mapping[str, Any]) -> str:
    """Return sha256 of canonical JSON over every panel key except ``panel_sha256``."""
    body = {key: value for key, value in raw.items() if key != "panel_sha256"}
    return sha256_hex(canonical_json(body))


def _read_panel_file(path: Path) -> Mapping[str, Any]:
    if path.is_symlink():
        raise ValueError(f"refusing symlink panel path: {path}")
    if not path.is_file():
        raise ValueError(f"panel file not found: {path}")
    raw = path.read_bytes()
    if len(raw) > MAX_PANEL_BYTES:
        raise ValueError("panel exceeds bounded byte limit")
    parsed = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_json_constant,
        parse_float=_reject_json_float,
    )
    if not isinstance(parsed, dict):
        raise TypeError("panel root must be an object")
    return parsed


def _parse_burn(index: int, item: object, from_block: int, to_block: int) -> BurnRecord:
    name = f"burns[{index}]"
    burn = _require_mapping(item, name, _BURN_KEYS)
    block_number = _require_int(burn["block_number"], f"{name}.block_number")
    if not from_block <= block_number <= to_block:
        raise ValueError(f"{name}.block_number outside [from_block, to_block]")
    return BurnRecord(
        block_number=block_number,
        tx_hash=_require_hash32(burn["tx_hash"], f"{name}.tx_hash"),
        tx_index=_require_int(burn["tx_index"], f"{name}.tx_index"),
        log_index=_require_int(burn["log_index"], f"{name}.log_index"),
        burner=_require_address(burn["burner"], f"{name}.burner"),
        reth_wei=_require_decimal(burn["reth_wei"], f"{name}.reth_wei"),
        eth_wei=_require_decimal(burn["eth_wei"], f"{name}.eth_wei"),
        base_fee_wei=_optional_decimal(burn["base_fee_wei"], f"{name}.base_fee_wei"),
    )


def _parse_receipt(index: int, item: object) -> ReceiptRecord:
    name = f"receipts[{index}]"
    receipt = _require_mapping(item, name, _RECEIPT_KEYS)
    status = _require_int(receipt["status"], f"{name}.status")
    if status != 1:
        raise ValueError(f"{name}.status must be 1 for a tx that emitted TokensBurned")
    logs: list[ReceiptLog] = []
    for log_index, log_item in enumerate(_require_list(receipt["logs"], f"{name}.logs")):
        log_name = f"{name}.logs[{log_index}]"
        log = _require_mapping(log_item, log_name, _LOG_KEYS)
        topic0 = log["topic0"]
        logs.append(
            ReceiptLog(
                address=_require_address(log["address"], f"{log_name}.address"),
                topic0=None if topic0 is None else _require_hash32(topic0, f"{log_name}.topic0"),
            )
        )
    if not any(log.address == RETH_TOKEN and log.topic0 == TOKENS_BURNED_TOPIC0 for log in logs):
        raise ValueError(f"{name} has no rETH TokensBurned log")
    to_value = receipt["to"]
    effective = _require_decimal(
        receipt["effective_gas_price_wei"], f"{name}.effective_gas_price_wei"
    )
    base_fee = _optional_decimal(receipt["base_fee_wei"], f"{name}.base_fee_wei")
    priority = _optional_decimal(receipt["priority_fee_wei"], f"{name}.priority_fee_wei")
    if base_fee is not None and effective < base_fee:
        raise ValueError(f"{name}.effective_gas_price_wei below base_fee_wei")
    if priority is not None and priority > effective:
        raise ValueError(f"{name}.priority_fee_wei exceeds effective_gas_price_wei")
    return ReceiptRecord(
        tx_hash=_require_hash32(receipt["tx_hash"], f"{name}.tx_hash"),
        block_number=_require_int(receipt["block_number"], f"{name}.block_number"),
        status=status,
        from_address=_require_address(receipt["from"], f"{name}.from"),
        to_address=None if to_value is None else _require_address(to_value, f"{name}.to"),
        gas_used=_require_int(receipt["gas_used"], f"{name}.gas_used", positive=True),
        effective_gas_price_wei=effective,
        base_fee_wei=base_fee,
        priority_fee_wei=priority,
        logs=tuple(logs),
    )


def _parse_evidence(items: list[Any]) -> int:
    seen_ids: set[int] = set()
    for index, item in enumerate(items):
        name = f"evidence[{index}]"
        entry = _require_mapping(item, name, _EVIDENCE_KEYS)
        entry_id = _require_int(entry["id"], f"{name}.id")
        if entry_id in seen_ids:
            raise ValueError(f"{name}.id duplicates an earlier evidence id")
        seen_ids.add(entry_id)
        _require_str(entry["method"], f"{name}.method")
        _require_int(entry["status_code"], f"{name}.status_code")
        for key in ("request_sha256", "response_sha256"):
            digest = _require_str(entry[key], f"{name}.{key}")
            if _SHA256_RE.fullmatch(digest) is None:
                raise ValueError(f"{name}.{key} must be lowercase sha256 hex")
        for key in ("request_path", "response_path"):
            _require_str(entry[key], f"{name}.{key}")
    return len(items)


def _validate_cross_references(
    burns: Sequence[BurnRecord], receipts: Sequence[ReceiptRecord]
) -> None:
    seen_logs: set[tuple[str, int]] = set()
    tx_location: dict[str, tuple[int, int]] = {}
    tx_base_fee: dict[str, int | None] = {}
    for burn in burns:
        key = (burn.tx_hash, burn.log_index)
        if key in seen_logs:
            raise ValueError(f"duplicate burn (tx_hash, log_index): {key}")
        seen_logs.add(key)
        location = (burn.block_number, burn.tx_index)
        previous = tx_location.setdefault(burn.tx_hash, location)
        if previous != location:
            raise ValueError(f"burn tx {burn.tx_hash} has conflicting block/tx_index")
        if tx_base_fee.setdefault(burn.tx_hash, burn.base_fee_wei) != burn.base_fee_wei:
            raise ValueError(f"burn tx {burn.tx_hash} has conflicting base_fee_wei")
    seen_receipts: set[str] = set()
    for receipt in receipts:
        if receipt.tx_hash in seen_receipts:
            raise ValueError(f"duplicate receipt tx_hash: {receipt.tx_hash}")
        seen_receipts.add(receipt.tx_hash)
        if receipt.tx_hash not in tx_location:
            raise ValueError(f"receipt {receipt.tx_hash} does not match any burn")
        if tx_location[receipt.tx_hash][0] != receipt.block_number:
            raise ValueError(f"receipt {receipt.tx_hash} block_number conflicts with burn")
        burn_fee = tx_base_fee[receipt.tx_hash]
        if (
            burn_fee is not None
            and receipt.base_fee_wei is not None
            and burn_fee != receipt.base_fee_wei
        ):
            raise ValueError(f"receipt {receipt.tx_hash} base_fee_wei conflicts with burn")


def load_burn_panel(path_or_dict: str | Path | Mapping[str, Any]) -> BurnPanel:
    """Load and fully validate a panel from a file path or an already-parsed mapping."""
    if isinstance(path_or_dict, (str, Path)):
        raw = _read_panel_file(Path(path_or_dict))
    elif isinstance(path_or_dict, Mapping):
        raw = path_or_dict
    else:
        raise TypeError("path_or_dict must be a path or a mapping")
    panel = _require_mapping(raw, "panel", _TOP_LEVEL_KEYS)

    if panel["schema"] != BURN_PANEL_SCHEMA:
        raise ValueError(f"unsupported panel schema: {panel['schema']!r}")
    chain_id = _require_int(panel["chain_id"], "chain_id")
    if chain_id != MAINNET_CHAIN_ID:
        raise ValueError("chain_id must be 1 (Ethereum mainnet)")
    _require_bool_false(panel["execution_eligible"], "execution_eligible")
    _require_bool_false(panel["release_permitted"], "release_permitted")

    declared_sha = _require_str(panel["panel_sha256"], "panel_sha256")
    if _SHA256_RE.fullmatch(declared_sha) is None:
        raise ValueError("panel_sha256 must be lowercase sha256 hex")
    if compute_panel_sha256(panel) != declared_sha:
        raise ValueError("panel_sha256 mismatch")

    head_block = _require_int(panel["head_block"], "head_block")
    from_block = _require_int(panel["from_block"], "from_block")
    to_block = _require_int(panel["to_block"], "to_block")
    if not from_block <= to_block <= head_block:
        raise ValueError("require from_block <= to_block <= head_block")

    fault: PanelFault | None = None
    if panel["fault"] is not None:
        fault_map = _require_mapping(panel["fault"], "fault", _FAULT_KEYS)
        fault = PanelFault(
            stage=_require_str(fault_map["stage"], "fault.stage"),
            error_type=_require_str(fault_map["error_type"], "fault.error_type"),
            detail=_require_str(fault_map["detail"], "fault.detail"),
        )

    trace_map = _require_mapping(panel["trace_probe"], "trace_probe", _TRACE_KEYS)
    trace_status = _require_str(trace_map["status"], "trace_probe.status")
    if trace_status not in _TRACE_STATUSES:
        raise ValueError(f"trace_probe.status invalid: {trace_status!r}")
    trace_tx = trace_map["tx_hash"]
    trace = TraceProbe(
        status=trace_status,
        tx_hash=None if trace_tx is None else _require_hash32(trace_tx, "trace_probe.tx_hash"),
        coinbase_transfer_wei=_optional_decimal(
            trace_map["coinbase_transfer_wei"], "trace_probe.coinbase_transfer_wei"
        ),
        detail=_require_str(trace_map["detail"], "trace_probe.detail"),
    )

    burns = tuple(
        _parse_burn(index, item, from_block, to_block)
        for index, item in enumerate(_require_list(panel["burns"], "burns"))
    )
    receipts = tuple(
        _parse_receipt(index, item)
        for index, item in enumerate(_require_list(panel["receipts"], "receipts"))
    )
    _validate_cross_references(burns, receipts)

    return BurnPanel(
        schema=BURN_PANEL_SCHEMA,
        chain_id=chain_id,
        source=_require_str(panel["source"], "source"),
        head_block=head_block,
        head_block_hash=_require_hash32(panel["head_block_hash"], "head_block_hash"),
        from_block=from_block,
        to_block=to_block,
        retrieved_at=_require_str(panel["retrieved_at"], "retrieved_at"),
        requests_used=_require_int(panel["requests_used"], "requests_used"),
        rpc_cost_usd=_require_str(panel["rpc_cost_usd"], "rpc_cost_usd"),
        fault=fault,
        tracked_burner=_require_address(panel["tracked_burner"], "tracked_burner"),
        burns=burns,
        receipts=receipts,
        trace_probe=trace,
        evidence_count=_parse_evidence(_require_list(panel["evidence"], "evidence")),
        panel_sha256=declared_sha,
    )


# ---------------------------------------------------------------------------
# Classification and integer statistics
# ---------------------------------------------------------------------------


def classify_receipt(receipt: ReceiptRecord) -> BurnerClass:
    """Classify one receipt: any non-rETH log address means an atomic-style transaction."""
    if any(log.address != RETH_TOKEN for log in receipt.logs):
        return BurnerClass.ATOMIC_LIKE
    return BurnerClass.INVENTORY_LIKE


def estimate_minipool_count(receipt: ReceiptRecord) -> int:
    """Count rETH ``EtherDeposited`` logs in a burn receipt."""
    return sum(
        1
        for log in receipt.logs
        if log.address == RETH_TOKEN and log.topic0 == ETHER_DEPOSITED_TOPIC0
    )


def _receipts_by_burner(panel: BurnPanel) -> dict[str, list[ReceiptRecord]]:
    burners_by_tx: dict[str, set[str]] = defaultdict(set)
    for burn in panel.burns:
        burners_by_tx[burn.tx_hash].add(burn.burner)
    result: dict[str, list[ReceiptRecord]] = defaultdict(list)
    for receipt in panel.receipts:
        for burner in sorted(burners_by_tx[receipt.tx_hash]):
            result[burner].append(receipt)
    return result


def classify_burners(panel: BurnPanel) -> dict[str, BurnerClass]:
    """Majority receipt class per burner; ties and unsampled burners are ``UNKNOWN``."""
    by_burner = _receipts_by_burner(panel)
    result: dict[str, BurnerClass] = {}
    for burner in sorted({burn.burner for burn in panel.burns}):
        votes = Counter(classify_receipt(receipt) for receipt in by_burner.get(burner, ()))
        inventory = votes[BurnerClass.INVENTORY_LIKE]
        atomic = votes[BurnerClass.ATOMIC_LIKE]
        if inventory > atomic:
            result[burner] = BurnerClass.INVENTORY_LIKE
        elif atomic > inventory:
            result[burner] = BurnerClass.ATOMIC_LIKE
        else:
            result[burner] = BurnerClass.UNKNOWN
    return result


def _bucket_index(value: int, bounds: Sequence[tuple[int, int | None]]) -> int:
    for index, (lower, upper) in enumerate(bounds):
        if lower <= value and (upper is None or value < upper):
            return index
    raise ValueError(f"value {value} outside configured buckets")


def assign_base_fee_band(base_fee_wei: int) -> int:
    """Return the index into ``BASE_FEE_BANDS_WEI`` for a non-negative base fee."""
    return _bucket_index(_require_int(base_fee_wei, "base_fee_wei"), BASE_FEE_BANDS_WEI)


def assign_size_bucket(reth_wei: int) -> int:
    """Return the index into ``SIZE_BUCKETS_WEI`` for a non-negative rETH amount."""
    return _bucket_index(_require_int(reth_wei, "reth_wei"), SIZE_BUCKETS_WEI)


def nearest_rank(sorted_values: Sequence[int], percentile: int) -> int:
    """Nearest-rank percentile: ``sorted[ceil(p * n / 100) - 1]`` with rank floored at 1."""
    if not sorted_values:
        raise ValueError("nearest_rank requires at least one value")
    pct = _require_int(percentile, "percentile")
    if pct > 100:
        raise ValueError("percentile must be in 0..100")
    rank = max(1, -(-(pct * len(sorted_values)) // 100))
    return sorted_values[rank - 1]


def integer_stats(values: Iterable[int], *, as_decimal_str: bool = False) -> dict[str, Any]:
    """Return ``n``, ``min``, ``p25``, ``median``, ``p75``, ``max`` (nearest-rank)."""
    ordered = sorted(values)
    if not ordered:
        return {"n": 0, "min": None, "p25": None, "median": None, "p75": None, "max": None}

    def fmt(value: int) -> int | str:
        return str(value) if as_decimal_str else value

    return {
        "n": len(ordered),
        "min": fmt(ordered[0]),
        "p25": fmt(nearest_rank(ordered, 25)),
        "median": fmt(nearest_rank(ordered, 50)),
        "p75": fmt(nearest_rank(ordered, 75)),
        "max": fmt(ordered[-1]),
    }


def _share(count: int, total: int) -> dict[str, int | None]:
    return {
        "numerator": count,
        "denominator": total,
        "share_bps": (count * BPS_SCALE) // total if total > 0 else None,
    }


def _top_burner(counts: Counter[str]) -> tuple[str, int] | None:
    if not counts:
        return None
    return min(counts.items(), key=lambda item: (-item[1], item[0]))


def _segment_summary(
    burns: Sequence[BurnRecord], classes: Mapping[str, BurnerClass], tracked: str
) -> dict[str, Any]:
    total = len(burns)
    counts: Counter[str] = Counter(burn.burner for burn in burns)
    top = _top_burner(counts)
    class_counts: Counter[BurnerClass] = Counter(classes[burn.burner] for burn in burns)
    return {
        "burns": total,
        "unique_burners": len(counts),
        "reth_wei": str(sum(burn.reth_wei for burn in burns)),
        "top_burner": None if top is None else top[0],
        "top_burner_share": _share(0 if top is None else top[1], total),
        "tracked_burner_share": _share(counts[tracked], total),
        "share_by_class": {cls.value: _share(class_counts[cls], total) for cls in BurnerClass},
    }


def _bounds_entry(label: str, lower: int, upper: int | None) -> dict[str, Any]:
    return {
        "label": label,
        "lower_wei": str(lower),
        "upper_wei": None if upper is None else str(upper),
    }


def _gas_samples(panel: BurnPanel) -> dict[tuple[BurnerClass, int], list[int]]:
    samples: dict[tuple[BurnerClass, int], list[int]] = defaultdict(list)
    for receipt in panel.receipts:
        key = (classify_receipt(receipt), estimate_minipool_count(receipt))
        samples[key].append(receipt.gas_used)
    return samples


def _fee_profile(receipts: Sequence[ReceiptRecord]) -> dict[str, Any]:
    priority = [r.priority_fee_wei for r in receipts if r.priority_fee_wei is not None]
    return {
        "receipts": len(receipts),
        "priority_fee_known": len(priority),
        "zero_priority_fee": sum(1 for value in priority if value == 0),
        "zero_priority_fee_share": _share(
            sum(1 for value in priority if value == 0), len(priority)
        ),
        "priority_fee_wei": integer_stats(priority, as_decimal_str=True),
        "effective_gas_price_wei": integer_stats(
            (r.effective_gas_price_wei for r in receipts), as_decimal_str=True
        ),
    }


def compute_competition_report(panel: BurnPanel) -> dict[str, Any]:
    """Build the JSON-safe integer competition report for a validated panel."""
    if not isinstance(panel, BurnPanel):
        raise TypeError("panel must be a BurnPanel")
    classes = classify_burners(panel)
    tracked = panel.tracked_burner
    burns = panel.burns
    total = len(burns)

    counts: Counter[str] = Counter(burn.burner for burn in burns)
    reth_by_burner: Counter[str] = Counter()
    eth_by_burner: Counter[str] = Counter()
    for burn in burns:
        reth_by_burner[burn.burner] += burn.reth_wei
        eth_by_burner[burn.burner] += burn.eth_wei
    receipts_by_burner = _receipts_by_burner(panel)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], -reth_by_burner[item[0]], item[0]))
    share_bps_all = [(count * BPS_SCALE) // total for _, count in ranked] if total else []
    top_burners = [
        {
            "rank": rank,
            "burner": burner,
            "burns": count,
            "share": _share(count, total),
            "reth_wei": str(reth_by_burner[burner]),
            "eth_wei": str(eth_by_burner[burner]),
            "class": classes[burner].value,
            "sampled_receipts": len(receipts_by_burner.get(burner, ())),
            "is_tracked": burner == tracked,
        }
        for rank, (burner, count) in enumerate(ranked[:TOP_BURNERS_LIMIT], start=1)
    ]

    band_groups: list[list[BurnRecord]] = [[] for _ in BASE_FEE_BANDS_WEI]
    missing_fee: list[BurnRecord] = []
    size_groups: list[list[BurnRecord]] = [[] for _ in SIZE_BUCKETS_WEI]
    for burn in burns:
        if burn.base_fee_wei is None:
            missing_fee.append(burn)
        else:
            band_groups[assign_base_fee_band(burn.base_fee_wei)].append(burn)
        size_groups[assign_size_bucket(burn.reth_wei)].append(burn)

    base_fee_bands = [
        _bounds_entry(label, lower, upper) | _segment_summary(group, classes, tracked)
        for label, (lower, upper), group in zip(
            BASE_FEE_BAND_LABELS, BASE_FEE_BANDS_WEI, band_groups, strict=True
        )
    ]
    size_buckets = [
        _bounds_entry(label, lower, upper) | _segment_summary(group, classes, tracked)
        for label, (lower, upper), group in zip(
            SIZE_BUCKET_LABELS, SIZE_BUCKETS_WEI, size_groups, strict=True
        )
    ]

    tracked_burns = [burn for burn in burns if burn.burner == tracked]
    tracked_size_distribution = {
        "burns": len(tracked_burns),
        "reth_wei": integer_stats((b.reth_wei for b in tracked_burns), as_decimal_str=True),
        "buckets": [
            {
                "label": label,
                "share": _share(
                    sum(1 for b in tracked_burns if assign_size_bucket(b.reth_wei) == index),
                    len(tracked_burns),
                ),
            }
            for index, label in enumerate(SIZE_BUCKET_LABELS)
        ],
    }

    samples = _gas_samples(panel)
    gas_by_class_minipool = [
        {"class": cls.value, "minipool_count": minipools} | integer_stats(values)
        for (cls, minipools), values in sorted(samples.items(), key=lambda kv: kv[0])
    ]
    gas_gap = []
    for minipools in sorted({minipools for _, minipools in samples}):
        inventory = integer_stats(samples.get((BurnerClass.INVENTORY_LIKE, minipools), []))
        atomic = integer_stats(samples.get((BurnerClass.ATOMIC_LIKE, minipools), []))
        sufficient = inventory["n"] >= GAS_GAP_MIN_SAMPLES and atomic["n"] >= GAS_GAP_MIN_SAMPLES
        gas_gap.append(
            {
                "minipool_count": minipools,
                "inventory_n": inventory["n"],
                "atomic_n": atomic["n"],
                "inventory_median_gas": inventory["median"],
                "atomic_median_gas": atomic["median"],
                "atomic_minus_inventory_gas": (
                    atomic["median"] - inventory["median"] if sufficient else None
                ),
                "status": "ok" if sufficient else "insufficient_samples",
            }
        )

    receipt_classes: dict[BurnerClass, list[ReceiptRecord]] = defaultdict(list)
    for receipt in panel.receipts:
        receipt_classes[classify_receipt(receipt)].append(receipt)
    priority_fees = {
        cls.value: _fee_profile(receipt_classes.get(cls, []))
        for cls in (BurnerClass.INVENTORY_LIKE, BurnerClass.ATOMIC_LIKE)
    }
    priority_fees["tracked_burner"] = _fee_profile(receipts_by_burner.get(tracked, []))

    class_burner_counts: Counter[BurnerClass] = Counter(classes.values())
    class_burn_counts: Counter[BurnerClass] = Counter(classes[b.burner] for b in burns)
    minipool_distribution: Counter[int] = Counter(
        estimate_minipool_count(receipt) for receipt in panel.receipts
    )
    trace = panel.trace_probe
    return {
        "panel_sha256": panel.panel_sha256,
        "window": {
            "chain_id": panel.chain_id,
            "head_block": panel.head_block,
            "head_block_hash": panel.head_block_hash,
            "from_block": panel.from_block,
            "to_block": panel.to_block,
            "retrieved_at": panel.retrieved_at,
            "source": panel.source,
        },
        "fault": (
            None
            if panel.fault is None
            else {
                "stage": panel.fault.stage,
                "error_type": panel.fault.error_type,
                "detail": panel.fault.detail,
            }
        ),
        "partial_panel": panel.fault is not None,
        "tracked_burner": tracked,
        "totals": {
            "burns": total,
            "unique_burners": len(counts),
            "reth_wei": str(sum(b.reth_wei for b in burns)),
            "eth_wei": str(sum(b.eth_wei for b in burns)),
            "receipts_sampled": len(panel.receipts),
            "evidence_records": panel.evidence_count,
        },
        "burns_missing_base_fee": len(missing_fee),
        "top_burners": top_burners,
        "hhi_bps": sum(bps * bps for bps in share_bps_all) // BPS_SCALE,
        "hhi_exact": {
            "numerator": sum(count * count for count in counts.values()) * BPS_SCALE,
            "denominator": total * total,
        },
        "class_summary": {
            cls.value: {
                "burners": class_burner_counts[cls],
                "burn_share": _share(class_burn_counts[cls], total),
            }
            for cls in BurnerClass
        },
        "base_fee_bands": base_fee_bands,
        "unknown_base_fee": _segment_summary(missing_fee, classes, tracked),
        "size_buckets": size_buckets,
        "tracked_burner_size_distribution": tracked_size_distribution,
        "minipool_distribution": {
            str(minipools): count for minipools, count in sorted(minipool_distribution.items())
        },
        "gas_by_class_minipool": gas_by_class_minipool,
        "gas_gap_by_minipool": gas_gap,
        "priority_fees": priority_fees,
        "trace_probe": {
            "status": trace.status,
            "tx_hash": trace.tx_hash,
            "coinbase_transfer_wei": (
                None if trace.coinbase_transfer_wei is None else str(trace.coinbase_transfer_wei)
            ),
            "detail": trace.detail,
        },
        "execution_eligible": False,
        "release_permitted": False,
    }


def calibrate_gas_profile_from_panel(
    panel: BurnPanel, minipool_count: int, *, min_samples: int = GAS_GAP_MIN_SAMPLES
) -> GasProfile | None:
    """Derive a :class:`GasProfile` from inventory/atomic receipt medians, or ``None``.

    Returns ``None`` when either class has fewer than ``min_samples`` receipts at
    ``minipool_count`` or when the atomic median is below the inventory median.
    """
    if not isinstance(panel, BurnPanel):
        raise TypeError("panel must be a BurnPanel")
    minipools = _require_int(minipool_count, "minipool_count")
    required = _require_int(min_samples, "min_samples", positive=True)
    samples = _gas_samples(panel)
    inventory = sorted(samples.get((BurnerClass.INVENTORY_LIKE, minipools), []))
    atomic = sorted(samples.get((BurnerClass.ATOMIC_LIKE, minipools), []))
    if len(inventory) < required or len(atomic) < required:
        return None
    inventory_median = nearest_rank(inventory, 50)
    atomic_median = nearest_rank(atomic, 50)
    if atomic_median < inventory_median:
        return None
    return GasProfile(
        atomic_gas=atomic_median,
        inventory_gas=inventory_median,
        replenish_swap_gas=DEFAULT_REPLENISH_SWAP_GAS,
    )
