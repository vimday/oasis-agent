#!/usr/bin/env python3
"""Bounded, read-only Ethereum Mainnet rETH burn live shadow monitor CLI.

Observes live blocks via JSON-RPC, evaluates our empirically calibrated ``burn_win_model`` +
``inventory_regime`` decision engine in real time against a counterfactual
``VirtualInventoryLedger``, and compares every decision head-to-head against actual on-chain
``TokensBurned`` winners in the same block.

Hard safety invariants:
- Observation only: zero private keys, zero signing, zero broadcasts, never reads ``.env``.
- Every JSON-RPC request is reserved BEFORE I/O on a fresh original SQLite ``RpcBudget`` ledger
  and never refunded or reset.
- First HTTP non-200, HTTP 429, JSON-RPC error, transport failure, or malformed payload stops
  the run one-shot and writes a partial ``shadow_report.json`` with ``fault`` set.
- Raw request and response bytes are retained under ``out_dir/rpc/`` with SHA-256 digests.
- The original journal and current output directories honor a latched ``STOP`` sentinel.
- Inventory and attribution are virtual. A post-state quote never opens inventory.
- Explicit safety resume replays the original journal, never a new RPC allowance.
- Output carries ``schema: "oasis.reth-burn-live-shadow.v1"``, deterministic ``report_sha256``,
  ``execution_eligible: false``, and ``release_permitted: false``.
"""

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, NoReturn, cast

import httpx
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode
from eth_abi.exceptions import DecodingError
from eth_hash.auto import keccak

from oasis_agent.fastpath.bridge import (
    FastpathBridge,
    FastpathCallError,
    FastpathUnavailableError,
)
from oasis_agent.fastpath.burn_bribe_model import (
    BribeModel,
    BribeQuantile,
    fit_bribe_model,
    load_bribe_traces,
)
from oasis_agent.fastpath.burn_competition import (
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    WETH,
    BurnPanel,
    load_burn_panel,
)
from oasis_agent.fastpath.burn_win_model import fit_win_model
from oasis_agent.fastpath.cl_depth_quote import (
    DEFAULT_LADDER_PROBE_SIZES_RETH_WEI,
    DEFAULT_PROBE_SIZE_RETH_WEI,
    DEFAULT_VENUE_TICK_SPACINGS,
    EKUBO_MAX_TICK,
    EKUBO_MIN_TICK,
    UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK,
    build_venue_size_ladder,
    calculate_univ4_swap_fee,
)
from oasis_agent.fastpath.cl_multitick_router import TickLiquidityDelta
from oasis_agent.fastpath.cl_tick_bitmap import (
    ExactTickLiquidityDecode,
    ExactTickLiquidityPlan,
    build_bitmap_word_plan,
    build_exact_tick_liquidity_plan,
    decode_exact_tick_liquidity_with_profiles,
    extract_tick_bitmap_discovery,
)
from oasis_agent.fastpath.cl_tick_probe import (
    CANONICAL_RETH_VENUES,
    DEFAULT_ADJACENT_TICK_STEPS,
    MAX_ADJACENT_TICK_STEPS,
    MIN_ADJACENT_TICK_STEPS,
    AdjacentTickProbePlan,
    DecodedTickLiquidity,
    build_adjacent_tick_probe_plan,
    decode_adjacent_tick_probe_results,
    decode_ekubo_multi_sload_return,
    decode_ekubo_tick_info_word,
    decode_univ4_get_tick_liquidity_return,
    extract_anchor_ticks_from_pools,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    EKUBO_SLOAD_SELECTOR,
    UINT96_MAX,
    UINT128_MAX,
    decode_ekubo_pool_state,
    encode_ekubo_sload_calldata,
)
from oasis_agent.fastpath.inventory_regime import (
    MAX_MINIPOOL_COUNT,
    WAD,
    GasProfile,
    InventoryRiskPolicy,
)
from oasis_agent.fastpath.reth_direct_multitick import (
    DEFAULT_MAX_TICKS_PER_POOL,
    MAX_TICKS_PER_POOL,
    MIN_TICKS_PER_POOL,
    build_multitick_pool_ladder,
    multitick_ladder_plan,
    quote_pool_multitick_exact_out,
)
from oasis_agent.fastpath.reth_direct_quotes import direct_quotes_for_size
from oasis_agent.fastpath.reth_guard_journal import JOURNAL_NAME, SAFETY_NAME, ShadowJournal
from oasis_agent.fastpath.reth_quote_ladder import build_ladder, ladder_plan, parse_ladder_sizes
from oasis_agent.fastpath.reth_shadow_monitor import (
    BITMAP_REFRESH_REASON_BRACKET_EXIT,
    BITMAP_REFRESH_REASON_MINIPOOL_PARENT_TRIGGER,
    BITMAP_REFRESH_REASON_STALE_CACHE,
    BITMAP_REFRESH_RPC_CALLS,
    DEFAULT_BITMAP_EKUBO_STEPS,
    DEFAULT_BITMAP_MAX_TICKS_PER_VENUE,
    DEFAULT_BITMAP_REFRESH_BLOCKS,
    DEFAULT_BITMAP_WORDS_PER_VENUE,
    DEFAULT_MAX_INVENTORY_ETH_WEI,
    DEFAULT_REBALANCE_GAS,
    DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS,
    DEFAULT_SMALL_BURN_THRESHOLD_RETH_WEI,
    MAX_BITMAP_EKUBO_STEPS,
    MAX_BITMAP_MAX_TICKS_PER_VENUE,
    MAX_BITMAP_WORDS_PER_VENUE,
    MIN_BITMAP_EKUBO_STEPS,
    MIN_BITMAP_MAX_TICKS_PER_VENUE,
    MIN_BITMAP_WORDS_PER_VENUE,
    RUST_SPLIT_MODE_OFF,
    RUST_SPLIT_MODES,
    SHADOW_REPORT_SCHEMA,
    TRACKED_BURNER_ADDRESS,
    BitmapTickCache,
    BlockObservation,
    BlockShadowEvaluation,
    ClSplitKernelBridge,
    ObservedBurn,
    RethBurnKernelBridge,
    RethShadowConfig,
    TickBitmapKernelBridge,
    VirtualInventoryLedger,
    bitmap_liquidity_cliffs,
    bitmap_verified_ticks,
    build_shadow_report,
    cross_check_rust_tick_bitmaps,
    evaluate_inventory_probe,
    evaluate_live_block,
    preflight_rust_split_bridge,
    select_shadow_gas_profile,
    summarize_shadow_evaluations,
    supports_rust_bitmap_scan,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc import reth_public
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

# Preserve the file entry point when launched from outside the repository.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import collect_reth_burn_panel as panel_codec
from scripts.reth_forward_receipts import (
    _receipt_range,
    build_forward_panel,
    ordered_forward_transactions,
)
from scripts.reth_natural_receipts import (
    natural_filter,
    natural_transactions,
    validate_block_receipt_ranges,
    validate_natural_receipt,
)
from scripts.reth_slot_poll import SLOT_MS, slot_policy, wait_for_poll

CHAIN_ID: Final[int] = 1
DEFAULT_RPC_URL: Final[str] = "https://eth.drpc.org"
SOURCE_ALIAS: Final[str] = "drpc"
MULTICALL3: Final[str] = "0xca11bde05977b3631167028862be2a173976ca11"
UNIV3_POOLS: Final[tuple[tuple[str, str, int], ...]] = (
    ("univ3_100", "0x553e9c493678d8606d6a5ba284643db2110df823", 100),
    ("univ3_500", "0xa4e0faa58465a2d369aa21b3e42d43374c6f9613", 500),
)
UNIV4_STATE_VIEW: Final[str] = "0x7ffe42c4a5deea5b0fec41c94c136cf115597227"
# Empirically verified Ethereum Mainnet direct Uniswap v4 ETH/rETH pools
# (token0=ETH, token1=rETH; replaces wstETH/rETH pool 0xf24af07c...).
UNIV4_POOLS: Final[tuple[tuple[str, str], ...]] = (
    (
        "univ4_eth_reth_c1acf514",
        "0xc1acf514a3d683d0ea55067995c26db8a8f1b87cb110bb24c1e30d3cd8387741",
    ),
    (
        "univ4_eth_reth_e8cd99d0",
        "0xe8cd99d03f69ff1b14b27c1974d2665693d2d8cf3f4b0e3f9133241e02c00d23",
    ),
)
# Empirically verified Ethereum Mainnet direct Ekubo Core ETH/rETH pool (0.05% fee over 2**64).
EKUBO_POOLS: Final[tuple[tuple[str, str, int], ...]] = (
    (EKUBO_ETH_RETH_VENUE, EKUBO_ETH_RETH_POOL_ID, EKUBO_ETH_RETH_FEE_U64),
)

FEE_DENOMINATOR: Final[int] = 1_000_000
Q192: Final[int] = 1 << 192
MAX_RESPONSE_BYTES: Final[int] = 16 * 1024 * 1024
LEDGER_NAME: Final[str] = "original.sqlite3"
REPORT_NAME: Final[str] = "shadow_report.json"
PENDING_WINDOW: Final[str] = ".forward-window-pending"
WINDOW_EVIDENCE: Final[str] = "oasis.reth-window-evidence.v1"
DIRECT_PLAN_NAME: Final[str] = "direct_quote_plan.json"
DIRECT_QUOTES_DIR: Final[str] = "direct-quotes"
DIRECT_QUOTE_MODE_SINGLE_TICK: Final[str] = "single_tick"
DIRECT_QUOTE_MODE_MULTITICK: Final[str] = "multitick"
DIRECT_QUOTE_MODES: Final[tuple[str, ...]] = (
    DIRECT_QUOTE_MODE_SINGLE_TICK,
    DIRECT_QUOTE_MODE_MULTITICK,
)
DIRECT_POOL_IDS: Final[tuple[str, ...]] = tuple(
    sorted(pool_id for _, _, _, pool_id, _ in CANONICAL_RETH_VENUES if pool_id is not None)
)
_DIRECT_VENUE_TO_POOL_ID: Final[dict[str, str]] = {
    venue: pool_id for venue, _, _, pool_id, _ in CANONICAL_RETH_VENUES if pool_id is not None
}
_DIRECT_POOLS_CANONICAL: Final[tuple[tuple[str, str], ...]] = tuple(
    sorted(
        (pool_id, venue) for venue, _, _, pool_id, _ in CANONICAL_RETH_VENUES if pool_id is not None
    )
)
ROCKET_MINIPOOL_MANAGER: Final[str] = "0xe54b8c641fd96de5d6747f47c19964c6b824d62c"
GWEI_TO_WEI: Final[int] = 10**9
MAX_BLOCK_WITHDRAWALS: Final[int] = 16
PARENT_MINIPOOL_PREDICTION_SCHEMA: Final[str] = "reth_parent_minipool_prediction.v1"
STOP_FILE_NAME: Final[str] = "STOP"
V4_SANITY_BAND_BPS: Final[int] = 1_000  # +/- 10% sanity band vs rETH protocol rate

ALLOWED_METHODS: Final[frozenset[str]] = frozenset(
    {"eth_chainId", "eth_getBlockByNumber", "eth_call", "eth_getLogs"}
)


def _selector(signature: str) -> bytes:
    return keccak(signature.encode())[:4]


SEL_AGGREGATE3: Final[bytes] = _selector("aggregate3((address,bool,bytes)[])")
SEL_GET_BLOCK_NUMBER: Final[bytes] = _selector("getBlockNumber()")
SEL_GET_EXCHANGE_RATE: Final[bytes] = _selector("getExchangeRate()")
SEL_GET_TOTAL_COLLATERAL: Final[bytes] = _selector("getTotalCollateral()")
SEL_TOKEN0: Final[bytes] = _selector("token0()")
SEL_TOKEN1: Final[bytes] = _selector("token1()")
SEL_FEE: Final[bytes] = _selector("fee()")
SEL_SLOT0: Final[bytes] = _selector("slot0()")
SEL_LIQUIDITY: Final[bytes] = _selector("liquidity()")
SEL_V4_GET_SLOT0: Final[bytes] = _selector("getSlot0(bytes32)")
SEL_V4_GET_LIQUIDITY: Final[bytes] = _selector("getLiquidity(bytes32)")
SEL_GET_MINIPOOL_EXISTS: Final[bytes] = _selector("getMinipoolExists(address)")
SEL_CALCULATE_USER_SHARE: Final[bytes] = _selector("calculateUserShare(uint256)")

HEADER_SUBCALLS: Final[int] = 3
UNIV3_POOL_SUBCALLS: Final[int] = 5
UNIV4_POOL_SUBCALLS: Final[int] = 2
EKUBO_POOL_SUBCALLS: Final[int] = 1
TOTAL_SUBCALLS: Final[int] = (
    HEADER_SUBCALLS
    + UNIV3_POOL_SUBCALLS * len(UNIV3_POOLS)
    + UNIV4_POOL_SUBCALLS * len(UNIV4_POOLS)
    + EKUBO_POOL_SUBCALLS * len(EKUBO_POOLS)
)
SEL_EKUBO_SLOAD: Final[bytes] = EKUBO_SLOAD_SELECTOR

_QTY_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{1,64}")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{64}")
_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{40}")
_HEX_DATA_RE: Final[re.Pattern[str]] = re.compile(r"0x(?:[0-9a-fA-F]{2})*")
_METHOD_SAFE_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_]{1,48}")
_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"(0|[1-9][0-9]*)(?:\.([0-9]+))?")


class MalformedResponse(ValueError):
    """A provider response failed structural or semantic validation."""


class ShadowMonitorFault(Exception):
    """One-shot stop condition; carries the ``fault`` fields of ``shadow_report.json``."""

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


# --------------------------------------------------------------------------- strict parsing


def parse_decimal_units(text: str, decimals: int, name: str) -> int:
    """Parse a non-negative decimal string strictly into integer base units (no floats)."""
    if not isinstance(text, str):
        raise TypeError(f"{name} must be a string")
    match = _DECIMAL_RE.fullmatch(text.strip())
    if match is None:
        raise ValueError(f"{name} must be a non-negative decimal, got {text!r}")
    whole, frac = match.group(1), match.group(2) or ""
    if len(frac) > decimals:
        raise ValueError(f"{name} has more than {decimals} decimal places: {text!r}")
    scale: int = pow(10, decimals)
    return int(whole) * scale + int(frac.ljust(decimals, "0") or "0")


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
    """Strictly parse JSON bytes rejecting floats, NaN/Infinity, and duplicate keys."""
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


def _qty(value: object, label: str) -> int:
    if not isinstance(value, str) or _QTY_RE.fullmatch(value) is None:
        _malformed(f"{label} must be a hex quantity")
    return int(value, 16)


def _hash32(value: object, label: str) -> str:
    if not isinstance(value, str) or _HASH32_RE.fullmatch(value) is None:
        _malformed(f"{label} must be a 32-byte hex string")
    return value.lower()


def _address(value: object, label: str) -> str:
    if not isinstance(value, str) or _ADDR_RE.fullmatch(value) is None:
        _malformed(f"{label} must be a 20-byte hex address")
    return value.lower()


# --------------------------------------------------------------------------- price math


def spot_rate_wad(sqrt_price_x96: int, *, invert: bool = False) -> int:
    """Floor of ETH/WETH per rETH (1e18 scale) from exact ``sqrtPriceX96``."""
    if type(sqrt_price_x96) is not int or not 0 < sqrt_price_x96 < (1 << 160):
        raise ValueError("sqrtPriceX96 must be a positive uint160")
    sq = sqrt_price_x96 * sqrt_price_x96
    if invert:
        return (Q192 * WAD) // sq
    return (sq * WAD) >> 192


def effective_cost_wad(sqrt_price_x96: int, fee_pips: int, *, invert: bool = False) -> int:
    """Ceil of the fee-inclusive ETH/WETH cost per rETH (1e18 scale) from ``sqrtPriceX96``."""
    if type(fee_pips) is not int or not 0 <= fee_pips < FEE_DENOMINATOR:
        raise ValueError("fee_pips must be in 0..999999")
    spot_rate_wad(sqrt_price_x96, invert=invert)
    sq = sqrt_price_x96 * sqrt_price_x96
    if invert:
        return _ceil_div(Q192 * WAD * FEE_DENOMINATOR, sq * (FEE_DENOMINATOR - fee_pips))
    return _ceil_div(sq * WAD * FEE_DENOMINATOR, Q192 * (FEE_DENOMINATOR - fee_pips))


