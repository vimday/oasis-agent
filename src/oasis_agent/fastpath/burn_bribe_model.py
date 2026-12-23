"""Pure-integer empirical builder bribe model for Rocket Pool rETH burn traces.

Consumes a retained ``oasis.reth-burn-bribe-traces.v1`` artifact (written by
``scripts/collect_reth_burn_bribe_traces.py``), validates its schema, cross-references, integer
accounting invariants, and ``trace_sha256`` fail-closed, and fits empirical builder-payment and
gas-by-traced-minipool-count distributions using nearest-rank integer quantiles.

Economics (strict integer wei/bps, conservative cost rounding):

- Every cell reports nearest-rank ``p25``/``p50``/``p75``/``p90`` of ``coinbase_transfer_wei``,
  ``priority_fee_paid_wei``, ``total_builder_payment_wei``,
  ``builder_payment_bps_of_eth_redeemed``, and ``coinbase_share_of_builder_bps``.
- ``estimate_required_builder_payment_wei`` uses deterministic hierarchical fallback
  (``cell -> class -> global``) and returns
  ``max(total_builder_payment_wei[q], ceil(eth_redeemed_wei * bps[q] / 10_000))``
  so sub-1-bps payments never round down to zero cost while larger burns scale proportionally.

Zero network, key, signing, or broadcast authority: every output carries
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

from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    BPS_SCALE,
    MAINNET_CHAIN_ID,
    SIZE_BUCKET_LABELS,
    BurnerClass,
    assign_base_fee_band,
    assign_size_bucket,
    nearest_rank,
)
from oasis_agent.models.common import canonical_json, sha256_hex

BRIBE_TRACES_SCHEMA: Final[str] = "oasis.reth-burn-bribe-traces.v1"
BRIBE_MODEL_SCHEMA: Final[str] = "oasis.reth-burn-bribe-model.v1"
ALL_LABEL: Final[str] = "all"
MAX_TRACES_BYTES: Final[int] = 64 * 1024 * 1024
MINIPOOL_BUCKETS: Final[tuple[str, ...]] = ("0d", "1d", "2d", "3d+")
KNOWN_VENUES: Final[frozenset[str]] = frozenset(
    {"ekubo", "univ4", "univ3_001", "univ3_005", "fluid", "morpho", "inventory_only"}
)

_TOP_LEVEL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "chain_id",
        "source",
        "source_alias",
        "panel_sha256",
        "window",
        "retrieved_at",
        "requests_used",
        "request_cap",
        "replayed_responses",
        "rpc_cost_usd",
        "fault",
        "tracer_config",
        "selected_tx_hashes",
        "blocks",
        "traces",
        "evidence",
        "execution_eligible",
        "release_permitted",
        "trace_sha256",
    }
)
_WINDOW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "from_block",
        "to_block",
        "panel_receipts",
        "max_traces",
        "selected_traces",
        "selected_blocks",
        "fetched_blocks",
        "fetched_traces",
    }
)
_FAULT_KEYS: Final[frozenset[str]] = frozenset({"stage", "error_type", "detail"})
_BLOCK_KEYS: Final[frozenset[str]] = frozenset(
    {"block_number", "block_hash", "miner", "base_fee_wei"}
)
_TRACE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "tx_hash",
        "block_number",
        "block_hash",
        "tx_index",
        "miner",
        "burner",
        "burner_class",
        "receipt_class",
        "base_fee_band",
        "size_bucket",
        "tx_burn_count",
        "reth_burned_wei",
        "eth_redeemed_wei",
        "gas_used",
        "effective_gas_price_wei",
        "base_fee_wei",
        "priority_fee_paid_wei",
        "base_fee_burned_wei",
        "coinbase_transfer_wei",
        "total_builder_payment_wei",
        "builder_payment_bps_of_eth_redeemed",
        "coinbase_share_of_builder_bps",
        "traced_minipool_calls",
        "traced_minipool_targets",
        "receipt_minipool_logs",
        "burn_call_gas_used",
        "distribute_calls_gas_used",
        "venues",
    }
)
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
_MAX_UINT256: Final[int] = (1 << 256) - 1


class BribeLevel(StrEnum):
    """Hierarchy level supplying an empirical bribe distribution."""

    CELL = "cell"
    CLASS = "class"
    GLOBAL = "global"


class BribeQuantile(StrEnum):
    """Supported nearest-rank quantile labels."""

    P25 = "p25"
    P50 = "p50"
    P75 = "p75"
    P90 = "p90"


# --------------------------------------------------------------------------- validation helpers


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def _reject_floats_recursive(value: object, path: str = "root") -> None:
    """Fail closed if a caller-supplied mapping contains any Python float anywhere."""
    if isinstance(value, float):
        raise TypeError(f"{path} contains float value; strict integers only")
    if isinstance(value, Mapping):
        for key, item in value.items():
            _reject_floats_recursive(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_floats_recursive(item, f"{path}[{index}]")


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


def _require_int(
    value: object, name: str, *, positive: bool = False, high: int | None = None
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    if positive and value == 0:
        raise ValueError(f"{name} must be positive")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}")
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


def _require_sha256(value: object, name: str) -> str:
    text = _require_str(value, name)
    if _SHA256_RE.fullmatch(text) is None:
        raise ValueError(f"{name} must be lowercase sha256 hex")
    return text


def _require_decimal(value: object, name: str) -> int:
    text = _require_str(value, name)
    if _DECIMAL_RE.fullmatch(text) is None:
        raise ValueError(f"{name} must be a canonical non-negative decimal string")
    parsed = int(text)
    if parsed > _MAX_UINT256:
        raise ValueError(f"{name} exceeds uint256 maximum")
    return parsed


def _optional_decimal(value: object, name: str) -> int | None:
    return None if value is None else _require_decimal(value, name)


def _reject_json_constant(token: str) -> object:
    raise ValueError(f"bribe traces contain non-finite JSON constant {token}")


def _reject_json_float(token: str) -> object:
    raise ValueError(f"bribe traces contain float literal {token}; integers only")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"bribe traces contain duplicate JSON key {key!r}")
        result[key] = value
    return result


def compute_trace_sha256(raw: Mapping[str, Any]) -> str:
    """Return sha256 of canonical JSON over every key except ``trace_sha256``."""
    body = {key: value for key, value in raw.items() if key != "trace_sha256"}
    return sha256_hex(canonical_json(body))


def assign_traced_minipool_bucket(traced_minipool_calls: int) -> str:
    """Bucket non-negative traced ``distributeBalance(bool)`` count into ``0d/1d/2d/3d+``."""
    count = _require_int(traced_minipool_calls, "traced_minipool_calls")
    if count == 0:
        return "0d"
    if count == 1:
        return "1d"
    if count == 2:
        return "2d"
    return "3d+"


def _coerce_burner_class(value: BurnerClass | str) -> BurnerClass:
    if isinstance(value, BurnerClass):
        return value
    if isinstance(value, str):
        try:
            return BurnerClass(value)
        except ValueError as exc:
            raise ValueError(f"invalid burner_class: {value!r}") from exc
    raise TypeError("burner_class must be a BurnerClass or string")


def _coerce_quantile(value: BribeQuantile | str) -> BribeQuantile:
    if isinstance(value, BribeQuantile):
        return value
    if isinstance(value, str):
        try:
            return BribeQuantile(value)
        except ValueError as exc:
            raise ValueError(f"invalid quantile {value!r}; expected p25/p50/p75/p90") from exc
    raise TypeError("quantile must be a BribeQuantile or string")


def _require_base_fee_band(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("base_fee_band must be a string label")
    if value not in BASE_FEE_BAND_LABELS:
        raise ValueError(f"unknown base_fee_band: {value!r}")
    return value


# --------------------------------------------------------------------------- trace dataclasses


@dataclass(frozen=True, slots=True)
class BribeTraceFault:
    """One-shot collector stop reason retained on a partial bribe-trace file."""

    stage: str
    error_type: str
    detail: str


@dataclass(frozen=True, slots=True)
class TracedBlock:
    """Authoritative block header fetched once per unique traced block."""

    block_number: int
    block_hash: str
    miner: str
    base_fee_wei: int | None


@dataclass(frozen=True, slots=True)
class BribeTraceRecord:
    """Validated pure-integer trace record for one Rocket Pool rETH burn transaction."""

    tx_hash: str
    block_number: int
    block_hash: str
    tx_index: int
    miner: str
    burner: str
    burner_class: BurnerClass
    receipt_class: BurnerClass
    base_fee_band: str
    size_bucket: str
    tx_burn_count: int
    reth_burned_wei: int
    eth_redeemed_wei: int
    gas_used: int
    effective_gas_price_wei: int
    base_fee_wei: int
    priority_fee_paid_wei: int
    base_fee_burned_wei: int
    coinbase_transfer_wei: int
    total_builder_payment_wei: int
    builder_payment_bps_of_eth_redeemed: int | None
    coinbase_share_of_builder_bps: int | None
    traced_minipool_calls: int
    traced_minipool_targets: tuple[str, ...]
    receipt_minipool_logs: int
    burn_call_gas_used: int
    distribute_calls_gas_used: int
    venues: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BribeTraceDataset:
    """Validated immutable ``oasis.reth-burn-bribe-traces.v1`` dataset."""

    schema: str
    chain_id: int
    source: str
    source_alias: str
    panel_sha256: str
    from_block: int
    to_block: int
    panel_receipts: int
    max_traces: int
    selected_traces: int
    selected_blocks: int
    fetched_blocks: int
    fetched_traces: int
    retrieved_at: str
    requests_used: int
    request_cap: int
    replayed_responses: int
    rpc_cost_usd: str
    fault: BribeTraceFault | None
    selected_tx_hashes: tuple[str, ...]
    blocks: tuple[TracedBlock, ...]
    traces: tuple[BribeTraceRecord, ...]
    evidence_count: int
    trace_sha256: str
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        _require_bool_false(self.execution_eligible, "execution_eligible")
        _require_bool_false(self.release_permitted, "release_permitted")


# --------------------------------------------------------------------------- trace loader


def _read_traces_file(path: Path) -> Mapping[str, Any]:
    if path.is_symlink():
        raise ValueError(f"refusing symlink bribe traces path: {path}")
    if not path.is_file():
        raise ValueError(f"bribe traces file not found: {path}")
    raw = path.read_bytes()
    if len(raw) > MAX_TRACES_BYTES:
        raise ValueError("bribe traces file exceeds bounded byte limit")
    parsed = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_json_constant,
        parse_float=_reject_json_float,
    )
    if not isinstance(parsed, dict):
        raise TypeError("bribe traces root must be an object")
    return parsed


def _parse_block(index: int, item: object, from_block: int, to_block: int) -> TracedBlock:
    name = f"blocks[{index}]"
    block = _require_mapping(item, name, _BLOCK_KEYS)
    number = _require_int(block["block_number"], f"{name}.block_number")
    if not from_block <= number <= to_block:
        raise ValueError(f"{name}.block_number outside [from_block, to_block]")
    return TracedBlock(
        block_number=number,
        block_hash=_require_hash32(block["block_hash"], f"{name}.block_hash"),
        miner=_require_address(block["miner"], f"{name}.miner"),
        base_fee_wei=_optional_decimal(block["base_fee_wei"], f"{name}.base_fee_wei"),
    )


def _parse_trace(
    index: int, item: object, blocks_by_num: Mapping[int, TracedBlock]
) -> BribeTraceRecord:
    name = f"traces[{index}]"
    row = _require_mapping(item, name, _TRACE_KEYS)
    block_number = _require_int(row["block_number"], f"{name}.block_number")
    if block_number not in blocks_by_num:
        raise ValueError(f"{name}.block_number {block_number} missing from blocks")
    block = blocks_by_num[block_number]

    block_hash = _require_hash32(row["block_hash"], f"{name}.block_hash")
    if block_hash != block.block_hash:
        raise ValueError(f"{name}.block_hash conflicts with block header")
    miner = _require_address(row["miner"], f"{name}.miner")
    if miner != block.miner:
        raise ValueError(f"{name}.miner conflicts with block header")

    burner_class = _coerce_burner_class(_require_str(row["burner_class"], f"{name}.burner_class"))
    receipt_class = _coerce_burner_class(
        _require_str(row["receipt_class"], f"{name}.receipt_class")
    )
    if receipt_class is BurnerClass.UNKNOWN:
        raise ValueError(f"{name}.receipt_class must be inventory_like or atomic_like")

    reth_burned = _require_decimal(row["reth_burned_wei"], f"{name}.reth_burned_wei")
    eth_redeemed = _require_decimal(row["eth_redeemed_wei"], f"{name}.eth_redeemed_wei")
    gas_used = _require_int(row["gas_used"], f"{name}.gas_used", positive=True)
    effective_price = _require_decimal(
        row["effective_gas_price_wei"], f"{name}.effective_gas_price_wei"
    )
    base_fee = _require_decimal(row["base_fee_wei"], f"{name}.base_fee_wei")
    if block.base_fee_wei is not None and base_fee != block.base_fee_wei:
        raise ValueError(f"{name}.base_fee_wei conflicts with block header")

    expected_band = BASE_FEE_BAND_LABELS[assign_base_fee_band(base_fee)]
    base_fee_band = _require_base_fee_band(row["base_fee_band"])
    if base_fee_band != expected_band:
        raise ValueError(f"{name}.base_fee_band {base_fee_band!r} != expected {expected_band!r}")

    expected_size = SIZE_BUCKET_LABELS[assign_size_bucket(reth_burned)]
    size_bucket = _require_str(row["size_bucket"], f"{name}.size_bucket")
    if size_bucket != expected_size:
        raise ValueError(f"{name}.size_bucket {size_bucket!r} != expected {expected_size!r}")

    priority_paid = _require_decimal(row["priority_fee_paid_wei"], f"{name}.priority_fee_paid_wei")
    expected_priority = max(0, effective_price - base_fee) * gas_used
    if priority_paid != expected_priority:
        raise ValueError(
            f"{name}.priority_fee_paid_wei {priority_paid} != expected {expected_priority}"
        )

    base_burned = _require_decimal(row["base_fee_burned_wei"], f"{name}.base_fee_burned_wei")
    expected_burned = base_fee * gas_used
    if base_burned != expected_burned:
        raise ValueError(f"{name}.base_fee_burned_wei {base_burned} != expected {expected_burned}")

    coinbase = _require_decimal(row["coinbase_transfer_wei"], f"{name}.coinbase_transfer_wei")
    total_payment = _require_decimal(
        row["total_builder_payment_wei"], f"{name}.total_builder_payment_wei"
    )
    if total_payment != priority_paid + coinbase:
        raise ValueError(f"{name}.total_builder_payment_wei != priority + coinbase")

    raw_builder_bps = row["builder_payment_bps_of_eth_redeemed"]
    expected_builder_bps = (total_payment * BPS_SCALE) // eth_redeemed if eth_redeemed > 0 else None
    if expected_builder_bps is None:
        if raw_builder_bps is not None:
            raise ValueError(
                f"{name}.builder_payment_bps_of_eth_redeemed must be null when eth_redeemed_wei=0"
            )
        builder_bps: int | None = None
    else:
        builder_bps = _require_int(raw_builder_bps, f"{name}.builder_payment_bps_of_eth_redeemed")
        if builder_bps != expected_builder_bps:
            raise ValueError(
                f"{name}.builder_payment_bps_of_eth_redeemed {builder_bps} != "
                f"expected {expected_builder_bps}"
            )

    raw_coinbase_bps = row["coinbase_share_of_builder_bps"]
    expected_coinbase_bps = (coinbase * BPS_SCALE) // total_payment if total_payment > 0 else None
    if expected_coinbase_bps is None:
        if raw_coinbase_bps is not None:
            raise ValueError(
                f"{name}.coinbase_share_of_builder_bps must be null when total_builder_payment=0"
            )
        coinbase_bps: int | None = None
    else:
        coinbase_bps = _require_int(
            raw_coinbase_bps, f"{name}.coinbase_share_of_builder_bps", high=BPS_SCALE
        )
        if coinbase_bps != expected_coinbase_bps:
            raise ValueError(
                f"{name}.coinbase_share_of_builder_bps {coinbase_bps} != "
                f"expected {expected_coinbase_bps}"
            )

    traced_calls = _require_int(row["traced_minipool_calls"], f"{name}.traced_minipool_calls")
    raw_targets = _require_list(row["traced_minipool_targets"], f"{name}.traced_minipool_targets")
    targets = tuple(
        _require_address(addr, f"{name}.traced_minipool_targets[{i}]")
        for i, addr in enumerate(raw_targets)
    )
    if len(set(targets)) != len(targets):
        raise ValueError(f"{name}.traced_minipool_targets contains duplicate addresses")
    if len(targets) > traced_calls:
        raise ValueError(f"{name}.traced_minipool_targets exceeds traced_minipool_calls")

    raw_venues = _require_list(row["venues"], f"{name}.venues")
    if not raw_venues:
        raise ValueError(f"{name}.venues must be non-empty")
    venues = tuple(_require_str(v, f"{name}.venues[{i}]") for i, v in enumerate(raw_venues))
    if len(set(venues)) != len(venues):
        raise ValueError(f"{name}.venues contains duplicates")
    unknown_venues = [v for v in venues if v not in KNOWN_VENUES]
    if unknown_venues:
        raise ValueError(f"{name}.venues has unknown labels: {unknown_venues}")
    if "inventory_only" in venues and len(venues) > 1:
        raise ValueError(f"{name}.venues cannot mix inventory_only with swap venues")

    return BribeTraceRecord(
        tx_hash=_require_hash32(row["tx_hash"], f"{name}.tx_hash"),
        block_number=block_number,
        block_hash=block_hash,
        tx_index=_require_int(row["tx_index"], f"{name}.tx_index"),
        miner=miner,
        burner=_require_address(row["burner"], f"{name}.burner"),
        burner_class=burner_class,
        receipt_class=receipt_class,
        base_fee_band=base_fee_band,
        size_bucket=size_bucket,
        tx_burn_count=_require_int(row["tx_burn_count"], f"{name}.tx_burn_count", positive=True),
        reth_burned_wei=reth_burned,
        eth_redeemed_wei=eth_redeemed,
        gas_used=gas_used,
        effective_gas_price_wei=effective_price,
        base_fee_wei=base_fee,
        priority_fee_paid_wei=priority_paid,
        base_fee_burned_wei=base_burned,
        coinbase_transfer_wei=coinbase,
        total_builder_payment_wei=total_payment,
        builder_payment_bps_of_eth_redeemed=builder_bps,
        coinbase_share_of_builder_bps=coinbase_bps,
        traced_minipool_calls=traced_calls,
        traced_minipool_targets=targets,
        receipt_minipool_logs=_require_int(
            row["receipt_minipool_logs"], f"{name}.receipt_minipool_logs"
        ),
        burn_call_gas_used=_require_int(row["burn_call_gas_used"], f"{name}.burn_call_gas_used"),
        distribute_calls_gas_used=_require_int(
            row["distribute_calls_gas_used"], f"{name}.distribute_calls_gas_used"
        ),
        venues=venues,
    )


def _parse_evidence(items: list[Any]) -> int:
    seen_ids: set[int] = set()
    for index, item in enumerate(items):
        name = f"evidence[{index}]"
        entry = _require_mapping(item, name, _EVIDENCE_KEYS)
        entry_id = _require_int(entry["id"], f"{name}.id", positive=True)
        if entry_id in seen_ids:
            raise ValueError(f"{name}.id duplicates an earlier evidence id")
        seen_ids.add(entry_id)
        _require_str(entry["method"], f"{name}.method")
        _require_int(entry["status_code"], f"{name}.status_code")
        _require_sha256(entry["request_sha256"], f"{name}.request_sha256")
        _require_sha256(entry["response_sha256"], f"{name}.response_sha256")
        _require_str(entry["request_path"], f"{name}.request_path")
        _require_str(entry["response_path"], f"{name}.response_path")
    return len(items)


def load_bribe_traces(path_or_dict: str | Path | Mapping[str, Any]) -> BribeTraceDataset:
    """Load and validate an ``oasis.reth-burn-bribe-traces.v1`` file or mapping fail-closed."""
    if isinstance(path_or_dict, (str, Path)):
        raw = _read_traces_file(Path(path_or_dict))
    elif isinstance(path_or_dict, Mapping):
        _reject_floats_recursive(path_or_dict)
        raw = path_or_dict
    else:
        raise TypeError("path_or_dict must be a path or a mapping")

    doc = _require_mapping(raw, "bribe_traces", _TOP_LEVEL_KEYS)
    if doc["schema"] != BRIBE_TRACES_SCHEMA:
        raise ValueError(f"unsupported bribe traces schema: {doc['schema']!r}")
    chain_id = _require_int(doc["chain_id"], "chain_id")
    if chain_id != MAINNET_CHAIN_ID:
        raise ValueError("chain_id must be 1 (Ethereum mainnet)")
    _require_bool_false(doc["execution_eligible"], "execution_eligible")
    _require_bool_false(doc["release_permitted"], "release_permitted")

    declared_sha = _require_sha256(doc["trace_sha256"], "trace_sha256")
    if compute_trace_sha256(doc) != declared_sha:
        raise ValueError("trace_sha256 mismatch")

    panel_sha = _require_sha256(doc["panel_sha256"], "panel_sha256")
    window = _require_mapping(doc["window"], "window", _WINDOW_KEYS)
    from_block = _require_int(window["from_block"], "window.from_block")
    to_block = _require_int(window["to_block"], "window.to_block")
    if from_block > to_block:
        raise ValueError("window.from_block must be <= window.to_block")
    panel_receipts = _require_int(window["panel_receipts"], "window.panel_receipts")
    max_traces = _require_int(window["max_traces"], "window.max_traces", positive=True)
    selected_traces = _require_int(window["selected_traces"], "window.selected_traces")
    selected_blocks = _require_int(window["selected_blocks"], "window.selected_blocks")
    fetched_blocks = _require_int(window["fetched_blocks"], "window.fetched_blocks")
    fetched_traces = _require_int(window["fetched_traces"], "window.fetched_traces")
    if selected_blocks > selected_traces:
        raise ValueError("window.selected_blocks exceeds window.selected_traces")
    if fetched_blocks > selected_blocks:
        raise ValueError("window.fetched_blocks exceeds window.selected_blocks")
    if fetched_traces > selected_traces:
        raise ValueError("window.fetched_traces exceeds window.selected_traces")

    requests_used = _require_int(doc["requests_used"], "requests_used")
    request_cap = _require_int(doc["request_cap"], "request_cap", positive=True)
    if requests_used > request_cap:
        raise ValueError("requests_used exceeds request_cap")

    tracer_cfg = doc["tracer_config"]
    if not isinstance(tracer_cfg, Mapping) or tracer_cfg.get("tracer") != "callTracer":
        raise ValueError("tracer_config must specify callTracer")

    fault: BribeTraceFault | None = None
    if doc["fault"] is not None:
        fault_map = _require_mapping(doc["fault"], "fault", _FAULT_KEYS)
        fault = BribeTraceFault(
            stage=_require_str(fault_map["stage"], "fault.stage"),
            error_type=_require_str(fault_map["error_type"], "fault.error_type"),
            detail=_require_str(fault_map["detail"], "fault.detail"),
        )

    selected_txs = tuple(
        _require_hash32(item, f"selected_tx_hashes[{i}]")
        for i, item in enumerate(_require_list(doc["selected_tx_hashes"], "selected_tx_hashes"))
    )
    if len(set(selected_txs)) != len(selected_txs):
        raise ValueError("selected_tx_hashes contains duplicates")
    if len(selected_txs) != selected_traces:
        raise ValueError("window.selected_traces does not match len(selected_tx_hashes)")

    blocks = tuple(
        _parse_block(i, item, from_block, to_block)
        for i, item in enumerate(_require_list(doc["blocks"], "blocks"))
    )
    blocks_by_num: dict[int, TracedBlock] = {}
    for block in blocks:
        if block.block_number in blocks_by_num:
            raise ValueError(f"duplicate block_number {block.block_number} in blocks")
        blocks_by_num[block.block_number] = block
    if len(blocks) != fetched_blocks:
        raise ValueError("window.fetched_blocks does not match len(blocks)")

    traces = tuple(
        _parse_trace(i, item, blocks_by_num)
        for i, item in enumerate(_require_list(doc["traces"], "traces"))
    )
    seen_txs: set[str] = set()
    selected_set = set(selected_txs)
    for trace in traces:
        if trace.tx_hash in seen_txs:
            raise ValueError(f"duplicate trace tx_hash: {trace.tx_hash}")
        seen_txs.add(trace.tx_hash)
        if trace.tx_hash not in selected_set:
            raise ValueError(f"trace {trace.tx_hash} not in selected_tx_hashes")
    if len(traces) != fetched_traces:
        raise ValueError("window.fetched_traces does not match len(traces)")

    return BribeTraceDataset(
        schema=BRIBE_TRACES_SCHEMA,
        chain_id=chain_id,
        source=_require_str(doc["source"], "source"),
        source_alias=_require_str(doc["source_alias"], "source_alias"),
        panel_sha256=panel_sha,
        from_block=from_block,
        to_block=to_block,
        panel_receipts=panel_receipts,
        max_traces=max_traces,
        selected_traces=selected_traces,
        selected_blocks=selected_blocks,
        fetched_blocks=fetched_blocks,
        fetched_traces=fetched_traces,
        retrieved_at=_require_str(doc["retrieved_at"], "retrieved_at"),
        requests_used=requests_used,
        request_cap=request_cap,
        replayed_responses=_require_int(doc["replayed_responses"], "replayed_responses"),
        rpc_cost_usd=_require_str(doc["rpc_cost_usd"], "rpc_cost_usd"),
        fault=fault,
        selected_tx_hashes=selected_txs,
        blocks=blocks,
        traces=traces,
        evidence_count=_parse_evidence(_require_list(doc["evidence"], "evidence")),
        trace_sha256=declared_sha,
    )


# --------------------------------------------------------------------------- empirical model


@dataclass(frozen=True, slots=True)
class QuantileSummary:
    """Pure-integer nearest-rank ``min/p25/p50/p75/p90/max`` summary."""

    n: int
    min: int | None
    p25: int | None
    p50: int | None
    p75: int | None
    p90: int | None
    max: int | None

    def __post_init__(self) -> None:
        n = _require_int(self.n, "n")
        fields = (self.min, self.p25, self.p50, self.p75, self.p90, self.max)
        if n == 0:
            if any(item is not None for item in fields):
                raise ValueError("empty QuantileSummary must have all None quantiles")
            return
        vals = [
            _require_int(item, label)
            for label, item in zip(("min", "p25", "p50", "p75", "p90", "max"), fields, strict=True)
        ]
        if vals != sorted(vals):
            raise ValueError("QuantileSummary quantiles must be monotonically non-decreasing")

    def quantile(self, name: BribeQuantile | str) -> int | None:
        """Return the named quantile (``p25``, ``p50``, ``p75``, or ``p90``)."""
        q = _coerce_quantile(name)
        if q is BribeQuantile.P25:
            return self.p25
        if q is BribeQuantile.P50:
            return self.p50
        if q is BribeQuantile.P75:
            return self.p75
        return self.p90

    def to_dict(self, *, as_decimal_str: bool = False) -> dict[str, Any]:
        def fmt(value: int | None) -> int | str | None:
            if value is None:
                return None
            return str(value) if as_decimal_str else value

        return {
            "n": self.n,
            "min": fmt(self.min),
            "p25": fmt(self.p25),
            "p50": fmt(self.p50),
            "p75": fmt(self.p75),
            "p90": fmt(self.p90),
            "max": fmt(self.max),
        }


def summarize_quantiles(values: Iterable[int]) -> QuantileSummary:
    """Compute exact nearest-rank ``min/p25/p50/p75/p90/max`` over non-negative ints."""
    ordered = sorted(_require_int(v, "value") for v in values)
    if not ordered:
        return QuantileSummary(n=0, min=None, p25=None, p50=None, p75=None, p90=None, max=None)
    return QuantileSummary(
        n=len(ordered),
        min=ordered[0],
        p25=nearest_rank(ordered, 25),
        p50=nearest_rank(ordered, 50),
        p75=nearest_rank(ordered, 75),
        p90=nearest_rank(ordered, 90),
        max=ordered[-1],
    )


@dataclass(frozen=True, slots=True)
class BribeCell:
    """Empirical builder-payment distributions for one ``(burner_class, base_fee_band)`` slice."""

    level: BribeLevel
    burner_class: str
    base_fee_band: str
    n: int
    coinbase_transfer_wei: QuantileSummary
    priority_fee_paid_wei: QuantileSummary
    total_builder_payment_wei: QuantileSummary
    builder_payment_bps_of_eth_redeemed: QuantileSummary
    coinbase_share_of_builder_bps: QuantileSummary
    nonzero_coinbase_count: int
    nonzero_builder_payment_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level.value,
            "burner_class": self.burner_class,
            "base_fee_band": self.base_fee_band,
            "n": self.n,
            "nonzero_coinbase_count": self.nonzero_coinbase_count,
            "nonzero_builder_payment_count": self.nonzero_builder_payment_count,
            "coinbase_transfer_wei": self.coinbase_transfer_wei.to_dict(as_decimal_str=True),
            "priority_fee_paid_wei": self.priority_fee_paid_wei.to_dict(as_decimal_str=True),
            "total_builder_payment_wei": self.total_builder_payment_wei.to_dict(
                as_decimal_str=True
            ),
            "builder_payment_bps_of_eth_redeemed": (
                self.builder_payment_bps_of_eth_redeemed.to_dict()
            ),
            "coinbase_share_of_builder_bps": self.coinbase_share_of_builder_bps.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class GasByMinipoolBucket:
    """Empirical gas consumption grouped by traced ``distributeBalance(bool)`` count bucket."""

    burner_class: str
    minipool_bucket: str
    gas_used: QuantileSummary
    burn_call_gas_used: QuantileSummary
    distribute_calls_gas_used: QuantileSummary

    def to_dict(self) -> dict[str, Any]:
        return {
            "burner_class": self.burner_class,
            "minipool_bucket": self.minipool_bucket,
            "gas_used": self.gas_used.to_dict(),
            "burn_call_gas_used": self.burn_call_gas_used.to_dict(),
            "distribute_calls_gas_used": self.distribute_calls_gas_used.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class BribeModel:
    """Immutable pure-integer empirical builder bribe and gas model."""

    schema: str
    trace_sha256: str
    panel_sha256: str
    min_samples: int
    traces_used: int
    partial_dataset: bool
    cells: tuple[BribeCell, ...]
    class_marginals: tuple[BribeCell, ...]
    global_cell: BribeCell
    gas_by_traced_minipool_count: tuple[GasByMinipoolBucket, ...]
    gas_by_class_and_traced_minipool_count: tuple[GasByMinipoolBucket, ...]
    venue_counts: tuple[tuple[str, int], ...]
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        _require_bool_false(self.execution_eligible, "execution_eligible")
        _require_bool_false(self.release_permitted, "release_permitted")
        _require_int(self.min_samples, "min_samples", positive=True)
        _require_int(self.traces_used, "traces_used", positive=True)

    def find_cell(self, burner_class: BurnerClass | str, base_fee_band: str) -> BribeCell:
        """Return the ``(burner_class, base_fee_band)`` cell."""
        cls = _coerce_burner_class(burner_class).value
        band = _require_base_fee_band(base_fee_band)
        for cell in self.cells:
            if cell.burner_class == cls and cell.base_fee_band == band:
                return cell
        raise ValueError(f"bribe model missing cell ({cls}, {band})")

    def find_class_marginal(self, burner_class: BurnerClass | str) -> BribeCell:
        """Return the per-``burner_class`` marginal cell."""
        cls = _coerce_burner_class(burner_class).value
        for cell in self.class_marginals:
            if cell.burner_class == cls:
                return cell
        raise ValueError(f"bribe model missing class marginal {cls}")


@dataclass(frozen=True, slots=True)
class BribeEstimate:
    """Detailed hierarchical builder-payment estimate (pure integer wei)."""

    payment_wei: int
    level: BribeLevel
    sample_count: int
    sufficient: bool
    quantile: BribeQuantile
    burner_class: str
    base_fee_band: str
    eth_redeemed_wei: int
    bps_rate: int | None
    bps_based_wei: int
    absolute_wei: int
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        _require_bool_false(self.execution_eligible, "execution_eligible")
        _require_bool_false(self.release_permitted, "release_permitted")


def _build_cell(
    level: BribeLevel, burner_class: str, base_fee_band: str, records: Sequence[BribeTraceRecord]
) -> BribeCell:
    return BribeCell(
        level=level,
        burner_class=burner_class,
        base_fee_band=base_fee_band,
        n=len(records),
        coinbase_transfer_wei=summarize_quantiles(r.coinbase_transfer_wei for r in records),
        priority_fee_paid_wei=summarize_quantiles(r.priority_fee_paid_wei for r in records),
        total_builder_payment_wei=summarize_quantiles(r.total_builder_payment_wei for r in records),
        builder_payment_bps_of_eth_redeemed=summarize_quantiles(
            r.builder_payment_bps_of_eth_redeemed
            for r in records
            if r.builder_payment_bps_of_eth_redeemed is not None
        ),
        coinbase_share_of_builder_bps=summarize_quantiles(
            r.coinbase_share_of_builder_bps
            for r in records
            if r.coinbase_share_of_builder_bps is not None
        ),
        nonzero_coinbase_count=sum(1 for r in records if r.coinbase_transfer_wei > 0),
        nonzero_builder_payment_count=sum(1 for r in records if r.total_builder_payment_wei > 0),
    )


def _build_gas_bucket(
    burner_class: str, bucket: str, records: Sequence[BribeTraceRecord]
) -> GasByMinipoolBucket:
    return GasByMinipoolBucket(
        burner_class=burner_class,
        minipool_bucket=bucket,
        gas_used=summarize_quantiles(r.gas_used for r in records),
        burn_call_gas_used=summarize_quantiles(r.burn_call_gas_used for r in records),
        distribute_calls_gas_used=summarize_quantiles(r.distribute_calls_gas_used for r in records),
    )


def fit_bribe_model(
    traces: BribeTraceDataset, *, min_samples: int = 1, allow_partial: bool = True
) -> BribeModel:
    """Fit empirical builder-bribe and gas-by-traced-minipool-count distributions.

    Raises ``ValueError`` on an empty trace dataset (or on a faulted dataset when
    ``allow_partial=False``).
    """
    if not isinstance(traces, BribeTraceDataset):
        raise TypeError("traces must be a BribeTraceDataset")
    _require_int(min_samples, "min_samples", positive=True)
    if not allow_partial and traces.fault is not None:
        raise ValueError("refusing faulted bribe trace dataset (allow_partial=False)")
    if not traces.traces:
        raise ValueError("cannot fit bribe model from an empty trace dataset")

    by_cell: dict[tuple[BurnerClass, str], list[BribeTraceRecord]] = defaultdict(list)
    by_class: dict[BurnerClass, list[BribeTraceRecord]] = defaultdict(list)
    by_minipool: dict[str, list[BribeTraceRecord]] = defaultdict(list)
    by_class_minipool: dict[tuple[BurnerClass, str], list[BribeTraceRecord]] = defaultdict(list)
    venue_counts: Counter[str] = Counter()

    for record in traces.traces:
        by_cell[(record.burner_class, record.base_fee_band)].append(record)
        by_class[record.burner_class].append(record)
        bucket = assign_traced_minipool_bucket(record.traced_minipool_calls)
        by_minipool[bucket].append(record)
        by_class_minipool[(record.burner_class, bucket)].append(record)
        for venue in record.venues:
            venue_counts[venue] += 1

    cells = tuple(
        _build_cell(BribeLevel.CELL, cls.value, band, by_cell.get((cls, band), ()))
        for cls in BurnerClass
        for band in BASE_FEE_BAND_LABELS
    )
    class_marginals = tuple(
        _build_cell(BribeLevel.CLASS, cls.value, ALL_LABEL, by_class.get(cls, ()))
        for cls in BurnerClass
    )
    global_cell = _build_cell(BribeLevel.GLOBAL, ALL_LABEL, ALL_LABEL, traces.traces)

    gas_overall = tuple(
        _build_gas_bucket(ALL_LABEL, bucket, by_minipool.get(bucket, ()))
        for bucket in MINIPOOL_BUCKETS
    )
    gas_by_class = tuple(
        _build_gas_bucket(cls.value, bucket, by_class_minipool.get((cls, bucket), ()))
        for cls in BurnerClass
        for bucket in MINIPOOL_BUCKETS
    )

    return BribeModel(
        schema=BRIBE_MODEL_SCHEMA,
        trace_sha256=traces.trace_sha256,
        panel_sha256=traces.panel_sha256,
        min_samples=min_samples,
        traces_used=len(traces.traces),
        partial_dataset=traces.fault is not None,
        cells=cells,
        class_marginals=class_marginals,
        global_cell=global_cell,
        gas_by_traced_minipool_count=gas_overall,
        gas_by_class_and_traced_minipool_count=gas_by_class,
        venue_counts=tuple(sorted(venue_counts.items())),
    )


def estimate_required_builder_payment(
    model: BribeModel,
    burner_class: BurnerClass | str,
    base_fee_band: str,
    eth_redeemed_wei: int,
    quantile: BribeQuantile | str = "p50",
) -> BribeEstimate:
    """Estimate required builder payment in wei with deterministic ``cell -> class -> global``
    hierarchical fallback.

    Cost rounding is conservative: ``payment_wei = max(abs_wei[q], ceil(eth * bps[q] / 10_000))``.
    """
    if not isinstance(model, BribeModel):
        raise TypeError("model must be a BribeModel")
    cls = _coerce_burner_class(burner_class)
    band = _require_base_fee_band(base_fee_band)
    eth_wei = _require_int(eth_redeemed_wei, "eth_redeemed_wei")
    q = _coerce_quantile(quantile)

    cell = model.find_cell(cls, band)
    class_cell = model.find_class_marginal(cls)
    if cell.n >= model.min_samples:
        chosen = cell
        sufficient = True
    elif class_cell.n >= model.min_samples:
        chosen = class_cell
        sufficient = True
    else:
        chosen = model.global_cell
        sufficient = chosen.n >= model.min_samples

    abs_wei = chosen.total_builder_payment_wei.quantile(q)
    if abs_wei is None:
        raise ValueError("selected bribe cell has no total_builder_payment_wei samples")
    bps_rate = chosen.builder_payment_bps_of_eth_redeemed.quantile(q)
    bps_based_wei = 0 if bps_rate is None else _ceil_div(eth_wei * bps_rate, BPS_SCALE)
    payment_wei = max(abs_wei, bps_based_wei)
    return BribeEstimate(
        payment_wei=payment_wei,
        level=chosen.level,
        sample_count=chosen.n,
        sufficient=sufficient,
        quantile=q,
        burner_class=cls.value,
        base_fee_band=band,
        eth_redeemed_wei=eth_wei,
        bps_rate=bps_rate,
        bps_based_wei=bps_based_wei,
        absolute_wei=abs_wei,
    )


def estimate_required_builder_payment_wei(
    model: BribeModel,
    burner_class: BurnerClass | str,
    base_fee_band: str,
    eth_redeemed_wei: int,
    quantile: BribeQuantile | str = "p50",
) -> int:
    """Pure-integer helper returning the estimated required builder payment in wei."""
    return estimate_required_builder_payment(
        model,
        burner_class,
        base_fee_band,
        eth_redeemed_wei,
        quantile=quantile,
    ).payment_wei


def bribe_model_to_dict(model: BribeModel) -> dict[str, Any]:
    """Serialize ``BribeModel`` to a JSON-safe report sealed with ``report_sha256``."""
    if not isinstance(model, BribeModel):
        raise TypeError("model must be a BribeModel")
    body: dict[str, Any] = {
        "schema": model.schema,
        "trace_sha256": model.trace_sha256,
        "panel_sha256": model.panel_sha256,
        "min_samples": model.min_samples,
        "traces_used": model.traces_used,
        "partial_dataset": model.partial_dataset,
        "cells": [cell.to_dict() for cell in model.cells],
        "class_marginals": [cell.to_dict() for cell in model.class_marginals],
        "global": model.global_cell.to_dict(),
        "gas_by_traced_minipool_count": [
            bucket.to_dict() for bucket in model.gas_by_traced_minipool_count
        ],
        "gas_by_class_and_traced_minipool_count": [
            bucket.to_dict() for bucket in model.gas_by_class_and_traced_minipool_count
        ],
        "venue_counts": dict(model.venue_counts),
        "execution_eligible": False,
        "release_permitted": False,
    }
    body["report_sha256"] = sha256_hex(canonical_json(body))
    return body
