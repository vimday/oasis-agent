"""Fail-closed, pure-integer Ethereum L1 PBS bundle envelope and simulation module.

Models multi-builder PBS simulation envelopes (`eth_callBundle` and `mev_simBundle`)
with hard pre-simulation fee-cap and zero-revert guards, canonical JSON-RPC 2.0
simulation payload construction, redacted payload summaries (never exposing raw signed
transaction hex), strict post-simulation `block.coinbase` reconciliation, and
read-only `RpcBudget`-governed builder endpoint RTT probing.

All monetary, gas, fee, timestamp, and share quantities are strict Python ``int``
values (never ``bool``, ``float``, or numeric strings). Strict JSON parsing rejects
float literals, non-finite constants, and duplicate keys.

Zero signing, private-key, or bundle-submission authority:
- ``shadow_only`` is strictly ``True``
- ``execution_eligible`` is strictly ``False``
- ``release_permitted`` is strictly ``False``
- ``eth_sendBundle`` / ``mev_sendBundle`` are structurally forbidden.
"""

import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal, NoReturn, cast

import certifi
from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from ..models.common import canonical_json, normalize_address, sha256_hex
from ..rpc.budget import BudgetPolicy, RpcBudget
from .burn_competition import RETH_TOKEN as CANONICAL_RETH_TOKEN
from .reth_wsteth_hop import WSTETH_TOKEN as CANONICAL_WSTETH_TOKEN
from .reth_wsteth_hop import ZERO_ADDRESS as CANONICAL_ZERO_ADDRESS

ETHEREUM_MAINNET_CHAIN_ID: Final[int] = 1
BPS_SCALE: Final[int] = 10_000
PPM_SCALE: Final[int] = 1_000_000
MAX_STRICT_JSON_BYTES: Final[int] = 1_000_000
MAX_PROBE_RESPONSE_BYTES: Final[int] = 65_536

DEFAULT_MAX_BRIBE_WEI: Final[int] = 50_000_000_000_000_000  # 0.05 ETH
DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS: Final[int] = 9_500
DEFAULT_MAX_PRIORITY_FEE_WEI: Final[int] = 0
DEFAULT_MAX_BASE_FEE_MULTIPLIER_BPS: Final[int] = 12_500  # 1.25x next baseFee
DEFAULT_MAX_SLOT_WINDOW_S: Final[int] = 24

PbsSimulationProtocol = Literal["eth_callBundle", "mev_simBundle"]
BuilderProbeMethod = Literal["HEAD", "eth_chainId"]
PbsExecutorMode = Literal[
    "inventory",
    "atomic_ekubo",
    "atomic_univ4",
    "atomic_split_ekubo_univ4",
    "atomic_split_univ4_univ3",
    "atomic_tri_split",
    "atomic_wsteth_two_hop",
]

ALLOWED_SIMULATION_METHODS: Final[frozenset[str]] = frozenset({"eth_callBundle", "mev_simBundle"})
ALLOWED_EXECUTOR_MODES: Final[frozenset[str]] = frozenset(
    {
        "inventory",
        "atomic_ekubo",
        "atomic_univ4",
        "atomic_split_ekubo_univ4",
        "atomic_split_univ4_univ3",
        "atomic_tri_split",
        "atomic_wsteth_two_hop",
    }
)
ATOMIC_EXECUTOR_MODES: Final[frozenset[str]] = frozenset(
    {
        "atomic_ekubo",
        "atomic_univ4",
        "atomic_split_ekubo_univ4",
        "atomic_split_univ4_univ3",
        "atomic_tri_split",
        "atomic_wsteth_two_hop",
    }
)
# Nested Ekubo.lock() -> UniV4.unlock() -> single rETH.burn() split executor mode.
SPLIT_EXECUTOR_MODE: Final[str] = "atomic_split_ekubo_univ4"
# Nested UniV4.unlock() -> UniV3.swap() -> single rETH.burn() 2-venue split executor mode.
SPLIT_UNIV4_UNIV3_EXECUTOR_MODE: Final[str] = "atomic_split_univ4_univ3"
# Nested Ekubo.lock() -> UniV4.unlock() -> UniV3.swap() -> single rETH.burn() tri-split mode.
TRI_SPLIT_EXECUTOR_MODE: Final[str] = "atomic_tri_split"
# Nested Ekubo.lock() -> UniV4.unlock() ETH -> wstETH -> rETH two-hop burn executor mode.
WSTETH_TWO_HOP_EXECUTOR_MODE: Final[str] = "atomic_wsteth_two_hop"

# Pure-integer Solidity bounds & canonical ABI signature for `executeAtomicBurnWstethTwoHop`.
WSTETH_TWO_HOP_MAX_MINIPOOLS: Final[int] = 8
WSTETH_TWO_HOP_MAX_UINT64: Final[int] = (1 << 64) - 1
WSTETH_TWO_HOP_MAX_UINT96: Final[int] = (1 << 96) - 1
WSTETH_TWO_HOP_MAX_INT128: Final[int] = (1 << 127) - 1
WSTETH_TWO_HOP_MAX_UINT256: Final[int] = (1 << 256) - 1
WSTETH_TWO_HOP_EKUBO_MAX_SKIP_AHEAD: Final[int] = 0x7FFF_FFFF
WSTETH_TWO_HOP_UNIV4_MAX_LP_FEE: Final[int] = 1_000_000
WSTETH_TWO_HOP_UNIV4_MAX_TICK_SPACING: Final[int] = 32_767
WSTETH_TWO_HOP_UNIV4_MIN_SQRT_PRICE_X96: Final[int] = 4_295_128_739
WSTETH_TWO_HOP_UNIV4_MAX_SQRT_PRICE_X96: Final[int] = (
    1_461_446_703_485_210_103_287_273_052_203_988_822_378_723_970_342
)
DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG: Final[str] = (
    "0x0000000000000000000000000000000000000000000346dc5d63886680000064"
)
DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE: Final[int] = 100
DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING: Final[int] = 1
WSTETH_TWO_HOP_TUPLE_ABI_TYPE: Final[str] = (
    "(uint64,bytes32,uint96,uint32,(address,address,uint24,int24,address),"
    "uint128,uint160,uint256,uint256,uint256,uint256,address[])"
)
WSTETH_TWO_HOP_FUNCTION_SIGNATURE: Final[str] = (
    f"executeAtomicBurnWstethTwoHop({WSTETH_TWO_HOP_TUPLE_ABI_TYPE})"
)
WSTETH_TWO_HOP_FUNCTION_SELECTOR: Final[str] = (
    "0x" + keccak(WSTETH_TWO_HOP_FUNCTION_SIGNATURE.encode("ascii"))[:4].hex()
)
# Pure-integer Solidity bounds & canonical ABI signatures for `OasisInventoryBurnExecutor`
# fixed-width packed entrypoints (`68 B` 0d, `100 B` 1d, and `132 B` 2d).
INVENTORY_PACKED_MAX_UINT64: Final[int] = (1 << 64) - 1
INVENTORY_PACKED_MAX_UINT96: Final[int] = (1 << 96) - 1
INVENTORY_PACKED_0D_CALLDATA_BYTES: Final[int] = 68
INVENTORY_PACKED_1D_CALLDATA_BYTES: Final[int] = 100
INVENTORY_PACKED_2D_CALLDATA_BYTES: Final[int] = 132
INVENTORY_BURN_PACKED2_CALLDATA_BYTES: Final[int] = INVENTORY_PACKED_2D_CALLDATA_BYTES
INVENTORY_PACKED_0D_SIGNATURE: Final[str] = "executeInventoryBurnPacked(uint256,uint256)"
INVENTORY_PACKED_1D_SIGNATURE: Final[str] = "executeInventoryBurnPacked1(uint256,uint256,address)"
INVENTORY_PACKED_2D_SIGNATURE: Final[str] = (
    "executeInventoryBurnPacked2(uint256,uint256,address,address)"
)
INVENTORY_BURN_PACKED2_SIGNATURE: Final[str] = INVENTORY_PACKED_2D_SIGNATURE
INVENTORY_PACKED_0D_SELECTOR: Final[bytes] = keccak(INVENTORY_PACKED_0D_SIGNATURE.encode("ascii"))[
    :4
]
INVENTORY_PACKED_1D_SELECTOR: Final[bytes] = keccak(INVENTORY_PACKED_1D_SIGNATURE.encode("ascii"))[
    :4
]
INVENTORY_PACKED_2D_SELECTOR: Final[bytes] = keccak(INVENTORY_PACKED_2D_SIGNATURE.encode("ascii"))[
    :4
]
INVENTORY_BURN_PACKED2_SELECTOR: Final[bytes] = INVENTORY_PACKED_2D_SELECTOR
# Pure-integer Solidity bounds & canonical ABI signatures for `OasisAtomicRethBurnExecutor`
# fixed-width packed Ekubo exact-out entrypoints (`100 B` 0d and `132 B` 1d).
ATOMIC_EKUBO_PACKED_MAX_UINT64: Final[int] = (1 << 64) - 1
ATOMIC_EKUBO_PACKED_MAX_UINT96: Final[int] = (1 << 96) - 1
ATOMIC_EKUBO_PACKED_MAX_SKIP_AHEAD: Final[int] = 0x7FFF_FFFF
ATOMIC_EKUBO_PACKED_CALLDATA_BYTES: Final[int] = 100
ATOMIC_EKUBO_PACKED_SIGNATURE: Final[str] = "executeAtomicBurnEkuboPacked(bytes32,uint256,uint256)"
ATOMIC_EKUBO_PACKED_SELECTOR: Final[bytes] = keccak(ATOMIC_EKUBO_PACKED_SIGNATURE.encode("ascii"))[
    :4
]
ATOMIC_EKUBO_PACKED_1D_CALLDATA_BYTES: Final[int] = 132
ATOMIC_EKUBO_BURN_PACKED1_CALLDATA_BYTES: Final[int] = ATOMIC_EKUBO_PACKED_1D_CALLDATA_BYTES
ATOMIC_EKUBO_PACKED_1D_SIGNATURE: Final[str] = (
    "executeAtomicBurnEkuboPacked1(bytes32,address,uint256,uint256)"
)
ATOMIC_EKUBO_BURN_PACKED1_SIGNATURE: Final[str] = ATOMIC_EKUBO_PACKED_1D_SIGNATURE
ATOMIC_EKUBO_PACKED_1D_SELECTOR: Final[bytes] = keccak(
    ATOMIC_EKUBO_PACKED_1D_SIGNATURE.encode("ascii")
)[:4]
ATOMIC_EKUBO_BURN_PACKED1_SELECTOR: Final[bytes] = ATOMIC_EKUBO_PACKED_1D_SELECTOR
# Pure-integer Solidity bounds & canonical ABI signatures for `OasisAtomicRethBurnExecutor`
# fixed-width hookless packed wstETH two-hop entrypoints (`164 B` 0d and `196 B` 1d).
ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64: Final[int] = (1 << 64) - 1
ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96: Final[int] = (1 << 96) - 1
ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_SKIP_AHEAD: Final[int] = 0x7FFF_FFFF
ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_LP_FEE: Final[int] = WSTETH_TWO_HOP_UNIV4_MAX_LP_FEE
ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_TICK_SPACING: Final[int] = (
    WSTETH_TWO_HOP_UNIV4_MAX_TICK_SPACING
)
ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MIN_SQRT_PRICE_X96: Final[int] = (
    WSTETH_TWO_HOP_UNIV4_MIN_SQRT_PRICE_X96
)
ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_SQRT_PRICE_X96: Final[int] = (
    WSTETH_TWO_HOP_UNIV4_MAX_SQRT_PRICE_X96
)
ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES: Final[int] = 164
ATOMIC_WSTETH_TWO_HOP_PACKED_SIGNATURE: Final[str] = (
    "executeAtomicBurnWstethTwoHopPacked(bytes32,uint256,uint256,uint256,uint256)"
)
ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR: Final[bytes] = keccak(
    ATOMIC_WSTETH_TWO_HOP_PACKED_SIGNATURE.encode("ascii")
)[:4]
ATOMIC_WSTETH_TWO_HOP_PACKED1_CALLDATA_BYTES: Final[int] = 196
ATOMIC_WSTETH_TWO_HOP_PACKED_1D_CALLDATA_BYTES: Final[int] = (
    ATOMIC_WSTETH_TWO_HOP_PACKED1_CALLDATA_BYTES
)
ATOMIC_WSTETH_TWO_HOP_PACKED1_SIGNATURE: Final[str] = (
    "executeAtomicBurnWstethTwoHopPacked1(bytes32,address,uint256,uint256,uint256,uint256)"
)
ATOMIC_WSTETH_TWO_HOP_PACKED_1D_SIGNATURE: Final[str] = ATOMIC_WSTETH_TWO_HOP_PACKED1_SIGNATURE
ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR: Final[bytes] = keccak(
    ATOMIC_WSTETH_TWO_HOP_PACKED1_SIGNATURE.encode("ascii")
)[:4]
ATOMIC_WSTETH_TWO_HOP_PACKED_1D_SELECTOR: Final[bytes] = ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR
# Optional simulation fields that only nested split/tri-split executors may report.
_SPLIT_ONLY_SIM_FIELDS: Final[tuple[str, ...]] = (
    "ekubo_reth_swapped_wei",
    "univ4_reth_swapped_wei",
    "single_burn_verified",
)
# Optional Ekubo-only split fields that UniV4+UniV3 split must never report.
_EKUBO_SPLIT_SIM_FIELDS: Final[tuple[str, ...]] = (
    "ekubo_reth_swapped_wei",
    "ekubo_swap_event_verified",
)
# Optional simulation fields that only UniV3-bearing split/tri-split executors may report.
_TRI_SPLIT_ONLY_SIM_FIELDS: Final[tuple[str, ...]] = (
    "univ3_reth_swapped_wei",
    "univ3_weth_owed_wei",
    "univ3_swap_event_verified",
    "tri_venue_swap_events_verified",
)
# Optional simulation fields that only `atomic_wsteth_two_hop` may report.
_TWO_HOP_ONLY_SIM_FIELDS: Final[tuple[str, ...]] = (
    "executor_wsteth_before_wei",
    "executor_wsteth_after_wei",
    "ekubo_wsteth_out_wei",
    "univ4_wsteth_in_wei",
    "wsteth_transfer_wei",
    "wsteth_transfer_event_verified",
    "wsteth_conservation_verified",
)
FORBIDDEN_SUBMISSION_METHODS: Final[frozenset[str]] = frozenset(
    {
        "eth_sendBundle",
        "mev_sendBundle",
        "eth_sendPrivateTransaction",
        "eth_sendRawTransaction",
    }
)
ALLOWED_PROBE_METHODS: Final[frozenset[str]] = frozenset({"HEAD", "eth_chainId"})

_BUILDER_NAME_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_RAW_TX_HEX_RE: Final[re.Pattern[str]] = re.compile(r"0x(?:[0-9a-fA-F]{2})+")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{64}")
_PROBE_USER_AGENT: Final[str] = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)

_SIM_RESULT_REQUIRED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "status",
        "reverting",
        "coinbase_diff_wei",
        "gas_used",
        "eth_received_wei",
        "bribe_wei",
        "tx_gas_fee_wei",
    }
)
_SIM_RESULT_OPTIONAL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "tx_hash",
        "revert_reason",
        "executor_eth_before_wei",
        "executor_reth_before_wei",
        "executor_eth_after_wei",
        "executor_reth_after_wei",
        "eth_redeemed_wei",
        "eth_owed_wei",
        "gross_profit_wei",
        "tokens_burned_event_count",
        "ekubo_reth_swapped_wei",
        "univ4_reth_swapped_wei",
        "ekubo_swap_event_verified",
        "univ4_swap_event_verified",
        "single_burn_verified",
        "univ3_reth_swapped_wei",
        "univ3_weth_owed_wei",
        "univ3_swap_event_verified",
        "tri_venue_swap_events_verified",
        "executor_wsteth_before_wei",
        "executor_wsteth_after_wei",
        "ekubo_wsteth_out_wei",
        "univ4_wsteth_in_wei",
        "wsteth_transfer_wei",
        "wsteth_transfer_event_verified",
        "wsteth_conservation_verified",
    }
)
_SIM_RESULT_ALLOWED_KEYS: Final[frozenset[str]] = (
    _SIM_RESULT_REQUIRED_KEYS | _SIM_RESULT_OPTIONAL_KEYS
)