def select_best_venue(pools: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """Lowest effective cost among usable pools with nonzero liquidity."""
    best: Mapping[str, Any] | None = None
    for pool in pools:
        if not pool.get("usable", False) or pool["liquidity"] <= 0:
            continue
        if best is None or pool["effective_cost_wad"] < best["effective_cost_wad"]:
            best = pool
    return best


# --------------------------------------------------------------------------- parent minipool oracle


def extract_block_withdrawals(raw: object) -> tuple[tuple[str, int], ...]:
    """Extract sorted unique lowercase EIP-4895 withdrawal addresses and aggregated wei."""
    if not isinstance(raw, dict):
        _malformed("block header must be an object")
    withdrawals = raw.get("withdrawals")
    if not isinstance(withdrawals, list):
        _malformed("block header withdrawals must be a list")
    if len(withdrawals) > MAX_BLOCK_WITHDRAWALS:
        _malformed(f"block header withdrawals count {len(withdrawals)} > {MAX_BLOCK_WITHDRAWALS}")
    by_address: dict[str, int] = {}
    seen_indices: set[int] = set()
    for entry in withdrawals:
        if not isinstance(entry, dict):
            _malformed("block header withdrawal entry must be an object")
        if "index" in entry:
            index_val = _qty(entry["index"], "withdrawal.index")
            if index_val >= (1 << 64) or index_val in seen_indices:
                _malformed("invalid or duplicate withdrawal.index")
            seen_indices.add(index_val)
        if "validatorIndex" in entry:
            validator_index = _qty(entry["validatorIndex"], "withdrawal.validatorIndex")
            if validator_index >= (1 << 64):
                _malformed("withdrawal.validatorIndex exceeds uint64")
        addr = _address(entry.get("address"), "withdrawal.address")
        amount_gwei = _qty(entry.get("amount"), "withdrawal.amount")
        if amount_gwei >= (1 << 64):
            _malformed("withdrawal.amount exceeds uint64")
        by_address[addr] = by_address.get(addr, 0) + amount_gwei * GWEI_TO_WEI
    return tuple(sorted(by_address.items()))


def encode_get_minipool_exists_calldata(address: str) -> bytes:
    """Encode ``RocketMinipoolManager.getMinipoolExists(address)`` calldata."""
    addr = _address(address, "minipool_address")
    return SEL_GET_MINIPOOL_EXISTS + abi_encode(["address"], [addr])


def encode_calculate_user_share_calldata(withdrawal_wei: int) -> bytes:
    """Encode ``minipool.calculateUserShare(uint256)`` calldata."""
    if type(withdrawal_wei) is not int or not 0 <= withdrawal_wei < (1 << 256):
        raise ValueError("withdrawal_wei must be a uint256")
    return SEL_CALCULATE_USER_SHARE + abi_encode(["uint256"], [withdrawal_wei])


def build_minipool_withdrawal_subcalls(
    withdrawals: Sequence[tuple[str, int]],
) -> list[tuple[str, bool, bytes]]:
    """Build ``2 * len(withdrawals)`` Multicall3 tail subcalls for parent-block withdrawals."""
    if len(withdrawals) > MAX_BLOCK_WITHDRAWALS:
        raise ValueError(f"withdrawals count {len(withdrawals)} exceeds {MAX_BLOCK_WITHDRAWALS}")
    calls: list[tuple[str, bool, bytes]] = []
    prev_addr: str | None = None
    for raw_addr, w_wei in withdrawals:
        addr = _address(raw_addr, "withdrawal_address")
        if raw_addr != addr:
            raise ValueError("withdrawal addresses must be canonical lowercase hex")
        if prev_addr is not None and addr <= prev_addr:
            raise ValueError("withdrawal addresses must be strictly sorted and unique")
        prev_addr = addr
        calls.append((ROCKET_MINIPOOL_MANAGER, False, encode_get_minipool_exists_calldata(addr)))
        calls.append((addr, True, encode_calculate_user_share_calldata(w_wei)))
    return calls


def decode_minipool_withdrawal_results(
    withdrawals: Sequence[tuple[str, int]],
    results: Sequence[tuple[bool, bytes]],
) -> list[dict[str, str]]:
    """Decode appended Multicall3 minipool subcalls fail-closed."""
    expected = 2 * len(withdrawals)
    if len(results) != expected:
        _malformed(f"expected {expected} minipool subcall results, got {len(results)}")
    verified: list[dict[str, str]] = []
    for idx, (addr, w_wei) in enumerate(withdrawals):
        exists_ok, exists_raw = results[2 * idx]
        share_ok, share_raw = results[2 * idx + 1]
        if not exists_ok:
            raise ShadowMonitorFault(
                "block_state",
                "SubcallFailed",
                f"getMinipoolExists failed for {addr}",
            )
        exists_int = _word_uint(exists_raw, f"getMinipoolExists({addr})")
        if exists_int not in (0, 1):
            _malformed(f"getMinipoolExists({addr}) returned non-bool word")
        if exists_int == 0:
            continue
        if not share_ok:
            raise ShadowMonitorFault(
                "block_state",
                "SubcallFailed",
                f"calculateUserShare failed for verified minipool {addr}",
            )
        share_wei = _word_uint(share_raw, f"{addr}.calculateUserShare")
        if not 0 <= share_wei <= w_wei:
            _malformed(f"minipool {addr} user share {share_wei} exceeds withdrawal {w_wei}")
        verified.append(
            {
                "address": addr,
                "withdrawal_wei": str(w_wei),
                "user_share_wei": str(share_wei),
            }
        )
    return verified


def derive_parent_predicted_sizes_wei(
    parent_collateral_wei: int,
    parent_exchange_rate_wad: int,
    sum_user_shares_wei: int,
) -> list[int]:
    """Derive up to 3 deterministic positive ``< 2**127`` rETH burn candidates in wei."""
    if type(parent_collateral_wei) is not int or parent_collateral_wei < 0:
        raise ValueError("parent_collateral_wei must be a non-negative integer")
    if type(parent_exchange_rate_wad) is not int or parent_exchange_rate_wad <= 0:
        raise ValueError("parent_exchange_rate_wad must be a positive integer")
    if type(sum_user_shares_wei) is not int or sum_user_shares_wei < 0:
        raise ValueError("sum_user_shares_wei must be a non-negative integer")
    if sum_user_shares_wei == 0:
        return []
    total_eth_wei = parent_collateral_wei + sum_user_shares_wei
    candidates = (
        (total_eth_wei * WAD) // parent_exchange_rate_wad,
        ((total_eth_wei + 1) * WAD - 1) // parent_exchange_rate_wad,
        (sum_user_shares_wei * WAD) // parent_exchange_rate_wad,
    )
    return sorted({size for size in candidates if 0 < size < (1 << 127)})


def _quote_parent_predicted_level(
    pools: Sequence[Mapping[str, Any]],
    size_wei: int,
    *,
    direct_quote_mode: str,
    initialized_ticks_by_pool: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    max_ticks_per_pool: int = DEFAULT_MAX_TICKS_PER_POOL,
) -> dict[str, Any]:
    """Pre-issue exact-output quotes for one predicted rETH size across all 3 canonical pools."""
    if direct_quote_mode == DIRECT_QUOTE_MODE_SINGLE_TICK:
        quotes = direct_quotes_for_size(pools, size_wei)
        return {"reth_out_wei": str(size_wei), "quotes": quotes}
    if direct_quote_mode != DIRECT_QUOTE_MODE_MULTITICK:
        raise ValueError(f"unsupported direct_quote_mode: {direct_quote_mode!r}")
    ticks_map = initialized_ticks_by_pool or {}
    rows: list[dict[str, Any]] = []
    for pool_id, venue in _DIRECT_POOLS_CANONICAL:
        matches = [
            pool
            for pool in pools
            if isinstance(pool, Mapping)
            and (pool.get("pool_id") == pool_id or pool.get("venue") == venue)
        ]
        row: dict[str, Any] = {
            "pool_id": pool_id,
            "venue": venue,
            "reth_out_wei": str(size_wei),
            "eth_in_wei": None,
            "ticks_crossed": 0,
            "segments_used": 0,
            "final_tick": None,
            "final_sqrt_price": None,
            "status": "missing_pool",
        }
        if len(matches) != 1:
            row["status"] = "duplicate_pool" if matches else "missing_pool"
        else:
            quoted = quote_pool_multitick_exact_out(
                matches[0],
                ticks_map.get(pool_id, ()),
                size_wei,
                max_ticks=max_ticks_per_pool,
            )
            row["status"] = quoted["status"]
            if quoted["status"] == "quoted":
                row["eth_in_wei"] = str(quoted["eth_in_wei"])
                row["ticks_crossed"] = quoted["ticks_crossed"]
                row["segments_used"] = quoted["segments_used"]
                row["final_tick"] = quoted["final_tick"]
                row["final_sqrt_price"] = str(quoted["final_sqrt_price"])
        rows.append(row)
    return {"reth_out_wei": str(size_wei), "quotes": rows}


def build_parent_minipool_prediction(
    *,
    pools: Sequence[Mapping[str, Any]],
    withdrawals: Sequence[tuple[str, int]],
    verified_minipools: Sequence[Mapping[str, str]],
    parent_collateral_wei: int,
    parent_exchange_rate_wad: int,
    direct_quote_mode: str,
    initialized_ticks_by_pool: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    max_ticks_per_pool: int = DEFAULT_MAX_TICKS_PER_POOL,
) -> dict[str, Any]:
    """Build and SHA-256-seal parent-block minipool-predicted direct quotes."""
    sum_user_shares_wei = sum(int(item["user_share_wei"]) for item in verified_minipools)
    total_eth_wei = parent_collateral_wei + sum_user_shares_wei
    predicted_sizes = derive_parent_predicted_sizes_wei(
        parent_collateral_wei,
        parent_exchange_rate_wad,
        sum_user_shares_wei,
    )
    levels = [
        _quote_parent_predicted_level(
            pools,
            size_wei,
            direct_quote_mode=direct_quote_mode,
            initialized_ticks_by_pool=initialized_ticks_by_pool,
            max_ticks_per_pool=max_ticks_per_pool,
        )
        for size_wei in predicted_sizes
    ]
    body: dict[str, Any] = {
        "schema": PARENT_MINIPOOL_PREDICTION_SCHEMA,
        "direct_quote_mode": direct_quote_mode,
        "minipool_manager": ROCKET_MINIPOOL_MANAGER,
        "withdrawals_count": len(withdrawals),
        "verified_minipools": [dict(item) for item in verified_minipools],
        "parent_collateral_wei": str(parent_collateral_wei),
        "parent_exchange_rate_wad": str(parent_exchange_rate_wad),
        "sum_user_shares_wei": str(sum_user_shares_wei),
        "total_eth_wei": str(total_eth_wei),
        "predicted_sizes_wei": [str(size_wei) for size_wei in predicted_sizes],
        "levels": levels,
        "counts_toward_static_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    return {**body, "prediction_sha256": sha256_hex(canonical_json(body))}


# --------------------------------------------------------------------------- multicall & log codec


def build_block_subcalls(
    *,
    v4_pools: Sequence[tuple[str, str]] = UNIV4_POOLS,
    ekubo_pools: Sequence[tuple[str, str, int]] = EKUBO_POOLS,
    tick_probe_plan: AdjacentTickProbePlan | None = None,
    exact_tick_plan: ExactTickLiquidityPlan | None = None,
    minipool_withdrawals: Sequence[tuple[str, int]] = (),
) -> list[tuple[str, bool, bytes]]:
    """Ordered ``(target, allowFailure, calldata)`` subcalls for one live block snapshot.

    Mandatory reads (Multicall3 block number, rETH exchange rate & total collateral, and both
    UniV3 rETH/WETH pools) set ``allowFailure=False``. Uniswap v4 StateView subcalls, Ekubo
    Core ``sload(bytes32)`` subcalls, and optional adjacent-tick or exact-bitmap tick subcalls
    set ``allowFailure=True`` so an uninitialized or mismatched pool/tick never faults the block.
    Optional parent-block EIP-4895 minipool withdrawal checks are appended strictly at the tail
    (``getMinipoolExists`` with ``allowFailure=False``, ``calculateUserShare`` with
    ``allowFailure=True``) so all existing subcall indices remain unchanged.
    """
    if tick_probe_plan is not None and exact_tick_plan is not None:
        raise ValueError("tick_probe_plan and exact_tick_plan are mutually exclusive")
    calls: list[tuple[str, bool, bytes]] = [
        (MULTICALL3, False, SEL_GET_BLOCK_NUMBER),
        (RETH_TOKEN, False, SEL_GET_EXCHANGE_RATE),
        (RETH_TOKEN, False, SEL_GET_TOTAL_COLLATERAL),
    ]
    for _, address, _ in UNIV3_POOLS:
        calls.extend(
            (address, False, selector)
            for selector in (SEL_TOKEN0, SEL_TOKEN1, SEL_FEE, SEL_SLOT0, SEL_LIQUIDITY)
        )
    for _, pool_id in v4_pools:
        pool_id_hex = _hash32(pool_id, "v4_pool_id")
        pool_id_bytes = bytes.fromhex(pool_id_hex[2:])
        calls.append((UNIV4_STATE_VIEW, True, SEL_V4_GET_SLOT0 + pool_id_bytes))
        calls.append((UNIV4_STATE_VIEW, True, SEL_V4_GET_LIQUIDITY + pool_id_bytes))
    for _, pool_id, _ in ekubo_pools:
        calls.append((EKUBO_CORE, True, encode_ekubo_sload_calldata(pool_id)))
    if tick_probe_plan is not None:
        calls.extend(tick_probe_plan.subcalls)
    elif exact_tick_plan is not None:
        calls.extend(exact_tick_plan.subcalls)
    if minipool_withdrawals:
        calls.extend(build_minipool_withdrawal_subcalls(minipool_withdrawals))
    return calls


def encode_aggregate3(calls: Sequence[tuple[str, bool, bytes]]) -> str:
    """Encode Multicall3 ``aggregate3((address,bool,bytes)[])`` calldata."""
    payload = abi_encode(["(address,bool,bytes)[]"], [list(calls)])
    return "0x" + (SEL_AGGREGATE3 + payload).hex()


def decode_aggregate3_raw(result: object, expected: int) -> list[tuple[bool, bytes]]:
    """Strictly decode ``(bool success, bytes returnData)[]`` preserving per-call flags."""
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


def _word_address(data: bytes, label: str) -> str:
    return "0x" + _word_uint(data, label, 160).to_bytes(20, "big").hex()


def _word_int24(data: bytes, label: str) -> int:
    if len(data) != 32:
        _malformed(f"{label} must return exactly one 32-byte word")
    value = int.from_bytes(data, "big", signed=True)
    if not -(1 << 23) <= value < (1 << 23):
        _malformed(f"{label} is not a sign-extended int24")
    return value


def _parse_v4_stateview(
    slot0_item: tuple[bool, bytes],
    liq_item: tuple[bool, bytes],
    *,
    exchange_rate_wad: int,
    venue: str,
    v4_pool_id: str,
    v4_orientation: str,
) -> dict[str, Any]:
    """Decode optional UniV4 StateView subcalls without faulting the block on pool mismatch."""
    invert = v4_orientation == "eth_reth"
    base: dict[str, Any] = {
        "venue": venue,
        "address": UNIV4_STATE_VIEW,
        "pool_id": v4_pool_id.lower(),
        "orientation": v4_orientation,
        "tick_spacing": DEFAULT_VENUE_TICK_SPACINGS.get(venue),
        "usable": False,
        "status": "subcall_failed",
        "fee_pips": None,
        "lp_fee_pips": None,
        "protocol_fee": None,
        "swap_fee_pips": None,
        "sqrt_price_x96": 0,
        "tick": None,
        "liquidity": 0,
        "spot_rate_wad": None,
        "effective_cost_wad": None,
    }
    slot0_ok, slot0_raw = slot0_item
    liq_ok, liq_raw = liq_item
    if not slot0_ok or not liq_ok:
        return base
    if len(slot0_raw) != 4 * 32 or len(liq_raw) != 32:
        base["status"] = "unexpected_return_size"
        return base
    try:
        sqrt_price = _word_uint(slot0_raw[0:32], "v4.sqrtPriceX96", 160)
        tick = _word_int24(slot0_raw[32:64], "v4.tick")
        protocol_fee = _word_uint(slot0_raw[64:96], "v4.protocolFee", 24)
        lp_fee = _word_uint(slot0_raw[96:128], "v4.lpFee", 24)
        liquidity = _word_uint(liq_raw, "v4.liquidity", 128)
    except MalformedResponse:
        base["status"] = "malformed_return"
        return base

    base["sqrt_price_x96"] = sqrt_price
    base["tick"] = tick
    base["protocol_fee"] = protocol_fee
    base["fee_pips"] = lp_fee
    base["lp_fee_pips"] = lp_fee
    base["liquidity"] = liquidity

    if sqrt_price == 0:
        base["status"] = "uninitialized"
        return base
    if lp_fee >= FEE_DENOMINATOR:
        base["status"] = "invalid_lp_fee"
        return base
    try:
        effective_swap_fee_pips = calculate_univ4_swap_fee(
            lp_fee, protocol_fee, zero_for_one=invert
        )
    except ValueError:
        base["status"] = "invalid_protocol_fee"
        return base
    if effective_swap_fee_pips >= FEE_DENOMINATOR:
        base["status"] = "invalid_swap_fee"
        return base
    base["swap_fee_pips"] = effective_swap_fee_pips

    spot = spot_rate_wad(sqrt_price, invert=invert)
    cost = effective_cost_wad(sqrt_price, effective_swap_fee_pips, invert=invert)
    base["spot_rate_wad"] = spot
    base["effective_cost_wad"] = cost

    low = (exchange_rate_wad * (10_000 - V4_SANITY_BAND_BPS)) // 10_000
    high = _ceil_div(exchange_rate_wad * (10_000 + V4_SANITY_BAND_BPS), 10_000)
    if not low <= spot <= high:
        base["status"] = "orientation_or_price_sanity_mismatch"
        return base
    if liquidity <= 0:
        base["status"] = "zero_liquidity"
        return base
    base["usable"] = True
    base["status"] = "ok"
    return base


def _parse_ekubo_pool_state(
    item: tuple[bool, bytes],
    *,
    exchange_rate_wad: int,
    venue: str,
    pool_id: str,
    fee_u64: int,
) -> dict[str, Any]:
    """Decode optional Ekubo Core ``sload(poolId)`` subcall without faulting the block."""
    base: dict[str, Any] = {
        "venue": venue,
        "address": EKUBO_CORE,
        "pool_id": pool_id.lower(),
        "orientation": "eth_reth",
        "tick_spacing": DEFAULT_VENUE_TICK_SPACINGS.get(venue),
        "usable": False,
        "status": "subcall_failed",
        "fee_u64": fee_u64,
        "sqrt_ratio_raw": 0,
        "fixed_sqrt_ratio_x128": 0,
        "tick": None,
        "liquidity": 0,
        "spot_rate_wad": None,
        "effective_cost_wad": None,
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
        decoded = decode_ekubo_pool_state(raw, pool_id, fee_u64)
    except TypeError, ValueError:
        base["status"] = "malformed_return"
        return base

    base["sqrt_ratio_raw"] = decoded.sqrt_ratio_raw
    base["fixed_sqrt_ratio_x128"] = decoded.fixed_sqrt_ratio_x128
    base["tick"] = decoded.tick
    base["liquidity"] = decoded.liquidity
    base["spot_rate_wad"] = decoded.spot_eth_per_reth_wad
    base["effective_cost_wad"] = decoded.effective_cost_wad

    low = (exchange_rate_wad * (10_000 - V4_SANITY_BAND_BPS)) // 10_000
    high = _ceil_div(exchange_rate_wad * (10_000 + V4_SANITY_BAND_BPS), 10_000)
    if not low <= decoded.spot_eth_per_reth_wad <= high:
        base["status"] = "orientation_or_price_sanity_mismatch"
        return base
    if decoded.liquidity <= 0:
        base["status"] = "zero_liquidity"
        return base
    base["usable"] = True
    base["status"] = "ok"
    return base


def parse_multicall_state(
    expected_block: int,
    results: Sequence[tuple[bool, bytes]],
    *,
    v4_pools: Sequence[tuple[str, str]] = UNIV4_POOLS,
    v4_orientation: str = "eth_reth",
    ekubo_pools: Sequence[tuple[str, str, int]] = EKUBO_POOLS,
    probe_size_reth_wei: int = DEFAULT_PROBE_SIZE_RETH_WEI,
    tick_probe_plan: AdjacentTickProbePlan | None = None,
    exact_tick_plan: ExactTickLiquidityPlan | None = None,
    minipool_withdrawals: Sequence[tuple[str, int]] = (),
) -> dict[str, Any]:
    """Validate Multicall3 ``aggregate3`` returns and derive best DEX effective cost."""
    if tick_probe_plan is not None and exact_tick_plan is not None:
        raise ValueError("tick_probe_plan and exact_tick_plan are mutually exclusive")
    mandatory_count = HEADER_SUBCALLS + UNIV3_POOL_SUBCALLS * len(UNIV3_POOLS)
    v4_count = UNIV4_POOL_SUBCALLS * len(v4_pools)
    base_total = mandatory_count + v4_count + EKUBO_POOL_SUBCALLS * len(ekubo_pools)
    if exact_tick_plan is not None:
        extra_tick_count = len(exact_tick_plan.subcalls)
    elif tick_probe_plan is not None:
        extra_tick_count = len(tick_probe_plan.subcalls)
    else:
        extra_tick_count = 0
    minipool_subcall_count = 2 * len(minipool_withdrawals)
    expected_total = base_total + extra_tick_count + minipool_subcall_count
    if len(results) != expected_total:
        _malformed(f"expected {expected_total} subcall results, got {len(results)}")
    failed = [idx for idx in range(mandatory_count) if not results[idx][0]]
    if failed:
        raise ShadowMonitorFault("block_state", "SubcallFailed", f"mandatory subcalls {failed}")

    reported_block = _word_uint(results[0][1], "getBlockNumber")
    if reported_block != expected_block:
        raise ShadowMonitorFault(
            "block_state",
            "BlockNumberMismatch",
            f"eth_call at {expected_block} reported {reported_block}",
        )
    exchange_rate_wad = _word_uint(results[1][1], "getExchangeRate")
    if exchange_rate_wad == 0:
        _malformed("rETH getExchangeRate returned zero")
    total_collateral_wei = _word_uint(results[2][1], "getTotalCollateral")

    pools: list[dict[str, Any]] = []
    for index, (venue, address, fee_pips) in enumerate(UNIV3_POOLS):
        offset = HEADER_SUBCALLS + index * UNIV3_POOL_SUBCALLS
        part = [results[offset + i][1] for i in range(UNIV3_POOL_SUBCALLS)]
        token0 = _word_address(part[0], f"{venue}.token0")
        token1 = _word_address(part[1], f"{venue}.token1")
        if token0 != RETH_TOKEN or token1 != WETH:
            raise ShadowMonitorFault(
                "block_state", "PoolTokenMismatch", f"{address} token0={token0} token1={token1}"
            )
        fee_read = _word_uint(part[2], f"{venue}.fee", 24)
        if fee_read != fee_pips:
            raise ShadowMonitorFault(
                "block_state", "PoolFeeMismatch", f"{address} fee {fee_read} != {fee_pips}"
            )
        slot0 = part[3]
        if len(slot0) != 7 * 32:
            _malformed(f"{venue}.slot0 must return seven 32-byte words")
        sqrt_price = _word_uint(slot0[:32], f"{venue}.sqrtPriceX96", 160)
        if sqrt_price == 0:
            _malformed(f"{venue}.sqrtPriceX96 is zero")
        tick = _word_int24(slot0[32:64], f"{venue}.tick")
        liquidity = _word_uint(part[4], f"{venue}.liquidity", 128)
        pools.append(
            {
                "venue": venue,
                "address": address,
                "orientation": "reth_weth",
                "tick_spacing": DEFAULT_VENUE_TICK_SPACINGS[venue],
                "fee_pips": fee_pips,
                "token0": token0,
                "token1": token1,
                "sqrt_price_x96": sqrt_price,
                "tick": tick,
                "liquidity": liquidity,
                "spot_rate_wad": spot_rate_wad(sqrt_price),
                "effective_cost_wad": effective_cost_wad(sqrt_price, fee_pips),
                "usable": liquidity > 0,
                "status": "ok" if liquidity > 0 else "zero_liquidity",
            }
        )

    for index, (venue, pool_id) in enumerate(v4_pools):
        offset = mandatory_count + index * UNIV4_POOL_SUBCALLS
        v4_pool = _parse_v4_stateview(
            results[offset],
            results[offset + 1],
            exchange_rate_wad=exchange_rate_wad,
            venue=venue,
            v4_pool_id=pool_id,
            v4_orientation=v4_orientation,
        )
        pools.append(v4_pool)

    ekubo_base = mandatory_count + v4_count
    for index, (venue, pool_id, fee_u64) in enumerate(ekubo_pools):
        ekubo_pool = _parse_ekubo_pool_state(
            results[ekubo_base + index],
            exchange_rate_wad=exchange_rate_wad,
            venue=venue,
            pool_id=pool_id,
            fee_u64=fee_u64,
        )
        pools.append(ekubo_pool)

    best = select_best_venue(pools)
    marginal_venue = None if best is None else best["venue"]
    marginal_cost = None if best is None else best["effective_cost_wad"]
    marginal_liq = 0 if best is None else best["liquidity"]
    if marginal_cost is None:
        marginal_spread_bps = None
    elif exchange_rate_wad >= marginal_cost:
        marginal_spread_bps = ((exchange_rate_wad - marginal_cost) * 10_000) // exchange_rate_wad
    else:
        marginal_spread_bps = -_ceil_div(
            (marginal_cost - exchange_rate_wad) * 10_000, exchange_rate_wad
        )
    if type(probe_size_reth_wei) is not int or probe_size_reth_wei <= 0:
        raise ValueError("probe_size_reth_wei must be a positive integer")
    ladder_sizes = tuple(sorted({*DEFAULT_LADDER_PROBE_SIZES_RETH_WEI, probe_size_reth_wei}))
    usable_depth_pools = [p for p in pools if p.get("usable", False) and p.get("tick_spacing")]
    ladder = build_venue_size_ladder(usable_depth_pools, exchange_rate_wad, ladder_sizes)
    probe_sel = next(entry for entry in ladder if entry.reth_out_wei == probe_size_reth_wei)
    exact_tick_decode: ExactTickLiquidityDecode | None = None
    tick_slice = results[base_total : base_total + extra_tick_count]
    if exact_tick_plan is not None:
        live_pools_map = {pool["venue"]: pool for pool in pools}
        exact_tick_decode = decode_exact_tick_liquidity_with_profiles(
            exact_tick_plan, tick_slice, live_pools=live_pools_map
        )
        tick_deltas_by_venue: dict[str, tuple[TickLiquidityDelta, ...]] = (
            exact_tick_decode.tick_deltas_by_venue
        )
    elif tick_probe_plan is not None:
        tick_deltas_by_venue = decode_adjacent_tick_probe_results(
            tick_probe_plan, tick_slice, pools
        )
    else:
        tick_deltas_by_venue = {}
    verified_minipools = (
        decode_minipool_withdrawal_results(
            minipool_withdrawals,
            results[base_total + extra_tick_count :],
        )
        if minipool_withdrawals
        else []
    )
    return {
        "pricing_block_number": expected_block,
        "exchange_rate_wad": exchange_rate_wad,
        "reth_total_collateral_wei": total_collateral_wei,
        "pools": pools,
        "best_dex_venue": marginal_venue,
        "best_dex_effective_cost_wad": marginal_cost,
        "best_dex_liquidity": marginal_liq,
        "marginal_best_dex_venue": marginal_venue,
        "marginal_best_dex_effective_cost_wad": marginal_cost,
        "marginal_spread_bps": marginal_spread_bps,
        "depth_best_dex_venue": probe_sel.selected_venue,
        "depth_best_dex_effective_cost_wad": probe_sel.effective_cost_wad,
        "depth_best_dex_liquidity": probe_sel.liquidity,
        "depth_spread_bps": probe_sel.spread_bps,
        "depth_all_venues_cross_tick": probe_sel.all_venues_cross_tick,
        "depth_venue_overrode_marginal": (
            marginal_venue is not None
            and probe_sel.selected_venue is not None
            and probe_sel.selected_venue != marginal_venue
        ),
        "venue_size_ladder": [entry.to_dict() for entry in ladder],
        "tick_deltas_by_venue": tick_deltas_by_venue,
        "exact_tick_decode": exact_tick_decode,
        "multitick_depth_loaded_venues": sorted(tick_deltas_by_venue.keys()),
        "multitick_ticks_loaded": sum(len(deltas) for deltas in tick_deltas_by_venue.values()),
        "verified_minipools": verified_minipools,
    }


def decode_block_header(raw: object) -> dict[str, Any]:
    """Strictly decode an ``eth_getBlockByNumber`` header."""
    if not isinstance(raw, dict):
        _malformed("block header must be an object")
    return {
        "block_number": _qty(raw.get("number"), "block.number"),
        "block_hash": _hash32(raw.get("hash"), "block.hash"),
        "parent_hash": _hash32(raw.get("parentHash"), "block.parentHash"),
        "timestamp": _qty(raw.get("timestamp"), "block.timestamp"),
        "base_fee_wei": _qty(raw.get("baseFeePerGas"), "block.baseFeePerGas"),
    }


def decode_tokens_burned_log(
    log: object, *, expected_block_number: int, expected_block_hash: str
) -> ObservedBurn:
    """Decode one rETH ``TokensBurned`` log; reject removed, foreign, or reorged logs."""
    if not isinstance(log, dict):
        _malformed("log must be an object")
    if "removed" in log and log["removed"] is not False:
        _malformed("removed (reorged) log rejected")
    if _address(log.get("address"), "log.address") != RETH_TOKEN:
        _malformed("log address is not rETH")
    block_number = _qty(log.get("blockNumber"), "log.blockNumber")
    if block_number != expected_block_number:
        _malformed(f"log blockNumber {block_number} != expected {expected_block_number}")
    block_hash = _hash32(log.get("blockHash"), "log.blockHash")
    if block_hash != expected_block_hash:
        raise ShadowMonitorFault(
            f"logs:{expected_block_number}",
            "ReorgDetected",
            f"log blockHash {block_hash} != header {expected_block_hash}",
        )
    topics = log.get("topics")
    if not isinstance(topics, list) or len(topics) != 2:
        _malformed("TokensBurned log must have exactly two topics")
    if _hash32(topics[0], "log.topic0") != TOKENS_BURNED_TOPIC0:
        _malformed("log topic0 is not TokensBurned")
    topic1 = _hash32(topics[1], "log.topic1")
    if topic1[2:26] != "0" * 24:
        _malformed("burner topic has nonzero high bytes")
    data = log.get("data")
    if not isinstance(data, str) or re.fullmatch(r"0x[0-9a-fA-F]{192}", data) is None:
        _malformed("TokensBurned data must be three 32-byte words")
    reth_wei = int(data[2:66], 16)
    eth_wei = int(data[66:130], 16)
    return ObservedBurn(
        burner="0x" + topic1[26:],
        reth_wei=reth_wei,
        eth_wei=eth_wei,
        tx_hash=_hash32(log.get("transactionHash"), "log.transactionHash"),
        tx_index=_qty(log.get("transactionIndex"), "log.transactionIndex"),
        log_index=_qty(log.get("logIndex"), "log.logIndex"),
    )


# --------------------------------------------------------------------------- transport & ledger


HttpPost = reth_public.HttpPost
validate_rpc_url = reth_public.validate_rpc_url


def make_http_post(client: httpx.Client) -> HttpPost:
    return reth_public.bounded_post(client, MAX_RESPONSE_BYTES, MalformedResponse)


class _ShadowRpc:
    """Ledger-reserved JSON-RPC lane that retains raw request/response bytes per call."""

    def __init__(
        self,
        root: Path,
        url: str,
        policy: BudgetPolicy,
        http_post: HttpPost,
        clock: Callable[[], int],
        sleep: Callable[[float], None],
        *,
        capture_burn_receipts: bool = False,
        capture_natural_swaps: bool = False,
    ) -> None:
        self.root = root
        self.url = url
        self.policies = (policy,)
        self.http_post = http_post
        self.clock = clock
        self.sleep = sleep
        self.capture_natural_swaps = capture_natural_swaps
        self.stop_paths: tuple[Path, ...] = (root / STOP_FILE_NAME,)
        self.allowed_methods = (
            ALLOWED_METHODS | {"eth_getTransactionReceipt"}
            if capture_burn_receipts
            else ALLOWED_METHODS
        )
        self.count = 0
        self.evidence: list[dict[str, Any]] = []

    def stop_requested(self) -> bool:
        return any(os.path.lexists(path) for path in self.stop_paths)

    def used(self) -> int:
        with RpcBudget(self.root / LEDGER_NAME, self.policies, read_only=True) as budget:
            return int(budget.counts()[SOURCE_ALIAS])

    def remaining(self) -> int:
        return self.policies[0].max_requests - self.used()

    def call(self, stage: str, method: str, params: list[object]) -> object:
        if method not in self.allowed_methods or _METHOD_SAFE_RE.fullmatch(method) is None:
            raise ShadowMonitorFault(stage, "MethodNotAllowed", method)

        def check_stop() -> None:
            if self.stop_requested():
                raise ShadowMonitorFault(stage, "StopRequested", "stopped before RPC request")

        try:
            while True:
                check_stop()
                with RpcBudget(
                    self.root / LEDGER_NAME, self.policies, require_existing=True
                ) as budget:
                    wait = budget.reserve_now(SOURCE_ALIAS, clock=self.clock, admission=check_stop)
                if not wait:
                    break
                self.sleep(wait / 1000 + 0.001)
        except ValueError as exc:
            raise ShadowMonitorFault(stage, "BudgetRefused", str(exc)) from exc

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
            raise ShadowMonitorFault(stage, "StopRequested", "stopped after reservation, no I/O")
        if transport_error is not None:
            raise ShadowMonitorFault(stage, "TransportError", type(transport_error).__name__)
        if status == 429:
            raise ShadowMonitorFault(stage, "RateLimited", "HTTP 429")
        if status != 200:
            raise ShadowMonitorFault(stage, "HttpStatus", f"HTTP {status}")
        return self._decode(stage, raw, call_id)

    def _decode(self, stage: str, raw: bytes, call_id: int) -> object:
        try:
            envelope = strict_json_loads(raw)
        except MalformedResponse as exc:
            raise ShadowMonitorFault(stage, "MalformedResponse", str(exc)) from exc
        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise ShadowMonitorFault(stage, "MalformedResponse", "not a JSON-RPC 2.0 object")
        if type(envelope.get("id")) is not int or envelope["id"] != call_id:
            raise ShadowMonitorFault(stage, "MalformedResponse", "JSON-RPC id mismatch")
        if "error" in envelope:
            error = envelope["error"]
            code = error.get("code") if isinstance(error, dict) else None
            raise ShadowMonitorFault(stage, "JsonRpcError", f"code {code!r}")
        if "result" not in envelope:
            raise ShadowMonitorFault(stage, "MalformedResponse", "missing result")
        return envelope["result"]


def _capture_burn_receipts(
    rpc: _ShadowRpc,
    header: Mapping[str, Any],
    header_raw: Mapping[str, Any],
    logs: list[dict[str, Any]],
    now: Callable[[], datetime],
) -> dict[str, dict[str, Any]]:
    """Fetch in first-log order, checking each receipt before the next request."""
    number = header["block_number"]
    stage = f"burn_receipts:{number}"
    headers = {number: header_raw}
    hashes = {number: header["block_hash"]}
    fees = {number: header["base_fee_wei"]}
    receipts: dict[str, dict[str, Any]] = {}
    try:
        groups = ordered_forward_transactions(headers=headers, logs=logs)
        if rpc.remaining() < len(groups) + int(rpc.capture_natural_swaps):
            raise ShadowMonitorFault(stage, "BudgetRefused", "insufficient budget for all receipts")
        previous_index = previous_end = -1
        for tx_hash, burns in groups.items():
            if (rpc.root / STOP_FILE_NAME).exists():
                raise ShadowMonitorFault(
                    stage, "StopRequested", "stopped before receipt collection"
                )
            raw = rpc.call(stage, "eth_getTransactionReceipt", [tx_hash])
            if not isinstance(raw, dict):
                _malformed("missing receipt result")
            receipts[tx_hash] = raw
            # The last receipt goes directly to the complete block check below.
            if len(receipts) < len(groups):
                index = burns[0]["tx_index"]
                panel_codec._parse_receipt(raw, tx_hash, number, hashes, fees)
                start, end = _receipt_range(raw, tx_hash, index, burns)
                if previous_index >= 0 and (
                    start <= previous_end
                    or (index == previous_index + 1 and start != previous_end + 1)
                ):
                    _malformed("conflicting receipt log ranges")
                previous_index, previous_end = index, end
        build_forward_panel(
            source=rpc.url,
            retrieved_at=now().astimezone(UTC).isoformat(),
            headers=headers,
            logs=logs,
            receipts=receipts,
        )
        return receipts
    except (TypeError, ValueError) as exc:
        raise ShadowMonitorFault(stage, "MalformedResponse", str(exc)) from exc


def _capture_natural_swaps(
    rpc: _ShadowRpc,
    header: Mapping[str, Any],
    header_raw: Mapping[str, Any],
    burn_receipts: Mapping[str, dict[str, Any]],
) -> None:
    """Cross-check both log queries and fetch only missing receipts, in swap order."""
    stage = f"natural_swaps:{header['block_number']}"
    try:
        query = natural_filter(header["block_hash"])
        logs = rpc.call(stage, "eth_getLogs", [query])
        transactions = natural_transactions(header_raw, logs, burn_receipts=burn_receipts)
        targets = set(transactions)
        missing = targets.difference(burn_receipts)
        if rpc.remaining() < len(missing):
            raise ShadowMonitorFault(
                stage, "BudgetRefused", "insufficient budget for all swap receipts"
            )

        block_receipts = dict(burn_receipts)
        for tx_hash in transactions:
            raw: object = burn_receipts.get(tx_hash)
            if tx_hash in missing:
                raw = rpc.call(stage, "eth_getTransactionReceipt", [tx_hash])
            if not isinstance(raw, dict):
                _malformed("missing natural swap receipt")
            events = validate_natural_receipt(header_raw, logs, tx_hash, raw)
            if not events or any(
                event["burn_in_receipt"] is not (tx_hash in burn_receipts) for event in events
            ):
                _malformed("swap receipt disagrees with burn query")
            block_receipts[tx_hash] = raw
        validate_block_receipt_ranges(block_receipts)
    except (TypeError, ValueError) as exc:
        raise ShadowMonitorFault(stage, "MalformedResponse", str(exc)) from exc


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _quote_time_ms(when: datetime) -> int:
    if when.utcoffset() is None:
        raise ValueError("direct quote capture requires a timezone-aware clock")
    elapsed = when.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return elapsed // timedelta(milliseconds=1)


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _noop_sleep(_: float) -> None:
    return None


def _load_valid_panel(panel_path: Path) -> BurnPanel:
    panel = load_burn_panel(panel_path)
    if panel.fault is not None:
        raise ValueError("panel carries a collector fault; refusing a partial panel")
    if not panel.burns:
        raise ValueError("panel has no burns")
    return panel


def _pool_json(pool: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(pool)
    for key in (
        "sqrt_price_x96",
        "sqrt_ratio_raw",
        "fixed_sqrt_ratio_x128",
        "fee_u64",
        "liquidity",
        "spot_rate_wad",
        "effective_cost_wad",
    ):
        if key in out and out[key] is not None:
            out[key] = str(out[key])
    return out


def _checkpoint_bytes(fields: Mapping[str, Any], cache: dict[str, list[bytes]]) -> bytes:
    """Seal an in-progress snapshot without re-encoding immutable block and RPC rows."""
    encoded: dict[str, bytes] = {}
    for key, value in fields.items():
        if key in cache:
            rows = cache[key]
            rows.extend(canonical_json(row) for row in value[len(rows) :])
            encoded[key] = b"".join((b"[", b",".join(rows), b"]"))
        else:
            encoded[key] = canonical_json(value)

    def render() -> bytes:
        # Match canonical_json(build_shadow_report(fields)) including key order.
        parts = [b"{"]
        for key in sorted(encoded):
            parts.extend((canonical_json(key), b":", encoded[key], b","))
        parts[-1] = b"}"
        return b"".join(parts)

    encoded["report_sha256"] = canonical_json(sha256_hex(render()))
    return render()


def _write_report(
    out_dir: Path,
    report: Mapping[str, Any],
    *,
    checkpoint: dict[str, list[bytes]] | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> bool:
    """Publish the safety snapshot first and the matching report last as the commit point."""
    raw = canonical_json(report) if checkpoint is None else _checkpoint_bytes(report, checkpoint)
    for name, payload in ((SAFETY_NAME, canonical_json(report["safety"])), (REPORT_NAME, raw)):
        with tempfile.NamedTemporaryFile(dir=out_dir, delete_on_close=False) as tmp:
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            if stop_requested is not None and stop_requested():
                return False
            os.replace(tmp.name, out_dir / name)
    return True


def _retain_direct_quote(path: Path, record: Mapping[str, Any]) -> None:
    """Publish only complete, synced JSON and never replace a previous observation."""
    if path.parent.is_symlink():
        raise OSError("refusing symlink direct quote directory")
    with tempfile.NamedTemporaryFile(dir=path.parent) as staged:
        staged.write(canonical_json(record))
        staged.flush()
        os.fsync(staged.fileno())
        os.link(staged.name, path)


def extract_direct_ticks_from_probe(
    plan: AdjacentTickProbePlan,
    subcall_results: Sequence[tuple[bool, bytes]],
    live_pools: Sequence[Mapping[str, Any]],
    *,
    max_ticks_per_pool: int = DEFAULT_MAX_TICKS_PER_POOL,
) -> dict[str, tuple[dict[str, Any], ...]]:
    """Decode descending verified tick entries per direct pool from an adjacent-tick probe."""
    if (
        type(max_ticks_per_pool) is not int
        or not MIN_TICKS_PER_POOL <= max_ticks_per_pool <= MAX_TICKS_PER_POOL
    ):
        raise ValueError(
            f"max_ticks_per_pool must be an integer in {MIN_TICKS_PER_POOL}..{MAX_TICKS_PER_POOL}"
        )
    if len(subcall_results) != len(plan.subcalls):
        raise ValueError(
            f"subcall_results length {len(subcall_results)} != plan subcalls {len(plan.subcalls)}"
        )
    live_by_venue: dict[str, Mapping[str, Any]] = {
        pool["venue"]: pool
        for pool in live_pools
        if isinstance(pool, Mapping)
        and pool.get("usable") is True
        and isinstance(pool.get("venue"), str)
    }
    result: dict[str, tuple[dict[str, Any], ...]] = dict.fromkeys(DIRECT_POOL_IDS, ())
    for spec in plan.venue_specs:
        if spec.pool_id is None or spec.pool_id not in result:
            continue
        live_pool = live_by_venue.get(spec.venue)
        if live_pool is None:
            continue
        live_spacing = live_pool.get("tick_spacing", spec.tick_spacing)
        live_orientation = live_pool.get("orientation", spec.orientation)
        if (
            type(live_spacing) is not int
            or live_spacing != spec.tick_spacing
            or live_orientation != "eth_reth"
            or spec.orientation != "eth_reth"
        ):
            continue
        min_tick, max_tick = (
            (EKUBO_MIN_TICK, EKUBO_MAX_TICK)
            if spec.protocol == "ekubo"
            else (UNISWAP_MIN_TICK, UNISWAP_MAX_TICK)
        )
        live_tick = live_pool.get("tick")
        live_liq = live_pool.get("liquidity")
        if (
            type(live_tick) is not int
            or not min_tick <= live_tick <= max_tick
            or type(live_liq) is not int
            or not 0 <= live_liq <= UINT128_MAX
        ):
            continue

        venue_slice = subcall_results[spec.subcall_start : spec.subcall_start + spec.subcall_count]
        decoded_by_tick: dict[int, DecodedTickLiquidity] = {}
        if spec.protocol == "univ4":
            for tick, (ok, raw) in zip(spec.probed_ticks, venue_slice, strict=True):
                if not ok:
                    continue
                try:
                    decoded_by_tick[tick] = decode_univ4_get_tick_liquidity_return(raw)
                except TypeError, ValueError:
                    continue
        elif spec.protocol == "ekubo" and spec.probed_ticks and venue_slice:
            ok, raw = venue_slice[0]
            if ok:
                try:
                    words = decode_ekubo_multi_sload_return(raw, len(spec.probed_ticks))
                except TypeError, ValueError:
                    words = ()
                for tick, word in zip(spec.probed_ticks, words, strict=True):
                    try:
                        decoded_by_tick[tick] = decode_ekubo_tick_info_word(word)
                    except TypeError, ValueError:
                        continue
        if not decoded_by_tick:
            continue

        live_bound = (live_tick // spec.tick_spacing) * spec.tick_spacing
        cur_liq = live_liq
        entries: list[dict[str, Any]] = []
        inconsistent = False
        for k in range(len(spec.probed_ticks)):
            expected_tick = live_bound - k * spec.tick_spacing
            if expected_tick < min_tick or expected_tick > max_tick:
                break
            decoded = decoded_by_tick.get(expected_tick)
            if decoded is None:
                break
            next_liq = cur_liq - decoded.liquidity_net
            if next_liq < 0 or next_liq > UINT128_MAX:
                inconsistent = True
                break
            cur_liq = next_liq
            if spec.protocol == "ekubo":
                entries.append(
                    {
                        "tick": expected_tick,
                        "liquidity_net": decoded.liquidity_net,
                        "initialized": decoded.initialized,
                    }
                )
            elif decoded.initialized:
                entries.append(
                    {
                        "tick": expected_tick,
                        "liquidity_net": decoded.liquidity_net,
                        "initialized": True,
                    }
                )
        if not inconsistent and entries:
            result[spec.pool_id] = tuple(entries[:max_ticks_per_pool])
    return result


def extract_direct_ticks_from_exact_decode(
    decoded: ExactTickLiquidityDecode,
    *,
    max_ticks_per_pool: int = DEFAULT_MAX_TICKS_PER_POOL,
) -> dict[str, tuple[dict[str, Any], ...]]:
    """Convert an ``ExactTickLiquidityDecode`` into descending per-direct-pool tick entries."""
    if (
        type(max_ticks_per_pool) is not int
        or not MIN_TICKS_PER_POOL <= max_ticks_per_pool <= MAX_TICKS_PER_POOL
    ):
        raise ValueError(
            f"max_ticks_per_pool must be an integer in {MIN_TICKS_PER_POOL}..{MAX_TICKS_PER_POOL}"
        )
    result: dict[str, tuple[dict[str, Any], ...]] = dict.fromkeys(DIRECT_POOL_IDS, ())
    for venue, pool_id in _DIRECT_VENUE_TO_POOL_ID.items():
        profile = decoded.depth_profiles.get(venue)
        if profile is None or not profile.tick_deltas:
            continue
        init_ticks = frozenset(profile.initialized_ticks)
        entries: list[dict[str, Any]] = []
        for delta in reversed(profile.tick_deltas):
            is_init = delta.tick in init_ticks
            if profile.protocol == "ekubo":
                entries.append(
                    {
                        "tick": delta.tick,
                        "liquidity_net": delta.liquidity_net,
                        "initialized": is_init,
                    }
                )
            elif is_init:
                entries.append(
                    {
                        "tick": delta.tick,
                        "liquidity_net": delta.liquidity_net,
                        "initialized": True,
                    }
                )
        if entries:
            result[pool_id] = tuple(entries[:max_ticks_per_pool])
    return result


def serialize_direct_ticks_by_pool(
    initialized_ticks_by_pool: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    """Serialize descending per-pool tick entries with decimal-string ``liquidity_net``."""
    return {
        pool_id: [
            {
                "tick": entry["tick"],
                "liquidity_net": str(entry["liquidity_net"]),
                "initialized": bool(entry["initialized"]),
            }
            for entry in initialized_ticks_by_pool.get(pool_id, ())
        ]
        for pool_id in DIRECT_POOL_IDS
    }


def _run_guarded_multicall(
    rpc: _ShadowRpc,
    stage: str,
    subcalls: Sequence[tuple[str, bool, bytes]],
    pricing_block: int,
    *,
    block_tag: object | None = None,
) -> list[tuple[bool, bytes]]:
    """Issue one block-pinned Multicall3 batch prefixed with ``getBlockNumber()`` verification."""
    guarded = [(MULTICALL3, False, SEL_GET_BLOCK_NUMBER), *subcalls]
    raw = rpc.call(
        stage,
        "eth_call",
        [
            {"to": MULTICALL3, "data": encode_aggregate3(guarded)},
            hex(pricing_block) if block_tag is None else block_tag,
        ],
    )
    try:
        decoded = decode_aggregate3_raw(raw, len(guarded))
    except MalformedResponse as exc:
        raise ShadowMonitorFault(stage, "MalformedResponse", str(exc)) from exc
    ok_block, raw_block = decoded[0]
    if not ok_block:
        raise ShadowMonitorFault(stage, "SubcallFailed", "getBlockNumber guard subcall failed")
    try:
        reported_block = _word_uint(raw_block, "getBlockNumber")
    except MalformedResponse as exc:
        raise ShadowMonitorFault(stage, "MalformedResponse", str(exc)) from exc
    if reported_block != pricing_block:
        raise ShadowMonitorFault(
            stage,
            "BlockNumberMismatch",
            f"eth_call at {pricing_block} reported {reported_block}",
        )
    return decoded[1:]


def default_shadow_policy(initial: VirtualInventoryLedger) -> InventoryRiskPolicy:
    return InventoryRiskPolicy(
        max_inventory_eth_wei=DEFAULT_MAX_INVENTORY_ETH_WEI,
        min_dust_sentinel_wei=initial.min_dust_sentinel_wei,
        target_rebal_base_fee_wei=initial.rebalance_base_fee_ceiling_wei,
    )


def block_evidence_sha256(config: Mapping[str, Any], entries: Sequence[Mapping[str, Any]]) -> str:
    """Commit the requested length per window, without fixing the length of later windows."""
    if "window_evidence_schema" not in config:
        return sha256_hex(canonical_json(entries))  # Historical and non-synchronous capture.
    if config["window_evidence_schema"] != WINDOW_EVIDENCE:
        raise ValueError("unsupported forward window evidence")
    return sha256_hex(
        canonical_json(
            {"schema": WINDOW_EVIDENCE, "max_blocks": config["max_blocks"], "requests": entries}
        )
    )


def journal_configuration(
    source: str,
    panel_sha256: str,
    config: Mapping[str, Any],
    shadow_config: RethShadowConfig,
    gas_profile: GasProfile,
) -> dict[str, object]:
    """Bind capture and replay to the same guard inputs, excluding per-window RPC limits."""
    return {
        "chain_id": CHAIN_ID,
        "panel": panel_sha256,
        "source": source,
        "shadow": asdict(shadow_config),
        "pricing_mode": config["pricing_mode"],
        "v4_orientation": config["v4_orientation"],
        "minipool_count": config["minipool_count"],
        "eth_price_usd_micros": config["eth_price_usd_micros"],
        "size_aware_pricing": config["size_aware_pricing"],
        "probe_size_reth_wei": int(config["probe_size_reth_wei"]),
        "read_adjacent_ticks": config["read_adjacent_ticks"],
        "adjacent_tick_steps": config["adjacent_tick_steps"],
        "gas": asdict(gas_profile),
        "use_lower_bound": config["use_lower_bound"],
        "bribe_model": config.get("bribe_trace_sha256"),
        "bribe_quantile": config.get("bribe_quantile", "p50"),
        "capture_burn_receipts": config.get("capture_burn_receipts", False),
        "direct_plan": config.get("direct_quote_plan"),
        **({"slot_poll": config["slot_poll"]} if "slot_poll" in config else {}),
        "capture_natural_swaps": config.get("capture_natural_swaps", False),
        **(
            {"capture_parent_minipool_quotes": True}
            if config.get("capture_parent_minipool_quotes") is True
            else {}
        ),
        **(
            {"revalidate_bitmap_on_minipool_block": True}
            if config.get("revalidate_bitmap_on_minipool_block") is True
            else {}
        ),
    }


def run_live_shadow(
    panel_path: Path,
    out_dir: Path,
    *,
    rpc_url: str = DEFAULT_RPC_URL,
    max_blocks: int = 15,
    max_requests: int = 60,
    poll_interval_s: float = 6.0,
    slot_poll_offset_ms: int | None = None,
    min_interval_ms: int = 200,
    eth_price_usd: str = "3000",
    minipool_count: int = 1,
    pricing_mode: str = "pre_state",
    v4_orientation: str = "eth_reth",
    capture_direct_quotes: bool = False,
    direct_quote_sizes_wei: tuple[int, ...] | None = None,
    direct_quote_mode: str = DIRECT_QUOTE_MODE_SINGLE_TICK,
    direct_quote_max_ticks_per_pool: int = DEFAULT_MAX_TICKS_PER_POOL,
    capture_parent_minipool_quotes: bool = False,
    revalidate_bitmap_on_minipool_block: bool = False,
    capture_burn_receipts: bool = False,
    capture_natural_swaps: bool = False,
    use_lower_bound: bool = True,
    bribe_traces_path: Path | None = None,
    bribe_quantile: str = "p50",
    inventory_gas_override: int | None = None,
    atomic_gas_override: int | None = None,
    use_rust_kernel: bool = False,
    rust_bridge: RethBurnKernelBridge | None = None,
    size_aware_pricing: bool = True,
    probe_size_reth_wei: int = DEFAULT_PROBE_SIZE_RETH_WEI,
    enable_split_routing: bool = True,
    read_adjacent_ticks: bool = True,
    adjacent_tick_steps: int = DEFAULT_ADJACENT_TICK_STEPS,
    split_extra_leg_gas: int = DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS,
    rust_split_mode: str | None = None,
    rust_split_bridge: ClSplitKernelBridge | None = None,
    rust_bitmap_bridge: TickBitmapKernelBridge | None = None,
    bitmap_refresh_blocks: int = DEFAULT_BITMAP_REFRESH_BLOCKS,
    bitmap_words_per_venue: int = DEFAULT_BITMAP_WORDS_PER_VENUE,
    bitmap_max_ticks_per_venue: int = DEFAULT_BITMAP_MAX_TICKS_PER_VENUE,
    bitmap_ekubo_steps: int = DEFAULT_BITMAP_EKUBO_STEPS,
    resume_safety: Path | None = None,
    initial_ledger: VirtualInventoryLedger | None = None,
    policy: InventoryRiskPolicy | None = None,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep: Callable[[float], None] | None = None,
    now: Callable[[], datetime] = _utc_now,
    emit_line: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Run the bounded read-only Ethereum Mainnet rETH burn shadow monitor."""
    validate_rpc_url(rpc_url)
    if type(max_blocks) is not int or not 1 <= max_blocks <= 10_000:
        raise ValueError("max_blocks must be an integer in 1..10000")
    if type(max_requests) is not int or not 1 <= max_requests <= 1_000_000:
        raise ValueError("max_requests must be an integer in 1..1000000")
    if not isinstance(poll_interval_s, (int, float)) or isinstance(poll_interval_s, bool):
        raise TypeError("poll_interval_s must be a non-negative number")
    if not math.isfinite(poll_interval_s) or poll_interval_s < 0:
        raise ValueError("poll_interval_s must be finite and >= 0")
    if type(minipool_count) is not int or not 0 <= minipool_count <= MAX_MINIPOOL_COUNT:
        raise ValueError(f"minipool_count must be an integer in 0..{MAX_MINIPOOL_COUNT}")
    if pricing_mode not in ("pre_state", "block"):
        raise ValueError("pricing_mode must be 'pre_state' or 'block'")
    if v4_orientation not in ("eth_reth", "reth_weth"):
        raise ValueError("v4_orientation must be 'eth_reth' or 'reth_weth'")
    if not isinstance(capture_direct_quotes, bool):
        raise TypeError("capture_direct_quotes must be a bool")
    if type(direct_quote_mode) is not str or direct_quote_mode not in DIRECT_QUOTE_MODES:
        raise ValueError(f"direct_quote_mode must be one of {', '.join(DIRECT_QUOTE_MODES)}")
    if (
        type(direct_quote_max_ticks_per_pool) is not int
        or not MIN_TICKS_PER_POOL <= direct_quote_max_ticks_per_pool <= MAX_TICKS_PER_POOL
    ):
        raise ValueError(
            f"direct_quote_max_ticks_per_pool must be an integer in "
            f"{MIN_TICKS_PER_POOL}..{MAX_TICKS_PER_POOL}"
        )
    if direct_quote_mode == DIRECT_QUOTE_MODE_SINGLE_TICK:
        if capture_direct_quotes and (
            pricing_mode != "block" or v4_orientation != "eth_reth" or bitmap_refresh_blocks != 0
        ):
            raise ValueError(
                "capture_direct_quotes requires pricing_mode='block', v4_orientation='eth_reth' "
                "and bitmap_refresh_blocks=0"
            )
    else:
        if not capture_direct_quotes:
            raise ValueError("direct_quote_mode='multitick' requires capture_direct_quotes=True")
        if pricing_mode != "block" or v4_orientation != "eth_reth":
            raise ValueError(
                "capture_direct_quotes requires pricing_mode='block' and v4_orientation='eth_reth'"
            )
        if direct_quote_sizes_wei is None:
            raise ValueError("direct_quote_mode='multitick' requires direct_quote_sizes_wei")
    if not isinstance(use_rust_kernel, bool):
        raise TypeError("use_rust_kernel must be a bool")
    if not isinstance(size_aware_pricing, bool):
        raise TypeError("size_aware_pricing must be a bool")
    if not isinstance(enable_split_routing, bool):
        raise TypeError("enable_split_routing must be a bool")
    if not isinstance(read_adjacent_ticks, bool):
        raise TypeError("read_adjacent_ticks must be a bool")
    if direct_quote_mode == DIRECT_QUOTE_MODE_MULTITICK and not (
        read_adjacent_ticks or (type(bitmap_refresh_blocks) is int and bitmap_refresh_blocks > 0)
    ):
        raise ValueError(
            "direct_quote_mode='multitick' requires read_adjacent_ticks=True or "
            "bitmap_refresh_blocks > 0"
        )
    if (
        type(adjacent_tick_steps) is not int
        or not MIN_ADJACENT_TICK_STEPS <= adjacent_tick_steps <= MAX_ADJACENT_TICK_STEPS
    ):
        raise ValueError(
            f"adjacent_tick_steps must be an integer in "
            f"{MIN_ADJACENT_TICK_STEPS}..{MAX_ADJACENT_TICK_STEPS}"
        )
    if type(probe_size_reth_wei) is not int or probe_size_reth_wei <= 0:
        raise ValueError("probe_size_reth_wei must be a positive integer")
    if capture_direct_quotes and probe_size_reth_wei >= 1 << 127:
        raise ValueError("capture_direct_quotes requires probe_size_reth_wei below 2**127")
    direct_plan = None
    if direct_quote_sizes_wei is not None:
        if not capture_direct_quotes:
            raise ValueError("direct_quote_sizes_wei requires capture_direct_quotes")
        if direct_quote_mode == DIRECT_QUOTE_MODE_MULTITICK:
            direct_plan = multitick_ladder_plan(
                probe_size_reth_wei,
                direct_quote_sizes_wei,
                max_ticks_per_pool=direct_quote_max_ticks_per_pool,
            )
        else:
            direct_plan = ladder_plan(probe_size_reth_wei, direct_quote_sizes_wei)
    if type(capture_parent_minipool_quotes) is not bool:
        raise TypeError("capture_parent_minipool_quotes must be a bool")
    if capture_parent_minipool_quotes and (
        not capture_direct_quotes
        or direct_quote_sizes_wei is None
        or pricing_mode != "block"
        or v4_orientation != "eth_reth"
    ):
        raise ValueError(
            "capture_parent_minipool_quotes requires capture_direct_quotes=True, "
            "direct_quote_sizes_wei, pricing_mode='block', and v4_orientation='eth_reth'"
        )
    if type(revalidate_bitmap_on_minipool_block) is not bool:
        raise ValueError("revalidate_bitmap_on_minipool_block must be a bool")
    if revalidate_bitmap_on_minipool_block and (
        not capture_parent_minipool_quotes
        or type(bitmap_refresh_blocks) is not int
        or bitmap_refresh_blocks <= 0
    ):
        raise ValueError(
            "revalidate_bitmap_on_minipool_block requires capture_parent_minipool_quotes=True "
            "and bitmap_refresh_blocks > 0"
        )
    if not isinstance(capture_burn_receipts, bool):
        raise TypeError("capture_burn_receipts must be a bool")
    if capture_burn_receipts and direct_plan is None:
        raise ValueError(
            "capture_burn_receipts requires direct_quote_sizes_wei and capture_direct_quotes"
        )
    if type(capture_natural_swaps) is not bool:
        raise TypeError("capture_natural_swaps must be a bool")
    if capture_natural_swaps and (
        not capture_burn_receipts or direct_quote_mode != DIRECT_QUOTE_MODE_MULTITICK
    ):
        raise ValueError(
            "capture_natural_swaps requires capture_burn_receipts and direct_quote_mode='multitick'"
        )
    pacing = {}
    if slot_poll_offset_ms is not None:
        if not capture_natural_swaps:
            raise ValueError("slot polling requires natural swap capture")
        pacing = {"slot_poll": slot_policy(slot_poll_offset_ms, poll_interval_s)}
    if rust_bridge is not None and not callable(getattr(rust_bridge, "evaluate_reth_burn", None)):
        raise TypeError("rust_bridge must provide a callable evaluate_reth_burn method")
    if rust_split_bridge is not None and not callable(
        getattr(rust_split_bridge, "optimize_cl_split", None)
    ):
        raise TypeError("rust_split_bridge must provide a callable optimize_cl_split method")
    if rust_bitmap_bridge is not None and not callable(
        getattr(rust_bitmap_bridge, "scan_tick_bitmaps", None)
    ):
        raise TypeError("rust_bitmap_bridge must provide a callable scan_tick_bitmaps method")
    if type(split_extra_leg_gas) is not int or split_extra_leg_gas < 0:
        raise ValueError("split_extra_leg_gas must be a strict integer >= 0")
    if rust_split_mode is not None and rust_split_mode not in RUST_SPLIT_MODES:
        raise ValueError(f"rust_split_mode must be one of {', '.join(RUST_SPLIT_MODES)}")
    # Fail closed before any I/O: parity/primary require --use-rust-kernel and split routing.
    shadow_config = RethShadowConfig.from_flags(
        use_rust_kernel=use_rust_kernel,
        enable_split_routing=enable_split_routing,
        split_extra_leg_gas=split_extra_leg_gas,
        rust_split_mode=rust_split_mode,
        bitmap_refresh_blocks=bitmap_refresh_blocks,
        bitmap_words_per_venue=bitmap_words_per_venue,
        bitmap_max_ticks_per_venue=bitmap_max_ticks_per_venue,
        bitmap_ekubo_steps=bitmap_ekubo_steps,
    )
    if shadow_config.bitmap_enabled and v4_orientation != "eth_reth":
        raise ValueError("bitmap discovery requires v4_orientation='eth_reth'")
    checked_bribe_quantile = BribeQuantile(bribe_quantile)

    eth_price_usd_micros = parse_decimal_units(eth_price_usd, 6, "--eth-price-usd")
    if eth_price_usd_micros <= 0:
        raise ValueError("--eth-price-usd must be positive")

    active_rust_bridge: RethBurnKernelBridge | None = None
    if use_rust_kernel:
        active_rust_bridge = FastpathBridge() if rust_bridge is None else rust_bridge
    active_split_bridge: ClSplitKernelBridge | None = None
    if shadow_config.rust_split_mode != RUST_SPLIT_MODE_OFF:
        if rust_split_bridge is not None:
            active_split_bridge = rust_split_bridge
        elif active_rust_bridge is not None and callable(
            getattr(active_rust_bridge, "optimize_cl_split", None)
        ):
            active_split_bridge = cast(ClSplitKernelBridge, active_rust_bridge)
        else:
            active_split_bridge = FastpathBridge()
        # Raises FastpathCallError when the library lacks oasis_optimize_cl_split_json
        # (and preflights oasis_optimize_cl_split_ladder_json when exposed).
        preflight_rust_split_bridge(active_split_bridge)

    active_bitmap_bridge: TickBitmapKernelBridge | None = None
    if shadow_config.bitmap_enabled and use_rust_kernel:
        if rust_bitmap_bridge is not None:
            active_bitmap_bridge = rust_bitmap_bridge
        elif active_rust_bridge is not None and supports_rust_bitmap_scan(active_rust_bridge):
            active_bitmap_bridge = cast(TickBitmapKernelBridge, active_rust_bridge)
        elif active_split_bridge is not None and supports_rust_bitmap_scan(active_split_bridge):
            active_bitmap_bridge = cast(TickBitmapKernelBridge, active_split_bridge)

    budget_policy = BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms)
    panel = _load_valid_panel(panel_path)
    win_model = fit_win_model(panel)
    bribe_model: BribeModel | None = (
        None if bribe_traces_path is None else fit_bribe_model(load_bribe_traces(bribe_traces_path))
    )
    gas_profile, gas_profile_source = select_shadow_gas_profile(
        panel,
        minipool_count,
        inventory_gas_override=inventory_gas_override,
        atomic_gas_override=atomic_gas_override,
    )

    start_ledger = VirtualInventoryLedger() if initial_ledger is None else initial_ledger
    risk_policy = default_shadow_policy(start_ledger) if policy is None else policy

    journal_path = out_dir / JOURNAL_NAME if resume_safety is None else resume_safety
    pending = journal_path.parent / PENDING_WINDOW
    if resume_safety is not None and os.path.lexists(pending):
        raise ValueError("unfinished forward window on the original safety journal")
    if out_dir.is_symlink():
        raise ValueError(f"refusing symlink output directory: {out_dir}")
    if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
        raise FileExistsError(f"output directory must be new or empty: {out_dir}")
    if direct_plan is not None:
        # Commit the sizes and algorithm before opening the ledger or observing a head.
        out_dir.mkdir(parents=True, exist_ok=True)
        _retain_direct_quote(out_dir / DIRECT_PLAN_NAME, direct_plan)
        (out_dir / DIRECT_QUOTES_DIR).mkdir()
    (out_dir / "rpc").mkdir(parents=True, exist_ok=True)
    ledger_path = out_dir / LEDGER_NAME
    if ledger_path.exists():
        raise FileExistsError("refusing to reuse an existing RPC ledger")
    with RpcBudget(ledger_path, (budget_policy,)):
        pass

    # Zero sleeps automatically when a synthetic transport is injected in tests.
    effective_sleep: Callable[[float], None]
    if sleep is not None:
        effective_sleep = sleep
    elif http_post is not None:
        effective_sleep = _noop_sleep
    else:
        effective_sleep = time.sleep

    started_at = now()
    evaluations: list[BlockShadowEvaluation] = []
    block_records: list[dict[str, Any]] = []
    current_ledger = start_ledger
    fault: dict[str, str] | None = None
    stop_reason = "in_progress"
    checkpoint: dict[str, list[bytes]] = {"blocks": [], "evidence": []}
    polls_made = 0
    last_block_number: int | None = None
    last_block_hash: str | None = None
    last_header: dict[str, Any] | None = None
    seen_block_hashes: set[str] = set()
    seen_transactions: set[str] = set()
    last_anchor_ticks: dict[str, int] = {}
    last_ekubo_tick: int | None = None
    bitmap_cache = BitmapTickCache()

    report_config: dict[str, Any] = {
        **pacing,
        "max_blocks": max_blocks,
        "max_requests": max_requests,
        "min_interval_ms": min_interval_ms,
        "eth_price_usd": eth_price_usd,
        "eth_price_usd_micros": eth_price_usd_micros,
        "minipool_count": minipool_count,
        "pricing_mode": pricing_mode,
        "v4_orientation": v4_orientation,
        **({"capture_direct_quotes": True} if capture_direct_quotes else {}),
        **({"direct_quote_plan": direct_plan} if direct_plan is not None else {}),
        **(
            {
                "direct_quote_mode": DIRECT_QUOTE_MODE_MULTITICK,
                "direct_quote_max_ticks_per_pool": direct_quote_max_ticks_per_pool,
            }
            if direct_quote_mode == DIRECT_QUOTE_MODE_MULTITICK
            else {}
        ),
        **({"capture_parent_minipool_quotes": True} if capture_parent_minipool_quotes else {}),
        **(
            {"revalidate_bitmap_on_minipool_block": True}
            if revalidate_bitmap_on_minipool_block
            else {}
        ),
        **(
            {"capture_burn_receipts": True, "window_evidence_schema": WINDOW_EVIDENCE}
            if capture_burn_receipts
            else {}
        ),
        **({"capture_natural_swaps": True} if capture_natural_swaps else {}),
        "use_lower_bound": use_lower_bound,
        "gas_profile_source": gas_profile_source,
        "atomic_gas": gas_profile.atomic_gas,
        "inventory_gas": gas_profile.inventory_gas,
        **(
            {"inventory_gas_override": inventory_gas_override}
            if inventory_gas_override is not None
            else {}
        ),
        **({"atomic_gas_override": atomic_gas_override} if atomic_gas_override is not None else {}),
        **(
            {"bribe_quantile": checked_bribe_quantile.value}
            if bribe_model is None and checked_bribe_quantile.value != "p50"
            else {}
        ),
        "bribe_source": ("empirical_traces" if bribe_model is not None else "static_share"),
        **(
            {
                "bribe_trace_sha256": bribe_model.trace_sha256,
                "bribe_quantile": checked_bribe_quantile.value,
                "bribe_traces_used": bribe_model.traces_used,
            }
            if bribe_model is not None
            else {}
        ),
        "rebalance_gas": DEFAULT_REBALANCE_GAS,
        "multicall3": MULTICALL3,
        "reth": RETH_TOKEN,
        "weth": WETH,
        "univ3_pools": [{"venue": v, "address": a, "fee_pips": f} for v, a, f in UNIV3_POOLS],
        "univ4_state_view": UNIV4_STATE_VIEW,
        "univ4_pools": [{"venue": venue, "pool_id": pool_id} for venue, pool_id in UNIV4_POOLS],
        "ekubo_core": EKUBO_CORE,
        "ekubo_pools": [
            {"venue": venue, "pool_id": pool_id, "fee_u64": str(fee_u64)}
            for venue, pool_id, fee_u64 in EKUBO_POOLS
        ],
        "use_rust_kernel": use_rust_kernel,
        "size_aware_pricing": size_aware_pricing,
        "enable_split_routing": enable_split_routing,
        "read_adjacent_ticks": read_adjacent_ticks,
        "adjacent_tick_steps": adjacent_tick_steps,
        "probe_size_reth_wei": str(probe_size_reth_wei),
        "split_extra_leg_gas": shadow_config.split_extra_leg_gas,
        "rust_split_mode": shadow_config.rust_split_mode,
        "rust_split_mode_requested": rust_split_mode,
        "bitmap_refresh_blocks": shadow_config.bitmap_refresh_blocks,
        "bitmap_words_per_venue": shadow_config.bitmap_words_per_venue,
        "bitmap_max_ticks_per_venue": shadow_config.bitmap_max_ticks_per_venue,
        "bitmap_ekubo_steps": shadow_config.bitmap_ekubo_steps,
        **(
            {"rust_kernel_lib_path": str(active_rust_bridge.lib_path)}
            if isinstance(active_rust_bridge, FastpathBridge)
            else {}
        ),
        **(
            {"rust_split_lib_path": str(active_split_bridge.lib_path)}
            if isinstance(active_split_bridge, FastpathBridge)
            else {}
        ),
        **(
            {"rust_bitmap_lib_path": str(active_bitmap_bridge.lib_path)}
            if isinstance(active_bitmap_bridge, FastpathBridge)
            else {}
        ),
        "tokens_burned_topic0": TOKENS_BURNED_TOPIC0,
    }

    def _assemble_report() -> dict[str, Any]:
        finished_at = now()
        summary = summarize_shadow_evaluations(
            evaluations,
            start_ledger=start_ledger,
            end_ledger=current_ledger,
            tracked_burner=TRACKED_BURNER_ADDRESS,
            small_burn_threshold_reth_wei=DEFAULT_SMALL_BURN_THRESHOLD_RETH_WEI,
            split_extra_leg_gas=shadow_config.split_extra_leg_gas,
            rust_split_mode=shadow_config.rust_split_mode,
            bitmap_refresh_blocks=shadow_config.bitmap_refresh_blocks,
        )
        if revalidate_bitmap_on_minipool_block:
            summary["bitmap_minipool_revalidation_count"] = sum(
                1
                for ev in evaluations
                if ev.bitmap_refresh_reason == BITMAP_REFRESH_REASON_MINIPOOL_PARENT_TRIGGER
            )
        return {
            "schema": SHADOW_REPORT_SCHEMA,
            "chain_id": CHAIN_ID,
            "source": rpc_url,
            "source_alias": SOURCE_ALIAS,
            "panel_sha256": panel.panel_sha256,
            "started_at": started_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "retrieved_at": finished_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "stop_reason": stop_reason,
            "fault": fault,
            "requests_used": rpc.used(),
            "request_cap": max_requests,
            "polls_made": polls_made,
            "rpc_cost_usd": "0",
            "config": report_config,
            "model": {
                "prior_wins_ppm": win_model.prior_wins_ppm,
                "prior_strength": win_model.prior_strength,
                "min_trials": win_model.min_trials,
                "burns_used": win_model.burns_used,
                "burns_missing_base_fee": win_model.burns_missing_base_fee,
            },
            "safety": journal.report(),
            "summary": summary,
            "blocks": block_records,
            "evidence": rpc.evidence,
            "execution_eligible": False,
            "release_permitted": False,
        }

    journal = ShadowJournal(
        journal_path,
        resume=resume_safety is not None,
        initial=start_ledger,
        policy=risk_policy,
        configuration=journal_configuration(
            rpc_url,
            panel.panel_sha256,
            report_config,
            shadow_config,
            gas_profile,
        ),
    )
    client: httpx.Client | None = None
    marker = None
    sealed = False
    try:
        current_ledger = start_ledger = journal.book.ledger
        last_block_number = journal.book.block
        last_block_hash = journal.book.block_hash
        if http_post is None:
            client = httpx.Client(timeout=30.0, follow_redirects=False)
            poster = make_http_post(client)
        else:
            poster = http_post
        rpc = _ShadowRpc(
            out_dir,
            rpc_url,
            budget_policy,
            poster,
            clock,
            effective_sleep,
            capture_burn_receipts=capture_burn_receipts,
            capture_natural_swaps=capture_natural_swaps,
        )

        rpc.stop_paths = (out_dir / STOP_FILE_NAME, journal.path.parent / STOP_FILE_NAME)
        if capture_burn_receipts:
            # Recheck under the exclusive journal lock, before reserving any request.
            # An abnormal exit must block resume even from a different output directory.
            with pending.open("xb") as stream:
                marker = os.fstat(stream.fileno())
        try:
            prior_status = journal.book.guard.status
            if prior_status == "stopped" or rpc.stop_requested():
                raise ShadowMonitorFault("safety", "StopRequested", "operator stop latched")
            if prior_status == "locked":
                raise ShadowMonitorFault("safety", "SafetyLocked", "journal integrity halt")
            chain_raw = rpc.call("chain_id", "eth_chainId", [])
            try:
                chain_id = _qty(chain_raw, "eth_chainId")
            except MalformedResponse as exc:
                raise ShadowMonitorFault("chain_id", "MalformedResponse", str(exc)) from exc
            if chain_id != CHAIN_ID:
                raise ShadowMonitorFault("chain_id", "ChainIdMismatch", f"chain {chain_id}")

            while len(evaluations) < max_blocks:
                if rpc.stop_requested():
                    journal.lock("operator_stop", stop=True)
                    stop_reason = "stop_file"
                    break
                if rpc.remaining() < 1:
                    if capture_burn_receipts:
                        raise ShadowMonitorFault("poll_head", "BudgetRefused", "budget exhausted")
                    stop_reason = "budget_exhausted"
                    break

                polls_made += 1
                header_raw = rpc.call("poll_head", "eth_getBlockByNumber", ["latest", False])
                header_evidence_id = rpc.count
                try:
                    header = decode_block_header(header_raw)
                    if capture_burn_receipts:
                        if not isinstance(header_raw, dict):
                            _malformed("missing block header")
                        ordered_forward_transactions(
                            headers={header["block_number"]: header_raw}, logs=[]
                        )
                        header["transactions"] = tuple(
                            tx.lower() for tx in header_raw["transactions"]
                        )
                    if capture_parent_minipool_quotes:
                        header["minipool_withdrawals"] = extract_block_withdrawals(header_raw)
                except (TypeError, ValueError) as exc:
                    raise ShadowMonitorFault("poll_head", "MalformedResponse", str(exc)) from exc

                block_number: int = header["block_number"]
                block_hash: str = header["block_hash"]
                parent_hash: str = header["parent_hash"]

                if block_number <= panel.to_block:
                    raise ShadowMonitorFault(
                        "poll_head", "MalformedResponse", "head overlaps model training window"
                    )
                if last_block_number is not None:
                    if block_number < last_block_number:
                        raise ShadowMonitorFault(
                            "poll_head",
                            "StaleHead",
                            f"head regressed {block_number} < {last_block_number}",
                        )
                    if block_number == last_block_number:
                        if (
                            block_hash != last_block_hash
                            or (last_header is not None and header != last_header)
                            or (
                                last_header is None
                                and header["timestamp"] != journal.book.timestamp
                            )
                        ):
                            raise ShadowMonitorFault(
                                "poll_head",
                                "ReorgDetected",
                                f"block {block_number} hash changed"
                                if block_hash != last_block_hash
                                else f"block {block_number} header changed",
                            )
                        if slot_poll_offset_ms is not None:
                            wait_for_poll(
                                clock() + round(poll_interval_s * 1000),
                                clock,
                                effective_sleep,
                                rpc.stop_requested,
                            )
                        elif poll_interval_s > 0:
                            effective_sleep(poll_interval_s)
                        continue
                    if capture_burn_receipts and block_number != last_block_number + 1:
                        raise ShadowMonitorFault(
                            "poll_head", "BlockGap", "nonconsecutive receipt window"
                        )
                    if last_header is not None and header["timestamp"] <= last_header["timestamp"]:
                        raise ShadowMonitorFault(
                            "poll_head", "StaleHead", "nonincreasing timestamp"
                        )
                    if block_number == last_block_number + 1 and parent_hash != last_block_hash:
                        raise ShadowMonitorFault(
                            "poll_head",
                            "ReorgDetected",
                            f"block {block_number} parentHash != previous head hash",
                        )

                if capture_burn_receipts:
                    # Identical head polls have already been skipped. A new height must
                    # not reuse any earlier block (including the first parent) or tx.
                    if last_header is None:
                        seen_block_hashes.add(parent_hash)
                    if block_hash in seen_block_hashes or not seen_transactions.isdisjoint(
                        header["transactions"]
                    ):
                        raise ShadowMonitorFault(
                            "poll_head", "ReorgDetected", "repeated block or transaction hash"
                        )
                    seen_block_hashes.add(block_hash)
                    seen_transactions.update(header["transactions"])

                scheduled_bitmap_reason: str | None = (
                    bitmap_cache.scheduled_refresh_reason(
                        len(evaluations), shadow_config.bitmap_refresh_blocks
                    )
                    if shadow_config.bitmap_enabled
                    else None
                )
                log_calls = 1 + int(capture_natural_swaps)
                min_block_calls = 1 + log_calls
                if scheduled_bitmap_reason is not None:
                    min_block_calls += BITMAP_REFRESH_RPC_CALLS
                if rpc.remaining() < min_block_calls:
                    if capture_burn_receipts:
                        raise ShadowMonitorFault(
                            "poll_head", "BudgetRefused", "insufficient block read budget"
                        )
                    stop_reason = "budget_exhausted_before_block_reads"
                    break

                last_block_number = block_number
                last_block_hash = block_hash
                last_header = header

                pricing_block = (
                    block_number - 1
                    if pricing_mode == "pre_state" and block_number >= 1
                    else block_number
                )
                tick_probe_plan: AdjacentTickProbePlan | None = None
                piggyback_exact_plan: ExactTickLiquidityPlan | None = None
                if shadow_config.bitmap_enabled:
                    # Exact tickBitmap caching supersedes blind +/-K probes on bitmap blocks.
                    if scheduled_bitmap_reason is None and bitmap_cache.populated:
                        piggyback_exact_plan = bitmap_cache.build_piggyback_plan(
                            ekubo_tick=last_ekubo_tick,
                            ekubo_steps=shadow_config.bitmap_ekubo_steps,
                        )
                elif read_adjacent_ticks:
                    tick_probe_plan = build_adjacent_tick_probe_plan(
                        last_anchor_ticks or None,
                        steps_per_venue=adjacent_tick_steps,
                        v4_orientation=v4_orientation,
                    )
                minipool_withdrawals: tuple[tuple[str, int], ...] = (
                    header["minipool_withdrawals"] if capture_parent_minipool_quotes else ()
                )
                subcalls = build_block_subcalls(
                    v4_pools=UNIV4_POOLS,
                    ekubo_pools=EKUBO_POOLS,
                    tick_probe_plan=tick_probe_plan,
                    exact_tick_plan=piggyback_exact_plan,
                    minipool_withdrawals=minipool_withdrawals,
                )
                stage_state = f"block_state:{block_number}"
                block_tag = {
                    "blockHash": parent_hash if pricing_block < block_number else block_hash,
                    "requireCanonical": True,
                }
                call_raw = rpc.call(
                    stage_state,
                    "eth_call",
                    [{"to": MULTICALL3, "data": encode_aggregate3(subcalls)}, block_tag],
                )
                state_evidence_id = rpc.count
                direct_capture: dict[str, Any] | None = None
                try:
                    decoded_subcalls = decode_aggregate3_raw(call_raw, len(subcalls))
                    state = parse_multicall_state(
                        pricing_block,
                        decoded_subcalls,
                        v4_pools=UNIV4_POOLS,
                        v4_orientation=v4_orientation,
                        ekubo_pools=EKUBO_POOLS,
                        probe_size_reth_wei=probe_size_reth_wei,
                        tick_probe_plan=tick_probe_plan,
                        exact_tick_plan=piggyback_exact_plan,
                        minipool_withdrawals=minipool_withdrawals,
                    )
                    if capture_direct_quotes and direct_quote_mode == DIRECT_QUOTE_MODE_SINGLE_TICK:
                        # Finish pricing every predeclared size before timestamping the capture.
                        direct_capture = {
                            "header_evidence_id": header_evidence_id,
                            "state_evidence_id": state_evidence_id,
                            "quotes": direct_quotes_for_size(state["pools"], probe_size_reth_wei),
                        }
                        if direct_plan is not None:
                            direct_capture["ladder"] = build_ladder(state["pools"], direct_plan)
                        if capture_parent_minipool_quotes:
                            direct_capture["parent_minipool_prediction"] = (
                                build_parent_minipool_prediction(
                                    pools=state["pools"],
                                    withdrawals=minipool_withdrawals,
                                    verified_minipools=state["verified_minipools"],
                                    parent_collateral_wei=state["reth_total_collateral_wei"],
                                    parent_exchange_rate_wad=state["exchange_rate_wad"],
                                    direct_quote_mode=DIRECT_QUOTE_MODE_SINGLE_TICK,
                                )
                            )
                        direct_capture["quoted_at_ms"] = _quote_time_ms(now())
                except ShadowMonitorFault as exc:
                    raise ShadowMonitorFault(stage_state, exc.error_type, exc.detail) from exc
                except (MalformedResponse, ValueError) as exc:
                    raise ShadowMonitorFault(stage_state, "MalformedResponse", str(exc)) from exc
                if (
                    direct_capture is not None
                    and direct_plan is not None
                    and direct_quote_mode == DIRECT_QUOTE_MODE_SINGLE_TICK
                ):
                    try:
                        _retain_direct_quote(
                            out_dir / DIRECT_QUOTES_DIR / f"{state_evidence_id:03d}.json",
                            {
                                "block_number": block_number,
                                "block_hash": block_hash,
                                "capture": direct_capture,
                            },
                        )
                    except OSError as exc:
                        raise ShadowMonitorFault(
                            stage_state, "CaptureWriteError", type(exc).__name__
                        ) from exc
                live_anchors = extract_anchor_ticks_from_pools(state["pools"])
                if live_anchors:
                    last_anchor_ticks.update(live_anchors)

                block_tick_deltas: dict[str, tuple[TickLiquidityDelta, ...]] = dict(
                    state["tick_deltas_by_venue"]
                )
                block_exact_tick_decode: ExactTickLiquidityDecode | None = state[
                    "exact_tick_decode"
                ]
                block_bitmap_refresh_count = 0
                block_bitmap_cached_hit = 0
                block_bitmap_reason: str | None = None
                block_bitmap_extra_rpc_calls = 0
                block_bitmap_ticks_discovered = 0
                block_bitmap_cliffs: dict[str, int | None] = {}
                block_bitmap_ticks_by_venue: dict[str, tuple[int, ...]] = {}
                block_rust_bitmap_scans = 0
                block_rust_bitmap_parity_mismatches = 0
                block_rust_bitmap_parity_diffs: tuple[str, ...] = ()
                block_rust_bitmap_latency_ns: int | None = None

                if shadow_config.bitmap_enabled:
                    live_pools = {pool["venue"]: pool for pool in state["pools"]}
                    ekubo_pool = live_pools.get(EKUBO_ETH_RETH_VENUE)
                    live_ekubo_tick: int | None = (
                        ekubo_pool["tick"]
                        if ekubo_pool is not None
                        and ekubo_pool.get("usable") is True
                        and type(ekubo_pool.get("tick")) is int
                        else None
                    )
                    refresh_reason = scheduled_bitmap_reason
                    piggyback_decode: ExactTickLiquidityDecode | None = state["exact_tick_decode"]
                    if refresh_reason is None:
                        if bitmap_cache.bracket_exits(live_pools):
                            refresh_reason = BITMAP_REFRESH_REASON_BRACKET_EXIT
                        elif (
                            piggyback_decode is None
                            or bitmap_cache.stale_venues(piggyback_decode)
                            or (
                                live_ekubo_tick is not None
                                and EKUBO_ETH_RETH_VENUE not in piggyback_decode.depth_profiles
                            )
                        ):
                            refresh_reason = BITMAP_REFRESH_REASON_STALE_CACHE
                        elif revalidate_bitmap_on_minipool_block and state["verified_minipools"]:
                            refresh_reason = BITMAP_REFRESH_REASON_MINIPOOL_PARENT_TRIGGER

                    if refresh_reason is not None:
                        try:
                            bitmap_plan = build_bitmap_word_plan(
                                live_pools,
                                words_per_venue=shadow_config.bitmap_words_per_venue,
                            )
                        except (TypeError, ValueError) as exc:
                            raise ShadowMonitorFault(
                                f"bitmap_words:{block_number}", "MalformedState", str(exc)
                            ) from exc
                        needed_for_refresh = (1 if bitmap_plan.subcalls else 0) + 1 + log_calls
                        if rpc.remaining() < needed_for_refresh:
                            if capture_burn_receipts:
                                raise ShadowMonitorFault(
                                    f"bitmap_words:{block_number}",
                                    "BudgetRefused",
                                    "insufficient bitmap refresh budget",
                                )
                            stop_reason = "budget_exhausted_before_bitmap_refresh"
                            break
                        if bitmap_plan.subcalls:
                            pass2_results = _run_guarded_multicall(
                                rpc,
                                f"bitmap_words:{block_number}",
                                bitmap_plan.subcalls,
                                pricing_block,
                                block_tag=block_tag,
                            )
                            block_bitmap_extra_rpc_calls += 1
                            discovery = extract_tick_bitmap_discovery(
                                bitmap_plan,
                                pass2_results,
                                max_ticks_per_venue=shadow_config.bitmap_max_ticks_per_venue,
                            )
                            if active_bitmap_bridge is not None:
                                bitmap_audit = cross_check_rust_tick_bitmaps(
                                    active_bitmap_bridge,
                                    bitmap_plan,
                                    pass2_results,
                                    max_ticks_per_venue=shadow_config.bitmap_max_ticks_per_venue,
                                    discovery=discovery,
                                )
                                if bitmap_audit is not None:
                                    block_rust_bitmap_scans = bitmap_audit.rust_bitmap_scans
                                    block_rust_bitmap_parity_mismatches = (
                                        bitmap_audit.rust_bitmap_parity_mismatches
                                    )
                                    block_rust_bitmap_parity_diffs = (
                                        bitmap_audit.rust_bitmap_parity_diffs
                                    )
                                    block_rust_bitmap_latency_ns = (
                                        bitmap_audit.rust_bitmap_latency_ns
                                    )
                        else:
                            discovery = {}
                        brackets, discovered_ticks = bitmap_cache.select_refresh_ticks(discovery)
                        try:
                            exact_plan = build_exact_tick_liquidity_plan(
                                discovered_ticks,
                                ekubo_tick=live_ekubo_tick,
                                ekubo_steps=shadow_config.bitmap_ekubo_steps,
                                anchor_ticks_by_venue={
                                    v: d.active_tick for v, d in discovery.items()
                                },
                            )
                        except (TypeError, ValueError) as exc:
                            raise ShadowMonitorFault(
                                f"bitmap_ticks:{block_number}", "MalformedState", str(exc)
                            ) from exc
                        if exact_plan.subcalls:
                            if rpc.remaining() < 1 + log_calls:
                                if capture_burn_receipts:
                                    raise ShadowMonitorFault(
                                        f"bitmap_ticks:{block_number}",
                                        "BudgetRefused",
                                        "insufficient bitmap refresh budget",
                                    )
                                stop_reason = "budget_exhausted_before_bitmap_refresh"
                                break
                            pass3_results = _run_guarded_multicall(
                                rpc,
                                f"bitmap_ticks:{block_number}",
                                exact_plan.subcalls,
                                pricing_block,
                                block_tag=block_tag,
                            )
                            block_bitmap_extra_rpc_calls += 1
                        else:
                            pass3_results = []
                        refreshed_decode = decode_exact_tick_liquidity_with_profiles(
                            exact_plan, pass3_results, live_pools=live_pools
                        )
                        bitmap_cache.apply_refresh(
                            block_number,
                            discovery=discovery,
                            brackets=brackets,
                            decoded=refreshed_decode,
                        )
                        block_exact_tick_decode = refreshed_decode
                        block_tick_deltas = dict(refreshed_decode.tick_deltas_by_venue)
                        block_bitmap_refresh_count = 1
                        block_bitmap_reason = refresh_reason
                        block_bitmap_ticks_discovered = bitmap_verified_ticks(refreshed_decode)
                        block_bitmap_cliffs = bitmap_liquidity_cliffs(refreshed_decode)
                        block_bitmap_ticks_by_venue = dict(
                            bitmap_cache.cached_initialized_ticks_by_venue
                        )
                    else:
                        if piggyback_decode is None:
                            raise ValueError("bitmap cache hit requires a decoded observation")
                        bitmap_cache.observe_cache_hit(piggyback_decode)
                        block_exact_tick_decode = piggyback_decode
                        block_tick_deltas = dict(piggyback_decode.tick_deltas_by_venue)
                        block_bitmap_cached_hit = 1
                        block_bitmap_ticks_discovered = bitmap_verified_ticks(piggyback_decode)
                        block_bitmap_cliffs = bitmap_liquidity_cliffs(piggyback_decode)
                        block_bitmap_ticks_by_venue = dict(
                            bitmap_cache.cached_initialized_ticks_by_venue
                        )
                    if live_ekubo_tick is not None:
                        last_ekubo_tick = live_ekubo_tick

                if capture_direct_quotes and direct_quote_mode == DIRECT_QUOTE_MODE_MULTITICK:
                    if direct_plan is None:
                        raise ShadowMonitorFault(
                            stage_state, "MalformedResponse", "missing multitick direct plan"
                        )
                    tick_evidence_id = rpc.count
                    try:
                        if shadow_config.bitmap_enabled:
                            if block_exact_tick_decode is None:
                                raise ValueError("missing exact bitmap tick decode for multitick")
                            direct_ticks_by_pool = extract_direct_ticks_from_exact_decode(
                                block_exact_tick_decode,
                                max_ticks_per_pool=direct_quote_max_ticks_per_pool,
                            )
                        elif tick_probe_plan is not None:
                            minipool_tail = 2 * len(minipool_withdrawals)
                            tick_start = (
                                len(decoded_subcalls)
                                - minipool_tail
                                - len(tick_probe_plan.subcalls)
                            )
                            direct_ticks_by_pool = extract_direct_ticks_from_probe(
                                tick_probe_plan,
                                decoded_subcalls[
                                    tick_start : tick_start + len(tick_probe_plan.subcalls)
                                ],
                                state["pools"],
                                max_ticks_per_pool=direct_quote_max_ticks_per_pool,
                            )
                        else:
                            raise ValueError("missing tick discovery source for multitick")
                        # Finish pricing every predeclared size before timestamping the capture.
                        direct_capture = {
                            "direct_quote_mode": DIRECT_QUOTE_MODE_MULTITICK,
                            "header_evidence_id": header_evidence_id,
                            "state_evidence_id": state_evidence_id,
                            "tick_evidence_id": tick_evidence_id,
                            "quotes": direct_quotes_for_size(state["pools"], probe_size_reth_wei),
                            "initialized_ticks_by_pool": serialize_direct_ticks_by_pool(
                                direct_ticks_by_pool
                            ),
                            "ladder": build_multitick_pool_ladder(
                                state["pools"], direct_ticks_by_pool, direct_plan
                            ),
                        }
                        if capture_parent_minipool_quotes:
                            direct_capture["parent_minipool_prediction"] = (
                                build_parent_minipool_prediction(
                                    pools=state["pools"],
                                    withdrawals=minipool_withdrawals,
                                    verified_minipools=state["verified_minipools"],
                                    parent_collateral_wei=state["reth_total_collateral_wei"],
                                    parent_exchange_rate_wad=state["exchange_rate_wad"],
                                    direct_quote_mode=DIRECT_QUOTE_MODE_MULTITICK,
                                    initialized_ticks_by_pool=direct_ticks_by_pool,
                                    max_ticks_per_pool=direct_quote_max_ticks_per_pool,
                                )
                            )
                        direct_capture["quoted_at_ms"] = _quote_time_ms(now())
                    except (MalformedResponse, ValueError) as exc:
                        raise ShadowMonitorFault(
                            stage_state, "MalformedResponse", str(exc)
                        ) from exc
                    try:
                        _retain_direct_quote(
                            out_dir / DIRECT_QUOTES_DIR / f"{tick_evidence_id:03d}.json",
                            {
                                "block_number": block_number,
                                "block_hash": block_hash,
                                "capture": direct_capture,
                            },
                        )
                    except OSError as exc:
                        raise ShadowMonitorFault(
                            stage_state, "CaptureWriteError", type(exc).__name__
                        ) from exc

                stage_logs = f"logs:{block_number}"
                logs_raw = rpc.call(
                    stage_logs,
                    "eth_getLogs",
                    [
                        {
                            **(
                                {"blockHash": block_hash}
                                if capture_burn_receipts or not capture_direct_quotes
                                else {"fromBlock": hex(block_number), "toBlock": hex(block_number)}
                            ),
                            "address": RETH_TOKEN,
                            "topics": [TOKENS_BURNED_TOPIC0],
                        }
                    ],
                )
                if not isinstance(logs_raw, list):
                    raise ShadowMonitorFault(stage_logs, "MalformedResponse", "logs must be a list")
                if direct_capture is not None:
                    direct_capture["logs_evidence_id"] = rpc.count
                try:
                    if capture_burn_receipts:
                        if not all(isinstance(entry, dict) for entry in logs_raw):
                            _malformed("log must be an object")
                        logs_raw.sort(key=lambda entry: _qty(entry.get("logIndex"), "log.logIndex"))
                    observed_burns = tuple(
                        decode_tokens_burned_log(
                            entry,
                            expected_block_number=block_number,
                            expected_block_hash=block_hash,
                        )
                        for entry in logs_raw
                    )
                except MalformedResponse as exc:
                    raise ShadowMonitorFault(stage_logs, "MalformedResponse", str(exc)) from exc
                burn_receipts: dict[str, dict[str, Any]] = {}
                if capture_burn_receipts and logs_raw:
                    burn_receipts = _capture_burn_receipts(
                        rpc, header, cast(dict[str, Any], header_raw), logs_raw, now
                    )
                if capture_natural_swaps:
                    _capture_natural_swaps(
                        rpc, header, cast(dict[str, Any], header_raw), burn_receipts
                    )

                observation = BlockObservation(
                    block_number=block_number,
                    block_hash=block_hash,
                    timestamp=header["timestamp"],
                    base_fee_wei=header["base_fee_wei"],
                    exchange_rate_wad=state["exchange_rate_wad"],
                    reth_total_collateral_wei=state["reth_total_collateral_wei"],
                    best_dex_effective_cost_wad=state["best_dex_effective_cost_wad"],
                    best_dex_liquidity=state["best_dex_liquidity"],
                    observed_burns=observed_burns,
                    chain_id=CHAIN_ID,
                    best_dex_venue=state["best_dex_venue"],
                    pricing_block_number=pricing_block,
                    pools=tuple(state["pools"]),
                )
                probe, probe_disagreement = evaluate_inventory_probe(
                    observation,
                    current_ledger,
                    risk_policy,
                    win_model,
                    size=probe_size_reth_wei,
                    panel_end=panel.to_block,
                    gas_profile=gas_profile,
                    minipool_count=minipool_count,
                    eth_price_usd_micros=eth_price_usd_micros,
                    bribe_model=bribe_model,
                    bribe_quantile=checked_bribe_quantile,
                    rust_bridge=active_rust_bridge,
                    size_aware_pricing=size_aware_pricing,
                )
                evaluation = evaluate_live_block(
                    observation,
                    current_ledger,
                    risk_policy,
                    win_model,
                    gas_profile=gas_profile,
                    minipool_count=minipool_count,
                    eth_price_usd_micros=eth_price_usd_micros,
                    tracked_burner=TRACKED_BURNER_ADDRESS,
                    small_burn_threshold_reth_wei=DEFAULT_SMALL_BURN_THRESHOLD_RETH_WEI,
                    rebalance_gas=DEFAULT_REBALANCE_GAS,
                    use_lower_bound=use_lower_bound,
                    bribe_model=bribe_model,
                    bribe_quantile=checked_bribe_quantile,
                    use_rust_kernel=use_rust_kernel,
                    rust_bridge=active_rust_bridge,
                    size_aware_pricing=size_aware_pricing,
                    probe_size_reth_wei=probe_size_reth_wei,
                    enable_split_routing=enable_split_routing,
                    tick_deltas_by_venue=block_tick_deltas or None,
                    split_extra_leg_gas=shadow_config.split_extra_leg_gas,
                    rust_split_mode=shadow_config.rust_split_mode,
                    rust_split_bridge=active_split_bridge,
                    bitmap_refresh_blocks=shadow_config.bitmap_refresh_blocks,
                    bitmap_refresh_count=block_bitmap_refresh_count,
                    bitmap_cached_hit_blocks=block_bitmap_cached_hit,
                    bitmap_refresh_reason=block_bitmap_reason,
                    bitmap_extra_rpc_calls=block_bitmap_extra_rpc_calls,
                    bitmap_initialized_ticks_discovered=block_bitmap_ticks_discovered,
                    bitmap_liquidity_cliffs=block_bitmap_cliffs or None,
                    bitmap_initialized_ticks_by_venue=block_bitmap_ticks_by_venue or None,
                    rust_bitmap_scans=block_rust_bitmap_scans,
                    rust_bitmap_parity_mismatches=block_rust_bitmap_parity_mismatches,
                    rust_bitmap_parity_diffs=block_rust_bitmap_parity_diffs,
                    rust_bitmap_latency_ns=block_rust_bitmap_latency_ns,
                )
                evaluation, admission = journal.assess(
                    observation,
                    evaluation,
                    parent_hash=parent_hash,
                    probe=probe,
                    probe_disagreement=probe_disagreement,
                    observed_at=int(now().timestamp()),
                    inventory_gas=gas_profile.inventory_gas,
                    evidence_sha256=block_evidence_sha256(
                        report_config, rpc.evidence[header_evidence_id - 1 :]
                    ),
                    stop=rpc.stop_requested(),
                )
                current_ledger = journal.book.ledger
                evaluations.append(evaluation)
                record = evaluation.to_dict()
                record["safety"] = admission
                record["pools"] = [_pool_json(pool) for pool in state["pools"]]
                if direct_capture is not None:
                    record["direct_quote_capture"] = direct_capture
                block_records.append(record)
                emit_line(
                    json.dumps(
                        {
                            **evaluation.compact_summary_dict(),
                            "guard": journal.book.guard.to_dict(),
                            "admitted": admission["admitted"],
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                )
                if journal.book.guard.status == "locked":
                    raise ShadowMonitorFault("safety", "SafetyLocked", "shadow integrity fault")
                if journal.book.guard.status == "stopped" or rpc.stop_requested():
                    journal.lock("operator_stop", stop=True)
                    stop_reason = "stop_file"
                    break
                if len(evaluations) < max_blocks:
                    try:
                        _write_report(out_dir, _assemble_report(), checkpoint=checkpoint)
                    except OSError as exc:
                        raise ShadowMonitorFault(
                            "checkpoint", "ReportWriteError", type(exc).__name__
                        ) from exc
                    if slot_poll_offset_ms is not None:
                        deadline = header["timestamp"] * 1000 + SLOT_MS + slot_poll_offset_ms
                        wait_for_poll(deadline, clock, effective_sleep, rpc.stop_requested)
                    elif poll_interval_s > 0:
                        effective_sleep(poll_interval_s)
            else:
                stop_reason = "max_blocks_reached"
        except ShadowMonitorFault as exc:
            failure = {
                "ReorgDetected": "reorg_detected",
                "StaleHead": "stale_or_conflicting_head",
                "ChainIdMismatch": "invalid_chain",
                "MalformedResponse": "invalid_observation",
            }.get(exc.error_type, "observation_failure")
            journal.lock(failure, stop=exc.error_type == "StopRequested")
            fault = exc.as_dict()
            stop_reason = f"fault:{exc.error_type}"

        except FastpathCallError, FastpathUnavailableError, ArithmeticError, TypeError, ValueError:
            # A malformed snapshot or failed model cannot leave an apparently active book.
            journal.lock("invalid_observation")
            fault = ShadowMonitorFault(
                "safety", "InvalidObservation", "shadow observation failed validation"
            ).as_dict()
            stop_reason = "fault:InvalidObservation"

        # Seal terminal results from the source data, independently of the checkpoint cache.
        # Check both STOP paths after the expensive serialization and fsync, immediately
        # before publication. A pending stop may never overwrite an earlier failure.
        check_stop = rpc.stop_requested if fault is None and stop_reason != "stop_file" else None
        try:
            report = build_shadow_report(_assemble_report())
            if _write_report(out_dir, report, stop_requested=check_stop):
                sealed = True
                return report
            journal.lock("operator_stop", stop=True)
            stop_reason = "stop_file"
        except OSError as exc:
            if check_stop is not None:
                if check_stop():
                    journal.lock("operator_stop", stop=True)
                    stop_reason = "stop_file"
                else:
                    journal.lock("observation_failure")
                    fault = ShadowMonitorFault(
                        "report", "ReportWriteError", type(exc).__name__
                    ).as_dict()
                    stop_reason = "fault:ReportWriteError"
        # One local attempt to retain a refusal. Persistent storage failure propagates.
        report = build_shadow_report(_assemble_report())
        _write_report(out_dir, report)
        sealed = True
        return report
    finally:
        try:
            if marker is not None and sealed:
                if not os.path.samestat(marker, pending.lstat()):
                    raise ValueError("unfinished window marker replaced")
                pending.unlink()
        finally:
            journal.close()
            if client is not None:
                client.close()


# --------------------------------------------------------------------------- CLI


def _non_negative_int_arg(text: str) -> int:
    """Parse a strict base-10 non-negative integer CLI value (no sign, underscore, or exponent)."""
    if re.fullmatch(r"[0-9]+", text) is None:
        raise argparse.ArgumentTypeError(f"expected a non-negative integer, got {text!r}")
    return int(text, 10)


def _strict_int_range_arg(low: int, high: int) -> Callable[[str], int]:
    """Return an argparse converter enforcing strict base-10 digits within ``[low, high]``."""

    def _parse(text: str) -> int:
        value = _non_negative_int_arg(text)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"expected an integer in {low}..{high}, got {value}")
        return value

    return _parse


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--panel", type=Path, required=True, help="retained panel.json path")
    parser.add_argument(
        "--resume-safety",
        type=Path,
        help="continue the original shadow-safety.sqlite3 for a separately bounded observation "
        "window, preserving inventory, recovery and terminal stops. Does not resume RPC requests.",
    )
    parser.add_argument("--out-dir", type=Path, required=True, help="new/empty output directory")
    parser.add_argument("--rpc-url", default=DEFAULT_RPC_URL)
    parser.add_argument("--max-blocks", type=int, default=15)
    parser.add_argument("--max-requests", type=int, default=60)
    parser.add_argument("--poll-interval-s", type=float, default=6.0)
    parser.add_argument(
        "--slot-poll-offset-ms",
        type=int,
        help="For natural swaps, poll at the next Ethereum slot plus 0..6000 ms. "
        "After an unchanged head use --poll-interval-s. A failed request still terminates the run.",
    )
    parser.add_argument("--min-interval-ms", type=int, default=200)
    parser.add_argument("--eth-price-usd", default="3000")
    parser.add_argument("--minipool-count", type=int, default=1)
    parser.add_argument("--pricing-mode", choices=("pre_state", "block"), default="pre_state")
    parser.add_argument("--v4-orientation", choices=("eth_reth", "reth_weth"), default="eth_reth")
    parser.add_argument(
        "--capture-direct-quotes",
        action="store_true",
        help=(
            "capture per-pool ETH/rETH quotes at the canonical head hash for later comparison "
            "with the next block. Requires --pricing-mode block, --v4-orientation eth_reth "
            "and --bitmap-refresh-blocks 0. No extra RPC calls or block-number fallback."
        ),
    )
    parser.add_argument(
        "--direct-quote-sizes-wei",
        type=parse_ladder_sizes,
        metavar="standard|natural32|WEI,WEI,...",
        help=(
            "with --capture-direct-quotes, predeclare 'standard' (19), 'natural32' "
            "(standard plus 13 fixed outputs), or 2 to 32 increasing "
            "rETH output amounts in integer wei. The probe is included (32 sizes total "
            "maximum). Retain the plan and per-block quotes before reading logs. "
            "Use short windows to keep the replay report within 64 MiB."
        ),
    )
    parser.add_argument(
        "--direct-quote-mode",
        choices=DIRECT_QUOTE_MODES,
        default=DIRECT_QUOTE_MODE_SINGLE_TICK,
        help=(
            "direct ETH/rETH quote ladder mode: single_tick (default, Wave 21) or multitick "
            "(cross-tick exact output across verified adjacent or tickBitmap ticks; requires "
            "--capture-direct-quotes, --direct-quote-sizes-wei, and either "
            "--read-adjacent-ticks or --bitmap-refresh-blocks > 0)"
        ),
    )
    parser.add_argument(
        "--direct-quote-max-ticks-per-pool",
        type=_strict_int_range_arg(MIN_TICKS_PER_POOL, MAX_TICKS_PER_POOL),
        default=DEFAULT_MAX_TICKS_PER_POOL,
        help=(
            "maximum verified ticks per direct pool in multitick direct quote ladders in "
            f"{MIN_TICKS_PER_POOL}..{MAX_TICKS_PER_POOL} "
            f"(default: {DEFAULT_MAX_TICKS_PER_POOL})"
        ),
    )
    parser.add_argument(
        "--capture-parent-minipool-quotes",
        action="store_true",
        help=(
            "with --capture-direct-quotes and --direct-quote-sizes-wei, append parent-block "
            "EIP-4895 withdrawal minipool checks to the existing per-block Multicall3 eth_call "
            "(0 extra RPC calls) and pre-issue exact-output quotes for predicted burn sizes "
            "before eth_getLogs. Diagnostic only; never alters the static direct 5 bps gate."
        ),
    )
    parser.add_argument(
        "--revalidate-bitmap-on-minipool-block",
        action="store_true",
        help=(
            "with --capture-parent-minipool-quotes and --bitmap-refresh-blocks > 0, trigger a "
            "same-block budgeted bitmap refresh on any block with verified minipool withdrawals "
            "before quoting direct/parent-predicted ladders if a refresh was not already triggered"
        ),
    )
    parser.add_argument(
        "--capture-burn-receipts",
        action="store_true",
        help=(
            "with --capture-direct-quotes and --direct-quote-sizes-wei, require consecutive "
            "heads, query logs by block hash and reserve one additional RPC per distinct burn "
            "transaction on the same ledger. Stops on gaps, missing receipts or budget shortfall."
        ),
    )
    parser.add_argument(
        "--capture-natural-swaps",
        action="store_true",
        help=(
            "requires --capture-burn-receipts and --direct-quote-mode multitick. "
            "Reserve one extra manager log query per block and one receipt per distinct "
            "target swap transaction not already captured by the burn query."
        ),
    )
    parser.add_argument(
        "--use-point-win-prob",
        action="store_true",
        help="use point smoothed inventory win probability instead of 95%% Wilson lower bound",
    )
    parser.add_argument(
        "--bribe-traces",
        type=Path,
        default=None,
        help="optional oasis.reth-burn-bribe-traces.v1 JSON path for empirical builder bribes",
    )
    parser.add_argument(
        "--bribe-quantile",
        choices=("p25", "p50", "p75", "p90"),
        default="p50",
        help="empirical builder-bribe quantile when --bribe-traces is supplied",
    )
    parser.add_argument(
        "--inventory-gas-override",
        type=int,
        default=None,
        help="override inventory burn gas units (e.g. 201968 from mainnet-fork exact hot path)",
    )
    parser.add_argument(
        "--atomic-gas-override",
        type=int,
        default=None,
        help="override atomic burn gas units (e.g. 227000 Ekubo or 342091 panel median)",
    )
    parser.add_argument(
        "--use-rust-kernel",
        action="store_true",
        help=(
            "cross-check every opportunity against compiled Rust FastpathBridge.evaluate_reth_burn"
        ),
    )
    parser.add_argument(
        "--size-aware-pricing",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "use single-tick concentrated-liquidity depth quoting per burn/idle size "
            "(pass --no-size-aware-pricing to fall back to 0-size marginal pricing)"
        ),
    )
    parser.add_argument(
        "--probe-size-reth-wei",
        type=int,
        default=DEFAULT_PROBE_SIZE_RETH_WEI,
        help=(
            "rETH output size in wei for block-level depth-aware venue comparison "
            "(default: 100000000000000000 = 0.1 rETH)"
        ),
    )
    parser.add_argument(
        "--enable-split-routing",
        dest="enable_split_routing",
        action="store_true",
        default=True,
        help=(
            "evaluate gas-aware cross-venue split-order routing ladder per block "
            "(default: enabled; pass --no-split-routing to disable)"
        ),
    )
    parser.add_argument(
        "--no-split-routing",
        "--no-enable-split-routing",
        dest="enable_split_routing",
        action="store_false",
        help="disable gas-aware cross-venue split-order routing ladder evaluation",
    )
    parser.add_argument(
        "--read-adjacent-ticks",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "pack adjacent tick-liquidity probes for UniV3/UniV4/Ekubo into the existing "
            "per-block Multicall3 eth_call (0 extra RPC calls; pass --no-read-adjacent-ticks "
            "to disable)"
        ),
    )
    parser.add_argument(
        "--adjacent-tick-steps",
        type=int,
        default=DEFAULT_ADJACENT_TICK_STEPS,
        help=(
            "number of adjacent tick boundaries to probe per venue in "
            f"{MIN_ADJACENT_TICK_STEPS}..{MAX_ADJACENT_TICK_STEPS} "
            f"(default: {DEFAULT_ADJACENT_TICK_STEPS})"
        ),
    )
    parser.add_argument(
        "--split-extra-leg-gas",
        type=_non_negative_int_arg,
        default=DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS,
        help=(
            "gas charged per additional split-routing leg, strict integer >= 0 "
            f"(default: {DEFAULT_SHADOW_SPLIT_EXTRA_LEG_GAS}, Wave 13 Aleph Osaka empirical "
            "48,326 incremental gas rounded up)"
        ),
    )
    parser.add_argument(
        "--rust-split-mode",
        choices=RUST_SPLIT_MODES,
        default=None,
        help=(
            "compiled Rust multi-tick split optimizer: off, parity (Python ladder + strict "
            "0-wei Rust cross-check), or primary (Rust builds the ladder). Requires "
            "--use-rust-kernel; default parity with --use-rust-kernel and split routing, "
            "otherwise off"
        ),
    )
    parser.add_argument(
        "--bitmap-refresh-blocks",
        type=_non_negative_int_arg,
        default=DEFAULT_BITMAP_REFRESH_BLOCKS,
        help=(
            "refresh exact UniV3/UniV4 tickBitmap discovery on block 0, every N observed blocks, "
            "and whenever any venue crosses past its cached initialized-tick bracket (strict "
            f"integer >= 0; default: {DEFAULT_BITMAP_REFRESH_BLOCKS} = disabled)"
        ),
    )
    parser.add_argument(
        "--bitmap-words-per-venue",
        type=_strict_int_range_arg(MIN_BITMAP_WORDS_PER_VENUE, MAX_BITMAP_WORDS_PER_VENUE),
        default=DEFAULT_BITMAP_WORDS_PER_VENUE,
        help=(
            "contiguous 256-bit tickBitmap words to scan per UniV3/UniV4 venue in "
            f"{MIN_BITMAP_WORDS_PER_VENUE}..{MAX_BITMAP_WORDS_PER_VENUE} "
            f"(default: {DEFAULT_BITMAP_WORDS_PER_VENUE})"
        ),
    )
    parser.add_argument(
        "--bitmap-max-ticks-per-venue",
        type=_strict_int_range_arg(MIN_BITMAP_MAX_TICKS_PER_VENUE, MAX_BITMAP_MAX_TICKS_PER_VENUE),
        default=DEFAULT_BITMAP_MAX_TICKS_PER_VENUE,
        help=(
            "maximum nearest initialized ticks to cache per UniV3/UniV4 venue in "
            f"{MIN_BITMAP_MAX_TICKS_PER_VENUE}..{MAX_BITMAP_MAX_TICKS_PER_VENUE} "
            f"(default: {DEFAULT_BITMAP_MAX_TICKS_PER_VENUE})"
        ),
    )
    parser.add_argument(
        "--bitmap-ekubo-steps",
        type=_strict_int_range_arg(MIN_BITMAP_EKUBO_STEPS, MAX_BITMAP_EKUBO_STEPS),
        default=DEFAULT_BITMAP_EKUBO_STEPS,
        help=(
            "adjacent Ekubo tick slots packed into exact-tick batches in "
            f"{MIN_BITMAP_EKUBO_STEPS}..{MAX_BITMAP_EKUBO_STEPS} "
            f"(default: {DEFAULT_BITMAP_EKUBO_STEPS})"
        ),
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep: Callable[[float], None] | None = None,
    rust_bridge: RethBurnKernelBridge | None = None,
) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        report = run_live_shadow(
            args.panel,
            args.out_dir,
            resume_safety=args.resume_safety,
            rpc_url=args.rpc_url,
            max_blocks=args.max_blocks,
            max_requests=args.max_requests,
            poll_interval_s=args.poll_interval_s,
            slot_poll_offset_ms=args.slot_poll_offset_ms,
            min_interval_ms=args.min_interval_ms,
            eth_price_usd=args.eth_price_usd,
            minipool_count=args.minipool_count,
            pricing_mode=args.pricing_mode,
            v4_orientation=args.v4_orientation,
            capture_direct_quotes=args.capture_direct_quotes,
            direct_quote_sizes_wei=args.direct_quote_sizes_wei,
            direct_quote_mode=args.direct_quote_mode,
            direct_quote_max_ticks_per_pool=args.direct_quote_max_ticks_per_pool,
            capture_parent_minipool_quotes=args.capture_parent_minipool_quotes,
            revalidate_bitmap_on_minipool_block=args.revalidate_bitmap_on_minipool_block,
            capture_burn_receipts=args.capture_burn_receipts,
            capture_natural_swaps=args.capture_natural_swaps,
            use_lower_bound=not args.use_point_win_prob,
            bribe_traces_path=args.bribe_traces,
            bribe_quantile=args.bribe_quantile,
            inventory_gas_override=args.inventory_gas_override,
            atomic_gas_override=args.atomic_gas_override,
            use_rust_kernel=args.use_rust_kernel,
            rust_bridge=rust_bridge,
            size_aware_pricing=args.size_aware_pricing,
            probe_size_reth_wei=args.probe_size_reth_wei,
            enable_split_routing=args.enable_split_routing,
            read_adjacent_ticks=args.read_adjacent_ticks,
            adjacent_tick_steps=args.adjacent_tick_steps,
            split_extra_leg_gas=args.split_extra_leg_gas,
            rust_split_mode=args.rust_split_mode,
            bitmap_refresh_blocks=args.bitmap_refresh_blocks,
            bitmap_words_per_venue=args.bitmap_words_per_venue,
            bitmap_max_ticks_per_venue=args.bitmap_max_ticks_per_venue,
            bitmap_ekubo_steps=args.bitmap_ekubo_steps,
            http_post=http_post,
            clock=clock,
            sleep=sleep,
        )
    except (
        FastpathUnavailableError,
        FastpathCallError,
        sqlite3.Error,
        FileExistsError,
        FileNotFoundError,
        OSError,
        TypeError,
        ValueError,
    ) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    final: dict[str, Any] = {
        "report": str(args.out_dir / REPORT_NAME),
        "report_sha256": report["report_sha256"],
        "safety_report": str(args.out_dir / SAFETY_NAME),
        "guard_status": report["safety"]["status"],
        "blocks_observed": report["summary"]["blocks_observed"],
        "burns_observed": report["summary"]["burns_observed"],
        "requests_used": report["requests_used"],
        "stop_reason": report["stop_reason"],
        "fault": report["fault"],
        "size_aware_pricing": args.size_aware_pricing,
        "enable_split_routing": args.enable_split_routing,
        "read_adjacent_ticks": args.read_adjacent_ticks,
        "adjacent_tick_steps": args.adjacent_tick_steps,
        "probe_size_reth_wei": str(args.probe_size_reth_wei),
        "depth_venue_override_count": report["summary"]["depth_venue_override_count"],
        "split_beats_single_blocks": report["summary"]["split_beats_single_blocks"],
        "split_rescued_unfillable_count": report["summary"]["split_rescued_unfillable_count"],
        "multitick_depth_loaded_venues": report["summary"]["multitick_depth_loaded_venues"],
        "multitick_ticks_loaded": report["summary"]["multitick_ticks_loaded"],
        "latest_marginal_best_dex_venue": report["summary"]["latest_marginal_best_dex_venue"],
        "latest_depth_best_dex_venue": report["summary"]["latest_depth_best_dex_venue"],
        "split_extra_leg_gas": report["summary"]["split_extra_leg_gas"],
        "rust_split_mode": report["summary"]["rust_split_mode"],
        "python_split_mean_latency_us": report["summary"]["python_split_mean_latency_us"],
        "bitmap_refresh_blocks": report["summary"]["bitmap_refresh_blocks"],
        "bitmap_refresh_count": report["summary"]["bitmap_refresh_count"],
        "bitmap_cached_hit_blocks": report["summary"]["bitmap_cached_hit_blocks"],
        "bitmap_initialized_ticks_discovered": report["summary"][
            "bitmap_initialized_ticks_discovered"
        ],
        "bitmap_liquidity_cliffs": report["summary"]["bitmap_liquidity_cliffs"],
        "execution_eligible": False,
        "release_permitted": False,
    }
    if args.direct_quote_mode == DIRECT_QUOTE_MODE_MULTITICK:
        final["direct_quote_mode"] = DIRECT_QUOTE_MODE_MULTITICK
        final["direct_quote_max_ticks_per_pool"] = args.direct_quote_max_ticks_per_pool
    if args.capture_parent_minipool_quotes:
        final["capture_parent_minipool_quotes"] = True
    if args.revalidate_bitmap_on_minipool_block:
        final["revalidate_bitmap_on_minipool_block"] = True
        final["bitmap_minipool_revalidation_count"] = report["summary"][
            "bitmap_minipool_revalidation_count"
        ]
    if args.use_rust_kernel:
        final["rust_kernel_evaluated_count"] = report["summary"]["rust_kernel_evaluated_count"]
        final["rust_parity_mismatches"] = report["summary"]["rust_parity_mismatches"]
    if report["summary"]["rust_split_mode"] != RUST_SPLIT_MODE_OFF:
        for key in (
            "rust_split_evaluated_count",
            "rust_split_batched_calls",
            "rust_split_parity_mismatches",
            "rust_split_mean_latency_us",
            "rust_split_max_latency_us",
            "rust_split_speedup_bps",
        ):
            final[key] = report["summary"][key]
    if args.use_rust_kernel and report["summary"]["bitmap_refresh_blocks"] > 0:
        for key in (
            "rust_bitmap_scans",
            "rust_bitmap_parity_mismatches",
            "rust_bitmap_mean_latency_us",
            "rust_bitmap_max_latency_us",
        ):
            final[key] = report["summary"][key]
    print(json.dumps(final, sort_keys=True, separators=(",", ":")))
    return 1 if report["fault"] is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
