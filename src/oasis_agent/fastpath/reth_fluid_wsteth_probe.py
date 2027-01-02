"""Zero-float Ethereum Mainnet Fluid DEX Pool #1 (wstETH/ETH) First-Hop & Ekubo Probe.

Pure-integer, read-only, zero-cost (``USD 0``) probe grounded in live-verified Ethereum Mainnet
on-chain discovery via ``FluidDexFactory`` (``0x91716c4e...19085``, ``totalDexes = 51``):

- Only 1 of 51 Fluid DEX v1 pools holds ``wstETH`` or ``rETH`` (0 ``rETH`` pools exist):
  - **Fluid DEX Pool #1 (``fluid_wsteth_eth_dex1``)**:
    ``0x0b1a513ee24972daef112bc777a5610d4325c9e7``
  - ``token0``: ``wstETH`` (``0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0``)
  - ``token1``: native ``ETH`` sentinel (``0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee``)
- **``FluidDexReservesResolver2``**: ``0xc93876c0eed99645dd53937b25433e311881a27c``
  - ``getPoolReservesAdjusted(address)`` returns exactly 27 x 32-byte words (864 bytes):
    pool/token identity, ``fee_pips`` (1e6 scale), ``center_price_1e27``, ``col_reserves``
    (1e12 scale), ``debt_reserves`` (1e12 scale), and ``limits`` (``withdrawableToken0/1`` and
    ``borrowableToken0/1`` in 1e18 wei + expand duration seconds).
- **Zero-value ``Multicall3.aggregate3`` exact quoting**:
  - ``POOL.swapIn(false, size_eth * 10**18, 0, 0x...dead)`` (selector ``0x2668dfaa``) with
    ``allowFailure=True`` and zero ``msg.value`` intentionally reverts with
    ``FluidDexSwapResult(uint256)`` (selector ``0xb3bfda99``, 36 bytes = 4-byte selector +
    32-byte exact ``wstETH_out_wei``), proven 0-wei identical to a real ``msg.value`` swap.

Core capabilities:
1. Canonical 2-RPC single-batch ``Multicall3.aggregate3`` codec with chain-ID (``1``),
   block-number, and ``getBlockHash(N - 1) == parent_hash`` guards, strict 27-word resolver
   decoding + pool/token identity verification, live ``wstETH.stEthPerToken()``, and strict
   ``FluidDexSwapResult(uint256)`` revert parsing across ``DEFAULT_SIZE_LADDER_ETH``.
2. Optional 0-RPC head-to-head comparison against a fail-closed verified
   ``oasis.reth-wsteth-pools-snapshot.v1`` Ekubo ``ETH/wstETH`` snapshot via exact pure-integer
   bisection over ``quote_ekubo_eth_wsteth_exact_out``.
3. Deterministic EIP-170 ``first_hop_adapter_verdict`` protecting
   ``OasisAtomicRethBurnExecutor``'s ``2,429 B`` bytecode margin across
   ``keep_ekubo_first_hop_only``, ``evaluate_fluid_first_hop_for_multi_exit_surges``, and
   ``evaluate_fluid_first_hop_immediately``.
4. Fail-closed verifier ``verify_reth_fluid_wsteth_probe_report`` and zero-float Markdown
   renderer ``render_reth_fluid_wsteth_probe_markdown``.

Hard safety invariants:
- Observation & shadow only: ZERO private keys, ZERO signing, ZERO broadcasts, ZERO paid RPC
  (``rpc_cost_usd_micros: 0``), ZERO ``.env`` reads.
- 100% pure Python ``int`` arithmetic and verification (ZERO ``float``, ZERO ``assert``, ZERO
  true-division ``/``).
- Permanently locked non-authority flags everywhere:
  ``execution_eligible: False``, ``release_permitted: False``, ``promotion_evaluated: False``,
  ``counts_toward_direct_5bps_gate: False``, ``shadow_only: True``, ``observation_only: True``,
  ``rpc_cost_usd_micros: 0``.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final
from urllib.parse import urlsplit

from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from oasis_agent.fastpath.reth_dual_deep_whale import (
    WSTETH_POOLS_SNAPSHOT_SCHEMA,
    parse_wsteth_pools_snapshot,
)
from oasis_agent.fastpath.reth_saturn_el_balance_watch import (
    ElMulticallDecodeError,
    decode_address_word,
    decode_aggregate3_return,
    encode_aggregate3_calldata,
)
from oasis_agent.fastpath.reth_saturn_unlock_calendar import (
    StrictJsonError,
    format_utc_timestamp,
    strict_json_loads,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    quote_ekubo_eth_wsteth_exact_out,
)
from oasis_agent.models.common import canonical_json, sha256_hex

FLUID_WSTETH_PROBE_SCHEMA: Final[str] = "oasis.reth-fluid-wsteth-probe.v1"

DISCLAIMER: Final[str] = (
    "Observation and shadow Fluid DEX Pool #1 (wstETH/ETH) first-hop liquidity and Ekubo "
    "head-to-head probe only. Non-executable: zero signing, zero broadcasts, zero paid RPC "
    "(rpc_cost_usd_micros: 0), and strictly excluded from the direct-pool 5 bps release gate."
)

# Canonical Ethereum Mainnet constants & integer scales.
CHAIN_ID: Final[int] = 1
WAD: Final[int] = 10**18
RAY: Final[int] = 10**27
RAY_TO_WAD_DIVISOR: Final[int] = 10**9
FLUID_RESERVE_SCALE: Final[int] = 10**12
GWEI: Final[int] = 10**9
BPS_SCALE: Final[int] = 10_000
MILLIBPS_SCALE: Final[int] = 10_000_000
PIPS_SCALE: Final[int] = 1_000_000
UINT256_MAX: Final[int] = (1 << 256) - 1
UINT64_MAX: Final[int] = (1 << 64) - 1

ZERO_ADDRESS: Final[str] = "0x" + "0" * 40
ZERO_HASH32: Final[str] = "0x" + "0" * 64
MULTICALL3_ADDRESS: Final[str] = "0xca11bde05977b3631167028862be2a173976ca11"

# Live-verified Ethereum Mainnet Fluid DEX v1 & wstETH addresses (lowercase).
FLUID_DEX_FACTORY_ADDRESS: Final[str] = "0x91716c4eda1fb55e84bf8b4c7085f84285c19085"
FLUID_DEX_RESERVES_RESOLVER2_ADDRESS: Final[str] = "0xc93876c0eed99645dd53937b25433e311881a27c"
FLUID_WSTETH_ETH_POOL_ADDRESS: Final[str] = "0x0b1a513ee24972daef112bc777a5610d4325c9e7"
FLUID_WSTETH_ETH_POOL_KEY: Final[str] = "fluid_wsteth_eth_dex1"
WSTETH_ADDRESS: Final[str] = "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0"
ETH_SENTINEL_ADDRESS: Final[str] = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
BURN_SIM_RECIPIENT_ADDRESS: Final[str] = "0x000000000000000000000000000000000000dead"

# Dynamically computed 4-byte Solidity selectors (zero hardcoded typos).
SEL_GET_CHAIN_ID: Final[bytes] = keccak(b"getChainId()")[:4]
SEL_GET_BLOCK_NUMBER: Final[bytes] = keccak(b"getBlockNumber()")[:4]
SEL_GET_BLOCK_HASH: Final[bytes] = keccak(b"getBlockHash(uint256)")[:4]
SEL_GET_POOL_RESERVES_ADJUSTED: Final[bytes] = keccak(b"getPoolReservesAdjusted(address)")[:4]
SEL_STETH_PER_TOKEN: Final[bytes] = keccak(b"stEthPerToken()")[:4]
SEL_FLUID_SWAP_IN: Final[bytes] = keccak(b"swapIn(bool,uint256,uint256,address)")[:4]
SEL_FLUID_DEX_SWAP_RESULT: Final[bytes] = keccak(b"FluidDexSwapResult(uint256)")[:4]

SEL_GET_POOL_RESERVES_ADJUSTED_HEX: Final[str] = "0x" + SEL_GET_POOL_RESERVES_ADJUSTED.hex()
SEL_FLUID_SWAP_IN_HEX: Final[str] = "0x" + SEL_FLUID_SWAP_IN.hex()
SEL_FLUID_DEX_SWAP_RESULT_HEX: Final[str] = "0x" + SEL_FLUID_DEX_SWAP_RESULT.hex()

# Exact Fluid ABI return sizes.
RESOLVER_WORD_COUNT: Final[int] = 27
RESOLVER_RETURN_BYTES: Final[int] = RESOLVER_WORD_COUNT * 32
FLUID_SWAP_RESULT_RETURN_BYTES: Final[int] = 36

# Canonical ladder, gas-delta, depth-cliff, and EIP-170 verdict constants.
DEFAULT_SIZE_LADDER_ETH: Final[tuple[int, ...]] = (1, 5, 10, 24, 28, 56, 112)
MIN_LADDER_LEN: Final[int] = 1
MAX_LADDER_LEN: Final[int] = 16
MAX_LADDER_SIZE_ETH: Final[int] = 10_000

DEFAULT_FLUID_VS_EKUBO_GAS_DELTA: Final[int] = 45_000
MAX_FLUID_VS_EKUBO_GAS_DELTA: Final[int] = 5_000_000
DEFAULT_DEPTH_CLIFF_BPS_THRESHOLD: Final[int] = 100
MAX_DEPTH_CLIFF_BPS_THRESHOLD: Final[int] = 100_000
DEFAULT_SINGLE_EXIT_MAX_SIZE_ETH: Final[int] = 28
DEFAULT_MIN_AVAILABLE_WSTETH_WEI: Final[int] = 100 * WAD
EIP170_EXECUTOR_REMAINING_BYTES: Final[int] = 2_429

# Deterministic EIP-170 first-hop adapter verdicts.
VERDICT_KEEP_EKUBO_FIRST_HOP_ONLY: Final[str] = "keep_ekubo_first_hop_only"
VERDICT_EVALUATE_FLUID_FOR_MULTI_EXIT_SURGES: Final[str] = (
    "evaluate_fluid_first_hop_for_multi_exit_surges"
)
VERDICT_EVALUATE_FLUID_IMMEDIATELY: Final[str] = "evaluate_fluid_first_hop_immediately"
ADAPTER_VERDICT_SET: Final[frozenset[str]] = frozenset(
    {
        VERDICT_KEEP_EKUBO_FIRST_HOP_ONLY,
        VERDICT_EVALUATE_FLUID_FOR_MULTI_EXIT_SURGES,
        VERDICT_EVALUATE_FLUID_IMMEDIATELY,
    }
)

DECISION_BASIS_HEAD_TO_HEAD: Final[str] = "head_to_head_ekubo_vs_fluid"
DECISION_BASIS_STANDALONE: Final[str] = "standalone_fluid_only"
DECISION_BASIS_SET: Final[frozenset[str]] = frozenset(
    {DECISION_BASIS_HEAD_TO_HEAD, DECISION_BASIS_STANDALONE}
)

# Fluid quote unavailability reasons (never fabricate a quote).
QUOTE_UNAVAILABLE_ZERO_OUT: Final[str] = "zero_output"
QUOTE_UNAVAILABLE_MALFORMED_RESULT_LEN: Final[str] = "malformed_swap_result_length"
QUOTE_UNAVAILABLE_OTHER_REVERT_SELECTOR: Final[str] = "fluid_swap_reverted_other_selector"
QUOTE_UNAVAILABLE_EMPTY_REVERT: Final[str] = "fluid_swap_reverted_empty"
QUOTE_UNAVAILABLE_REASONS: Final[frozenset[str]] = frozenset(
    {
        QUOTE_UNAVAILABLE_ZERO_OUT,
        QUOTE_UNAVAILABLE_MALFORMED_RESULT_LEN,
        QUOTE_UNAVAILABLE_OTHER_REVERT_SELECTOR,
        QUOTE_UNAVAILABLE_EMPTY_REVERT,
    }
)

# Capture modes & live 2-RPC bounds.
CAPTURE_MODE_OFFLINE_SNAPSHOT: Final[str] = "offline_snapshot"
CAPTURE_MODE_LIVE_EL_PROBE: Final[str] = "live_el_probe"
CAPTURE_MODES: Final[frozenset[str]] = frozenset(
    {CAPTURE_MODE_OFFLINE_SNAPSHOT, CAPTURE_MODE_LIVE_EL_PROBE}
)

LIVE_TWO_RPC_EXPECTED_REQUESTS: Final[int] = 2
MIN_LIVE_PROBE_REQUESTS: Final[int] = 2
MAX_LIVE_PROBE_REQUESTS: Final[int] = 4
ALLOWED_PROBE_RPC_METHODS: Final[frozenset[str]] = frozenset({"eth_getBlockByNumber", "eth_call"})
LIVE_EVIDENCE_STAGE_SEQUENCE_2RPC: Final[tuple[tuple[str, str], ...]] = (
    ("header", "eth_getBlockByNumber"),
    ("multicall3_single_batch_fluid_wsteth", "eth_call"),
)

# Strict regex validators.
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_LOWER_SELECTOR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{8}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")

# Exact JSON schema keysets enforced fail-closed by verifier.
_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "provenance",
        "parameters",
        "protocol_rates",
        "fluid_pool",
        "ladder_quotes",
        "first_hop_adapter_verdict",
        "summary",
        "rpc_cost_usd_micros",
        "shadow_only",
        "observation_only",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
        "report_sha256",
    }
)

_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "capture_mode",
        "chain_id",
        "block_number",
        "block_hash",
        "parent_hash",
        "block_timestamp",
        "block_utc",
        "base_fee_wei",
        "el_requests_used",
        "rpc_url_redacted",
        "offline_snapshot_file_sha256",
        "multicall3_address",
        "fluid_dex_factory_address",
        "fluid_dex_reserves_resolver2_address",
        "fluid_pool_address",
        "wsteth_address",
        "eth_sentinel_address",
        "burn_sim_recipient_address",
        "wsteth_pools_schema",
        "wsteth_pools_sha256",
        "wsteth_pools_file_sha256",
        "wsteth_pools_block_number",
        "wsteth_pools_block_hash",
        "ekubo_pool_id",
        "ekubo_venue",
        "evidence_count",
        "evidence_digest_sha256",
        "rpc_evidence",
        "probe_binding_sha256",
    }
)

_RPC_EVIDENCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "stage",
        "method",
        "status_code",
        "request_sha256",
        "response_sha256",
    }
)

_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "size_ladder_eth",
        "fluid_vs_ekubo_gas_delta",
        "fluid_vs_ekubo_gas_delta_cost_wei",
        "depth_cliff_bps_threshold",
        "single_exit_max_size_eth",
        "min_available_wsteth_wei",
        "eip170_executor_remaining_bytes",
    }
)

_PROTOCOL_RATES_KEYS: Final[frozenset[str]] = frozenset(
    {
        "steth_per_token_wad",
        "fluid_center_price_1e27",
        "fluid_center_price_wad",
        "center_price_vs_steth_oracle_bps",
        "center_price_vs_steth_oracle_millibps",
    }
)

_COL_RESERVES_KEYS: Final[frozenset[str]] = frozenset(
    {
        "token0_real_reserves_1e12",
        "token1_real_reserves_1e12",
        "token0_imaginary_reserves_1e12",
        "token1_imaginary_reserves_1e12",
    }
)

_DEBT_RESERVES_KEYS: Final[frozenset[str]] = frozenset(
    {
        "token0_debt_1e12",
        "token1_debt_1e12",
        "token0_real_reserves_1e12",
        "token1_real_reserves_1e12",
        "token0_imaginary_reserves_1e12",
        "token1_imaginary_reserves_1e12",
    }
)

_TOKEN_LIMIT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "available_wei",
        "expands_to_wei",
        "expand_duration_s",
    }
)

_LIMITS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "withdrawable_token0",
        "withdrawable_token1",
        "borrowable_token0",
        "borrowable_token1",
    }
)

_FLUID_POOL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "pool_key",
        "address",
        "token0_address",
        "token1_address",
        "pair_identity_verified",
        "resolver_selector",
        "resolver_word_count",
        "swap_in_selector",
        "swap_result_error_selector",
        "fee_pips",
        "fee_bps",
        "fee_millibps",
        "center_price_1e27",
        "col_reserves",
        "debt_reserves",
        "limits",
        "total_available_wsteth_wei",
        "total_available_eth_wei",
        "total_available_wsteth_eth_value_wei",
    }
)

_LADDER_QUOTE_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "size_eth",
        "size_eth_wei",
        "quotable",
        "quote_unavailable_reason",
        "revert_selector",
        "fluid_wsteth_out_wei",
        "fluid_wsteth_eth_value_wei",
        "fluid_implied_eth_per_wsteth_wad",
        "fluid_spread_vs_steth_oracle_bps",
        "fluid_spread_vs_steth_oracle_millibps",
        "fluid_price_impact_vs_1eth_bps",
        "fluid_price_impact_vs_1eth_millibps",
        "fluid_available_capacity_utilization_bps",
        "ekubo_baseline_available",
        "ekubo_quotable",
        "ekubo_wsteth_out_wei",
        "ekubo_eth_consumed_wei",
        "ekubo_ticks_crossed",
        "ekubo_depth_exhausted",
        "ekubo_boundary_status",
        "fluid_minus_ekubo_wsteth_wei",
        "fluid_minus_ekubo_gross_eth_wei",
        "fluid_minus_ekubo_gross_bps",
        "fluid_minus_ekubo_gross_millibps",
        "fluid_minus_ekubo_net_of_gas_eth_wei",
        "fluid_minus_ekubo_net_of_gas_bps",
        "fluid_minus_ekubo_net_of_gas_millibps",
        "fluid_beats_ekubo_gross",
        "fluid_beats_ekubo_net_of_gas",
        "ekubo_depth_cliff_detected",
    }
)

_ADAPTER_VERDICT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "verdict",
        "decision_basis",
        "ekubo_baseline_available",
        "crossover_size_eth",
        "crossover_size_gross_eth",
        "crossover_size_net_of_gas_eth",
        "fluid_wins_gross_sizes_eth",
        "fluid_wins_net_of_gas_sizes_eth",
        "ekubo_depth_cliff_sizes_eth",
        "total_available_wsteth_wei",
        "meets_min_available_wsteth_capacity",
        "eip170_executor_remaining_bytes",
        "eip170_bytecode_margin_protected",
    }
)

_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "ladder_count",
        "fluid_quotable_count",
        "ekubo_quotable_count",
        "max_fluid_quotable_size_eth",
        "max_ekubo_quotable_size_eth",
        "total_available_wsteth_wei",
        "total_available_eth_wei",
        "fee_pips",
        "max_size_fluid_price_impact_vs_1eth_bps",
        "max_size_fluid_price_impact_vs_1eth_millibps",
        "crossover_size_eth",
        "crossover_size_gross_eth",
        "ekubo_depth_cliff_count",
        "max_fluid_minus_ekubo_gross_bps",
        "max_fluid_minus_ekubo_gross_millibps",
        "verdict",
    }
)

_SNAPSHOT_REQUIRED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "block_number",
        "block_hash",
        "parent_hash",
        "block_timestamp",
        "base_fee_wei",
        "steth_per_token_wad",
        "size_ladder_eth",
        "fluid_pool",
        "quotes_by_size_eth",
    }
)

_SNAPSHOT_FLUID_POOL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "pool_address",
        "token0_address",
        "token1_address",
        "fee_pips",
        "center_price_1e27",
        "col_reserves",
        "debt_reserves",
        "limits",
    }
)

_SNAPSHOT_QUOTE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "input_amount_wei",
        "quotable",
        "fluid_wsteth_out_wei",
        "quote_unavailable_reason",
        "revert_selector",
    }
)


# ---------------------------------------------------------------------------
# Strict pure-integer validation helpers
# ---------------------------------------------------------------------------


def _locked_non_authority_fields() -> dict[str, Any]:
    return {
        "rpc_cost_usd_micros": 0,
        "shadow_only": True,
        "observation_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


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
        for flag in (
            "execution_eligible",
            "release_permitted",
            "promotion_evaluated",
            "counts_toward_direct_5bps_gate",
        ):
            if flag in obj and obj[flag] is not False:
                return True
        if "shadow_only" in obj and obj["shadow_only"] is not True:
            return True
        if "observation_only" in obj and obj["observation_only"] is not True:
            return True
        if "rpc_cost_usd_micros" in obj and (
            type(obj["rpc_cost_usd_micros"]) is not int or obj["rpc_cost_usd_micros"] != 0
        ):
            return True
        return any(_has_unlocked_nested_authority(child) for child in obj.values())
    if isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(child) for child in obj)
    return False


def _is_nonneg_int(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_pos_int(value: object) -> bool:
    return type(value) is int and value >= 1


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _is_opt_sha256(value: object) -> bool:
    return value is None or _is_sha256(value)


def _is_lower_addr(value: object) -> bool:
    return (
        type(value) is str and _LOWER_ADDR_RE.fullmatch(value) is not None and value != ZERO_ADDRESS
    )


def _is_lower_hash32(value: object) -> bool:
    return (
        type(value) is str
        and _LOWER_HASH32_RE.fullmatch(value) is not None
        and value != ZERO_HASH32
    )


def _is_lower_selector(value: object) -> bool:
    return type(value) is str and _LOWER_SELECTOR_RE.fullmatch(value) is not None


def _is_nonneg_dec_str(value: object) -> bool:
    return type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None


def _is_pos_dec_str(value: object) -> bool:
    return type(value) is str and _POS_DEC_RE.fullmatch(value) is not None


def _is_signed_dec_str(value: object) -> bool:
    return type(value) is str and _SIGNED_DEC_RE.fullmatch(value) is not None


def _is_valid_redacted_https_url(value: object) -> bool:
    if type(value) is not str or not value.startswith("https://"):
        return False
    if any(ch.isspace() or ord(ch) < 32 or ch in "?#@" for ch in value):
        return False
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname:
        return False
    try:
        _ = parts.port
    except ValueError:
        return False
    return True


def _parse_uint256_input(
    value: object,
    label: str,
    *,
    allow_zero: bool = True,
    max_value: int = UINT256_MAX,
) -> int:
    if type(value) is int:
        parsed = value
    elif type(value) is str and _NONNEG_DEC_RE.fullmatch(value) is not None:
        parsed = int(value, 10)
    else:
        raise ValueError(f"{label} must be a non-negative integer or canonical base-10 string")
    if parsed < 0 or parsed > max_value:
        raise ValueError(f"{label} out of allowed range 0..{max_value}: {parsed}")
    if not allow_zero and parsed == 0:
        raise ValueError(f"{label} must be positive")
    return parsed


def _parse_strict_int(
    value: object,
    label: str,
    *,
    min_value: int = 0,
    max_value: int = UINT64_MAX,
) -> int:
    if type(value) is not int or not (min_value <= value <= max_value):
        raise ValueError(f"{label} must be an integer in {min_value}..{max_value}, got {value!r}")
    return value


def validate_size_ladder_eth(size_ladder_eth: Sequence[int]) -> tuple[int, ...]:
    """Validate strictly-increasing positive whole-ETH ladder sizes."""
    if not isinstance(size_ladder_eth, Sequence) or isinstance(size_ladder_eth, str | bytes):
        raise ValueError("size_ladder_eth must be a sequence of positive integers")
    if not (MIN_LADDER_LEN <= len(size_ladder_eth) <= MAX_LADDER_LEN):
        raise ValueError(
            f"size_ladder_eth length must be in {MIN_LADDER_LEN}..{MAX_LADDER_LEN}, "
            f"got {len(size_ladder_eth)}"
        )
    out: list[int] = []
    prev = 0
    for idx, item in enumerate(size_ladder_eth):
        val = _parse_strict_int(
            item,
            f"size_ladder_eth[{idx}]",
            min_value=1,
            max_value=MAX_LADDER_SIZE_ETH,
        )
        if val <= prev:
            raise ValueError("size_ladder_eth must be strictly increasing with no duplicates")
        out.append(val)
        prev = val
    return tuple(out)


def compute_probe_binding_sha256(
    *,
    chain_id: int,
    block_number: int,
    block_hash: str,
    parent_hash: str,
    wsteth_pools_sha256: str | None,
    size_ladder_eth: Sequence[int],
    fluid_vs_ekubo_gas_delta: int,
) -> str:
    """Compute canonical provenance binding digest across block, pool, baseline, and ladder."""
    payload = {
        "chain_id": chain_id,
        "block_number": block_number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "fluid_pool_address": FLUID_WSTETH_ETH_POOL_ADDRESS,
        "fluid_dex_reserves_resolver2_address": FLUID_DEX_RESERVES_RESOLVER2_ADDRESS,
        "wsteth_pools_sha256": wsteth_pools_sha256,
        "size_ladder_eth": list(size_ladder_eth),
        "fluid_vs_ekubo_gas_delta": fluid_vs_ekubo_gas_delta,
    }
    return sha256_hex(canonical_json(payload))


# ---------------------------------------------------------------------------
# Canonical 2-RPC Single-Batch Multicall3.aggregate3 Codec
# ---------------------------------------------------------------------------


def encode_get_block_hash_calldata(block_number: int) -> bytes:
    """Encode ``Multicall3.getBlockHash(uint256)`` calldata (36 bytes)."""
    num = _parse_strict_int(block_number, "block_number", min_value=0, max_value=UINT64_MAX)
    return SEL_GET_BLOCK_HASH + abi_encode(["uint256"], [num])


def encode_get_pool_reserves_adjusted_calldata(
    pool_address: str = FLUID_WSTETH_ETH_POOL_ADDRESS,
) -> bytes:
    """Encode ``FluidDexReservesResolver2.getPoolReservesAdjusted(address)`` calldata (36 B)."""
    if not _is_lower_addr(pool_address):
        raise ValueError(f"pool_address must be a non-zero lowercase hex address: {pool_address!r}")
    return SEL_GET_POOL_RESERVES_ADJUSTED + abi_encode(["address"], [pool_address])


def encode_fluid_swap_in_calldata(
    *,
    swap0to1: bool,
    amount_in_wei: int,
    amount_out_min_wei: int = 0,
    to: str = BURN_SIM_RECIPIENT_ADDRESS,
) -> bytes:
    """Encode Fluid DEX T1 ``swapIn(bool,uint256,uint256,address)`` calldata (132 bytes)."""
    if type(swap0to1) is not bool:
        raise TypeError("swap0to1 must be a strict bool")
    amt_in = _parse_uint256_input(amount_in_wei, "amount_in_wei", allow_zero=False)
    amt_min = _parse_uint256_input(amount_out_min_wei, "amount_out_min_wei", allow_zero=True)
    if not _is_lower_addr(to):
        raise ValueError(f"to must be a non-zero lowercase hex address: {to!r}")
    return SEL_FLUID_SWAP_IN + abi_encode(
        ["bool", "uint256", "uint256", "address"],
        [swap0to1, amt_in, amt_min, to],
    )


def _decode_uint256_word(data: bytes, label: str) -> int:
    if len(data) != 32:
        raise ElMulticallDecodeError(f"{label} must return exactly 32 bytes, got {len(data)}")
    return int.from_bytes(data, "big")


def _decode_hash32_word(data: bytes, label: str) -> str:
    if len(data) != 32:
        raise ElMulticallDecodeError(f"{label} must return exactly 32 bytes, got {len(data)}")
    return "0x" + data.hex()


def _verify_multicall3_guards(
    results: Sequence[tuple[bool, bytes]],
    *,
    expected_block_number: int,
    expected_parent_hash: str,
) -> None:
    if len(results) < 3:
        raise ElMulticallDecodeError("fluid_single_batch missing Multicall3 guard subcalls")
    for idx, name in (
        (0, "getChainId"),
        (1, "getBlockNumber"),
        (2, "getBlockHash(N-1)"),
    ):
        if results[idx][0] is not True:
            raise ElMulticallDecodeError(f"fluid_single_batch guard {name} reverted")

    chain_id = _decode_uint256_word(results[0][1], "fluid_single_batch.getChainId")
    if chain_id != CHAIN_ID:
        raise ElMulticallDecodeError(
            f"fluid_single_batch chain_id mismatch: got {chain_id}, expected {CHAIN_ID}"
        )
    mc_block = _decode_uint256_word(results[1][1], "fluid_single_batch.getBlockNumber")
    if mc_block != expected_block_number:
        raise ElMulticallDecodeError(
            f"fluid_single_batch block_number drift: multicall={mc_block}, "
            f"header={expected_block_number}"
        )
    mc_parent = _decode_hash32_word(results[2][1], "fluid_single_batch.getBlockHash")
    if mc_parent != expected_parent_hash:
        raise ElMulticallDecodeError(
            f"fluid_single_batch parent_hash drift/reorg: multicall={mc_parent}, "
            f"header={expected_parent_hash}"
        )


def decode_fluid_pool_reserves_adjusted(raw_bytes: bytes) -> dict[str, Any]:
    """Decode and strictly verify 27 x 32-byte words from ``getPoolReservesAdjusted(POOL)``."""
    if not isinstance(raw_bytes, bytes) or len(raw_bytes) != RESOLVER_RETURN_BYTES:
        actual = len(raw_bytes) if isinstance(raw_bytes, bytes) else type(raw_bytes).__name__
        raise ElMulticallDecodeError(
            f"FluidDexReservesResolver2.getPoolReservesAdjusted must return exactly "
            f"{RESOLVER_RETURN_BYTES} bytes ({RESOLVER_WORD_COUNT} words), got {actual}"
        )

    words = [raw_bytes[i * 32 : (i + 1) * 32] for i in range(RESOLVER_WORD_COUNT)]
    pool_addr = decode_address_word(words[0], "FluidDexReservesResolver2.pool")
    token0_addr = decode_address_word(words[1], "FluidDexReservesResolver2.token0")
    token1_addr = decode_address_word(words[2], "FluidDexReservesResolver2.token1")

    if pool_addr != FLUID_WSTETH_ETH_POOL_ADDRESS:
        raise ElMulticallDecodeError(
            f"Fluid pool address mismatch: got {pool_addr}, "
            f"expected {FLUID_WSTETH_ETH_POOL_ADDRESS}"
        )
    if token0_addr != WSTETH_ADDRESS or token1_addr != ETH_SENTINEL_ADDRESS:
        raise ElMulticallDecodeError(
            f"Fluid token pair identity mismatch: got ({token0_addr}, {token1_addr}), "
            f"expected ({WSTETH_ADDRESS}, {ETH_SENTINEL_ADDRESS})"
        )

    fee_pips = int.from_bytes(words[3], "big")
    if fee_pips >= PIPS_SCALE:
        raise ElMulticallDecodeError(
            f"Fluid fee_pips out of 1e6 scale range (< {PIPS_SCALE}): {fee_pips}"
        )
    center_price_1e27 = int.from_bytes(words[4], "big")
    if center_price_1e27 == 0:
        raise ElMulticallDecodeError("Fluid center_price_1e27 must be positive")

    col_reserves = {
        "token0_real_reserves_1e12": str(int.from_bytes(words[5], "big")),
        "token1_real_reserves_1e12": str(int.from_bytes(words[6], "big")),
        "token0_imaginary_reserves_1e12": str(int.from_bytes(words[7], "big")),
        "token1_imaginary_reserves_1e12": str(int.from_bytes(words[8], "big")),
    }
    debt_reserves = {
        "token0_debt_1e12": str(int.from_bytes(words[9], "big")),
        "token1_debt_1e12": str(int.from_bytes(words[10], "big")),
        "token0_real_reserves_1e12": str(int.from_bytes(words[11], "big")),
        "token1_real_reserves_1e12": str(int.from_bytes(words[12], "big")),
        "token0_imaginary_reserves_1e12": str(int.from_bytes(words[13], "big")),
        "token1_imaginary_reserves_1e12": str(int.from_bytes(words[14], "big")),
    }

    def _decode_limit(offset: int, label: str) -> dict[str, Any]:
        available = int.from_bytes(words[offset], "big")
        expands_to = int.from_bytes(words[offset + 1], "big")
        duration_s = int.from_bytes(words[offset + 2], "big")
        if duration_s > UINT64_MAX:
            raise ElMulticallDecodeError(f"Fluid {label}.expand_duration_s exceeds uint64")
        return {
            "available_wei": str(available),
            "expands_to_wei": str(expands_to),
            "expand_duration_s": duration_s,
        }

    limits = {
        "withdrawable_token0": _decode_limit(15, "withdrawable_token0"),
        "withdrawable_token1": _decode_limit(18, "withdrawable_token1"),
        "borrowable_token0": _decode_limit(21, "borrowable_token0"),
        "borrowable_token1": _decode_limit(24, "borrowable_token1"),
    }

    return {
        "pool_address": pool_addr,
        "token0_address": token0_addr,
        "token1_address": token1_addr,
        "fee_pips": fee_pips,
        "center_price_1e27": str(center_price_1e27),
        "col_reserves": col_reserves,
        "debt_reserves": debt_reserves,
        "limits": limits,
    }


def decode_fluid_swap_in_result(
    *,
    success: bool,
    return_data: bytes,
    input_amount_wei: int,
    label: str,
) -> dict[str, Any]:
    """Parse zero-value Fluid ``swapIn`` subcall result, strictly verifying ``0xb3bfda99``.

    Fluid DEX T1 intentionally reverts zero-value ``swapIn(false, amountIn, 0, dead)`` with
    ``FluidDexSwapResult(uint256)`` (selector ``0xb3bfda99``, exactly 36 bytes). A ``success=True``
    return violates the zero-value invariant and fails closed with ``ElMulticallDecodeError``.
    Other revert selectors (e.g., out-of-depth / limit exceeded) are recorded as unquotable
    without ever fabricating a quote.
    """
    if type(success) is not bool:
        raise ElMulticallDecodeError(f"{label}: success flag must be a strict bool")
    if not isinstance(return_data, bytes):
        raise ElMulticallDecodeError(f"{label}: return_data must be bytes")
    amt_in = _parse_uint256_input(input_amount_wei, f"{label}.input_amount_wei", allow_zero=False)

    if success is True:
        raise ElMulticallDecodeError(
            f"{label}: zero-value Fluid swapIn unexpectedly succeeded instead of reverting "
            f"with FluidDexSwapResult(uint256) ({SEL_FLUID_DEX_SWAP_RESULT_HEX})"
        )

    if len(return_data) < 4:
        return {
            "input_amount_wei": str(amt_in),
            "quotable": False,
            "fluid_wsteth_out_wei": None,
            "quote_unavailable_reason": QUOTE_UNAVAILABLE_EMPTY_REVERT,
            "revert_selector": None,
        }

    selector = return_data[:4]
    selector_hex = "0x" + selector.hex()
    if selector != SEL_FLUID_DEX_SWAP_RESULT:
        return {
            "input_amount_wei": str(amt_in),
            "quotable": False,
            "fluid_wsteth_out_wei": None,
            "quote_unavailable_reason": QUOTE_UNAVAILABLE_OTHER_REVERT_SELECTOR,
            "revert_selector": selector_hex,
        }

    if len(return_data) != FLUID_SWAP_RESULT_RETURN_BYTES:
        return {
            "input_amount_wei": str(amt_in),
            "quotable": False,
            "fluid_wsteth_out_wei": None,
            "quote_unavailable_reason": QUOTE_UNAVAILABLE_MALFORMED_RESULT_LEN,
            "revert_selector": SEL_FLUID_DEX_SWAP_RESULT_HEX,
        }

    wsteth_out = int.from_bytes(return_data[4:36], "big")
    if wsteth_out == 0:
        return {
            "input_amount_wei": str(amt_in),
            "quotable": False,
            "fluid_wsteth_out_wei": None,
            "quote_unavailable_reason": QUOTE_UNAVAILABLE_ZERO_OUT,
            "revert_selector": SEL_FLUID_DEX_SWAP_RESULT_HEX,
        }

    return {
        "input_amount_wei": str(amt_in),
        "quotable": True,
        "fluid_wsteth_out_wei": str(wsteth_out),
        "quote_unavailable_reason": None,
        "revert_selector": SEL_FLUID_DEX_SWAP_RESULT_HEX,
    }


def build_fluid_wsteth_single_batch_calls(
    *,
    pinned_block_number: int,
    size_ladder_eth: Sequence[int] = DEFAULT_SIZE_LADDER_ETH,
) -> list[tuple[str, bool, bytes]]:
    """Build single-batch 2-RPC ``Multicall3.aggregate3`` subcalls for Fluid DEX Pool #1."""
    block_num = _parse_strict_int(
        pinned_block_number, "pinned_block_number", min_value=1, max_value=UINT64_MAX
    )
    ladder = validate_size_ladder_eth(size_ladder_eth)
    calls: list[tuple[str, bool, bytes]] = [
        (MULTICALL3_ADDRESS, False, SEL_GET_CHAIN_ID),
        (MULTICALL3_ADDRESS, False, SEL_GET_BLOCK_NUMBER),
        (MULTICALL3_ADDRESS, False, encode_get_block_hash_calldata(block_num - 1)),
        (
            FLUID_DEX_RESERVES_RESOLVER2_ADDRESS,
            False,
            encode_get_pool_reserves_adjusted_calldata(FLUID_WSTETH_ETH_POOL_ADDRESS),
        ),
        (WSTETH_ADDRESS, False, SEL_STETH_PER_TOKEN),
    ]
    calls.extend(
        (
            FLUID_WSTETH_ETH_POOL_ADDRESS,
            True,
            encode_fluid_swap_in_calldata(
                swap0to1=False,
                amount_in_wei=size_eth * WAD,
                amount_out_min_wei=0,
                to=BURN_SIM_RECIPIENT_ADDRESS,
            ),
        )
        for size_eth in ladder
    )
    return calls


