#!/usr/bin/env python3
"""Read-only Ethereum Mainnet same-block joint direct + wstETH 2-hop route arbiter shadow CLI.

Observes consecutive Ethereum Mainnet blocks (with optional ``--confirmations {0,1}`` head lag
protection), captures BOTH direct 3-pool state AND ``wstETH`` two-hop 3-pool state PLUS Rocket
Pool ``rETH`` state and EIP-4895 parent-block minipool withdrawal ``getMinipoolExists`` +
``calculateUserShare`` subcalls in ONE single ``blockHash``-pinned ``Multicall3.aggregate3``
``eth_call`` per block:

- Direct 3 pools (``eth_reth``, ``path_tier="fast"``):
  - Ekubo Core ``0x964a1828...`` (``sload``, 181,900 gas)
  - Uniswap v4 ``0xc1acf514...`` (``getSlot0`` + ``getLiquidity``, 207,000 gas)
  - Uniswap v4 ``0xe8cd99d0...`` (``getSlot0`` + ``getLiquidity``, 207,000 gas)
- Two-hop ``wstETH`` 3 pools (``ETH -> wstETH -> rETH``, ``path_tier="slow"``, 271,555 gas):
  - Ekubo Core ``0xb89fdd4f...`` (``sload``)
  - Uniswap v4 ``0x5a28ed79...`` (``getSlot0`` + ``getLiquidity``)
  - Uniswap v4 ``0xf24af07c...`` (``getSlot0`` + ``getLiquidity``)
- Optional ``light_inventory`` (``path_tier="fast"``, 144,500 gas) when
  ``inventory_reth_wei >= probe_size_reth_wei``.

Evaluates unified cross-venue route arbitration (``arbitrate_reth_burn_routes``), exercises
bidirectional fast/slow ``AntiSelfBidLedger`` replacement & post-lock anti-self-bidding, computes
exact pairwise ``compute_base_fee_crossover_wei`` statistics (including
``direct_single__vs__wsteth_two_hop``), evaluates base-fee stress regimes, and optionally checks
Hexa-Rust 0-wei / bit-for-bit parity via one shared ``FastpathBridge``
(``evaluate_cl_depth``, ``evaluate_wsteth_two_hop``, ``arbitrate_reth_burn``, unified
single-FFI ``evaluate_reth_joint_block``, slim-verdict ``evaluate_reth_joint_block_verdict``,
and single-FFI multi-size ``evaluate_reth_joint_block_size_sweep``).

Hard safety & isolation invariants:
- Observation only: zero private keys, zero signing, zero broadcasts, never reads ``.env``.
- Pre-commits ``plan.json`` (``plan_sha256``) BEFORE creating the RPC ledger or issuing any RPC.
- Every JSON-RPC call is reserved BEFORE HTTP I/O on an original SQLite ``RpcBudget`` ledger
  (``shadow.sqlite3``) and never refunded or reset; zero automatic retries.
- Raw request and response bytes are retained under ``out_dir/rpc/`` with SHA-256 digests.
- Pure ``int`` / ``Fraction`` arithmetic with ZERO floats anywhere in calculations or JSON.
- Permanently locks ``execution_eligible = False``, ``release_permitted = False``,
  ``promotion_evaluated = False``, and ``counts_toward_direct_5bps_gate = False``.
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
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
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
from oasis_agent.fastpath.burn_competition import RETH_TOKEN, TOKENS_BURNED_TOPIC0, integer_stats
from oasis_agent.fastpath.cl_depth_quote import (
    DEFAULT_PROBE_SIZE_RETH_WEI,
    DEFAULT_VENUE_TICK_SPACINGS,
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
from oasis_agent.fastpath.cl_tick_probe import (
    UNIV4_C1ACF514_POOL_ID,
    UNIV4_E8CD99D0_POOL_ID,
    UNIV4_STATE_VIEW,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_FEE_U64,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    MANTISSA_MASK,
    UINT96_MAX,
    decode_ekubo_pool_state,
    encode_ekubo_sload_calldata,
)
from oasis_agent.fastpath.multicall_universe import MULTICALL3
from oasis_agent.fastpath.opportunity_lifecycle import (
    DEFAULT_REVERT_SHARE_OF_MISS_BPS,
    LIFECYCLE_MODEL_SCHEMA,
    apply_lifecycle_to_candidate,
    verify_lifecycle_model_seal,
)
from oasis_agent.fastpath.reth_burn_arbiter import (
    BPS_DENOM,
    DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
    DEFAULT_DIRECT_EKUBO_GAS,
    DEFAULT_DIRECT_UNIV4_GAS,
    DEFAULT_LIGHT_INVENTORY_GAS,
    DEFAULT_MAX_BRIBE_SHARE_BPS,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_WSTETH_TWO_HOP_GAS,
    GWEI,
    ROUTE_FAMILIES,
    AntiSelfBidLedger,
    RethBurnArbitrationDecision,
    RethBurnRouteCandidate,
    arbitrate_reth_burn_routes,
    compute_base_fee_crossover_wei,
    verify_decision_seal,
)
from oasis_agent.fastpath.reth_direct_multitick import quote_pool_multitick_exact_out
from oasis_agent.fastpath.reth_direct_quotes import _v4_price_matches_tick
from oasis_agent.fastpath.reth_minipool_oracle import (
    MAX_WITHDRAWALS_PER_BLOCK,
    ROCKET_MINIPOOL_MANAGER,
    decode_minipool_multicall_results,
    extract_block_withdrawals_wei,
    minipool_multicall_subcalls,
    parse_haircut_bps_candidates,
    predict_parent_block_burn_quantities,
    validate_haircut_bps_candidates,
)
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI
from oasis_agent.fastpath.reth_wsteth_hop import (
    ROUTE_CLASSES,
    UNIV4_POOL_MANAGER,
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


def _selector(signature: str) -> bytes:
    return keccak(signature.encode())[:4]


CHAIN_ID: Final[int] = 1
DEFAULT_RPC_URL: Final[str] = "https://ethereum-rpc.publicnode.com"
SOURCE_ALIAS: Final[str] = "joint_arbiter_live"
LEDGER_NAME: Final[str] = "shadow.sqlite3"
PLAN_NAME: Final[str] = "plan.json"
REPORT_NAME: Final[str] = "shadow_report.json"
STOP_FILE_NAME: Final[str] = "STOP"

SHADOW_REPORT_SCHEMA: Final[str] = "oasis.reth-joint-arbiter-shadow.v1"
PLAN_SCHEMA: Final[str] = "oasis.reth-joint-arbiter-plan.v1"
LIFECYCLE_REPORT_SCHEMA: Final[str] = "oasis.opportunity-lifecycle-report.v1"
RUST_CL_DEPTH_SCHEMA: Final[str] = "oasis.rust-cl-depth-eval.v1"
RUST_DIRECT_MODES: Final[frozenset[str]] = frozenset({"off", "shadow"})
RUST_WSTETH_TWO_HOP_SCHEMA: Final[str] = "oasis.rust-wsteth-two-hop-eval.v1"
RUST_TWO_HOP_MODES: Final[frozenset[str]] = frozenset({"off", "shadow"})
RUST_RETH_ARBITER_SCHEMA: Final[str] = "oasis.rust-reth-arbiter-eval.v1"
RUST_ARBITER_MODES: Final[frozenset[str]] = frozenset({"off", "shadow"})
RUST_JOINT_BLOCK_SCHEMA: Final[str] = "oasis.rust-reth-joint-block.v1"
RUST_JOINT_BLOCK_MODES: Final[frozenset[str]] = frozenset({"off", "shadow"})
RUST_JOINT_VERDICT_SCHEMA: Final[str] = "oasis.rust-reth-joint-block-verdict.v1"
RUST_JOINT_VERDICT_MODES: Final[frozenset[str]] = frozenset({"off", "shadow"})
RUST_SIZE_SWEEP_SCHEMA: Final[str] = "oasis.rust-reth-joint-block-size-sweep.v1"
RUST_SIZE_SWEEP_MODES: Final[frozenset[str]] = frozenset({"off", "shadow"})
SIZE_SWEEP_CAPACITY_MODES: Final[frozenset[str]] = frozenset(
    {"unbounded", "collateral", "collateral_plus_eip4895"}
)
BOUNDED_SIZE_SWEEP_CAPACITY_MODES: Final[frozenset[str]] = frozenset(
    {"collateral", "collateral_plus_eip4895"}
)
DEFAULT_SIZE_SWEEP_CAPACITY_MODE: Final[str] = "unbounded"
RUST_SIZE_SWEEP_CAPACITY_RESPONSE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "capacity_bounded",
        "max_collateral_eth_wei",
        "max_burnable_reth_wei",
        "sizes_filtered_by_capacity",
        "unbounded_best_size_reth_wei",
        "unbounded_best_expected_net_profit_wei",
        "unbounded_would_exceed_capacity",
    }
)
DEFAULT_SWEEP_SIZES_RETH: Final[str] = "0.05,0.1,0.25,0.5,1,2,5"
MAX_CONFIGURED_SWEEP_SIZES: Final[int] = 31
MAX_TOTAL_SWEEP_SIZES: Final[int] = 32
RUST_FASTPATH_LIB_ENV: Final[str] = "OASIS_FASTPATH_LIB"

DEFAULT_MAX_BLOCKS: Final[int] = 45
DEFAULT_MAX_REQUESTS: Final[int] = 400
DEFAULT_POLL_INTERVAL_S: Final[str] = "3"
DEFAULT_MIN_INTERVAL_MS: Final[int] = 250
DEFAULT_CONFIRMATIONS: Final[int] = 0
DEFAULT_INVENTORY_RETH_WEI: Final[int] = 0
DEFAULT_INVENTORY_REFILL_COST_BPS: Final[int] = 5
DEFAULT_HAIRCUT_BPS: Final[str] = "10"
DEFAULT_STRESS_BASE_FEES_GWEI: Final[str] = "0.05,0.3,0.6,2.0"
DEFAULT_MAX_TICKS_PER_POOL: Final[int] = 4
DEFAULT_FAST_INCLUSION_LAG_BLOCKS: Final[int] = 1
DEFAULT_SLOW_INCLUSION_LAG_BLOCKS: Final[int] = 2
MAX_CATCHUP_BLOCKS: Final[int] = 64
MAX_STRESS_POINTS: Final[int] = 32
MAX_RESPONSE_BYTES: Final[int] = 16 * 1024 * 1024
MAX_LIFECYCLE_MODEL_BYTES: Final[int] = 32 * 1024 * 1024
INT128_BOUND: Final[int] = 1 << 127
UINT256_BOUND: Final[int] = 1 << 256

# Direct 3-pool canonical registry: Ekubo 0x964a1828 + UniV4 0xc1acf514 + UniV4 0xe8cd99d0.
UNIV4_DIRECT_C1ACF514_VENUE: Final[str] = "univ4_eth_reth_c1acf514"
UNIV4_DIRECT_C1ACF514_LP_FEE: Final[int] = 20_500
UNIV4_DIRECT_C1ACF514_TICK_SPACING: Final[int] = DEFAULT_VENUE_TICK_SPACINGS[
    UNIV4_DIRECT_C1ACF514_VENUE
]
UNIV4_DIRECT_E8CD99D0_VENUE: Final[str] = "univ4_eth_reth_e8cd99d0"
UNIV4_DIRECT_E8CD99D0_LP_FEE: Final[int] = 500
UNIV4_DIRECT_E8CD99D0_TICK_SPACING: Final[int] = DEFAULT_VENUE_TICK_SPACINGS[
    UNIV4_DIRECT_E8CD99D0_VENUE
]
EKUBO_ETH_RETH_TICK_SPACING: Final[int] = DEFAULT_VENUE_TICK_SPACINGS[EKUBO_ETH_RETH_VENUE]

# Sorted ascending by canonical pool_id: 0xc1acf514..., then 0xe8cd99d0...
V4_DIRECT_POOLS: Final[tuple[tuple[str, str, int, int], ...]] = tuple(
    sorted(
        (
            (
                UNIV4_C1ACF514_POOL_ID,
                UNIV4_DIRECT_C1ACF514_VENUE,
                UNIV4_DIRECT_C1ACF514_LP_FEE,
                UNIV4_DIRECT_C1ACF514_TICK_SPACING,
            ),
            (
                UNIV4_E8CD99D0_POOL_ID,
                UNIV4_DIRECT_E8CD99D0_VENUE,
                UNIV4_DIRECT_E8CD99D0_LP_FEE,
                UNIV4_DIRECT_E8CD99D0_TICK_SPACING,
            ),
        )
    )
)

CANONICAL_DIRECT_POOL_IDS: Final[tuple[str, ...]] = tuple(
    sorted((EKUBO_ETH_RETH_POOL_ID, UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID))
)

CANONICAL_DIRECT_VENUE_BY_POOL_ID: Final[dict[str, str]] = {
    EKUBO_ETH_RETH_POOL_ID: EKUBO_ETH_RETH_VENUE,
    UNIV4_C1ACF514_POOL_ID: UNIV4_DIRECT_C1ACF514_VENUE,
    UNIV4_E8CD99D0_POOL_ID: UNIV4_DIRECT_E8CD99D0_VENUE,
}

# Sorted ascending by canonical pool_id: 0x5a28ed79..., then 0xf24af07c...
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

SEL_AGGREGATE3: Final[bytes] = _selector("aggregate3((address,bool,bytes)[])")
SEL_GET_BLOCK_NUMBER: Final[bytes] = _selector("getBlockNumber()")
SEL_GET_EXCHANGE_RATE: Final[bytes] = _selector("getExchangeRate()")
SEL_GET_TOTAL_COLLATERAL: Final[bytes] = _selector("getTotalCollateral()")
SEL_V4_GET_SLOT0: Final[bytes] = _selector("getSlot0(bytes32)")
SEL_V4_GET_LIQUIDITY: Final[bytes] = _selector("getLiquidity(bytes32)")

# [0] getBlockNumber, [1] getExchangeRate, [2] getTotalCollateral,
# [3] Ekubo direct, [4..7] 2 UniV4 direct (slot0 + liq),
# [8] Ekubo wstETH, [9..12] 2 UniV4 wstETH (slot0 + liq) -> 13 fixed subcalls before minipools.
BASE_SUBCALLS_COUNT: Final[int] = 3 + 1 + 2 * len(V4_DIRECT_POOLS) + 1 + 2 * len(V4_WSTETH_POOLS)

BASE_ALLOWED_METHODS: Final[frozenset[str]] = frozenset(
    {"eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_call"}
)
BURN_RECEIPT_METHODS: Final[frozenset[str]] = frozenset(
    {"eth_getLogs", "eth_getTransactionReceipt"}
)
ALLOWED_METHODS: Final[frozenset[str]] = BASE_ALLOWED_METHODS | BURN_RECEIPT_METHODS
_WIN_COUNT_BUCKETS: Final[tuple[str, ...]] = (*ROUTE_FAMILIES, "none")
LIFECYCLE_FLIP_KINDS: Final[tuple[str, ...]] = (
    "unchanged",
    "slow_to_fast",
    "fast_to_slow",
    "eligible_to_none",
    "other",
)

_QTY_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{1,64}")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{64}")
_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{40}")
_BURN_DATA_RE: Final[re.Pattern[str]] = re.compile(r"0x[0-9a-fA-F]{192}")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_HEX_DATA_RE: Final[re.Pattern[str]] = re.compile(r"0x(?:[0-9a-fA-F]{2})*")
_METHOD_SAFE_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_]{1,48}")
_POLL_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"(0|[1-9][0-9]*)(?:\.([0-9]{1,3}))?")
_NONNEG_INT_RE: Final[re.Pattern[str]] = re.compile(r"0|[1-9][0-9]*")
_POS_INT_RE: Final[re.Pattern[str]] = re.compile(r"[1-9][0-9]*")
_GWEI_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]{1,9})?")
_RETH_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]{1,18})?")

HttpPost = reth_public.HttpPost
validate_rpc_url = reth_public.validate_rpc_url


class MalformedResponse(ValueError):
    """A provider response failed strict structural or semantic validation."""


class JointShadowFault(Exception):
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


def authority_flags() -> dict[str, bool]:
    """Locked zero-authority & direct-gate-isolation flags attached to all sealed payloads."""
    return {
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


# ---------------------------------------------------------------------------
# Strict JSON, hex, numeric, filesystem, and clock helpers (zero floats)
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


def reject_floats(value: object, label: str) -> None:
    """Recursively reject any Python ``float`` in serialized structures."""
    if type(value) is float:
        raise ValueError(f"float leaked into {label}")
    if isinstance(value, Mapping):
        for key, item in value.items():
            reject_floats(item, f"{label}.{key}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            reject_floats(item, f"{label}[{idx}]")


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


def require_nested_non_authority(obj: object, label: str) -> None:
    """Recursively fail closed if any nested authority flag is not strictly ``False``."""
    if isinstance(obj, Mapping):
        for flag in (
            "execution_eligible",
            "release_permitted",
            "promotion_evaluated",
            "counts_toward_direct_5bps_gate",
        ):
            if flag in obj and obj[flag] is not False:
                raise ValueError(f"{label} nested {flag} must be false")
        for child in obj.values():
            require_nested_non_authority(child, label)
    elif isinstance(obj, list | tuple):
        for child in obj:
            require_nested_non_authority(child, label)


def validate_inclusion_lag_blocks(value: object, label: str) -> int:
    """Strictly require a positive ``int`` inclusion lag (rejects bool, float, <= 0)."""
    if type(value) is not int or value < 1:
        raise ValueError(f"{label} must be a positive strict int, got {value!r}")
    return value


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


def parse_stress_base_fees_gwei(raw: str) -> tuple[tuple[str, int], ...]:
    """Parse comma-separated Gwei values via exact ``Decimal``/``Fraction`` into integer wei."""
    if type(raw) is not str or not raw.strip():
        raise ValueError("stress_base_fees_gwei must be a non-empty comma-separated list")
    tokens = [part.strip() for part in raw.split(",")]
    if not tokens or len(tokens) > MAX_STRESS_POINTS:
        raise ValueError(f"stress_base_fees_gwei must contain 1..{MAX_STRESS_POINTS} entries")

    parsed: list[tuple[str, int]] = []
    seen_wei: set[int] = set()
    for token in tokens:
        if _GWEI_DECIMAL_RE.fullmatch(token) is None:
            raise ValueError(
                f"invalid Gwei value {token!r}: expected non-negative decimal with <= 9 decimals"
            )
        dec = Decimal(token)
        exact_wei = Fraction(dec) * GWEI
        if exact_wei.denominator != 1:
            raise ValueError(f"Gwei value {token!r} does not resolve to an exact integer wei")
        wei_val = exact_wei.numerator
        if wei_val in seen_wei:
            raise ValueError(f"duplicate stress base fee: {token!r} ({wei_val} wei)")
        seen_wei.add(wei_val)
        parsed.append((token, wei_val))
    return tuple(parsed)


def validate_sweep_sizes_reth_wei(sizes: Sequence[int]) -> tuple[int, ...]:
    """Validate 1..=31 unique positive rETH burn sizes (< 2**127 wei), sorted ascending."""
    if isinstance(sizes, str | bytes | bytearray | Mapping) or not isinstance(sizes, Sequence):
        raise ValueError("sweep_sizes_reth_wei must be a sequence of positive ints")
    if not 1 <= len(sizes) <= MAX_CONFIGURED_SWEEP_SIZES:
        raise ValueError(
            f"sweep_sizes_reth_wei must contain 1..{MAX_CONFIGURED_SWEEP_SIZES} sizes, "
            f"got {len(sizes)}"
        )
    seen: set[int] = set()
    for idx, val in enumerate(sizes):
        if type(val) is not int or not 0 < val < INT128_BOUND:
            raise ValueError(
                f"sweep_sizes_reth_wei[{idx}] must be a positive strict int below 2**127, "
                f"got {val!r}"
            )
        if val in seen:
            raise ValueError(f"duplicate sweep size in sweep_sizes_reth_wei: {val}")
        seen.add(val)
    return tuple(sorted(seen))


def parse_sweep_sizes_reth(raw: str) -> tuple[int, ...]:
    """Parse comma-separated decimal rETH sizes purely via integer string math (zero floats)."""
    if type(raw) is not str or not raw.strip():
        raise ValueError("sweep_sizes_reth must be a non-empty comma-separated list")
    tokens = [part.strip() for part in raw.split(",")]
    if not 1 <= len(tokens) <= MAX_CONFIGURED_SWEEP_SIZES:
        raise ValueError(
            f"sweep_sizes_reth must contain 1..{MAX_CONFIGURED_SWEEP_SIZES} sizes, "
            f"got {len(tokens)}"
        )
    parsed: list[int] = []
    seen: set[int] = set()
    for token in tokens:
        if _RETH_DECIMAL_RE.fullmatch(token) is None:
            raise ValueError(
                f"invalid rETH sweep size {token!r}: expected non-negative decimal with <= 18 dp"
            )
        if "." in token:
            whole_part, frac_part = token.split(".", 1)
            wei_val = int(whole_part, 10) * WAD + int(frac_part.ljust(18, "0"), 10)
        else:
            wei_val = int(token, 10) * WAD
        if not 0 < wei_val < INT128_BOUND:
            raise ValueError(
                f"rETH sweep size {token!r} resolves to {wei_val} wei (must be in 1..2**127-1)"
            )
        if wei_val in seen:
            raise ValueError(f"duplicate rETH sweep size: {token!r} ({wei_val} wei)")
        seen.add(wei_val)
        parsed.append(wei_val)
    return tuple(sorted(parsed))


DEFAULT_SWEEP_SIZES_RETH_WEI: Final[tuple[int, ...]] = parse_sweep_sizes_reth(
    DEFAULT_SWEEP_SIZES_RETH
)


def build_block_sweep_sizes_reth_wei(
    configured_sweep_sizes_wei: Sequence[int],
    *,
    probe_size_reth_wei: int,
    minipool_prediction: Mapping[str, Any] | None = None,
) -> tuple[tuple[int, ...], int | None, bool]:
    """Build sorted unique per-block sweep sizes (<= 32) with causal EIP-4895 injection.

    Always includes ``probe_size_reth_wei`` so fixed-probe vs optimal comparison is exact.
    When ``minipool_prediction`` carries a verified causal EIP-4895 minipool deposit with
    positive ``predicted_reth_floor_wei`` in ``1..2**127-1`` (and ``len < 32``), automatically
    injects that size into the block's sorted unique sweep grid.
    """
    validated = validate_sweep_sizes_reth_wei(configured_sweep_sizes_wei)
    if type(probe_size_reth_wei) is not int or not 0 < probe_size_reth_wei < INT128_BOUND:
        raise ValueError("probe_size_reth_wei must be a positive int below 2**127")
    size_set: set[int] = set(validated)
    size_set.add(probe_size_reth_wei)

    injected_wei: int | None = None
    eip4895_injected = False
    if minipool_prediction is not None:
        mp_count = minipool_prediction.get("minipool_count")
        mp_share = minipool_prediction.get("total_minipool_user_share_wei")
        raw_pred = minipool_prediction.get("predicted_reth_floor_wei")
        if (
            type(mp_count) is int
            and mp_count > 0
            and type(mp_share) is int
            and mp_share > 0
            and type(raw_pred) is int
            and 0 < raw_pred < INT128_BOUND
            and raw_pred not in size_set
            and len(size_set) < MAX_TOTAL_SWEEP_SIZES
        ):
            size_set.add(raw_pred)
            injected_wei = raw_pred
            eip4895_injected = True

    return tuple(sorted(size_set)), injected_wei, eip4895_injected


def validate_size_sweep_capacity_mode(mode: object) -> str:
    """Validate opt-in size-sweep capacity-bounding mode (fail-closed)."""
    if type(mode) is not str or mode not in SIZE_SWEEP_CAPACITY_MODES:
        raise ValueError(
            "size_sweep_capacity_mode must be 'unbounded', 'collateral', or "
            "'collateral_plus_eip4895'"
        )
    return mode


def compute_max_burnable_reth_wei(
    effective_collateral_eth_wei: int,
    exchange_rate_wad: int,
) -> int:
    """Exact pure-integer floor division matching Rocket Pool burn capacity."""
    if (
        type(effective_collateral_eth_wei) is not int
        or not 0 <= effective_collateral_eth_wei < UINT256_BOUND
    ):
        raise ValueError("effective_collateral_eth_wei must be a strict int in 0..2**256-1")
    if type(exchange_rate_wad) is not int or not 1 <= exchange_rate_wad < UINT256_BOUND:
        raise ValueError("exchange_rate_wad must be a strict int in 1..2**256-1")
    max_burnable = (effective_collateral_eth_wei * WAD) // exchange_rate_wad
    if max_burnable >= UINT256_BOUND:
        raise ValueError("max_burnable_reth_wei exceeds uint256")
    return max_burnable


def resolve_effective_collateral_eth_wei(
    capacity_mode: str,
    *,
    reth_total_collateral_wei: int,
    minipool_prediction: Mapping[str, Any] | None = None,
) -> int | None:
    """Compute exact pure-integer ETH collateral cap for capacity-bounded size sweeps."""
    checked_mode = validate_size_sweep_capacity_mode(capacity_mode)
    if checked_mode == "unbounded":
        return None
    if (
        type(reth_total_collateral_wei) is not int
        or not 0 <= reth_total_collateral_wei < UINT256_BOUND
    ):
        raise ValueError("reth_total_collateral_wei must be a strict int in 0..2**256-1")
    if checked_mode == "collateral":
        return reth_total_collateral_wei

    if minipool_prediction is None:
        return reth_total_collateral_wei
    if not isinstance(minipool_prediction, Mapping):
        raise ValueError("minipool_prediction must be a mapping or None")

    if "total_minipool_user_share_wei" in minipool_prediction:
        mp_share = minipool_prediction["total_minipool_user_share_wei"]
        if type(mp_share) is not int or not 0 <= mp_share < UINT256_BOUND:
            raise ValueError(
                "minipool_prediction.total_minipool_user_share_wei must be a uint256 int"
            )
        mp_count = minipool_prediction.get("minipool_count")
        if mp_count is not None:
            if type(mp_count) is not int or mp_count < 0:
                raise ValueError("minipool_prediction.minipool_count must be a non-negative int")
            if mp_count == 0 and mp_share != 0:
                raise ValueError(
                    "minipool_prediction.total_minipool_user_share_wei must be 0 when "
                    "minipool_count == 0"
                )
        effective = reth_total_collateral_wei + mp_share
        raw_total_eth = minipool_prediction.get("total_eth_wei")
        if raw_total_eth is not None:
            if type(raw_total_eth) is not int or not 0 <= raw_total_eth < UINT256_BOUND:
                raise ValueError("minipool_prediction.total_eth_wei must be a uint256 int")
            if (
                minipool_prediction.get("parent_collateral_wei") == reth_total_collateral_wei
                and raw_total_eth != effective
            ):
                raise ValueError(
                    "minipool_prediction.total_eth_wei conflicts with "
                    "reth_total_collateral_wei + total_minipool_user_share_wei"
                )
    elif "total_eth_wei" in minipool_prediction:
        raw_total_eth = minipool_prediction["total_eth_wei"]
        if type(raw_total_eth) is not int or not 0 <= raw_total_eth < UINT256_BOUND:
            raise ValueError("minipool_prediction.total_eth_wei must be a uint256 int")
        effective = max(reth_total_collateral_wei, raw_total_eth)
    else:
        effective = reth_total_collateral_wei

    if effective >= UINT256_BOUND:
        raise ValueError("effective_collateral_eth_wei exceeds uint256")
    return effective


def apply_capacity_cap_size_injection(
    base_sweep_sizes_wei: Sequence[int],
    *,
    probe_size_reth_wei: int,
    max_burnable_reth_wei: int,
    eip4895_injected_wei: int | None = None,
    eip4895_injected: bool = False,
) -> tuple[tuple[int, ...], int | None, bool, int | None, bool]:
    """Auto-inject boundary ``q_cap = min(max_burnable_reth_wei, max(base_sweep_sizes_wei))``.

    Keeps the sorted unique sweep grid within ``<= MAX_TOTAL_SWEEP_SIZES`` (32) and always
    preserves ``probe_size_reth_wei``. If the grid already has 32 sizes, drops the largest
    non-probe size strictly above ``q_cap`` first so ``q_cap`` fits cleanly.
    """
    if not base_sweep_sizes_wei or len(base_sweep_sizes_wei) > MAX_TOTAL_SWEEP_SIZES:
        raise ValueError(
            f"base_sweep_sizes_wei must contain 1..{MAX_TOTAL_SWEEP_SIZES} sizes, "
            f"got {len(base_sweep_sizes_wei)}"
        )
    if type(probe_size_reth_wei) is not int or not 0 < probe_size_reth_wei < INT128_BOUND:
        raise ValueError("probe_size_reth_wei must be a positive int below 2**127")
    if type(max_burnable_reth_wei) is not int or not 0 <= max_burnable_reth_wei < UINT256_BOUND:
        raise ValueError("max_burnable_reth_wei must be a uint256 int")

    size_set: set[int] = set(base_sweep_sizes_wei)
    if probe_size_reth_wei not in size_set:
        raise ValueError("base_sweep_sizes_wei must include probe_size_reth_wei")

    q_cap = min(max_burnable_reth_wei, max(size_set))
    cap_injected_wei: int | None = None
    cap_injected = False
    final_eip4895_wei = eip4895_injected_wei
    final_eip4895_injected = eip4895_injected

    if 0 < q_cap < INT128_BOUND and q_cap not in size_set:
        if len(size_set) < MAX_TOTAL_SWEEP_SIZES:
            size_set.add(q_cap)
            cap_injected_wei = q_cap
            cap_injected = True
        else:
            droppable_above = [s for s in size_set if s > q_cap and s != probe_size_reth_wei]
            if droppable_above:
                evicted = max(droppable_above)
                size_set.remove(evicted)
                if final_eip4895_injected and final_eip4895_wei == evicted:
                    final_eip4895_wei = None
                    final_eip4895_injected = False
                size_set.add(q_cap)
                cap_injected_wei = q_cap
                cap_injected = True

    return (
        tuple(sorted(size_set)),
        final_eip4895_wei,
        final_eip4895_injected,
        cap_injected_wei,
        cap_injected,
    )


def format_exact_gwei_decimal(wei_exact: Fraction, *, places: int = 9) -> str:
    """Format an exact non-negative wei ``Fraction`` as a pure-integer Gwei decimal string."""
    if wei_exact < 0:
        raise ValueError("wei_exact must be non-negative")
    scale = 10**places
    scaled = (wei_exact.numerator * scale) // (wei_exact.denominator * GWEI)
    whole, frac = divmod(scaled, scale)
    frac_text = f"{frac:0{places}d}".rstrip("0")
    return f"{whole}.{frac_text}" if frac_text else str(whole)


def validate_confirmations(confirmations: object) -> int:
    """Accept only strict ``int`` values ``0`` or ``1`` (rejects ``bool``, floats, out-of-range)."""
    if type(confirmations) is not int or confirmations not in (0, 1):
        raise ValueError(f"confirmations must be a strict int in {{0, 1}}, got {confirmations!r}")
    return confirmations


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


def _is_macos_system_alias(part: Path) -> bool:
    return (
        sys.platform == "darwin"
        and part.parent == Path("/")
        and part.name in {"var", "tmp"}
        and part.resolve() == Path("/private") / part.name
    )


def reject_symlink_ancestors(path: Path, label: str) -> None:
    """Refuse symlinks on ``path`` or any ancestor (allowing macOS ``/var`` and ``/tmp``)."""
    for part in (path, *path.absolute().parents):
        if part.is_symlink() and not _is_macos_system_alias(part):
            raise ValueError(f"refusing symlink component in {label}: {part}")


def write_json_exclusive(path: Path, record: Mapping[str, Any]) -> None:
    """Atomically write synced canonical JSON refusing symlinks and overwrites."""
    reject_symlink_ancestors(path, str(path.name))
    if os.path.lexists(path):
        raise FileExistsError(f"refusing to overwrite existing file: {path}")
    parent = path.parent
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    reject_symlink_ancestors(parent, f"{path.name} parent")
    if not parent.is_dir():
        raise ValueError(f"parent is not a directory: {parent}")
    reject_floats(record, str(path.name))
    encoded = canonical_json(record)
    with tempfile.NamedTemporaryFile(dir=parent) as staged:
        staged.write(encoded)
        staged.flush()
        os.fsync(staged.fileno())
        os.link(staged.name, path)


def _write_report_atomic(out_dir: Path, report: Mapping[str, Any]) -> None:
    reject_symlink_ancestors(out_dir / REPORT_NAME, REPORT_NAME)
    reject_floats(report, REPORT_NAME)
    payload = canonical_json(report)
    with tempfile.NamedTemporaryFile(dir=out_dir, delete_on_close=False) as tmp:
        tmp.write(payload)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp.close()
        os.replace(tmp.name, out_dir / REPORT_NAME)


def seal_report(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` over all fields except ``report_sha256``."""
    body = {k: v for k, v in fields.items() if k != "report_sha256"}
    reject_floats(body, "report")
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


# ---------------------------------------------------------------------------
# Pre-committed Plan Builder (sealed BEFORE any RPC I/O)
# ---------------------------------------------------------------------------


