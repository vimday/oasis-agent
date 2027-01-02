"""Zero-float Ethereum Mainnet Curve rETH & wstETH/rETH Liquidity Depth & Adapter Verdict Probe.

Pure-integer, read-only, zero-cost (``USD 0``) probe grounded in the 4 live-verified Ethereum
Mainnet Curve pools discovered via Curve ``MetaRegistry`` (``0xf98b45fa…79fc``) at block
``26,761,003`` following Balancer's late-2026 BIP-928 wind-down:

1. ``curve_weth_reth_ng`` (``0x9efe1a1c…32af``): StableSwap-NG, ``get_dy(int128,int128,uint256)``
   selector ``0x5e0d443f``, ``coins(0) = WETH``, ``coins(1) = rETH`` (direct ``WETH -> rETH``).
2. ``curve_weth_reth_crypto`` (``0x0f315981…4d0f``): CryptoSwap, ``get_dy(uint256,uint256,uint256)``
   selector ``0x556d6e9f``, ``coins(0) = WETH``, ``coins(1) = rETH`` (direct ``WETH -> rETH``).
3. ``curve_reth_wsteth_stable`` (``0x447ddd49…cb08``): StableSwap, ``get_dy(int128,int128,uint256)``
   selector ``0x5e0d443f``, ``coins(0) = rETH``, ``coins(1) = wstETH``
   (second-leg ``wstETH -> rETH``).
4. ``curve_wsteth_reth_crypto`` (``0x2570f1bd…7193``): CryptoSwap,
   ``get_dy(uint256,uint256,uint256)`` selector ``0x556d6e9f``, ``coins(0) = wstETH``,
   ``coins(1) = rETH`` (second-leg ``wstETH -> rETH``).

Core capabilities:
1. Canonical 2-RPC (single-batch) and 3-RPC (2-batch exact live ``stEthPerToken()``)
   ``Multicall3.aggregate3`` encoding/decoding with chain-ID (``1``), block-number, and
   ``getBlockHash(N - 1) == parent_hash`` guards plus dynamic on-chain ``coins(0)/coins(1)``
   identity verification and ``allowFailure=True`` handling for out-of-depth ``get_dy`` calls.
2. Exact pure-integer quote analytics across ``DEFAULT_SIZE_LADDER_ETH = (1, 5, 10, 24, 28, 56)``
   ETH, preserving strict asset-unit isolation between direct ``WETH -> rETH`` quotes and
   second-leg ``wstETH -> rETH`` quotes.
3. Optional 0-RPC head-to-head baseline comparison against fail-closed verified
   ``oasis.reth-cl-tick-bitmap-probe.v1`` (Ekubo / UniV4 direct ``ETH -> rETH``) and
   ``oasis.reth-wsteth-pools-snapshot.v1`` (UniV4 ``wstETH -> rETH``) snapshots using exact
   integer bisection over canonical multi-tick quoters.
4. Deterministic EIP-170 adapter verdict (``keep_ekubo_univ4_only``,
   ``evaluate_curve_direct_adapter``, ``evaluate_curve_wsteth_second_leg_adapter``,
   ``evaluate_both_curve_adapters``) protecting ``OasisAtomicRethBurnExecutor``'s ``2,429 B``
   bytecode margin.
5. Fail-closed verifier ``verify_reth_curve_venues_probe_report`` and zero-float Markdown
   renderer ``render_reth_curve_venues_probe_markdown``.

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
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from oasis_agent.fastpath.cl_multitick_router import (
    DEFAULT_MAX_TICK_STEPS,
    quote_pool_multitick_exact_out,
)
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
from oasis_agent.fastpath.reth_split_backtest import (
    PROBE_SCHEMA as CL_PROBE_SCHEMA,
)
from oasis_agent.fastpath.reth_split_backtest import (
    FrozenOrderbook,
    parse_probe_orderbook,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS,
    MAX_TICKS_PER_POOL,
    MIN_TICKS_PER_POOL,
    quote_univ4_wsteth_reth_exact_out,
)
from oasis_agent.models.common import canonical_json, sha256_hex

CURVE_VENUES_PROBE_SCHEMA: Final[str] = "oasis.reth-curve-venues-probe.v1"

DISCLAIMER: Final[str] = (
    "Observation and shadow Curve rETH liquidity depth and adapter verdict probe only. "
    "Non-executable: zero signing, zero broadcasts, zero paid RPC (rpc_cost_usd_micros: 0), "
    "and strictly excluded from the direct-pool 5 bps release gate."
)

# Canonical Ethereum Mainnet constants & addresses (lowercase).
CHAIN_ID: Final[int] = 1
WAD: Final[int] = 10**18
GWEI: Final[int] = 10**9
BPS_SCALE: Final[int] = 10_000
PIPS_SCALE: Final[int] = 1_000_000
CURVE_FEE_DENOMINATOR: Final[int] = 10**10
UINT256_MAX: Final[int] = (1 << 256) - 1
UINT64_MAX: Final[int] = (1 << 64) - 1
INT128_BOUND: Final[int] = 1 << 127

ZERO_ADDRESS: Final[str] = "0x" + "0" * 40
ZERO_HASH32: Final[str] = "0x" + "0" * 64
MULTICALL3_ADDRESS: Final[str] = "0xca11bde05977b3631167028862be2a173976ca11"

WETH_ADDRESS: Final[str] = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
RETH_ADDRESS: Final[str] = "0xae78736cd615f374d3085123a210448e74fc6393"
WSTETH_ADDRESS: Final[str] = "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0"
CURVE_METAREGISTRY_ADDRESS: Final[str] = "0xf98b45fa17de75fb1ad0e7afd971b0ca00e379fc"

# Live-verified Mainnet Curve pool addresses (block 26,761,003).
CURVE_WETH_RETH_NG_ADDRESS: Final[str] = "0x9efe1a1cbd6ca51ee8319afc4573d253c3b732af"
CURVE_WETH_RETH_CRYPTO_ADDRESS: Final[str] = "0x0f3159811670c117c372428d4e69ac32325e4d0f"
CURVE_RETH_WSTETH_STABLE_ADDRESS: Final[str] = "0x447ddd4960d9fdbf6af9a790560d0af76795cb08"
CURVE_WSTETH_RETH_CRYPTO_ADDRESS: Final[str] = "0x2570f1bd5d2735314fc102eb12fc1afe9e6e7193"

# Pool roles and ABI flavors.
ROLE_DIRECT_WETH_RETH: Final[str] = "direct_weth_reth"
ROLE_SECOND_LEG_WSTETH_RETH: Final[str] = "second_leg_wsteth_reth"
POOL_ROLE_SET: Final[frozenset[str]] = frozenset(
    {ROLE_DIRECT_WETH_RETH, ROLE_SECOND_LEG_WSTETH_RETH}
)

POOL_TYPE_STABLESWAP_NG: Final[str] = "stableswap_ng"
POOL_TYPE_STABLESWAP: Final[str] = "stableswap"
POOL_TYPE_CRYPTOSWAP: Final[str] = "cryptoswap"
POOL_TYPE_SET: Final[frozenset[str]] = frozenset(
    {POOL_TYPE_STABLESWAP_NG, POOL_TYPE_STABLESWAP, POOL_TYPE_CRYPTOSWAP}
)

GET_DY_ABI_INT128: Final[str] = "int128"
GET_DY_ABI_UINT256: Final[str] = "uint256"
GET_DY_ABI_SET: Final[frozenset[str]] = frozenset({GET_DY_ABI_INT128, GET_DY_ABI_UINT256})

# Dynamically computed 4-byte Solidity/Vyper selectors (zero hardcoded typos).
SEL_GET_CHAIN_ID: Final[bytes] = keccak(b"getChainId()")[:4]
SEL_GET_BLOCK_NUMBER: Final[bytes] = keccak(b"getBlockNumber()")[:4]
SEL_GET_BLOCK_HASH: Final[bytes] = keccak(b"getBlockHash(uint256)")[:4]
SEL_GET_EXCHANGE_RATE: Final[bytes] = keccak(b"getExchangeRate()")[:4]
SEL_STETH_PER_TOKEN: Final[bytes] = keccak(b"stEthPerToken()")[:4]
SEL_COINS: Final[bytes] = keccak(b"coins(uint256)")[:4]
SEL_BALANCES: Final[bytes] = keccak(b"balances(uint256)")[:4]
SEL_FEE: Final[bytes] = keccak(b"fee()")[:4]
SEL_GET_DY_INT128: Final[bytes] = keccak(b"get_dy(int128,int128,uint256)")[:4]
SEL_GET_DY_UINT256: Final[bytes] = keccak(b"get_dy(uint256,uint256,uint256)")[:4]

# Canonical ladder & adapter-decision constants.
DEFAULT_SIZE_LADDER_ETH: Final[tuple[int, ...]] = (1, 5, 10, 24, 28, 56)
MIN_LADDER_LEN: Final[int] = 1
MAX_LADDER_LEN: Final[int] = 16
MAX_LADDER_SIZE_ETH: Final[int] = 10_000

MIN_ADAPTER_RETH_RESERVE_WEI: Final[int] = 20 * WAD
MIN_ADAPTER_EVALUATION_SIZE_ETH: Final[int] = 24
MAX_SAFE_RESERVE_UTILIZATION_BPS: Final[int] = 9_000
DEFAULT_CURVE_DIRECT_ESTIMATED_GAS: Final[int] = 310_000
DEFAULT_CURVE_WSTETH_ESTIMATED_GAS: Final[int] = 420_000
EXECUTOR_EIP170_BYTECODE_MARGIN_BYTES: Final[int] = 2_429

# Deterministic EIP-170 adapter verdicts.
VERDICT_KEEP_EKUBO_UNIV4_ONLY: Final[str] = "keep_ekubo_univ4_only"
VERDICT_EVALUATE_CURVE_DIRECT: Final[str] = "evaluate_curve_direct_adapter"
VERDICT_EVALUATE_CURVE_WSTETH_SECOND_LEG: Final[str] = "evaluate_curve_wsteth_second_leg_adapter"
VERDICT_EVALUATE_BOTH_CURVE: Final[str] = "evaluate_both_curve_adapters"
ADAPTER_VERDICT_SET: Final[frozenset[str]] = frozenset(
    {
        VERDICT_KEEP_EKUBO_UNIV4_ONLY,
        VERDICT_EVALUATE_CURVE_DIRECT,
        VERDICT_EVALUATE_CURVE_WSTETH_SECOND_LEG,
        VERDICT_EVALUATE_BOTH_CURVE,
    }
)

DECISION_BASIS_HEAD_TO_HEAD: Final[str] = "head_to_head_baseline"
DECISION_BASIS_PARTIAL_BASELINE: Final[str] = "partial_baseline"
DECISION_BASIS_STANDALONE: Final[str] = "standalone_net_spread"
DECISION_BASIS_SET: Final[frozenset[str]] = frozenset(
    {
        DECISION_BASIS_HEAD_TO_HEAD,
        DECISION_BASIS_PARTIAL_BASELINE,
        DECISION_BASIS_STANDALONE,
    }
)

QUOTE_UNAVAILABLE_REVERTED: Final[str] = "get_dy_reverted"
QUOTE_UNAVAILABLE_ZERO_OUT: Final[str] = "zero_output"
QUOTE_UNAVAILABLE_NO_STETH_RATE: Final[str] = "steth_per_token_unavailable"
QUOTE_UNAVAILABLE_REASONS: Final[frozenset[str]] = frozenset(
    {
        QUOTE_UNAVAILABLE_REVERTED,
        QUOTE_UNAVAILABLE_ZERO_OUT,
        QUOTE_UNAVAILABLE_NO_STETH_RATE,
    }
)

# Capture modes & live RPC bounds.
CAPTURE_MODE_OFFLINE_SNAPSHOT: Final[str] = "offline_snapshot"
CAPTURE_MODE_LIVE_EL_PROBE: Final[str] = "live_el_probe"
CAPTURE_MODES: Final[frozenset[str]] = frozenset(
    {CAPTURE_MODE_OFFLINE_SNAPSHOT, CAPTURE_MODE_LIVE_EL_PROBE}
)

LIVE_TWO_RPC_EXPECTED_REQUESTS: Final[int] = 2
LIVE_THREE_RPC_EXPECTED_REQUESTS: Final[int] = 3
MIN_LIVE_PROBE_REQUESTS: Final[int] = 2
MAX_LIVE_PROBE_REQUESTS: Final[int] = 6
ALLOWED_PROBE_RPC_METHODS: Final[frozenset[str]] = frozenset({"eth_getBlockByNumber", "eth_call"})

LIVE_EVIDENCE_STAGE_SEQUENCE_2RPC: Final[tuple[tuple[str, str], ...]] = (
    ("header", "eth_getBlockByNumber"),
    ("multicall3_single_batch_curve_venues", "eth_call"),
)
LIVE_EVIDENCE_STAGE_SEQUENCE_3RPC: Final[tuple[tuple[str, str], ...]] = (
    ("header", "eth_getBlockByNumber"),
    ("multicall3_batch1_rates_and_pools", "eth_call"),
    ("multicall3_batch2_get_dy_ladder", "eth_call"),
)


@dataclass(frozen=True, slots=True)
class CurvePoolSpec:
    """Immutable specification of one live-verified Ethereum Mainnet Curve rETH pool."""

    pool_key: str
    address: str
    pool_type: str
    get_dy_abi: str
    leg_role: str
    expected_coins: tuple[str, str]
    input_token_address: str
    input_symbol: str
    input_index: int
    reth_index: int

    @property
    def get_dy_selector_bytes(self) -> bytes:
        return SEL_GET_DY_INT128 if self.get_dy_abi == GET_DY_ABI_INT128 else SEL_GET_DY_UINT256

    @property
    def get_dy_selector_hex(self) -> str:
        return "0x" + self.get_dy_selector_bytes.hex()


CANONICAL_CURVE_POOLS: Final[tuple[CurvePoolSpec, ...]] = (
    CurvePoolSpec(
        pool_key="curve_weth_reth_ng",
        address=CURVE_WETH_RETH_NG_ADDRESS,
        pool_type=POOL_TYPE_STABLESWAP_NG,
        get_dy_abi=GET_DY_ABI_INT128,
        leg_role=ROLE_DIRECT_WETH_RETH,
        expected_coins=(WETH_ADDRESS, RETH_ADDRESS),
        input_token_address=WETH_ADDRESS,
        input_symbol="WETH",
        input_index=0,
        reth_index=1,
    ),
    CurvePoolSpec(
        pool_key="curve_weth_reth_crypto",
        address=CURVE_WETH_RETH_CRYPTO_ADDRESS,
        pool_type=POOL_TYPE_CRYPTOSWAP,
        get_dy_abi=GET_DY_ABI_UINT256,
        leg_role=ROLE_DIRECT_WETH_RETH,
        expected_coins=(WETH_ADDRESS, RETH_ADDRESS),
        input_token_address=WETH_ADDRESS,
        input_symbol="WETH",
        input_index=0,
        reth_index=1,
    ),
    CurvePoolSpec(
        pool_key="curve_reth_wsteth_stable",
        address=CURVE_RETH_WSTETH_STABLE_ADDRESS,
        pool_type=POOL_TYPE_STABLESWAP,
        get_dy_abi=GET_DY_ABI_INT128,
        leg_role=ROLE_SECOND_LEG_WSTETH_RETH,
        expected_coins=(RETH_ADDRESS, WSTETH_ADDRESS),
        input_token_address=WSTETH_ADDRESS,
        input_symbol="wstETH",
        input_index=1,
        reth_index=0,
    ),
    CurvePoolSpec(
        pool_key="curve_wsteth_reth_crypto",
        address=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
        pool_type=POOL_TYPE_CRYPTOSWAP,
        get_dy_abi=GET_DY_ABI_UINT256,
        leg_role=ROLE_SECOND_LEG_WSTETH_RETH,
        expected_coins=(WSTETH_ADDRESS, RETH_ADDRESS),
        input_token_address=WSTETH_ADDRESS,
        input_symbol="wstETH",
        input_index=0,
        reth_index=1,
    ),
)

CANONICAL_CURVE_POOL_BY_KEY: Final[Mapping[str, CurvePoolSpec]] = {
    spec.pool_key: spec for spec in CANONICAL_CURVE_POOLS
}
CANONICAL_CURVE_POOL_KEYS: Final[tuple[str, ...]] = tuple(
    spec.pool_key for spec in CANONICAL_CURVE_POOLS
)

# Regex validators.
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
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
        "baseline_comparison",
        "pools",
        "adapter_decision",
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
        "curve_metaregistry_address",
        "weth_address",
        "reth_address",
        "wsteth_address",
        "cl_probe_schema",
        "cl_probe_sha256",
        "cl_probe_file_sha256",
        "cl_probe_block_number",
        "cl_probe_block_hash",
        "wsteth_pools_schema",
        "wsteth_pools_sha256",
        "wsteth_pools_file_sha256",
        "wsteth_pools_block_number",
        "wsteth_pools_block_hash",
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
        "min_adapter_reth_reserve_wei",
        "min_adapter_evaluation_size_eth",
        "max_safe_reserve_utilization_bps",
        "curve_direct_estimated_gas",
        "curve_wsteth_estimated_gas",
        "curve_direct_estimated_gas_cost_wei",
        "curve_wsteth_estimated_gas_cost_wei",
        "executor_eip170_bytecode_margin_bytes",
    }
)

_PROTOCOL_RATES_KEYS: Final[frozenset[str]] = frozenset(
    {
        "reth_exchange_rate_wad",
        "steth_per_token_wad",
        "steth_per_token_available",
    }
)

_BASELINE_COMPARISON_KEYS: Final[frozenset[str]] = frozenset(
    {
        "direct_baseline_available",
        "wsteth_second_leg_baseline_available",
        "direct_ladder",
        "wsteth_second_leg_ladder",
    }
)

_DIRECT_BASELINE_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "size_eth",
        "size_eth_wei",
        "quotable",
        "venue",
        "reth_out_wei",
        "burn_eth_value_wei",
        "gross_edge_wei",
        "gross_edge_bps",
    }
)

_WSTETH_BASELINE_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "size_eth",
        "size_eth_wei",
        "input_wsteth_wei",
        "implied_wsteth_eth_cost_wei",
        "quotable",
        "venue",
        "reth_out_wei",
        "burn_eth_value_wei",
        "second_leg_gross_edge_wei",
        "second_leg_gross_edge_bps",
    }
)

_POOL_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "pool_key",
        "address",
        "pool_type",
        "get_dy_abi",
        "get_dy_selector",
        "leg_role",
        "coin0_address",
        "coin1_address",
        "coin_identity_verified",
        "input_token_address",
        "input_symbol",
        "input_index",
        "reth_index",
        "balance0_wei",
        "balance1_wei",
        "input_reserve_wei",
        "reth_reserve_wei",
        "input_reserve_eth_value_wei",
        "reth_reserve_eth_value_wei",
        "total_tvl_eth_wei",
        "fee_raw",
        "fee_pips",
        "fee_bps",
        "meets_min_reth_reserve",
        "qualifies_for_adapter_evaluation",
        "qualifying_sizes_eth",
        "max_quotable_size_eth",
        "max_safe_size_eth",
        "quotes",
    }
)

_QUOTE_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "size_eth",
        "size_eth_wei",
        "input_symbol",
        "input_amount_wei",
        "quotable",
        "quote_unavailable_reason",
        "reth_out_wei",
        "burn_eth_value_wei",
        "reserve_utilization_bps",
        "reserve_exhausted_gt_90pct",
        "gross_edge_wei",
        "gross_edge_bps",
        "effective_reth_per_wsteth_wad",
        "implied_wsteth_eth_cost_wei",
        "second_leg_gross_edge_wei",
        "second_leg_gross_edge_bps",
        "net_edge_after_gas_wei",
        "net_edge_after_gas_bps",
        "baseline_venue",
        "baseline_quotable",
        "baseline_reth_out_wei",
        "baseline_burn_eth_value_wei",
        "baseline_gross_edge_bps",
        "curve_vs_baseline_reth_delta_wei",
        "curve_vs_baseline_delta_bps",
        "curve_beats_baseline",
    }
)

_ADAPTER_DECISION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "adapter_verdict",
        "direct_adapter_recommended",
        "wsteth_second_leg_adapter_recommended",
        "qualifying_direct_pools",
        "qualifying_wsteth_second_leg_pools",
        "eip170_bytecode_margin_protected",
        "decision_basis",
    }
)

_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "pool_count",
        "direct_pool_count",
        "wsteth_second_leg_pool_count",
        "pools_meeting_min_reth_reserve_count",
        "total_curve_reth_reserve_wei",
        "direct_curve_reth_reserve_wei",
        "wsteth_second_leg_curve_reth_reserve_wei",
        "total_curve_tvl_eth_wei",
        "reference_size_eth",
        "best_direct_ref_pool",
        "best_direct_ref_gross_edge_bps",
        "best_direct_ref_vs_baseline_delta_bps",
        "best_wsteth_second_leg_ref_pool",
        "best_wsteth_second_leg_ref_gross_edge_bps",
        "best_wsteth_second_leg_ref_vs_baseline_delta_bps",
        "adapter_verdict",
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
        "reth_exchange_rate_wad",
        "steth_per_token_wad",
        "size_ladder_eth",
        "pools",
    }
)

_SNAPSHOT_POOL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "address",
        "coin0_address",
        "coin1_address",
        "balance0_wei",
        "balance1_wei",
        "fee_raw",
        "quotes_by_size_eth",
    }
)

_SNAPSHOT_QUOTE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "input_amount_wei",
        "quotable",
        "reth_out_wei",
        "quote_unavailable_reason",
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


def _is_int(value: object) -> bool:
    return type(value) is int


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


def compute_wsteth_input_wei(size_eth: int, steth_per_token_wad: int) -> int:
    """Compute exact pure-integer ``wstETH`` input equivalent to ``size_eth`` ETH."""
    eth_int = _parse_strict_int(size_eth, "size_eth", min_value=1, max_value=MAX_LADDER_SIZE_ETH)
    rate = _parse_uint256_input(steth_per_token_wad, "steth_per_token_wad", allow_zero=False)
    amount_eth_wei = eth_int * WAD
    dx_wsteth = (amount_eth_wei * WAD) // rate
    if dx_wsteth <= 0:
        raise ValueError(f"computed wstETH input underflowed to 0 for {eth_int} ETH at rate {rate}")
    return dx_wsteth


def compute_probe_binding_sha256(
    *,
    chain_id: int,
    block_number: int,
    block_hash: str,
    parent_hash: str,
    cl_probe_sha256: str | None,
    wsteth_pools_sha256: str | None,
    size_ladder_eth: Sequence[int],
    pool_addresses: Sequence[str],
) -> str:
    """Compute canonical provenance binding digest across block, baselines, ladder, and pools."""
    payload = {
        "chain_id": chain_id,
        "block_number": block_number,
        "block_hash": block_hash,
        "parent_hash": parent_hash,
        "cl_probe_sha256": cl_probe_sha256,
        "wsteth_pools_sha256": wsteth_pools_sha256,
        "size_ladder_eth": list(size_ladder_eth),
        "pool_addresses": list(pool_addresses),
    }
    return sha256_hex(canonical_json(payload))


# ---------------------------------------------------------------------------
# Canonical Multicall3.aggregate3 codecs (3-RPC 2-batch + 2-RPC single-batch)
# ---------------------------------------------------------------------------


def encode_get_block_hash_calldata(block_number: int) -> bytes:
    """Encode ``Multicall3.getBlockHash(uint256)`` calldata (36 bytes)."""
    num = _parse_strict_int(block_number, "block_number", min_value=0, max_value=UINT64_MAX)
    return SEL_GET_BLOCK_HASH + abi_encode(["uint256"], [num])


def encode_curve_coins_calldata(index: int) -> bytes:
    """Encode Curve ``coins(uint256)`` calldata (36 bytes)."""
    idx = _parse_strict_int(index, "coin_index", min_value=0, max_value=1)
    return SEL_COINS + abi_encode(["uint256"], [idx])


def encode_curve_balances_calldata(index: int) -> bytes:
    """Encode Curve ``balances(uint256)`` calldata (36 bytes)."""
    idx = _parse_strict_int(index, "balance_index", min_value=0, max_value=1)
    return SEL_BALANCES + abi_encode(["uint256"], [idx])


def encode_curve_get_dy_calldata(spec: CurvePoolSpec, dx_wei: int) -> bytes:
    """Encode Curve ``get_dy`` using exact ``int128`` or ``uint256`` ABI selector per pool."""
    dx = _parse_uint256_input(dx_wei, "dx_wei", allow_zero=False)
    if spec.get_dy_abi == GET_DY_ABI_INT128:
        return SEL_GET_DY_INT128 + abi_encode(
            ["int128", "int128", "uint256"],
            [spec.input_index, spec.reth_index, dx],
        )
    if spec.get_dy_abi == GET_DY_ABI_UINT256:
        return SEL_GET_DY_UINT256 + abi_encode(
            ["uint256", "uint256", "uint256"],
            [spec.input_index, spec.reth_index, dx],
        )
    raise ValueError(f"unsupported get_dy_abi for {spec.pool_key}: {spec.get_dy_abi!r}")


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
    batch_label: str,
) -> None:
    if len(results) < 3:
        raise ElMulticallDecodeError(f"{batch_label} missing Multicall3 guard subcalls")
    for idx, name in (
        (0, "getChainId"),
        (1, "getBlockNumber"),
        (2, "getBlockHash(N-1)"),
    ):
        if results[idx][0] is not True:
            raise ElMulticallDecodeError(f"{batch_label} guard {name} reverted")

    chain_id = _decode_uint256_word(results[0][1], f"{batch_label}.getChainId")
    if chain_id != CHAIN_ID:
        raise ElMulticallDecodeError(
            f"{batch_label} chain_id mismatch: got {chain_id}, expected {CHAIN_ID}"
        )
    mc_block = _decode_uint256_word(results[1][1], f"{batch_label}.getBlockNumber")
    if mc_block != expected_block_number:
        raise ElMulticallDecodeError(
            f"{batch_label} block_number drift: multicall={mc_block}, "
            f"header={expected_block_number}"
        )
    mc_parent = _decode_hash32_word(results[2][1], f"{batch_label}.getBlockHash")
    if mc_parent != expected_parent_hash:
        raise ElMulticallDecodeError(
            f"{batch_label} parent_hash drift/reorg: multicall={mc_parent}, "
            f"header={expected_parent_hash}"
        )


def _decode_pool_metadata_slice(
    spec: CurvePoolSpec,
    slice_results: Sequence[tuple[bool, bytes]],
) -> dict[str, Any]:
    if len(slice_results) != 5:
        raise ElMulticallDecodeError(f"{spec.pool_key} metadata requires exactly 5 subcalls")
    names = ("coins(0)", "coins(1)", "balances(0)", "balances(1)", "fee()")
    for idx, label in enumerate(names):
        if slice_results[idx][0] is not True:
            raise ElMulticallDecodeError(f"{spec.pool_key}.{label} subcall reverted")

    coin0 = decode_address_word(slice_results[0][1], f"{spec.pool_key}.coins(0)")
    coin1 = decode_address_word(slice_results[1][1], f"{spec.pool_key}.coins(1)")
    expected0, expected1 = spec.expected_coins
    if coin0 != expected0 or coin1 != expected1:
        raise ElMulticallDecodeError(
            f"{spec.pool_key} coin identity mismatch: got ({coin0}, {coin1}), "
            f"expected ({expected0}, {expected1})"
        )
    coins_pair = (coin0, coin1)
    if (
        coins_pair[spec.input_index] != spec.input_token_address
        or coins_pair[spec.reth_index] != RETH_ADDRESS
    ):
        raise ElMulticallDecodeError(f"{spec.pool_key} input/rETH index orientation mismatch")

    bal0 = _decode_uint256_word(slice_results[2][1], f"{spec.pool_key}.balances(0)")
    bal1 = _decode_uint256_word(slice_results[3][1], f"{spec.pool_key}.balances(1)")
    fee_raw = _decode_uint256_word(slice_results[4][1], f"{spec.pool_key}.fee()")
    if fee_raw >= CURVE_FEE_DENOMINATOR:
        raise ElMulticallDecodeError(
            f"{spec.pool_key}.fee() out of Curve denominator range: {fee_raw}"
        )
    return {
        "address": spec.address,
        "coin0_address": coin0,
        "coin1_address": coin1,
        "balance0_wei": bal0,
        "balance1_wei": bal1,
        "fee_raw": fee_raw,
    }


def _decode_get_dy_subcall(
    *,
    success: bool,
    raw_bytes: bytes,
    input_amount_wei: int,
    label: str,
) -> dict[str, Any]:
    if not success:
        return {
            "input_amount_wei": str(input_amount_wei),
            "quotable": False,
            "reth_out_wei": None,
            "quote_unavailable_reason": QUOTE_UNAVAILABLE_REVERTED,
        }
    reth_out = _decode_uint256_word(raw_bytes, label)
    if reth_out == 0:
        return {
            "input_amount_wei": str(input_amount_wei),
            "quotable": False,
            "reth_out_wei": None,
            "quote_unavailable_reason": QUOTE_UNAVAILABLE_ZERO_OUT,
        }
    return {
        "input_amount_wei": str(input_amount_wei),
        "quotable": True,
        "reth_out_wei": str(reth_out),
        "quote_unavailable_reason": None,
    }


def build_curve_venues_batch1_calls(
    *,
    pinned_block_number: int,
) -> list[tuple[str, bool, bytes]]:
    """Build Batch 1 ``Multicall3.aggregate3`` subcalls (guards, rates, and 4-pool metadata)."""
    block_num = _parse_strict_int(
        pinned_block_number, "pinned_block_number", min_value=1, max_value=UINT64_MAX
    )
    calls: list[tuple[str, bool, bytes]] = [
        (MULTICALL3_ADDRESS, False, SEL_GET_CHAIN_ID),
        (MULTICALL3_ADDRESS, False, SEL_GET_BLOCK_NUMBER),
        (MULTICALL3_ADDRESS, False, encode_get_block_hash_calldata(block_num - 1)),
        (RETH_ADDRESS, False, SEL_GET_EXCHANGE_RATE),
        (WSTETH_ADDRESS, True, SEL_STETH_PER_TOKEN),
    ]
    for spec in CANONICAL_CURVE_POOLS:
        calls.extend(
            [
                (spec.address, False, encode_curve_coins_calldata(0)),
                (spec.address, False, encode_curve_coins_calldata(1)),
                (spec.address, False, encode_curve_balances_calldata(0)),
                (spec.address, False, encode_curve_balances_calldata(1)),
                (spec.address, False, SEL_FEE),
            ]
        )
    return calls


def encode_curve_venues_batch1_calldata(*, pinned_block_number: int) -> str:
    """Encode Batch 1 ``Multicall3.aggregate3`` 0x-prefixed hex calldata."""
    return encode_aggregate3_calldata(
        build_curve_venues_batch1_calls(pinned_block_number=pinned_block_number)
    )


def decode_curve_venues_batch1_result(
    raw_result: object,
    *,
    expected_block_number: int,
    expected_parent_hash: str,
) -> dict[str, Any]:
    """Decode and fail-closed verify Batch 1 rates and 4-pool coin/balance/fee state."""
    block_num = _parse_strict_int(
        expected_block_number, "expected_block_number", min_value=1, max_value=UINT64_MAX
    )
    if not _is_lower_hash32(expected_parent_hash):
        raise ValueError("expected_parent_hash must be a non-zero lowercase 32-byte hash")

    expected_count = 5 + 5 * len(CANONICAL_CURVE_POOLS)
    results = decode_aggregate3_return(raw_result, expected_count)
    _verify_multicall3_guards(
        results,
        expected_block_number=block_num,
        expected_parent_hash=expected_parent_hash,
        batch_label="curve_batch1",
    )

    if results[3][0] is not True:
        raise ElMulticallDecodeError("RocketTokenRETH.getExchangeRate() reverted")
    reth_rate = _decode_uint256_word(results[3][1], "RocketTokenRETH.getExchangeRate")
    if reth_rate == 0:
        raise ElMulticallDecodeError("RocketTokenRETH.getExchangeRate() returned 0")

    steth_rate: int | None
    if results[4][0] is True:
        decoded_steth = _decode_uint256_word(results[4][1], "wstETH.stEthPerToken")
        if decoded_steth == 0:
            raise ElMulticallDecodeError("wstETH.stEthPerToken() returned 0")
        steth_rate = decoded_steth
    else:
        steth_rate = None

    pools_meta: dict[str, dict[str, Any]] = {}
    cursor = 5
    for spec in CANONICAL_CURVE_POOLS:
        pools_meta[spec.pool_key] = _decode_pool_metadata_slice(spec, results[cursor : cursor + 5])
        cursor += 5

    return {
        "reth_exchange_rate_wad": reth_rate,
        "steth_per_token_wad": steth_rate,
        "pools": pools_meta,
    }


def build_curve_venues_batch2_calls(
    *,
    pinned_block_number: int,
    size_ladder_eth: Sequence[int] = DEFAULT_SIZE_LADDER_ETH,
    steth_per_token_wad: int | None,
) -> list[tuple[str, bool, bytes]]:
    """Build Batch 2 ``Multicall3.aggregate3`` subcalls (guards + exact ``get_dy`` ladder)."""
    block_num = _parse_strict_int(
        pinned_block_number, "pinned_block_number", min_value=1, max_value=UINT64_MAX
    )
    ladder = validate_size_ladder_eth(size_ladder_eth)
    steth_rate = (
        None
        if steth_per_token_wad is None
        else _parse_uint256_input(steth_per_token_wad, "steth_per_token_wad", allow_zero=False)
    )

    calls: list[tuple[str, bool, bytes]] = [
        (MULTICALL3_ADDRESS, False, SEL_GET_CHAIN_ID),
        (MULTICALL3_ADDRESS, False, SEL_GET_BLOCK_NUMBER),
        (MULTICALL3_ADDRESS, False, encode_get_block_hash_calldata(block_num - 1)),
    ]
    for spec in CANONICAL_CURVE_POOLS:
        if spec.leg_role == ROLE_DIRECT_WETH_RETH:
            calls.extend(
                (spec.address, True, encode_curve_get_dy_calldata(spec, size_eth * WAD))
                for size_eth in ladder
            )
        elif steth_rate is not None:
            calls.extend(
                (
                    spec.address,
                    True,
                    encode_curve_get_dy_calldata(
                        spec, compute_wsteth_input_wei(size_eth, steth_rate)
                    ),
                )
                for size_eth in ladder
            )
    return calls


def encode_curve_venues_batch2_calldata(
    *,
    pinned_block_number: int,
    size_ladder_eth: Sequence[int] = DEFAULT_SIZE_LADDER_ETH,
    steth_per_token_wad: int | None,
) -> str:
    """Encode Batch 2 ``Multicall3.aggregate3`` 0x-prefixed hex calldata."""
    return encode_aggregate3_calldata(
        build_curve_venues_batch2_calls(
            pinned_block_number=pinned_block_number,
            size_ladder_eth=size_ladder_eth,
            steth_per_token_wad=steth_per_token_wad,
        )
    )


def decode_curve_venues_batch2_result(
    raw_result: object,
    *,
    expected_block_number: int,
    expected_parent_hash: str,
    size_ladder_eth: Sequence[int] = DEFAULT_SIZE_LADDER_ETH,
    steth_per_token_wad: int | None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Decode Batch 2 ``get_dy`` ladder quotes per pool and ladder size."""
    block_num = _parse_strict_int(
        expected_block_number, "expected_block_number", min_value=1, max_value=UINT64_MAX
    )
    if not _is_lower_hash32(expected_parent_hash):
        raise ValueError("expected_parent_hash must be a non-zero lowercase 32-byte hash")
    ladder = validate_size_ladder_eth(size_ladder_eth)
    steth_rate = (
        None
        if steth_per_token_wad is None
        else _parse_uint256_input(steth_per_token_wad, "steth_per_token_wad", allow_zero=False)
    )

    active_pool_count = sum(
        1
        for spec in CANONICAL_CURVE_POOLS
        if spec.leg_role == ROLE_DIRECT_WETH_RETH or steth_rate is not None
    )
    expected_count = 3 + active_pool_count * len(ladder)
    results = decode_aggregate3_return(raw_result, expected_count)
    _verify_multicall3_guards(
        results,
        expected_block_number=block_num,
        expected_parent_hash=expected_parent_hash,
        batch_label="curve_batch2",
    )

    quotes_by_pool: dict[str, dict[str, dict[str, Any]]] = {}
    cursor = 3
    for spec in CANONICAL_CURVE_POOLS:
        pool_quotes: dict[str, dict[str, Any]] = {}
        if spec.leg_role == ROLE_DIRECT_WETH_RETH:
            for size_eth in ladder:
                success, data = results[cursor]
                cursor += 1
                pool_quotes[str(size_eth)] = _decode_get_dy_subcall(
                    success=success,
                    raw_bytes=data,
                    input_amount_wei=size_eth * WAD,
                    label=f"{spec.pool_key}.get_dy({size_eth}ETH)",
                )
        elif steth_rate is not None:
            for size_eth in ladder:
                dx_wsteth = compute_wsteth_input_wei(size_eth, steth_rate)
                success, data = results[cursor]
                cursor += 1
                pool_quotes[str(size_eth)] = _decode_get_dy_subcall(
                    success=success,
                    raw_bytes=data,
                    input_amount_wei=dx_wsteth,
                    label=f"{spec.pool_key}.get_dy({size_eth}ETH_wstETH)",
                )
        else:
            for size_eth in ladder:
                pool_quotes[str(size_eth)] = {
                    "input_amount_wei": None,
                    "quotable": False,
                    "reth_out_wei": None,
                    "quote_unavailable_reason": QUOTE_UNAVAILABLE_NO_STETH_RATE,
                }
        quotes_by_pool[spec.pool_key] = pool_quotes

    return quotes_by_pool