def encode_fluid_wsteth_single_batch_calldata(
    *,
    pinned_block_number: int,
    size_ladder_eth: Sequence[int] = DEFAULT_SIZE_LADDER_ETH,
) -> str:
    """Encode single-batch 2-RPC ``Multicall3.aggregate3`` 0x-prefixed hex calldata."""
    return encode_aggregate3_calldata(
        build_fluid_wsteth_single_batch_calls(
            pinned_block_number=pinned_block_number,
            size_ladder_eth=size_ladder_eth,
        )
    )


def decode_fluid_wsteth_single_batch_result(
    raw_result: object,
    *,
    expected_block_number: int,
    expected_parent_hash: str,
    size_ladder_eth: Sequence[int] = DEFAULT_SIZE_LADDER_ETH,
) -> dict[str, Any]:
    """Decode and fail-closed verify single-batch Fluid Pool #1 reserves, oracle, and quotes."""
    block_num = _parse_strict_int(
        expected_block_number, "expected_block_number", min_value=1, max_value=UINT64_MAX
    )
    if not _is_lower_hash32(expected_parent_hash):
        raise ValueError("expected_parent_hash must be a non-zero lowercase 32-byte hash")
    ladder = validate_size_ladder_eth(size_ladder_eth)

    expected_count = 5 + len(ladder)
    results = decode_aggregate3_return(raw_result, expected_count)
    _verify_multicall3_guards(
        results,
        expected_block_number=block_num,
        expected_parent_hash=expected_parent_hash,
    )

    if results[3][0] is not True:
        raise ElMulticallDecodeError("FluidDexReservesResolver2.getPoolReservesAdjusted reverted")
    fluid_pool = decode_fluid_pool_reserves_adjusted(results[3][1])

    if results[4][0] is not True:
        raise ElMulticallDecodeError("wstETH.stEthPerToken() reverted")
    steth_rate = _decode_uint256_word(results[4][1], "wstETH.stEthPerToken")
    if steth_rate == 0:
        raise ElMulticallDecodeError("wstETH.stEthPerToken() returned 0")

    quotes_by_size: dict[str, dict[str, Any]] = {}
    for offset, size_eth in enumerate(ladder):
        success, data = results[5 + offset]
        quotes_by_size[str(size_eth)] = decode_fluid_swap_in_result(
            success=success,
            return_data=data,
            input_amount_wei=size_eth * WAD,
            label=f"{FLUID_WSTETH_ETH_POOL_KEY}.swapIn({size_eth}ETH)",
        )

    return {
        "steth_per_token_wad": steth_rate,
        "fluid_pool": fluid_pool,
        "quotes_by_size_eth": quotes_by_size,
    }


