#!/usr/bin/env python3
"""Bounded read-only Ethereum Mainnet ``wstETH`` two-hop multi-tick pool snapshot probe.

Captures a same-block Ethereum Mainnet ``Multicall3`` snapshot of the complete zero-inventory
``ETH -> wstETH -> rETH`` two-hop route using at most **4 free JSON-RPC requests** and emits a
sealed ``oasis.reth-wsteth-pools-snapshot.v1`` report directly consumable by
``scripts/analyze_reth_dual_deep_whale.py --wsteth-pools-json``:

1. ``eth_getBlockByNumber`` pins ``block_number``, ``block_hash``, ``parent_hash``,
   ``block_timestamp``, and ``base_fee_per_gas_wei``.
2. Pass 1 ``Multicall3.aggregate3`` (prefixed with ``getChainId()``, ``getBlockNumber()``, and
   ``getLastBlockHash()``):
   - ``RocketTokenRETH.getExchangeRate()``
   - Leg 1 **Ekubo Core ``ETH / wstETH``** (``0xb89fdd4f...31a1``,
     ``fee_u64 = 922_337_203_685_478``, ``tick_spacing = 100``, ``token0 = address(0)``,
     ``token1 = wstETH``): single-slot ``ExposedStorage.sload(poolId)`` decoding
     ``sqrt_ratio_raw``, ``tick``, ``liquidity``, and ``fixed_sqrt_ratio_x128``.
   - Leg 2a **Uniswap v4 Primary ``wstETH / rETH``** (``0xf24af07c...4f4d``, ``lp_fee = 100``,
     ``tick_spacing = 1``): ``StateView.getSlot0(poolId)`` + ``StateView.getLiquidity(poolId)``.
   - Leg 2b **Uniswap v4 Secondary ``wstETH / rETH``** (``0x5a28ed79...43cc``, ``lp_fee = 2500``,
     ``tick_spacing = 25``): ``StateView.getSlot0(poolId)`` + ``StateView.getLiquidity(poolId)``.
3. Pass 2 ``Multicall3.aggregate3`` (guarded by ``getBlockNumber()`` + ``getLastBlockHash()``):
   - Contiguous ``StateView.getTickBitmap(poolId, wordPos)`` words (``--words-per-pool``, default
     ``8``, range ``1..32``) for both usable UniV4 ``wstETH / rETH`` pools in the exact buy-``rETH``
     direction (``currency0 = wstETH``, ``currency1 = rETH``, ``zeroForOne = True`` -> price and
     tick move **downward**).
4. Pass 3 ``Multicall3.aggregate3`` (guarded by ``getBlockNumber()`` + ``getLastBlockHash()``):
   - Exact initialized tick liquidity (``StateView.getTickLiquidity(poolId, tick)``) for discovered
     UniV4 ticks (capped by ``--max-ticks-per-pool``, default ``32``, range ``1..64``) in strictly
     descending order, PLUS ``--ekubo-steps`` (default ``32``, range ``1..64``) contiguous
     descending Ekubo ``ETH / wstETH`` tick slots in one batched ``ExposedStorage.sload()`` call
     (``token0 = ETH``, ``token1 = wstETH``, ``zeroForOne = True`` -> tick moves **downward**).

Hard safety invariants:
- Observation only: ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC
  (``rpc_cost_usd_micros: 0``), never reads ``.env``.
- Original SQLite ``RpcBudget`` ledger (``--ledger-path``), reserved BEFORE every network I/O,
  never refunded; worst-case preflight quota (``4`` requests) checked before the first call.
- Zero retries: single-shot fail-closed stop on HTTP 429, non-200, JSON-RPC error, transport
  error, malformed payload, block-number/parent-hash drift across passes, or ``chain_id != 1``.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``).
- Self-verifies every emitted report via
  ``parse_wsteth_pools_snapshot(..., verify_report_sha256=True)`` AND
  ``verify_wsteth_pools_snapshot_report(...)`` before writing atomically to disk.
- Symlink-safe exclusive atomic ``--output-json`` and optional ``--output-md`` (refuses overwrite,
  symlinks, and symlink ancestors).
- All 4 non-authority flags locked ``False`` (``execution_eligible``, ``release_permitted``,
  ``promotion_evaluated``, ``counts_toward_direct_5bps_gate``) with ``shadow_only: True``.
"""

import argparse
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NoReturn
from urllib.parse import urlsplit

import httpx
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_abi.exceptions import DecodingError
from eth_hash.auto import keccak

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.burn_competition import MAINNET_CHAIN_ID, RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import (
    EKUBO_MAX_TICK,
    EKUBO_MIN_TICK,
    FEE_PIPS_DENOMINATOR,
    UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK,
    UNIV4_MAX_PROTOCOL_FEE,
    WAD,
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_tick_bitmap import (
    INT16_MAX,
    INT16_MIN,
    decode_tick_bitmap_word,
    encode_univ4_get_tick_bitmap_call,
    tick_from_word_and_bit,
)
from oasis_agent.fastpath.cl_tick_probe import (
    INT128_MAX,
    UNIV4_STATE_VIEW,
    compute_ekubo_tick_info_slot,
    decode_ekubo_multi_sload_return,
    decode_ekubo_tick_info_word,
    decode_univ4_get_tick_liquidity_return,
    encode_ekubo_multi_sload_calldata,
    encode_univ4_get_tick_liquidity_calldata,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    MANTISSA_MASK,
    UINT96_MAX,
    UINT128_MAX,
    decode_ekubo_pool_state,
    encode_ekubo_sload_calldata,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    WSTETH_POOLS_SNAPSHOT_SCHEMA,
    parse_wsteth_pools_snapshot,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_POOL_MANAGER,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS,
    EKUBO_ETH_WSTETH_FEE_U64,
    EKUBO_ETH_WSTETH_POOL_CONFIG,
    EKUBO_ETH_WSTETH_POOL_ID,
    EKUBO_ETH_WSTETH_TICK_SPACING,
    EKUBO_ETH_WSTETH_VENUE,
    MAX_TICKS_PER_POOL,
    MIN_TICKS_PER_POOL,
    UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
    UNIV4_WSTETH_RETH_PRIMARY_VENUE,
    UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
    UNIV4_WSTETH_RETH_SECONDARY_VENUE,
    select_best_wsteth_two_hop_quote,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc import reth_public
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick

SNAPSHOT_SCHEMA: Final[str] = WSTETH_POOLS_SNAPSHOT_SCHEMA
CHAIN_ID: Final[int] = MAINNET_CHAIN_ID
DEFAULT_RPC_URL: Final[str] = "https://ethereum-rpc.publicnode.com"
SOURCE_ALIAS: Final[str] = "publicnode"
MULTICALL3: Final[str] = "0xca11bde05977b3631167028862be2a173976ca11"
ZERO_HASH32: Final[str] = "0x" + "0" * 64
GWEI: Final[int] = 10**9

REQUIRED_REQUESTS: Final[int] = 4

DEFAULT_WORDS_PER_POOL: Final[int] = 8
MIN_WORDS_PER_POOL: Final[int] = 1
MAX_WORDS_PER_POOL: Final[int] = 32

DEFAULT_MAX_TICKS_PER_POOL: Final[int] = 32
MIN_MAX_TICKS_PER_POOL: Final[int] = MIN_TICKS_PER_POOL
MAX_MAX_TICKS_PER_POOL: Final[int] = MAX_TICKS_PER_POOL

DEFAULT_EKUBO_STEPS: Final[int] = 32
MIN_EKUBO_STEPS: Final[int] = 1
MAX_EKUBO_STEPS: Final[int] = 64

DEFAULT_MAX_REQUESTS: Final[int] = 20
MIN_MAX_REQUESTS: Final[int] = 1
MAX_MAX_REQUESTS: Final[int] = 1_000

DEFAULT_MIN_INTERVAL_MS: Final[int] = 100
MAX_MIN_INTERVAL_MS: Final[int] = 60_000

DEFAULT_HTTP_TIMEOUT_S: Final[int] = 30
MIN_HTTP_TIMEOUT_S: Final[int] = 1
MAX_HTTP_TIMEOUT_S: Final[int] = 300

MAX_RESPONSE_BYTES: Final[int] = 16 * 1024 * 1024

SAMPLE_QUOTE_SIZES_RETH_WEI: Final[tuple[int, ...]] = (
    1 * WAD,
    10 * WAD,
    20 * WAD,
    50 * WAD,
    80 * WAD,
)

# Canonical Leg 2 UniV4 wstETH / rETH pools (Primary first, then Secondary).
UNIV4_WSTETH_POOLS: Final[tuple[tuple[str, str, int, int], ...]] = (
    (
        UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
        UNIV4_WSTETH_RETH_PRIMARY_VENUE,
        UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
    ),
    (
        UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
        UNIV4_WSTETH_RETH_SECONDARY_VENUE,
        UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
    ),
)
_UNIV4_SPEC_BY_POOL_ID: Final[dict[str, tuple[str, str, int, int]]] = {
    item[0]: item for item in UNIV4_WSTETH_POOLS
}

ALLOWED_METHODS: Final[frozenset[str]] = frozenset({"eth_getBlockByNumber", "eth_call"})
_EXPECTED_STAGES: Final[tuple[str, ...]] = (
    "header",
    "pass1_state",
    "pass2_bitmap",
    "pass3_ticks",
)

# Dynamically derived ABI selectors (no hardcoded selector typos).
SEL_AGGREGATE3: Final[bytes] = keccak(b"aggregate3((address,bool,bytes)[])")[:4]
SEL_GET_CHAIN_ID: Final[bytes] = keccak(b"getChainId()")[:4]
SEL_GET_BLOCK_NUMBER: Final[bytes] = keccak(b"getBlockNumber()")[:4]
SEL_GET_LAST_BLOCK_HASH: Final[bytes] = keccak(b"getLastBlockHash()")[:4]
SEL_GET_EXCHANGE_RATE: Final[bytes] = keccak(b"getExchangeRate()")[:4]
SEL_V4_GET_SLOT0: Final[bytes] = keccak(b"getSlot0(bytes32)")[:4]
SEL_V4_GET_LIQUIDITY: Final[bytes] = keccak(b"getLiquidity(bytes32)")[:4]

_QTY_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{1,64}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{64}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_HEX_DATA_RE: Final[re.Pattern[str]] = re.compile(r"^0x(?:[0-9a-fA-F]{2})*$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")

_AUTHORITY_FLAG_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "chain_id",
        "shadow_only",
        "block_number",
        "block_hash",
        "max_ticks_per_pool",
        "ekubo_eth_wsteth_pool",
        "ekubo_eth_wsteth_ticks",
        "univ4_wsteth_reth_pools",
        "univ4_wsteth_reth_ticks_by_pool",
        "provenance",
        "summary",
        *_AUTHORITY_FLAG_KEYS,
        "report_sha256",
    }
)
_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "rpc_url_redacted",
        "multicall3_address",
        "reth_token_address",
        "wsteth_token_address",
        "ekubo_core_address",
        "univ4_pool_manager_address",
        "univ4_state_view_address",
        "block_tag_requested",
        "block_number",
        "block_hash",
        "parent_hash",
        "block_timestamp",
        "base_fee_per_gas_wei",
        "exchange_rate_wad",
        "words_per_pool",
        "requested_max_ticks_per_pool",
        "ekubo_steps",
        "subcall_counts",
        "requests_used",
        "max_requests",
        "rpc_cost_usd_micros",
        "evidence_count",
        "evidence_digest_sha256",
        "rpc_evidence",
    }
)
_SUBCALL_COUNT_KEYS: Final[frozenset[str]] = frozenset(
    {"pass1_state", "pass2_bitmap", "pass3_ticks"}
)
_EVIDENCE_ENTRY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "stage",
        "method",
        "status_code",
        "request_sha256",
        "response_sha256",
    }
)
_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "ekubo_pool_usable",
        "ekubo_active_tick",
        "ekubo_active_liquidity",
        "ekubo_ticks_probed",
        "ekubo_initialized_ticks_found",
        "univ4_usable_pool_count",
        "univ4_bitmap_summary",
        "total_univ4_initialized_ticks_discovered",
        "total_univ4_ticks_fetched",
        "sample_quote_sizes_reth_wei",
        "sample_quote_ladder",
        "sample_ladder_quoted_count",
        "max_sample_quoted_reth_wei",
    }
)
_BITMAP_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "venue",
        "usable",
        "tick_spacing",
        "active_tick",
        "active_liquidity",
        "words_scanned",
        "word_positions",
        "total_initialized_ticks_in_window",
        "ticks_fetched",
        "window_start_tick",
        "window_end_tick",
    }
)
_LADDER_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "reth_out_wei",
        "status",
        "selected_v4_pool_id",
        "selected_v4_venue",
        "eth_in_wei",
        "wsteth_intermediate_wei",
        "effective_eth_per_reth_wad",
        "eth_redeemed_wei",
        "gross_spread_wei",
        "gross_spread_bps",
        "leg1_ticks_crossed",
        "leg2_ticks_crossed",
        "total_ticks_crossed",
    }
)
_TICK_KEYS: Final[frozenset[str]] = frozenset(
    {"tick", "liquidity_net", "liquidity_gross", "initialized"}
)

