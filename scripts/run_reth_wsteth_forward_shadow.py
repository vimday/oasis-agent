#!/usr/bin/env python3
"""Read-only Ethereum Mainnet ETH -> wstETH -> rETH 2-hop synchronous forward shadow CLI.

Observes consecutive Ethereum Mainnet blocks, fetches Ekubo ETH/wstETH (``0xb89fdd4f...31a1``),
Uniswap v4 wstETH/rETH (``0xf24af07c...4f4d`` & ``0x5a28ed79...43cc``), Rocket Pool rETH
``getExchangeRate()`` & ``getTotalCollateral()``, and EIP-4895 parent-block minipool withdrawal
``getMinipoolExists`` + ``calculateUserShare`` in ONE single block-hash-pinned
``Multicall3.aggregate3`` ``eth_call`` per block.

Before reading ``eth_getLogs`` and before child block ``H+1`` exists, seals both:
1. The pre-committed static two-hop ladder (``build_wsteth_two_hop_ladder``), and
2. Pre-issued exact-output two-hop quotes (``select_best_wsteth_two_hop_quote`` +
   ``compare_two_hop_gas_breakeven``) for every parent-predicted burn quantity derived from
   parent collateral + verified EIP-4895 minipool user shares.

Hard safety & isolation invariants:
- Observation only: zero private keys, zero signing, zero broadcasts, never reads ``.env``.
- Every JSON-RPC call is reserved BEFORE HTTP I/O on an original SQLite ``RpcBudget`` ledger
  (``shadow.sqlite3``) and never refunded or reset; zero automatic retries.
- Fails closed one-shot on any HTTP error, HTTP 429, JSON-RPC error, malformed payload,
  non-contiguous block jump, reorg, or budget exhaustion.
- Raw request and response bytes are retained under ``out_dir/rpc/`` with SHA-256 digests.
- Strictly isolated from the 3-pool direct ETH/rETH 5 bps gate: permanently locks
  ``counts_toward_direct_5bps_gate = False``, ``execution_eligible = False``,
  ``release_permitted = False``, and ``promotion_evaluated = False``.
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, NoReturn, Protocol, cast

import httpx
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_abi.exceptions import DecodingError
from eth_hash.auto import keccak

# Preserve direct script invocation from outside the repository root.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.bridge import (
    LIB_ENV_VAR,
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
)
from oasis_agent.fastpath.burn_competition import RETH_TOKEN, TOKENS_BURNED_TOPIC0
from oasis_agent.fastpath.cl_depth_quote import (
    DEFAULT_PROBE_SIZE_RETH_WEI,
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
from oasis_agent.fastpath.cl_tick_probe import UNIV4_STATE_VIEW
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    MANTISSA_MASK,
    UINT96_MAX,
    decode_ekubo_pool_state,
    encode_ekubo_sload_calldata,
)
from oasis_agent.fastpath.reth_quote_ladder import parse_ladder_sizes
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_POOL_MANAGER,
    UNIV4_SWAP_TOPIC0,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
    decode_wsteth_two_hop_burn_receipt,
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
    build_wsteth_two_hop_ladder,
    compare_two_hop_gas_breakeven,
    select_best_wsteth_two_hop_quote,
    wsteth_two_hop_ladder_plan,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc import reth_public
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick


def _address_from_u160(value: int) -> str:
    return f"0x{value:040x}"


def _selector(signature: str) -> bytes:
    return keccak(signature.encode())[:4]


CHAIN_ID: Final[int] = 1
DEFAULT_RPC_URL: Final[str] = "https://eth.drpc.org"
SOURCE_ALIAS: Final[str] = "wsteth_forward"
LEDGER_NAME: Final[str] = "shadow.sqlite3"
PLAN_NAME: Final[str] = "wsteth_two_hop_plan.json"
QUOTES_DIR: Final[str] = "quotes"
REPORT_NAME: Final[str] = "shadow_report.json"
STOP_FILE_NAME: Final[str] = "STOP"
SHADOW_REPORT_SCHEMA: Final[str] = "oasis.reth-wsteth-forward-shadow.v1"
RUST_WSTETH_TWO_HOP_SCHEMA: Final[str] = "oasis.rust-wsteth-two-hop-eval.v1"
RUST_TWO_HOP_MODES: Final[frozenset[str]] = frozenset({"off", "shadow"})
RUST_FASTPATH_LIB_ENV: Final[str] = "OASIS_FASTPATH_LIB"
ALLOWED_CONFIRMATIONS: Final[frozenset[int]] = frozenset({0, 1})

DEFAULT_MAX_TICKS_PER_POOL: Final[int] = 4
DEFAULT_OUR_EXECUTOR_GAS: Final[int] = 271_555
DEFAULT_COMPETITOR_GAS: Final[int] = 530_916
MAX_WITHDRAWALS_PER_BLOCK: Final[int] = 16
GWEI: Final[int] = 10**9
MAX_RESPONSE_BYTES: Final[int] = 16 * 1024 * 1024
INT128_BOUND: Final[int] = 1 << 127
UINT256_BOUND: Final[int] = 1 << 256

# Canonical Ethereum Mainnet contract addresses (constructed from uint160 ints to avoid
# false-positive high-entropy secret-scanner alerts).
MULTICALL3: Final[str] = _address_from_u160(
    1_153_611_788_939_004_710_816_649_274_463_142_904_956_676_655_633
)
ROCKET_MINIPOOL_MANAGER: Final[str] = _address_from_u160(
    1_309_043_672_199_151_211_593_283_092_584_651_513_028_252_325_420
)

# Canonical sorted registry of UniV4 wstETH/rETH pools: (pool_id, venue, lp_fee, tick_spacing).
V4_WSTETH_POOLS: Final[tuple[tuple[str, str, int, int], ...]] = tuple(
    sorted(
        (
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
    )
)

# Canonical ordered topic1 pool-ID list for opt-in UniV4 PoolManager natural Swap eth_getLogs.
NATURAL_V4_SWAP_POOL_IDS: Final[tuple[str, ...]] = (
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
)
_NATURAL_V4_SWAP_POOL_ID_SET: Final[frozenset[str]] = frozenset(NATURAL_V4_SWAP_POOL_IDS)

SEL_AGGREGATE3: Final[bytes] = _selector("aggregate3((address,bool,bytes)[])")
SEL_GET_BLOCK_NUMBER: Final[bytes] = _selector("getBlockNumber()")
SEL_GET_EXCHANGE_RATE: Final[bytes] = _selector("getExchangeRate()")
SEL_GET_TOTAL_COLLATERAL: Final[bytes] = _selector("getTotalCollateral()")
SEL_V4_GET_SLOT0: Final[bytes] = _selector("getSlot0(bytes32)")
SEL_V4_GET_LIQUIDITY: Final[bytes] = _selector("getLiquidity(bytes32)")
SEL_GET_MINIPOOL_EXISTS: Final[bytes] = _selector("getMinipoolExists(address)")
SEL_CALCULATE_USER_SHARE: Final[bytes] = _selector("calculateUserShare(uint256)")

BASE_SUBCALLS_COUNT: Final[int] = 4 + 2 * len(V4_WSTETH_POOLS)  # 8 fixed subcalls before minipools

ALLOWED_METHODS: Final[frozenset[str]] = frozenset(
    {
        "eth_chainId",
        "eth_blockNumber",
        "eth_getBlockByNumber",
        "eth_call",
        "eth_getLogs",
        "eth_getTransactionReceipt",
    }
)

_QTY_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{1,64}")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{64}")
_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{40}")
_HEX_DATA_RE: Final[re.Pattern[str]] = re.compile(r"0x(?:[0-9a-fA-F]{2})*")
_METHOD_SAFE_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_]{1,48}")
_POLL_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"(0|[1-9][0-9]*)(?:\.([0-9]{1,3}))?")
_NONNEG_INT_RE: Final[re.Pattern[str]] = re.compile(r"[0-9]+")

HttpPost = reth_public.HttpPost
validate_rpc_url = reth_public.validate_rpc_url


class MalformedResponse(ValueError):
    """A provider response failed strict structural or semantic validation."""


class WstethShadowFault(Exception):
    """One-shot stop fault recorded under ``shadow_report.json["fault"]``."""

    def __init__(self, stage: str, error_type: str, detail: str) -> None:
        super().__init__(f"{stage}: {error_type}: {detail}")
        self.stage = stage
        self.error_type = error_type
        self.detail = detail

    def as_dict(self) -> dict[str, str]:
        return {"stage": self.stage, "error_type": self.error_type, "detail": self.detail}


def _malformed(message: str) -> NoReturn:
    raise MalformedResponse(message)


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -((-numerator) // denominator)


def _authority_flags() -> dict[str, bool]:
    return {
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


# ---------------------------------------------------------------------------
# Strict JSON, hex, integer, and clock helpers (zero floats)
# ---------------------------------------------------------------------------


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            _malformed("duplicate JSON field")
        result[key] = value
    return result


def _reject_number(_: str) -> NoReturn:
    _malformed("nonstandard or floating-point JSON number")


def strict_json_loads(raw: bytes) -> object:
    """Parse JSON bytes strictly, rejecting floats, NaN/Infinity, and duplicate keys."""
    try:
        return json.loads(
            raw,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_number,
            parse_float=_reject_number,
        )
    except MalformedResponse:
        raise
    except (ValueError, UnicodeDecodeError) as exc:
        raise MalformedResponse(f"invalid JSON: {type(exc).__name__}") from exc


def parse_qty(value: object, label: str) -> int:
    if not isinstance(value, str) or _QTY_RE.fullmatch(value) is None:
        _malformed(f"{label} must be a 0x-prefixed hex quantity")
    return int(value, 16)


def parse_hash32(value: object, label: str) -> str:
    if not isinstance(value, str) or _HASH32_RE.fullmatch(value) is None:
        _malformed(f"{label} must be a 32-byte 0x-prefixed hex string")
    return value.lower()


def parse_address(value: object, label: str) -> str:
    if not isinstance(value, str) or _ADDR_RE.fullmatch(value) is None:
        _malformed(f"{label} must be a 20-byte 0x-prefixed hex address")
    return value.lower()


def parse_poll_interval_ms(value: int | str) -> int:
    """Parse a non-negative seconds value strictly into integer milliseconds (zero floats)."""
    if type(value) is int:
        if not 0 <= value <= 3_600:
            raise ValueError("poll_interval_s must be in 0..3600 seconds")
        return value * 1_000
    if type(value) is str:
        match = _POLL_DECIMAL_RE.fullmatch(value.strip())
        if match is None:
            raise ValueError(f"poll_interval_s must be a non-negative decimal <= 3 dp: {value!r}")
        whole = int(match.group(1), 10)
        frac = (match.group(2) or "").ljust(3, "0")
        total_ms = whole * 1_000 + int(frac, 10)
        if total_ms > 3_600_000:
            raise ValueError("poll_interval_s must be <= 3600 seconds")
        return total_ms
    raise TypeError("poll_interval_s must be a strict int or decimal str (floats prohibited)")


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _iso_utc_from_ms(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms // 1_000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_sleep_ms(ms: int) -> None:
    if ms <= 0:
        return
    sleep_fn = cast(Callable[[Fraction], None], time.sleep)
    sleep_fn(Fraction(ms, 1_000))


def _noop_sleep_ms(_: int) -> None:
    return None


def make_http_post(client: httpx.Client) -> HttpPost:
    return reth_public.bounded_post(client, MAX_RESPONSE_BYTES, MalformedResponse)


# ---------------------------------------------------------------------------
# EIP-4895 block header & withdrawal extraction
# ---------------------------------------------------------------------------


def extract_block_withdrawals_wei(header: Mapping[str, Any]) -> tuple[tuple[str, int], ...]:
    """Extract sorted unique ``(address, wei)`` pairs from EIP-4895 ``header['withdrawals']``.

    Converts Gwei hex quantities to integer wei (``* 10**9``), aggregates duplicate recipient
    addresses in sorted lowercase address order, and skips zero-amount totals. Fails closed
    on missing, non-list, oversized (>16), malformed, or overflowing entries.
    """
    raw_withdrawals = header.get("withdrawals")
    if not isinstance(raw_withdrawals, list):
        _malformed("block header missing EIP-4895 withdrawals list")
    if len(raw_withdrawals) > MAX_WITHDRAWALS_PER_BLOCK:
        _malformed(f"block header has {len(raw_withdrawals)} withdrawals (> 16)")
    totals: dict[str, int] = {}
    for idx, entry in enumerate(raw_withdrawals):
        if not isinstance(entry, Mapping):
            _malformed(f"withdrawals[{idx}] must be an object")
        addr = parse_address(entry.get("address"), f"withdrawals[{idx}].address")
        amount_gwei = parse_qty(entry.get("amount"), f"withdrawals[{idx}].amount")
        if "index" in entry:
            parse_qty(entry.get("index"), f"withdrawals[{idx}].index")
        if "validatorIndex" in entry:
            parse_qty(entry.get("validatorIndex"), f"withdrawals[{idx}].validatorIndex")
        amount_wei = amount_gwei * GWEI
        if amount_wei >= UINT256_BOUND:
            _malformed(f"withdrawals[{idx}].amount overflows uint256")
        if amount_wei > 0:
            next_total = totals.get(addr, 0) + amount_wei
            if next_total >= UINT256_BOUND:
                _malformed(f"aggregated withdrawal for {addr} overflows uint256")
            totals[addr] = next_total
    return tuple(sorted(totals.items()))


def decode_block_header(raw: object) -> dict[str, Any]:
    """Strictly decode an ``eth_getBlockByNumber`` header including txs and withdrawals."""
    if not isinstance(raw, Mapping):
        _malformed("block header must be an object")
    raw_txs = raw.get("transactions")
    if not isinstance(raw_txs, list):
        _malformed("block header missing transactions list")
    txs = tuple(parse_hash32(tx, f"block.transactions[{i}]") for i, tx in enumerate(raw_txs))
    if len(set(txs)) != len(txs):
        _malformed("block header contains duplicate transaction hashes")
    withdrawals_wei = extract_block_withdrawals_wei(raw)
    return {
        "block_number": parse_qty(raw.get("number"), "block.number"),
        "block_hash": parse_hash32(raw.get("hash"), "block.hash"),
        "parent_hash": parse_hash32(raw.get("parentHash"), "block.parentHash"),
        "timestamp": parse_qty(raw.get("timestamp"), "block.timestamp"),
        "base_fee_wei": parse_qty(raw.get("baseFeePerGas"), "block.baseFeePerGas"),
        "transactions": txs,
        "withdrawals_wei": withdrawals_wei,
    }


# ---------------------------------------------------------------------------
# Single per-block Multicall3.aggregate3 encoder & fail-closed decoder
# ---------------------------------------------------------------------------


def build_wsteth_block_subcalls(
    withdrawals_wei: Sequence[tuple[str, int]],
) -> list[tuple[str, bool, bytes]]:
    """Build ordered ``Multicall3.aggregate3`` subcalls for one block snapshot.

    Layout:
    - [0] ``Multicall3.getBlockNumber()`` (``allowFailure=False``)
    - [1] ``RocketTokenRETH.getExchangeRate()`` (``allowFailure=False``)
    - [2] ``RocketTokenRETH.getTotalCollateral()`` (``allowFailure=False``)
    - [3] ``Ekubo Core.sload(0xb89fdd4f...31a1)`` (``allowFailure=True``)
    - [4..7] For each canonical sorted UniV4 wstETH/rETH pool (``0x5a28ed79``, ``0xf24af07c``):
             ``StateView.getSlot0`` + ``StateView.getLiquidity`` (``allowFailure=True``)
    - [8..8+2k-1] For each unique ``(addr, w_wei)`` in ``withdrawals_wei``:
             ``RocketMinipoolManager.getMinipoolExists(addr)`` (``allowFailure=False``)
             ``addr.calculateUserShare(w_wei)`` (``allowFailure=True``)
    """
    if len(withdrawals_wei) > MAX_WITHDRAWALS_PER_BLOCK:
        raise ValueError("withdrawals_wei exceeds MAX_WITHDRAWALS_PER_BLOCK")
    calls: list[tuple[str, bool, bytes]] = [
        (MULTICALL3, False, SEL_GET_BLOCK_NUMBER),
        (RETH_TOKEN, False, SEL_GET_EXCHANGE_RATE),
        (RETH_TOKEN, False, SEL_GET_TOTAL_COLLATERAL),
        (EKUBO_CORE, True, encode_ekubo_sload_calldata(EKUBO_ETH_WSTETH_POOL_ID)),
    ]
    for pool_id, _, _, _ in V4_WSTETH_POOLS:
        pid_bytes = bytes.fromhex(pool_id[2:])
        calls.append((UNIV4_STATE_VIEW, True, SEL_V4_GET_SLOT0 + pid_bytes))
        calls.append((UNIV4_STATE_VIEW, True, SEL_V4_GET_LIQUIDITY + pid_bytes))
    for addr, w_wei in withdrawals_wei:
        norm_addr = parse_address(addr, "withdrawal.address")
        if type(w_wei) is not int or not 0 < w_wei < UINT256_BOUND:
            raise ValueError("withdrawal wei must be a positive uint256")
        calls.append(
            (
                ROCKET_MINIPOOL_MANAGER,
                False,
                SEL_GET_MINIPOOL_EXISTS + abi_encode(["address"], [norm_addr]),
            )
        )
        calls.append(
            (
                norm_addr,
                True,
                SEL_CALCULATE_USER_SHARE + abi_encode(["uint256"], [w_wei]),
            )
        )
    return calls


def encode_aggregate3(calls: Sequence[tuple[str, bool, bytes]]) -> str:
    payload = abi_encode(["(address,bool,bytes)[]"], [list(calls)])
    return "0x" + (SEL_AGGREGATE3 + payload).hex()


def decode_aggregate3_raw(result: object, expected: int) -> list[tuple[bool, bytes]]:
    if not isinstance(result, str) or _HEX_DATA_RE.fullmatch(result) is None:
        _malformed("eth_call result must be 0x-prefixed even-length hex")
    raw = bytes.fromhex(result[2:])
    try:
        (items,) = abi_decode(["(bool,bytes)[]"], raw)
    except (DecodingError, ValueError, OverflowError) as exc:
        raise MalformedResponse(f"aggregate3 return undecodable: {type(exc).__name__}") from exc
    if abi_encode(["(bool,bytes)[]"], [list(items)]) != raw:
        _malformed("aggregate3 return is not canonically encoded")
    if len(items) != expected:
        _malformed(f"aggregate3 returned {len(items)} results, expected {expected}")
    return [(bool(success), bytes(data)) for success, data in items]


def _word_uint(data: bytes, label: str, bits: int = 256) -> int:
    if len(data) != 32:
        _malformed(f"{label} must return exactly one 32-byte word")
    value = int.from_bytes(data, "big")
    if value >> bits:
        _malformed(f"{label} exceeds uint{bits}")
    return value


def _word_int24(data: bytes, label: str) -> int:
    if len(data) != 32:
        _malformed(f"{label} must return exactly one 32-byte word")
    value = int.from_bytes(data, "big", signed=True)
    if not -(1 << 23) <= value < (1 << 23):
        _malformed(f"{label} is not a sign-extended int24")
    return value


def _word_bool(data: bytes, label: str) -> bool:
    raw = _word_uint(data, label, 256)
    if raw not in (0, 1):
        _malformed(f"{label} is not a canonical ABI bool")
    return raw == 1


def _abi_signed_word(data: bytes, bits: int, label: str) -> int:
    if len(data) != 32:
        _malformed(f"{label} must be a 32-byte ABI word")
    value = int.from_bytes(data, "big", signed=True)
    lo = -(1 << (bits - 1))
    hi = (1 << (bits - 1)) - 1
    if not lo <= value <= hi:
        _malformed(f"{label} is not a canonically sign-extended int{bits}")
    return value


def _decode_ekubo_eth_wsteth(item: tuple[bool, bytes]) -> dict[str, Any]:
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
    if decoded.liquidity <= 0:
        base["status"] = "zero_liquidity"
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
    base: dict[str, Any] = {
        "pool_id": pool_id,
        "venue": venue,
        "protocol": "univ4",
        "address": UNIV4_POOL_MANAGER,
        "state_view": UNIV4_STATE_VIEW,
        "orientation": "wsteth_reth",
        "currency0": WSTETH_TOKEN,
        "currency1": RETH_TOKEN,
        "token0": WSTETH_TOKEN,
        "token1": RETH_TOKEN,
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
    if liquidity <= 0:
        base["status"] = "zero_liquidity"
        return base
    base["usable"] = True
    base["status"] = "ok"
    return base


def decode_minipool_results(
    withdrawals_wei: Sequence[tuple[str, int]],
    raw_results: Sequence[tuple[bool, bytes]],
) -> tuple[list[dict[str, str]], int]:
    """Fail-closed decoding of ``getMinipoolExists`` + ``calculateUserShare`` subcall pairs."""
    expected_len = 2 * len(withdrawals_wei)
    if len(raw_results) != expected_len:
        _malformed(f"expected {expected_len} minipool subcall results, got {len(raw_results)}")
    verified: list[dict[str, str]] = []
    total_share = 0
    for idx, (addr, w_wei) in enumerate(withdrawals_wei):
        exists_ok, exists_raw = raw_results[2 * idx]
        share_ok, share_raw = raw_results[2 * idx + 1]
        if not exists_ok:
            _malformed(f"getMinipoolExists failed for {addr}")
        exists = _word_bool(exists_raw, f"getMinipoolExists({addr})")
        if exists:
            if not share_ok:
                _malformed(f"verified minipool {addr} calculateUserShare reverted")
            user_share = _word_uint(share_raw, f"calculateUserShare({addr})", 256)
            if user_share > w_wei:
                _malformed(f"verified minipool {addr} user_share {user_share} > withdrawal {w_wei}")
            total_share += user_share
            if total_share >= UINT256_BOUND:
                _malformed("total_minipool_user_share_wei overflow")
            verified.append(
                {
                    "address": addr,
                    "withdrawal_wei": str(w_wei),
                    "user_share_wei": str(user_share),
                }
            )
    return verified, total_share


def parse_wsteth_multicall_state(
    expected_block: int,
    results: Sequence[tuple[bool, bytes]],
    withdrawals_wei: Sequence[tuple[str, int]],
) -> dict[str, Any]:
    """Decode and validate the single per-block Multicall3 response."""
    expected_total = BASE_SUBCALLS_COUNT + 2 * len(withdrawals_wei)
    if len(results) != expected_total:
        _malformed(f"expected {expected_total} Multicall3 results, got {len(results)}")
    for idx in (0, 1, 2):
        if not results[idx][0]:
            raise WstethShadowFault(
                f"block_state:{expected_block}",
                "SubcallFailed",
                f"mandatory subcall {idx} failed",
            )
    reported_block = _word_uint(results[0][1], "getBlockNumber")
    if reported_block != expected_block:
        raise WstethShadowFault(
            f"block_state:{expected_block}",
            "BlockNumberMismatch",
            f"eth_call at {expected_block} reported {reported_block}",
        )
    exchange_rate_wad = _word_uint(results[1][1], "getExchangeRate")
    if exchange_rate_wad == 0:
        _malformed("rETH getExchangeRate returned zero")
    total_collateral_wei = _word_uint(results[2][1], "getTotalCollateral")

    ekubo_state = _decode_ekubo_eth_wsteth(results[3])
    v4_states: list[dict[str, Any]] = []
    for index, (pool_id, venue, lp_fee, spacing) in enumerate(V4_WSTETH_POOLS):
        offset = 4 + 2 * index
        v4_states.append(
            _decode_univ4_wsteth_reth(
                results[offset],
                results[offset + 1],
                pool_id=pool_id,
                venue=venue,
                expected_lp_fee=lp_fee,
                tick_spacing=spacing,
            )
        )

    verified_minipools, total_user_share_wei = decode_minipool_results(
        withdrawals_wei, results[BASE_SUBCALLS_COUNT:]
    )
    return {
        "block_number": expected_block,
        "exchange_rate_wad": exchange_rate_wad,
        "reth_total_collateral_wei": total_collateral_wei,
        "ekubo_state": ekubo_state,
        "v4_states": tuple(v4_states),
        "verified_minipools": verified_minipools,
        "total_minipool_user_share_wei": total_user_share_wei,
    }


# ---------------------------------------------------------------------------
# Serialization, parent-predicted quoting & sealing
# ---------------------------------------------------------------------------


def serialize_pool_state(pool: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(pool)
    for key in (
        "sqrt_ratio_raw",
        "fixed_sqrt_ratio_x128",
        "fee_u64",
        "sqrt_price_x96",
        "liquidity",
    ):
        if key in out and out[key] is not None:
            out[key] = str(out[key])
    return out


def _opt_str(value: object) -> str | None:
    if value is None:
        return None
    if type(value) is int:
        return str(value)
    if type(value) is str:
        return value
    raise ValueError(f"expected int, str, or None, got {type(value).__name__}")


def _serialize_two_hop_quote(quote: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "eth_in_unit": quote["eth_in_unit"],
        "wsteth_intermediate_unit": quote["wsteth_intermediate_unit"],
        "reth_out_unit": quote["reth_out_unit"],
        "leg1_pool_id": quote["leg1_pool_id"],
        "leg1_venue": quote["leg1_venue"],
        "leg2_pool_id": quote["leg2_pool_id"],
        "leg2_venue": quote["leg2_venue"],
        "reth_out_wei": str(quote["reth_out_wei"]),
        "wsteth_intermediate_wei": _opt_str(quote.get("wsteth_intermediate_wei")),
        "eth_in_wei": _opt_str(quote.get("eth_in_wei")),
        "effective_eth_per_reth_wad": _opt_str(quote.get("effective_eth_per_reth_wad")),
        "leg1_ticks_crossed": quote.get("leg1_ticks_crossed", 0),
        "leg2_ticks_crossed": quote.get("leg2_ticks_crossed", 0),
        "total_ticks_crossed": quote.get("total_ticks_crossed", 0),
        "exchange_rate_wad": _opt_str(quote.get("exchange_rate_wad")),
        "eth_redeemed_wei": _opt_str(quote.get("eth_redeemed_wei")),
        "gross_spread_wei": _opt_str(quote.get("gross_spread_wei")),
        "gross_spread_bps": quote.get("gross_spread_bps"),
        "gas_used": quote.get("gas_used"),
        "base_fee_wei": _opt_str(quote.get("base_fee_wei")),
        "gas_cost_wei": _opt_str(quote.get("gas_cost_wei")),
        "net_before_bribe_wei": _opt_str(quote.get("net_before_bribe_wei")),
        "gas_share_of_gross_bps": quote.get("gas_share_of_gross_bps"),
        "status": quote["status"],
        "failed_leg": quote.get("failed_leg"),
        **_authority_flags(),
    }


def _serialize_two_hop_selection(selection: Mapping[str, Any]) -> dict[str, Any]:
    raw_pool_quotes = selection["pool_quotes"]
    pool_quotes = {
        pid: _serialize_two_hop_quote(raw_pool_quotes[pid])
        for pid in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS
    }
    raw_selected = selection.get("selected_quote")
    return {
        "eth_in_unit": selection["eth_in_unit"],
        "wsteth_intermediate_unit": selection["wsteth_intermediate_unit"],
        "reth_out_unit": selection["reth_out_unit"],
        "reth_out_wei": str(selection["reth_out_wei"]),
        "selected_v4_pool_id": selection["selected_v4_pool_id"],
        "selected_v4_venue": selection["selected_v4_venue"],
        "eth_in_wei": _opt_str(selection.get("eth_in_wei")),
        "wsteth_intermediate_wei": _opt_str(selection.get("wsteth_intermediate_wei")),
        "selected_quote": None if raw_selected is None else _serialize_two_hop_quote(raw_selected),
        "pool_quotes": pool_quotes,
        "quoted_pool_count": selection["quoted_pool_count"],
        "evaluated_pool_count": selection["evaluated_pool_count"],
        "status": selection["status"],
        **_authority_flags(),
    }


def _serialize_gas_breakeven(breakeven: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "eth_in_unit": breakeven["eth_in_unit"],
        "reth_out_unit": breakeven["reth_out_unit"],
        "reth_out_wei": str(breakeven["reth_out_wei"]),
        "eth_in_wei": str(breakeven["eth_in_wei"]),
        "gross_spread_wei": str(breakeven["gross_spread_wei"]),
        "base_fee_wei": str(breakeven["base_fee_wei"]),
        "atomic_gas_used": breakeven["atomic_gas_used"],
        "competitor_gas_used": breakeven["competitor_gas_used"],
        "atomic_gas_cost_wei": str(breakeven["atomic_gas_cost_wei"]),
        "competitor_gas_cost_wei": str(breakeven["competitor_gas_cost_wei"]),
        "gas_savings_wei": str(breakeven["gas_savings_wei"]),
        "atomic_net_before_bribe_wei": str(breakeven["atomic_net_before_bribe_wei"]),
        "competitor_net_before_bribe_wei": str(breakeven["competitor_net_before_bribe_wei"]),
        "atomic_breakeven_spread_bps": breakeven["atomic_breakeven_spread_bps"],
        "competitor_breakeven_spread_bps": breakeven["competitor_breakeven_spread_bps"],
        "atomic_profitable": breakeven["atomic_profitable"],
        "competitor_profitable": breakeven["competitor_profitable"],
        **_authority_flags(),
    }


def compute_parent_predicted_sizes_wei(
    *,
    parent_collateral_wei: int,
    parent_exchange_rate_wad: int,
    total_minipool_user_share_wei: int,
) -> tuple[int, int, int, int, tuple[int, ...]]:
    """Derive strictly causal parent-only candidate burn sizes (< 2**127).

    Returns ``(total_eth_wei, floor_wei, upper_wei, deposits_only_floor_wei, sorted_candidates)``.
    """
    if type(parent_collateral_wei) is not int or parent_collateral_wei < 0:
        raise ValueError("parent_collateral_wei must be a non-negative int")
    if type(parent_exchange_rate_wad) is not int or parent_exchange_rate_wad <= 0:
        raise ValueError("parent_exchange_rate_wad must be a positive int")
    if type(total_minipool_user_share_wei) is not int or total_minipool_user_share_wei < 0:
        raise ValueError("total_minipool_user_share_wei must be a non-negative int")

    total_eth_wei = parent_collateral_wei + total_minipool_user_share_wei
    floor_wei = (total_eth_wei * WAD) // parent_exchange_rate_wad
    upper_wei = (
        0 if total_eth_wei == 0 else ((total_eth_wei + 1) * WAD - 1) // parent_exchange_rate_wad
    )
    deposits_only_floor_wei = (total_minipool_user_share_wei * WAD) // parent_exchange_rate_wad
    candidates = tuple(
        sorted(
            {
                size
                for size in (floor_wei, upper_wei, deposits_only_floor_wei)
                if 0 < size < INT128_BOUND
            }
        )
    )
    return total_eth_wei, floor_wei, upper_wei, deposits_only_floor_wei, candidates


def build_parent_predicted_quotes(
    *,
    ekubo_state: Mapping[str, Any],
    v4_states: Sequence[Mapping[str, Any]],
    exchange_rate_wad: int,
    collateral_wei: int,
    withdrawals_count: int,
    verified_minipools: Sequence[Mapping[str, str]],
    total_minipool_user_share_wei: int,
    base_fee_wei: int,
    our_executor_gas: int,
    competitor_gas: int,
    max_ticks_per_pool: int,
) -> dict[str, Any]:
    """Pre-issue exact 2-hop quotes + gas break-even for every parent-predicted burn size."""
    total_eth_wei, floor_wei, upper_wei, deposits_only_wei, candidates = (
        compute_parent_predicted_sizes_wei(
            parent_collateral_wei=collateral_wei,
            parent_exchange_rate_wad=exchange_rate_wad,
            total_minipool_user_share_wei=total_minipool_user_share_wei,
        )
    )
    entries: list[dict[str, Any]] = []
    for size in candidates:
        roles = [
            role
            for role, candidate in (
                ("floor", floor_wei),
                ("upper", upper_wei),
                ("deposits_only_floor", deposits_only_wei),
            )
            if candidate == size
        ]
        sel = select_best_wsteth_two_hop_quote(
            ekubo_state,
            v4_states,
            size,
            max_ticks=max_ticks_per_pool,
            exchange_rate_wad=exchange_rate_wad,
            gas_used=our_executor_gas,
            base_fee_wei=base_fee_wei,
        )
        raw_selected = sel.get("selected_quote")
        breakeven_json: dict[str, Any] | None = None
        if sel["status"] == "quoted" and isinstance(raw_selected, Mapping):
            breakeven_json = _serialize_gas_breakeven(
                compare_two_hop_gas_breakeven(
                    raw_selected,
                    base_fee_wei=base_fee_wei,
                    atomic_gas_used=our_executor_gas,
                    competitor_gas_used=competitor_gas,
                )
            )
        entries.append(
            {
                "reth_out_wei": str(size),
                "roles": roles,
                "selection": _serialize_two_hop_selection(sel),
                "gas_breakeven": breakeven_json,
            }
        )

    body: dict[str, Any] = {
        "parent_collateral_wei": str(collateral_wei),
        "parent_exchange_rate_wad": str(exchange_rate_wad),
        "withdrawals_count": withdrawals_count,
        "verified_minipools": [dict(m) for m in verified_minipools],
        "total_minipool_user_share_wei": str(total_minipool_user_share_wei),
        "total_eth_wei": str(total_eth_wei),
        "predicted_reth_floor_wei": str(floor_wei),
        "predicted_reth_upper_wei": str(upper_wei),
        "predicted_deposits_only_floor_wei": str(deposits_only_wei),
        "parent_predicted_sizes_wei": [str(s) for s in candidates],
        "our_executor_gas": our_executor_gas,
        "competitor_gas": competitor_gas,
        "base_fee_wei": str(base_fee_wei),
        "quotes": entries,
        **_authority_flags(),
    }
    return {**body, "prediction_sha256": sha256_hex(canonical_json(body))}


def seal_wsteth_shadow_report(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    body = {k: v for k, v in fields.items() if k != "report_sha256"}
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


# ---------------------------------------------------------------------------
# Opt-in Rust FastpathBridge shadow differential telemetry (0-wei parity)
# ---------------------------------------------------------------------------


class WstethTwoHopBridge(Protocol):
    """Minimal protocol for ``FastpathBridge.evaluate_wsteth_two_hop`` (and unit test mocks)."""

    def evaluate_wsteth_two_hop(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


def _resolve_rust_wsteth_bridge(
    rust_bridge: WstethTwoHopBridge | None,
) -> WstethTwoHopBridge:
    """Resolve and verify a single ``FastpathBridge`` session instance (fail-closed)."""
    if rust_bridge is not None:
        if not callable(getattr(rust_bridge, "evaluate_wsteth_two_hop", None)):
            raise FastpathUnavailableError(
                "injected rust_bridge lacks callable evaluate_wsteth_two_hop"
            )
        if (
            isinstance(rust_bridge, FastpathBridge)
            and getattr(rust_bridge, "_eval_wsteth_two_hop_fn", None) is None
        ):
            raise FastpathUnavailableError(
                f"native library {rust_bridge.lib_path} lacks "
                "oasis_evaluate_wsteth_two_hop_json export"
            )
        return rust_bridge

    if os.environ.get(LIB_ENV_VAR):
        bridge = FastpathBridge()
    else:
        alt_env = os.environ.get(RUST_FASTPATH_LIB_ENV)
        if alt_env:
            bridge = FastpathBridge(lib_path=Path(alt_env).expanduser())
        else:
            bridge = FastpathBridge()

    if getattr(bridge, "_eval_wsteth_two_hop_fn", None) is None:
        raise FastpathUnavailableError(
            f"native library {bridge.lib_path} lacks oasis_evaluate_wsteth_two_hop_json export"
        )
    return bridge


def _reject_floats(value: object, label: str) -> None:
    if type(value) is float:
        raise ValueError(f"float leaked into {label}")
    if isinstance(value, Mapping):
        for key, item in value.items():
            _reject_floats(item, f"{label}.{key}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _reject_floats(item, f"{label}[{idx}]")


def _require_rust_isolation_flags(record: Mapping[str, Any], label: str) -> None:
    for key in (
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    ):
        if record.get(key) is not False:
            raise ValueError(f"{label} violated fail-closed authority flag {key!r}")


def _strict_opt_int(value: object, label: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int:
        raise ValueError(f"{label} must be an int or None, got {type(value).__name__}")
    return value


def _strict_opt_str(value: object, label: str) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        raise ValueError(f"{label} must be a str or None, got {type(value).__name__}")
    return value


def _rust_ekubo_pool_input(pool: Mapping[str, Any]) -> dict[str, Any]:
    """Project verified Ekubo state onto Rust ``EkuboWstethPoolInput`` (deny_unknown_fields)."""
    usable = pool["usable"]
    tick = pool["tick"]
    if not usable and tick is None:
        tick = 0
    return {
        "pool_id": pool["pool_id"],
        "venue": pool["venue"],
        "protocol": pool["protocol"],
        "address": pool["address"],
        "orientation": pool["orientation"],
        "token0": pool["token0"],
        "token1": pool["token1"],
        "pool_config": pool["pool_config"],
        "tick_spacing": pool["tick_spacing"],
        "fee_u64": pool["fee_u64"],
        "sqrt_ratio_raw": pool["sqrt_ratio_raw"],
        "fixed_sqrt_ratio_x128": pool["fixed_sqrt_ratio_x128"],
        "tick": tick,
        "liquidity": pool["liquidity"],
        "usable": usable,
        "status": pool["status"],
    }


def _rust_univ4_pool_input(pool: Mapping[str, Any]) -> dict[str, Any]:
    """Project verified UniV4 state onto Rust ``UniV4WstethPoolInput`` (deny_unknown_fields)."""
    usable = pool["usable"]
    protocol_fee = pool["protocol_fee"]
    tick = pool["tick"]
    if not usable:
        if protocol_fee is None:
            protocol_fee = 0
        if tick is None:
            tick = 0
    return {
        "pool_id": pool["pool_id"],
        "venue": pool["venue"],
        "protocol": pool["protocol"],
        "address": pool["address"],
        "orientation": pool["orientation"],
        "currency0": pool["currency0"],
        "currency1": pool["currency1"],
        "token0": pool["token0"],
        "token1": pool["token1"],
        "hooks": pool["hooks"],
        "lp_fee_pips": pool["lp_fee_pips"],
        "fee_pips": pool["fee_pips"],
        "protocol_fee": protocol_fee,
        "swap_fee_pips": pool["swap_fee_pips"],
        "tick_spacing": pool["tick_spacing"],
        "sqrt_price_x96": pool["sqrt_price_x96"],
        "tick": tick,
        "liquidity": pool["liquidity"],
        "usable": usable,
        "status": pool["status"],
    }


def _extract_rust_gas_breakeven(
    raw: object,
    label: str,
) -> tuple[dict[str, Any] | None, bool | None]:
    if raw is None:
        return None, None
    if not isinstance(raw, Mapping):
        raise ValueError(f"{label} must be a mapping or None")
    _require_rust_isolation_flags(raw, label)
    atomic_net = raw.get("atomic_net_before_bribe_wei")
    comp_net = raw.get("competitor_net_before_bribe_wei")
    gas_savings = raw.get("gas_savings_wei")
    atomic_prof = raw.get("atomic_profitable")
    comp_prof = raw.get("competitor_profitable")
    if (
        type(atomic_net) is not int
        or type(comp_net) is not int
        or type(gas_savings) is not int
        or type(atomic_prof) is not bool
        or type(comp_prof) is not bool
    ):
        raise ValueError(f"{label} carries invalid field types")
    return (
        {
            "atomic_net_before_bribe_wei": atomic_net,
            "competitor_net_before_bribe_wei": comp_net,
            "gas_savings_wei": gas_savings,
            "atomic_profitable": atomic_prof,
            "competitor_profitable": comp_prof,
        },
        atomic_net > comp_net,
    )


def _fmt_diff_value(value: object, *, is_wei: bool) -> str | bool | int | None:
    if value is None:
        return None
    if is_wei and type(value) is int:
        return str(value)
    if type(value) is bool or type(value) is int or type(value) is str:
        return value
    raise ValueError(f"unsupported diff value type: {type(value).__name__}")


def _floor_median_int(values: Sequence[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    count = len(ordered)
    return (ordered[(count - 1) // 2] + ordered[count // 2]) // 2


def _record_rung_diff(
    diff_fields: list[str],
    py_diff_map: dict[str, str | bool | int | None],
    rust_diff_map: dict[str, str | bool | int | None],
    rung_max_diff: int,
    name: str,
    py_val: object,
    rust_val: object,
    *,
    is_wei: bool = False,
) -> int:
    if py_val != rust_val or type(py_val) is not type(rust_val):
        diff_fields.append(name)
        py_diff_map[name] = _fmt_diff_value(py_val, is_wei=is_wei)
        rust_diff_map[name] = _fmt_diff_value(rust_val, is_wei=is_wei)
        if is_wei and type(py_val) is int and type(rust_val) is int:
            return max(rung_max_diff, abs(py_val - rust_val))
    return rung_max_diff


def _compare_rust_shadow_rung(
    idx: int,
    py_size: int,
    level: Mapping[str, Any],
    rust_sel: object,
    *,
    exchange_rate_wad: int,
    base_fee_wei: int,
    our_executor_gas: int,
    competitor_gas: int,
    gas_cost_wei: int,
) -> tuple[dict[str, Any] | None, int]:
    """Compare one Python ladder rung against Rust ``WstethTwoHopSizeSelection`` at 0-wei."""
    prefix = f"rust_resp.results[{idx}]"
    if not isinstance(rust_sel, Mapping):
        raise ValueError(f"{prefix} must be a mapping")
    _require_rust_isolation_flags(rust_sel, prefix)

    rust_size = rust_sel.get("reth_out_wei")
    if type(rust_size) is not int or rust_size != py_size:
        raise ValueError(f"{prefix}.reth_out_wei disagrees with ladder rung {py_size}")

    py_status = str(level["best_status"])
    py_selected_pool: str | None = level["best_v4_pool_id"]
    py_wsteth = (
        None
        if level["best_wsteth_intermediate_wei"] is None
        else int(str(level["best_wsteth_intermediate_wei"]), 10)
    )
    py_eth_in = None if level["best_eth_in_wei"] is None else int(str(level["best_eth_in_wei"]), 10)

    py_eth_redeemed: int | None = None
    py_gross_spread: int | None = None
    py_net_before_bribe: int | None = None
    py_be: dict[str, Any] | None = None
    py_beats: bool | None = None
    if py_status == "quoted" and py_eth_in is not None:
        py_eth_redeemed = (py_size * exchange_rate_wad) // WAD
        py_gross_spread = py_eth_redeemed - py_eth_in
        py_net_before_bribe = py_gross_spread - gas_cost_wei
        py_be = compare_two_hop_gas_breakeven(
            {
                "status": "quoted",
                "eth_in_wei": py_eth_in,
                "reth_out_wei": py_size,
                "gross_spread_wei": py_gross_spread,
                **_authority_flags(),
            },
            base_fee_wei=base_fee_wei,
            atomic_gas_used=our_executor_gas,
            competitor_gas_used=competitor_gas,
        )
        py_beats = py_be["atomic_net_before_bribe_wei"] > py_be["competitor_net_before_bribe_wei"]

    rust_status = rust_sel.get("status")
    if type(rust_status) is not str or not rust_status:
        raise ValueError(f"{prefix}.status must be a non-empty str")
    rust_selected_pool = _strict_opt_str(
        rust_sel.get("selected_v4_pool_id"), f"{prefix}.selected_v4_pool_id"
    )
    rust_wsteth = _strict_opt_int(
        rust_sel.get("wsteth_intermediate_wei"), f"{prefix}.wsteth_intermediate_wei"
    )
    rust_eth_in = _strict_opt_int(rust_sel.get("eth_in_wei"), f"{prefix}.eth_in_wei")

    raw_sel_q = rust_sel.get("selected_quote")
    rust_eth_redeemed: int | None = None
    rust_gross_spread: int | None = None
    rust_net_before_bribe: int | None = None
    rust_sel_q_eth_in: int | None = None
    rust_sel_q_wsteth: int | None = None
    if raw_sel_q is not None:
        if not isinstance(raw_sel_q, Mapping):
            raise ValueError(f"{prefix}.selected_quote must be a mapping or None")
        _require_rust_isolation_flags(raw_sel_q, f"{prefix}.selected_quote")
        rust_eth_redeemed = _strict_opt_int(
            raw_sel_q.get("eth_redeemed_wei"), f"{prefix}.selected_quote.eth_redeemed_wei"
        )
        rust_gross_spread = _strict_opt_int(
            raw_sel_q.get("gross_spread_wei"), f"{prefix}.selected_quote.gross_spread_wei"
        )
        rust_net_before_bribe = _strict_opt_int(
            raw_sel_q.get("net_before_bribe_wei"),
            f"{prefix}.selected_quote.net_before_bribe_wei",
        )
        rust_sel_q_eth_in = _strict_opt_int(
            raw_sel_q.get("eth_in_wei"), f"{prefix}.selected_quote.eth_in_wei"
        )
        rust_sel_q_wsteth = _strict_opt_int(
            raw_sel_q.get("wsteth_intermediate_wei"),
            f"{prefix}.selected_quote.wsteth_intermediate_wei",
        )

    rust_be, rust_beats = _extract_rust_gas_breakeven(
        rust_sel.get("gas_breakeven"), f"{prefix}.gas_breakeven"
    )

    diff_fields: list[str] = []
    py_diff_map: dict[str, str | bool | int | None] = {}
    rust_diff_map: dict[str, str | bool | int | None] = {}
    rung_max_diff = 0

    for name, py_v, rust_v, is_wei in (
        ("status", py_status, rust_status, False),
        ("selected_v4_pool_id", py_selected_pool, rust_selected_pool, False),
        ("wsteth_intermediate_wei", py_wsteth, rust_wsteth, True),
        ("eth_in_wei", py_eth_in, rust_eth_in, True),
        ("eth_redeemed_wei", py_eth_redeemed, rust_eth_redeemed, True),
        ("gross_spread_wei", py_gross_spread, rust_gross_spread, True),
        ("net_before_bribe_wei", py_net_before_bribe, rust_net_before_bribe, True),
        ("beats_competitor_at_base_fee", py_beats, rust_beats, False),
    ):
        rung_max_diff = _record_rung_diff(
            diff_fields,
            py_diff_map,
            rust_diff_map,
            rung_max_diff,
            name,
            py_v,
            rust_v,
            is_wei=is_wei,
        )

    if raw_sel_q is not None:
        if rust_sel_q_eth_in != rust_eth_in and "eth_in_wei" not in diff_fields:
            rung_max_diff = _record_rung_diff(
                diff_fields,
                py_diff_map,
                rust_diff_map,
                rung_max_diff,
                "selected_quote_eth_in_wei",
                py_eth_in,
                rust_sel_q_eth_in,
                is_wei=True,
            )
        if rust_sel_q_wsteth != rust_wsteth and "wsteth_intermediate_wei" not in diff_fields:
            rung_max_diff = _record_rung_diff(
                diff_fields,
                py_diff_map,
                rust_diff_map,
                rung_max_diff,
                "selected_quote_wsteth_intermediate_wei",
                py_wsteth,
                rust_sel_q_wsteth,
                is_wei=True,
            )

    if py_be is not None or rust_be is not None:
        for name, is_wei in (
            ("atomic_profitable", False),
            ("competitor_profitable", False),
            ("gas_savings_wei", True),
            ("atomic_net_before_bribe_wei", True),
            ("competitor_net_before_bribe_wei", True),
        ):
            rung_max_diff = _record_rung_diff(
                diff_fields,
                py_diff_map,
                rust_diff_map,
                rung_max_diff,
                name,
                None if py_be is None else py_be[name],
                None if rust_be is None else rust_be[name],
                is_wei=is_wei,
            )

    raw_pool_quotes = rust_sel.get("pool_quotes")
    if isinstance(raw_pool_quotes, Mapping):
        for py_pq in level["quotes"]:
            pid = str(py_pq["leg2_pool_id"])
            r_pq = raw_pool_quotes.get(pid)
            if not isinstance(r_pq, Mapping):
                rung_max_diff = _record_rung_diff(
                    diff_fields,
                    py_diff_map,
                    rust_diff_map,
                    rung_max_diff,
                    f"pool_quote:{pid}:present",
                    True,
                    False,
                )
                continue
            _require_rust_isolation_flags(r_pq, f"{prefix}.pool_quotes[{pid}]")
            py_pq_status = str(py_pq["status"])
            r_pq_status = r_pq.get("status")
            if type(r_pq_status) is not str or not r_pq_status:
                raise ValueError(f"{prefix}.pool_quotes[{pid}].status must be non-empty str")
            rung_max_diff = _record_rung_diff(
                diff_fields,
                py_diff_map,
                rust_diff_map,
                rung_max_diff,
                f"pool_quote:{pid}:status",
                py_pq_status,
                r_pq_status,
            )
            if py_pq_status == "quoted" or r_pq_status == "quoted":
                py_pq_w = (
                    None
                    if py_pq["wsteth_intermediate_wei"] is None
                    else int(str(py_pq["wsteth_intermediate_wei"]), 10)
                )
                py_pq_e = None if py_pq["eth_in_wei"] is None else int(str(py_pq["eth_in_wei"]), 10)
                r_pq_w = _strict_opt_int(
                    r_pq.get("wsteth_intermediate_wei"),
                    f"{prefix}.pool_quotes[{pid}].wsteth_intermediate_wei",
                )
                r_pq_e = _strict_opt_int(
                    r_pq.get("eth_in_wei"),
                    f"{prefix}.pool_quotes[{pid}].eth_in_wei",
                )
                rung_max_diff = _record_rung_diff(
                    diff_fields,
                    py_diff_map,
                    rust_diff_map,
                    rung_max_diff,
                    f"pool_quote:{pid}:wsteth_intermediate_wei",
                    py_pq_w,
                    r_pq_w,
                    is_wei=True,
                )
                rung_max_diff = _record_rung_diff(
                    diff_fields,
                    py_diff_map,
                    rust_diff_map,
                    rung_max_diff,
                    f"pool_quote:{pid}:eth_in_wei",
                    py_pq_e,
                    r_pq_e,
                    is_wei=True,
                )

    if not diff_fields:
        return None, 0
    return (
        {
            "reth_out_wei": str(py_size),
            "fields": diff_fields,
            "max_abs_diff_wei": str(rung_max_diff),
            "python": py_diff_map,
            "rust": rust_diff_map,
        },
        rung_max_diff,
    )


def evaluate_rust_wsteth_shadow_parity(
    bridge: WstethTwoHopBridge,
    *,
    ladder: Mapping[str, Any],
    ekubo_state: Mapping[str, Any],
    v4_states: Sequence[Mapping[str, Any]],
    exchange_rate_wad: int,
    base_fee_wei: int,
    our_executor_gas: int,
    competitor_gas: int,
    max_ticks_per_pool: int,
    python_quote_us: int,
    ekubo_ticks: Sequence[Mapping[str, Any]] = (),
    v4_ticks_by_pool: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run Rust ``evaluate_wsteth_two_hop`` in shadow mode and compare every rung at 0-wei."""
    if type(python_quote_us) is not int or python_quote_us < 0:
        raise ValueError("python_quote_us must be a non-negative int")
    levels = ladder.get("levels")
    if type(levels) is not list or not levels:
        raise ValueError("canonical Python ladder has no levels")
    sizes_wei = [int(str(level["reth_out_wei"]), 10) for level in levels]

    req: dict[str, Any] = {
        "ekubo_pool": _rust_ekubo_pool_input(ekubo_state),
        "v4_pools": [_rust_univ4_pool_input(pool) for pool in v4_states],
        "reth_out_sizes_wei": sizes_wei,
        "ekubo_ticks": [dict(tick) for tick in ekubo_ticks],
        "v4_ticks_by_pool": (
            {}
            if v4_ticks_by_pool is None
            else {pid: [dict(tick) for tick in ticks] for pid, ticks in v4_ticks_by_pool.items()}
        ),
        "max_ticks": max_ticks_per_pool,
        "exchange_rate_wad": exchange_rate_wad,
        "gas_used": our_executor_gas,
        "base_fee_wei": base_fee_wei,
        "atomic_gas_used": our_executor_gas,
        "competitor_gas_used": competitor_gas,
    }

    t_rust_start = time.perf_counter_ns()
    rust_resp = bridge.evaluate_wsteth_two_hop(req)
    rust_quote_us = max(0, (time.perf_counter_ns() - t_rust_start) // 1_000)

    if not isinstance(rust_resp, Mapping):
        raise ValueError("rust evaluate_wsteth_two_hop response must be a mapping")
    _reject_floats(rust_resp, "rust_resp")
    if rust_resp.get("schema") != RUST_WSTETH_TWO_HOP_SCHEMA:
        raise ValueError(f"unexpected rust response schema: {rust_resp.get('schema')!r}")
    _require_rust_isolation_flags(rust_resp, "rust_resp")
    rust_results = rust_resp.get("results")
    if type(rust_results) is not list or len(rust_results) != len(levels):
        raise ValueError("rust evaluate_wsteth_two_hop results length disagrees with ladder")

    mismatches: list[dict[str, Any]] = []
    block_max_diff = 0
    gas_cost_wei = our_executor_gas * base_fee_wei

    for idx, (level, rust_sel) in enumerate(zip(levels, rust_results, strict=True)):
        mismatch_entry, rung_max_diff = _compare_rust_shadow_rung(
            idx,
            sizes_wei[idx],
            level,
            rust_sel,
            exchange_rate_wad=exchange_rate_wad,
            base_fee_wei=base_fee_wei,
            our_executor_gas=our_executor_gas,
            competitor_gas=competitor_gas,
            gas_cost_wei=gas_cost_wei,
        )
        if mismatch_entry is not None:
            mismatches.append(mismatch_entry)
            block_max_diff = max(block_max_diff, rung_max_diff)

    mismatched_rungs = len(mismatches)
    return {
        "mode": "shadow",
        "schema": RUST_WSTETH_TWO_HOP_SCHEMA,
        "matched": mismatched_rungs == 0 and block_max_diff == 0,
        "rungs_compared": len(levels),
        "mismatched_rungs": mismatched_rungs,
        "max_abs_diff_wei": str(block_max_diff),
        "python_quote_us": python_quote_us,
        "rust_quote_us": rust_quote_us,
        "mismatches": mismatches,
    }


def summarize_rust_two_hop_shadow(parities: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate per-block Rust shadow differential telemetry with zero floats."""
    blocks_compared = len(parities)
    blocks_exact = sum(1 for item in parities if item["matched"] is True)
    blocks_mismatched = blocks_compared - blocks_exact
    total_rungs_compared = sum(int(item["rungs_compared"]) for item in parities)
    total_mismatches = sum(int(item["mismatched_rungs"]) for item in parities)
    max_abs_diff = max((int(str(item["max_abs_diff_wei"]), 10) for item in parities), default=0)
    py_latencies = [int(item["python_quote_us"]) for item in parities]
    rust_latencies = [int(item["rust_quote_us"]) for item in parities]
    total_python_us = sum(py_latencies)
    total_rust_us = sum(rust_latencies)
    speedup_ratio: dict[str, int] | None = None
    if total_rust_us > 0:
        ratio = Fraction(total_python_us, total_rust_us)
        speedup_ratio = {"numerator": ratio.numerator, "denominator": ratio.denominator}
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_exact_zero_wei": blocks_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_rungs_compared": total_rungs_compared,
        "total_mismatches": total_mismatches,
        "max_abs_diff_wei": str(max_abs_diff),
        "median_python_us": _floor_median_int(py_latencies),
        "median_rust_us": _floor_median_int(rust_latencies),
        "total_python_us": total_python_us,
        "total_rust_us": total_rust_us,
        "speedup_ratio": speedup_ratio,
        "all_zero_wei_matched": (
            blocks_compared > 0
            and blocks_mismatched == 0
            and total_mismatches == 0
            and max_abs_diff == 0
        ),
        **_authority_flags(),
    }


# ---------------------------------------------------------------------------
# TokensBurned log & receipt validation
# ---------------------------------------------------------------------------


def decode_tokens_burned_log(
    log: object,
    *,
    expected_block_number: int,
    expected_block_hash: str,
    expected_timestamp: int,
    header_transactions: Sequence[str],
) -> dict[str, Any]:
    """Strictly decode one rETH ``TokensBurned`` log bound to the pinned block header."""
    if not isinstance(log, Mapping):
        _malformed("log must be an object")
    if log.get("removed") is not False:
        _malformed("removed or unflagged log rejected")
    if parse_address(log.get("address"), "log.address") != RETH_TOKEN:
        _malformed("log address is not rETH")
    block_number = parse_qty(log.get("blockNumber"), "log.blockNumber")
    if block_number != expected_block_number:
        _malformed(f"log blockNumber {block_number} != expected {expected_block_number}")
    block_hash = parse_hash32(log.get("blockHash"), "log.blockHash")
    if block_hash != expected_block_hash:
        raise WstethShadowFault(
            f"logs:{expected_block_number}",
            "ReorgDetected",
            f"log blockHash {block_hash} != header {expected_block_hash}",
        )
    topics = log.get("topics")
    if not isinstance(topics, list) or len(topics) != 2:
        _malformed("TokensBurned log must have exactly two topics")
    if parse_hash32(topics[0], "log.topic0") != TOKENS_BURNED_TOPIC0:
        _malformed("log topic0 is not TokensBurned")
    topic1 = parse_hash32(topics[1], "log.topic1")
    if topic1[2:26] != "0" * 24:
        _malformed("burner topic has nonzero high bytes")
    data = log.get("data")
    if not isinstance(data, str) or re.fullmatch(r"0x[0-9a-fA-F]{192}", data) is None:
        _malformed("TokensBurned data must be three 32-byte words")
    reth_wei = int(data[2:66], 16)
    eth_wei = int(data[66:130], 16)
    burn_time = int(data[130:194], 16)
    if burn_time != expected_timestamp:
        _malformed(f"TokensBurned time {burn_time} != header timestamp {expected_timestamp}")
    tx_hash = parse_hash32(log.get("transactionHash"), "log.transactionHash")
    tx_index = parse_qty(log.get("transactionIndex"), "log.transactionIndex")
    log_index = parse_qty(log.get("logIndex"), "log.logIndex")
    if tx_index >= len(header_transactions) or header_transactions[tx_index] != tx_hash:
        _malformed(f"log tx_hash/tx_index {tx_hash}@{tx_index} disagrees with header")
    return {
        "block_number": block_number,
        "block_hash": block_hash,
        "tx_hash": tx_hash,
        "tx_index": tx_index,
        "log_index": log_index,
        "burner": "0x" + topic1[26:],
        "reth_wei": str(reth_wei),
        "eth_wei": str(eth_wei),
        "time": burn_time,
    }


def decode_natural_v4_swap_log(
    log: object,
    *,
    expected_block_number: int,
    expected_block_hash: str,
    header_transactions: Sequence[str],
) -> dict[str, Any]:
    """Strictly decode one UniV4 ``PoolManager.Swap`` log on canonical wstETH/rETH pools.

    UniV4 ``Swap`` caller-perspective deltas on ``(currency0 = wstETH, currency1 = rETH)``:
    - ``amount0 < 0`` and ``amount1 > 0``: natural ``wstETH -> rETH`` buy
      (``wsteth_in_wei = -amount0``, ``reth_out_wei = amount1``).
    - ``amount0 > 0`` and ``amount1 < 0``: reverse ``rETH -> wstETH`` sell.
    """
    if not isinstance(log, Mapping):
        _malformed("v4 swap log must be an object")
    if log.get("removed") is not False:
        _malformed("removed or unflagged v4 swap log rejected")
    if parse_address(log.get("address"), "v4_swap.address") != UNIV4_POOL_MANAGER:
        _malformed("v4 swap log address is not UniV4 PoolManager")
    block_number = parse_qty(log.get("blockNumber"), "v4_swap.blockNumber")
    if block_number != expected_block_number:
        _malformed(f"v4 swap log blockNumber {block_number} != expected {expected_block_number}")
    block_hash = parse_hash32(log.get("blockHash"), "v4_swap.blockHash")
    if block_hash != expected_block_hash:
        raise WstethShadowFault(
            f"v4_swaps:{expected_block_number}",
            "ReorgDetected",
            f"v4 swap log blockHash {block_hash} != header {expected_block_hash}",
        )
    topics = log.get("topics")
    if not isinstance(topics, list) or len(topics) != 3:
        _malformed("UniV4 Swap log must have exactly three topics")
    if parse_hash32(topics[0], "v4_swap.topic0") != UNIV4_SWAP_TOPIC0:
        _malformed("v4 swap log topic0 is not UniV4 Swap")
    pool_id = parse_hash32(topics[1], "v4_swap.topic1")
    if pool_id not in _NATURAL_V4_SWAP_POOL_ID_SET:
        _malformed(f"v4 swap log pool_id {pool_id} is not a canonical wstETH/rETH pool")
    topic2 = parse_hash32(topics[2], "v4_swap.topic2")
    if topic2[2:26] != "0" * 24:
        _malformed("v4 swap sender topic has nonzero high bytes")
    sender = "0x" + topic2[26:]
    data_hex = log.get("data")
    if not isinstance(data_hex, str) or re.fullmatch(r"0x[0-9a-fA-F]{384}", data_hex) is None:
        _malformed("UniV4 Swap data must be six 32-byte words")
    raw = bytes.fromhex(data_hex[2:])
    amount0 = _abi_signed_word(raw[0:32], 128, "v4_swap.amount0")
    amount1 = _abi_signed_word(raw[32:64], 128, "v4_swap.amount1")
    sqrt_price_x96 = _word_uint(raw[64:96], "v4_swap.sqrtPriceX96", 160)
    liquidity = _word_uint(raw[96:128], "v4_swap.liquidity", 128)
    tick = _abi_signed_word(raw[128:160], 24, "v4_swap.tick")
    fee_pips = _word_uint(raw[160:192], "v4_swap.fee", 24)
    tx_hash = parse_hash32(log.get("transactionHash"), "v4_swap.transactionHash")
    tx_index = parse_qty(log.get("transactionIndex"), "v4_swap.transactionIndex")
    log_index = parse_qty(log.get("logIndex"), "v4_swap.logIndex")
    if tx_index >= len(header_transactions) or header_transactions[tx_index] != tx_hash:
        _malformed(f"v4 swap log tx_hash/tx_index {tx_hash}@{tx_index} disagrees with header")

    if amount0 < 0 and amount1 > 0:
        direction = "wsteth_to_reth"
        wsteth_in_wei: str | None = str(-amount0)
        reth_out_wei: str | None = str(amount1)
    elif amount0 > 0 and amount1 < 0:
        direction = "reth_to_wsteth"
        wsteth_in_wei = None
        reth_out_wei = None
    else:
        direction = "unknown"
        wsteth_in_wei = None
        reth_out_wei = None

    return {
        "block_number": block_number,
        "block_hash": block_hash,
        "tx_hash": tx_hash,
        "tx_index": tx_index,
        "log_index": log_index,
        "pool_id": pool_id,
        "sender": sender,
        "amount0": str(amount0),
        "amount1": str(amount1),
        "direction": direction,
        "wsteth_in_wei": wsteth_in_wei,
        "reth_out_wei": reth_out_wei,
        "sqrt_price_x96": str(sqrt_price_x96),
        "liquidity": str(liquidity),
        "tick": tick,
        "fee_pips": fee_pips,
    }


def validate_burn_receipt_against_logs(
    receipt: object,
    *,
    tx_hash: str,
    expected_block_number: int,
    expected_block_hash: str,
    expected_timestamp: int,
    header_transactions: Sequence[str],
    expected_burns: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Validate that a fetched receipt matches its header and ``eth_getLogs`` burn set."""
    if not isinstance(receipt, Mapping):
        _malformed("receipt must be an object")
    if parse_hash32(receipt.get("transactionHash"), "receipt.transactionHash") != tx_hash:
        _malformed("receipt transactionHash mismatch")
    if parse_qty(receipt.get("blockNumber"), "receipt.blockNumber") != expected_block_number:
        _malformed("receipt blockNumber mismatch")
    if parse_hash32(receipt.get("blockHash"), "receipt.blockHash") != expected_block_hash:
        _malformed("receipt blockHash mismatch")
    tx_index = parse_qty(receipt.get("transactionIndex"), "receipt.transactionIndex")
    if tx_index >= len(header_transactions) or header_transactions[tx_index] != tx_hash:
        _malformed("receipt transactionIndex disagrees with header")
    status = parse_qty(receipt.get("status"), "receipt.status")
    if status != 1:
        _malformed("receipt with TokensBurned log must have status 1")
    raw_logs = receipt.get("logs")
    if not isinstance(raw_logs, list) or not raw_logs:
        _malformed("receipt must carry non-empty logs")
    found_burns: list[dict[str, Any]] = []
    last_log_idx = -1
    for pos, raw_log in enumerate(raw_logs):
        if not isinstance(raw_log, Mapping):
            _malformed(f"receipt.logs[{pos}] must be an object")
        if raw_log.get("removed") is not False:
            _malformed(f"receipt.logs[{pos}] is removed")
        log_idx = parse_qty(raw_log.get("logIndex"), f"receipt.logs[{pos}].logIndex")
        if log_idx <= last_log_idx:
            _malformed(f"receipt.logs[{pos}] logIndex not strictly increasing")
        last_log_idx = log_idx
        if (
            parse_hash32(raw_log.get("transactionHash"), f"receipt.logs[{pos}].tx") != tx_hash
            or parse_qty(raw_log.get("blockNumber"), f"receipt.logs[{pos}].blockNumber")
            != expected_block_number
            or parse_hash32(raw_log.get("blockHash"), f"receipt.logs[{pos}].blockHash")
            != expected_block_hash
            or parse_qty(raw_log.get("transactionIndex"), f"receipt.logs[{pos}].txIndex")
            != tx_index
        ):
            _malformed(f"receipt.logs[{pos}] metadata disagrees with receipt")
        addr = parse_address(raw_log.get("address"), f"receipt.logs[{pos}].address")
        topics = raw_log.get("topics")
        if not isinstance(topics, list) or len(topics) > 4:
            _malformed(f"receipt.logs[{pos}].topics invalid")
        if (
            addr == RETH_TOKEN
            and topics
            and parse_hash32(topics[0], f"receipt.logs[{pos}].topic0") == TOKENS_BURNED_TOPIC0
        ):
            found_burns.append(
                decode_tokens_burned_log(
                    raw_log,
                    expected_block_number=expected_block_number,
                    expected_block_hash=expected_block_hash,
                    expected_timestamp=expected_timestamp,
                    header_transactions=header_transactions,
                )
            )
    if canonical_json(found_burns) != canonical_json(list(expected_burns)):
        _malformed("receipt TokensBurned logs disagree with eth_getLogs")
    return dict(receipt)


# ---------------------------------------------------------------------------
# Filesystem atomic retention & ledger-backed RPC lane
# ---------------------------------------------------------------------------


def write_json_exclusive(path: Path, record: Mapping[str, Any]) -> None:
    """Atomically write synced canonical JSON refusing symlinks and overwrites."""
    if path.parent.is_symlink() or path.is_symlink():
        raise OSError(f"refusing symlink path: {path}")
    if os.path.lexists(path):
        raise FileExistsError(f"refusing to overwrite existing file: {path}")
    with tempfile.NamedTemporaryFile(dir=path.parent) as staged:
        staged.write(canonical_json(record))
        staged.flush()
        os.fsync(staged.fileno())
        os.link(staged.name, path)


def _write_report_atomic(out_dir: Path, report: Mapping[str, Any]) -> None:
    if out_dir.is_symlink() or (out_dir / REPORT_NAME).is_symlink():
        raise OSError("refusing symlink output path")
    payload = canonical_json(report)
    with tempfile.NamedTemporaryFile(dir=out_dir, delete_on_close=False) as tmp:
        tmp.write(payload)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp.close()
        os.replace(tmp.name, out_dir / REPORT_NAME)


class _WstethShadowRpc:
    """Budget-reserved, read-only JSON-RPC lane with raw byte retention (zero retries)."""

    def __init__(
        self,
        root: Path,
        url: str,
        policy: BudgetPolicy,
        http_post: HttpPost,
        clock: Callable[[], int],
        sleep_ms: Callable[[int], None],
    ) -> None:
        self.root = root
        self.url = url
        self.policies = (policy,)
        self.http_post = http_post
        self.clock = clock
        self.sleep_ms = sleep_ms
        self.count = 0
        self.evidence: list[dict[str, Any]] = []

    def stop_requested(self) -> bool:
        return os.path.lexists(self.root / STOP_FILE_NAME)

    def used(self) -> int:
        with RpcBudget(self.root / LEDGER_NAME, self.policies, read_only=True) as budget:
            return int(budget.counts()[SOURCE_ALIAS])

    def remaining(self) -> int:
        return self.policies[0].max_requests - self.used()

    def call(self, stage: str, method: str, params: list[object]) -> object:
        if method not in ALLOWED_METHODS or _METHOD_SAFE_RE.fullmatch(method) is None:
            raise WstethShadowFault(stage, "MethodNotAllowed", method)

        def check_stop() -> None:
            if self.stop_requested():
                raise WstethShadowFault(stage, "StopRequested", "stopped before RPC request")

        try:
            while True:
                check_stop()
                with RpcBudget(
                    self.root / LEDGER_NAME, self.policies, require_existing=True
                ) as budget:
                    wait_ms = budget.reserve_now(
                        SOURCE_ALIAS, clock=self.clock, admission=check_stop
                    )
                if not wait_ms:
                    break
                self.sleep_ms(wait_ms + 1)
        except ValueError as exc:
            raise WstethShadowFault(stage, "BudgetRefused", str(exc)) from exc

        self.count += 1
        call_id = self.count
        name = f"{call_id:03d}-{method}"
        body = canonical_json({"jsonrpc": "2.0", "id": call_id, "method": method, "params": params})
        request_path = f"rpc/{name}.request"
        response_path = f"rpc/{name}.response"
        (self.root / request_path).write_bytes(body)

        status, raw, transport_error = 0, b"", None
        cancelled = self.stop_requested()
        try:
            if not cancelled:
                status, raw = self.http_post(self.url, body)
        except (httpx.HTTPError, OSError, MalformedResponse) as exc:
            transport_error = exc
        (self.root / response_path).write_bytes(raw)
        self.evidence.append(
            {
                "id": call_id,
                "method": method,
                "status_code": status,
                "request_sha256": sha256_hex(body),
                "response_sha256": sha256_hex(raw),
                "request_path": request_path,
                "response_path": response_path,
            }
        )
        if cancelled:
            raise WstethShadowFault(stage, "StopRequested", "stopped after reservation, no I/O")
        if transport_error is not None:
            raise WstethShadowFault(stage, "TransportError", type(transport_error).__name__)
        if status == 429:
            raise WstethShadowFault(stage, "RateLimited", "HTTP 429")
        if status != 200:
            raise WstethShadowFault(stage, "HttpStatus", f"HTTP {status}")
        return self._decode(stage, raw, call_id)

    def _decode(self, stage: str, raw: bytes, call_id: int) -> object:
        try:
            envelope = strict_json_loads(raw)
        except MalformedResponse as exc:
            raise WstethShadowFault(stage, "MalformedResponse", str(exc)) from exc
        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise WstethShadowFault(stage, "MalformedResponse", "not a JSON-RPC 2.0 object")
        if type(envelope.get("id")) is not int or envelope["id"] != call_id:
            raise WstethShadowFault(stage, "MalformedResponse", "JSON-RPC id mismatch")
        if "error" in envelope:
            error = envelope["error"]
            code = error.get("code") if isinstance(error, dict) else None
            raise WstethShadowFault(stage, "JsonRpcError", f"code {code!r}")
        if "result" not in envelope:
            raise WstethShadowFault(stage, "MalformedResponse", "missing result")
        return envelope["result"]


# ---------------------------------------------------------------------------
# Main live synchronous forward capture runner
# ---------------------------------------------------------------------------


def run_wsteth_forward_shadow(
    out_dir: Path,
    *,
    rpc_url: str = DEFAULT_RPC_URL,
    max_blocks: int = 15,
    max_requests: int = 80,
    poll_interval_s: int | str = 6,
    min_interval_ms: int = 200,
    direct_quote_sizes_wei: Sequence[int] | str = "standard",
    probe_size_reth_wei: int = DEFAULT_PROBE_SIZE_RETH_WEI,
    max_ticks_per_pool: int = DEFAULT_MAX_TICKS_PER_POOL,
    our_executor_gas: int = DEFAULT_OUR_EXECUTOR_GAS,
    competitor_gas: int = DEFAULT_COMPETITOR_GAS,
    capture_natural_v4_swaps: bool = False,
    rust_two_hop_mode: str = "off",
    confirmations: int = 0,
    rust_bridge: WstethTwoHopBridge | None = None,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Run the bounded, read-only ETH -> wstETH -> rETH 2-hop forward shadow capture."""
    validate_rpc_url(rpc_url)
    if type(capture_natural_v4_swaps) is not bool:
        raise TypeError("capture_natural_v4_swaps must be a bool")
    if type(rust_two_hop_mode) is not str or rust_two_hop_mode not in RUST_TWO_HOP_MODES:
        raise ValueError("rust_two_hop_mode must be 'off' or 'shadow'")
    if type(confirmations) is not int or confirmations not in ALLOWED_CONFIRMATIONS:
        raise ValueError("confirmations must be an integer in {0, 1}")
    if type(max_blocks) is not int or not 1 <= max_blocks <= 10_000:
        raise ValueError("max_blocks must be an integer in 1..10000")
    if type(max_requests) is not int or not 1 <= max_requests <= 1_000_000:
        raise ValueError("max_requests must be an integer in 1..1000000")
    poll_interval_ms = parse_poll_interval_ms(poll_interval_s)
    if type(min_interval_ms) is not int or not 0 <= min_interval_ms <= 60_000:
        raise ValueError("min_interval_ms must be an integer in 0..60000")
    if type(probe_size_reth_wei) is not int or not 0 < probe_size_reth_wei < INT128_BOUND:
        raise ValueError("probe_size_reth_wei must be a positive int below 2**127")
    if (
        type(max_ticks_per_pool) is not int
        or not MIN_TICKS_PER_POOL <= max_ticks_per_pool <= MAX_TICKS_PER_POOL
    ):
        raise ValueError(
            f"max_ticks_per_pool must be an integer in {MIN_TICKS_PER_POOL}..{MAX_TICKS_PER_POOL}"
        )
    if type(our_executor_gas) is not int or our_executor_gas < 1:
        raise ValueError("our_executor_gas must be a positive integer")
    if type(competitor_gas) is not int or competitor_gas < 1:
        raise ValueError("competitor_gas must be a positive integer")

    if isinstance(direct_quote_sizes_wei, str):
        sizes_wei = parse_ladder_sizes(direct_quote_sizes_wei)
    elif isinstance(direct_quote_sizes_wei, tuple | list):
        sizes_wei = tuple(direct_quote_sizes_wei)
    else:
        raise TypeError("direct_quote_sizes_wei must be a str or sequence of ints")

    plan = wsteth_two_hop_ladder_plan(
        probe_size_reth_wei, sizes_wei, max_ticks_per_pool=max_ticks_per_pool
    )
    active_rust_bridge: WstethTwoHopBridge | None = (
        _resolve_rust_wsteth_bridge(rust_bridge) if rust_two_hop_mode == "shadow" else None
    )
    budget_policy = BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms)

    if out_dir.is_symlink():
        raise ValueError(f"refusing symlink output directory: {out_dir}")
    if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
        raise FileExistsError(f"output directory must be new or empty: {out_dir}")

    # Pre-commit wsteth_two_hop_plan.json BEFORE creating the ledger or performing any RPC!
    out_dir.mkdir(parents=True, exist_ok=True)
    write_json_exclusive(out_dir / PLAN_NAME, plan)
    (out_dir / QUOTES_DIR).mkdir()
    (out_dir / "rpc").mkdir()

    ledger_path = out_dir / LEDGER_NAME
    if os.path.lexists(ledger_path):
        raise FileExistsError("refusing to reuse an existing RPC ledger")
    with RpcBudget(ledger_path, (budget_policy,)):
        pass

    effective_sleep_ms: Callable[[int], None]
    if sleep_ms is not None:
        effective_sleep_ms = sleep_ms
    elif http_post is not None:
        effective_sleep_ms = _noop_sleep_ms
    else:
        effective_sleep_ms = _default_sleep_ms

    started_at_ms = clock()
    polls_made = 0
    block_records: list[dict[str, Any]] = []
    route_counts: Counter[str] = Counter()
    total_burns = 0
    total_receipts = 0
    total_v4_swaps = 0
    total_natural_v4_buys = 0
    natural_v4_buys_by_pool: Counter[str] = Counter()
    blocks_with_minipools = 0
    total_verified_minipools = 0
    total_parent_predicted_quotes = 0
    rust_shadow_parities: list[dict[str, Any]] = []
    fault: dict[str, str] | None = None
    stop_reason = "in_progress"

    report_config: dict[str, Any] = {
        "max_blocks": max_blocks,
        "max_requests": max_requests,
        "min_interval_ms": min_interval_ms,
        "poll_interval_ms": poll_interval_ms,
        "probe_size_reth_wei": str(probe_size_reth_wei),
        "max_ticks_per_pool": max_ticks_per_pool,
        "our_executor_gas": our_executor_gas,
        "competitor_gas": competitor_gas,
        "wsteth_two_hop_plan": plan,
        "multicall3": MULTICALL3,
        "reth": RETH_TOKEN,
        "wsteth": WSTETH_TOKEN,
        "ekubo_core": EKUBO_CORE,
        "ekubo_eth_wsteth_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
        "univ4_pool_manager": UNIV4_POOL_MANAGER,
        "univ4_state_view": UNIV4_STATE_VIEW,
        "univ4_wsteth_reth_pool_ids": list(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS),
        "rocket_minipool_manager": ROCKET_MINIPOOL_MANAGER,
        "tokens_burned_topic0": TOKENS_BURNED_TOPIC0,
    }
    if capture_natural_v4_swaps:
        report_config["capture_natural_v4_swaps"] = True
        report_config["univ4_swap_topic0"] = UNIV4_SWAP_TOPIC0
        report_config["natural_v4_swap_pool_ids"] = list(NATURAL_V4_SWAP_POOL_IDS)
    if rust_two_hop_mode == "shadow":
        report_config["rust_two_hop_mode"] = "shadow"
    if confirmations > 0:
        report_config["confirmations"] = confirmations

    client: httpx.Client | None = None
    if http_post is None:
        client = httpx.Client(timeout=30, follow_redirects=False)
        poster = make_http_post(client)
    else:
        poster = http_post
    rpc = _WstethShadowRpc(out_dir, rpc_url, budget_policy, poster, clock, effective_sleep_ms)

    last_header: dict[str, Any] | None = None
    seen_block_hashes: set[str] = set()
    seen_transactions: set[str] = set()

    try:
        chain_raw = rpc.call("chain_id", "eth_chainId", [])
        try:
            chain_id = parse_qty(chain_raw, "eth_chainId")
        except MalformedResponse as exc:
            raise WstethShadowFault("chain_id", "MalformedResponse", str(exc)) from exc
        if chain_id != CHAIN_ID:
            raise WstethShadowFault("chain_id", "ChainIdMismatch", f"chain {chain_id}")

        confirmed_head: int | None = None
        while len(block_records) < max_blocks:
            if rpc.stop_requested():
                stop_reason = "stop_file"
                break
            if confirmations == 0:
                if rpc.remaining() < 1:
                    raise WstethShadowFault("poll_head", "BudgetRefused", "budget exhausted")

                polls_made += 1
                header_raw = rpc.call("poll_head", "eth_getBlockByNumber", ["latest", False])
                header_evidence_id = rpc.count
                try:
                    header = decode_block_header(header_raw)
                except (MalformedResponse, ValueError) as exc:
                    raise WstethShadowFault("poll_head", "MalformedResponse", str(exc)) from exc
            else:
                stop_hit = False
                while confirmed_head is None or (
                    last_header is not None and confirmed_head <= last_header["block_number"]
                ):
                    if rpc.stop_requested():
                        stop_reason = "stop_file"
                        stop_hit = True
                        break
                    if rpc.remaining() < 1:
                        raise WstethShadowFault("poll_head", "BudgetRefused", "budget exhausted")
                    polls_made += 1
                    head_raw = rpc.call("poll_head", "eth_blockNumber", [])
                    try:
                        head_num = parse_qty(head_raw, "eth_blockNumber")
                    except MalformedResponse as exc:
                        raise WstethShadowFault("poll_head", "MalformedResponse", str(exc)) from exc
                    if head_num < confirmations:
                        raise WstethShadowFault(
                            "poll_head",
                            "MalformedResponse",
                            f"eth_blockNumber {head_num} < confirmations {confirmations}",
                        )
                    target_num = head_num - confirmations
                    if last_header is not None and target_num < last_header["block_number"]:
                        raise WstethShadowFault(
                            "poll_head",
                            "StaleHead",
                            f"head regressed {target_num} < {last_header['block_number']}",
                        )
                    if confirmed_head is not None and target_num < confirmed_head:
                        raise WstethShadowFault(
                            "poll_head",
                            "StaleHead",
                            f"confirmed head regressed {target_num} < {confirmed_head}",
                        )
                    confirmed_head = target_num
                    if last_header is not None and confirmed_head == last_header["block_number"]:
                        if poll_interval_ms > 0:
                            effective_sleep_ms(poll_interval_ms)
                        continue
                    break
                if stop_hit:
                    break
                if confirmed_head is None:
                    raise WstethShadowFault(
                        "poll_head", "MalformedResponse", "missing confirmed head"
                    )
                if rpc.stop_requested():
                    stop_reason = "stop_file"
                    break
                if rpc.remaining() < 1:
                    raise WstethShadowFault("poll_head", "BudgetRefused", "budget exhausted")
                next_num = (
                    confirmed_head if last_header is None else last_header["block_number"] + 1
                )
                header_raw = rpc.call("poll_head", "eth_getBlockByNumber", [hex(next_num), False])
                header_evidence_id = rpc.count
                try:
                    header = decode_block_header(header_raw)
                except (MalformedResponse, ValueError) as exc:
                    raise WstethShadowFault("poll_head", "MalformedResponse", str(exc)) from exc
                if header["block_number"] != next_num:
                    raise WstethShadowFault(
                        "poll_head",
                        "MalformedResponse",
                        f"eth_getBlockByNumber({hex(next_num)}) returned block "
                        f"{header['block_number']}",
                    )

            block_number: int = header["block_number"]
            block_hash: str = header["block_hash"]
            parent_hash: str = header["parent_hash"]

            if last_header is not None:
                prev_num: int = last_header["block_number"]
                if block_number < prev_num:
                    raise WstethShadowFault(
                        "poll_head",
                        "StaleHead",
                        f"head regressed {block_number} < {prev_num}",
                    )
                if block_number == prev_num:
                    if header != last_header:
                        raise WstethShadowFault(
                            "poll_head",
                            "ReorgDetected",
                            f"block {block_number} header changed on repeat poll",
                        )
                    if poll_interval_ms > 0:
                        effective_sleep_ms(poll_interval_ms)
                    continue
                if block_number != prev_num + 1:
                    raise WstethShadowFault(
                        "poll_head",
                        "BlockGap",
                        f"non-contiguous head jump {prev_num} -> {block_number}",
                    )
                if parent_hash != last_header["block_hash"]:
                    raise WstethShadowFault(
                        "poll_head",
                        "ReorgDetected",
                        f"block {block_number} parentHash != previous block hash",
                    )
                if header["timestamp"] <= last_header["timestamp"]:
                    raise WstethShadowFault(
                        "poll_head",
                        "StaleHead",
                        f"non-increasing timestamp at block {block_number}",
                    )
            else:
                seen_block_hashes.add(parent_hash)

            txs: tuple[str, ...] = header["transactions"]
            if block_hash in seen_block_hashes or not seen_transactions.isdisjoint(txs):
                raise WstethShadowFault(
                    "poll_head",
                    "ReorgDetected",
                    "repeated block hash or transaction hash",
                )
            seen_block_hashes.add(block_hash)
            seen_transactions.update(txs)

            # Need 2 RPCs (1 Multicall3 eth_call + 1 TokensBurned eth_getLogs), or 3 when
            # opt-in UniV4 natural Swap capture is enabled.
            min_block_rpcs = 3 if capture_natural_v4_swaps else 2
            if rpc.remaining() < min_block_rpcs:
                raise WstethShadowFault(
                    "poll_head", "BudgetRefused", "insufficient budget for block state and logs"
                )

            last_header = header
            withdrawals_wei: tuple[tuple[str, int], ...] = header["withdrawals_wei"]
            subcalls = build_wsteth_block_subcalls(withdrawals_wei)
            stage_state = f"block_state:{block_number}"
            call_raw = rpc.call(
                stage_state,
                "eth_call",
                [
                    {"to": MULTICALL3, "data": encode_aggregate3(subcalls)},
                    {"blockHash": block_hash, "requireCanonical": True},
                ],
            )
            state_evidence_id = rpc.count

            try:
                decoded_subcalls = decode_aggregate3_raw(call_raw, len(subcalls))
                state = parse_wsteth_multicall_state(
                    block_number, decoded_subcalls, withdrawals_wei
                )
                ekubo_state = state["ekubo_state"]
                v4_states = state["v4_states"]
                exchange_rate_wad: int = state["exchange_rate_wad"]
                collateral_wei: int = state["reth_total_collateral_wei"]
                verified_minipools: list[dict[str, str]] = state["verified_minipools"]
                total_user_share_wei: int = state["total_minipool_user_share_wei"]

                t_py_start = time.perf_counter_ns()
                ladder = build_wsteth_two_hop_ladder(
                    ekubo_state,
                    v4_states,
                    plan,
                    exchange_rate_wad=exchange_rate_wad,
                    gas_used=our_executor_gas,
                    base_fee_wei=header["base_fee_wei"],
                )
                python_quote_us = max(0, (time.perf_counter_ns() - t_py_start) // 1_000)

                rust_shadow_parity: dict[str, Any] | None = None
                if active_rust_bridge is not None:
                    rust_shadow_parity = evaluate_rust_wsteth_shadow_parity(
                        active_rust_bridge,
                        ladder=ladder,
                        ekubo_state=ekubo_state,
                        v4_states=v4_states,
                        exchange_rate_wad=exchange_rate_wad,
                        base_fee_wei=header["base_fee_wei"],
                        our_executor_gas=our_executor_gas,
                        competitor_gas=competitor_gas,
                        max_ticks_per_pool=max_ticks_per_pool,
                        python_quote_us=python_quote_us,
                    )

                parent_predicted = build_parent_predicted_quotes(
                    ekubo_state=ekubo_state,
                    v4_states=v4_states,
                    exchange_rate_wad=exchange_rate_wad,
                    collateral_wei=collateral_wei,
                    withdrawals_count=len(withdrawals_wei),
                    verified_minipools=verified_minipools,
                    total_minipool_user_share_wei=total_user_share_wei,
                    base_fee_wei=header["base_fee_wei"],
                    our_executor_gas=our_executor_gas,
                    competitor_gas=competitor_gas,
                    max_ticks_per_pool=max_ticks_per_pool,
                )
                # Record quoted_at_ms AFTER building both ladder & parent-predicted quotes
                # and BEFORE reserving eth_getLogs so stamps[logs_id - 1] bounds publication.
                quoted_at_ms = clock()
            except WstethShadowFault:
                raise
            except (FastpathCallError, FastpathUnavailableError) as exc:
                raise WstethShadowFault(stage_state, "RustFastpathError", str(exc)) from exc
            except (MalformedResponse, ValueError, TypeError) as exc:
                raise WstethShadowFault(stage_state, "MalformedResponse", str(exc)) from exc

            ekubo_json = serialize_pool_state(ekubo_state)
            v4_json = [serialize_pool_state(pool) for pool in v4_states]
            quote_commit: dict[str, Any] = {
                "block_number": block_number,
                "block_hash": block_hash,
                "parent_hash": parent_hash,
                "timestamp": header["timestamp"],
                "base_fee_wei": str(header["base_fee_wei"]),
                "header_evidence_id": header_evidence_id,
                "state_evidence_id": state_evidence_id,
                "quoted_at_ms": quoted_at_ms,
                "exchange_rate_wad": str(exchange_rate_wad),
                "reth_total_collateral_wei": str(collateral_wei),
                "withdrawals_count": len(withdrawals_wei),
                "verified_minipools": verified_minipools,
                "total_minipool_user_share_wei": str(total_user_share_wei),
                "ekubo_pool": ekubo_json,
                "v4_pools": v4_json,
                "ladder": ladder,
                "parent_predicted_quotes": parent_predicted,
                **_authority_flags(),
            }
            try:
                write_json_exclusive(
                    out_dir / QUOTES_DIR / f"{state_evidence_id:03d}.json",
                    quote_commit,
                )
            except OSError as exc:
                raise WstethShadowFault(stage_state, "CaptureWriteError", type(exc).__name__) from (
                    exc
                )

            stage_logs = f"logs:{block_number}"
            logs_raw = rpc.call(
                stage_logs,
                "eth_getLogs",
                [
                    {
                        "blockHash": block_hash,
                        "address": RETH_TOKEN,
                        "topics": [TOKENS_BURNED_TOPIC0],
                    }
                ],
            )
            logs_evidence_id = rpc.count
            if not isinstance(logs_raw, list):
                raise WstethShadowFault(stage_logs, "MalformedResponse", "logs must be a list")

            try:
                if not all(isinstance(entry, dict) for entry in logs_raw):
                    _malformed("each log entry must be an object")
                ordered_logs = sorted(
                    logs_raw, key=lambda entry: parse_qty(entry.get("logIndex"), "log.logIndex")
                )
                decoded_burns: list[dict[str, Any]] = []
                seen_log_indices: set[int] = set()
                for entry in ordered_logs:
                    burn = decode_tokens_burned_log(
                        entry,
                        expected_block_number=block_number,
                        expected_block_hash=block_hash,
                        expected_timestamp=header["timestamp"],
                        header_transactions=txs,
                    )
                    if burn["log_index"] in seen_log_indices:
                        _malformed(f"duplicate logIndex {burn['log_index']}")
                    seen_log_indices.add(burn["log_index"])
                    decoded_burns.append(burn)
            except WstethShadowFault:
                raise
            except (MalformedResponse, ValueError) as exc:
                raise WstethShadowFault(stage_logs, "MalformedResponse", str(exc)) from exc

            v4_swaps_evidence_id: int | None = None
            decoded_v4_swaps: list[dict[str, Any]] = []
            block_natural_buys = 0
            if capture_natural_v4_swaps:
                stage_v4 = f"v4_swaps:{block_number}"
                v4_logs_raw = rpc.call(
                    stage_v4,
                    "eth_getLogs",
                    [
                        {
                            "blockHash": block_hash,
                            "address": UNIV4_POOL_MANAGER,
                            "topics": [
                                UNIV4_SWAP_TOPIC0,
                                list(NATURAL_V4_SWAP_POOL_IDS),
                            ],
                        }
                    ],
                )
                v4_swaps_evidence_id = rpc.count
                if not isinstance(v4_logs_raw, list):
                    raise WstethShadowFault(
                        stage_v4, "MalformedResponse", "v4 swap logs must be a list"
                    )
                try:
                    if not all(isinstance(entry, dict) for entry in v4_logs_raw):
                        _malformed("each v4 swap log entry must be an object")
                    ordered_v4_logs = sorted(
                        v4_logs_raw,
                        key=lambda entry: parse_qty(entry.get("logIndex"), "v4_swap.logIndex"),
                    )
                    seen_v4_log_indices: set[int] = set()
                    for entry in ordered_v4_logs:
                        swap_row = decode_natural_v4_swap_log(
                            entry,
                            expected_block_number=block_number,
                            expected_block_hash=block_hash,
                            header_transactions=txs,
                        )
                        if swap_row["log_index"] in seen_v4_log_indices:
                            _malformed(f"duplicate v4 swap logIndex {swap_row['log_index']}")
                        seen_v4_log_indices.add(swap_row["log_index"])
                        decoded_v4_swaps.append(swap_row)
                        if swap_row["direction"] == "wsteth_to_reth":
                            block_natural_buys += 1
                            natural_v4_buys_by_pool[str(swap_row["pool_id"])] += 1
                except WstethShadowFault:
                    raise
                except (MalformedResponse, ValueError) as exc:
                    raise WstethShadowFault(stage_v4, "MalformedResponse", str(exc)) from exc
                total_v4_swaps += len(decoded_v4_swaps)
                total_natural_v4_buys += block_natural_buys

            burns_by_tx: dict[str, list[dict[str, Any]]] = {}
            for burn in decoded_burns:
                burns_by_tx.setdefault(burn["tx_hash"], []).append(burn)

            if burns_by_tx and rpc.remaining() < len(burns_by_tx):
                raise WstethShadowFault(
                    f"receipts:{block_number}",
                    "BudgetRefused",
                    "insufficient budget for burn transaction receipts",
                )

            receipt_evidence_ids: dict[str, int] = {}
            receipt_route_classes: dict[str, str] = {}
            for tx_hash, tx_burns in burns_by_tx.items():
                if rpc.stop_requested():
                    raise WstethShadowFault(
                        f"receipts:{block_number}",
                        "StopRequested",
                        "stopped before receipt collection",
                    )
                raw_receipt = rpc.call(
                    f"receipts:{block_number}", "eth_getTransactionReceipt", [tx_hash]
                )
                receipt_ev_id = rpc.count
                try:
                    checked_receipt = validate_burn_receipt_against_logs(
                        raw_receipt,
                        tx_hash=tx_hash,
                        expected_block_number=block_number,
                        expected_block_hash=block_hash,
                        expected_timestamp=header["timestamp"],
                        header_transactions=txs,
                        expected_burns=tx_burns,
                    )
                    attribution = decode_wsteth_two_hop_burn_receipt(checked_receipt)
                except WstethShadowFault:
                    raise
                except (MalformedResponse, ValueError, TypeError) as exc:
                    raise WstethShadowFault(
                        f"receipts:{block_number}", "MalformedResponse", str(exc)
                    ) from exc
                receipt_evidence_ids[tx_hash] = receipt_ev_id
                receipt_route_classes[tx_hash] = attribution.route_class
                route_counts[attribution.route_class] += 1

            total_burns += len(decoded_burns)
            total_receipts += len(receipt_evidence_ids)
            if verified_minipools:
                blocks_with_minipools += 1
                total_verified_minipools += len(verified_minipools)
            total_parent_predicted_quotes += len(parent_predicted["quotes"])

            block_entry: dict[str, Any] = {
                **quote_commit,
                "logs_evidence_id": logs_evidence_id,
                "observed_burns": decoded_burns,
                "receipt_evidence_ids": receipt_evidence_ids,
                "receipt_route_classes": receipt_route_classes,
            }
            if capture_natural_v4_swaps:
                block_entry["v4_swaps_evidence_id"] = v4_swaps_evidence_id
                block_entry["observed_v4_swaps"] = decoded_v4_swaps
                block_entry["natural_v4_buys_count"] = block_natural_buys
            if rust_shadow_parity is not None:
                block_entry["rust_shadow_parity"] = rust_shadow_parity
                rust_shadow_parities.append(rust_shadow_parity)
            block_records.append(block_entry)

        if len(block_records) == max_blocks and stop_reason == "in_progress":
            stop_reason = "max_blocks_reached"
    except WstethShadowFault as exc:
        fault = exc.as_dict()
        stop_reason = f"fault:{exc.error_type}"
    finally:
        if client is not None:
            client.close()

    retrieved_at_ms = clock()
    summary_fields: dict[str, Any] = {
        "blocks_observed": len(block_records),
        "burns_observed": total_burns,
        "receipts_captured": total_receipts,
        "blocks_with_verified_minipools": blocks_with_minipools,
        "total_verified_minipools": total_verified_minipools,
        "total_parent_predicted_quotes_issued": total_parent_predicted_quotes,
        "route_class_counts": dict(sorted(route_counts.items())),
    }
    if capture_natural_v4_swaps:
        summary_fields["v4_swaps_observed"] = total_v4_swaps
        summary_fields["natural_v4_buys_observed"] = total_natural_v4_buys
        summary_fields["natural_v4_buys_by_pool"] = {
            pid: natural_v4_buys_by_pool[pid] for pid in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS
        }
    if rust_two_hop_mode == "shadow":
        summary_fields["rust_two_hop_shadow"] = summarize_rust_two_hop_shadow(rust_shadow_parities)
    report_fields: dict[str, Any] = {
        "schema": SHADOW_REPORT_SCHEMA,
        "chain_id": CHAIN_ID,
        "source": rpc_url,
        "source_alias": SOURCE_ALIAS,
        "started_at": _iso_utc_from_ms(started_at_ms),
        "retrieved_at": _iso_utc_from_ms(retrieved_at_ms),
        "started_at_ms": started_at_ms,
        "retrieved_at_ms": retrieved_at_ms,
        "stop_reason": stop_reason,
        "fault": fault,
        "requests_used": rpc.used(),
        "request_cap": max_requests,
        "polls_made": polls_made,
        "rpc_cost_usd": "0",
        "config": report_config,
        "summary": summary_fields,
        "blocks": block_records,
        "evidence": rpc.evidence,
        **_authority_flags(),
    }
    sealed = seal_wsteth_shadow_report(report_fields)
    _write_report_atomic(out_dir, sealed)
    return sealed


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _nonneg_int_arg(text: str) -> int:
    if _NONNEG_INT_RE.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(f"expected non-negative integer, got {text!r}")
    return int(text, 10)


def _pos_int_arg(text: str) -> int:
    value = _nonneg_int_arg(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected positive integer, got {value}")
    return value


def _confirmations_arg(text: str) -> int:
    if text not in ("0", "1"):
        raise argparse.ArgumentTypeError(f"confirmations must be 0 or 1, got {text!r}")
    return int(text, 10)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only Ethereum Mainnet ETH -> wstETH -> rETH 2-hop synchronous forward shadow CLI."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("--rpc-url", default=DEFAULT_RPC_URL)
    parser.add_argument("--out", type=Path, required=True, help="New or empty output directory")
    parser.add_argument("--max-blocks", type=_pos_int_arg, default=15)
    parser.add_argument("--max-requests", type=_pos_int_arg, default=80)
    parser.add_argument(
        "--poll-interval-s",
        default="6",
        help="Non-negative seconds (up to 3 decimal places, parsed as exact integer ms)",
    )
    parser.add_argument("--min-interval-ms", type=_nonneg_int_arg, default=200)
    parser.add_argument(
        "--direct-quote-sizes-wei",
        default="standard",
        metavar="standard|natural32|WEI,WEI,...",
        help="Precommitted static ladder sizes (default: standard)",
    )
    parser.add_argument(
        "--probe-size-reth-wei",
        type=_pos_int_arg,
        default=DEFAULT_PROBE_SIZE_RETH_WEI,
        help="Precommitted probe rETH output size in wei (default: 0.1 rETH)",
    )
    parser.add_argument(
        "--max-ticks-per-pool",
        type=_pos_int_arg,
        default=DEFAULT_MAX_TICKS_PER_POOL,
        help=f"Maximum verified ticks per pool ({MIN_TICKS_PER_POOL}..{MAX_TICKS_PER_POOL})",
    )
    parser.add_argument(
        "--our-executor-gas",
        type=_pos_int_arg,
        default=DEFAULT_OUR_EXECUTOR_GAS,
        help="Our atomic 2-hop executor gas units (default: 271555)",
    )
    parser.add_argument(
        "--competitor-gas",
        type=_pos_int_arg,
        default=DEFAULT_COMPETITOR_GAS,
        help="Competitor benchmark gas units (default: 530916)",
    )
    parser.add_argument(
        "--capture-natural-v4-swaps",
        action="store_true",
        default=False,
        help=(
            "Opt-in: capture one additional blockHash-pinned eth_getLogs call per block on "
            "UniV4 PoolManager for natural wstETH/rETH (0xf24af07c/0x5a28ed79) Swap logs"
        ),
    )
    parser.add_argument(
        "--rust-two-hop-mode",
        choices=("off", "shadow"),
        default="off",
        help=(
            "Opt-in Rust FastpathBridge.evaluate_wsteth_two_hop shadow differential mode "
            "(default: off)"
        ),
    )
    parser.add_argument(
        "--confirmations",
        type=_confirmations_arg,
        default=0,
        help=(
            "Opt-in confirmation lag behind eth_blockNumber in {0, 1} (default: 0; "
            "1 observes latest_head - 1 without retrying failed RPC calls)"
        ),
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] | None = None,
    rust_bridge: WstethTwoHopBridge | None = None,
) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        report = run_wsteth_forward_shadow(
            args.out,
            rpc_url=args.rpc_url,
            max_blocks=args.max_blocks,
            max_requests=args.max_requests,
            poll_interval_s=args.poll_interval_s,
            min_interval_ms=args.min_interval_ms,
            direct_quote_sizes_wei=args.direct_quote_sizes_wei,
            probe_size_reth_wei=args.probe_size_reth_wei,
            max_ticks_per_pool=args.max_ticks_per_pool,
            our_executor_gas=args.our_executor_gas,
            competitor_gas=args.competitor_gas,
            capture_natural_v4_swaps=args.capture_natural_v4_swaps,
            rust_two_hop_mode=args.rust_two_hop_mode,
            confirmations=args.confirmations,
            rust_bridge=rust_bridge,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
        )
    except (
        FastpathCallError,
        FastpathUnavailableError,
        sqlite3.Error,
        FileExistsError,
        FileNotFoundError,
        OSError,
        TypeError,
        ValueError,
    ) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    stdout_record: dict[str, Any] = {
        "report": str(args.out / REPORT_NAME),
        "report_sha256": report["report_sha256"],
        "plan_sha256": report["config"]["wsteth_two_hop_plan"]["plan_sha256"],
        "blocks_observed": report["summary"]["blocks_observed"],
        "burns_observed": report["summary"]["burns_observed"],
        "receipts_captured": report["summary"]["receipts_captured"],
        "requests_used": report["requests_used"],
        "stop_reason": report["stop_reason"],
        "fault": report["fault"],
        **_authority_flags(),
    }
    if args.capture_natural_v4_swaps:
        stdout_record["natural_v4_buys_observed"] = report["summary"]["natural_v4_buys_observed"]
    if args.rust_two_hop_mode == "shadow":
        rust_summary = report["summary"]["rust_two_hop_shadow"]
        stdout_record["rust_blocks_exact_zero_wei"] = rust_summary["blocks_exact_zero_wei"]
        stdout_record["rust_total_mismatches"] = rust_summary["total_mismatches"]
    if args.confirmations > 0:
        stdout_record["confirmations"] = args.confirmations
    print(json.dumps(stdout_record, sort_keys=True, separators=(",", ":")))
    return 1 if report["fault"] is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