def build_curve_venues_single_batch_calls(
    *,
    pinned_block_number: int,
    size_ladder_eth: Sequence[int] = DEFAULT_SIZE_LADDER_ETH,
    wsteth_input_rate_wad: int | None = None,
) -> list[tuple[str, bool, bytes]]:
    """Build single-batch 2-RPC ``Multicall3.aggregate3`` subcalls (rates + pools + ``get_dy``).

    When ``wsteth_input_rate_wad`` is provided, both direct and ``wstETH -> rETH`` pools are
    quoted in the single batch and the decoder fail-closed verifies that the live on-chain
    ``wstETH.stEthPerToken()`` matches ``wsteth_input_rate_wad``. When omitted, only direct
    pools carry ``get_dy`` subcalls in the single batch.
    """
    batch1 = build_curve_venues_batch1_calls(pinned_block_number=pinned_block_number)
    ladder = validate_size_ladder_eth(size_ladder_eth)
    steth_rate = (
        None
        if wsteth_input_rate_wad is None
        else _parse_uint256_input(wsteth_input_rate_wad, "wsteth_input_rate_wad", allow_zero=False)
    )
    calls = list(batch1)
    for spec in CANONICAL_CURVE_POOLS:
        if spec.leg_role == ROLE_DIRECT_WETH_RETH:
            calls.extend(
                (spec.address, True, encode_curve_get_dy_calldata(spec, size_eth * WAD))
                for size_eth in ladder
            )
        elif steth_rate is not None:
            calls.extend(
                (
                    spec.address,
                    True,
                    encode_curve_get_dy_calldata(
                        spec, compute_wsteth_input_wei(size_eth, steth_rate)
                    ),
                )
                for size_eth in ladder
            )
    return calls