def _check_strict_int(
    value: object,
    name: str,
    *,
    non_negative: bool = False,
    positive: bool = False,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if positive and value <= 0:
        raise ValueError(f"{name} must be positive")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _check_strict_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a strict bool, got {type(value).__name__}")
    return value


def _validate_builder_name(value: object, name: str = "builder name") -> str:
    if type(value) is not str or _BUILDER_NAME_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must match [a-z0-9][a-z0-9_-]{{0,63}}, got {value!r}")
    return value


def _validate_executor_mode(value: object, name: str = "executor_mode") -> PbsExecutorMode:
    if type(value) is not str or value not in ALLOWED_EXECUTOR_MODES:
        raise ValueError(f"{name} must be one of {sorted(ALLOWED_EXECUTOR_MODES)}, got {value!r}")
    return cast(PbsExecutorMode, value)


def validate_builder_rpc_url(url: object) -> str:
    """Validate a plain HTTPS PBS builder RPC URL with no userinfo, query, or fragment."""
    if type(url) is not str or not url:
        raise ValueError("builder rpc_url must be a non-empty string")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("builder rpc_url must not contain whitespace or control characters")
    if "@" in url or "?" in url or "#" in url:
        raise ValueError("builder rpc_url must not contain userinfo, query string, or fragment")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https":
        raise ValueError(f"builder rpc_url must use https://, got scheme {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError("builder rpc_url must specify a hostname")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("builder rpc_url must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("builder rpc_url must not contain query string or fragment")
    return url


def _validate_raw_tx_hex(value: object, name: str) -> str:
    if type(value) is not str or _RAW_TX_HEX_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a non-empty even-length 0x-prefixed hex string")
    return value.lower()


def _validate_hash32(value: object, name: str) -> str:
    if type(value) is not str or _HASH32_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 32-byte 0x-prefixed hex hash")
    return value.lower()


def _validate_address_strict(value: object, name: str, *, allow_zero: bool = False) -> str:
    if type(value) is not str or not value:
        raise ValueError(f"{name} must be a 20-byte 0x-prefixed address")
    normalized = normalize_address(value)
    if not allow_zero and normalized == CANONICAL_ZERO_ADDRESS:
        raise ValueError(f"{name} must not be the zero address")
    return normalized


def _validate_ekubo_pool_config_hex(value: object, name: str = "ekubo_pool_config") -> str:
    normalized = _validate_hash32(value, name)
    raw = bytes.fromhex(normalized[2:])
    if raw == b"\x00" * 32:
        raise ValueError(f"{name} must not be all-zero")
    if raw[:20] != b"\x00" * 20:
        raise ValueError(f"{name} top 20 bytes (extension address) must be zero")
    return normalized


def _reject_json_float(token: str) -> NoReturn:
    raise ValueError(f"strict JSON rejects float literal {token!r}; integers only")


def _reject_json_constant(token: str) -> NoReturn:
    raise ValueError(f"strict JSON rejects non-finite constant {token!r}")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"strict JSON rejects duplicate key {key!r}")
        result[key] = value
    return result


def parse_strict_json(raw: str | bytes, *, max_bytes: int = MAX_STRICT_JSON_BYTES) -> Any:
    """Parse JSON while strictly rejecting floats, NaN/Infinity constants, and duplicate keys."""
    _check_strict_int(max_bytes, "max_bytes", positive=True)
    if isinstance(raw, bytes):
        if len(raw) > max_bytes:
            raise ValueError(f"JSON payload exceeds bounded limit of {max_bytes} bytes")
        text = raw.decode("utf-8")
    elif type(raw) is str:
        encoded_len = len(raw.encode("utf-8"))
        if encoded_len > max_bytes:
            raise ValueError(f"JSON payload exceeds bounded limit of {max_bytes} bytes")
        text = raw
    else:
        raise TypeError(f"raw JSON must be str or bytes, got {type(raw).__name__}")
    return json.loads(
        text,
        object_pairs_hook=_reject_duplicate_keys,
        parse_float=_reject_json_float,
        parse_constant=_reject_json_constant,
    )


@dataclass(frozen=True, slots=True)
class PbsBuilderEndpoint:
    """Validated read-only PBS builder simulation endpoint specification."""

    name: str
    rpc_url: str
    protocol: PbsSimulationProtocol

    def __post_init__(self) -> None:
        _validate_builder_name(self.name, "name")
        validate_builder_rpc_url(self.rpc_url)
        if type(self.protocol) is not str or self.protocol not in ALLOWED_SIMULATION_METHODS:
            raise ValueError(
                f"protocol must be one of {sorted(ALLOWED_SIMULATION_METHODS)}, "
                f"got {self.protocol!r}"
            )


DEFAULT_PBS_BUILDER_CATALOG: Final[tuple[PbsBuilderEndpoint, ...]] = (
    PbsBuilderEndpoint(
        name="titan",
        rpc_url="https://rpc.titanbuilder.xyz",
        protocol="eth_callBundle",
    ),
    PbsBuilderEndpoint(
        name="beaverbuild",
        rpc_url="https://rpc.beaverbuild.org",
        protocol="eth_callBundle",
    ),
    PbsBuilderEndpoint(
        name="flashbots",
        rpc_url="https://relay.flashbots.net",
        protocol="mev_simBundle",
    ),
)

DEFAULT_PBS_BUILDERS_BY_NAME: Final[Mapping[str, PbsBuilderEndpoint]] = MappingProxyType(
    {endpoint.name: endpoint for endpoint in DEFAULT_PBS_BUILDER_CATALOG}
)


@dataclass(frozen=True, slots=True)
class PbsBundlePolicy:
    """Hard owner-approved PBS bundle fee, bribe, window, and zero-revert policy."""

    max_bribe_wei: int = DEFAULT_MAX_BRIBE_WEI
    max_bribe_share_of_gross_bps: int = DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS
    max_priority_fee_wei: int = DEFAULT_MAX_PRIORITY_FEE_WEI
    max_base_fee_multiplier_bps: int = DEFAULT_MAX_BASE_FEE_MULTIPLIER_BPS
    max_slot_window_s: int = DEFAULT_MAX_SLOT_WINDOW_S
    allow_reverting_txs: bool = False

    def __post_init__(self) -> None:
        _check_strict_int(self.max_bribe_wei, "max_bribe_wei", non_negative=True)
        share_bps = _check_strict_int(
            self.max_bribe_share_of_gross_bps,
            "max_bribe_share_of_gross_bps",
            non_negative=True,
        )
        if share_bps > BPS_SCALE:
            raise ValueError(f"max_bribe_share_of_gross_bps must be in 0..{BPS_SCALE}")
        _check_strict_int(self.max_priority_fee_wei, "max_priority_fee_wei", non_negative=True)
        mult_bps = _check_strict_int(
            self.max_base_fee_multiplier_bps,
            "max_base_fee_multiplier_bps",
            positive=True,
        )
        if mult_bps < BPS_SCALE:
            raise ValueError(f"max_base_fee_multiplier_bps must be >= {BPS_SCALE}")
        _check_strict_int(self.max_slot_window_s, "max_slot_window_s", positive=True)
        allow_rev = _check_strict_bool(self.allow_reverting_txs, "allow_reverting_txs")
        if allow_rev is not False:
            raise ValueError("allow_reverting_txs must be False (fail-closed zero-revert policy)")


@dataclass(frozen=True, slots=True)
class PbsBundleEnvelope:
    """Immutable Ethereum L1 PBS shadow simulation bundle envelope (zero submission authority)."""

    chain_id: int
    target_block: int
    state_block_number: int
    min_timestamp: int
    max_timestamp: int
    raw_txs: tuple[str, ...]
    reverting_tx_hashes: tuple[str, ...]
    expected_bribe_wei: int
    expected_gross_wei: int
    max_fee_per_gas_wei: int
    max_priority_fee_per_gas_wei: int
    gas_limit: int
    builder_targets: tuple[str, ...]
    shadow_only: bool = True
    execution_eligible: bool = False
    release_permitted: bool = False
    executor_mode: PbsExecutorMode = "inventory"

    def __post_init__(self) -> None:
        chain_id = _check_strict_int(self.chain_id, "chain_id", positive=True)
        if chain_id != ETHEREUM_MAINNET_CHAIN_ID:
            raise ValueError(
                f"chain_id must be {ETHEREUM_MAINNET_CHAIN_ID} (Ethereum mainnet), got {chain_id}"
            )
        _check_strict_int(self.target_block, "target_block", positive=True)
        _check_strict_int(self.state_block_number, "state_block_number", non_negative=True)
        _check_strict_int(self.min_timestamp, "min_timestamp", non_negative=True)
        _check_strict_int(self.max_timestamp, "max_timestamp", non_negative=True)
        _check_strict_int(self.expected_bribe_wei, "expected_bribe_wei", non_negative=True)
        _check_strict_int(self.expected_gross_wei, "expected_gross_wei", non_negative=True)
        _check_strict_int(self.max_fee_per_gas_wei, "max_fee_per_gas_wei", non_negative=True)
        _check_strict_int(
            self.max_priority_fee_per_gas_wei,
            "max_priority_fee_per_gas_wei",
            non_negative=True,
        )
        _check_strict_int(self.gas_limit, "gas_limit", positive=True)

        if type(self.raw_txs) is not tuple or len(self.raw_txs) == 0:
            raise ValueError("raw_txs must be a non-empty tuple of 0x even-hex signed txs")
        normalized_txs = tuple(
            _validate_raw_tx_hex(tx, f"raw_txs[{idx}]") for idx, tx in enumerate(self.raw_txs)
        )
        object.__setattr__(self, "raw_txs", normalized_txs)

        if type(self.reverting_tx_hashes) is not tuple:
            raise TypeError("reverting_tx_hashes must be a tuple")
        for idx, item in enumerate(self.reverting_tx_hashes):
            _validate_hash32(item, f"reverting_tx_hashes[{idx}]")
        if len(self.reverting_tx_hashes) > 0:
            raise ValueError("reverting_tx_hashes must be empty (zero-revert invariant)")

        if type(self.builder_targets) is not tuple or len(self.builder_targets) == 0:
            raise ValueError("builder_targets must be a non-empty tuple of builder names")
        normalized_targets = tuple(
            _validate_builder_name(target, f"builder_targets[{idx}]")
            for idx, target in enumerate(self.builder_targets)
        )
        if len(set(normalized_targets)) != len(normalized_targets):
            raise ValueError("builder_targets must not contain duplicates")
        object.__setattr__(self, "builder_targets", normalized_targets)

        shadow_only = _check_strict_bool(self.shadow_only, "shadow_only")
        execution_eligible = _check_strict_bool(self.execution_eligible, "execution_eligible")
        release_permitted = _check_strict_bool(self.release_permitted, "release_permitted")
        if shadow_only is not True:
            raise ValueError("shadow_only must be True (bundle submission is forbidden)")
        if execution_eligible is not False:
            raise ValueError("execution_eligible must be False")
        if release_permitted is not False:
            raise ValueError("release_permitted must be False")
        _validate_executor_mode(self.executor_mode, "executor_mode")


@dataclass(frozen=True, slots=True)
class WstethTwoHopBurnIntent:
    """Validated pure-integer intent matching `OasisAtomicRethBurnExecutor.WstethTwoHopBurnParams`.

    Carries zero signing or broadcast authority (`shadow_only=True`,
    `execution_eligible=False`, `release_permitted=False`).
    """

    deadline: int
    ekubo_pool_config: str
    ekubo_sqrt_ratio_limit: int
    ekubo_skip_ahead: int
    univ4_currency0: str
    univ4_currency1: str
    univ4_fee: int
    univ4_tick_spacing: int
    reth_out_wei: int
    univ4_sqrt_price_limit_x96: int
    max_eth_owed_wei: int
    min_reth_out_wei: int
    bribe_wei: int
    min_net_eth_wei: int
    minipools: tuple[str, ...] = ()
    univ4_hooks: str = CANONICAL_ZERO_ADDRESS
    wsteth_address: str = CANONICAL_WSTETH_TOKEN
    reth_address: str = CANONICAL_RETH_TOKEN
    max_bribe_wei: int = DEFAULT_MAX_BRIBE_WEI
    shadow_only: bool = True
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        deadline = _check_strict_int(self.deadline, "deadline", positive=True)
        if deadline > WSTETH_TWO_HOP_MAX_UINT64:
            raise ValueError(f"deadline exceeds uint64 max ({WSTETH_TWO_HOP_MAX_UINT64})")

        pool_cfg = _validate_ekubo_pool_config_hex(self.ekubo_pool_config, "ekubo_pool_config")
        object.__setattr__(self, "ekubo_pool_config", pool_cfg)

        sqrt_ratio_limit = _check_strict_int(
            self.ekubo_sqrt_ratio_limit,
            "ekubo_sqrt_ratio_limit",
            positive=True,
        )
        if sqrt_ratio_limit > WSTETH_TWO_HOP_MAX_UINT96:
            raise ValueError(
                f"ekubo_sqrt_ratio_limit exceeds uint96 max ({WSTETH_TWO_HOP_MAX_UINT96})"
            )

        skip_ahead = _check_strict_int(
            self.ekubo_skip_ahead,
            "ekubo_skip_ahead",
            non_negative=True,
        )
        if skip_ahead > WSTETH_TWO_HOP_EKUBO_MAX_SKIP_AHEAD:
            raise ValueError(
                f"ekubo_skip_ahead exceeds max ({WSTETH_TWO_HOP_EKUBO_MAX_SKIP_AHEAD})"
            )

        wsteth = _validate_address_strict(self.wsteth_address, "wsteth_address")
        reth = _validate_address_strict(self.reth_address, "reth_address")
        if int(wsteth, 16) >= int(reth, 16):
            raise ValueError("wsteth_address must be strictly less than reth_address")
        object.__setattr__(self, "wsteth_address", wsteth)
        object.__setattr__(self, "reth_address", reth)

        currency0 = _validate_address_strict(self.univ4_currency0, "univ4_currency0")
        currency1 = _validate_address_strict(self.univ4_currency1, "univ4_currency1")
        if currency0 != wsteth:
            raise ValueError(f"univ4_currency0 must equal wsteth_address ({wsteth})")
        if currency1 != reth:
            raise ValueError(f"univ4_currency1 must equal reth_address ({reth})")
        hooks = _validate_address_strict(self.univ4_hooks, "univ4_hooks", allow_zero=True)
        if hooks != CANONICAL_ZERO_ADDRESS:
            raise ValueError("univ4_hooks must be the zero address (hookless pool invariant)")
        object.__setattr__(self, "univ4_currency0", currency0)
        object.__setattr__(self, "univ4_currency1", currency1)
        object.__setattr__(self, "univ4_hooks", hooks)

        fee = _check_strict_int(self.univ4_fee, "univ4_fee", non_negative=True)
        if fee > WSTETH_TWO_HOP_UNIV4_MAX_LP_FEE:
            raise ValueError(f"univ4_fee exceeds max LP fee ({WSTETH_TWO_HOP_UNIV4_MAX_LP_FEE})")

        tick_spacing = _check_strict_int(
            self.univ4_tick_spacing,
            "univ4_tick_spacing",
            positive=True,
        )
        if tick_spacing > WSTETH_TWO_HOP_UNIV4_MAX_TICK_SPACING:
            raise ValueError(
                f"univ4_tick_spacing exceeds max ({WSTETH_TWO_HOP_UNIV4_MAX_TICK_SPACING})"
            )

        reth_out = _check_strict_int(self.reth_out_wei, "reth_out_wei", positive=True)
        if reth_out > WSTETH_TWO_HOP_MAX_INT128:
            raise ValueError(f"reth_out_wei exceeds int128 max ({WSTETH_TWO_HOP_MAX_INT128})")

        sqrt_price_limit = _check_strict_int(
            self.univ4_sqrt_price_limit_x96,
            "univ4_sqrt_price_limit_x96",
            positive=True,
        )
        if not (
            WSTETH_TWO_HOP_UNIV4_MIN_SQRT_PRICE_X96
            < sqrt_price_limit
            < WSTETH_TWO_HOP_UNIV4_MAX_SQRT_PRICE_X96
        ):
            raise ValueError("univ4_sqrt_price_limit_x96 must lie strictly within (MIN, MAX)")

        max_eth_owed = _check_strict_int(self.max_eth_owed_wei, "max_eth_owed_wei", positive=True)
        if max_eth_owed > WSTETH_TWO_HOP_MAX_UINT256:
            raise ValueError("max_eth_owed_wei exceeds uint256 max")

        min_reth_out = _check_strict_int(
            self.min_reth_out_wei,
            "min_reth_out_wei",
            non_negative=True,
        )
        if min_reth_out > WSTETH_TWO_HOP_MAX_UINT256:
            raise ValueError("min_reth_out_wei exceeds uint256 max")

        max_bribe = _check_strict_int(self.max_bribe_wei, "max_bribe_wei", non_negative=True)
        if max_bribe > WSTETH_TWO_HOP_MAX_UINT64:
            raise ValueError(f"max_bribe_wei exceeds uint64 max ({WSTETH_TWO_HOP_MAX_UINT64})")
        bribe = _check_strict_int(self.bribe_wei, "bribe_wei", non_negative=True)
        if bribe > max_bribe:
            raise ValueError(f"bribe_wei ({bribe}) exceeds max_bribe_wei ({max_bribe})")

        min_net_eth = _check_strict_int(self.min_net_eth_wei, "min_net_eth_wei", positive=True)
        if min_net_eth > WSTETH_TWO_HOP_MAX_UINT256:
            raise ValueError("min_net_eth_wei exceeds uint256 max")

        if type(self.minipools) is not tuple:
            raise TypeError("minipools must be a tuple of addresses")
        if len(self.minipools) > WSTETH_TWO_HOP_MAX_MINIPOOLS:
            raise ValueError(
                f"minipools count ({len(self.minipools)}) exceeds max "
                f"({WSTETH_TWO_HOP_MAX_MINIPOOLS})"
            )
        normalized_minipools = tuple(
            _validate_address_strict(mp, f"minipools[{idx}]")
            for idx, mp in enumerate(self.minipools)
        )
        object.__setattr__(self, "minipools", normalized_minipools)

        if _check_strict_bool(self.shadow_only, "shadow_only") is not True:
            raise ValueError("shadow_only must be True")
        if _check_strict_bool(self.execution_eligible, "execution_eligible") is not False:
            raise ValueError("execution_eligible must be False")
        if _check_strict_bool(self.release_permitted, "release_permitted") is not False:
            raise ValueError("release_permitted must be False")


def _assert_wsteth_two_hop_intent_valid(intent: WstethTwoHopBurnIntent) -> None:
    """Defense-in-depth re-validation against bypassed `object.__new__` instances."""
    if not isinstance(intent, WstethTwoHopBurnIntent):
        raise TypeError(f"intent must be a WstethTwoHopBurnIntent, got {type(intent).__name__}")
    WstethTwoHopBurnIntent(
        deadline=intent.deadline,
        ekubo_pool_config=intent.ekubo_pool_config,
        ekubo_sqrt_ratio_limit=intent.ekubo_sqrt_ratio_limit,
        ekubo_skip_ahead=intent.ekubo_skip_ahead,
        univ4_currency0=intent.univ4_currency0,
        univ4_currency1=intent.univ4_currency1,
        univ4_fee=intent.univ4_fee,
        univ4_tick_spacing=intent.univ4_tick_spacing,
        reth_out_wei=intent.reth_out_wei,
        univ4_sqrt_price_limit_x96=intent.univ4_sqrt_price_limit_x96,
        max_eth_owed_wei=intent.max_eth_owed_wei,
        min_reth_out_wei=intent.min_reth_out_wei,
        bribe_wei=intent.bribe_wei,
        min_net_eth_wei=intent.min_net_eth_wei,
        minipools=intent.minipools,
        univ4_hooks=intent.univ4_hooks,
        wsteth_address=intent.wsteth_address,
        reth_address=intent.reth_address,
        max_bribe_wei=intent.max_bribe_wei,
        shadow_only=intent.shadow_only,
        execution_eligible=intent.execution_eligible,
        release_permitted=intent.release_permitted,
    )


def encode_wsteth_two_hop_burn_calldata(intent: WstethTwoHopBurnIntent) -> str:
    """Pure-integer ABI encoder for `OasisAtomicRethBurnExecutor.executeAtomicBurnWstethTwoHop`.

    Matches the exact Solidity ABI signature:
    `executeAtomicBurnWstethTwoHop((uint64,bytes32,uint96,uint32,(address,address,uint24,int24,address),uint128,uint160,uint256,uint256,uint256,uint256,address[]))`.
    """
    _assert_wsteth_two_hop_intent_valid(intent)
    selector = bytes.fromhex(WSTETH_TWO_HOP_FUNCTION_SELECTOR[2:])
    pool_config_bytes = bytes.fromhex(intent.ekubo_pool_config[2:])
    encoded_args = abi_encode(
        [WSTETH_TWO_HOP_TUPLE_ABI_TYPE],
        [
            (
                intent.deadline,
                pool_config_bytes,
                intent.ekubo_sqrt_ratio_limit,
                intent.ekubo_skip_ahead,
                (
                    intent.univ4_currency0,
                    intent.univ4_currency1,
                    intent.univ4_fee,
                    intent.univ4_tick_spacing,
                    intent.univ4_hooks,
                ),
                intent.reth_out_wei,
                intent.univ4_sqrt_price_limit_x96,
                intent.max_eth_owed_wei,
                intent.min_reth_out_wei,
                intent.bribe_wei,
                intent.min_net_eth_wei,
                list(intent.minipools),
            )
        ],
    )
    return "0x" + (selector + encoded_args).hex()


def build_wsteth_two_hop_bundle_envelope(
    intent: WstethTwoHopBurnIntent,
    *,
    raw_txs: tuple[str, ...],
    target_block: int,
    state_block_number: int,
    min_timestamp: int,
    max_timestamp: int,
    expected_gross_wei: int,
    max_fee_per_gas_wei: int,
    max_priority_fee_per_gas_wei: int = 0,
    gas_limit: int = 1_000_000,
    builder_targets: tuple[str, ...] | None = None,
    chain_id: int = ETHEREUM_MAINNET_CHAIN_ID,
    policy: PbsBundlePolicy | None = None,
) -> PbsBundleEnvelope:
    """Construct a fail-closed shadow `PbsBundleEnvelope` for `atomic_wsteth_two_hop`.

    Enforces `WstethTwoHopBurnIntent` bounds, optional policy bribe cap, and locked
    `shadow_only=True`, `execution_eligible=False`, `release_permitted=False`.
    """
    _assert_wsteth_two_hop_intent_valid(intent)
    if policy is not None:
        if not isinstance(policy, PbsBundlePolicy):
            raise TypeError(f"policy must be a PbsBundlePolicy, got {type(policy).__name__}")
        if intent.bribe_wei > policy.max_bribe_wei:
            raise ValueError(
                f"intent.bribe_wei ({intent.bribe_wei}) exceeds "
                f"policy.max_bribe_wei ({policy.max_bribe_wei})"
            )
    resolved_targets = (
        tuple(endpoint.name for endpoint in DEFAULT_PBS_BUILDER_CATALOG)
        if builder_targets is None
        else builder_targets
    )
    return PbsBundleEnvelope(
        chain_id=chain_id,
        target_block=target_block,
        state_block_number=state_block_number,
        min_timestamp=min_timestamp,
        max_timestamp=max_timestamp,
        raw_txs=raw_txs,
        reverting_tx_hashes=(),
        expected_bribe_wei=intent.bribe_wei,
        expected_gross_wei=expected_gross_wei,
        max_fee_per_gas_wei=max_fee_per_gas_wei,
        max_priority_fee_per_gas_wei=max_priority_fee_per_gas_wei,
        gas_limit=gas_limit,
        builder_targets=resolved_targets,
        shadow_only=True,
        execution_eligible=False,
        release_permitted=False,
        executor_mode="atomic_wsteth_two_hop",
    )


@dataclass(frozen=True, slots=True)
class InventoryBurnPackedIntent:
    """Validated pure-integer intent matching `OasisInventoryBurnExecutor` packed entrypoints.

    Matches the exact Solidity fixed-width packed bit layout:
    - `word0`: `[0..95]` `reth_burn_amount_wei` (`uint96`, `> 0`),
      `[96..191]` `min_eth_out_wei` (`uint96`), `[192..255]` `bribe_wei` (`uint64`)
    - `word1`: `[0..95]` `min_net_eth_after_bribe_wei` (`uint96`),
      `[96..159]` `deadline` (`uint64`), `[160..255]` reserved (strictly `0`)

    Carries zero signing or broadcast authority (`shadow_only=True`,
    `execution_eligible=False`, `release_permitted=False`,
    `counts_toward_direct_5bps_gate=False`).
    """

    deadline: int
    reth_burn_amount_wei: int
    min_eth_out_wei: int
    bribe_wei: int
    min_net_eth_after_bribe_wei: int
    minipool: str | None = None
    minipools: tuple[str, ...] = ()
    max_bribe_wei: int = INVENTORY_PACKED_MAX_UINT64
    shadow_only: bool = True
    execution_eligible: bool = False
    release_permitted: bool = False
    counts_toward_direct_5bps_gate: bool = False

    def __post_init__(self) -> None:
        deadline = _check_strict_int(self.deadline, "deadline", non_negative=True)
        if deadline > INVENTORY_PACKED_MAX_UINT64:
            raise ValueError(f"deadline exceeds uint64 max ({INVENTORY_PACKED_MAX_UINT64})")

        burn_amount = _check_strict_int(
            self.reth_burn_amount_wei,
            "reth_burn_amount_wei",
            positive=True,
        )
        if burn_amount > INVENTORY_PACKED_MAX_UINT96:
            raise ValueError(
                f"reth_burn_amount_wei exceeds uint96 max ({INVENTORY_PACKED_MAX_UINT96})"
            )

        min_eth_out = _check_strict_int(
            self.min_eth_out_wei,
            "min_eth_out_wei",
            non_negative=True,
        )
        if min_eth_out > INVENTORY_PACKED_MAX_UINT96:
            raise ValueError(f"min_eth_out_wei exceeds uint96 max ({INVENTORY_PACKED_MAX_UINT96})")

        max_bribe = _check_strict_int(self.max_bribe_wei, "max_bribe_wei", non_negative=True)
        if max_bribe > INVENTORY_PACKED_MAX_UINT64:
            raise ValueError(f"max_bribe_wei exceeds uint64 max ({INVENTORY_PACKED_MAX_UINT64})")

        bribe = _check_strict_int(self.bribe_wei, "bribe_wei", non_negative=True)
        if bribe > INVENTORY_PACKED_MAX_UINT64:
            raise ValueError(f"bribe_wei exceeds uint64 max ({INVENTORY_PACKED_MAX_UINT64})")
        if bribe > max_bribe:
            raise ValueError(f"bribe_wei ({bribe}) exceeds max_bribe_wei ({max_bribe})")

        min_net = _check_strict_int(
            self.min_net_eth_after_bribe_wei,
            "min_net_eth_after_bribe_wei",
            non_negative=True,
        )
        if min_net > INVENTORY_PACKED_MAX_UINT96:
            raise ValueError(
                f"min_net_eth_after_bribe_wei exceeds uint96 max ({INVENTORY_PACKED_MAX_UINT96})"
            )

        normalized_minipool: str | None = None
        if self.minipool is not None:
            normalized_minipool = _validate_address_strict(
                self.minipool,
                "minipool",
                allow_zero=False,
            )

        if type(self.minipools) is not tuple:
            raise TypeError("minipools must be a tuple of addresses")
        if len(self.minipools) > 2:
            raise ValueError(
                "packed inventory burn supports at most 2 minipools (0d/1d/2d); "
                f"got {len(self.minipools)}"
            )
        normalized_minipools = tuple(
            _validate_address_strict(mp, f"minipools[{idx}]", allow_zero=False)
            for idx, mp in enumerate(self.minipools)
        )
        if len(normalized_minipools) == 2 and normalized_minipools[0] == normalized_minipools[1]:
            raise ValueError(
                f"minipools must not contain duplicate addresses: {normalized_minipools[0]}"
            )

        if normalized_minipool is not None:
            if len(normalized_minipools) == 0:
                normalized_minipools = (normalized_minipool,)
            elif len(normalized_minipools) == 1 and normalized_minipools[0] == normalized_minipool:
                pass
            else:
                raise ValueError("minipool and minipools cannot specify conflicting values")
        elif len(normalized_minipools) == 1:
            normalized_minipool = normalized_minipools[0]

        object.__setattr__(self, "minipool", normalized_minipool)
        object.__setattr__(self, "minipools", normalized_minipools)

        if _check_strict_bool(self.shadow_only, "shadow_only") is not True:
            raise ValueError("shadow_only must be True")
        if _check_strict_bool(self.execution_eligible, "execution_eligible") is not False:
            raise ValueError("execution_eligible must be False")
        if _check_strict_bool(self.release_permitted, "release_permitted") is not False:
            raise ValueError("release_permitted must be False")
        if (
            _check_strict_bool(
                self.counts_toward_direct_5bps_gate,
                "counts_toward_direct_5bps_gate",
            )
            is not False
        ):
            raise ValueError("counts_toward_direct_5bps_gate must be False")


def _assert_inventory_burn_packed_intent_valid(intent: InventoryBurnPackedIntent) -> None:
    """Defense-in-depth re-validation against bypassed `object.__new__` instances."""
    if not isinstance(intent, InventoryBurnPackedIntent):
        raise TypeError(f"intent must be an InventoryBurnPackedIntent, got {type(intent).__name__}")
    InventoryBurnPackedIntent(
        deadline=intent.deadline,
        reth_burn_amount_wei=intent.reth_burn_amount_wei,
        min_eth_out_wei=intent.min_eth_out_wei,
        bribe_wei=intent.bribe_wei,
        min_net_eth_after_bribe_wei=intent.min_net_eth_after_bribe_wei,
        minipool=intent.minipool,
        minipools=intent.minipools,
        max_bribe_wei=intent.max_bribe_wei,
        shadow_only=intent.shadow_only,
        execution_eligible=intent.execution_eligible,
        release_permitted=intent.release_permitted,
        counts_toward_direct_5bps_gate=intent.counts_toward_direct_5bps_gate,
    )


def pack_inventory_burn_words(intent: InventoryBurnPackedIntent) -> tuple[int, int]:
    """Pack an `InventoryBurnPackedIntent` into `(word0, word1)` matching Solidity bit-for-bit."""
    _assert_inventory_burn_packed_intent_valid(intent)
    word0 = intent.reth_burn_amount_wei | (intent.min_eth_out_wei << 96) | (intent.bribe_wei << 192)
    word1 = intent.min_net_eth_after_bribe_wei | (intent.deadline << 96)
    if (word1 >> 160) != 0:
        raise ValueError("packed word1 reserved upper bits [160..255] must be zero")
    return word0, word1


def encode_inventory_burn_packed_calldata(intent: InventoryBurnPackedIntent) -> bytes:
    """Pure-integer ABI encoder for packed inventory burn (68B 0d / 100B 1d / 132B 2d)."""
    _assert_inventory_burn_packed_intent_valid(intent)
    word0, word1 = pack_inventory_burn_words(intent)
    if len(intent.minipools) == 0:
        encoded = INVENTORY_PACKED_0D_SELECTOR + abi_encode(["uint256", "uint256"], [word0, word1])
        if len(encoded) != INVENTORY_PACKED_0D_CALLDATA_BYTES:
            raise RuntimeError(
                f"unexpected 0d packed calldata length: {len(encoded)} "
                f"(expected {INVENTORY_PACKED_0D_CALLDATA_BYTES})"
            )
        return encoded
    if len(intent.minipools) == 1:
        encoded = INVENTORY_PACKED_1D_SELECTOR + abi_encode(
            ["uint256", "uint256", "address"],
            [word0, word1, intent.minipools[0]],
        )
        if len(encoded) != INVENTORY_PACKED_1D_CALLDATA_BYTES:
            raise RuntimeError(
                f"unexpected 1d packed calldata length: {len(encoded)} "
                f"(expected {INVENTORY_PACKED_1D_CALLDATA_BYTES})"
            )
        return encoded
    encoded = INVENTORY_BURN_PACKED2_SELECTOR + abi_encode(
        ["uint256", "uint256", "address", "address"],
        [word0, word1, intent.minipools[0], intent.minipools[1]],
    )
    if len(encoded) != INVENTORY_BURN_PACKED2_CALLDATA_BYTES:
        raise RuntimeError(
            f"unexpected 2d packed calldata length: {len(encoded)} "
            f"(expected {INVENTORY_BURN_PACKED2_CALLDATA_BYTES})"
        )
    return encoded


def _validate_packed_bundle_envelope_controls(
    *,
    bribe_wei: int,
    policy: PbsBundlePolicy | None,
    simulation_method: PbsSimulationProtocol | None,
    shadow_only: bool,
    execution_eligible: bool,
    release_permitted: bool,
    counts_toward_direct_5bps_gate: bool,
) -> None:
    """Shared fail-closed non-authority, method, and policy guards for packed bundle builders."""
    if _check_strict_bool(shadow_only, "shadow_only") is not True:
        raise ValueError("shadow_only must be True (bundle submission is forbidden)")
    if _check_strict_bool(execution_eligible, "execution_eligible") is not False:
        raise ValueError("execution_eligible must be False")
    if _check_strict_bool(release_permitted, "release_permitted") is not False:
        raise ValueError("release_permitted must be False")
    if (
        _check_strict_bool(counts_toward_direct_5bps_gate, "counts_toward_direct_5bps_gate")
        is not False
    ):
        raise ValueError("counts_toward_direct_5bps_gate must be False")

    if simulation_method is not None:
        if type(simulation_method) is not str:
            raise TypeError(
                f"simulation_method must be a str, got {type(simulation_method).__name__}"
            )
        if simulation_method in FORBIDDEN_SUBMISSION_METHODS:
            raise ValueError(
                f"simulation_method {simulation_method!r} is forbidden (zero submission authority)"
            )
        if simulation_method not in ALLOWED_SIMULATION_METHODS:
            raise ValueError(
                f"simulation_method must be one of {sorted(ALLOWED_SIMULATION_METHODS)}, "
                f"got {simulation_method!r}"
            )

    if policy is not None:
        if not isinstance(policy, PbsBundlePolicy):
            raise TypeError(f"policy must be a PbsBundlePolicy, got {type(policy).__name__}")
        # Revalidate policy fields in case constructed via object.__new__.
        PbsBundlePolicy(
            max_bribe_wei=policy.max_bribe_wei,
            max_bribe_share_of_gross_bps=policy.max_bribe_share_of_gross_bps,
            max_priority_fee_wei=policy.max_priority_fee_wei,
            max_base_fee_multiplier_bps=policy.max_base_fee_multiplier_bps,
            max_slot_window_s=policy.max_slot_window_s,
            allow_reverting_txs=policy.allow_reverting_txs,
        )
        if bribe_wei > policy.max_bribe_wei:
            raise ValueError(
                f"intent.bribe_wei ({bribe_wei}) exceeds "
                f"policy.max_bribe_wei ({policy.max_bribe_wei})"
            )


def build_inventory_packed_bundle_envelope(
    intent: InventoryBurnPackedIntent,
    *,
    raw_txs: tuple[str, ...],
    target_block: int,
    state_block_number: int,
    min_timestamp: int,
    max_timestamp: int,
    expected_gross_wei: int,
    max_fee_per_gas_wei: int,
    max_priority_fee_per_gas_wei: int = 0,
    gas_limit: int = 300_000,
    builder_targets: tuple[str, ...] | None = None,
    chain_id: int = ETHEREUM_MAINNET_CHAIN_ID,
    policy: PbsBundlePolicy | None = None,
    simulation_method: PbsSimulationProtocol | None = None,
    shadow_only: bool = True,
    execution_eligible: bool = False,
    release_permitted: bool = False,
    counts_toward_direct_5bps_gate: bool = False,
) -> PbsBundleEnvelope:
    """Construct a fail-closed shadow `PbsBundleEnvelope` for packed `inventory` execution.

    Enforces `InventoryBurnPackedIntent` bounds and packed calldata integrity (68B 0d / 100B 1d /
    132B 2d), rejects forbidden submission RPC methods (`eth_sendBundle` / `mev_sendBundle`),
    validates optional `PbsBundlePolicy` caps, and locks `shadow_only=True`,
    `execution_eligible=False`, `release_permitted=False`, and
    `counts_toward_direct_5bps_gate=False`.
    """
    _assert_inventory_burn_packed_intent_valid(intent)
    _validate_packed_bundle_envelope_controls(
        bribe_wei=intent.bribe_wei,
        policy=policy,
        simulation_method=simulation_method,
        shadow_only=shadow_only,
        execution_eligible=execution_eligible,
        release_permitted=release_permitted,
        counts_toward_direct_5bps_gate=counts_toward_direct_5bps_gate,
    )

    # Verify packed calldata builds cleanly (68B 0d / 100B 1d / 132B 2d) before building envelope.
    encode_inventory_burn_packed_calldata(intent)

    resolved_targets = (
        tuple(endpoint.name for endpoint in DEFAULT_PBS_BUILDER_CATALOG)
        if builder_targets is None
        else builder_targets
    )
    return PbsBundleEnvelope(
        chain_id=chain_id,
        target_block=target_block,
        state_block_number=state_block_number,
        min_timestamp=min_timestamp,
        max_timestamp=max_timestamp,
        raw_txs=raw_txs,
        reverting_tx_hashes=(),
        expected_bribe_wei=intent.bribe_wei,
        expected_gross_wei=expected_gross_wei,
        max_fee_per_gas_wei=max_fee_per_gas_wei,
        max_priority_fee_per_gas_wei=max_priority_fee_per_gas_wei,
        gas_limit=gas_limit,
        builder_targets=resolved_targets,
        shadow_only=True,
        execution_eligible=False,
        release_permitted=False,
        executor_mode="inventory",
    )


@dataclass(frozen=True, slots=True)
class AtomicEkuboBurnPackedIntent:
    """Validated pure-integer intent for `OasisAtomicRethBurnExecutor` packed Ekubo entrypoints.

    Matches the exact Solidity fixed-width packed bit layout (`100 B` 0d / `132 B` 1d):
    - `pool_config`: 32-byte non-zero Ekubo PoolConfig with zero upper-20B extension address
    - `minipools`: `()` for 0d `executeAtomicBurnEkuboPacked` (100 B) or `(minipool,)` for 1d
      `executeAtomicBurnEkuboPacked1` (132 B, non-zero 20-byte address)
    - `word0`: `[0..95]` `abs_swap_amount_wei` (`uint96`, `> 0`),
      `[96..191]` `sqrt_ratio_limit` (`uint96`, `> 0`), `[192..255]` `bribe_wei` (`uint64`)
    - `word1`: `[0..95]` `min_reth_out_wei` (`uint96`, `> 0`),
      `[96..159]` `deadline` (`uint64`), `[160..223]` `min_net_eth_after_bribe_wei` (`uint64`),
      `[224..254]` `skip_ahead` (`uint31`, `<= 0x7FFF_FFFF`), `[255]` reserved (strictly `0`)

    Carries zero signing or broadcast authority (`shadow_only=True`,
    `execution_eligible=False`, `release_permitted=False`,
    `counts_toward_direct_5bps_gate=False`).
    """

    pool_config: str
    abs_swap_amount_wei: int
    sqrt_ratio_limit: int
    bribe_wei: int
    min_reth_out_wei: int
    deadline: int
    min_net_eth_after_bribe_wei: int
    skip_ahead: int = 0
    minipools: tuple[str, ...] = ()
    max_bribe_wei: int = ATOMIC_EKUBO_PACKED_MAX_UINT64
    shadow_only: bool = True
    execution_eligible: bool = False
    release_permitted: bool = False
    counts_toward_direct_5bps_gate: bool = False

    def __post_init__(self) -> None:
        pool_cfg = _validate_ekubo_pool_config_hex(self.pool_config, "pool_config")
        object.__setattr__(self, "pool_config", pool_cfg)

        abs_swap = _check_strict_int(
            self.abs_swap_amount_wei,
            "abs_swap_amount_wei",
            positive=True,
        )
        if abs_swap > ATOMIC_EKUBO_PACKED_MAX_UINT96:
            raise ValueError(
                f"abs_swap_amount_wei exceeds uint96 max ({ATOMIC_EKUBO_PACKED_MAX_UINT96})"
            )

        sqrt_lim = _check_strict_int(
            self.sqrt_ratio_limit,
            "sqrt_ratio_limit",
            positive=True,
        )
        if sqrt_lim > ATOMIC_EKUBO_PACKED_MAX_UINT96:
            raise ValueError(
                f"sqrt_ratio_limit exceeds uint96 max ({ATOMIC_EKUBO_PACKED_MAX_UINT96})"
            )

        max_bribe = _check_strict_int(self.max_bribe_wei, "max_bribe_wei", non_negative=True)
        if max_bribe > ATOMIC_EKUBO_PACKED_MAX_UINT64:
            raise ValueError(f"max_bribe_wei exceeds uint64 max ({ATOMIC_EKUBO_PACKED_MAX_UINT64})")

        bribe = _check_strict_int(self.bribe_wei, "bribe_wei", non_negative=True)
        if bribe > ATOMIC_EKUBO_PACKED_MAX_UINT64:
            raise ValueError(f"bribe_wei exceeds uint64 max ({ATOMIC_EKUBO_PACKED_MAX_UINT64})")
        if bribe > max_bribe:
            raise ValueError(f"bribe_wei ({bribe}) exceeds max_bribe_wei ({max_bribe})")

        min_reth = _check_strict_int(
            self.min_reth_out_wei,
            "min_reth_out_wei",
            positive=True,
        )
        if min_reth > ATOMIC_EKUBO_PACKED_MAX_UINT96:
            raise ValueError(
                f"min_reth_out_wei exceeds uint96 max ({ATOMIC_EKUBO_PACKED_MAX_UINT96})"
            )

        deadline = _check_strict_int(self.deadline, "deadline", non_negative=True)
        if deadline > ATOMIC_EKUBO_PACKED_MAX_UINT64:
            raise ValueError(f"deadline exceeds uint64 max ({ATOMIC_EKUBO_PACKED_MAX_UINT64})")

        min_net = _check_strict_int(
            self.min_net_eth_after_bribe_wei,
            "min_net_eth_after_bribe_wei",
            non_negative=True,
        )
        if min_net > ATOMIC_EKUBO_PACKED_MAX_UINT64:
            raise ValueError(
                f"min_net_eth_after_bribe_wei exceeds uint64 max ({ATOMIC_EKUBO_PACKED_MAX_UINT64})"
            )

        skip = _check_strict_int(self.skip_ahead, "skip_ahead", non_negative=True)
        if skip > ATOMIC_EKUBO_PACKED_MAX_SKIP_AHEAD:
            raise ValueError(f"skip_ahead exceeds max ({ATOMIC_EKUBO_PACKED_MAX_SKIP_AHEAD})")

        if type(self.minipools) is not tuple:
            raise TypeError("minipools must be a tuple of addresses")
        if len(self.minipools) > 1:
            raise ValueError(
                "packed atomic Ekubo burn supports at most 1 minipool (0d or 1d); "
                f"got {len(self.minipools)}"
            )
        normalized_minipools = tuple(
            _validate_address_strict(mp, f"minipools[{idx}]", allow_zero=False)
            for idx, mp in enumerate(self.minipools)
        )
        object.__setattr__(self, "minipools", normalized_minipools)

        if _check_strict_bool(self.shadow_only, "shadow_only") is not True:
            raise ValueError("shadow_only must be True")
        if _check_strict_bool(self.execution_eligible, "execution_eligible") is not False:
            raise ValueError("execution_eligible must be False")
        if _check_strict_bool(self.release_permitted, "release_permitted") is not False:
            raise ValueError("release_permitted must be False")
        if (
            _check_strict_bool(
                self.counts_toward_direct_5bps_gate,
                "counts_toward_direct_5bps_gate",
            )
            is not False
        ):
            raise ValueError("counts_toward_direct_5bps_gate must be False")


def _assert_atomic_ekubo_burn_packed_intent_valid(intent: AtomicEkuboBurnPackedIntent) -> None:
    """Defense-in-depth re-validation against bypassed `object.__new__` instances."""
    if not isinstance(intent, AtomicEkuboBurnPackedIntent):
        raise TypeError(
            f"intent must be an AtomicEkuboBurnPackedIntent, got {type(intent).__name__}"
        )
    AtomicEkuboBurnPackedIntent(
        pool_config=intent.pool_config,
        abs_swap_amount_wei=intent.abs_swap_amount_wei,
        sqrt_ratio_limit=intent.sqrt_ratio_limit,
        bribe_wei=intent.bribe_wei,
        min_reth_out_wei=intent.min_reth_out_wei,
        deadline=intent.deadline,
        min_net_eth_after_bribe_wei=intent.min_net_eth_after_bribe_wei,
        skip_ahead=intent.skip_ahead,
        minipools=intent.minipools,
        max_bribe_wei=intent.max_bribe_wei,
        shadow_only=intent.shadow_only,
        execution_eligible=intent.execution_eligible,
        release_permitted=intent.release_permitted,
        counts_toward_direct_5bps_gate=intent.counts_toward_direct_5bps_gate,
    )


def pack_atomic_ekubo_burn_words(intent: AtomicEkuboBurnPackedIntent) -> tuple[int, int]:
    """Pack an `AtomicEkuboBurnPackedIntent` into `(word0, word1)` matching Solidity bit-for-bit."""
    _assert_atomic_ekubo_burn_packed_intent_valid(intent)
    word0 = intent.abs_swap_amount_wei | (intent.sqrt_ratio_limit << 96) | (intent.bribe_wei << 192)
    word1 = (
        intent.min_reth_out_wei
        | (intent.deadline << 96)
        | (intent.min_net_eth_after_bribe_wei << 160)
        | (intent.skip_ahead << 224)
    )
    if (word1 >> 255) != 0:
        raise ValueError("packed word1 reserved bit [255] must be zero")
    return word0, word1


def encode_atomic_ekubo_burn_packed_calldata(intent: AtomicEkuboBurnPackedIntent) -> bytes:
    """Pure-integer ABI encoder for packed atomic Ekubo burn (100B 0d / 132B 1d)."""
    _assert_atomic_ekubo_burn_packed_intent_valid(intent)
    word0, word1 = pack_atomic_ekubo_burn_words(intent)
    pool_cfg_bytes = bytes.fromhex(intent.pool_config[2:])
    if len(intent.minipools) == 0:
        encoded = ATOMIC_EKUBO_PACKED_SELECTOR + abi_encode(
            ["bytes32", "uint256", "uint256"],
            [pool_cfg_bytes, word0, word1],
        )
        if len(encoded) != ATOMIC_EKUBO_PACKED_CALLDATA_BYTES:
            raise RuntimeError(
                f"unexpected 0d atomic Ekubo packed calldata length: {len(encoded)} "
                f"(expected {ATOMIC_EKUBO_PACKED_CALLDATA_BYTES})"
            )
        return encoded
    encoded = ATOMIC_EKUBO_BURN_PACKED1_SELECTOR + abi_encode(
        ["bytes32", "address", "uint256", "uint256"],
        [pool_cfg_bytes, intent.minipools[0], word0, word1],
    )
    if len(encoded) != ATOMIC_EKUBO_BURN_PACKED1_CALLDATA_BYTES:
        raise RuntimeError(
            f"unexpected 1d atomic Ekubo packed calldata length: {len(encoded)} "
            f"(expected {ATOMIC_EKUBO_BURN_PACKED1_CALLDATA_BYTES})"
        )
    return encoded


def build_atomic_ekubo_packed_bundle_envelope(
    intent: AtomicEkuboBurnPackedIntent,
    *,
    raw_txs: tuple[str, ...],
    target_block: int,
    state_block_number: int,
    min_timestamp: int,
    max_timestamp: int,
    expected_gross_wei: int,
    max_fee_per_gas_wei: int,
    max_priority_fee_per_gas_wei: int = 0,
    gas_limit: int = 500_000,
    builder_targets: tuple[str, ...] | None = None,
    chain_id: int = ETHEREUM_MAINNET_CHAIN_ID,
    policy: PbsBundlePolicy | None = None,
    simulation_method: PbsSimulationProtocol | None = None,
    shadow_only: bool = True,
    execution_eligible: bool = False,
    release_permitted: bool = False,
    counts_toward_direct_5bps_gate: bool = False,
) -> PbsBundleEnvelope:
    """Construct a fail-closed shadow `PbsBundleEnvelope` for packed `atomic_ekubo` execution.

    Enforces `AtomicEkuboBurnPackedIntent` bounds and exact 100B (0d) / 132B (1d) calldata
    integrity, rejects forbidden submission RPC methods (`eth_sendBundle` / `mev_sendBundle`),
    validates optional `PbsBundlePolicy` caps, and locks `shadow_only=True`,
    `execution_eligible=False`, `release_permitted=False`, and
    `counts_toward_direct_5bps_gate=False`.
    """
    _assert_atomic_ekubo_burn_packed_intent_valid(intent)
    _validate_packed_bundle_envelope_controls(
        bribe_wei=intent.bribe_wei,
        policy=policy,
        simulation_method=simulation_method,
        shadow_only=shadow_only,
        execution_eligible=execution_eligible,
        release_permitted=release_permitted,
        counts_toward_direct_5bps_gate=counts_toward_direct_5bps_gate,
    )

    # Verify exact 100B (0d) or 132B (1d) packed calldata builds cleanly before building envelope.
    encode_atomic_ekubo_burn_packed_calldata(intent)

    resolved_targets = (
        tuple(endpoint.name for endpoint in DEFAULT_PBS_BUILDER_CATALOG)
        if builder_targets is None
        else builder_targets
    )
    return PbsBundleEnvelope(
        chain_id=chain_id,
        target_block=target_block,
        state_block_number=state_block_number,
        min_timestamp=min_timestamp,
        max_timestamp=max_timestamp,
        raw_txs=raw_txs,
        reverting_tx_hashes=(),
        expected_bribe_wei=intent.bribe_wei,
        expected_gross_wei=expected_gross_wei,
        max_fee_per_gas_wei=max_fee_per_gas_wei,
        max_priority_fee_per_gas_wei=max_priority_fee_per_gas_wei,
        gas_limit=gas_limit,
        builder_targets=resolved_targets,
        shadow_only=True,
        execution_eligible=False,
        release_permitted=False,
        executor_mode="atomic_ekubo",
    )


@dataclass(frozen=True, slots=True)
class AtomicWstethTwoHopBurnPackedIntent:
    """Validated pure-integer intent for packed wstETH two-hop burn (164B 0d / 196B 1d).

    Matches the exact Solidity fixed-width hookless packed bit layout (`164 B` 0d / `196 B` 1d):
    - `ekubo_pool_config`: 32-byte non-zero Ekubo PoolConfig with zero upper-20B extension
    - `minipools`: `()` for 0d `executeAtomicBurnWstethTwoHopPacked` (164 B) or `(minipool,)` for
      1d `executeAtomicBurnWstethTwoHopPacked1` (196 B, non-zero 20-byte address)
    - `word0`: `[0..159]` `intermediate_token` (`address`, non-zero `< reth_address`),
      `[160..183]` `univ4_fee` (`uint24`, `0..1_000_000`),
      `[184..207]` `univ4_tick_spacing` (`int24`, `1..32_767`),
      `[208..238]` `ekubo_skip_ahead` (`uint31`, `0..0x7FFF_FFFF`),
      `[239..255]` reserved (strictly `0`)
    - `word1`: `[0..95]` `reth_out_wei` (`uint96`, `> 0`),
      `[96..191]` `ekubo_sqrt_ratio_limit` (`uint96`, `> 0`), `[192..255]` `bribe_wei` (`uint64`)
    - `word2`: `[0..95]` `max_eth_owed_wei` (`uint96`, `> 0`),
      `[96..191]` `min_reth_out_wei` (`uint96`, `> 0`), `[192..255]` `deadline` (`uint64`)
    - `word3`: `[0..159]` `univ4_sqrt_price_limit_x96` (`uint160`, strictly within `(MIN, MAX)`),
      `[160..223]` `min_net_eth_after_bribe_wei` (`uint64`),
      `[224..255]` reserved (strictly `0`)

    Carries zero signing or broadcast authority (`shadow_only=True`,
    `execution_eligible=False`, `release_permitted=False`,
    `counts_toward_direct_5bps_gate=False`).
    """

    ekubo_pool_config: str
    univ4_fee: int
    univ4_tick_spacing: int
    reth_out_wei: int
    ekubo_sqrt_ratio_limit: int
    bribe_wei: int
    max_eth_owed_wei: int
    min_reth_out_wei: int
    deadline: int
    univ4_sqrt_price_limit_x96: int
    min_net_eth_after_bribe_wei: int
    ekubo_skip_ahead: int = 0
    intermediate_token: str = CANONICAL_WSTETH_TOKEN
    univ4_hooks: str = CANONICAL_ZERO_ADDRESS
    minipools: tuple[str, ...] = ()
    reth_address: str = CANONICAL_RETH_TOKEN
    max_bribe_wei: int = ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64
    shadow_only: bool = True
    execution_eligible: bool = False
    release_permitted: bool = False
    counts_toward_direct_5bps_gate: bool = False

    def __post_init__(self) -> None:
        pool_cfg = _validate_ekubo_pool_config_hex(self.ekubo_pool_config, "ekubo_pool_config")
        object.__setattr__(self, "ekubo_pool_config", pool_cfg)

        interm = _validate_address_strict(
            self.intermediate_token,
            "intermediate_token",
            allow_zero=False,
        )
        reth = _validate_address_strict(self.reth_address, "reth_address", allow_zero=False)
        if interm == reth:
            raise ValueError("intermediate_token must differ from reth_address")
        if int(interm, 16) >= int(reth, 16):
            raise ValueError("intermediate_token must be strictly less than reth_address for UniV4")
        object.__setattr__(self, "intermediate_token", interm)
        object.__setattr__(self, "reth_address", reth)

        hooks = _validate_address_strict(self.univ4_hooks, "univ4_hooks", allow_zero=True)
        if hooks != CANONICAL_ZERO_ADDRESS:
            raise ValueError("univ4_hooks must be the zero address (hookless pool invariant)")
        object.__setattr__(self, "univ4_hooks", hooks)

        fee = _check_strict_int(self.univ4_fee, "univ4_fee", non_negative=True)
        if fee > ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_LP_FEE:
            raise ValueError(
                f"univ4_fee exceeds max LP fee ({ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_LP_FEE})"
            )

        tick_spacing = _check_strict_int(
            self.univ4_tick_spacing,
            "univ4_tick_spacing",
            positive=True,
        )
        if tick_spacing > ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_TICK_SPACING:
            raise ValueError(
                "univ4_tick_spacing exceeds max "
                f"({ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_TICK_SPACING})"
            )

        skip = _check_strict_int(self.ekubo_skip_ahead, "ekubo_skip_ahead", non_negative=True)
        if skip > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_SKIP_AHEAD:
            raise ValueError(
                f"ekubo_skip_ahead exceeds max ({ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_SKIP_AHEAD})"
            )

        reth_out = _check_strict_int(self.reth_out_wei, "reth_out_wei", positive=True)
        if reth_out > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96:
            raise ValueError(
                f"reth_out_wei exceeds uint96 max ({ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96})"
            )

        ekubo_sqrt = _check_strict_int(
            self.ekubo_sqrt_ratio_limit,
            "ekubo_sqrt_ratio_limit",
            positive=True,
        )
        if ekubo_sqrt > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96:
            raise ValueError(
                "ekubo_sqrt_ratio_limit exceeds uint96 max "
                f"({ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96})"
            )

        max_bribe = _check_strict_int(self.max_bribe_wei, "max_bribe_wei", non_negative=True)
        if max_bribe > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64:
            raise ValueError(
                f"max_bribe_wei exceeds uint64 max ({ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64})"
            )

        bribe = _check_strict_int(self.bribe_wei, "bribe_wei", non_negative=True)
        if bribe > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64:
            raise ValueError(
                f"bribe_wei exceeds uint64 max ({ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64})"
            )
        if bribe > max_bribe:
            raise ValueError(f"bribe_wei ({bribe}) exceeds max_bribe_wei ({max_bribe})")

        max_eth = _check_strict_int(self.max_eth_owed_wei, "max_eth_owed_wei", positive=True)
        if max_eth > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96:
            raise ValueError(
                f"max_eth_owed_wei exceeds uint96 max ({ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96})"
            )

        min_reth = _check_strict_int(self.min_reth_out_wei, "min_reth_out_wei", positive=True)
        if min_reth > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96:
            raise ValueError(
                f"min_reth_out_wei exceeds uint96 max ({ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96})"
            )

        deadline = _check_strict_int(self.deadline, "deadline", non_negative=True)
        if deadline > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64:
            raise ValueError(
                f"deadline exceeds uint64 max ({ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64})"
            )

        v4_sqrt = _check_strict_int(
            self.univ4_sqrt_price_limit_x96,
            "univ4_sqrt_price_limit_x96",
            positive=True,
        )
        if not (
            ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MIN_SQRT_PRICE_X96
            < v4_sqrt
            < ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_SQRT_PRICE_X96
        ):
            raise ValueError("univ4_sqrt_price_limit_x96 must lie strictly within (MIN, MAX)")

        min_net = _check_strict_int(
            self.min_net_eth_after_bribe_wei,
            "min_net_eth_after_bribe_wei",
            non_negative=True,
        )
        if min_net > ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64:
            raise ValueError(
                "min_net_eth_after_bribe_wei exceeds uint64 max "
                f"({ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64})"
            )

        if type(self.minipools) is not tuple:
            raise TypeError("minipools must be a tuple of addresses")
        if len(self.minipools) > 1:
            raise ValueError(
                "packed atomic two-hop burn supports at most 1 minipool (0d or 1d); "
                f"got {len(self.minipools)}"
            )
        normalized_minipools = tuple(
            _validate_address_strict(mp, f"minipools[{idx}]", allow_zero=False)
            for idx, mp in enumerate(self.minipools)
        )
        object.__setattr__(self, "minipools", normalized_minipools)

        if _check_strict_bool(self.shadow_only, "shadow_only") is not True:
            raise ValueError("shadow_only must be True")
        if _check_strict_bool(self.execution_eligible, "execution_eligible") is not False:
            raise ValueError("execution_eligible must be False")
        if _check_strict_bool(self.release_permitted, "release_permitted") is not False:
            raise ValueError("release_permitted must be False")
        if (
            _check_strict_bool(
                self.counts_toward_direct_5bps_gate,
                "counts_toward_direct_5bps_gate",
            )
            is not False
        ):
            raise ValueError("counts_toward_direct_5bps_gate must be False")


def _assert_atomic_wsteth_two_hop_burn_packed_intent_valid(
    intent: AtomicWstethTwoHopBurnPackedIntent,
) -> None:
    """Defense-in-depth re-validation against bypassed `object.__new__` instances."""
    if not isinstance(intent, AtomicWstethTwoHopBurnPackedIntent):
        raise TypeError(
            f"intent must be an AtomicWstethTwoHopBurnPackedIntent, got {type(intent).__name__}"
        )
    AtomicWstethTwoHopBurnPackedIntent(
        ekubo_pool_config=intent.ekubo_pool_config,
        univ4_fee=intent.univ4_fee,
        univ4_tick_spacing=intent.univ4_tick_spacing,
        reth_out_wei=intent.reth_out_wei,
        ekubo_sqrt_ratio_limit=intent.ekubo_sqrt_ratio_limit,
        bribe_wei=intent.bribe_wei,
        max_eth_owed_wei=intent.max_eth_owed_wei,
        min_reth_out_wei=intent.min_reth_out_wei,
        deadline=intent.deadline,
        univ4_sqrt_price_limit_x96=intent.univ4_sqrt_price_limit_x96,
        min_net_eth_after_bribe_wei=intent.min_net_eth_after_bribe_wei,
        ekubo_skip_ahead=intent.ekubo_skip_ahead,
        intermediate_token=intent.intermediate_token,
        univ4_hooks=intent.univ4_hooks,
        minipools=intent.minipools,
        reth_address=intent.reth_address,
        max_bribe_wei=intent.max_bribe_wei,
        shadow_only=intent.shadow_only,
        execution_eligible=intent.execution_eligible,
        release_permitted=intent.release_permitted,
        counts_toward_direct_5bps_gate=intent.counts_toward_direct_5bps_gate,
    )


def pack_atomic_wsteth_two_hop_words(
    intent: AtomicWstethTwoHopBurnPackedIntent,
) -> tuple[int, int, int, int]:
    """Pack an `AtomicWstethTwoHopBurnPackedIntent` into `(word0, word1, word2, word3)`."""
    _assert_atomic_wsteth_two_hop_burn_packed_intent_valid(intent)
    interm_norm = _validate_address_strict(
        intent.intermediate_token,
        "intermediate_token",
        allow_zero=False,
    )
    word0 = (
        int(interm_norm, 16)
        | (intent.univ4_fee << 160)
        | (intent.univ4_tick_spacing << 184)
        | (intent.ekubo_skip_ahead << 208)
    )
    word1 = intent.reth_out_wei | (intent.ekubo_sqrt_ratio_limit << 96) | (intent.bribe_wei << 192)
    word2 = intent.max_eth_owed_wei | (intent.min_reth_out_wei << 96) | (intent.deadline << 192)
    word3 = intent.univ4_sqrt_price_limit_x96 | (intent.min_net_eth_after_bribe_wei << 160)
    if (word0 >> 239) != 0:
        raise ValueError("packed word0 reserved bits [239..255] must be zero")
    if (word3 >> 224) != 0:
        raise ValueError("packed word3 reserved bits [224..255] must be zero")
    return word0, word1, word2, word3


def encode_atomic_wsteth_two_hop_packed_calldata(
    intent: AtomicWstethTwoHopBurnPackedIntent,
) -> bytes:
    """Pure-integer ABI encoder for packed wstETH two-hop burn (164B 0d / 196B 1d)."""
    _assert_atomic_wsteth_two_hop_burn_packed_intent_valid(intent)
    word0, word1, word2, word3 = pack_atomic_wsteth_two_hop_words(intent)
    pool_cfg_bytes = bytes.fromhex(intent.ekubo_pool_config[2:])
    if len(intent.minipools) == 0:
        encoded = ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR + abi_encode(
            ["bytes32", "uint256", "uint256", "uint256", "uint256"],
            [pool_cfg_bytes, word0, word1, word2, word3],
        )
        if len(encoded) != ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES:
            raise RuntimeError(
                f"unexpected 0d atomic wstETH two-hop packed calldata length: {len(encoded)} "
                f"(expected {ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES})"
            )
        return encoded
    encoded = ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR + abi_encode(
        ["bytes32", "address", "uint256", "uint256", "uint256", "uint256"],
        [pool_cfg_bytes, intent.minipools[0], word0, word1, word2, word3],
    )
    if len(encoded) != ATOMIC_WSTETH_TWO_HOP_PACKED1_CALLDATA_BYTES:
        raise RuntimeError(
            f"unexpected 1d atomic wstETH two-hop packed calldata length: {len(encoded)} "
            f"(expected {ATOMIC_WSTETH_TWO_HOP_PACKED1_CALLDATA_BYTES})"
        )
    return encoded


def build_atomic_wsteth_two_hop_packed_bundle_envelope(
    intent: AtomicWstethTwoHopBurnPackedIntent,
    *,
    raw_txs: tuple[str, ...],
    target_block: int,
    state_block_number: int,
    min_timestamp: int,
    max_timestamp: int,
    expected_gross_wei: int,
    max_fee_per_gas_wei: int,
    max_priority_fee_per_gas_wei: int = 0,
    gas_limit: int = 1_000_000,
    builder_targets: tuple[str, ...] | None = None,
    chain_id: int = ETHEREUM_MAINNET_CHAIN_ID,
    policy: PbsBundlePolicy | None = None,
    simulation_method: PbsSimulationProtocol | None = None,
    shadow_only: bool = True,
    execution_eligible: bool = False,
    release_permitted: bool = False,
    counts_toward_direct_5bps_gate: bool = False,
) -> PbsBundleEnvelope:
    """Construct a fail-closed shadow `PbsBundleEnvelope` for packed `atomic_wsteth_two_hop`.

    Enforces `AtomicWstethTwoHopBurnPackedIntent` bounds and exact 164B (0d) / 196B (1d) calldata
    integrity, rejects forbidden submission RPC methods (`eth_sendBundle` / `mev_sendBundle`),
    validates optional `PbsBundlePolicy` caps, and locks `shadow_only=True`,
    `execution_eligible=False`, `release_permitted=False`, and
    `counts_toward_direct_5bps_gate=False`.
    """
    _assert_atomic_wsteth_two_hop_burn_packed_intent_valid(intent)
    _validate_packed_bundle_envelope_controls(
        bribe_wei=intent.bribe_wei,
        policy=policy,
        simulation_method=simulation_method,
        shadow_only=shadow_only,
        execution_eligible=execution_eligible,
        release_permitted=release_permitted,
        counts_toward_direct_5bps_gate=counts_toward_direct_5bps_gate,
    )

    # Verify exact 164B (0d) or 196B (1d) packed calldata builds cleanly before building envelope.
    encode_atomic_wsteth_two_hop_packed_calldata(intent)

    resolved_targets = (
        tuple(endpoint.name for endpoint in DEFAULT_PBS_BUILDER_CATALOG)
        if builder_targets is None
        else builder_targets
    )
    return PbsBundleEnvelope(
        chain_id=chain_id,
        target_block=target_block,
        state_block_number=state_block_number,
        min_timestamp=min_timestamp,
        max_timestamp=max_timestamp,
        raw_txs=raw_txs,
        reverting_tx_hashes=(),
        expected_bribe_wei=intent.bribe_wei,
        expected_gross_wei=expected_gross_wei,
        max_fee_per_gas_wei=max_fee_per_gas_wei,
        max_priority_fee_per_gas_wei=max_priority_fee_per_gas_wei,
        gas_limit=gas_limit,
        builder_targets=resolved_targets,
        shadow_only=True,
        execution_eligible=False,
        release_permitted=False,
        executor_mode="atomic_wsteth_two_hop",
    )


@dataclass(frozen=True, slots=True)
class BundleValidationVerdict:
    """Deterministic pre-simulation admission verdict for a PBS bundle envelope."""

    admitted: bool
    rejection_reasons: tuple[str, ...]
    max_allowed_fee_per_gas_wei: int
    max_allowed_bribe_wei: int
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        admitted = _check_strict_bool(self.admitted, "admitted")
        if type(self.rejection_reasons) is not tuple or any(
            type(reason) is not str or not reason for reason in self.rejection_reasons
        ):
            raise TypeError("rejection_reasons must be a tuple of non-empty strings")
        _check_strict_int(
            self.max_allowed_fee_per_gas_wei,
            "max_allowed_fee_per_gas_wei",
            non_negative=True,
        )
        _check_strict_int(
            self.max_allowed_bribe_wei,
            "max_allowed_bribe_wei",
            non_negative=True,
        )
        if _check_strict_bool(self.execution_eligible, "execution_eligible") is not False:
            raise ValueError("execution_eligible must be False")
        if _check_strict_bool(self.release_permitted, "release_permitted") is not False:
            raise ValueError("release_permitted must be False")
        if admitted != (len(self.rejection_reasons) == 0):
            raise ValueError("admitted must be True iff rejection_reasons is empty")


@dataclass(frozen=True, slots=True)
class BundleSimulationResult:
    """Authoritative pure-integer simulation outcome for one PBS bundle."""

    status: int
    reverting: bool
    coinbase_diff_wei: int
    gas_used: int
    eth_received_wei: int
    bribe_wei: int
    tx_gas_fee_wei: int
    tx_hash: str = ""
    revert_reason: str = ""
    executor_eth_before_wei: int | None = None
    executor_reth_before_wei: int | None = None
    executor_eth_after_wei: int | None = None
    executor_reth_after_wei: int | None = None
    eth_redeemed_wei: int | None = None
    eth_owed_wei: int | None = None
    gross_profit_wei: int | None = None
    tokens_burned_event_count: int | None = None
    ekubo_reth_swapped_wei: int | None = None
    univ4_reth_swapped_wei: int | None = None
    ekubo_swap_event_verified: bool | None = None
    univ4_swap_event_verified: bool | None = None
    single_burn_verified: bool | None = None
    univ3_reth_swapped_wei: int | None = None
    univ3_weth_owed_wei: int | None = None
    univ3_swap_event_verified: bool | None = None
    tri_venue_swap_events_verified: bool | None = None
    executor_wsteth_before_wei: int | None = None
    executor_wsteth_after_wei: int | None = None
    ekubo_wsteth_out_wei: int | None = None
    univ4_wsteth_in_wei: int | None = None
    wsteth_transfer_wei: int | None = None
    wsteth_transfer_event_verified: bool | None = None
    wsteth_conservation_verified: bool | None = None

    def __post_init__(self) -> None:
        status = _check_strict_int(self.status, "status", non_negative=True)
        if status not in (0, 1):
            raise ValueError(f"status must be 0 or 1, got {status}")
        _check_strict_bool(self.reverting, "reverting")
        _check_strict_int(self.coinbase_diff_wei, "coinbase_diff_wei")
        _check_strict_int(self.gas_used, "gas_used", non_negative=True)
        _check_strict_int(self.eth_received_wei, "eth_received_wei", non_negative=True)
        _check_strict_int(self.bribe_wei, "bribe_wei", non_negative=True)
        _check_strict_int(self.tx_gas_fee_wei, "tx_gas_fee_wei", non_negative=True)
        if type(self.tx_hash) is not str:
            raise TypeError("tx_hash must be a string")
        if self.tx_hash:
            object.__setattr__(self, "tx_hash", _validate_hash32(self.tx_hash, "tx_hash"))
        if type(self.revert_reason) is not str:
            raise TypeError("revert_reason must be a string")
        for field_name in (
            "executor_eth_before_wei",
            "executor_reth_before_wei",
            "executor_eth_after_wei",
            "executor_reth_after_wei",
            "eth_redeemed_wei",
            "eth_owed_wei",
            "tokens_burned_event_count",
            "ekubo_reth_swapped_wei",
            "univ4_reth_swapped_wei",
            "univ3_reth_swapped_wei",
            "univ3_weth_owed_wei",
            "executor_wsteth_before_wei",
            "executor_wsteth_after_wei",
            "ekubo_wsteth_out_wei",
            "univ4_wsteth_in_wei",
            "wsteth_transfer_wei",
        ):
            opt_val = getattr(self, field_name)
            if opt_val is not None:
                _check_strict_int(opt_val, field_name, non_negative=True)
        if self.gross_profit_wei is not None:
            _check_strict_int(self.gross_profit_wei, "gross_profit_wei")
        for bool_field in (
            "ekubo_swap_event_verified",
            "univ4_swap_event_verified",
            "single_burn_verified",
            "univ3_swap_event_verified",
            "tri_venue_swap_events_verified",
            "wsteth_transfer_event_verified",
            "wsteth_conservation_verified",
        ):
            opt_flag = getattr(self, bool_field)
            if opt_flag is not None:
                _check_strict_bool(opt_flag, bool_field)


@dataclass(frozen=True, slots=True)
class BundleSimulationVerdict:
    """Deterministic post-simulation reconciliation verdict for a PBS bundle."""

    admitted: bool
    rejection_reasons: tuple[str, ...]
    coinbase_residual_wei: int
    net_profit_wei: int
    execution_eligible: bool = False
    release_permitted: bool = False

    def __post_init__(self) -> None:
        admitted = _check_strict_bool(self.admitted, "admitted")
        if type(self.rejection_reasons) is not tuple or any(
            type(reason) is not str or not reason for reason in self.rejection_reasons
        ):
            raise TypeError("rejection_reasons must be a tuple of non-empty strings")
        _check_strict_int(self.coinbase_residual_wei, "coinbase_residual_wei")
        _check_strict_int(self.net_profit_wei, "net_profit_wei")
        if _check_strict_bool(self.execution_eligible, "execution_eligible") is not False:
            raise ValueError("execution_eligible must be False")
        if _check_strict_bool(self.release_permitted, "release_permitted") is not False:
            raise ValueError("release_permitted must be False")
        if admitted != (len(self.rejection_reasons) == 0):
            raise ValueError("admitted must be True iff rejection_reasons is empty")


@dataclass(frozen=True, slots=True)
class BuilderProbeResult:
    """Read-only HTTP/RPC RTT measurement for a single PBS builder endpoint."""

    name: str
    rpc_url: str
    protocol: PbsSimulationProtocol
    probe_method: BuilderProbeMethod
    ok: bool
    http_status: int | None
    rtt_us: int
    chain_id: int | None = None
    error: str | None = None

    def __post_init__(self) -> None:
        _validate_builder_name(self.name, "name")
        validate_builder_rpc_url(self.rpc_url)
        if self.protocol not in ALLOWED_SIMULATION_METHODS:
            raise ValueError(f"unsupported protocol {self.protocol!r}")
        if self.probe_method not in ALLOWED_PROBE_METHODS:
            raise ValueError(f"unsupported probe_method {self.probe_method!r}")
        _check_strict_bool(self.ok, "ok")
        if self.http_status is not None:
            _check_strict_int(self.http_status, "http_status", positive=True)
        _check_strict_int(self.rtt_us, "rtt_us", non_negative=True)
        if self.chain_id is not None:
            _check_strict_int(self.chain_id, "chain_id", positive=True)
        if self.error is not None and type(self.error) is not str:
            raise TypeError("error must be str or None")


def parse_bundle_simulation_result(raw: str | bytes | Mapping[str, Any]) -> BundleSimulationResult:
    """Parse a strict JSON or mapping simulation outcome with ``extra=forbid``."""
    parsed = parse_strict_json(raw) if isinstance(raw, (str, bytes)) else raw
    if not isinstance(parsed, Mapping):
        raise TypeError("simulation result must be a JSON object")
    keys = set(parsed.keys())
    unknown = sorted(keys - _SIM_RESULT_ALLOWED_KEYS)
    if unknown:
        raise ValueError(f"unknown simulation result keys: {unknown}")
    missing = sorted(_SIM_RESULT_REQUIRED_KEYS - keys)
    if missing:
        raise ValueError(f"missing required simulation result keys: {missing}")
    return BundleSimulationResult(
        status=parsed["status"],
        reverting=parsed["reverting"],
        coinbase_diff_wei=parsed["coinbase_diff_wei"],
        gas_used=parsed["gas_used"],
        eth_received_wei=parsed["eth_received_wei"],
        bribe_wei=parsed["bribe_wei"],
        tx_gas_fee_wei=parsed["tx_gas_fee_wei"],
        tx_hash=parsed.get("tx_hash", ""),
        revert_reason=parsed.get("revert_reason", ""),
        executor_eth_before_wei=parsed.get("executor_eth_before_wei"),
        executor_reth_before_wei=parsed.get("executor_reth_before_wei"),
        executor_eth_after_wei=parsed.get("executor_eth_after_wei"),
        executor_reth_after_wei=parsed.get("executor_reth_after_wei"),
        eth_redeemed_wei=parsed.get("eth_redeemed_wei"),
        eth_owed_wei=parsed.get("eth_owed_wei"),
        gross_profit_wei=parsed.get("gross_profit_wei"),
        tokens_burned_event_count=parsed.get("tokens_burned_event_count"),
        ekubo_reth_swapped_wei=parsed.get("ekubo_reth_swapped_wei"),
        univ4_reth_swapped_wei=parsed.get("univ4_reth_swapped_wei"),
        ekubo_swap_event_verified=parsed.get("ekubo_swap_event_verified"),
        univ4_swap_event_verified=parsed.get("univ4_swap_event_verified"),
        single_burn_verified=parsed.get("single_burn_verified"),
        univ3_reth_swapped_wei=parsed.get("univ3_reth_swapped_wei"),
        univ3_weth_owed_wei=parsed.get("univ3_weth_owed_wei"),
        univ3_swap_event_verified=parsed.get("univ3_swap_event_verified"),
        tri_venue_swap_events_verified=parsed.get("tri_venue_swap_events_verified"),
        executor_wsteth_before_wei=parsed.get("executor_wsteth_before_wei"),
        executor_wsteth_after_wei=parsed.get("executor_wsteth_after_wei"),
        ekubo_wsteth_out_wei=parsed.get("ekubo_wsteth_out_wei"),
        univ4_wsteth_in_wei=parsed.get("univ4_wsteth_in_wei"),
        wsteth_transfer_wei=parsed.get("wsteth_transfer_wei"),
        wsteth_transfer_event_verified=parsed.get("wsteth_transfer_event_verified"),
        wsteth_conservation_verified=parsed.get("wsteth_conservation_verified"),
    )


def _assert_envelope_strict_types(envelope: PbsBundleEnvelope) -> None:
    """Re-verify strict integer/bool/tuple types on an envelope (defense-in-depth)."""
    if not isinstance(envelope, PbsBundleEnvelope):
        raise TypeError(f"envelope must be a PbsBundleEnvelope, got {type(envelope).__name__}")
    for field_name in (
        "chain_id",
        "target_block",
        "state_block_number",
        "min_timestamp",
        "max_timestamp",
        "expected_bribe_wei",
        "expected_gross_wei",
        "max_fee_per_gas_wei",
        "max_priority_fee_per_gas_wei",
        "gas_limit",
    ):
        _check_strict_int(getattr(envelope, field_name), field_name, non_negative=True)
    for flag_name in ("shadow_only", "execution_eligible", "release_permitted"):
        _check_strict_bool(getattr(envelope, flag_name), flag_name)
    if type(envelope.raw_txs) is not tuple or len(envelope.raw_txs) == 0:
        raise ValueError("raw_txs must be a non-empty tuple")
    for idx, tx in enumerate(envelope.raw_txs):
        _validate_raw_tx_hex(tx, f"raw_txs[{idx}]")
    if type(envelope.reverting_tx_hashes) is not tuple:
        raise TypeError("reverting_tx_hashes must be a tuple")
    if type(envelope.builder_targets) is not tuple or len(envelope.builder_targets) == 0:
        raise ValueError("builder_targets must be a non-empty tuple")
    if hasattr(envelope, "executor_mode") and type(envelope.executor_mode) is not str:
        raise TypeError(f"executor_mode must be a str, got {type(envelope.executor_mode).__name__}")


def validate_pbs_bundle_envelope(
    envelope: PbsBundleEnvelope,
    next_base_fee_wei: int,
    policy: PbsBundlePolicy,
    *,
    builder_catalog: Sequence[PbsBuilderEndpoint] | None = DEFAULT_PBS_BUILDER_CATALOG,
    executor_mode: PbsExecutorMode | None = None,
    executor_eth_before_wei: int | None = None,
    executor_reth_before_wei: int | None = None,
    executor_wsteth_before_wei: int | None = None,
) -> BundleValidationVerdict:
    """Fail-closed pre-simulation validation of a PBS bundle envelope against policy.

    Raises ``TypeError`` / ``ValueError`` immediately on any non-int, bool, float, or
    string coercion. Returns a deterministic ``BundleValidationVerdict`` listing every
    violated policy or safety invariant.
    """
    _assert_envelope_strict_types(envelope)
    if not isinstance(policy, PbsBundlePolicy):
        raise TypeError(f"policy must be a PbsBundlePolicy, got {type(policy).__name__}")
    base_fee = _check_strict_int(next_base_fee_wei, "next_base_fee_wei", non_negative=True)
    _check_strict_int(policy.max_bribe_wei, "policy.max_bribe_wei", non_negative=True)
    _check_strict_int(
        policy.max_bribe_share_of_gross_bps,
        "policy.max_bribe_share_of_gross_bps",
        non_negative=True,
    )
    _check_strict_int(
        policy.max_priority_fee_wei,
        "policy.max_priority_fee_wei",
        non_negative=True,
    )
    _check_strict_int(
        policy.max_base_fee_multiplier_bps,
        "policy.max_base_fee_multiplier_bps",
        positive=True,
    )
    _check_strict_int(policy.max_slot_window_s, "policy.max_slot_window_s", positive=True)
    _check_strict_bool(policy.allow_reverting_txs, "policy.allow_reverting_txs")
    if executor_mode is not None:
        _validate_executor_mode(executor_mode, "executor_mode")
    if (executor_eth_before_wei is None) != (executor_reth_before_wei is None):
        raise ValueError(
            "executor_eth_before_wei and executor_reth_before_wei must both be set or both None"
        )
    if executor_eth_before_wei is not None:
        _check_strict_int(executor_eth_before_wei, "executor_eth_before_wei", non_negative=True)
    if executor_reth_before_wei is not None:
        _check_strict_int(executor_reth_before_wei, "executor_reth_before_wei", non_negative=True)
    if executor_wsteth_before_wei is not None:
        _check_strict_int(
            executor_wsteth_before_wei,
            "executor_wsteth_before_wei",
            non_negative=True,
        )

    reasons: list[str] = []

    env_mode: str = getattr(envelope, "executor_mode", "inventory")
    if env_mode not in ALLOWED_EXECUTOR_MODES:
        reasons.append("invalid_executor_mode")
    if executor_mode is not None and env_mode != executor_mode:
        reasons.append("executor_mode_mismatch")
    active_mode = executor_mode if executor_mode is not None else env_mode

    if envelope.chain_id != ETHEREUM_MAINNET_CHAIN_ID:
        reasons.append("invalid_chain_id")
    if envelope.shadow_only is not True:
        reasons.append("shadow_only_required")
    if envelope.execution_eligible is not False:
        reasons.append("execution_eligible_must_be_false")
    if envelope.release_permitted is not False:
        reasons.append("release_permitted_must_be_false")
    if policy.allow_reverting_txs is not False:
        reasons.append("policy_allows_reverting_txs")
    if len(envelope.reverting_tx_hashes) > 0:
        reasons.append("reverting_txs_forbidden")

    if (
        active_mode in ATOMIC_EXECUTOR_MODES
        and executor_eth_before_wei is not None
        and executor_reth_before_wei is not None
    ):
        if executor_eth_before_wei != 0:
            reasons.append("non_zero_atomic_eth_inventory")
        if executor_reth_before_wei != 0:
            reasons.append("non_zero_atomic_reth_inventory")
    if (
        active_mode == WSTETH_TWO_HOP_EXECUTOR_MODE
        and executor_wsteth_before_wei is not None
        and executor_wsteth_before_wei != 0
    ):
        reasons.append("non_zero_atomic_wsteth_inventory")

    if envelope.target_block != envelope.state_block_number + 1:
        reasons.append("target_block_not_next")

    if envelope.max_timestamp < envelope.min_timestamp:
        reasons.append("invalid_timestamp_window")
    elif envelope.max_timestamp - envelope.min_timestamp > policy.max_slot_window_s:
        reasons.append("slot_window_exceeds_cap")

    if envelope.max_priority_fee_per_gas_wei > policy.max_priority_fee_wei:
        reasons.append("priority_fee_exceeds_cap")
    if envelope.max_priority_fee_per_gas_wei > envelope.max_fee_per_gas_wei:
        reasons.append("priority_fee_exceeds_max_fee")

    max_allowed_fee_per_gas_wei = (base_fee * policy.max_base_fee_multiplier_bps) // BPS_SCALE
    if base_fee <= 0:
        reasons.append("non_positive_next_base_fee")
    else:
        if envelope.max_fee_per_gas_wei > max_allowed_fee_per_gas_wei:
            reasons.append("fee_cap_exceeds_multiplier")
        if envelope.max_fee_per_gas_wei < base_fee:
            reasons.append("fee_cap_below_next_base_fee")

    if envelope.expected_gross_wei <= 0:
        reasons.append("non_positive_expected_gross")

    if envelope.expected_bribe_wei > policy.max_bribe_wei:
        reasons.append("bribe_exceeds_cap")

    if (
        envelope.expected_bribe_wei * BPS_SCALE
        > envelope.expected_gross_wei * policy.max_bribe_share_of_gross_bps
    ):
        reasons.append("bribe_share_exceeds_cap")

    if builder_catalog is not None:
        known_names = {endpoint.name for endpoint in builder_catalog}
        if any(target not in known_names for target in envelope.builder_targets):
            reasons.append("unknown_builder_target")

    max_allowed_bribe_by_share = (
        envelope.expected_gross_wei * policy.max_bribe_share_of_gross_bps
    ) // BPS_SCALE
    max_allowed_bribe_wei = min(policy.max_bribe_wei, max_allowed_bribe_by_share)

    return BundleValidationVerdict(
        admitted=len(reasons) == 0,
        rejection_reasons=tuple(reasons),
        max_allowed_fee_per_gas_wei=max_allowed_fee_per_gas_wei,
        max_allowed_bribe_wei=max_allowed_bribe_wei,
        execution_eligible=False,
        release_permitted=False,
    )


def _assert_payload_ready_envelope(envelope: PbsBundleEnvelope) -> None:
    _assert_envelope_strict_types(envelope)
    if envelope.chain_id != ETHEREUM_MAINNET_CHAIN_ID:
        raise ValueError("cannot build simulation payload for non-mainnet chain_id")
    if envelope.shadow_only is not True:
        raise ValueError("cannot build simulation payload when shadow_only is False")
    if envelope.execution_eligible is not False or envelope.release_permitted is not False:
        raise ValueError("simulation payload forbids execution_eligible or release_permitted")
    if len(envelope.reverting_tx_hashes) > 0:
        raise ValueError("simulation payload forbids reverting_tx_hashes")


def build_eth_call_bundle_payload(
    envelope: PbsBundleEnvelope,
    *,
    request_id: int = 1,
) -> dict[str, Any]:
    """Build deterministic JSON-RPC 2.0 ``eth_callBundle`` simulation payload (never submit)."""
    _assert_payload_ready_envelope(envelope)
    req_id = _check_strict_int(request_id, "request_id", positive=True)
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "eth_callBundle",
        "params": [
            {
                "txs": list(envelope.raw_txs),
                "blockNumber": hex(envelope.target_block),
                "stateBlockNumber": hex(envelope.state_block_number),
                "timestamp": envelope.min_timestamp,
            }
        ],
    }


