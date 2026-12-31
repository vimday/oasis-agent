#!/usr/bin/env python3
"""Head-to-Head 24 ETH Whale Full-Exit Real Osaka Anvil Execution Drill.

Executes compiled ``OasisAtomicRethBurnExecutor`` and ``OasisInventoryBurnExecutor`` side-by-side
on the EXACT SAME Ethereum Mainnet fork block (strict ``evm_snapshot`` / ``evm_revert`` isolation)
under a synthetic same-block ``minipool_full_exit`` ETH collateral injection (default
``24.004459450665000000 ETH`` = ``24_004_459_450_665_000_000`` wei, honestly recorded as
``real_state_only: false`` and ``synthetic_whale_exit_deposit_wei``).

All sizing and replacement-cost quotes are obtained via read-only ``eth_call`` directly against
the deployed ``OasisAtomicRethBurnExecutor`` on the Osaka Anvil fork itself (0 wei model error,
100% live Mainnet pool state, zero stale hardcoded leg sizes):

1. ``atomic_ekubo_single_0d``: ``executeAtomicBurnEkuboPacked`` (100B calldata, optimal
   ``q* <= max_burnable_reth_wei``, 0 wei starting inventory).
2. ``atomic_wsteth_two_hop_0d``: ``executeAtomicBurnWstethTwoHopPacked`` (164B calldata, optimal
   ``q* <= max_burnable_reth_wei``, 0 wei starting inventory).
3. ``atomic_tri_split_0d``: ``executeAtomicBurnTriSplit`` (nested ``Ekubo + UniV4 + UniV3``
   single ``rETH.burn()`` flash accounting, live water-filling + coordinate refinement or explicit
   ``--tri-split-shares-bps``, falling back cleanly to ``executeAtomicBurnEkuboUniV4Split`` /
   ``executeAtomicBurnUniV4UniV3Split`` / single venue if a pool has zero feasible liquidity at
   the pinned fork block).
4. ``inventory_light_1_23_reth_0d``: ``OasisInventoryBurnExecutor`` 33B ``raw_fallback`` capped
   at ``1.23 rETH`` (default ``1_230_000_000_000_000_000`` wei).
5. ``inventory_full_whale_0d``: ``OasisInventoryBurnExecutor`` 33B ``raw_fallback`` sized to
   ``min(full_inventory_cap_reth_wei, max_burnable_reth_wei)`` (default cap ``25 rETH``), funded
   before snapshot from a real non-DEX Ethereum Mainnet ``rETH`` holder so DEX pools remain
   untouched.

For inventory strategies, reports BOTH raw on-chain ``eth_redeemed - gas_cost`` AND exact
replacement-adjusted net profit (``eth_redeemed - best_atomic_replacement_eth_cost(reth_burned)
- refill_surcharge - gas_cost``) across a pure-integer multi-baseFee comparison table
(default ``0.05 / 0.2 / 0.5 / 1.0 / 2.0 Gwei``).

Security & authority invariants:
- Ephemeral runtime keys only (``Account.create()``); never reads ``.env``.
- Binds Anvil strictly to ``127.0.0.1`` and never broadcasts externally.
- Never writes raw signed transaction hex to stdout, logs, JSON, or Markdown.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``).
- Symlink-safe, non-overwriting atomic output writes for ``--out`` and ``--markdown-out``.
- Locks ``shadow_only: true``, ``real_state_only: false``, ``raw_signed_tx_redacted: true``,
  ``execution_eligible: false``, ``release_permitted: false``, ``promotion_evaluated: false``, and
  ``counts_toward_direct_5bps_gate: false`` sealed with canonical ``report_sha256``.
"""

import argparse
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

# Allow direct execution as `python scripts/run_reth_whale_exit_osaka_drill.py`.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eth_abi.abi import decode as abi_decode
from eth_account import Account
from eth_hash.auto import keccak
from web3 import Web3
from web3.exceptions import ContractLogicError, Web3Exception
from web3.types import RPCEndpoint

from oasis_agent import commands
from oasis_agent.fastpath.pbs_bundle import (
    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
    DEFAULT_MAX_BRIBE_WEI,
    DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG,
    DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
    DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
    ETHEREUM_MAINNET_CHAIN_ID,
)
from oasis_agent.fastpath.reth_arbiter_pbs import (
    INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES,
    INVENTORY_RAW_FALLBACK_MAX_UINT64,
    INVENTORY_RAW_FALLBACK_MAX_UINT80,
    encode_inventory_burn_raw_fallback_calldata,
)
from oasis_agent.fastpath.reth_whale_exit_split import parse_decimal_sweep
from oasis_agent.fastpath.reth_wsteth_hop import WSTETH_AMOUNT_UNIT
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex
from scripts.run_atomic_reth_burn_fork_replay import extract_univ3_swap_event
from scripts.run_pbs_bundle_fork_drill import (
    EKUBO_CORE_ADDRESS,
    ROCKET_TOKEN_RETH_ADDRESS,
    UNIV3_100_POOL_ADDRESS,
    UNIV4_POOL_MANAGER_ADDRESS,
    WETH_ADDRESS,
    WSTETH_ADDRESS,
    _assert_loopback_w3_provider,
    _assert_no_floats,
    _assert_no_raw_tx_leak,
    _build_atomic_contract_fn,
    _build_optimal_access_list,
    _call_setup_fn,
    _encode_calldata,
    _find_free_port,
    _receipt_tx_hash_hex,
    _rpc_request,
    _sign_eip1559_tx,
    build_anvil_command,
    derive_ekubo_pool_id,
    derive_univ4_pool_id,
    extract_all_tokens_burned_events,
    extract_ekubo_swap_event,
    extract_erc20_transfer_event,
    extract_univ4_swap_event,
    load_atomic_executor_artifact,
    parse_pool_config,
    parse_sqrt_price_limit_x96,
    parse_sqrt_ratio_limit,
    redact_url_for_log,
    resolve_anvil_backend,
    validate_fork_url,
)
from scripts.run_reth_dynamic_pbs_drill import (
    NON_DEX_RETH_DONOR_CANDIDATES,
    _read_reth_exchange_rate_wad,
    decode_revert_reason,
    deploy_and_configure_inventory_executor,
    deploy_atomic_executor_on_w3,
    encode_atomic_ekubo_packed_calldata,
    encode_atomic_wsteth_two_hop_packed_calldata,
    fund_inventory_executor_reth_from_non_dex_donor,
)

DRILL_SCHEMA: Final[str] = "oasis.reth-whale-exit-osaka-drill.v1"

WAD: Final[int] = 10**18
GWEI: Final[int] = 10**9
BPS_DENOM: Final[int] = 10_000

DEFAULT_HARDFORK: Final[str] = "osaka"
SUPPORTED_HARDFORKS: Final[tuple[str, ...]] = ("osaka", "prague", "cancun")
DEFAULT_DOCKER_IMAGE: Final[str] = "ghcr.io/foundry-rs/foundry:latest"
DEFAULT_ARTIFACTS_DIR: Final[Path] = Path("contracts/out")
DEFAULT_FORK_URL: Final[str] = "https://eth.drpc.org"
DEFAULT_FORK_BLOCK: Final[int] = 26_715_160
DEFAULT_STARTUP_TIMEOUT_S: Final[int] = 45

# Wave 47 canonical 24 ETH minipool full-exit deposit size.
DEFAULT_WHALE_DEPOSIT_ETH_WEI: Final[int] = 24_004_459_450_665_000_000
MAX_WHALE_DEPOSIT_ETH_WEI: Final[int] = 10_000 * WAD
DEFAULT_LIGHT_INVENTORY_CAP_RETH_WEI: Final[int] = 1_230_000_000_000_000_000
DEFAULT_FULL_INVENTORY_CAP_RETH_WEI: Final[int] = 25 * WAD
DEFAULT_INVENTORY_SENTINEL_WEI: Final[int] = 1
MAX_INVENTORY_SENTINEL_WEI: Final[int] = 1_000_000_000
DEFAULT_INVENTORY_REFILL_COST_BPS: Final[int] = 5
DEFAULT_BRIBE_WEI: Final[int] = 100_000_000_000_000
DEFAULT_BRIBE_SHARE_BPS: Final[int] = 9_000
DEFAULT_EXECUTION_BASE_FEE_WEI: Final[int] = 200_000_000  # 0.2 Gwei
DEFAULT_BASE_FEES_GWEI_STR: Final[str] = "0.05,0.2,0.5,1.0,2.0"
DEFAULT_BASE_FEES_WEI: Final[tuple[int, ...]] = (
    50_000_000,
    200_000_000,
    500_000_000,
    1_000_000_000,
    2_000_000_000,
)
DEFAULT_SIZING_GRID_STEPS: Final[int] = 20
MIN_SIZING_GRID_STEPS: Final[int] = 4
MAX_SIZING_GRID_STEPS: Final[int] = 64

# Canonical Ethereum Mainnet pool configuration defaults.
DEFAULT_EKUBO_POOL_CONFIG_HEX: Final[str] = (
    "0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8"
)
DEFAULT_SQRT_RATIO_LIMIT_HEX: Final[str] = "0x00000000400065a8177fae27"
DEFAULT_UNIV4_FEE: Final[int] = 20_500
DEFAULT_UNIV4_TICK_SPACING: Final[int] = 205
DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96: Final[str] = "4295128740"
_UNIV4_MAX_LP_FEE: Final[int] = 1_000_000
_UNIV4_MAX_TICK_SPACING: Final[int] = 32_767
_UNIV4_MAX_SQRT_PRICE: Final[int] = (
    1_461_446_703_485_210_103_287_273_052_203_988_822_378_723_970_342
)
DEFAULT_UNIV3_SQRT_PRICE_LIMIT_X96: Final[str] = str(_UNIV4_MAX_SQRT_PRICE - 1)

STRATEGY_ATOMIC_EKUBO_SINGLE: Final[str] = "atomic_ekubo_single_0d"
STRATEGY_ATOMIC_WSTETH_TWO_HOP: Final[str] = "atomic_wsteth_two_hop_0d"
STRATEGY_ATOMIC_TRI_SPLIT: Final[str] = "atomic_tri_split_0d"
STRATEGY_INVENTORY_LIGHT: Final[str] = "inventory_light_1_23_reth_0d"
STRATEGY_INVENTORY_FULL_WHALE: Final[str] = "inventory_full_whale_0d"
WINNER_NONE_PROFITABLE: Final[str] = "none_profitable"

STRATEGY_NAMES: Final[tuple[str, ...]] = (
    STRATEGY_ATOMIC_EKUBO_SINGLE,
    STRATEGY_ATOMIC_WSTETH_TWO_HOP,
    STRATEGY_ATOMIC_TRI_SPLIT,
    STRATEGY_INVENTORY_LIGHT,
    STRATEGY_INVENTORY_FULL_WHALE,
)
ATOMIC_STRATEGY_NAMES: Final[tuple[str, ...]] = (
    STRATEGY_ATOMIC_EKUBO_SINGLE,
    STRATEGY_ATOMIC_WSTETH_TWO_HOP,
    STRATEGY_ATOMIC_TRI_SPLIT,
)
INVENTORY_STRATEGY_NAMES: Final[tuple[str, ...]] = (
    STRATEGY_INVENTORY_LIGHT,
    STRATEGY_INVENTORY_FULL_WHALE,
)

# Deterministic tie-break rank on equal net_profit_wei (prefer capital-free & simpler routes).
_STRATEGY_TIE_RANK: Final[dict[str, int]] = {
    STRATEGY_ATOMIC_EKUBO_SINGLE: 5,
    STRATEGY_ATOMIC_TRI_SPLIT: 4,
    STRATEGY_ATOMIC_WSTETH_TWO_HOP: 3,
    STRATEGY_INVENTORY_LIGHT: 2,
    STRATEGY_INVENTORY_FULL_WHALE: 1,
}

_REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[1]
_ZERO_ADDRESS: Final[str] = "0x0000000000000000000000000000000000000000"
_EKUBO_IS_TOKEN1_BIT: Final[int] = 1 << 31
_MAX_UINT32: Final[int] = (1 << 32) - 1
_MAX_UINT96: Final[int] = (1 << 96) - 1
_MAX_UINT128: Final[int] = (1 << 128) - 1
_MAX_INT128: Final[int] = (1 << 127) - 1
_DEFAULT_EXEC_GAS_LIMIT: Final[int] = 2_500_000
_ADMITTED_FEE_MULTIPLIER_BPS: Final[int] = 11_250
_MIN_TX_GAS: Final[int] = 21_000
_EST_INCREMENTAL_SPLIT_GAS: Final[int] = 65_000

_ERR_INSUFFICIENT_BURN_PROCEEDS_SELECTOR: Final[str] = (
    "0x" + keccak(b"InsufficientBurnProceeds(uint256,uint256)")[:4].hex()
)

_AUTHORITY_FLAG_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)

DISCLAIMER: Final[str] = (
    "Synthetic loopback Osaka Anvil Ethereum Mainnet-fork whale full-exit head-to-head execution "
    "drill: injects synthetic ETH collateral into RocketTokenRETH via anvil_setBalance "
    "(real_state_only: false) and executes five 0d strategies from identical evm_snapshot state "
    "using ephemeral runtime-only keys. Inventory strategies are evaluated on BOTH raw on-chain "
    "ETH redemption and live on-fork replacement-cost-adjusted net profit. Grants zero signing, "
    "broadcast, capital, or release authority."
)