# ---------------------------------------------------------------------------
# Optional 0-RPC Ekubo ETH/wstETH Head-to-Head Exact-Input Bisection
# ---------------------------------------------------------------------------


def _extract_verified_ekubo_wsteth_pool(
    wsteth_pools_doc: Mapping[str, Any],
) -> tuple[Mapping[str, Any], tuple[Mapping[str, Any], ...], int, int, str, str, str, str]:
    """Fail-closed verify ``oasis.reth-wsteth-pools-snapshot.v1`` and extract Ekubo ETH/wstETH."""
    oracle = parse_wsteth_pools_snapshot(wsteth_pools_doc, verify_report_sha256=True)
    block_number = _parse_strict_int(
        wsteth_pools_doc.get("block_number"),
        "wsteth_pools.block_number",
        min_value=1,
        max_value=UINT64_MAX,
    )
    block_hash = wsteth_pools_doc.get("block_hash")
    if not _is_lower_hash32(block_hash):
        raise ValueError("wsteth_pools.block_hash must be a non-zero lowercase 32-byte hash")

    ek_pool = oracle._ekubo_pool
    if ek_pool is None:
        raise ValueError("wsteth_pools missing verified Ekubo ETH/wstETH pool state")
    ek_ticks = oracle._ekubo_ticks
    max_ticks = oracle._max_ticks_per_pool

    pool_id = ek_pool.get("pool_id")
    venue = ek_pool.get("venue")
    if type(pool_id) is not str or not pool_id or type(venue) is not str or not venue:
        raise ValueError("wsteth_pools Ekubo pool missing canonical pool_id or venue")

    return (
        ek_pool,
        ek_ticks,
        max_ticks,
        block_number,
        str(block_hash),
        oracle.source_sha256,
        pool_id,
        venue,
    )


def quote_ekubo_eth_wsteth_exact_in(
    ekubo_pool_state: Mapping[str, Any],
    ekubo_ticks: Sequence[Mapping[str, Any]],
    eth_in_wei: int,
    *,
    max_ticks: int,
) -> dict[str, Any]:
    """Exact pure-integer bisection over ``quote_ekubo_eth_wsteth_exact_out`` for ``<= eth_in``.

    Returns the exact maximum ``wsteth_out_wei`` fillable on Ekubo ``ETH/wstETH`` within
    ``eth_in_wei`` ETH along with ``ekubo_eth_consumed_wei``, ``ekubo_ticks_crossed``,
    ``ekubo_depth_exhausted``, and ``ekubo_boundary_status``. When Ekubo's verified tick window
    terminates at a liquidity cliff before consuming the full ``eth_in_wei``, reports the exact
    cliff ceiling output with ``ekubo_depth_exhausted=True`` rather than fabricating liquidity.
    """
    dx_eth = _parse_uint256_input(eth_in_wei, "eth_in_wei", allow_zero=False)

    def _eval(wsteth_out: int) -> dict[str, Any]:
        return quote_ekubo_eth_wsteth_exact_out(
            ekubo_pool_state,
            ekubo_ticks,
            wsteth_out,
            max_ticks=max_ticks,
        )

    q1 = _eval(1)
    if (
        q1.get("status") != "quoted"
        or type(q1.get("eth_in_wei")) is not int
        or int(q1["eth_in_wei"]) > dx_eth
    ):
        status_str = str(q1.get("status")) if q1.get("status") != "quoted" else "eth_in_below_1wei"
        return {
            "ekubo_quotable": False,
            "ekubo_wsteth_out_wei": None,
            "ekubo_eth_consumed_wei": None,
            "ekubo_ticks_crossed": None,
            "ekubo_depth_exhausted": True,
            "ekubo_boundary_status": status_str,
        }

    lo = 1
    best_q = q1
    hi = max(2, dx_eth)
    q_hi = _eval(hi)
    while (
        q_hi.get("status") == "quoted"
        and type(q_hi.get("eth_in_wei")) is int
        and int(q_hi["eth_in_wei"]) <= dx_eth
    ):
        lo = hi
        best_q = q_hi
        if hi >= (1 << 124):
            break
        hi *= 2
        q_hi = _eval(hi)

    while hi - lo > 1:
        mid = (lo + hi) // 2
        qm = _eval(mid)
        if (
            qm.get("status") == "quoted"
            and type(qm.get("eth_in_wei")) is int
            and int(qm["eth_in_wei"]) <= dx_eth
        ):
            lo = mid
            best_q = qm
        else:
            hi = mid

    q_next = _eval(lo + 1)
    exhausted = q_next.get("status") != "quoted"
    boundary_status = str(q_next.get("status")) if exhausted else None

    return {
        "ekubo_quotable": True,
        "ekubo_wsteth_out_wei": lo,
        "ekubo_eth_consumed_wei": int(best_q["eth_in_wei"]),
        "ekubo_ticks_crossed": int(best_q["ticks_crossed"]),
        "ekubo_depth_exhausted": exhausted,
        "ekubo_boundary_status": boundary_status,
    }