def build_mev_sim_bundle_payload(
    envelope: PbsBundleEnvelope,
    *,
    request_id: int = 1,
) -> dict[str, Any]:
    """Build deterministic JSON-RPC 2.0 ``mev_simBundle`` simulation payload (never submit)."""
    _assert_payload_ready_envelope(envelope)
    req_id = _check_strict_int(request_id, "request_id", positive=True)
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "mev_simBundle",
        "params": [
            {
                "version": "v0.1",
                "inclusion": {
                    "block": hex(envelope.target_block),
                    "maxBlock": hex(envelope.target_block),
                },
                "body": [{"tx": tx_hex, "canRevert": False} for tx_hex in envelope.raw_txs],
                "validity": {},
                "privacy": {
                    "hints": [],
                    "builders": list(envelope.builder_targets),
                },
            },
            {
                "parentBlock": hex(envelope.state_block_number),
                "timestamp": envelope.min_timestamp,
            },
        ],
    }


def _redact_tx_hex(tx_hex: str) -> dict[str, Any]:
    normalized = _validate_raw_tx_hex(tx_hex, "tx_hex")
    tx_bytes = bytes.fromhex(normalized[2:])
    return {
        "tx_sha256": sha256_hex(tx_bytes),
        "tx_byte_length": len(tx_bytes),
    }