def encode_curve_venues_single_batch_calldata(
    *,
    pinned_block_number: int,
    size_ladder_eth: Sequence[int] = DEFAULT_SIZE_LADDER_ETH,
    wsteth_input_rate_wad: int | None = None,
) -> str:
    """Encode single-batch 2-RPC ``Multicall3.aggregate3`` 0x-prefixed hex calldata."""
    return encode_aggregate3_calldata(
        build_curve_venues_single_batch_calls(
            pinned_block_number=pinned_block_number,
            size_ladder_eth=size_ladder_eth,
            wsteth_input_rate_wad=wsteth_input_rate_wad,
        )
    )


def decode_curve_venues_single_batch_result(
    raw_result: object,
    *,
    expected_block_number: int,
    expected_parent_hash: str,
    size_ladder_eth: Sequence[int] = DEFAULT_SIZE_LADDER_ETH,
    wsteth_input_rate_wad: int | None = None,
) -> dict[str, Any]:
    """Decode single-batch 2-RPC ``Multicall3.aggregate3`` return with exact rate verification."""
    block_num = _parse_strict_int(
        expected_block_number, "expected_block_number", min_value=1, max_value=UINT64_MAX
    )
    if not _is_lower_hash32(expected_parent_hash):
        raise ValueError("expected_parent_hash must be a non-zero lowercase 32-byte hash")
    ladder = validate_size_ladder_eth(size_ladder_eth)
    expected_steth = (
        None
        if wsteth_input_rate_wad is None
        else _parse_uint256_input(wsteth_input_rate_wad, "wsteth_input_rate_wad", allow_zero=False)
    )

    meta_count = 5 + 5 * len(CANONICAL_CURVE_POOLS)
    active_pool_count = sum(
        1
        for spec in CANONICAL_CURVE_POOLS
        if spec.leg_role == ROLE_DIRECT_WETH_RETH or expected_steth is not None
    )
    expected_count = meta_count + active_pool_count * len(ladder)
    results = decode_aggregate3_return(raw_result, expected_count)
    _verify_multicall3_guards(
        results,
        expected_block_number=block_num,
        expected_parent_hash=expected_parent_hash,
        batch_label="curve_single_batch",
    )

    if results[3][0] is not True:
        raise ElMulticallDecodeError("RocketTokenRETH.getExchangeRate() reverted")
    reth_rate = _decode_uint256_word(results[3][1], "RocketTokenRETH.getExchangeRate")
    if reth_rate == 0:
        raise ElMulticallDecodeError("RocketTokenRETH.getExchangeRate() returned 0")

    live_steth: int | None
    if results[4][0] is True:
        decoded_steth = _decode_uint256_word(results[4][1], "wstETH.stEthPerToken")
        if decoded_steth == 0:
            raise ElMulticallDecodeError("wstETH.stEthPerToken() returned 0")
        live_steth = decoded_steth
    else:
        live_steth = None

    if expected_steth is not None and live_steth != expected_steth:
        raise ElMulticallDecodeError(
            f"single-batch wstETH.stEthPerToken() mismatch: live={live_steth}, "
            f"encoded_query_rate={expected_steth}; use 3-RPC capture for exact live rate"
        )

    pools_out: dict[str, dict[str, Any]] = {}
    cursor = 5
    for spec in CANONICAL_CURVE_POOLS:
        pools_out[spec.pool_key] = _decode_pool_metadata_slice(spec, results[cursor : cursor + 5])
        cursor += 5

    for spec in CANONICAL_CURVE_POOLS:
        pool_quotes: dict[str, dict[str, Any]] = {}
        if spec.leg_role == ROLE_DIRECT_WETH_RETH:
            for size_eth in ladder:
                success, data = results[cursor]
                cursor += 1
                pool_quotes[str(size_eth)] = _decode_get_dy_subcall(
                    success=success,
                    raw_bytes=data,
                    input_amount_wei=size_eth * WAD,
                    label=f"{spec.pool_key}.get_dy({size_eth}ETH)",
                )
        elif expected_steth is not None:
            for size_eth in ladder:
                dx_wsteth = compute_wsteth_input_wei(size_eth, expected_steth)
                success, data = results[cursor]
                cursor += 1
                pool_quotes[str(size_eth)] = _decode_get_dy_subcall(
                    success=success,
                    raw_bytes=data,
                    input_amount_wei=dx_wsteth,
                    label=f"{spec.pool_key}.get_dy({size_eth}ETH_wstETH)",
                )
        else:
            for size_eth in ladder:
                pool_quotes[str(size_eth)] = {
                    "input_amount_wei": None,
                    "quotable": False,
                    "reth_out_wei": None,
                    "quote_unavailable_reason": QUOTE_UNAVAILABLE_NO_STETH_RATE,
                }
        pools_out[spec.pool_key]["quotes_by_size_eth"] = pool_quotes

    return {
        "reth_exchange_rate_wad": reth_rate,
        "steth_per_token_wad": live_steth,
        "pools": pools_out,
    }


# ---------------------------------------------------------------------------
# Optional 0-RPC head-to-head baseline exact-input quoters (Ekubo/UniV4)
# ---------------------------------------------------------------------------


def _quote_direct_pool_exact_in_eth(
    pool: Mapping[str, Any],
    tick_deltas: Sequence[Any],
    dx_weth: int,
    *,
    exchange_rate_wad: int,
) -> tuple[int, int] | None:
    """Exact integer bisection finding max ``reth_out_wei`` fillable for ``<= dx_weth``."""
    max_steps = max(DEFAULT_MAX_TICK_STEPS, len(tick_deltas) + 1)

    q_min = quote_pool_multitick_exact_out(
        pool,
        1,
        tick_deltas=tick_deltas,
        max_tick_steps=max_steps,
        exchange_rate_wad=exchange_rate_wad,
    )
    if q_min is None or not q_min.fully_filled or q_min.eth_in_wei > dx_weth:
        return None

    probe_target = max(dx_weth * 4, 1_000 * WAD)
    probe = quote_pool_multitick_exact_out(
        pool,
        probe_target,
        tick_deltas=tick_deltas,
        max_tick_steps=max_steps,
        exchange_rate_wad=exchange_rate_wad,
    )
    if probe is None or probe.filled_reth_wei <= 0:
        return None

    while probe.fully_filled and probe.eth_in_wei < dx_weth and probe_target < (1 << 124):
        probe_target *= 2
        next_probe = quote_pool_multitick_exact_out(
            pool,
            probe_target,
            tick_deltas=tick_deltas,
            max_tick_steps=max_steps,
            exchange_rate_wad=exchange_rate_wad,
        )
        if next_probe is None or next_probe.filled_reth_wei <= 0:
            break
        probe = next_probe

    hi = probe.filled_reth_wei
    q_hi = quote_pool_multitick_exact_out(
        pool,
        hi,
        tick_deltas=tick_deltas,
        max_tick_steps=max_steps,
        exchange_rate_wad=exchange_rate_wad,
    )
    if q_hi is None or not q_hi.fully_filled:
        lo_cap = 1
        hi_cap = hi
        while hi_cap - lo_cap > 1:
            mid = (lo_cap + hi_cap) // 2
            qm = quote_pool_multitick_exact_out(
                pool,
                mid,
                tick_deltas=tick_deltas,
                max_tick_steps=max_steps,
                exchange_rate_wad=exchange_rate_wad,
            )
            if qm is not None and qm.fully_filled:
                lo_cap = mid
            else:
                hi_cap = mid
        hi = lo_cap
        q_hi = quote_pool_multitick_exact_out(
            pool,
            hi,
            tick_deltas=tick_deltas,
            max_tick_steps=max_steps,
            exchange_rate_wad=exchange_rate_wad,
        )
        if q_hi is None or not q_hi.fully_filled:
            return None

    if q_hi.eth_in_wei < dx_weth:
        # Loaded CL ticks exhausted before consuming full dx_weth.
        return None
    if q_hi.eth_in_wei == dx_weth:
        return hi, q_hi.eth_in_wei

    lo = 1
    best_cost = q_min.eth_in_wei
    while hi - lo > 1:
        mid = (lo + hi) // 2
        qm = quote_pool_multitick_exact_out(
            pool,
            mid,
            tick_deltas=tick_deltas,
            max_tick_steps=max_steps,
            exchange_rate_wad=exchange_rate_wad,
        )
        if qm is not None and qm.fully_filled and qm.eth_in_wei <= dx_weth:
            lo = mid
            best_cost = qm.eth_in_wei
        else:
            hi = mid
    return lo, best_cost