def build_joint_arbiter_plan(
    *,
    probe_size_reth_wei: int,
    inventory_reth_wei: int,
    inventory_refill_cost_bps: int,
    haircut_bps_candidates: Sequence[int],
    stress_base_fees: Sequence[tuple[str, int]],
    confirmations: int,
    max_ticks_per_pool: int = DEFAULT_MAX_TICKS_PER_POOL,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    max_bribe_share_bps: int = DEFAULT_MAX_BRIBE_SHARE_BPS,
    rust_direct_mode: str = "off",
    rust_two_hop_mode: str = "off",
    rust_arbiter_mode: str = "off",
    rust_joint_block_mode: str = "off",
    rust_joint_verdict_mode: str = "off",
    rust_size_sweep_mode: str = "off",
    sweep_sizes_reth_wei: Sequence[int] | None = None,
    size_sweep_capacity_mode: str = DEFAULT_SIZE_SWEEP_CAPACITY_MODE,
    lifecycle_model_sha256: str | None = None,
    fast_inclusion_lag_blocks: int = DEFAULT_FAST_INCLUSION_LAG_BLOCKS,
    slow_inclusion_lag_blocks: int = DEFAULT_SLOW_INCLUSION_LAG_BLOCKS,
    capture_burn_receipts: bool = False,
) -> dict[str, Any]:
    """Build and seal the deterministic pre-committed ``plan.json`` payload."""
    checked_conf = validate_confirmations(confirmations)
    if type(capture_burn_receipts) is not bool:
        raise TypeError("capture_burn_receipts must be a strict bool")
    checked_fast_lag = validate_inclusion_lag_blocks(
        fast_inclusion_lag_blocks, "fast_inclusion_lag_blocks"
    )
    checked_slow_lag = validate_inclusion_lag_blocks(
        slow_inclusion_lag_blocks, "slow_inclusion_lag_blocks"
    )
    if lifecycle_model_sha256 is not None and (
        type(lifecycle_model_sha256) is not str
        or _SHA256_RE.fullmatch(lifecycle_model_sha256) is None
    ):
        raise ValueError("lifecycle_model_sha256 must be a 64-character lowercase hex SHA-256")
    if type(probe_size_reth_wei) is not int or not 0 < probe_size_reth_wei < INT128_BOUND:
        raise ValueError("probe_size_reth_wei must be a positive int below 2**127")
    if type(inventory_reth_wei) is not int or inventory_reth_wei < 0:
        raise ValueError("inventory_reth_wei must be a non-negative int")
    if (
        type(inventory_refill_cost_bps) is not int
        or not 0 <= inventory_refill_cost_bps <= BPS_DENOM
    ):
        raise ValueError(f"inventory_refill_cost_bps must be in 0..{BPS_DENOM}")
    if type(min_net_profit_wei) is not int or min_net_profit_wei < 0:
        raise ValueError("min_net_profit_wei must be a non-negative int")
    if type(max_bribe_share_bps) is not int or not 0 <= max_bribe_share_bps <= BPS_DENOM:
        raise ValueError(f"max_bribe_share_bps must be in 0..{BPS_DENOM}")
    if type(rust_direct_mode) is not str or rust_direct_mode not in RUST_DIRECT_MODES:
        raise ValueError("rust_direct_mode must be 'off' or 'shadow'")
    if type(rust_two_hop_mode) is not str or rust_two_hop_mode not in RUST_TWO_HOP_MODES:
        raise ValueError("rust_two_hop_mode must be 'off' or 'shadow'")
    if type(rust_arbiter_mode) is not str or rust_arbiter_mode not in RUST_ARBITER_MODES:
        raise ValueError("rust_arbiter_mode must be 'off' or 'shadow'")
    if (
        type(rust_joint_block_mode) is not str
        or rust_joint_block_mode not in RUST_JOINT_BLOCK_MODES
    ):
        raise ValueError("rust_joint_block_mode must be 'off' or 'shadow'")
    if (
        type(rust_joint_verdict_mode) is not str
        or rust_joint_verdict_mode not in RUST_JOINT_VERDICT_MODES
    ):
        raise ValueError("rust_joint_verdict_mode must be 'off' or 'shadow'")
    if type(rust_size_sweep_mode) is not str or rust_size_sweep_mode not in RUST_SIZE_SWEEP_MODES:
        raise ValueError("rust_size_sweep_mode must be 'off' or 'shadow'")
    checked_capacity_mode = validate_size_sweep_capacity_mode(size_sweep_capacity_mode)
    if (
        rust_size_sweep_mode != "shadow"
        and checked_capacity_mode != DEFAULT_SIZE_SWEEP_CAPACITY_MODE
    ):
        raise ValueError(
            "size_sweep_capacity_mode other than 'unbounded' requires rust_size_sweep_mode='shadow'"
        )
    validated_sweep_sizes: tuple[int, ...] | None = (
        None
        if sweep_sizes_reth_wei is None
        else validate_sweep_sizes_reth_wei(sweep_sizes_reth_wei)
    )
    validated_haircuts = validate_haircut_bps_candidates(haircut_bps_candidates)
    if not stress_base_fees:
        raise ValueError("stress_base_fees must be non-empty")

    wsteth_plan = wsteth_two_hop_ladder_plan(
        probe_size_reth_wei, STANDARD_SIZES_WEI, max_ticks_per_pool=max_ticks_per_pool
    )
    body: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "chain_id": CHAIN_ID,
        "confirmations": checked_conf,
        "probe_size_reth_wei": str(probe_size_reth_wei),
        "inventory_reth_wei": str(inventory_reth_wei),
        "inventory_refill_cost_bps": inventory_refill_cost_bps,
        "light_inventory_enabled": inventory_reth_wei >= probe_size_reth_wei,
        "haircut_bps_candidates": list(validated_haircuts),
        "stress_base_fees": [
            {"base_fee_gwei": label, "base_fee_wei": wei} for label, wei in stress_base_fees
        ],
        "min_net_profit_wei": min_net_profit_wei,
        "max_bribe_share_bps": max_bribe_share_bps,
        "max_ticks_per_pool": max_ticks_per_pool,
        "rust_two_hop_mode": rust_two_hop_mode,
        "direct_pool_ids": list(CANONICAL_DIRECT_POOL_IDS),
        "wsteth_leg1_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
        "wsteth_leg2_pool_ids": list(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS),
        "wsteth_two_hop_plan": wsteth_plan,
        "gas_defaults": {
            "light_inventory": DEFAULT_LIGHT_INVENTORY_GAS,
            "direct_ekubo": DEFAULT_DIRECT_EKUBO_GAS,
            "direct_univ4": DEFAULT_DIRECT_UNIV4_GAS,
            "wsteth_two_hop": DEFAULT_WSTETH_TWO_HOP_GAS,
            "competitor_wsteth_median": DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
        },
        **authority_flags(),
    }
    if lifecycle_model_sha256 is not None:
        body["lifecycle_model_sha256"] = lifecycle_model_sha256
        body["fast_inclusion_lag_blocks"] = checked_fast_lag
        body["slow_inclusion_lag_blocks"] = checked_slow_lag
        body["lifecycle_revert_share_of_miss_bps"] = DEFAULT_REVERT_SHARE_OF_MISS_BPS
    if capture_burn_receipts:
        body["capture_burn_receipts"] = True
    if rust_direct_mode == "shadow":
        body["rust_direct_mode"] = "shadow"
    if rust_arbiter_mode == "shadow":
        body["rust_arbiter_mode"] = "shadow"
    if rust_joint_block_mode == "shadow":
        body["rust_joint_block_mode"] = "shadow"
    if rust_joint_verdict_mode == "shadow":
        body["rust_joint_verdict_mode"] = "shadow"
    if rust_size_sweep_mode == "shadow":
        effective_sweep_sizes = (
            DEFAULT_SWEEP_SIZES_RETH_WEI if validated_sweep_sizes is None else validated_sweep_sizes
        )
        body["rust_size_sweep_mode"] = "shadow"
        body["sweep_sizes_reth_wei"] = [str(s) for s in effective_sweep_sizes]
        if checked_capacity_mode != DEFAULT_SIZE_SWEEP_CAPACITY_MODE:
            body["size_sweep_capacity_mode"] = checked_capacity_mode
    return {**body, "plan_sha256": sha256_hex(canonical_json(body))}


# ---------------------------------------------------------------------------
# Opt-in Lifecycle Model Verification & Calibrated EV Arbitration Helpers
# ---------------------------------------------------------------------------


def empty_lifecycle_flip_counts() -> dict[str, int]:
    return dict.fromkeys(LIFECYCLE_FLIP_KINDS, 0)


def empty_burn_route_class_counts() -> dict[str, int]:
    return dict.fromkeys(ROUTE_CLASSES, 0)


def verify_lifecycle_model_payload(
    raw_model: object,
    *,
    fast_lag_blocks: int,
    slow_lag_blocks: int,
    label: str = "lifecycle_model",
) -> dict[str, Any]:
    """Fail-closed verification of a sealed ``oasis.opportunity-lifecycle-model.v1`` mapping."""
    checked_fast = validate_inclusion_lag_blocks(fast_lag_blocks, "fast_inclusion_lag_blocks")
    checked_slow = validate_inclusion_lag_blocks(slow_lag_blocks, "slow_inclusion_lag_blocks")
    if not isinstance(raw_model, dict):
        raise ValueError(f"{label} must be a JSON object")
    reject_floats(raw_model, label)
    require_nested_non_authority(raw_model, label)
    if not verify_lifecycle_model_seal(raw_model):
        raise ValueError(f"{label} seal verification failed")

    raw_lags = raw_model.get("lags")
    if not isinstance(raw_lags, list) or not raw_lags:
        raise ValueError(f"{label}.lags must be a non-empty list of positive ints")
    validated_lags: set[int] = set()
    for idx, entry in enumerate(raw_lags):
        lag_val = validate_inclusion_lag_blocks(entry, f"{label}.lags[{idx}]")
        if lag_val in validated_lags:
            raise ValueError(f"{label}.lags contains duplicate lag {lag_val}")
        validated_lags.add(lag_val)
    if checked_fast not in validated_lags:
        raise ValueError(
            f"{label}.lags ({sorted(validated_lags)}) missing fast_inclusion_lag_blocks="
            f"{checked_fast}"
        )
    if checked_slow not in validated_lags:
        raise ValueError(
            f"{label}.lags ({sorted(validated_lags)}) missing slow_inclusion_lag_blocks="
            f"{checked_slow}"
        )

    raw_pools = raw_model.get("pools")
    if not isinstance(raw_pools, dict):
        raise ValueError(f"{label}.pools must be a JSON object")
    raw_pool_count = raw_model.get("pool_count")
    if type(raw_pool_count) is not int or raw_pool_count != len(raw_pools):
        raise ValueError(f"{label}.pool_count disagrees with pools length")
    required_lags = tuple(sorted({checked_fast, checked_slow}))
    for pool_id, profile in raw_pools.items():
        if type(pool_id) is not str or not pool_id or pool_id != pool_id.lower():
            raise ValueError(f"{label}.pools contains invalid pool_id key {pool_id!r}")
        if not isinstance(profile, dict):
            raise ValueError(f"{label}.pools[{pool_id!r}] must be a JSON object")
        if type(profile.get("sufficient_samples")) is not bool:
            raise ValueError(f"{label}.pools[{pool_id!r}].sufficient_samples must be a strict bool")
        lag_metrics = profile.get("lag_metrics")
        if not isinstance(lag_metrics, dict):
            raise ValueError(f"{label}.pools[{pool_id!r}].lag_metrics must be a JSON object")
        for req_lag in required_lags:
            lag_entry: object = lag_metrics.get(str(req_lag))
            if lag_entry is None:
                lag_entry = lag_metrics.get(req_lag)
            if not isinstance(lag_entry, dict):
                raise ValueError(
                    f"{label}.pools[{pool_id!r}].lag_metrics missing required lag {req_lag}"
                )
            raw_rate = lag_entry.get("survival_net_rate_bps")
            if raw_rate is not None and (
                type(raw_rate) is not int or not 0 <= raw_rate <= BPS_DENOM
            ):
                raise ValueError(
                    f"{label}.pools[{pool_id!r}].lag_metrics[{req_lag}].survival_net_rate_bps "
                    "must be None or strict int in 0..10000"
                )
    return raw_model


def load_and_verify_lifecycle_model(
    path: Path,
    *,
    fast_lag_blocks: int,
    slow_lag_blocks: int,
) -> dict[str, Any]:
    """Load & verify a sealed lifecycle model or report JSON fail-closed BEFORE any RPC."""
    checked_fast = validate_inclusion_lag_blocks(fast_lag_blocks, "fast_inclusion_lag_blocks")
    checked_slow = validate_inclusion_lag_blocks(slow_lag_blocks, "slow_inclusion_lag_blocks")
    if not isinstance(path, Path):
        raise TypeError("lifecycle_model_json must be a Path")
    reject_symlink_ancestors(path, "--lifecycle-model-json")
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing or symlinked lifecycle model JSON: {path}")
    info = path.lstat()
    if info.st_size > MAX_LIFECYCLE_MODEL_BYTES:
        raise ValueError(
            f"lifecycle model JSON exceeds {MAX_LIFECYCLE_MODEL_BYTES} bytes: {path.name}"
        )
    with path.open("rb") as handle:
        raw = handle.read(MAX_LIFECYCLE_MODEL_BYTES + 1)
    if len(raw) > MAX_LIFECYCLE_MODEL_BYTES:
        raise ValueError(
            f"lifecycle model JSON exceeds {MAX_LIFECYCLE_MODEL_BYTES} bytes: {path.name}"
        )

    parsed = strict_json_loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("lifecycle model JSON must be a JSON object")
    reject_floats(parsed, "lifecycle_model_json")
    require_nested_non_authority(parsed, "lifecycle_model_json")

    schema = parsed.get("schema")
    if schema == LIFECYCLE_MODEL_SCHEMA:
        return verify_lifecycle_model_payload(
            parsed,
            fast_lag_blocks=checked_fast,
            slow_lag_blocks=checked_slow,
            label="lifecycle_model",
        )
    if schema == LIFECYCLE_REPORT_SCHEMA:
        for flag in (
            "execution_eligible",
            "release_permitted",
            "promotion_evaluated",
            "counts_toward_direct_5bps_gate",
        ):
            if parsed.get(flag) is not False:
                raise ValueError(f"lifecycle report carries unauthorized flag {flag!r}")
        if type(parsed.get("chain_id")) is not int or parsed["chain_id"] != CHAIN_ID:
            raise ValueError("lifecycle report chain_id must be 1")
        recorded_sha = parsed.get("report_sha256")
        if type(recorded_sha) is not str or _SHA256_RE.fullmatch(recorded_sha) is None:
            raise ValueError("lifecycle report missing valid report_sha256")
        body = {k: v for k, v in parsed.items() if k != "report_sha256"}
        if sha256_hex(canonical_json(body)) != recorded_sha:
            raise ValueError("lifecycle report report_sha256 verification failed")
        return verify_lifecycle_model_payload(
            parsed.get("lifecycle_model"),
            fast_lag_blocks=checked_fast,
            slow_lag_blocks=checked_slow,
            label="lifecycle_report.lifecycle_model",
        )
    raise ValueError(
        f"unsupported lifecycle model schema {schema!r}: expected "
        f"{LIFECYCLE_MODEL_SCHEMA!r} or {LIFECYCLE_REPORT_SCHEMA!r}"
    )


def lifecycle_pool_key_for_candidate(candidate: RethBurnRouteCandidate) -> str:
    """Resolve the canonical lifecycle-model pool key for one ``RethBurnRouteCandidate``."""
    if candidate.route_family == "direct_single" and len(candidate.pool_ids) == 1:
        return candidate.pool_ids[0]
    if candidate.route_family == "wsteth_two_hop" and candidate.pool_ids:
        return candidate.pool_ids[-1]
    if candidate.route_family == "direct_split" and candidate.pool_ids:
        return "direct_split:" + "+".join(sorted(candidate.pool_ids))
    if candidate.route_family == "light_inventory":
        return "light_inventory"
    return candidate.pool_ids[-1] if candidate.pool_ids else candidate.route_id


def classify_lifecycle_flip(
    raw_decision: RethBurnArbitrationDecision,
    calibrated_decision: RethBurnArbitrationDecision,
) -> str:
    """Classify winner transition from raw to lifecycle-calibrated arbitration."""
    raw_route = None if raw_decision.selected is None else raw_decision.selected.candidate.route_id
    cal_route = (
        None
        if calibrated_decision.selected is None
        else calibrated_decision.selected.candidate.route_id
    )
    if raw_route == cal_route:
        return "unchanged"
    raw_tier = (
        "none" if raw_decision.selected is None else raw_decision.selected.candidate.path_tier
    )
    cal_tier = (
        "none"
        if calibrated_decision.selected is None
        else calibrated_decision.selected.candidate.path_tier
    )
    if raw_tier == "slow" and cal_tier == "fast":
        return "slow_to_fast"
    if raw_tier == "fast" and cal_tier == "slow":
        return "fast_to_slow"
    if raw_tier != "none" and cal_tier == "none":
        return "eligible_to_none"
    return "other"


def calibrate_block_route_candidates(
    *,
    candidates: Sequence[RethBurnRouteCandidate],
    lifecycle_model: Mapping[str, Any],
    fast_lag_blocks: int,
    slow_lag_blocks: int,
    revert_share_of_miss_bps: int = DEFAULT_REVERT_SHARE_OF_MISS_BPS,
) -> tuple[tuple[RethBurnRouteCandidate, ...], list[str]]:
    """Apply empirical lifecycle survival/decay to candidates and list uncalibrated pool keys."""
    pools_map = lifecycle_model["pools"]
    calibrated_candidates: list[RethBurnRouteCandidate] = []
    uncalibrated_pools_set: set[str] = set()

    for cand in candidates:
        lag_blocks = fast_lag_blocks if cand.path_tier == "fast" else slow_lag_blocks
        pool_key = lifecycle_pool_key_for_candidate(cand)
        profile = pools_map.get(pool_key)
        if profile is None:
            uncalibrated_pools_set.add(pool_key)
            conservative_stub: dict[str, Any] = {
                "sufficient_samples": False,
                "lag_metrics": {str(lag_blocks): {"survival_net_rate_bps": None}},
            }
            cal_cand = apply_lifecycle_to_candidate(
                cand,
                conservative_stub,
                expected_inclusion_lag_blocks=lag_blocks,
                revert_share_of_miss_bps=revert_share_of_miss_bps,
                allow_uncalibrated=False,
            )
        else:
            lag_entry = profile["lag_metrics"].get(str(lag_blocks))
            if lag_entry is None:
                lag_entry = profile["lag_metrics"].get(lag_blocks)
            if (
                profile.get("sufficient_samples") is not True
                or not isinstance(lag_entry, Mapping)
                or lag_entry.get("survival_net_rate_bps") is None
            ):
                uncalibrated_pools_set.add(pool_key)
            cal_cand = apply_lifecycle_to_candidate(
                cand,
                profile,
                expected_inclusion_lag_blocks=lag_blocks,
                revert_share_of_miss_bps=revert_share_of_miss_bps,
                allow_uncalibrated=False,
            )
        calibrated_candidates.append(cal_cand)

    return tuple(calibrated_candidates), sorted(uncalibrated_pools_set)


def build_pool_lifecycle_adjustments(
    calibrated_candidates: Sequence[RethBurnRouteCandidate],
) -> dict[str, dict[str, int]]:
    """Build Rust ``pool_lifecycle_adjustments`` map matching calibrated Python candidates."""
    adjustments: dict[str, dict[str, int]] = {}
    for cand in calibrated_candidates:
        pool_key = lifecycle_pool_key_for_candidate(cand).lower()
        adj: dict[str, int] = {
            "win_prob_bps": cand.win_prob_bps,
            "revert_prob_bps": cand.revert_prob_bps,
        }
        if cand.revert_gas_used != 0:
            adj["revert_gas_used"] = cand.revert_gas_used
        if cand.opportunity_cost_wei != 0:
            adj["opportunity_cost_wei"] = cand.opportunity_cost_wei
        if pool_key in adjustments and adjustments[pool_key] != adj:
            raise ValueError(f"conflicting lifecycle adjustments for pool key {pool_key!r}")
        adjustments[pool_key] = adj
    return adjustments


def build_sweep_pool_lifecycle_adjustments(
    *,
    lifecycle_model: Mapping[str, Any],
    fast_lag_blocks: int,
    slow_lag_blocks: int,
    revert_share_of_miss_bps: int = DEFAULT_REVERT_SHARE_OF_MISS_BPS,
) -> dict[str, dict[str, int]]:
    """Build complete canonical 6-key Rust/Python lifecycle adjustments for multi-size sweeps."""
    stub_candidates: list[RethBurnRouteCandidate] = []
    for pool_id in CANONICAL_DIRECT_POOL_IDS:
        venue = CANONICAL_DIRECT_VENUE_BY_POOL_ID[pool_id]
        stub_candidates.append(
            RethBurnRouteCandidate(
                route_id=f"direct_single:{venue}",
                route_family="direct_single",
                path_tier="fast",
                venue=venue,
                pool_ids=(pool_id,),
                reth_burn_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
                eth_in_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
                gas_used=(
                    DEFAULT_DIRECT_EKUBO_GAS
                    if pool_id == EKUBO_ETH_RETH_POOL_ID
                    else DEFAULT_DIRECT_UNIV4_GAS
                ),
            )
        )
    for pool_id in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS:
        route_id = f"wsteth_two_hop:{pool_id[:10]}"
        stub_candidates.append(
            RethBurnRouteCandidate(
                route_id=route_id,
                route_family="wsteth_two_hop",
                path_tier="slow",
                venue=route_id,
                pool_ids=(EKUBO_ETH_WSTETH_POOL_ID, pool_id),
                reth_burn_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
                eth_in_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
                gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
            )
        )
    stub_candidates.append(
        RethBurnRouteCandidate(
            route_id="light_inventory",
            route_family="light_inventory",
            path_tier="fast",
            venue="light_inventory",
            pool_ids=(),
            reth_burn_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
            eth_in_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
            gas_used=DEFAULT_LIGHT_INVENTORY_GAS,
            requires_inventory_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
        )
    )
    calibrated, _ = calibrate_block_route_candidates(
        candidates=stub_candidates,
        lifecycle_model=lifecycle_model,
        fast_lag_blocks=fast_lag_blocks,
        slow_lag_blocks=slow_lag_blocks,
        revert_share_of_miss_bps=revert_share_of_miss_bps,
    )
    return build_pool_lifecycle_adjustments(calibrated)


def _evaluate_block_lifecycle_calibration_with_candidates(
    *,
    block_number: int,
    block_hash: str,
    epoch_id: str,
    probe_size_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    candidates: Sequence[RethBurnRouteCandidate],
    raw_decision: RethBurnArbitrationDecision,
    lifecycle_model: Mapping[str, Any],
    fast_lag_blocks: int,
    slow_lag_blocks: int,
    inventory_reth_wei: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
    revert_share_of_miss_bps: int = DEFAULT_REVERT_SHARE_OF_MISS_BPS,
) -> tuple[tuple[RethBurnRouteCandidate, ...], RethBurnArbitrationDecision, str, list[str]]:
    calibrated_candidates, uncalibrated_pools = calibrate_block_route_candidates(
        candidates=candidates,
        lifecycle_model=lifecycle_model,
        fast_lag_blocks=fast_lag_blocks,
        slow_lag_blocks=slow_lag_blocks,
        revert_share_of_miss_bps=revert_share_of_miss_bps,
    )
    cal_decision = arbitrate_reth_burn_routes(
        block_number=block_number,
        block_hash=block_hash,
        collateral_epoch_id=f"{epoch_id}:lifecycle",
        reth_burn_wei=probe_size_reth_wei,
        exchange_rate_wad=exchange_rate_wad,
        base_fee_wei=base_fee_wei,
        candidates=calibrated_candidates,
        inventory_reth_wei=inventory_reth_wei,
        min_net_profit_wei=min_net_profit_wei,
        max_bribe_share_bps=max_bribe_share_bps,
    )
    flip_kind = classify_lifecycle_flip(raw_decision, cal_decision)
    return calibrated_candidates, cal_decision, flip_kind, uncalibrated_pools


def evaluate_block_lifecycle_calibration_with_candidates(
    *,
    block_number: int,
    block_hash: str,
    epoch_id: str,
    probe_size_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    candidates: Sequence[RethBurnRouteCandidate],
    raw_decision: RethBurnArbitrationDecision,
    lifecycle_model: Mapping[str, Any],
    fast_lag_blocks: int,
    slow_lag_blocks: int,
    inventory_reth_wei: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
    revert_share_of_miss_bps: int = DEFAULT_REVERT_SHARE_OF_MISS_BPS,
) -> tuple[tuple[RethBurnRouteCandidate, ...], RethBurnArbitrationDecision, str, list[str]]:
    """Apply lifecycle survival/decay and return calibrated candidates, decision, and flip kind."""
    return _evaluate_block_lifecycle_calibration_with_candidates(
        block_number=block_number,
        block_hash=block_hash,
        epoch_id=epoch_id,
        probe_size_reth_wei=probe_size_reth_wei,
        exchange_rate_wad=exchange_rate_wad,
        base_fee_wei=base_fee_wei,
        candidates=candidates,
        raw_decision=raw_decision,
        lifecycle_model=lifecycle_model,
        fast_lag_blocks=fast_lag_blocks,
        slow_lag_blocks=slow_lag_blocks,
        inventory_reth_wei=inventory_reth_wei,
        min_net_profit_wei=min_net_profit_wei,
        max_bribe_share_bps=max_bribe_share_bps,
        revert_share_of_miss_bps=revert_share_of_miss_bps,
    )


def evaluate_block_lifecycle_calibration(
    *,
    block_number: int,
    block_hash: str,
    epoch_id: str,
    probe_size_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    candidates: Sequence[RethBurnRouteCandidate],
    raw_decision: RethBurnArbitrationDecision,
    lifecycle_model: Mapping[str, Any],
    fast_lag_blocks: int,
    slow_lag_blocks: int,
    inventory_reth_wei: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
    revert_share_of_miss_bps: int = DEFAULT_REVERT_SHARE_OF_MISS_BPS,
) -> tuple[RethBurnArbitrationDecision, str, list[str]]:
    """Apply lifecycle survival/decay to each candidate and run calibrated EV arbitration."""
    _, cal_decision, flip_kind, uncalibrated_pools = (
        _evaluate_block_lifecycle_calibration_with_candidates(
            block_number=block_number,
            block_hash=block_hash,
            epoch_id=epoch_id,
            probe_size_reth_wei=probe_size_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            base_fee_wei=base_fee_wei,
            candidates=candidates,
            raw_decision=raw_decision,
            lifecycle_model=lifecycle_model,
            fast_lag_blocks=fast_lag_blocks,
            slow_lag_blocks=slow_lag_blocks,
            inventory_reth_wei=inventory_reth_wei,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
            revert_share_of_miss_bps=revert_share_of_miss_bps,
        )
    )
    return cal_decision, flip_kind, uncalibrated_pools


def summarize_lifecycle_calibration(
    *,
    model_sha256: str,
    fast_lag_blocks: int,
    slow_lag_blocks: int,
    blocks_evaluated: int,
    raw_route_win_counts: Mapping[str, int],
    calibrated_route_win_counts: Mapping[str, int],
    flip_counts: Mapping[str, int],
    uncalibrated_pool_occurrences: Mapping[str, int],
    revert_share_of_miss_bps: int = DEFAULT_REVERT_SHARE_OF_MISS_BPS,
) -> dict[str, Any]:
    """Build run-level ``lifecycle_calibration`` summary (zero floats, zero authority)."""
    return {
        "model_sha256": model_sha256,
        "fast_lag_blocks": fast_lag_blocks,
        "slow_lag_blocks": slow_lag_blocks,
        "revert_share_of_miss_bps": revert_share_of_miss_bps,
        "blocks_evaluated": blocks_evaluated,
        "raw_route_win_counts": {k: int(raw_route_win_counts[k]) for k in _WIN_COUNT_BUCKETS},
        "calibrated_route_win_counts": {
            k: int(calibrated_route_win_counts[k]) for k in _WIN_COUNT_BUCKETS
        },
        "slow_to_fast_flips": int(flip_counts["slow_to_fast"]),
        "fast_to_slow_flips": int(flip_counts["fast_to_slow"]),
        "flip_counts": {k: int(flip_counts[k]) for k in LIFECYCLE_FLIP_KINDS},
        "uncalibrated_pool_occurrences": dict(sorted(uncalibrated_pool_occurrences.items())),
        **authority_flags(),
    }