def summarize_simulation_payload_redacted(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a deterministic redacted summary and SHA-256 hash of a simulation payload.

    Raw signed transaction hex is hashed over the full canonical JSON-RPC payload and then
    completely stripped so signed transaction bytes never enter logs or JSON artifacts.
    """
    method = payload.get("method")
    if type(method) is not str or method not in ALLOWED_SIMULATION_METHODS:
        raise ValueError(
            f"only simulation methods {sorted(ALLOWED_SIMULATION_METHODS)} may be summarized; "
            f"got {method!r}"
        )
    canonical_bytes = canonical_json(payload)
    payload_sha256 = sha256_hex(canonical_bytes)
    params = payload.get("params")
    if not isinstance(params, list) or not params or not isinstance(params[0], Mapping):
        raise ValueError("malformed simulation payload params")

    if method == "eth_callBundle":
        p0 = params[0]
        raw_txs = p0.get("txs")
        if not isinstance(raw_txs, list) or not raw_txs:
            raise ValueError("eth_callBundle payload missing txs")
        redacted_params: list[dict[str, Any]] = [
            {
                "tx_digests": [_redact_tx_hex(tx) for tx in raw_txs],
                "tx_count": len(raw_txs),
                "blockNumber": p0["blockNumber"],
                "stateBlockNumber": p0["stateBlockNumber"],
                "timestamp": p0["timestamp"],
            }
        ]
    else:
        p0 = params[0]
        if len(params) < 2 or not isinstance(params[1], Mapping):
            raise ValueError("mev_simBundle payload missing sim options")
        body = p0.get("body")
        if not isinstance(body, list) or not body:
            raise ValueError("mev_simBundle payload missing body")
        redacted_body = [
            {
                **_redact_tx_hex(entry["tx"]),
                "canRevert": entry["canRevert"],
            }
            for entry in body
        ]
        redacted_params = [
            {
                "version": p0["version"],
                "inclusion": dict(p0["inclusion"]),
                "body_redacted": redacted_body,
                "tx_count": len(redacted_body),
                "validity": dict(p0["validity"]),
                "privacy": dict(p0["privacy"]),
            },
            dict(params[1]),
        ]

    return {
        "method": method,
        "payload_sha256": payload_sha256,
        "payload_byte_length": len(canonical_bytes),
        "raw_txs_redacted": True,
        "params_redacted": redacted_params,
    }


def _split_simulation_reasons(sim_result: BundleSimulationResult) -> list[str]:
    """Fail-closed nested split checks (single burn, both venue swaps, zero inventory).

    The generic atomic checks already enforce `0 wei` ETH/rETH start, `0 wei` rETH residual,
    and `0 wei` coinbase residual. These add the split-only invariants for non-reverting runs:
    exactly ONE ``TokensBurned`` event, BOTH Ekubo and UniV4 ``Swap`` events verified, and
    strictly positive rETH on each venue leg when the per-leg amounts are reported.
    """
    reasons: list[str] = []
    if sim_result.status != 1 or sim_result.reverting is not False:
        return reasons
    for field_name in ("executor_eth_before_wei", "executor_reth_before_wei"):
        value = getattr(sim_result, field_name)
        if value is not None and value != 0:
            reasons.append("split_non_zero_inventory_start")
            break
    if sim_result.executor_reth_after_wei is not None and sim_result.executor_reth_after_wei != 0:
        reasons.append("split_non_zero_reth_residual")

    burn_count = sim_result.tokens_burned_event_count
    if burn_count is not None:
        _check_strict_int(burn_count, "sim_result.tokens_burned_event_count", non_negative=True)
        if burn_count == 0:
            reasons.append("split_burn_event_missing")
        elif burn_count > 1:
            reasons.append("split_multiple_burns_detected")
    single_burn = sim_result.single_burn_verified
    if single_burn is not None and _check_strict_bool(single_burn, "single_burn_verified") is False:
        reasons.append("split_single_burn_unverified")

    ekubo_ok = sim_result.ekubo_swap_event_verified
    univ4_ok = sim_result.univ4_swap_event_verified
    if ekubo_ok is not None and _check_strict_bool(ekubo_ok, "ekubo_swap_event_verified") is False:
        reasons.append("split_ekubo_swap_event_unverified")
    if univ4_ok is not None and _check_strict_bool(univ4_ok, "univ4_swap_event_verified") is False:
        reasons.append("split_univ4_swap_event_unverified")
    if (ekubo_ok is None) != (univ4_ok is None):
        reasons.append("split_swap_event_flags_incomplete")

    ekubo_leg = sim_result.ekubo_reth_swapped_wei
    univ4_leg = sim_result.univ4_reth_swapped_wei
    if ekubo_leg is not None and ekubo_leg <= 0:
        reasons.append("split_ekubo_leg_empty")
    if univ4_leg is not None and univ4_leg <= 0:
        reasons.append("split_univ4_leg_empty")
    return reasons


def _split_univ4_univ3_simulation_reasons(sim_result: BundleSimulationResult) -> list[str]:
    """Fail-closed 2-venue UniV4+UniV3 split checks (single burn, 2 swaps, zero Ekubo).

    Extends the generic atomic checks (`0 wei` ETH/rETH start, `0 wei` rETH residual, and
    `0 wei` coinbase residual) for non-reverting ``atomic_split_univ4_univ3`` runs by enforcing:
    exactly ONE ``TokensBurned`` event, verified UniV4 + UniV3 ``Swap`` events, and strictly
    positive rETH swapped on both UniV4 and UniV3 legs.
    """
    reasons: list[str] = []
    if sim_result.status != 1 or sim_result.reverting is not False:
        return reasons
    for field_name in ("executor_eth_before_wei", "executor_reth_before_wei"):
        value = getattr(sim_result, field_name)
        if value is not None and value != 0:
            reasons.append("split_non_zero_inventory_start")
            break
    if sim_result.executor_reth_after_wei is not None and sim_result.executor_reth_after_wei != 0:
        reasons.append("split_non_zero_reth_residual")

    burn_count = sim_result.tokens_burned_event_count
    if burn_count is None:
        reasons.append("split_burn_event_missing")
    else:
        _check_strict_int(burn_count, "sim_result.tokens_burned_event_count", non_negative=True)
        if burn_count == 0:
            reasons.append("split_burn_event_missing")
        elif burn_count > 1:
            reasons.append("split_multiple_burns_detected")

    single_burn = sim_result.single_burn_verified
    if single_burn is None or _check_strict_bool(single_burn, "single_burn_verified") is False:
        reasons.append("split_single_burn_unverified")

    univ4_ok = sim_result.univ4_swap_event_verified
    if univ4_ok is None or _check_strict_bool(univ4_ok, "univ4_swap_event_verified") is False:
        reasons.append("split_univ4_swap_event_unverified")

    univ3_ok = sim_result.univ3_swap_event_verified
    if univ3_ok is None or _check_strict_bool(univ3_ok, "univ3_swap_event_verified") is False:
        reasons.append("split_univ3_swap_event_unverified")

    univ4_leg = sim_result.univ4_reth_swapped_wei
    if univ4_leg is None:
        reasons.append("split_univ4_leg_empty")
    else:
        _check_strict_int(univ4_leg, "sim_result.univ4_reth_swapped_wei", non_negative=True)
        if univ4_leg <= 0:
            reasons.append("split_univ4_leg_empty")

    univ3_leg = sim_result.univ3_reth_swapped_wei
    if univ3_leg is None:
        reasons.append("split_univ3_leg_empty")
    else:
        _check_strict_int(univ3_leg, "sim_result.univ3_reth_swapped_wei", non_negative=True)
        if univ3_leg <= 0:
            reasons.append("split_univ3_leg_empty")

    univ3_weth_owed = sim_result.univ3_weth_owed_wei
    if univ3_weth_owed is not None:
        _check_strict_int(univ3_weth_owed, "sim_result.univ3_weth_owed_wei", non_negative=True)
        if univ3_weth_owed <= 0:
            reasons.append("split_univ3_weth_owed_non_positive")
        elif sim_result.eth_owed_wei is not None and univ3_weth_owed > sim_result.eth_owed_wei:
            reasons.append("split_univ3_weth_exceeds_total_owed")
    return reasons


def _tri_split_simulation_reasons(sim_result: BundleSimulationResult) -> list[str]:
    """Fail-closed 3-venue tri-split checks (single burn, all 3 venue swaps, zero inventory).

    Extends the generic atomic checks (`0 wei` ETH/rETH start, `0 wei` rETH residual, and
    `0 wei` coinbase residual) for non-reverting ``atomic_tri_split`` runs by enforcing:
    exactly ONE ``TokensBurned`` event, verified Ekubo + UniV4 + UniV3 ``Swap`` events and
    ``tri_venue_swap_events_verified == True``, and strictly positive rETH swapped on all
    three venue legs.
    """
    reasons: list[str] = []
    if sim_result.status != 1 or sim_result.reverting is not False:
        return reasons
    for field_name in ("executor_eth_before_wei", "executor_reth_before_wei"):
        value = getattr(sim_result, field_name)
        if value is not None and value != 0:
            reasons.append("split_non_zero_inventory_start")
            break
    if sim_result.executor_reth_after_wei is not None and sim_result.executor_reth_after_wei != 0:
        reasons.append("split_non_zero_reth_residual")

    burn_count = sim_result.tokens_burned_event_count
    if burn_count is None:
        reasons.append("split_burn_event_missing")
    else:
        _check_strict_int(burn_count, "sim_result.tokens_burned_event_count", non_negative=True)
        if burn_count == 0:
            reasons.append("split_burn_event_missing")
        elif burn_count > 1:
            reasons.append("split_multiple_burns_detected")

    single_burn = sim_result.single_burn_verified
    if single_burn is None or _check_strict_bool(single_burn, "single_burn_verified") is False:
        reasons.append("split_single_burn_unverified")

    ekubo_ok = sim_result.ekubo_swap_event_verified
    if ekubo_ok is None or _check_strict_bool(ekubo_ok, "ekubo_swap_event_verified") is False:
        reasons.append("split_ekubo_swap_event_unverified")

    univ4_ok = sim_result.univ4_swap_event_verified
    if univ4_ok is None or _check_strict_bool(univ4_ok, "univ4_swap_event_verified") is False:
        reasons.append("split_univ4_swap_event_unverified")

    univ3_ok = sim_result.univ3_swap_event_verified
    if univ3_ok is None or _check_strict_bool(univ3_ok, "univ3_swap_event_verified") is False:
        reasons.append("tri_split_univ3_swap_event_unverified")

    tri_ok = sim_result.tri_venue_swap_events_verified
    if tri_ok is None or _check_strict_bool(tri_ok, "tri_venue_swap_events_verified") is False:
        reasons.append("tri_split_swap_events_unverified")

    ekubo_leg = sim_result.ekubo_reth_swapped_wei
    if ekubo_leg is None:
        reasons.append("split_ekubo_leg_empty")
    else:
        _check_strict_int(ekubo_leg, "sim_result.ekubo_reth_swapped_wei", non_negative=True)
        if ekubo_leg <= 0:
            reasons.append("split_ekubo_leg_empty")

    univ4_leg = sim_result.univ4_reth_swapped_wei
    if univ4_leg is None:
        reasons.append("split_univ4_leg_empty")
    else:
        _check_strict_int(univ4_leg, "sim_result.univ4_reth_swapped_wei", non_negative=True)
        if univ4_leg <= 0:
            reasons.append("split_univ4_leg_empty")

    univ3_leg = sim_result.univ3_reth_swapped_wei
    if univ3_leg is None:
        reasons.append("tri_split_univ3_leg_empty")
    else:
        _check_strict_int(univ3_leg, "sim_result.univ3_reth_swapped_wei", non_negative=True)
        if univ3_leg <= 0:
            reasons.append("tri_split_univ3_leg_empty")

    univ3_weth_owed = sim_result.univ3_weth_owed_wei
    if univ3_weth_owed is not None:
        _check_strict_int(univ3_weth_owed, "sim_result.univ3_weth_owed_wei", non_negative=True)
        if univ3_weth_owed <= 0:
            reasons.append("tri_split_univ3_weth_owed_non_positive")
        elif sim_result.eth_owed_wei is not None and univ3_weth_owed > sim_result.eth_owed_wei:
            reasons.append("tri_split_univ3_weth_exceeds_total_owed")
    return reasons


def _wsteth_two_hop_simulation_reasons(sim_result: BundleSimulationResult) -> list[str]:
    """Fail-closed ETH -> wstETH -> rETH two-hop checks (0-wei conservation & 3-asset residual).

    Enforces single `TokensBurned`, verified Ekubo `log0` + direct `wstETH` ERC-20 transfer +
    UniV4 `Swap`, exact 0-wei `wstETH` conservation (`ekubo_wsteth_out == transfer == univ4_in`),
    `0 wei` wstETH starting balance and post residual, and strictly positive rETH swapped on leg 2.
    """
    reasons: list[str] = []
    if sim_result.status != 1 or sim_result.reverting is not False:
        return reasons

    wsteth_before = sim_result.executor_wsteth_before_wei
    if wsteth_before is None:
        reasons.append("two_hop_wsteth_balance_missing")
    else:
        _check_strict_int(wsteth_before, "sim_result.executor_wsteth_before_wei", non_negative=True)
        if wsteth_before != 0:
            reasons.append("two_hop_non_zero_wsteth_inventory_start")

    wsteth_after = sim_result.executor_wsteth_after_wei
    if wsteth_after is None:
        reasons.append("two_hop_wsteth_post_balance_missing")
    else:
        _check_strict_int(wsteth_after, "sim_result.executor_wsteth_after_wei", non_negative=True)
        if wsteth_after != 0:
            reasons.append("two_hop_non_zero_wsteth_residual")

    burn_count = sim_result.tokens_burned_event_count
    if burn_count is None:
        reasons.append("two_hop_burn_event_missing")
    else:
        _check_strict_int(burn_count, "sim_result.tokens_burned_event_count", non_negative=True)
        if burn_count == 0:
            reasons.append("two_hop_burn_event_missing")
        elif burn_count > 1:
            reasons.append("two_hop_multiple_burns_detected")

    single_burn = sim_result.single_burn_verified
    if single_burn is None or _check_strict_bool(single_burn, "single_burn_verified") is False:
        reasons.append("two_hop_single_burn_unverified")

    ekubo_ok = sim_result.ekubo_swap_event_verified
    if ekubo_ok is None or _check_strict_bool(ekubo_ok, "ekubo_swap_event_verified") is False:
        reasons.append("two_hop_ekubo_swap_event_unverified")

    univ4_ok = sim_result.univ4_swap_event_verified
    if univ4_ok is None or _check_strict_bool(univ4_ok, "univ4_swap_event_verified") is False:
        reasons.append("two_hop_univ4_swap_event_unverified")

    transfer_ok = sim_result.wsteth_transfer_event_verified
    if (
        transfer_ok is None
        or _check_strict_bool(transfer_ok, "wsteth_transfer_event_verified") is False
    ):
        reasons.append("two_hop_wsteth_transfer_event_unverified")

    conservation_ok = sim_result.wsteth_conservation_verified
    if (
        conservation_ok is None
        or _check_strict_bool(conservation_ok, "wsteth_conservation_verified") is False
    ):
        reasons.append("two_hop_wsteth_conservation_unverified")

    ekubo_wsteth_out = sim_result.ekubo_wsteth_out_wei
    wsteth_transfer = sim_result.wsteth_transfer_wei
    univ4_wsteth_in = sim_result.univ4_wsteth_in_wei
    if ekubo_wsteth_out is None or wsteth_transfer is None or univ4_wsteth_in is None:
        reasons.append("two_hop_wsteth_amounts_missing")
    else:
        _check_strict_int(ekubo_wsteth_out, "sim_result.ekubo_wsteth_out_wei", non_negative=True)
        _check_strict_int(wsteth_transfer, "sim_result.wsteth_transfer_wei", non_negative=True)
        _check_strict_int(univ4_wsteth_in, "sim_result.univ4_wsteth_in_wei", non_negative=True)
        if ekubo_wsteth_out <= 0 or wsteth_transfer <= 0 or univ4_wsteth_in <= 0:
            reasons.append("two_hop_wsteth_amount_non_positive")
        elif not (ekubo_wsteth_out == wsteth_transfer == univ4_wsteth_in):
            reasons.append("two_hop_wsteth_conservation_mismatch")

    univ4_reth = sim_result.univ4_reth_swapped_wei
    if univ4_reth is None:
        reasons.append("two_hop_univ4_reth_leg_empty")
    else:
        _check_strict_int(univ4_reth, "sim_result.univ4_reth_swapped_wei", non_negative=True)
        if univ4_reth <= 0:
            reasons.append("two_hop_univ4_reth_leg_empty")
    return reasons


def reconcile_bundle_simulation(
    envelope: PbsBundleEnvelope,
    sim_result: BundleSimulationResult,
    *,
    policy: PbsBundlePolicy | None = None,
    executor_mode: PbsExecutorMode | None = None,
) -> BundleSimulationVerdict:
    """Reconcile a bundle simulation result against its envelope with 0-wei residual checks."""
    _assert_envelope_strict_types(envelope)
    if not isinstance(sim_result, BundleSimulationResult):
        raise TypeError(
            f"sim_result must be a BundleSimulationResult, got {type(sim_result).__name__}"
        )
    if policy is not None:
        if not isinstance(policy, PbsBundlePolicy):
            raise TypeError(f"policy must be a PbsBundlePolicy, got {type(policy).__name__}")
        _check_strict_int(policy.max_bribe_wei, "policy.max_bribe_wei", non_negative=True)
        _check_strict_int(
            policy.max_bribe_share_of_gross_bps,
            "policy.max_bribe_share_of_gross_bps",
            non_negative=True,
        )
    if executor_mode is not None:
        _validate_executor_mode(executor_mode, "executor_mode")
    _check_strict_int(sim_result.status, "sim_result.status", non_negative=True)
    _check_strict_bool(sim_result.reverting, "sim_result.reverting")
    _check_strict_int(sim_result.coinbase_diff_wei, "sim_result.coinbase_diff_wei")
    _check_strict_int(sim_result.gas_used, "sim_result.gas_used", non_negative=True)
    _check_strict_int(sim_result.eth_received_wei, "sim_result.eth_received_wei", non_negative=True)
    _check_strict_int(sim_result.bribe_wei, "sim_result.bribe_wei", non_negative=True)
    _check_strict_int(sim_result.tx_gas_fee_wei, "sim_result.tx_gas_fee_wei", non_negative=True)

    reasons: list[str] = []

    env_mode: str = getattr(envelope, "executor_mode", "inventory")
    if env_mode not in ALLOWED_EXECUTOR_MODES:
        reasons.append("invalid_executor_mode")
    if executor_mode is not None and env_mode != executor_mode:
        reasons.append("executor_mode_mismatch")
    active_mode = executor_mode if executor_mode is not None else env_mode

    if envelope.chain_id != ETHEREUM_MAINNET_CHAIN_ID:
        reasons.append("invalid_chain_id")
    if envelope.shadow_only is not True:
        reasons.append("shadow_only_required")
    if envelope.execution_eligible is not False:
        reasons.append("execution_eligible_must_be_false")
    if envelope.release_permitted is not False:
        reasons.append("release_permitted_must_be_false")
    if len(envelope.reverting_tx_hashes) > 0:
        reasons.append("reverting_txs_forbidden")

    if sim_result.status != 1:
        reasons.append("tx_reverted")
    if sim_result.reverting is not False:
        reasons.append("bundle_reverting")

    coinbase_residual_wei = sim_result.coinbase_diff_wei - envelope.expected_bribe_wei
    if sim_result.bribe_wei != envelope.expected_bribe_wei:
        reasons.append("bribe_mismatch")
    if coinbase_residual_wei != 0:
        reasons.append("coinbase_diff_mismatch")

    if sim_result.gas_used <= 0:
        reasons.append("invalid_gas_used")
    elif sim_result.gas_used > envelope.gas_limit:
        reasons.append("gas_used_exceeds_limit")

    max_allowed_tx_gas_fee_wei = sim_result.gas_used * envelope.max_fee_per_gas_wei
    if sim_result.tx_gas_fee_wei > max_allowed_tx_gas_fee_wei:
        reasons.append("tx_gas_fee_exceeds_envelope_cap")

    if active_mode in ATOMIC_EXECUTOR_MODES:
        eth_before = sim_result.executor_eth_before_wei
        reth_before = sim_result.executor_reth_before_wei
        if eth_before is None or reth_before is None:
            reasons.append("missing_atomic_inventory_balances")
        else:
            _check_strict_int(eth_before, "sim_result.executor_eth_before_wei", non_negative=True)
            _check_strict_int(reth_before, "sim_result.executor_reth_before_wei", non_negative=True)
            if eth_before != 0:
                reasons.append("non_zero_atomic_eth_inventory")
            if reth_before != 0:
                reasons.append("non_zero_atomic_reth_inventory")

        eth_after = sim_result.executor_eth_after_wei
        reth_after = sim_result.executor_reth_after_wei
        if eth_after is None or reth_after is None:
            reasons.append("missing_atomic_post_balances")
        else:
            _check_strict_int(eth_after, "sim_result.executor_eth_after_wei", non_negative=True)
            _check_strict_int(reth_after, "sim_result.executor_reth_after_wei", non_negative=True)
            if reth_after != 0:
                reasons.append("non_zero_atomic_reth_residual")

        eth_redeemed = sim_result.eth_redeemed_wei
        eth_owed = sim_result.eth_owed_wei
        gross_profit = sim_result.gross_profit_wei
        if eth_redeemed is None or eth_owed is None or gross_profit is None:
            reasons.append("missing_atomic_accounting")
        else:
            _check_strict_int(eth_redeemed, "sim_result.eth_redeemed_wei", non_negative=True)
            _check_strict_int(eth_owed, "sim_result.eth_owed_wei", non_negative=True)
            _check_strict_int(gross_profit, "sim_result.gross_profit_wei")
            if eth_redeemed - eth_owed != gross_profit:
                reasons.append("atomic_gross_profit_mismatch")
            if sim_result.eth_received_wei != gross_profit:
                reasons.append("atomic_eth_received_mismatch")
            if sim_result.status == 1:
                if eth_redeemed <= 0 or eth_owed <= 0:
                    reasons.append("non_positive_atomic_flow")
                if gross_profit <= 0:
                    reasons.append("non_positive_atomic_gross_profit")
                if (
                    eth_before is not None
                    and eth_after is not None
                    and (eth_after - eth_before) != (gross_profit - sim_result.bribe_wei)
                ):
                    reasons.append("atomic_executor_eth_residual")

    if active_mode == SPLIT_EXECUTOR_MODE:
        reasons.extend(_split_simulation_reasons(sim_result))
    elif active_mode == SPLIT_UNIV4_UNIV3_EXECUTOR_MODE:
        reasons.extend(_split_univ4_univ3_simulation_reasons(sim_result))
    elif active_mode == TRI_SPLIT_EXECUTOR_MODE:
        reasons.extend(_tri_split_simulation_reasons(sim_result))
    elif active_mode == WSTETH_TWO_HOP_EXECUTOR_MODE:
        reasons.extend(_wsteth_two_hop_simulation_reasons(sim_result))
    elif any(getattr(sim_result, name) is not None for name in _SPLIT_ONLY_SIM_FIELDS):
        reasons.append("split_fields_unexpected")

    if active_mode == WSTETH_TWO_HOP_EXECUTOR_MODE:
        if sim_result.ekubo_reth_swapped_wei is not None:
            reasons.append("two_hop_ekubo_reth_field_unexpected")
    elif any(getattr(sim_result, name) is not None for name in _TWO_HOP_ONLY_SIM_FIELDS):
        reasons.append("two_hop_fields_unexpected")

    if active_mode == SPLIT_UNIV4_UNIV3_EXECUTOR_MODE:
        if any(getattr(sim_result, name) is not None for name in _EKUBO_SPLIT_SIM_FIELDS):
            reasons.append("v4v3_ekubo_fields_unexpected")
        if sim_result.tri_venue_swap_events_verified is not None:
            reasons.append("tri_split_fields_unexpected")
    elif active_mode != TRI_SPLIT_EXECUTOR_MODE and any(
        getattr(sim_result, name) is not None for name in _TRI_SPLIT_ONLY_SIM_FIELDS
    ):
        reasons.append("tri_split_fields_unexpected")

    gross_basis_wei = (
        sim_result.gross_profit_wei
        if (active_mode in ATOMIC_EXECUTOR_MODES and sim_result.gross_profit_wei is not None)
        else sim_result.eth_received_wei
    )

    if policy is not None:
        if sim_result.bribe_wei > policy.max_bribe_wei:
            reasons.append("bribe_exceeds_cap")
        if sim_result.bribe_wei > 0 and (
            gross_basis_wei <= 0
            or sim_result.bribe_wei * BPS_SCALE
            > gross_basis_wei * policy.max_bribe_share_of_gross_bps
        ):
            reasons.append("bribe_share_exceeds_cap")

    effective_net_wei = gross_basis_wei - sim_result.bribe_wei - sim_result.tx_gas_fee_wei
    if effective_net_wei <= 0:
        reasons.append("non_positive_net_profit")

    return BundleSimulationVerdict(
        admitted=len(reasons) == 0,
        rejection_reasons=tuple(reasons),
        coinbase_residual_wei=coinbase_residual_wei,
        net_profit_wei=effective_net_wei,
        execution_eligible=False,
        release_permitted=False,
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(  # type: ignore[no-untyped-def]
        self, req, fp, code, msg, headers, newurl
    ):
        with suppress(OSError):
            fp.close()
        raise ValueError("HTTP redirects are forbidden during builder probing")


ProbeTransportFn = Callable[
    [str, BuilderProbeMethod, int],
    tuple[int, bytes],
]


def _default_probe_transport(
    url: str,
    probe_method: BuilderProbeMethod,
    timeout_s: int,
) -> tuple[int, bytes]:
    """Execute one unauthenticated, read-only HTTPS probe (HEAD or eth_chainId)."""
    safe_url = validate_builder_rpc_url(url)
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where())),
        _NoRedirectHandler(),
    )
    if probe_method == "HEAD":
        request = urllib.request.Request(
            safe_url,
            headers={"User-Agent": _PROBE_USER_AGENT},
            method="HEAD",
        )
    else:
        body = canonical_json({"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []})
        request = urllib.request.Request(
            safe_url,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": _PROBE_USER_AGENT},
            method="POST",
        )
    try:
        with opener.open(request, timeout=timeout_s) as response:
            status_code = int(getattr(response, "status", 200))
            raw = cast(bytes, response.read(MAX_PROBE_RESPONSE_BYTES + 1))
            if len(raw) > MAX_PROBE_RESPONSE_BYTES:
                raise ValueError("builder probe response exceeds byte cap")
            return status_code, raw
    except urllib.error.HTTPError as err:
        code = int(err.code)
        with suppress(OSError):
            err.close()
        return code, b""


def _parse_chain_id_response(raw: bytes) -> int | None:
    if not raw:
        return None
    parsed = parse_strict_json(raw, max_bytes=MAX_PROBE_RESPONSE_BYTES)
    if not isinstance(parsed, dict):
        return None
    result = parsed.get("result")
    if type(result) is not str or not re.fullmatch(r"0x[0-9a-fA-F]+", result):
        return None
    chain_id = int(result, 16)
    return chain_id if chain_id > 0 else None


def probe_builder_endpoints(
    endpoints: Sequence[PbsBuilderEndpoint] = DEFAULT_PBS_BUILDER_CATALOG,
    *,
    budget_path: Path,
    probe_method: BuilderProbeMethod = "HEAD",
    timeout_s: int = 5,
    require_existing_ledger: bool = False,
    max_requests_per_builder: int = 1,
    min_interval_ms: int = 1_000,
    transport_fn: ProbeTransportFn = _default_probe_transport,
    clock_ms: Callable[[], int] | None = None,
) -> tuple[BuilderProbeResult, ...]:
    """Run strictly read-only metadata/RTT probes against PBS builders on an RpcBudget ledger.

    Every probe reserves 1 request on the original SQLite ``RpcBudget`` ledger BEFORE any
    network I/O (including failed requests). Sends zero auth headers and zero signed
    transaction bytes. A one-shot failure or HTTP 429 stops probing immediately without retry.
    """
    if not endpoints:
        raise ValueError("endpoints must be non-empty")
    if probe_method not in ALLOWED_PROBE_METHODS:
        raise ValueError(f"probe_method must be one of {sorted(ALLOWED_PROBE_METHODS)}")
    _check_strict_int(timeout_s, "timeout_s", positive=True)
    _check_strict_int(max_requests_per_builder, "max_requests_per_builder", positive=True)
    _check_strict_int(min_interval_ms, "min_interval_ms", non_negative=True)
    _check_strict_bool(require_existing_ledger, "require_existing_ledger")

    validated_endpoints = tuple(endpoints)
    for endpoint in validated_endpoints:
        if not isinstance(endpoint, PbsBuilderEndpoint):
            raise TypeError("all endpoints must be PbsBuilderEndpoint instances")
    if len({ep.name for ep in validated_endpoints}) != len(validated_endpoints):
        raise ValueError("endpoints must have distinct names")

    policies = tuple(
        BudgetPolicy(
            source=f"pbs_{ep.name}",
            max_requests=max_requests_per_builder,
            min_interval_ms=min_interval_ms,
        )
        for ep in sorted(validated_endpoints, key=lambda item: item.name)
    )
    now_clock = clock_ms or (lambda: time.time_ns() // 1_000_000)

    results: list[BuilderProbeResult] = []
    with RpcBudget(budget_path, policies, require_existing=require_existing_ledger) as budget:
        for endpoint in validated_endpoints:
            source = f"pbs_{endpoint.name}"
            wait_ms = budget.reserve_now(source, clock=now_clock)
            if wait_ms > 0:
                results.append(
                    BuilderProbeResult(
                        name=endpoint.name,
                        rpc_url=endpoint.rpc_url,
                        protocol=endpoint.protocol,
                        probe_method=probe_method,
                        ok=False,
                        http_status=None,
                        rtt_us=0,
                        error=f"rpc_budget_rate_limit_wait_ms:{wait_ms}",
                    )
                )
                break

            start_ns = time.monotonic_ns()
            try:
                http_status, body = transport_fn(endpoint.rpc_url, probe_method, timeout_s)
                rtt_us = max(0, (time.monotonic_ns() - start_ns) // 1_000)
            except (OSError, ValueError, TypeError) as exc:
                rtt_us = max(0, (time.monotonic_ns() - start_ns) // 1_000)
                results.append(
                    BuilderProbeResult(
                        name=endpoint.name,
                        rpc_url=endpoint.rpc_url,
                        protocol=endpoint.protocol,
                        probe_method=probe_method,
                        ok=False,
                        http_status=None,
                        rtt_us=rtt_us,
                        error=f"probe_failed:{type(exc).__name__}",
                    )
                )
                # One-shot failure stops this run without retrying.
                break

            if http_status == 429:
                results.append(
                    BuilderProbeResult(
                        name=endpoint.name,
                        rpc_url=endpoint.rpc_url,
                        protocol=endpoint.protocol,
                        probe_method=probe_method,
                        ok=False,
                        http_status=429,
                        rtt_us=rtt_us,
                        error="http_429_rate_limited",
                    )
                )
                break

            parsed_chain_id: int | None = None
            parse_error: str | None = None
            if probe_method == "eth_chainId":
                try:
                    parsed_chain_id = _parse_chain_id_response(body)
                except (ValueError, TypeError) as exc:
                    parse_error = f"invalid_chain_id_json:{type(exc).__name__}"

            ok = (
                200 <= http_status < 500
                and parse_error is None
                and (probe_method == "HEAD" or parsed_chain_id == ETHEREUM_MAINNET_CHAIN_ID)
            )
            error_msg = parse_error
            if not ok and error_msg is None:
                if probe_method == "eth_chainId" and parsed_chain_id != ETHEREUM_MAINNET_CHAIN_ID:
                    error_msg = f"unexpected_chain_id:{parsed_chain_id}"
                else:
                    error_msg = f"http_status_{http_status}"

            results.append(
                BuilderProbeResult(
                    name=endpoint.name,
                    rpc_url=endpoint.rpc_url,
                    protocol=endpoint.protocol,
                    probe_method=probe_method,
                    ok=ok,
                    http_status=http_status,
                    rtt_us=rtt_us,
                    chain_id=parsed_chain_id,
                    error=error_msg,
                )
            )
            if not ok:
                break

    return tuple(results)


__all__ = [
    "ALLOWED_EXECUTOR_MODES",
    "ALLOWED_PROBE_METHODS",
    "ALLOWED_SIMULATION_METHODS",
    "ATOMIC_EKUBO_BURN_PACKED1_CALLDATA_BYTES",
    "ATOMIC_EKUBO_BURN_PACKED1_SELECTOR",
    "ATOMIC_EKUBO_BURN_PACKED1_SIGNATURE",
    "ATOMIC_EKUBO_PACKED_1D_CALLDATA_BYTES",
    "ATOMIC_EKUBO_PACKED_1D_SELECTOR",
    "ATOMIC_EKUBO_PACKED_1D_SIGNATURE",
    "ATOMIC_EKUBO_PACKED_CALLDATA_BYTES",
    "ATOMIC_EKUBO_PACKED_MAX_SKIP_AHEAD",
    "ATOMIC_EKUBO_PACKED_MAX_UINT64",
    "ATOMIC_EKUBO_PACKED_MAX_UINT96",
    "ATOMIC_EKUBO_PACKED_SELECTOR",
    "ATOMIC_EKUBO_PACKED_SIGNATURE",
    "ATOMIC_EXECUTOR_MODES",
    "ATOMIC_WSTETH_TWO_HOP_PACKED1_CALLDATA_BYTES",
    "ATOMIC_WSTETH_TWO_HOP_PACKED1_SELECTOR",
    "ATOMIC_WSTETH_TWO_HOP_PACKED1_SIGNATURE",
    "ATOMIC_WSTETH_TWO_HOP_PACKED_1D_CALLDATA_BYTES",
    "ATOMIC_WSTETH_TWO_HOP_PACKED_1D_SELECTOR",
    "ATOMIC_WSTETH_TWO_HOP_PACKED_1D_SIGNATURE",
    "ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES",
    "ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_SKIP_AHEAD",
    "ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT64",
    "ATOMIC_WSTETH_TWO_HOP_PACKED_MAX_UINT96",
    "ATOMIC_WSTETH_TWO_HOP_PACKED_SELECTOR",
    "ATOMIC_WSTETH_TWO_HOP_PACKED_SIGNATURE",
    "ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_LP_FEE",
    "ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_SQRT_PRICE_X96",
    "ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MAX_TICK_SPACING",
    "ATOMIC_WSTETH_TWO_HOP_PACKED_UNIV4_MIN_SQRT_PRICE_X96",
    "BPS_SCALE",
    "DEFAULT_MAX_BASE_FEE_MULTIPLIER_BPS",
    "DEFAULT_MAX_BRIBE_SHARE_OF_GROSS_BPS",
    "DEFAULT_MAX_BRIBE_WEI",
    "DEFAULT_MAX_PRIORITY_FEE_WEI",
    "DEFAULT_MAX_SLOT_WINDOW_S",
    "DEFAULT_PBS_BUILDERS_BY_NAME",
    "DEFAULT_PBS_BUILDER_CATALOG",
    "DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG",
    "DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE",
    "DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING",
    "ETHEREUM_MAINNET_CHAIN_ID",
    "FORBIDDEN_SUBMISSION_METHODS",
    "INVENTORY_BURN_PACKED2_CALLDATA_BYTES",
    "INVENTORY_BURN_PACKED2_SELECTOR",
    "INVENTORY_BURN_PACKED2_SIGNATURE",
    "INVENTORY_PACKED_0D_CALLDATA_BYTES",
    "INVENTORY_PACKED_0D_SELECTOR",
    "INVENTORY_PACKED_0D_SIGNATURE",
    "INVENTORY_PACKED_1D_CALLDATA_BYTES",
    "INVENTORY_PACKED_1D_SELECTOR",
    "INVENTORY_PACKED_1D_SIGNATURE",
    "INVENTORY_PACKED_2D_CALLDATA_BYTES",
    "INVENTORY_PACKED_2D_SELECTOR",
    "INVENTORY_PACKED_2D_SIGNATURE",
    "INVENTORY_PACKED_MAX_UINT64",
    "INVENTORY_PACKED_MAX_UINT96",
    "PPM_SCALE",
    "SPLIT_EXECUTOR_MODE",
    "SPLIT_UNIV4_UNIV3_EXECUTOR_MODE",
    "TRI_SPLIT_EXECUTOR_MODE",
    "WSTETH_TWO_HOP_EKUBO_MAX_SKIP_AHEAD",
    "WSTETH_TWO_HOP_EXECUTOR_MODE",
    "WSTETH_TWO_HOP_FUNCTION_SELECTOR",
    "WSTETH_TWO_HOP_FUNCTION_SIGNATURE",
    "WSTETH_TWO_HOP_MAX_INT128",
    "WSTETH_TWO_HOP_MAX_MINIPOOLS",
    "WSTETH_TWO_HOP_MAX_UINT64",
    "WSTETH_TWO_HOP_MAX_UINT96",
    "WSTETH_TWO_HOP_MAX_UINT256",
    "WSTETH_TWO_HOP_TUPLE_ABI_TYPE",
    "WSTETH_TWO_HOP_UNIV4_MAX_LP_FEE",
    "WSTETH_TWO_HOP_UNIV4_MAX_SQRT_PRICE_X96",
    "WSTETH_TWO_HOP_UNIV4_MAX_TICK_SPACING",
    "WSTETH_TWO_HOP_UNIV4_MIN_SQRT_PRICE_X96",
    "AtomicEkuboBurnPackedIntent",
    "AtomicWstethTwoHopBurnPackedIntent",
    "BuilderProbeMethod",
    "BuilderProbeResult",
    "BundleSimulationResult",
    "BundleSimulationVerdict",
    "BundleValidationVerdict",
    "InventoryBurnPackedIntent",
    "PbsBuilderEndpoint",
    "PbsBundleEnvelope",
    "PbsBundlePolicy",
    "PbsExecutorMode",
    "PbsSimulationProtocol",
    "WstethTwoHopBurnIntent",
    "build_atomic_ekubo_packed_bundle_envelope",
    "build_atomic_wsteth_two_hop_packed_bundle_envelope",
    "build_eth_call_bundle_payload",
    "build_inventory_packed_bundle_envelope",
    "build_mev_sim_bundle_payload",
    "build_wsteth_two_hop_bundle_envelope",
    "encode_atomic_ekubo_burn_packed_calldata",
    "encode_atomic_wsteth_two_hop_packed_calldata",
    "encode_inventory_burn_packed_calldata",
    "encode_wsteth_two_hop_burn_calldata",
    "pack_atomic_ekubo_burn_words",
    "pack_atomic_wsteth_two_hop_words",
    "pack_inventory_burn_words",
    "parse_bundle_simulation_result",
    "parse_strict_json",
    "probe_builder_endpoints",
    "reconcile_bundle_simulation",
    "summarize_simulation_payload_redacted",
    "validate_builder_rpc_url",
    "validate_pbs_bundle_envelope",
]