_RETH_DRILL_ABI: Final[list[dict[str, Any]]] = [
    {
        "type": "function",
        "name": "balanceOf",
        "stateMutability": "view",
        "inputs": [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "transfer",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "amount", "type": "uint256"},
        ],
        "outputs": [{"name": "", "type": "bool"}],
    },
    {
        "type": "function",
        "name": "getEthValue",
        "stateMutability": "view",
        "inputs": [{"name": "_rethAmount", "type": "uint256"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "getExchangeRate",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "getTotalCollateral",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
]

_ERC20_BALANCE_ABI: Final[list[dict[str, Any]]] = [
    {
        "type": "function",
        "name": "balanceOf",
        "stateMutability": "view",
        "inputs": [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
]

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")

type SplitModeName = Literal[
    "atomic_tri_split",
    "atomic_split_ekubo_univ4",
    "atomic_split_univ4_univ3",
    "atomic_ekubo",
    "atomic_univ4",
]

_SPLIT_PATH_BY_MODE: Final[dict[SplitModeName, str]] = {
    "atomic_tri_split": "executeAtomicBurnTriSplit",
    "atomic_split_ekubo_univ4": "executeAtomicBurnEkuboUniV4Split",
    "atomic_split_univ4_univ3": "executeAtomicBurnUniV4UniV3Split",
    "atomic_ekubo": "executeAtomicBurnEkubo",
    "atomic_univ4": "executeAtomicBurnUniV4",
}


@dataclass(frozen=True, slots=True)
class AtomicVenueQuote:
    """Exact read-only ``eth_call`` quote returned by the deployed atomic executor on fork."""

    feasible: bool
    positive_spread: bool
    reth_out_wei: int
    eth_in_wei: int
    eth_redeemed_wei: int
    gross_spread_wei: int
    revert_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "feasible": self.feasible,
            "positive_spread": self.positive_spread,
            "reth_out_wei": str(self.reth_out_wei),
            "eth_in_wei": str(self.eth_in_wei),
            "eth_redeemed_wei": str(self.eth_redeemed_wei),
            "gross_spread_wei": str(self.gross_spread_wei),
            "revert_reason": self.revert_reason,
        }


@dataclass(frozen=True, slots=True)
class TriSplitSizingPlan:
    """Verified on-fork multi-venue split plan (with graceful 2-venue / 1-venue fallback)."""

    mode: SplitModeName
    path_name: str
    active_venues: tuple[str, ...]
    ekubo_reth_out_wei: int
    univ4_reth_out_wei: int
    univ3_reth_out_wei: int
    total_reth_out_wei: int
    quote: AtomicVenueQuote
    shares_bps: tuple[int, int, int]
    optimization_source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "path_name": self.path_name,
            "active_venues": list(self.active_venues),
            "ekubo_reth_out_wei": str(self.ekubo_reth_out_wei),
            "univ4_reth_out_wei": str(self.univ4_reth_out_wei),
            "univ3_reth_out_wei": str(self.univ3_reth_out_wei),
            "total_reth_out_wei": str(self.total_reth_out_wei),
            "shares_bps": {
                "ekubo": self.shares_bps[0],
                "univ4": self.shares_bps[1],
                "univ3": self.shares_bps[2],
            },
            "optimization_source": self.optimization_source,
            "quote": self.quote.to_dict(),
        }


# ---------------------------------------------------------------------------
# Pure-integer & security helpers
# ---------------------------------------------------------------------------


def _authority_flags() -> dict[str, bool]:
    return {
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _require_strict_int(
    value: object,
    name: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low}, got {value}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}, got {value}")
    return value


def _ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError(f"denominator must be > 0, got {denominator}")
    return (numerator + denominator - 1) // denominator


def _contains_float(value: object) -> bool:
    if type(value) is float:
        return True
    if isinstance(value, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(_contains_float(item) for item in value)
    return False


def _has_unlocked_nested_authority(obj: object) -> bool:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if k in _AUTHORITY_FLAG_KEYS and v is not False:
                return True
            if _has_unlocked_nested_authority(v):
                return True
        return False
    if isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(item) for item in obj)
    return False


def format_fixed_decimal(value: int, *, decimals: int, frac_digits: int) -> str:
    """Format an integer scaled by ``10**decimals`` as a decimal string using pure integers."""
    val = _require_strict_int(value, "value")
    dec = _require_strict_int(decimals, "decimals", low=0, high=36)
    frac_n = _require_strict_int(frac_digits, "frac_digits", low=0, high=36)
    neg = val < 0
    mag = -val if neg else val
    scale = 10**dec
    whole = mag // scale
    rem = mag % scale
    sign = "-" if neg else ""
    if frac_n == 0:
        return f"{sign}{whole}"
    frac = rem // (10 ** (dec - frac_n)) if frac_n <= dec else rem * (10 ** (frac_n - dec))
    return f"{sign}{whole}.{frac:0{frac_n}d}"


def format_base_fee_gwei(base_fee_wei: int) -> str:
    """Format base fee in wei as a clean decimal Gwei string without floats."""
    bf = _require_strict_int(base_fee_wei, "base_fee_wei", low=0)
    whole = bf // GWEI
    rem = bf % GWEI
    if rem == 0:
        return f"{whole}.0"
    frac_str = f"{rem:09d}".rstrip("0")
    return f"{whole}.{frac_str}"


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
        dir=parent, prefix=".tmp-whale-osaka-drill-", suffix=suffix
    ) as staged:
        staged.write(encoded)
        staged.flush()
        os.fchmod(staged.fileno(), 0o644)
        os.fsync(staged.fileno())
        os.link(staged.name, out_path)


def write_exclusive_canonical_json(out_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write canonical JSON (0644) to a new path; refuse symlinks and overwrites."""
    encoded = canonical_json(payload) + b"\n"
    _write_exclusive_bytes(out_path, encoded, label="--out", suffix=".json")


def write_exclusive_markdown(out_path: Path, content: str) -> None:
    """Atomically write UTF-8 Markdown (0644) to a new path; refuse symlinks and overwrites."""
    encoded = content.encode("utf-8")
    _write_exclusive_bytes(out_path, encoded, label="--markdown-out", suffix=".md")


# ---------------------------------------------------------------------------
# CLI & parameter validation
# ---------------------------------------------------------------------------


def parse_tri_split_shares_bps(raw: str | None) -> tuple[int, int, int] | None:
    """Parse optional ``ekubo_bps,univ4_bps,univ3_bps`` summing strictly to ``10_000``."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise TypeError(f"tri_split_shares_bps must be str or None, got {type(raw).__name__}")
    stripped = raw.strip()
    if not stripped:
        raise ValueError("tri_split_shares_bps must not be empty when provided")
    parts = [item.strip() for item in stripped.split(",")]
    if len(parts) != 3:
        raise ValueError(
            f"tri_split_shares_bps must have exactly 3 comma-separated integers "
            f"(ekubo,univ4,univ3), got {len(parts)}"
        )
    values: list[int] = []
    for label, part in zip(("ekubo", "univ4", "univ3"), parts, strict=True):
        if not part or not part.isdigit() or not part.isascii():
            raise ValueError(
                f"tri_split_shares_bps {label} must be a non-negative integer, got {part!r}"
            )
        val = int(part, 10)
        if val < 0 or val > BPS_DENOM:
            raise ValueError(f"tri_split_shares_bps {label} must be in 0..{BPS_DENOM}, got {val}")
        values.append(val)
    if sum(values) != BPS_DENOM:
        raise ValueError(f"tri_split_shares_bps must sum to {BPS_DENOM}, got {sum(values)}")
    if values[1] == 0 and values[2] > 0:
        raise ValueError(
            "tri_split_shares_bps cannot request univ3 > 0 with univ4 == 0 "
            "(OasisAtomicRethBurnExecutor routes UniV3 strictly via UniV4+UniV3 or TriSplit)"
        )
    return (values[0], values[1], values[2])


def validate_whale_drill_params(
    *,
    anvil_backend: str,
    hardfork: str,
    fork_url: str,
    fork_block: int,
    whale_deposit_eth_wei: int,
    light_inventory_cap_reth_wei: int,
    full_inventory_cap_reth_wei: int,
    inventory_sentinel_wei: int,
    inventory_refill_cost_bps: int,
    bribe_wei: int,
    bribe_share_bps: int,
    execution_base_fee_wei: int,
    base_fees_gwei: str,
    tri_split_shares_bps: str | None = None,
    sizing_grid_steps: int = DEFAULT_SIZING_GRID_STEPS,
    univ4_fee: int = DEFAULT_UNIV4_FEE,
    univ4_tick_spacing: int = DEFAULT_UNIV4_TICK_SPACING,
    univ3_pool: str = UNIV3_100_POOL_ADDRESS,
    startup_timeout_s: int = DEFAULT_STARTUP_TIMEOUT_S,
) -> dict[str, Any]:
    """Fail-closed validation of all whale-exit Osaka drill inputs before starting Anvil."""
    if anvil_backend not in ("local", "docker"):
        raise ValueError(
            f"unsupported anvil_backend: {anvil_backend!r}; expected 'local' or 'docker'"
        )
    if hardfork not in SUPPORTED_HARDFORKS:
        raise ValueError(
            f"unsupported hardfork: {hardfork!r}; expected one of {SUPPORTED_HARDFORKS}"
        )
    safe_fork_url = validate_fork_url(fork_url)
    blk = _require_strict_int(fork_block, "fork_block", low=1)
    whale_dep = _require_strict_int(
        whale_deposit_eth_wei,
        "whale_deposit_eth_wei",
        low=1,
        high=MAX_WHALE_DEPOSIT_ETH_WEI,
    )
    light_cap = _require_strict_int(
        light_inventory_cap_reth_wei,
        "light_inventory_cap_reth_wei",
        low=1,
        high=INVENTORY_RAW_FALLBACK_MAX_UINT80,
    )
    full_cap = _require_strict_int(
        full_inventory_cap_reth_wei,
        "full_inventory_cap_reth_wei",
        low=1,
        high=INVENTORY_RAW_FALLBACK_MAX_UINT80,
    )
    if full_cap < light_cap:
        raise ValueError(
            f"full_inventory_cap_reth_wei ({full_cap}) must be >= "
            f"light_inventory_cap_reth_wei ({light_cap})"
        )
    sentinel = _require_strict_int(
        inventory_sentinel_wei,
        "inventory_sentinel_wei",
        low=0,
        high=MAX_INVENTORY_SENTINEL_WEI,
    )
    refill_bps = _require_strict_int(
        inventory_refill_cost_bps,
        "inventory_refill_cost_bps",
        low=0,
        high=BPS_DENOM,
    )
    bribe_cap = min(DEFAULT_MAX_BRIBE_WEI, INVENTORY_RAW_FALLBACK_MAX_UINT64)
    bribe = _require_strict_int(bribe_wei, "bribe_wei", low=0, high=bribe_cap)
    share_bps = _require_strict_int(bribe_share_bps, "bribe_share_bps", low=0, high=BPS_DENOM)
    exec_bf = _require_strict_int(execution_base_fee_wei, "execution_base_fee_wei", low=1)
    base_fees_wei = parse_decimal_sweep(base_fees_gwei, decimals=9, name="--base-fees-gwei")
    parsed_shares = parse_tri_split_shares_bps(tri_split_shares_bps)
    grid_steps = _require_strict_int(
        sizing_grid_steps,
        "sizing_grid_steps",
        low=MIN_SIZING_GRID_STEPS,
        high=MAX_SIZING_GRID_STEPS,
    )
    v4_fee = _require_strict_int(univ4_fee, "univ4_fee", low=0, high=_UNIV4_MAX_LP_FEE)
    v4_ts = _require_strict_int(
        univ4_tick_spacing, "univ4_tick_spacing", low=1, high=_UNIV4_MAX_TICK_SPACING
    )
    v3_pool_norm = normalize_address(univ3_pool)
    if v3_pool_norm == _ZERO_ADDRESS:
        raise ValueError("univ3_pool must not be the zero address")
    timeout_s = _require_strict_int(startup_timeout_s, "startup_timeout_s", low=1, high=600)

    return {
        "anvil_backend": anvil_backend,
        "hardfork": hardfork,
        "fork_url": safe_fork_url,
        "fork_block": blk,
        "whale_deposit_eth_wei": whale_dep,
        "light_inventory_cap_reth_wei": light_cap,
        "full_inventory_cap_reth_wei": full_cap,
        "inventory_sentinel_wei": sentinel,
        "inventory_refill_cost_bps": refill_bps,
        "bribe_wei": bribe,
        "bribe_share_bps": share_bps,
        "execution_base_fee_wei": exec_bf,
        "base_fees_wei": base_fees_wei,
        "tri_split_shares_bps": parsed_shares,
        "sizing_grid_steps": grid_steps,
        "univ4_fee": v4_fee,
        "univ4_tick_spacing": v4_ts,
        "univ3_pool": v3_pool_norm,
        "startup_timeout_s": timeout_s,
    }


def _nonneg_int_arg(text: str) -> int:
    if not text or not text.isdigit() or not text.isascii():
        raise argparse.ArgumentTypeError(f"expected non-negative base-10 integer, got {text!r}")
    return int(text, 10)


def _pos_int_arg(text: str) -> int:
    val = _nonneg_int_arg(text)
    if val < 1:
        raise argparse.ArgumentTypeError(f"expected positive base-10 integer, got {text!r}")
    return val


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Head-to-head 24 ETH whale full-exit real Osaka Anvil Ethereum Mainnet-fork drill "
            "comparing 5 zero-minipool (0d) execution strategies (shadow-only, zero authority)."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("--anvil-backend", choices=("local", "docker"), default="local")
    parser.add_argument("--hardfork", choices=SUPPORTED_HARDFORKS, default=DEFAULT_HARDFORK)
    parser.add_argument("--docker-image", default=DEFAULT_DOCKER_IMAGE)
    parser.add_argument("--fork-url", default=DEFAULT_FORK_URL)
    parser.add_argument("--fork-block", type=_pos_int_arg, default=DEFAULT_FORK_BLOCK)
    parser.add_argument("--artifacts-dir", type=Path, default=DEFAULT_ARTIFACTS_DIR)
    parser.add_argument(
        "--whale-deposit-eth-wei",
        type=_pos_int_arg,
        default=DEFAULT_WHALE_DEPOSIT_ETH_WEI,
        help=(
            "Synthetic ETH collateral injected into RocketTokenRETH via anvil_setBalance "
            f"to model a 24 ETH minipool_full_exit (default: {DEFAULT_WHALE_DEPOSIT_ETH_WEI})"
        ),
    )
    parser.add_argument(
        "--light-inventory-cap-reth-wei",
        type=_pos_int_arg,
        default=DEFAULT_LIGHT_INVENTORY_CAP_RETH_WEI,
        help=(
            "Light inventory cap in rETH wei for inventory_light_1_23_reth_0d "
            f"(default: {DEFAULT_LIGHT_INVENTORY_CAP_RETH_WEI})"
        ),
    )
    parser.add_argument(
        "--full-inventory-cap-reth-wei",
        type=_pos_int_arg,
        default=DEFAULT_FULL_INVENTORY_CAP_RETH_WEI,
        help=(
            "Full whale inventory cap in rETH wei for inventory_full_whale_0d "
            f"(default: {DEFAULT_FULL_INVENTORY_CAP_RETH_WEI})"
        ),
    )
    parser.add_argument(
        "--inventory-sentinel-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_INVENTORY_SENTINEL_WEI,
        help=(
            "Warm dust sentinel configured on OasisInventoryBurnExecutor "
            f"(default: {DEFAULT_INVENTORY_SENTINEL_WEI})"
        ),
    )
    parser.add_argument(
        "--inventory-refill-cost-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_INVENTORY_REFILL_COST_BPS,
        help=(
            "Explicit refill surcharge bps added on top of best on-fork atomic replacement cost "
            f"(default: {DEFAULT_INVENTORY_REFILL_COST_BPS})"
        ),
    )
    parser.add_argument(
        "--bribe-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_BRIBE_WEI,
        help=f"Per-tx coinbase bribe used on Anvil execution (default: {DEFAULT_BRIBE_WEI})",
    )
    parser.add_argument(
        "--bribe-share-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_BRIBE_SHARE_BPS,
        help=(
            "Policy max bribe share of net profit in bps for multi-baseFee table "
            f"(default: {DEFAULT_BRIBE_SHARE_BPS})"
        ),
    )
    parser.add_argument(
        "--execution-base-fee-wei",
        type=_pos_int_arg,
        default=DEFAULT_EXECUTION_BASE_FEE_WEI,
        help=(
            "Pinned Osaka Anvil baseFeePerGas in wei for all 5 on-chain executions "
            f"(default: {DEFAULT_EXECUTION_BASE_FEE_WEI})"
        ),
    )
    parser.add_argument(
        "--base-fees-gwei",
        type=str,
        default=DEFAULT_BASE_FEES_GWEI_STR,
        help=(
            "Comma-separated base fees in decimal Gwei for pure-integer comparison table "
            f"(default: {DEFAULT_BASE_FEES_GWEI_STR})"
        ),
    )
    parser.add_argument(
        "--tri-split-shares-bps",
        type=str,
        default=None,
        help=(
            "Optional fixed comma-separated Ekubo,UniV4,UniV3 shares in bps summing to 10000 "
            "(omitting runs live on-fork marginal water-filling + refinement)"
        ),
    )
    parser.add_argument(
        "--sizing-grid-steps",
        type=_pos_int_arg,
        default=DEFAULT_SIZING_GRID_STEPS,
        help=(
            f"Per-venue grid points probed via live eth_call ({MIN_SIZING_GRID_STEPS}.."
            f"{MAX_SIZING_GRID_STEPS}, default: {DEFAULT_SIZING_GRID_STEPS})"
        ),
    )
    parser.add_argument("--univ4-fee", type=_nonneg_int_arg, default=DEFAULT_UNIV4_FEE)
    parser.add_argument(
        "--univ4-tick-spacing",
        type=_pos_int_arg,
        default=DEFAULT_UNIV4_TICK_SPACING,
    )
    parser.add_argument("--univ3-pool", type=str, default=UNIV3_100_POOL_ADDRESS)
    parser.add_argument("--startup-timeout-s", type=_pos_int_arg, default=DEFAULT_STARTUP_TIMEOUT_S)
    parser.add_argument("--no-access-list", action="store_true", default=False)
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="New output path for sealed canonical JSON report (refuses symlinks and overwrites)",
    )
    parser.add_argument(
        "--markdown-out",
        type=Path,
        default=None,
        help="Optional new output path for Markdown summary (refuses symlinks and overwrites)",
    )
    return parser


# ---------------------------------------------------------------------------
# Live on-fork read-only eth_call quoting & optimal split sizing
# ---------------------------------------------------------------------------


def _extract_revert_hex(resp: Any) -> str:
    if not isinstance(resp, dict):
        return ""
    err = resp.get("error")
    if not isinstance(err, dict):
        return ""
    raw_data: Any = err.get("data")
    if isinstance(raw_data, dict):
        raw_data = raw_data.get("data")
    if isinstance(raw_data, str) and raw_data.lower().startswith("0x"):
        return raw_data.lower()
    return ""


def probe_atomic_eth_call(
    w3: Web3,
    *,
    from_cs: str,
    to_cs: str,
    calldata: str,
    expected_reth_wei: int,
    exchange_rate_wad: int,
) -> AtomicVenueQuote:
    """Execute read-only ``eth_call`` against ``OasisAtomicRethBurnExecutor`` for exact quoting."""
    expected_q = _require_strict_int(expected_reth_wei, "expected_reth_wei", low=1)
    rate_wad = _require_strict_int(exchange_rate_wad, "exchange_rate_wad", low=1)
    expected_eth_red = (expected_q * rate_wad) // WAD
    max_rounding_wei = max(2, _ceil_div(expected_q, WAD) + 1)

    try:
        resp = w3.provider.make_request(
            RPCEndpoint("eth_call"),
            [{"from": from_cs, "to": to_cs, "data": calldata}, "latest"],
        )
    except (RuntimeError, Web3Exception, ValueError, TypeError) as exc:
        return AtomicVenueQuote(
            feasible=False,
            positive_spread=False,
            reth_out_wei=expected_q,
            eth_in_wei=0,
            eth_redeemed_wei=0,
            gross_spread_wei=0,
            revert_reason=f"RpcCallError({exc})",
        )

    if isinstance(resp, dict) and resp.get("error") is None and isinstance(resp.get("result"), str):
        raw_hex = resp["result"].removeprefix("0x")
        try:
            raw_res = bytes.fromhex(raw_hex)
        except ValueError:
            return AtomicVenueQuote(
                feasible=False,
                positive_spread=False,
                reth_out_wei=expected_q,
                eth_in_wei=0,
                eth_redeemed_wei=0,
                gross_spread_wei=0,
                revert_reason="MalformedHexReturn",
            )
        if len(raw_res) != 128:
            return AtomicVenueQuote(
                feasible=False,
                positive_spread=False,
                reth_out_wei=expected_q,
                eth_in_wei=0,
                eth_redeemed_wei=0,
                gross_spread_wei=0,
                revert_reason=f"UnexpectedReturnLength({len(raw_res)})",
            )
        reth_burned, eth_owed, eth_redeemed, _net_eth = abi_decode(
            ["uint256", "uint256", "uint256", "uint256"],
            raw_res,
        )
        reth_burned_i = int(reth_burned)
        eth_owed_i = int(eth_owed)
        eth_redeemed_i = int(eth_redeemed)
        if reth_burned_i != expected_q:
            return AtomicVenueQuote(
                feasible=False,
                positive_spread=False,
                reth_out_wei=expected_q,
                eth_in_wei=eth_owed_i,
                eth_redeemed_wei=eth_redeemed_i,
                gross_spread_wei=eth_redeemed_i - eth_owed_i,
                revert_reason=f"PartialFill({reth_burned_i}!={expected_q})",
            )
        spread = eth_redeemed_i - eth_owed_i
        return AtomicVenueQuote(
            feasible=True,
            positive_spread=spread > 0,
            reth_out_wei=reth_burned_i,
            eth_in_wei=eth_owed_i,
            eth_redeemed_wei=eth_redeemed_i,
            gross_spread_wei=spread,
            revert_reason=None,
        )

    revert_hex = _extract_revert_hex(resp)
    if (
        revert_hex.startswith(_ERR_INSUFFICIENT_BURN_PROCEEDS_SELECTOR)
        and len(revert_hex) == 2 + 8 + 128
    ):
        eth_redeemed_r, eth_owed_r = abi_decode(
            ["uint256", "uint256"],
            bytes.fromhex(revert_hex[10:]),
        )
        eth_redeemed_i = int(eth_redeemed_r)
        eth_owed_i = int(eth_owed_r)
        if abs(eth_redeemed_i - expected_eth_red) > max_rounding_wei:
            return AtomicVenueQuote(
                feasible=False,
                positive_spread=False,
                reth_out_wei=expected_q,
                eth_in_wei=eth_owed_i,
                eth_redeemed_wei=eth_redeemed_i,
                gross_spread_wei=eth_redeemed_i - eth_owed_i,
                revert_reason=(
                    f"PartialFillNegativeSpread(eth_redeemed={eth_redeemed_i}, "
                    f"expected={expected_eth_red})"
                ),
            )
        return AtomicVenueQuote(
            feasible=True,
            positive_spread=False,
            reth_out_wei=expected_q,
            eth_in_wei=eth_owed_i,
            eth_redeemed_wei=eth_redeemed_i,
            gross_spread_wei=eth_redeemed_i - eth_owed_i,
            revert_reason="InsufficientBurnProceeds",
        )
    return AtomicVenueQuote(
        feasible=False,
        positive_spread=False,
        reth_out_wei=expected_q,
        eth_in_wei=0,
        eth_redeemed_wei=0,
        gross_spread_wei=0,
        revert_reason=decode_revert_reason(revert_hex, resp),
    )


def optimize_single_venue_exact_out(
    quote_fn: Callable[[int], AtomicVenueQuote],
    *,
    max_reth_wei: int,
    grid_steps: int,
    extra_anchors: Sequence[int] = (),
) -> tuple[AtomicVenueQuote, dict[int, AtomicVenueQuote]]:
    """Find optimal exact-out ``q* <= max_reth_wei`` maximizing gross spread (pure integer)."""
    max_q = _require_strict_int(max_reth_wei, "max_reth_wei", low=1)
    steps = _require_strict_int(grid_steps, "grid_steps", low=MIN_SIZING_GRID_STEPS)

    cache: dict[int, AtomicVenueQuote] = {}

    def _eval(q: int) -> AtomicVenueQuote:
        clamped = max(1, min(q, max_q))
        cached = cache.get(clamped)
        if cached is not None:
            return cached
        res = quote_fn(clamped)
        cache[clamped] = res
        return res

    anchors_set: set[int] = {max(1, max_q // 100), max_q}
    for k in range(1, steps + 1):
        anchors_set.add(max(1, (max_q * k) // steps))
    for anchor in extra_anchors:
        if 1 <= anchor <= max_q:
            anchors_set.add(anchor)
    ordered_anchors = sorted(anchors_set)

    last_feasible_q: int | None = None
    first_infeasible_q: int | None = None
    for q in ordered_anchors:
        res = _eval(q)
        if res.feasible:
            last_feasible_q = q
        else:
            first_infeasible_q = q
            break

    # If a pool exhausted liquidity mid-grid, binary-search the feasibility frontier.
    if last_feasible_q is not None and first_infeasible_q is not None:
        lo_f = last_feasible_q
        hi_f = first_infeasible_q
        for _ in range(8):
            if hi_f - lo_f <= max(10**14, max_q // 2000):
                break
            mid = (lo_f + hi_f) // 2
            if mid <= lo_f or mid >= hi_f:
                break
            if _eval(mid).feasible:
                lo_f = mid
            else:
                hi_f = mid

    feasible_qs = sorted(q for q, v in cache.items() if v.feasible)
    if not feasible_qs:
        return _eval(ordered_anchors[0]), cache

    def _best_q() -> int:
        return max(
            (q for q, v in cache.items() if v.feasible),
            key=lambda q: (cache[q].gross_spread_wei, -q),
        )

    best_idx = feasible_qs.index(_best_q())
    lo = feasible_qs[max(0, best_idx - 1)]
    hi = feasible_qs[min(len(feasible_qs) - 1, best_idx + 1)]
    min_span = max(10**14, max_q // 2000)

    for _ in range(8):
        if hi - lo <= min_span:
            break
        m1 = lo + (hi - lo) // 3
        m2 = hi - (hi - lo) // 3
        if m1 <= lo or m2 >= hi or m1 >= m2:
            break
        q1 = _eval(m1)
        q2 = _eval(m2)
        score1 = q1.gross_spread_wei if q1.feasible else -(1 << 255)
        score2 = q2.gross_spread_wei if q2.feasible else -(1 << 255)
        if score1 >= score2:
            hi = m2
        else:
            lo = m1

    final_q = _best_q()
    return cache[final_q], cache


def _split_total_by_bps(
    total_reth_wei: int,
    shares_bps: tuple[int, int, int],
) -> tuple[int, int, int]:
    """Deterministically partition ``total_reth_wei`` into ``(q_ek, q_v4, q_v3)`` summing exact."""
    ek_bps, v4_bps, v3_bps = shares_bps
    q_ek = (total_reth_wei * ek_bps) // BPS_DENOM
    q_v4 = (total_reth_wei * v4_bps) // BPS_DENOM
    q_v3 = (total_reth_wei * v3_bps) // BPS_DENOM
    rem = total_reth_wei - (q_ek + q_v4 + q_v3)
    if rem > 0:
        if v3_bps >= v4_bps and v3_bps >= ek_bps and v3_bps > 0:
            q_v3 += rem
        elif v4_bps >= ek_bps and v4_bps > 0:
            q_v4 += rem
        else:
            q_ek += rem
    return q_ek, q_v4, q_v3


def _resolve_split_mode(
    q_ek: int,
    q_v4: int,
    q_v3: int,
) -> tuple[SplitModeName, tuple[str, ...]]:
    """Map nonzero leg sizes to the canonical ``OasisAtomicRethBurnExecutor`` entrypoint."""
    if q_ek > 0 and q_v4 > 0 and q_v3 > 0:
        return "atomic_tri_split", ("ekubo", "univ4", "univ3")
    if q_ek > 0 and q_v4 > 0 and q_v3 == 0:
        return "atomic_split_ekubo_univ4", ("ekubo", "univ4")
    if q_ek == 0 and q_v4 > 0 and q_v3 > 0:
        return "atomic_split_univ4_univ3", ("univ4", "univ3")
    if q_ek > 0 and q_v4 == 0 and q_v3 == 0:
        return "atomic_ekubo", ("ekubo",)
    if q_ek == 0 and q_v4 > 0 and q_v3 == 0:
        return "atomic_univ4", ("univ4",)
    raise ValueError(
        f"unsupported leg combination (ekubo={q_ek}, univ4={q_v4}, univ3={q_v3}); "
        "UniV3 requires a nonzero UniV4 leg"
    )


def _compute_shares_bps(q_ek: int, q_v4: int, q_v3: int) -> tuple[int, int, int]:
    total = q_ek + q_v4 + q_v3
    if total <= 0:
        return (0, 0, 0)
    ek_bps = (q_ek * BPS_DENOM) // total
    v4_bps = (q_v4 * BPS_DENOM) // total
    v3_bps = BPS_DENOM - ek_bps - v4_bps if q_v3 > 0 else 0
    if q_v3 == 0:
        rem = BPS_DENOM - ek_bps - v4_bps
        if q_v4 >= q_ek and q_v4 > 0:
            v4_bps += rem
        else:
            ek_bps += rem
    return (ek_bps, v4_bps, v3_bps)


def waterfill_convex_curves(
    *,
    ekubo_costs: Mapping[int, int],
    univ4_costs: Mapping[int, int],
    univ3_costs: Mapping[int, int],
    step_wei: int,
    max_steps: int,
    marginal_eth_value_per_step_wei: int | None,
) -> tuple[int, int, int]:
    """Pure-integer marginal water-filling over up to 3 independent venue cost grids.

    ``venue_costs[k]`` stores total ETH cost to acquire ``k * step_wei`` rETH on that venue.
    When ``marginal_eth_value_per_step_wei`` is provided (profit maximization), stops once the
    cheapest marginal step exceeds ``marginal_eth_value_per_step_wei``. When ``None`` (exact
    replacement-cost minimization), allocates exactly ``max_steps`` steps (or maximum feasible).
    """
    k_ek = 0
    k_v4 = 0
    k_v3 = 0
    curves: dict[str, Mapping[int, int]] = {
        "ekubo": ekubo_costs,
        "univ4": univ4_costs,
        "univ3": univ3_costs,
    }
    counts: dict[str, int] = {"ekubo": 0, "univ4": 0, "univ3": 0}
    _require_strict_int(step_wei, "step_wei", low=1)
    _require_strict_int(max_steps, "max_steps", low=0)

    while counts["ekubo"] + counts["univ4"] + counts["univ3"] < max_steps:
        best_venue: str | None = None
        best_marginal: int | None = None
        for venue_name in ("ekubo", "univ4", "univ3"):
            cur_k = counts[venue_name]
            next_k = cur_k + 1
            next_cost = curves[venue_name].get(next_k)
            if next_cost is None:
                continue
            prev_cost = 0 if cur_k == 0 else curves[venue_name].get(cur_k)
            if prev_cost is None:
                continue
            marginal = next_cost - prev_cost
            if marginal < 0:
                continue
            if best_marginal is None or marginal < best_marginal:
                best_marginal = marginal
                best_venue = venue_name
        if best_venue is None or best_marginal is None:
            break
        if (
            marginal_eth_value_per_step_wei is not None
            and best_marginal >= marginal_eth_value_per_step_wei
        ):
            break
        counts[best_venue] += 1

    k_ek = counts["ekubo"]
    k_v4 = counts["univ4"]
    k_v3 = counts["univ3"]
    return k_ek, k_v4, k_v3


def compute_inventory_replacement_metrics(
    *,
    eth_redeemed_wei: int,
    best_atomic_replacement_eth_cost_wei: int,
    refill_cost_bps: int,
    gas_cost_wei: int,
) -> dict[str, int]:
    """Pure-integer raw and replacement-adjusted profit metrics for inventory burns."""
    redeemed = _require_strict_int(eth_redeemed_wei, "eth_redeemed_wei", low=0)
    repl_cost = _require_strict_int(
        best_atomic_replacement_eth_cost_wei,
        "best_atomic_replacement_eth_cost_wei",
        low=0,
    )
    bps = _require_strict_int(refill_cost_bps, "refill_cost_bps", low=0, high=BPS_DENOM)
    gas_cost = _require_strict_int(gas_cost_wei, "gas_cost_wei", low=0)

    refill_surcharge = 0 if bps == 0 else _ceil_div(repl_cost * bps, BPS_DENOM)
    raw_net_profit = redeemed - gas_cost
    replacement_gross_spread = redeemed - repl_cost
    replacement_adjusted_net_0bps = replacement_gross_spread - gas_cost
    replacement_adjusted_net = replacement_gross_spread - refill_surcharge - gas_cost
    return {
        "raw_eth_redeemed_wei": redeemed,
        "raw_net_profit_wei": raw_net_profit,
        "best_atomic_replacement_eth_cost_wei": repl_cost,
        "replacement_gross_spread_wei": replacement_gross_spread,
        "refill_surcharge_wei": refill_surcharge,
        "replacement_adjusted_net_profit_0bps_wei": replacement_adjusted_net_0bps,
        "replacement_adjusted_net_profit_wei": replacement_adjusted_net,
    }


def compute_multi_base_fee_comparison(
    *,
    strategies: Mapping[str, Mapping[str, Any]],
    base_fees_wei: Sequence[int],
    bribe_share_bps: int,
    inventory_refill_cost_bps: int,
) -> list[dict[str, Any]]:
    """Compute pure-integer multi-baseFee head-to-head table across all 5 executed strategies."""
    share_bps = _require_strict_int(bribe_share_bps, "bribe_share_bps", low=0, high=BPS_DENOM)
    refill_bps = _require_strict_int(
        inventory_refill_cost_bps, "inventory_refill_cost_bps", low=0, high=BPS_DENOM
    )
    if not base_fees_wei:
        raise ValueError("base_fees_wei must be non-empty")

    rows: list[dict[str, Any]] = []
    for raw_bf in base_fees_wei:
        bf = _require_strict_int(raw_bf, "base_fee_wei", low=1)
        strat_cells: dict[str, dict[str, Any]] = {}
        net_by_strategy: dict[str, int] = {}
        executed_by_strategy: dict[str, bool] = {}

        for name in STRATEGY_NAMES:
            s_rec = strategies[name]
            executed = bool(s_rec.get("executed_on_fork") is True and s_rec.get("status") == 1)
            executed_by_strategy[name] = executed
            gas_used = int(s_rec["gas_used"]) if executed else 0
            gas_cost = gas_used * bf if executed else 0
            cap_reth = int(s_rec["capital_deployed_reth_wei"]) if executed else 0

            if name in ATOMIC_STRATEGY_NAMES:
                gross_profit = int(s_rec["gross_profit_wei"]) if executed else 0
                net_profit = gross_profit - gas_cost if executed else 0
                policy_max_bribe = (
                    (net_profit * share_bps) // BPS_DENOM if (executed and net_profit > 0) else 0
                )
                strat_cells[name] = {
                    "executed_on_fork": executed,
                    "gas_used": gas_used,
                    "gas_cost_wei": str(gas_cost),
                    "gross_profit_wei": str(gross_profit),
                    "net_profit_wei": str(net_profit),
                    "policy_max_bribe_wei": str(policy_max_bribe),
                    "capital_deployed_reth_wei": str(cap_reth),
                }
                net_by_strategy[name] = net_profit
            else:
                eth_redeemed = int(s_rec["eth_redeemed_wei"]) if executed else 0
                repl_cost = int(s_rec["best_atomic_replacement_eth_cost_wei"]) if executed else 0
                inv_metrics = (
                    compute_inventory_replacement_metrics(
                        eth_redeemed_wei=eth_redeemed,
                        best_atomic_replacement_eth_cost_wei=repl_cost,
                        refill_cost_bps=refill_bps,
                        gas_cost_wei=gas_cost,
                    )
                    if executed
                    else {
                        "raw_eth_redeemed_wei": 0,
                        "raw_net_profit_wei": 0,
                        "best_atomic_replacement_eth_cost_wei": 0,
                        "replacement_gross_spread_wei": 0,
                        "refill_surcharge_wei": 0,
                        "replacement_adjusted_net_profit_0bps_wei": 0,
                        "replacement_adjusted_net_profit_wei": 0,
                    }
                )
                net_profit = inv_metrics["replacement_adjusted_net_profit_wei"]
                policy_max_bribe = (
                    (net_profit * share_bps) // BPS_DENOM if (executed and net_profit > 0) else 0
                )
                strat_cells[name] = {
                    "executed_on_fork": executed,
                    "gas_used": gas_used,
                    "gas_cost_wei": str(gas_cost),
                    "raw_eth_redeemed_wei": str(inv_metrics["raw_eth_redeemed_wei"]),
                    "raw_net_profit_wei": str(inv_metrics["raw_net_profit_wei"]),
                    "best_atomic_replacement_eth_cost_wei": str(
                        inv_metrics["best_atomic_replacement_eth_cost_wei"]
                    ),
                    "replacement_gross_spread_wei": str(
                        inv_metrics["replacement_gross_spread_wei"]
                    ),
                    "refill_surcharge_wei": str(inv_metrics["refill_surcharge_wei"]),
                    "replacement_adjusted_net_profit_0bps_wei": str(
                        inv_metrics["replacement_adjusted_net_profit_0bps_wei"]
                    ),
                    "net_profit_wei": str(net_profit),
                    "policy_max_bribe_wei": str(policy_max_bribe),
                    "capital_deployed_reth_wei": str(cap_reth),
                }
                net_by_strategy[name] = net_profit

        profitable_all = [
            name
            for name in STRATEGY_NAMES
            if executed_by_strategy[name] and net_by_strategy[name] > 0
        ]
        if profitable_all:
            winner = max(
                profitable_all,
                key=lambda n: (net_by_strategy[n], _STRATEGY_TIE_RANK[n]),
            )
            winner_net = net_by_strategy[winner]
        else:
            winner = WINNER_NONE_PROFITABLE
            winner_net = 0

        profitable_atomic = [
            name
            for name in ATOMIC_STRATEGY_NAMES
            if executed_by_strategy[name] and net_by_strategy[name] > 0
        ]
        winner_atomic = (
            max(
                profitable_atomic,
                key=lambda n: (net_by_strategy[n], _STRATEGY_TIE_RANK[n]),
            )
            if profitable_atomic
            else WINNER_NONE_PROFITABLE
        )

        tri_vs_ekubo = (
            net_by_strategy[STRATEGY_ATOMIC_TRI_SPLIT]
            - net_by_strategy[STRATEGY_ATOMIC_EKUBO_SINGLE]
        )
        twohop_vs_ekubo = (
            net_by_strategy[STRATEGY_ATOMIC_WSTETH_TWO_HOP]
            - net_by_strategy[STRATEGY_ATOMIC_EKUBO_SINGLE]
        )
        tri_vs_inv_light = (
            net_by_strategy[STRATEGY_ATOMIC_TRI_SPLIT] - net_by_strategy[STRATEGY_INVENTORY_LIGHT]
        )
        tri_vs_inv_full = (
            net_by_strategy[STRATEGY_ATOMIC_TRI_SPLIT]
            - net_by_strategy[STRATEGY_INVENTORY_FULL_WHALE]
        )

        rows.append(
            {
                "base_fee_wei": str(bf),
                "base_fee_gwei_display": format_base_fee_gwei(bf),
                "winner_strategy": winner,
                "winner_atomic_strategy": winner_atomic,
                "winner_net_profit_wei": str(winner_net),
                "tri_split_vs_ekubo_single_net_delta_wei": str(tri_vs_ekubo),
                "wsteth_two_hop_vs_ekubo_single_net_delta_wei": str(twohop_vs_ekubo),
                "tri_split_vs_inventory_light_net_delta_wei": str(tri_vs_inv_light),
                "tri_split_vs_inventory_full_net_delta_wei": str(tri_vs_inv_full),
                "strategies": strat_cells,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# On-chain execution & receipt verification helpers
# ---------------------------------------------------------------------------


def _build_access_list_safe(
    w3: Web3,
    *,
    sender_cs: str,
    target_cs: str,
    calldata: str,
    coinbase_cs: str,
    use_access_list: bool,
) -> list[dict[str, Any]]:
    if not use_access_list:
        return []
    try:
        return _build_optimal_access_list(
            w3,
            sender_cs=sender_cs,
            target_cs=target_cs,
            calldata=calldata,
            coinbase_cs=coinbase_cs,
        )
    except RuntimeError, Web3Exception, ValueError, KeyError, TypeError, AttributeError:
        return []


def _execute_and_verify_atomic_strategy_on_w3(
    w3: Web3,
    *,
    strategy_name: str,
    path_name: str,
    active_venues: Sequence[str],
    reth_contract: Any,
    weth_contract: Any,
    wsteth_contract: Any,
    reth_cs: str,
    ekubo_cs: str,
    univ4_cs: str,
    univ3_pool_cs: str,
    wsteth_cs: str,
    atomic_executor_cs: str,
    operator: Any,
    coinbase_cs: str,
    calldata: str,
    expected_reth_burn_wei: int,
    expected_ekubo_pool_id: str | None,
    expected_univ4_pool_id: str | None,
    is_twohop: bool,
    applied_bribe_wei: int,
    execution_base_fee_wei: int,
    use_access_list: bool,
    raw_txs_out: list[str],
    extra_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute one zero-inventory atomic strategy on Osaka Anvil and verify 0-wei residuals."""
    op_cs = Web3.to_checksum_address(operator.address)
    exec_cs = Web3.to_checksum_address(normalize_address(atomic_executor_cs))
    cb_cs = Web3.to_checksum_address(normalize_address(coinbase_cs))
    calldata_bytes = len(bytes.fromhex(calldata.removeprefix("0x")))

    exec_eth_before = int(w3.eth.get_balance(exec_cs))
    exec_reth_before = int(reth_contract.functions.balanceOf(exec_cs).call())
    exec_weth_before = int(weth_contract.functions.balanceOf(exec_cs).call())
    exec_wsteth_before = int(wsteth_contract.functions.balanceOf(exec_cs).call())
    op_eth_before = int(w3.eth.get_balance(op_cs))
    cb_eth_before = int(w3.eth.get_balance(cb_cs))

    access_list = _build_access_list_safe(
        w3,
        sender_cs=op_cs,
        target_cs=exec_cs,
        calldata=calldata,
        coinbase_cs=cb_cs,
        use_access_list=use_access_list,
    )
    max_fee = max(
        (execution_base_fee_wei * _ADMITTED_FEE_MULTIPLIER_BPS) // BPS_DENOM,
        execution_base_fee_wei,
    )
    raw_bytes, raw_hex = _sign_eip1559_tx(
        operator,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=int(w3.eth.get_transaction_count(op_cs)),
        to_address=exec_cs,
        data=calldata,
        gas_limit=_DEFAULT_EXEC_GAS_LIMIT,
        max_fee_per_gas_wei=max_fee,
        max_priority_fee_per_gas_wei=0,
        access_list=access_list or None,
    )
    raw_txs_out.append(raw_hex)

    _rpc_request(w3, "anvil_setNextBlockBaseFeePerGas", [hex(execution_base_fee_wei)])
    tx_hash = w3.eth.send_raw_transaction(raw_bytes)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)
    mined_block = w3.eth.get_block(receipt["blockNumber"])

    exec_eth_after = int(w3.eth.get_balance(exec_cs))
    exec_reth_after = int(reth_contract.functions.balanceOf(exec_cs).call())
    exec_weth_after = int(weth_contract.functions.balanceOf(exec_cs).call())
    exec_wsteth_after = int(wsteth_contract.functions.balanceOf(exec_cs).call())
    op_eth_after = int(w3.eth.get_balance(op_cs))
    cb_eth_after = int(w3.eth.get_balance(cb_cs))

    status = int(receipt["status"])
    gas_used = int(receipt["gasUsed"])
    eff_gas_price = int(receipt.get("effectiveGasPrice", 0))
    block_base_fee = int(mined_block.get("baseFeePerGas", 0))
    tx_gas_fee = gas_used * eff_gas_price
    priority_tip = max(0, eff_gas_price - block_base_fee)
    bribe_paid = applied_bribe_wei if status == 1 else 0
    coinbase_delta = cb_eth_after - cb_eth_before
    coinbase_residual = coinbase_delta - (bribe_paid + gas_used * priority_tip)
    operator_residual = (op_eth_before - op_eth_after) - tx_gas_fee

    logs = list(receipt["logs"])
    all_burned = extract_all_tokens_burned_events(
        logs,
        expected_reth_address=reth_cs,
        expected_burner=atomic_executor_cs,
    )
    tokens_burned_count = len(all_burned)
    burned_evt = all_burned[0] if tokens_burned_count == 1 else None
    single_burn_ok = tokens_burned_count == 1 and burned_evt is not None
    reth_burned_actual = int(burned_evt["reth_amount_wei"]) if burned_evt is not None else 0
    eth_redeemed_actual = int(burned_evt["eth_amount_wei"]) if burned_evt is not None else 0

    active_set = set(active_venues)
    ekubo_ok = False
    ekubo_eth_owed = 0
    ekubo_reth_out = 0
    ekubo_wsteth_out = 0
    ekubo_pool_id_seen: str | None = None
    if "ekubo" in active_set:
        ek_evt = extract_ekubo_swap_event(
            logs,
            expected_ekubo_address=ekubo_cs,
            expected_sender=atomic_executor_cs,
            expected_pool_id=expected_ekubo_pool_id,
        )
        if ek_evt is not None:
            ekubo_pool_id_seen = str(ek_evt["pool_id"])
            d0 = int(ek_evt["delta0"])
            d1 = int(ek_evt["delta1"])
            if d0 > 0 and d1 < 0 and bool(ek_evt.get("pool_id_matches", True)):
                ekubo_eth_owed = d0
                if is_twohop:
                    ekubo_wsteth_out = -d1
                else:
                    ekubo_reth_out = -d1
                ekubo_ok = True

    univ4_ok = False
    univ4_eth_owed = 0
    univ4_wsteth_in = 0
    univ4_reth_out = 0
    univ4_pool_id_seen: str | None = None
    if "univ4" in active_set and expected_univ4_pool_id is not None:
        v4_evt = extract_univ4_swap_event(
            logs,
            expected_pool_manager_address=univ4_cs,
            expected_pool_id=expected_univ4_pool_id,
            expected_sender=atomic_executor_cs,
        )
        if v4_evt is not None and bool(v4_evt.get("pool_id_matches")):
            univ4_pool_id_seen = str(v4_evt["pool_id"])
            a0 = int(v4_evt["amount0"])
            a1 = int(v4_evt["amount1"])
            if a0 < 0 and a1 > 0:
                if is_twohop:
                    univ4_wsteth_in = -a0
                else:
                    univ4_eth_owed = -a0
                univ4_reth_out = a1
                univ4_ok = True

    univ3_ok = False
    univ3_weth_owed = 0
    univ3_reth_out = 0
    if "univ3" in active_set:
        v3_evt = extract_univ3_swap_event(
            logs,
            expected_pool_address=univ3_pool_cs,
            expected_sender=atomic_executor_cs,
            expected_recipient=atomic_executor_cs,
        )
        if v3_evt is not None:
            v3_a0 = int(v3_evt["amount0"])
            v3_a1 = int(v3_evt["amount1"])
            if v3_a0 < 0 and v3_a1 > 0:
                univ3_reth_out = -v3_a0
                univ3_weth_owed = v3_a1
                univ3_ok = True

    wsteth_xfer_ok = False
    wsteth_xfer_wei = 0
    wsteth_conservation_ok = False
    if is_twohop:
        xfer_evt = extract_erc20_transfer_event(
            logs,
            expected_token_address=wsteth_cs,
            expected_from=ekubo_cs,
            expected_to=univ4_cs,
        )
        if xfer_evt is not None and int(xfer_evt["amount_wei"]) > 0:
            wsteth_xfer_wei = int(xfer_evt["amount_wei"])
            wsteth_xfer_ok = True
        wsteth_conservation_ok = (
            ekubo_ok
            and univ4_ok
            and wsteth_xfer_ok
            and (ekubo_wsteth_out == wsteth_xfer_wei == univ4_wsteth_in)
        )

    all_venue_swaps_ok = (
        wsteth_conservation_ok
        if is_twohop
        else (
            ("ekubo" not in active_set or ekubo_ok)
            and ("univ4" not in active_set or univ4_ok)
            and ("univ3" not in active_set or univ3_ok)
            and len(active_set) >= 1
        )
    )
    eth_owed_total = (
        ekubo_eth_owed if is_twohop else (ekubo_eth_owed + univ4_eth_owed + univ3_weth_owed)
    )
    reth_swapped_total = (
        univ4_reth_out if is_twohop else (ekubo_reth_out + univ4_reth_out + univ3_reth_out)
    )
    gross_profit = (
        eth_redeemed_actual - eth_owed_total
        if (status == 1 and single_burn_ok and all_venue_swaps_ok)
        else 0
    )
    exec_eth_delta = exec_eth_after - exec_eth_before
    exec_eth_residual = exec_eth_delta - (gross_profit - bribe_paid) if status == 1 else 0
    log_reth_residual = (
        reth_burned_actual - reth_swapped_total if (single_burn_ok and all_venue_swaps_ok) else 0
    )
    log_eth_residual = (
        (exec_eth_delta + bribe_paid + eth_owed_total) - eth_redeemed_actual
        if (status == 1 and single_burn_ok and all_venue_swaps_ok)
        else 0
    )

    zero_inventory_start = (
        exec_eth_before == 0
        and exec_reth_before == 0
        and exec_weth_before == 0
        and exec_wsteth_before == 0
    )
    tokens_burned_matches_expected = single_burn_ok and reth_burned_actual == expected_reth_burn_wei
    zero_wei_residuals = bool(
        status == 1
        and zero_inventory_start
        and exec_reth_after == 0
        and exec_weth_after == 0
        and exec_wsteth_after == 0
        and exec_eth_residual == 0
        and coinbase_residual == 0
        and operator_residual == 0
        and log_reth_residual == 0
        and log_eth_residual == 0
        and tokens_burned_matches_expected
        and all_venue_swaps_ok
    )
    net_profit_at_exec = gross_profit - tx_gas_fee
    passed = bool(
        zero_wei_residuals and block_base_fee == execution_base_fee_wei and gross_profit > 0
    )

    record: dict[str, Any] = {
        "strategy": strategy_name,
        "kind": "atomic",
        "executed_on_fork": True,
        "execution_skipped_reason": None,
        "passed": passed,
        "path": path_name,
        "active_venues": list(active_venues),
        "executor_address": normalize_address(atomic_executor_cs),
        "tx_hash": _receipt_tx_hash_hex(receipt),
        "block_number": int(receipt["blockNumber"]),
        "status": status,
        "gas_used": gas_used,
        "calldata_bytes": calldata_bytes,
        "access_list_entries": len(access_list),
        "access_list_storage_keys": sum(len(e.get("storageKeys") or ()) for e in access_list),
        "effective_gas_price_wei": str(eff_gas_price),
        "block_base_fee_wei": str(block_base_fee),
        "tx_gas_fee_wei": str(tx_gas_fee),
        "capital_deployed_reth_wei": "0",
        "expected_reth_burn_wei": str(expected_reth_burn_wei),
        "reth_burned_wei": str(reth_burned_actual),
        "eth_owed_wei": str(eth_owed_total),
        "eth_redeemed_wei": str(eth_redeemed_actual),
        "gross_profit_wei": str(gross_profit),
        "bribe_paid_wei": str(bribe_paid),
        "net_profit_at_execution_wei": str(net_profit_at_exec),
        "executor_eth_before_wei": str(exec_eth_before),
        "executor_reth_before_wei": str(exec_reth_before),
        "executor_weth_before_wei": str(exec_weth_before),
        "executor_wsteth_before_wei": str(exec_wsteth_before),
        "executor_eth_after_wei": str(exec_eth_after),
        "executor_reth_after_wei": str(exec_reth_after),
        "executor_weth_after_wei": str(exec_weth_after),
        "executor_wsteth_after_wei": str(exec_wsteth_after),
        "residuals_wei": {
            "executor_eth": str(exec_eth_residual),
            "executor_reth": str(exec_reth_after - exec_reth_before),
            "executor_weth": str(exec_weth_after - exec_weth_before),
            "executor_wsteth": str(exec_wsteth_after - exec_wsteth_before),
            "coinbase": str(coinbase_residual),
            "operator": str(operator_residual),
            "log_eth": str(log_eth_residual),
            "log_reth": str(log_reth_residual),
        },
        "tokens_burned_event_count": tokens_burned_count,
        "single_burn_verified": single_burn_ok,
        "tokens_burned_matches_expected": tokens_burned_matches_expected,
        "all_venue_swaps_verified": all_venue_swaps_ok,
        "venue_legs": {
            "ekubo_eth_owed_wei": str(ekubo_eth_owed),
            "ekubo_reth_swapped_wei": str(ekubo_reth_out),
            "ekubo_pool_id": ekubo_pool_id_seen,
            "ekubo_swap_verified": ekubo_ok,
            "univ4_eth_owed_wei": str(univ4_eth_owed),
            "univ4_reth_swapped_wei": str(univ4_reth_out),
            "univ4_pool_id": univ4_pool_id_seen,
            "univ4_swap_verified": univ4_ok,
            "univ3_weth_owed_wei": str(univ3_weth_owed),
            "univ3_reth_swapped_wei": str(univ3_reth_out),
            "univ3_swap_verified": univ3_ok,
        },
        "zero_inventory_start": zero_inventory_start,
        "zero_wei_residuals": zero_wei_residuals,
    }
    if is_twohop:
        record["two_hop_conservation"] = {
            "wsteth_amount_unit": WSTETH_AMOUNT_UNIT,
            "ekubo_wsteth_out_wei": str(ekubo_wsteth_out),
            "wsteth_transfer_wei": str(wsteth_xfer_wei),
            "univ4_wsteth_in_wei": str(univ4_wsteth_in),
            "wsteth_transfer_verified": wsteth_xfer_ok,
            "wsteth_conservation_verified": wsteth_conservation_ok,
        }
    if extra_metadata:
        record.update(extra_metadata)
    return record


def _build_skipped_atomic_strategy(
    *,
    strategy_name: str,
    path_name: str,
    atomic_executor_cs: str,
    reason: str,
    active_venues: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "strategy": strategy_name,
        "kind": "atomic",
        "executed_on_fork": False,
        "execution_skipped_reason": reason,
        "passed": False,
        "path": path_name,
        "active_venues": list(active_venues),
        "executor_address": normalize_address(atomic_executor_cs),
        "tx_hash": None,
        "block_number": None,
        "status": None,
        "gas_used": 0,
        "calldata_bytes": 0,
        "access_list_entries": 0,
        "access_list_storage_keys": 0,
        "effective_gas_price_wei": "0",
        "block_base_fee_wei": "0",
        "tx_gas_fee_wei": "0",
        "capital_deployed_reth_wei": "0",
        "expected_reth_burn_wei": "0",
        "reth_burned_wei": "0",
        "eth_owed_wei": "0",
        "eth_redeemed_wei": "0",
        "gross_profit_wei": "0",
        "bribe_paid_wei": "0",
        "net_profit_at_execution_wei": "0",
        "executor_eth_before_wei": "0",
        "executor_reth_before_wei": "0",
        "executor_weth_before_wei": "0",
        "executor_wsteth_before_wei": "0",
        "executor_eth_after_wei": "0",
        "executor_reth_after_wei": "0",
        "executor_weth_after_wei": "0",
        "executor_wsteth_after_wei": "0",
        "residuals_wei": {
            "executor_eth": "0",
            "executor_reth": "0",
            "executor_weth": "0",
            "executor_wsteth": "0",
            "coinbase": "0",
            "operator": "0",
            "log_eth": "0",
            "log_reth": "0",
        },
        "tokens_burned_event_count": 0,
        "single_burn_verified": False,
        "tokens_burned_matches_expected": False,
        "all_venue_swaps_verified": False,
        "venue_legs": {},
        "zero_inventory_start": True,
        "zero_wei_residuals": False,
    }


def _execute_and_verify_inventory_strategy_on_w3(
    w3: Web3,
    *,
    strategy_name: str,
    reth_contract: Any,
    weth_contract: Any,
    wsteth_contract: Any,
    reth_cs: str,
    inv_executor_cs: str,
    operator: Any,
    coinbase_cs: str,
    reth_burn_wei: int,
    min_eth_out_wei: int,
    applied_bribe_wei: int,
    deadline: int,
    min_dust_sentinel_wei: int,
    execution_base_fee_wei: int,
    best_atomic_replacement_eth_cost_wei: int,
    replacement_cost_source: str,
    inventory_refill_cost_bps: int,
    use_access_list: bool,
    raw_txs_out: list[str],
) -> dict[str, Any]:
    """Execute 33B raw_fallback inventory burn on Osaka Anvil and verify 0-wei residuals."""
    op_cs = Web3.to_checksum_address(operator.address)
    inv_cs = Web3.to_checksum_address(normalize_address(inv_executor_cs))
    cb_cs = Web3.to_checksum_address(normalize_address(coinbase_cs))
    calldata_hex = encode_inventory_burn_raw_fallback_calldata(
        reth_burn_wei=reth_burn_wei,
        min_eth_out_wei=min_eth_out_wei,
        bribe_wei=applied_bribe_wei,
        deadline=deadline,
        minipools=(),
    )
    calldata_bytes = len(bytes.fromhex(calldata_hex.removeprefix("0x")))
    if calldata_bytes != INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES:
        raise RuntimeError(
            f"expected {INVENTORY_RAW_FALLBACK_0D_CALLDATA_BYTES}B raw_fallback calldata, "
            f"got {calldata_bytes}B"
        )

    inv_eth_before = int(w3.eth.get_balance(inv_cs))
    inv_reth_before = int(reth_contract.functions.balanceOf(inv_cs).call())
    inv_weth_before = int(weth_contract.functions.balanceOf(inv_cs).call())
    inv_wsteth_before = int(wsteth_contract.functions.balanceOf(inv_cs).call())
    op_eth_before = int(w3.eth.get_balance(op_cs))
    cb_eth_before = int(w3.eth.get_balance(cb_cs))

    access_list = _build_access_list_safe(
        w3,
        sender_cs=op_cs,
        target_cs=inv_cs,
        calldata=calldata_hex,
        coinbase_cs=cb_cs,
        use_access_list=use_access_list,
    )
    max_fee = max(
        (execution_base_fee_wei * _ADMITTED_FEE_MULTIPLIER_BPS) // BPS_DENOM,
        execution_base_fee_wei,
    )
    raw_bytes, raw_hex = _sign_eip1559_tx(
        operator,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=int(w3.eth.get_transaction_count(op_cs)),
        to_address=inv_cs,
        data=calldata_hex,
        gas_limit=_DEFAULT_EXEC_GAS_LIMIT,
        max_fee_per_gas_wei=max_fee,
        max_priority_fee_per_gas_wei=0,
        access_list=access_list or None,
    )
    raw_txs_out.append(raw_hex)

    _rpc_request(w3, "anvil_setNextBlockBaseFeePerGas", [hex(execution_base_fee_wei)])
    tx_hash = w3.eth.send_raw_transaction(raw_bytes)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)
    mined_block = w3.eth.get_block(receipt["blockNumber"])

    inv_eth_after = int(w3.eth.get_balance(inv_cs))
    inv_reth_after = int(reth_contract.functions.balanceOf(inv_cs).call())
    inv_weth_after = int(weth_contract.functions.balanceOf(inv_cs).call())
    inv_wsteth_after = int(wsteth_contract.functions.balanceOf(inv_cs).call())
    op_eth_after = int(w3.eth.get_balance(op_cs))
    cb_eth_after = int(w3.eth.get_balance(cb_cs))

    status = int(receipt["status"])
    gas_used = int(receipt["gasUsed"])
    eff_gas_price = int(receipt.get("effectiveGasPrice", 0))
    block_base_fee = int(mined_block.get("baseFeePerGas", 0))
    tx_gas_fee = gas_used * eff_gas_price
    priority_tip = max(0, eff_gas_price - block_base_fee)
    bribe_paid = applied_bribe_wei if status == 1 else 0

    logs = list(receipt["logs"])
    all_burned = extract_all_tokens_burned_events(
        logs,
        expected_reth_address=reth_cs,
        expected_burner=inv_executor_cs,
    )
    tokens_burned_count = len(all_burned)
    burned_evt = all_burned[0] if tokens_burned_count == 1 else None
    single_burn_ok = tokens_burned_count == 1 and burned_evt is not None
    reth_burned_actual = int(burned_evt["reth_amount_wei"]) if burned_evt is not None else 0
    eth_redeemed_actual = int(burned_evt["eth_amount_wei"]) if burned_evt is not None else 0
    tokens_burned_matches_expected = bool(
        single_burn_ok
        and reth_burned_actual == reth_burn_wei
        and eth_redeemed_actual >= min_eth_out_wei
    )

    executor_eth_residual = (inv_eth_after - inv_eth_before) - (eth_redeemed_actual - bribe_paid)
    executor_reth_residual = (inv_reth_after - inv_reth_before) + reth_burn_wei
    executor_weth_residual = inv_weth_after - inv_weth_before
    executor_wsteth_residual = inv_wsteth_after - inv_wsteth_before
    coinbase_residual = (cb_eth_after - cb_eth_before) - (bribe_paid + gas_used * priority_tip)
    operator_residual = (op_eth_before - op_eth_after) - tx_gas_fee
    dust_sentinel_preserved = bool(
        inv_reth_after >= min_dust_sentinel_wei
        and (inv_reth_before - inv_reth_after) == reth_burn_wei
    )
    zero_wei_residuals = bool(
        status == 1
        and tokens_burned_matches_expected
        and dust_sentinel_preserved
        and inv_weth_before == 0
        and inv_wsteth_before == 0
        and executor_eth_residual == 0
        and executor_reth_residual == 0
        and executor_weth_residual == 0
        and executor_wsteth_residual == 0
        and coinbase_residual == 0
        and operator_residual == 0
    )

    repl_metrics = compute_inventory_replacement_metrics(
        eth_redeemed_wei=eth_redeemed_actual,
        best_atomic_replacement_eth_cost_wei=best_atomic_replacement_eth_cost_wei,
        refill_cost_bps=inventory_refill_cost_bps,
        gas_cost_wei=tx_gas_fee,
    )
    passed = bool(zero_wei_residuals and block_base_fee == execution_base_fee_wei)

    return {
        "strategy": strategy_name,
        "kind": "inventory",
        "executed_on_fork": True,
        "execution_skipped_reason": None,
        "passed": passed,
        "path": "fallback_raw_0d",
        "active_venues": ["rocket_pool_reth_burn"],
        "executor_address": normalize_address(inv_executor_cs),
        "tx_hash": _receipt_tx_hash_hex(receipt),
        "block_number": int(receipt["blockNumber"]),
        "status": status,
        "gas_used": gas_used,
        "calldata_bytes": calldata_bytes,
        "access_list_entries": len(access_list),
        "access_list_storage_keys": sum(len(e.get("storageKeys") or ()) for e in access_list),
        "effective_gas_price_wei": str(eff_gas_price),
        "block_base_fee_wei": str(block_base_fee),
        "tx_gas_fee_wei": str(tx_gas_fee),
        "capital_deployed_reth_wei": str(reth_burned_actual),
        "expected_reth_burn_wei": str(reth_burn_wei),
        "reth_burned_wei": str(reth_burned_actual),
        "eth_redeemed_wei": str(eth_redeemed_actual),
        "bribe_paid_wei": str(bribe_paid),
        "raw_net_profit_at_execution_wei": str(repl_metrics["raw_net_profit_wei"]),
        "best_atomic_replacement_eth_cost_wei": str(
            repl_metrics["best_atomic_replacement_eth_cost_wei"]
        ),
        "replacement_cost_source": replacement_cost_source,
        "replacement_gross_spread_wei": str(repl_metrics["replacement_gross_spread_wei"]),
        "inventory_refill_cost_bps": inventory_refill_cost_bps,
        "refill_surcharge_wei": str(repl_metrics["refill_surcharge_wei"]),
        "replacement_adjusted_net_profit_0bps_at_execution_wei": str(
            repl_metrics["replacement_adjusted_net_profit_0bps_wei"]
        ),
        "replacement_adjusted_net_profit_at_execution_wei": str(
            repl_metrics["replacement_adjusted_net_profit_wei"]
        ),
        "executor_eth_before_wei": str(inv_eth_before),
        "executor_reth_before_wei": str(inv_reth_before),
        "executor_weth_before_wei": str(inv_weth_before),
        "executor_wsteth_before_wei": str(inv_wsteth_before),
        "executor_eth_after_wei": str(inv_eth_after),
        "executor_reth_after_wei": str(inv_reth_after),
        "executor_weth_after_wei": str(inv_weth_after),
        "executor_wsteth_after_wei": str(inv_wsteth_after),
        "min_dust_sentinel_wei": min_dust_sentinel_wei,
        "dust_sentinel_preserved": dust_sentinel_preserved,
        "residuals_wei": {
            "executor_eth": str(executor_eth_residual),
            "executor_reth": str(executor_reth_residual),
            "executor_weth": str(executor_weth_residual),
            "executor_wsteth": str(executor_wsteth_residual),
            "coinbase": str(coinbase_residual),
            "operator": str(operator_residual),
        },
        "tokens_burned_event_count": tokens_burned_count,
        "single_burn_verified": single_burn_ok,
        "tokens_burned_matches_expected": tokens_burned_matches_expected,
        "zero_wei_residuals": zero_wei_residuals,
    }


# ---------------------------------------------------------------------------
# End-to-end orchestration on an active loopback Anvil Web3
# ---------------------------------------------------------------------------


def _safe_max_burnable_reth_wei(
    reth_contract: Any,
    *,
    reth_eth_balance_wei: int,
    exchange_rate_wad: int,
) -> int:
    """Compute max burnable rETH wei and clamp against ``getEthValue`` rounding."""
    max_q = (reth_eth_balance_wei * WAD) // exchange_rate_wad
    if max_q <= 0:
        raise RuntimeError(
            f"computed max_burnable_reth_wei <= 0 (balance={reth_eth_balance_wei}, "
            f"rate={exchange_rate_wad})"
        )
    # Clamp at most a handful of wei if getExchangeRate truncated down relative to getEthValue.
    for _ in range(16):
        needed_eth = int(reth_contract.functions.getEthValue(max_q).call())
        if needed_eth <= reth_eth_balance_wei:
            return max_q
        overshoot_eth = needed_eth - reth_eth_balance_wei
        step_down = max(1, _ceil_div(overshoot_eth * WAD, exchange_rate_wad))
        max_q -= step_down
        if max_q <= 0:
            break
    raise RuntimeError("unable to clamp max_burnable_reth_wei below rETH ETH balance")


def run_whale_exit_osaka_drill_on_w3(
    w3: Web3,
    *,
    anvil_backend: Literal["local", "docker"],
    fork_url: str,
    hardfork: str = DEFAULT_HARDFORK,
    artifacts_dir: Path = DEFAULT_ARTIFACTS_DIR,
    reth_address: str = ROCKET_TOKEN_RETH_ADDRESS,
    ekubo_core_address: str = EKUBO_CORE_ADDRESS,
    univ4_pool_manager_address: str = UNIV4_POOL_MANAGER_ADDRESS,
    univ3_pool: str = UNIV3_100_POOL_ADDRESS,
    weth_address: str = WETH_ADDRESS,
    wsteth_address: str = WSTETH_ADDRESS,
    whale_deposit_eth_wei: int = DEFAULT_WHALE_DEPOSIT_ETH_WEI,
    light_inventory_cap_reth_wei: int = DEFAULT_LIGHT_INVENTORY_CAP_RETH_WEI,
    full_inventory_cap_reth_wei: int = DEFAULT_FULL_INVENTORY_CAP_RETH_WEI,
    inventory_sentinel_wei: int = DEFAULT_INVENTORY_SENTINEL_WEI,
    inventory_refill_cost_bps: int = DEFAULT_INVENTORY_REFILL_COST_BPS,
    bribe_wei: int = DEFAULT_BRIBE_WEI,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    execution_base_fee_wei: int = DEFAULT_EXECUTION_BASE_FEE_WEI,
    base_fees_gwei: str = DEFAULT_BASE_FEES_GWEI_STR,
    tri_split_shares_bps: str | None = None,
    sizing_grid_steps: int = DEFAULT_SIZING_GRID_STEPS,
    univ4_fee: int = DEFAULT_UNIV4_FEE,
    univ4_tick_spacing: int = DEFAULT_UNIV4_TICK_SPACING,
    use_access_list: bool = True,
    inventory_donor_candidates: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Execute the 5-strategy 24 ETH whale full-exit drill on an active loopback Anvil ``Web3``."""
    validated = validate_whale_drill_params(
        anvil_backend=anvil_backend,
        hardfork=hardfork,
        fork_url=fork_url,
        fork_block=1,
        whale_deposit_eth_wei=whale_deposit_eth_wei,
        light_inventory_cap_reth_wei=light_inventory_cap_reth_wei,
        full_inventory_cap_reth_wei=full_inventory_cap_reth_wei,
        inventory_sentinel_wei=inventory_sentinel_wei,
        inventory_refill_cost_bps=inventory_refill_cost_bps,
        bribe_wei=bribe_wei,
        bribe_share_bps=bribe_share_bps,
        execution_base_fee_wei=execution_base_fee_wei,
        base_fees_gwei=base_fees_gwei,
        tri_split_shares_bps=tri_split_shares_bps,
        sizing_grid_steps=sizing_grid_steps,
        univ4_fee=univ4_fee,
        univ4_tick_spacing=univ4_tick_spacing,
        univ3_pool=univ3_pool,
        startup_timeout_s=1,
    )

    _assert_loopback_w3_provider(w3)
    chain_id = int(w3.eth.chain_id)
    if chain_id != ETHEREUM_MAINNET_CHAIN_ID:
        raise RuntimeError(f"expected Ethereum mainnet chain_id=1 on fork, got {chain_id}")

    fork_block = w3.eth.get_block("latest")
    fork_block_number = int(fork_block["number"])
    fork_hash_raw = fork_block["hash"]
    fork_block_hash = (
        fork_hash_raw.lower()
        if isinstance(fork_hash_raw, str)
        else ("0x" + bytes(fork_hash_raw).hex())
    )
    fork_block_timestamp = int(fork_block["timestamp"])
    fork_base_fee_wei = int(fork_block.get("baseFeePerGas", 0))

    reth_cs = Web3.to_checksum_address(normalize_address(reth_address))
    ekubo_cs = Web3.to_checksum_address(normalize_address(ekubo_core_address))
    univ4_cs = Web3.to_checksum_address(normalize_address(univ4_pool_manager_address))
    univ3_pool_cs = Web3.to_checksum_address(validated["univ3_pool"])
    weth_cs = Web3.to_checksum_address(normalize_address(weth_address))
    wsteth_cs = Web3.to_checksum_address(normalize_address(wsteth_address))
    if int(normalize_address(wsteth_cs), 16) >= int(normalize_address(reth_cs), 16):
        raise ValueError("wsteth_address must be strictly less than reth_address for UniV4")

    code_map: dict[str, bytes] = {}
    for label, addr_cs in (
        ("rETH", reth_cs),
        ("Ekubo Core", ekubo_cs),
        ("Uniswap v4 PoolManager", univ4_cs),
        ("Uniswap v3 rETH/WETH pool", univ3_pool_cs),
        ("WETH9", weth_cs),
        ("wstETH", wsteth_cs),
    ):
        code = bytes(w3.eth.get_code(addr_cs))
        if not code:
            raise RuntimeError(f"{label} target {addr_cs} has empty runtime bytecode on fork")
        code_map[label] = code

    resolved_artifacts = (
        artifacts_dir if artifacts_dir.is_absolute() else _REPO_ROOT / artifacts_dir
    )
    atomic_abi, atomic_bin = load_atomic_executor_artifact(
        resolved_artifacts,
        require_split=True,
        require_v4v3_split=True,
        require_tri_split=True,
        require_wsteth_two_hop=True,
    )
    atomic_fn_names = {
        item.get("name")
        for item in atomic_abi
        if isinstance(item, Mapping) and item.get("type") == "function"
    }
    for req_packed_fn in (
        "executeAtomicBurnEkuboPacked",
        "executeAtomicBurnWstethTwoHopPacked",
    ):
        if req_packed_fn not in atomic_fn_names:
            raise ValueError(
                f"OasisAtomicRethBurnExecutor artifact missing {req_packed_fn}; rebuild contracts"
            )

    owner = Account.create()
    operator = Account.create()
    guardian = Account.create()
    treasury = Account.create()
    revenue_sink = Account.create()
    coinbase_acct = Account.create()
    if (
        len(
            {
                normalize_address(a.address)
                for a in (owner, operator, guardian, treasury, revenue_sink, coinbase_acct)
            }
        )
        != 6
    ):
        raise RuntimeError("ephemeral drill accounts must be strictly distinct")

    operator_cs = Web3.to_checksum_address(operator.address)
    coinbase_cs = Web3.to_checksum_address(coinbase_acct.address)
    _rpc_request(w3, "anvil_setBalance", [owner.address, hex(100 * WAD)])
    _rpc_request(w3, "anvil_setBalance", [operator_cs, hex(100 * WAD)])
    _rpc_request(w3, "anvil_setCoinbase", [coinbase_cs])
    _rpc_request(w3, "anvil_setBalance", [coinbase_cs, hex(10 * WAD)])

    # Inject synthetic 24 ETH minipool full-exit collateral into RocketTokenRETH.
    whale_dep: int = validated["whale_deposit_eth_wei"]
    reth_eth_before_injection = int(w3.eth.get_balance(reth_cs))
    reth_eth_after_injection = reth_eth_before_injection + whale_dep
    _rpc_request(w3, "anvil_setBalance", [reth_cs, hex(reth_eth_after_injection)])
    if int(w3.eth.get_balance(reth_cs)) != reth_eth_after_injection:
        raise RuntimeError("anvil_setBalance failed to inject synthetic whale exit collateral")

    reth_contract = w3.eth.contract(address=reth_cs, abi=_RETH_DRILL_ABI)
    weth_contract = w3.eth.contract(address=weth_cs, abi=_ERC20_BALANCE_ABI)
    wsteth_contract = w3.eth.contract(address=wsteth_cs, abi=_ERC20_BALANCE_ABI)

    exchange_rate_wad, _one_reth_eth, rate_source = _read_reth_exchange_rate_wad(
        reth_contract,
        WAD,
    )
    max_burnable_reth_wei = _safe_max_burnable_reth_wei(
        reth_contract,
        reth_eth_balance_wei=reth_eth_after_injection,
        exchange_rate_wad=exchange_rate_wad,
    )
    if max_burnable_reth_wei > _MAX_UINT96 or max_burnable_reth_wei > _MAX_INT128:
        raise RuntimeError(
            f"max_burnable_reth_wei {max_burnable_reth_wei} exceeds packed/int128 bounds"
        )

    direct_pool_config_bytes = parse_pool_config(DEFAULT_EKUBO_POOL_CONFIG_HEX)
    twohop_pool_config_bytes = parse_pool_config(DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG)
    sqrt_ratio_limit = parse_sqrt_ratio_limit(DEFAULT_SQRT_RATIO_LIMIT_HEX)
    univ4_sqrt_price_limit_x96 = parse_sqrt_price_limit_x96(DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96)
    univ3_sqrt_price_limit_x96 = parse_sqrt_price_limit_x96(
        DEFAULT_UNIV3_SQRT_PRICE_LIMIT_X96,
        name="univ3_sqrt_price_limit_x96",
    )
    v4_fee: int = validated["univ4_fee"]
    v4_ts: int = validated["univ4_tick_spacing"]

    twohop_pool_key = (
        wsteth_cs,
        reth_cs,
        DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
        Web3.to_checksum_address(_ZERO_ADDRESS),
    )
    requested_bribe: int = validated["bribe_wei"]
    target_bribe_cap = max(DEFAULT_MAX_BRIBE_WEI, requested_bribe)

    atomic_exec = deploy_atomic_executor_on_w3(
        w3,
        owner=owner,
        operator_cs=operator_cs,
        guardian_cs=Web3.to_checksum_address(guardian.address),
        treasury_cs=Web3.to_checksum_address(treasury.address),
        revenue_sink_cs=Web3.to_checksum_address(revenue_sink.address),
        reth_cs=reth_cs,
        ekubo_cs=ekubo_cs,
        univ4_cs=univ4_cs,
        wsteth_cs=wsteth_cs,
        artifacts_dir=resolved_artifacts,
        checksum_minipools=(),
        target_bribe_cap_wei=target_bribe_cap,
        twohop_pool_config_bytes=twohop_pool_config_bytes,
        twohop_pool_key=twohop_pool_key,
        atomic_allow_canonical_minipool_codehash=False,
        atomic_abi=atomic_abi,
        atomic_bin=atomic_bin,
    )
    _call_setup_fn(
        w3,
        owner,
        atomic_exec.functions.setApprovedUniV3Pool(univ3_pool_cs, weth_cs),
    )
    atomic_executor_cs = Web3.to_checksum_address(atomic_exec.address)
    if (
        int(w3.eth.get_balance(atomic_executor_cs)) != 0
        or int(reth_contract.functions.balanceOf(atomic_executor_cs).call()) != 0
        or int(weth_contract.functions.balanceOf(atomic_executor_cs).call()) != 0
        or int(wsteth_contract.functions.balanceOf(atomic_executor_cs).call()) != 0
    ):
        raise RuntimeError("atomic executor must start with 0 wei ETH/rETH/WETH/wstETH")

    inv_exec, inv_min_dust_sentinel = deploy_and_configure_inventory_executor(
        w3,
        owner=owner,
        operator_cs=operator_cs,
        guardian_cs=Web3.to_checksum_address(guardian.address),
        treasury_cs=Web3.to_checksum_address(treasury.address),
        revenue_sink_cs=Web3.to_checksum_address(revenue_sink.address),
        reth_cs=reth_cs,
        artifacts_dir=resolved_artifacts,
        checksum_minipools=(),
        target_bribe_cap_wei=target_bribe_cap,
        inventory_sentinel_wei=validated["inventory_sentinel_wei"],
        inventory_allow_canonical_minipool_codehash=False,
        require_fallback_abi=True,
    )
    inv_executor_cs = Web3.to_checksum_address(inv_exec.address)
    light_burn_wei = min(validated["light_inventory_cap_reth_wei"], max_burnable_reth_wei)
    full_burn_wei = min(validated["full_inventory_cap_reth_wei"], max_burnable_reth_wei)
    inventory_funding_reth_wei = max(light_burn_wei, full_burn_wei) + inv_min_dust_sentinel
    if int(w3.eth.get_balance(inv_executor_cs)) != 0:
        raise RuntimeError("inventory executor must start with 0 wei ETH")
    inv_donor_cs = fund_inventory_executor_reth_from_non_dex_donor(
        w3,
        reth_contract=reth_contract,
        inventory_executor_cs=inv_executor_cs,
        amount_wei=inventory_funding_reth_wei,
        donor_candidates=(
            NON_DEX_RETH_DONOR_CANDIDATES
            if inventory_donor_candidates is None
            else inventory_donor_candidates
        ),
        forbidden_dex_addresses=(ekubo_cs, univ4_cs, univ3_pool_cs),
    )

    # Capture pristine parent snapshot shared by all 5 head-to-head strategy executions.
    root_snapshot_id = _rpc_request(w3, "evm_snapshot", [])
    state_block = w3.eth.get_block("latest")
    state_block_number = int(state_block["number"])
    state_hash_raw = state_block["hash"]
    state_block_hash = (
        state_hash_raw.lower()
        if isinstance(state_hash_raw, str)
        else ("0x" + bytes(state_hash_raw).hex())
    )
    state_timestamp = int(state_block["timestamp"])
    deadline = state_timestamp + 600
    if deadline > _MAX_UINT32:
        raise RuntimeError(f"deadline {deadline} exceeds raw_fallback uint32 bound")

    expected_direct_ekubo_pool_id = derive_ekubo_pool_id(
        token0=_ZERO_ADDRESS,
        token1=reth_cs,
        pool_config=direct_pool_config_bytes,
    )
    expected_twohop_ekubo_pool_id = derive_ekubo_pool_id(
        token0=_ZERO_ADDRESS,
        token1=wsteth_cs,
        pool_config=twohop_pool_config_bytes,
    )
    expected_direct_univ4_pool_id = derive_univ4_pool_id(
        reth_address=reth_cs,
        fee=v4_fee,
        tick_spacing=v4_ts,
    )
    expected_twohop_univ4_pool_id = derive_univ4_pool_id(
        currency0=wsteth_cs,
        reth_address=reth_cs,
        fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
    )

    # ------------------------------------------------------------------
    # Live on-fork read-only eth_call quoting closures (0 wei model error)
    # ------------------------------------------------------------------
    def _quote_ekubo(q_reth: int) -> AtomicVenueQuote:
        fn = _build_atomic_contract_fn(
            atomic_exec,
            executor_mode="atomic_ekubo",
            deadline=deadline,
            reth_cs=reth_cs,
            checksum_minipools=(),
            bribe_wei=0,
            min_reth_out_wei=q_reth,
            min_net_eth_wei=0,
            pool_config_bytes=direct_pool_config_bytes,
            sqrt_ratio_limit=sqrt_ratio_limit,
            eth_swap_in_wei=-q_reth,
            skip_ahead=_EKUBO_IS_TOKEN1_BIT,
            univ4_fee=v4_fee,
            univ4_tick_spacing=v4_ts,
            univ4_amount_specified=1,
            univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
        )
        return probe_atomic_eth_call(
            w3,
            from_cs=operator_cs,
            to_cs=atomic_executor_cs,
            calldata=_encode_calldata(fn),
            expected_reth_wei=q_reth,
            exchange_rate_wad=exchange_rate_wad,
        )

    def _quote_univ4(q_reth: int) -> AtomicVenueQuote:
        fn = _build_atomic_contract_fn(
            atomic_exec,
            executor_mode="atomic_univ4",
            deadline=deadline,
            reth_cs=reth_cs,
            checksum_minipools=(),
            bribe_wei=0,
            min_reth_out_wei=q_reth,
            min_net_eth_wei=0,
            pool_config_bytes=direct_pool_config_bytes,
            sqrt_ratio_limit=sqrt_ratio_limit,
            eth_swap_in_wei=1,
            skip_ahead=0,
            univ4_fee=v4_fee,
            univ4_tick_spacing=v4_ts,
            univ4_amount_specified=q_reth,
            univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
        )
        return probe_atomic_eth_call(
            w3,
            from_cs=operator_cs,
            to_cs=atomic_executor_cs,
            calldata=_encode_calldata(fn),
            expected_reth_wei=q_reth,
            exchange_rate_wad=exchange_rate_wad,
        )

    def _quote_twohop(q_reth: int) -> AtomicVenueQuote:
        max_eth_preview = min(_MAX_UINT96, max((q_reth * exchange_rate_wad * 3) // WAD, q_reth * 4))
        fn = _build_atomic_contract_fn(
            atomic_exec,
            executor_mode="atomic_wsteth_two_hop",
            deadline=deadline,
            reth_cs=reth_cs,
            checksum_minipools=(),
            bribe_wei=0,
            min_reth_out_wei=q_reth,
            min_net_eth_wei=0,
            pool_config_bytes=direct_pool_config_bytes,
            sqrt_ratio_limit=sqrt_ratio_limit,
            eth_swap_in_wei=1,
            skip_ahead=0,
            univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
            univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
            univ4_amount_specified=1,
            univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
            wsteth_cs=wsteth_cs,
            twohop_ekubo_pool_config_bytes=twohop_pool_config_bytes,
            twohop_univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
            twohop_univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
            twohop_reth_out_wei=q_reth,
            twohop_max_eth_owed_wei=max_eth_preview,
        )
        return probe_atomic_eth_call(
            w3,
            from_cs=operator_cs,
            to_cs=atomic_executor_cs,
            calldata=_encode_calldata(fn),
            expected_reth_wei=q_reth,
            exchange_rate_wad=exchange_rate_wad,
        )

    def _quote_split_legs(
        q_ek: int,
        q_v4: int,
        q_v3: int,
    ) -> tuple[SplitModeName, tuple[str, ...], AtomicVenueQuote]:
        mode, venues = _resolve_split_mode(q_ek, q_v4, q_v3)
        total_q = q_ek + q_v4 + q_v3
        max_v3_weth = (
            min(_MAX_UINT128, max((q_v3 * exchange_rate_wad * 3) // WAD, q_v3 * 4))
            if q_v3 > 0
            else 0
        )
        fn = _build_atomic_contract_fn(
            atomic_exec,
            executor_mode=mode,
            deadline=deadline,
            reth_cs=reth_cs,
            checksum_minipools=(),
            bribe_wei=0,
            min_reth_out_wei=total_q,
            min_net_eth_wei=0,
            pool_config_bytes=direct_pool_config_bytes,
            sqrt_ratio_limit=sqrt_ratio_limit,
            eth_swap_in_wei=-q_ek if q_ek > 0 else 1,
            skip_ahead=_EKUBO_IS_TOKEN1_BIT if q_ek > 0 else 0,
            univ4_fee=v4_fee,
            univ4_tick_spacing=v4_ts,
            univ4_amount_specified=q_v4 if q_v4 > 0 else 1,
            univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
            univ3_pool_cs=univ3_pool_cs,
            univ3_reth_out_wei=q_v3,
            univ3_sqrt_price_limit_x96=univ3_sqrt_price_limit_x96,
            max_univ3_weth_in_wei=max_v3_weth,
        )
        q_res = probe_atomic_eth_call(
            w3,
            from_cs=operator_cs,
            to_cs=atomic_executor_cs,
            calldata=_encode_calldata(fn),
            expected_reth_wei=total_q,
            exchange_rate_wad=exchange_rate_wad,
        )
        return mode, venues, q_res

    grid_steps: int = validated["sizing_grid_steps"]
    exec_bf: int = validated["execution_base_fee_wei"]

    # 1. Size atomic_ekubo_single_0d and atomic_wsteth_two_hop_0d via live eth_call.
    ekubo_best_quote, ekubo_cache = optimize_single_venue_exact_out(
        _quote_ekubo,
        max_reth_wei=max_burnable_reth_wei,
        grid_steps=grid_steps,
        extra_anchors=(light_burn_wei, full_burn_wei),
    )
    twohop_best_quote, twohop_cache = optimize_single_venue_exact_out(
        _quote_twohop,
        max_reth_wei=max_burnable_reth_wei,
        grid_steps=grid_steps,
        extra_anchors=(light_burn_wei, full_burn_wei),
    )

    # 2. Probe 3-venue discrete curves (Ekubo, UniV4, UniV3) for tri-split & inventory replacement.
    step_wei = max(1, max_burnable_reth_wei // grid_steps)
    ekubo_grid_costs: dict[int, int] = {}
    univ4_grid_costs: dict[int, int] = {}
    univ3_grid_costs: dict[int, int] = {}

    for k in range(1, grid_steps + 1):
        q_k = k * step_wei
        if q_k > max_burnable_reth_wei:
            break
        eq = ekubo_cache.get(q_k) or _quote_ekubo(q_k)
        ekubo_cache[q_k] = eq
        if not eq.feasible:
            break
        ekubo_grid_costs[k] = eq.eth_in_wei

    for k in range(1, grid_steps + 1):
        q_k = k * step_wei
        if q_k > max_burnable_reth_wei:
            break
        v4q = _quote_univ4(q_k)
        if not v4q.feasible:
            break
        univ4_grid_costs[k] = v4q.eth_in_wei

    # Probe UniV3 via a tiny UniV4 anchor (exact single-wei subtraction).
    v4_anchor_q = min(10**15, max(1, step_wei // 100))
    v4_anchor_quote = _quote_univ4(v4_anchor_q)
    if v4_anchor_quote.feasible:
        for k in range(1, grid_steps + 1):
            q_k = k * step_wei
            if q_k + v4_anchor_q > max_burnable_reth_wei:
                break
            _, _, comb_q = _quote_split_legs(0, v4_anchor_q, q_k)
            if not comb_q.feasible:
                break
            v3_cost = comb_q.eth_in_wei - v4_anchor_quote.eth_in_wei
            if v3_cost <= 0:
                break
            univ3_grid_costs[k] = v3_cost

    # 3. Size atomic_tri_split_0d (explicit shares override OR live water-filling + refinement).
    explicit_shares: tuple[int, int, int] | None = validated["tri_split_shares_bps"]
    tri_plan: TriSplitSizingPlan
    if explicit_shares is not None:

        def _quote_fixed_shares(total_q: int) -> AtomicVenueQuote:
            q_ek, q_v4, q_v3 = _split_total_by_bps(total_q, explicit_shares)
            if q_ek == 0 and q_v4 == 0 and q_v3 == 0:
                return AtomicVenueQuote(
                    feasible=False,
                    positive_spread=False,
                    reth_out_wei=total_q,
                    eth_in_wei=0,
                    eth_redeemed_wei=0,
                    gross_spread_wei=0,
                    revert_reason="ZeroSplitAllocation",
                )
            _, _, res = _quote_split_legs(q_ek, q_v4, q_v3)
            return res

        best_fixed_q, _ = optimize_single_venue_exact_out(
            _quote_fixed_shares,
            max_reth_wei=max_burnable_reth_wei,
            grid_steps=grid_steps,
        )
        q_ek_f, q_v4_f, q_v3_f = _split_total_by_bps(best_fixed_q.reth_out_wei, explicit_shares)
        f_mode, f_venues, f_quote = _quote_split_legs(q_ek_f, q_v4_f, q_v3_f)
        tri_plan = TriSplitSizingPlan(
            mode=f_mode,
            path_name=_SPLIT_PATH_BY_MODE[f_mode],
            active_venues=f_venues,
            ekubo_reth_out_wei=q_ek_f,
            univ4_reth_out_wei=q_v4_f,
            univ3_reth_out_wei=q_v3_f,
            total_reth_out_wei=q_ek_f + q_v4_f + q_v3_f,
            quote=f_quote,
            shares_bps=_compute_shares_bps(q_ek_f, q_v4_f, q_v3_f),
            optimization_source="explicit_tri_split_shares_bps",
        )
    else:
        marginal_step_eth = (step_wei * exchange_rate_wad) // WAD
        k_ek, k_v4, k_v3 = waterfill_convex_curves(
            ekubo_costs=ekubo_grid_costs,
            univ4_costs=univ4_grid_costs,
            univ3_costs=univ3_grid_costs,
            step_wei=step_wei,
            max_steps=grid_steps,
            marginal_eth_value_per_step_wei=marginal_step_eth,
        )
        rem_wei = max_burnable_reth_wei - grid_steps * step_wei
        q_ek = k_ek * step_wei
        q_v4 = k_v4 * step_wei
        q_v3 = k_v3 * step_wei
        if (k_ek + k_v4 + k_v3) == grid_steps and rem_wei > 0:
            if q_v3 > 0:
                q_v3 += rem_wei
            elif q_v4 > 0:
                q_v4 += rem_wei
            elif q_ek > 0:
                q_ek += rem_wei

        candidate_triples: list[tuple[int, int, int, str]] = []
        if q_ek > 0 or q_v4 > 0 or q_v3 > 0:
            if q_v3 > 0 and q_v4 == 0:
                if v4_anchor_quote.feasible:
                    adj_ek = max(0, q_ek - v4_anchor_q) if q_ek > v4_anchor_q else q_ek
                    adj_v3 = (
                        q_v3
                        if adj_ek + v4_anchor_q + q_v3 <= max_burnable_reth_wei
                        else max(1, max_burnable_reth_wei - adj_ek - v4_anchor_q)
                    )
                    candidate_triples.append(
                        (adj_ek, v4_anchor_q, adj_v3, "live_waterfill_v4_bridge")
                    )
                if q_ek > 0:
                    candidate_triples.append((q_ek, 0, 0, "live_waterfill_ekubo_fallback"))
            else:
                candidate_triples.append((q_ek, q_v4, q_v3, "live_waterfill"))

        # Also evaluate pure 2-venue splits and 1-venue fallbacks so gas-inefficient dust legs drop.
        if q_ek > 0 and q_v4 > 0 and q_v3 > 0:
            candidate_triples.append((q_ek, q_v4, 0, "live_waterfill_ekubo_univ4"))
            candidate_triples.append((0, q_v4, q_v3, "live_waterfill_univ4_univ3"))
        if ekubo_best_quote.feasible and ekubo_best_quote.positive_spread:
            candidate_triples.append((ekubo_best_quote.reth_out_wei, 0, 0, "live_ekubo_fallback"))

        best_plan: TriSplitSizingPlan | None = None
        best_score: int | None = None

        def _evaluate_candidate(
            c_ek: int,
            c_v4: int,
            c_v3: int,
            source_tag: str,
        ) -> TriSplitSizingPlan | None:
            if c_ek + c_v4 + c_v3 <= 0 or c_ek + c_v4 + c_v3 > max_burnable_reth_wei:
                return None
            if c_v4 == 0 and c_v3 > 0:
                return None
            m_name, v_tuple, q_res = _quote_split_legs(c_ek, c_v4, c_v3)
            if not q_res.feasible:
                return None
            return TriSplitSizingPlan(
                mode=m_name,
                path_name=_SPLIT_PATH_BY_MODE[m_name],
                active_venues=v_tuple,
                ekubo_reth_out_wei=c_ek,
                univ4_reth_out_wei=c_v4,
                univ3_reth_out_wei=c_v3,
                total_reth_out_wei=c_ek + c_v4 + c_v3,
                quote=q_res,
                shares_bps=_compute_shares_bps(c_ek, c_v4, c_v3),
                optimization_source=source_tag,
            )

        for c_ek, c_v4, c_v3, tag in candidate_triples:
            plan = _evaluate_candidate(c_ek, c_v4, c_v3, tag)
            if plan is None:
                continue
            extra_legs = max(0, len(plan.active_venues) - 1)
            est_score = (
                plan.quote.gross_spread_wei - extra_legs * _EST_INCREMENTAL_SPLIT_GAS * exec_bf
            )
            if best_score is None or est_score > best_score:
                best_score = est_score
                best_plan = plan

        # Coordinate refinement (+/- half step between active legs) on the winning multi-leg plan.
        if best_plan is not None and len(best_plan.active_venues) >= 2:
            delta = max(1, step_wei // 2)
            b_ek = best_plan.ekubo_reth_out_wei
            b_v4 = best_plan.univ4_reth_out_wei
            b_v3 = best_plan.univ3_reth_out_wei
            shifts: list[tuple[int, int, int]] = []
            if b_ek > delta and b_v4 > 0:
                shifts.append((b_ek - delta, b_v4 + delta, b_v3))
            if b_v4 > delta and b_ek > 0:
                shifts.append((b_ek + delta, b_v4 - delta, b_v3))
            if b_v4 > delta and b_v3 > 0:
                shifts.append((b_ek, b_v4 - delta, b_v3 + delta))
            if b_v3 > delta and b_v4 > 0:
                shifts.append((b_ek, b_v4 + delta, b_v3 - delta))
            if b_ek > delta and b_v3 > 0:
                shifts.append((b_ek - delta, b_v4, b_v3 + delta))
            if b_v3 > delta and b_ek > 0:
                shifts.append((b_ek + delta, b_v4, b_v3 - delta))
            for s_ek, s_v4, s_v3 in shifts:
                ref_plan = _evaluate_candidate(s_ek, s_v4, s_v3, "live_waterfill_refined")
                if ref_plan is None:
                    continue
                extra_legs = max(0, len(ref_plan.active_venues) - 1)
                ref_score = (
                    ref_plan.quote.gross_spread_wei
                    - extra_legs * _EST_INCREMENTAL_SPLIT_GAS * exec_bf
                )
                if best_score is None or ref_score > best_score:
                    best_score = ref_score
                    best_plan = ref_plan

        if best_plan is None:
            fallback_q = ekubo_best_quote
            tri_plan = TriSplitSizingPlan(
                mode="atomic_ekubo",
                path_name="executeAtomicBurnEkubo",
                active_venues=("ekubo",),
                ekubo_reth_out_wei=fallback_q.reth_out_wei,
                univ4_reth_out_wei=0,
                univ3_reth_out_wei=0,
                total_reth_out_wei=fallback_q.reth_out_wei,
                quote=fallback_q,
                shares_bps=(BPS_DENOM, 0, 0),
                optimization_source="infeasible_fallback_ekubo",
            )
        else:
            tri_plan = best_plan

    # 4. Exact on-fork best atomic replacement cost for BOTH inventory sizes (apples-to-apples!).
    def _quote_best_replacement_cost(target_q: int) -> dict[str, Any]:
        candidates: list[tuple[int, str, dict[str, Any]]] = []

        eq = ekubo_cache.get(target_q) or _quote_ekubo(target_q)
        ekubo_cache[target_q] = eq
        if eq.feasible and eq.eth_in_wei > 0:
            candidates.append((eq.eth_in_wei, "atomic_ekubo_single", eq.to_dict()))

        v4q = _quote_univ4(target_q)
        if v4q.feasible and v4q.eth_in_wei > 0:
            candidates.append((v4q.eth_in_wei, "atomic_univ4_single", v4q.to_dict()))

        thq = twohop_cache.get(target_q) or _quote_twohop(target_q)
        twohop_cache[target_q] = thq
        if thq.feasible and thq.eth_in_wei > 0:
            candidates.append((thq.eth_in_wei, "atomic_wsteth_two_hop", thq.to_dict()))

        if v4_anchor_quote.feasible and target_q + v4_anchor_q <= max_burnable_reth_wei:
            _, _, v3_comb = _quote_split_legs(0, v4_anchor_q, target_q)
            if v3_comb.feasible:
                v3_only_eth = v3_comb.eth_in_wei - v4_anchor_quote.eth_in_wei
                if v3_only_eth > 0:
                    candidates.append(
                        (
                            v3_only_eth,
                            "atomic_univ3_single",
                            {
                                "feasible": True,
                                "reth_out_wei": str(target_q),
                                "eth_in_wei": str(v3_only_eth),
                                "v4_anchor_reth_wei": str(v4_anchor_q),
                                "v4_anchor_eth_wei": str(v4_anchor_quote.eth_in_wei),
                            },
                        )
                    )

        # Water-fill multi-venue replacement split summing to exact target_q.
        if tri_plan.quote.feasible and tri_plan.total_reth_out_wei == target_q:
            candidates.append(
                (
                    tri_plan.quote.eth_in_wei,
                    f"multivenue_{tri_plan.mode}",
                    tri_plan.quote.to_dict(),
                )
            )
        else:
            target_steps = target_q // step_wei
            rem_t = target_q - target_steps * step_wei
            if target_steps >= 1:
                rk_ek, rk_v4, rk_v3 = waterfill_convex_curves(
                    ekubo_costs=ekubo_grid_costs,
                    univ4_costs=univ4_grid_costs,
                    univ3_costs=univ3_grid_costs,
                    step_wei=step_wei,
                    max_steps=target_steps,
                    marginal_eth_value_per_step_wei=None,
                )
                if rk_ek + rk_v4 + rk_v3 == target_steps:
                    rq_ek = rk_ek * step_wei
                    rq_v4 = rk_v4 * step_wei
                    rq_v3 = rk_v3 * step_wei
                    if rem_t > 0:
                        if rq_v3 > 0:
                            rq_v3 += rem_t
                        elif rq_v4 > 0:
                            rq_v4 += rem_t
                        else:
                            rq_ek += rem_t
                    if not (rq_v4 == 0 and rq_v3 > 0) and (rq_ek + rq_v4 + rq_v3 == target_q):
                        rmode, _, rquote = _quote_split_legs(rq_ek, rq_v4, rq_v3)
                        if rquote.feasible and rquote.eth_in_wei > 0:
                            candidates.append(
                                (rquote.eth_in_wei, f"multivenue_{rmode}", rquote.to_dict())
                            )

        if not candidates:
            raise RuntimeError(
                f"no feasible on-fork atomic venue can quote replacement ETH cost for "
                f"{target_q} wei rETH"
            )
        best_eth, best_src, best_quote_dict = min(candidates, key=lambda item: item[0])
        return {
            "reth_amount_wei": str(target_q),
            "best_atomic_replacement_eth_cost_wei": str(best_eth),
            "replacement_cost_source": best_src,
            "best_quote": best_quote_dict,
            "venues_evaluated": len(candidates),
        }

    light_replacement = _quote_best_replacement_cost(light_burn_wei)
    full_replacement = _quote_best_replacement_cost(full_burn_wei)

    # ------------------------------------------------------------------
    # Isolated execution of all 5 strategies from IDENTICAL evm_snapshot
    # ------------------------------------------------------------------
    def _revert_to_root_snapshot() -> None:
        nonlocal root_snapshot_id
        reverted = _rpc_request(w3, "evm_revert", [root_snapshot_id])
        if not reverted:
            raise RuntimeError(f"evm_revert failed for snapshot {root_snapshot_id}")
        root_snapshot_id = _rpc_request(w3, "evm_snapshot", [])

    all_raw_txs: list[str] = []
    strategies_out: dict[str, dict[str, Any]] = {}

    # Strategy 1: atomic_ekubo_single_0d (executeAtomicBurnEkuboPacked, 100B)
    _revert_to_root_snapshot()
    if ekubo_best_quote.feasible and ekubo_best_quote.positive_spread:
        ek_bribe = (
            min(requested_bribe, ekubo_best_quote.gross_spread_wei - 1)
            if ekubo_best_quote.gross_spread_wei > 1
            else 0
        )
        ek_calldata = encode_atomic_ekubo_packed_calldata(
            pool_config=direct_pool_config_bytes,
            abs_swap_amount_wei=ekubo_best_quote.reth_out_wei,
            sqrt_ratio_limit=sqrt_ratio_limit,
            bribe_wei=ek_bribe,
            min_reth_out_wei=ekubo_best_quote.reth_out_wei,
            deadline=deadline,
            min_net_eth_after_bribe_wei=1,
            skip_ahead=0,
            minipools=(),
        )
        if len(bytes.fromhex(ek_calldata.removeprefix("0x"))) != ATOMIC_EKUBO_PACKED_CALLDATA_BYTES:
            raise RuntimeError("unexpected executeAtomicBurnEkuboPacked calldata length")
        strategies_out[STRATEGY_ATOMIC_EKUBO_SINGLE] = _execute_and_verify_atomic_strategy_on_w3(
            w3,
            strategy_name=STRATEGY_ATOMIC_EKUBO_SINGLE,
            path_name="executeAtomicBurnEkuboPacked",
            active_venues=("ekubo",),
            reth_contract=reth_contract,
            weth_contract=weth_contract,
            wsteth_contract=wsteth_contract,
            reth_cs=reth_cs,
            ekubo_cs=ekubo_cs,
            univ4_cs=univ4_cs,
            univ3_pool_cs=univ3_pool_cs,
            wsteth_cs=wsteth_cs,
            atomic_executor_cs=atomic_executor_cs,
            operator=operator,
            coinbase_cs=coinbase_cs,
            calldata=ek_calldata,
            expected_reth_burn_wei=ekubo_best_quote.reth_out_wei,
            expected_ekubo_pool_id=expected_direct_ekubo_pool_id,
            expected_univ4_pool_id=None,
            is_twohop=False,
            applied_bribe_wei=ek_bribe,
            execution_base_fee_wei=exec_bf,
            use_access_list=use_access_list,
            raw_txs_out=all_raw_txs,
        )
    else:
        strategies_out[STRATEGY_ATOMIC_EKUBO_SINGLE] = _build_skipped_atomic_strategy(
            strategy_name=STRATEGY_ATOMIC_EKUBO_SINGLE,
            path_name="executeAtomicBurnEkuboPacked",
            atomic_executor_cs=atomic_executor_cs,
            reason=ekubo_best_quote.revert_reason or "no_positive_spread_on_fork",
            active_venues=("ekubo",),
        )

    # Strategy 2: atomic_wsteth_two_hop_0d (executeAtomicBurnWstethTwoHopPacked, 164B)
    _revert_to_root_snapshot()
    if twohop_best_quote.feasible and twohop_best_quote.positive_spread:
        th_bribe = (
            min(requested_bribe, twohop_best_quote.gross_spread_wei - 1)
            if twohop_best_quote.gross_spread_wei > 1
            else 0
        )
        th_calldata = encode_atomic_wsteth_two_hop_packed_calldata(
            ekubo_pool_config=twohop_pool_config_bytes,
            intermediate_token=wsteth_cs,
            univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
            univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
            ekubo_skip_ahead=0,
            reth_out_wei=twohop_best_quote.reth_out_wei,
            ekubo_sqrt_ratio_limit=sqrt_ratio_limit,
            bribe_wei=th_bribe,
            max_eth_owed_wei=twohop_best_quote.eth_in_wei,
            min_reth_out_wei=twohop_best_quote.reth_out_wei,
            deadline=deadline,
            univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
            min_net_eth_after_bribe_wei=1,
            univ4_hooks=_ZERO_ADDRESS,
            minipools=(),
            reth_address=reth_cs,
        )
        if (
            len(bytes.fromhex(th_calldata.removeprefix("0x")))
            != ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
        ):
            raise RuntimeError("unexpected executeAtomicBurnWstethTwoHopPacked calldata length")
        strategies_out[STRATEGY_ATOMIC_WSTETH_TWO_HOP] = _execute_and_verify_atomic_strategy_on_w3(
            w3,
            strategy_name=STRATEGY_ATOMIC_WSTETH_TWO_HOP,
            path_name="executeAtomicBurnWstethTwoHopPacked",
            active_venues=("ekubo", "univ4"),
            reth_contract=reth_contract,
            weth_contract=weth_contract,
            wsteth_contract=wsteth_contract,
            reth_cs=reth_cs,
            ekubo_cs=ekubo_cs,
            univ4_cs=univ4_cs,
            univ3_pool_cs=univ3_pool_cs,
            wsteth_cs=wsteth_cs,
            atomic_executor_cs=atomic_executor_cs,
            operator=operator,
            coinbase_cs=coinbase_cs,
            calldata=th_calldata,
            expected_reth_burn_wei=twohop_best_quote.reth_out_wei,
            expected_ekubo_pool_id=expected_twohop_ekubo_pool_id,
            expected_univ4_pool_id=expected_twohop_univ4_pool_id,
            is_twohop=True,
            applied_bribe_wei=th_bribe,
            execution_base_fee_wei=exec_bf,
            use_access_list=use_access_list,
            raw_txs_out=all_raw_txs,
        )
    else:
        strategies_out[STRATEGY_ATOMIC_WSTETH_TWO_HOP] = _build_skipped_atomic_strategy(
            strategy_name=STRATEGY_ATOMIC_WSTETH_TWO_HOP,
            path_name="executeAtomicBurnWstethTwoHopPacked",
            atomic_executor_cs=atomic_executor_cs,
            reason=twohop_best_quote.revert_reason or "no_positive_spread_on_fork",
            active_venues=("ekubo", "univ4"),
        )

    # Strategy 3: atomic_tri_split_0d (executeAtomicBurnTriSplit or clean fallback)
    _revert_to_root_snapshot()
    if tri_plan.quote.feasible and tri_plan.quote.positive_spread:
        tri_bribe = (
            min(requested_bribe, tri_plan.quote.gross_spread_wei - 1)
            if tri_plan.quote.gross_spread_wei > 1
            else 0
        )
        max_v3_weth_exec = (
            min(
                _MAX_UINT128,
                max(
                    (tri_plan.univ3_reth_out_wei * exchange_rate_wad * 2) // WAD,
                    tri_plan.quote.eth_in_wei,
                ),
            )
            if tri_plan.univ3_reth_out_wei > 0
            else 0
        )
        tri_fn = _build_atomic_contract_fn(
            atomic_exec,
            executor_mode=tri_plan.mode,
            deadline=deadline,
            reth_cs=reth_cs,
            checksum_minipools=(),
            bribe_wei=tri_bribe,
            min_reth_out_wei=tri_plan.total_reth_out_wei,
            min_net_eth_wei=1,
            pool_config_bytes=direct_pool_config_bytes,
            sqrt_ratio_limit=sqrt_ratio_limit,
            eth_swap_in_wei=-tri_plan.ekubo_reth_out_wei if tri_plan.ekubo_reth_out_wei > 0 else 1,
            skip_ahead=_EKUBO_IS_TOKEN1_BIT if tri_plan.ekubo_reth_out_wei > 0 else 0,
            univ4_fee=v4_fee,
            univ4_tick_spacing=v4_ts,
            univ4_amount_specified=(
                tri_plan.univ4_reth_out_wei if tri_plan.univ4_reth_out_wei > 0 else 1
            ),
            univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
            univ3_pool_cs=univ3_pool_cs,
            univ3_reth_out_wei=tri_plan.univ3_reth_out_wei,
            univ3_sqrt_price_limit_x96=univ3_sqrt_price_limit_x96,
            max_univ3_weth_in_wei=max_v3_weth_exec,
        )
        strategies_out[STRATEGY_ATOMIC_TRI_SPLIT] = _execute_and_verify_atomic_strategy_on_w3(
            w3,
            strategy_name=STRATEGY_ATOMIC_TRI_SPLIT,
            path_name=tri_plan.path_name,
            active_venues=tri_plan.active_venues,
            reth_contract=reth_contract,
            weth_contract=weth_contract,
            wsteth_contract=wsteth_contract,
            reth_cs=reth_cs,
            ekubo_cs=ekubo_cs,
            univ4_cs=univ4_cs,
            univ3_pool_cs=univ3_pool_cs,
            wsteth_cs=wsteth_cs,
            atomic_executor_cs=atomic_executor_cs,
            operator=operator,
            coinbase_cs=coinbase_cs,
            calldata=_encode_calldata(tri_fn),
            expected_reth_burn_wei=tri_plan.total_reth_out_wei,
            expected_ekubo_pool_id=(
                expected_direct_ekubo_pool_id if "ekubo" in tri_plan.active_venues else None
            ),
            expected_univ4_pool_id=(
                expected_direct_univ4_pool_id if "univ4" in tri_plan.active_venues else None
            ),
            is_twohop=False,
            applied_bribe_wei=tri_bribe,
            execution_base_fee_wei=exec_bf,
            use_access_list=use_access_list,
            raw_txs_out=all_raw_txs,
            extra_metadata={
                "tri_split_mode": tri_plan.mode,
                "tri_split_shares_bps": {
                    "ekubo": tri_plan.shares_bps[0],
                    "univ4": tri_plan.shares_bps[1],
                    "univ3": tri_plan.shares_bps[2],
                },
                "tri_split_optimization_source": tri_plan.optimization_source,
            },
        )
    else:
        strategies_out[STRATEGY_ATOMIC_TRI_SPLIT] = _build_skipped_atomic_strategy(
            strategy_name=STRATEGY_ATOMIC_TRI_SPLIT,
            path_name=tri_plan.path_name,
            atomic_executor_cs=atomic_executor_cs,
            reason=tri_plan.quote.revert_reason or "no_positive_spread_on_fork",
            active_venues=tri_plan.active_venues,
        )

    # Strategy 4: inventory_light_1_23_reth_0d (33B raw_fallback)
    _revert_to_root_snapshot()
    light_expected_eth = int(reth_contract.functions.getEthValue(light_burn_wei).call())
    light_bribe = min(requested_bribe, light_expected_eth)
    strategies_out[STRATEGY_INVENTORY_LIGHT] = _execute_and_verify_inventory_strategy_on_w3(
        w3,
        strategy_name=STRATEGY_INVENTORY_LIGHT,
        reth_contract=reth_contract,
        weth_contract=weth_contract,
        wsteth_contract=wsteth_contract,
        reth_cs=reth_cs,
        inv_executor_cs=inv_executor_cs,
        operator=operator,
        coinbase_cs=coinbase_cs,
        reth_burn_wei=light_burn_wei,
        min_eth_out_wei=light_expected_eth,
        applied_bribe_wei=light_bribe,
        deadline=deadline,
        min_dust_sentinel_wei=inv_min_dust_sentinel,
        execution_base_fee_wei=exec_bf,
        best_atomic_replacement_eth_cost_wei=int(
            light_replacement["best_atomic_replacement_eth_cost_wei"]
        ),
        replacement_cost_source=str(light_replacement["replacement_cost_source"]),
        inventory_refill_cost_bps=validated["inventory_refill_cost_bps"],
        use_access_list=use_access_list,
        raw_txs_out=all_raw_txs,
    )

    # Strategy 5: inventory_full_whale_0d (33B raw_fallback)
    _revert_to_root_snapshot()
    full_expected_eth = int(reth_contract.functions.getEthValue(full_burn_wei).call())
    full_bribe = min(requested_bribe, full_expected_eth)
    strategies_out[STRATEGY_INVENTORY_FULL_WHALE] = _execute_and_verify_inventory_strategy_on_w3(
        w3,
        strategy_name=STRATEGY_INVENTORY_FULL_WHALE,
        reth_contract=reth_contract,
        weth_contract=weth_contract,
        wsteth_contract=wsteth_contract,
        reth_cs=reth_cs,
        inv_executor_cs=inv_executor_cs,
        operator=operator,
        coinbase_cs=coinbase_cs,
        reth_burn_wei=full_burn_wei,
        min_eth_out_wei=full_expected_eth,
        applied_bribe_wei=full_bribe,
        deadline=deadline,
        min_dust_sentinel_wei=inv_min_dust_sentinel,
        execution_base_fee_wei=exec_bf,
        best_atomic_replacement_eth_cost_wei=int(
            full_replacement["best_atomic_replacement_eth_cost_wei"]
        ),
        replacement_cost_source=str(full_replacement["replacement_cost_source"]),
        inventory_refill_cost_bps=validated["inventory_refill_cost_bps"],
        use_access_list=use_access_list,
        raw_txs_out=all_raw_txs,
    )

    # ------------------------------------------------------------------
    # Multi-baseFee comparison table & sealed report assembly
    # ------------------------------------------------------------------
    base_fees_wei: tuple[int, ...] = validated["base_fees_wei"]
    multi_bf_table = compute_multi_base_fee_comparison(
        strategies=strategies_out,
        base_fees_wei=base_fees_wei,
        bribe_share_bps=validated["bribe_share_bps"],
        inventory_refill_cost_bps=validated["inventory_refill_cost_bps"],
    )

    executed_count = sum(1 for n in STRATEGY_NAMES if strategies_out[n]["executed_on_fork"])
    passed_count = sum(1 for n in STRATEGY_NAMES if strategies_out[n]["passed"])
    all_strategies_passed = passed_count == len(STRATEGY_NAMES)
    all_zero_wei_residuals = all(strategies_out[n]["zero_wei_residuals"] for n in STRATEGY_NAMES)
    all_single_burn = all(strategies_out[n]["single_burn_verified"] for n in STRATEGY_NAMES)
    all_invariants_passed = bool(
        all_strategies_passed and all_zero_wei_residuals and all_single_burn
    )
    tri_beats_ekubo_all = all(
        int(row["tri_split_vs_ekubo_single_net_delta_wei"]) > 0 for row in multi_bf_table
    )
    tri_beats_inv_light_all = all(
        int(row["tri_split_vs_inventory_light_net_delta_wei"]) > 0 for row in multi_bf_table
    )

    report: dict[str, Any] = {
        "schema": DRILL_SCHEMA,
        "generated_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "disclaimer": DISCLAIMER,
        "real_state_only": False,
        "synthetic_whale_exit_deposit_wei": str(whale_dep),
        "raw_signed_tx_redacted": True,
        "all_strategies_passed": all_strategies_passed,
        "all_invariants_passed": all_invariants_passed,
        **_authority_flags(),
        "fork_provenance": {
            "anvil_backend": anvil_backend,
            "hardfork": validated["hardfork"],
            "fork_url_redacted": redact_url_for_log(validated["fork_url"]),
            "chain_id": chain_id,
            "fork_block_number": fork_block_number,
            "fork_block_hash": fork_block_hash,
            "fork_block_timestamp": fork_block_timestamp,
            "fork_base_fee_wei": str(fork_base_fee_wei),
            "state_block_number": state_block_number,
            "state_block_hash": state_block_hash,
            "state_timestamp": state_timestamp,
            "execution_base_fee_wei": str(exec_bf),
            "reth_address": normalize_address(reth_cs),
            "reth_code_sha256": sha256_hex(code_map["rETH"]),
            "ekubo_core_address": normalize_address(ekubo_cs),
            "ekubo_code_sha256": sha256_hex(code_map["Ekubo Core"]),
            "univ4_pool_manager_address": normalize_address(univ4_cs),
            "univ4_code_sha256": sha256_hex(code_map["Uniswap v4 PoolManager"]),
            "univ3_pool_address": normalize_address(univ3_pool_cs),
            "univ3_code_sha256": sha256_hex(code_map["Uniswap v3 rETH/WETH pool"]),
            "weth_address": normalize_address(weth_cs),
            "weth_code_sha256": sha256_hex(code_map["WETH9"]),
            "wsteth_address": normalize_address(wsteth_cs),
            "wsteth_code_sha256": sha256_hex(code_map["wstETH"]),
            "atomic_executor_address": normalize_address(atomic_executor_cs),
            "inventory_executor_address": normalize_address(inv_executor_cs),
            "inventory_reth_donor_address": normalize_address(inv_donor_cs),
            "inventory_funding_reth_wei": str(inventory_funding_reth_wei),
            "inventory_min_dust_sentinel_wei": inv_min_dust_sentinel,
            "reth_eth_balance_before_injection_wei": str(reth_eth_before_injection),
            "synthetic_whale_exit_deposit_wei": str(whale_dep),
            "reth_eth_balance_after_injection_wei": str(reth_eth_after_injection),
            "exchange_rate_wad": str(exchange_rate_wad),
            "exchange_rate_source": rate_source,
            "max_burnable_reth_wei": str(max_burnable_reth_wei),
            "light_inventory_cap_reth_wei": str(validated["light_inventory_cap_reth_wei"]),
            "full_inventory_cap_reth_wei": str(validated["full_inventory_cap_reth_wei"]),
            "inventory_refill_cost_bps": validated["inventory_refill_cost_bps"],
            "bribe_wei": str(requested_bribe),
            "bribe_share_bps": validated["bribe_share_bps"],
            "base_fees_wei": [str(bf) for bf in base_fees_wei],
            "tri_split_shares_bps_override": (
                None
                if explicit_shares is None
                else {
                    "ekubo": explicit_shares[0],
                    "univ4": explicit_shares[1],
                    "univ3": explicit_shares[2],
                }
            ),
            "sizing_grid_steps": grid_steps,
        },
        "sizing_quotes": {
            STRATEGY_ATOMIC_EKUBO_SINGLE: ekubo_best_quote.to_dict(),
            STRATEGY_ATOMIC_WSTETH_TWO_HOP: twohop_best_quote.to_dict(),
            STRATEGY_ATOMIC_TRI_SPLIT: tri_plan.to_dict(),
            "inventory_light_replacement": light_replacement,
            "inventory_full_whale_replacement": full_replacement,
        },
        "strategies": strategies_out,
        "multi_base_fee_comparison": multi_bf_table,
        "summary": {
            "all_strategies_passed": all_strategies_passed,
            "all_invariants_passed": all_invariants_passed,
            "strategies_executed_count": executed_count,
            "strategies_passed_count": passed_count,
            "all_zero_wei_residuals": all_zero_wei_residuals,
            "all_single_tokens_burned_verified": all_single_burn,
            "tri_split_active_entrypoint": tri_plan.path_name,
            "tri_split_active_venues": list(tri_plan.active_venues),
            "tri_split_beats_ekubo_single_all_base_fees": tri_beats_ekubo_all,
            "tri_split_beats_inventory_light_all_base_fees": tri_beats_inv_light_all,
            "gas_used_by_strategy": {n: int(strategies_out[n]["gas_used"]) for n in STRATEGY_NAMES},
            "calldata_bytes_by_strategy": {
                n: int(strategies_out[n]["calldata_bytes"]) for n in STRATEGY_NAMES
            },
            "reth_burned_wei_by_strategy": {
                n: str(strategies_out[n]["reth_burned_wei"]) for n in STRATEGY_NAMES
            },
            "capital_deployed_reth_wei_by_strategy": {
                n: str(strategies_out[n]["capital_deployed_reth_wei"]) for n in STRATEGY_NAMES
            },
            "winners_by_base_fee_wei": {
                str(row["base_fee_wei"]): str(row["winner_strategy"]) for row in multi_bf_table
            },
            **_authority_flags(),
        },
    }

    _assert_no_floats(report)
    canonical_body = canonical_json(report)
    _assert_no_raw_tx_leak(canonical_body, tuple(all_raw_txs))
    report["report_sha256"] = sha256_hex(canonical_body)
    return report


# ---------------------------------------------------------------------------
# Fail-closed report verifier & pure-integer Markdown renderer
# ---------------------------------------------------------------------------


def _is_dec_str(value: object, *, pattern: re.Pattern[str]) -> bool:
    return type(value) is str and bool(pattern.match(value))


def verify_whale_exit_osaka_drill_report(payload: object) -> bool:
    """Fail-closed verify seal, authority locks, pure-integer accounting & cross-table parity."""
    if not isinstance(payload, Mapping):
        return False
    if _contains_float(payload):
        return False
    if _has_unlocked_nested_authority(payload):
        return False
    if payload.get("schema") != DRILL_SCHEMA:
        return False
    if payload.get("shadow_only") is not True:
        return False
    if payload.get("real_state_only") is not False:
        return False
    if payload.get("raw_signed_tx_redacted") is not True:
        return False
    for flag in _AUTHORITY_FLAG_KEYS:
        if payload.get(flag) is not False:
            return False

    digest = payload.get("report_sha256")
    if type(digest) is not str or not _SHA256_RE.match(digest):
        return False
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != digest:
        return False

    if not _is_dec_str(payload.get("synthetic_whale_exit_deposit_wei"), pattern=_POS_DEC_RE):
        return False
    top_whale_dep = int(payload["synthetic_whale_exit_deposit_wei"])

    prov = payload.get("fork_provenance")
    if not isinstance(prov, Mapping):
        return False
    if prov.get("chain_id") != ETHEREUM_MAINNET_CHAIN_ID:
        return False
    if prov.get("hardfork") not in SUPPORTED_HARDFORKS:
        return False
    if not _is_dec_str(prov.get("synthetic_whale_exit_deposit_wei"), pattern=_POS_DEC_RE):
        return False
    if int(prov["synthetic_whale_exit_deposit_wei"]) != top_whale_dep:
        return False
    for dec_key in (
        "reth_eth_balance_before_injection_wei",
        "reth_eth_balance_after_injection_wei",
        "exchange_rate_wad",
        "max_burnable_reth_wei",
        "light_inventory_cap_reth_wei",
        "full_inventory_cap_reth_wei",
        "execution_base_fee_wei",
        "inventory_funding_reth_wei",
    ):
        if not _is_dec_str(prov.get(dec_key), pattern=_NONNEG_DEC_RE):
            return False
    bal_before = int(prov["reth_eth_balance_before_injection_wei"])
    bal_after = int(prov["reth_eth_balance_after_injection_wei"])
    if bal_after != bal_before + top_whale_dep:
        return False
    ex_rate = int(prov["exchange_rate_wad"])
    max_burn = int(prov["max_burnable_reth_wei"])
    if ex_rate <= 0 or max_burn <= 0 or max_burn > (bal_after * WAD) // ex_rate:
        return False
    for sha_key in (
        "reth_code_sha256",
        "ekubo_code_sha256",
        "univ4_code_sha256",
        "univ3_code_sha256",
        "weth_code_sha256",
        "wsteth_code_sha256",
    ):
        val = prov.get(sha_key)
        if type(val) is not str or not _SHA256_RE.match(val):
            return False
    for hash_key in ("fork_block_hash", "state_block_hash"):
        val = prov.get(hash_key)
        if type(val) is not str or not _HASH32_RE.match(val):
            return False
    for addr_key in (
        "reth_address",
        "ekubo_core_address",
        "univ4_pool_manager_address",
        "univ3_pool_address",
        "weth_address",
        "wsteth_address",
        "atomic_executor_address",
        "inventory_executor_address",
        "inventory_reth_donor_address",
    ):
        val = prov.get(addr_key)
        if type(val) is not str or not _LOWER_ADDR_RE.match(val):
            return False

    refill_bps = prov.get("inventory_refill_cost_bps")
    bribe_share_bps = prov.get("bribe_share_bps")
    if type(refill_bps) is not int or not (0 <= refill_bps <= BPS_DENOM):
        return False
    if type(bribe_share_bps) is not int or not (0 <= bribe_share_bps <= BPS_DENOM):
        return False

    raw_base_fees = prov.get("base_fees_wei")
    if not isinstance(raw_base_fees, list) or not raw_base_fees:
        return False
    base_fees_ints: list[int] = []
    for item in raw_base_fees:
        if not _is_dec_str(item, pattern=_POS_DEC_RE):
            return False
        base_fees_ints.append(int(item))
    if base_fees_ints != sorted(set(base_fees_ints)):
        return False

    for int_key in ("fork_block_number", "state_block_number"):
        blk_val = prov.get(int_key)
        if type(blk_val) is not int or blk_val < 1:
            return False
    sentinel_val = prov.get("inventory_min_dust_sentinel_wei")
    if type(sentinel_val) is not int or not (0 <= sentinel_val <= MAX_INVENTORY_SENTINEL_WEI):
        return False
    sizing_quotes = payload.get("sizing_quotes")
    if not isinstance(sizing_quotes, Mapping):
        return False
    expected_quote_keys = {
        STRATEGY_ATOMIC_EKUBO_SINGLE,
        STRATEGY_ATOMIC_WSTETH_TWO_HOP,
        STRATEGY_ATOMIC_TRI_SPLIT,
        "inventory_light_replacement",
        "inventory_full_whale_replacement",
    }
    if set(sizing_quotes.keys()) != expected_quote_keys:
        return False

    strategies = payload.get("strategies")
    if not isinstance(strategies, Mapping):
        return False
    if set(strategies.keys()) != set(STRATEGY_NAMES):
        return False

    for name in STRATEGY_NAMES:
        rec = strategies[name]
        if not isinstance(rec, Mapping):
            return False
        if rec.get("strategy") != name:
            return False
        executed = rec.get("executed_on_fork")
        passed = rec.get("passed")
        if type(executed) is not bool or type(passed) is not bool:
            return False
        expected_kind = "atomic" if name in ATOMIC_STRATEGY_NAMES else "inventory"
        if rec.get("kind") != expected_kind:
            return False
        if not _is_dec_str(rec.get("capital_deployed_reth_wei"), pattern=_NONNEG_DEC_RE):
            return False
        if not _is_dec_str(rec.get("reth_burned_wei"), pattern=_NONNEG_DEC_RE):
            return False
        if not _is_dec_str(rec.get("eth_redeemed_wei"), pattern=_NONNEG_DEC_RE):
            return False
        if not _is_dec_str(rec.get("tx_gas_fee_wei"), pattern=_NONNEG_DEC_RE):
            return False
        gas_used = rec.get("gas_used")
        calldata_bytes = rec.get("calldata_bytes")
        al_entries = rec.get("access_list_entries")
        if (
            type(gas_used) is not int
            or type(calldata_bytes) is not int
            or type(al_entries) is not int
        ):
            return False
        if al_entries < 0:
            return False

        if executed:
            tx_h = rec.get("tx_hash")
            if type(tx_h) is not str or not _HASH32_RE.match(tx_h):
                return False
            if type(rec.get("status")) is not int or rec["status"] not in (0, 1):
                return False
            if gas_used < _MIN_TX_GAS or calldata_bytes < 4:
                return False
            reth_burned = int(rec["reth_burned_wei"])
            eth_redeemed = int(rec["eth_redeemed_wei"])
            tx_gas_fee = int(rec["tx_gas_fee_wei"])
            if reth_burned > max_burn:
                return False
            if passed:
                if rec["status"] != 1:
                    return False
                if rec.get("zero_wei_residuals") is not True:
                    return False
                if rec.get("single_burn_verified") is not True:
                    return False
                if rec.get("tokens_burned_event_count") != 1:
                    return False
                residuals_map = rec.get("residuals_wei")
                if not isinstance(residuals_map, Mapping) or not residuals_map:
                    return False
                if any(v != "0" for v in residuals_map.values()):
                    return False
            if expected_kind == "atomic":
                if rec["capital_deployed_reth_wei"] != "0":
                    return False
                if not _is_dec_str(rec.get("eth_owed_wei"), pattern=_NONNEG_DEC_RE):
                    return False
                if not _is_dec_str(rec.get("gross_profit_wei"), pattern=_SIGNED_DEC_RE):
                    return False
                if not _is_dec_str(rec.get("net_profit_at_execution_wei"), pattern=_SIGNED_DEC_RE):
                    return False
                eth_owed = int(rec["eth_owed_wei"])
                gross_p = int(rec["gross_profit_wei"])
                if passed and gross_p != eth_redeemed - eth_owed:
                    return False
                if passed and int(rec["net_profit_at_execution_wei"]) != gross_p - tx_gas_fee:
                    return False
                if passed and (
                    rec.get("zero_inventory_start") is not True
                    or rec.get("executor_reth_after_wei") != "0"
                    or rec.get("executor_weth_after_wei") != "0"
                    or rec.get("executor_wsteth_after_wei") != "0"
                ):
                    return False
            else:
                if int(rec["capital_deployed_reth_wei"]) != reth_burned:
                    return False
                if passed and rec.get("dust_sentinel_preserved") is not True:
                    return False
                if not _is_dec_str(
                    rec.get("best_atomic_replacement_eth_cost_wei"), pattern=_NONNEG_DEC_RE
                ):
                    return False
                if not _is_dec_str(
                    rec.get("raw_net_profit_at_execution_wei"), pattern=_SIGNED_DEC_RE
                ):
                    return False
                if not _is_dec_str(rec.get("replacement_gross_spread_wei"), pattern=_SIGNED_DEC_RE):
                    return False
                if not _is_dec_str(rec.get("refill_surcharge_wei"), pattern=_NONNEG_DEC_RE):
                    return False
                if not _is_dec_str(
                    rec.get("replacement_adjusted_net_profit_0bps_at_execution_wei"),
                    pattern=_SIGNED_DEC_RE,
                ):
                    return False
                if not _is_dec_str(
                    rec.get("replacement_adjusted_net_profit_at_execution_wei"),
                    pattern=_SIGNED_DEC_RE,
                ):
                    return False
                repl_cost = int(rec["best_atomic_replacement_eth_cost_wei"])
                expected_inv = compute_inventory_replacement_metrics(
                    eth_redeemed_wei=eth_redeemed,
                    best_atomic_replacement_eth_cost_wei=repl_cost,
                    refill_cost_bps=refill_bps,
                    gas_cost_wei=tx_gas_fee,
                )
                if (
                    int(rec["raw_net_profit_at_execution_wei"])
                    != expected_inv["raw_net_profit_wei"]
                ):
                    return False
                if (
                    int(rec["replacement_gross_spread_wei"])
                    != expected_inv["replacement_gross_spread_wei"]
                ):
                    return False
                if int(rec["refill_surcharge_wei"]) != expected_inv["refill_surcharge_wei"]:
                    return False
                if (
                    int(rec["replacement_adjusted_net_profit_0bps_at_execution_wei"])
                    != expected_inv["replacement_adjusted_net_profit_0bps_wei"]
                ):
                    return False
                if (
                    int(rec["replacement_adjusted_net_profit_at_execution_wei"])
                    != expected_inv["replacement_adjusted_net_profit_wei"]
                ):
                    return False
        else:
            if passed:
                return False

    # Recompute multi-baseFee table from scratch and require exact equality.
    table = payload.get("multi_base_fee_comparison")
    if not isinstance(table, list):
        return False
    expected_table = compute_multi_base_fee_comparison(
        strategies=strategies,
        base_fees_wei=base_fees_ints,
        bribe_share_bps=bribe_share_bps,
        inventory_refill_cost_bps=refill_bps,
    )
    if canonical_json(table) != canonical_json(expected_table):
        return False

    # Recompute summary fields and verify exact match.
    summary = payload.get("summary")
    if not isinstance(summary, Mapping):
        return False
    if summary.get("shadow_only") is not True:
        return False
    for flag in _AUTHORITY_FLAG_KEYS:
        if summary.get(flag) is not False:
            return False

    exp_executed = sum(1 for n in STRATEGY_NAMES if strategies[n]["executed_on_fork"])
    exp_passed = sum(1 for n in STRATEGY_NAMES if strategies[n]["passed"])
    exp_all_passed = exp_passed == len(STRATEGY_NAMES)
    exp_all_zero_res = all(strategies[n]["zero_wei_residuals"] is True for n in STRATEGY_NAMES)
    exp_all_single_burn = all(strategies[n]["single_burn_verified"] is True for n in STRATEGY_NAMES)
    exp_all_inv = bool(exp_all_passed and exp_all_zero_res and exp_all_single_burn)

    if payload.get("all_strategies_passed") is not exp_all_passed:
        return False
    if payload.get("all_invariants_passed") is not exp_all_inv:
        return False
    if summary.get("all_strategies_passed") is not exp_all_passed:
        return False
    if summary.get("all_invariants_passed") is not exp_all_inv:
        return False
    if summary.get("strategies_executed_count") != exp_executed:
        return False
    if summary.get("strategies_passed_count") != exp_passed:
        return False
    if summary.get("all_zero_wei_residuals") is not exp_all_zero_res:
        return False
    if summary.get("all_single_tokens_burned_verified") is not exp_all_single_burn:
        return False
    if summary.get("gas_used_by_strategy") != {
        n: int(strategies[n]["gas_used"]) for n in STRATEGY_NAMES
    }:
        return False
    if summary.get("calldata_bytes_by_strategy") != {
        n: int(strategies[n]["calldata_bytes"]) for n in STRATEGY_NAMES
    }:
        return False
    if summary.get("reth_burned_wei_by_strategy") != {
        n: str(strategies[n]["reth_burned_wei"]) for n in STRATEGY_NAMES
    }:
        return False
    if summary.get("capital_deployed_reth_wei_by_strategy") != {
        n: str(strategies[n]["capital_deployed_reth_wei"]) for n in STRATEGY_NAMES
    }:
        return False
    if summary.get("winners_by_base_fee_wei") != {
        str(row["base_fee_wei"]): str(row["winner_strategy"]) for row in expected_table
    }:
        return False
    if summary.get("tri_split_beats_ekubo_single_all_base_fees") is not all(
        int(row["tri_split_vs_ekubo_single_net_delta_wei"]) > 0 for row in expected_table
    ):
        return False
    return summary.get("tri_split_beats_inventory_light_all_base_fees") is all(
        int(row["tri_split_vs_inventory_light_net_delta_wei"]) > 0 for row in expected_table
    )


def render_whale_exit_osaka_drill_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic, pure-integer Markdown summary of a verified drill report."""
    if not verify_whale_exit_osaka_drill_report(report):
        raise ValueError("cannot render Markdown for unverified whale exit Osaka drill report")

    prov = report["fork_provenance"]
    strategies = report["strategies"]
    table = report["multi_base_fee_comparison"]
    summary = report["summary"]

    def _fmt_eth(val_str: object) -> str:
        return format_fixed_decimal(int(str(val_str)), decimals=18, frac_digits=6)

    dep_eth = _fmt_eth(prov["synthetic_whale_exit_deposit_wei"])
    max_burn_str = _fmt_eth(prov["max_burnable_reth_wei"])
    rate_str = _fmt_eth(prov["exchange_rate_wad"])
    exec_header = (
        "| Strategy | Path | Status | Gas Used | Calldata (B) | "
        "Access List | rETH Burned | Capital (rETH) | Zero Residuals |"
    )
    bf_header = (
        "| Base Fee (Gwei) | Winner | Winner Net (ETH) | "
        "Tri-Split vs Ekubo (ETH) | Two-Hop vs Ekubo (ETH) | Tri-Split vs Light Inv (ETH) |"
    )
    lines: list[str] = [
        "# Wave 49 Head-to-Head 24 ETH Whale Full-Exit Osaka Anvil Drill",
        "",
        f"- **Schema**: `{report['schema']}`",
        f"- **Report SHA-256**: `{report['report_sha256']}`",
        f"- **Generated (UTC)**: `{report['generated_at_utc']}`",
        f"- **Fork Block**: `{prov['fork_block_number']}` (`{prov['fork_block_hash']}`)",
        f"- **Hardfork / Backend**: `{prov['hardfork']}` / `{prov['anvil_backend']}`",
        (
            f"- **Real State Only**: `{report['real_state_only']}` "
            f"(Synthetic Whale Deposit: `{dep_eth} ETH`)"
        ),
        (f"- **Max Burnable rETH**: `{max_burn_str} rETH` (Exchange Rate: `{rate_str} ETH/rETH`)"),
        (
            f"- **Authority Locks**: `shadow_only={report['shadow_only']}`, "
            f"`execution_eligible={report['execution_eligible']}`, "
            f"`release_permitted={report['release_permitted']}`, "
            f"`promotion_evaluated={report['promotion_evaluated']}`, "
            f"`counts_toward_direct_5bps_gate={report['counts_toward_direct_5bps_gate']}`, "
            f"`raw_signed_tx_redacted={report['raw_signed_tx_redacted']}`"
        ),
        (
            f"- **All Strategies Passed / All Invariants Passed**: "
            f"`{report['all_strategies_passed']}` / `{report['all_invariants_passed']}`"
        ),
        "",
        "## On-Chain Execution Results (Identical `evm_snapshot` State)",
        "",
        exec_header,
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    lines.extend(
        f"| `{name}` | `{strategies[name]['path']}` | `{strategies[name]['status']}` | "
        f"`{strategies[name]['gas_used']}` | `{strategies[name]['calldata_bytes']}` | "
        f"`{strategies[name]['access_list_entries']}` | "
        f"`{_fmt_eth(strategies[name]['reth_burned_wei'])}` | "
        f"`{_fmt_eth(strategies[name]['capital_deployed_reth_wei'])}` | "
        f"`{strategies[name]['zero_wei_residuals']}` |"
        for name in STRATEGY_NAMES
    )

    lines.extend(
        [
            "",
            (
                f"## Multi-BaseFee Comparison (Inventory Refill Surcharge: "
                f"`{prov['inventory_refill_cost_bps']} bps`, "
                f"Bribe Share Cap: `{prov['bribe_share_bps']} bps`)"
            ),
            "",
            bf_header,
            "| ---: | --- | ---: | ---: | ---: | ---: |",
        ]
    )
    lines.extend(
        f"| `{row['base_fee_gwei_display']}` | `{row['winner_strategy']}` | "
        f"`{_fmt_eth(row['winner_net_profit_wei'])}` | "
        f"`{_fmt_eth(row['tri_split_vs_ekubo_single_net_delta_wei'])}` | "
        f"`{_fmt_eth(row['wsteth_two_hop_vs_ekubo_single_net_delta_wei'])}` | "
        f"`{_fmt_eth(row['tri_split_vs_inventory_light_net_delta_wei'])}` |"
        for row in table
    )

    lines.extend(
        [
            "",
            "## Summary Flags",
            "",
            f"- `tri_split_active_entrypoint`: `{summary['tri_split_active_entrypoint']}`",
            f"- `tri_split_active_venues`: `{', '.join(summary['tri_split_active_venues'])}`",
            (
                f"- `tri_split_beats_ekubo_single_all_base_fees`: "
                f"`{summary['tri_split_beats_ekubo_single_all_base_fees']}`"
            ),
            (
                f"- `tri_split_beats_inventory_light_all_base_fees`: "
                f"`{summary['tri_split_beats_inventory_light_all_base_fees']}`"
            ),
            "",
            f"> {report['disclaimer']}",
            "",
        ]
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Process lifecycle & CLI entrypoint
# ---------------------------------------------------------------------------


def run_reth_whale_exit_osaka_drill(
    *,
    out_path: Path,
    markdown_out_path: Path | None = None,
    anvil_backend: str = "local",
    hardfork: str = DEFAULT_HARDFORK,
    docker_image: str = DEFAULT_DOCKER_IMAGE,
    fork_url: str = DEFAULT_FORK_URL,
    fork_block: int = DEFAULT_FORK_BLOCK,
    artifacts_dir: Path = DEFAULT_ARTIFACTS_DIR,
    whale_deposit_eth_wei: int = DEFAULT_WHALE_DEPOSIT_ETH_WEI,
    light_inventory_cap_reth_wei: int = DEFAULT_LIGHT_INVENTORY_CAP_RETH_WEI,
    full_inventory_cap_reth_wei: int = DEFAULT_FULL_INVENTORY_CAP_RETH_WEI,
    inventory_sentinel_wei: int = DEFAULT_INVENTORY_SENTINEL_WEI,
    inventory_refill_cost_bps: int = DEFAULT_INVENTORY_REFILL_COST_BPS,
    bribe_wei: int = DEFAULT_BRIBE_WEI,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    execution_base_fee_wei: int = DEFAULT_EXECUTION_BASE_FEE_WEI,
    base_fees_gwei: str = DEFAULT_BASE_FEES_GWEI_STR,
    tri_split_shares_bps: str | None = None,
    sizing_grid_steps: int = DEFAULT_SIZING_GRID_STEPS,
    univ4_fee: int = DEFAULT_UNIV4_FEE,
    univ4_tick_spacing: int = DEFAULT_UNIV4_TICK_SPACING,
    univ3_pool: str = UNIV3_100_POOL_ADDRESS,
    startup_timeout_s: int = DEFAULT_STARTUP_TIMEOUT_S,
    use_access_list: bool = True,
) -> dict[str, Any]:
    """Validate inputs, preflight exclusive outputs, run loopback Osaka Anvil drill, write files."""
    _preflight_exclusive_output(out_path, "--out")
    if markdown_out_path is not None:
        _preflight_exclusive_output(markdown_out_path, "--markdown-out")
        if markdown_out_path.absolute() == out_path.absolute():
            raise ValueError("--markdown-out must differ from --out")

    validated = validate_whale_drill_params(
        anvil_backend=anvil_backend,
        hardfork=hardfork,
        fork_url=fork_url,
        fork_block=fork_block,
        whale_deposit_eth_wei=whale_deposit_eth_wei,
        light_inventory_cap_reth_wei=light_inventory_cap_reth_wei,
        full_inventory_cap_reth_wei=full_inventory_cap_reth_wei,
        inventory_sentinel_wei=inventory_sentinel_wei,
        inventory_refill_cost_bps=inventory_refill_cost_bps,
        bribe_wei=bribe_wei,
        bribe_share_bps=bribe_share_bps,
        execution_base_fee_wei=execution_base_fee_wei,
        base_fees_gwei=base_fees_gwei,
        tri_split_shares_bps=tri_split_shares_bps,
        sizing_grid_steps=sizing_grid_steps,
        univ4_fee=univ4_fee,
        univ4_tick_spacing=univ4_tick_spacing,
        univ3_pool=univ3_pool,
        startup_timeout_s=startup_timeout_s,
    )

    backend = resolve_anvil_backend(validated["anvil_backend"])
    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    cmd, container_name = build_anvil_command(
        backend=backend,
        port=port,
        fork_url=validated["fork_url"],
        fork_block=validated["fork_block"],
        hardfork=validated["hardfork"],
        docker_image=docker_image,
    )
    proc = commands.Child(cmd)
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 20}))
        wait_deadline = time.monotonic() + validated["startup_timeout_s"]
        while time.monotonic() < wait_deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"anvil exited early ({proc.returncode})")
            if w3.is_connected():
                break
            time.sleep(0.1)
        if not w3.is_connected():
            raise RuntimeError(
                f"timed out waiting {validated['startup_timeout_s']}s for Anvil fork RPC"
            )

        report = run_whale_exit_osaka_drill_on_w3(
            w3,
            anvil_backend=backend,
            fork_url=validated["fork_url"],
            hardfork=validated["hardfork"],
            artifacts_dir=artifacts_dir,
            whale_deposit_eth_wei=validated["whale_deposit_eth_wei"],
            light_inventory_cap_reth_wei=validated["light_inventory_cap_reth_wei"],
            full_inventory_cap_reth_wei=validated["full_inventory_cap_reth_wei"],
            inventory_sentinel_wei=validated["inventory_sentinel_wei"],
            inventory_refill_cost_bps=validated["inventory_refill_cost_bps"],
            bribe_wei=validated["bribe_wei"],
            bribe_share_bps=validated["bribe_share_bps"],
            execution_base_fee_wei=validated["execution_base_fee_wei"],
            base_fees_gwei=base_fees_gwei,
            tri_split_shares_bps=tri_split_shares_bps,
            sizing_grid_steps=validated["sizing_grid_steps"],
            univ4_fee=validated["univ4_fee"],
            univ4_tick_spacing=validated["univ4_tick_spacing"],
            univ3_pool=validated["univ3_pool"],
            use_access_list=use_access_list,
        )
    finally:
        commands.stop_anvil(proc, container_name)

    if not verify_whale_exit_osaka_drill_report(report):
        raise RuntimeError("internal self-verification failed for whale exit Osaka drill report")

    md_content = (
        render_whale_exit_osaka_drill_markdown(report) if markdown_out_path is not None else None
    )
    write_exclusive_canonical_json(out_path, report)
    if markdown_out_path is not None and md_content is not None:
        write_exclusive_markdown(markdown_out_path, md_content)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        report = run_reth_whale_exit_osaka_drill(
            out_path=args.out,
            markdown_out_path=args.markdown_out,
            anvil_backend=args.anvil_backend,
            hardfork=args.hardfork,
            docker_image=args.docker_image,
            fork_url=args.fork_url,
            fork_block=args.fork_block,
            artifacts_dir=args.artifacts_dir,
            whale_deposit_eth_wei=args.whale_deposit_eth_wei,
            light_inventory_cap_reth_wei=args.light_inventory_cap_reth_wei,
            full_inventory_cap_reth_wei=args.full_inventory_cap_reth_wei,
            inventory_sentinel_wei=args.inventory_sentinel_wei,
            inventory_refill_cost_bps=args.inventory_refill_cost_bps,
            bribe_wei=args.bribe_wei,
            bribe_share_bps=args.bribe_share_bps,
            execution_base_fee_wei=args.execution_base_fee_wei,
            base_fees_gwei=args.base_fees_gwei,
            tri_split_shares_bps=args.tri_split_shares_bps,
            sizing_grid_steps=args.sizing_grid_steps,
            univ4_fee=args.univ4_fee,
            univ4_tick_spacing=args.univ4_tick_spacing,
            univ3_pool=args.univ3_pool,
            startup_timeout_s=args.startup_timeout_s,
            use_access_list=not args.no_access_list,
        )
    except (
        FileExistsError,
        FileNotFoundError,
        IsADirectoryError,
        OSError,
        ValueError,
        TypeError,
        RuntimeError,
        ContractLogicError,
        Web3Exception,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    stdout_summary = {
        "schema": report["schema"],
        "out": str(args.out),
        "markdown_out": None if args.markdown_out is None else str(args.markdown_out),
        "report_sha256": report["report_sha256"],
        "all_strategies_passed": report["all_strategies_passed"],
        "all_invariants_passed": report["all_invariants_passed"],
        "shadow_only": report["shadow_only"],
        "real_state_only": report["real_state_only"],
        "raw_signed_tx_redacted": report["raw_signed_tx_redacted"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "promotion_evaluated": report["promotion_evaluated"],
        "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
        "summary": report["summary"],
    }
    print(canonical_json(stdout_summary).decode("utf-8"))
    return 0 if report["all_invariants_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
