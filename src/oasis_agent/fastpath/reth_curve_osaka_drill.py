"""Pure-integer Curve CryptoSwap (wstETH -> rETH) + rETH Burn Osaka Anvil Gas & Parity Engine.

Wave 65's 3-block out-of-sample rolling monitor (``oasis.reth-tri-deep-fluid-disjoint-monitor.v1``)
returned ``3/3`` (``100%``) ``monolithic_curve_only_without_fluid`` leading to
``prioritize_monolithic_curve_only_first``. Before writing a single line of Solidity for a Curve
second-leg adapter inside ``OasisAtomicRethBurnExecutor``'s ``2,429 B`` EIP-170 margin, this
module empirically calibrates two core assumptions from local loopback Osaka Anvil Ethereum
Mainnet fork observations (``schema = "oasis.reth-curve-osaka-gas-drill.v1"``):

1. **True EVM Gas Calibration**:
   Measures actual receipt ``gasUsed`` of:
   - ``Curve 0x2570f1bd5d2735314fc102eb12fc1afe9e6e7193.exchange(0, 1, dx, 0)``
     (``selector = keccak256("exchange(uint256,uint256,uint256,uint256)")[:4]``),
   - ``wstETH.approve(curve, dx)`` (tracked separately as one-time/warm setup gas), and
   - ``RocketTokenRETH.burn(evm_actual_reth_out_wei)`` after local-fork ETH collateral seeding
     via ``anvil_setBalance``.
   Combines measured EVM receipt gas with the explicitly labeled ``composed_estimate``
   ``ekubo_first_hop_overhead_gas`` (default ``135_000``) and compares against the conservative
   ``DEFAULT_CURVE_WSTETH_TX_BASE_GAS = 470_000`` assumption from ``reth_tri_deep_curve_eval.py``.

2. **Exact 0-Wei EVM Output & Burn Parity**:
   Compares actual ``rETH`` received from real EVM execution of ``Curve.exchange(0, 1, dx, 0)``
   against:
   - ``Curve.get_dy(0, 1, dx)`` on the exact same pinned fork block
     (``evm_vs_get_dy_drift_wei``, conservative ceiling ``evm_vs_get_dy_drift_bps``,
     ``within_1bps_parity``),
   - ``RocketTokenRETH.getEthValue(evm_actual_reth_out_wei)`` vs actual native ETH redeemed on
     burn (``burn_eth_parity_0wei``), and
   - When an ``oasis.reth-curve-venues-probe.v1`` report is provided: exact 0-wei same-block
     ``get_dy`` match (``probe_get_dy_match_0wei``) AND conservatism of the offline piecewise-linear
     ``CurveLadderOracle`` lower bound
     (``offline_lower_bound_reth_wei <= evm_actual_reth_out_wei``).

Hard safety invariants:
- Local loopback fork & offline observation ONLY: ZERO private keys, ZERO signing, ZERO mainnet
  broadcasts, ZERO paid RPC (``rpc_cost_usd_micros: 0``), ZERO ``.env`` reads, ZERO network
  imports in this core engine.
- 100% pure Python ``int`` arithmetic and verification (ZERO ``float``, ZERO ``assert``,
  ZERO true-division ``/``).
- Permanently locked non-authority flags everywhere:
  ``shadow_only: True``, ``observation_only: True``, ``local_fork_only: True``,
  ``rpc_cost_usd_micros: 0``, ``execution_eligible: False``, ``release_permitted: False``,
  ``promotion_evaluated: False``, ``counts_toward_direct_5bps_gate: False``.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from oasis_agent.fastpath.reth_curve_venues import (
    BPS_SCALE,
    CHAIN_ID,
    CURVE_VENUES_PROBE_SCHEMA,
    CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
    MAX_LADDER_LEN,
    MAX_LADDER_SIZE_ETH,
    MAX_SAFE_RESERVE_UTILIZATION_BPS,
    MIN_LADDER_LEN,
    RETH_ADDRESS,
    ROLE_SECOND_LEG_WSTETH_RETH,
    UINT64_MAX,
    UINT256_MAX,
    WAD,
    WSTETH_ADDRESS,
    ZERO_ADDRESS,
    ZERO_HASH32,
    compute_wsteth_input_wei,
    verify_reth_curve_venues_probe_report,
)
from oasis_agent.fastpath.reth_saturn_unlock_calendar import format_utc_timestamp
from oasis_agent.fastpath.reth_tri_deep_curve_eval import (
    CURVE_INTERPOLATION_MODE,
    DEFAULT_CURVE_WSTETH_TX_BASE_GAS,
    DEFAULT_TARGET_CURVE_POOL_KEY,
    CurveLadderKnot,
    CurveLadderOracle,
)
from oasis_agent.models.common import canonical_json, sha256_hex

DRILL_SCHEMA: Final[str] = "oasis.reth-curve-osaka-gas-drill.v1"
CURVE_OSAKA_DRILL_SCHEMA: Final[str] = DRILL_SCHEMA

DISCLAIMER: Final[str] = (
    "Local loopback Osaka Anvil Ethereum Mainnet-fork Curve CryptoSwap (wstETH -> rETH) and "
    "RocketTokenRETH.burn gas calibration and 0-wei EVM output parity drill only. Uses "
    "anvil_impersonateAccount and anvil_setBalance strictly on local 127.0.0.1 loopback forks "
    "(real_state_only: false, synthetic_fork_funding: true). Non-executable on mainnet: zero "
    "private keys, zero signing, zero broadcasts, zero paid RPC (rpc_cost_usd_micros: 0), and "
    "strictly excluded from the direct-pool 5 bps release gate."
)

# Canonical lowercase Ethereum Mainnet addresses & local-fork donor/caller defaults.
CURVE_POOL_KEY: Final[str] = DEFAULT_TARGET_CURVE_POOL_KEY
CURVE_COINS_WSTETH_INDEX: Final[int] = 0
CURVE_COINS_RETH_INDEX: Final[int] = 1

# Aave V3 aEthwstETH (>1M wstETH on Ethereum Mainnet) — strictly for local loopback Anvil
# anvil_impersonateAccount funding ONLY, NEVER mainnet.
DEFAULT_WSTETH_DONOR_ADDRESS: Final[str] = "0x0b925ed163218f6662a35e0f0371ac234f9e9371"
# Clean zero-code EOA caller impersonated strictly on local loopback Anvil so RocketTokenRETH.burn
# native ETH transfer succeeds without fallback/receive code overhead.
DEFAULT_DRILL_CALLER_ADDRESS: Final[str] = "0x1000000000000000000000000000000000000001"

# Dynamically computed 4-byte Solidity/Vyper selectors (zero hardcoded typos).
SEL_EXCHANGE_UINT256: Final[bytes] = keccak(b"exchange(uint256,uint256,uint256,uint256)")[:4]
SEL_GET_DY_UINT256: Final[bytes] = keccak(b"get_dy(uint256,uint256,uint256)")[:4]
SEL_APPROVE: Final[bytes] = keccak(b"approve(address,uint256)")[:4]
SEL_BALANCE_OF: Final[bytes] = keccak(b"balanceOf(address)")[:4]
SEL_TRANSFER: Final[bytes] = keccak(b"transfer(address,uint256)")[:4]
SEL_BURN: Final[bytes] = keccak(b"burn(uint256)")[:4]
SEL_GET_ETH_VALUE: Final[bytes] = keccak(b"getEthValue(uint256)")[:4]
SEL_STETH_PER_TOKEN: Final[bytes] = keccak(b"stEthPerToken()")[:4]
SEL_COINS: Final[bytes] = keccak(b"coins(uint256)")[:4]
SEL_BALANCES: Final[bytes] = keccak(b"balances(uint256)")[:4]
SEL_GET_EXCHANGE_RATE: Final[bytes] = keccak(b"getExchangeRate()")[:4]

CANONICAL_SELECTOR_HEX: Final[dict[str, str]] = {
    "exchange": "0x" + SEL_EXCHANGE_UINT256.hex(),
    "get_dy": "0x" + SEL_GET_DY_UINT256.hex(),
    "approve": "0x" + SEL_APPROVE.hex(),
    "balance_of": "0x" + SEL_BALANCE_OF.hex(),
    "transfer": "0x" + SEL_TRANSFER.hex(),
    "burn": "0x" + SEL_BURN.hex(),
    "get_eth_value": "0x" + SEL_GET_ETH_VALUE.hex(),
    "steth_per_token": "0x" + SEL_STETH_PER_TOKEN.hex(),
}

# Canonical drill sizing, gas calibration, and parity constants.
DEFAULT_DRILL_SIZES_ETH: Final[tuple[int, ...]] = (1, 5, 10, 24, 28, 56)
MIN_DRILL_SIZES_LEN: Final[int] = MIN_LADDER_LEN
MAX_DRILL_SIZES_LEN: Final[int] = MAX_LADDER_LEN
MAX_DRILL_SIZE_ETH: Final[int] = MAX_LADDER_SIZE_ETH

CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS: Final[int] = DEFAULT_CURVE_WSTETH_TX_BASE_GAS  # 470_000
DEFAULT_EKUBO_FIRST_HOP_OVERHEAD_GAS: Final[int] = 135_000
MIN_EKUBO_FIRST_HOP_OVERHEAD_GAS: Final[int] = 0
MAX_EKUBO_FIRST_HOP_OVERHEAD_GAS: Final[int] = 1_000_000
RECOMMENDED_GAS_BUFFER_STEP: Final[int] = 5_000
MIN_RECEIPT_GAS_USED: Final[int] = 21_000
MAX_RECEIPT_GAS_USED: Final[int] = 16_777_216  # Osaka EIP-7825 per-tx gas cap

REF_BASE_FEE_250M_GWEI_WEI: Final[int] = 250_000_000  # 0.25 Gwei
REF_BASE_FEE_1GWEI_WEI: Final[int] = 1_000_000_000  # 1.0 Gwei
PARITY_TOLERANCE_BPS: Final[int] = 1

# Capture modes, backends, hardforks, and gas-calibration verdicts.
CAPTURE_MODE_LIVE_OSAKA_FORK: Final[str] = "live_osaka_fork"
CAPTURE_MODE_OFFLINE_FIXTURE: Final[str] = "offline_fixture"
VALID_CAPTURE_MODES: Final[frozenset[str]] = frozenset(
    {CAPTURE_MODE_LIVE_OSAKA_FORK, CAPTURE_MODE_OFFLINE_FIXTURE}
)

ANVIL_BACKEND_LOCAL: Final[str] = "local"
ANVIL_BACKEND_DOCKER: Final[str] = "docker"
ANVIL_BACKEND_OFFLINE: Final[str] = "offline"
VALID_ANVIL_BACKENDS: Final[frozenset[str]] = frozenset(
    {ANVIL_BACKEND_LOCAL, ANVIL_BACKEND_DOCKER, ANVIL_BACKEND_OFFLINE}
)

DEFAULT_HARDFORK: Final[str] = "osaka"
SUPPORTED_HARDFORKS: Final[frozenset[str]] = frozenset({"osaka", "prague", "cancun"})

VERDICT_CONSERVATIVE_470K_HAS_HEADROOM: Final[str] = "conservative_470k_has_headroom"
VERDICT_CONSERVATIVE_470K_CALIBRATED_EXACT: Final[str] = "conservative_470k_calibrated_exact"
VERDICT_RAISE_GAS_ASSUMPTION_ABOVE_470K: Final[str] = "raise_gas_assumption_above_470k"
VALID_GAS_CALIBRATION_VERDICTS: Final[frozenset[str]] = frozenset(
    {
        VERDICT_CONSERVATIVE_470K_HAS_HEADROOM,
        VERDICT_CONSERVATIVE_470K_CALIBRATED_EXACT,
        VERDICT_RAISE_GAS_ASSUMPTION_ABOVE_470K,
    }
)

OVERHEAD_BASIS_COMPOSED_ESTIMATE: Final[str] = "composed_estimate"
GAS_CLASS_MEASURED_EVM: Final[str] = "measured_evm_receipt_gas_used"
GAS_CLASS_APPROVE_SETUP: Final[str] = (
    "measured_evm_receipt_gas_used_one_time_setup_excluded_from_tx_total"
)
CALIBRATED_TOTAL_FORMULA: Final[str] = (
    "ekubo_first_hop_overhead_gas + curve_exchange_gas_used + reth_burn_gas_used"
)
STANDALONE_INTRINSIC_GAS_NOTE: Final[str] = (
    "Measured Curve.exchange and RocketTokenRETH.burn receipts each include 21,000 standalone "
    "transaction intrinsic gas, making the composite total conservative by up to 42,000 gas "
    "relative to a single atomic contract transaction."
)

# Regex validators.
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_LOWER_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")
_LOOPBACK_RPC_RE: Final[re.Pattern[str]] = re.compile(
    r"^http://(127\.0\.0\.1|localhost):([1-9][0-9]{0,4})/?$"
)
_REDACTED_FORK_URL_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:https|http)://[A-Za-z0-9._:\[\]-]+(?:/<redacted>)?$"
)

# Exact fail-closed report schema keysets.
_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "provenance",
        "parameters",
        "protocol_state",
        "curve_venues_reference",
        "gas_model",
        "size_drills",
        "summary",
        "shadow_only",
        "observation_only",
        "local_fork_only",
        "rpc_cost_usd_micros",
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
        "anvil_backend",
        "hardfork",
        "chain_id",
        "fork_block_number",
        "fork_block_hash",
        "fork_parent_hash",
        "fork_block_timestamp",
        "fork_block_utc",
        "fork_base_fee_wei",
        "fork_url_redacted",
        "offline_fixture_file_sha256",
        "curve_pool_key",
        "curve_pool_address",
        "wsteth_address",
        "reth_address",
        "wsteth_donor_address",
        "drill_caller_address",
        "selectors",
        "synthetic_fork_funding",
        "real_state_only",
        "impersonation_loopback_only",
        "drill_binding_sha256",
    }
)

_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "sizes_eth",
        "conservative_curve_wsteth_tx_base_gas",
        "ekubo_first_hop_overhead_gas",
        "ekubo_first_hop_overhead_basis",
        "recommended_gas_buffer_step",
        "parity_tolerance_bps",
        "ref_base_fee_250m_gwei_wei",
        "ref_base_fee_1gwei_wei",
    }
)

_PROTOCOL_STATE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "coin0_address",
        "coin1_address",
        "coin_identity_verified",
        "curve_wsteth_reserve_wei",
        "curve_reth_reserve_wei",
        "steth_per_token_wad",
        "reth_exchange_rate_wad",
        "donor_wsteth_balance_wei",
    }
)

_CURVE_VENUES_REF_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "report_sha256",
        "file_sha256",
        "block_number",
        "block_hash",
        "same_block_as_fork",
        "block_drift_vs_fork",
        "pool_key",
        "pool_address",
        "probe_steth_per_token_wad",
        "steth_per_token_match_0wei",
        "curve_ladder_model",
    }
)

_GAS_MODEL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "conservative_assumption_gas",
        "ekubo_first_hop_overhead_gas",
        "ekubo_first_hop_overhead_classification",
        "curve_exchange_gas_classification",
        "reth_burn_gas_classification",
        "wsteth_approve_gas_classification",
        "calibrated_total_formula",
        "standalone_tx_intrinsic_gas_note",
    }
)

_SIZE_DRILL_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "size_eth",
        "size_eth_wei",
        "dx_wsteth_wei",
        "executed",
        "revert_reason",
        "get_dy_reth_wei",
        "evm_actual_reth_out_wei",
        "evm_vs_get_dy_drift_wei",
        "evm_vs_get_dy_drift_bps",
        "exact_0wei_parity",
        "within_1bps_parity",
        "wsteth_approve_gas_used",
        "curve_exchange_gas_used",
        "reth_burn_gas_used",
        "ekubo_first_hop_overhead_gas",
        "calibrated_curve_tx_total_gas",
        "gas_delta_vs_conservative_470k",
        "gas_savings_eth_wei_at_250m_gwei",
        "gas_savings_eth_wei_at_1gwei",
        "reth_get_eth_value_wei",
        "evm_eth_redeemed_wei",
        "burn_eth_vs_get_eth_value_drift_wei",
        "burn_eth_parity_0wei",
        "caller_reth_residual_wei",
        "probe_get_dy_reth_wei",
        "probe_get_dy_match_0wei",
        "offline_lower_bound_reth_wei",
        "offline_lower_bound_margin_wei",
        "offline_lower_bound_conservative",
    }
)

_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "total_size_count",
        "executed_size_count",
        "failed_size_count",
        "all_sizes_executed",
        "all_exact_0wei_parity",
        "all_within_1bps_parity",
        "all_burn_eth_parity_0wei",
        "max_evm_vs_get_dy_drift_bps",
        "max_abs_evm_vs_get_dy_drift_wei",
        "median_wsteth_approve_gas",
        "median_curve_exchange_gas",
        "min_curve_exchange_gas",
        "max_curve_exchange_gas",
        "median_reth_burn_gas",
        "min_reth_burn_gas",
        "max_reth_burn_gas",
        "median_calibrated_curve_tx_total_gas",
        "min_calibrated_curve_tx_total_gas",
        "max_calibrated_curve_tx_total_gas",
        "max_calibrated_gas_delta_vs_470k",
        "recommended_calibrated_curve_tx_base_gas",
        "recommended_gas_delta_vs_470k",
        "recommended_gas_savings_eth_wei_at_250m_gwei",
        "recommended_gas_savings_eth_wei_at_1gwei",
        "gas_calibration_verdict",
        "probe_get_dy_compared_count",
        "all_probe_get_dy_match_0wei",
        "offline_lower_bound_compared_count",
        "all_offline_lower_bound_conservative",
    }
)


# ---------------------------------------------------------------------------
# Strict pure-integer validation & formatting helpers
# ---------------------------------------------------------------------------


def _contains_float(obj: object) -> bool:
    if type(obj) is float:
        return True
    if isinstance(obj, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in obj.items())
    if isinstance(obj, list | tuple):
        return any(_contains_float(item) for item in obj)
    return False


def _strict_int(
    value: object,
    name: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low}, got {value}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}, got {value}")
    return value


def _strict_uint256(value: object, name: str, *, allow_zero: bool = True) -> int:
    low = 0 if allow_zero else 1
    return _strict_int(value, name, low=low, high=UINT256_MAX)


def _normalize_lower_address(value: object, name: str, *, allow_zero: bool = False) -> str:
    if type(value) is not str:
        raise ValueError(f"{name} must be a string address")
    lower = value.strip().lower()
    if _LOWER_ADDR_RE.fullmatch(lower) is None:
        raise ValueError(f"{name} must be a valid 20-byte 0x hex address, got {value!r}")
    if not allow_zero and lower == ZERO_ADDRESS:
        raise ValueError(f"{name} must not be the zero address")
    return lower


def _normalize_hash32(value: object, name: str, *, allow_zero: bool = False) -> str:
    if type(value) is not str:
        raise ValueError(f"{name} must be a 32-byte 0x hex hash string")
    lower = value.strip().lower()
    if _LOWER_HASH32_RE.fullmatch(lower) is None:
        raise ValueError(f"{name} must be a 32-byte 0x hex hash, got {value!r}")
    if not allow_zero and lower == ZERO_HASH32:
        raise ValueError(f"{name} must not be the zero hash")
    return lower


def _normalize_sha256_opt(value: object, name: str) -> str | None:
    if value is None:
        return None
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 64-char lowercase hex sha256 or None")
    return value


def _is_strict_int(value: object, *, low: int | None = None, high: int | None = None) -> bool:
    if type(value) is not int:
        return False
    if low is not None and value < low:
        return False
    return not (high is not None and value > high)


def _parse_dec_str(
    value: object,
    *,
    signed: bool = False,
    positive: bool = False,
) -> int | None:
    if type(value) is not str:
        return None
    pattern = _SIGNED_DEC_RE if signed else (_POS_DEC_RE if positive else _NONNEG_DEC_RE)
    if pattern.fullmatch(value) is None:
        return None
    return int(value, 10)


def _ceil_div(numerator: int, denominator: int) -> int:
    num = _strict_int(numerator, "numerator", low=0)
    den = _strict_int(denominator, "denominator", low=1)
    if num == 0:
        return 0
    return (num + den - 1) // den


def _lower_median(values: Sequence[int]) -> int:
    if not values:
        raise ValueError("cannot compute median of empty sequence")
    ordered = sorted(values)
    return ordered[(len(ordered) - 1) // 2]


def _format_fixed_decimal(value: int, scale_digits: int, *, signed: bool = False) -> str:
    """Format an exact integer scaled by ``10**scale_digits`` without using floats."""
    sign = ""
    mag = value
    if value < 0:
        sign = "-"
        mag = -value
    elif signed and value > 0:
        sign = "+"
    scale = 10**scale_digits
    whole, frac = divmod(mag, scale)
    return f"{sign}{whole}.{frac:0{scale_digits}d}"


def _format_wei_eth6(wei: int, *, signed: bool = False) -> str:
    """Format wei as ETH rounded toward zero to 6 decimal places (pure integer)."""
    sign = ""
    mag = wei
    if wei < 0:
        sign = "-"
        mag = -wei
    elif signed and wei > 0:
        sign = "+"
    micro_eth = mag // 10**12
    whole, frac = divmod(micro_eth, 10**6)
    return f"{sign}{whole}.{frac:06d}"


def validate_loopback_rpc_url(url: str) -> str:
    """Enforce that local Anvil RPC URL targets strictly loopback 127.0.0.1 or localhost."""
    if type(url) is not str:
        raise ValueError(f"loopback RPC URL must be str, got {type(url).__name__}")
    cleaned = url.strip()
    match = _LOOPBACK_RPC_RE.fullmatch(cleaned)
    if match is None:
        raise ValueError(
            "local Anvil RPC URL must be strictly loopback http://127.0.0.1:<port> "
            "or http://localhost:<port> (no credentials, query strings, or remote hosts)"
        )
    port = int(match.group(2), 10)
    if port < 1 or port > 65535:
        raise ValueError(f"loopback RPC port must be in 1..65535, got {port}")
    return f"http://{match.group(1)}:{port}"


def validate_drill_sizes_eth(sizes_eth: Sequence[int]) -> tuple[int, ...]:
    """Validate strictly increasing positive integer drill sizes in ETH."""
    if isinstance(sizes_eth, str | bytes) or not isinstance(sizes_eth, Sequence):
        raise ValueError("sizes_eth must be a sequence of integers")
    if len(sizes_eth) < MIN_DRILL_SIZES_LEN or len(sizes_eth) > MAX_DRILL_SIZES_LEN:
        raise ValueError(
            f"sizes_eth length must be in {MIN_DRILL_SIZES_LEN}..{MAX_DRILL_SIZES_LEN}, "
            f"got {len(sizes_eth)}"
        )
    out: list[int] = []
    prev = 0
    for idx, raw in enumerate(sizes_eth):
        val = _strict_int(raw, f"sizes_eth[{idx}]", low=1, high=MAX_DRILL_SIZE_ETH)
        if val <= prev:
            raise ValueError("sizes_eth must be strictly increasing with no duplicates")
        out.append(val)
        prev = val
    return tuple(out)


def parse_drill_sizes_eth_csv(raw: str) -> tuple[int, ...]:
    """Parse a comma-separated list of strictly increasing positive integer ETH sizes."""
    if type(raw) is not str or not raw.strip():
        raise ValueError("sizes_eth CSV must be a non-empty string")
    parts = [part.strip() for part in raw.split(",")]
    parsed: list[int] = []
    for part in parts:
        if not part or not part.isdigit() or not part.isascii():
            raise ValueError(f"invalid positive integer ETH size: {part!r}")
        parsed.append(int(part, 10))
    return validate_drill_sizes_eth(parsed)


def compute_curve_size_dx_wsteth_wei(size_eth: int, steth_per_token_wad: int) -> int:
    """Compute exact wstETH input wei matching ``reth_curve_venues.compute_wsteth_input_wei``."""
    return compute_wsteth_input_wei(size_eth, steth_per_token_wad)


def compute_parity_drift_bps(abs_diff_wei: int, reference_wei: int) -> int:
    """Conservative integer ceiling parity drift in bps: ``ceil(abs_diff * 10_000 / ref)``."""
    diff = _strict_int(abs_diff_wei, "abs_diff_wei", low=0)
    ref = _strict_int(reference_wei, "reference_wei", low=1)
    return _ceil_div(diff * BPS_SCALE, ref)


def compute_recommended_curve_tx_base_gas(
    max_calibrated_gas: int,
    *,
    step: int = RECOMMENDED_GAS_BUFFER_STEP,
) -> int:
    """Round ``max_calibrated_gas`` up to the nearest ``step`` gas safety buffer."""
    val = _strict_int(max_calibrated_gas, "max_calibrated_gas", low=1)
    step_int = _strict_int(step, "step", low=1)
    return _ceil_div(val, step_int) * step_int


def classify_gas_calibration_verdict(
    recommended_calibrated_gas: int,
    *,
    conservative_baseline_gas: int = CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS,
) -> str:
    """Classify calibrated gas budget against the conservative 470,000 gas baseline."""
    rec = _strict_int(recommended_calibrated_gas, "recommended_calibrated_gas", low=1)
    base = _strict_int(conservative_baseline_gas, "conservative_baseline_gas", low=1)
    if rec < base:
        return VERDICT_CONSERVATIVE_470K_HAS_HEADROOM
    if rec == base:
        return VERDICT_CONSERVATIVE_470K_CALIBRATED_EXACT
    return VERDICT_RAISE_GAS_ASSUMPTION_ABOVE_470K


# ---------------------------------------------------------------------------
# Dynamic ABI calldata codecs & return decoders
# ---------------------------------------------------------------------------


def encode_curve_exchange_calldata(i: int, j: int, dx: int, min_dy: int) -> bytes:
    """Encode ``Curve.exchange(uint256 i, uint256 j, uint256 dx, uint256 min_dy)``."""
    idx_i = _strict_int(i, "i", low=0, high=1)
    idx_j = _strict_int(j, "j", low=0, high=1)
    if idx_i == idx_j:
        raise ValueError("Curve exchange coin indices i and j must differ")
    dx_int = _strict_uint256(dx, "dx", allow_zero=False)
    min_dy_int = _strict_uint256(min_dy, "min_dy", allow_zero=True)
    return SEL_EXCHANGE_UINT256 + abi_encode(
        ["uint256", "uint256", "uint256", "uint256"],
        [idx_i, idx_j, dx_int, min_dy_int],
    )


def encode_curve_get_dy_calldata(i: int, j: int, dx: int) -> bytes:
    """Encode ``Curve.get_dy(uint256 i, uint256 j, uint256 dx)``."""
    idx_i = _strict_int(i, "i", low=0, high=1)
    idx_j = _strict_int(j, "j", low=0, high=1)
    if idx_i == idx_j:
        raise ValueError("Curve get_dy coin indices i and j must differ")
    dx_int = _strict_uint256(dx, "dx", allow_zero=False)
    return SEL_GET_DY_UINT256 + abi_encode(
        ["uint256", "uint256", "uint256"], [idx_i, idx_j, dx_int]
    )


def encode_curve_coins_calldata(index: int) -> bytes:
    """Encode ``Curve.coins(uint256)``."""
    idx = _strict_int(index, "index", low=0, high=1)
    return SEL_COINS + abi_encode(["uint256"], [idx])


def encode_curve_balances_calldata(index: int) -> bytes:
    """Encode ``Curve.balances(uint256)``."""
    idx = _strict_int(index, "index", low=0, high=1)
    return SEL_BALANCES + abi_encode(["uint256"], [idx])


def encode_erc20_approve_calldata(spender: str, amount: int) -> bytes:
    """Encode ``ERC20.approve(address spender, uint256 amount)``."""
    spender_norm = _normalize_lower_address(spender, "spender")
    amt = _strict_uint256(amount, "amount", allow_zero=True)
    return SEL_APPROVE + abi_encode(["address", "uint256"], [spender_norm, amt])


def encode_erc20_balance_of_calldata(account: str) -> bytes:
    """Encode ``ERC20.balanceOf(address account)``."""
    acct_norm = _normalize_lower_address(account, "account", allow_zero=True)
    return SEL_BALANCE_OF + abi_encode(["address"], [acct_norm])


def encode_erc20_transfer_calldata(recipient: str, amount: int) -> bytes:
    """Encode ``ERC20.transfer(address to, uint256 amount)``."""
    to_norm = _normalize_lower_address(recipient, "recipient")
    amt = _strict_uint256(amount, "amount", allow_zero=False)
    return SEL_TRANSFER + abi_encode(["address", "uint256"], [to_norm, amt])


def encode_reth_burn_calldata(reth_amount: int) -> bytes:
    """Encode ``RocketTokenRETH.burn(uint256 _rethAmount)``."""
    amt = _strict_uint256(reth_amount, "reth_amount", allow_zero=False)
    return SEL_BURN + abi_encode(["uint256"], [amt])


def encode_reth_get_eth_value_calldata(reth_amount: int) -> bytes:
    """Encode ``RocketTokenRETH.getEthValue(uint256 _rethAmount)``."""
    amt = _strict_uint256(reth_amount, "reth_amount", allow_zero=False)
    return SEL_GET_ETH_VALUE + abi_encode(["uint256"], [amt])


def encode_steth_per_token_calldata() -> bytes:
    """Encode ``wstETH.stEthPerToken()``."""
    return SEL_STETH_PER_TOKEN


def encode_reth_get_exchange_rate_calldata() -> bytes:
    """Encode ``RocketTokenRETH.getExchangeRate()``."""
    return SEL_GET_EXCHANGE_RATE


def decode_uint256_return(raw_bytes: bytes, label: str) -> int:
    """Decode a strict 32-byte ABI-encoded ``uint256`` return word."""
    if len(raw_bytes) != 32:
        raise ValueError(f"{label} must return exactly 32 bytes, got {len(raw_bytes)}")
    return int.from_bytes(raw_bytes, "big")


def decode_address_return(raw_bytes: bytes, label: str) -> str:
    """Decode a strict 32-byte ABI-encoded ``address`` return word (with zero high-12 bytes)."""
    if len(raw_bytes) != 32:
        raise ValueError(f"{label} must return exactly 32 bytes, got {len(raw_bytes)}")
    if any(b != 0 for b in raw_bytes[:12]):
        raise ValueError(f"{label} has non-zero upper 12 padding bytes for address")
    return "0x" + raw_bytes[12:].hex()


# ---------------------------------------------------------------------------
# Typed observation & Curve venues reference structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CurveSizeDrillObservation:
    """Raw EVM execution observation for one ETH ladder size on the pinned fork block."""

    size_eth: int
    dx_wsteth_wei: int
    executed: bool
    get_dy_reth_wei: int | None = None
    evm_actual_reth_out_wei: int | None = None
    wsteth_approve_gas_used: int | None = None
    curve_exchange_gas_used: int | None = None
    reth_burn_gas_used: int | None = None
    reth_get_eth_value_wei: int | None = None
    evm_eth_redeemed_wei: int | None = None
    caller_reth_residual_wei: int | None = None
    revert_reason: str | None = None


@dataclass(frozen=True, slots=True)
class CurveVenuesReference:
    """Verified ``oasis.reth-curve-venues-probe.v1`` reference & piecewise-linear lower bound."""

    report_sha256: str
    file_sha256: str | None
    block_number: int
    block_hash: str
    pool_key: str
    pool_address: str
    probe_steth_per_token_wad: int | None
    oracle: CurveLadderOracle
    probe_quotes_by_size: Mapping[int, tuple[int, int]]  # size_eth -> (input_wsteth_wei, reth_out)


def extract_curve_venues_reference(
    curve_venues_report: Mapping[str, Any],
    *,
    file_sha256: str | None = None,
    target_pool_key: str = CURVE_POOL_KEY,
) -> CurveVenuesReference:
    """Fail-closed verify ``oasis.reth-curve-venues-probe.v1`` & build ``CurveLadderOracle``."""
    if not isinstance(curve_venues_report, Mapping):
        raise ValueError("curve_venues_report must be a JSON object mapping")
    if not verify_reth_curve_venues_probe_report(curve_venues_report):
        raise ValueError("curve_venues_report failed verify_reth_curve_venues_probe_report")

    norm_file_sha = _normalize_sha256_opt(file_sha256, "curve_venues_file_sha256")
    prov = curve_venues_report["provenance"]
    params = curve_venues_report["parameters"]
    rates = curve_venues_report["protocol_rates"]

    target_pool: Mapping[str, Any] | None = None
    for pool in curve_venues_report["pools"]:
        if pool["pool_key"] == target_pool_key:
            target_pool = pool
            break
    if target_pool is None:
        raise ValueError(f"curve_venues_report missing pool_key {target_pool_key!r}")
    if target_pool["leg_role"] != ROLE_SECOND_LEG_WSTETH_RETH:
        raise ValueError(
            f"target Curve pool {target_pool_key!r} must have leg_role "
            f"{ROLE_SECOND_LEG_WSTETH_RETH!r}"
        )
    if target_pool["address"] != CURVE_WSTETH_RETH_CRYPTO_ADDRESS:
        raise ValueError(
            f"target Curve pool {target_pool_key!r} address mismatch: {target_pool['address']!r}"
        )

    reth_reserve_wei = int(target_pool["reth_reserve_wei"], 10)
    max_util_bps = min(
        int(params["max_safe_reserve_utilization_bps"]),
        MAX_SAFE_RESERVE_UTILIZATION_BPS,
    )
    max_safe_reth_by_reserve = (reth_reserve_wei * max_util_bps) // BPS_SCALE
    raw_max_safe_size = target_pool["max_safe_size_eth"]
    pool_max_safe_size_eth: int | None = (
        None if raw_max_safe_size is None else int(raw_max_safe_size)
    )

    safe_knots: list[CurveLadderKnot] = []
    probe_quotes_by_size: dict[int, tuple[int, int]] = {}
    for row in target_pool["quotes"]:
        size_eth = int(row["size_eth"])
        if row["quotable"] is True:
            raw_in = row["input_amount_wei"]
            raw_out = row["reth_out_wei"]
            if raw_in is not None and raw_out is not None:
                w_in = int(raw_in, 10)
                r_out = int(raw_out, 10)
                if w_in > 0 and r_out > 0:
                    probe_quotes_by_size[size_eth] = (w_in, r_out)
                    if (
                        pool_max_safe_size_eth is not None
                        and reth_reserve_wei > 0
                        and size_eth <= pool_max_safe_size_eth
                        and row["reserve_exhausted_gt_90pct"] is False
                    ):
                        util_bps = (r_out * BPS_SCALE) // reth_reserve_wei
                        if r_out <= max_safe_reth_by_reserve and util_bps <= max_util_bps:
                            safe_knots.append(
                                CurveLadderKnot(
                                    size_eth=size_eth,
                                    wsteth_in_wei=w_in,
                                    reth_out_wei=r_out,
                                    reserve_utilization_bps=util_bps,
                                )
                            )

    oracle = CurveLadderOracle(
        pool_key=str(target_pool["pool_key"]),
        pool_address=str(target_pool["address"]),
        pool_type=str(target_pool["pool_type"]),
        get_dy_abi=str(target_pool["get_dy_abi"]),
        reth_reserve_wei=reth_reserve_wei,
        max_safe_reserve_utilization_bps=max_util_bps,
        max_safe_size_eth=pool_max_safe_size_eth,
        safe_knots=safe_knots,
    )
    probe_rate_raw = rates["steth_per_token_wad"]
    probe_rate_wad = None if probe_rate_raw is None else int(probe_rate_raw, 10)
    return CurveVenuesReference(
        report_sha256=str(curve_venues_report["report_sha256"]),
        file_sha256=norm_file_sha,
        block_number=int(prov["block_number"]),
        block_hash=str(prov["block_hash"]),
        pool_key=str(target_pool["pool_key"]),
        pool_address=str(target_pool["address"]),
        probe_steth_per_token_wad=probe_rate_wad,
        oracle=oracle,
        probe_quotes_by_size=probe_quotes_by_size,
    )


def compute_drill_binding_sha256(
    *,
    chain_id: int,
    fork_block_number: int,
    fork_block_hash: str,
    curve_pool_address: str,
    wsteth_address: str,
    reth_address: str,
    wsteth_donor_address: str,
    sizes_eth: Sequence[int],
    ekubo_first_hop_overhead_gas: int,
    curve_venues_report_sha256: str | None,
) -> str:
    """Compute canonical provenance binding digest across fork block, pool, sizes, and reference."""
    payload = {
        "chain_id": chain_id,
        "fork_block_number": fork_block_number,
        "fork_block_hash": fork_block_hash,
        "curve_pool_address": curve_pool_address,
        "wsteth_address": wsteth_address,
        "reth_address": reth_address,
        "wsteth_donor_address": wsteth_donor_address,
        "sizes_eth": list(sizes_eth),
        "ekubo_first_hop_overhead_gas": ekubo_first_hop_overhead_gas,
        "curve_venues_report_sha256": curve_venues_report_sha256,
    }
    return sha256_hex(canonical_json(payload))


# ---------------------------------------------------------------------------
# Core pure-integer report builder
# ---------------------------------------------------------------------------


def _build_size_drill_row(
    obs: CurveSizeDrillObservation,
    *,
    steth_per_token_wad: int,
    ekubo_first_hop_overhead_gas: int,
    curve_ref: CurveVenuesReference | None,
    same_block_as_curve_venues: bool,
) -> dict[str, Any]:
    size_eth = _strict_int(obs.size_eth, "obs.size_eth", low=1, high=MAX_DRILL_SIZE_ETH)
    expected_dx = compute_curve_size_dx_wsteth_wei(size_eth, steth_per_token_wad)
    actual_dx = _strict_uint256(obs.dx_wsteth_wei, "obs.dx_wsteth_wei", allow_zero=False)
    if actual_dx != expected_dx:
        raise ValueError(
            f"dx_wsteth_wei mismatch for size {size_eth} ETH: got {actual_dx}, "
            f"expected {expected_dx}"
        )

    probe_quote = None if curve_ref is None else curve_ref.probe_quotes_by_size.get(size_eth)
    probe_get_dy_reth_wei_int = None if probe_quote is None else probe_quote[1]
    probe_input_wsteth_wei_int = None if probe_quote is None else probe_quote[0]
    offline_lower_bound_int = (
        None if curve_ref is None else curve_ref.oracle.quote_exact_in(expected_dx)
    )

    if type(obs.executed) is not bool:
        raise ValueError("obs.executed must be bool")

    if not obs.executed:
        reason = obs.revert_reason
        if type(reason) is not str or not reason.strip():
            raise ValueError(f"failed size {size_eth} ETH must provide a non-empty revert_reason")
        cleaned_reason = reason.strip()
        get_dy_opt = (
            None
            if obs.get_dy_reth_wei is None
            else _strict_uint256(obs.get_dy_reth_wei, "obs.get_dy_reth_wei", allow_zero=False)
        )
        approve_gas_opt = (
            None
            if obs.wsteth_approve_gas_used is None
            else _strict_int(
                obs.wsteth_approve_gas_used,
                "obs.wsteth_approve_gas_used",
                low=MIN_RECEIPT_GAS_USED,
                high=MAX_RECEIPT_GAS_USED,
            )
        )
        return {
            "size_eth": size_eth,
            "size_eth_wei": str(size_eth * WAD),
            "dx_wsteth_wei": str(expected_dx),
            "executed": False,
            "revert_reason": cleaned_reason,
            "get_dy_reth_wei": None if get_dy_opt is None else str(get_dy_opt),
            "evm_actual_reth_out_wei": None,
            "evm_vs_get_dy_drift_wei": None,
            "evm_vs_get_dy_drift_bps": None,
            "exact_0wei_parity": None,
            "within_1bps_parity": None,
            "wsteth_approve_gas_used": approve_gas_opt,
            "curve_exchange_gas_used": None,
            "reth_burn_gas_used": None,
            "ekubo_first_hop_overhead_gas": ekubo_first_hop_overhead_gas,
            "calibrated_curve_tx_total_gas": None,
            "gas_delta_vs_conservative_470k": None,
            "gas_savings_eth_wei_at_250m_gwei": None,
            "gas_savings_eth_wei_at_1gwei": None,
            "reth_get_eth_value_wei": None,
            "evm_eth_redeemed_wei": None,
            "burn_eth_vs_get_eth_value_drift_wei": None,
            "burn_eth_parity_0wei": None,
            "caller_reth_residual_wei": None,
            "probe_get_dy_reth_wei": (
                None if probe_get_dy_reth_wei_int is None else str(probe_get_dy_reth_wei_int)
            ),
            "probe_get_dy_match_0wei": None,
            "offline_lower_bound_reth_wei": (
                None if offline_lower_bound_int is None else str(offline_lower_bound_int)
            ),
            "offline_lower_bound_margin_wei": None,
            "offline_lower_bound_conservative": None,
        }

    if obs.revert_reason is not None:
        raise ValueError(f"executed size {size_eth} ETH must have revert_reason=None")

    get_dy = _strict_uint256(obs.get_dy_reth_wei, "obs.get_dy_reth_wei", allow_zero=False)
    evm_out = _strict_uint256(
        obs.evm_actual_reth_out_wei, "obs.evm_actual_reth_out_wei", allow_zero=False
    )
    approve_gas = _strict_int(
        obs.wsteth_approve_gas_used,
        "obs.wsteth_approve_gas_used",
        low=MIN_RECEIPT_GAS_USED,
        high=MAX_RECEIPT_GAS_USED,
    )
    exchange_gas = _strict_int(
        obs.curve_exchange_gas_used,
        "obs.curve_exchange_gas_used",
        low=MIN_RECEIPT_GAS_USED,
        high=MAX_RECEIPT_GAS_USED,
    )
    burn_gas = _strict_int(
        obs.reth_burn_gas_used,
        "obs.reth_burn_gas_used",
        low=MIN_RECEIPT_GAS_USED,
        high=MAX_RECEIPT_GAS_USED,
    )
    eth_value = _strict_uint256(
        obs.reth_get_eth_value_wei, "obs.reth_get_eth_value_wei", allow_zero=False
    )
    eth_redeemed = _strict_uint256(
        obs.evm_eth_redeemed_wei, "obs.evm_eth_redeemed_wei", allow_zero=False
    )
    reth_residual = _strict_uint256(
        obs.caller_reth_residual_wei, "obs.caller_reth_residual_wei", allow_zero=True
    )

    drift_wei = evm_out - get_dy
    drift_bps = compute_parity_drift_bps(abs(drift_wei), get_dy)
    exact_0wei = drift_wei == 0
    within_1bps = drift_bps <= PARITY_TOLERANCE_BPS

    calibrated_total_gas = ekubo_first_hop_overhead_gas + exchange_gas + burn_gas
    gas_delta_vs_470k = calibrated_total_gas - CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS
    gas_saved = CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS - calibrated_total_gas
    savings_250m_wei = gas_saved * REF_BASE_FEE_250M_GWEI_WEI
    savings_1gwei_wei = gas_saved * REF_BASE_FEE_1GWEI_WEI

    burn_drift_wei = eth_redeemed - eth_value
    burn_parity_0wei = burn_drift_wei == 0

    probe_match_0wei: bool | None = None
    if (
        same_block_as_curve_venues
        and probe_get_dy_reth_wei_int is not None
        and probe_input_wsteth_wei_int is not None
    ):
        probe_match_0wei = (
            probe_input_wsteth_wei_int == expected_dx
            and get_dy == probe_get_dy_reth_wei_int
            and evm_out == probe_get_dy_reth_wei_int
        )

    lower_bound_margin_wei: int | None = None
    lower_bound_conservative: bool | None = None
    if offline_lower_bound_int is not None:
        lower_bound_margin_wei = evm_out - offline_lower_bound_int
        lower_bound_conservative = offline_lower_bound_int <= evm_out

    return {
        "size_eth": size_eth,
        "size_eth_wei": str(size_eth * WAD),
        "dx_wsteth_wei": str(expected_dx),
        "executed": True,
        "revert_reason": None,
        "get_dy_reth_wei": str(get_dy),
        "evm_actual_reth_out_wei": str(evm_out),
        "evm_vs_get_dy_drift_wei": str(drift_wei),
        "evm_vs_get_dy_drift_bps": drift_bps,
        "exact_0wei_parity": exact_0wei,
        "within_1bps_parity": within_1bps,
        "wsteth_approve_gas_used": approve_gas,
        "curve_exchange_gas_used": exchange_gas,
        "reth_burn_gas_used": burn_gas,
        "ekubo_first_hop_overhead_gas": ekubo_first_hop_overhead_gas,
        "calibrated_curve_tx_total_gas": calibrated_total_gas,
        "gas_delta_vs_conservative_470k": gas_delta_vs_470k,
        "gas_savings_eth_wei_at_250m_gwei": str(savings_250m_wei),
        "gas_savings_eth_wei_at_1gwei": str(savings_1gwei_wei),
        "reth_get_eth_value_wei": str(eth_value),
        "evm_eth_redeemed_wei": str(eth_redeemed),
        "burn_eth_vs_get_eth_value_drift_wei": str(burn_drift_wei),
        "burn_eth_parity_0wei": burn_parity_0wei,
        "caller_reth_residual_wei": str(reth_residual),
        "probe_get_dy_reth_wei": (
            None if probe_get_dy_reth_wei_int is None else str(probe_get_dy_reth_wei_int)
        ),
        "probe_get_dy_match_0wei": probe_match_0wei,
        "offline_lower_bound_reth_wei": (
            None if offline_lower_bound_int is None else str(offline_lower_bound_int)
        ),
        "offline_lower_bound_margin_wei": (
            None if lower_bound_margin_wei is None else str(lower_bound_margin_wei)
        ),
        "offline_lower_bound_conservative": lower_bound_conservative,
    }


def _compute_summary(size_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    total_count = len(size_rows)
    executed_rows = [row for row in size_rows if row["executed"] is True]
    executed_count = len(executed_rows)
    failed_count = total_count - executed_count
    if executed_count == 0:
        raise ValueError("at least one drill size must execute cleanly to calibrate gas and parity")

    approve_gases = [int(row["wsteth_approve_gas_used"]) for row in executed_rows]
    exchange_gases = [int(row["curve_exchange_gas_used"]) for row in executed_rows]
    burn_gases = [int(row["reth_burn_gas_used"]) for row in executed_rows]
    calibrated_gases = [int(row["calibrated_curve_tx_total_gas"]) for row in executed_rows]
    drift_bps_list = [int(row["evm_vs_get_dy_drift_bps"]) for row in executed_rows]
    abs_drift_wei_list = [abs(int(row["evm_vs_get_dy_drift_wei"], 10)) for row in executed_rows]

    max_calibrated = max(calibrated_gases)
    recommended_gas = compute_recommended_curve_tx_base_gas(
        max_calibrated, step=RECOMMENDED_GAS_BUFFER_STEP
    )
    verdict = classify_gas_calibration_verdict(
        recommended_gas, conservative_baseline_gas=CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS
    )
    rec_delta = recommended_gas - CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS
    rec_saved = CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS - recommended_gas

    probe_matches = [
        bool(row["probe_get_dy_match_0wei"])
        for row in executed_rows
        if row["probe_get_dy_match_0wei"] is not None
    ]
    lower_bounds = [
        bool(row["offline_lower_bound_conservative"])
        for row in executed_rows
        if row["offline_lower_bound_conservative"] is not None
    ]

    return {
        "total_size_count": total_count,
        "executed_size_count": executed_count,
        "failed_size_count": failed_count,
        "all_sizes_executed": executed_count == total_count,
        "all_exact_0wei_parity": all(row["exact_0wei_parity"] is True for row in executed_rows),
        "all_within_1bps_parity": all(row["within_1bps_parity"] is True for row in executed_rows),
        "all_burn_eth_parity_0wei": all(
            row["burn_eth_parity_0wei"] is True and row["caller_reth_residual_wei"] == "0"
            for row in executed_rows
        ),
        "max_evm_vs_get_dy_drift_bps": max(drift_bps_list),
        "max_abs_evm_vs_get_dy_drift_wei": str(max(abs_drift_wei_list)),
        "median_wsteth_approve_gas": _lower_median(approve_gases),
        "median_curve_exchange_gas": _lower_median(exchange_gases),
        "min_curve_exchange_gas": min(exchange_gases),
        "max_curve_exchange_gas": max(exchange_gases),
        "median_reth_burn_gas": _lower_median(burn_gases),
        "min_reth_burn_gas": min(burn_gases),
        "max_reth_burn_gas": max(burn_gases),
        "median_calibrated_curve_tx_total_gas": _lower_median(calibrated_gases),
        "min_calibrated_curve_tx_total_gas": min(calibrated_gases),
        "max_calibrated_curve_tx_total_gas": max_calibrated,
        "max_calibrated_gas_delta_vs_470k": max_calibrated - CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS,
        "recommended_calibrated_curve_tx_base_gas": recommended_gas,
        "recommended_gas_delta_vs_470k": rec_delta,
        "recommended_gas_savings_eth_wei_at_250m_gwei": str(rec_saved * REF_BASE_FEE_250M_GWEI_WEI),
        "recommended_gas_savings_eth_wei_at_1gwei": str(rec_saved * REF_BASE_FEE_1GWEI_WEI),
        "gas_calibration_verdict": verdict,
        "probe_get_dy_compared_count": len(probe_matches),
        "all_probe_get_dy_match_0wei": None if not probe_matches else all(probe_matches),
        "offline_lower_bound_compared_count": len(lower_bounds),
        "all_offline_lower_bound_conservative": None if not lower_bounds else all(lower_bounds),
    }


def build_reth_curve_osaka_drill_report(
    *,
    capture_mode: str,
    anvil_backend: str,
    hardfork: str,
    chain_id: int,
    fork_block_number: int,
    fork_block_hash: str,
    fork_parent_hash: str,
    fork_block_timestamp: int,
    fork_base_fee_wei: int,
    coin0_address: str,
    coin1_address: str,
    curve_wsteth_reserve_wei: int,
    curve_reth_reserve_wei: int,
    steth_per_token_wad: int,
    reth_exchange_rate_wad: int,
    donor_wsteth_balance_wei: int,
    observations: Sequence[CurveSizeDrillObservation],
    wsteth_donor_address: str = DEFAULT_WSTETH_DONOR_ADDRESS,
    drill_caller_address: str = DEFAULT_DRILL_CALLER_ADDRESS,
    ekubo_first_hop_overhead_gas: int = DEFAULT_EKUBO_FIRST_HOP_OVERHEAD_GAS,
    fork_url_redacted: str | None = None,
    offline_fixture_file_sha256: str | None = None,
    curve_venues_report: Mapping[str, Any] | None = None,
    curve_venues_file_sha256: str | None = None,
) -> dict[str, Any]:
    """Build and canonically seal an ``oasis.reth-curve-osaka-gas-drill.v1`` report."""
    if capture_mode not in VALID_CAPTURE_MODES:
        raise ValueError(f"unsupported capture_mode: {capture_mode!r}")
    if anvil_backend not in VALID_ANVIL_BACKENDS:
        raise ValueError(f"unsupported anvil_backend: {anvil_backend!r}")
    if capture_mode == CAPTURE_MODE_OFFLINE_FIXTURE:
        if anvil_backend != ANVIL_BACKEND_OFFLINE:
            raise ValueError("offline_fixture capture_mode requires anvil_backend='offline'")
        if fork_url_redacted is not None:
            raise ValueError("offline_fixture capture_mode requires fork_url_redacted=None")
    else:
        if anvil_backend == ANVIL_BACKEND_OFFLINE:
            raise ValueError("live_osaka_fork capture_mode requires anvil_backend in local|docker")
        if (
            type(fork_url_redacted) is not str
            or _REDACTED_FORK_URL_RE.fullmatch(fork_url_redacted) is None
        ):
            raise ValueError(
                f"live_osaka_fork requires valid redacted fork_url, got {fork_url_redacted!r}"
            )
        if offline_fixture_file_sha256 is not None:
            raise ValueError(
                "live_osaka_fork capture_mode requires offline_fixture_file_sha256=None"
            )

    if hardfork not in SUPPORTED_HARDFORKS:
        raise ValueError(f"unsupported hardfork: {hardfork!r}")
    chain_id_int = _strict_int(chain_id, "chain_id", low=CHAIN_ID, high=CHAIN_ID)
    block_num = _strict_int(fork_block_number, "fork_block_number", low=1, high=UINT64_MAX)
    block_hash_norm = _normalize_hash32(fork_block_hash, "fork_block_hash", allow_zero=False)
    parent_hash_norm = _normalize_hash32(fork_parent_hash, "fork_parent_hash", allow_zero=True)
    block_ts = _strict_int(fork_block_timestamp, "fork_block_timestamp", low=0, high=UINT64_MAX)
    base_fee = _strict_uint256(fork_base_fee_wei, "fork_base_fee_wei", allow_zero=True)

    coin0_norm = _normalize_lower_address(coin0_address, "coin0_address")
    coin1_norm = _normalize_lower_address(coin1_address, "coin1_address")
    if coin0_norm != WSTETH_ADDRESS or coin1_norm != RETH_ADDRESS:
        raise ValueError(
            f"Curve pool {CURVE_WSTETH_RETH_CRYPTO_ADDRESS} coin identity mismatch: "
            f"got ({coin0_norm}, {coin1_norm}), expected ({WSTETH_ADDRESS}, {RETH_ADDRESS})"
        )

    wsteth_res = _strict_uint256(
        curve_wsteth_reserve_wei, "curve_wsteth_reserve_wei", allow_zero=True
    )
    reth_res = _strict_uint256(curve_reth_reserve_wei, "curve_reth_reserve_wei", allow_zero=True)
    steth_rate = _strict_uint256(steth_per_token_wad, "steth_per_token_wad", allow_zero=False)
    reth_rate = _strict_uint256(reth_exchange_rate_wad, "reth_exchange_rate_wad", allow_zero=False)
    donor_bal = _strict_uint256(
        donor_wsteth_balance_wei, "donor_wsteth_balance_wei", allow_zero=False
    )

    donor_norm = _normalize_lower_address(wsteth_donor_address, "wsteth_donor_address")
    caller_norm = _normalize_lower_address(drill_caller_address, "drill_caller_address")
    if donor_norm == caller_norm:
        raise ValueError("wsteth_donor_address and drill_caller_address must differ")

    overhead_gas = _strict_int(
        ekubo_first_hop_overhead_gas,
        "ekubo_first_hop_overhead_gas",
        low=MIN_EKUBO_FIRST_HOP_OVERHEAD_GAS,
        high=MAX_EKUBO_FIRST_HOP_OVERHEAD_GAS,
    )
    fixture_sha = _normalize_sha256_opt(offline_fixture_file_sha256, "offline_fixture_file_sha256")

    if not observations:
        raise ValueError("observations must be non-empty")
    sizes_eth = validate_drill_sizes_eth([obs.size_eth for obs in observations])

    curve_ref: CurveVenuesReference | None = None
    curve_ref_dict: dict[str, Any] | None = None
    same_block_as_curve_venues = False
    if curve_venues_report is not None:
        curve_ref = extract_curve_venues_reference(
            curve_venues_report,
            file_sha256=curve_venues_file_sha256,
            target_pool_key=CURVE_POOL_KEY,
        )
        same_block_as_curve_venues = (
            block_num == curve_ref.block_number and block_hash_norm == curve_ref.block_hash
        )
        rate_match: bool | None = (
            None
            if curve_ref.probe_steth_per_token_wad is None
            else (steth_rate == curve_ref.probe_steth_per_token_wad)
        )
        curve_ref_dict = {
            "schema": CURVE_VENUES_PROBE_SCHEMA,
            "report_sha256": curve_ref.report_sha256,
            "file_sha256": curve_ref.file_sha256,
            "block_number": curve_ref.block_number,
            "block_hash": curve_ref.block_hash,
            "same_block_as_fork": same_block_as_curve_venues,
            "block_drift_vs_fork": block_num - curve_ref.block_number,
            "pool_key": curve_ref.pool_key,
            "pool_address": curve_ref.pool_address,
            "probe_steth_per_token_wad": (
                None
                if curve_ref.probe_steth_per_token_wad is None
                else str(curve_ref.probe_steth_per_token_wad)
            ),
            "steth_per_token_match_0wei": rate_match,
            "curve_ladder_model": curve_ref.oracle.to_model_dict(),
        }

    size_rows = [
        _build_size_drill_row(
            obs,
            steth_per_token_wad=steth_rate,
            ekubo_first_hop_overhead_gas=overhead_gas,
            curve_ref=curve_ref,
            same_block_as_curve_venues=same_block_as_curve_venues,
        )
        for obs in observations
    ]
    summary = _compute_summary(size_rows)

    binding_sha = compute_drill_binding_sha256(
        chain_id=chain_id_int,
        fork_block_number=block_num,
        fork_block_hash=block_hash_norm,
        curve_pool_address=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
        wsteth_address=WSTETH_ADDRESS,
        reth_address=RETH_ADDRESS,
        wsteth_donor_address=donor_norm,
        sizes_eth=sizes_eth,
        ekubo_first_hop_overhead_gas=overhead_gas,
        curve_venues_report_sha256=None if curve_ref is None else curve_ref.report_sha256,
    )

    body: dict[str, Any] = {
        "schema": DRILL_SCHEMA,
        "disclaimer": DISCLAIMER,
        "provenance": {
            "capture_mode": capture_mode,
            "anvil_backend": anvil_backend,
            "hardfork": hardfork,
            "chain_id": chain_id_int,
            "fork_block_number": block_num,
            "fork_block_hash": block_hash_norm,
            "fork_parent_hash": parent_hash_norm,
            "fork_block_timestamp": block_ts,
            "fork_block_utc": format_utc_timestamp(block_ts),
            "fork_base_fee_wei": str(base_fee),
            "fork_url_redacted": fork_url_redacted,
            "offline_fixture_file_sha256": fixture_sha,
            "curve_pool_key": CURVE_POOL_KEY,
            "curve_pool_address": CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
            "wsteth_address": WSTETH_ADDRESS,
            "reth_address": RETH_ADDRESS,
            "wsteth_donor_address": donor_norm,
            "drill_caller_address": caller_norm,
            "selectors": dict(CANONICAL_SELECTOR_HEX),
            "synthetic_fork_funding": True,
            "real_state_only": False,
            "impersonation_loopback_only": True,
            "drill_binding_sha256": binding_sha,
        },
        "parameters": {
            "sizes_eth": list(sizes_eth),
            "conservative_curve_wsteth_tx_base_gas": CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS,
            "ekubo_first_hop_overhead_gas": overhead_gas,
            "ekubo_first_hop_overhead_basis": OVERHEAD_BASIS_COMPOSED_ESTIMATE,
            "recommended_gas_buffer_step": RECOMMENDED_GAS_BUFFER_STEP,
            "parity_tolerance_bps": PARITY_TOLERANCE_BPS,
            "ref_base_fee_250m_gwei_wei": str(REF_BASE_FEE_250M_GWEI_WEI),
            "ref_base_fee_1gwei_wei": str(REF_BASE_FEE_1GWEI_WEI),
        },
        "protocol_state": {
            "coin0_address": coin0_norm,
            "coin1_address": coin1_norm,
            "coin_identity_verified": True,
            "curve_wsteth_reserve_wei": str(wsteth_res),
            "curve_reth_reserve_wei": str(reth_res),
            "steth_per_token_wad": str(steth_rate),
            "reth_exchange_rate_wad": str(reth_rate),
            "donor_wsteth_balance_wei": str(donor_bal),
        },
        "curve_venues_reference": curve_ref_dict,
        "gas_model": {
            "conservative_assumption_gas": CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS,
            "ekubo_first_hop_overhead_gas": overhead_gas,
            "ekubo_first_hop_overhead_classification": OVERHEAD_BASIS_COMPOSED_ESTIMATE,
            "curve_exchange_gas_classification": GAS_CLASS_MEASURED_EVM,
            "reth_burn_gas_classification": GAS_CLASS_MEASURED_EVM,
            "wsteth_approve_gas_classification": GAS_CLASS_APPROVE_SETUP,
            "calibrated_total_formula": CALIBRATED_TOTAL_FORMULA,
            "standalone_tx_intrinsic_gas_note": STANDALONE_INTRINSIC_GAS_NOTE,
        },
        "size_drills": size_rows,
        "summary": summary,
        "shadow_only": True,
        "observation_only": True,
        "local_fork_only": True,
        "rpc_cost_usd_micros": 0,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    report_sha = sha256_hex(canonical_json(body))
    return {**body, "report_sha256": report_sha}


# ---------------------------------------------------------------------------
# Fail-closed verifier
# ---------------------------------------------------------------------------


def _verify_curve_venues_reference_section(
    ref: object,
    *,
    fork_block_number: int,
    fork_block_hash: str,
    steth_per_token_wad: int,
) -> tuple[bool, CurveLadderOracle | None, bool, str | None]:
    if ref is None:
        return True, None, False, None
    if not isinstance(ref, Mapping) or set(ref.keys()) != _CURVE_VENUES_REF_KEYS:
        return False, None, False, None
    if ref["schema"] != CURVE_VENUES_PROBE_SCHEMA:
        return False, None, False, None
    rep_sha = ref["report_sha256"]
    if type(rep_sha) is not str or _SHA256_RE.fullmatch(rep_sha) is None:
        return False, None, False, None
    file_sha = ref["file_sha256"]
    if file_sha is not None and (
        type(file_sha) is not str or _SHA256_RE.fullmatch(file_sha) is None
    ):
        return False, None, False, None
    ref_blk = ref["block_number"]
    if not _is_strict_int(ref_blk, low=1, high=UINT64_MAX):
        return False, None, False, None
    ref_hash = ref["block_hash"]
    if (
        type(ref_hash) is not str
        or _LOWER_HASH32_RE.fullmatch(ref_hash) is None
        or ref_hash == ZERO_HASH32
    ):
        return False, None, False, None
    expected_same_block = fork_block_number == ref_blk and fork_block_hash == ref_hash
    if ref["same_block_as_fork"] is not expected_same_block:
        return False, None, False, None
    if not _is_strict_int(ref["block_drift_vs_fork"]) or (
        ref["block_drift_vs_fork"] != fork_block_number - ref_blk
    ):
        return False, None, False, None
    if ref["pool_key"] != CURVE_POOL_KEY or ref["pool_address"] != CURVE_WSTETH_RETH_CRYPTO_ADDRESS:
        return False, None, False, None

    probe_rate_raw = ref["probe_steth_per_token_wad"]
    if probe_rate_raw is None:
        if ref["steth_per_token_match_0wei"] is not None:
            return False, None, False, None
    else:
        probe_rate_int = _parse_dec_str(probe_rate_raw, positive=True)
        if probe_rate_int is None or probe_rate_int > UINT256_MAX:
            return False, None, False, None
        if ref["steth_per_token_match_0wei"] is not (steth_per_token_wad == probe_rate_int):
            return False, None, False, None

    model = ref["curve_ladder_model"]
    if not isinstance(model, Mapping):
        return False, None, False, None
    expected_model_keys = {
        "pool_key",
        "pool_address",
        "interpolation_mode",
        "extrapolation_permitted",
        "reth_reserve_wei",
        "max_safe_reserve_utilization_bps",
        "max_safe_reth_by_reserve_wei",
        "max_safe_size_eth",
        "safe_knot_count",
        "highest_safe_knot_wsteth_in_wei",
        "highest_safe_knot_reth_out_wei",
        "knots",
    }
    if set(model.keys()) != expected_model_keys:
        return False, None, False, None
    if (
        model["pool_key"] != CURVE_POOL_KEY
        or model["pool_address"] != CURVE_WSTETH_RETH_CRYPTO_ADDRESS
        or model["interpolation_mode"] != CURVE_INTERPOLATION_MODE
        or model["extrapolation_permitted"] is not False
    ):
        return False, None, False, None
    res_wei = _parse_dec_str(model["reth_reserve_wei"])
    max_util = model["max_safe_reserve_utilization_bps"]
    if (
        res_wei is None
        or res_wei > UINT256_MAX
        or not _is_strict_int(max_util, low=1, high=MAX_SAFE_RESERVE_UTILIZATION_BPS)
    ):
        return False, None, False, None
    raw_knots = model["knots"]
    if not isinstance(raw_knots, list) or not raw_knots:
        return False, None, False, None
    if raw_knots[0] != {
        "size_eth": 0,
        "wsteth_in_wei": "0",
        "reth_out_wei": "0",
        "reserve_utilization_bps": 0,
    }:
        return False, None, False, None

    safe_knots: list[CurveLadderKnot] = []
    for raw_k in raw_knots[1:]:
        if not isinstance(raw_k, Mapping) or set(raw_k.keys()) != {
            "size_eth",
            "wsteth_in_wei",
            "reth_out_wei",
            "reserve_utilization_bps",
        }:
            return False, None, False, None
        k_size = raw_k["size_eth"]
        k_w = _parse_dec_str(raw_k["wsteth_in_wei"], positive=True)
        k_r = _parse_dec_str(raw_k["reth_out_wei"], positive=True)
        k_util = raw_k["reserve_utilization_bps"]
        if (
            not _is_strict_int(k_size, low=1, high=MAX_DRILL_SIZE_ETH)
            or k_w is None
            or k_r is None
            or k_w > UINT256_MAX
            or k_r > UINT256_MAX
            or res_wei == 0
            or not _is_strict_int(k_util, low=0, high=max_util)
            or k_util != (k_r * BPS_SCALE) // res_wei
        ):
            return False, None, False, None
        safe_knots.append(
            CurveLadderKnot(
                size_eth=k_size,
                wsteth_in_wei=k_w,
                reth_out_wei=k_r,
                reserve_utilization_bps=k_util,
            )
        )
    max_safe_size = model["max_safe_size_eth"]
    if max_safe_size is not None and not _is_strict_int(
        max_safe_size, low=1, high=MAX_DRILL_SIZE_ETH
    ):
        return False, None, False, None
    try:
        rebuilt_oracle = CurveLadderOracle(
            pool_key=CURVE_POOL_KEY,
            pool_address=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
            pool_type="cryptoswap",
            get_dy_abi="uint256",
            reth_reserve_wei=res_wei,
            max_safe_reserve_utilization_bps=max_util,
            max_safe_size_eth=max_safe_size,
            safe_knots=safe_knots,
        )
    except ValueError:
        return False, None, False, None
    if rebuilt_oracle.to_model_dict() != dict(model):
        return False, None, False, None
    return True, rebuilt_oracle, expected_same_block, rep_sha


def _verify_size_row(
    row: object,
    *,
    expected_size_eth: int,
    steth_per_token_wad: int,
    ekubo_first_hop_overhead_gas: int,
    oracle: CurveLadderOracle | None,
    same_block_as_curve_venues: bool,
    probe_rate_match: bool | None,
) -> bool:
    if not isinstance(row, Mapping) or set(row.keys()) != _SIZE_DRILL_ROW_KEYS:
        return False
    if not _is_strict_int(row["size_eth"]) or row["size_eth"] != expected_size_eth:
        return False
    if row["size_eth_wei"] != str(expected_size_eth * WAD):
        return False
    expected_dx = compute_curve_size_dx_wsteth_wei(expected_size_eth, steth_per_token_wad)
    if row["dx_wsteth_wei"] != str(expected_dx):
        return False
    if (
        not _is_strict_int(row["ekubo_first_hop_overhead_gas"])
        or row["ekubo_first_hop_overhead_gas"] != ekubo_first_hop_overhead_gas
    ):
        return False

    expected_lb = None if oracle is None else oracle.quote_exact_in(expected_dx)
    expected_lb_str = None if expected_lb is None else str(expected_lb)
    if row["offline_lower_bound_reth_wei"] != expected_lb_str:
        return False

    probe_raw = row["probe_get_dy_reth_wei"]
    probe_int: int | None = None
    if oracle is None:
        if probe_raw is not None:
            return False
    elif probe_raw is not None:
        probe_int = _parse_dec_str(probe_raw, positive=True)
        if probe_int is None or probe_int > UINT256_MAX:
            return False

    executed = row["executed"]
    if type(executed) is not bool:
        return False

    if not executed:
        reason = row["revert_reason"]
        if type(reason) is not str or not reason.strip() or reason != reason.strip():
            return False
        if row["get_dy_reth_wei"] is not None:
            gd_opt = _parse_dec_str(row["get_dy_reth_wei"], positive=True)
            if gd_opt is None or gd_opt > UINT256_MAX:
                return False
        if row["wsteth_approve_gas_used"] is not None and not _is_strict_int(
            row["wsteth_approve_gas_used"],
            low=MIN_RECEIPT_GAS_USED,
            high=MAX_RECEIPT_GAS_USED,
        ):
            return False
        must_be_none = (
            "evm_actual_reth_out_wei",
            "evm_vs_get_dy_drift_wei",
            "evm_vs_get_dy_drift_bps",
            "exact_0wei_parity",
            "within_1bps_parity",
            "curve_exchange_gas_used",
            "reth_burn_gas_used",
            "calibrated_curve_tx_total_gas",
            "gas_delta_vs_conservative_470k",
            "gas_savings_eth_wei_at_250m_gwei",
            "gas_savings_eth_wei_at_1gwei",
            "reth_get_eth_value_wei",
            "evm_eth_redeemed_wei",
            "burn_eth_vs_get_eth_value_drift_wei",
            "burn_eth_parity_0wei",
            "caller_reth_residual_wei",
            "probe_get_dy_match_0wei",
            "offline_lower_bound_margin_wei",
            "offline_lower_bound_conservative",
        )
        return all(row[key] is None for key in must_be_none)

    if row["revert_reason"] is not None:
        return False

    get_dy = _parse_dec_str(row["get_dy_reth_wei"], positive=True)
    evm_out = _parse_dec_str(row["evm_actual_reth_out_wei"], positive=True)
    eth_val = _parse_dec_str(row["reth_get_eth_value_wei"], positive=True)
    eth_red = _parse_dec_str(row["evm_eth_redeemed_wei"], positive=True)
    reth_res = _parse_dec_str(row["caller_reth_residual_wei"])
    if (
        get_dy is None
        or evm_out is None
        or eth_val is None
        or eth_red is None
        or reth_res is None
        or get_dy > UINT256_MAX
        or evm_out > UINT256_MAX
        or eth_val > UINT256_MAX
        or eth_red > UINT256_MAX
        or reth_res > UINT256_MAX
    ):
        return False

    approve_gas = row["wsteth_approve_gas_used"]
    exchange_gas = row["curve_exchange_gas_used"]
    burn_gas = row["reth_burn_gas_used"]
    if (
        not _is_strict_int(approve_gas, low=MIN_RECEIPT_GAS_USED, high=MAX_RECEIPT_GAS_USED)
        or not _is_strict_int(exchange_gas, low=MIN_RECEIPT_GAS_USED, high=MAX_RECEIPT_GAS_USED)
        or not _is_strict_int(burn_gas, low=MIN_RECEIPT_GAS_USED, high=MAX_RECEIPT_GAS_USED)
    ):
        return False

    drift_wei = evm_out - get_dy
    drift_bps = compute_parity_drift_bps(abs(drift_wei), get_dy)
    if (
        row["evm_vs_get_dy_drift_wei"] != str(drift_wei)
        or not _is_strict_int(row["evm_vs_get_dy_drift_bps"])
        or row["evm_vs_get_dy_drift_bps"] != drift_bps
        or row["exact_0wei_parity"] is not (drift_wei == 0)
        or row["within_1bps_parity"] is not (drift_bps <= PARITY_TOLERANCE_BPS)
    ):
        return False

    calibrated_total = ekubo_first_hop_overhead_gas + exchange_gas + burn_gas
    gas_delta = calibrated_total - CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS
    gas_saved = CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS - calibrated_total
    if (
        not _is_strict_int(row["calibrated_curve_tx_total_gas"])
        or row["calibrated_curve_tx_total_gas"] != calibrated_total
        or not _is_strict_int(row["gas_delta_vs_conservative_470k"])
        or row["gas_delta_vs_conservative_470k"] != gas_delta
        or row["gas_savings_eth_wei_at_250m_gwei"] != str(gas_saved * REF_BASE_FEE_250M_GWEI_WEI)
        or row["gas_savings_eth_wei_at_1gwei"] != str(gas_saved * REF_BASE_FEE_1GWEI_WEI)
    ):
        return False

    burn_drift = eth_red - eth_val
    if row["burn_eth_vs_get_eth_value_drift_wei"] != str(burn_drift) or (
        row["burn_eth_parity_0wei"] is not (burn_drift == 0)
    ):
        return False

    if not same_block_as_curve_venues or probe_int is None:
        if row["probe_get_dy_match_0wei"] is not None:
            return False
    else:
        if type(row["probe_get_dy_match_0wei"]) is not bool:
            return False
        if probe_rate_match is True:
            expected_probe_match = get_dy == probe_int and evm_out == probe_int
            if row["probe_get_dy_match_0wei"] is not expected_probe_match:
                return False
        elif probe_rate_match is False:
            if row["probe_get_dy_match_0wei"] is not False:
                return False
        elif row["probe_get_dy_match_0wei"] is True and (
            get_dy != probe_int or evm_out != probe_int
        ):
            return False

    if expected_lb is None:
        if (
            row["offline_lower_bound_margin_wei"] is not None
            or row["offline_lower_bound_conservative"] is not None
        ):
            return False
    else:
        expected_margin = evm_out - expected_lb
        if row["offline_lower_bound_margin_wei"] != str(expected_margin) or (
            row["offline_lower_bound_conservative"] is not (expected_lb <= evm_out)
        ):
            return False
    return True


def verify_reth_curve_osaka_drill_report(report: Mapping[str, Any]) -> bool:
    """Fail-closed verifier for ``oasis.reth-curve-osaka-gas-drill.v1`` reports."""
    if not isinstance(report, Mapping) or _contains_float(report):
        return False
    if set(report.keys()) != _REPORT_KEYS:
        return False

    # 1. Schema, disclaimer, and locked non-authority flags.
    if (
        report["schema"] != DRILL_SCHEMA
        or report["disclaimer"] != DISCLAIMER
        or report["shadow_only"] is not True
        or report["observation_only"] is not True
        or report["local_fork_only"] is not True
        or not _is_strict_int(report["rpc_cost_usd_micros"])
        or report["rpc_cost_usd_micros"] != 0
        or report["execution_eligible"] is not False
        or report["release_permitted"] is not False
        or report["promotion_evaluated"] is not False
        or report["counts_toward_direct_5bps_gate"] is not False
    ):
        return False

    # 2. Canonical SHA-256 integrity seal.
    digest = report["report_sha256"]
    if type(digest) is not str or _SHA256_RE.fullmatch(digest) is None:
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != digest:
        return False

    # 3. Provenance validation.
    prov = report["provenance"]
    if not isinstance(prov, Mapping) or set(prov.keys()) != _PROVENANCE_KEYS:
        return False
    capture_mode = prov["capture_mode"]
    backend = prov["anvil_backend"]
    if capture_mode not in VALID_CAPTURE_MODES or backend not in VALID_ANVIL_BACKENDS:
        return False
    if capture_mode == CAPTURE_MODE_OFFLINE_FIXTURE:
        if backend != ANVIL_BACKEND_OFFLINE or prov["fork_url_redacted"] is not None:
            return False
    else:
        if (
            backend == ANVIL_BACKEND_OFFLINE
            or type(prov["fork_url_redacted"]) is not str
            or _REDACTED_FORK_URL_RE.fullmatch(prov["fork_url_redacted"]) is None
            or prov["offline_fixture_file_sha256"] is not None
        ):
            return False
    fixture_sha = prov["offline_fixture_file_sha256"]
    if fixture_sha is not None and (
        type(fixture_sha) is not str or _SHA256_RE.fullmatch(fixture_sha) is None
    ):
        return False

    if (
        prov["hardfork"] not in SUPPORTED_HARDFORKS
        or not _is_strict_int(prov["chain_id"])
        or prov["chain_id"] != CHAIN_ID
        or not _is_strict_int(prov["fork_block_number"], low=1, high=UINT64_MAX)
        or type(prov["fork_block_hash"]) is not str
        or _LOWER_HASH32_RE.fullmatch(prov["fork_block_hash"]) is None
        or prov["fork_block_hash"] == ZERO_HASH32
        or type(prov["fork_parent_hash"]) is not str
        or _LOWER_HASH32_RE.fullmatch(prov["fork_parent_hash"]) is None
        or not _is_strict_int(prov["fork_block_timestamp"], low=0, high=UINT64_MAX)
        or prov["fork_block_utc"] != format_utc_timestamp(prov["fork_block_timestamp"])
        or _parse_dec_str(prov["fork_base_fee_wei"]) is None
        or prov["curve_pool_key"] != CURVE_POOL_KEY
        or prov["curve_pool_address"] != CURVE_WSTETH_RETH_CRYPTO_ADDRESS
        or prov["wsteth_address"] != WSTETH_ADDRESS
        or prov["reth_address"] != RETH_ADDRESS
        or type(prov["wsteth_donor_address"]) is not str
        or _LOWER_ADDR_RE.fullmatch(prov["wsteth_donor_address"]) is None
        or prov["wsteth_donor_address"] == ZERO_ADDRESS
        or type(prov["drill_caller_address"]) is not str
        or _LOWER_ADDR_RE.fullmatch(prov["drill_caller_address"]) is None
        or prov["drill_caller_address"] == ZERO_ADDRESS
        or prov["wsteth_donor_address"] == prov["drill_caller_address"]
        or prov["selectors"] != CANONICAL_SELECTOR_HEX
        or prov["synthetic_fork_funding"] is not True
        or prov["real_state_only"] is not False
        or prov["impersonation_loopback_only"] is not True
    ):
        return False

    # 4. Parameters & Gas Model validation.
    params = report["parameters"]
    if not isinstance(params, Mapping) or set(params.keys()) != _PARAMETERS_KEYS:
        return False
    raw_sizes = params["sizes_eth"]
    if not isinstance(raw_sizes, list):
        return False
    try:
        sizes_eth = validate_drill_sizes_eth(raw_sizes)
    except ValueError:
        return False
    overhead_gas = params["ekubo_first_hop_overhead_gas"]
    if (
        not _is_strict_int(params["conservative_curve_wsteth_tx_base_gas"])
        or params["conservative_curve_wsteth_tx_base_gas"] != CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS
        or not _is_strict_int(
            overhead_gas,
            low=MIN_EKUBO_FIRST_HOP_OVERHEAD_GAS,
            high=MAX_EKUBO_FIRST_HOP_OVERHEAD_GAS,
        )
        or params["ekubo_first_hop_overhead_basis"] != OVERHEAD_BASIS_COMPOSED_ESTIMATE
        or not _is_strict_int(params["recommended_gas_buffer_step"])
        or params["recommended_gas_buffer_step"] != RECOMMENDED_GAS_BUFFER_STEP
        or not _is_strict_int(params["parity_tolerance_bps"])
        or params["parity_tolerance_bps"] != PARITY_TOLERANCE_BPS
        or params["ref_base_fee_250m_gwei_wei"] != str(REF_BASE_FEE_250M_GWEI_WEI)
        or params["ref_base_fee_1gwei_wei"] != str(REF_BASE_FEE_1GWEI_WEI)
    ):
        return False

    gas_model = report["gas_model"]
    if not isinstance(gas_model, Mapping) or set(gas_model.keys()) != _GAS_MODEL_KEYS:
        return False
    if (
        not _is_strict_int(gas_model["conservative_assumption_gas"])
        or gas_model["conservative_assumption_gas"] != CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS
        or not _is_strict_int(gas_model["ekubo_first_hop_overhead_gas"])
        or gas_model["ekubo_first_hop_overhead_gas"] != overhead_gas
        or gas_model["ekubo_first_hop_overhead_classification"] != OVERHEAD_BASIS_COMPOSED_ESTIMATE
        or gas_model["curve_exchange_gas_classification"] != GAS_CLASS_MEASURED_EVM
        or gas_model["reth_burn_gas_classification"] != GAS_CLASS_MEASURED_EVM
        or gas_model["wsteth_approve_gas_classification"] != GAS_CLASS_APPROVE_SETUP
        or gas_model["calibrated_total_formula"] != CALIBRATED_TOTAL_FORMULA
        or gas_model["standalone_tx_intrinsic_gas_note"] != STANDALONE_INTRINSIC_GAS_NOTE
    ):
        return False

    # 5. Protocol state validation.
    state = report["protocol_state"]
    if not isinstance(state, Mapping) or set(state.keys()) != _PROTOCOL_STATE_KEYS:
        return False
    steth_rate = _parse_dec_str(state["steth_per_token_wad"], positive=True)
    reth_rate = _parse_dec_str(state["reth_exchange_rate_wad"], positive=True)
    wsteth_res = _parse_dec_str(state["curve_wsteth_reserve_wei"])
    reth_res = _parse_dec_str(state["curve_reth_reserve_wei"])
    donor_bal = _parse_dec_str(state["donor_wsteth_balance_wei"], positive=True)
    if (
        state["coin0_address"] != WSTETH_ADDRESS
        or state["coin1_address"] != RETH_ADDRESS
        or state["coin_identity_verified"] is not True
        or steth_rate is None
        or reth_rate is None
        or wsteth_res is None
        or reth_res is None
        or donor_bal is None
        or steth_rate > UINT256_MAX
        or reth_rate > UINT256_MAX
        or wsteth_res > UINT256_MAX
        or reth_res > UINT256_MAX
        or donor_bal > UINT256_MAX
    ):
        return False

    # 6. Optional Curve venues reference & binding hash.
    ref_ok, oracle, same_block_ref, ref_report_sha = _verify_curve_venues_reference_section(
        report["curve_venues_reference"],
        fork_block_number=prov["fork_block_number"],
        fork_block_hash=prov["fork_block_hash"],
        steth_per_token_wad=steth_rate,
    )
    if not ref_ok:
        return False
    ref_obj = report["curve_venues_reference"]
    probe_rate_match: bool | None = (
        None if not isinstance(ref_obj, Mapping) else ref_obj["steth_per_token_match_0wei"]
    )

    expected_binding = compute_drill_binding_sha256(
        chain_id=CHAIN_ID,
        fork_block_number=prov["fork_block_number"],
        fork_block_hash=prov["fork_block_hash"],
        curve_pool_address=CURVE_WSTETH_RETH_CRYPTO_ADDRESS,
        wsteth_address=WSTETH_ADDRESS,
        reth_address=RETH_ADDRESS,
        wsteth_donor_address=prov["wsteth_donor_address"],
        sizes_eth=sizes_eth,
        ekubo_first_hop_overhead_gas=overhead_gas,
        curve_venues_report_sha256=ref_report_sha,
    )
    if prov["drill_binding_sha256"] != expected_binding:
        return False

    # 7. Per-size rows exact recomputation.
    rows = report["size_drills"]
    if not isinstance(rows, list) or len(rows) != len(sizes_eth):
        return False
    for row, size_eth in zip(rows, sizes_eth, strict=True):
        if not _verify_size_row(
            row,
            expected_size_eth=size_eth,
            steth_per_token_wad=steth_rate,
            ekubo_first_hop_overhead_gas=overhead_gas,
            oracle=oracle,
            same_block_as_curve_venues=same_block_ref,
            probe_rate_match=probe_rate_match,
        ):
            return False

    # 8. Summary exact recomputation.
    summary = report["summary"]
    if not isinstance(summary, Mapping) or set(summary.keys()) != _SUMMARY_KEYS:
        return False
    try:
        expected_summary = _compute_summary(rows)
    except ValueError:
        return False
    return dict(summary) == expected_summary


# ---------------------------------------------------------------------------
# Zero-float Markdown renderer
# ---------------------------------------------------------------------------


def render_reth_curve_osaka_drill_markdown(report: Mapping[str, Any]) -> str:
    """Render a fail-closed verified ``oasis.reth-curve-osaka-gas-drill.v1`` report as Markdown."""
    if not verify_reth_curve_osaka_drill_report(report):
        raise ValueError("cannot render unverified or tampered Curve Osaka gas drill report")

    prov = report["provenance"]
    params = report["parameters"]
    state = report["protocol_state"]
    ref = report["curve_venues_reference"]
    summary = report["summary"]
    rows = report["size_drills"]

    steth_rate_fmt = _format_fixed_decimal(int(state["steth_per_token_wad"], 10) // 10**12, 6)
    reth_rate_fmt = _format_fixed_decimal(int(state["reth_exchange_rate_wad"], 10) // 10**12, 6)
    rec_save_250m_fmt = _format_wei_eth6(
        int(summary["recommended_gas_savings_eth_wei_at_250m_gwei"], 10), signed=True
    )
    rec_save_1gwei_fmt = _format_wei_eth6(
        int(summary["recommended_gas_savings_eth_wei_at_1gwei"], 10), signed=True
    )

    lines: list[str] = [
        "# Curve CryptoSwap (`wstETH -> rETH`) + `rETH.burn` Osaka Anvil Gas & 0-Wei Parity Drill",
        "",
        f"> **Schema**: `{report['schema']}`  ",
        f"> **Report SHA-256**: `{report['report_sha256']}`  ",
        f"> **Gas Calibration Verdict**: `{summary['gas_calibration_verdict']}`  ",
        (
            "> **Non-Authority**: `shadow_only=True`, `observation_only=True`, "
            "`local_fork_only=True`, `rpc_cost_usd_micros=0`, `execution_eligible=False`, "
            "`release_permitted=False`, `promotion_evaluated=False`, "
            "`counts_toward_direct_5bps_gate=False`"
        ),
        "",
        "## Executive Summary",
        "",
        (
            f"- **Fork Block**: `{prov['fork_block_number']:,}` (`{prov['fork_block_hash']}`) "
            f"on `{prov['hardfork']}` ({prov['capture_mode']} / backend `{prov['anvil_backend']}`)"
        ),
        (
            f"- **Curve Pool**: `{prov['curve_pool_key']}` (`{prov['curve_pool_address']}`), "
            f"`coins(0)=wstETH` (`{state['coin0_address']}`), "
            f"`coins(1)=rETH` (`{state['coin1_address']}`), "
            f"verified=`{state['coin_identity_verified']}`"
        ),
        (
            f"- **Pool Reserves**: "
            f"`{_format_wei_eth6(int(state['curve_wsteth_reserve_wei'], 10))}` wstETH / "
            f"`{_format_wei_eth6(int(state['curve_reth_reserve_wei'], 10))}` rETH "
            f"(`stEthPerToken={steth_rate_fmt}`, `rETH/ETH={reth_rate_fmt}`)"
        ),
        (
            f"- **Sizes Executed**: "
            f"`{summary['executed_size_count']}/{summary['total_size_count']}` "
            f"(`all_sizes_executed={summary['all_sizes_executed']}`)"
        ),
        (
            f"- **0-Wei & 1 bps EVM Parity**: "
            f"`all_exact_0wei_parity={summary['all_exact_0wei_parity']}`, "
            f"`all_within_1bps_parity={summary['all_within_1bps_parity']}`, "
            f"`max_evm_vs_get_dy_drift_bps={summary['max_evm_vs_get_dy_drift_bps']}` bps, "
            f"`all_burn_eth_parity_0wei={summary['all_burn_eth_parity_0wei']}`"
        ),
        (
            f"- **Measured Curve.exchange Gas**: median `{summary['median_curve_exchange_gas']:,}` "
            f"(min `{summary['min_curve_exchange_gas']:,}`, "
            f"max `{summary['max_curve_exchange_gas']:,}`)"
        ),
        (
            f"- **Measured rETH.burn Gas**: median `{summary['median_reth_burn_gas']:,}` "
            f"(min `{summary['min_reth_burn_gas']:,}`, max `{summary['max_reth_burn_gas']:,}`)"
        ),
        (
            f"- **Measured wstETH.approve Gas** (excluded setup): median "
            f"`{summary['median_wsteth_approve_gas']:,}`"
        ),
        (
            f"- **Composed Ekubo First-Hop Overhead** (`composed_estimate`): "
            f"`{params['ekubo_first_hop_overhead_gas']:,}` gas"
        ),
        (
            f"- **Calibrated Total Tx Gas**: median "
            f"`{summary['median_calibrated_curve_tx_total_gas']:,}`, max "
            f"`{summary['max_calibrated_curve_tx_total_gas']:,}` vs conservative "
            f"`{params['conservative_curve_wsteth_tx_base_gas']:,}` "
            f"(delta `{summary['max_calibrated_gas_delta_vs_470k']:+,}` gas)"
        ),
        (
            f"- **Recommended Calibrated Base Gas** (5,000-gas safety step): "
            f"`{summary['recommended_calibrated_curve_tx_base_gas']:,}` "
            f"(delta `{summary['recommended_gas_delta_vs_470k']:+,}` vs 470,000; "
            f"savings `{rec_save_250m_fmt}` ETH @ 0.25 Gwei / "
            f"`{rec_save_1gwei_fmt}` ETH @ 1.0 Gwei)"
        ),
        "",
    ]

    if ref is not None:
        lines.extend(
            [
                "## Offline Curve Venues Probe & Lower-Bound Conservatism",
                "",
                f"- **Probe Report**: `{ref['schema']}` (`{ref['report_sha256']}`)",
                (
                    f"- **Probe Block**: `{ref['block_number']:,}` (`{ref['block_hash']}`), "
                    f"`same_block_as_fork={ref['same_block_as_fork']}`, "
                    f"`block_drift_vs_fork={ref['block_drift_vs_fork']:+d}`"
                ),
                (
                    f"- **Same-Block Probe `get_dy` 0-Wei Match**: "
                    f"`{summary['all_probe_get_dy_match_0wei']}` "
                    f"(`{summary['probe_get_dy_compared_count']}` sizes compared)"
                ),
                (
                    f"- **Offline Piecewise-Linear Lower Bound Conservatism**: "
                    f"`{summary['all_offline_lower_bound_conservative']}` "
                    f"(`{summary['offline_lower_bound_compared_count']}` safe-knot sizes compared)"
                ),
                "",
            ]
        )

    lines.extend(
        [
            "## Per-Size EVM Gas Calibration & Output Parity",
            "",
            (
                "| Size (ETH) | Executed | `dx` (wstETH) | `get_dy` (rETH) | EVM Actual (rETH) "
                "| Drift (wei / bps) | `approve` Gas | `exchange` Gas | `burn` Gas "
                "| Calibrated Total | Delta vs 470k | Burn ETH 0-wei | Offline LB Conservative |"
            ),
            "|---:|:---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|:---:|",
        ]
    )

    for row in rows:
        dx_fmt = _format_wei_eth6(int(row["dx_wsteth_wei"], 10))
        if row["executed"] is not True:
            lines.append(
                f"| {row['size_eth']} | NO (`{row['revert_reason']}`) | {dx_fmt} | - | - "
                f"| - | {row['wsteth_approve_gas_used'] or '-'} | - | - | - | - | - | - |"
            )
            continue
        get_dy_fmt = _format_wei_eth6(int(row["get_dy_reth_wei"], 10))
        evm_fmt = _format_wei_eth6(int(row["evm_actual_reth_out_wei"], 10))
        drift_str = f"{row['evm_vs_get_dy_drift_wei']} / {row['evm_vs_get_dy_drift_bps']} bps"
        lb_str = (
            "n/a"
            if row["offline_lower_bound_conservative"] is None
            else str(row["offline_lower_bound_conservative"])
        )
        lines.append(
            f"| {row['size_eth']} | YES | {dx_fmt} | {get_dy_fmt} | {evm_fmt} "
            f"| {drift_str} | {row['wsteth_approve_gas_used']:,} "
            f"| {row['curve_exchange_gas_used']:,} | {row['reth_burn_gas_used']:,} "
            f"| {row['calibrated_curve_tx_total_gas']:,} "
            f"| {row['gas_delta_vs_conservative_470k']:+,} "
            f"| {row['burn_eth_parity_0wei']} | {lb_str} |"
        )

    lines.extend(
        [
            "",
            "## Gas Accounting & Safety Disclosure",
            "",
            f"- **Formula**: `{report['gas_model']['calibrated_total_formula']}`",
            f"- **Note**: {report['gas_model']['standalone_tx_intrinsic_gas_note']}",
            f"- **Disclaimer**: {report['disclaimer']}",
            "",
        ]
    )
    return "\n".join(lines)


__all__ = [
    "ANVIL_BACKEND_DOCKER",
    "ANVIL_BACKEND_LOCAL",
    "ANVIL_BACKEND_OFFLINE",
    "CALIBRATED_TOTAL_FORMULA",
    "CANONICAL_SELECTOR_HEX",
    "CAPTURE_MODE_LIVE_OSAKA_FORK",
    "CAPTURE_MODE_OFFLINE_FIXTURE",
    "CHAIN_ID",
    "CONSERVATIVE_CURVE_WSTETH_TX_BASE_GAS",
    "CURVE_COINS_RETH_INDEX",
    "CURVE_COINS_WSTETH_INDEX",
    "CURVE_OSAKA_DRILL_SCHEMA",
    "CURVE_POOL_KEY",
    "CURVE_WSTETH_RETH_CRYPTO_ADDRESS",
    "DEFAULT_DRILL_CALLER_ADDRESS",
    "DEFAULT_DRILL_SIZES_ETH",
    "DEFAULT_EKUBO_FIRST_HOP_OVERHEAD_GAS",
    "DEFAULT_HARDFORK",
    "DEFAULT_WSTETH_DONOR_ADDRESS",
    "DISCLAIMER",
    "DRILL_SCHEMA",
    "MAX_DRILL_SIZES_LEN",
    "MAX_DRILL_SIZE_ETH",
    "MAX_EKUBO_FIRST_HOP_OVERHEAD_GAS",
    "MAX_RECEIPT_GAS_USED",
    "MIN_DRILL_SIZES_LEN",
    "MIN_EKUBO_FIRST_HOP_OVERHEAD_GAS",
    "MIN_RECEIPT_GAS_USED",
    "OVERHEAD_BASIS_COMPOSED_ESTIMATE",
    "PARITY_TOLERANCE_BPS",
    "RECOMMENDED_GAS_BUFFER_STEP",
    "REF_BASE_FEE_1GWEI_WEI",
    "REF_BASE_FEE_250M_GWEI_WEI",
    "RETH_ADDRESS",
    "SEL_APPROVE",
    "SEL_BALANCES",
    "SEL_BALANCE_OF",
    "SEL_BURN",
    "SEL_COINS",
    "SEL_EXCHANGE_UINT256",
    "SEL_GET_DY_UINT256",
    "SEL_GET_ETH_VALUE",
    "SEL_GET_EXCHANGE_RATE",
    "SEL_STETH_PER_TOKEN",
    "SEL_TRANSFER",
    "SUPPORTED_HARDFORKS",
    "VALID_ANVIL_BACKENDS",
    "VALID_CAPTURE_MODES",
    "VALID_GAS_CALIBRATION_VERDICTS",
    "VERDICT_CONSERVATIVE_470K_CALIBRATED_EXACT",
    "VERDICT_CONSERVATIVE_470K_HAS_HEADROOM",
    "VERDICT_RAISE_GAS_ASSUMPTION_ABOVE_470K",
    "WAD",
    "WSTETH_ADDRESS",
    "ZERO_ADDRESS",
    "ZERO_HASH32",
    "CurveSizeDrillObservation",
    "CurveVenuesReference",
    "build_reth_curve_osaka_drill_report",
    "classify_gas_calibration_verdict",
    "compute_curve_size_dx_wsteth_wei",
    "compute_drill_binding_sha256",
    "compute_parity_drift_bps",
    "compute_recommended_curve_tx_base_gas",
    "decode_address_return",
    "decode_uint256_return",
    "encode_curve_balances_calldata",
    "encode_curve_coins_calldata",
    "encode_curve_exchange_calldata",
    "encode_curve_get_dy_calldata",
    "encode_erc20_approve_calldata",
    "encode_erc20_balance_of_calldata",
    "encode_erc20_transfer_calldata",
    "encode_reth_burn_calldata",
    "encode_reth_get_eth_value_calldata",
    "encode_reth_get_exchange_rate_calldata",
    "encode_steth_per_token_calldata",
    "extract_curve_venues_reference",
    "parse_drill_sizes_eth_csv",
    "render_reth_curve_osaka_drill_markdown",
    "validate_drill_sizes_eth",
    "validate_loopback_rpc_url",
    "verify_reth_curve_osaka_drill_report",
]