HttpPost = reth_public.HttpPost
validate_rpc_url = reth_public.validate_rpc_url


class MalformedResponse(ValueError):
    """A JSON-RPC provider response failed structural or semantic validation."""


class WstethPoolsProbeFault(RuntimeError):
    """Single-shot fail-closed stop condition for the read-only ``wstETH`` pool probe."""

    def __init__(
        self,
        stage: str,
        error_type: str,
        detail: str,
        *,
        requests_used: int = 0,
        evidence: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        super().__init__(f"{stage}: {error_type}: {detail}")
        self.stage = stage
        self.error_type = error_type
        self.detail = detail
        self.requests_used = requests_used
        self.evidence = [dict(item) for item in evidence]


def _authority_flags() -> dict[str, bool]:
    return dict.fromkeys(_AUTHORITY_FLAG_KEYS, False)


# ---------------------------------------------------------------------------
# Strict JSON, zero-float, authority, URL redaction, and safe filesystem helpers
# ---------------------------------------------------------------------------


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise MalformedResponse(f"duplicate JSON field: {key!r}")
        result[key] = value
    return result


def _reject_number(_: str) -> NoReturn:
    raise MalformedResponse("nonstandard or floating-point JSON number")


def strict_json_loads(raw: bytes) -> object:
    """Parse UTF-8 JSON while rejecting duplicate keys, floats, and NaN/Infinity."""
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_number,
            parse_float=_reject_number,
        )
    except MalformedResponse:
        raise
    except (UnicodeDecodeError, ValueError) as exc:
        raise MalformedResponse(f"invalid JSON: {type(exc).__name__}") from exc


def _contains_float(value: object) -> bool:
    if isinstance(value, float):
        return True
    if isinstance(value, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(_contains_float(item) for item in value)
    return False


def _has_unlocked_nested_authority(obj: object) -> bool:
    if isinstance(obj, Mapping):
        for flag in _AUTHORITY_FLAG_KEYS:
            if flag in obj and obj[flag] is not False:
                return True
        return any(_has_unlocked_nested_authority(child) for child in obj.values())
    if isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(child) for child in obj)
    return False


def redact_rpc_url(url: str) -> str:
    """Validate and redact an HTTPS RPC URL so path tokens cannot leak into provenance."""
    validate_rpc_url(url)
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    path = parts.path if parts.path in {"", "/"} else "/<redacted>"
    return f"{parts.scheme}://{netloc}{path}"


def _is_macos_system_alias(part: Path) -> bool:
    return (
        sys.platform == "darwin"
        and part.parent == Path("/")
        and part.name in {"var", "tmp"}
        and part.resolve() == Path("/private") / part.name
    )


def _reject_symlink_ancestors(path: Path, label: str) -> None:
    for part in (path, *path.absolute().parents):
        if part.is_symlink() and not _is_macos_system_alias(part):
            raise ValueError(f"refusing symlink component in {label}: {part}")


def _preflight_exclusive_output(out_path: Path, label: str) -> Path:
    _reject_symlink_ancestors(out_path, label)
    if out_path.is_symlink() or out_path.exists():
        raise FileExistsError(
            f"refusing to overwrite existing path or symlink ({label}): {out_path}"
        )
    parent = out_path.parent
    if parent.exists():
        _reject_symlink_ancestors(parent, f"{label} parent")
        if not parent.is_dir():
            raise ValueError(f"{label} parent is not a directory: {parent}")
    return parent


def _write_exclusive_bytes(out_path: Path, encoded: bytes, *, label: str, suffix: str) -> None:
    parent = _preflight_exclusive_output(out_path, label)
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_ancestors(parent, f"{label} parent")
    if not parent.is_dir():
        raise ValueError(f"{label} parent is not a directory: {parent}")
    with tempfile.NamedTemporaryFile(
        dir=parent, prefix=".tmp-wsteth-pools-", suffix=suffix
    ) as staged:
        staged.write(encoded)
        staged.flush()
        os.fchmod(staged.fileno(), 0o644)
        os.fsync(staged.fileno())
        os.link(staged.name, out_path)