def compute_direct_baseline_ladder(
    book: FrozenOrderbook,
    *,
    size_ladder_eth: Sequence[int],
    reth_exchange_rate_wad: int,
) -> list[dict[str, Any]]:
    """Compute best Ekubo/UniV4 direct ``ETH -> rETH`` exact-input baseline across ladder."""
    eligible_pools = [
        p for p in book.pools if p.get("usable") is True and p.get("protocol") in {"ekubo", "univ4"}
    ]
    rows: list[dict[str, Any]] = []
    for size_eth in size_ladder_eth:
        dx_weth = size_eth * WAD
        best_venue: str | None = None
        best_out = 0
        best_cost = UINT256_MAX
        for pool in eligible_pools:
            venue = str(pool["venue"])
            deltas = book.tick_deltas_by_venue.get(venue, ())
            quoted = _quote_direct_pool_exact_in_eth(
                pool,
                deltas,
                dx_weth,
                exchange_rate_wad=reth_exchange_rate_wad,
            )
            if quoted is None:
                continue
            reth_out, eth_in = quoted
            if (
                reth_out > best_out
                or (reth_out == best_out and eth_in < best_cost)
                or (
                    reth_out == best_out
                    and eth_in == best_cost
                    and (best_venue is None or venue < best_venue)
                )
            ):
                best_out = reth_out
                best_cost = eth_in
                best_venue = venue

        if best_venue is not None and best_out > 0:
            burn_eth = (best_out * reth_exchange_rate_wad) // WAD
            gross_edge_wei = burn_eth - dx_weth
            gross_edge_bps = (gross_edge_wei * BPS_SCALE) // dx_weth
            rows.append(
                {
                    "size_eth": size_eth,
                    "size_eth_wei": str(dx_weth),
                    "quotable": True,
                    "venue": best_venue,
                    "reth_out_wei": str(best_out),
                    "burn_eth_value_wei": str(burn_eth),
                    "gross_edge_wei": str(gross_edge_wei),
                    "gross_edge_bps": gross_edge_bps,
                }
            )
        else:
            rows.append(
                {
                    "size_eth": size_eth,
                    "size_eth_wei": str(dx_weth),
                    "quotable": False,
                    "venue": None,
                    "reth_out_wei": None,
                    "burn_eth_value_wei": None,
                    "gross_edge_wei": None,
                    "gross_edge_bps": None,
                }
            )
    return rows


def _extract_verified_v4_wsteth_pools(
    wsteth_pools_doc: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, tuple[dict[str, Any], ...]], int, int, str, str]:
    """Fail-closed verify ``oasis.reth-wsteth-pools-snapshot.v1`` and extract UniV4 pools/ticks."""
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
    max_ticks = _parse_strict_int(
        wsteth_pools_doc.get("max_ticks_per_pool", MAX_TICKS_PER_POOL),
        "wsteth_pools.max_ticks_per_pool",
        min_value=MIN_TICKS_PER_POOL,
        max_value=MAX_TICKS_PER_POOL,
    )

    def _norm_pool(raw_pool: Mapping[str, Any]) -> dict[str, Any]:
        out = dict(raw_pool)
        for key in ("liquidity", "sqrt_price_x96", "tick", "tick_spacing", "protocol_fee"):
            if key in out and type(out[key]) is str:
                out[key] = int(out[key], 10)
        for fee_key in ("lp_fee_pips", "fee_pips", "lp_fee", "swap_fee_pips"):
            if fee_key in out and type(out[fee_key]) is str:
                out[fee_key] = int(out[fee_key], 10)
        return out

    def _norm_ticks(raw_ticks: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], ...]:
        normalized: list[dict[str, Any]] = []
        for entry in raw_ticks:
            item = dict(entry)
            if type(item.get("liquidity_net")) is str:
                item["liquidity_net"] = int(item["liquidity_net"], 10)
            if "liquidity_gross" in item and type(item["liquidity_gross"]) is str:
                item["liquidity_gross"] = int(item["liquidity_gross"], 10)
            normalized.append(item)
        return tuple(normalized)

    v4_pools: list[dict[str, Any]] = []
    v4_ticks_by_pool: dict[str, tuple[dict[str, Any], ...]] = {}
    if wsteth_pools_doc.get("univ4_wsteth_reth_pool") is not None:
        pool_norm = _norm_pool(wsteth_pools_doc["univ4_wsteth_reth_pool"])
        pid = str(pool_norm["pool_id"])
        if pid not in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS:
            raise ValueError(f"non-canonical UniV4 wstETH/rETH pool_id: {pid!r}")
        v4_pools.append(pool_norm)
        v4_ticks_by_pool[pid] = _norm_ticks(wsteth_pools_doc.get("univ4_wsteth_reth_ticks", ()))
    else:
        v4_pools.extend(_norm_pool(item) for item in wsteth_pools_doc["univ4_wsteth_reth_pools"])
        raw_tmap = wsteth_pools_doc.get("univ4_wsteth_reth_ticks_by_pool") or {}
        for pid, raw_t in raw_tmap.items():
            v4_ticks_by_pool[str(pid)] = _norm_ticks(raw_t)

    return (
        v4_pools,
        v4_ticks_by_pool,
        max_ticks,
        block_number,
        str(block_hash),
        oracle.source_sha256,
    )


def _quote_univ4_wsteth_pool_exact_in(
    v4_pool: Mapping[str, Any],
    ticks: Sequence[Mapping[str, Any]],
    dx_wsteth: int,
    *,
    max_ticks: int,
) -> tuple[int, int] | None:
    """Exact integer bisection finding max ``reth_out_wei`` fillable for ``<= dx_wsteth``."""

    def _eval_cost(reth_out: int) -> int | None:
        q = quote_univ4_wsteth_reth_exact_out(v4_pool, ticks, reth_out, max_ticks=max_ticks)
        if q.get("status") != "quoted" or type(q.get("wsteth_in_wei")) is not int:
            return None
        return int(q["wsteth_in_wei"])

    c1 = _eval_cost(1)
    if c1 is None or c1 > dx_wsteth:
        return None

    lo = 1
    best_cost = c1
    hi = max(2, dx_wsteth)
    c_hi = _eval_cost(hi)
    while c_hi is not None and c_hi <= dx_wsteth:
        lo = hi
        best_cost = c_hi
        if hi >= (1 << 124):
            break
        hi *= 2
        c_hi = _eval_cost(hi)

    while hi - lo > 1:
        mid = (lo + hi) // 2
        c_mid = _eval_cost(mid)
        if c_mid is not None and c_mid <= dx_wsteth:
            lo = mid
            best_cost = c_mid
        else:
            hi = mid

    if best_cost < dx_wsteth and _eval_cost(lo + 1) is None:
        # Pool hit multi_tick_boundary before consuming full dx_wsteth.
        return None
    return lo, best_cost


def compute_wsteth_second_leg_baseline_ladder(
    v4_pools: Sequence[Mapping[str, Any]],
    v4_ticks_by_pool: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    max_ticks: int,
    size_ladder_eth: Sequence[int],
    reth_exchange_rate_wad: int,
    steth_per_token_wad: int | None,
) -> list[dict[str, Any]]:
    """Compute best UniV4 ``wstETH -> rETH`` exact-input baseline across ladder."""
    rows: list[dict[str, Any]] = []
    for size_eth in size_ladder_eth:
        size_eth_wei = size_eth * WAD
        if steth_per_token_wad is None:
            rows.append(
                {
                    "size_eth": size_eth,
                    "size_eth_wei": str(size_eth_wei),
                    "input_wsteth_wei": None,
                    "implied_wsteth_eth_cost_wei": None,
                    "quotable": False,
                    "venue": None,
                    "reth_out_wei": None,
                    "burn_eth_value_wei": None,
                    "second_leg_gross_edge_wei": None,
                    "second_leg_gross_edge_bps": None,
                }
            )
            continue

        dx_wsteth = compute_wsteth_input_wei(size_eth, steth_per_token_wad)
        implied_eth_cost = (dx_wsteth * steth_per_token_wad) // WAD
        if implied_eth_cost <= 0:
            raise ValueError("implied_wsteth_eth_cost_wei must be positive")

        best_venue: str | None = None
        best_out = 0
        best_cost = UINT256_MAX
        for pool in v4_pools:
            pid = str(pool["pool_id"])
            venue = str(pool["venue"])
            ticks = v4_ticks_by_pool.get(pid, ())
            quoted = _quote_univ4_wsteth_pool_exact_in(
                pool,
                ticks,
                dx_wsteth,
                max_ticks=max_ticks,
            )
            if quoted is None:
                continue
            reth_out, wsteth_in = quoted
            if (
                reth_out > best_out
                or (reth_out == best_out and wsteth_in < best_cost)
                or (
                    reth_out == best_out
                    and wsteth_in == best_cost
                    and (best_venue is None or venue < best_venue)
                )
            ):
                best_out = reth_out
                best_cost = wsteth_in
                best_venue = venue

        if best_venue is not None and best_out > 0:
            burn_eth = (best_out * reth_exchange_rate_wad) // WAD
            edge_wei = burn_eth - implied_eth_cost
            edge_bps = (edge_wei * BPS_SCALE) // implied_eth_cost
            rows.append(
                {
                    "size_eth": size_eth,
                    "size_eth_wei": str(size_eth_wei),
                    "input_wsteth_wei": str(dx_wsteth),
                    "implied_wsteth_eth_cost_wei": str(implied_eth_cost),
                    "quotable": True,
                    "venue": best_venue,
                    "reth_out_wei": str(best_out),
                    "burn_eth_value_wei": str(burn_eth),
                    "second_leg_gross_edge_wei": str(edge_wei),
                    "second_leg_gross_edge_bps": edge_bps,
                }
            )
        else:
            rows.append(
                {
                    "size_eth": size_eth,
                    "size_eth_wei": str(size_eth_wei),
                    "input_wsteth_wei": str(dx_wsteth),
                    "implied_wsteth_eth_cost_wei": str(implied_eth_cost),
                    "quotable": False,
                    "venue": None,
                    "reth_out_wei": None,
                    "burn_eth_value_wei": None,
                    "second_leg_gross_edge_wei": None,
                    "second_leg_gross_edge_bps": None,
                }
            )
    return rows


# ---------------------------------------------------------------------------
# Snapshot validation, report builder & EIP-170 adapter verdict engine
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
        if observed_seq not in {
            LIVE_EVIDENCE_STAGE_SEQUENCE_2RPC,
            LIVE_EVIDENCE_STAGE_SEQUENCE_3RPC,
        }:
            raise ValueError(f"live_el_probe evidence stage sequence invalid: {observed_seq!r}")
    return cleaned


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
    reth_rate = _parse_uint256_input(
        snapshot["reth_exchange_rate_wad"],
        "snapshot.reth_exchange_rate_wad",
        allow_zero=False,
    )
    raw_steth_rate = snapshot["steth_per_token_wad"]
    steth_rate: int | None = (
        None
        if raw_steth_rate is None
        else _parse_uint256_input(raw_steth_rate, "snapshot.steth_per_token_wad", allow_zero=False)
    )
    size_ladder = validate_size_ladder_eth(snapshot["size_ladder_eth"])

    raw_pools = snapshot["pools"]
    if not isinstance(raw_pools, Mapping) or set(raw_pools) != set(CANONICAL_CURVE_POOL_KEYS):
        raise ValueError(
            f"snapshot.pools must contain exact canonical keys {list(CANONICAL_CURVE_POOL_KEYS)}"
        )

    parsed_pools: dict[str, dict[str, Any]] = {}
    for spec in CANONICAL_CURVE_POOLS:
        raw_p = raw_pools[spec.pool_key]
        if not isinstance(raw_p, Mapping) or set(raw_p) != _SNAPSHOT_POOL_KEYS:
            raise ValueError(f"snapshot.pools[{spec.pool_key}] has invalid keys")
        if raw_p["address"] != spec.address:
            raise ValueError(
                f"snapshot.pools[{spec.pool_key}].address mismatch: got {raw_p['address']!r}, "
                f"expected {spec.address!r}"
            )
        coin0 = raw_p["coin0_address"]
        coin1 = raw_p["coin1_address"]
        expected0, expected1 = spec.expected_coins
        if coin0 != expected0 or coin1 != expected1:
            raise ValueError(
                f"snapshot.pools[{spec.pool_key}] coin identity mismatch: "
                f"got ({coin0!r}, {coin1!r}), expected ({expected0!r}, {expected1!r})"
            )
        bal0 = _parse_uint256_input(
            raw_p["balance0_wei"], f"snapshot.pools[{spec.pool_key}].balance0_wei"
        )
        bal1 = _parse_uint256_input(
            raw_p["balance1_wei"], f"snapshot.pools[{spec.pool_key}].balance1_wei"
        )
        fee_raw = _parse_uint256_input(
            raw_p["fee_raw"],
            f"snapshot.pools[{spec.pool_key}].fee_raw",
            max_value=CURVE_FEE_DENOMINATOR - 1,
        )

        raw_quotes = raw_p["quotes_by_size_eth"]
        expected_size_keys = {str(s) for s in size_ladder}
        if not isinstance(raw_quotes, Mapping) or set(raw_quotes) != expected_size_keys:
            raise ValueError(
                f"snapshot.pools[{spec.pool_key}].quotes_by_size_eth must match size_ladder_eth"
            )
        parsed_quotes: dict[int, dict[str, Any]] = {}
        for size_eth in size_ladder:
            rq = raw_quotes[str(size_eth)]
            if not isinstance(rq, Mapping) or set(rq) != _SNAPSHOT_QUOTE_KEYS:
                raise ValueError(
                    f"snapshot.pools[{spec.pool_key}].quotes_by_size_eth[{size_eth}] invalid keys"
                )
            quotable = rq["quotable"]
            if type(quotable) is not bool:
                raise ValueError(f"{spec.pool_key}[{size_eth}].quotable must be strict bool")

            expected_in: int | None
            if spec.leg_role == ROLE_DIRECT_WETH_RETH:
                expected_in = size_eth * WAD
            elif steth_rate is not None:
                expected_in = compute_wsteth_input_wei(size_eth, steth_rate)
            else:
                expected_in = None

            raw_in = rq["input_amount_wei"]
            if expected_in is None:
                if raw_in is not None:
                    raise ValueError(
                        f"{spec.pool_key}[{size_eth}].input_amount_wei must be None when "
                        "steth_per_token_wad is None"
                    )
                if quotable:
                    raise ValueError(
                        f"{spec.pool_key}[{size_eth}] cannot be quotable when "
                        "steth_per_token_wad is None"
                    )
            else:
                parsed_in = _parse_uint256_input(
                    raw_in,
                    f"{spec.pool_key}[{size_eth}].input_amount_wei",
                    allow_zero=False,
                )
                if parsed_in != expected_in:
                    raise ValueError(
                        f"{spec.pool_key}[{size_eth}].input_amount_wei ({parsed_in}) != "
                        f"expected ({expected_in})"
                    )

            reason = rq["quote_unavailable_reason"]
            raw_out = rq["reth_out_wei"]
            if quotable:
                if reason is not None:
                    raise ValueError(
                        f"{spec.pool_key}[{size_eth}] quotable row must have "
                        "quote_unavailable_reason == None"
                    )
                reth_out: int | None = _parse_uint256_input(
                    raw_out,
                    f"{spec.pool_key}[{size_eth}].reth_out_wei",
                    allow_zero=False,
                )
            else:
                if raw_out is not None:
                    raise ValueError(
                        f"{spec.pool_key}[{size_eth}] unquotable row must have reth_out_wei == None"
                    )
                if reason not in QUOTE_UNAVAILABLE_REASONS:
                    raise ValueError(
                        f"{spec.pool_key}[{size_eth}] invalid quote_unavailable_reason: {reason!r}"
                    )
                if expected_in is None and reason != QUOTE_UNAVAILABLE_NO_STETH_RATE:
                    raise ValueError(
                        f"{spec.pool_key}[{size_eth}] must report "
                        f"{QUOTE_UNAVAILABLE_NO_STETH_RATE!r}"
                    )
                reth_out = None

            parsed_quotes[size_eth] = {
                "input_amount_wei": expected_in,
                "quotable": quotable,
                "reth_out_wei": reth_out,
                "quote_unavailable_reason": reason,
            }

        parsed_pools[spec.pool_key] = {
            "address": spec.address,
            "coin0_address": expected0,
            "coin1_address": expected1,
            "balance0_wei": bal0,
            "balance1_wei": bal1,
            "fee_raw": fee_raw,
            "quotes_by_size_eth": parsed_quotes,
        }

    return {
        "chain_id": chain_id,
        "block_number": block_number,
        "block_hash": str(block_hash),
        "parent_hash": str(parent_hash),
        "block_timestamp": block_timestamp,
        "base_fee_wei": base_fee_wei,
        "reth_exchange_rate_wad": reth_rate,
        "steth_per_token_wad": steth_rate,
        "size_ladder_eth": size_ladder,
        "pools": parsed_pools,
    }