# ---------------------------------------------------------------------------
# Snapshot validation, analytics, EIP-170 verdict, and report builder
# ---------------------------------------------------------------------------


def _validate_rpc_evidence(
    rpc_evidence: Sequence[Mapping[str, Any]],
    *,
    capture_mode: str,
    el_requests_used: int,
) -> list[dict[str, Any]]:
    if not isinstance(rpc_evidence, Sequence) or isinstance(rpc_evidence, str | bytes):
        raise ValueError("rpc_evidence must be a sequence")
    cleaned: list[dict[str, Any]] = []
    for idx, entry in enumerate(rpc_evidence):
        if not isinstance(entry, Mapping) or set(entry) != _RPC_EVIDENCE_KEYS:
            raise ValueError(f"rpc_evidence[{idx}] has invalid keys")
        call_id = _parse_strict_int(
            entry["id"], f"rpc_evidence[{idx}].id", min_value=1, max_value=MAX_LIVE_PROBE_REQUESTS
        )
        if call_id != idx + 1:
            raise ValueError(f"rpc_evidence[{idx}].id must be contiguous 1..N")
        stage = entry["stage"]
        method = entry["method"]
        if type(stage) is not str or not stage:
            raise ValueError(f"rpc_evidence[{idx}].stage must be non-empty string")
        if method not in ALLOWED_PROBE_RPC_METHODS:
            raise ValueError(f"rpc_evidence[{idx}].method not allowed: {method!r}")
        status_code = _parse_strict_int(
            entry["status_code"], f"rpc_evidence[{idx}].status_code", min_value=200, max_value=200
        )
        req_sha = entry["request_sha256"]
        resp_sha = entry["response_sha256"]
        if not _is_sha256(req_sha) or not _is_sha256(resp_sha):
            raise ValueError(f"rpc_evidence[{idx}] SHA-256 fields must be lowercase 64-hex")
        cleaned.append(
            {
                "id": call_id,
                "stage": stage,
                "method": method,
                "status_code": status_code,
                "request_sha256": str(req_sha),
                "response_sha256": str(resp_sha),
            }
        )

    if capture_mode == CAPTURE_MODE_OFFLINE_SNAPSHOT:
        if el_requests_used != 0 or cleaned:
            raise ValueError("offline_snapshot mode requires el_requests_used == 0 and no evidence")
    else:
        if el_requests_used != len(cleaned):
            raise ValueError("el_requests_used must equal len(rpc_evidence)")
        observed_seq = tuple((e["stage"], e["method"]) for e in cleaned)
        if observed_seq != LIVE_EVIDENCE_STAGE_SEQUENCE_2RPC:
            raise ValueError(f"live_el_probe evidence stage sequence invalid: {observed_seq!r}")
    return cleaned


def _parse_col_reserves(raw: object, label: str) -> dict[str, int]:
    if not isinstance(raw, Mapping) or set(raw) != _COL_RESERVES_KEYS:
        raise ValueError(f"{label} must have exact col_reserves keys")
    return {key: _parse_uint256_input(raw[key], f"{label}.{key}") for key in _COL_RESERVES_KEYS}


def _parse_debt_reserves(raw: object, label: str) -> dict[str, int]:
    if not isinstance(raw, Mapping) or set(raw) != _DEBT_RESERVES_KEYS:
        raise ValueError(f"{label} must have exact debt_reserves keys")
    return {key: _parse_uint256_input(raw[key], f"{label}.{key}") for key in _DEBT_RESERVES_KEYS}


def _parse_token_limit(raw: object, label: str) -> dict[str, int]:
    if not isinstance(raw, Mapping) or set(raw) != _TOKEN_LIMIT_KEYS:
        raise ValueError(f"{label} must have exact token limit keys")
    return {
        "available_wei": _parse_uint256_input(raw["available_wei"], f"{label}.available_wei"),
        "expands_to_wei": _parse_uint256_input(raw["expands_to_wei"], f"{label}.expands_to_wei"),
        "expand_duration_s": _parse_strict_int(
            raw["expand_duration_s"],
            f"{label}.expand_duration_s",
            min_value=0,
            max_value=UINT64_MAX,
        ),
    }


def _parse_limits(raw: object, label: str) -> dict[str, dict[str, int]]:
    if not isinstance(raw, Mapping) or set(raw) != _LIMITS_KEYS:
        raise ValueError(f"{label} must have exact limits keys")
    return {key: _parse_token_limit(raw[key], f"{label}.{key}") for key in _LIMITS_KEYS}


def _validate_revert_selector_invariant(
    *,
    quotable: bool,
    reason: object,
    revert_selector: object,
    label: str,
) -> tuple[str | None, str | None]:
    if quotable:
        if reason is not None:
            raise ValueError(f"{label}: quotable row must have quote_unavailable_reason == None")
        if revert_selector != SEL_FLUID_DEX_SWAP_RESULT_HEX:
            raise ValueError(
                f"{label}: quotable row must have revert_selector == "
                f"{SEL_FLUID_DEX_SWAP_RESULT_HEX!r}"
            )
        return None, SEL_FLUID_DEX_SWAP_RESULT_HEX

    if reason not in QUOTE_UNAVAILABLE_REASONS:
        raise ValueError(f"{label}: invalid quote_unavailable_reason {reason!r}")
    reason_str = str(reason)
    if reason_str in {QUOTE_UNAVAILABLE_ZERO_OUT, QUOTE_UNAVAILABLE_MALFORMED_RESULT_LEN}:
        if revert_selector != SEL_FLUID_DEX_SWAP_RESULT_HEX:
            raise ValueError(
                f"{label}: {reason_str} requires revert_selector == "
                f"{SEL_FLUID_DEX_SWAP_RESULT_HEX!r}"
            )
        return reason_str, SEL_FLUID_DEX_SWAP_RESULT_HEX
    if reason_str == QUOTE_UNAVAILABLE_OTHER_REVERT_SELECTOR:
        if (
            not _is_lower_selector(revert_selector)
            or revert_selector == SEL_FLUID_DEX_SWAP_RESULT_HEX
        ):
            raise ValueError(
                f"{label}: {reason_str} requires a non-{SEL_FLUID_DEX_SWAP_RESULT_HEX} selector"
            )
        return reason_str, str(revert_selector)
    if revert_selector is not None:
        raise ValueError(f"{label}: {reason_str} requires revert_selector == None")
    return reason_str, None


def _parse_and_validate_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(snapshot, Mapping):
        raise ValueError("snapshot must be a JSON object")
    if _contains_float(snapshot):
        raise ValueError("snapshot contains floating-point values; strict integers only")
    if _has_unlocked_nested_authority(snapshot):
        raise ValueError("snapshot contains an unlocked authority flag")
    if set(snapshot) != _SNAPSHOT_REQUIRED_KEYS:
        raise ValueError(
            f"snapshot keys mismatch: expected {sorted(_SNAPSHOT_REQUIRED_KEYS)}, "
            f"got {sorted(snapshot)}"
        )

    chain_id = _parse_strict_int(snapshot["chain_id"], "snapshot.chain_id", min_value=1)
    if chain_id != CHAIN_ID:
        raise ValueError(f"snapshot.chain_id must be {CHAIN_ID}, got {chain_id}")
    block_number = _parse_strict_int(
        snapshot["block_number"], "snapshot.block_number", min_value=1, max_value=UINT64_MAX
    )
    block_hash = snapshot["block_hash"]
    parent_hash = snapshot["parent_hash"]
    if not _is_lower_hash32(block_hash) or not _is_lower_hash32(parent_hash):
        raise ValueError(
            "snapshot block_hash and parent_hash must be non-zero lowercase 32-byte hex"
        )
    if block_hash == parent_hash:
        raise ValueError("snapshot block_hash cannot equal parent_hash")
    block_timestamp = _parse_strict_int(
        snapshot["block_timestamp"],
        "snapshot.block_timestamp",
        min_value=1,
        max_value=UINT64_MAX,
    )
    base_fee_wei = _parse_uint256_input(snapshot["base_fee_wei"], "snapshot.base_fee_wei")
    steth_rate = _parse_uint256_input(
        snapshot["steth_per_token_wad"],
        "snapshot.steth_per_token_wad",
        allow_zero=False,
    )
    size_ladder = validate_size_ladder_eth(snapshot["size_ladder_eth"])

    raw_pool = snapshot["fluid_pool"]
    if not isinstance(raw_pool, Mapping) or set(raw_pool) != _SNAPSHOT_FLUID_POOL_KEYS:
        raise ValueError("snapshot.fluid_pool has invalid keys")
    if raw_pool["pool_address"] != FLUID_WSTETH_ETH_POOL_ADDRESS:
        raise ValueError(f"snapshot.fluid_pool.pool_address mismatch: {raw_pool['pool_address']!r}")
    if raw_pool["token0_address"] != WSTETH_ADDRESS:
        raise ValueError(
            f"snapshot.fluid_pool.token0_address mismatch: {raw_pool['token0_address']!r}"
        )
    if raw_pool["token1_address"] != ETH_SENTINEL_ADDRESS:
        raise ValueError(
            f"snapshot.fluid_pool.token1_address mismatch: {raw_pool['token1_address']!r}"
        )
    fee_pips = _parse_strict_int(
        raw_pool["fee_pips"], "snapshot.fluid_pool.fee_pips", min_value=0, max_value=PIPS_SCALE - 1
    )
    center_price_1e27 = _parse_uint256_input(
        raw_pool["center_price_1e27"], "snapshot.fluid_pool.center_price_1e27", allow_zero=False
    )
    col_reserves = _parse_col_reserves(raw_pool["col_reserves"], "snapshot.fluid_pool.col_reserves")
    debt_reserves = _parse_debt_reserves(
        raw_pool["debt_reserves"], "snapshot.fluid_pool.debt_reserves"
    )
    limits = _parse_limits(raw_pool["limits"], "snapshot.fluid_pool.limits")

    raw_quotes = snapshot["quotes_by_size_eth"]
    expected_size_keys = {str(s) for s in size_ladder}
    if not isinstance(raw_quotes, Mapping) or set(raw_quotes) != expected_size_keys:
        raise ValueError("snapshot.quotes_by_size_eth keys must match size_ladder_eth")

    parsed_quotes: dict[int, dict[str, Any]] = {}
    for size_eth in size_ladder:
        label = f"snapshot.quotes_by_size_eth[{size_eth}]"
        rq = raw_quotes[str(size_eth)]
        if not isinstance(rq, Mapping) or set(rq) != _SNAPSHOT_QUOTE_KEYS:
            raise ValueError(f"{label} has invalid keys")
        expected_in = size_eth * WAD
        parsed_in = _parse_uint256_input(
            rq["input_amount_wei"], f"{label}.input_amount_wei", allow_zero=False
        )
        if parsed_in != expected_in:
            raise ValueError(f"{label}.input_amount_wei ({parsed_in}) != expected ({expected_in})")
        quotable = rq["quotable"]
        if type(quotable) is not bool:
            raise ValueError(f"{label}.quotable must be strict bool")
        reason_clean, sel_clean = _validate_revert_selector_invariant(
            quotable=quotable,
            reason=rq["quote_unavailable_reason"],
            revert_selector=rq["revert_selector"],
            label=label,
        )
        if quotable:
            wsteth_out: int | None = _parse_uint256_input(
                rq["fluid_wsteth_out_wei"], f"{label}.fluid_wsteth_out_wei", allow_zero=False
            )
        else:
            if rq["fluid_wsteth_out_wei"] is not None:
                raise ValueError(f"{label}: unquotable row must have fluid_wsteth_out_wei == None")
            wsteth_out = None

        parsed_quotes[size_eth] = {
            "input_amount_wei": expected_in,
            "quotable": quotable,
            "fluid_wsteth_out_wei": wsteth_out,
            "quote_unavailable_reason": reason_clean,
            "revert_selector": sel_clean,
        }

    return {
        "chain_id": chain_id,
        "block_number": block_number,
        "block_hash": str(block_hash),
        "parent_hash": str(parent_hash),
        "block_timestamp": block_timestamp,
        "base_fee_wei": base_fee_wei,
        "steth_per_token_wad": steth_rate,
        "size_ladder_eth": size_ladder,
        "fluid_pool": {
            "pool_address": FLUID_WSTETH_ETH_POOL_ADDRESS,
            "token0_address": WSTETH_ADDRESS,
            "token1_address": ETH_SENTINEL_ADDRESS,
            "fee_pips": fee_pips,
            "center_price_1e27": center_price_1e27,
            "col_reserves": col_reserves,
            "debt_reserves": debt_reserves,
            "limits": limits,
        },
        "quotes_by_size_eth": parsed_quotes,
    }