# ---------------------------------------------------------------------------
# Opt-in TokensBurned Log & Receipt Validation Helpers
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
        raise JointShadowFault(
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
    if not isinstance(data, str) or _BURN_DATA_RE.fullmatch(data) is None:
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


def decode_tokens_burned_logs(
    logs_raw: object,
    *,
    expected_block_number: int,
    expected_block_hash: str,
    expected_timestamp: int,
    header_transactions: Sequence[str],
) -> list[dict[str, Any]]:
    """Decode and sort an ``eth_getLogs`` array of ``TokensBurned`` events fail-closed."""
    if not isinstance(logs_raw, list) or not all(isinstance(entry, dict) for entry in logs_raw):
        _malformed("eth_getLogs response must be a list of objects")
    ordered_logs = sorted(
        logs_raw, key=lambda entry: parse_qty(entry.get("logIndex"), "log.logIndex")
    )
    decoded_burns: list[dict[str, Any]] = []
    seen_log_indices: set[int] = set()
    for entry in ordered_logs:
        burn = decode_tokens_burned_log(
            entry,
            expected_block_number=expected_block_number,
            expected_block_hash=expected_block_hash,
            expected_timestamp=expected_timestamp,
            header_transactions=header_transactions,
        )
        if burn["log_index"] in seen_log_indices:
            _malformed(f"duplicate logIndex {burn['log_index']}")
        seen_log_indices.add(burn["log_index"])
        decoded_burns.append(burn)
    return decoded_burns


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
# Block Header Decoding & Combined Single-RPC Multicall3 Encoder/Decoder
# ---------------------------------------------------------------------------


def decode_block_header(raw: object) -> dict[str, Any]:
    """Strictly decode an ``eth_getBlockByNumber`` header including txs and EIP-4895 withdrawals."""
    if not isinstance(raw, Mapping):
        _malformed("block header must be an object")
    raw_txs = raw.get("transactions")
    if not isinstance(raw_txs, list):
        _malformed("block header missing transactions list")
    txs = tuple(parse_hash32(tx, f"block.transactions[{i}]") for i, tx in enumerate(raw_txs))
    if len(set(txs)) != len(txs):
        _malformed("block header contains duplicate transaction hashes")
    try:
        withdrawals_wei = extract_block_withdrawals_wei(raw)
    except ValueError as exc:
        raise MalformedResponse(str(exc)) from exc
    return {
        "block_number": parse_qty(raw.get("number"), "block.number"),
        "block_hash": parse_hash32(raw.get("hash"), "block.hash"),
        "parent_hash": parse_hash32(raw.get("parentHash"), "block.parentHash"),
        "timestamp": parse_qty(raw.get("timestamp"), "block.timestamp"),
        "base_fee_wei": parse_qty(raw.get("baseFeePerGas"), "block.baseFeePerGas"),
        "transactions": txs,
        "withdrawals_wei": withdrawals_wei,
    }


def build_joint_block_subcalls(
    withdrawals_wei: Sequence[tuple[str, int]],
) -> list[tuple[str, bool, bytes]]:
    """Build ONE combined ``Multicall3.aggregate3`` call for direct + 2-hop + minipools.

    Fixed layout (13 subcalls before minipools):
    - ``[0]``  ``Multicall3.getBlockNumber()`` (``allowFailure=False``)
    - ``[1]``  ``RocketTokenRETH.getExchangeRate()`` (``allowFailure=False``)
    - ``[2]``  ``RocketTokenRETH.getTotalCollateral()`` (``allowFailure=False``)
    - ``[3]``  Direct Ekubo Core ``sload(0x964a1828...)`` (``allowFailure=True``)
    - ``[4..7]`` Direct UniV4 sorted pools (``0xc1acf514``, ``0xe8cd99d0``):
               ``StateView.getSlot0`` + ``StateView.getLiquidity`` (``allowFailure=True``)
    - ``[8]``  Two-hop Ekubo Core ``sload(0xb89fdd4f...)`` (``allowFailure=True``)
    - ``[9..12]`` Two-hop UniV4 sorted pools (``0x5a28ed79``, ``0xf24af07c``):
               ``StateView.getSlot0`` + ``StateView.getLiquidity`` (``allowFailure=True``)
    - ``[13..13+2k-1]`` ``minipool_multicall_subcalls(withdrawals_wei)``
    """
    if len(withdrawals_wei) > MAX_WITHDRAWALS_PER_BLOCK:
        raise ValueError("withdrawals_wei exceeds MAX_WITHDRAWALS_PER_BLOCK")
    calls: list[tuple[str, bool, bytes]] = [
        (MULTICALL3, False, SEL_GET_BLOCK_NUMBER),
        (RETH_TOKEN, False, SEL_GET_EXCHANGE_RATE),
        (RETH_TOKEN, False, SEL_GET_TOTAL_COLLATERAL),
        (EKUBO_CORE, True, encode_ekubo_sload_calldata(EKUBO_ETH_RETH_POOL_ID)),
    ]
    for pool_id, _, _, _ in V4_DIRECT_POOLS:
        pid_bytes = bytes.fromhex(pool_id[2:])
        calls.append((UNIV4_STATE_VIEW, True, SEL_V4_GET_SLOT0 + pid_bytes))
        calls.append((UNIV4_STATE_VIEW, True, SEL_V4_GET_LIQUIDITY + pid_bytes))
    calls.append((EKUBO_CORE, True, encode_ekubo_sload_calldata(EKUBO_ETH_WSTETH_POOL_ID)))
    for pool_id, _, _, _ in V4_WSTETH_POOLS:
        pid_bytes = bytes.fromhex(pool_id[2:])
        calls.append((UNIV4_STATE_VIEW, True, SEL_V4_GET_SLOT0 + pid_bytes))
        calls.append((UNIV4_STATE_VIEW, True, SEL_V4_GET_LIQUIDITY + pid_bytes))
    calls.extend(minipool_multicall_subcalls(withdrawals_wei))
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


def _decode_ekubo_pool(
    item: tuple[bool, bytes],
    *,
    pool_id: str,
    venue: str,
    orientation: str,
    fee_u64: int,
    tick_spacing: int,
    extra_fields: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "pool_id": pool_id,
        "venue": venue,
        "protocol": "ekubo",
        "address": EKUBO_CORE,
        "orientation": orientation,
        "tick_spacing": tick_spacing,
        "fee_u64": fee_u64,
        "sqrt_ratio_raw": 0,
        "fixed_sqrt_ratio_x128": 0,
        "tick": None,
        "liquidity": 0,
        "usable": False,
        "status": "subcall_failed",
    }
    if extra_fields:
        base.update(extra_fields)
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


def _decode_univ4_direct(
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
        "address": UNIV4_STATE_VIEW,
        "orientation": "eth_reth",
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
    if not _v4_price_matches_tick(sqrt_price, tick, tick_spacing):
        base["status"] = "tick_price_mismatch"
        return base
    if liquidity <= 0:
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


def parse_joint_multicall_state(
    expected_block: int,
    results: Sequence[tuple[bool, bytes]],
    withdrawals_wei: Sequence[tuple[str, int]],
) -> dict[str, Any]:
    """Decode and validate the single combined per-block Multicall3 response."""
    expected_total = BASE_SUBCALLS_COUNT + 2 * len(withdrawals_wei)
    if len(results) != expected_total:
        _malformed(f"expected {expected_total} Multicall3 results, got {len(results)}")
    for idx in (0, 1, 2):
        if not results[idx][0]:
            raise JointShadowFault(
                f"block_state:{expected_block}",
                "SubcallFailed",
                f"mandatory subcall {idx} failed",
            )
    reported_block = _word_uint(results[0][1], "getBlockNumber")
    if reported_block != expected_block:
        raise JointShadowFault(
            f"block_state:{expected_block}",
            "BlockNumberMismatch",
            f"eth_call at {expected_block} reported {reported_block}",
        )
    exchange_rate_wad = _word_uint(results[1][1], "getExchangeRate")
    if exchange_rate_wad == 0:
        _malformed("rETH getExchangeRate returned zero")
    total_collateral_wei = _word_uint(results[2][1], "getTotalCollateral")

    direct_ekubo = _decode_ekubo_pool(
        results[3],
        pool_id=EKUBO_ETH_RETH_POOL_ID,
        venue=EKUBO_ETH_RETH_VENUE,
        orientation="eth_reth",
        fee_u64=EKUBO_ETH_RETH_FEE_U64,
        tick_spacing=EKUBO_ETH_RETH_TICK_SPACING,
    )
    direct_v4: list[dict[str, Any]] = []
    for index, (pool_id, venue, lp_fee, spacing) in enumerate(V4_DIRECT_POOLS):
        offset = 4 + 2 * index
        direct_v4.append(
            _decode_univ4_direct(
                results[offset],
                results[offset + 1],
                pool_id=pool_id,
                venue=venue,
                expected_lp_fee=lp_fee,
                tick_spacing=spacing,
            )
        )
    # Canonical pool_id sorted order: 0x964a1828, 0xc1acf514, 0xe8cd99d0.
    direct_pools = tuple(sorted((direct_ekubo, *direct_v4), key=lambda p: str(p["pool_id"])))

    wsteth_ekubo = _decode_ekubo_pool(
        results[8],
        pool_id=EKUBO_ETH_WSTETH_POOL_ID,
        venue=EKUBO_ETH_WSTETH_VENUE,
        orientation="eth_wsteth",
        fee_u64=EKUBO_ETH_WSTETH_FEE_U64,
        tick_spacing=EKUBO_ETH_WSTETH_TICK_SPACING,
        extra_fields={
            "token0": ZERO_ADDRESS,
            "token1": WSTETH_TOKEN,
            "pool_config": EKUBO_ETH_WSTETH_POOL_CONFIG,
        },
    )
    wsteth_v4: list[dict[str, Any]] = []
    for index, (pool_id, venue, lp_fee, spacing) in enumerate(V4_WSTETH_POOLS):
        offset = 9 + 2 * index
        wsteth_v4.append(
            _decode_univ4_wsteth_reth(
                results[offset],
                results[offset + 1],
                pool_id=pool_id,
                venue=venue,
                expected_lp_fee=lp_fee,
                tick_spacing=spacing,
            )
        )

    try:
        minipool_decoded = decode_minipool_multicall_results(
            withdrawals_wei, results[BASE_SUBCALLS_COUNT:]
        )
    except ValueError as exc:
        raise MalformedResponse(str(exc)) from exc

    return {
        "block_number": expected_block,
        "exchange_rate_wad": exchange_rate_wad,
        "reth_total_collateral_wei": total_collateral_wei,
        "direct_pools": direct_pools,
        "wsteth_ekubo_state": wsteth_ekubo,
        "wsteth_v4_states": tuple(wsteth_v4),
        "minipool_decoded": minipool_decoded,
    }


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


# ---------------------------------------------------------------------------
# Direct + Two-Hop Quoting, Route Candidates, Crossovers, Ledger & Sweep
# ---------------------------------------------------------------------------


def serialize_direct_quote(quote: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "pool_id": quote["pool_id"],
        "venue": quote["venue"],
        "reth_out_wei": str(quote["reth_out_wei"]),
        "eth_in_wei": None if quote["eth_in_wei"] is None else str(quote["eth_in_wei"]),
        "ticks_crossed": quote["ticks_crossed"],
        "final_tick": quote["final_tick"],
        "final_sqrt_price": (
            None if quote["final_sqrt_price"] is None else str(quote["final_sqrt_price"])
        ),
        "segments_used": quote["segments_used"],
        "status": quote["status"],
        **authority_flags(),
    }


def quote_direct_pools_single_tick(
    direct_pools: Sequence[Mapping[str, Any]],
    probe_size_reth_wei: int,
) -> list[dict[str, Any]]:
    """Single-tick exact-out quote on all 3 canonical direct ETH/rETH pools."""
    return [
        quote_pool_multitick_exact_out(pool, (), probe_size_reth_wei, max_ticks=1)
        for pool in direct_pools
    ]


def build_block_route_candidates(
    *,
    direct_quotes: Sequence[Mapping[str, Any]],
    wsteth_ladder: Mapping[str, Any],
    probe_size_reth_wei: int,
    inventory_reth_wei: int,
    inventory_refill_cost_bps: int,
) -> tuple[RethBurnRouteCandidate, ...]:
    """Construct canonical ``RethBurnRouteCandidate``s for direct, 2-hop, and light_inventory."""
    candidates: list[RethBurnRouteCandidate] = []
    probe_str = str(probe_size_reth_wei)

    for q in direct_quotes:
        if q.get("status") != "quoted":
            continue
        raw_eth_in = q.get("eth_in_wei")
        if raw_eth_in is None:
            continue
        eth_in = raw_eth_in if type(raw_eth_in) is int else int(str(raw_eth_in), 10)
        pool_id = str(q["pool_id"]).lower()
        venue = str(q["venue"])
        gas_used = (
            DEFAULT_DIRECT_EKUBO_GAS
            if pool_id == EKUBO_ETH_RETH_POOL_ID
            else DEFAULT_DIRECT_UNIV4_GAS
        )
        candidates.append(
            RethBurnRouteCandidate(
                route_id=f"direct_single:{venue}",
                route_family="direct_single",
                path_tier="fast",
                venue=venue,
                pool_ids=(pool_id,),
                reth_burn_wei=probe_size_reth_wei,
                eth_in_wei=eth_in,
                gas_used=gas_used,
            )
        )

    levels = wsteth_ladder.get("levels")
    if not isinstance(levels, list):
        raise ValueError("wsteth_ladder missing levels")
    probe_level: Mapping[str, Any] | None = None
    for level in levels:
        if isinstance(level, Mapping) and str(level.get("reth_out_wei")) == probe_str:
            probe_level = level
            break
    if probe_level is None:
        raise ValueError(f"wsteth_ladder missing probe level {probe_str}")

    raw_two_hop_quotes = probe_level.get("quotes")
    if not isinstance(raw_two_hop_quotes, list):
        raise ValueError("wsteth_ladder probe level missing quotes")
    for row in raw_two_hop_quotes:
        if not isinstance(row, Mapping) or row.get("status") != "quoted":
            continue
        raw_eth_in = row.get("eth_in_wei")
        if raw_eth_in is None:
            continue
        eth_in = int(str(raw_eth_in), 10)
        leg1_pool_id = str(row["leg1_pool_id"]).lower()
        leg2_pool_id = str(row["leg2_pool_id"]).lower()
        route_id = f"wsteth_two_hop:{leg2_pool_id[:10]}"
        candidates.append(
            RethBurnRouteCandidate(
                route_id=route_id,
                route_family="wsteth_two_hop",
                path_tier="slow",
                venue=route_id,
                pool_ids=(leg1_pool_id, leg2_pool_id),
                reth_burn_wei=probe_size_reth_wei,
                eth_in_wei=eth_in,
                gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
            )
        )

    if inventory_reth_wei >= probe_size_reth_wei and candidates:
        best_dex_eth_in_wei = min(item.eth_in_wei for item in candidates)
        refill_cost_wei = (
            0
            if inventory_refill_cost_bps == 0
            else _ceil_div(best_dex_eth_in_wei * inventory_refill_cost_bps, BPS_DENOM)
        )
        candidates.append(
            RethBurnRouteCandidate(
                route_id="light_inventory",
                route_family="light_inventory",
                path_tier="fast",
                venue="light_inventory",
                pool_ids=(),
                reth_burn_wei=probe_size_reth_wei,
                eth_in_wei=best_dex_eth_in_wei,
                gas_used=DEFAULT_LIGHT_INVENTORY_GAS,
                extra_cost_wei=refill_cost_wei,
                requires_inventory_reth_wei=probe_size_reth_wei,
            )
        )

    return tuple(candidates)


def best_candidate_by_family(
    candidates: Sequence[RethBurnRouteCandidate],
) -> dict[str, RethBurnRouteCandidate]:
    """Select the lowest non-gas-cost candidate per route family (deterministic tie-break)."""
    best: dict[str, RethBurnRouteCandidate] = {}
    for cand in candidates:
        existing = best.get(cand.route_family)
        if existing is None or (
            cand.eth_in_wei + cand.extra_cost_wei,
            cand.gas_used,
            cand.route_id,
        ) < (
            existing.eth_in_wei + existing.extra_cost_wei,
            existing.gas_used,
            existing.route_id,
        ):
            best[cand.route_family] = cand
    return best


def compute_block_family_crossovers(
    candidates: Sequence[RethBurnRouteCandidate],
) -> dict[str, dict[str, Any]]:
    """Compute exact pairwise ``compute_base_fee_crossover_wei`` for all family pairs in a block."""
    by_family = best_candidate_by_family(candidates)
    families = sorted(by_family)
    out: dict[str, dict[str, Any]] = {}
    for i in range(len(families)):
        for j in range(i + 1, len(families)):
            fam_a = families[i]
            fam_b = families[j]
            pair_key = f"{fam_a}__vs__{fam_b}"
            out[pair_key] = compute_base_fee_crossover_wei(by_family[fam_a], by_family[fam_b])
    return out


def _wei_opt_gwei_pair(wei_value: int | None) -> tuple[dict[str, int] | None, str | None]:
    if type(wei_value) is not int:
        return None, None
    gwei_frac = Fraction(wei_value, GWEI)
    return (
        {"numerator": gwei_frac.numerator, "denominator": gwei_frac.denominator},
        format_exact_gwei_decimal(Fraction(wei_value, 1)),
    )


@dataclass(frozen=True, slots=True)
class BlockArbitrationContext:
    """Immutable per-block inputs used to aggregate crossovers, ledgers, and stress sweeps."""

    block_number: int
    block_hash: str
    base_fee_wei: int
    exchange_rate_wad: int
    candidates: tuple[RethBurnRouteCandidate, ...]
    observed_decision: RethBurnArbitrationDecision


def summarize_family_crossovers(
    blocks: Sequence[BlockArbitrationContext],
) -> dict[str, Any]:
    """Aggregate exact pairwise family crossover stats (including median/min/max Gwei)."""
    pair_dominance: dict[str, Counter[str]] = {}
    pair_crossovers_wei: dict[str, list[int]] = {}
    pair_samples: dict[str, list[dict[str, Any]]] = {}

    for block in blocks:
        block_pairs = compute_block_family_crossovers(block.candidates)
        for pair_key, result in block_pairs.items():
            pair_dominance.setdefault(pair_key, Counter())[result["dominance"]] += 1
            pair_crossovers_wei.setdefault(pair_key, [])
            pair_samples.setdefault(pair_key, [])
            if result["crossover_base_fee_wei"] is not None:
                c_wei = int(result["crossover_base_fee_wei"])
                exact_dict = result["crossover_exact_wei"]
                exact_frac = Fraction(exact_dict["numerator"], exact_dict["denominator"])
                gwei_frac = exact_frac / GWEI
                pair_crossovers_wei[pair_key].append(c_wei)
                pair_samples[pair_key].append(
                    {
                        "block_number": block.block_number,
                        "lower_gas_route_id": result["lower_gas_route_id"],
                        "higher_gas_route_id": result["higher_gas_route_id"],
                        "crossover_base_fee_wei": c_wei,
                        "crossover_gwei_exact": {
                            "numerator": gwei_frac.numerator,
                            "denominator": gwei_frac.denominator,
                        },
                        "crossover_gwei_decimal": format_exact_gwei_decimal(exact_frac),
                    }
                )

    summary: dict[str, Any] = {}
    for pair_key in sorted(pair_dominance):
        wei_values = pair_crossovers_wei[pair_key]
        stats = integer_stats(wei_values)
        median_exact, median_dec = _wei_opt_gwei_pair(stats["median"])
        min_exact, min_dec = _wei_opt_gwei_pair(stats["min"])
        max_exact, max_dec = _wei_opt_gwei_pair(stats["max"])
        summary[pair_key] = {
            "blocks_compared": sum(pair_dominance[pair_key].values()),
            "dominance_counts": dict(sorted(pair_dominance[pair_key].items())),
            "crossover_blocks": len(wei_values),
            "crossover_base_fee_wei_stats": stats,
            "median_crossover_gwei_exact": median_exact,
            "median_crossover_gwei_decimal": median_dec,
            "min_crossover_gwei_exact": min_exact,
            "min_crossover_gwei_decimal": min_dec,
            "max_crossover_gwei_exact": max_exact,
            "max_crossover_gwei_decimal": max_dec,
            "samples": pair_samples[pair_key][:10],
        }
    return summary


def empty_win_counts() -> dict[str, int]:
    return dict.fromkeys(_WIN_COUNT_BUCKETS, 0)


def evaluate_block_bidirectional_ledger(
    *,
    fast_first_ledger: AntiSelfBidLedger,
    slow_first_ledger: AntiSelfBidLedger,
    block_number: int,
    block_hash: str,
    epoch_id: str,
    probe_size_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    candidates: Sequence[RethBurnRouteCandidate],
    unified_decision: RethBurnArbitrationDecision,
    inventory_reth_wei: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
) -> dict[str, Any]:
    """Admit block decision into primary & reverse ``AntiSelfBidLedger``s (bidirectional test).

    Exercises BOTH fast-first -> slow-challenger AND slow-first -> fast-challenger unlocked
    replacement semantics plus post-lock ``submission_in_flight_locked`` enforcement on every
    dual-tier eligible block.
    """
    fast_cands = tuple(c for c in candidates if c.path_tier == "fast")
    slow_cands = tuple(c for c in candidates if c.path_tier == "slow")
    fast_decision = arbitrate_reth_burn_routes(
        block_number=block_number,
        block_hash=block_hash,
        collateral_epoch_id=epoch_id,
        reth_burn_wei=probe_size_reth_wei,
        exchange_rate_wad=exchange_rate_wad,
        base_fee_wei=base_fee_wei,
        candidates=fast_cands,
        inventory_reth_wei=inventory_reth_wei,
        min_net_profit_wei=min_net_profit_wei,
        max_bribe_share_bps=max_bribe_share_bps,
    )
    slow_decision = arbitrate_reth_burn_routes(
        block_number=block_number,
        block_hash=block_hash,
        collateral_epoch_id=epoch_id,
        reth_burn_wei=probe_size_reth_wei,
        exchange_rate_wad=exchange_rate_wad,
        base_fee_wei=base_fee_wei,
        candidates=slow_cands,
        inventory_reth_wei=inventory_reth_wei,
        min_net_profit_wei=min_net_profit_wei,
        max_bribe_share_bps=max_bribe_share_bps,
    )

    dual_tier_eligible = fast_decision.has_eligible_route and slow_decision.has_eligible_route
    strict_ev_converged: bool | None = None

    if dual_tier_eligible:
        ff_step1 = fast_first_ledger.try_admit(fast_decision, mark_submitted=False)
        ff_step2 = fast_first_ledger.try_admit(slow_decision, mark_submitted=False)
        ff_locked = fast_first_ledger.lock_submitted(block_number, epoch_id)
        ff_challenger = fast_decision if ff_step2.action == "replaced" else slow_decision
        ff_post_lock = fast_first_ledger.try_admit(ff_challenger, mark_submitted=False)

        sf_step1 = slow_first_ledger.try_admit(slow_decision, mark_submitted=False)
        sf_step2 = slow_first_ledger.try_admit(fast_decision, mark_submitted=False)
        sf_locked = slow_first_ledger.lock_submitted(block_number, epoch_id)
        sf_challenger = slow_decision if sf_step2.action == "replaced" else fast_decision
        sf_post_lock = slow_first_ledger.try_admit(sf_challenger, mark_submitted=False)

        if (
            ff_post_lock.admitted
            or ff_post_lock.reason != "submission_in_flight_locked"
            or sf_post_lock.admitted
            or sf_post_lock.reason != "submission_in_flight_locked"
        ):
            raise ValueError("AntiSelfBidLedger failed to block post-lock challenger")

        fast_sel = fast_decision.selected
        slow_sel = slow_decision.selected
        unified_sel = unified_decision.selected
        if fast_sel is not None and slow_sel is not None and unified_sel is not None:
            if fast_sel.ev_exact != slow_sel.ev_exact:
                strict_ev_converged = (
                    ff_locked.route_id == unified_sel.candidate.route_id
                    and sf_locked.route_id == unified_sel.candidate.route_id
                )
                if not strict_ev_converged:
                    raise ValueError(
                        "bidirectional AntiSelfBidLedger did not converge to unified EV winner"
                    )
            else:
                strict_ev_converged = True

        return {
            "dual_tier_eligible": True,
            "strict_ev_converged": strict_ev_converged,
            "fast_first": {
                "initial": ff_step1.to_dict(),
                "challenger": ff_step2.to_dict(),
                "post_lock": ff_post_lock.to_dict(),
                "final_route_id": ff_locked.route_id,
            },
            "slow_first": {
                "initial": sf_step1.to_dict(),
                "challenger": sf_step2.to_dict(),
                "post_lock": sf_post_lock.to_dict(),
                "final_route_id": sf_locked.route_id,
            },
            **authority_flags(),
        }

    ff_only = fast_first_ledger.try_admit(
        unified_decision, mark_submitted=unified_decision.has_eligible_route
    )
    ff_only_post_lock = (
        fast_first_ledger.try_admit(unified_decision, mark_submitted=False)
        if unified_decision.has_eligible_route
        else None
    )
    sf_only = slow_first_ledger.try_admit(
        unified_decision, mark_submitted=unified_decision.has_eligible_route
    )
    sf_only_post_lock = (
        slow_first_ledger.try_admit(unified_decision, mark_submitted=False)
        if unified_decision.has_eligible_route
        else None
    )
    if ff_only_post_lock is not None and (
        ff_only_post_lock.admitted or ff_only_post_lock.reason != "submission_in_flight_locked"
    ):
        raise ValueError("AntiSelfBidLedger failed to block post-lock duplicate")
    if sf_only_post_lock is not None and (
        sf_only_post_lock.admitted or sf_only_post_lock.reason != "submission_in_flight_locked"
    ):
        raise ValueError("reverse AntiSelfBidLedger failed to block post-lock duplicate")

    final_route_id = (
        None if unified_decision.selected is None else unified_decision.selected.candidate.route_id
    )
    return {
        "dual_tier_eligible": False,
        "strict_ev_converged": None,
        "fast_first": {
            "initial": ff_only.to_dict(),
            "challenger": None,
            "post_lock": None if ff_only_post_lock is None else ff_only_post_lock.to_dict(),
            "final_route_id": final_route_id,
        },
        "slow_first": {
            "initial": sf_only.to_dict(),
            "challenger": None,
            "post_lock": None if sf_only_post_lock is None else sf_only_post_lock.to_dict(),
            "final_route_id": final_route_id,
        },
        **authority_flags(),
    }


def summarize_anti_self_bid_ledgers(
    *,
    fast_first_ledger: AntiSelfBidLedger,
    slow_first_ledger: AntiSelfBidLedger,
    block_ledger_events: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Build run-level ``anti_self_bid_ledger`` summary with bidirectional replacement audit."""
    dual_blocks = 0
    ff_slow_replacements = 0
    ff_slow_rejected = 0
    ff_post_lock_blocked = 0
    sf_fast_replacements = 0
    sf_fast_rejected = 0
    sf_post_lock_blocked = 0
    strict_ev_convergence_blocks = 0

    for ev in block_ledger_events:
        ff = ev["fast_first"]
        sf = ev["slow_first"]
        if ff["post_lock"] is not None and ff["post_lock"]["reason"] == (
            "submission_in_flight_locked"
        ):
            ff_post_lock_blocked += 1
        if sf["post_lock"] is not None and sf["post_lock"]["reason"] == (
            "submission_in_flight_locked"
        ):
            sf_post_lock_blocked += 1
        if ev["dual_tier_eligible"] is True:
            dual_blocks += 1
            if ff["challenger"]["action"] == "replaced":
                ff_slow_replacements += 1
            elif ff["challenger"]["reason"] == "lower_or_equal_ev_than_incumbent":
                ff_slow_rejected += 1
            if sf["challenger"]["action"] == "replaced":
                sf_fast_replacements += 1
            elif sf["challenger"]["reason"] == "lower_or_equal_ev_than_incumbent":
                sf_fast_rejected += 1
            if ev["strict_ev_converged"] is True:
                strict_ev_convergence_blocks += 1

    primary = fast_first_ledger.summary()
    reverse = slow_first_ledger.summary()
    return {
        **primary,
        "bidirectional_replacement_audit": {
            "dual_tier_eligible_blocks": dual_blocks,
            "fast_first_slow_replacements": ff_slow_replacements,
            "fast_first_slow_rejected_lower_or_equal_ev": ff_slow_rejected,
            "fast_first_post_lock_blocked": ff_post_lock_blocked,
            "slow_first_fast_replacements": sf_fast_replacements,
            "slow_first_fast_rejected_lower_or_equal_ev": sf_fast_rejected,
            "slow_first_post_lock_blocked": sf_post_lock_blocked,
            "strict_ev_convergence_blocks": strict_ev_convergence_blocks,
            "slow_first_ledger_summary": reverse,
            **authority_flags(),
        },
    }


def evaluate_block_stress_regimes(
    *,
    block_number: int,
    block_hash: str,
    probe_size_reth_wei: int,
    exchange_rate_wad: int,
    candidates: Sequence[RethBurnRouteCandidate],
    stress_base_fees: Sequence[tuple[str, int]],
    inventory_reth_wei: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
) -> list[dict[str, Any]]:
    """Evaluate one block across all configured stress base-fee regimes."""
    rows: list[dict[str, Any]] = []
    for gwei_label, stress_wei in stress_base_fees:
        epoch_id = f"block:{block_number}:probe:{probe_size_reth_wei}:bf:{stress_wei}"
        decision = arbitrate_reth_burn_routes(
            block_number=block_number,
            block_hash=block_hash,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=probe_size_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            base_fee_wei=stress_wei,
            candidates=candidates,
            inventory_reth_wei=inventory_reth_wei,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
        )
        rows.append(
            {
                "base_fee_gwei": gwei_label,
                "base_fee_wei": stress_wei,
                "selected_route_id": (
                    None if decision.selected is None else decision.selected.candidate.route_id
                ),
                "selected_route_family": (
                    "none"
                    if decision.selected is None
                    else decision.selected.candidate.route_family
                ),
                "ev_floor_wei": (
                    None if decision.selected is None else decision.selected.ev_floor_wei
                ),
                "max_bid_capacity_wei": (
                    None if decision.selected is None else decision.selected.max_bid_capacity_wei
                ),
                "policy_max_bribe_wei": (
                    None if decision.selected is None else decision.selected.policy_max_bribe_wei
                ),
                "decision_sha256": decision.decision_sha256,
            }
        )
    return rows


def summarize_base_fee_regime_sweep(
    blocks: Sequence[BlockArbitrationContext],
    *,
    probe_size_reth_wei: int,
    stress_base_fees: Sequence[tuple[str, int]],
    inventory_reth_wei: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
) -> list[dict[str, Any]]:
    """Aggregate cross-regime route win counts, shifts, and bid capacity stats."""
    observed_winners: dict[int, tuple[str | None, str]] = {}
    for block in blocks:
        sel = block.observed_decision.selected
        if sel is not None:
            observed_winners[block.block_number] = (
                sel.candidate.route_id,
                sel.candidate.route_family,
            )
        else:
            observed_winners[block.block_number] = (None, "none")

    sweep_rows: list[dict[str, Any]] = []
    previous_winners: dict[int, tuple[str | None, str]] | None = None

    for gwei_label, stress_wei in stress_base_fees:
        regime_win_counts = empty_win_counts()
        regime_max_bid_caps: list[int] = []
        regime_policy_bribes: list[int] = []
        regime_winners: dict[int, tuple[str | None, str]] = {}
        shifts_vs_observed_route = 0
        shifts_vs_observed_family = 0
        shifts_vs_prev_route = 0
        shifts_vs_prev_family = 0

        for block in blocks:
            epoch_id = f"block:{block.block_number}:probe:{probe_size_reth_wei}:bf:{stress_wei}"
            decision = arbitrate_reth_burn_routes(
                block_number=block.block_number,
                block_hash=block.block_hash,
                collateral_epoch_id=epoch_id,
                reth_burn_wei=probe_size_reth_wei,
                exchange_rate_wad=block.exchange_rate_wad,
                base_fee_wei=stress_wei,
                candidates=block.candidates,
                inventory_reth_wei=inventory_reth_wei,
                min_net_profit_wei=min_net_profit_wei,
                max_bribe_share_bps=max_bribe_share_bps,
            )
            if decision.selected is not None:
                fam: str = decision.selected.candidate.route_family
                rid: str | None = decision.selected.candidate.route_id
                regime_max_bid_caps.append(decision.selected.max_bid_capacity_wei)
                regime_policy_bribes.append(decision.selected.policy_max_bribe_wei)
            else:
                fam = "none"
                rid = None
            regime_win_counts[fam] += 1
            regime_winners[block.block_number] = (rid, fam)

            obs_rid, obs_fam = observed_winners[block.block_number]
            if rid != obs_rid:
                shifts_vs_observed_route += 1
            if fam != obs_fam:
                shifts_vs_observed_family += 1
            if previous_winners is not None:
                prev_rid, prev_fam = previous_winners[block.block_number]
                if rid != prev_rid:
                    shifts_vs_prev_route += 1
                if fam != prev_fam:
                    shifts_vs_prev_family += 1

        bid_stats = integer_stats(regime_max_bid_caps)
        policy_stats = integer_stats(regime_policy_bribes)
        sweep_rows.append(
            {
                "base_fee_gwei": gwei_label,
                "base_fee_wei": stress_wei,
                "blocks_evaluated": len(blocks),
                "eligible_blocks": len(regime_max_bid_caps),
                "route_win_counts": regime_win_counts,
                "winner_shifts_vs_observed_route": shifts_vs_observed_route,
                "winner_shifts_vs_observed_family": shifts_vs_observed_family,
                "winner_shifts_vs_previous_route": (
                    None if previous_winners is None else shifts_vs_prev_route
                ),
                "winner_shifts_vs_previous_family": (
                    None if previous_winners is None else shifts_vs_prev_family
                ),
                "median_max_bid_capacity_wei": bid_stats["median"],
                "max_bid_capacity_wei_stats": bid_stats,
                "median_policy_max_bribe_wei": policy_stats["median"],
                "policy_max_bribe_wei_stats": policy_stats,
            }
        )
        previous_winners = regime_winners

    return sweep_rows


# ---------------------------------------------------------------------------
# Opt-in Rust FastpathBridge shadow differential telemetry (0-wei parity)
# ---------------------------------------------------------------------------


class ClDepthBridge(Protocol):
    """Minimal protocol for ``FastpathBridge.evaluate_cl_depth`` (and unit test mocks)."""

    def evaluate_cl_depth(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


class WstethTwoHopBridge(Protocol):
    """Minimal protocol for ``FastpathBridge.evaluate_wsteth_two_hop`` (and unit test mocks)."""

    def evaluate_wsteth_two_hop(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


class RethArbiterBridge(Protocol):
    """Minimal protocol for ``FastpathBridge.arbitrate_reth_burn`` (and unit test mocks)."""

    def arbitrate_reth_burn(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


class RethJointBlockBridge(Protocol):
    """Minimal protocol for ``FastpathBridge.evaluate_reth_joint_block`` (and unit test mocks)."""

    def evaluate_reth_joint_block(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


class RethJointBlockVerdictBridge(Protocol):
    """Minimal protocol for ``FastpathBridge.evaluate_reth_joint_block_verdict``."""

    def evaluate_reth_joint_block_verdict(self, request: Mapping[str, Any]) -> dict[str, Any]: ...


class RethJointBlockSizeSweepBridge(Protocol):
    """Minimal protocol for ``FastpathBridge.evaluate_reth_joint_block_size_sweep``."""

    def evaluate_reth_joint_block_size_sweep(
        self, request: Mapping[str, Any]
    ) -> dict[str, Any]: ...


type AnyRustShadowBridge = (
    WstethTwoHopBridge
    | RethArbiterBridge
    | ClDepthBridge
    | RethJointBlockBridge
    | RethJointBlockVerdictBridge
    | RethJointBlockSizeSweepBridge
)


def _load_default_fastpath_bridge() -> FastpathBridge:
    if os.environ.get(LIB_ENV_VAR):
        return FastpathBridge()
    alt_env = os.environ.get(RUST_FASTPATH_LIB_ENV)
    if alt_env:
        return FastpathBridge(lib_path=Path(alt_env).expanduser())
    return FastpathBridge()


def _resolve_rust_direct_bridge(
    rust_direct_bridge: ClDepthBridge | None,
    fallback_bridge: AnyRustShadowBridge | None = None,
    *,
    default_factory: Callable[[], FastpathBridge] = _load_default_fastpath_bridge,
) -> ClDepthBridge:
    candidate: object = rust_direct_bridge if rust_direct_bridge is not None else fallback_bridge
    if candidate is not None:
        if not callable(getattr(candidate, "evaluate_cl_depth", None)):
            raise FastpathUnavailableError(
                "injected rust_direct_bridge lacks callable evaluate_cl_depth"
            )
        if (
            isinstance(candidate, FastpathBridge)
            and getattr(candidate, "_eval_cl_depth_fn", None) is None
        ):
            raise FastpathUnavailableError(
                f"native library {candidate.lib_path} lacks oasis_evaluate_cl_depth_json export"
            )
        return cast(ClDepthBridge, candidate)

    bridge = default_factory()
    if getattr(bridge, "_eval_cl_depth_fn", None) is None:
        raise FastpathUnavailableError(
            f"native library {bridge.lib_path} lacks oasis_evaluate_cl_depth_json export"
        )
    return bridge


def _resolve_rust_wsteth_bridge(
    rust_bridge: AnyRustShadowBridge | None,
    *,
    default_factory: Callable[[], FastpathBridge] = _load_default_fastpath_bridge,
) -> WstethTwoHopBridge:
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
        return cast(WstethTwoHopBridge, rust_bridge)

    bridge = default_factory()
    if getattr(bridge, "_eval_wsteth_two_hop_fn", None) is None:
        raise FastpathUnavailableError(
            f"native library {bridge.lib_path} lacks oasis_evaluate_wsteth_two_hop_json export"
        )
    return bridge


def _resolve_rust_arbiter_bridge(
    rust_arbiter_bridge: RethArbiterBridge | None,
    fallback_bridge: AnyRustShadowBridge | None = None,
    *,
    default_factory: Callable[[], FastpathBridge] = _load_default_fastpath_bridge,
) -> RethArbiterBridge:
    candidate: object = rust_arbiter_bridge if rust_arbiter_bridge is not None else fallback_bridge
    if candidate is not None:
        if not callable(getattr(candidate, "arbitrate_reth_burn", None)):
            raise FastpathUnavailableError(
                "injected rust_arbiter_bridge lacks callable arbitrate_reth_burn"
            )
        if (
            isinstance(candidate, FastpathBridge)
            and getattr(candidate, "_arbitrate_reth_burn_fn", None) is None
        ):
            raise FastpathUnavailableError(
                f"native library {candidate.lib_path} lacks oasis_arbitrate_reth_burn_json export"
            )
        return cast(RethArbiterBridge, candidate)

    bridge = default_factory()
    if getattr(bridge, "_arbitrate_reth_burn_fn", None) is None:
        raise FastpathUnavailableError(
            f"native library {bridge.lib_path} lacks oasis_arbitrate_reth_burn_json export"
        )
    return bridge


def _resolve_rust_joint_block_bridge(
    rust_joint_block_bridge: RethJointBlockBridge | None,
    fallback_bridge: AnyRustShadowBridge | None = None,
    *,
    default_factory: Callable[[], FastpathBridge] = _load_default_fastpath_bridge,
) -> RethJointBlockBridge:
    candidate: object = (
        rust_joint_block_bridge if rust_joint_block_bridge is not None else fallback_bridge
    )
    if candidate is not None:
        if not callable(getattr(candidate, "evaluate_reth_joint_block", None)):
            raise FastpathUnavailableError(
                "injected rust_joint_block_bridge lacks callable evaluate_reth_joint_block"
            )
        if (
            isinstance(candidate, FastpathBridge)
            and getattr(candidate, "_eval_reth_joint_block_fn", None) is None
        ):
            raise FastpathUnavailableError(
                f"native library {candidate.lib_path} lacks "
                "oasis_evaluate_reth_joint_block_json export"
            )
        return cast(RethJointBlockBridge, candidate)

    bridge = default_factory()
    if getattr(bridge, "_eval_reth_joint_block_fn", None) is None:
        raise FastpathUnavailableError(
            f"native library {bridge.lib_path} lacks oasis_evaluate_reth_joint_block_json export"
        )
    return bridge


def resolve_rust_joint_verdict_bridge(
    rust_joint_verdict_bridge: RethJointBlockVerdictBridge | None,
    fallback_bridge: AnyRustShadowBridge | None = None,
    *,
    default_factory: Callable[[], FastpathBridge] = _load_default_fastpath_bridge,
) -> RethJointBlockVerdictBridge:
    candidate: object = (
        rust_joint_verdict_bridge if rust_joint_verdict_bridge is not None else fallback_bridge
    )
    if candidate is not None:
        if not callable(getattr(candidate, "evaluate_reth_joint_block_verdict", None)):
            raise FastpathUnavailableError(
                "injected rust_joint_verdict_bridge lacks callable "
                "evaluate_reth_joint_block_verdict"
            )
        if (
            isinstance(candidate, FastpathBridge)
            and getattr(candidate, "_eval_reth_joint_block_verdict_fn", None) is None
        ):
            raise FastpathUnavailableError(
                f"native library {candidate.lib_path} lacks "
                "oasis_evaluate_reth_joint_block_verdict_json export"
            )
        return cast(RethJointBlockVerdictBridge, candidate)

    bridge = default_factory()
    if getattr(bridge, "_eval_reth_joint_block_verdict_fn", None) is None:
        raise FastpathUnavailableError(
            f"native library {bridge.lib_path} lacks "
            "oasis_evaluate_reth_joint_block_verdict_json export"
        )
    return bridge


def resolve_rust_size_sweep_bridge(
    rust_size_sweep_bridge: RethJointBlockSizeSweepBridge | None,
    fallback_bridge: AnyRustShadowBridge | None = None,
    *,
    default_factory: Callable[[], FastpathBridge] = _load_default_fastpath_bridge,
) -> RethJointBlockSizeSweepBridge:
    candidate: object = (
        rust_size_sweep_bridge if rust_size_sweep_bridge is not None else fallback_bridge
    )
    if candidate is not None:
        if not callable(getattr(candidate, "evaluate_reth_joint_block_size_sweep", None)):
            raise FastpathUnavailableError(
                "injected rust_size_sweep_bridge lacks callable "
                "evaluate_reth_joint_block_size_sweep"
            )
        if (
            isinstance(candidate, FastpathBridge)
            and getattr(candidate, "_eval_reth_joint_block_size_sweep_fn", None) is None
        ):
            raise FastpathUnavailableError(
                f"native library {candidate.lib_path} lacks "
                "oasis_evaluate_reth_joint_block_size_sweep_json export"
            )
        return cast(RethJointBlockSizeSweepBridge, candidate)

    bridge = default_factory()
    if getattr(bridge, "_eval_reth_joint_block_size_sweep_fn", None) is None:
        raise FastpathUnavailableError(
            f"native library {bridge.lib_path} lacks "
            "oasis_evaluate_reth_joint_block_size_sweep_json export"
        )
    return bridge


def _require_cl_depth_isolation_flags(record: Mapping[str, Any], label: str) -> None:
    for key in ("execution_eligible", "release_permitted"):
        if record.get(key) is not False:
            raise ValueError(f"{label} violated fail-closed authority flag {key!r}")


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


def _rust_cl_depth_pool_input(pool: Mapping[str, Any]) -> dict[str, Any]:
    usable = pool.get("usable")
    if type(usable) is not bool:
        raise ValueError("direct pool usable flag must be a strict bool")
    protocol = pool.get("protocol")
    if protocol not in ("ekubo", "univ4"):
        raise ValueError(f"unsupported direct pool protocol: {protocol!r}")
    if not usable:
        return {
            "venue": pool["venue"],
            "usable": False,
            "orientation": pool["orientation"],
            "protocol": protocol,
            "tick_spacing": pool["tick_spacing"],
            "pool_id": pool["pool_id"],
        }
    if protocol == "ekubo":
        return {
            "venue": pool["venue"],
            "usable": True,
            "orientation": pool["orientation"],
            "protocol": "ekubo",
            "tick": pool["tick"],
            "tick_spacing": pool["tick_spacing"],
            "liquidity": pool["liquidity"],
            "fixed_sqrt_ratio_x128": pool["fixed_sqrt_ratio_x128"],
            "sqrt_ratio_raw": pool["sqrt_ratio_raw"],
            "fee_u64": pool["fee_u64"],
            "pool_id": pool["pool_id"],
        }
    return {
        "venue": pool["venue"],
        "usable": True,
        "orientation": pool["orientation"],
        "protocol": "univ4",
        "tick": pool["tick"],
        "tick_spacing": pool["tick_spacing"],
        "liquidity": pool["liquidity"],
        "sqrt_price_x96": pool["sqrt_price_x96"],
        "fee_pips": pool["lp_fee_pips"],
        "protocol_fee": pool["protocol_fee"],
        "pool_id": pool["pool_id"],
    }


def evaluate_rust_direct_shadow_parity(
    bridge: ClDepthBridge,
    *,
    direct_pools: Sequence[Mapping[str, Any]],
    direct_quotes: Sequence[Mapping[str, Any]],
    probe_size_reth_wei: int,
    exchange_rate_wad: int,
    python_direct_us: int,
) -> dict[str, Any]:
    """Run Rust ``evaluate_cl_depth`` in shadow mode and compare all 3 direct pools at 0-wei."""
    if type(python_direct_us) is not int or python_direct_us < 0:
        raise ValueError("python_direct_us must be a non-negative int")
    if len(direct_pools) != len(CANONICAL_DIRECT_POOL_IDS):
        raise ValueError(
            f"expected {len(CANONICAL_DIRECT_POOL_IDS)} direct pools, got {len(direct_pools)}"
        )
    if len(direct_quotes) != len(direct_pools):
        raise ValueError("direct_quotes length disagrees with direct_pools")

    req: dict[str, Any] = {
        "exchange_rate_wad": exchange_rate_wad,
        "pools": [_rust_cl_depth_pool_input(pool) for pool in direct_pools],
        "probe_sizes_reth_wei": [probe_size_reth_wei],
    }

    t_rust_start = time.perf_counter_ns()
    rust_resp = bridge.evaluate_cl_depth(req)
    rust_direct_us = max(0, (time.perf_counter_ns() - t_rust_start) // 1_000)

    if not isinstance(rust_resp, Mapping):
        raise ValueError("rust evaluate_cl_depth response must be a mapping")
    reject_floats(rust_resp, "rust_direct_resp")
    _require_cl_depth_isolation_flags(rust_resp, "rust_direct_resp")
    require_nested_non_authority(rust_resp, "rust_direct_resp")
    if (
        type(rust_resp.get("exchange_rate_wad")) is not int
        or rust_resp["exchange_rate_wad"] != exchange_rate_wad
    ):
        raise ValueError("rust evaluate_cl_depth exchange_rate_wad disagrees with request")

    rust_ladder = rust_resp.get("ladder")
    if type(rust_ladder) is not list or len(rust_ladder) != 1:
        raise ValueError("rust evaluate_cl_depth ladder must have exactly 1 probe size entry")
    rust_sel = rust_ladder[0]
    if not isinstance(rust_sel, Mapping):
        raise ValueError("rust evaluate_cl_depth ladder[0] must be a mapping")
    _require_cl_depth_isolation_flags(rust_sel, "rust_direct_resp.ladder[0]")
    if (
        type(rust_sel.get("reth_out_wei")) is not int
        or rust_sel["reth_out_wei"] != probe_size_reth_wei
    ):
        raise ValueError("rust evaluate_cl_depth ladder[0].reth_out_wei disagrees with probe size")
    if (
        type(rust_sel.get("exchange_rate_wad")) is not int
        or rust_sel["exchange_rate_wad"] != exchange_rate_wad
    ):
        raise ValueError(
            "rust evaluate_cl_depth ladder[0].exchange_rate_wad disagrees with request"
        )

    raw_rust_quotes = rust_sel.get("quotes")
    if type(raw_rust_quotes) is not list:
        raise ValueError("rust evaluate_cl_depth ladder[0].quotes must be a list")

    expected_venues = {str(pool["venue"]) for pool in direct_pools}
    rust_quotes_by_venue: dict[str, Mapping[str, Any]] = {}
    for idx, rq in enumerate(raw_rust_quotes):
        q_label = f"rust_direct_resp.ladder[0].quotes[{idx}]"
        if not isinstance(rq, Mapping):
            raise ValueError(f"{q_label} must be a mapping")
        _require_cl_depth_isolation_flags(rq, q_label)
        r_venue = rq.get("venue")
        if type(r_venue) is not str or not r_venue:
            raise ValueError(f"{q_label}.venue must be a non-empty str")
        if r_venue not in expected_venues:
            raise ValueError(f"{q_label}.venue unexpected: {r_venue!r}")
        if r_venue in rust_quotes_by_venue:
            raise ValueError(f"{q_label} duplicated venue {r_venue!r}")
        if type(rq.get("reth_out_wei")) is not int or rq["reth_out_wei"] != probe_size_reth_wei:
            raise ValueError(f"{q_label}.reth_out_wei disagrees with probe size")
        rust_quotes_by_venue[r_venue] = rq

    mismatches: list[dict[str, Any]] = []
    pools_exact_zero_wei = 0
    block_max_diff = 0

    for pool, py_q in zip(direct_pools, direct_quotes, strict=True):
        pool_id = str(pool["pool_id"]).lower()
        venue = str(pool["venue"])
        if str(py_q.get("pool_id", "")).lower() != pool_id or str(py_q.get("venue", "")) != venue:
            raise ValueError(f"direct_quotes entry disagrees with direct_pools for {pool_id}")

        py_status = str(py_q["status"])
        py_eth_in = _strict_opt_int(py_q.get("eth_in_wei"), f"direct_quotes[{venue}].eth_in_wei")

        rust_q = rust_quotes_by_venue.get(venue)
        if rust_q is None:
            rust_status = "pool_unusable"
            rust_eth_in: int | None = None
        else:
            exec_ok = rust_q.get("executable_in_active_tick")
            crosses = rust_q.get("crosses_active_tick")
            if type(exec_ok) is not bool or type(crosses) is not bool or exec_ok == crosses:
                raise ValueError(
                    f"rust_direct_resp.ladder[0].quotes[{venue}] invalid active-tick flags"
                )
            rust_eth_in = _strict_opt_int(
                rust_q.get("eth_in_wei"),
                f"rust_direct_resp.ladder[0].quotes[{venue}].eth_in_wei",
            )
            if exec_ok:
                if rust_eth_in is None or rust_eth_in <= 0:
                    raise ValueError(
                        f"rust_direct_resp.ladder[0].quotes[{venue}] executable quote "
                        "missing positive eth_in_wei"
                    )
                rust_status = "quoted"
            else:
                if rust_eth_in is not None:
                    raise ValueError(
                        f"rust_direct_resp.ladder[0].quotes[{venue}] crossing quote "
                        "must have eth_in_wei=None"
                    )
                rust_status = "multi_tick_boundary"

        diff_fields: list[str] = []
        py_diff_map: dict[str, str | bool | int | None] = {}
        rust_diff_map: dict[str, str | bool | int | None] = {}
        pool_max_diff = 0
        pool_max_diff = _record_rung_diff(
            diff_fields,
            py_diff_map,
            rust_diff_map,
            pool_max_diff,
            "status",
            py_status,
            rust_status,
            is_wei=False,
        )
        pool_max_diff = _record_rung_diff(
            diff_fields,
            py_diff_map,
            rust_diff_map,
            pool_max_diff,
            "eth_in_wei",
            py_eth_in,
            rust_eth_in,
            is_wei=True,
        )

        if not diff_fields:
            pools_exact_zero_wei += 1
        else:
            mismatches.append(
                {
                    "pool_id": pool_id,
                    "venue": venue,
                    "fields": diff_fields,
                    "max_abs_diff_wei": str(pool_max_diff),
                    "python": py_diff_map,
                    "rust": rust_diff_map,
                }
            )
            block_max_diff = max(block_max_diff, pool_max_diff)

    pools_compared = len(direct_pools)
    mismatches_count = len(mismatches)
    return {
        "mode": "shadow",
        "schema": RUST_CL_DEPTH_SCHEMA,
        "pools_compared": pools_compared,
        "pools_exact_zero_wei": pools_exact_zero_wei,
        "mismatches_count": mismatches_count,
        "max_abs_diff_wei": str(block_max_diff),
        "all_zero_wei_matched": (
            pools_compared > 0
            and mismatches_count == 0
            and pools_exact_zero_wei == pools_compared
            and block_max_diff == 0
        ),
        "python_direct_us": python_direct_us,
        "rust_direct_us": rust_direct_us,
        "mismatches": mismatches,
        **authority_flags(),
    }


def summarize_rust_direct_shadow(parities: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate per-block Rust direct CL-depth shadow differential telemetry with zero floats."""
    blocks_compared = len(parities)
    blocks_exact = sum(1 for item in parities if item["all_zero_wei_matched"] is True)
    blocks_mismatched = blocks_compared - blocks_exact
    total_pools_compared = sum(int(item["pools_compared"]) for item in parities)
    total_mismatches = sum(int(item["mismatches_count"]) for item in parities)
    max_abs_diff = max((int(str(item["max_abs_diff_wei"]), 10) for item in parities), default=0)
    py_latencies = [int(item["python_direct_us"]) for item in parities]
    rust_latencies = [int(item["rust_direct_us"]) for item in parities]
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
        "total_pools_compared": total_pools_compared,
        "total_mismatches": total_mismatches,
        "max_abs_diff_wei": str(max_abs_diff),
        "all_zero_wei_matched": (
            blocks_compared > 0
            and blocks_mismatched == 0
            and total_mismatches == 0
            and max_abs_diff == 0
        ),
        "median_python_us": _floor_median_int(py_latencies),
        "median_rust_us": _floor_median_int(rust_latencies),
        "total_python_us": total_python_us,
        "total_rust_us": total_rust_us,
        "speedup_ratio": speedup_ratio,
        **authority_flags(),
    }


def _rust_ekubo_pool_input(pool: Mapping[str, Any]) -> dict[str, Any]:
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


def _floor_median_int(values: Sequence[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    count = len(ordered)
    return (ordered[(count - 1) // 2] + ordered[count // 2]) // 2


def _fmt_diff_value(value: object, *, is_wei: bool) -> str | bool | int | None:
    if value is None:
        return None
    if is_wei and type(value) is int:
        return str(value)
    if type(value) is bool or type(value) is int or type(value) is str:
        return value
    raise ValueError(f"unsupported diff value type: {type(value).__name__}")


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
                **authority_flags(),
            },
            base_fee_wei=base_fee_wei,
            atomic_gas_used=our_executor_gas,
            competitor_gas_used=competitor_gas,
        )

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

    raw_rust_be = rust_sel.get("gas_breakeven")
    rust_be: dict[str, Any] | None = None
    if raw_rust_be is not None:
        if not isinstance(raw_rust_be, Mapping):
            raise ValueError(f"{prefix}.gas_breakeven must be a mapping or None")
        _require_rust_isolation_flags(raw_rust_be, f"{prefix}.gas_breakeven")
        rust_be = {
            "atomic_net_before_bribe_wei": _strict_opt_int(
                raw_rust_be.get("atomic_net_before_bribe_wei"),
                f"{prefix}.gas_breakeven.atomic_net_before_bribe_wei",
            ),
            "competitor_net_before_bribe_wei": _strict_opt_int(
                raw_rust_be.get("competitor_net_before_bribe_wei"),
                f"{prefix}.gas_breakeven.competitor_net_before_bribe_wei",
            ),
            "gas_savings_wei": _strict_opt_int(
                raw_rust_be.get("gas_savings_wei"), f"{prefix}.gas_breakeven.gas_savings_wei"
            ),
        }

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

    if py_be is not None or rust_be is not None:
        for name in (
            "gas_savings_wei",
            "atomic_net_before_bribe_wei",
            "competitor_net_before_bribe_wei",
        ):
            rung_max_diff = _record_rung_diff(
                diff_fields,
                py_diff_map,
                rust_diff_map,
                rung_max_diff,
                name,
                None if py_be is None else py_be[name],
                None if rust_be is None else rust_be[name],
                is_wei=True,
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
        "ekubo_ticks": [],
        "v4_ticks_by_pool": {},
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
    reject_floats(rust_resp, "rust_resp")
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
        **authority_flags(),
    }


def _rust_arbiter_candidate_input(cand: RethBurnRouteCandidate) -> dict[str, Any]:
    return {
        "route_id": cand.route_id,
        "route_family": cand.route_family,
        "path_tier": cand.path_tier,
        "venue": cand.venue,
        "pool_ids": list(cand.pool_ids),
        "reth_burn_wei": cand.reth_burn_wei,
        "eth_in_wei": cand.eth_in_wei,
        "gas_used": cand.gas_used,
        "bribe_wei": cand.bribe_wei,
        "extra_cost_wei": cand.extra_cost_wei,
        "opportunity_cost_wei": cand.opportunity_cost_wei,
        "win_prob_bps": cand.win_prob_bps,
        "revert_prob_bps": cand.revert_prob_bps,
        "revert_gas_used": cand.revert_gas_used,
        "requires_inventory_reth_wei": cand.requires_inventory_reth_wei,
    }


def _fmt_rational_diff(value: object, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a rational mapping or None")
    num = value.get("numerator")
    den = value.get("denominator")
    if type(num) is not int or type(den) is not int or den <= 0:
        raise ValueError(f"{label} must have int numerator and positive int denominator")
    return f"{num}/{den}"


def _record_arbiter_diff(
    diff_fields: list[str],
    py_diff_map: dict[str, str | bool | int | None],
    rust_diff_map: dict[str, str | bool | int | None],
    name: str,
    py_val: object,
    rust_val: object,
    *,
    is_wei: bool = False,
) -> None:
    if py_val != rust_val or type(py_val) is not type(rust_val):
        diff_fields.append(name)
        py_diff_map[name] = _fmt_diff_value(py_val, is_wei=is_wei)
        rust_diff_map[name] = _fmt_diff_value(rust_val, is_wei=is_wei)


def _compare_arbiter_decision_fields(
    py_decision: RethBurnArbitrationDecision,
    rust_decision: Mapping[str, Any],
    *,
    label: str,
    expected_base_fee_wei: int | None = None,
) -> tuple[
    list[str],
    dict[str, str | bool | int | None],
    dict[str, str | bool | int | None],
]:
    _require_rust_isolation_flags(rust_decision, label)

    py_sel = py_decision.selected
    py_route_id = None if py_sel is None else py_sel.candidate.route_id
    py_route_family = None if py_sel is None else py_sel.candidate.route_family
    py_ev_floor_wei = None if py_sel is None else py_sel.ev_floor_wei
    py_max_bid_wei = None if py_sel is None else py_sel.max_bid_capacity_wei

    rust_sha = _strict_opt_str(rust_decision.get("decision_sha256"), f"{label}.decision_sha256")
    rust_seal_ok = verify_decision_seal(rust_decision)
    rust_route_id = _strict_opt_str(
        rust_decision.get("selected_route_id"), f"{label}.selected_route_id"
    )
    rust_route_family = _strict_opt_str(
        rust_decision.get("selected_route_family"), f"{label}.selected_route_family"
    )
    rust_sel = rust_decision.get("selected")
    if rust_sel is not None and not isinstance(rust_sel, Mapping):
        raise ValueError(f"{label}.selected must be a mapping or None")
    rust_ev_floor_wei = (
        None
        if rust_sel is None
        else _strict_opt_int(rust_sel.get("ev_floor_wei"), f"{label}.selected.ev_floor_wei")
    )
    rust_max_bid_wei = (
        None
        if rust_sel is None
        else _strict_opt_int(
            rust_sel.get("max_bid_capacity_wei"), f"{label}.selected.max_bid_capacity_wei"
        )
    )

    diff_fields: list[str] = []
    py_map: dict[str, str | bool | int | None] = {}
    rust_map: dict[str, str | bool | int | None] = {}

    if expected_base_fee_wei is not None:
        rust_bf = _strict_opt_int(rust_decision.get("base_fee_wei"), f"{label}.base_fee_wei")
        _record_arbiter_diff(
            diff_fields,
            py_map,
            rust_map,
            "base_fee_wei",
            expected_base_fee_wei,
            rust_bf,
            is_wei=True,
        )

    for name, py_v, rust_v, is_wei in (
        ("decision_sha256", py_decision.decision_sha256, rust_sha, False),
        ("decision_seal_valid", True, rust_seal_ok, False),
        ("selected_route_id", py_route_id, rust_route_id, False),
        ("selected_route_family", py_route_family, rust_route_family, False),
        ("selected_ev_floor_wei", py_ev_floor_wei, rust_ev_floor_wei, True),
        ("selected_max_bid_capacity_wei", py_max_bid_wei, rust_max_bid_wei, True),
    ):
        _record_arbiter_diff(diff_fields, py_map, rust_map, name, py_v, rust_v, is_wei=is_wei)

    return diff_fields, py_map, rust_map


def evaluate_rust_arbiter_shadow_parity(
    bridge: RethArbiterBridge,
    *,
    block_number: int,
    block_hash: str,
    epoch_id: str,
    probe_size_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    candidates: Sequence[RethBurnRouteCandidate],
    inventory_reth_wei: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
    decision: RethBurnArbitrationDecision,
    block_pair_crossovers: Mapping[str, Mapping[str, Any]],
    stress_base_fees: Sequence[tuple[str, int]],
    stress_decisions: Sequence[Mapping[str, Any]],
    python_arbiter_us: int,
) -> dict[str, Any]:
    """Run Rust ``arbitrate_reth_burn`` in shadow mode and verify bit-for-bit parity."""
    if type(python_arbiter_us) is not int or python_arbiter_us < 0:
        raise ValueError("python_arbiter_us must be a non-negative int")
    if len(stress_base_fees) != len(stress_decisions):
        raise ValueError("stress_decisions length disagrees with stress_base_fees")

    req: dict[str, Any] = {
        "block_number": block_number,
        "block_hash": block_hash,
        "collateral_epoch_id": epoch_id,
        "reth_burn_wei": probe_size_reth_wei,
        "exchange_rate_wad": exchange_rate_wad,
        "base_fee_wei": base_fee_wei,
        "inventory_reth_wei": inventory_reth_wei,
        "min_net_profit_wei": min_net_profit_wei,
        "max_bribe_share_bps": max_bribe_share_bps,
        "candidates": [_rust_arbiter_candidate_input(cand) for cand in candidates],
        "stress_base_fees_wei": [stress_wei for _, stress_wei in stress_base_fees],
    }

    t_rust_start = time.perf_counter_ns()
    rust_resp = bridge.arbitrate_reth_burn(req)
    rust_arbiter_us = max(0, (time.perf_counter_ns() - t_rust_start) // 1_000)

    if not isinstance(rust_resp, Mapping):
        raise ValueError("rust arbitrate_reth_burn response must be a mapping")
    reject_floats(rust_resp, "rust_arbiter_resp")
    if rust_resp.get("schema") != RUST_RETH_ARBITER_SCHEMA:
        raise ValueError(f"unexpected rust arbiter response schema: {rust_resp.get('schema')!r}")
    _require_rust_isolation_flags(rust_resp, "rust_arbiter_resp")
    require_nested_non_authority(rust_resp, "rust_arbiter_resp")

    rust_decision = rust_resp.get("decision")
    if not isinstance(rust_decision, Mapping):
        raise ValueError("rust_arbiter_resp.decision must be a mapping")
    rust_stress = rust_resp.get("stress_decisions")
    if type(rust_stress) is not list or len(rust_stress) != len(stress_base_fees):
        raise ValueError("rust_arbiter_resp.stress_decisions length disagrees with stress regimes")
    rust_crossovers = rust_resp.get("family_crossovers")
    if not isinstance(rust_crossovers, Mapping):
        raise ValueError("rust_arbiter_resp.family_crossovers must be a mapping")

    mismatches: list[dict[str, Any]] = []

    # 1. Primary decision bit-for-bit decision_sha256 & selected fields parity.
    primary_fields, primary_py_map, primary_rust_map = _compare_arbiter_decision_fields(
        decision,
        rust_decision,
        label="rust_arbiter_resp.decision",
    )
    decision_sha256_matched = len(primary_fields) == 0
    if primary_fields:
        mismatches.append(
            {
                "scope": "primary",
                "target": "primary",
                "fields": primary_fields,
                "python": primary_py_map,
                "rust": primary_rust_map,
            }
        )

    # 2. Stress base-fee regimes: verify bit-for-bit decision_sha256 (under shared block epoch_id)
    #    and exact route / EV / bid parity on every regime.
    stress_regimes_compared = len(stress_base_fees)
    stress_regimes_matched = 0
    for idx, ((_, stress_wei), py_stress_row, rust_stress_dec) in enumerate(
        zip(stress_base_fees, stress_decisions, rust_stress, strict=True)
    ):
        s_label = f"rust_arbiter_resp.stress_decisions[{idx}]"
        if not isinstance(rust_stress_dec, Mapping):
            raise ValueError(f"{s_label} must be a mapping")
        py_stress_full = arbitrate_reth_burn_routes(
            block_number=block_number,
            block_hash=block_hash,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=probe_size_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            base_fee_wei=stress_wei,
            candidates=candidates,
            inventory_reth_wei=inventory_reth_wei,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
        )
        expected_sel_id = (
            None if py_stress_full.selected is None else py_stress_full.selected.candidate.route_id
        )
        if py_stress_row.get("selected_route_id") != expected_sel_id:
            raise ValueError(
                f"canonical stress_decisions[{idx}] disagreed with Python arbitration recomputation"
            )
        s_fields, s_py_map, s_rust_map = _compare_arbiter_decision_fields(
            py_stress_full,
            rust_stress_dec,
            label=s_label,
            expected_base_fee_wei=stress_wei,
        )
        if not s_fields:
            stress_regimes_matched += 1
        else:
            mismatches.append(
                {
                    "scope": "stress",
                    "target": str(stress_wei),
                    "fields": s_fields,
                    "python": s_py_map,
                    "rust": s_rust_map,
                }
            )

    # 3. Pairwise family crossovers: exact crossover_base_fee_wei, dominance, and metadata parity.
    crossovers_compared = len(block_pair_crossovers)
    crossovers_matched = 0
    for pair_key in sorted(block_pair_crossovers):
        py_x = block_pair_crossovers[pair_key]
        rust_x = rust_crossovers.get(pair_key)
        x_label = f"rust_arbiter_resp.family_crossovers[{pair_key}]"
        if rust_x is None:
            mismatches.append(
                {
                    "scope": "crossover",
                    "target": pair_key,
                    "fields": ["present"],
                    "python": {"present": True},
                    "rust": {"present": False},
                }
            )
            continue
        if not isinstance(rust_x, Mapping):
            raise ValueError(f"{x_label} must be a mapping")

        x_fields: list[str] = []
        x_py_map: dict[str, str | bool | int | None] = {}
        x_rust_map: dict[str, str | bool | int | None] = {}
        for name, py_v, rust_v, is_wei in (
            (
                "dominance",
                str(py_x["dominance"]),
                _strict_opt_str(rust_x.get("dominance"), f"{x_label}.dominance"),
                False,
            ),
            (
                "crossover_base_fee_wei",
                py_x["crossover_base_fee_wei"],
                _strict_opt_int(
                    rust_x.get("crossover_base_fee_wei"), f"{x_label}.crossover_base_fee_wei"
                ),
                True,
            ),
            (
                "crossover_exact_wei",
                _fmt_rational_diff(
                    py_x["crossover_exact_wei"], f"python.{pair_key}.crossover_exact_wei"
                ),
                _fmt_rational_diff(
                    rust_x.get("crossover_exact_wei"), f"{x_label}.crossover_exact_wei"
                ),
                False,
            ),
            (
                "lower_gas_route_id",
                py_x["lower_gas_route_id"],
                _strict_opt_str(rust_x.get("lower_gas_route_id"), f"{x_label}.lower_gas_route_id"),
                False,
            ),
            (
                "higher_gas_route_id",
                py_x["higher_gas_route_id"],
                _strict_opt_str(
                    rust_x.get("higher_gas_route_id"), f"{x_label}.higher_gas_route_id"
                ),
                False,
            ),
            (
                "delta_gas",
                py_x["delta_gas"],
                _strict_opt_int(rust_x.get("delta_gas"), f"{x_label}.delta_gas"),
                False,
            ),
            (
                "delta_non_gas_cost_wei",
                py_x["delta_non_gas_cost_wei"],
                _strict_opt_int(
                    rust_x.get("delta_non_gas_cost_wei"), f"{x_label}.delta_non_gas_cost_wei"
                ),
                True,
            ),
        ):
            _record_arbiter_diff(x_fields, x_py_map, x_rust_map, name, py_v, rust_v, is_wei=is_wei)

        if not x_fields:
            crossovers_matched += 1
        else:
            mismatches.append(
                {
                    "scope": "crossover",
                    "target": pair_key,
                    "fields": x_fields,
                    "python": x_py_map,
                    "rust": x_rust_map,
                }
            )

    for extra_key in sorted(set(rust_crossovers.keys()) - set(block_pair_crossovers.keys())):
        if type(extra_key) is not str or not extra_key:
            raise ValueError("rust_arbiter_resp.family_crossovers keys must be non-empty str")
        mismatches.append(
            {
                "scope": "crossover_extra",
                "target": extra_key,
                "fields": ["present"],
                "python": {"present": False},
                "rust": {"present": True},
            }
        )

    matched = (
        decision_sha256_matched
        and stress_regimes_matched == stress_regimes_compared
        and crossovers_matched == crossovers_compared
        and len(mismatches) == 0
    )
    return {
        "mode": "shadow",
        "schema": RUST_RETH_ARBITER_SCHEMA,
        "matched": matched,
        "decision_sha256_matched": decision_sha256_matched,
        "stress_regimes_compared": stress_regimes_compared,
        "stress_regimes_matched": stress_regimes_matched,
        "crossovers_compared": crossovers_compared,
        "crossovers_matched": crossovers_matched,
        "mismatches": mismatches,
        "python_arbiter_us": python_arbiter_us,
        "rust_arbiter_us": rust_arbiter_us,
    }


def summarize_rust_arbiter_shadow(parities: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate per-block Rust arbiter shadow differential telemetry with zero floats."""
    blocks_compared = len(parities)
    blocks_exact_sha256_matched = sum(
        1
        for item in parities
        if item["matched"] is True and item["decision_sha256_matched"] is True
    )
    blocks_mismatched = blocks_compared - blocks_exact_sha256_matched
    total_stress_regimes_compared = sum(int(item["stress_regimes_compared"]) for item in parities)
    total_crossovers_compared = sum(int(item["crossovers_compared"]) for item in parities)
    total_mismatches = sum(len(item["mismatches"]) for item in parities)
    py_latencies = [int(item["python_arbiter_us"]) for item in parities]
    rust_latencies = [int(item["rust_arbiter_us"]) for item in parities]
    total_python_us = sum(py_latencies)
    total_rust_us = sum(rust_latencies)
    speedup_ratio: dict[str, int] | None = None
    if total_rust_us > 0:
        ratio = Fraction(total_python_us, total_rust_us)
        speedup_ratio = {"numerator": ratio.numerator, "denominator": ratio.denominator}
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_exact_sha256_matched": blocks_exact_sha256_matched,
        "blocks_mismatched": blocks_mismatched,
        "total_stress_regimes_compared": total_stress_regimes_compared,
        "total_crossovers_compared": total_crossovers_compared,
        "total_mismatches": total_mismatches,
        "all_exact_sha256_matched": (
            blocks_compared > 0
            and blocks_mismatched == 0
            and total_mismatches == 0
            and all(
                item["matched"] is True and item["decision_sha256_matched"] is True
                for item in parities
            )
        ),
        "median_python_us": _floor_median_int(py_latencies),
        "median_rust_us": _floor_median_int(rust_latencies),
        "total_python_us": total_python_us,
        "total_rust_us": total_rust_us,
        "speedup_ratio": speedup_ratio,
        **authority_flags(),
    }


def build_rust_joint_block_request(
    *,
    block_number: int,
    block_hash: str,
    target_epoch_id: str,
    probe_size_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    inventory_reth_wei: int,
    inventory_refill_cost_bps: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
    direct_pools: Sequence[Mapping[str, Any]],
    wsteth_ekubo: Mapping[str, Any],
    wsteth_v4: Sequence[Mapping[str, Any]],
    sizes_wei: Sequence[int],
    our_executor_gas: int,
    competitor_gas: int,
    max_ticks_per_pool: int,
    stress_base_fees: Sequence[tuple[str, int]],
    pool_lifecycle_adjustments: Mapping[str, Mapping[str, int]] | None,
) -> dict[str, Any]:
    """Build the canonical single-FFI Rust rETH joint-block / slim-verdict request payload."""
    req: dict[str, Any] = {
        "block_number": block_number,
        "block_hash": block_hash,
        "collateral_epoch_id": target_epoch_id,
        "probe_size_reth_wei": probe_size_reth_wei,
        "exchange_rate_wad": exchange_rate_wad,
        "base_fee_wei": base_fee_wei,
        "inventory_reth_wei": inventory_reth_wei,
        "inventory_refill_cost_bps": inventory_refill_cost_bps,
        "min_net_profit_wei": min_net_profit_wei,
        "max_bribe_share_bps": max_bribe_share_bps,
        "stress_base_fees_wei": [stress_wei for _, stress_wei in stress_base_fees],
        "include_crossovers": True,
        "direct_pools": [_rust_cl_depth_pool_input(pool) for pool in direct_pools],
        "wsteth_two_hop": {
            "ekubo_pool": _rust_ekubo_pool_input(wsteth_ekubo),
            "v4_pools": [_rust_univ4_pool_input(pool) for pool in wsteth_v4],
            "reth_out_sizes_wei": list(sizes_wei),
            "ekubo_ticks": [],
            "v4_ticks_by_pool": {},
            "max_ticks": max_ticks_per_pool,
            "exchange_rate_wad": exchange_rate_wad,
            "gas_used": our_executor_gas,
            "base_fee_wei": base_fee_wei,
            "atomic_gas_used": our_executor_gas,
            "competitor_gas_used": competitor_gas,
        },
    }
    if pool_lifecycle_adjustments is not None:
        req["pool_lifecycle_adjustments"] = {
            k: dict(v) for k, v in pool_lifecycle_adjustments.items()
        }
    return req


def evaluate_rust_joint_block_shadow_parity(
    bridge: RethJointBlockBridge,
    *,
    block_number: int,
    block_hash: str,
    target_epoch_id: str,
    probe_size_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    inventory_reth_wei: int,
    inventory_refill_cost_bps: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
    direct_pools: Sequence[Mapping[str, Any]],
    direct_quotes: Sequence[Mapping[str, Any]],
    wsteth_ekubo: Mapping[str, Any],
    wsteth_v4: Sequence[Mapping[str, Any]],
    wsteth_ladder: Mapping[str, Any],
    our_executor_gas: int,
    competitor_gas: int,
    max_ticks_per_pool: int,
    target_candidates: Sequence[RethBurnRouteCandidate],
    target_decision: RethBurnArbitrationDecision,
    block_pair_crossovers: Mapping[str, Mapping[str, Any]],
    stress_base_fees: Sequence[tuple[str, int]],
    stress_decisions: Sequence[Mapping[str, Any]],
    pool_lifecycle_adjustments: Mapping[str, Mapping[str, int]] | None,
    python_joint_block_us: int,
) -> dict[str, Any]:
    """Run unified single-FFI Rust ``evaluate_reth_joint_block`` and verify all 3 stages."""
    if type(python_joint_block_us) is not int or python_joint_block_us < 0:
        raise ValueError("python_joint_block_us must be a non-negative int")
    if len(direct_pools) != len(CANONICAL_DIRECT_POOL_IDS):
        raise ValueError(
            f"expected {len(CANONICAL_DIRECT_POOL_IDS)} direct pools, got {len(direct_pools)}"
        )
    if len(direct_quotes) != len(direct_pools):
        raise ValueError("direct_quotes length disagrees with direct_pools")
    if len(stress_base_fees) != len(stress_decisions):
        raise ValueError("stress_decisions length disagrees with stress_base_fees")
    levels = wsteth_ladder.get("levels")
    if type(levels) is not list or not levels:
        raise ValueError("canonical Python ladder has no levels")
    sizes_wei = [int(str(level["reth_out_wei"]), 10) for level in levels]

    req = build_rust_joint_block_request(
        block_number=block_number,
        block_hash=block_hash,
        target_epoch_id=target_epoch_id,
        probe_size_reth_wei=probe_size_reth_wei,
        exchange_rate_wad=exchange_rate_wad,
        base_fee_wei=base_fee_wei,
        inventory_reth_wei=inventory_reth_wei,
        inventory_refill_cost_bps=inventory_refill_cost_bps,
        min_net_profit_wei=min_net_profit_wei,
        max_bribe_share_bps=max_bribe_share_bps,
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sizes_wei=sizes_wei,
        our_executor_gas=our_executor_gas,
        competitor_gas=competitor_gas,
        max_ticks_per_pool=max_ticks_per_pool,
        stress_base_fees=stress_base_fees,
        pool_lifecycle_adjustments=pool_lifecycle_adjustments,
    )

    t_rust_start = time.perf_counter_ns()
    rust_resp = bridge.evaluate_reth_joint_block(req)
    rust_joint_block_us = max(0, (time.perf_counter_ns() - t_rust_start) // 1_000)

    if not isinstance(rust_resp, Mapping):
        raise ValueError("rust evaluate_reth_joint_block response must be a mapping")
    reject_floats(rust_resp, "rust_joint_block_resp")
    if rust_resp.get("schema") != RUST_JOINT_BLOCK_SCHEMA:
        raise ValueError(
            f"unexpected rust joint-block response schema: {rust_resp.get('schema')!r}"
        )
    _require_rust_isolation_flags(rust_resp, "rust_joint_block_resp")
    require_nested_non_authority(rust_resp, "rust_joint_block_resp")

    for int_field, expected_int in (
        ("block_number", block_number),
        ("probe_size_reth_wei", probe_size_reth_wei),
        ("exchange_rate_wad", exchange_rate_wad),
        ("base_fee_wei", base_fee_wei),
        ("inventory_reth_wei", inventory_reth_wei),
        ("inventory_refill_cost_bps", inventory_refill_cost_bps),
        ("min_net_profit_wei", min_net_profit_wei),
        ("max_bribe_share_bps", max_bribe_share_bps),
    ):
        actual_val = rust_resp.get(int_field)
        if type(actual_val) is not int or actual_val != expected_int:
            raise ValueError(
                f"rust_joint_block_resp.{int_field} disagrees with request "
                f"(got {actual_val!r}, expected {expected_int!r})"
            )
    for str_field, expected_str in (
        ("block_hash", block_hash),
        ("collateral_epoch_id", target_epoch_id),
    ):
        actual_str = rust_resp.get(str_field)
        if type(actual_str) is not str or actual_str != expected_str:
            raise ValueError(
                f"rust_joint_block_resp.{str_field} disagrees with request "
                f"(got {actual_str!r}, expected {expected_str!r})"
            )

    mismatches: list[dict[str, Any]] = []

    # 1. Stage 1: Direct 3-pool single-tick quotes (0-wei exact & status).
    raw_rust_direct = rust_resp.get("direct_quotes")
    if type(raw_rust_direct) is not list or len(raw_rust_direct) != len(direct_pools):
        raise ValueError("rust_joint_block_resp.direct_quotes length disagrees with direct_pools")
    rust_direct_by_pid: dict[str, Mapping[str, Any]] = {}
    for idx, rq in enumerate(raw_rust_direct):
        q_label = f"rust_joint_block_resp.direct_quotes[{idx}]"
        if not isinstance(rq, Mapping):
            raise ValueError(f"{q_label} must be a mapping")
        _require_rust_isolation_flags(rq, q_label)
        r_pid = rq.get("pool_id")
        if (
            type(r_pid) is not str
            or r_pid != r_pid.lower()
            or r_pid not in CANONICAL_DIRECT_VENUE_BY_POOL_ID
        ):
            raise ValueError(f"{q_label}.pool_id unexpected: {r_pid!r}")
        if r_pid in rust_direct_by_pid:
            raise ValueError(f"{q_label} duplicated pool_id {r_pid!r}")
        if rq.get("venue") != CANONICAL_DIRECT_VENUE_BY_POOL_ID[r_pid]:
            raise ValueError(f"{q_label}.venue disagrees with canonical venue for {r_pid}")
        if type(rq.get("reth_out_wei")) is not int or rq["reth_out_wei"] != probe_size_reth_wei:
            raise ValueError(f"{q_label}.reth_out_wei disagrees with probe size")
        rust_direct_by_pid[r_pid] = rq

    direct_pools_compared = len(direct_pools)
    direct_pools_exact_zero_wei = 0
    direct_max_diff = 0
    for pool, py_q in zip(direct_pools, direct_quotes, strict=True):
        pool_id = str(pool["pool_id"]).lower()
        venue = str(pool["venue"])
        if str(py_q.get("pool_id", "")).lower() != pool_id or str(py_q.get("venue", "")) != venue:
            raise ValueError(f"direct_quotes entry disagrees with direct_pools for {pool_id}")
        py_status = str(py_q["status"])
        py_eth_in = _strict_opt_int(py_q.get("eth_in_wei"), f"direct_quotes[{venue}].eth_in_wei")

        rq = rust_direct_by_pid.get(pool_id)
        if rq is None:
            raise ValueError(f"rust_joint_block_resp.direct_quotes missing pool {pool_id}")
        rust_status = rq.get("status")
        if type(rust_status) is not str or rust_status not in (
            "quoted",
            "multi_tick_boundary",
            "pool_unusable",
        ):
            raise ValueError(
                f"rust_joint_block_resp.direct_quotes[{pool_id}].status invalid: {rust_status!r}"
            )
        rust_eth_in = _strict_opt_int(
            rq.get("eth_in_wei"), f"rust_joint_block_resp.direct_quotes[{pool_id}].eth_in_wei"
        )
        if rust_status == "quoted":
            if rust_eth_in is None or rust_eth_in <= 0:
                raise ValueError(
                    f"rust_joint_block_resp.direct_quotes[{pool_id}] quoted entry "
                    "missing positive eth_in_wei"
                )
        elif rust_eth_in is not None:
            raise ValueError(
                f"rust_joint_block_resp.direct_quotes[{pool_id}] non-quoted entry "
                "must have eth_in_wei=None"
            )

        diff_fields: list[str] = []
        py_diff_map: dict[str, str | bool | int | None] = {}
        rust_diff_map: dict[str, str | bool | int | None] = {}
        pool_max_diff = 0
        pool_max_diff = _record_rung_diff(
            diff_fields,
            py_diff_map,
            rust_diff_map,
            pool_max_diff,
            "status",
            py_status,
            rust_status,
            is_wei=False,
        )
        pool_max_diff = _record_rung_diff(
            diff_fields,
            py_diff_map,
            rust_diff_map,
            pool_max_diff,
            "eth_in_wei",
            py_eth_in,
            rust_eth_in,
            is_wei=True,
        )
        if not diff_fields:
            direct_pools_exact_zero_wei += 1
        else:
            mismatches.append(
                {
                    "stage": "direct",
                    "target": pool_id,
                    "fields": diff_fields,
                    "max_abs_diff_wei": str(pool_max_diff),
                    "python": py_diff_map,
                    "rust": rust_diff_map,
                }
            )
            direct_max_diff = max(direct_max_diff, pool_max_diff)

    # 2. Stage 2: Full wstETH 2-hop 19-size ladder (0-wei exact across every rung & pool).
    rust_wsteth = rust_resp.get("wsteth_two_hop")
    if not isinstance(rust_wsteth, Mapping):
        raise ValueError("rust_joint_block_resp.wsteth_two_hop must be a mapping")
    if rust_wsteth.get("schema") != RUST_WSTETH_TWO_HOP_SCHEMA:
        raise ValueError(
            f"unexpected rust_joint_block_resp.wsteth_two_hop schema: {rust_wsteth.get('schema')!r}"
        )
    _require_rust_isolation_flags(rust_wsteth, "rust_joint_block_resp.wsteth_two_hop")
    rust_results = rust_wsteth.get("results")
    if type(rust_results) is not list or len(rust_results) != len(levels):
        raise ValueError(
            "rust_joint_block_resp.wsteth_two_hop.results length disagrees with ladder"
        )

    two_hop_rungs_compared = len(levels)
    two_hop_rungs_exact_zero_wei = 0
    two_hop_max_diff = 0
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
        if mismatch_entry is None:
            two_hop_rungs_exact_zero_wei += 1
        else:
            mismatches.append(
                {
                    "stage": "two_hop",
                    "target": mismatch_entry["reth_out_wei"],
                    "fields": mismatch_entry["fields"],
                    "max_abs_diff_wei": mismatch_entry["max_abs_diff_wei"],
                    "python": mismatch_entry["python"],
                    "rust": mismatch_entry["rust"],
                }
            )
            two_hop_max_diff = max(two_hop_max_diff, rung_max_diff)

    # 3. Stage 3: Primary decision (decision_sha256 + seal), stress regimes, family crossovers,
    #    and lifecycle_adjusted_pool_ids.
    rust_decision = rust_resp.get("decision")
    if not isinstance(rust_decision, Mapping):
        raise ValueError("rust_joint_block_resp.decision must be a mapping")
    rust_stress = rust_resp.get("stress_regimes")
    if type(rust_stress) is not list or len(rust_stress) != len(stress_base_fees):
        raise ValueError(
            "rust_joint_block_resp.stress_regimes length disagrees with stress regimes"
        )
    rust_crossovers = rust_resp.get("family_crossovers")
    if not isinstance(rust_crossovers, Mapping):
        raise ValueError("rust_joint_block_resp.family_crossovers must be a mapping")
    rust_adj_ids = rust_resp.get("lifecycle_adjusted_pool_ids")
    if type(rust_adj_ids) is not list or not all(
        type(pid) is str and bool(pid) for pid in rust_adj_ids
    ):
        raise ValueError(
            "rust_joint_block_resp.lifecycle_adjusted_pool_ids must be a list of non-empty strs"
        )

    primary_fields, primary_py_map, primary_rust_map = _compare_arbiter_decision_fields(
        target_decision,
        rust_decision,
        label="rust_joint_block_resp.decision",
        expected_base_fee_wei=base_fee_wei,
    )
    decision_sha256_matched = len(primary_fields) == 0
    if primary_fields:
        mismatches.append(
            {
                "stage": "primary",
                "target": "primary",
                "fields": primary_fields,
                "max_abs_diff_wei": "0",
                "python": primary_py_map,
                "rust": primary_rust_map,
            }
        )

    stress_regimes_compared = len(stress_base_fees)
    stress_regimes_matched = 0
    for idx, ((_, stress_wei), py_stress_row, rust_stress_dec) in enumerate(
        zip(stress_base_fees, stress_decisions, rust_stress, strict=True)
    ):
        s_label = f"rust_joint_block_resp.stress_regimes[{idx}]"
        if not isinstance(rust_stress_dec, Mapping):
            raise ValueError(f"{s_label} must be a mapping")
        py_stress_full = arbitrate_reth_burn_routes(
            block_number=block_number,
            block_hash=block_hash,
            collateral_epoch_id=target_epoch_id,
            reth_burn_wei=probe_size_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            base_fee_wei=stress_wei,
            candidates=target_candidates,
            inventory_reth_wei=inventory_reth_wei,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
        )
        if pool_lifecycle_adjustments is None:
            expected_sel_id = (
                None
                if py_stress_full.selected is None
                else py_stress_full.selected.candidate.route_id
            )
            if py_stress_row.get("selected_route_id") != expected_sel_id:
                raise ValueError(
                    f"canonical stress_decisions[{idx}] disagreed with Python arbitration "
                    "recomputation"
                )
        s_fields, s_py_map, s_rust_map = _compare_arbiter_decision_fields(
            py_stress_full,
            rust_stress_dec,
            label=s_label,
            expected_base_fee_wei=stress_wei,
        )
        if not s_fields:
            stress_regimes_matched += 1
        else:
            mismatches.append(
                {
                    "stage": "stress",
                    "target": str(stress_wei),
                    "fields": s_fields,
                    "max_abs_diff_wei": "0",
                    "python": s_py_map,
                    "rust": s_rust_map,
                }
            )

    crossovers_compared = len(block_pair_crossovers)
    crossovers_matched = 0
    for pair_key in sorted(block_pair_crossovers):
        py_x = block_pair_crossovers[pair_key]
        rust_x = rust_crossovers.get(pair_key)
        x_label = f"rust_joint_block_resp.family_crossovers[{pair_key}]"
        if rust_x is None:
            mismatches.append(
                {
                    "stage": "crossover",
                    "target": pair_key,
                    "fields": ["present"],
                    "max_abs_diff_wei": "0",
                    "python": {"present": True},
                    "rust": {"present": False},
                }
            )
            continue
        if not isinstance(rust_x, Mapping):
            raise ValueError(f"{x_label} must be a mapping")

        x_fields: list[str] = []
        x_py_map: dict[str, str | bool | int | None] = {}
        x_rust_map: dict[str, str | bool | int | None] = {}
        for name, py_v, rust_v, is_wei in (
            (
                "dominance",
                str(py_x["dominance"]),
                _strict_opt_str(rust_x.get("dominance"), f"{x_label}.dominance"),
                False,
            ),
            (
                "crossover_base_fee_wei",
                py_x["crossover_base_fee_wei"],
                _strict_opt_int(
                    rust_x.get("crossover_base_fee_wei"), f"{x_label}.crossover_base_fee_wei"
                ),
                True,
            ),
            (
                "crossover_exact_wei",
                _fmt_rational_diff(
                    py_x["crossover_exact_wei"], f"python.{pair_key}.crossover_exact_wei"
                ),
                _fmt_rational_diff(
                    rust_x.get("crossover_exact_wei"), f"{x_label}.crossover_exact_wei"
                ),
                False,
            ),
            (
                "lower_gas_route_id",
                py_x["lower_gas_route_id"],
                _strict_opt_str(rust_x.get("lower_gas_route_id"), f"{x_label}.lower_gas_route_id"),
                False,
            ),
            (
                "higher_gas_route_id",
                py_x["higher_gas_route_id"],
                _strict_opt_str(
                    rust_x.get("higher_gas_route_id"), f"{x_label}.higher_gas_route_id"
                ),
                False,
            ),
            (
                "delta_gas",
                py_x["delta_gas"],
                _strict_opt_int(rust_x.get("delta_gas"), f"{x_label}.delta_gas"),
                False,
            ),
            (
                "delta_non_gas_cost_wei",
                py_x["delta_non_gas_cost_wei"],
                _strict_opt_int(
                    rust_x.get("delta_non_gas_cost_wei"), f"{x_label}.delta_non_gas_cost_wei"
                ),
                True,
            ),
        ):
            _record_arbiter_diff(x_fields, x_py_map, x_rust_map, name, py_v, rust_v, is_wei=is_wei)

        if not x_fields:
            crossovers_matched += 1
        else:
            mismatches.append(
                {
                    "stage": "crossover",
                    "target": pair_key,
                    "fields": x_fields,
                    "max_abs_diff_wei": "0",
                    "python": x_py_map,
                    "rust": x_rust_map,
                }
            )

    for extra_key in sorted(set(rust_crossovers.keys()) - set(block_pair_crossovers.keys())):
        if type(extra_key) is not str or not extra_key:
            raise ValueError("rust_joint_block_resp.family_crossovers keys must be non-empty str")
        mismatches.append(
            {
                "stage": "crossover_extra",
                "target": extra_key,
                "fields": ["present"],
                "max_abs_diff_wei": "0",
                "python": {"present": False},
                "rust": {"present": True},
            }
        )

    expected_adj_ids = (
        [] if pool_lifecycle_adjustments is None else sorted(pool_lifecycle_adjustments.keys())
    )
    if list(rust_adj_ids) != expected_adj_ids:
        mismatches.append(
            {
                "stage": "lifecycle",
                "target": "lifecycle_adjusted_pool_ids",
                "fields": ["lifecycle_adjusted_pool_ids"],
                "max_abs_diff_wei": "0",
                "python": {"lifecycle_adjusted_pool_ids": ",".join(expected_adj_ids)},
                "rust": {"lifecycle_adjusted_pool_ids": ",".join(rust_adj_ids)},
            }
        )

    mismatches_count = len(mismatches)
    all_exact_matched = (
        direct_pools_compared > 0
        and direct_pools_exact_zero_wei == direct_pools_compared
        and direct_max_diff == 0
        and two_hop_rungs_compared > 0
        and two_hop_rungs_exact_zero_wei == two_hop_rungs_compared
        and two_hop_max_diff == 0
        and decision_sha256_matched
        and stress_regimes_matched == stress_regimes_compared
        and crossovers_matched == crossovers_compared
        and mismatches_count == 0
    )
    return {
        "mode": "shadow",
        "schema": RUST_JOINT_BLOCK_SCHEMA,
        "all_exact_matched": all_exact_matched,
        "lifecycle_calibrated": pool_lifecycle_adjustments is not None,
        "direct_pools_compared": direct_pools_compared,
        "direct_pools_exact_zero_wei": direct_pools_exact_zero_wei,
        "direct_max_abs_diff_wei": str(direct_max_diff),
        "two_hop_rungs_compared": two_hop_rungs_compared,
        "two_hop_rungs_exact_zero_wei": two_hop_rungs_exact_zero_wei,
        "two_hop_max_abs_diff_wei": str(two_hop_max_diff),
        "decision_sha256_matched": decision_sha256_matched,
        "stress_regimes_compared": stress_regimes_compared,
        "stress_regimes_matched": stress_regimes_matched,
        "crossovers_compared": crossovers_compared,
        "crossovers_matched": crossovers_matched,
        "mismatches_count": mismatches_count,
        "python_joint_block_us": python_joint_block_us,
        "rust_joint_block_us": rust_joint_block_us,
        "mismatches": mismatches,
        **authority_flags(),
    }


def summarize_rust_joint_block_shadow(parities: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate per-block single-FFI Rust joint-block shadow telemetry with zero floats."""
    blocks_compared = len(parities)
    blocks_all_exact = sum(1 for item in parities if item["all_exact_matched"] is True)
    blocks_mismatched = blocks_compared - blocks_all_exact
    total_direct_pools_compared = sum(int(item["direct_pools_compared"]) for item in parities)
    total_two_hop_rungs_compared = sum(int(item["two_hop_rungs_compared"]) for item in parities)
    total_stress_regimes_compared = sum(int(item["stress_regimes_compared"]) for item in parities)
    total_crossovers_compared = sum(int(item["crossovers_compared"]) for item in parities)
    total_mismatches = sum(int(item["mismatches_count"]) for item in parities)
    py_latencies = [int(item["python_joint_block_us"]) for item in parities]
    rust_latencies = [int(item["rust_joint_block_us"]) for item in parities]
    total_python_us = sum(py_latencies)
    total_rust_us = sum(rust_latencies)
    speedup_ratio: dict[str, int] | None = None
    if total_rust_us > 0:
        ratio = Fraction(total_python_us, total_rust_us)
        speedup_ratio = {"numerator": ratio.numerator, "denominator": ratio.denominator}
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_all_exact": blocks_all_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_direct_pools_compared": total_direct_pools_compared,
        "total_two_hop_rungs_compared": total_two_hop_rungs_compared,
        "total_stress_regimes_compared": total_stress_regimes_compared,
        "total_crossovers_compared": total_crossovers_compared,
        "total_mismatches": total_mismatches,
        "all_exact_matched": (
            blocks_compared > 0
            and blocks_mismatched == 0
            and total_mismatches == 0
            and all(item["all_exact_matched"] is True for item in parities)
        ),
        "median_python_us": _floor_median_int(py_latencies),
        "median_rust_us": _floor_median_int(rust_latencies),
        "total_python_us": total_python_us,
        "total_rust_us": total_rust_us,
        "speedup_ratio": speedup_ratio,
        **authority_flags(),
    }


def _strict_verdict_int(value: object, label: str, *, allow_negative: bool = False) -> int:
    if type(value) is not int:
        raise ValueError(f"{label} must be a strict int, got {value!r}")
    if not allow_negative and value < 0:
        raise ValueError(f"{label} must be non-negative, got {value!r}")
    return value


def _strict_verdict_bool(value: object, label: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{label} must be a strict bool, got {value!r}")
    return value


def _strict_verdict_nonempty_str(value: object, label: str) -> str:
    if type(value) is not str or not value:
        raise ValueError(f"{label} must be a non-empty str, got {value!r}")
    return value


def _strict_verdict_sha256(value: object, label: str) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 64-character lowercase hex SHA-256, got {value!r}")
    return value


def evaluate_rust_joint_verdict_shadow_parity(
    bridge: RethJointBlockVerdictBridge,
    *,
    block_number: int,
    block_hash: str,
    target_epoch_id: str,
    probe_size_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    inventory_reth_wei: int,
    inventory_refill_cost_bps: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
    direct_pools: Sequence[Mapping[str, Any]],
    direct_quotes: Sequence[Mapping[str, Any]],
    wsteth_ekubo: Mapping[str, Any],
    wsteth_v4: Sequence[Mapping[str, Any]],
    wsteth_ladder: Mapping[str, Any],
    our_executor_gas: int,
    competitor_gas: int,
    max_ticks_per_pool: int,
    target_candidates: Sequence[RethBurnRouteCandidate],
    target_decision: RethBurnArbitrationDecision,
    block_pair_crossovers: Mapping[str, Mapping[str, Any]],
    stress_base_fees: Sequence[tuple[str, int]],
    stress_decisions: Sequence[Mapping[str, Any]],
    pool_lifecycle_adjustments: Mapping[str, Mapping[str, int]] | None,
    python_us: int,
) -> dict[str, Any]:
    """Run sub-100us single-FFI Rust ``evaluate_reth_joint_block_verdict`` and verify parity."""
    if type(python_us) is not int or python_us < 0:
        raise ValueError("python_us must be a non-negative int")
    if len(direct_pools) != len(CANONICAL_DIRECT_POOL_IDS):
        raise ValueError(
            f"expected {len(CANONICAL_DIRECT_POOL_IDS)} direct pools, got {len(direct_pools)}"
        )
    if len(direct_quotes) != len(direct_pools):
        raise ValueError("direct_quotes length disagrees with direct_pools")
    if len(stress_base_fees) != len(stress_decisions):
        raise ValueError("stress_decisions length disagrees with stress_base_fees")
    levels = wsteth_ladder.get("levels")
    if type(levels) is not list or not levels:
        raise ValueError("canonical Python ladder has no levels")
    sizes_wei = [int(str(level["reth_out_wei"]), 10) for level in levels]

    req = build_rust_joint_block_request(
        block_number=block_number,
        block_hash=block_hash,
        target_epoch_id=target_epoch_id,
        probe_size_reth_wei=probe_size_reth_wei,
        exchange_rate_wad=exchange_rate_wad,
        base_fee_wei=base_fee_wei,
        inventory_reth_wei=inventory_reth_wei,
        inventory_refill_cost_bps=inventory_refill_cost_bps,
        min_net_profit_wei=min_net_profit_wei,
        max_bribe_share_bps=max_bribe_share_bps,
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        sizes_wei=sizes_wei,
        our_executor_gas=our_executor_gas,
        competitor_gas=competitor_gas,
        max_ticks_per_pool=max_ticks_per_pool,
        stress_base_fees=stress_base_fees,
        pool_lifecycle_adjustments=pool_lifecycle_adjustments,
    )

    t_rust_start = time.perf_counter_ns()
    rust_resp = bridge.evaluate_reth_joint_block_verdict(req)
    rust_us = max(0, (time.perf_counter_ns() - t_rust_start) // 1_000)

    if not isinstance(rust_resp, Mapping):
        raise ValueError("rust evaluate_reth_joint_block_verdict response must be a mapping")
    reject_floats(rust_resp, "rust_joint_verdict_resp")
    if rust_resp.get("schema") != RUST_JOINT_VERDICT_SCHEMA:
        raise ValueError(
            f"unexpected rust joint-verdict response schema: {rust_resp.get('schema')!r}"
        )
    _require_rust_isolation_flags(rust_resp, "rust_joint_verdict_resp")
    require_nested_non_authority(rust_resp, "rust_joint_verdict_resp")

    for int_field, expected_int in (
        ("chain_id", CHAIN_ID),
        ("block_number", block_number),
        ("base_fee_wei", base_fee_wei),
        ("probe_size_reth_wei", probe_size_reth_wei),
    ):
        actual_val = rust_resp.get(int_field)
        if type(actual_val) is not int or actual_val != expected_int:
            raise ValueError(
                f"rust_joint_verdict_resp.{int_field} disagrees with request "
                f"(got {actual_val!r}, expected {expected_int!r})"
            )

    rust_decision_sha256 = _strict_verdict_sha256(
        rust_resp.get("decision_sha256"), "rust_joint_verdict_resp.decision_sha256"
    )
    rust_has_winner = _strict_verdict_bool(
        rust_resp.get("has_winner"), "rust_joint_verdict_resp.has_winner"
    )
    rust_winner = rust_resp.get("winner")
    if not rust_has_winner:
        if rust_winner is not None:
            raise ValueError("rust_joint_verdict_resp.winner must be None when has_winner is False")
    elif not isinstance(rust_winner, Mapping):
        raise ValueError("rust_joint_verdict_resp.winner must be a mapping when has_winner is True")

    rust_wq = rust_resp.get("winning_quote")
    if not isinstance(rust_wq, Mapping):
        raise ValueError("rust_joint_verdict_resp.winning_quote must be a mapping")
    rust_stress = rust_resp.get("stress_verdicts")
    if type(rust_stress) is not list or len(rust_stress) != len(stress_base_fees):
        raise ValueError(
            "rust_joint_verdict_resp.stress_verdicts length disagrees with stress regimes"
        )
    rust_crossovers_raw = rust_resp.get("crossovers")
    if type(rust_crossovers_raw) is not list:
        raise ValueError("rust_joint_verdict_resp.crossovers must be a list")

    mismatches: list[dict[str, Any]] = []

    # 1. Primary verdict: decision_sha256 + has_winner.
    primary_fields: list[str] = []
    primary_py_map: dict[str, str | bool | int | None] = {}
    primary_rust_map: dict[str, str | bool | int | None] = {}
    _record_arbiter_diff(
        primary_fields,
        primary_py_map,
        primary_rust_map,
        "decision_sha256",
        target_decision.decision_sha256,
        rust_decision_sha256,
        is_wei=False,
    )
    _record_arbiter_diff(
        primary_fields,
        primary_py_map,
        primary_rust_map,
        "has_winner",
        target_decision.has_eligible_route,
        rust_has_winner,
        is_wei=False,
    )
    decision_sha256_matched = "decision_sha256" not in primary_fields
    has_winner_matched = "has_winner" not in primary_fields
    if primary_fields:
        mismatches.append(
            {
                "stage": "primary",
                "target": "primary",
                "fields": primary_fields,
                "python": primary_py_map,
                "rust": primary_rust_map,
            }
        )

    # 2. Winner (12 fields exact match).
    py_sel = target_decision.selected
    winner_fields: list[str] = []
    winner_py_map: dict[str, str | bool | int | None] = {}
    winner_rust_map: dict[str, str | bool | int | None] = {}
    if py_sel is None and rust_winner is None:
        winner_matched = True
    elif py_sel is None or rust_winner is None:
        winner_matched = False
        mismatches.append(
            {
                "stage": "winner",
                "target": "winner",
                "fields": ["present"],
                "python": {"present": py_sel is not None},
                "rust": {"present": rust_winner is not None},
            }
        )
    else:
        win_key = lifecycle_pool_key_for_candidate(py_sel.candidate).lower()
        expected_win_cal = (
            pool_lifecycle_adjustments is not None and win_key in pool_lifecycle_adjustments
        )
        w_label = "rust_joint_verdict_resp.winner"
        for name, py_v, rust_v, is_wei in (
            (
                "route_family",
                py_sel.candidate.route_family,
                _strict_verdict_nonempty_str(
                    rust_winner.get("route_family"), f"{w_label}.route_family"
                ),
                False,
            ),
            (
                "route_id",
                py_sel.candidate.route_id,
                _strict_verdict_nonempty_str(rust_winner.get("route_id"), f"{w_label}.route_id"),
                False,
            ),
            (
                "venue",
                py_sel.candidate.venue,
                _strict_verdict_nonempty_str(rust_winner.get("venue"), f"{w_label}.venue"),
                False,
            ),
            (
                "path_tier",
                py_sel.candidate.path_tier,
                _strict_verdict_nonempty_str(rust_winner.get("path_tier"), f"{w_label}.path_tier"),
                False,
            ),
            (
                "gross_profit_wei",
                py_sel.gross_spread_wei,
                _strict_verdict_int(
                    rust_winner.get("gross_profit_wei"),
                    f"{w_label}.gross_profit_wei",
                    allow_negative=True,
                ),
                True,
            ),
            (
                "gas_cost_wei",
                py_sel.gas_cost_wei,
                _strict_verdict_int(rust_winner.get("gas_cost_wei"), f"{w_label}.gas_cost_wei"),
                True,
            ),
            (
                "expected_net_profit_wei",
                py_sel.ev_floor_wei,
                _strict_verdict_int(
                    rust_winner.get("expected_net_profit_wei"),
                    f"{w_label}.expected_net_profit_wei",
                    allow_negative=True,
                ),
                True,
            ),
            (
                "max_bid_capacity_wei",
                py_sel.max_bid_capacity_wei,
                _strict_verdict_int(
                    rust_winner.get("max_bid_capacity_wei"), f"{w_label}.max_bid_capacity_wei"
                ),
                True,
            ),
            (
                "policy_max_bribe_wei",
                py_sel.policy_max_bribe_wei,
                _strict_verdict_int(
                    rust_winner.get("policy_max_bribe_wei"), f"{w_label}.policy_max_bribe_wei"
                ),
                True,
            ),
            (
                "estimated_gas",
                py_sel.candidate.gas_used,
                _strict_verdict_int(rust_winner.get("estimated_gas"), f"{w_label}.estimated_gas"),
                False,
            ),
            (
                "is_eligible",
                py_sel.eligible,
                _strict_verdict_bool(rust_winner.get("is_eligible"), f"{w_label}.is_eligible"),
                False,
            ),
            (
                "lifecycle_calibrated",
                expected_win_cal,
                _strict_verdict_bool(
                    rust_winner.get("lifecycle_calibrated"), f"{w_label}.lifecycle_calibrated"
                ),
                False,
            ),
        ):
            _record_arbiter_diff(
                winner_fields,
                winner_py_map,
                winner_rust_map,
                name,
                py_v,
                rust_v,
                is_wei=is_wei,
            )
        winner_matched = len(winner_fields) == 0
        if winner_fields:
            mismatches.append(
                {
                    "stage": "winner",
                    "target": "winner",
                    "fields": winner_fields,
                    "python": winner_py_map,
                    "rust": winner_rust_map,
                }
            )

    # 3. Winning quote (7 fields exact match).
    quoted_direct: list[tuple[int, str]] = []
    for py_q in direct_quotes:
        if str(py_q["status"]) == "quoted":
            eth_in = _strict_opt_int(py_q.get("eth_in_wei"), "direct_quotes.eth_in_wei")
            if eth_in is not None:
                quoted_direct.append((eth_in, str(py_q["pool_id"]).lower()))
    py_direct_pools_quoted = len(quoted_direct)
    if not quoted_direct:
        py_direct_best_pool_id: str | None = None
        py_direct_best_eth_in_wei: int | None = None
    else:
        py_direct_best_eth_in_wei, py_direct_best_pool_id = min(quoted_direct)

    probe_level = next(
        (lvl for lvl in levels if int(str(lvl["reth_out_wei"]), 10) == probe_size_reth_wei),
        None,
    )
    if probe_level is None:
        raise ValueError(
            f"canonical Python wsteth_ladder missing probe_size_reth_wei {probe_size_reth_wei}"
        )
    raw_probe_eth = probe_level.get("best_eth_in_wei")
    py_two_hop_probe_eth_in_wei = None if raw_probe_eth is None else int(str(raw_probe_eth), 10)
    raw_probe_wsteth = probe_level.get("best_wsteth_intermediate_wei")
    py_two_hop_probe_wsteth_wei = (
        None if raw_probe_wsteth is None else int(str(raw_probe_wsteth), 10)
    )
    py_two_hop_rungs_quoted = sum(1 for lvl in levels if str(lvl.get("best_status")) == "quoted")
    py_eth_redeemed_wei = target_decision.eth_redeemed_wei

    wq_label = "rust_joint_verdict_resp.winning_quote"
    wq_fields: list[str] = []
    wq_py_map: dict[str, str | bool | int | None] = {}
    wq_rust_map: dict[str, str | bool | int | None] = {}
    wq_comparisons: tuple[tuple[str, object, object, bool], ...] = (
        (
            "direct_best_pool_id",
            py_direct_best_pool_id,
            _strict_opt_str(rust_wq.get("direct_best_pool_id"), f"{wq_label}.direct_best_pool_id"),
            False,
        ),
        (
            "direct_best_eth_in_wei",
            py_direct_best_eth_in_wei,
            _strict_opt_int(
                rust_wq.get("direct_best_eth_in_wei"), f"{wq_label}.direct_best_eth_in_wei"
            ),
            True,
        ),
        (
            "direct_pools_quoted",
            py_direct_pools_quoted,
            _strict_verdict_int(
                rust_wq.get("direct_pools_quoted"), f"{wq_label}.direct_pools_quoted"
            ),
            False,
        ),
        (
            "two_hop_probe_eth_in_wei",
            py_two_hop_probe_eth_in_wei,
            _strict_opt_int(
                rust_wq.get("two_hop_probe_eth_in_wei"), f"{wq_label}.two_hop_probe_eth_in_wei"
            ),
            True,
        ),
        (
            "two_hop_probe_wsteth_wei",
            py_two_hop_probe_wsteth_wei,
            _strict_opt_int(
                rust_wq.get("two_hop_probe_wsteth_wei"), f"{wq_label}.two_hop_probe_wsteth_wei"
            ),
            True,
        ),
        (
            "two_hop_rungs_quoted",
            py_two_hop_rungs_quoted,
            _strict_verdict_int(
                rust_wq.get("two_hop_rungs_quoted"), f"{wq_label}.two_hop_rungs_quoted"
            ),
            False,
        ),
        (
            "eth_redeemed_wei",
            py_eth_redeemed_wei,
            _strict_verdict_int(rust_wq.get("eth_redeemed_wei"), f"{wq_label}.eth_redeemed_wei"),
            True,
        ),
    )
    for wq_name, wq_py_v, wq_rust_v, wq_is_wei in wq_comparisons:
        _record_arbiter_diff(
            wq_fields, wq_py_map, wq_rust_map, wq_name, wq_py_v, wq_rust_v, is_wei=wq_is_wei
        )
    winning_quote_matched = len(wq_fields) == 0
    if wq_fields:
        mismatches.append(
            {
                "stage": "winning_quote",
                "target": "winning_quote",
                "fields": wq_fields,
                "python": wq_py_map,
                "rust": wq_rust_map,
            }
        )

    # 4. Stress verdicts (every entry, 6 fields exact match).
    stress_verdicts_compared = len(stress_base_fees)
    stress_verdicts_matched = 0
    for idx, ((_, stress_wei), py_stress_row, rust_sv) in enumerate(
        zip(stress_base_fees, stress_decisions, rust_stress, strict=True)
    ):
        s_label = f"rust_joint_verdict_resp.stress_verdicts[{idx}]"
        if not isinstance(rust_sv, Mapping):
            raise ValueError(f"{s_label} must be a mapping")
        py_stress_full = arbitrate_reth_burn_routes(
            block_number=block_number,
            block_hash=block_hash,
            collateral_epoch_id=target_epoch_id,
            reth_burn_wei=probe_size_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            base_fee_wei=stress_wei,
            candidates=target_candidates,
            inventory_reth_wei=inventory_reth_wei,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
        )
        if pool_lifecycle_adjustments is None:
            expected_sel_id = (
                None
                if py_stress_full.selected is None
                else py_stress_full.selected.candidate.route_id
            )
            if py_stress_row.get("selected_route_id") != expected_sel_id:
                raise ValueError(
                    f"canonical stress_decisions[{idx}] disagreed with Python arbitration "
                    "recomputation"
                )
        py_s_sel = py_stress_full.selected
        s_fields: list[str] = []
        s_py_map: dict[str, str | bool | int | None] = {}
        s_rust_map: dict[str, str | bool | int | None] = {}
        stress_comparisons: tuple[tuple[str, object, object, bool], ...] = (
            (
                "base_fee_wei",
                stress_wei,
                _strict_verdict_int(rust_sv.get("base_fee_wei"), f"{s_label}.base_fee_wei"),
                True,
            ),
            (
                "decision_sha256",
                py_stress_full.decision_sha256,
                _strict_verdict_sha256(
                    rust_sv.get("decision_sha256"), f"{s_label}.decision_sha256"
                ),
                False,
            ),
            (
                "winner_route_family",
                None if py_s_sel is None else py_s_sel.candidate.route_family,
                _strict_opt_str(
                    rust_sv.get("winner_route_family"), f"{s_label}.winner_route_family"
                ),
                False,
            ),
            (
                "winner_route_id",
                None if py_s_sel is None else py_s_sel.candidate.route_id,
                _strict_opt_str(rust_sv.get("winner_route_id"), f"{s_label}.winner_route_id"),
                False,
            ),
            (
                "winner_expected_net_profit_wei",
                None if py_s_sel is None else py_s_sel.ev_floor_wei,
                _strict_opt_int(
                    rust_sv.get("winner_expected_net_profit_wei"),
                    f"{s_label}.winner_expected_net_profit_wei",
                ),
                True,
            ),
            (
                "winner_policy_max_bribe_wei",
                None if py_s_sel is None else py_s_sel.policy_max_bribe_wei,
                _strict_opt_int(
                    rust_sv.get("winner_policy_max_bribe_wei"),
                    f"{s_label}.winner_policy_max_bribe_wei",
                ),
                True,
            ),
        )
        for s_name, s_py_v, s_rust_v, s_is_wei in stress_comparisons:
            _record_arbiter_diff(
                s_fields, s_py_map, s_rust_map, s_name, s_py_v, s_rust_v, is_wei=s_is_wei
            )

        if not s_fields:
            stress_verdicts_matched += 1
        else:
            mismatches.append(
                {
                    "stage": "stress",
                    "target": str(stress_wei),
                    "fields": s_fields,
                    "python": s_py_map,
                    "rust": s_rust_map,
                }
            )

    # 5. Crossovers (every entry: family_a, family_b, exact {numerator, denominator} or None).
    rust_crossovers_by_pair: dict[str, tuple[int, str, str, object]] = {}
    for idx, rust_x in enumerate(rust_crossovers_raw):
        x_label = f"rust_joint_verdict_resp.crossovers[{idx}]"
        if not isinstance(rust_x, Mapping):
            raise ValueError(f"{x_label} must be a mapping")
        fa = _strict_verdict_nonempty_str(rust_x.get("family_a"), f"{x_label}.family_a")
        fb = _strict_verdict_nonempty_str(rust_x.get("family_b"), f"{x_label}.family_b")
        if fa == fb:
            raise ValueError(f"{x_label} family_a equals family_b ({fa!r})")
        pair_key = f"{fa}__vs__{fb}"
        if pair_key in rust_crossovers_by_pair:
            raise ValueError(f"{x_label} duplicates crossover pair {pair_key!r}")
        rust_crossovers_by_pair[pair_key] = (
            idx,
            fa,
            fb,
            rust_x.get("crossover_base_fee_wei"),
        )

    crossovers_compared = len(block_pair_crossovers)
    crossovers_matched = 0
    for expected_idx, pair_key in enumerate(sorted(block_pair_crossovers)):
        py_x = block_pair_crossovers[pair_key]
        py_fam_a, py_fam_b = pair_key.split("__vs__", 1)
        rust_entry = rust_crossovers_by_pair.get(pair_key)
        if rust_entry is None:
            mismatches.append(
                {
                    "stage": "crossover",
                    "target": pair_key,
                    "fields": ["present"],
                    "python": {"present": True},
                    "rust": {"present": False},
                }
            )
            continue
        actual_idx, rust_fa, rust_fb, rust_cb_raw = rust_entry
        x_label = f"rust_joint_verdict_resp.crossovers[{pair_key}]"
        x_fields: list[str] = []
        x_py_map: dict[str, str | bool | int | None] = {}
        x_rust_map: dict[str, str | bool | int | None] = {}
        xover_comparisons: tuple[tuple[str, object, object], ...] = (
            ("family_a", py_fam_a, rust_fa),
            ("family_b", py_fam_b, rust_fb),
            (
                "crossover_base_fee_wei",
                _fmt_rational_diff(
                    py_x["crossover_exact_wei"], f"python.{pair_key}.crossover_exact_wei"
                ),
                _fmt_rational_diff(rust_cb_raw, f"{x_label}.crossover_base_fee_wei"),
            ),
            ("order_index", expected_idx, actual_idx),
        )
        for x_name, x_py_v, x_rust_v in xover_comparisons:
            _record_arbiter_diff(
                x_fields, x_py_map, x_rust_map, x_name, x_py_v, x_rust_v, is_wei=False
            )
        if not x_fields:
            crossovers_matched += 1
        else:
            mismatches.append(
                {
                    "stage": "crossover",
                    "target": pair_key,
                    "fields": x_fields,
                    "python": x_py_map,
                    "rust": x_rust_map,
                }
            )

    mismatches.extend(
        {
            "stage": "crossover_extra",
            "target": extra_key,
            "fields": ["present"],
            "python": {"present": False},
            "rust": {"present": True},
        }
        for extra_key in sorted(set(rust_crossovers_by_pair) - set(block_pair_crossovers))
    )

    mismatches_count = len(mismatches)
    all_exact_matched = (
        decision_sha256_matched
        and has_winner_matched
        and winner_matched
        and winning_quote_matched
        and stress_verdicts_matched == stress_verdicts_compared
        and crossovers_matched == crossovers_compared
        and mismatches_count == 0
    )
    return {
        "mode": "shadow",
        "schema": RUST_JOINT_VERDICT_SCHEMA,
        "all_exact_matched": all_exact_matched,
        "lifecycle_calibrated": pool_lifecycle_adjustments is not None,
        "decision_sha256": rust_decision_sha256,
        "decision_sha256_matched": decision_sha256_matched,
        "has_winner_matched": has_winner_matched,
        "winner_matched": winner_matched,
        "winning_quote_matched": winning_quote_matched,
        "stress_verdicts_compared": stress_verdicts_compared,
        "stress_verdicts_matched": stress_verdicts_matched,
        "crossovers_compared": crossovers_compared,
        "crossovers_matched": crossovers_matched,
        "mismatches_count": mismatches_count,
        "python_us": python_us,
        "rust_us": rust_us,
        "mismatches": mismatches,
        **authority_flags(),
    }


def summarize_rust_joint_verdict_shadow(
    parities: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Aggregate per-block sub-100us Rust slim-verdict shadow telemetry with zero floats."""
    blocks_compared = len(parities)
    blocks_all_exact = sum(1 for item in parities if item["all_exact_matched"] is True)
    blocks_mismatched = blocks_compared - blocks_all_exact
    total_mismatches = sum(int(item["mismatches_count"]) for item in parities)
    total_stress_verdicts_compared = sum(int(item["stress_verdicts_compared"]) for item in parities)
    total_crossovers_compared = sum(int(item["crossovers_compared"]) for item in parities)
    py_latencies = [int(item["python_us"]) for item in parities]
    rust_latencies = [int(item["rust_us"]) for item in parities]
    total_python_us = sum(py_latencies)
    total_rust_us = sum(rust_latencies)
    speedup_ratio: dict[str, int] | None = None
    if total_rust_us > 0:
        ratio = Fraction(total_python_us, total_rust_us)
        speedup_ratio = {"numerator": ratio.numerator, "denominator": ratio.denominator}
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_all_exact": blocks_all_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_mismatches": total_mismatches,
        "all_exact_matched": (
            blocks_compared > 0
            and blocks_mismatched == 0
            and total_mismatches == 0
            and all(item["all_exact_matched"] is True for item in parities)
        ),
        "total_stress_verdicts_compared": total_stress_verdicts_compared,
        "total_crossovers_compared": total_crossovers_compared,
        "median_rust_us": _floor_median_int(rust_latencies),
        "median_python_us": _floor_median_int(py_latencies),
        "total_rust_us": total_rust_us,
        "total_python_us": total_python_us,
        "speedup_ratio": speedup_ratio,
        **authority_flags(),
    }


def _strict_opt_nonneg_int(value: object, label: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a non-negative int or None, got {value!r}")
    return value


def _strict_opt_sha256(value: object, label: str) -> str | None:
    if value is None:
        return None
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 64-character lowercase hex SHA-256 or None")
    return value


def build_rust_size_sweep_request(
    *,
    block_number: int,
    block_hash: str,
    target_epoch_id: str,
    sweep_sizes_reth_wei: Sequence[int],
    exchange_rate_wad: int,
    base_fee_wei: int,
    inventory_reth_wei: int,
    inventory_refill_cost_bps: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
    direct_pools: Sequence[Mapping[str, Any]],
    wsteth_ekubo: Mapping[str, Any],
    wsteth_v4: Sequence[Mapping[str, Any]],
    our_executor_gas: int,
    competitor_gas: int,
    max_ticks_per_pool: int,
    pool_lifecycle_adjustments: Mapping[str, Mapping[str, int]] | None,
    max_collateral_eth_wei: int | None = None,
) -> dict[str, Any]:
    """Build the canonical single-FFI Rust multi-size rETH burn-size sweep request payload."""
    if max_collateral_eth_wei is not None and (
        type(max_collateral_eth_wei) is not int or not 0 <= max_collateral_eth_wei < UINT256_BOUND
    ):
        raise ValueError("max_collateral_eth_wei must be None or a strict int in 0..2**256-1")
    sorted_sizes = list(sweep_sizes_reth_wei)
    req: dict[str, Any] = {
        "block_number": block_number,
        "block_hash": block_hash,
        "collateral_epoch_id": target_epoch_id,
        "sweep_sizes_reth_wei": sorted_sizes,
        "exchange_rate_wad": exchange_rate_wad,
        "base_fee_wei": base_fee_wei,
        "inventory_reth_wei": inventory_reth_wei,
        "inventory_refill_cost_bps": inventory_refill_cost_bps,
        "min_net_profit_wei": min_net_profit_wei,
        "max_bribe_share_bps": max_bribe_share_bps,
        "direct_pools": [_rust_cl_depth_pool_input(pool) for pool in direct_pools],
        "wsteth_two_hop": {
            "ekubo_pool": _rust_ekubo_pool_input(wsteth_ekubo),
            "v4_pools": [_rust_univ4_pool_input(pool) for pool in wsteth_v4],
            "reth_out_sizes_wei": sorted_sizes,
            "ekubo_ticks": [],
            "v4_ticks_by_pool": {},
            "max_ticks": max_ticks_per_pool,
            "exchange_rate_wad": exchange_rate_wad,
            "gas_used": our_executor_gas,
            "base_fee_wei": base_fee_wei,
            "atomic_gas_used": our_executor_gas,
            "competitor_gas_used": competitor_gas,
        },
    }
    if pool_lifecycle_adjustments is not None:
        req["pool_lifecycle_adjustments"] = {
            k: dict(v) for k, v in pool_lifecycle_adjustments.items()
        }
    if max_collateral_eth_wei is not None:
        req["max_collateral_eth_wei"] = max_collateral_eth_wei
    return req


def _apply_pool_lifecycle_adjustments_to_candidates(
    candidates: Sequence[RethBurnRouteCandidate],
    pool_lifecycle_adjustments: Mapping[str, Mapping[str, int]],
) -> tuple[RethBurnRouteCandidate, ...]:
    adjusted: list[RethBurnRouteCandidate] = []
    for cand in candidates:
        pool_key = lifecycle_pool_key_for_candidate(cand).lower()
        adj = pool_lifecycle_adjustments.get(pool_key)
        if adj is None:
            adjusted.append(cand)
        else:
            adjusted.append(
                RethBurnRouteCandidate(
                    route_id=cand.route_id,
                    route_family=cand.route_family,
                    path_tier=cand.path_tier,
                    venue=cand.venue,
                    pool_ids=cand.pool_ids,
                    reth_burn_wei=cand.reth_burn_wei,
                    eth_in_wei=cand.eth_in_wei,
                    gas_used=cand.gas_used,
                    bribe_wei=cand.bribe_wei,
                    extra_cost_wei=cand.extra_cost_wei,
                    opportunity_cost_wei=adj.get("opportunity_cost_wei", cand.opportunity_cost_wei),
                    win_prob_bps=adj["win_prob_bps"],
                    revert_prob_bps=adj["revert_prob_bps"],
                    revert_gas_used=adj.get("revert_gas_used", cand.revert_gas_used),
                    requires_inventory_reth_wei=cand.requires_inventory_reth_wei,
                )
            )
    return tuple(adjusted)


def evaluate_python_size_sweep_reference(
    *,
    block_number: int,
    block_hash: str,
    target_epoch_id: str,
    sweep_sizes_reth_wei: Sequence[int],
    probe_size_reth_wei: int,
    exchange_rate_wad: int,
    base_fee_wei: int,
    inventory_reth_wei: int,
    inventory_refill_cost_bps: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
    direct_pools: Sequence[Mapping[str, Any]],
    wsteth_ekubo: Mapping[str, Any],
    wsteth_v4: Sequence[Mapping[str, Any]],
    our_executor_gas: int,
    max_ticks_per_pool: int,
    pool_lifecycle_adjustments: Mapping[str, Mapping[str, int]] | None,
    max_collateral_eth_wei: int | None = None,
) -> dict[str, Any]:
    """Pure-integer Python reference multi-size burn sweep matching Rust bit-for-bit."""
    if not 1 <= len(sweep_sizes_reth_wei) <= MAX_TOTAL_SWEEP_SIZES:
        raise ValueError(
            f"sweep_sizes_reth_wei must contain 1..{MAX_TOTAL_SWEEP_SIZES} sizes, "
            f"got {len(sweep_sizes_reth_wei)}"
        )
    if probe_size_reth_wei not in sweep_sizes_reth_wei:
        raise ValueError("sweep_sizes_reth_wei must include probe_size_reth_wei")
    if max_collateral_eth_wei is not None and (
        type(max_collateral_eth_wei) is not int or not 0 <= max_collateral_eth_wei < UINT256_BOUND
    ):
        raise ValueError("max_collateral_eth_wei must be None or a strict int in 0..2**256-1")

    capacity_bounded = max_collateral_eth_wei is not None
    max_burnable_reth_wei: int | None = (
        compute_max_burnable_reth_wei(max_collateral_eth_wei, exchange_rate_wad)
        if max_collateral_eth_wei is not None
        else None
    )

    results: list[dict[str, Any]] = []
    unbounded_eligible_entries: list[dict[str, Any]] = []
    eligible_entries: list[dict[str, Any]] = []
    sizes_filtered_by_capacity = 0
    probe_entry: dict[str, Any] | None = None

    for size_q in sweep_sizes_reth_wei:
        direct_quotes_q = quote_direct_pools_single_tick(direct_pools, size_q)
        candidates: list[RethBurnRouteCandidate] = []
        direct_best_eth_in_wei: int | None = None
        for q in direct_quotes_q:
            if q.get("status") != "quoted":
                continue
            raw_eth_in = q.get("eth_in_wei")
            if raw_eth_in is None:
                continue
            eth_in = raw_eth_in if type(raw_eth_in) is int else int(str(raw_eth_in), 10)
            if direct_best_eth_in_wei is None or eth_in < direct_best_eth_in_wei:
                direct_best_eth_in_wei = eth_in
            pool_id = str(q["pool_id"]).lower()
            venue = str(q["venue"])
            gas_used = (
                DEFAULT_DIRECT_EKUBO_GAS
                if pool_id == EKUBO_ETH_RETH_POOL_ID
                else DEFAULT_DIRECT_UNIV4_GAS
            )
            candidates.append(
                RethBurnRouteCandidate(
                    route_id=f"direct_single:{venue}",
                    route_family="direct_single",
                    path_tier="fast",
                    venue=venue,
                    pool_ids=(pool_id,),
                    reth_burn_wei=size_q,
                    eth_in_wei=eth_in,
                    gas_used=gas_used,
                )
            )

        wsteth_sel_q = select_best_wsteth_two_hop_quote(
            wsteth_ekubo,
            wsteth_v4,
            size_q,
            max_ticks=max_ticks_per_pool,
            exchange_rate_wad=exchange_rate_wad,
            gas_used=our_executor_gas,
            base_fee_wei=base_fee_wei,
        )
        raw_two_hop_eth = wsteth_sel_q["eth_in_wei"]
        two_hop_eth_in_wei: int | None = raw_two_hop_eth if type(raw_two_hop_eth) is int else None
        pool_quotes_q = wsteth_sel_q["pool_quotes"]
        for leg2_pid in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS:
            row = pool_quotes_q[leg2_pid]
            if row.get("status") != "quoted":
                continue
            raw_row_eth = row.get("eth_in_wei")
            if type(raw_row_eth) is not int:
                continue
            leg1_pid = str(row["leg1_pool_id"]).lower()
            route_id = f"wsteth_two_hop:{leg2_pid[:10]}"
            candidates.append(
                RethBurnRouteCandidate(
                    route_id=route_id,
                    route_family="wsteth_two_hop",
                    path_tier="slow",
                    venue=route_id,
                    pool_ids=(leg1_pid, leg2_pid),
                    reth_burn_wei=size_q,
                    eth_in_wei=raw_row_eth,
                    gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
                )
            )

        if inventory_reth_wei >= size_q and candidates:
            best_dex_eth_in_wei = min(item.eth_in_wei for item in candidates)
            refill_cost_wei = (
                0
                if inventory_refill_cost_bps == 0
                else _ceil_div(best_dex_eth_in_wei * inventory_refill_cost_bps, BPS_DENOM)
            )
            candidates.append(
                RethBurnRouteCandidate(
                    route_id="light_inventory",
                    route_family="light_inventory",
                    path_tier="fast",
                    venue="light_inventory",
                    pool_ids=(),
                    reth_burn_wei=size_q,
                    eth_in_wei=best_dex_eth_in_wei,
                    gas_used=DEFAULT_LIGHT_INVENTORY_GAS,
                    extra_cost_wei=refill_cost_wei,
                    requires_inventory_reth_wei=size_q,
                )
            )

        final_candidates: Sequence[RethBurnRouteCandidate] = (
            _apply_pool_lifecycle_adjustments_to_candidates(candidates, pool_lifecycle_adjustments)
            if pool_lifecycle_adjustments is not None
            else tuple(candidates)
        )
        dec_q = arbitrate_reth_burn_routes(
            block_number=block_number,
            block_hash=block_hash,
            collateral_epoch_id=target_epoch_id,
            reth_burn_wei=size_q,
            exchange_rate_wad=exchange_rate_wad,
            base_fee_wei=base_fee_wei,
            candidates=final_candidates,
            inventory_reth_wei=inventory_reth_wei,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
        )
        sel_q = dec_q.selected
        capacity_eligible = (
            True
            if max_collateral_eth_wei is None
            else dec_q.eth_redeemed_wei <= max_collateral_eth_wei
        )
        if not capacity_eligible:
            sizes_filtered_by_capacity += 1
        entry: dict[str, Any] = {
            "size_reth_wei": size_q,
            "decision_sha256": dec_q.decision_sha256,
            "has_winner": dec_q.has_eligible_route,
            "capacity_eligible": capacity_eligible,
            "winner_route_family": None if sel_q is None else sel_q.candidate.route_family,
            "winner_route_id": None if sel_q is None else sel_q.candidate.route_id,
            "winner_venue": None if sel_q is None else sel_q.candidate.venue,
            "winner_expected_net_profit_wei": None if sel_q is None else sel_q.ev_floor_wei,
            "winner_max_bid_capacity_wei": None if sel_q is None else sel_q.max_bid_capacity_wei,
            "winner_policy_max_bribe_wei": None if sel_q is None else sel_q.policy_max_bribe_wei,
            "winner_estimated_gas": None if sel_q is None else sel_q.candidate.gas_used,
            "direct_best_eth_in_wei": direct_best_eth_in_wei,
            "two_hop_eth_in_wei": two_hop_eth_in_wei,
            "eth_redeemed_wei": dec_q.eth_redeemed_wei,
        }
        results.append(entry)
        if entry["has_winner"] is True:
            unbounded_eligible_entries.append(entry)
            if capacity_eligible:
                eligible_entries.append(entry)
        if size_q == probe_size_reth_wei:
            probe_entry = entry

    if probe_entry is None:
        raise ValueError("probe_size_reth_wei missing from evaluated Python sweep results")

    def _sweep_winner_rank(item: Mapping[str, Any]) -> tuple[int, int, int, str]:
        return (
            -int(item["winner_expected_net_profit_wei"]),
            -int(item["winner_max_bid_capacity_wei"]),
            int(item["size_reth_wei"]),
            str(item["winner_route_id"]),
        )

    unbounded_best_entry: dict[str, Any] | None = (
        None
        if not unbounded_eligible_entries
        else min(unbounded_eligible_entries, key=_sweep_winner_rank)
    )
    unbounded_best_size_reth_wei: int | None = (
        None if unbounded_best_entry is None else int(unbounded_best_entry["size_reth_wei"])
    )
    unbounded_best_expected_net_profit_wei: int | None = (
        None
        if unbounded_best_entry is None
        else int(unbounded_best_entry["winner_expected_net_profit_wei"])
    )
    unbounded_would_exceed_capacity = (
        capacity_bounded
        and unbounded_best_entry is not None
        and not bool(unbounded_best_entry["capacity_eligible"])
    )

    eligible_sizes_count = len(eligible_entries)
    has_optimal = eligible_sizes_count > 0
    best_entry: dict[str, Any] | None = (
        None if not eligible_entries else min(eligible_entries, key=_sweep_winner_rank)
    )

    probe_net_wei: int | None = (
        probe_entry["winner_expected_net_profit_wei"]
        if probe_entry["capacity_eligible"] is True
        else None
    )
    baseline_probe_net = 0 if probe_net_wei is None else probe_net_wei
    if (
        best_entry is not None
        and type(best_entry["winner_expected_net_profit_wei"]) is int
        and best_entry["winner_expected_net_profit_wei"] > baseline_probe_net
    ):
        optimal_beats_fixed_probe = True
        optimal_net_gain_over_fixed_wei = (
            best_entry["winner_expected_net_profit_wei"] - baseline_probe_net
        )
    else:
        optimal_beats_fixed_probe = False
        optimal_net_gain_over_fixed_wei = 0

    return {
        "sizes_evaluated": len(results),
        "eligible_sizes_count": eligible_sizes_count,
        "has_optimal": has_optimal,
        "best_size_reth_wei": None if best_entry is None else best_entry["size_reth_wei"],
        "best_decision_sha256": None if best_entry is None else best_entry["decision_sha256"],
        "best_route_family": None if best_entry is None else best_entry["winner_route_family"],
        "best_route_id": None if best_entry is None else best_entry["winner_route_id"],
        "best_expected_net_profit_wei": (
            None if best_entry is None else best_entry["winner_expected_net_profit_wei"]
        ),
        "best_policy_max_bribe_wei": (
            None if best_entry is None else best_entry["winner_policy_max_bribe_wei"]
        ),
        "capacity_bounded": capacity_bounded,
        "max_collateral_eth_wei": max_collateral_eth_wei,
        "max_burnable_reth_wei": max_burnable_reth_wei,
        "sizes_filtered_by_capacity": sizes_filtered_by_capacity,
        "unbounded_best_size_reth_wei": unbounded_best_size_reth_wei,
        "unbounded_best_expected_net_profit_wei": unbounded_best_expected_net_profit_wei,
        "unbounded_would_exceed_capacity": unbounded_would_exceed_capacity,
        "fixed_probe_size_reth_wei": probe_size_reth_wei,
        "fixed_probe_expected_net_profit_wei": probe_net_wei,
        "optimal_beats_fixed_probe": optimal_beats_fixed_probe,
        "optimal_net_gain_over_fixed_wei": optimal_net_gain_over_fixed_wei,
        "results": results,
    }


def evaluate_rust_size_sweep_shadow_parity(
    bridge: RethJointBlockSizeSweepBridge,
    *,
    block_number: int,
    block_hash: str,
    target_epoch_id: str,
    configured_sweep_sizes_wei: Sequence[int],
    probe_size_reth_wei: int,
    minipool_prediction: Mapping[str, Any] | None,
    exchange_rate_wad: int,
    base_fee_wei: int,
    inventory_reth_wei: int,
    inventory_refill_cost_bps: int,
    min_net_profit_wei: int,
    max_bribe_share_bps: int,
    direct_pools: Sequence[Mapping[str, Any]],
    wsteth_ekubo: Mapping[str, Any],
    wsteth_v4: Sequence[Mapping[str, Any]],
    our_executor_gas: int,
    competitor_gas: int,
    max_ticks_per_pool: int,
    pool_lifecycle_adjustments: Mapping[str, Mapping[str, int]] | None,
    size_sweep_capacity_mode: str = DEFAULT_SIZE_SWEEP_CAPACITY_MODE,
    reth_total_collateral_wei: int | None = None,
) -> dict[str, Any]:
    """Run single-FFI Rust ``evaluate_reth_joint_block_size_sweep`` and verify exact parity."""
    if len(direct_pools) != len(CANONICAL_DIRECT_POOL_IDS):
        raise ValueError(
            f"expected {len(CANONICAL_DIRECT_POOL_IDS)} direct pools, got {len(direct_pools)}"
        )
    checked_capacity_mode = validate_size_sweep_capacity_mode(size_sweep_capacity_mode)
    effective_collateral_eth_wei: int | None = None
    max_burnable_reth_wei: int | None = None
    if checked_capacity_mode != DEFAULT_SIZE_SWEEP_CAPACITY_MODE:
        if reth_total_collateral_wei is None:
            raise ValueError(
                "reth_total_collateral_wei is required when size_sweep_capacity_mode != 'unbounded'"
            )
        effective_collateral_eth_wei = resolve_effective_collateral_eth_wei(
            checked_capacity_mode,
            reth_total_collateral_wei=reth_total_collateral_wei,
            minipool_prediction=minipool_prediction,
        )
        if effective_collateral_eth_wei is None:
            raise ValueError("effective_collateral_eth_wei unexpectedly None in bounded mode")
        max_burnable_reth_wei = compute_max_burnable_reth_wei(
            effective_collateral_eth_wei, exchange_rate_wad
        )

    sweep_sizes_wei, injected_eip4895_wei, eip4895_injected = build_block_sweep_sizes_reth_wei(
        configured_sweep_sizes_wei,
        probe_size_reth_wei=probe_size_reth_wei,
        minipool_prediction=minipool_prediction,
    )
    capacity_cap_size_reth_wei: int | None = None
    capacity_cap_size_injected = False
    if max_burnable_reth_wei is not None:
        (
            sweep_sizes_wei,
            injected_eip4895_wei,
            eip4895_injected,
            capacity_cap_size_reth_wei,
            capacity_cap_size_injected,
        ) = apply_capacity_cap_size_injection(
            sweep_sizes_wei,
            probe_size_reth_wei=probe_size_reth_wei,
            max_burnable_reth_wei=max_burnable_reth_wei,
            eip4895_injected_wei=injected_eip4895_wei,
            eip4895_injected=eip4895_injected,
        )

    t_py_start = time.perf_counter_ns()
    py_ref = evaluate_python_size_sweep_reference(
        block_number=block_number,
        block_hash=block_hash,
        target_epoch_id=target_epoch_id,
        sweep_sizes_reth_wei=sweep_sizes_wei,
        probe_size_reth_wei=probe_size_reth_wei,
        exchange_rate_wad=exchange_rate_wad,
        base_fee_wei=base_fee_wei,
        inventory_reth_wei=inventory_reth_wei,
        inventory_refill_cost_bps=inventory_refill_cost_bps,
        min_net_profit_wei=min_net_profit_wei,
        max_bribe_share_bps=max_bribe_share_bps,
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        our_executor_gas=our_executor_gas,
        max_ticks_per_pool=max_ticks_per_pool,
        pool_lifecycle_adjustments=pool_lifecycle_adjustments,
        max_collateral_eth_wei=effective_collateral_eth_wei,
    )
    python_us = max(0, (time.perf_counter_ns() - t_py_start) // 1_000)

    req = build_rust_size_sweep_request(
        block_number=block_number,
        block_hash=block_hash,
        target_epoch_id=target_epoch_id,
        sweep_sizes_reth_wei=sweep_sizes_wei,
        exchange_rate_wad=exchange_rate_wad,
        base_fee_wei=base_fee_wei,
        inventory_reth_wei=inventory_reth_wei,
        inventory_refill_cost_bps=inventory_refill_cost_bps,
        min_net_profit_wei=min_net_profit_wei,
        max_bribe_share_bps=max_bribe_share_bps,
        direct_pools=direct_pools,
        wsteth_ekubo=wsteth_ekubo,
        wsteth_v4=wsteth_v4,
        our_executor_gas=our_executor_gas,
        competitor_gas=competitor_gas,
        max_ticks_per_pool=max_ticks_per_pool,
        pool_lifecycle_adjustments=pool_lifecycle_adjustments,
        max_collateral_eth_wei=effective_collateral_eth_wei,
    )

    t_rust_start = time.perf_counter_ns()
    rust_resp = bridge.evaluate_reth_joint_block_size_sweep(req)
    rust_us = max(0, (time.perf_counter_ns() - t_rust_start) // 1_000)

    if not isinstance(rust_resp, Mapping):
        raise ValueError("rust evaluate_reth_joint_block_size_sweep response must be a mapping")
    reject_floats(rust_resp, "rust_size_sweep_resp")
    if rust_resp.get("schema") != RUST_SIZE_SWEEP_SCHEMA:
        raise ValueError(f"unexpected rust size-sweep response schema: {rust_resp.get('schema')!r}")
    _require_rust_isolation_flags(rust_resp, "rust_size_sweep_resp")
    require_nested_non_authority(rust_resp, "rust_size_sweep_resp")

    for int_field, expected_int in (
        ("chain_id", CHAIN_ID),
        ("block_number", block_number),
        ("base_fee_wei", base_fee_wei),
        ("sizes_evaluated", len(sweep_sizes_wei)),
    ):
        actual_val = rust_resp.get(int_field)
        if type(actual_val) is not int or actual_val != expected_int:
            raise ValueError(
                f"rust_size_sweep_resp.{int_field} disagrees with request "
                f"(got {actual_val!r}, expected {expected_int!r})"
            )

    rust_results = rust_resp.get("results")
    if type(rust_results) is not list or len(rust_results) != len(sweep_sizes_wei):
        raise ValueError("rust_size_sweep_resp.results length disagrees with sweep_sizes_reth_wei")

    present_cap_resp_keys = RUST_SIZE_SWEEP_CAPACITY_RESPONSE_KEYS.intersection(rust_resp.keys())
    if checked_capacity_mode != DEFAULT_SIZE_SWEEP_CAPACITY_MODE:
        if present_cap_resp_keys != RUST_SIZE_SWEEP_CAPACITY_RESPONSE_KEYS:
            missing_cap = sorted(RUST_SIZE_SWEEP_CAPACITY_RESPONSE_KEYS - present_cap_resp_keys)
            raise ValueError(
                "rust_size_sweep_resp missing required capacity fields in bounded mode: "
                f"{missing_cap!r}"
            )
        check_capacity_resp_parity = True
    else:
        if present_cap_resp_keys and (
            present_cap_resp_keys != RUST_SIZE_SWEEP_CAPACITY_RESPONSE_KEYS
        ):
            missing_cap = sorted(RUST_SIZE_SWEEP_CAPACITY_RESPONSE_KEYS - present_cap_resp_keys)
            raise ValueError(
                "rust_size_sweep_resp carries partial Wave 42 capacity fields: "
                f"missing {missing_cap!r}"
            )
        check_capacity_resp_parity = bool(present_cap_resp_keys)

    mismatches: list[dict[str, Any]] = []
    sizes_compared = len(sweep_sizes_wei)
    sizes_exact_matched = 0

    for idx, (py_entry, rust_entry) in enumerate(zip(py_ref["results"], rust_results, strict=True)):
        e_label = f"rust_size_sweep_resp.results[{idx}]"
        if not isinstance(rust_entry, Mapping):
            raise ValueError(f"{e_label} must be a mapping")
        rust_size = _strict_verdict_int(rust_entry.get("size_reth_wei"), f"{e_label}.size_reth_wei")
        if rust_size != py_entry["size_reth_wei"]:
            raise ValueError(
                f"{e_label}.size_reth_wei ({rust_size}) disagrees with expected "
                f"ascending size ({py_entry['size_reth_wei']})"
            )
        e_fields: list[str] = []
        e_py_map: dict[str, str | bool | int | None] = {}
        e_rust_map: dict[str, str | bool | int | None] = {}
        entry_comparisons_list: list[tuple[str, object, object, bool]] = [
            (
                "decision_sha256",
                py_entry["decision_sha256"],
                _strict_verdict_sha256(
                    rust_entry.get("decision_sha256"), f"{e_label}.decision_sha256"
                ),
                False,
            ),
            (
                "has_winner",
                py_entry["has_winner"],
                _strict_verdict_bool(rust_entry.get("has_winner"), f"{e_label}.has_winner"),
                False,
            ),
            (
                "winner_route_family",
                py_entry["winner_route_family"],
                _strict_opt_str(
                    rust_entry.get("winner_route_family"), f"{e_label}.winner_route_family"
                ),
                False,
            ),
            (
                "winner_route_id",
                py_entry["winner_route_id"],
                _strict_opt_str(rust_entry.get("winner_route_id"), f"{e_label}.winner_route_id"),
                False,
            ),
            (
                "winner_venue",
                py_entry["winner_venue"],
                _strict_opt_str(rust_entry.get("winner_venue"), f"{e_label}.winner_venue"),
                False,
            ),
            (
                "winner_expected_net_profit_wei",
                py_entry["winner_expected_net_profit_wei"],
                _strict_opt_int(
                    rust_entry.get("winner_expected_net_profit_wei"),
                    f"{e_label}.winner_expected_net_profit_wei",
                ),
                True,
            ),
            (
                "winner_max_bid_capacity_wei",
                py_entry["winner_max_bid_capacity_wei"],
                _strict_opt_nonneg_int(
                    rust_entry.get("winner_max_bid_capacity_wei"),
                    f"{e_label}.winner_max_bid_capacity_wei",
                ),
                True,
            ),
            (
                "winner_policy_max_bribe_wei",
                py_entry["winner_policy_max_bribe_wei"],
                _strict_opt_nonneg_int(
                    rust_entry.get("winner_policy_max_bribe_wei"),
                    f"{e_label}.winner_policy_max_bribe_wei",
                ),
                True,
            ),
            (
                "winner_estimated_gas",
                py_entry["winner_estimated_gas"],
                _strict_opt_nonneg_int(
                    rust_entry.get("winner_estimated_gas"), f"{e_label}.winner_estimated_gas"
                ),
                False,
            ),
            (
                "direct_best_eth_in_wei",
                py_entry["direct_best_eth_in_wei"],
                _strict_opt_nonneg_int(
                    rust_entry.get("direct_best_eth_in_wei"), f"{e_label}.direct_best_eth_in_wei"
                ),
                True,
            ),
            (
                "two_hop_eth_in_wei",
                py_entry["two_hop_eth_in_wei"],
                _strict_opt_nonneg_int(
                    rust_entry.get("two_hop_eth_in_wei"), f"{e_label}.two_hop_eth_in_wei"
                ),
                True,
            ),
            (
                "eth_redeemed_wei",
                py_entry["eth_redeemed_wei"],
                _strict_verdict_int(
                    rust_entry.get("eth_redeemed_wei"), f"{e_label}.eth_redeemed_wei"
                ),
                True,
            ),
        ]
        if check_capacity_resp_parity or "capacity_eligible" in rust_entry:
            entry_comparisons_list.append(
                (
                    "capacity_eligible",
                    py_entry["capacity_eligible"],
                    _strict_verdict_bool(
                        rust_entry.get("capacity_eligible"), f"{e_label}.capacity_eligible"
                    ),
                    False,
                )
            )
        for field_name, py_v, rust_v, is_wei in entry_comparisons_list:
            _record_arbiter_diff(
                e_fields, e_py_map, e_rust_map, field_name, py_v, rust_v, is_wei=is_wei
            )
        if not e_fields:
            sizes_exact_matched += 1
        else:
            mismatches.append(
                {
                    "stage": "size_entry",
                    "target": str(py_entry["size_reth_wei"]),
                    "fields": e_fields,
                    "python": e_py_map,
                    "rust": e_rust_map,
                }
            )

    opt_fields: list[str] = []
    opt_py_map: dict[str, str | bool | int | None] = {}
    opt_rust_map: dict[str, str | bool | int | None] = {}
    optimal_comparisons_list: list[tuple[str, object, object, bool]] = [
        (
            "has_optimal",
            py_ref["has_optimal"],
            _strict_verdict_bool(rust_resp.get("has_optimal"), "rust_size_sweep_resp.has_optimal"),
            False,
        ),
        (
            "eligible_sizes_count",
            py_ref["eligible_sizes_count"],
            _strict_verdict_int(
                rust_resp.get("eligible_sizes_count"), "rust_size_sweep_resp.eligible_sizes_count"
            ),
            False,
        ),
        (
            "best_size_reth_wei",
            py_ref["best_size_reth_wei"],
            _strict_opt_nonneg_int(
                rust_resp.get("best_size_reth_wei"), "rust_size_sweep_resp.best_size_reth_wei"
            ),
            True,
        ),
        (
            "best_decision_sha256",
            py_ref["best_decision_sha256"],
            _strict_opt_sha256(
                rust_resp.get("best_decision_sha256"), "rust_size_sweep_resp.best_decision_sha256"
            ),
            False,
        ),
        (
            "best_route_family",
            py_ref["best_route_family"],
            _strict_opt_str(
                rust_resp.get("best_route_family"), "rust_size_sweep_resp.best_route_family"
            ),
            False,
        ),
        (
            "best_route_id",
            py_ref["best_route_id"],
            _strict_opt_str(rust_resp.get("best_route_id"), "rust_size_sweep_resp.best_route_id"),
            False,
        ),
        (
            "best_expected_net_profit_wei",
            py_ref["best_expected_net_profit_wei"],
            _strict_opt_int(
                rust_resp.get("best_expected_net_profit_wei"),
                "rust_size_sweep_resp.best_expected_net_profit_wei",
            ),
            True,
        ),
        (
            "best_policy_max_bribe_wei",
            py_ref["best_policy_max_bribe_wei"],
            _strict_opt_nonneg_int(
                rust_resp.get("best_policy_max_bribe_wei"),
                "rust_size_sweep_resp.best_policy_max_bribe_wei",
            ),
            True,
        ),
    ]
    if check_capacity_resp_parity:
        optimal_comparisons_list.extend(
            (
                (
                    "capacity_bounded",
                    py_ref["capacity_bounded"],
                    _strict_verdict_bool(
                        rust_resp.get("capacity_bounded"), "rust_size_sweep_resp.capacity_bounded"
                    ),
                    False,
                ),
                (
                    "max_collateral_eth_wei",
                    py_ref["max_collateral_eth_wei"],
                    _strict_opt_nonneg_int(
                        rust_resp.get("max_collateral_eth_wei"),
                        "rust_size_sweep_resp.max_collateral_eth_wei",
                    ),
                    True,
                ),
                (
                    "max_burnable_reth_wei",
                    py_ref["max_burnable_reth_wei"],
                    _strict_opt_nonneg_int(
                        rust_resp.get("max_burnable_reth_wei"),
                        "rust_size_sweep_resp.max_burnable_reth_wei",
                    ),
                    True,
                ),
                (
                    "sizes_filtered_by_capacity",
                    py_ref["sizes_filtered_by_capacity"],
                    _strict_verdict_int(
                        rust_resp.get("sizes_filtered_by_capacity"),
                        "rust_size_sweep_resp.sizes_filtered_by_capacity",
                    ),
                    False,
                ),
                (
                    "unbounded_best_size_reth_wei",
                    py_ref["unbounded_best_size_reth_wei"],
                    _strict_opt_nonneg_int(
                        rust_resp.get("unbounded_best_size_reth_wei"),
                        "rust_size_sweep_resp.unbounded_best_size_reth_wei",
                    ),
                    True,
                ),
                (
                    "unbounded_best_expected_net_profit_wei",
                    py_ref["unbounded_best_expected_net_profit_wei"],
                    _strict_opt_int(
                        rust_resp.get("unbounded_best_expected_net_profit_wei"),
                        "rust_size_sweep_resp.unbounded_best_expected_net_profit_wei",
                    ),
                    True,
                ),
                (
                    "unbounded_would_exceed_capacity",
                    py_ref["unbounded_would_exceed_capacity"],
                    _strict_verdict_bool(
                        rust_resp.get("unbounded_would_exceed_capacity"),
                        "rust_size_sweep_resp.unbounded_would_exceed_capacity",
                    ),
                    False,
                ),
            )
        )
    for field_name, py_v, rust_v, is_wei in optimal_comparisons_list:
        _record_arbiter_diff(
            opt_fields, opt_py_map, opt_rust_map, field_name, py_v, rust_v, is_wei=is_wei
        )
    optimal_matched = len(opt_fields) == 0
    if opt_fields:
        mismatches.append(
            {
                "stage": "optimal",
                "target": "optimal",
                "fields": opt_fields,
                "python": opt_py_map,
                "rust": opt_rust_map,
            }
        )

    mismatches_count = len(mismatches)
    all_exact_matched = (
        sizes_compared > 0
        and sizes_exact_matched == sizes_compared
        and optimal_matched
        and mismatches_count == 0
    )
    record: dict[str, Any] = {
        "mode": "shadow",
        "schema": RUST_SIZE_SWEEP_SCHEMA,
        "all_exact_matched": all_exact_matched,
        "lifecycle_calibrated": pool_lifecycle_adjustments is not None,
        "sweep_sizes_reth_wei": [str(s) for s in sweep_sizes_wei],
        "sizes_compared": sizes_compared,
        "sizes_exact_matched": sizes_exact_matched,
        "optimal_matched": optimal_matched,
        "eip4895_predicted_size_injected": eip4895_injected,
        "eip4895_predicted_size_wei": (
            None if injected_eip4895_wei is None else str(injected_eip4895_wei)
        ),
        "has_optimal": py_ref["has_optimal"],
        "eligible_sizes_count": py_ref["eligible_sizes_count"],
        "best_size_reth_wei": (
            None if py_ref["best_size_reth_wei"] is None else str(py_ref["best_size_reth_wei"])
        ),
        "best_decision_sha256": py_ref["best_decision_sha256"],
        "best_route_family": py_ref["best_route_family"],
        "best_route_id": py_ref["best_route_id"],
        "best_expected_net_profit_wei": py_ref["best_expected_net_profit_wei"],
        "best_policy_max_bribe_wei": py_ref["best_policy_max_bribe_wei"],
        "fixed_probe_size_reth_wei": str(probe_size_reth_wei),
        "fixed_probe_expected_net_profit_wei": py_ref["fixed_probe_expected_net_profit_wei"],
        "optimal_beats_fixed_probe": py_ref["optimal_beats_fixed_probe"],
        "optimal_net_gain_over_fixed_wei": py_ref["optimal_net_gain_over_fixed_wei"],
        "mismatches_count": mismatches_count,
        "python_us": python_us,
        "rust_us": rust_us,
        "mismatches": mismatches,
        **authority_flags(),
    }
    if checked_capacity_mode != DEFAULT_SIZE_SWEEP_CAPACITY_MODE:
        if effective_collateral_eth_wei is None or max_burnable_reth_wei is None:
            raise ValueError("bounded capacity telemetry missing effective collateral")
        capacity_exhausted = (not py_ref["has_optimal"]) and bool(
            py_ref["unbounded_would_exceed_capacity"]
        )
        record["capacity_mode"] = checked_capacity_mode
        record["effective_collateral_eth_wei"] = str(effective_collateral_eth_wei)
        record["max_burnable_reth_wei"] = str(max_burnable_reth_wei)
        record["capacity_cap_size_injected"] = capacity_cap_size_injected
        record["capacity_cap_size_reth_wei"] = (
            None if capacity_cap_size_reth_wei is None else str(capacity_cap_size_reth_wei)
        )
        record["sizes_filtered_by_capacity"] = int(py_ref["sizes_filtered_by_capacity"])
        record["capacity_exhausted"] = capacity_exhausted
        record["unbounded_would_exceed_capacity"] = bool(py_ref["unbounded_would_exceed_capacity"])
        record["unbounded_best_size_reth_wei"] = (
            None
            if py_ref["unbounded_best_size_reth_wei"] is None
            else str(py_ref["unbounded_best_size_reth_wei"])
        )
        record["unbounded_best_expected_net_profit_wei"] = py_ref[
            "unbounded_best_expected_net_profit_wei"
        ]
    return record


def summarize_rust_size_sweep_shadow(
    parities: Sequence[Mapping[str, Any]],
    *,
    capacity_mode: str | None = None,
) -> dict[str, Any]:
    """Aggregate per-block single-FFI multi-size Rust sweep shadow telemetry with zero floats."""
    effective_capacity_mode: str
    if capacity_mode is not None:
        effective_capacity_mode = validate_size_sweep_capacity_mode(capacity_mode)
    elif parities and "capacity_mode" in parities[0]:
        effective_capacity_mode = validate_size_sweep_capacity_mode(parities[0]["capacity_mode"])
    else:
        effective_capacity_mode = DEFAULT_SIZE_SWEEP_CAPACITY_MODE

    blocks_compared = len(parities)
    blocks_all_exact = sum(1 for item in parities if item["all_exact_matched"] is True)
    blocks_mismatched = blocks_compared - blocks_all_exact
    total_sizes_compared = sum(int(item["sizes_compared"]) for item in parities)
    total_mismatches = sum(int(item["mismatches_count"]) for item in parities)
    optimal_route_win_counts = empty_win_counts()
    optimal_size_beats_fixed_probe_blocks = 0
    eip4895_predicted_sizes_injected = 0
    blocks_capacity_exhausted = 0
    blocks_unbounded_would_revert = 0
    capacity_cap_sizes_injected = 0
    total_sizes_filtered_by_capacity = 0
    for item in parities:
        fam = item["best_route_family"]
        if fam is None:
            optimal_route_win_counts["none"] += 1
        else:
            optimal_route_win_counts[str(fam)] += 1
        if item["optimal_beats_fixed_probe"] is True:
            optimal_size_beats_fixed_probe_blocks += 1
        if item["eip4895_predicted_size_injected"] is True:
            eip4895_predicted_sizes_injected += 1
        if effective_capacity_mode != DEFAULT_SIZE_SWEEP_CAPACITY_MODE:
            if item.get("capacity_mode") != effective_capacity_mode:
                raise ValueError(
                    "per-block rust_size_sweep_shadow capacity_mode disagrees with summary mode"
                )
            if item["capacity_exhausted"] is True:
                blocks_capacity_exhausted += 1
            if item["unbounded_would_exceed_capacity"] is True:
                blocks_unbounded_would_revert += 1
            if item["capacity_cap_size_injected"] is True:
                capacity_cap_sizes_injected += 1
            total_sizes_filtered_by_capacity += int(item["sizes_filtered_by_capacity"])
        elif "capacity_mode" in item:
            raise ValueError(
                "per-block rust_size_sweep_shadow carries capacity_mode in unbounded summary"
            )
    py_latencies = [int(item["python_us"]) for item in parities]
    rust_latencies = [int(item["rust_us"]) for item in parities]
    total_python_us = sum(py_latencies)
    total_rust_us = sum(rust_latencies)
    speedup_ratio: dict[str, int] | None = None
    if total_rust_us > 0:
        ratio = Fraction(total_python_us, total_rust_us)
        speedup_ratio = {"numerator": ratio.numerator, "denominator": ratio.denominator}
    summary: dict[str, Any] = {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_all_exact": blocks_all_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_sizes_compared": total_sizes_compared,
        "total_mismatches": total_mismatches,
        "all_exact_matched": (
            blocks_compared > 0
            and blocks_mismatched == 0
            and total_mismatches == 0
            and all(item["all_exact_matched"] is True for item in parities)
        ),
        "optimal_route_win_counts": optimal_route_win_counts,
        "optimal_size_beats_fixed_probe_blocks": optimal_size_beats_fixed_probe_blocks,
        "eip4895_predicted_sizes_injected": eip4895_predicted_sizes_injected,
        "median_rust_us": _floor_median_int(rust_latencies),
        "median_python_us": _floor_median_int(py_latencies),
        "total_rust_us": total_rust_us,
        "total_python_us": total_python_us,
        "speedup_ratio": speedup_ratio,
        **authority_flags(),
    }
    if effective_capacity_mode != DEFAULT_SIZE_SWEEP_CAPACITY_MODE:
        summary["capacity_mode"] = effective_capacity_mode
        summary["blocks_capacity_exhausted"] = blocks_capacity_exhausted
        summary["blocks_unbounded_would_revert"] = blocks_unbounded_would_revert
        summary["capacity_cap_sizes_injected"] = capacity_cap_sizes_injected
        summary["total_sizes_filtered_by_capacity"] = total_sizes_filtered_by_capacity
    return summary


# ---------------------------------------------------------------------------
# Ledger-backed, pre-I/O budgeted JSON-RPC lane with raw byte retention
# ---------------------------------------------------------------------------


class _JointShadowRpc:
    """Budget-reserved, read-only JSON-RPC lane with raw byte retention (zero retries)."""

    def __init__(
        self,
        root: Path,
        url: str,
        policy: BudgetPolicy,
        http_post: HttpPost,
        clock: Callable[[], int],
        sleep_ms: Callable[[int], None],
        *,
        allowed_methods: frozenset[str] = BASE_ALLOWED_METHODS,
    ) -> None:
        self.root = root
        self.url = url
        self.policies = (policy,)
        self.http_post = http_post
        self.clock = clock
        self.sleep_ms = sleep_ms
        self.allowed_methods = allowed_methods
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
        if method not in self.allowed_methods or _METHOD_SAFE_RE.fullmatch(method) is None:
            raise JointShadowFault(stage, "MethodNotAllowed", method)

        def check_stop() -> None:
            if self.stop_requested():
                raise JointShadowFault(stage, "StopRequested", "stopped before RPC request")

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
            raise JointShadowFault(stage, "BudgetRefused", str(exc)) from exc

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
            raise JointShadowFault(stage, "StopRequested", "stopped after reservation, no I/O")
        if transport_error is not None:
            raise JointShadowFault(stage, "TransportError", type(transport_error).__name__)
        if status == 429:
            raise JointShadowFault(stage, "RateLimited", "HTTP 429")
        if status != 200:
            raise JointShadowFault(stage, "HttpStatus", f"HTTP {status}")
        return self._decode(stage, raw, call_id)

    def _decode(self, stage: str, raw: bytes, call_id: int) -> object:
        try:
            envelope = strict_json_loads(raw)
        except MalformedResponse as exc:
            raise JointShadowFault(stage, "MalformedResponse", str(exc)) from exc
        if not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0":
            raise JointShadowFault(stage, "MalformedResponse", "not a JSON-RPC 2.0 object")
        if type(envelope.get("id")) is not int or envelope["id"] != call_id:
            raise JointShadowFault(stage, "MalformedResponse", "JSON-RPC id mismatch")
        if "error" in envelope:
            error = envelope["error"]
            code = error.get("code") if isinstance(error, dict) else None
            raise JointShadowFault(stage, "JsonRpcError", f"code {code!r}")
        if "result" not in envelope:
            raise JointShadowFault(stage, "MalformedResponse", "missing result")
        return envelope["result"]


# ---------------------------------------------------------------------------
# Main Same-Block Joint Live Shadow Runner
# ---------------------------------------------------------------------------


def run_joint_arbiter_shadow(
    out_dir: Path,
    *,
    rpc_url: str = DEFAULT_RPC_URL,
    max_blocks: int = DEFAULT_MAX_BLOCKS,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    poll_interval_s: int | str = DEFAULT_POLL_INTERVAL_S,
    min_interval_ms: int = DEFAULT_MIN_INTERVAL_MS,
    confirmations: int = DEFAULT_CONFIRMATIONS,
    probe_size_reth_wei: int = DEFAULT_PROBE_SIZE_RETH_WEI,
    inventory_reth_wei: int = DEFAULT_INVENTORY_RETH_WEI,
    inventory_refill_cost_bps: int = DEFAULT_INVENTORY_REFILL_COST_BPS,
    haircut_bps: str | Sequence[int] = DEFAULT_HAIRCUT_BPS,
    rust_direct_mode: str = "off",
    rust_two_hop_mode: str = "off",
    rust_arbiter_mode: str = "off",
    rust_joint_block_mode: str = "off",
    rust_joint_verdict_mode: str = "off",
    rust_size_sweep_mode: str = "off",
    sweep_sizes_reth: str | Sequence[int] = DEFAULT_SWEEP_SIZES_RETH,
    size_sweep_capacity_mode: str = DEFAULT_SIZE_SWEEP_CAPACITY_MODE,
    stress_base_fees_gwei: str = DEFAULT_STRESS_BASE_FEES_GWEI,
    min_net_profit_wei: int = DEFAULT_MIN_NET_PROFIT_WEI,
    max_bribe_share_bps: int = DEFAULT_MAX_BRIBE_SHARE_BPS,
    lifecycle_model_json: Path | None = None,
    fast_inclusion_lag_blocks: int = DEFAULT_FAST_INCLUSION_LAG_BLOCKS,
    slow_inclusion_lag_blocks: int = DEFAULT_SLOW_INCLUSION_LAG_BLOCKS,
    capture_burn_receipts: bool = False,
    rust_bridge: AnyRustShadowBridge | None = None,
    rust_direct_bridge: ClDepthBridge | None = None,
    rust_arbiter_bridge: RethArbiterBridge | None = None,
    rust_joint_block_bridge: RethJointBlockBridge | None = None,
    rust_joint_verdict_bridge: RethJointBlockVerdictBridge | None = None,
    rust_size_sweep_bridge: RethJointBlockSizeSweepBridge | None = None,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Run bounded read-only same-block joint Direct + wstETH 2-hop arbiter shadow capture."""
    validate_rpc_url(rpc_url)
    checked_confirmations = validate_confirmations(confirmations)
    if type(capture_burn_receipts) is not bool:
        raise TypeError("capture_burn_receipts must be a strict bool")
    checked_fast_lag = validate_inclusion_lag_blocks(
        fast_inclusion_lag_blocks, "fast_inclusion_lag_blocks"
    )
    checked_slow_lag = validate_inclusion_lag_blocks(
        slow_inclusion_lag_blocks, "slow_inclusion_lag_blocks"
    )
    if type(max_blocks) is not int or not 2 <= max_blocks <= 10_000:
        raise ValueError("max_blocks must be a strict int in 2..10000")
    if type(max_requests) is not int or not 10 <= max_requests <= 1_000_000:
        raise ValueError("max_requests must be a strict int in 10..1000000")
    poll_interval_ms = parse_poll_interval_ms(poll_interval_s)
    if type(min_interval_ms) is not int or not 0 <= min_interval_ms <= 60_000:
        raise ValueError("min_interval_ms must be a strict int in 0..60000")
    if type(probe_size_reth_wei) is not int or not 0 < probe_size_reth_wei < INT128_BOUND:
        raise ValueError("probe_size_reth_wei must be a positive int below 2**127")
    if type(inventory_reth_wei) is not int or inventory_reth_wei < 0:
        raise ValueError("inventory_reth_wei must be a non-negative strict int")
    if (
        type(inventory_refill_cost_bps) is not int
        or not 0 <= inventory_refill_cost_bps <= BPS_DENOM
    ):
        raise ValueError(f"inventory_refill_cost_bps must be a strict int in 0..{BPS_DENOM}")
    if type(min_net_profit_wei) is not int or min_net_profit_wei < 0:
        raise ValueError("min_net_profit_wei must be a non-negative strict int")
    if type(max_bribe_share_bps) is not int or not 0 <= max_bribe_share_bps <= BPS_DENOM:
        raise ValueError(f"max_bribe_share_bps must be a strict int in 0..{BPS_DENOM}")
    if type(rust_direct_mode) is not str or rust_direct_mode not in RUST_DIRECT_MODES:
        raise ValueError("rust_direct_mode must be 'off' or 'shadow'")
    if type(rust_two_hop_mode) is not str or rust_two_hop_mode not in RUST_TWO_HOP_MODES:
        raise ValueError("rust_two_hop_mode must be 'off' or 'shadow'")
    if type(rust_arbiter_mode) is not str or rust_arbiter_mode not in RUST_ARBITER_MODES:
        raise ValueError("rust_arbiter_mode must be 'off' or 'shadow'")
    if (
        type(rust_joint_block_mode) is not str
        or rust_joint_block_mode not in RUST_JOINT_BLOCK_MODES
    ):
        raise ValueError("rust_joint_block_mode must be 'off' or 'shadow'")
    if (
        type(rust_joint_verdict_mode) is not str
        or rust_joint_verdict_mode not in RUST_JOINT_VERDICT_MODES
    ):
        raise ValueError("rust_joint_verdict_mode must be 'off' or 'shadow'")
    if type(rust_size_sweep_mode) is not str or rust_size_sweep_mode not in RUST_SIZE_SWEEP_MODES:
        raise ValueError("rust_size_sweep_mode must be 'off' or 'shadow'")
    checked_capacity_mode = validate_size_sweep_capacity_mode(size_sweep_capacity_mode)
    if (
        rust_size_sweep_mode != "shadow"
        and checked_capacity_mode != DEFAULT_SIZE_SWEEP_CAPACITY_MODE
    ):
        raise ValueError(
            "size_sweep_capacity_mode other than 'unbounded' requires rust_size_sweep_mode='shadow'"
        )

    if isinstance(sweep_sizes_reth, str):
        configured_sweep_sizes_wei = parse_sweep_sizes_reth(sweep_sizes_reth)
    else:
        configured_sweep_sizes_wei = validate_sweep_sizes_reth_wei(sweep_sizes_reth)

    if isinstance(haircut_bps, str):
        haircut_candidates = parse_haircut_bps_candidates(haircut_bps)
    else:
        haircut_candidates = validate_haircut_bps_candidates(haircut_bps)
    stress_base_fees = parse_stress_base_fees_gwei(stress_base_fees_gwei)

    lifecycle_model: dict[str, Any] | None = None
    lifecycle_model_sha256: str | None = None
    if lifecycle_model_json is not None:
        lifecycle_model = load_and_verify_lifecycle_model(
            lifecycle_model_json,
            fast_lag_blocks=checked_fast_lag,
            slow_lag_blocks=checked_slow_lag,
        )
        lifecycle_model_sha256 = str(lifecycle_model["model_sha256"])

    plan = build_joint_arbiter_plan(
        probe_size_reth_wei=probe_size_reth_wei,
        inventory_reth_wei=inventory_reth_wei,
        inventory_refill_cost_bps=inventory_refill_cost_bps,
        haircut_bps_candidates=haircut_candidates,
        stress_base_fees=stress_base_fees,
        confirmations=checked_confirmations,
        max_ticks_per_pool=DEFAULT_MAX_TICKS_PER_POOL,
        min_net_profit_wei=min_net_profit_wei,
        max_bribe_share_bps=max_bribe_share_bps,
        rust_direct_mode=rust_direct_mode,
        rust_two_hop_mode=rust_two_hop_mode,
        rust_arbiter_mode=rust_arbiter_mode,
        rust_joint_block_mode=rust_joint_block_mode,
        rust_joint_verdict_mode=rust_joint_verdict_mode,
        rust_size_sweep_mode=rust_size_sweep_mode,
        sweep_sizes_reth_wei=(
            configured_sweep_sizes_wei if rust_size_sweep_mode == "shadow" else None
        ),
        size_sweep_capacity_mode=checked_capacity_mode,
        lifecycle_model_sha256=lifecycle_model_sha256,
        fast_inclusion_lag_blocks=checked_fast_lag,
        slow_inclusion_lag_blocks=checked_slow_lag,
        capture_burn_receipts=capture_burn_receipts,
    )
    wsteth_two_hop_plan = plan["wsteth_two_hop_plan"]
    shared_default_bridge: FastpathBridge | None = None

    def _get_default_bridge() -> FastpathBridge:
        nonlocal shared_default_bridge
        if shared_default_bridge is None:
            shared_default_bridge = _load_default_fastpath_bridge()
        return shared_default_bridge

    active_rust_direct_bridge: ClDepthBridge | None = (
        _resolve_rust_direct_bridge(
            rust_direct_bridge,
            rust_bridge,
            default_factory=_get_default_bridge,
        )
        if rust_direct_mode == "shadow"
        else None
    )
    active_rust_bridge: WstethTwoHopBridge | None = (
        _resolve_rust_wsteth_bridge(
            rust_bridge,
            default_factory=_get_default_bridge,
        )
        if rust_two_hop_mode == "shadow"
        else None
    )
    active_rust_arbiter_bridge: RethArbiterBridge | None = (
        _resolve_rust_arbiter_bridge(
            rust_arbiter_bridge,
            active_rust_bridge if active_rust_bridge is not None else rust_bridge,
            default_factory=_get_default_bridge,
        )
        if rust_arbiter_mode == "shadow"
        else None
    )
    active_rust_joint_block_bridge: RethJointBlockBridge | None = (
        _resolve_rust_joint_block_bridge(
            rust_joint_block_bridge,
            rust_bridge,
            default_factory=_get_default_bridge,
        )
        if rust_joint_block_mode == "shadow"
        else None
    )
    active_rust_joint_verdict_bridge: RethJointBlockVerdictBridge | None = (
        resolve_rust_joint_verdict_bridge(
            rust_joint_verdict_bridge,
            rust_bridge,
            default_factory=_get_default_bridge,
        )
        if rust_joint_verdict_mode == "shadow"
        else None
    )
    active_rust_size_sweep_bridge: RethJointBlockSizeSweepBridge | None = (
        resolve_rust_size_sweep_bridge(
            rust_size_sweep_bridge,
            rust_bridge,
            default_factory=_get_default_bridge,
        )
        if rust_size_sweep_mode == "shadow"
        else None
    )
    budget_policy = BudgetPolicy(SOURCE_ALIAS, max_requests, min_interval_ms)

    reject_symlink_ancestors(out_dir, "--out")
    if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
        raise FileExistsError(f"output directory must be new or empty: {out_dir}")

    # Pre-commit plan.json BEFORE creating the RPC ledger or performing any RPC!
    out_dir.mkdir(parents=True, exist_ok=True)
    write_json_exclusive(out_dir / PLAN_NAME, plan)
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
    block_contexts: list[BlockArbitrationContext] = []
    block_ledger_events: list[dict[str, Any]] = []
    rust_direct_parities: list[dict[str, Any]] = []
    rust_shadow_parities: list[dict[str, Any]] = []
    rust_arbiter_parities: list[dict[str, Any]] = []
    rust_joint_block_parities: list[dict[str, Any]] = []
    rust_joint_verdict_parities: list[dict[str, Any]] = []
    rust_size_sweep_parities: list[dict[str, Any]] = []
    route_win_counts = empty_win_counts()
    calibrated_route_win_counts = empty_win_counts()
    lifecycle_flip_counts = empty_lifecycle_flip_counts()
    lifecycle_uncalibrated_occurrences: Counter[str] = Counter()
    burn_route_class_counts = empty_burn_route_class_counts()
    total_burn_logs = 0
    total_burn_receipts = 0
    observed_max_bid_caps: list[int] = []
    observed_policy_bribes: list[int] = []
    direct_vs_two_hop_comparable_blocks = 0
    minipool_parent_blocks_observed = 0
    total_verified_minipools = 0
    total_withdrawals_checked = 0
    fast_first_ledger = AntiSelfBidLedger()
    slow_first_ledger = AntiSelfBidLedger()
    fault: dict[str, str] | None = None
    stop_reason = "in_progress"

    report_config: dict[str, Any] = {
        "max_blocks": max_blocks,
        "max_requests": max_requests,
        "min_interval_ms": min_interval_ms,
        "poll_interval_ms": poll_interval_ms,
        "confirmations": checked_confirmations,
        "probe_size_reth_wei": str(probe_size_reth_wei),
        "inventory_reth_wei": str(inventory_reth_wei),
        "inventory_refill_cost_bps": inventory_refill_cost_bps,
        "haircut_bps_candidates": list(haircut_candidates),
        "stress_base_fees": [
            {"base_fee_gwei": label, "base_fee_wei": wei} for label, wei in stress_base_fees
        ],
        "min_net_profit_wei": min_net_profit_wei,
        "max_bribe_share_bps": max_bribe_share_bps,
        "max_ticks_per_pool": DEFAULT_MAX_TICKS_PER_POOL,
        "rust_two_hop_mode": rust_two_hop_mode,
        "plan": plan,
        "multicall3": MULTICALL3,
        "reth": RETH_TOKEN,
        "wsteth": WSTETH_TOKEN,
        "ekubo_core": EKUBO_CORE,
        "ekubo_eth_reth_pool_id": EKUBO_ETH_RETH_POOL_ID,
        "ekubo_eth_wsteth_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
        "univ4_pool_manager": UNIV4_POOL_MANAGER,
        "univ4_state_view": UNIV4_STATE_VIEW,
        "direct_pool_ids": list(CANONICAL_DIRECT_POOL_IDS),
        "univ4_wsteth_reth_pool_ids": list(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS),
        "rocket_minipool_manager": ROCKET_MINIPOOL_MANAGER,
    }
    if lifecycle_model is not None and lifecycle_model_sha256 is not None:
        report_config["lifecycle_model_sha256"] = lifecycle_model_sha256
        report_config["fast_inclusion_lag_blocks"] = checked_fast_lag
        report_config["slow_inclusion_lag_blocks"] = checked_slow_lag
        report_config["lifecycle_revert_share_of_miss_bps"] = DEFAULT_REVERT_SHARE_OF_MISS_BPS
        report_config["lifecycle_model"] = lifecycle_model
    if capture_burn_receipts:
        report_config["capture_burn_receipts"] = True
        report_config["tokens_burned_topic0"] = TOKENS_BURNED_TOPIC0
    if rust_direct_mode == "shadow":
        report_config["rust_direct_mode"] = "shadow"
    if rust_arbiter_mode == "shadow":
        report_config["rust_arbiter_mode"] = "shadow"
    if rust_joint_block_mode == "shadow":
        report_config["rust_joint_block_mode"] = "shadow"
    if rust_joint_verdict_mode == "shadow":
        report_config["rust_joint_verdict_mode"] = "shadow"
    if rust_size_sweep_mode == "shadow":
        report_config["rust_size_sweep_mode"] = "shadow"
        report_config["sweep_sizes_reth_wei"] = [str(s) for s in configured_sweep_sizes_wei]
        if checked_capacity_mode != DEFAULT_SIZE_SWEEP_CAPACITY_MODE:
            report_config["size_sweep_capacity_mode"] = checked_capacity_mode

    client: httpx.Client | None = None
    if http_post is None:
        client = httpx.Client(timeout=30, follow_redirects=False)
        poster = make_http_post(client)
    else:
        poster = http_post
    rpc = _JointShadowRpc(
        out_dir,
        rpc_url,
        budget_policy,
        poster,
        clock,
        effective_sleep_ms,
        allowed_methods=ALLOWED_METHODS if capture_burn_receipts else BASE_ALLOWED_METHODS,
    )

    last_header: dict[str, Any] | None = None
    last_head_number: int | None = None
    known_target_block: int | None = None
    seen_block_hashes: set[str] = set()
    seen_transactions: set[str] = set()

    try:
        chain_raw = rpc.call("chain_id", "eth_chainId", [])
        try:
            chain_id = parse_qty(chain_raw, "eth_chainId")
        except MalformedResponse as exc:
            raise JointShadowFault("chain_id", "MalformedResponse", str(exc)) from exc
        if chain_id != CHAIN_ID:
            raise JointShadowFault("chain_id", "ChainIdMismatch", f"chain {chain_id}")

        while len(block_records) < max_blocks:
            if rpc.stop_requested():
                stop_reason = "stop_file"
                break

            # Poll eth_blockNumber whenever we have no queued contiguous block <= target_block.
            need_poll = (
                last_header is None
                or known_target_block is None
                or last_header["block_number"] >= known_target_block
            )
            if need_poll:
                if rpc.remaining() < 1:
                    raise JointShadowFault("poll_head", "BudgetRefused", "budget exhausted")
                polls_made += 1
                head_raw = rpc.call("poll_head", "eth_blockNumber", [])
                try:
                    head_number = parse_qty(head_raw, "eth_blockNumber")
                except MalformedResponse as exc:
                    raise JointShadowFault("poll_head", "MalformedResponse", str(exc)) from exc
                if last_head_number is not None and head_number < last_head_number:
                    raise JointShadowFault(
                        "poll_head",
                        "StaleHead",
                        f"head regressed {head_number} < {last_head_number}",
                    )
                if head_number < checked_confirmations:
                    raise JointShadowFault(
                        "poll_head",
                        "HeadBelowConfirmations",
                        f"head {head_number} < confirmations {checked_confirmations}",
                    )
                last_head_number = head_number
                known_target_block = head_number - checked_confirmations

                if last_header is not None:
                    prev_num: int = last_header["block_number"]
                    if known_target_block < prev_num:
                        raise JointShadowFault(
                            "poll_head",
                            "StaleHead",
                            f"target block regressed {known_target_block} < {prev_num}",
                        )
                    if known_target_block == prev_num:
                        if poll_interval_ms > 0:
                            effective_sleep_ms(poll_interval_ms)
                        continue
                    if known_target_block - prev_num > MAX_CATCHUP_BLOCKS:
                        raise JointShadowFault(
                            "poll_head",
                            "BlockGap",
                            f"head jumped by {known_target_block - prev_num} blocks "
                            f"(> {MAX_CATCHUP_BLOCKS})",
                        )

            if known_target_block is None:
                raise JointShadowFault("poll_head", "InternalError", "missing target block")

            next_block = (
                known_target_block if last_header is None else last_header["block_number"] + 1
            )
            min_block_rpcs = 3 if capture_burn_receipts else 2
            if rpc.remaining() < min_block_rpcs:
                raise JointShadowFault(
                    f"block:{next_block}",
                    "BudgetRefused",
                    "insufficient budget for block header and Multicall3 state",
                )

            header_raw = rpc.call(
                f"block_header:{next_block}",
                "eth_getBlockByNumber",
                [hex(next_block), False],
            )
            header_evidence_id = rpc.count
            try:
                header = decode_block_header(header_raw)
            except (MalformedResponse, ValueError) as exc:
                raise JointShadowFault(
                    f"block_header:{next_block}", "MalformedResponse", str(exc)
                ) from exc

            block_number: int = header["block_number"]
            block_hash: str = header["block_hash"]
            parent_hash: str = header["parent_hash"]

            if block_number != next_block:
                raise JointShadowFault(
                    f"block_header:{next_block}",
                    "BlockNumberMismatch",
                    f"requested block {next_block}, received {block_number}",
                )

            if last_header is not None:
                if block_number != last_header["block_number"] + 1:
                    raise JointShadowFault(
                        f"block_header:{next_block}",
                        "BlockGap",
                        f"non-contiguous block {last_header['block_number']} -> {block_number}",
                    )
                if parent_hash != last_header["block_hash"]:
                    raise JointShadowFault(
                        f"block_header:{next_block}",
                        "ReorgDetected",
                        f"block {block_number} parentHash != previous block hash",
                    )
                if header["timestamp"] <= last_header["timestamp"]:
                    raise JointShadowFault(
                        f"block_header:{next_block}",
                        "StaleHead",
                        f"non-increasing timestamp at block {block_number}",
                    )
            else:
                seen_block_hashes.add(parent_hash)

            txs: tuple[str, ...] = header["transactions"]
            if block_hash in seen_block_hashes or not seen_transactions.isdisjoint(txs):
                raise JointShadowFault(
                    f"block_header:{next_block}",
                    "ReorgDetected",
                    "repeated block hash or transaction hash",
                )
            seen_block_hashes.add(block_hash)
            seen_transactions.update(txs)
            last_header = header

            withdrawals_wei: tuple[tuple[str, int], ...] = header["withdrawals_wei"]
            subcalls = build_joint_block_subcalls(withdrawals_wei)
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
                state = parse_joint_multicall_state(block_number, decoded_subcalls, withdrawals_wei)
                direct_pools = state["direct_pools"]
                wsteth_ekubo = state["wsteth_ekubo_state"]
                wsteth_v4 = state["wsteth_v4_states"]
                exchange_rate_wad: int = state["exchange_rate_wad"]
                collateral_wei: int = state["reth_total_collateral_wei"]
                minipool_decoded: dict[str, Any] = state["minipool_decoded"]

                t_py_direct_start = time.perf_counter_ns()
                direct_quotes = quote_direct_pools_single_tick(direct_pools, probe_size_reth_wei)
                python_direct_us = max(0, (time.perf_counter_ns() - t_py_direct_start) // 1_000)

                rust_direct_parity: dict[str, Any] | None = None
                if active_rust_direct_bridge is not None:
                    rust_direct_parity = evaluate_rust_direct_shadow_parity(
                        active_rust_direct_bridge,
                        direct_pools=direct_pools,
                        direct_quotes=direct_quotes,
                        probe_size_reth_wei=probe_size_reth_wei,
                        exchange_rate_wad=exchange_rate_wad,
                        python_direct_us=python_direct_us,
                    )

                t_py_start = time.perf_counter_ns()
                wsteth_ladder = build_wsteth_two_hop_ladder(
                    wsteth_ekubo,
                    wsteth_v4,
                    wsteth_two_hop_plan,
                    exchange_rate_wad=exchange_rate_wad,
                    gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
                    base_fee_wei=header["base_fee_wei"],
                )
                python_quote_us = max(0, (time.perf_counter_ns() - t_py_start) // 1_000)

                rust_shadow_parity: dict[str, Any] | None = None
                if active_rust_bridge is not None:
                    rust_shadow_parity = evaluate_rust_wsteth_shadow_parity(
                        active_rust_bridge,
                        ladder=wsteth_ladder,
                        ekubo_state=wsteth_ekubo,
                        v4_states=wsteth_v4,
                        exchange_rate_wad=exchange_rate_wad,
                        base_fee_wei=header["base_fee_wei"],
                        our_executor_gas=DEFAULT_WSTETH_TWO_HOP_GAS,
                        competitor_gas=DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
                        max_ticks_per_pool=DEFAULT_MAX_TICKS_PER_POOL,
                        python_quote_us=python_quote_us,
                    )

                raw_pred = predict_parent_block_burn_quantities(
                    parent_collateral_wei=collateral_wei,
                    parent_exchange_rate_wad=exchange_rate_wad,
                    minipool_user_shares_wei=[
                        m["user_share_wei"] for m in minipool_decoded["minipools"]
                    ],
                    haircut_bps_candidates=haircut_candidates,
                )
                minipool_prediction = {
                    **raw_pred,
                    "candidate_sizes_wei": list(raw_pred["candidate_sizes_wei"]),
                }

                candidates = build_block_route_candidates(
                    direct_quotes=direct_quotes,
                    wsteth_ladder=wsteth_ladder,
                    probe_size_reth_wei=probe_size_reth_wei,
                    inventory_reth_wei=inventory_reth_wei,
                    inventory_refill_cost_bps=inventory_refill_cost_bps,
                )
                epoch_id = f"block:{block_number}:probe:{probe_size_reth_wei}"
                t_py_arb_start = time.perf_counter_ns()
                decision = arbitrate_reth_burn_routes(
                    block_number=block_number,
                    block_hash=block_hash,
                    collateral_epoch_id=epoch_id,
                    reth_burn_wei=probe_size_reth_wei,
                    exchange_rate_wad=exchange_rate_wad,
                    base_fee_wei=header["base_fee_wei"],
                    candidates=candidates,
                    inventory_reth_wei=inventory_reth_wei,
                    min_net_profit_wei=min_net_profit_wei,
                    max_bribe_share_bps=max_bribe_share_bps,
                )
                block_pair_crossovers = compute_block_family_crossovers(candidates)
                stress_decisions = evaluate_block_stress_regimes(
                    block_number=block_number,
                    block_hash=block_hash,
                    probe_size_reth_wei=probe_size_reth_wei,
                    exchange_rate_wad=exchange_rate_wad,
                    candidates=candidates,
                    stress_base_fees=stress_base_fees,
                    inventory_reth_wei=inventory_reth_wei,
                    min_net_profit_wei=min_net_profit_wei,
                    max_bribe_share_bps=max_bribe_share_bps,
                )
                python_arbiter_us = max(0, (time.perf_counter_ns() - t_py_arb_start) // 1_000)

                rust_arbiter_parity: dict[str, Any] | None = None
                if active_rust_arbiter_bridge is not None:
                    rust_arbiter_parity = evaluate_rust_arbiter_shadow_parity(
                        active_rust_arbiter_bridge,
                        block_number=block_number,
                        block_hash=block_hash,
                        epoch_id=epoch_id,
                        probe_size_reth_wei=probe_size_reth_wei,
                        exchange_rate_wad=exchange_rate_wad,
                        base_fee_wei=header["base_fee_wei"],
                        candidates=candidates,
                        inventory_reth_wei=inventory_reth_wei,
                        min_net_profit_wei=min_net_profit_wei,
                        max_bribe_share_bps=max_bribe_share_bps,
                        decision=decision,
                        block_pair_crossovers=block_pair_crossovers,
                        stress_base_fees=stress_base_fees,
                        stress_decisions=stress_decisions,
                        python_arbiter_us=python_arbiter_us,
                    )

                ledger_event = evaluate_block_bidirectional_ledger(
                    fast_first_ledger=fast_first_ledger,
                    slow_first_ledger=slow_first_ledger,
                    block_number=block_number,
                    block_hash=block_hash,
                    epoch_id=epoch_id,
                    probe_size_reth_wei=probe_size_reth_wei,
                    exchange_rate_wad=exchange_rate_wad,
                    base_fee_wei=header["base_fee_wei"],
                    candidates=candidates,
                    unified_decision=decision,
                    inventory_reth_wei=inventory_reth_wei,
                    min_net_profit_wei=min_net_profit_wei,
                    max_bribe_share_bps=max_bribe_share_bps,
                )
                lifecycle_cal_candidates: tuple[RethBurnRouteCandidate, ...] | None = None
                lifecycle_cal_decision: RethBurnArbitrationDecision | None = None
                lifecycle_flip_kind: str | None = None
                lifecycle_uncalibrated_pools: list[str] = []
                if lifecycle_model is not None:
                    (
                        lifecycle_cal_candidates,
                        lifecycle_cal_decision,
                        lifecycle_flip_kind,
                        lifecycle_uncalibrated_pools,
                    ) = _evaluate_block_lifecycle_calibration_with_candidates(
                        block_number=block_number,
                        block_hash=block_hash,
                        epoch_id=epoch_id,
                        probe_size_reth_wei=probe_size_reth_wei,
                        exchange_rate_wad=exchange_rate_wad,
                        base_fee_wei=header["base_fee_wei"],
                        candidates=candidates,
                        raw_decision=decision,
                        lifecycle_model=lifecycle_model,
                        fast_lag_blocks=checked_fast_lag,
                        slow_lag_blocks=checked_slow_lag,
                        inventory_reth_wei=inventory_reth_wei,
                        min_net_profit_wei=min_net_profit_wei,
                        max_bribe_share_bps=max_bribe_share_bps,
                    )

                rust_joint_block_parity: dict[str, Any] | None = None
                rust_joint_verdict_shadow: dict[str, Any] | None = None
                rust_size_sweep_shadow: dict[str, Any] | None = None
                if (
                    active_rust_joint_block_bridge is not None
                    or active_rust_joint_verdict_bridge is not None
                ):
                    if lifecycle_cal_candidates is not None and lifecycle_cal_decision is not None:
                        jb_target_epoch_id = f"{epoch_id}:lifecycle"
                        jb_target_candidates: Sequence[RethBurnRouteCandidate] = (
                            lifecycle_cal_candidates
                        )
                        jb_target_decision = lifecycle_cal_decision
                        jb_lifecycle_adjustments: dict[str, dict[str, int]] | None = (
                            build_pool_lifecycle_adjustments(lifecycle_cal_candidates)
                        )
                    else:
                        jb_target_epoch_id = epoch_id
                        jb_target_candidates = candidates
                        jb_target_decision = decision
                        jb_lifecycle_adjustments = None
                    full_block_python_us = python_direct_us + python_quote_us + python_arbiter_us
                    if active_rust_joint_block_bridge is not None:
                        rust_joint_block_parity = evaluate_rust_joint_block_shadow_parity(
                            active_rust_joint_block_bridge,
                            block_number=block_number,
                            block_hash=block_hash,
                            target_epoch_id=jb_target_epoch_id,
                            probe_size_reth_wei=probe_size_reth_wei,
                            exchange_rate_wad=exchange_rate_wad,
                            base_fee_wei=header["base_fee_wei"],
                            inventory_reth_wei=inventory_reth_wei,
                            inventory_refill_cost_bps=inventory_refill_cost_bps,
                            min_net_profit_wei=min_net_profit_wei,
                            max_bribe_share_bps=max_bribe_share_bps,
                            direct_pools=direct_pools,
                            direct_quotes=direct_quotes,
                            wsteth_ekubo=wsteth_ekubo,
                            wsteth_v4=wsteth_v4,
                            wsteth_ladder=wsteth_ladder,
                            our_executor_gas=DEFAULT_WSTETH_TWO_HOP_GAS,
                            competitor_gas=DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
                            max_ticks_per_pool=DEFAULT_MAX_TICKS_PER_POOL,
                            target_candidates=jb_target_candidates,
                            target_decision=jb_target_decision,
                            block_pair_crossovers=block_pair_crossovers,
                            stress_base_fees=stress_base_fees,
                            stress_decisions=stress_decisions,
                            pool_lifecycle_adjustments=jb_lifecycle_adjustments,
                            python_joint_block_us=full_block_python_us,
                        )
                    if active_rust_joint_verdict_bridge is not None:
                        rust_joint_verdict_shadow = evaluate_rust_joint_verdict_shadow_parity(
                            active_rust_joint_verdict_bridge,
                            block_number=block_number,
                            block_hash=block_hash,
                            target_epoch_id=jb_target_epoch_id,
                            probe_size_reth_wei=probe_size_reth_wei,
                            exchange_rate_wad=exchange_rate_wad,
                            base_fee_wei=header["base_fee_wei"],
                            inventory_reth_wei=inventory_reth_wei,
                            inventory_refill_cost_bps=inventory_refill_cost_bps,
                            min_net_profit_wei=min_net_profit_wei,
                            max_bribe_share_bps=max_bribe_share_bps,
                            direct_pools=direct_pools,
                            direct_quotes=direct_quotes,
                            wsteth_ekubo=wsteth_ekubo,
                            wsteth_v4=wsteth_v4,
                            wsteth_ladder=wsteth_ladder,
                            our_executor_gas=DEFAULT_WSTETH_TWO_HOP_GAS,
                            competitor_gas=DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
                            max_ticks_per_pool=DEFAULT_MAX_TICKS_PER_POOL,
                            target_candidates=jb_target_candidates,
                            target_decision=jb_target_decision,
                            block_pair_crossovers=block_pair_crossovers,
                            stress_base_fees=stress_base_fees,
                            stress_decisions=stress_decisions,
                            pool_lifecycle_adjustments=jb_lifecycle_adjustments,
                            python_us=full_block_python_us,
                        )
                if active_rust_size_sweep_bridge is not None:
                    sweep_target_epoch_id = (
                        f"{epoch_id}:lifecycle" if lifecycle_model is not None else epoch_id
                    )
                    sweep_lifecycle_adjustments: dict[str, dict[str, int]] | None = (
                        build_sweep_pool_lifecycle_adjustments(
                            lifecycle_model=lifecycle_model,
                            fast_lag_blocks=checked_fast_lag,
                            slow_lag_blocks=checked_slow_lag,
                        )
                        if lifecycle_model is not None
                        else None
                    )
                    rust_size_sweep_shadow = evaluate_rust_size_sweep_shadow_parity(
                        active_rust_size_sweep_bridge,
                        block_number=block_number,
                        block_hash=block_hash,
                        target_epoch_id=sweep_target_epoch_id,
                        configured_sweep_sizes_wei=configured_sweep_sizes_wei,
                        probe_size_reth_wei=probe_size_reth_wei,
                        minipool_prediction=minipool_prediction,
                        exchange_rate_wad=exchange_rate_wad,
                        base_fee_wei=header["base_fee_wei"],
                        inventory_reth_wei=inventory_reth_wei,
                        inventory_refill_cost_bps=inventory_refill_cost_bps,
                        min_net_profit_wei=min_net_profit_wei,
                        max_bribe_share_bps=max_bribe_share_bps,
                        direct_pools=direct_pools,
                        wsteth_ekubo=wsteth_ekubo,
                        wsteth_v4=wsteth_v4,
                        our_executor_gas=DEFAULT_WSTETH_TWO_HOP_GAS,
                        competitor_gas=DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
                        max_ticks_per_pool=DEFAULT_MAX_TICKS_PER_POOL,
                        pool_lifecycle_adjustments=sweep_lifecycle_adjustments,
                        size_sweep_capacity_mode=checked_capacity_mode,
                        reth_total_collateral_wei=collateral_wei,
                    )
                quoted_at_ms = clock()
            except JointShadowFault:
                raise
            except (FastpathCallError, FastpathUnavailableError) as exc:
                raise JointShadowFault(stage_state, "RustFastpathError", str(exc)) from exc
            except (MalformedResponse, ValueError, TypeError) as exc:
                raise JointShadowFault(stage_state, "MalformedResponse", str(exc)) from exc

            logs_evidence_id: int | None = None
            decoded_burns: list[dict[str, Any]] = []
            receipt_evidence_ids: dict[str, int] = {}
            receipt_route_classes: dict[str, str] = {}
            if capture_burn_receipts:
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
                try:
                    decoded_burns = decode_tokens_burned_logs(
                        logs_raw,
                        expected_block_number=block_number,
                        expected_block_hash=block_hash,
                        expected_timestamp=header["timestamp"],
                        header_transactions=txs,
                    )
                except JointShadowFault:
                    raise
                except (MalformedResponse, ValueError) as exc:
                    raise JointShadowFault(stage_logs, "MalformedResponse", str(exc)) from exc

                burns_by_tx: dict[str, list[dict[str, Any]]] = {}
                for burn in decoded_burns:
                    burns_by_tx.setdefault(burn["tx_hash"], []).append(burn)

                if burns_by_tx and rpc.remaining() < len(burns_by_tx):
                    raise JointShadowFault(
                        f"receipts:{block_number}",
                        "BudgetRefused",
                        "insufficient budget for burn transaction receipts",
                    )

                for tx_hash, tx_burns in burns_by_tx.items():
                    if rpc.stop_requested():
                        raise JointShadowFault(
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
                    except JointShadowFault:
                        raise
                    except (MalformedResponse, ValueError, TypeError) as exc:
                        raise JointShadowFault(
                            f"receipts:{block_number}", "MalformedResponse", str(exc)
                        ) from exc
                    receipt_evidence_ids[tx_hash] = receipt_ev_id
                    receipt_route_classes[tx_hash] = attribution.route_class
                    burn_route_class_counts[attribution.route_class] += 1

                total_burn_logs += len(decoded_burns)
                total_burn_receipts += len(receipt_evidence_ids)

            families_present = {c.route_family for c in candidates}
            if "direct_single" in families_present and "wsteth_two_hop" in families_present:
                direct_vs_two_hop_comparable_blocks += 1

            total_withdrawals_checked += int(minipool_decoded["withdrawals_checked"])
            if minipool_decoded["minipool_count"] > 0:
                minipool_parent_blocks_observed += 1
                total_verified_minipools += int(minipool_decoded["minipool_count"])

            if decision.selected is not None:
                route_win_counts[decision.selected.candidate.route_family] += 1
                observed_max_bid_caps.append(decision.selected.max_bid_capacity_wei)
                observed_policy_bribes.append(decision.selected.policy_max_bribe_wei)
            else:
                route_win_counts["none"] += 1

            if lifecycle_cal_decision is not None and lifecycle_flip_kind is not None:
                if lifecycle_cal_decision.selected is not None:
                    calibrated_route_win_counts[
                        lifecycle_cal_decision.selected.candidate.route_family
                    ] += 1
                else:
                    calibrated_route_win_counts["none"] += 1
                lifecycle_flip_counts[lifecycle_flip_kind] += 1
                for pool_key in lifecycle_uncalibrated_pools:
                    lifecycle_uncalibrated_occurrences[pool_key] += 1

            block_entry: dict[str, Any] = {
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
                "minipools": minipool_decoded,
                "minipool_prediction": minipool_prediction,
                "direct_pools": [serialize_pool_state(p) for p in direct_pools],
                "wsteth_ekubo_pool": serialize_pool_state(wsteth_ekubo),
                "wsteth_v4_pools": [serialize_pool_state(p) for p in wsteth_v4],
                "direct_quotes": [serialize_direct_quote(q) for q in direct_quotes],
                "wsteth_ladder": wsteth_ladder,
                "arbitration": decision.to_dict(),
                "decision_sha256": decision.decision_sha256,
                "ledger_admission": ledger_event,
                "pair_crossovers": block_pair_crossovers,
                "stress_regime_decisions": stress_decisions,
                **authority_flags(),
            }
            if rust_direct_parity is not None:
                block_entry["rust_direct_parity"] = rust_direct_parity
                rust_direct_parities.append(rust_direct_parity)
            if rust_shadow_parity is not None:
                block_entry["rust_shadow_parity"] = rust_shadow_parity
                rust_shadow_parities.append(rust_shadow_parity)
            if rust_arbiter_parity is not None:
                block_entry["rust_arbiter_parity"] = rust_arbiter_parity
                rust_arbiter_parities.append(rust_arbiter_parity)
            if rust_joint_block_parity is not None:
                block_entry["rust_joint_block_parity"] = rust_joint_block_parity
                rust_joint_block_parities.append(rust_joint_block_parity)
            if rust_joint_verdict_shadow is not None:
                block_entry["rust_joint_verdict_shadow"] = rust_joint_verdict_shadow
                rust_joint_verdict_parities.append(rust_joint_verdict_shadow)
            if rust_size_sweep_shadow is not None:
                block_entry["rust_size_sweep_shadow"] = rust_size_sweep_shadow
                rust_size_sweep_parities.append(rust_size_sweep_shadow)
            if lifecycle_cal_decision is not None and lifecycle_flip_kind is not None:
                block_entry["lifecycle_calibrated_decision"] = lifecycle_cal_decision.to_dict()
                block_entry["lifecycle_calibrated_decision_sha256"] = (
                    lifecycle_cal_decision.decision_sha256
                )
                block_entry["lifecycle_flip_kind"] = lifecycle_flip_kind
                block_entry["lifecycle_uncalibrated_pools"] = lifecycle_uncalibrated_pools
            if capture_burn_receipts:
                block_entry["logs_evidence_id"] = logs_evidence_id
                block_entry["observed_burns"] = decoded_burns
                block_entry["receipt_evidence_ids"] = receipt_evidence_ids
                block_entry["receipt_route_classes"] = receipt_route_classes

            block_records.append(block_entry)
            block_ledger_events.append(ledger_event)
            block_contexts.append(
                BlockArbitrationContext(
                    block_number=block_number,
                    block_hash=block_hash,
                    base_fee_wei=header["base_fee_wei"],
                    exchange_rate_wad=exchange_rate_wad,
                    candidates=candidates,
                    observed_decision=decision,
                )
            )

        if len(block_records) == max_blocks and stop_reason == "in_progress":
            stop_reason = "max_blocks_reached"
    except JointShadowFault as exc:
        fault = exc.as_dict()
        stop_reason = f"fault:{exc.error_type}"
    finally:
        if client is not None:
            client.close()

    retrieved_at_ms = clock()
    family_crossovers = summarize_family_crossovers(block_contexts)
    base_fee_regime_sweep = summarize_base_fee_regime_sweep(
        block_contexts,
        probe_size_reth_wei=probe_size_reth_wei,
        stress_base_fees=stress_base_fees,
        inventory_reth_wei=inventory_reth_wei,
        min_net_profit_wei=min_net_profit_wei,
        max_bribe_share_bps=max_bribe_share_bps,
    )
    anti_self_bid_summary = summarize_anti_self_bid_ledgers(
        fast_first_ledger=fast_first_ledger,
        slow_first_ledger=slow_first_ledger,
        block_ledger_events=block_ledger_events,
    )
    observed_bid_stats = integer_stats(observed_max_bid_caps)
    observed_policy_stats = integer_stats(observed_policy_bribes)

    summary_fields: dict[str, Any] = {
        "blocks_observed": len(block_records),
        "overlap_blocks_count": len(block_records),
        "direct_vs_two_hop_comparable_blocks": direct_vs_two_hop_comparable_blocks,
        "eligible_blocks": len(observed_max_bid_caps),
        "route_win_counts": route_win_counts,
        "median_max_bid_capacity_wei": observed_bid_stats["median"],
        "max_bid_capacity_wei_stats": observed_bid_stats,
        "median_policy_max_bribe_wei": observed_policy_stats["median"],
        "policy_max_bribe_wei_stats": observed_policy_stats,
        "minipool_parent_blocks_observed": minipool_parent_blocks_observed,
        "total_verified_minipools": total_verified_minipools,
        "total_withdrawals_checked": total_withdrawals_checked,
    }
    if rust_direct_mode == "shadow":
        summary_fields["rust_direct_shadow"] = summarize_rust_direct_shadow(rust_direct_parities)
    if rust_two_hop_mode == "shadow":
        summary_fields["rust_two_hop_shadow"] = summarize_rust_two_hop_shadow(rust_shadow_parities)
    if rust_arbiter_mode == "shadow":
        summary_fields["rust_arbiter_shadow"] = summarize_rust_arbiter_shadow(rust_arbiter_parities)
    if rust_joint_block_mode == "shadow":
        summary_fields["rust_joint_block_shadow"] = summarize_rust_joint_block_shadow(
            rust_joint_block_parities
        )
    if rust_joint_verdict_mode == "shadow":
        summary_fields["rust_joint_verdict_shadow"] = summarize_rust_joint_verdict_shadow(
            rust_joint_verdict_parities
        )
    if rust_size_sweep_mode == "shadow":
        summary_fields["rust_size_sweep_shadow"] = summarize_rust_size_sweep_shadow(
            rust_size_sweep_parities,
            capacity_mode=checked_capacity_mode,
        )
    if lifecycle_model is not None and lifecycle_model_sha256 is not None:
        summary_fields["lifecycle_calibration"] = summarize_lifecycle_calibration(
            model_sha256=lifecycle_model_sha256,
            fast_lag_blocks=checked_fast_lag,
            slow_lag_blocks=checked_slow_lag,
            blocks_evaluated=len(block_records),
            raw_route_win_counts=route_win_counts,
            calibrated_route_win_counts=calibrated_route_win_counts,
            flip_counts=lifecycle_flip_counts,
            uncalibrated_pool_occurrences=lifecycle_uncalibrated_occurrences,
        )
    if capture_burn_receipts:
        summary_fields["burn_logs_observed"] = total_burn_logs
        summary_fields["burn_receipts_captured"] = total_burn_receipts
        summary_fields["burn_route_class_counts"] = burn_route_class_counts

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
        "base_fee_regime_sweep": base_fee_regime_sweep,
        "family_crossovers": family_crossovers,
        "anti_self_bid_ledger": anti_self_bid_summary,
        "blocks": block_records,
        "evidence": rpc.evidence,
        **authority_flags(),
    }
    sealed = seal_report(report_fields)
    _write_report_atomic(out_dir, sealed)
    return sealed


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _nonneg_int_arg(text: str) -> int:
    if _NONNEG_INT_RE.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(f"expected non-negative base-10 integer, got {text!r}")
    return int(text, 10)


def _pos_int_arg(text: str) -> int:
    if _POS_INT_RE.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(f"expected positive base-10 integer, got {text!r}")
    return int(text, 10)


def _confirmations_arg(text: str) -> int:
    val = _nonneg_int_arg(text)
    if val not in (0, 1):
        raise argparse.ArgumentTypeError(f"confirmations must be 0 or 1, got {val}")
    return val


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only Ethereum Mainnet same-block joint direct + wstETH 2-hop arbiter shadow CLI "
            "(pure integer, zero signing/broadcast authority)."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("--rpc-url", default=DEFAULT_RPC_URL)
    parser.add_argument("--out", type=Path, required=True, help="New or empty output directory")
    parser.add_argument(
        "--max-blocks",
        type=_pos_int_arg,
        default=DEFAULT_MAX_BLOCKS,
        help=f"Maximum contiguous blocks to observe (>= 2, default: {DEFAULT_MAX_BLOCKS})",
    )
    parser.add_argument(
        "--max-requests",
        type=_pos_int_arg,
        default=DEFAULT_MAX_REQUESTS,
        help=f"Maximum JSON-RPC requests (>= 10, default: {DEFAULT_MAX_REQUESTS})",
    )
    parser.add_argument(
        "--poll-interval-s",
        default=DEFAULT_POLL_INTERVAL_S,
        help="Non-negative seconds (up to 3 decimal places, exact int ms; default: 3)",
    )
    parser.add_argument(
        "--min-interval-ms",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_INTERVAL_MS,
        help=f"Minimum interval between RPC requests in ms (default: {DEFAULT_MIN_INTERVAL_MS})",
    )
    parser.add_argument(
        "--confirmations",
        type=_confirmations_arg,
        default=DEFAULT_CONFIRMATIONS,
        help="Block lag confirmations: 0 (latest) or 1 (latest - 1); default: 0",
    )
    parser.add_argument(
        "--probe-size-reth-wei",
        type=_pos_int_arg,
        default=DEFAULT_PROBE_SIZE_RETH_WEI,
        help=f"Burn probe size in rETH wei (default: {DEFAULT_PROBE_SIZE_RETH_WEI})",
    )
    parser.add_argument(
        "--inventory-reth-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_INVENTORY_RETH_WEI,
        help="Pre-positioned rETH inventory in wei (default: 0; >= probe adds light_inventory)",
    )
    parser.add_argument(
        "--inventory-refill-cost-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_INVENTORY_REFILL_COST_BPS,
        help=(
            "Refill/hedge cost in bps for light_inventory "
            f"(default: {DEFAULT_INVENTORY_REFILL_COST_BPS})"
        ),
    )
    parser.add_argument(
        "--haircut-bps",
        default=DEFAULT_HAIRCUT_BPS,
        help=(
            "Comma-separated minipool haircut bps in 1..500 or '' "
            f"(default: {DEFAULT_HAIRCUT_BPS!r})"
        ),
    )
    parser.add_argument(
        "--rust-direct-mode",
        choices=("off", "shadow"),
        default="off",
        help=(
            "Opt-in Rust FastpathBridge.evaluate_cl_depth 0-wei direct 3-pool shadow mode "
            "(default: off)"
        ),
    )
    parser.add_argument(
        "--rust-two-hop-mode",
        choices=("off", "shadow"),
        default="off",
        help="Opt-in Rust FastpathBridge.evaluate_wsteth_two_hop 0-wei shadow mode (default: off)",
    )
    parser.add_argument(
        "--rust-arbiter-mode",
        choices=("off", "shadow"),
        default="off",
        help=(
            "Opt-in Rust FastpathBridge.arbitrate_reth_burn bit-for-bit decision_sha256 "
            "shadow mode (default: off)"
        ),
    )
    parser.add_argument(
        "--rust-joint-block-mode",
        choices=("off", "shadow"),
        default="off",
        help=(
            "Opt-in single-FFI Rust FastpathBridge.evaluate_reth_joint_block 3-stage "
            "(direct + wstETH 2-hop + arbiter/stress/crossovers) shadow mode (default: off)"
        ),
    )
    parser.add_argument(
        "--rust-joint-verdict-mode",
        choices=("off", "shadow"),
        default="off",
        help=(
            "Opt-in sub-100us single-FFI Rust FastpathBridge.evaluate_reth_joint_block_verdict "
            "slim-verdict shadow mode (default: off)"
        ),
    )
    parser.add_argument(
        "--rust-size-sweep-mode",
        choices=("off", "shadow"),
        default="off",
        help=(
            "Opt-in single-FFI multi-size Rust FastpathBridge.evaluate_reth_joint_block_size_sweep "
            "optimal burn-size sweep shadow mode (default: off)"
        ),
    )
    parser.add_argument(
        "--sweep-sizes-reth",
        default=DEFAULT_SWEEP_SIZES_RETH,
        help=(
            "Comma-separated decimal rETH sizes (1..31 unique positive values converted via exact "
            "integer wei math; default: "
            f"{DEFAULT_SWEEP_SIZES_RETH!r})"
        ),
    )
    parser.add_argument(
        "--size-sweep-capacity-mode",
        choices=("unbounded", "collateral", "collateral_plus_eip4895"),
        default=DEFAULT_SIZE_SWEEP_CAPACITY_MODE,
        help=(
            "Capacity-bounding mode for --rust-size-sweep-mode shadow: 'unbounded' "
            "(default Wave 41 behavior), 'collateral' (bound by on-chain rETH "
            "getTotalCollateral()), or 'collateral_plus_eip4895' (add causal parent-block "
            "EIP-4895 minipool user-share ETH inflow)"
        ),
    )
    parser.add_argument(
        "--stress-base-fees-gwei",
        default=DEFAULT_STRESS_BASE_FEES_GWEI,
        help=(
            "Comma-separated base fees in Gwei parsed via exact Decimal/Fraction into integer wei "
            f"(default: {DEFAULT_STRESS_BASE_FEES_GWEI!r})"
        ),
    )
    parser.add_argument(
        "--lifecycle-model-json",
        type=Path,
        default=None,
        help=(
            "Opt-in sealed oasis.opportunity-lifecycle-model.v1 or "
            "oasis.opportunity-lifecycle-report.v1 JSON for calibrated EV arbitration "
            "(default: None)"
        ),
    )
    parser.add_argument(
        "--fast-inclusion-lag-blocks",
        type=_pos_int_arg,
        default=DEFAULT_FAST_INCLUSION_LAG_BLOCKS,
        help=(
            "Positive block inclusion lag for fast-tier candidates when --lifecycle-model-json "
            f"is supplied (default: {DEFAULT_FAST_INCLUSION_LAG_BLOCKS})"
        ),
    )
    parser.add_argument(
        "--slow-inclusion-lag-blocks",
        type=_pos_int_arg,
        default=DEFAULT_SLOW_INCLUSION_LAG_BLOCKS,
        help=(
            "Positive block inclusion lag for slow-tier candidates when --lifecycle-model-json "
            f"is supplied (default: {DEFAULT_SLOW_INCLUSION_LAG_BLOCKS})"
        ),
    )
    parser.add_argument(
        "--capture-burn-receipts",
        action="store_true",
        default=False,
        help=(
            "Opt-in: capture blockHash-pinned rETH TokensBurned logs and unique burn transaction "
            "receipts with route classification (default: False)"
        ),
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] | None = None,
    rust_bridge: AnyRustShadowBridge | None = None,
    rust_direct_bridge: ClDepthBridge | None = None,
    rust_arbiter_bridge: RethArbiterBridge | None = None,
    rust_joint_block_bridge: RethJointBlockBridge | None = None,
    rust_joint_verdict_bridge: RethJointBlockVerdictBridge | None = None,
    rust_size_sweep_bridge: RethJointBlockSizeSweepBridge | None = None,
) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        report = run_joint_arbiter_shadow(
            args.out,
            rpc_url=args.rpc_url,
            max_blocks=args.max_blocks,
            max_requests=args.max_requests,
            poll_interval_s=args.poll_interval_s,
            min_interval_ms=args.min_interval_ms,
            confirmations=args.confirmations,
            probe_size_reth_wei=args.probe_size_reth_wei,
            inventory_reth_wei=args.inventory_reth_wei,
            inventory_refill_cost_bps=args.inventory_refill_cost_bps,
            haircut_bps=args.haircut_bps,
            rust_direct_mode=args.rust_direct_mode,
            rust_two_hop_mode=args.rust_two_hop_mode,
            rust_arbiter_mode=args.rust_arbiter_mode,
            rust_joint_block_mode=args.rust_joint_block_mode,
            rust_joint_verdict_mode=args.rust_joint_verdict_mode,
            rust_size_sweep_mode=args.rust_size_sweep_mode,
            sweep_sizes_reth=args.sweep_sizes_reth,
            size_sweep_capacity_mode=args.size_sweep_capacity_mode,
            stress_base_fees_gwei=args.stress_base_fees_gwei,
            lifecycle_model_json=args.lifecycle_model_json,
            fast_inclusion_lag_blocks=args.fast_inclusion_lag_blocks,
            slow_inclusion_lag_blocks=args.slow_inclusion_lag_blocks,
            capture_burn_receipts=args.capture_burn_receipts,
            rust_bridge=rust_bridge,
            rust_direct_bridge=rust_direct_bridge,
            rust_arbiter_bridge=rust_arbiter_bridge,
            rust_joint_block_bridge=rust_joint_block_bridge,
            rust_joint_verdict_bridge=rust_joint_verdict_bridge,
            rust_size_sweep_bridge=rust_size_sweep_bridge,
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
        "schema": report["schema"],
        "report": str(args.out / REPORT_NAME),
        "report_sha256": report["report_sha256"],
        "plan_sha256": report["config"]["plan"]["plan_sha256"],
        "blocks_observed": report["summary"]["blocks_observed"],
        "overlap_blocks_count": report["summary"]["overlap_blocks_count"],
        "direct_vs_two_hop_comparable_blocks": report["summary"][
            "direct_vs_two_hop_comparable_blocks"
        ],
        "route_win_counts": report["summary"]["route_win_counts"],
        "self_bid_collisions_admitted": report["anti_self_bid_ledger"][
            "self_bid_collisions_admitted"
        ],
        "requests_used": report["requests_used"],
        "stop_reason": report["stop_reason"],
        "fault": report["fault"],
        **authority_flags(),
    }
    if args.rust_direct_mode == "shadow":
        rd = report["summary"]["rust_direct_shadow"]
        stdout_record["rust_direct_blocks_exact_zero_wei"] = rd["blocks_exact_zero_wei"]
        stdout_record["rust_direct_total_mismatches"] = rd["total_mismatches"]
    if args.rust_two_hop_mode == "shadow":
        rsh = report["summary"]["rust_two_hop_shadow"]
        stdout_record["rust_blocks_exact_zero_wei"] = rsh["blocks_exact_zero_wei"]
        stdout_record["rust_total_mismatches"] = rsh["total_mismatches"]
    if args.rust_arbiter_mode == "shadow":
        ra = report["summary"]["rust_arbiter_shadow"]
        stdout_record["rust_arbiter_blocks_exact_sha256"] = ra["blocks_exact_sha256_matched"]
        stdout_record["rust_arbiter_total_mismatches"] = ra["total_mismatches"]
    if args.rust_joint_block_mode == "shadow":
        rjb = report["summary"]["rust_joint_block_shadow"]
        stdout_record["rust_joint_block_blocks_all_exact"] = rjb["blocks_all_exact"]
        stdout_record["rust_joint_block_total_mismatches"] = rjb["total_mismatches"]
    if args.rust_joint_verdict_mode == "shadow":
        rjv = report["summary"]["rust_joint_verdict_shadow"]
        stdout_record["rust_joint_verdict_blocks_all_exact"] = rjv["blocks_all_exact"]
        stdout_record["rust_joint_verdict_total_mismatches"] = rjv["total_mismatches"]
    if args.rust_size_sweep_mode == "shadow":
        rss = report["summary"]["rust_size_sweep_shadow"]
        stdout_record["rust_size_sweep_blocks_all_exact"] = rss["blocks_all_exact"]
        stdout_record["rust_size_sweep_total_sizes_compared"] = rss["total_sizes_compared"]
        stdout_record["rust_size_sweep_total_mismatches"] = rss["total_mismatches"]
        stdout_record["rust_size_sweep_optimal_beats_fixed_blocks"] = rss[
            "optimal_size_beats_fixed_probe_blocks"
        ]
        if "capacity_mode" in rss:
            stdout_record["rust_size_sweep_capacity_mode"] = rss["capacity_mode"]
            stdout_record["rust_size_sweep_blocks_capacity_exhausted"] = rss[
                "blocks_capacity_exhausted"
            ]
            stdout_record["rust_size_sweep_blocks_unbounded_would_revert"] = rss[
                "blocks_unbounded_would_revert"
            ]
            stdout_record["rust_size_sweep_capacity_cap_sizes_injected"] = rss[
                "capacity_cap_sizes_injected"
            ]
            stdout_record["rust_size_sweep_total_sizes_filtered_by_capacity"] = rss[
                "total_sizes_filtered_by_capacity"
            ]
    if args.lifecycle_model_json is not None:
        lc = report["summary"]["lifecycle_calibration"]
        stdout_record["lifecycle_model_sha256"] = lc["model_sha256"]
        stdout_record["slow_to_fast_flips"] = lc["slow_to_fast_flips"]
        stdout_record["fast_to_slow_flips"] = lc["fast_to_slow_flips"]
    if args.capture_burn_receipts:
        stdout_record["burn_receipts_captured"] = report["summary"]["burn_receipts_captured"]
        stdout_record["burn_route_class_counts"] = report["summary"]["burn_route_class_counts"]
    print(json.dumps(stdout_record, sort_keys=True, separators=(",", ":")))
    return 1 if report["fault"] is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