def _evaluate_pool_quote_row(
    *,
    spec: CurvePoolSpec,
    size_eth: int,
    raw_quote: Mapping[str, Any],
    reth_reserve_wei: int,
    reth_exchange_rate_wad: int,
    steth_per_token_wad: int | None,
    estimated_gas_cost_wei: int,
    max_safe_reserve_utilization_bps: int,
    baseline_row: Mapping[str, Any] | None,
) -> dict[str, Any]:
    size_eth_wei = size_eth * WAD
    input_amount: int | None = raw_quote["input_amount_wei"]
    quotable = bool(raw_quote["quotable"])
    reason: str | None = raw_quote["quote_unavailable_reason"]
    reth_out: int | None = raw_quote["reth_out_wei"]

    burn_eth_value_wei: int | None = None
    reserve_utilization_bps: int | None = None
    reserve_exhausted = False
    gross_edge_wei: int | None = None
    gross_edge_bps: int | None = None
    eff_reth_per_wsteth_wad: int | None = None
    implied_wsteth_eth_cost_wei: int | None = None
    second_leg_gross_edge_wei: int | None = None
    second_leg_gross_edge_bps: int | None = None
    net_edge_after_gas_wei: int | None = None
    net_edge_after_gas_bps: int | None = None

    if spec.leg_role == ROLE_SECOND_LEG_WSTETH_RETH and (
        input_amount is not None and steth_per_token_wad is not None
    ):
        implied_wsteth_eth_cost_wei = (input_amount * steth_per_token_wad) // WAD
        if implied_wsteth_eth_cost_wei <= 0:
            raise ValueError("implied_wsteth_eth_cost_wei must be positive")

    if quotable and reth_out is not None:
        burn_eth_value_wei = (reth_out * reth_exchange_rate_wad) // WAD
        if reth_reserve_wei > 0:
            reserve_utilization_bps = (reth_out * BPS_SCALE) // reth_reserve_wei
            reserve_exhausted = reserve_utilization_bps > max_safe_reserve_utilization_bps
        else:
            reserve_utilization_bps = None
            reserve_exhausted = True

        if spec.leg_role == ROLE_DIRECT_WETH_RETH:
            gross_edge_wei = burn_eth_value_wei - size_eth_wei
            gross_edge_bps = (gross_edge_wei * BPS_SCALE) // size_eth_wei
            net_edge_after_gas_wei = gross_edge_wei - estimated_gas_cost_wei
            net_edge_after_gas_bps = (net_edge_after_gas_wei * BPS_SCALE) // size_eth_wei
        else:
            if input_amount is None or implied_wsteth_eth_cost_wei is None:
                raise ValueError("wstETH second-leg quotable row requires wstETH input and rate")
            eff_reth_per_wsteth_wad = (reth_out * WAD) // input_amount
            second_leg_gross_edge_wei = burn_eth_value_wei - implied_wsteth_eth_cost_wei
            second_leg_gross_edge_bps = (
                second_leg_gross_edge_wei * BPS_SCALE
            ) // implied_wsteth_eth_cost_wei
            net_edge_after_gas_wei = second_leg_gross_edge_wei - estimated_gas_cost_wei
            net_edge_after_gas_bps = (
                net_edge_after_gas_wei * BPS_SCALE
            ) // implied_wsteth_eth_cost_wei

    baseline_venue: str | None = None
    baseline_quotable: bool | None = None
    baseline_reth_out_str: str | None = None
    baseline_burn_eth_str: str | None = None
    baseline_gross_edge_bps: int | None = None
    delta_reth_str: str | None = None
    delta_bps: int | None = None
    curve_beats_baseline: bool | None = None

    if baseline_row is not None:
        baseline_quotable = bool(baseline_row["quotable"])
        baseline_venue = baseline_row["venue"]
        baseline_reth_out_str = baseline_row["reth_out_wei"]
        baseline_burn_eth_str = baseline_row["burn_eth_value_wei"]
        if spec.leg_role == ROLE_DIRECT_WETH_RETH:
            baseline_gross_edge_bps = baseline_row["gross_edge_bps"]
        else:
            baseline_gross_edge_bps = baseline_row["second_leg_gross_edge_bps"]

        if quotable and reth_out is not None and baseline_quotable and baseline_reth_out_str:
            base_out = int(baseline_reth_out_str, 10)
            delta_wei = reth_out - base_out
            delta_reth_str = str(delta_wei)
            delta_bps = (delta_wei * BPS_SCALE) // base_out
            curve_beats_baseline = reth_out > base_out

    return {
        "size_eth": size_eth,
        "size_eth_wei": str(size_eth_wei),
        "input_symbol": spec.input_symbol,
        "input_amount_wei": None if input_amount is None else str(input_amount),
        "quotable": quotable,
        "quote_unavailable_reason": reason,
        "reth_out_wei": None if reth_out is None else str(reth_out),
        "burn_eth_value_wei": None if burn_eth_value_wei is None else str(burn_eth_value_wei),
        "reserve_utilization_bps": reserve_utilization_bps,
        "reserve_exhausted_gt_90pct": reserve_exhausted,
        "gross_edge_wei": None if gross_edge_wei is None else str(gross_edge_wei),
        "gross_edge_bps": gross_edge_bps,
        "effective_reth_per_wsteth_wad": (
            None if eff_reth_per_wsteth_wad is None else str(eff_reth_per_wsteth_wad)
        ),
        "implied_wsteth_eth_cost_wei": (
            None if implied_wsteth_eth_cost_wei is None else str(implied_wsteth_eth_cost_wei)
        ),
        "second_leg_gross_edge_wei": (
            None if second_leg_gross_edge_wei is None else str(second_leg_gross_edge_wei)
        ),
        "second_leg_gross_edge_bps": second_leg_gross_edge_bps,
        "net_edge_after_gas_wei": (
            None if net_edge_after_gas_wei is None else str(net_edge_after_gas_wei)
        ),
        "net_edge_after_gas_bps": net_edge_after_gas_bps,
        "baseline_venue": baseline_venue,
        "baseline_quotable": baseline_quotable,
        "baseline_reth_out_wei": baseline_reth_out_str,
        "baseline_burn_eth_value_wei": baseline_burn_eth_str,
        "baseline_gross_edge_bps": baseline_gross_edge_bps,
        "curve_vs_baseline_reth_delta_wei": delta_reth_str,
        "curve_vs_baseline_delta_bps": delta_bps,
        "curve_beats_baseline": curve_beats_baseline,
    }


def _qualifying_sizes_for_pool(
    quotes: Sequence[Mapping[str, Any]],
    *,
    meets_min_reth_reserve: bool,
    min_adapter_evaluation_size_eth: int,
    matching_baseline_available: bool,
) -> list[int]:
    if not meets_min_reth_reserve:
        return []
    qualifying: list[int] = []
    for row in quotes:
        size_eth = int(row["size_eth"])
        if size_eth < min_adapter_evaluation_size_eth:
            continue
        if row["quotable"] is not True or row["reserve_exhausted_gt_90pct"] is not False:
            continue
        net_str = row["net_edge_after_gas_wei"]
        net_pos = net_str is not None and int(net_str, 10) > 0
        if matching_baseline_available:
            if row["baseline_quotable"] is True:
                if row["curve_beats_baseline"] is True:
                    qualifying.append(size_eth)
            elif net_pos:
                qualifying.append(size_eth)
        elif net_pos:
            qualifying.append(size_eth)
    return qualifying


def compute_adapter_verdict(
    *,
    qualifying_direct_pools: Sequence[str],
    qualifying_wsteth_second_leg_pools: Sequence[str],
) -> str:
    """Compute deterministic EIP-170 adapter verdict from qualifying Curve pools."""
    has_direct = bool(qualifying_direct_pools)
    has_second_leg = bool(qualifying_wsteth_second_leg_pools)
    if has_direct and has_second_leg:
        return VERDICT_EVALUATE_BOTH_CURVE
    if has_direct:
        return VERDICT_EVALUATE_CURVE_DIRECT
    if has_second_leg:
        return VERDICT_EVALUATE_CURVE_WSTETH_SECOND_LEG
    return VERDICT_KEEP_EKUBO_UNIV4_ONLY


def _select_reference_size_eth(
    size_ladder_eth: Sequence[int],
    min_adapter_evaluation_size_eth: int,
) -> int:
    if min_adapter_evaluation_size_eth in size_ladder_eth:
        return min_adapter_evaluation_size_eth
    for size in size_ladder_eth:
        if size >= min_adapter_evaluation_size_eth:
            return size
    return size_ladder_eth[-1]


def _pick_best_pool_at_size(
    pools: Sequence[Mapping[str, Any]],
    *,
    role: str,
    ref_size_eth: int,
) -> tuple[str | None, int | None, int | None]:
    best_pool: str | None = None
    best_reth_out = -1
    best_gross_bps: int | None = None
    best_delta_bps: int | None = None

    for pool in pools:
        if pool["leg_role"] != role:
            continue
        match = next((q for q in pool["quotes"] if int(q["size_eth"]) == ref_size_eth), None)
        if match is None or match["quotable"] is not True or match["reth_out_wei"] is None:
            continue
        reth_out = int(match["reth_out_wei"], 10)
        pool_key = str(pool["pool_key"])
        if reth_out > best_reth_out or (
            reth_out == best_reth_out and (best_pool is None or pool_key < best_pool)
        ):
            best_reth_out = reth_out
            best_pool = pool_key
            best_gross_bps = (
                match["gross_edge_bps"]
                if role == ROLE_DIRECT_WETH_RETH
                else match["second_leg_gross_edge_bps"]
            )
            best_delta_bps = match["curve_vs_baseline_delta_bps"]

    return best_pool, best_gross_bps, best_delta_bps