def _evaluate_ladder_row(
    *,
    size_eth: int,
    raw_fluid_quote: Mapping[str, Any],
    steth_per_token_wad: int,
    ref_1eth_fluid_out_wei: int | None,
    total_available_wsteth_wei: int,
    gas_delta_cost_wei: int,
    depth_cliff_bps_threshold: int,
    ekubo_quote: Mapping[str, Any] | None,
) -> dict[str, Any]:
    size_eth_wei = size_eth * WAD
    quotable = bool(raw_fluid_quote["quotable"])
    reason: str | None = raw_fluid_quote["quote_unavailable_reason"]
    revert_selector: str | None = raw_fluid_quote["revert_selector"]
    fluid_out: int | None = raw_fluid_quote["fluid_wsteth_out_wei"]

    fluid_eth_value_wei: int | None = None
    implied_eth_per_wsteth_wad: int | None = None
    spread_oracle_bps: int | None = None
    spread_oracle_millibps: int | None = None
    impact_1eth_bps: int | None = None
    impact_1eth_millibps: int | None = None
    cap_util_bps: int | None = None

    if quotable and fluid_out is not None:
        fluid_eth_value_wei = (fluid_out * steth_per_token_wad) // WAD
        implied_eth_per_wsteth_wad = (size_eth_wei * WAD) // fluid_out
        oracle_diff_wei = fluid_eth_value_wei - size_eth_wei
        spread_oracle_bps = (oracle_diff_wei * BPS_SCALE) // size_eth_wei
        spread_oracle_millibps = (oracle_diff_wei * MILLIBPS_SCALE) // size_eth_wei

        if ref_1eth_fluid_out_wei is not None:
            expected_zero_impact = size_eth * ref_1eth_fluid_out_wei
            shortfall = expected_zero_impact - fluid_out
            impact_1eth_bps = (shortfall * BPS_SCALE) // expected_zero_impact
            impact_1eth_millibps = (shortfall * MILLIBPS_SCALE) // expected_zero_impact

        if total_available_wsteth_wei > 0:
            cap_util_bps = (fluid_out * BPS_SCALE) // total_available_wsteth_wei

    ekubo_avail = ekubo_quote is not None
    ekubo_quotable: bool | None = None
    ekubo_out_wei: int | None = None
    ekubo_eth_consumed_wei: int | None = None
    ekubo_ticks_crossed: int | None = None
    ekubo_depth_exhausted: bool | None = None
    ekubo_boundary_status: str | None = None

    delta_wsteth_wei: int | None = None
    delta_gross_eth_wei: int | None = None
    delta_gross_bps: int | None = None
    delta_gross_millibps: int | None = None
    delta_net_eth_wei: int | None = None
    delta_net_bps: int | None = None
    delta_net_millibps: int | None = None
    beats_gross: bool | None = None
    beats_net: bool | None = None
    cliff_detected: bool | None = None

    if ekubo_quote is not None:
        ekubo_quotable = bool(ekubo_quote["ekubo_quotable"])
        ekubo_out_wei = ekubo_quote["ekubo_wsteth_out_wei"]
        ekubo_eth_consumed_wei = ekubo_quote["ekubo_eth_consumed_wei"]
        ekubo_ticks_crossed = ekubo_quote["ekubo_ticks_crossed"]
        ekubo_depth_exhausted = bool(ekubo_quote["ekubo_depth_exhausted"])
        ekubo_boundary_status = ekubo_quote["ekubo_boundary_status"]

        if quotable and fluid_out is not None and ekubo_quotable and ekubo_out_wei is not None:
            delta_wsteth_wei = fluid_out - ekubo_out_wei
            delta_gross_eth_wei = (delta_wsteth_wei * steth_per_token_wad) // WAD
            delta_gross_bps = (delta_wsteth_wei * BPS_SCALE) // ekubo_out_wei
            delta_gross_millibps = (delta_wsteth_wei * MILLIBPS_SCALE) // ekubo_out_wei
            delta_net_eth_wei = delta_gross_eth_wei - gas_delta_cost_wei
            delta_net_bps = (delta_net_eth_wei * BPS_SCALE) // size_eth_wei
            delta_net_millibps = (delta_net_eth_wei * MILLIBPS_SCALE) // size_eth_wei
            beats_gross = delta_wsteth_wei > 0
            beats_net = delta_net_eth_wei > 0
            cliff_detected = delta_gross_bps >= depth_cliff_bps_threshold

    return {
        "size_eth": size_eth,
        "size_eth_wei": str(size_eth_wei),
        "quotable": quotable,
        "quote_unavailable_reason": reason,
        "revert_selector": revert_selector,
        "fluid_wsteth_out_wei": None if fluid_out is None else str(fluid_out),
        "fluid_wsteth_eth_value_wei": (
            None if fluid_eth_value_wei is None else str(fluid_eth_value_wei)
        ),
        "fluid_implied_eth_per_wsteth_wad": (
            None if implied_eth_per_wsteth_wad is None else str(implied_eth_per_wsteth_wad)
        ),
        "fluid_spread_vs_steth_oracle_bps": spread_oracle_bps,
        "fluid_spread_vs_steth_oracle_millibps": spread_oracle_millibps,
        "fluid_price_impact_vs_1eth_bps": impact_1eth_bps,
        "fluid_price_impact_vs_1eth_millibps": impact_1eth_millibps,
        "fluid_available_capacity_utilization_bps": cap_util_bps,
        "ekubo_baseline_available": ekubo_avail,
        "ekubo_quotable": ekubo_quotable,
        "ekubo_wsteth_out_wei": None if ekubo_out_wei is None else str(ekubo_out_wei),
        "ekubo_eth_consumed_wei": (
            None if ekubo_eth_consumed_wei is None else str(ekubo_eth_consumed_wei)
        ),
        "ekubo_ticks_crossed": ekubo_ticks_crossed,
        "ekubo_depth_exhausted": ekubo_depth_exhausted,
        "ekubo_boundary_status": ekubo_boundary_status,
        "fluid_minus_ekubo_wsteth_wei": (
            None if delta_wsteth_wei is None else str(delta_wsteth_wei)
        ),
        "fluid_minus_ekubo_gross_eth_wei": (
            None if delta_gross_eth_wei is None else str(delta_gross_eth_wei)
        ),
        "fluid_minus_ekubo_gross_bps": delta_gross_bps,
        "fluid_minus_ekubo_gross_millibps": delta_gross_millibps,
        "fluid_minus_ekubo_net_of_gas_eth_wei": (
            None if delta_net_eth_wei is None else str(delta_net_eth_wei)
        ),
        "fluid_minus_ekubo_net_of_gas_bps": delta_net_bps,
        "fluid_minus_ekubo_net_of_gas_millibps": delta_net_millibps,
        "fluid_beats_ekubo_gross": beats_gross,
        "fluid_beats_ekubo_net_of_gas": beats_net,
        "ekubo_depth_cliff_detected": cliff_detected,
    }


def compute_first_hop_adapter_verdict(
    *,
    ladder_quotes: Sequence[Mapping[str, Any]],
    ekubo_baseline_available: bool,
    total_available_wsteth_wei: int,
    min_available_wsteth_wei: int = DEFAULT_MIN_AVAILABLE_WSTETH_WEI,
    single_exit_max_size_eth: int = DEFAULT_SINGLE_EXIT_MAX_SIZE_ETH,
) -> dict[str, Any]:
    """Compute deterministic EIP-170 first-hop adapter verdict protecting 2,429 B margin."""
    wins_gross = [
        int(row["size_eth"]) for row in ladder_quotes if row.get("fluid_beats_ekubo_gross") is True
    ]
    wins_net = [
        int(row["size_eth"])
        for row in ladder_quotes
        if row.get("fluid_beats_ekubo_net_of_gas") is True
    ]
    cliff_sizes = [
        int(row["size_eth"])
        for row in ladder_quotes
        if row.get("ekubo_depth_cliff_detected") is True
    ]

    crossover_gross: int | None = wins_gross[0] if wins_gross else None
    crossover_net: int | None = wins_net[0] if wins_net else None
    meets_capacity = total_available_wsteth_wei >= min_available_wsteth_wei

    if not ekubo_baseline_available or not meets_capacity or crossover_net is None:
        verdict = VERDICT_KEEP_EKUBO_FIRST_HOP_ONLY
    elif crossover_net <= single_exit_max_size_eth:
        verdict = VERDICT_EVALUATE_FLUID_IMMEDIATELY
    else:
        verdict = VERDICT_EVALUATE_FLUID_FOR_MULTI_EXIT_SURGES

    decision_basis = (
        DECISION_BASIS_HEAD_TO_HEAD if ekubo_baseline_available else DECISION_BASIS_STANDALONE
    )
    return {
        "verdict": verdict,
        "decision_basis": decision_basis,
        "ekubo_baseline_available": ekubo_baseline_available,
        "crossover_size_eth": crossover_net,
        "crossover_size_gross_eth": crossover_gross,
        "crossover_size_net_of_gas_eth": crossover_net,
        "fluid_wins_gross_sizes_eth": wins_gross,
        "fluid_wins_net_of_gas_sizes_eth": wins_net,
        "ekubo_depth_cliff_sizes_eth": cliff_sizes,
        "total_available_wsteth_wei": str(total_available_wsteth_wei),
        "meets_min_available_wsteth_capacity": meets_capacity,
        "eip170_executor_remaining_bytes": EIP170_EXECUTOR_REMAINING_BYTES,
        "eip170_bytecode_margin_protected": verdict == VERDICT_KEEP_EKUBO_FIRST_HOP_ONLY,
    }


def _compute_summary(
    *,
    ladder_quotes: Sequence[Mapping[str, Any]],
    total_available_wsteth_wei: int,
    total_available_eth_wei: int,
    fee_pips: int,
    verdict_obj: Mapping[str, Any],
) -> dict[str, Any]:
    fluid_quotable_rows = [row for row in ladder_quotes if row["quotable"] is True]
    ekubo_quotable_rows = [row for row in ladder_quotes if row["ekubo_quotable"] is True]
    max_fluid_size = int(fluid_quotable_rows[-1]["size_eth"]) if fluid_quotable_rows else None
    max_ekubo_size = int(ekubo_quotable_rows[-1]["size_eth"]) if ekubo_quotable_rows else None
    max_impact_bps: int | None = (
        fluid_quotable_rows[-1]["fluid_price_impact_vs_1eth_bps"] if fluid_quotable_rows else None
    )
    max_impact_millibps: int | None = (
        fluid_quotable_rows[-1]["fluid_price_impact_vs_1eth_millibps"]
        if fluid_quotable_rows
        else None
    )

    gross_bps_vals = [
        int(row["fluid_minus_ekubo_gross_bps"])
        for row in ladder_quotes
        if row["fluid_minus_ekubo_gross_bps"] is not None
    ]
    gross_millibps_vals = [
        int(row["fluid_minus_ekubo_gross_millibps"])
        for row in ladder_quotes
        if row["fluid_minus_ekubo_gross_millibps"] is not None
    ]

    return {
        "ladder_count": len(ladder_quotes),
        "fluid_quotable_count": len(fluid_quotable_rows),
        "ekubo_quotable_count": len(ekubo_quotable_rows),
        "max_fluid_quotable_size_eth": max_fluid_size,
        "max_ekubo_quotable_size_eth": max_ekubo_size,
        "total_available_wsteth_wei": str(total_available_wsteth_wei),
        "total_available_eth_wei": str(total_available_eth_wei),
        "fee_pips": fee_pips,
        "max_size_fluid_price_impact_vs_1eth_bps": max_impact_bps,
        "max_size_fluid_price_impact_vs_1eth_millibps": max_impact_millibps,
        "crossover_size_eth": verdict_obj["crossover_size_eth"],
        "crossover_size_gross_eth": verdict_obj["crossover_size_gross_eth"],
        "ekubo_depth_cliff_count": len(verdict_obj["ekubo_depth_cliff_sizes_eth"]),
        "max_fluid_minus_ekubo_gross_bps": max(gross_bps_vals) if gross_bps_vals else None,
        "max_fluid_minus_ekubo_gross_millibps": (
            max(gross_millibps_vals) if gross_millibps_vals else None
        ),
        "verdict": verdict_obj["verdict"],
    }