def write_exclusive_canonical_json(out_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write canonical JSON (0644) to a new path; refuse symlinks and overwrites."""
    if _contains_float(payload):
        raise ValueError("refusing to write JSON payload containing floats")
    encoded = canonical_json(payload) + b"\n"
    _write_exclusive_bytes(out_path, encoded, label="--output-json", suffix=".json")


def write_exclusive_markdown(out_path: Path, content: str) -> None:
    """Atomically write UTF-8 Markdown (0644) to a new path; refuse symlinks and overwrites."""
    encoded = content.encode("utf-8")
    _write_exclusive_bytes(out_path, encoded, label="--output-md", suffix=".md")


# ---------------------------------------------------------------------------
# Strict scalar, hex, ABI, Multicall3, and bitmap helpers
# ---------------------------------------------------------------------------


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def _is_nonneg_int(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_pos_int(value: object) -> bool:
    return type(value) is int and value >= 1


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _is_lower_hash32(value: object) -> bool:
    return (
        type(value) is str
        and _LOWER_HASH32_RE.fullmatch(value) is not None
        and value != ZERO_HASH32
    )


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _is_pos_dec_str(value: object) -> bool:
    return type(value) is str and _POS_DEC_RE.fullmatch(value) is not None


def _is_signed_dec_str(value: object) -> bool:
    return type(value) is str and _SIGNED_DEC_RE.fullmatch(value) is not None


def parse_block_tag(block: str | int) -> tuple[str, int | None]:
    """Return ``(rpc_block_tag, expected_block_number)`` for ``'latest'`` or positive block."""
    if block == "latest":
        return "latest", None
    if type(block) is int:
        number = block
    elif isinstance(block, str) and block.isdigit() and block.isascii():
        number = int(block, 10)
    else:
        raise ValueError("--block must be 'latest' or a positive base-10 block number")
    if number < 1:
        raise ValueError("--block must be >= 1")
    return hex(number), number


def _parse_hex_qty(value: object, label: str) -> int:
    if type(value) is not str or _QTY_RE.fullmatch(value) is None:
        raise MalformedResponse(f"{label} must be a hex quantity")
    return int(value, 16)


def _parse_hash32(value: object, label: str) -> str:
    if type(value) is not str or _HASH32_RE.fullmatch(value) is None:
        raise MalformedResponse(f"{label} must be a 32-byte hex string")
    return value.lower()


def decode_block_header(raw: object, *, expected_number: int | None = None) -> dict[str, Any]:
    """Strictly decode an ``eth_getBlockByNumber`` header."""
    if not isinstance(raw, dict):
        raise MalformedResponse("block header must be an object")
    number = _parse_hex_qty(raw.get("number"), "block.number")
    if number < 1:
        raise MalformedResponse("block.number must be >= 1")
    if expected_number is not None and number != expected_number:
        raise MalformedResponse(f"block.number {number} != requested {expected_number}")
    block_hash = _parse_hash32(raw.get("hash"), "block.hash")
    parent_hash = _parse_hash32(raw.get("parentHash"), "block.parentHash")
    if block_hash == ZERO_HASH32 or parent_hash == ZERO_HASH32:
        raise MalformedResponse("block.hash and block.parentHash must not be zero")
    timestamp = _parse_hex_qty(raw.get("timestamp"), "block.timestamp")
    if timestamp < 1:
        raise MalformedResponse("block.timestamp must be >= 1")
    base_fee_wei = _parse_hex_qty(raw.get("baseFeePerGas"), "block.baseFeePerGas")
    return {
        "block_number": number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "block_timestamp": timestamp,
        "base_fee_per_gas_wei": base_fee_wei,
    }


def encode_aggregate3(calls: Sequence[tuple[str, bool, bytes]]) -> str:
    """Encode ``Multicall3.aggregate3((address,bool,bytes)[])`` calldata."""
    packed: list[tuple[str, bool, bytes]] = []
    for target, allow_failure, data in calls:
        if type(target) is not str or _LOWER_ADDR_RE.fullmatch(target) is None:
            raise ValueError(f"multicall target must be a lowercase hex address: {target!r}")
        if type(allow_failure) is not bool:
            raise TypeError("allow_failure must be a strict bool")
        packed.append((target, allow_failure, data))
    payload = abi_encode(["(address,bool,bytes)[]"], [packed])
    return "0x" + (SEL_AGGREGATE3 + payload).hex()


def decode_aggregate3_raw(result: object, expected: int) -> list[tuple[bool, bytes]]:
    """Strictly decode ``(bool success, bytes returnData)[]`` with canonical-ABI verification."""
    if type(result) is not str or _HEX_DATA_RE.fullmatch(result) is None:
        raise MalformedResponse("eth_call result must be 0x-prefixed even-length hex")
    raw = bytes.fromhex(result[2:])
    try:
        (items,) = abi_decode(["(bool,bytes)[]"], raw, strict=True)
    except (DecodingError, ValueError, OverflowError) as exc:
        raise MalformedResponse(f"aggregate3 return undecodable: {type(exc).__name__}") from exc
    if abi_encode(["(bool,bytes)[]"], [list(items)]) != raw:
        raise MalformedResponse("aggregate3 return is not canonically encoded")
    if len(items) != expected:
        raise MalformedResponse(f"aggregate3 returned {len(items)} results, expected {expected}")
    return [(bool(success), bytes(data)) for success, data in items]


def _word_uint(data: bytes, label: str, bits: int = 256) -> int:
    if len(data) != 32:
        raise MalformedResponse(f"{label} must return exactly one 32-byte word")
    value = int.from_bytes(data, "big")
    if value >> bits:
        raise MalformedResponse(f"{label} exceeds uint{bits}")
    return value


def _word_int24(data: bytes, label: str) -> int:
    if len(data) != 32:
        raise MalformedResponse(f"{label} must return exactly one 32-byte word")
    value = int.from_bytes(data, "big", signed=True)
    if not -(1 << 23) <= value < (1 << 23):
        raise MalformedResponse(f"{label} is not a sign-extended int24")
    return value


def _iter_set_bits_descending(word: int) -> list[int]:
    """Return bit indices ``255..0`` set in ``word`` in strictly descending order."""
    bits: list[int] = []
    remaining = word
    while remaining:
        bit = remaining.bit_length() - 1
        bits.append(bit)
        remaining ^= 1 << bit
    return bits


def _compute_downward_word_positions(
    tick: int, tick_spacing: int, words_per_pool: int
) -> tuple[int, ...]:
    """Return contiguous ``tickBitmap`` word positions scanning DOWNWARD (``zeroForOne = True``)."""
    compressed = tick // tick_spacing
    start_word = compressed >> 8
    min_word = (UNISWAP_MIN_TICK // tick_spacing) >> 8
    return tuple(
        word
        for word in range(start_word, start_word - words_per_pool, -1)
        if INT16_MIN <= word <= INT16_MAX and word >= min_word
    )


def _compute_ekubo_downward_ticks(ekubo_tick: int, ekubo_steps: int) -> tuple[int, ...]:
    """Return contiguous descending Ekubo ``ETH/wstETH`` ticks (``spacing = 100``)."""
    active_lower = (ekubo_tick // EKUBO_ETH_WSTETH_TICK_SPACING) * EKUBO_ETH_WSTETH_TICK_SPACING
    return tuple(
        cand
        for k in range(ekubo_steps)
        if EKUBO_MIN_TICK
        <= (cand := active_lower - k * EKUBO_ETH_WSTETH_TICK_SPACING)
        <= EKUBO_MAX_TICK
    )


# ---------------------------------------------------------------------------
# Pass 1 / Pass 2 / Pass 3 Multicall3 subcall builders & decoders
# ---------------------------------------------------------------------------


def build_pass1_subcalls() -> list[tuple[str, bool, bytes]]:
    """Build Pass 1 ``Multicall3.aggregate3`` subcalls (9 subcalls total)."""
    calls: list[tuple[str, bool, bytes]] = [
        (MULTICALL3, False, SEL_GET_CHAIN_ID),
        (MULTICALL3, False, SEL_GET_BLOCK_NUMBER),
        (MULTICALL3, False, SEL_GET_LAST_BLOCK_HASH),
        (RETH_TOKEN, False, SEL_GET_EXCHANGE_RATE),
        (EKUBO_CORE, True, encode_ekubo_sload_calldata(EKUBO_ETH_WSTETH_POOL_ID)),
    ]
    for pool_id, _, _, _ in UNIV4_WSTETH_POOLS:
        pid_bytes = bytes.fromhex(pool_id[2:])
        calls.append((UNIV4_STATE_VIEW, True, SEL_V4_GET_SLOT0 + pid_bytes))
        calls.append((UNIV4_STATE_VIEW, True, SEL_V4_GET_LIQUIDITY + pid_bytes))
    return calls


def _guard_subcalls() -> list[tuple[str, bool, bytes]]:
    return [
        (MULTICALL3, False, SEL_GET_BLOCK_NUMBER),
        (MULTICALL3, False, SEL_GET_LAST_BLOCK_HASH),
    ]


def _decode_ekubo_eth_wsteth(item: tuple[bool, bytes]) -> dict[str, Any]:
    """Decode Leg 1 Ekubo Core ``ETH / wstETH`` ``sload(poolId)`` state word."""
    base: dict[str, Any] = {
        "pool_id": EKUBO_ETH_WSTETH_POOL_ID,
        "venue": EKUBO_ETH_WSTETH_VENUE,
        "protocol": "ekubo",
        "address": EKUBO_CORE,
        "orientation": "eth_wsteth",
        "token0": ZERO_ADDRESS,
        "token1": WSTETH_TOKEN,
        "pool_config": EKUBO_ETH_WSTETH_POOL_CONFIG,
        "tick_spacing": EKUBO_ETH_WSTETH_TICK_SPACING,
        "fee_u64": EKUBO_ETH_WSTETH_FEE_U64,
        "sqrt_ratio_raw": 0,
        "fixed_sqrt_ratio_x128": 0,
        "tick": None,
        "liquidity": 0,
        "usable": False,
        "status": "subcall_failed",
    }
    ok, raw = item
    if not ok:
        return base
    if len(raw) != 32:
        base["status"] = "unexpected_return_size"
        return base
    state_int = int.from_bytes(raw, "big")
    if ((state_int >> 160) & UINT96_MAX) == 0:
        base["status"] = "uninitialized"
        return base
    try:
        decoded = decode_ekubo_pool_state(raw, EKUBO_ETH_WSTETH_POOL_ID, EKUBO_ETH_WSTETH_FEE_U64)
    except TypeError, ValueError:
        base["status"] = "malformed_return"
        return base

    base["sqrt_ratio_raw"] = decoded.sqrt_ratio_raw
    base["fixed_sqrt_ratio_x128"] = decoded.fixed_sqrt_ratio_x128
    base["tick"] = decoded.tick
    base["liquidity"] = decoded.liquidity

    if not EKUBO_MIN_TICK <= decoded.tick < EKUBO_MAX_TICK:
        base["status"] = "tick_out_of_bounds"
        return base
    if (decoded.sqrt_ratio_raw & MANTISSA_MASK) < (1 << 62):
        base["status"] = "invalid_mantissa"
        return base
    upper = ekubo_tick_to_fixed_sqrt_ratio_x128(decoded.tick + 1)
    guard = (1 << (2 + 32 * (decoded.sqrt_ratio_raw >> 94))) + _ceil_div(3 * upper, 10**20)
    if not (
        ekubo_tick_to_fixed_sqrt_ratio_x128(decoded.tick) + guard
        < decoded.fixed_sqrt_ratio_x128
        < upper - guard
    ):
        base["status"] = "tick_price_mismatch"
        return base
    base["usable"] = True
    base["status"] = "ok"
    return base


def _decode_univ4_wsteth_reth(
    slot0_item: tuple[bool, bytes],
    liq_item: tuple[bool, bytes],
    *,
    pool_id: str,
    venue: str,
    expected_lp_fee: int,
    tick_spacing: int,
) -> dict[str, Any]:
    """Decode Leg 2 UniV4 ``wstETH / rETH`` ``StateView.getSlot0`` + ``getLiquidity``."""
    base: dict[str, Any] = {
        "pool_id": pool_id,
        "venue": venue,
        "protocol": "univ4",
        "address": UNIV4_POOL_MANAGER,
        "orientation": "wsteth_reth",
        "currency0": WSTETH_TOKEN,
        "currency1": RETH_TOKEN,
        "hooks": ZERO_ADDRESS,
        "tick_spacing": tick_spacing,
        "lp_fee_pips": None,
        "fee_pips": None,
        "protocol_fee": None,
        "swap_fee_pips": None,
        "sqrt_price_x96": 0,
        "tick": None,
        "liquidity": 0,
        "usable": False,
        "status": "subcall_failed",
    }
    slot0_ok, slot0_raw = slot0_item
    liq_ok, liq_raw = liq_item
    if not slot0_ok or not liq_ok:
        return base
    if len(slot0_raw) != 4 * 32 or len(liq_raw) != 32:
        base["status"] = "unexpected_return_size"
        return base
    try:
        sqrt_price = _word_uint(slot0_raw[0:32], f"{venue}.sqrtPriceX96", 160)
        tick = _word_int24(slot0_raw[32:64], f"{venue}.tick")
        protocol_fee = _word_uint(slot0_raw[64:96], f"{venue}.protocolFee", 24)
        lp_fee = _word_uint(slot0_raw[96:128], f"{venue}.lpFee", 24)
        liquidity = _word_uint(liq_raw, f"{venue}.liquidity", 128)
    except MalformedResponse:
        base["status"] = "malformed_return"
        return base

    base["sqrt_price_x96"] = sqrt_price
    base["tick"] = tick
    base["protocol_fee"] = protocol_fee
    base["lp_fee_pips"] = lp_fee
    base["fee_pips"] = lp_fee
    base["liquidity"] = liquidity

    if sqrt_price == 0:
        base["status"] = "uninitialized"
        return base
    if lp_fee != expected_lp_fee:
        base["status"] = "lp_fee_mismatch"
        return base
    if max(protocol_fee & 0xFFF, protocol_fee >> 12) > UNIV4_MAX_PROTOCOL_FEE:
        base["status"] = "invalid_protocol_fee"
        return base
    try:
        swap_fee = calculate_univ4_swap_fee(lp_fee, protocol_fee, zero_for_one=True)
    except ValueError:
        base["status"] = "invalid_protocol_fee"
        return base
    if swap_fee >= FEE_PIPS_DENOMINATOR:
        base["status"] = "invalid_swap_fee"
        return base
    base["swap_fee_pips"] = swap_fee

    if not UNISWAP_MIN_TICK <= tick < UNISWAP_MAX_TICK:
        base["status"] = "tick_out_of_bounds"
        return base
    if not sqrt_price_at_tick(tick) <= sqrt_price < sqrt_price_at_tick(tick + 1):
        base["status"] = "tick_price_mismatch"
        return base
    base["usable"] = True
    base["status"] = "ok"
    return base


def _serialize_pool_state(pool: Mapping[str, Any]) -> dict[str, Any]:
    """Serialize large integer fields in a pool state mapping as decimal strings."""
    out = dict(pool)
    for key in (
        "sqrt_ratio_raw",
        "fixed_sqrt_ratio_x128",
        "sqrt_price_x96",
        "liquidity",
    ):
        if key in out and out[key] is not None:
            out[key] = str(out[key])
    return out


def _deserialize_pool_ints(pool: Mapping[str, Any], *, is_ekubo: bool) -> dict[str, Any]:
    """Convert serialized decimal-string integer fields back to strict ints for quoting."""
    out = dict(pool)
    keys = (
        ("sqrt_ratio_raw", "fixed_sqrt_ratio_x128", "liquidity", "fee_u64")
        if is_ekubo
        else ("sqrt_price_x96", "liquidity")
    )
    for key in keys:
        val = out.get(key)
        if type(val) is str and _NONNEG_DEC_RE.fullmatch(val) is not None:
            out[key] = int(val, 10)
    return out


def _deserialize_ticks_ints(ticks: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Convert serialized tick mappings back to strict-int dicts for ``reth_wsteth_quoter``."""
    return [
        {
            "tick": int(item["tick"]),
            "liquidity_net": int(item["liquidity_net"], 10)
            if type(item["liquidity_net"]) is str
            else int(item["liquidity_net"]),
            "liquidity_gross": int(item["liquidity_gross"], 10)
            if type(item["liquidity_gross"]) is str
            else int(item["liquidity_gross"]),
            "initialized": bool(item["initialized"]),
        }
        for item in ticks
    ]


# ---------------------------------------------------------------------------
# Sample multi-tick quote ladder builder (1 / 10 / 20 / 50 / 80 rETH)
# ---------------------------------------------------------------------------


def _build_sample_quote_ladder(
    *,
    ekubo_pool_int: Mapping[str, Any],
    ekubo_ticks_int: Sequence[Mapping[str, Any]],
    v4_pools_int: Sequence[Mapping[str, Any]],
    v4_ticks_int_by_pool: Mapping[str, Sequence[Mapping[str, Any]]],
    max_ticks: int,
    exchange_rate_wad: int,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for size_wei in SAMPLE_QUOTE_SIZES_RETH_WEI:
        sel = select_best_wsteth_two_hop_quote(
            ekubo_pool_int,
            v4_pools_int,
            size_wei,
            ekubo_ticks=ekubo_ticks_int,
            v4_ticks_by_pool=v4_ticks_int_by_pool,
            max_ticks=max_ticks,
            exchange_rate_wad=exchange_rate_wad,
        )
        selected_quote = sel.get("selected_quote")
        if sel.get("status") == "quoted" and isinstance(selected_quote, Mapping):
            rows.append(
                {
                    "reth_out_wei": str(size_wei),
                    "status": "quoted",
                    "selected_v4_pool_id": str(sel["selected_v4_pool_id"]),
                    "selected_v4_venue": str(sel["selected_v4_venue"]),
                    "eth_in_wei": str(selected_quote["eth_in_wei"]),
                    "wsteth_intermediate_wei": str(selected_quote["wsteth_intermediate_wei"]),
                    "effective_eth_per_reth_wad": str(selected_quote["effective_eth_per_reth_wad"]),
                    "eth_redeemed_wei": str(selected_quote["eth_redeemed_wei"]),
                    "gross_spread_wei": str(selected_quote["gross_spread_wei"]),
                    "gross_spread_bps": int(selected_quote["gross_spread_bps"]),
                    "leg1_ticks_crossed": int(selected_quote["leg1_ticks_crossed"]),
                    "leg2_ticks_crossed": int(selected_quote["leg2_ticks_crossed"]),
                    "total_ticks_crossed": int(selected_quote["total_ticks_crossed"]),
                }
            )
        else:
            rows.append(
                {
                    "reth_out_wei": str(size_wei),
                    "status": str(sel.get("status", "no_quotable_pool")),
                    "selected_v4_pool_id": None,
                    "selected_v4_venue": None,
                    "eth_in_wei": None,
                    "wsteth_intermediate_wei": None,
                    "effective_eth_per_reth_wad": None,
                    "eth_redeemed_wei": None,
                    "gross_spread_wei": None,
                    "gross_spread_bps": None,
                    "leg1_ticks_crossed": 0,
                    "leg2_ticks_crossed": 0,
                    "total_ticks_crossed": 0,
                }
            )
    return rows


# ---------------------------------------------------------------------------
# Ledger-bounded single-shot JSON-RPC client
# ---------------------------------------------------------------------------


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _sleep_ms(wait_ms: int) -> None:
    if wait_ms <= 0:
        return
    time.sleep((wait_ms + 1) / 1000)


def make_http_post(timeout_s: int = DEFAULT_HTTP_TIMEOUT_S) -> tuple[httpx.Client, HttpPost]:
    """Create a bounded HTTPS-only ``httpx.Client`` that never loads ``.env`` or redirects."""
    client = httpx.Client(timeout=timeout_s, follow_redirects=False, trust_env=False)
    return client, reth_public.bounded_post(client, MAX_RESPONSE_BYTES, MalformedResponse)


class _WstethSnapshotRpc:
    """Original-ledger bounded JSON-RPC lane with single-shot stop and SHA-256 provenance."""

    def __init__(
        self,
        ledger_path: Path,
        url: str,
        policy: BudgetPolicy,
        http_post: HttpPost,
        clock: Callable[[], int],
        sleep_ms: Callable[[int], None],
    ) -> None:
        self.ledger_path = ledger_path
        self.url = url
        self.policies = (policy,)
        self.http_post = http_post
        self.clock = clock
        self.sleep_ms = sleep_ms
        self.count = 0
        self.evidence: list[dict[str, Any]] = []

    def used_on_ledger(self) -> int:
        with RpcBudget(self.ledger_path, self.policies, read_only=True) as budget:
            return budget.counts()[SOURCE_ALIAS]

    def remaining_on_ledger(self) -> int:
        return self.policies[0].max_requests - self.used_on_ledger()

    def require_headroom(self, stage: str, needed_rpcs: int) -> None:
        remaining = self.remaining_on_ledger()
        if remaining < needed_rpcs:
            raise WstethPoolsProbeFault(
                stage,
                "BudgetRefused",
                f"remaining ledger quota ({remaining}) below required ({needed_rpcs})",
                requests_used=self.count,
                evidence=self.evidence,
            )

    def call(self, stage: str, method: str, params: list[object]) -> object:
        if method not in ALLOWED_METHODS:
            raise WstethPoolsProbeFault(
                stage,
                "MethodNotAllowed",
                method,
                requests_used=self.count,
                evidence=self.evidence,
            )
        try:
            while True:
                with RpcBudget(self.ledger_path, self.policies, require_existing=True) as budget:
                    wait = budget.reserve_now(SOURCE_ALIAS, clock=self.clock)
                if not wait:
                    break
                self.sleep_ms(wait)
        except ValueError as exc:
            raise WstethPoolsProbeFault(
                stage,
                "BudgetRefused",
                str(exc),
                requests_used=self.count,
                evidence=self.evidence,
            ) from exc

        self.count += 1
        call_id = self.count
        body = canonical_json({"jsonrpc": "2.0", "id": call_id, "method": method, "params": params})
        status = 0
        raw = b""
        transport_error: Exception | None = None
        try:
            status, raw = self.http_post(self.url, body)
        except (httpx.HTTPError, OSError, MalformedResponse) as exc:
            transport_error = exc

        self.evidence.append(
            {
                "id": call_id,
                "stage": stage,
                "method": method,
                "status_code": status,
                "request_sha256": sha256_hex(body),
                "response_sha256": sha256_hex(raw),
            }
        )

        if transport_error is not None:
            raise WstethPoolsProbeFault(
                stage,
                "TransportError",
                type(transport_error).__name__,
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status == 429:
            raise WstethPoolsProbeFault(
                stage,
                "RateLimited",
                "HTTP 429",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if status != 200:
            raise WstethPoolsProbeFault(
                stage,
                "HttpStatus",
                f"HTTP {status}",
                requests_used=self.count,
                evidence=self.evidence,
            )

        try:
            envelope = strict_json_loads(raw)
        except MalformedResponse as exc:
            raise WstethPoolsProbeFault(
                stage,
                "MalformedResponse",
                str(exc),
                requests_used=self.count,
                evidence=self.evidence,
            ) from exc

        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise WstethPoolsProbeFault(
                stage,
                "MalformedResponse",
                "not a JSON-RPC 2.0 object",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if envelope.get("id") != call_id:
            raise WstethPoolsProbeFault(
                stage,
                "MalformedResponse",
                "JSON-RPC id mismatch",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "error" in envelope:
            err = envelope["error"]
            code = err.get("code") if isinstance(err, dict) else None
            raise WstethPoolsProbeFault(
                stage,
                "JsonRpcError",
                f"code {code!r}",
                requests_used=self.count,
                evidence=self.evidence,
            )
        if "result" not in envelope:
            raise WstethPoolsProbeFault(
                stage,
                "MalformedResponse",
                "missing result",
                requests_used=self.count,
                evidence=self.evidence,
            )
        return envelope["result"]

    def multicall3(
        self,
        stage: str,
        calls: Sequence[tuple[str, bool, bytes]],
        *,
        block_hex: str,
    ) -> list[tuple[bool, bytes]]:
        calldata = encode_aggregate3(calls)
        raw = self.call(stage, "eth_call", [{"to": MULTICALL3, "data": calldata}, block_hex])
        try:
            return decode_aggregate3_raw(raw, len(calls))
        except MalformedResponse as exc:
            raise WstethPoolsProbeFault(
                stage,
                "MalformedResponse",
                str(exc),
                requests_used=self.count,
                evidence=self.evidence,
            ) from exc


def _prepare_ledger(*, ledger_path: Path, policy: BudgetPolicy) -> None:
    _reject_symlink_ancestors(ledger_path, "--ledger-path")
    if ledger_path.is_symlink():
        raise ValueError(f"refusing symlink ledger: {ledger_path}")
    if ledger_path.exists():
        if not ledger_path.is_file():
            raise ValueError(f"ledger path is not a regular file: {ledger_path}")
        with RpcBudget(ledger_path, (policy,), require_existing=True):
            pass
    else:
        parent = ledger_path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_ancestors(parent, "ledger parent")
        with RpcBudget(ledger_path, (policy,)):
            pass


def _verify_block_guards(
    rpc: _WstethSnapshotRpc,
    stage: str,
    results: Sequence[tuple[bool, bytes]],
    *,
    block_number: int,
    parent_hash: str,
) -> None:
    (ok_num, raw_num), (ok_hash, raw_hash) = results[0], results[1]
    if not ok_num or not ok_hash:
        raise WstethPoolsProbeFault(
            stage,
            "SubcallFailed",
            "block binding guard subcall failed",
            requests_used=rpc.count,
            evidence=rpc.evidence,
        )
    try:
        reported_block = _word_uint(raw_num, "getBlockNumber")
        last_hash = f"0x{_word_uint(raw_hash, 'getLastBlockHash'):064x}"
    except MalformedResponse as exc:
        raise WstethPoolsProbeFault(
            stage,
            "MalformedResponse",
            str(exc),
            requests_used=rpc.count,
            evidence=rpc.evidence,
        ) from exc
    if reported_block != block_number:
        raise WstethPoolsProbeFault(
            stage,
            "BlockNumberMismatch",
            f"eth_call at {block_number} reported block {reported_block}",
            requests_used=rpc.count,
            evidence=rpc.evidence,
        )
    if last_hash != parent_hash:
        raise WstethPoolsProbeFault(
            stage,
            "BlockHashMismatch",
            f"getLastBlockHash() {last_hash} != pinned parentHash {parent_hash}",
            requests_used=rpc.count,
            evidence=rpc.evidence,
        )


def _validate_probe_params(
    *,
    rpc_url: str,
    block: str | int,
    words_per_pool: int,
    max_ticks_per_pool: int,
    ekubo_steps: int,
    max_requests: int,
    min_interval_ms: int,
    http_timeout_s: int,
) -> tuple[str, str, int | None]:
    redacted_url = redact_rpc_url(rpc_url)
    block_tag, expected_block = parse_block_tag(block)
    checks: tuple[tuple[str, object, int, int], ...] = (
        ("words_per_pool", words_per_pool, MIN_WORDS_PER_POOL, MAX_WORDS_PER_POOL),
        (
            "max_ticks_per_pool",
            max_ticks_per_pool,
            MIN_MAX_TICKS_PER_POOL,
            MAX_MAX_TICKS_PER_POOL,
        ),
        ("ekubo_steps", ekubo_steps, MIN_EKUBO_STEPS, MAX_EKUBO_STEPS),
        ("max_requests", max_requests, MIN_MAX_REQUESTS, MAX_MAX_REQUESTS),
        ("min_interval_ms", min_interval_ms, 0, MAX_MIN_INTERVAL_MS),
        ("http_timeout_s", http_timeout_s, MIN_HTTP_TIMEOUT_S, MAX_HTTP_TIMEOUT_S),
    )
    for label, value, low, high in checks:
        if type(value) is not int or not (low <= value <= high):
            raise ValueError(f"{label} must be an integer in {low}..{high}")
    return redacted_url, block_tag, expected_block


# ---------------------------------------------------------------------------
# Main probe entry point
# ---------------------------------------------------------------------------


def probe_wsteth_pools_snapshot(
    *,
    ledger_path: Path,
    rpc_url: str = DEFAULT_RPC_URL,
    block: str | int = "latest",
    words_per_pool: int = DEFAULT_WORDS_PER_POOL,
    max_ticks_per_pool: int = DEFAULT_MAX_TICKS_PER_POOL,
    ekubo_steps: int = DEFAULT_EKUBO_STEPS,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    http_timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] = _sleep_ms,
) -> dict[str, Any]:
    """Execute the 4-request same-block ``wstETH`` two-hop multi-tick probe and seal report."""
    redacted_url, block_tag, expected_block = _validate_probe_params(
        rpc_url=rpc_url,
        block=block,
        words_per_pool=words_per_pool,
        max_ticks_per_pool=max_ticks_per_pool,
        ekubo_steps=ekubo_steps,
        max_requests=max_requests,
        min_interval_ms=min_interval_ms,
        http_timeout_s=http_timeout_s,
    )

    policy = BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms)
    _prepare_ledger(ledger_path=ledger_path, policy=policy)

    client: httpx.Client | None = None
    transport = http_post
    if transport is None:
        client, transport = make_http_post(http_timeout_s)

    rpc = _WstethSnapshotRpc(ledger_path, rpc_url, policy, transport, clock, sleep_ms)
    try:
        # Worst-case preflight quota verification BEFORE Call 1.
        rpc.require_headroom("preflight", REQUIRED_REQUESTS)

        # Call 1: Pin header (block_number, block_hash, parent_hash, timestamp, baseFeePerGas).
        raw_header = rpc.call("header", "eth_getBlockByNumber", [block_tag, False])
        try:
            header = decode_block_header(raw_header, expected_number=expected_block)
        except MalformedResponse as exc:
            raise WstethPoolsProbeFault(
                "header",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        block_number: int = header["block_number"]
        block_hash: str = header["block_hash"]
        parent_hash: str = header["parent_hash"]
        block_timestamp: int = header["block_timestamp"]
        base_fee_wei: int = header["base_fee_per_gas_wei"]
        block_hex = hex(block_number)

        # Call 2 (Pass 1): chainId + block guards + rETH rate + Ekubo + 2 UniV4 pool states.
        pass1_calls = build_pass1_subcalls()
        pass1 = rpc.multicall3("pass1_state", pass1_calls, block_hex=block_hex)
        for idx in (0, 1, 2, 3):
            if not pass1[idx][0]:
                raise WstethPoolsProbeFault(
                    "pass1_state",
                    "SubcallFailed",
                    f"mandatory subcall {idx} failed",
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                )
        try:
            reported_chain_id = _word_uint(pass1[0][1], "getChainId")
        except MalformedResponse as exc:
            raise WstethPoolsProbeFault(
                "pass1_state",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc
        if reported_chain_id != CHAIN_ID:
            raise WstethPoolsProbeFault(
                "pass1_state",
                "ChainIdMismatch",
                f"expected chain_id {CHAIN_ID}, got {reported_chain_id}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )
        _verify_block_guards(
            rpc,
            "pass1_state",
            pass1[1:3],
            block_number=block_number,
            parent_hash=parent_hash,
        )
        try:
            exchange_rate_wad = _word_uint(pass1[3][1], "getExchangeRate")
        except MalformedResponse as exc:
            raise WstethPoolsProbeFault(
                "pass1_state",
                "MalformedResponse",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc
        if exchange_rate_wad <= 0:
            raise WstethPoolsProbeFault(
                "pass1_state",
                "MalformedResponse",
                "rETH getExchangeRate returned zero",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )

        ekubo_pool_int = _decode_ekubo_eth_wsteth(pass1[4])
        if ekubo_pool_int["usable"] is not True or type(ekubo_pool_int["tick"]) is not int:
            raise WstethPoolsProbeFault(
                "pass1_state",
                "EkuboPoolUnusable",
                f"Ekubo ETH/wstETH pool unusable: status={ekubo_pool_int['status']!r}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )

        v4_pools_int: list[dict[str, Any]] = []
        for idx, (pool_id, venue, lp_fee, spacing) in enumerate(UNIV4_WSTETH_POOLS):
            offset = 5 + 2 * idx
            v4_pools_int.append(
                _decode_univ4_wsteth_reth(
                    pass1[offset],
                    pass1[offset + 1],
                    pool_id=pool_id,
                    venue=venue,
                    expected_lp_fee=lp_fee,
                    tick_spacing=spacing,
                )
            )
        usable_v4_pools = [p for p in v4_pools_int if p["usable"] is True]
        if not usable_v4_pools:
            statuses = {p["venue"]: p["status"] for p in v4_pools_int}
            raise WstethPoolsProbeFault(
                "pass1_state",
                "NoUsableUniV4Pool",
                f"no usable UniV4 wstETH/rETH pools: {statuses}",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )

        # Call 3 (Pass 2): Contiguous downward StateView.getTickBitmap words for usable UniV4 pools.
        pass2_calls: list[tuple[str, bool, bytes]] = _guard_subcalls()
        v4_bitmap_ranges: dict[str, tuple[int, tuple[int, ...], int, int]] = {}
        for pool in v4_pools_int:
            pid = str(pool["pool_id"])
            if pool["usable"] is not True or type(pool["tick"]) is not int:
                continue
            active_tick = int(pool["tick"])
            spacing = int(pool["tick_spacing"])
            word_positions = _compute_downward_word_positions(active_tick, spacing, words_per_pool)
            subcall_start = len(pass2_calls)
            pass2_calls.extend(
                (UNIV4_STATE_VIEW, True, encode_univ4_get_tick_bitmap_call(pid, word_pos))
                for word_pos in word_positions
            )
            v4_bitmap_ranges[pid] = (subcall_start, word_positions, active_tick, spacing)

        pass2 = rpc.multicall3("pass2_bitmap", pass2_calls, block_hex=block_hex)
        _verify_block_guards(
            rpc,
            "pass2_bitmap",
            pass2[0:2],
            block_number=block_number,
            parent_hash=parent_hash,
        )

        discovered_v4_ticks: dict[str, tuple[int, ...]] = {}
        univ4_bitmap_summary: dict[str, dict[str, Any]] = {}
        for pool in v4_pools_int:
            pid = str(pool["pool_id"])
            venue = str(pool["venue"])
            spacing = int(pool["tick_spacing"])
            if pid not in v4_bitmap_ranges:
                discovered_v4_ticks[pid] = ()
                univ4_bitmap_summary[pid] = {
                    "venue": venue,
                    "usable": False,
                    "tick_spacing": spacing,
                    "active_tick": pool["tick"],
                    "active_liquidity": str(pool["liquidity"]),
                    "words_scanned": 0,
                    "word_positions": [],
                    "total_initialized_ticks_in_window": 0,
                    "ticks_fetched": 0,
                    "window_start_tick": None,
                    "window_end_tick": None,
                }
                continue

            subcall_start, word_positions, active_tick, _ = v4_bitmap_ranges[pid]
            start_compressed = active_tick // spacing
            start_bit = start_compressed & 0xFF
            window_start_tick = max(
                UNISWAP_MIN_TICK, min(UNISWAP_MAX_TICK, start_compressed * spacing)
            )
            all_ticks: list[int] = []
            for w_idx, word_pos in enumerate(word_positions):
                ok, raw = pass2[subcall_start + w_idx]
                if not ok:
                    raise WstethPoolsProbeFault(
                        "pass2_bitmap",
                        "SubcallFailed",
                        f"getTickBitmap failed for {venue} word {word_pos}",
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    )
                try:
                    word_val = decode_tick_bitmap_word(raw)
                except (TypeError, ValueError) as exc:
                    raise WstethPoolsProbeFault(
                        "pass2_bitmap",
                        "MalformedResponse",
                        f"malformed bitmap word for {venue} word {word_pos}: {exc}",
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    ) from exc
                masked = word_val & ((1 << (start_bit + 1)) - 1) if w_idx == 0 else word_val
                for bit in _iter_set_bits_descending(masked):
                    try:
                        tick_val = tick_from_word_and_bit(word_pos, bit, spacing)
                    except (TypeError, ValueError) as exc:
                        raise WstethPoolsProbeFault(
                            "pass2_bitmap",
                            "MalformedResponse",
                            f"out-of-bounds bitmap bit ({word_pos}, {bit}) for {venue}: {exc}",
                            requests_used=rpc.count,
                            evidence=rpc.evidence,
                        ) from exc
                    all_ticks.append(tick_val)

            window_end_tick: int | None = None
            if word_positions:
                last_word = word_positions[-1]
                window_end_tick = max(
                    UNISWAP_MIN_TICK, min(UNISWAP_MAX_TICK, (last_word << 8) * spacing)
                )
            capped = tuple(all_ticks[:max_ticks_per_pool])
            discovered_v4_ticks[pid] = capped
            univ4_bitmap_summary[pid] = {
                "venue": venue,
                "usable": True,
                "tick_spacing": spacing,
                "active_tick": active_tick,
                "active_liquidity": str(pool["liquidity"]),
                "words_scanned": len(word_positions),
                "word_positions": list(word_positions),
                "total_initialized_ticks_in_window": len(all_ticks),
                "ticks_fetched": len(capped),
                "window_start_tick": window_start_tick,
                "window_end_tick": window_end_tick,
            }

        # Call 4 (Pass 3): Exact UniV4 tick liquidity + batched Ekubo downward tick sload.
        pass3_calls: list[tuple[str, bool, bytes]] = _guard_subcalls()
        v4_tick_ranges: dict[str, tuple[int, tuple[int, ...]]] = {}
        for pool in v4_pools_int:
            pid = str(pool["pool_id"])
            ticks_for_pool = discovered_v4_ticks[pid]
            start_idx = len(pass3_calls)
            pass3_calls.extend(
                (UNIV4_STATE_VIEW, True, encode_univ4_get_tick_liquidity_calldata(pid, t_val))
                for t_val in ticks_for_pool
            )
            v4_tick_ranges[pid] = (start_idx, ticks_for_pool)

        ekubo_tick = int(ekubo_pool_int["tick"])
        ekubo_probed_ticks = _compute_ekubo_downward_ticks(ekubo_tick, ekubo_steps)
        ekubo_subcall_idx: int | None = None
        if ekubo_probed_ticks:
            ekubo_subcall_idx = len(pass3_calls)
            slots = [
                compute_ekubo_tick_info_slot(EKUBO_ETH_WSTETH_POOL_ID, t_val)
                for t_val in ekubo_probed_ticks
            ]
            pass3_calls.append((EKUBO_CORE, True, encode_ekubo_multi_sload_calldata(slots)))

        pass3 = rpc.multicall3("pass3_ticks", pass3_calls, block_hex=block_hex)
        _verify_block_guards(
            rpc,
            "pass3_ticks",
            pass3[0:2],
            block_number=block_number,
            parent_hash=parent_hash,
        )

        # Decode UniV4 ticks in strictly descending order with cumulative liquidity verification.
        v4_ticks_int_by_pool: dict[str, list[dict[str, Any]]] = {}
        v4_ticks_serialized_by_pool: dict[str, list[dict[str, Any]]] = {}
        for pool in v4_pools_int:
            pid = str(pool["pool_id"])
            venue = str(pool["venue"])
            start_idx, ticks_for_pool = v4_tick_ranges[pid]
            sim_liq = int(pool["liquidity"])
            decoded_ints: list[dict[str, Any]] = []
            decoded_ser: list[dict[str, Any]] = []
            for offset, t_val in enumerate(ticks_for_pool):
                ok, raw = pass3[start_idx + offset]
                if not ok:
                    raise WstethPoolsProbeFault(
                        "pass3_ticks",
                        "SubcallFailed",
                        f"getTickLiquidity failed for {venue} tick {t_val}",
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    )
                try:
                    decoded_tick = decode_univ4_get_tick_liquidity_return(raw)
                except (TypeError, ValueError) as exc:
                    raise WstethPoolsProbeFault(
                        "pass3_ticks",
                        "MalformedResponse",
                        f"malformed getTickLiquidity for {venue} tick {t_val}: {exc}",
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    ) from exc
                if not decoded_tick.initialized:
                    raise WstethPoolsProbeFault(
                        "pass3_ticks",
                        "BitmapTickNotInitialized",
                        f"bitmap-set tick {t_val} on {venue} reported uninitialized at same block",
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    )
                if not (-INT128_MAX <= decoded_tick.liquidity_net <= INT128_MAX):
                    raise WstethPoolsProbeFault(
                        "pass3_ticks",
                        "MalformedResponse",
                        f"liquidityNet out of canonical bounds on {venue} tick {t_val}",
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    )
                next_liq = sim_liq - decoded_tick.liquidity_net
                if not (0 <= next_liq <= UINT128_MAX):
                    raise WstethPoolsProbeFault(
                        "pass3_ticks",
                        "InconsistentLiquidity",
                        f"invalid cumulative liquidity {next_liq} crossing {venue} tick {t_val}",
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    )
                sim_liq = next_liq
                decoded_ints.append(
                    {
                        "tick": t_val,
                        "liquidity_net": decoded_tick.liquidity_net,
                        "liquidity_gross": decoded_tick.liquidity_gross,
                        "initialized": True,
                    }
                )
                decoded_ser.append(
                    {
                        "tick": t_val,
                        "liquidity_net": str(decoded_tick.liquidity_net),
                        "liquidity_gross": str(decoded_tick.liquidity_gross),
                        "initialized": True,
                    }
                )
            v4_ticks_int_by_pool[pid] = decoded_ints
            v4_ticks_serialized_by_pool[pid] = decoded_ser

        # Decode Ekubo Core contiguous descending ticks with cumulative liquidity verification.
        ekubo_ticks_int: list[dict[str, Any]] = []
        ekubo_ticks_serialized: list[dict[str, Any]] = []
        if ekubo_subcall_idx is not None:
            ok, raw = pass3[ekubo_subcall_idx]
            if not ok:
                raise WstethPoolsProbeFault(
                    "pass3_ticks",
                    "SubcallFailed",
                    "Ekubo multi-slot sload() failed",
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                )
            try:
                words = decode_ekubo_multi_sload_return(raw, len(ekubo_probed_ticks))
            except (TypeError, ValueError) as exc:
                raise WstethPoolsProbeFault(
                    "pass3_ticks",
                    "MalformedResponse",
                    f"malformed Ekubo multi-slot sload return: {exc}",
                    requests_used=rpc.count,
                    evidence=rpc.evidence,
                ) from exc
            sim_liq = int(ekubo_pool_int["liquidity"])
            for t_val, word in zip(ekubo_probed_ticks, words, strict=True):
                try:
                    decoded_tick = decode_ekubo_tick_info_word(word)
                except (TypeError, ValueError) as exc:
                    raise WstethPoolsProbeFault(
                        "pass3_ticks",
                        "MalformedResponse",
                        f"malformed Ekubo tickInfo word at tick {t_val}: {exc}",
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    ) from exc
                if not (-INT128_MAX <= decoded_tick.liquidity_net <= INT128_MAX):
                    raise WstethPoolsProbeFault(
                        "pass3_ticks",
                        "MalformedResponse",
                        f"Ekubo liquidityDelta out of canonical bounds at tick {t_val}",
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    )
                next_liq = sim_liq - decoded_tick.liquidity_net
                if not (0 <= next_liq <= UINT128_MAX):
                    raise WstethPoolsProbeFault(
                        "pass3_ticks",
                        "InconsistentLiquidity",
                        f"invalid Ekubo cumulative liquidity {next_liq} crossing tick {t_val}",
                        requests_used=rpc.count,
                        evidence=rpc.evidence,
                    )
                sim_liq = next_liq
                ekubo_ticks_int.append(
                    {
                        "tick": t_val,
                        "liquidity_net": decoded_tick.liquidity_net,
                        "liquidity_gross": decoded_tick.liquidity_gross,
                        "initialized": decoded_tick.initialized,
                    }
                )
                ekubo_ticks_serialized.append(
                    {
                        "tick": t_val,
                        "liquidity_net": str(decoded_tick.liquidity_net),
                        "liquidity_gross": str(decoded_tick.liquidity_gross),
                        "initialized": decoded_tick.initialized,
                    }
                )

        effective_max_ticks = max(max_ticks_per_pool, len(ekubo_ticks_serialized))
        sample_ladder = _build_sample_quote_ladder(
            ekubo_pool_int=ekubo_pool_int,
            ekubo_ticks_int=ekubo_ticks_int,
            v4_pools_int=v4_pools_int,
            v4_ticks_int_by_pool=v4_ticks_int_by_pool,
            max_ticks=effective_max_ticks,
            exchange_rate_wad=exchange_rate_wad,
        )
        quoted_sizes = [row["reth_out_wei"] for row in sample_ladder if row["status"] == "quoted"]

        rpc_evidence = [dict(item) for item in rpc.evidence]
        evidence_digest = sha256_hex(canonical_json(rpc_evidence))

        provenance: dict[str, Any] = {
            "chain_id": CHAIN_ID,
            "rpc_url_redacted": redacted_url,
            "multicall3_address": MULTICALL3,
            "reth_token_address": RETH_TOKEN,
            "wsteth_token_address": WSTETH_TOKEN,
            "ekubo_core_address": EKUBO_CORE,
            "univ4_pool_manager_address": UNIV4_POOL_MANAGER,
            "univ4_state_view_address": UNIV4_STATE_VIEW,
            "block_tag_requested": block_tag,
            "block_number": block_number,
            "block_hash": block_hash,
            "parent_hash": parent_hash,
            "block_timestamp": block_timestamp,
            "base_fee_per_gas_wei": str(base_fee_wei),
            "exchange_rate_wad": str(exchange_rate_wad),
            "words_per_pool": words_per_pool,
            "requested_max_ticks_per_pool": max_ticks_per_pool,
            "ekubo_steps": ekubo_steps,
            "subcall_counts": {
                "pass1_state": len(pass1_calls),
                "pass2_bitmap": len(pass2_calls),
                "pass3_ticks": len(pass3_calls),
            },
            "requests_used": rpc.count,
            "max_requests": max_requests,
            "rpc_cost_usd_micros": 0,
            "evidence_count": len(rpc_evidence),
            "evidence_digest_sha256": evidence_digest,
            "rpc_evidence": rpc_evidence,
        }

        summary: dict[str, Any] = {
            "ekubo_pool_usable": True,
            "ekubo_active_tick": ekubo_tick,
            "ekubo_active_liquidity": str(ekubo_pool_int["liquidity"]),
            "ekubo_ticks_probed": len(ekubo_ticks_serialized),
            "ekubo_initialized_ticks_found": sum(
                1 for item in ekubo_ticks_serialized if item["initialized"] is True
            ),
            "univ4_usable_pool_count": len(usable_v4_pools),
            "univ4_bitmap_summary": univ4_bitmap_summary,
            "total_univ4_initialized_ticks_discovered": sum(
                int(item["total_initialized_ticks_in_window"])
                for item in univ4_bitmap_summary.values()
            ),
            "total_univ4_ticks_fetched": sum(
                int(item["ticks_fetched"]) for item in univ4_bitmap_summary.values()
            ),
            "sample_quote_sizes_reth_wei": [str(size) for size in SAMPLE_QUOTE_SIZES_RETH_WEI],
            "sample_quote_ladder": sample_ladder,
            "sample_ladder_quoted_count": len(quoted_sizes),
            "max_sample_quoted_reth_wei": quoted_sizes[-1] if quoted_sizes else None,
        }

        body: dict[str, Any] = {
            "schema": SNAPSHOT_SCHEMA,
            "chain_id": CHAIN_ID,
            "shadow_only": True,
            "block_number": block_number,
            "block_hash": block_hash,
            "max_ticks_per_pool": effective_max_ticks,
            "ekubo_eth_wsteth_pool": _serialize_pool_state(ekubo_pool_int),
            "ekubo_eth_wsteth_ticks": ekubo_ticks_serialized,
            "univ4_wsteth_reth_pools": [_serialize_pool_state(pool) for pool in v4_pools_int],
            "univ4_wsteth_reth_ticks_by_pool": {
                pid: v4_ticks_serialized_by_pool[pid]
                for pid in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS
            },
            "provenance": provenance,
            "summary": summary,
            **_authority_flags(),
        }
        if _contains_float(body) or _has_unlocked_nested_authority(body):
            raise WstethPoolsProbeFault(
                "self_verify",
                "InvariantViolation",
                "report body contains floats or unlocked authority flags",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )

        report: dict[str, Any] = {**body, "report_sha256": sha256_hex(canonical_json(body))}

        # Self-verify against both the canonical downstream parser and full report verifier.
        try:
            parse_wsteth_pools_snapshot(report, verify_report_sha256=True)
        except (TypeError, ValueError) as exc:
            raise WstethPoolsProbeFault(
                "self_verify",
                "SnapshotParseFailed",
                str(exc),
                requests_used=rpc.count,
                evidence=rpc.evidence,
            ) from exc

        if not verify_wsteth_pools_snapshot_report(report):
            raise WstethPoolsProbeFault(
                "self_verify",
                "SelfVerificationFailed",
                "verify_wsteth_pools_snapshot_report rejected generated report",
                requests_used=rpc.count,
                evidence=rpc.evidence,
            )

        return report
    finally:
        if client is not None:
            client.close()


# ---------------------------------------------------------------------------
# Fail-closed report verifier
# ---------------------------------------------------------------------------


def _verify_tick_entries(
    raw_ticks: object,
    *,
    is_ekubo: bool,
    active_tick: int,
    tick_spacing: int,
    active_liquidity: int,
    max_len: int,
) -> bool:
    if not isinstance(raw_ticks, list) or len(raw_ticks) > max_len:
        return False
    min_tick, max_tick = (
        (EKUBO_MIN_TICK, EKUBO_MAX_TICK) if is_ekubo else (UNISWAP_MIN_TICK, UNISWAP_MAX_TICK)
    )
    active_lower = (active_tick // tick_spacing) * tick_spacing
    prev_tick: int | None = None
    sim_liq = active_liquidity
    for idx, entry in enumerate(raw_ticks):
        if not isinstance(entry, Mapping) or set(entry.keys()) != _TICK_KEYS:
            return False
        t_val = entry["tick"]
        raw_net = entry["liquidity_net"]
        raw_gross = entry["liquidity_gross"]
        init_flag = entry["initialized"]
        if (
            type(t_val) is not int
            or not (min_tick <= t_val <= max_tick)
            or t_val % tick_spacing != 0
            or not _is_signed_dec_str(raw_net)
            or not _is_nonneg_dec_str(raw_gross)
            or type(init_flag) is not bool
        ):
            return False
        net_val = int(raw_net, 10)
        gross_val = int(raw_gross, 10)
        if not (-INT128_MAX <= net_val <= INT128_MAX) or gross_val > UINT128_MAX:
            return False
        if not init_flag:
            if not is_ekubo or net_val != 0 or gross_val != 0:
                return False
        elif gross_val == 0 or abs(net_val) > gross_val:
            return False
        if t_val > active_lower:
            return False
        if prev_tick is not None and t_val >= prev_tick:
            return False
        if is_ekubo and t_val != active_lower - idx * tick_spacing:
            return False
        next_liq = sim_liq - net_val
        if not (0 <= next_liq <= UINT128_MAX):
            return False
        sim_liq = next_liq
        prev_tick = t_val
    return True


def _verify_provenance(
    prov: object,
    *,
    block_number: int,
    block_hash: str,
) -> bool:
    if not isinstance(prov, Mapping) or set(prov.keys()) != _PROVENANCE_KEYS:
        return False
    if prov["chain_id"] != CHAIN_ID:
        return False
    rpc_url_redacted = prov["rpc_url_redacted"]
    if type(rpc_url_redacted) is not str:
        return False
    try:
        validate_rpc_url(rpc_url_redacted)
    except ValueError:
        return False
    if urlsplit(rpc_url_redacted).path not in {"", "/", "/<redacted>"}:
        return False
    if (
        prov["multicall3_address"] != MULTICALL3
        or prov["reth_token_address"] != RETH_TOKEN
        or prov["wsteth_token_address"] != WSTETH_TOKEN
        or prov["ekubo_core_address"] != EKUBO_CORE
        or prov["univ4_pool_manager_address"] != UNIV4_POOL_MANAGER
        or prov["univ4_state_view_address"] != UNIV4_STATE_VIEW
    ):
        return False
    req_tag = prov["block_tag_requested"]
    if type(req_tag) is not str or (req_tag != "latest" and _QTY_RE.fullmatch(req_tag) is None):
        return False
    if (
        prov["block_number"] != block_number
        or prov["block_hash"] != block_hash
        or not _is_lower_hash32(prov["parent_hash"])
        or not _is_pos_int(prov["block_timestamp"])
        or not _is_nonneg_dec_str(prov["base_fee_per_gas_wei"])
        or not _is_pos_dec_str(prov["exchange_rate_wad"])
    ):
        return False
    if (
        type(prov["words_per_pool"]) is not int
        or not (MIN_WORDS_PER_POOL <= prov["words_per_pool"] <= MAX_WORDS_PER_POOL)
        or type(prov["requested_max_ticks_per_pool"]) is not int
        or not (
            MIN_MAX_TICKS_PER_POOL <= prov["requested_max_ticks_per_pool"] <= MAX_MAX_TICKS_PER_POOL
        )
        or type(prov["ekubo_steps"]) is not int
        or not (MIN_EKUBO_STEPS <= prov["ekubo_steps"] <= MAX_EKUBO_STEPS)
    ):
        return False
    subcalls = prov["subcall_counts"]
    if (
        not isinstance(subcalls, Mapping)
        or set(subcalls.keys()) != _SUBCALL_COUNT_KEYS
        or any(not _is_pos_int(subcalls[k]) for k in _SUBCALL_COUNT_KEYS)
    ):
        return False
    requests_used = prov["requests_used"]
    max_requests = prov["max_requests"]
    if (
        type(requests_used) is not int
        or requests_used != REQUIRED_REQUESTS
        or type(max_requests) is not int
        or not (requests_used <= max_requests <= MAX_MAX_REQUESTS)
        or prov["rpc_cost_usd_micros"] != 0
        or type(prov["rpc_cost_usd_micros"]) is not int
    ):
        return False
    evidence = prov["rpc_evidence"]
    if (
        not isinstance(evidence, list)
        or prov["evidence_count"] != len(evidence)
        or len(evidence) != requests_used
        or not _is_sha256(prov["evidence_digest_sha256"])
        or sha256_hex(canonical_json(evidence)) != prov["evidence_digest_sha256"]
    ):
        return False
    expected_methods = ("eth_getBlockByNumber", "eth_call", "eth_call", "eth_call")
    for expected_id, (entry, exp_stage, exp_method) in enumerate(
        zip(evidence, _EXPECTED_STAGES, expected_methods, strict=True), start=1
    ):
        if not isinstance(entry, Mapping) or set(entry.keys()) != _EVIDENCE_ENTRY_KEYS:
            return False
        if (
            entry["id"] != expected_id
            or entry["stage"] != exp_stage
            or entry["method"] != exp_method
            or entry["status_code"] != 200
            or not _is_sha256(entry["request_sha256"])
            or not _is_sha256(entry["response_sha256"])
        ):
            return False
    return True


def verify_wsteth_pools_snapshot_report(payload: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-wsteth-pools-snapshot.v1`` probe reports."""
    if not isinstance(payload, Mapping) or _contains_float(payload):
        return False
    if _has_unlocked_nested_authority(payload):
        return False
    if set(payload.keys()) != _REPORT_KEYS:
        return False
    if (
        payload["schema"] != SNAPSHOT_SCHEMA
        or payload["chain_id"] != CHAIN_ID
        or payload["shadow_only"] is not True
    ):
        return False
    if any(payload[flag] is not False for flag in _AUTHORITY_FLAG_KEYS):
        return False
    block_number = payload["block_number"]
    block_hash = payload["block_hash"]
    max_ticks_per_pool = payload["max_ticks_per_pool"]
    if (
        not _is_pos_int(block_number)
        or not _is_lower_hash32(block_hash)
        or type(max_ticks_per_pool) is not int
        or not (MIN_TICKS_PER_POOL <= max_ticks_per_pool <= MAX_TICKS_PER_POOL)
    ):
        return False
    digest = payload["report_sha256"]
    if not _is_sha256(digest):
        return False
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != digest:
        return False

    # Prove 100% compatibility with downstream dual-deep whale analyzer parser.
    try:
        parse_wsteth_pools_snapshot(payload, verify_report_sha256=True)
    except TypeError, ValueError:
        return False

    prov = payload["provenance"]
    if not _verify_provenance(prov, block_number=block_number, block_hash=block_hash):
        return False

    ek_pool_raw = payload["ekubo_eth_wsteth_pool"]
    ek_ticks_raw = payload["ekubo_eth_wsteth_ticks"]
    v4_pools_raw = payload["univ4_wsteth_reth_pools"]
    v4_ticks_map_raw = payload["univ4_wsteth_reth_ticks_by_pool"]
    if (
        not isinstance(ek_pool_raw, Mapping)
        or not isinstance(ek_ticks_raw, list)
        or not isinstance(v4_pools_raw, list)
        or len(v4_pools_raw) != len(UNIV4_WSTETH_POOLS)
        or not isinstance(v4_ticks_map_raw, Mapping)
        or set(v4_ticks_map_raw.keys()) != set(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS)
    ):
        return False

    ek_pool_int = _deserialize_pool_ints(ek_pool_raw, is_ekubo=True)
    if (
        ek_pool_int.get("usable") is not True
        or type(ek_pool_int.get("tick")) is not int
        or type(ek_pool_int.get("liquidity")) is not int
    ):
        return False
    expected_effective_max_ticks = max(prov["requested_max_ticks_per_pool"], len(ek_ticks_raw))
    if max_ticks_per_pool != expected_effective_max_ticks:
        return False
    if not _verify_tick_entries(
        ek_ticks_raw,
        is_ekubo=True,
        active_tick=ek_pool_int["tick"],
        tick_spacing=EKUBO_ETH_WSTETH_TICK_SPACING,
        active_liquidity=ek_pool_int["liquidity"],
        max_len=max_ticks_per_pool,
    ):
        return False

    v4_pools_int: list[dict[str, Any]] = []
    seen_pids: set[str] = set()
    usable_v4_count = 0
    for item in v4_pools_raw:
        if not isinstance(item, Mapping):
            return False
        pool_int = _deserialize_pool_ints(item, is_ekubo=False)
        pid = pool_int.get("pool_id")
        if type(pid) is not str or pid not in _UNIV4_SPEC_BY_POOL_ID or pid in seen_pids:
            return False
        seen_pids.add(pid)
        _, expected_venue, _, expected_spacing = _UNIV4_SPEC_BY_POOL_ID[pid]
        if (
            pool_int.get("venue") != expected_venue
            or pool_int.get("protocol") != "univ4"
            or pool_int.get("address") != UNIV4_POOL_MANAGER
            or pool_int.get("orientation") != "wsteth_reth"
            or pool_int.get("currency0") != WSTETH_TOKEN
            or pool_int.get("currency1") != RETH_TOKEN
            or pool_int.get("hooks") != ZERO_ADDRESS
            or pool_int.get("tick_spacing") != expected_spacing
        ):
            return False
        if pool_int.get("usable") is True:
            usable_v4_count += 1
            if type(pool_int.get("tick")) is not int or type(pool_int.get("liquidity")) is not int:
                return False
            if not _verify_tick_entries(
                v4_ticks_map_raw[pid],
                is_ekubo=False,
                active_tick=pool_int["tick"],
                tick_spacing=expected_spacing,
                active_liquidity=pool_int["liquidity"],
                max_len=prov["requested_max_ticks_per_pool"],
            ):
                return False
        elif v4_ticks_map_raw[pid] != []:
            return False
        v4_pools_int.append(pool_int)
    if usable_v4_count < 1:
        return False

    summary = payload["summary"]
    if not isinstance(summary, Mapping) or set(summary.keys()) != _SUMMARY_KEYS:
        return False
    expected_init_ek = sum(1 for t in ek_ticks_raw if t["initialized"] is True)
    if (
        summary["ekubo_pool_usable"] is not True
        or summary["ekubo_active_tick"] != ek_pool_int["tick"]
        or summary["ekubo_active_liquidity"] != str(ek_pool_int["liquidity"])
        or summary["ekubo_ticks_probed"] != len(ek_ticks_raw)
        or summary["ekubo_initialized_ticks_found"] != expected_init_ek
        or summary["univ4_usable_pool_count"] != usable_v4_count
    ):
        return False

    bm_summary = summary["univ4_bitmap_summary"]
    if not isinstance(bm_summary, Mapping) or set(bm_summary.keys()) != set(
        CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS
    ):
        return False
    v4_by_pid = {str(p["pool_id"]): p for p in v4_pools_int}
    total_disc = 0
    total_fetched = 0
    for pid in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS:
        bm = bm_summary[pid]
        pool_int = v4_by_pid[pid]
        if not isinstance(bm, Mapping) or set(bm.keys()) != _BITMAP_SUMMARY_KEYS:
            return False
        ticks_for_pool = v4_ticks_map_raw[pid]
        if (
            bm["venue"] != pool_int["venue"]
            or bm["usable"] is not bool(pool_int["usable"])
            or bm["tick_spacing"] != pool_int["tick_spacing"]
            or bm["active_tick"] != pool_int["tick"]
            or bm["active_liquidity"] != str(pool_int["liquidity"])
            or not _is_nonneg_int(bm["words_scanned"])
            or not isinstance(bm["word_positions"], list)
            or len(bm["word_positions"]) != bm["words_scanned"]
            or any(
                type(w) is not int or not (INT16_MIN <= w <= INT16_MAX)
                for w in bm["word_positions"]
            )
            or not _is_nonneg_int(bm["total_initialized_ticks_in_window"])
            or bm["ticks_fetched"] != len(ticks_for_pool)
            or bm["ticks_fetched"] > bm["total_initialized_ticks_in_window"]
        ):
            return False
        if pool_int["usable"] is True:
            if (
                bm["words_scanned"] > prov["words_per_pool"]
                or type(bm["window_start_tick"]) is not int
                or (bm["words_scanned"] > 0 and type(bm["window_end_tick"]) is not int)
            ):
                return False
        elif bm["words_scanned"] != 0 or bm["total_initialized_ticks_in_window"] != 0:
            return False
        total_disc += bm["total_initialized_ticks_in_window"]
        total_fetched += bm["ticks_fetched"]
    if (
        summary["total_univ4_initialized_ticks_discovered"] != total_disc
        or summary["total_univ4_ticks_fetched"] != total_fetched
    ):
        return False
    expected_subcalls = {
        "pass1_state": len(build_pass1_subcalls()),
        "pass2_bitmap": 2 + sum(int(bm["words_scanned"]) for bm in bm_summary.values()),
        "pass3_ticks": 2 + total_fetched + (1 if ek_ticks_raw else 0),
    }
    if dict(prov["subcall_counts"]) != expected_subcalls:
        return False

    expected_sizes = [str(size) for size in SAMPLE_QUOTE_SIZES_RETH_WEI]
    if summary["sample_quote_sizes_reth_wei"] != expected_sizes:
        return False

    # Recompute the entire 5-size sample quote ladder and enforce 0-wei exact parity.
    expected_ladder = _build_sample_quote_ladder(
        ekubo_pool_int=ek_pool_int,
        ekubo_ticks_int=_deserialize_ticks_ints(ek_ticks_raw),
        v4_pools_int=v4_pools_int,
        v4_ticks_int_by_pool={
            pid: _deserialize_ticks_ints(v4_ticks_map_raw[pid])
            for pid in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS
        },
        max_ticks=max_ticks_per_pool,
        exchange_rate_wad=int(prov["exchange_rate_wad"], 10),
    )
    ladder_raw = summary["sample_quote_ladder"]
    if not isinstance(ladder_raw, list) or ladder_raw != expected_ladder:
        return False
    for row in ladder_raw:
        if not isinstance(row, Mapping) or set(row.keys()) != _LADDER_ROW_KEYS:
            return False
    quoted_sizes = [row["reth_out_wei"] for row in expected_ladder if row["status"] == "quoted"]
    if summary["sample_ladder_quoted_count"] != len(quoted_sizes):
        return False
    expected_max_quoted = quoted_sizes[-1] if quoted_sizes else None
    return bool(summary["max_sample_quoted_reth_wei"] == expected_max_quoted)


# ---------------------------------------------------------------------------
# Deterministic zero-float Markdown renderer
# ---------------------------------------------------------------------------


def _fmt_scaled_int(value: int, decimals: int, frac_digits: int) -> str:
    sign = "-" if value < 0 else ""
    magnitude = abs(value)
    scale: int = 10**decimals
    whole, rem = divmod(magnitude, scale)
    frac_full = f"{rem:0{decimals}d}"
    return f"{sign}{whole:,}.{frac_full[:frac_digits]}"


def _fmt_wei_eth(dec_str: str) -> str:
    return _fmt_scaled_int(int(dec_str, 10), 18, 6)


def _fmt_wei_gwei(dec_str: str) -> str:
    return _fmt_scaled_int(int(dec_str, 10), 9, 4)


def _fmt_signed_wei_eth(dec_str: str) -> str:
    val = int(dec_str, 10)
    prefix = "+" if val > 0 else ""
    return f"{prefix}{_fmt_scaled_int(val, 18, 6)}"


def render_wsteth_pools_snapshot_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic, zero-float Markdown summary of a verified snapshot report."""
    if not verify_wsteth_pools_snapshot_report(report):
        raise ValueError("refusing to render unverified wstETH pools snapshot report")

    prov = report["provenance"]
    summary = report["summary"]
    ek_pool = report["ekubo_eth_wsteth_pool"]
    v4_pools = report["univ4_wsteth_reth_pools"]
    bm_summary = summary["univ4_bitmap_summary"]

    lines: list[str] = [
        "# Ethereum Mainnet `wstETH` Two-Hop Multi-Tick Pool Snapshot",
        "",
        (
            "> Observation-only read-only snapshot (`shadow_only=true`, "
            "`execution_eligible=false`, `release_permitted=false`, "
            "`promotion_evaluated=false`, `counts_toward_direct_5bps_gate=false`)."
        ),
        "",
        "## 1. Provenance & Block Binding",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        f"| Chain ID | `{prov['chain_id']}` |",
        f"| RPC Endpoint (Redacted) | `{prov['rpc_url_redacted']}` |",
        f"| Pinned Block | `{prov['block_number']:,}` (`{prov['block_hash']}`) |",
        f"| Parent Hash | `{prov['parent_hash']}` |",
        f"| Block Timestamp | `{prov['block_timestamp']}` |",
        (
            f"| Base Fee per Gas | `{_fmt_wei_gwei(prov['base_fee_per_gas_wei'])} gwei` "
            f"(`{prov['base_fee_per_gas_wei']}` wei) |"
        ),
        (
            f"| rETH Exchange Rate | `{_fmt_wei_eth(prov['exchange_rate_wad'])} ETH/rETH` "
            f"(`{prov['exchange_rate_wad']}` WAD) |"
        ),
        (
            f"| Discovery Params | `words_per_pool={prov['words_per_pool']}`, "
            f"`max_ticks_per_pool={report['max_ticks_per_pool']}`, "
            f"`ekubo_steps={prov['ekubo_steps']}` |"
        ),
        (
            f"| RPC Calls / Cost | `{prov['requests_used']}` / `{prov['max_requests']}` "
            f"(`{prov['rpc_cost_usd_micros']}` USD micros) |"
        ),
        f"| Evidence Digest SHA-256 | `{prov['evidence_digest_sha256']}` |",
        "",
        "## 2. Pool States & Discovered Multi-Tick Depth",
        "",
        (
            "| Leg | Venue | Pool ID | Usable | Tick Spacing | Active Tick | "
            "Active Liquidity | Ticks Discovered / Fetched |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
        (
            f"| Leg 1 (Ekubo ETH/wstETH) | `{ek_pool['venue']}` | `{ek_pool['pool_id'][:18]}...` | "
            f"`{ek_pool['usable']}` | `{ek_pool['tick_spacing']}` | `{ek_pool['tick']}` | "
            f"`{ek_pool['liquidity']}` | "
            f"`{summary['ekubo_initialized_ticks_found']} init / "
            f"{summary['ekubo_ticks_probed']} probed` |"
        ),
    ]

    for pool in v4_pools:
        pid = str(pool["pool_id"])
        bm = bm_summary[pid]
        lines.append(
            f"| Leg 2 (UniV4 wstETH/rETH) | `{pool['venue']}` | `{pid[:18]}...` | "
            f"`{pool['usable']}` | `{pool['tick_spacing']}` | `{pool['tick']}` | "
            f"`{pool['liquidity']}` | "
            f"`{bm['total_initialized_ticks_in_window']} found / {bm['ticks_fetched']} fetched "
            f"({bm['words_scanned']} words)` |"
        )

    lines.extend(
        [
            "",
            "## 3. Sample Multi-Tick Two-Hop Quote Ladder (`ETH -> wstETH -> rETH`)",
            "",
            (
                "| rETH Size | Status | Selected UniV4 Pool | ETH In | wstETH Intermediate | "
                "Gross Spread | Gross Spread (bps) | Ticks Crossed (L1+L2) |"
            ),
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for row in summary["sample_quote_ladder"]:
        size_eth = _fmt_wei_eth(row["reth_out_wei"])
        if row["status"] == "quoted":
            lines.append(
                f"| `{size_eth} rETH` | `quoted` | `{row['selected_v4_venue']}` | "
                f"`{_fmt_wei_eth(row['eth_in_wei'])} ETH` | "
                f"`{_fmt_wei_eth(row['wsteth_intermediate_wei'])} wstETH` | "
                f"`{_fmt_signed_wei_eth(row['gross_spread_wei'])} ETH` | "
                f"`{row['gross_spread_bps']}` | "
                f"`{row['total_ticks_crossed']} "
                f"({row['leg1_ticks_crossed']}+{row['leg2_ticks_crossed']})` |"
            )
        else:
            lines.append(
                f"| `{size_eth} rETH` | `{row['status']}` | `-` | `-` | `-` | `-` | `-` | `0` |"
            )

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _nonneg_int_arg(text: str) -> int:
    if not text or not text.isdigit() or not text.isascii():
        raise argparse.ArgumentTypeError(f"expected non-negative base-10 integer, got {text!r}")
    return int(text, 10)


def _pos_int_arg(text: str) -> int:
    value = _nonneg_int_arg(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected positive base-10 integer, got {text!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Bounded read-only Ethereum Mainnet Multicall3 wstETH two-hop multi-tick pool "
            "snapshot probe (oasis.reth-wsteth-pools-snapshot.v1)."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--rpc-url",
        default=DEFAULT_RPC_URL,
        help=f"Plain HTTPS Mainnet JSON-RPC URL (default {DEFAULT_RPC_URL}).",
    )
    parser.add_argument(
        "--block",
        default="latest",
        help="Target block tag ('latest' or positive decimal block number, default 'latest').",
    )
    parser.add_argument(
        "--ledger-path",
        type=Path,
        required=True,
        help="Original SQLite RpcBudget ledger path (reserved before I/O, never refunded).",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON report (refuses overwrite & symlinks).",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown report.",
    )
    parser.add_argument(
        "--words-per-pool",
        type=_pos_int_arg,
        default=DEFAULT_WORDS_PER_POOL,
        help=(
            f"Contiguous downward tickBitmap words per UniV4 wstETH/rETH pool "
            f"({MIN_WORDS_PER_POOL}..{MAX_WORDS_PER_POOL}, default {DEFAULT_WORDS_PER_POOL})."
        ),
    )
    parser.add_argument(
        "--max-ticks-per-pool",
        type=_pos_int_arg,
        default=DEFAULT_MAX_TICKS_PER_POOL,
        help=(
            f"Maximum discovered initialized ticks fetched per UniV4 pool "
            f"({MIN_MAX_TICKS_PER_POOL}..{MAX_MAX_TICKS_PER_POOL}, "
            f"default {DEFAULT_MAX_TICKS_PER_POOL})."
        ),
    )
    parser.add_argument(
        "--ekubo-steps",
        type=_pos_int_arg,
        default=DEFAULT_EKUBO_STEPS,
        help=(
            f"Adjacent downward Ekubo ETH/wstETH tick steps fetched via multi-slot sload "
            f"({MIN_EKUBO_STEPS}..{MAX_EKUBO_STEPS}, default {DEFAULT_EKUBO_STEPS})."
        ),
    )
    parser.add_argument(
        "--max-requests",
        type=_pos_int_arg,
        default=DEFAULT_MAX_REQUESTS,
        help=(
            f"Cumulative RPC request budget cap ({MIN_MAX_REQUESTS}..{MAX_MAX_REQUESTS}, "
            f"default {DEFAULT_MAX_REQUESTS})."
        ),
    )
    parser.add_argument(
        "--min-interval-ms",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_INTERVAL_MS,
        help=(
            f"Minimum integer millisecond interval between RPC calls "
            f"(0..{MAX_MIN_INTERVAL_MS}, default {DEFAULT_MIN_INTERVAL_MS})."
        ),
    )
    parser.add_argument(
        "--http-timeout-s",
        type=_pos_int_arg,
        default=DEFAULT_HTTP_TIMEOUT_S,
        help=(
            f"HTTP request timeout in seconds ({MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}, "
            f"default {DEFAULT_HTTP_TIMEOUT_S})."
        ),
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] = _sleep_ms,
) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        _preflight_exclusive_output(args.output_json, "--output-json")
        out_resolved = args.output_json.resolve(strict=False)
        ledger_resolved = args.ledger_path.resolve(strict=False)
        if ledger_resolved == out_resolved:
            raise ValueError("--ledger-path must differ from --output-json")
        if args.output_md is not None:
            md_resolved = args.output_md.resolve(strict=False)
            if md_resolved in (out_resolved, ledger_resolved):
                raise ValueError("--output-md must differ from --output-json and --ledger-path")
            _preflight_exclusive_output(args.output_md, "--output-md")

        report = probe_wsteth_pools_snapshot(
            ledger_path=args.ledger_path,
            rpc_url=args.rpc_url,
            block=args.block,
            words_per_pool=args.words_per_pool,
            max_ticks_per_pool=args.max_ticks_per_pool,
            ekubo_steps=args.ekubo_steps,
            max_requests=args.max_requests,
            min_interval_ms=args.min_interval_ms,
            http_timeout_s=args.http_timeout_s,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
        )
        markdown_text = (
            render_wsteth_pools_snapshot_markdown(report) if args.output_md is not None else None
        )
        write_exclusive_canonical_json(args.output_json, report)
        if args.output_md is not None and markdown_text is not None:
            write_exclusive_markdown(args.output_md, markdown_text)
    except WstethPoolsProbeFault as exc:
        print(
            f"wsteth pools probe fault ({exc.stage}/{exc.error_type}): {exc.detail}",
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError, TypeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    prov = report["provenance"]
    summary = report["summary"]
    print(
        canonical_json(
            {
                "schema": report["schema"],
                "output_json": str(args.output_json),
                "output_md": None if args.output_md is None else str(args.output_md),
                "block_number": report["block_number"],
                "block_hash": report["block_hash"],
                "requests_used": prov["requests_used"],
                "rpc_cost_usd_micros": prov["rpc_cost_usd_micros"],
                "ekubo_ticks_probed": summary["ekubo_ticks_probed"],
                "ekubo_initialized_ticks_found": summary["ekubo_initialized_ticks_found"],
                "total_univ4_initialized_ticks_discovered": summary[
                    "total_univ4_initialized_ticks_discovered"
                ],
                "total_univ4_ticks_fetched": summary["total_univ4_ticks_fetched"],
                "sample_ladder_quoted_count": summary["sample_ladder_quoted_count"],
                "max_sample_quoted_reth_wei": summary["max_sample_quoted_reth_wei"],
                "report_sha256": report["report_sha256"],
                "shadow_only": report["shadow_only"],
                **_authority_flags(),
            }
        ).decode("utf-8")
    )
    return 0


__all__ = [
    "CHAIN_ID",
    "DEFAULT_EKUBO_STEPS",
    "DEFAULT_HTTP_TIMEOUT_S",
    "DEFAULT_MAX_REQUESTS",
    "DEFAULT_MAX_TICKS_PER_POOL",
    "DEFAULT_MIN_INTERVAL_MS",
    "DEFAULT_RPC_URL",
    "DEFAULT_WORDS_PER_POOL",
    "MAX_EKUBO_STEPS",
    "MAX_MAX_TICKS_PER_POOL",
    "MAX_WORDS_PER_POOL",
    "MIN_EKUBO_STEPS",
    "MIN_MAX_TICKS_PER_POOL",
    "MIN_WORDS_PER_POOL",
    "MULTICALL3",
    "REQUIRED_REQUESTS",
    "SAMPLE_QUOTE_SIZES_RETH_WEI",
    "SNAPSHOT_SCHEMA",
    "SOURCE_ALIAS",
    "UNIV4_WSTETH_POOLS",
    "MalformedResponse",
    "WstethPoolsProbeFault",
    "build_parser",
    "build_pass1_subcalls",
    "decode_aggregate3_raw",
    "decode_block_header",
    "encode_aggregate3",
    "main",
    "make_http_post",
    "parse_block_tag",
    "probe_wsteth_pools_snapshot",
    "redact_rpc_url",
    "render_wsteth_pools_snapshot_markdown",
    "strict_json_loads",
    "validate_rpc_url",
    "verify_wsteth_pools_snapshot_report",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]


if __name__ == "__main__":
    raise SystemExit(main())