def seal_reth_curve_venues_probe_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` to a Curve venues probe report body."""
    if _contains_float(body):
        raise ValueError("cannot seal report containing floats")
    clean_body = {k: v for k, v in body.items() if k != "report_sha256"}
    return {**clean_body, "report_sha256": sha256_hex(canonical_json(clean_body))}


def build_reth_curve_venues_probe_report(
    *,
    snapshot: Mapping[str, Any],
    optional_cl_probe: Mapping[str, Any] | None = None,
    optional_wsteth_pools: Mapping[str, Any] | None = None,
    capture_mode: str = CAPTURE_MODE_OFFLINE_SNAPSHOT,
    el_requests_used: int = 0,
    rpc_url_redacted: str | None = None,
    rpc_evidence: Sequence[Mapping[str, Any]] = (),
    offline_snapshot_file_sha256: str | None = None,
    cl_probe_file_sha256: str | None = None,
    wsteth_pools_file_sha256: str | None = None,
    min_adapter_reth_reserve_wei: int = MIN_ADAPTER_RETH_RESERVE_WEI,
    min_adapter_evaluation_size_eth: int = MIN_ADAPTER_EVALUATION_SIZE_ETH,
    max_safe_reserve_utilization_bps: int = MAX_SAFE_RESERVE_UTILIZATION_BPS,
    curve_direct_estimated_gas: int = DEFAULT_CURVE_DIRECT_ESTIMATED_GAS,
    curve_wsteth_estimated_gas: int = DEFAULT_CURVE_WSTETH_ESTIMATED_GAS,
) -> dict[str, Any]:
    """Build and canonically seal a fail-closed ``oasis.reth-curve-venues-probe.v1`` report."""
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
        ("cl_probe_file_sha256", cl_probe_file_sha256),
        ("wsteth_pools_file_sha256", wsteth_pools_file_sha256),
    ):
        if not _is_opt_sha256(digest):
            raise ValueError(f"{label} must be None or lowercase 64-hex SHA-256")

    min_reserve = _parse_uint256_input(
        min_adapter_reth_reserve_wei, "min_adapter_reth_reserve_wei", allow_zero=False
    )
    min_eval_size = _parse_strict_int(
        min_adapter_evaluation_size_eth,
        "min_adapter_evaluation_size_eth",
        min_value=1,
        max_value=MAX_LADDER_SIZE_ETH,
    )
    max_util_bps = _parse_strict_int(
        max_safe_reserve_utilization_bps,
        "max_safe_reserve_utilization_bps",
        min_value=1,
        max_value=BPS_SCALE,
    )
    direct_gas = _parse_strict_int(
        curve_direct_estimated_gas,
        "curve_direct_estimated_gas",
        min_value=21_000,
        max_value=5_000_000,
    )
    wsteth_gas = _parse_strict_int(
        curve_wsteth_estimated_gas,
        "curve_wsteth_estimated_gas",
        min_value=21_000,
        max_value=5_000_000,
    )

    cleaned_evidence = _validate_rpc_evidence(
        rpc_evidence,
        capture_mode=capture_mode,
        el_requests_used=el_requests_used,
    )
    parsed = _parse_and_validate_snapshot(snapshot)
    size_ladder: tuple[int, ...] = parsed["size_ladder_eth"]
    base_fee_wei: int = parsed["base_fee_wei"]
    reth_rate: int = parsed["reth_exchange_rate_wad"]
    steth_rate: int | None = parsed["steth_per_token_wad"]

    direct_gas_cost_wei = direct_gas * base_fee_wei
    wsteth_gas_cost_wei = wsteth_gas * base_fee_wei

    # Optional 0-RPC baseline comparisons.
    cl_probe_schema: str | None = None
    cl_probe_sha256: str | None = None
    cl_probe_block_number: int | None = None
    cl_probe_block_hash: str | None = None
    direct_ladder: list[dict[str, Any]] = []
    direct_by_size: dict[int, Mapping[str, Any]] = {}

    if optional_cl_probe is not None:
        book = parse_probe_orderbook(optional_cl_probe, verify_report_sha256=True)
        cl_probe_schema = CL_PROBE_SCHEMA
        cl_probe_sha256 = book.report_sha256
        cl_probe_block_number = book.block_number
        cl_probe_block_hash = book.block_hash
        direct_ladder = compute_direct_baseline_ladder(
            book,
            size_ladder_eth=size_ladder,
            reth_exchange_rate_wad=reth_rate,
        )
        direct_by_size = {int(row["size_eth"]): row for row in direct_ladder}
    elif cl_probe_file_sha256 is not None:
        raise ValueError("cl_probe_file_sha256 cannot be supplied without optional_cl_probe")

    wsteth_schema: str | None = None
    wsteth_sha256: str | None = None
    wsteth_block_number: int | None = None
    wsteth_block_hash: str | None = None
    wsteth_ladder: list[dict[str, Any]] = []
    wsteth_by_size: dict[int, Mapping[str, Any]] = {}

    if optional_wsteth_pools is not None:
        (
            v4_pools,
            v4_ticks_by_pool,
            max_ticks,
            ws_block_num,
            ws_block_hash,
            ws_sha,
        ) = _extract_verified_v4_wsteth_pools(optional_wsteth_pools)
        wsteth_schema = WSTETH_POOLS_SNAPSHOT_SCHEMA
        wsteth_sha256 = ws_sha
        wsteth_block_number = ws_block_num
        wsteth_block_hash = ws_block_hash
        wsteth_ladder = compute_wsteth_second_leg_baseline_ladder(
            v4_pools,
            v4_ticks_by_pool,
            max_ticks=max_ticks,
            size_ladder_eth=size_ladder,
            reth_exchange_rate_wad=reth_rate,
            steth_per_token_wad=steth_rate,
        )
        wsteth_by_size = {int(row["size_eth"]): row for row in wsteth_ladder}
    elif wsteth_pools_file_sha256 is not None:
        raise ValueError(
            "wsteth_pools_file_sha256 cannot be supplied without optional_wsteth_pools"
        )

    direct_baseline_available = optional_cl_probe is not None
    wsteth_baseline_available = optional_wsteth_pools is not None

    # Evaluate all 4 canonical Curve pools.
    evaluated_pools: list[dict[str, Any]] = []
    qualifying_direct: list[str] = []
    qualifying_second_leg: list[str] = []
    all_tvls_known = True
    total_tvl_eth_wei = 0
    total_reth_reserve_wei = 0
    direct_reth_reserve_wei = 0
    second_leg_reth_reserve_wei = 0

    for spec in CANONICAL_CURVE_POOLS:
        p_raw = parsed["pools"][spec.pool_key]
        bal0: int = p_raw["balance0_wei"]
        bal1: int = p_raw["balance1_wei"]
        bals = (bal0, bal1)
        input_reserve_wei = bals[spec.input_index]
        reth_reserve_wei = bals[spec.reth_index]
        reth_reserve_eth_wei = (reth_reserve_wei * reth_rate) // WAD

        input_reserve_eth_wei: int | None
        if spec.leg_role == ROLE_DIRECT_WETH_RETH:
            input_reserve_eth_wei = input_reserve_wei
            direct_reth_reserve_wei += reth_reserve_wei
            matching_baseline_map = direct_by_size if direct_baseline_available else None
            est_gas_cost = direct_gas_cost_wei
            matching_avail = direct_baseline_available
        else:
            input_reserve_eth_wei = (
                None if steth_rate is None else (input_reserve_wei * steth_rate) // WAD
            )
            second_leg_reth_reserve_wei += reth_reserve_wei
            matching_baseline_map = wsteth_by_size if wsteth_baseline_available else None
            est_gas_cost = wsteth_gas_cost_wei
            matching_avail = wsteth_baseline_available

        total_reth_reserve_wei += reth_reserve_wei
        pool_tvl_eth_wei: int | None
        if input_reserve_eth_wei is None:
            pool_tvl_eth_wei = None
            all_tvls_known = False
        else:
            pool_tvl_eth_wei = input_reserve_eth_wei + reth_reserve_eth_wei
            total_tvl_eth_wei += pool_tvl_eth_wei

        fee_raw: int = p_raw["fee_raw"]
        fee_pips = (fee_raw * PIPS_SCALE) // CURVE_FEE_DENOMINATOR
        fee_bps = (fee_raw * BPS_SCALE) // CURVE_FEE_DENOMINATOR
        meets_reserve = reth_reserve_wei >= min_reserve

        quote_rows: list[dict[str, Any]] = []
        for size_eth in size_ladder:
            b_row = None if matching_baseline_map is None else matching_baseline_map[size_eth]
            quote_rows.append(
                _evaluate_pool_quote_row(
                    spec=spec,
                    size_eth=size_eth,
                    raw_quote=p_raw["quotes_by_size_eth"][size_eth],
                    reth_reserve_wei=reth_reserve_wei,
                    reth_exchange_rate_wad=reth_rate,
                    steth_per_token_wad=steth_rate,
                    estimated_gas_cost_wei=est_gas_cost,
                    max_safe_reserve_utilization_bps=max_util_bps,
                    baseline_row=b_row,
                )
            )

        qualifying_sizes = _qualifying_sizes_for_pool(
            quote_rows,
            meets_min_reth_reserve=meets_reserve,
            min_adapter_evaluation_size_eth=min_eval_size,
            matching_baseline_available=matching_avail,
        )
        qualifies = bool(qualifying_sizes)
        if qualifies:
            if spec.leg_role == ROLE_DIRECT_WETH_RETH:
                qualifying_direct.append(spec.pool_key)
            else:
                qualifying_second_leg.append(spec.pool_key)

        quotable_sizes = [int(q["size_eth"]) for q in quote_rows if q["quotable"] is True]
        safe_sizes = [
            int(q["size_eth"])
            for q in quote_rows
            if q["quotable"] is True and q["reserve_exhausted_gt_90pct"] is False
        ]

        evaluated_pools.append(
            {
                "pool_key": spec.pool_key,
                "address": spec.address,
                "pool_type": spec.pool_type,
                "get_dy_abi": spec.get_dy_abi,
                "get_dy_selector": spec.get_dy_selector_hex,
                "leg_role": spec.leg_role,
                "coin0_address": p_raw["coin0_address"],
                "coin1_address": p_raw["coin1_address"],
                "coin_identity_verified": True,
                "input_token_address": spec.input_token_address,
                "input_symbol": spec.input_symbol,
                "input_index": spec.input_index,
                "reth_index": spec.reth_index,
                "balance0_wei": str(bal0),
                "balance1_wei": str(bal1),
                "input_reserve_wei": str(input_reserve_wei),
                "reth_reserve_wei": str(reth_reserve_wei),
                "input_reserve_eth_value_wei": (
                    None if input_reserve_eth_wei is None else str(input_reserve_eth_wei)
                ),
                "reth_reserve_eth_value_wei": str(reth_reserve_eth_wei),
                "total_tvl_eth_wei": (None if pool_tvl_eth_wei is None else str(pool_tvl_eth_wei)),
                "fee_raw": str(fee_raw),
                "fee_pips": fee_pips,
                "fee_bps": fee_bps,
                "meets_min_reth_reserve": meets_reserve,
                "qualifies_for_adapter_evaluation": qualifies,
                "qualifying_sizes_eth": qualifying_sizes,
                "max_quotable_size_eth": None if not quotable_sizes else quotable_sizes[-1],
                "max_safe_size_eth": None if not safe_sizes else safe_sizes[-1],
                "quotes": quote_rows,
            }
        )

    adapter_verdict = compute_adapter_verdict(
        qualifying_direct_pools=qualifying_direct,
        qualifying_wsteth_second_leg_pools=qualifying_second_leg,
    )
    if direct_baseline_available and wsteth_baseline_available:
        decision_basis = DECISION_BASIS_HEAD_TO_HEAD
    elif direct_baseline_available or wsteth_baseline_available:
        decision_basis = DECISION_BASIS_PARTIAL_BASELINE
    else:
        decision_basis = DECISION_BASIS_STANDALONE

    ref_size_eth = _select_reference_size_eth(size_ladder, min_eval_size)
    best_direct_pool, best_direct_gross, best_direct_delta = _pick_best_pool_at_size(
        evaluated_pools,
        role=ROLE_DIRECT_WETH_RETH,
        ref_size_eth=ref_size_eth,
    )
    best_ws_pool, best_ws_gross, best_ws_delta = _pick_best_pool_at_size(
        evaluated_pools,
        role=ROLE_SECOND_LEG_WSTETH_RETH,
        ref_size_eth=ref_size_eth,
    )

    binding_sha = compute_probe_binding_sha256(
        chain_id=parsed["chain_id"],
        block_number=parsed["block_number"],
        block_hash=parsed["block_hash"],
        parent_hash=parsed["parent_hash"],
        cl_probe_sha256=cl_probe_sha256,
        wsteth_pools_sha256=wsteth_sha256,
        size_ladder_eth=size_ladder,
        pool_addresses=[spec.address for spec in CANONICAL_CURVE_POOLS],
    )

    body: dict[str, Any] = {
        "schema": CURVE_VENUES_PROBE_SCHEMA,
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
            "curve_metaregistry_address": CURVE_METAREGISTRY_ADDRESS,
            "weth_address": WETH_ADDRESS,
            "reth_address": RETH_ADDRESS,
            "wsteth_address": WSTETH_ADDRESS,
            "cl_probe_schema": cl_probe_schema,
            "cl_probe_sha256": cl_probe_sha256,
            "cl_probe_file_sha256": cl_probe_file_sha256,
            "cl_probe_block_number": cl_probe_block_number,
            "cl_probe_block_hash": cl_probe_block_hash,
            "wsteth_pools_schema": wsteth_schema,
            "wsteth_pools_sha256": wsteth_sha256,
            "wsteth_pools_file_sha256": wsteth_pools_file_sha256,
            "wsteth_pools_block_number": wsteth_block_number,
            "wsteth_pools_block_hash": wsteth_block_hash,
            "evidence_count": len(cleaned_evidence),
            "evidence_digest_sha256": sha256_hex(canonical_json(cleaned_evidence)),
            "rpc_evidence": cleaned_evidence,
            "probe_binding_sha256": binding_sha,
        },
        "parameters": {
            "size_ladder_eth": list(size_ladder),
            "min_adapter_reth_reserve_wei": str(min_reserve),
            "min_adapter_evaluation_size_eth": min_eval_size,
            "max_safe_reserve_utilization_bps": max_util_bps,
            "curve_direct_estimated_gas": direct_gas,
            "curve_wsteth_estimated_gas": wsteth_gas,
            "curve_direct_estimated_gas_cost_wei": str(direct_gas_cost_wei),
            "curve_wsteth_estimated_gas_cost_wei": str(wsteth_gas_cost_wei),
            "executor_eip170_bytecode_margin_bytes": EXECUTOR_EIP170_BYTECODE_MARGIN_BYTES,
        },
        "protocol_rates": {
            "reth_exchange_rate_wad": str(reth_rate),
            "steth_per_token_wad": None if steth_rate is None else str(steth_rate),
            "steth_per_token_available": steth_rate is not None,
        },
        "baseline_comparison": {
            "direct_baseline_available": direct_baseline_available,
            "wsteth_second_leg_baseline_available": wsteth_baseline_available,
            "direct_ladder": direct_ladder,
            "wsteth_second_leg_ladder": wsteth_ladder,
        },
        "pools": evaluated_pools,
        "adapter_decision": {
            "adapter_verdict": adapter_verdict,
            "direct_adapter_recommended": bool(qualifying_direct),
            "wsteth_second_leg_adapter_recommended": bool(qualifying_second_leg),
            "qualifying_direct_pools": qualifying_direct,
            "qualifying_wsteth_second_leg_pools": qualifying_second_leg,
            "eip170_bytecode_margin_protected": adapter_verdict == VERDICT_KEEP_EKUBO_UNIV4_ONLY,
            "decision_basis": decision_basis,
        },
        "summary": {
            "pool_count": len(evaluated_pools),
            "direct_pool_count": sum(
                1 for p in evaluated_pools if p["leg_role"] == ROLE_DIRECT_WETH_RETH
            ),
            "wsteth_second_leg_pool_count": sum(
                1 for p in evaluated_pools if p["leg_role"] == ROLE_SECOND_LEG_WSTETH_RETH
            ),
            "pools_meeting_min_reth_reserve_count": sum(
                1 for p in evaluated_pools if p["meets_min_reth_reserve"] is True
            ),
            "total_curve_reth_reserve_wei": str(total_reth_reserve_wei),
            "direct_curve_reth_reserve_wei": str(direct_reth_reserve_wei),
            "wsteth_second_leg_curve_reth_reserve_wei": str(second_leg_reth_reserve_wei),
            "total_curve_tvl_eth_wei": (str(total_tvl_eth_wei) if all_tvls_known else None),
            "reference_size_eth": ref_size_eth,
            "best_direct_ref_pool": best_direct_pool,
            "best_direct_ref_gross_edge_bps": best_direct_gross,
            "best_direct_ref_vs_baseline_delta_bps": best_direct_delta,
            "best_wsteth_second_leg_ref_pool": best_ws_pool,
            "best_wsteth_second_leg_ref_gross_edge_bps": best_ws_gross,
            "best_wsteth_second_leg_ref_vs_baseline_delta_bps": best_ws_delta,
            "adapter_verdict": adapter_verdict,
        },
        **_locked_non_authority_fields(),
    }
    return seal_reth_curve_venues_probe_report(body)


# ---------------------------------------------------------------------------
# Fail-closed report verifier
# ---------------------------------------------------------------------------


def _verify_provenance_section(
    prov: object,
    *,
    size_ladder: tuple[int, ...],
) -> tuple[bool, int, bool, bool]:
    if not isinstance(prov, Mapping) or set(prov) != _PROVENANCE_KEYS:
        return False, 0, False, False
    mode = prov["capture_mode"]
    if mode not in CAPTURE_MODES:
        return False, 0, False, False
    if prov["chain_id"] != CHAIN_ID or type(prov["chain_id"]) is not int:
        return False, 0, False, False
    block_num = prov["block_number"]
    block_ts = prov["block_timestamp"]
    if not _is_pos_int(block_num) or block_num > UINT64_MAX:
        return False, 0, False, False
    if not _is_pos_int(block_ts) or block_ts > UINT64_MAX:
        return False, 0, False, False
    if not _is_lower_hash32(prov["block_hash"]) or not _is_lower_hash32(prov["parent_hash"]):
        return False, 0, False, False
    if prov["block_hash"] == prov["parent_hash"]:
        return False, 0, False, False
    if prov["block_utc"] != format_utc_timestamp(block_ts):
        return False, 0, False, False
    if not _is_nonneg_dec_str(prov["base_fee_wei"]):
        return False, 0, False, False
    base_fee_wei = int(prov["base_fee_wei"], 10)
    if base_fee_wei > UINT256_MAX:
        return False, 0, False, False

    if (
        prov["curve_metaregistry_address"] != CURVE_METAREGISTRY_ADDRESS
        or prov["weth_address"] != WETH_ADDRESS
        or prov["reth_address"] != RETH_ADDRESS
        or prov["wsteth_address"] != WSTETH_ADDRESS
    ):
        return False, 0, False, False
    if not _is_opt_sha256(prov["offline_snapshot_file_sha256"]):
        return False, 0, False, False

    el_reqs = prov["el_requests_used"]
    if not _is_nonneg_int(el_reqs):
        return False, 0, False, False
    if mode == CAPTURE_MODE_OFFLINE_SNAPSHOT:
        if prov["rpc_url_redacted"] is not None or el_reqs != 0:
            return False, 0, False, False
    elif not _is_valid_redacted_https_url(prov["rpc_url_redacted"]):
        return False, 0, False, False

    try:
        cleaned_ev = _validate_rpc_evidence(
            prov["rpc_evidence"],
            capture_mode=mode,
            el_requests_used=el_reqs,
        )
    except ValueError:
        return False, 0, False, False
    if prov["evidence_count"] != len(cleaned_ev):
        return False, 0, False, False
    if prov["evidence_digest_sha256"] != sha256_hex(canonical_json(cleaned_ev)):
        return False, 0, False, False

    # Optional CL probe provenance consistency.
    cl_sha = prov["cl_probe_sha256"]
    has_cl = cl_sha is not None
    if has_cl:
        if (
            prov["cl_probe_schema"] != CL_PROBE_SCHEMA
            or not _is_sha256(cl_sha)
            or not _is_opt_sha256(prov["cl_probe_file_sha256"])
            or not _is_pos_int(prov["cl_probe_block_number"])
            or prov["cl_probe_block_number"] > UINT64_MAX
            or not _is_lower_hash32(prov["cl_probe_block_hash"])
        ):
            return False, 0, False, False
    elif any(
        prov[k] is not None
        for k in (
            "cl_probe_schema",
            "cl_probe_file_sha256",
            "cl_probe_block_number",
            "cl_probe_block_hash",
        )
    ):
        return False, 0, False, False

    # Optional wstETH pools provenance consistency.
    ws_sha = prov["wsteth_pools_sha256"]
    has_ws = ws_sha is not None
    if has_ws:
        if (
            prov["wsteth_pools_schema"] != WSTETH_POOLS_SNAPSHOT_SCHEMA
            or not _is_sha256(ws_sha)
            or not _is_opt_sha256(prov["wsteth_pools_file_sha256"])
            or not _is_pos_int(prov["wsteth_pools_block_number"])
            or prov["wsteth_pools_block_number"] > UINT64_MAX
            or not _is_lower_hash32(prov["wsteth_pools_block_hash"])
        ):
            return False, 0, False, False
    elif any(
        prov[k] is not None
        for k in (
            "wsteth_pools_schema",
            "wsteth_pools_file_sha256",
            "wsteth_pools_block_number",
            "wsteth_pools_block_hash",
        )
    ):
        return False, 0, False, False

    expected_binding = compute_probe_binding_sha256(
        chain_id=CHAIN_ID,
        block_number=block_num,
        block_hash=str(prov["block_hash"]),
        parent_hash=str(prov["parent_hash"]),
        cl_probe_sha256=cl_sha,
        wsteth_pools_sha256=ws_sha,
        size_ladder_eth=size_ladder,
        pool_addresses=[spec.address for spec in CANONICAL_CURVE_POOLS],
    )
    if prov["probe_binding_sha256"] != expected_binding:
        return False, 0, False, False
    return True, base_fee_wei, has_cl, has_ws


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
    if not _is_pos_dec_str(params["min_adapter_reth_reserve_wei"]):
        return False, {}
    min_reserve = int(params["min_adapter_reth_reserve_wei"], 10)
    if min_reserve > UINT256_MAX:
        return False, {}
    min_eval_size = params["min_adapter_evaluation_size_eth"]
    max_util = params["max_safe_reserve_utilization_bps"]
    direct_gas = params["curve_direct_estimated_gas"]
    wsteth_gas = params["curve_wsteth_estimated_gas"]
    if (
        not _is_pos_int(min_eval_size)
        or min_eval_size > MAX_LADDER_SIZE_ETH
        or not _is_pos_int(max_util)
        or max_util > BPS_SCALE
        or not _is_pos_int(direct_gas)
        or not (21_000 <= direct_gas <= 5_000_000)
        or not _is_pos_int(wsteth_gas)
        or not (21_000 <= wsteth_gas <= 5_000_000)
        or params["executor_eip170_bytecode_margin_bytes"] != EXECUTOR_EIP170_BYTECODE_MARGIN_BYTES
        or type(params["executor_eip170_bytecode_margin_bytes"]) is not int
    ):
        return False, {}
    direct_cost = direct_gas * base_fee_wei
    wsteth_cost = wsteth_gas * base_fee_wei
    if params["curve_direct_estimated_gas_cost_wei"] != str(direct_cost) or params[
        "curve_wsteth_estimated_gas_cost_wei"
    ] != str(wsteth_cost):
        return False, {}
    return True, {
        "size_ladder": ladder,
        "min_reserve": min_reserve,
        "min_eval_size": min_eval_size,
        "max_util_bps": max_util,
        "direct_gas_cost_wei": direct_cost,
        "wsteth_gas_cost_wei": wsteth_cost,
    }


def _verify_baseline_section(
    baseline: object,
    *,
    has_cl: bool,
    has_ws: bool,
    size_ladder: tuple[int, ...],
    reth_rate: int,
    steth_rate: int | None,
) -> tuple[bool, dict[int, Mapping[str, Any]], dict[int, Mapping[str, Any]]]:
    if not isinstance(baseline, Mapping) or set(baseline) != _BASELINE_COMPARISON_KEYS:
        return False, {}, {}
    if (
        baseline["direct_baseline_available"] is not has_cl
        or baseline["wsteth_second_leg_baseline_available"] is not has_ws
    ):
        return False, {}, {}

    direct_list = baseline["direct_ladder"]
    ws_list = baseline["wsteth_second_leg_ladder"]
    if not isinstance(direct_list, list) or not isinstance(ws_list, list):
        return False, {}, {}

    direct_map: dict[int, Mapping[str, Any]] = {}
    if not has_cl:
        if direct_list:
            return False, {}, {}
    else:
        if len(direct_list) != len(size_ladder):
            return False, {}, {}
        for size_eth, row in zip(size_ladder, direct_list, strict=True):
            if not isinstance(row, Mapping) or set(row) != _DIRECT_BASELINE_ROW_KEYS:
                return False, {}, {}
            dx_weth = size_eth * WAD
            if row["size_eth"] != size_eth or type(row["size_eth"]) is not int:
                return False, {}, {}
            if row["size_eth_wei"] != str(dx_weth) or type(row["quotable"]) is not bool:
                return False, {}, {}
            if row["quotable"]:
                if (
                    type(row["venue"]) is not str
                    or not row["venue"]
                    or not _is_pos_dec_str(row["reth_out_wei"])
                ):
                    return False, {}, {}
                out_wei = int(row["reth_out_wei"], 10)
                burn_wei = (out_wei * reth_rate) // WAD
                edge_wei = burn_wei - dx_weth
                edge_bps = (edge_wei * BPS_SCALE) // dx_weth
                if (
                    row["burn_eth_value_wei"] != str(burn_wei)
                    or row["gross_edge_wei"] != str(edge_wei)
                    or row["gross_edge_bps"] != edge_bps
                    or type(row["gross_edge_bps"]) is not int
                ):
                    return False, {}, {}
            elif any(
                row[k] is not None
                for k in (
                    "venue",
                    "reth_out_wei",
                    "burn_eth_value_wei",
                    "gross_edge_wei",
                    "gross_edge_bps",
                )
            ):
                return False, {}, {}
            direct_map[size_eth] = row

    ws_map: dict[int, Mapping[str, Any]] = {}
    if not has_ws:
        if ws_list:
            return False, {}, {}
    else:
        if len(ws_list) != len(size_ladder):
            return False, {}, {}
        for size_eth, row in zip(size_ladder, ws_list, strict=True):
            if not isinstance(row, Mapping) or set(row) != _WSTETH_BASELINE_ROW_KEYS:
                return False, {}, {}
            if row["size_eth"] != size_eth or type(row["size_eth"]) is not int:
                return False, {}, {}
            if row["size_eth_wei"] != str(size_eth * WAD) or type(row["quotable"]) is not bool:
                return False, {}, {}
            if steth_rate is None:
                if row["quotable"] is not False or any(
                    row[k] is not None
                    for k in (
                        "input_wsteth_wei",
                        "implied_wsteth_eth_cost_wei",
                        "venue",
                        "reth_out_wei",
                        "burn_eth_value_wei",
                        "second_leg_gross_edge_wei",
                        "second_leg_gross_edge_bps",
                    )
                ):
                    return False, {}, {}
            else:
                dx_ws = compute_wsteth_input_wei(size_eth, steth_rate)
                implied_cost = (dx_ws * steth_rate) // WAD
                if (
                    implied_cost <= 0
                    or row["input_wsteth_wei"] != str(dx_ws)
                    or row["implied_wsteth_eth_cost_wei"] != str(implied_cost)
                ):
                    return False, {}, {}
                if row["quotable"]:
                    if (
                        type(row["venue"]) is not str
                        or not row["venue"]
                        or not _is_pos_dec_str(row["reth_out_wei"])
                    ):
                        return False, {}, {}
                    out_wei = int(row["reth_out_wei"], 10)
                    burn_wei = (out_wei * reth_rate) // WAD
                    edge_wei = burn_wei - implied_cost
                    edge_bps = (edge_wei * BPS_SCALE) // implied_cost
                    if (
                        row["burn_eth_value_wei"] != str(burn_wei)
                        or row["second_leg_gross_edge_wei"] != str(edge_wei)
                        or row["second_leg_gross_edge_bps"] != edge_bps
                        or type(row["second_leg_gross_edge_bps"]) is not int
                    ):
                        return False, {}, {}
                elif any(
                    row[k] is not None
                    for k in (
                        "venue",
                        "reth_out_wei",
                        "burn_eth_value_wei",
                        "second_leg_gross_edge_wei",
                        "second_leg_gross_edge_bps",
                    )
                ):
                    return False, {}, {}
            ws_map[size_eth] = row

    return True, direct_map, ws_map


def _verify_quote_row(
    row: object,
    *,
    spec: CurvePoolSpec,
    size_eth: int,
    reth_reserve_wei: int,
    reth_rate: int,
    steth_rate: int | None,
    est_gas_cost_wei: int,
    max_util_bps: int,
    baseline_row: Mapping[str, Any] | None,
) -> bool:
    if not isinstance(row, Mapping) or set(row) != _QUOTE_ROW_KEYS:
        return False
    if row["size_eth"] != size_eth or type(row["size_eth"]) is not int:
        return False
    if row["input_symbol"] != spec.input_symbol or type(row["quotable"]) is not bool:
        return False

    if spec.leg_role == ROLE_DIRECT_WETH_RETH:
        expected_in: int | None = size_eth * WAD
    elif steth_rate is not None:
        try:
            expected_in = compute_wsteth_input_wei(size_eth, steth_rate)
        except ValueError:
            return False
    else:
        expected_in = None

    quotable = row["quotable"]
    if quotable:
        if expected_in is None or row["quote_unavailable_reason"] is not None:
            return False
        if not _is_pos_dec_str(row["reth_out_wei"]):
            return False
        parsed_out = int(row["reth_out_wei"], 10)
        if parsed_out > UINT256_MAX:
            return False
        reth_out: int | None = parsed_out
        reason: str | None = None
    else:
        if row["reth_out_wei"] is not None:
            return False
        reason = row["quote_unavailable_reason"]
        if reason not in QUOTE_UNAVAILABLE_REASONS:
            return False
        if expected_in is None and reason != QUOTE_UNAVAILABLE_NO_STETH_RATE:
            return False
        reth_out = None

    try:
        recomputed = _evaluate_pool_quote_row(
            spec=spec,
            size_eth=size_eth,
            raw_quote={
                "input_amount_wei": expected_in,
                "quotable": quotable,
                "reth_out_wei": reth_out,
                "quote_unavailable_reason": reason,
            },
            reth_reserve_wei=reth_reserve_wei,
            reth_exchange_rate_wad=reth_rate,
            steth_per_token_wad=steth_rate,
            estimated_gas_cost_wei=est_gas_cost_wei,
            max_safe_reserve_utilization_bps=max_util_bps,
            baseline_row=baseline_row,
        )
    except ValueError:
        return False

    return dict(row) == recomputed


def _verify_pool_row(
    pool: object,
    *,
    spec: CurvePoolSpec,
    size_ladder: tuple[int, ...],
    reth_rate: int,
    steth_rate: int | None,
    params: Mapping[str, Any],
    matching_baseline_map: Mapping[int, Mapping[str, Any]] | None,
) -> tuple[bool, int, int | None, bool]:
    if not isinstance(pool, Mapping) or set(pool) != _POOL_ROW_KEYS:
        return False, 0, None, False
    expected0, expected1 = spec.expected_coins
    if (
        pool["pool_key"] != spec.pool_key
        or pool["address"] != spec.address
        or pool["pool_type"] != spec.pool_type
        or pool["get_dy_abi"] != spec.get_dy_abi
        or pool["get_dy_selector"] != spec.get_dy_selector_hex
        or pool["leg_role"] != spec.leg_role
        or pool["coin0_address"] != expected0
        or pool["coin1_address"] != expected1
        or pool["coin_identity_verified"] is not True
        or pool["input_token_address"] != spec.input_token_address
        or pool["input_symbol"] != spec.input_symbol
        or pool["input_index"] != spec.input_index
        or type(pool["input_index"]) is not int
        or pool["reth_index"] != spec.reth_index
        or type(pool["reth_index"]) is not int
    ):
        return False, 0, None, False

    if (
        not _is_nonneg_dec_str(pool["balance0_wei"])
        or not _is_nonneg_dec_str(pool["balance1_wei"])
        or not _is_nonneg_dec_str(pool["fee_raw"])
    ):
        return False, 0, None, False

    bal0 = int(pool["balance0_wei"], 10)
    bal1 = int(pool["balance1_wei"], 10)
    fee_raw = int(pool["fee_raw"], 10)
    if bal0 > UINT256_MAX or bal1 > UINT256_MAX or fee_raw >= CURVE_FEE_DENOMINATOR:
        return False, 0, None, False

    bals = (bal0, bal1)
    in_res = bals[spec.input_index]
    reth_res = bals[spec.reth_index]
    reth_res_eth = (reth_res * reth_rate) // WAD
    if spec.leg_role == ROLE_DIRECT_WETH_RETH:
        in_res_eth: int | None = in_res
        est_gas_cost = int(params["direct_gas_cost_wei"])
    else:
        in_res_eth = None if steth_rate is None else (in_res * steth_rate) // WAD
        est_gas_cost = int(params["wsteth_gas_cost_wei"])

    tvl_eth = None if in_res_eth is None else in_res_eth + reth_res_eth
    fee_pips = (fee_raw * PIPS_SCALE) // CURVE_FEE_DENOMINATOR
    fee_bps = (fee_raw * BPS_SCALE) // CURVE_FEE_DENOMINATOR
    meets_reserve = reth_res >= int(params["min_reserve"])

    if (
        pool["input_reserve_wei"] != str(in_res)
        or pool["reth_reserve_wei"] != str(reth_res)
        or pool["input_reserve_eth_value_wei"] != (None if in_res_eth is None else str(in_res_eth))
        or pool["reth_reserve_eth_value_wei"] != str(reth_res_eth)
        or pool["total_tvl_eth_wei"] != (None if tvl_eth is None else str(tvl_eth))
        or pool["fee_pips"] != fee_pips
        or type(pool["fee_pips"]) is not int
        or pool["fee_bps"] != fee_bps
        or type(pool["fee_bps"]) is not int
        or pool["meets_min_reth_reserve"] is not meets_reserve
    ):
        return False, 0, None, False

    quotes = pool["quotes"]
    if not isinstance(quotes, list) or len(quotes) != len(size_ladder):
        return False, 0, None, False
    for size_eth, q_row in zip(size_ladder, quotes, strict=True):
        b_row = None if matching_baseline_map is None else matching_baseline_map[size_eth]
        if not _verify_quote_row(
            q_row,
            spec=spec,
            size_eth=size_eth,
            reth_reserve_wei=reth_res,
            reth_rate=reth_rate,
            steth_rate=steth_rate,
            est_gas_cost_wei=est_gas_cost,
            max_util_bps=int(params["max_util_bps"]),
            baseline_row=b_row,
        ):
            return False, 0, None, False

    expected_qual_sizes = _qualifying_sizes_for_pool(
        quotes,
        meets_min_reth_reserve=meets_reserve,
        min_adapter_evaluation_size_eth=int(params["min_eval_size"]),
        matching_baseline_available=matching_baseline_map is not None,
    )
    expected_qualifies = bool(expected_qual_sizes)
    quotable_sizes = [int(q["size_eth"]) for q in quotes if q["quotable"] is True]
    safe_sizes = [
        int(q["size_eth"])
        for q in quotes
        if q["quotable"] is True and q["reserve_exhausted_gt_90pct"] is False
    ]
    expected_max_q = None if not quotable_sizes else quotable_sizes[-1]
    expected_max_s = None if not safe_sizes else safe_sizes[-1]

    if (
        pool["qualifying_sizes_eth"] != expected_qual_sizes
        or pool["qualifies_for_adapter_evaluation"] is not expected_qualifies
        or pool["max_quotable_size_eth"] != expected_max_q
        or pool["max_safe_size_eth"] != expected_max_s
    ):
        return False, 0, None, False

    return True, reth_res, tvl_eth, expected_qualifies


def verify_reth_curve_venues_probe_report(report: Mapping[str, Any]) -> bool:
    """Fail-closed verifier for ``oasis.reth-curve-venues-probe.v1`` reports."""
    if not isinstance(report, Mapping):
        return False
    if _contains_float(report) or _has_unlocked_nested_authority(report):
        return False
    if set(report) != _REPORT_KEYS:
        return False
    if (
        report["schema"] != CURVE_VENUES_PROBE_SCHEMA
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
    if not isinstance(params_raw, Mapping) or "size_ladder_eth" not in params_raw:
        return False
    try:
        size_ladder = validate_size_ladder_eth(params_raw["size_ladder_eth"])
    except ValueError:
        return False

    prov_ok, base_fee_wei, has_cl, has_ws = _verify_provenance_section(
        report["provenance"], size_ladder=size_ladder
    )
    if not prov_ok:
        return False

    params_ok, params = _verify_parameters_section(params_raw, base_fee_wei=base_fee_wei)
    if not params_ok:
        return False

    rates = report["protocol_rates"]
    if not isinstance(rates, Mapping) or set(rates) != _PROTOCOL_RATES_KEYS:
        return False
    if not _is_pos_dec_str(rates["reth_exchange_rate_wad"]):
        return False
    reth_rate = int(rates["reth_exchange_rate_wad"], 10)
    if reth_rate > UINT256_MAX:
        return False
    raw_steth = rates["steth_per_token_wad"]
    if raw_steth is None:
        steth_rate: int | None = None
    else:
        if not _is_pos_dec_str(raw_steth):
            return False
        steth_rate = int(raw_steth, 10)
        if steth_rate > UINT256_MAX:
            return False
    if rates["steth_per_token_available"] is not (steth_rate is not None):
        return False

    base_ok, direct_map, ws_map = _verify_baseline_section(
        report["baseline_comparison"],
        has_cl=has_cl,
        has_ws=has_ws,
        size_ladder=size_ladder,
        reth_rate=reth_rate,
        steth_rate=steth_rate,
    )
    if not base_ok:
        return False

    pools = report["pools"]
    if not isinstance(pools, list) or len(pools) != len(CANONICAL_CURVE_POOLS):
        return False

    qualifying_direct: list[str] = []
    qualifying_second_leg: list[str] = []
    total_reth_res = 0
    direct_reth_res = 0
    second_leg_reth_res = 0
    all_tvls_known = True
    total_tvl = 0

    for spec, pool_obj in zip(CANONICAL_CURVE_POOLS, pools, strict=True):
        if spec.leg_role == ROLE_DIRECT_WETH_RETH:
            matching_map = direct_map if has_cl else None
        else:
            matching_map = ws_map if has_ws else None

        ok, reth_res, tvl_eth, qualifies = _verify_pool_row(
            pool_obj,
            spec=spec,
            size_ladder=size_ladder,
            reth_rate=reth_rate,
            steth_rate=steth_rate,
            params=params,
            matching_baseline_map=matching_map,
        )
        if not ok:
            return False

        total_reth_res += reth_res
        if spec.leg_role == ROLE_DIRECT_WETH_RETH:
            direct_reth_res += reth_res
            if qualifies:
                qualifying_direct.append(spec.pool_key)
        else:
            second_leg_reth_res += reth_res
            if qualifies:
                qualifying_second_leg.append(spec.pool_key)
        if tvl_eth is None:
            all_tvls_known = False
        else:
            total_tvl += tvl_eth

    expected_verdict = compute_adapter_verdict(
        qualifying_direct_pools=qualifying_direct,
        qualifying_wsteth_second_leg_pools=qualifying_second_leg,
    )
    if has_cl and has_ws:
        expected_basis = DECISION_BASIS_HEAD_TO_HEAD
    elif has_cl or has_ws:
        expected_basis = DECISION_BASIS_PARTIAL_BASELINE
    else:
        expected_basis = DECISION_BASIS_STANDALONE

    expected_decision = {
        "adapter_verdict": expected_verdict,
        "direct_adapter_recommended": bool(qualifying_direct),
        "wsteth_second_leg_adapter_recommended": bool(qualifying_second_leg),
        "qualifying_direct_pools": qualifying_direct,
        "qualifying_wsteth_second_leg_pools": qualifying_second_leg,
        "eip170_bytecode_margin_protected": expected_verdict == VERDICT_KEEP_EKUBO_UNIV4_ONLY,
        "decision_basis": expected_basis,
    }
    decision = report["adapter_decision"]
    if not isinstance(decision, Mapping) or set(decision) != _ADAPTER_DECISION_KEYS:
        return False
    if dict(decision) != expected_decision:
        return False

    ref_size = _select_reference_size_eth(size_ladder, int(params["min_eval_size"]))
    best_d_pool, best_d_gross, best_d_delta = _pick_best_pool_at_size(
        pools, role=ROLE_DIRECT_WETH_RETH, ref_size_eth=ref_size
    )
    best_w_pool, best_w_gross, best_w_delta = _pick_best_pool_at_size(
        pools, role=ROLE_SECOND_LEG_WSTETH_RETH, ref_size_eth=ref_size
    )

    expected_summary = {
        "pool_count": len(CANONICAL_CURVE_POOLS),
        "direct_pool_count": 2,
        "wsteth_second_leg_pool_count": 2,
        "pools_meeting_min_reth_reserve_count": sum(
            1 for p in pools if p["meets_min_reth_reserve"] is True
        ),
        "total_curve_reth_reserve_wei": str(total_reth_res),
        "direct_curve_reth_reserve_wei": str(direct_reth_res),
        "wsteth_second_leg_curve_reth_reserve_wei": str(second_leg_reth_res),
        "total_curve_tvl_eth_wei": str(total_tvl) if all_tvls_known else None,
        "reference_size_eth": ref_size,
        "best_direct_ref_pool": best_d_pool,
        "best_direct_ref_gross_edge_bps": best_d_gross,
        "best_direct_ref_vs_baseline_delta_bps": best_d_delta,
        "best_wsteth_second_leg_ref_pool": best_w_pool,
        "best_wsteth_second_leg_ref_gross_edge_bps": best_w_gross,
        "best_wsteth_second_leg_ref_vs_baseline_delta_bps": best_w_delta,
        "adapter_verdict": expected_verdict,
    }
    summary = report["summary"]
    if not isinstance(summary, Mapping) or set(summary) != _SUMMARY_KEYS:
        return False
    return dict(summary) == expected_summary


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


def _fmt_bps(value: int | None) -> str:
    if value is None:
        return "N/A"
    sign = "+" if value > 0 else ""
    return f"{sign}{value:,} bps"


def _fmt_fee_pips_as_bps(fee_pips: int) -> str:
    return f"{_fmt_scaled_int(fee_pips, decimals=2, display_decimals=2)} bps"


def _fmt_pct_bps(value: int | None) -> str:
    if value is None:
        return "N/A"
    return f"{_fmt_scaled_int(value, decimals=2, display_decimals=2)}%"


def render_reth_curve_venues_probe_markdown(report: Mapping[str, Any]) -> str:
    """Render a fail-closed verified Curve venues probe report as zero-float Markdown."""
    if not verify_reth_curve_venues_probe_report(report):
        raise ValueError("refusing to render unverified Curve venues probe report")

    prov = report["provenance"]
    params = report["parameters"]
    rates = report["protocol_rates"]
    decision = report["adapter_decision"]
    summary = report["summary"]
    pools = report["pools"]
    base_fee_wei = int(prov["base_fee_wei"], 10)
    reth_rate = int(rates["reth_exchange_rate_wad"], 10)
    steth_rate = (
        None if rates["steth_per_token_wad"] is None else int(rates["steth_per_token_wad"], 10)
    )

    steth_rate_str = (
        "N/A"
        if steth_rate is None
        else f"{_fmt_scaled_int(steth_rate, decimals=18, display_decimals=6)} ETH/wstETH"
    )
    min_res_str = _fmt_wei_token(
        int(params["min_adapter_reth_reserve_wei"], 10), "rETH", display_decimals=2
    )
    tot_res_str = _fmt_wei_token(
        int(summary["total_curve_reth_reserve_wei"], 10), "rETH", display_decimals=2
    )
    dir_res_str = _fmt_wei_token(
        int(summary["direct_curve_reth_reserve_wei"], 10), "rETH", display_decimals=2
    )
    ws_res_str = _fmt_wei_token(
        int(summary["wsteth_second_leg_curve_reth_reserve_wei"], 10), "rETH", display_decimals=2
    )
    reth_rate_str = _fmt_scaled_int(reth_rate, decimals=18, display_decimals=6)
    base_fee_str = _fmt_scaled_int(base_fee_wei, decimals=9, display_decimals=4)
    ws_delta_str = _fmt_bps(summary["best_wsteth_second_leg_ref_vs_baseline_delta_bps"])

    lines: list[str] = [
        "# Ethereum Mainnet Curve rETH & wstETH/rETH Liquidity Depth & Adapter Verdict Probe",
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
        f"| rETH Exchange Rate | `{reth_rate_str} ETH/rETH` |",
        f"| wstETH `stEthPerToken` | `{steth_rate_str}` |",
        f"| Curve MetaRegistry | `{prov['curve_metaregistry_address']}` |",
        (
            f"| Baselines Joined | Direct CL Probe: `{prov['cl_probe_block_number'] or 'none'}` / "
            f"UniV4 wstETH Pools: `{prov['wsteth_pools_block_number'] or 'none'}` |"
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
        "## EIP-170 Adapter Verdict",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| **Adapter Verdict** | **`{decision['adapter_verdict']}`** |",
        f"| Decision Basis | `{decision['decision_basis']}` |",
        (
            f"| EIP-170 Margin Protected | `{decision['eip170_bytecode_margin_protected']}` "
            f"(`OasisAtomicRethBurnExecutor` margin: "
            f"`{params['executor_eip170_bytecode_margin_bytes']:,} B`) |"
        ),
        (
            f"| Reserve Floor / Eval Size / Util Cap | `{min_res_str}` / "
            f"`>= {params['min_adapter_evaluation_size_eth']} ETH` / "
            f"`<= {_fmt_pct_bps(params['max_safe_reserve_utilization_bps'])}` |"
        ),
        (
            f"| Total Curve rETH Reserves | `{tot_res_str}` "
            f"(Direct: `{dir_res_str}`, wstETH 2nd-Leg: `{ws_res_str}`) |"
        ),
        (
            f"| Pools >= 20 rETH Reserve | "
            f"`{summary['pools_meeting_min_reth_reserve_count']}` / `{summary['pool_count']}` |"
        ),
        (
            f"| Best Direct @ {summary['reference_size_eth']} ETH | "
            f"`{summary['best_direct_ref_pool'] or 'none'}` "
            f"(edge `{_fmt_bps(summary['best_direct_ref_gross_edge_bps'])}`, "
            f"vs baseline `{_fmt_bps(summary['best_direct_ref_vs_baseline_delta_bps'])}`) |"
        ),
        (
            f"| Best wstETH 2nd-Leg @ {summary['reference_size_eth']} ETH | "
            f"`{summary['best_wsteth_second_leg_ref_pool'] or 'none'}` "
            f"(edge `{_fmt_bps(summary['best_wsteth_second_leg_ref_gross_edge_bps'])}`, "
            f"vs baseline `{ws_delta_str}`) |"
        ),
        "",
        "## Verified Curve Pool Reserves & Coin Orientation",
        "",
        (
            "| Pool | Type / ABI | Role | Input Reserve | rETH Reserve | "
            "TVL (ETH) | Fee | >=20 rETH | Qualifies |"
        ),
        "| --- | --- | --- | ---: | ---: | ---: | ---: | --- | --- |",
    ]

    for pool in pools:
        tvl_val = None if pool["total_tvl_eth_wei"] is None else int(pool["total_tvl_eth_wei"], 10)
        in_res_fmt = _fmt_wei_token(
            int(pool["input_reserve_wei"], 10), pool["input_symbol"], display_decimals=2
        )
        reth_res_fmt = _fmt_wei_token(int(pool["reth_reserve_wei"], 10), "rETH", display_decimals=2)
        lines.append(
            f"| `{pool['pool_key']}` (`{pool['address'][:10]}...`) | "
            f"`{pool['pool_type']}` / `{pool['get_dy_abi']}` (`{pool['get_dy_selector']}`) | "
            f"`{pool['leg_role']}` | "
            f"`{in_res_fmt}` | "
            f"`{reth_res_fmt}` | "
            f"`{_fmt_wei_token(tvl_val, 'ETH', display_decimals=2)}` | "
            f"`{_fmt_fee_pips_as_bps(int(pool['fee_pips']))}` | "
            f"`{pool['meets_min_reth_reserve']}` | "
            f"`{pool['qualifies_for_adapter_evaluation']}` |"
        )

    lines.extend(["", "## Per-Pool Quote Ladder", ""])
    for pool in pools:
        is_direct = pool["leg_role"] == ROLE_DIRECT_WETH_RETH
        edge_hdr = "Gross Edge" if is_direct else "2nd-Leg Edge"
        lines.extend(
            [
                f"### `{pool['pool_key']}` (`{pool['address']}`)",
                "",
                (
                    f"| Size (ETH) | Input | Quotable | rETH Out | Burn Value | Util | "
                    f"{edge_hdr} | Net-Gas Edge | vs Baseline |"
                ),
                "| ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for q in pool["quotes"]:
            in_val = None if q["input_amount_wei"] is None else int(q["input_amount_wei"], 10)
            out_val = None if q["reth_out_wei"] is None else int(q["reth_out_wei"], 10)
            burn_val = None if q["burn_eth_value_wei"] is None else int(q["burn_eth_value_wei"], 10)
            edge_bps = q["gross_edge_bps"] if is_direct else q["second_leg_gross_edge_bps"]
            quotable_cell = "yes" if q["quotable"] else f"no (`{q['quote_unavailable_reason']}`)"
            lines.append(
                f"| `{q['size_eth']}` | "
                f"`{_fmt_wei_token(in_val, q['input_symbol'], display_decimals=4)}` | "
                f"{quotable_cell} | "
                f"`{_fmt_wei_token(out_val, 'rETH', display_decimals=4)}` | "
                f"`{_fmt_wei_token(burn_val, 'ETH', display_decimals=4)}` | "
                f"`{_fmt_pct_bps(q['reserve_utilization_bps'])}` | "
                f"`{_fmt_bps(edge_bps)}` | "
                f"`{_fmt_bps(q['net_edge_after_gas_bps'])}` | "
                f"`{_fmt_bps(q['curve_vs_baseline_delta_bps'])}` |"
            )
        lines.append("")

    return "\n".join(lines)


__all__ = [
    "ADAPTER_VERDICT_SET",
    "ALLOWED_PROBE_RPC_METHODS",
    "BPS_SCALE",
    "CANONICAL_CURVE_POOLS",
    "CANONICAL_CURVE_POOL_BY_KEY",
    "CANONICAL_CURVE_POOL_KEYS",
    "CAPTURE_MODES",
    "CAPTURE_MODE_LIVE_EL_PROBE",
    "CAPTURE_MODE_OFFLINE_SNAPSHOT",
    "CHAIN_ID",
    "CL_PROBE_SCHEMA",
    "CURVE_FEE_DENOMINATOR",
    "CURVE_METAREGISTRY_ADDRESS",
    "CURVE_RETH_WSTETH_STABLE_ADDRESS",
    "CURVE_VENUES_PROBE_SCHEMA",
    "CURVE_WETH_RETH_CRYPTO_ADDRESS",
    "CURVE_WETH_RETH_NG_ADDRESS",
    "CURVE_WSTETH_RETH_CRYPTO_ADDRESS",
    "DECISION_BASIS_HEAD_TO_HEAD",
    "DECISION_BASIS_PARTIAL_BASELINE",
    "DECISION_BASIS_SET",
    "DECISION_BASIS_STANDALONE",
    "DEFAULT_CURVE_DIRECT_ESTIMATED_GAS",
    "DEFAULT_CURVE_WSTETH_ESTIMATED_GAS",
    "DEFAULT_SIZE_LADDER_ETH",
    "DISCLAIMER",
    "EXECUTOR_EIP170_BYTECODE_MARGIN_BYTES",
    "GET_DY_ABI_INT128",
    "GET_DY_ABI_SET",
    "GET_DY_ABI_UINT256",
    "LIVE_EVIDENCE_STAGE_SEQUENCE_2RPC",
    "LIVE_EVIDENCE_STAGE_SEQUENCE_3RPC",
    "LIVE_THREE_RPC_EXPECTED_REQUESTS",
    "LIVE_TWO_RPC_EXPECTED_REQUESTS",
    "MAX_LADDER_LEN",
    "MAX_LADDER_SIZE_ETH",
    "MAX_LIVE_PROBE_REQUESTS",
    "MAX_SAFE_RESERVE_UTILIZATION_BPS",
    "MIN_ADAPTER_EVALUATION_SIZE_ETH",
    "MIN_ADAPTER_RETH_RESERVE_WEI",
    "MIN_LADDER_LEN",
    "MIN_LIVE_PROBE_REQUESTS",
    "MULTICALL3_ADDRESS",
    "PIPS_SCALE",
    "POOL_ROLE_SET",
    "POOL_TYPE_CRYPTOSWAP",
    "POOL_TYPE_SET",
    "POOL_TYPE_STABLESWAP",
    "POOL_TYPE_STABLESWAP_NG",
    "QUOTE_UNAVAILABLE_NO_STETH_RATE",
    "QUOTE_UNAVAILABLE_REASONS",
    "QUOTE_UNAVAILABLE_REVERTED",
    "QUOTE_UNAVAILABLE_ZERO_OUT",
    "RETH_ADDRESS",
    "ROLE_DIRECT_WETH_RETH",
    "ROLE_SECOND_LEG_WSTETH_RETH",
    "SEL_BALANCES",
    "SEL_COINS",
    "SEL_FEE",
    "SEL_GET_BLOCK_HASH",
    "SEL_GET_BLOCK_NUMBER",
    "SEL_GET_CHAIN_ID",
    "SEL_GET_DY_INT128",
    "SEL_GET_DY_UINT256",
    "SEL_GET_EXCHANGE_RATE",
    "SEL_STETH_PER_TOKEN",
    "VERDICT_EVALUATE_BOTH_CURVE",
    "VERDICT_EVALUATE_CURVE_DIRECT",
    "VERDICT_EVALUATE_CURVE_WSTETH_SECOND_LEG",
    "VERDICT_KEEP_EKUBO_UNIV4_ONLY",
    "WAD",
    "WETH_ADDRESS",
    "WSTETH_ADDRESS",
    "WSTETH_POOLS_SNAPSHOT_SCHEMA",
    "ZERO_ADDRESS",
    "ZERO_HASH32",
    "CurvePoolSpec",
    "ElMulticallDecodeError",
    "StrictJsonError",
    "build_curve_venues_batch1_calls",
    "build_curve_venues_batch2_calls",
    "build_curve_venues_single_batch_calls",
    "build_reth_curve_venues_probe_report",
    "compute_adapter_verdict",
    "compute_direct_baseline_ladder",
    "compute_probe_binding_sha256",
    "compute_wsteth_input_wei",
    "compute_wsteth_second_leg_baseline_ladder",
    "decode_curve_venues_batch1_result",
    "decode_curve_venues_batch2_result",
    "decode_curve_venues_single_batch_result",
    "encode_curve_balances_calldata",
    "encode_curve_coins_calldata",
    "encode_curve_get_dy_calldata",
    "encode_curve_venues_batch1_calldata",
    "encode_curve_venues_batch2_calldata",
    "encode_curve_venues_single_batch_calldata",
    "encode_get_block_hash_calldata",
    "render_reth_curve_venues_probe_markdown",
    "seal_reth_curve_venues_probe_report",
    "strict_json_loads",
    "validate_size_ladder_eth",
    "verify_reth_curve_venues_probe_report",
]