def seal_reth_fluid_wsteth_probe_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` to a Fluid wstETH probe report body."""
    if _contains_float(body):
        raise ValueError("cannot seal report containing floats")
    clean_body = {k: v for k, v in body.items() if k != "report_sha256"}
    return {**clean_body, "report_sha256": sha256_hex(canonical_json(clean_body))}


def build_reth_fluid_wsteth_probe_report(
    *,
    snapshot: Mapping[str, Any],
    optional_wsteth_pools: Mapping[str, Any] | None = None,
    capture_mode: str = CAPTURE_MODE_OFFLINE_SNAPSHOT,
    el_requests_used: int = 0,
    rpc_url_redacted: str | None = None,
    rpc_evidence: Sequence[Mapping[str, Any]] = (),
    offline_snapshot_file_sha256: str | None = None,
    wsteth_pools_file_sha256: str | None = None,
    fluid_vs_ekubo_gas_delta: int = DEFAULT_FLUID_VS_EKUBO_GAS_DELTA,
    depth_cliff_bps_threshold: int = DEFAULT_DEPTH_CLIFF_BPS_THRESHOLD,
    single_exit_max_size_eth: int = DEFAULT_SINGLE_EXIT_MAX_SIZE_ETH,
    min_available_wsteth_wei: int = DEFAULT_MIN_AVAILABLE_WSTETH_WEI,
) -> dict[str, Any]:
    """Build and canonically seal a fail-closed ``oasis.reth-fluid-wsteth-probe.v1`` report."""
    if capture_mode not in CAPTURE_MODES:
        raise ValueError(f"unsupported capture_mode: {capture_mode!r}")
    if not _is_nonneg_int(el_requests_used):
        raise ValueError("el_requests_used must be a non-negative integer")
    if capture_mode == CAPTURE_MODE_OFFLINE_SNAPSHOT:
        if rpc_url_redacted is not None:
            raise ValueError("offline_snapshot mode requires rpc_url_redacted is None")
    elif not _is_valid_redacted_https_url(rpc_url_redacted):
        raise ValueError("live_el_probe mode requires a valid redacted https rpc_url_redacted")

    for label, digest in (
        ("offline_snapshot_file_sha256", offline_snapshot_file_sha256),
        ("wsteth_pools_file_sha256", wsteth_pools_file_sha256),
    ):
        if not _is_opt_sha256(digest):
            raise ValueError(f"{label} must be None or lowercase 64-hex SHA-256")

    gas_delta = _parse_strict_int(
        fluid_vs_ekubo_gas_delta,
        "fluid_vs_ekubo_gas_delta",
        min_value=0,
        max_value=MAX_FLUID_VS_EKUBO_GAS_DELTA,
    )
    cliff_bps = _parse_strict_int(
        depth_cliff_bps_threshold,
        "depth_cliff_bps_threshold",
        min_value=1,
        max_value=MAX_DEPTH_CLIFF_BPS_THRESHOLD,
    )
    single_exit_cap = _parse_strict_int(
        single_exit_max_size_eth,
        "single_exit_max_size_eth",
        min_value=1,
        max_value=MAX_LADDER_SIZE_ETH,
    )
    min_cap_wsteth = _parse_uint256_input(
        min_available_wsteth_wei, "min_available_wsteth_wei", allow_zero=False
    )

    cleaned_evidence = _validate_rpc_evidence(
        rpc_evidence,
        capture_mode=capture_mode,
        el_requests_used=el_requests_used,
    )
    parsed = _parse_and_validate_snapshot(snapshot)
    size_ladder: tuple[int, ...] = parsed["size_ladder_eth"]
    base_fee_wei: int = parsed["base_fee_wei"]
    steth_rate: int = parsed["steth_per_token_wad"]
    pool_raw: dict[str, Any] = parsed["fluid_pool"]
    fee_pips: int = pool_raw["fee_pips"]
    center_price_1e27: int = pool_raw["center_price_1e27"]
    center_price_wad = center_price_1e27 // RAY_TO_WAD_DIVISOR

    gas_delta_cost_wei = gas_delta * base_fee_wei

    limits_parsed: dict[str, dict[str, int]] = pool_raw["limits"]
    total_avail_wsteth_wei = (
        limits_parsed["withdrawable_token0"]["available_wei"]
        + limits_parsed["borrowable_token0"]["available_wei"]
    )
    total_avail_eth_wei = (
        limits_parsed["withdrawable_token1"]["available_wei"]
        + limits_parsed["borrowable_token1"]["available_wei"]
    )
    total_avail_wsteth_eth_val_wei = (total_avail_wsteth_wei * steth_rate) // WAD

    # Optional 0-RPC Ekubo head-to-head comparison.
    wsteth_schema: str | None = None
    wsteth_sha256: str | None = None
    wsteth_block_number: int | None = None
    wsteth_block_hash: str | None = None
    ekubo_pool_id: str | None = None
    ekubo_venue: str | None = None
    ekubo_by_size: dict[int, dict[str, Any]] = {}

    if optional_wsteth_pools is not None:
        (
            ek_pool,
            ek_ticks,
            max_ticks,
            ws_block_num,
            ws_block_hash,
            ws_sha,
            ek_pid,
            ek_ven,
        ) = _extract_verified_ekubo_wsteth_pool(optional_wsteth_pools)
        wsteth_schema = WSTETH_POOLS_SNAPSHOT_SCHEMA
        wsteth_sha256 = ws_sha
        wsteth_block_number = ws_block_num
        wsteth_block_hash = ws_block_hash
        ekubo_pool_id = ek_pid
        ekubo_venue = ek_ven
        for size_eth in size_ladder:
            ekubo_by_size[size_eth] = quote_ekubo_eth_wsteth_exact_in(
                ek_pool,
                ek_ticks,
                size_eth * WAD,
                max_ticks=max_ticks,
            )
    elif wsteth_pools_file_sha256 is not None:
        raise ValueError(
            "wsteth_pools_file_sha256 cannot be supplied without optional_wsteth_pools"
        )

    ekubo_avail = optional_wsteth_pools is not None

    ref_1eth_out: int | None = None
    if 1 in parsed["quotes_by_size_eth"]:
        q1_fluid = parsed["quotes_by_size_eth"][1]
        if q1_fluid["quotable"] is True and q1_fluid["fluid_wsteth_out_wei"] is not None:
            ref_1eth_out = int(q1_fluid["fluid_wsteth_out_wei"])

    ladder_rows: list[dict[str, Any]] = [
        _evaluate_ladder_row(
            size_eth=size_eth,
            raw_fluid_quote=parsed["quotes_by_size_eth"][size_eth],
            steth_per_token_wad=steth_rate,
            ref_1eth_fluid_out_wei=ref_1eth_out,
            total_available_wsteth_wei=total_avail_wsteth_wei,
            gas_delta_cost_wei=gas_delta_cost_wei,
            depth_cliff_bps_threshold=cliff_bps,
            ekubo_quote=ekubo_by_size.get(size_eth) if ekubo_avail else None,
        )
        for size_eth in size_ladder
    ]

    verdict_obj = compute_first_hop_adapter_verdict(
        ladder_quotes=ladder_rows,
        ekubo_baseline_available=ekubo_avail,
        total_available_wsteth_wei=total_avail_wsteth_wei,
        min_available_wsteth_wei=min_cap_wsteth,
        single_exit_max_size_eth=single_exit_cap,
    )
    summary_obj = _compute_summary(
        ladder_quotes=ladder_rows,
        total_available_wsteth_wei=total_avail_wsteth_wei,
        total_available_eth_wei=total_avail_eth_wei,
        fee_pips=fee_pips,
        verdict_obj=verdict_obj,
    )

    center_diff = center_price_wad - steth_rate
    center_vs_oracle_bps = (center_diff * BPS_SCALE) // steth_rate
    center_vs_oracle_millibps = (center_diff * MILLIBPS_SCALE) // steth_rate

    binding_sha = compute_probe_binding_sha256(
        chain_id=parsed["chain_id"],
        block_number=parsed["block_number"],
        block_hash=parsed["block_hash"],
        parent_hash=parsed["parent_hash"],
        wsteth_pools_sha256=wsteth_sha256,
        size_ladder_eth=size_ladder,
        fluid_vs_ekubo_gas_delta=gas_delta,
    )

    col_out = {k: str(v) for k, v in pool_raw["col_reserves"].items()}
    debt_out = {k: str(v) for k, v in pool_raw["debt_reserves"].items()}
    limits_out = {
        key: {
            "available_wei": str(lim["available_wei"]),
            "expands_to_wei": str(lim["expands_to_wei"]),
            "expand_duration_s": int(lim["expand_duration_s"]),
        }
        for key, lim in limits_parsed.items()
    }

    body: dict[str, Any] = {
        "schema": FLUID_WSTETH_PROBE_SCHEMA,
        "disclaimer": DISCLAIMER,
        "provenance": {
            "capture_mode": capture_mode,
            "chain_id": parsed["chain_id"],
            "block_number": parsed["block_number"],
            "block_hash": parsed["block_hash"],
            "parent_hash": parsed["parent_hash"],
            "block_timestamp": parsed["block_timestamp"],
            "block_utc": format_utc_timestamp(parsed["block_timestamp"]),
            "base_fee_wei": str(base_fee_wei),
            "el_requests_used": el_requests_used,
            "rpc_url_redacted": rpc_url_redacted,
            "offline_snapshot_file_sha256": offline_snapshot_file_sha256,
            "multicall3_address": MULTICALL3_ADDRESS,
            "fluid_dex_factory_address": FLUID_DEX_FACTORY_ADDRESS,
            "fluid_dex_reserves_resolver2_address": FLUID_DEX_RESERVES_RESOLVER2_ADDRESS,
            "fluid_pool_address": FLUID_WSTETH_ETH_POOL_ADDRESS,
            "wsteth_address": WSTETH_ADDRESS,
            "eth_sentinel_address": ETH_SENTINEL_ADDRESS,
            "burn_sim_recipient_address": BURN_SIM_RECIPIENT_ADDRESS,
            "wsteth_pools_schema": wsteth_schema,
            "wsteth_pools_sha256": wsteth_sha256,
            "wsteth_pools_file_sha256": wsteth_pools_file_sha256,
            "wsteth_pools_block_number": wsteth_block_number,
            "wsteth_pools_block_hash": wsteth_block_hash,
            "ekubo_pool_id": ekubo_pool_id,
            "ekubo_venue": ekubo_venue,
            "evidence_count": len(cleaned_evidence),
            "evidence_digest_sha256": sha256_hex(canonical_json(cleaned_evidence)),
            "rpc_evidence": cleaned_evidence,
            "probe_binding_sha256": binding_sha,
        },
        "parameters": {
            "size_ladder_eth": list(size_ladder),
            "fluid_vs_ekubo_gas_delta": gas_delta,
            "fluid_vs_ekubo_gas_delta_cost_wei": str(gas_delta_cost_wei),
            "depth_cliff_bps_threshold": cliff_bps,
            "single_exit_max_size_eth": single_exit_cap,
            "min_available_wsteth_wei": str(min_cap_wsteth),
            "eip170_executor_remaining_bytes": EIP170_EXECUTOR_REMAINING_BYTES,
        },
        "protocol_rates": {
            "steth_per_token_wad": str(steth_rate),
            "fluid_center_price_1e27": str(center_price_1e27),
            "fluid_center_price_wad": str(center_price_wad),
            "center_price_vs_steth_oracle_bps": center_vs_oracle_bps,
            "center_price_vs_steth_oracle_millibps": center_vs_oracle_millibps,
        },
        "fluid_pool": {
            "pool_key": FLUID_WSTETH_ETH_POOL_KEY,
            "address": FLUID_WSTETH_ETH_POOL_ADDRESS,
            "token0_address": WSTETH_ADDRESS,
            "token1_address": ETH_SENTINEL_ADDRESS,
            "pair_identity_verified": True,
            "resolver_selector": SEL_GET_POOL_RESERVES_ADJUSTED_HEX,
            "resolver_word_count": RESOLVER_WORD_COUNT,
            "swap_in_selector": SEL_FLUID_SWAP_IN_HEX,
            "swap_result_error_selector": SEL_FLUID_DEX_SWAP_RESULT_HEX,
            "fee_pips": fee_pips,
            "fee_bps": fee_pips // 100,
            "fee_millibps": fee_pips * 10,
            "center_price_1e27": str(center_price_1e27),
            "col_reserves": col_out,
            "debt_reserves": debt_out,
            "limits": limits_out,
            "total_available_wsteth_wei": str(total_avail_wsteth_wei),
            "total_available_eth_wei": str(total_avail_eth_wei),
            "total_available_wsteth_eth_value_wei": str(total_avail_wsteth_eth_val_wei),
        },
        "ladder_quotes": ladder_rows,
        "first_hop_adapter_verdict": verdict_obj,
        "summary": summary_obj,
        **_locked_non_authority_fields(),
    }
    return seal_reth_fluid_wsteth_probe_report(body)


# ---------------------------------------------------------------------------
# Fail-closed report verifier
# ---------------------------------------------------------------------------


def _verify_provenance_section(
    prov: object,
    *,
    size_ladder: tuple[int, ...],
    fluid_vs_ekubo_gas_delta: int,
) -> tuple[bool, int, bool]:
    if not isinstance(prov, Mapping) or set(prov) != _PROVENANCE_KEYS:
        return False, 0, False
    mode = prov["capture_mode"]
    if mode not in CAPTURE_MODES:
        return False, 0, False
    if prov["chain_id"] != CHAIN_ID or type(prov["chain_id"]) is not int:
        return False, 0, False
    block_num = prov["block_number"]
    block_ts = prov["block_timestamp"]
    if not _is_pos_int(block_num) or block_num > UINT64_MAX:
        return False, 0, False
    if not _is_pos_int(block_ts) or block_ts > UINT64_MAX:
        return False, 0, False
    if not _is_lower_hash32(prov["block_hash"]) or not _is_lower_hash32(prov["parent_hash"]):
        return False, 0, False
    if prov["block_hash"] == prov["parent_hash"]:
        return False, 0, False
    if prov["block_utc"] != format_utc_timestamp(block_ts):
        return False, 0, False
    if not _is_nonneg_dec_str(prov["base_fee_wei"]):
        return False, 0, False
    base_fee_wei = int(prov["base_fee_wei"], 10)
    if base_fee_wei > UINT256_MAX:
        return False, 0, False

    if (
        prov["multicall3_address"] != MULTICALL3_ADDRESS
        or prov["fluid_dex_factory_address"] != FLUID_DEX_FACTORY_ADDRESS
        or prov["fluid_dex_reserves_resolver2_address"] != FLUID_DEX_RESERVES_RESOLVER2_ADDRESS
        or prov["fluid_pool_address"] != FLUID_WSTETH_ETH_POOL_ADDRESS
        or prov["wsteth_address"] != WSTETH_ADDRESS
        or prov["eth_sentinel_address"] != ETH_SENTINEL_ADDRESS
        or prov["burn_sim_recipient_address"] != BURN_SIM_RECIPIENT_ADDRESS
    ):
        return False, 0, False
    if not _is_opt_sha256(prov["offline_snapshot_file_sha256"]):
        return False, 0, False

    el_reqs = prov["el_requests_used"]
    if not _is_nonneg_int(el_reqs):
        return False, 0, False
    if mode == CAPTURE_MODE_OFFLINE_SNAPSHOT:
        if prov["rpc_url_redacted"] is not None or el_reqs != 0:
            return False, 0, False
    elif not _is_valid_redacted_https_url(prov["rpc_url_redacted"]):
        return False, 0, False

    try:
        cleaned_ev = _validate_rpc_evidence(
            prov["rpc_evidence"],
            capture_mode=mode,
            el_requests_used=el_reqs,
        )
    except ValueError:
        return False, 0, False
    if prov["evidence_count"] != len(cleaned_ev):
        return False, 0, False
    if prov["evidence_digest_sha256"] != sha256_hex(canonical_json(cleaned_ev)):
        return False, 0, False

    ws_sha = prov["wsteth_pools_sha256"]
    has_ekubo = ws_sha is not None
    if has_ekubo:
        if (
            prov["wsteth_pools_schema"] != WSTETH_POOLS_SNAPSHOT_SCHEMA
            or not _is_sha256(ws_sha)
            or not _is_opt_sha256(prov["wsteth_pools_file_sha256"])
            or not _is_pos_int(prov["wsteth_pools_block_number"])
            or prov["wsteth_pools_block_number"] > UINT64_MAX
            or not _is_lower_hash32(prov["wsteth_pools_block_hash"])
            or type(prov["ekubo_pool_id"]) is not str
            or not prov["ekubo_pool_id"]
            or type(prov["ekubo_venue"]) is not str
            or not prov["ekubo_venue"]
        ):
            return False, 0, False
    elif any(
        prov[k] is not None
        for k in (
            "wsteth_pools_schema",
            "wsteth_pools_file_sha256",
            "wsteth_pools_block_number",
            "wsteth_pools_block_hash",
            "ekubo_pool_id",
            "ekubo_venue",
        )
    ):
        return False, 0, False

    expected_binding = compute_probe_binding_sha256(
        chain_id=CHAIN_ID,
        block_number=block_num,
        block_hash=str(prov["block_hash"]),
        parent_hash=str(prov["parent_hash"]),
        wsteth_pools_sha256=ws_sha,
        size_ladder_eth=size_ladder,
        fluid_vs_ekubo_gas_delta=fluid_vs_ekubo_gas_delta,
    )
    if prov["probe_binding_sha256"] != expected_binding:
        return False, 0, False
    return True, base_fee_wei, has_ekubo


def _verify_parameters_section(
    params: object,
    *,
    base_fee_wei: int,
) -> tuple[bool, dict[str, Any]]:
    if not isinstance(params, Mapping) or set(params) != _PARAMETERS_KEYS:
        return False, {}
    try:
        ladder = validate_size_ladder_eth(params["size_ladder_eth"])
    except ValueError:
        return False, {}

    gas_delta = params["fluid_vs_ekubo_gas_delta"]
    cliff_bps = params["depth_cliff_bps_threshold"]
    single_exit = params["single_exit_max_size_eth"]
    eip170_rem = params["eip170_executor_remaining_bytes"]
    if (
        not _is_nonneg_int(gas_delta)
        or gas_delta > MAX_FLUID_VS_EKUBO_GAS_DELTA
        or not _is_pos_int(cliff_bps)
        or cliff_bps > MAX_DEPTH_CLIFF_BPS_THRESHOLD
        or not _is_pos_int(single_exit)
        or single_exit > MAX_LADDER_SIZE_ETH
        or type(eip170_rem) is not int
        or eip170_rem != EIP170_EXECUTOR_REMAINING_BYTES
        or not _is_pos_dec_str(params["min_available_wsteth_wei"])
    ):
        return False, {}

    min_cap = int(params["min_available_wsteth_wei"], 10)
    if min_cap > UINT256_MAX:
        return False, {}
    gas_delta_cost_wei = gas_delta * base_fee_wei
    if params["fluid_vs_ekubo_gas_delta_cost_wei"] != str(gas_delta_cost_wei):
        return False, {}
    return True, {
        "size_ladder": ladder,
        "gas_delta": gas_delta,
        "gas_delta_cost_wei": gas_delta_cost_wei,
        "cliff_bps": cliff_bps,
        "single_exit_max_size_eth": single_exit,
        "min_available_wsteth_wei": min_cap,
    }


def _verify_fluid_pool_section(
    pool: object,
    *,
    steth_rate: int,
    expected_center_price_1e27: int,
) -> tuple[bool, int, int, int]:
    if not isinstance(pool, Mapping) or set(pool) != _FLUID_POOL_KEYS:
        return False, 0, 0, 0
    if (
        pool["pool_key"] != FLUID_WSTETH_ETH_POOL_KEY
        or pool["address"] != FLUID_WSTETH_ETH_POOL_ADDRESS
        or pool["token0_address"] != WSTETH_ADDRESS
        or pool["token1_address"] != ETH_SENTINEL_ADDRESS
        or pool["pair_identity_verified"] is not True
        or pool["resolver_selector"] != SEL_GET_POOL_RESERVES_ADJUSTED_HEX
        or type(pool["resolver_word_count"]) is not int
        or pool["resolver_word_count"] != RESOLVER_WORD_COUNT
        or pool["swap_in_selector"] != SEL_FLUID_SWAP_IN_HEX
        or pool["swap_result_error_selector"] != SEL_FLUID_DEX_SWAP_RESULT_HEX
    ):
        return False, 0, 0, 0

    fee_pips = pool["fee_pips"]
    if (
        not _is_nonneg_int(fee_pips)
        or fee_pips >= PIPS_SCALE
        or type(pool["fee_bps"]) is not int
        or pool["fee_bps"] != fee_pips // 100
        or type(pool["fee_millibps"]) is not int
        or pool["fee_millibps"] != fee_pips * 10
        or pool["center_price_1e27"] != str(expected_center_price_1e27)
    ):
        return False, 0, 0, 0

    col = pool["col_reserves"]
    debt = pool["debt_reserves"]
    limits = pool["limits"]
    if (
        not isinstance(col, Mapping)
        or set(col) != _COL_RESERVES_KEYS
        or not isinstance(debt, Mapping)
        or set(debt) != _DEBT_RESERVES_KEYS
        or not isinstance(limits, Mapping)
        or set(limits) != _LIMITS_KEYS
    ):
        return False, 0, 0, 0

    for mapping in (col, debt):
        for val in mapping.values():
            if not _is_nonneg_dec_str(val) or int(val, 10) > UINT256_MAX:
                return False, 0, 0, 0

    parsed_limits: dict[str, int] = {}
    for key in _LIMITS_KEYS:
        entry = limits[key]
        if not isinstance(entry, Mapping) or set(entry) != _TOKEN_LIMIT_KEYS:
            return False, 0, 0, 0
        if (
            not _is_nonneg_dec_str(entry["available_wei"])
            or not _is_nonneg_dec_str(entry["expands_to_wei"])
            or not _is_nonneg_int(entry["expand_duration_s"])
            or entry["expand_duration_s"] > UINT64_MAX
        ):
            return False, 0, 0, 0
        avail = int(entry["available_wei"], 10)
        expands = int(entry["expands_to_wei"], 10)
        if avail > UINT256_MAX or expands > UINT256_MAX:
            return False, 0, 0, 0
        parsed_limits[key] = avail

    total_wsteth = parsed_limits["withdrawable_token0"] + parsed_limits["borrowable_token0"]
    total_eth = parsed_limits["withdrawable_token1"] + parsed_limits["borrowable_token1"]
    total_wsteth_eth_val = (total_wsteth * steth_rate) // WAD

    if (
        pool["total_available_wsteth_wei"] != str(total_wsteth)
        or pool["total_available_eth_wei"] != str(total_eth)
        or pool["total_available_wsteth_eth_value_wei"] != str(total_wsteth_eth_val)
    ):
        return False, 0, 0, 0
    return True, total_wsteth, total_eth, fee_pips


def _verify_ladder_quote_row(
    row: object,
    *,
    size_eth: int,
    has_ekubo: bool,
    steth_rate: int,
    ref_1eth_fluid_out_wei: int | None,
    total_available_wsteth_wei: int,
    gas_delta_cost_wei: int,
    cliff_bps: int,
) -> bool:
    if not isinstance(row, Mapping) or set(row) != _LADDER_QUOTE_ROW_KEYS:
        return False
    if row["size_eth"] != size_eth or type(row["size_eth"]) is not int:
        return False
    if row["ekubo_baseline_available"] is not has_ekubo:
        return False
    quotable = row["quotable"]
    if type(quotable) is not bool:
        return False

    try:
        reason_clean, sel_clean = _validate_revert_selector_invariant(
            quotable=quotable,
            reason=row["quote_unavailable_reason"],
            revert_selector=row["revert_selector"],
            label=f"ladder_quotes[{size_eth}]",
        )
    except ValueError:
        return False

    fluid_out: int | None
    if quotable:
        if not _is_pos_dec_str(row["fluid_wsteth_out_wei"]):
            return False
        parsed_fluid_out = int(row["fluid_wsteth_out_wei"], 10)
        if parsed_fluid_out > UINT256_MAX:
            return False
        fluid_out = parsed_fluid_out
    else:
        if row["fluid_wsteth_out_wei"] is not None:
            return False
        fluid_out = None

    ekubo_input: dict[str, Any] | None
    if not has_ekubo:
        ekubo_input = None
    else:
        ek_q = row["ekubo_quotable"]
        if type(ek_q) is not bool or type(row["ekubo_depth_exhausted"]) is not bool:
            return False
        exhausted = row["ekubo_depth_exhausted"]
        boundary_status = row["ekubo_boundary_status"]
        if exhausted:
            if type(boundary_status) is not str or not boundary_status:
                return False
        elif boundary_status is not None:
            return False

        if ek_q:
            if (
                not _is_pos_dec_str(row["ekubo_wsteth_out_wei"])
                or not _is_pos_dec_str(row["ekubo_eth_consumed_wei"])
                or not _is_nonneg_int(row["ekubo_ticks_crossed"])
                or row["ekubo_ticks_crossed"] > UINT64_MAX
            ):
                return False
            ek_out = int(row["ekubo_wsteth_out_wei"], 10)
            ek_consumed = int(row["ekubo_eth_consumed_wei"], 10)
            if ek_out > UINT256_MAX or ek_consumed > size_eth * WAD:
                return False
            ekubo_input = {
                "ekubo_quotable": True,
                "ekubo_wsteth_out_wei": ek_out,
                "ekubo_eth_consumed_wei": ek_consumed,
                "ekubo_ticks_crossed": row["ekubo_ticks_crossed"],
                "ekubo_depth_exhausted": exhausted,
                "ekubo_boundary_status": boundary_status,
            }
        else:
            if (
                not exhausted
                or row["ekubo_wsteth_out_wei"] is not None
                or row["ekubo_eth_consumed_wei"] is not None
                or row["ekubo_ticks_crossed"] is not None
            ):
                return False
            ekubo_input = {
                "ekubo_quotable": False,
                "ekubo_wsteth_out_wei": None,
                "ekubo_eth_consumed_wei": None,
                "ekubo_ticks_crossed": None,
                "ekubo_depth_exhausted": True,
                "ekubo_boundary_status": boundary_status,
            }

    recomputed = _evaluate_ladder_row(
        size_eth=size_eth,
        raw_fluid_quote={
            "quotable": quotable,
            "fluid_wsteth_out_wei": fluid_out,
            "quote_unavailable_reason": reason_clean,
            "revert_selector": sel_clean,
        },
        steth_per_token_wad=steth_rate,
        ref_1eth_fluid_out_wei=ref_1eth_fluid_out_wei,
        total_available_wsteth_wei=total_available_wsteth_wei,
        gas_delta_cost_wei=gas_delta_cost_wei,
        depth_cliff_bps_threshold=cliff_bps,
        ekubo_quote=ekubo_input,
    )
    return dict(row) == recomputed


def verify_reth_fluid_wsteth_probe_report(report: Mapping[str, Any]) -> bool:
    """Fail-closed verifier for ``oasis.reth-fluid-wsteth-probe.v1`` reports."""
    if not isinstance(report, Mapping):
        return False
    if _contains_float(report) or _has_unlocked_nested_authority(report):
        return False
    if set(report) != _REPORT_KEYS:
        return False
    if (
        report["schema"] != FLUID_WSTETH_PROBE_SCHEMA
        or report["disclaimer"] != DISCLAIMER
        or type(report["rpc_cost_usd_micros"]) is not int
        or report["rpc_cost_usd_micros"] != 0
        or report["shadow_only"] is not True
        or report["observation_only"] is not True
        or report["execution_eligible"] is not False
        or report["release_permitted"] is not False
        or report["promotion_evaluated"] is not False
        or report["counts_toward_direct_5bps_gate"] is not False
    ):
        return False
    if not _is_sha256(report["report_sha256"]):
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != report["report_sha256"]:
        return False

    params_raw = report["parameters"]
    if (
        not isinstance(params_raw, Mapping)
        or "size_ladder_eth" not in params_raw
        or "fluid_vs_ekubo_gas_delta" not in params_raw
        or not _is_nonneg_int(params_raw["fluid_vs_ekubo_gas_delta"])
    ):
        return False
    try:
        size_ladder = validate_size_ladder_eth(params_raw["size_ladder_eth"])
    except ValueError:
        return False

    prov_ok, base_fee_wei, has_ekubo = _verify_provenance_section(
        report["provenance"],
        size_ladder=size_ladder,
        fluid_vs_ekubo_gas_delta=int(params_raw["fluid_vs_ekubo_gas_delta"]),
    )
    if not prov_ok:
        return False

    params_ok, params = _verify_parameters_section(params_raw, base_fee_wei=base_fee_wei)
    if not params_ok:
        return False

    rates = report["protocol_rates"]
    if not isinstance(rates, Mapping) or set(rates) != _PROTOCOL_RATES_KEYS:
        return False
    if not _is_pos_dec_str(rates["steth_per_token_wad"]) or not _is_pos_dec_str(
        rates["fluid_center_price_1e27"]
    ):
        return False
    steth_rate = int(rates["steth_per_token_wad"], 10)
    center_1e27 = int(rates["fluid_center_price_1e27"], 10)
    if steth_rate > UINT256_MAX or center_1e27 > UINT256_MAX:
        return False
    center_wad = center_1e27 // RAY_TO_WAD_DIVISOR
    center_diff = center_wad - steth_rate
    if (
        rates["fluid_center_price_wad"] != str(center_wad)
        or type(rates["center_price_vs_steth_oracle_bps"]) is not int
        or rates["center_price_vs_steth_oracle_bps"] != (center_diff * BPS_SCALE) // steth_rate
        or type(rates["center_price_vs_steth_oracle_millibps"]) is not int
        or rates["center_price_vs_steth_oracle_millibps"]
        != (center_diff * MILLIBPS_SCALE) // steth_rate
    ):
        return False

    pool_ok, total_wsteth, total_eth, fee_pips = _verify_fluid_pool_section(
        report["fluid_pool"],
        steth_rate=steth_rate,
        expected_center_price_1e27=center_1e27,
    )
    if not pool_ok:
        return False

    ladder_rows = report["ladder_quotes"]
    if not isinstance(ladder_rows, list) or len(ladder_rows) != len(size_ladder):
        return False

    ref_1eth_out: int | None = None
    if 1 in size_ladder:
        row0 = ladder_rows[0]
        if (
            isinstance(row0, Mapping)
            and row0.get("size_eth") == 1
            and row0.get("quotable") is True
            and _is_pos_dec_str(row0.get("fluid_wsteth_out_wei"))
        ):
            ref_1eth_out = int(str(row0["fluid_wsteth_out_wei"]), 10)

    for size_eth, row in zip(size_ladder, ladder_rows, strict=True):
        if not _verify_ladder_quote_row(
            row,
            size_eth=size_eth,
            has_ekubo=has_ekubo,
            steth_rate=steth_rate,
            ref_1eth_fluid_out_wei=ref_1eth_out,
            total_available_wsteth_wei=total_wsteth,
            gas_delta_cost_wei=int(params["gas_delta_cost_wei"]),
            cliff_bps=int(params["cliff_bps"]),
        ):
            return False

    expected_verdict = compute_first_hop_adapter_verdict(
        ladder_quotes=ladder_rows,
        ekubo_baseline_available=has_ekubo,
        total_available_wsteth_wei=total_wsteth,
        min_available_wsteth_wei=int(params["min_available_wsteth_wei"]),
        single_exit_max_size_eth=int(params["single_exit_max_size_eth"]),
    )
    verdict_obj = report["first_hop_adapter_verdict"]
    if not isinstance(verdict_obj, Mapping) or set(verdict_obj) != _ADAPTER_VERDICT_KEYS:
        return False
    if dict(verdict_obj) != expected_verdict:
        return False

    expected_summary = _compute_summary(
        ladder_quotes=ladder_rows,
        total_available_wsteth_wei=total_wsteth,
        total_available_eth_wei=total_eth,
        fee_pips=fee_pips,
        verdict_obj=expected_verdict,
    )
    summary_obj = report["summary"]
    if not isinstance(summary_obj, Mapping) or set(summary_obj) != _SUMMARY_KEYS:
        return False
    return dict(summary_obj) == expected_summary


# ---------------------------------------------------------------------------
# Pure-integer Markdown renderer (ZERO floats)
# ---------------------------------------------------------------------------


def _fmt_scaled_int(value: int, *, decimals: int, display_decimals: int) -> str:
    sign = "-" if value < 0 else ""
    mag = -value if value < 0 else value
    scale = 10**decimals
    whole = mag // scale
    rem = mag % scale
    if display_decimals <= 0:
        return f"{sign}{whole:,}"
    if decimals >= display_decimals:
        frac = rem // (10 ** (decimals - display_decimals))
    else:
        frac = rem * (10 ** (display_decimals - decimals))
    return f"{sign}{whole:,}.{frac:0{display_decimals}d}"


def _fmt_wei_token(value: int | None, symbol: str, *, display_decimals: int = 4) -> str:
    if value is None:
        return "N/A"
    return f"{_fmt_scaled_int(value, decimals=18, display_decimals=display_decimals)} {symbol}"


def _fmt_millibps(value: int | None) -> str:
    if value is None:
        return "N/A"
    sign = "+" if value > 0 else ""
    return f"{sign}{_fmt_scaled_int(value, decimals=3, display_decimals=3)} bps"


def _fmt_signed_wei_token(value: int | None, symbol: str, *, display_decimals: int = 6) -> str:
    if value is None:
        return "N/A"
    sign = "+" if value > 0 else ""
    scaled = _fmt_scaled_int(value, decimals=18, display_decimals=display_decimals)
    return f"{sign}{scaled} {symbol}"


def render_reth_fluid_wsteth_probe_markdown(report: Mapping[str, Any]) -> str:
    """Render a fail-closed verified Fluid wstETH first-hop probe report as zero-float Markdown."""
    if not verify_reth_fluid_wsteth_probe_report(report):
        raise ValueError("refusing to render unverified Fluid wstETH probe report")

    prov = report["provenance"]
    params = report["parameters"]
    rates = report["protocol_rates"]
    pool = report["fluid_pool"]
    limits = pool["limits"]
    verdict = report["first_hop_adapter_verdict"]
    summary = report["summary"]
    rows = report["ladder_quotes"]

    base_fee_wei = int(prov["base_fee_wei"], 10)
    steth_rate = int(rates["steth_per_token_wad"], 10)
    center_wad = int(rates["fluid_center_price_wad"], 10)
    gas_cost_wei = int(params["fluid_vs_ekubo_gas_delta_cost_wei"], 10)

    base_fee_str = _fmt_scaled_int(base_fee_wei, decimals=9, display_decimals=4)
    steth_rate_str = _fmt_scaled_int(steth_rate, decimals=18, display_decimals=6)
    center_wad_str = _fmt_scaled_int(center_wad, decimals=18, display_decimals=6)
    fee_str = _fmt_scaled_int(int(pool["fee_pips"]), decimals=2, display_decimals=2)
    gas_cost_str = _fmt_wei_token(gas_cost_wei, "ETH", display_decimals=6)

    w0_avail = _fmt_wei_token(
        int(limits["withdrawable_token0"]["available_wei"], 10), "wstETH", display_decimals=2
    )
    b0_avail = _fmt_wei_token(
        int(limits["borrowable_token0"]["available_wei"], 10), "wstETH", display_decimals=2
    )
    tot_wsteth = _fmt_wei_token(
        int(pool["total_available_wsteth_wei"], 10), "wstETH", display_decimals=2
    )
    w1_avail = _fmt_wei_token(
        int(limits["withdrawable_token1"]["available_wei"], 10), "ETH", display_decimals=2
    )
    b1_avail = _fmt_wei_token(
        int(limits["borrowable_token1"]["available_wei"], 10), "ETH", display_decimals=2
    )
    tot_eth = _fmt_wei_token(int(pool["total_available_eth_wei"], 10), "ETH", display_decimals=2)

    crossover_net_str = (
        "none" if verdict["crossover_size_eth"] is None else f"{verdict['crossover_size_eth']} ETH"
    )
    crossover_gross_str = (
        "none"
        if verdict["crossover_size_gross_eth"] is None
        else f"{verdict['crossover_size_gross_eth']} ETH"
    )
    cliff_str = (
        "none"
        if not verdict["ekubo_depth_cliff_sizes_eth"]
        else ", ".join(f"{s} ETH" for s in verdict["ekubo_depth_cliff_sizes_eth"])
    )

    lines: list[str] = [
        "# Ethereum Mainnet Fluid DEX Pool #1 (wstETH/ETH) First-Hop & Ekubo Head-to-Head Probe",
        "",
        f"> **Disclaimer**: {report['disclaimer']}",
        "",
        "## Provenance & Safety Locks",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        (
            f"| Capture Mode | `{prov['capture_mode']}` "
            f"(`el_requests_used = {prov['el_requests_used']}`) |"
        ),
        (
            f"| Chain / Block | Mainnet `{prov['chain_id']}` / "
            f"`{prov['block_number']:,}` (`{prov['block_utc']}`) |"
        ),
        f"| Block Hash | `{prov['block_hash']}` |",
        f"| Parent Hash | `{prov['parent_hash']}` |",
        f"| Base Fee | `{base_fee_str} gwei` |",
        f"| Fluid DEX Pool #1 | `{pool['pool_key']}` (`{pool['address']}`) |",
        f"| Fluid ReservesResolver2 | `{prov['fluid_dex_reserves_resolver2_address']}` |",
        f"| wstETH `stEthPerToken` | `{steth_rate_str} ETH/wstETH` |",
        (
            f"| Fluid Oracle Center Price | `{center_wad_str} ETH/wstETH` "
            f"(`{_fmt_millibps(rates['center_price_vs_steth_oracle_millibps'])}` vs stETH) |"
        ),
        (
            f"| Ekubo Baseline Joined | "
            f"`{prov['ekubo_venue'] or 'none'}` "
            f"(block `{prov['wsteth_pools_block_number'] or 'none'}`) |"
        ),
        (
            f"| Gas Delta Assumption | `{params['fluid_vs_ekubo_gas_delta']:,}` gas "
            f"(`{gas_cost_str}`) |"
        ),
        (
            f"| Non-Authority Locks | `shadow_only={report['shadow_only']}`, "
            f"`observation_only={report['observation_only']}`, "
            f"`execution_eligible={report['execution_eligible']}`, "
            f"`release_permitted={report['release_permitted']}`, "
            f"`rpc_cost_usd_micros={report['rpc_cost_usd_micros']}` |"
        ),
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        "",
        "## EIP-170 First-Hop Adapter Verdict",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| **Verdict** | **`{verdict['verdict']}`** |",
        f"| Decision Basis | `{verdict['decision_basis']}` |",
        (
            f"| EIP-170 Margin Protected | `{verdict['eip170_bytecode_margin_protected']}` "
            f"(`OasisAtomicRethBurnExecutor` remaining: "
            f"`{verdict['eip170_executor_remaining_bytes']:,} B`) |"
        ),
        (
            f"| Crossover Size (Net of Gas / Gross) | "
            f"`{crossover_net_str}` / `{crossover_gross_str}` |"
        ),
        (
            f"| Ekubo Depth Cliff Sizes (>= {params['depth_cliff_bps_threshold']} bps) | "
            f"`{cliff_str}` |"
        ),
        (
            f"| Fluid Available wstETH Capacity | `{tot_wsteth}` "
            f"(withdrawable `{w0_avail}` + borrowable `{b0_avail}`) |"
        ),
        (
            f"| Fluid Available ETH Capacity | `{tot_eth}` "
            f"(withdrawable `{w1_avail}` + borrowable `{b1_avail}`) |"
        ),
        f"| Fluid Fee | `{fee_str} bps` (`{pool['fee_pips']}` pips in 1e6 scale) |",
        (
            f"| Max-Size Fluid Impact vs 1 ETH | "
            f"`{_fmt_millibps(summary['max_size_fluid_price_impact_vs_1eth_millibps'])}` |"
        ),
        "",
        "## Quote Ladder: Fluid Pool #1 vs Ekubo ETH/wstETH",
        "",
        (
            "| Size | Fluid Out (wstETH) | Fluid ETH/wstETH | Spread vs stETH | "
            "Impact vs 1 ETH | Ekubo Out (wstETH) | Ekubo Ticks | "
            "Fluid - Ekubo (wstETH) | Gross Delta | Net of Gas (ETH) | Fluid Wins Net |"
        ),
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]

    for row in rows:
        f_out = (
            _fmt_scaled_int(int(row["fluid_wsteth_out_wei"], 10), decimals=18, display_decimals=6)
            if row["fluid_wsteth_out_wei"] is not None
            else f"UNQUOTABLE ({row['quote_unavailable_reason']})"
        )
        f_px = (
            _fmt_scaled_int(
                int(row["fluid_implied_eth_per_wsteth_wad"], 10), decimals=18, display_decimals=6
            )
            if row["fluid_implied_eth_per_wsteth_wad"] is not None
            else "N/A"
        )
        e_out = (
            _fmt_scaled_int(int(row["ekubo_wsteth_out_wei"], 10), decimals=18, display_decimals=6)
            if row["ekubo_wsteth_out_wei"] is not None
            else ("N/A" if not row["ekubo_baseline_available"] else "UNQUOTABLE")
        )
        if row["ekubo_depth_exhausted"] is True and row["ekubo_wsteth_out_wei"] is not None:
            e_out = f"{e_out} (cliff)"
        e_ticks = "N/A" if row["ekubo_ticks_crossed"] is None else str(row["ekubo_ticks_crossed"])
        d_ws = (
            _fmt_signed_wei_token(
                int(row["fluid_minus_ekubo_wsteth_wei"], 10), "wstETH", display_decimals=6
            )
            if row["fluid_minus_ekubo_wsteth_wei"] is not None
            else "N/A"
        )
        d_net = (
            _fmt_signed_wei_token(
                int(row["fluid_minus_ekubo_net_of_gas_eth_wei"], 10), "ETH", display_decimals=6
            )
            if row["fluid_minus_ekubo_net_of_gas_eth_wei"] is not None
            else "N/A"
        )
        wins = (
            "N/A"
            if row["fluid_beats_ekubo_net_of_gas"] is None
            else str(row["fluid_beats_ekubo_net_of_gas"])
        )
        lines.append(
            f"| {row['size_eth']} ETH | {f_out} | {f_px} | "
            f"{_fmt_millibps(row['fluid_spread_vs_steth_oracle_millibps'])} | "
            f"{_fmt_millibps(row['fluid_price_impact_vs_1eth_millibps'])} | "
            f"{e_out} | {e_ticks} | {d_ws} | "
            f"{_fmt_millibps(row['fluid_minus_ekubo_gross_millibps'])} | "
            f"{d_net} | `{wins}` |"
        )

    lines.append("")
    return "\n".join(lines)


__all__ = [
    "ADAPTER_VERDICT_SET",
    "ALLOWED_PROBE_RPC_METHODS",
    "BPS_SCALE",
    "BURN_SIM_RECIPIENT_ADDRESS",
    "CAPTURE_MODES",
    "CAPTURE_MODE_LIVE_EL_PROBE",
    "CAPTURE_MODE_OFFLINE_SNAPSHOT",
    "CHAIN_ID",
    "DECISION_BASIS_HEAD_TO_HEAD",
    "DECISION_BASIS_SET",
    "DECISION_BASIS_STANDALONE",
    "DEFAULT_DEPTH_CLIFF_BPS_THRESHOLD",
    "DEFAULT_FLUID_VS_EKUBO_GAS_DELTA",
    "DEFAULT_MIN_AVAILABLE_WSTETH_WEI",
    "DEFAULT_SINGLE_EXIT_MAX_SIZE_ETH",
    "DEFAULT_SIZE_LADDER_ETH",
    "DISCLAIMER",
    "EIP170_EXECUTOR_REMAINING_BYTES",
    "ETH_SENTINEL_ADDRESS",
    "FLUID_DEX_FACTORY_ADDRESS",
    "FLUID_DEX_RESERVES_RESOLVER2_ADDRESS",
    "FLUID_RESERVE_SCALE",
    "FLUID_SWAP_RESULT_RETURN_BYTES",
    "FLUID_WSTETH_ETH_POOL_ADDRESS",
    "FLUID_WSTETH_ETH_POOL_KEY",
    "FLUID_WSTETH_PROBE_SCHEMA",
    "GWEI",
    "LIVE_EVIDENCE_STAGE_SEQUENCE_2RPC",
    "LIVE_TWO_RPC_EXPECTED_REQUESTS",
    "MAX_DEPTH_CLIFF_BPS_THRESHOLD",
    "MAX_FLUID_VS_EKUBO_GAS_DELTA",
    "MAX_LADDER_LEN",
    "MAX_LADDER_SIZE_ETH",
    "MAX_LIVE_PROBE_REQUESTS",
    "MILLIBPS_SCALE",
    "MIN_LADDER_LEN",
    "MIN_LIVE_PROBE_REQUESTS",
    "MULTICALL3_ADDRESS",
    "PIPS_SCALE",
    "QUOTE_UNAVAILABLE_EMPTY_REVERT",
    "QUOTE_UNAVAILABLE_MALFORMED_RESULT_LEN",
    "QUOTE_UNAVAILABLE_OTHER_REVERT_SELECTOR",
    "QUOTE_UNAVAILABLE_REASONS",
    "QUOTE_UNAVAILABLE_ZERO_OUT",
    "RAY",
    "RESOLVER_RETURN_BYTES",
    "RESOLVER_WORD_COUNT",
    "SEL_FLUID_DEX_SWAP_RESULT",
    "SEL_FLUID_DEX_SWAP_RESULT_HEX",
    "SEL_FLUID_SWAP_IN",
    "SEL_FLUID_SWAP_IN_HEX",
    "SEL_GET_BLOCK_HASH",
    "SEL_GET_BLOCK_NUMBER",
    "SEL_GET_CHAIN_ID",
    "SEL_GET_POOL_RESERVES_ADJUSTED",
    "SEL_GET_POOL_RESERVES_ADJUSTED_HEX",
    "SEL_STETH_PER_TOKEN",
    "VERDICT_EVALUATE_FLUID_FOR_MULTI_EXIT_SURGES",
    "VERDICT_EVALUATE_FLUID_IMMEDIATELY",
    "VERDICT_KEEP_EKUBO_FIRST_HOP_ONLY",
    "WAD",
    "WSTETH_ADDRESS",
    "ZERO_ADDRESS",
    "ZERO_HASH32",
    "ElMulticallDecodeError",
    "StrictJsonError",
    "build_fluid_wsteth_single_batch_calls",
    "build_reth_fluid_wsteth_probe_report",
    "compute_first_hop_adapter_verdict",
    "compute_probe_binding_sha256",
    "decode_fluid_pool_reserves_adjusted",
    "decode_fluid_swap_in_result",
    "decode_fluid_wsteth_single_batch_result",
    "encode_fluid_swap_in_calldata",
    "encode_fluid_wsteth_single_batch_calldata",
    "encode_get_block_hash_calldata",
    "encode_get_pool_reserves_adjusted_calldata",
    "quote_ekubo_eth_wsteth_exact_in",
    "render_reth_fluid_wsteth_probe_markdown",
    "seal_reth_fluid_wsteth_probe_report",
    "strict_json_loads",
    "validate_size_ladder_eth",
    "verify_reth_fluid_wsteth_probe_report",
]
