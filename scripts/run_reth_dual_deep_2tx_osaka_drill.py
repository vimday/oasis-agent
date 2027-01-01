#!/usr/bin/env python3
"""Zero-Bytecode-Change Real Mainnet Osaka Anvil 2-tx Sequential Dual-Deep Whale Drill.

Executes compiled, unmodified ``OasisAtomicRethBurnExecutor`` on ONE pinned Ethereum Mainnet
Osaka Anvil fork block across a sweep of synthetic whale collateral surge deposits (default
``24,48,72`` ETH, honestly recorded as ``real_state_only: false``) with strict
``evm_snapshot`` / ``evm_revert`` isolation per surge level and per strategy.

At every surge level, injects ``surge_eth_wei`` into ``RocketTokenRETH``, computes on-chain
``max_burnable_reth_wei``, uses live read-only ``eth_call`` directly against the deployed
``OasisAtomicRethBurnExecutor`` (0 wei model error, 100% live Mainnet pool state), and executes
head-to-head on-chain:

1. ``ekubo_direct_only_1tx``: ``executeAtomicBurnEkuboPacked`` (100 B calldata, optimal
   ``q_ek* <= max_burnable_reth_wei``).
2. ``wsteth_two_hop_only_1tx``: ``executeAtomicBurnWstethTwoHopPacked`` (164 B calldata, optimal
   ``q_ws* <= max_burnable_reth_wei``).
3. ``dual_deep_sequential_2tx``: TWO sequential transactions in the EXACT SAME block (consecutive
   nonces on the pinned snapshot with zero revert between tx1 and tx2):
   - ``tx1``: ``executeAtomicBurnEkuboPacked(q_ek_split)`` (100 B calldata, Ekubo ``ETH/rETH``)
   - ``tx2``: ``executeAtomicBurnWstethTwoHopPacked(q_ws_split)`` (164 B calldata, Ekubo
     ``ETH/wstETH`` + Uniswap v4 ``wstETH/rETH`` — 100% disjoint pools!)

Verifies on-chain for every executed strategy: ``status == 1``, exact single ``TokensBurned`` per
transaction (total 2 ``TokensBurned`` across tx1+tx2 for ``dual_deep_sequential_2tx``), 0-wei
ETH/rETH/WETH/wstETH residuals after completion, exact pool disjointness proof
(``ekubo_direct_pool_id != wsteth_leg1_pool_id``), exact ``tx1_gas_used``, ``tx2_gas_used``,
``combined_gas_used``, ``total_reth_burned_wei``, ``total_eth_owed_wei``,
``total_eth_redeemed_wei``, and ``total_gross_profit_wei``.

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

# Allow direct execution as `python scripts/run_reth_dual_deep_2tx_osaka_drill.py`.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eth_account import Account
from web3 import Web3
from web3.exceptions import ContractLogicError, Web3Exception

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
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    DEFAULT_SLIPPAGE_BPS,
    MAX_SLIPPAGE_BPS,
    MIN_SLIPPAGE_BPS,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
    MAX_PER_CROSSED_TICK_GAS,
    MAX_SPLIT_GRID_STEPS,
    parse_surge_deposits_eth,
)
from oasis_agent.fastpath.reth_whale_exit_split import parse_decimal_sweep
from oasis_agent.fastpath.reth_wsteth_hop import WSTETH_AMOUNT_UNIT
from oasis_agent.models.common import canonical_json, normalize_address, sha256_hex
from scripts.run_pbs_bundle_fork_drill import (
    EKUBO_CORE_ADDRESS,
    ROCKET_TOKEN_RETH_ADDRESS,
    UNIV4_POOL_MANAGER_ADDRESS,
    WETH_ADDRESS,
    WSTETH_ADDRESS,
    _assert_loopback_w3_provider,
    _assert_no_floats,
    _assert_no_raw_tx_leak,
    _build_atomic_contract_fn,
    _build_optimal_access_list,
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
    _read_reth_exchange_rate_wad,
    deploy_atomic_executor_on_w3,
    encode_atomic_ekubo_packed_calldata,
    encode_atomic_wsteth_two_hop_packed_calldata,
)
from scripts.run_reth_whale_exit_osaka_drill import (
    _ERC20_BALANCE_ABI,
    _RETH_DRILL_ABI,
    DEFAULT_ARTIFACTS_DIR,
    DEFAULT_BASE_FEES_GWEI_STR,
    DEFAULT_BRIBE_SHARE_BPS,
    DEFAULT_BRIBE_WEI,
    DEFAULT_DOCKER_IMAGE,
    DEFAULT_EKUBO_POOL_CONFIG_HEX,
    DEFAULT_EXECUTION_BASE_FEE_WEI,
    DEFAULT_FORK_BLOCK,
    DEFAULT_FORK_URL,
    DEFAULT_HARDFORK,
    DEFAULT_SIZING_GRID_STEPS,
    DEFAULT_SQRT_RATIO_LIMIT_HEX,
    DEFAULT_STARTUP_TIMEOUT_S,
    DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96,
    MAX_SIZING_GRID_STEPS,
    MIN_SIZING_GRID_STEPS,
    SUPPORTED_HARDFORKS,
    AtomicVenueQuote,
    _safe_max_burnable_reth_wei,
    format_base_fee_gwei,
    format_fixed_decimal,
    optimize_single_venue_exact_out,
    probe_atomic_eth_call,
)

DRILL_SCHEMA: Final[str] = "oasis.reth-dual-deep-2tx-osaka-drill.v1"

WAD: Final[int] = 10**18
GWEI: Final[int] = 10**9
BPS_DENOM: Final[int] = 10_000

DEFAULT_SURGE_DEPOSITS_ETH_STR: Final[str] = "24,48,72"
DEFAULT_SURGE_DEPOSITS_ETH_WEI: Final[tuple[int, ...]] = (
    24 * WAD,
    48 * WAD,
    72 * WAD,
)
MAX_SURGE_COUNT: Final[int] = 16
MAX_SURGE_DEPOSIT_ETH_WEI: Final[int] = 10_000 * WAD
DEFAULT_MIN_DUAL_LEG_RETH_WEI: Final[int] = 10**17  # 0.1 rETH
DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE: Final[int] = DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS
MAX_DRILL_SIZING_GRID_STEPS: Final[int] = max(MAX_SIZING_GRID_STEPS, MAX_SPLIT_GRID_STEPS)

STRATEGY_EKUBO_DIRECT_1TX: Final[str] = "ekubo_direct_only_1tx"
STRATEGY_WSTETH_TWO_HOP_1TX: Final[str] = "wsteth_two_hop_only_1tx"
STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: Final[str] = "dual_deep_sequential_2tx"
WINNER_NONE_PROFITABLE: Final[str] = "none_profitable"

SINGLE_STRATEGY_NAMES: Final[tuple[str, ...]] = (
    STRATEGY_EKUBO_DIRECT_1TX,
    STRATEGY_WSTETH_TWO_HOP_1TX,
)
STRATEGY_NAMES: Final[tuple[str, ...]] = (
    STRATEGY_EKUBO_DIRECT_1TX,
    STRATEGY_WSTETH_TWO_HOP_1TX,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
)
WINNER_NAMES: Final[tuple[str, ...]] = (
    *STRATEGY_NAMES,
    WINNER_NONE_PROFITABLE,
)
_STRATEGY_SET: Final[frozenset[str]] = frozenset(STRATEGY_NAMES)
_SINGLE_WINNER_SET: Final[frozenset[str]] = frozenset(
    (*SINGLE_STRATEGY_NAMES, WINNER_NONE_PROFITABLE)
)
_WINNER_SET: Final[frozenset[str]] = frozenset(WINNER_NAMES)

# Deterministic tie-break on equal net_profit_wei: dual 2-tx must strictly beat single venues.
_STRATEGY_TIE_RANK: Final[dict[str, int]] = {
    STRATEGY_EKUBO_DIRECT_1TX: 3,
    STRATEGY_WSTETH_TWO_HOP_1TX: 2,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: 1,
}

_REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[1]
_ZERO_ADDRESS: Final[str] = "0x0000000000000000000000000000000000000000"
_EKUBO_IS_TOKEN1_BIT: Final[int] = 1 << 31
_MAX_UINT32: Final[int] = (1 << 32) - 1
_MAX_UINT64: Final[int] = (1 << 64) - 1
_MAX_UINT96: Final[int] = (1 << 96) - 1
_MAX_INT128: Final[int] = (1 << 127) - 1
_DEFAULT_EXEC_GAS_LIMIT: Final[int] = 2_500_000
_ADMITTED_FEE_MULTIPLIER_BPS: Final[int] = 11_250
_MIN_TX_GAS: Final[int] = 21_000
_RATE_ROUNDING_CUSHION_ETH_WEI: Final[int] = 16

_AUTHORITY_FLAG_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)

DISCLAIMER: Final[str] = (
    "Synthetic loopback Osaka Anvil Ethereum Mainnet-fork 2-tx sequential dual-deep whale "
    "execution drill: injects synthetic ETH collateral into RocketTokenRETH via anvil_setBalance "
    "(real_state_only: false) and executes unmodified OasisAtomicRethBurnExecutor packed "
    "entrypoints (100B Ekubo Direct + 164B wstETH Two-Hop) head-to-head from identical "
    "evm_snapshot state using ephemeral runtime-only keys. Counterfactual 1-tx gas savings "
    "bounds are explicitly flagged counterfactual_only: true and are NOT deployed bytecode. "
    "Grants zero signing, broadcast, capital, deployment, or release authority."
)

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_ZERO_HASH32: Final[str] = "0x" + "0" * 64
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")


@dataclass(frozen=True, slots=True)
class DualSplitPlan:
    """Verified on-fork disjoint dual-deep split sizing plan for tx1 (Ekubo) + tx2 (wstETH)."""

    feasible: bool
    unconstrained_split_preferred_both_venues: bool
    q_ek_split_wei: int
    q_ws_split_wei: int
    ekubo_leg_quote: AtomicVenueQuote | None
    wsteth_leg_quote: AtomicVenueQuote | None
    skip_reason: str | None = None

    @property
    def total_reth_split_wei(self) -> int:
        return self.q_ek_split_wei + self.q_ws_split_wei

    @property
    def combined_eth_in_wei(self) -> int:
        if not self.feasible or self.ekubo_leg_quote is None or self.wsteth_leg_quote is None:
            return 0
        return self.ekubo_leg_quote.eth_in_wei + self.wsteth_leg_quote.eth_in_wei

    @property
    def combined_eth_redeemed_wei(self) -> int:
        if not self.feasible or self.ekubo_leg_quote is None or self.wsteth_leg_quote is None:
            return 0
        return self.ekubo_leg_quote.eth_redeemed_wei + self.wsteth_leg_quote.eth_redeemed_wei

    @property
    def combined_gross_spread_wei(self) -> int:
        if not self.feasible or self.ekubo_leg_quote is None or self.wsteth_leg_quote is None:
            return 0
        return self.ekubo_leg_quote.gross_spread_wei + self.wsteth_leg_quote.gross_spread_wei

    def to_dict(self) -> dict[str, Any]:
        ek_bps, ws_bps = _compute_dual_shares_bps(self.q_ek_split_wei, self.q_ws_split_wei)
        return {
            "feasible": self.feasible,
            "unconstrained_split_preferred_both_venues": (
                self.unconstrained_split_preferred_both_venues
            ),
            "q_ek_split_wei": str(self.q_ek_split_wei),
            "q_ws_split_wei": str(self.q_ws_split_wei),
            "total_reth_split_wei": str(self.total_reth_split_wei),
            "ekubo_share_bps": ek_bps,
            "wsteth_share_bps": ws_bps,
            "combined_eth_in_wei": str(self.combined_eth_in_wei),
            "combined_eth_redeemed_wei": str(self.combined_eth_redeemed_wei),
            "combined_gross_spread_wei": str(self.combined_gross_spread_wei),
            "ekubo_leg_quote": (
                None if self.ekubo_leg_quote is None else self.ekubo_leg_quote.to_dict()
            ),
            "wsteth_leg_quote": (
                None if self.wsteth_leg_quote is None else self.wsteth_leg_quote.to_dict()
            ),
            "skip_reason": self.skip_reason,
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


def _compute_dual_shares_bps(q_ek: int, q_ws: int) -> tuple[int, int]:
    total = q_ek + q_ws
    if total <= 0:
        return 0, 0
    if q_ws == 0:
        return BPS_DENOM, 0
    if q_ek == 0:
        return 0, BPS_DENOM
    ek_bps = (q_ek * BPS_DENOM) // total
    return ek_bps, BPS_DENOM - ek_bps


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
        dir=parent, prefix=".tmp-dual-deep-2tx-osaka-", suffix=suffix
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


def validate_dual_deep_2tx_params(
    *,
    anvil_backend: str,
    hardfork: str,
    fork_url: str,
    fork_block: int,
    surge_deposits_eth: str,
    base_fees_gwei: str,
    bribe_wei: int,
    bribe_share_bps: int,
    execution_base_fee_wei: int,
    sizing_grid_steps: int = DEFAULT_SIZING_GRID_STEPS,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    counterfactual_1tx_gas_estimate: int = DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE,
    startup_timeout_s: int = DEFAULT_STARTUP_TIMEOUT_S,
    slippage_bps: int = DEFAULT_SLIPPAGE_BPS,
    ekubo_per_crossed_tick_gas: int = 0,
    wsteth_per_crossed_tick_gas: int = 0,
) -> dict[str, Any]:
    """Fail-closed validation of all 2-tx dual-deep Osaka drill parameters before starting Anvil."""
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
    surges_wei = parse_surge_deposits_eth(surge_deposits_eth)
    if len(surges_wei) > MAX_SURGE_COUNT:
        raise ValueError(
            f"surge_deposits_eth supports at most {MAX_SURGE_COUNT} levels, got {len(surges_wei)}"
        )
    for dep in surges_wei:
        if dep > MAX_SURGE_DEPOSIT_ETH_WEI:
            raise ValueError(
                f"surge deposit {dep} exceeds MAX_SURGE_DEPOSIT_ETH_WEI "
                f"({MAX_SURGE_DEPOSIT_ETH_WEI})"
            )

    base_fees_wei = parse_decimal_sweep(base_fees_gwei, decimals=9, name="--base-fees-gwei")
    if any(bf <= 0 for bf in base_fees_wei):
        raise ValueError("base_fees_gwei must contain strictly positive values")

    bribe_cap = min(DEFAULT_MAX_BRIBE_WEI, _MAX_UINT64)
    bribe = _require_strict_int(bribe_wei, "bribe_wei", low=0, high=bribe_cap)
    share_bps = _require_strict_int(bribe_share_bps, "bribe_share_bps", low=0, high=BPS_DENOM)
    exec_bf = _require_strict_int(execution_base_fee_wei, "execution_base_fee_wei", low=1)
    grid_steps = _require_strict_int(
        sizing_grid_steps,
        "sizing_grid_steps",
        low=MIN_SIZING_GRID_STEPS,
        high=MAX_DRILL_SIZING_GRID_STEPS,
    )
    min_leg = _require_strict_int(
        min_dual_leg_reth_wei,
        "min_dual_leg_reth_wei",
        low=0,
        high=_MAX_UINT96,
    )
    cf_1tx_gas = _require_strict_int(
        counterfactual_1tx_gas_estimate,
        "counterfactual_1tx_gas_estimate",
        low=_MIN_TX_GAS,
    )
    timeout_s = _require_strict_int(startup_timeout_s, "startup_timeout_s", low=1, high=600)
    checked_slippage = _require_strict_int(
        slippage_bps,
        "slippage_bps",
        low=MIN_SLIPPAGE_BPS,
        high=MAX_SLIPPAGE_BPS,
    )
    checked_ek_tick_gas = _require_strict_int(
        ekubo_per_crossed_tick_gas,
        "ekubo_per_crossed_tick_gas",
        low=0,
        high=MAX_PER_CROSSED_TICK_GAS,
    )
    checked_ws_tick_gas = _require_strict_int(
        wsteth_per_crossed_tick_gas,
        "wsteth_per_crossed_tick_gas",
        low=0,
        high=MAX_PER_CROSSED_TICK_GAS,
    )

    return {
        "anvil_backend": anvil_backend,
        "hardfork": hardfork,
        "fork_url": safe_fork_url,
        "fork_block": blk,
        "surge_deposits_eth_wei": surges_wei,
        "base_fees_wei": base_fees_wei,
        "bribe_wei": bribe,
        "bribe_share_bps": share_bps,
        "execution_base_fee_wei": exec_bf,
        "sizing_grid_steps": grid_steps,
        "min_dual_leg_reth_wei": min_leg,
        "counterfactual_1tx_gas_estimate": cf_1tx_gas,
        "startup_timeout_s": timeout_s,
        "slippage_bps": checked_slippage,
        "ekubo_per_crossed_tick_gas": checked_ek_tick_gas,
        "wsteth_per_crossed_tick_gas": checked_ws_tick_gas,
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
            "Zero-bytecode-change real Mainnet Osaka Anvil 2-tx sequential dual-deep whale "
            "execution drill (Ekubo Direct 100B + wstETH Two-Hop 164B, shadow-only, zero "
            "authority)."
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
        "--surge-deposits-eth",
        type=str,
        default=DEFAULT_SURGE_DEPOSITS_ETH_STR,
        help=(
            "Comma-separated synthetic ETH whale surge deposits parsed strictly to wei "
            f"(default: {DEFAULT_SURGE_DEPOSITS_ETH_STR})"
        ),
    )
    parser.add_argument(
        "--base-fees-gwei",
        type=str,
        default=DEFAULT_BASE_FEES_GWEI_STR,
        help=(
            "Comma-separated positive decimal base fees in Gwei for net-profit matrix "
            f"(default: {DEFAULT_BASE_FEES_GWEI_STR})"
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
            "Pinned Osaka Anvil baseFeePerGas in wei for all on-chain executions "
            f"(default: {DEFAULT_EXECUTION_BASE_FEE_WEI})"
        ),
    )
    parser.add_argument(
        "--sizing-grid-steps",
        type=_pos_int_arg,
        default=DEFAULT_SIZING_GRID_STEPS,
        help=(
            f"Per-venue grid points probed via live eth_call ({MIN_SIZING_GRID_STEPS}.."
            f"{MAX_DRILL_SIZING_GRID_STEPS}, default: {DEFAULT_SIZING_GRID_STEPS})"
        ),
    )
    parser.add_argument(
        "--min-dual-leg-reth-wei",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_DUAL_LEG_RETH_WEI,
        help=(
            "Minimum per-leg rETH size in wei for 2-tx dual-deep split (0 disables floor -> "
            f"1 wei effective minimum; default: {DEFAULT_MIN_DUAL_LEG_RETH_WEI} = 0.1 rETH)"
        ),
    )
    parser.add_argument(
        "--slippage-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_SLIPPAGE_BPS,
        help=(
            f"Optional slippage tolerance in bps applied to wstETH max_eth_owed_wei "
            f"({MIN_SLIPPAGE_BPS}..{MAX_SLIPPAGE_BPS}, default: {DEFAULT_SLIPPAGE_BPS})"
        ),
    )
    parser.add_argument(
        "--ekubo-per-crossed-tick-gas",
        type=_nonneg_int_arg,
        default=0,
        help=(
            "Optional shadow-parity Ekubo per-crossed-tick gas calibration metadata "
            f"(0..{MAX_PER_CROSSED_TICK_GAS}, default: 0; Anvil measures real EVM gas)"
        ),
    )
    parser.add_argument(
        "--wsteth-per-crossed-tick-gas",
        type=_nonneg_int_arg,
        default=0,
        help=(
            "Optional shadow-parity wstETH per-crossed-tick gas calibration metadata "
            f"(0..{MAX_PER_CROSSED_TICK_GAS}, default: 0; Anvil measures real EVM gas)"
        ),
    )
    parser.add_argument(
        "--counterfactual-1tx-gas",
        type=_pos_int_arg,
        default=DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE,
        help=(
            "Counterfactual combined 1-tx gas estimate used strictly for gas-savings bound "
            f"(counterfactual_only: true, default: {DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE})"
        ),
    )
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
# Pure-integer live eth_call disjoint 2-tx optimizer
# ---------------------------------------------------------------------------


def optimize_dual_deep_split_exact_out(
    *,
    quote_ekubo: Callable[[int], AtomicVenueQuote],
    quote_twohop: Callable[[int], AtomicVenueQuote],
    max_reth_wei: int,
    min_leg_reth_wei: int,
    grid_steps: int,
    ekubo_single_best: AtomicVenueQuote,
    twohop_single_best: AtomicVenueQuote,
) -> DualSplitPlan:
    """Optimize strictly-positive ``(q_ek_split, q_ws_split)`` via live disjoint ``eth_call``.

    Because Ekubo Direct (``ETH/rETH``) and wstETH Two-Hop (``ETH/wstETH`` + ``wstETH/rETH``)
    share zero liquidity pools, querying each leg independently via read-only ``eth_call`` is
    exact. Maximizes ``gross_spread_ekubo(q_ek) + gross_spread_twohop(q_ws)`` subject to
    ``q_ek >= eff_min_leg``, ``q_ws >= eff_min_leg``, ``q_ek + q_ws <= max_reth_wei``, and
    strictly positive gross spread on BOTH legs.
    """
    max_q = _require_strict_int(max_reth_wei, "max_reth_wei", low=1)
    steps = _require_strict_int(grid_steps, "grid_steps", low=MIN_SIZING_GRID_STEPS)
    raw_min_leg = _require_strict_int(min_leg_reth_wei, "min_leg_reth_wei", low=0)
    eff_min_leg = min(raw_min_leg, max_q // 4) if raw_min_leg > 0 else 1
    if eff_min_leg < 1 or 2 * eff_min_leg > max_q:
        return DualSplitPlan(
            feasible=False,
            unconstrained_split_preferred_both_venues=False,
            q_ek_split_wei=0,
            q_ws_split_wei=0,
            ekubo_leg_quote=None,
            wsteth_leg_quote=None,
            skip_reason="surge_below_minimum_dual_split",
        )

    ek_cache: dict[int, AtomicVenueQuote] = {}
    ws_cache: dict[int, AtomicVenueQuote] = {}
    if ekubo_single_best.reth_out_wei >= 1:
        ek_cache[ekubo_single_best.reth_out_wei] = ekubo_single_best
    if twohop_single_best.reth_out_wei >= 1:
        ws_cache[twohop_single_best.reth_out_wei] = twohop_single_best

    def _ek(q: int) -> AtomicVenueQuote:
        cached = ek_cache.get(q)
        if cached is not None:
            return cached
        res = quote_ekubo(q)
        ek_cache[q] = res
        return res

    def _ws(q: int) -> AtomicVenueQuote:
        cached = ws_cache.get(q)
        if cached is not None:
            return cached
        res = quote_twohop(q)
        ws_cache[q] = res
        return res

    if raw_min_leg > 0:
        ek_min_q = _ek(eff_min_leg)
        ws_min_q = _ws(eff_min_leg)
    else:
        probe_q = max(1, min(10**15, max_q // 4))
        ek_min_q = (
            ekubo_single_best
            if (ekubo_single_best.feasible and ekubo_single_best.positive_spread)
            else _ek(probe_q)
        )
        ws_min_q = (
            twohop_single_best
            if (twohop_single_best.feasible and twohop_single_best.positive_spread)
            else _ws(probe_q)
        )
    if not (
        ek_min_q.feasible
        and ek_min_q.positive_spread
        and ws_min_q.feasible
        and ws_min_q.positive_spread
    ):
        saturated = (
            ekubo_single_best.feasible
            and ekubo_single_best.positive_spread
            and ekubo_single_best.reth_out_wei == max_q
        ) or (
            twohop_single_best.feasible
            and twohop_single_best.positive_spread
            and twohop_single_best.reth_out_wei == max_q
        )
        return DualSplitPlan(
            feasible=False,
            unconstrained_split_preferred_both_venues=False,
            q_ek_split_wei=0,
            q_ws_split_wei=0,
            ekubo_leg_quote=ek_min_q,
            wsteth_leg_quote=ws_min_q,
            skip_reason=(
                "single_venue_saturated_full_surge"
                if saturated
                else "insufficient_dual_venue_positive_spread"
            ),
        )

    best_single_gross = max(
        ekubo_single_best.gross_spread_wei
        if (ekubo_single_best.feasible and ekubo_single_best.positive_spread)
        else 0,
        twohop_single_best.gross_spread_wei
        if (twohop_single_best.feasible and twohop_single_best.positive_spread)
        else 0,
    )

    q_ek_peak = (
        ekubo_single_best.reth_out_wei
        if (ekubo_single_best.feasible and ekubo_single_best.positive_spread)
        else eff_min_leg
    )
    q_ws_peak = (
        twohop_single_best.reth_out_wei
        if (twohop_single_best.feasible and twohop_single_best.positive_spread)
        else eff_min_leg
    )

    best_pair: tuple[int, int] | None = None
    best_gross: int | None = None
    best_quotes: tuple[AtomicVenueQuote, AtomicVenueQuote] | None = None

    def _consider(q_ek: int, q_ws: int) -> int | None:
        nonlocal best_pair, best_gross, best_quotes
        if q_ek < eff_min_leg or q_ws < eff_min_leg or q_ek + q_ws > max_q:
            return None
        eq = _ek(q_ek)
        if not (eq.feasible and eq.positive_spread):
            return None
        wq = _ws(q_ws)
        if not (wq.feasible and wq.positive_spread):
            return None
        gross = eq.gross_spread_wei + wq.gross_spread_wei
        if best_gross is None or gross > best_gross:
            best_gross = gross
            best_pair = (q_ek, q_ws)
            best_quotes = (eq, wq)
        return gross

    # Always evaluate minimum pair and unconstrained peak pair (if within budget).
    _consider(eff_min_leg, eff_min_leg)
    if q_ek_peak >= eff_min_leg and q_ws_peak >= eff_min_leg and q_ek_peak + q_ws_peak <= max_q:
        _consider(q_ek_peak, q_ws_peak)

    # Budget-constrained 1D sweep over q_ek in [eff_min_leg, upper_ek] pairing optimal q_ws.
    upper_ek = min(max_q - eff_min_leg, max(eff_min_leg, q_ek_peak))
    cand_ek: set[int] = {eff_min_leg, upper_ek, max_q // 2}
    if eff_min_leg <= max_q - q_ws_peak <= upper_ek:
        cand_ek.add(max_q - q_ws_peak)
    span_ek = upper_ek - eff_min_leg
    for k in range(1, steps):
        cand_ek.add(eff_min_leg + (span_ek * k) // steps)

    def _paired_ws(q_ek: int) -> int:
        return max(eff_min_leg, min(q_ws_peak, max_q - q_ek))

    grid_scores: list[tuple[int, int]] = []
    for q_ek in sorted(cand_ek):
        q_ws = _paired_ws(q_ek)
        sc = _consider(q_ek, q_ws)
        if sc is not None:
            grid_scores.append((q_ek, sc))

    # Ternary refinement along the active 1D ridge around best grid q_ek.
    if len(grid_scores) >= 2:
        best_idx = max(range(len(grid_scores)), key=lambda idx: grid_scores[idx][1])
        lo = grid_scores[max(0, best_idx - 1)][0]
        hi = grid_scores[min(len(grid_scores) - 1, best_idx + 1)][0]
        min_span = max(10**14, max_q // 2000)
        for _ in range(8):
            if hi - lo <= min_span:
                break
            m1 = lo + (hi - lo) // 3
            m2 = hi - (hi - lo) // 3
            if m1 <= lo or m2 >= hi or m1 >= m2:
                break
            s1 = _consider(m1, _paired_ws(m1))
            s2 = _consider(m2, _paired_ws(m2))
            v1 = -(1 << 255) if s1 is None else s1
            v2 = -(1 << 255) if s2 is None else s2
            if v1 >= v2:
                hi = m2
            else:
                lo = m1

    # 2D coordinate refinement around the best found pair (halving step sizes).
    if best_pair is not None:
        step = max(10**14, max_q // (steps * 2))
        for _ in range(6):
            if step < 10**14:
                break
            improved = False
            cur_ek, cur_ws = best_pair
            cur_best = best_gross
            for d_ek, d_ws in (
                (step, -step),
                (-step, step),
                (step, 0),
                (-step, 0),
                (0, step),
                (0, -step),
            ):
                _consider(cur_ek + d_ek, cur_ws + d_ws)
            if best_gross is not None and cur_best is not None and best_gross > cur_best:
                improved = True
            if not improved:
                step //= 2

    if best_pair is None or best_quotes is None or best_gross is None:
        return DualSplitPlan(
            feasible=False,
            unconstrained_split_preferred_both_venues=False,
            q_ek_split_wei=0,
            q_ws_split_wei=0,
            ekubo_leg_quote=None,
            wsteth_leg_quote=None,
            skip_reason="insufficient_dual_venue_positive_spread",
        )

    return DualSplitPlan(
        feasible=True,
        unconstrained_split_preferred_both_venues=(best_gross > best_single_gross),
        q_ek_split_wei=best_pair[0],
        q_ws_split_wei=best_pair[1],
        ekubo_leg_quote=best_quotes[0],
        wsteth_leg_quote=best_quotes[1],
        skip_reason=None,
    )


# ---------------------------------------------------------------------------
# Pure-integer multi-baseFee comparison & summary aggregation
# ---------------------------------------------------------------------------


def compute_surge_multi_base_fee_comparison(
    *,
    strategies: Mapping[str, Mapping[str, Any]],
    base_fees_wei: Sequence[int],
    bribe_share_bps: int,
    counterfactual_1tx_gas_estimate: int,
) -> list[dict[str, Any]]:
    """Compute pure-integer per-surge multi-baseFee matrix across all 3 executed strategies."""
    share_bps = _require_strict_int(bribe_share_bps, "bribe_share_bps", low=0, high=BPS_DENOM)
    cf_1tx_gas = _require_strict_int(
        counterfactual_1tx_gas_estimate,
        "counterfactual_1tx_gas_estimate",
        low=_MIN_TX_GAS,
    )
    if not base_fees_wei:
        raise ValueError("base_fees_wei must be non-empty")

    rows: list[dict[str, Any]] = []
    for raw_bf in base_fees_wei:
        bf = _require_strict_int(raw_bf, "base_fee_wei", low=1)
        strat_cells: dict[str, dict[str, Any]] = {}
        net_by_s: dict[str, int] = {}
        prof_by_s: dict[str, bool] = {}

        for name in STRATEGY_NAMES:
            rec = strategies[name]
            usable = bool(rec.get("executed_on_fork") is True and rec.get("passed") is True)
            if name == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
                gas_u = int(rec["combined_gas_used"]) if usable else 0
            else:
                gas_u = int(rec["gas_used"]) if usable else 0
            gas_cost = gas_u * bf if usable else 0
            gross_p = int(rec["total_gross_profit_wei"]) if usable else 0
            net_p = gross_p - gas_cost if usable else 0
            profitable = bool(usable and net_p > 0)
            policy_bribe = (net_p * share_bps) // BPS_DENOM if profitable else 0

            strat_cells[name] = {
                "executed_on_fork": bool(rec.get("executed_on_fork") is True),
                "gas_used": gas_u,
                "gas_cost_wei": str(gas_cost),
                "gross_profit_wei": str(gross_p),
                "net_profit_wei": str(net_p),
                "profitable": profitable,
                "policy_max_bribe_wei": str(policy_bribe),
            }
            net_by_s[name] = net_p
            prof_by_s[name] = profitable

        prof_singles = [n for n in SINGLE_STRATEGY_NAMES if prof_by_s[n]]
        if prof_singles:
            best_single = max(prof_singles, key=lambda n: (net_by_s[n], _STRATEGY_TIE_RANK[n]))
            best_single_net = net_by_s[best_single]
        else:
            best_single = WINNER_NONE_PROFITABLE
            best_single_net = 0

        prof_all = [n for n in STRATEGY_NAMES if prof_by_s[n]]
        if prof_all:
            winner = max(prof_all, key=lambda n: (net_by_s[n], _STRATEGY_TIE_RANK[n]))
            winner_net = net_by_s[winner]
        else:
            winner = WINNER_NONE_PROFITABLE
            winner_net = 0

        dual_actionable = (
            net_by_s[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
            if prof_by_s[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
            else 0
        )
        dual_gain = dual_actionable - best_single_net

        dual_rec = strategies[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
        dual_exec = bool(dual_rec.get("dual_split_executed") is True)
        gas_saved_bound = int(dual_rec["combined_gas_used"]) - cf_1tx_gas if dual_exec else 0
        gas_savings_wei = gas_saved_bound * bf

        rows.append(
            {
                "base_fee_wei": str(bf),
                "base_fee_gwei_display": format_base_fee_gwei(bf),
                "winner_strategy": winner,
                "best_single_strategy": best_single,
                "best_single_net_profit_wei": str(best_single_net),
                "winner_net_profit_wei": str(winner_net),
                "dual_2tx_gain_vs_best_single_wei": str(dual_gain),
                "counterfactual_1tx_gas_savings": {
                    "counterfactual_only": True,
                    "gas_saved_bound": gas_saved_bound,
                    "gas_savings_wei": str(gas_savings_wei),
                },
                "strategies": strat_cells,
            }
        )
    return rows


def compute_drill_summary(
    *,
    per_surge_results: Sequence[Mapping[str, Any]],
    base_fees_wei: Sequence[int],
    counterfactual_1tx_gas_estimate: int,
) -> dict[str, Any]:
    """Deterministically aggregate per-surge results into the sealed report summary."""
    winner_counts: dict[str, int] = dict.fromkeys(WINNER_NAMES, 0)
    first_crossover: dict[str, str | None] = {str(bf): None for bf in base_fees_wei}

    surges_passed = 0
    dual_executed = 0
    dual_passed = 0
    all_zero_res = True
    all_disjoint = True
    all_same_blk = True
    all_two_burns = True
    dual_wins = 0
    max_dual_gain = 0
    max_cf_savings = 0
    measured_gas_by_surge: list[dict[str, Any]] = []

    for surge in per_surge_results:
        dep_s = str(surge["synthetic_surge_deposit_eth_wei"])
        strats = surge["strategies"]
        ek = strats[STRATEGY_EKUBO_DIRECT_1TX]
        ws = strats[STRATEGY_WSTETH_TWO_HOP_1TX]
        du = strats[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]

        if surge["surge_passed"] is True:
            surges_passed += 1
        if du["dual_split_executed"] is True:
            dual_executed += 1
            if du["passed"] is True:
                dual_passed += 1
            all_zero_res = all_zero_res and (du["zero_wei_residuals"] is True)
            all_disjoint = all_disjoint and (du["pool_disjointness_verified"] is True)
            all_same_blk = all_same_blk and (du["same_block_verified"] is True)
            all_two_burns = all_two_burns and (du["two_tokens_burned_verified"] is True)

        for single in (ek, ws):
            if single["executed_on_fork"] is True:
                all_zero_res = all_zero_res and (single["zero_wei_residuals"] is True)

        measured_gas_by_surge.append(
            {
                "surge_id": str(surge["surge_id"]),
                "synthetic_surge_deposit_eth_wei": dep_s,
                "ekubo_1tx_gas_used": int(ek["gas_used"]),
                "wsteth_1tx_gas_used": int(ws["gas_used"]),
                "dual_2tx_tx1_gas_used": int(du["tx1_gas_used"]),
                "dual_2tx_tx2_gas_used": int(du["tx2_gas_used"]),
                "dual_2tx_combined_gas_used": int(du["combined_gas_used"]),
                "dual_split_executed": bool(du["dual_split_executed"] is True),
            }
        )

        for row in surge["multi_base_fee_comparison"]:
            bf_s = str(row["base_fee_wei"])
            w = str(row["winner_strategy"])
            winner_counts[w] += 1
            gain = int(row["dual_2tx_gain_vs_best_single_wei"], 10)
            if gain > max_dual_gain:
                max_dual_gain = gain
            cf_sav = int(row["counterfactual_1tx_gas_savings"]["gas_savings_wei"], 10)
            if cf_sav > max_cf_savings:
                max_cf_savings = cf_sav
            if w == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
                dual_wins += 1
                if first_crossover[bf_s] is None:
                    first_crossover[bf_s] = dep_s

    surge_count = len(per_surge_results)
    bf_count = len(base_fees_wei)
    all_surges_passed = surges_passed == surge_count and surge_count > 0
    if dual_executed == 0:
        all_same_blk = False
        all_two_burns = False
    all_invariants_passed = bool(
        all_surges_passed and all_zero_res and all_disjoint and all_same_blk and all_two_burns
    )

    return {
        **_authority_flags(),
        "all_surges_passed": all_surges_passed,
        "all_invariants_passed": all_invariants_passed,
        "surge_count": surge_count,
        "base_fee_count": bf_count,
        "total_cells": surge_count * bf_count,
        "surges_passed_count": surges_passed,
        "dual_splits_executed_count": dual_executed,
        "dual_splits_passed_count": dual_passed,
        "all_zero_wei_residuals": all_zero_res,
        "all_pool_disjointness_verified": all_disjoint,
        "all_same_block_verified": all_same_blk,
        "all_two_tokens_burned_verified": all_two_burns,
        "dual_2tx_wins_count": dual_wins,
        "winner_counts_by_strategy": winner_counts,
        "first_2tx_crossover_surge_eth_wei_by_base_fee": first_crossover,
        "max_dual_2tx_gain_vs_best_single_wei": str(max_dual_gain),
        "counterfactual_1tx_gas_estimate": counterfactual_1tx_gas_estimate,
        "counterfactual_only": True,
        "max_counterfactual_1tx_gas_savings_wei": str(max_cf_savings),
        "measured_gas_by_surge": measured_gas_by_surge,
    }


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


def _parse_single_tx_logs(
    *,
    logs: list[Any],
    reth_cs: str,
    ekubo_cs: str,
    univ4_cs: str,
    wsteth_cs: str,
    atomic_executor_cs: str,
    expected_reth_burn_wei: int,
    expected_ekubo_pool_id: str,
    expected_univ4_pool_id: str | None,
    is_twohop: bool,
) -> dict[str, Any]:
    """Decode and verify TokensBurned + venue swap + wstETH conservation logs for one tx."""
    all_burned = extract_all_tokens_burned_events(
        logs,
        expected_reth_address=reth_cs,
        expected_burner=atomic_executor_cs,
    )
    tokens_burned_count = len(all_burned)
    burned_evt = all_burned[0] if tokens_burned_count == 1 else None
    single_burn_ok = tokens_burned_count == 1 and burned_evt is not None
    reth_burned = int(burned_evt["reth_amount_wei"]) if burned_evt is not None else 0
    eth_redeemed = int(burned_evt["eth_amount_wei"]) if burned_evt is not None else 0

    ek_evt = extract_ekubo_swap_event(
        logs,
        expected_ekubo_address=ekubo_cs,
        expected_sender=atomic_executor_cs,
        expected_pool_id=expected_ekubo_pool_id,
    )
    ekubo_ok = False
    ekubo_eth_owed = 0
    ekubo_reth_out = 0
    ekubo_wsteth_out = 0
    ekubo_pool_id_seen: str | None = None
    if ek_evt is not None:
        ekubo_pool_id_seen = str(ek_evt["pool_id"]).lower()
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
    univ4_wsteth_in = 0
    univ4_reth_out = 0
    univ4_pool_id_seen: str | None = None
    wsteth_xfer_ok = False
    wsteth_xfer_wei = 0
    wsteth_conservation_ok = False

    if is_twohop and expected_univ4_pool_id is not None:
        v4_evt = extract_univ4_swap_event(
            logs,
            expected_pool_manager_address=univ4_cs,
            expected_pool_id=expected_univ4_pool_id,
            expected_sender=atomic_executor_cs,
        )
        if v4_evt is not None and bool(v4_evt.get("pool_id_matches")):
            univ4_pool_id_seen = str(v4_evt["pool_id"]).lower()
            a0 = int(v4_evt["amount0"])
            a1 = int(v4_evt["amount1"])
            if a0 < 0 and a1 > 0:
                univ4_wsteth_in = -a0
                univ4_reth_out = a1
                univ4_ok = True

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

    swaps_ok = wsteth_conservation_ok if is_twohop else ekubo_ok
    reth_swapped = univ4_reth_out if is_twohop else ekubo_reth_out
    eth_owed = ekubo_eth_owed
    tokens_burned_matches = single_burn_ok and reth_burned == expected_reth_burn_wei

    return {
        "tokens_burned_event_count": tokens_burned_count,
        "single_burn_verified": single_burn_ok,
        "tokens_burned_matches_expected": tokens_burned_matches,
        "reth_burned_wei": reth_burned,
        "eth_redeemed_wei": eth_redeemed,
        "eth_owed_wei": eth_owed,
        "reth_swapped_wei": reth_swapped,
        "ekubo_pool_id": ekubo_pool_id_seen,
        "ekubo_swap_verified": ekubo_ok,
        "univ4_pool_id": univ4_pool_id_seen,
        "univ4_swap_verified": univ4_ok,
        "wsteth_conservation": {
            "wsteth_amount_unit": WSTETH_AMOUNT_UNIT,
            "ekubo_wsteth_out_wei": str(ekubo_wsteth_out),
            "wsteth_transfer_wei": str(wsteth_xfer_wei),
            "univ4_wsteth_in_wei": str(univ4_wsteth_in),
            "wsteth_transfer_verified": wsteth_xfer_ok,
            "wsteth_conservation_verified": wsteth_conservation_ok,
        }
        if is_twohop
        else None,
        "all_venue_swaps_verified": swaps_ok,
    }


def _execute_and_verify_single_1tx_on_w3(
    w3: Web3,
    *,
    strategy_name: str,
    path_name: str,
    reth_contract: Any,
    weth_contract: Any,
    wsteth_contract: Any,
    reth_cs: str,
    ekubo_cs: str,
    univ4_cs: str,
    wsteth_cs: str,
    atomic_executor_cs: str,
    operator: Any,
    coinbase_cs: str,
    calldata: str,
    expected_calldata_bytes: int,
    expected_reth_burn_wei: int,
    expected_ekubo_pool_id: str,
    expected_univ4_pool_id: str | None,
    is_twohop: bool,
    applied_bribe_wei: int,
    execution_base_fee_wei: int,
    use_access_list: bool,
    raw_txs_out: list[str],
) -> dict[str, Any]:
    """Execute one packed 1-tx strategy on Osaka Anvil and verify 0-wei residuals."""
    op_cs = Web3.to_checksum_address(operator.address)
    exec_cs = Web3.to_checksum_address(normalize_address(atomic_executor_cs))
    cb_cs = Web3.to_checksum_address(normalize_address(coinbase_cs))
    calldata_bytes = len(bytes.fromhex(calldata.removeprefix("0x")))
    if calldata_bytes != expected_calldata_bytes:
        raise RuntimeError(
            f"unexpected {path_name} calldata length: {calldata_bytes} != {expected_calldata_bytes}"
        )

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
    nonce = int(w3.eth.get_transaction_count(op_cs))
    max_fee = max(
        (execution_base_fee_wei * _ADMITTED_FEE_MULTIPLIER_BPS) // BPS_DENOM,
        execution_base_fee_wei,
    )
    raw_bytes, raw_hex = _sign_eip1559_tx(
        operator,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=nonce,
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

    parsed = _parse_single_tx_logs(
        logs=list(receipt["logs"]),
        reth_cs=reth_cs,
        ekubo_cs=ekubo_cs,
        univ4_cs=univ4_cs,
        wsteth_cs=wsteth_cs,
        atomic_executor_cs=atomic_executor_cs,
        expected_reth_burn_wei=expected_reth_burn_wei,
        expected_ekubo_pool_id=expected_ekubo_pool_id,
        expected_univ4_pool_id=expected_univ4_pool_id,
        is_twohop=is_twohop,
    )
    reth_burned = int(parsed["reth_burned_wei"])
    eth_owed = int(parsed["eth_owed_wei"])
    eth_redeemed = int(parsed["eth_redeemed_wei"])
    swaps_ok = bool(parsed["all_venue_swaps_verified"])
    single_burn_ok = bool(parsed["single_burn_verified"])
    gross_profit = eth_redeemed - eth_owed if (status == 1 and single_burn_ok and swaps_ok) else 0
    exec_eth_delta = exec_eth_after - exec_eth_before
    exec_eth_residual = exec_eth_delta - (gross_profit - bribe_paid) if status == 1 else 0
    coinbase_residual = (cb_eth_after - cb_eth_before) - (bribe_paid + gas_used * priority_tip)
    operator_residual = (op_eth_before - op_eth_after) - tx_gas_fee
    log_reth_residual = (
        reth_burned - int(parsed["reth_swapped_wei"]) if (single_burn_ok and swaps_ok) else 0
    )
    log_eth_residual = (
        (exec_eth_delta + bribe_paid + eth_owed) - eth_redeemed
        if (status == 1 and single_burn_ok and swaps_ok)
        else 0
    )

    zero_inventory_start = (
        exec_eth_before == 0
        and exec_reth_before == 0
        and exec_weth_before == 0
        and exec_wsteth_before == 0
    )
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
        and bool(parsed["tokens_burned_matches_expected"])
        and swaps_ok
    )
    net_at_exec = gross_profit - tx_gas_fee
    passed = bool(
        zero_wei_residuals and block_base_fee == execution_base_fee_wei and gross_profit > 0
    )

    record: dict[str, Any] = {
        "strategy": strategy_name,
        "tx_count": 1,
        "path": path_name,
        "executed_on_fork": True,
        "execution_skipped_reason": None,
        "passed": passed,
        "executor_address": normalize_address(atomic_executor_cs),
        "tx_hash": _receipt_tx_hash_hex(receipt),
        "block_number": int(receipt["blockNumber"]),
        "nonce": nonce,
        "status": status,
        "gas_used": gas_used,
        "calldata_bytes": calldata_bytes,
        "access_list_entries": len(access_list),
        "access_list_storage_keys": sum(len(e.get("storageKeys") or ()) for e in access_list),
        "effective_gas_price_wei": str(eff_gas_price),
        "block_base_fee_wei": str(block_base_fee),
        "tx_gas_fee_wei": str(tx_gas_fee),
        "expected_reth_burn_wei": str(expected_reth_burn_wei),
        "total_reth_burned_wei": str(reth_burned),
        "total_eth_owed_wei": str(eth_owed),
        "total_eth_redeemed_wei": str(eth_redeemed),
        "total_gross_profit_wei": str(gross_profit),
        "total_bribe_paid_wei": str(bribe_paid),
        "net_profit_at_execution_wei": str(net_at_exec),
        "ekubo_pool_id": parsed["ekubo_pool_id"],
        "univ4_pool_id": parsed["univ4_pool_id"],
        "tokens_burned_event_count": int(parsed["tokens_burned_event_count"]),
        "single_burn_verified": single_burn_ok,
        "zero_inventory_start": zero_inventory_start,
        "zero_wei_residuals": zero_wei_residuals,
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
    }
    if is_twohop:
        record["two_hop_conservation"] = parsed["wsteth_conservation"]
    return record


def _build_skipped_single_1tx(
    *,
    strategy_name: str,
    path_name: str,
    atomic_executor_cs: str,
    reason: str,
    is_twohop: bool,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "strategy": strategy_name,
        "tx_count": 1,
        "path": path_name,
        "executed_on_fork": False,
        "execution_skipped_reason": reason,
        "passed": False,
        "executor_address": normalize_address(atomic_executor_cs),
        "tx_hash": None,
        "block_number": None,
        "nonce": None,
        "status": None,
        "gas_used": 0,
        "calldata_bytes": 0,
        "access_list_entries": 0,
        "access_list_storage_keys": 0,
        "effective_gas_price_wei": "0",
        "block_base_fee_wei": "0",
        "tx_gas_fee_wei": "0",
        "expected_reth_burn_wei": "0",
        "total_reth_burned_wei": "0",
        "total_eth_owed_wei": "0",
        "total_eth_redeemed_wei": "0",
        "total_gross_profit_wei": "0",
        "total_bribe_paid_wei": "0",
        "net_profit_at_execution_wei": "0",
        "ekubo_pool_id": None,
        "univ4_pool_id": None,
        "tokens_burned_event_count": 0,
        "single_burn_verified": False,
        "zero_inventory_start": True,
        "zero_wei_residuals": False,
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
    }
    if is_twohop:
        record["two_hop_conservation"] = None
    return record


def _execute_and_verify_dual_2tx_on_w3(
    w3: Web3,
    *,
    reth_contract: Any,
    weth_contract: Any,
    wsteth_contract: Any,
    reth_cs: str,
    ekubo_cs: str,
    univ4_cs: str,
    wsteth_cs: str,
    atomic_executor_cs: str,
    operator: Any,
    coinbase_cs: str,
    tx1_calldata: str,
    tx2_calldata: str,
    q_ek_split_wei: int,
    q_ws_split_wei: int,
    expected_direct_ekubo_pool_id: str,
    expected_twohop_ekubo_pool_id: str,
    expected_twohop_univ4_pool_id: str,
    tx1_bribe_wei: int,
    tx2_bribe_wei: int,
    execution_base_fee_wei: int,
    counterfactual_1tx_gas_estimate: int,
    use_access_list: bool,
    raw_txs_out: list[str],
) -> dict[str, Any]:
    """Execute tx1 (Ekubo 100B) + tx2 (wstETH 164B) sequentially in ONE Osaka Anvil block."""
    op_cs = Web3.to_checksum_address(operator.address)
    exec_cs = Web3.to_checksum_address(normalize_address(atomic_executor_cs))
    cb_cs = Web3.to_checksum_address(normalize_address(coinbase_cs))

    tx1_cd_bytes = len(bytes.fromhex(tx1_calldata.removeprefix("0x")))
    tx2_cd_bytes = len(bytes.fromhex(tx2_calldata.removeprefix("0x")))
    if tx1_cd_bytes != ATOMIC_EKUBO_PACKED_CALLDATA_BYTES:
        raise RuntimeError(
            f"unexpected tx1 Ekubo packed calldata length: {tx1_cd_bytes} != "
            f"{ATOMIC_EKUBO_PACKED_CALLDATA_BYTES}"
        )
    if tx2_cd_bytes != ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES:
        raise RuntimeError(
            f"unexpected tx2 wstETH two-hop packed calldata length: {tx2_cd_bytes} != "
            f"{ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES}"
        )

    exec_eth_before = int(w3.eth.get_balance(exec_cs))
    exec_reth_before = int(reth_contract.functions.balanceOf(exec_cs).call())
    exec_weth_before = int(weth_contract.functions.balanceOf(exec_cs).call())
    exec_wsteth_before = int(wsteth_contract.functions.balanceOf(exec_cs).call())
    op_eth_before = int(w3.eth.get_balance(op_cs))
    cb_eth_before = int(w3.eth.get_balance(cb_cs))

    al1 = _build_access_list_safe(
        w3,
        sender_cs=op_cs,
        target_cs=exec_cs,
        calldata=tx1_calldata,
        coinbase_cs=cb_cs,
        use_access_list=use_access_list,
    )
    al2 = _build_access_list_safe(
        w3,
        sender_cs=op_cs,
        target_cs=exec_cs,
        calldata=tx2_calldata,
        coinbase_cs=cb_cs,
        use_access_list=use_access_list,
    )

    nonce_1 = int(w3.eth.get_transaction_count(op_cs))
    nonce_2 = nonce_1 + 1
    max_fee = max(
        (execution_base_fee_wei * _ADMITTED_FEE_MULTIPLIER_BPS) // BPS_DENOM,
        execution_base_fee_wei,
    )
    raw_1, hex_1 = _sign_eip1559_tx(
        operator,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=nonce_1,
        to_address=exec_cs,
        data=tx1_calldata,
        gas_limit=_DEFAULT_EXEC_GAS_LIMIT,
        max_fee_per_gas_wei=max_fee,
        max_priority_fee_per_gas_wei=0,
        access_list=al1 or None,
    )
    raw_2, hex_2 = _sign_eip1559_tx(
        operator,
        chain_id=ETHEREUM_MAINNET_CHAIN_ID,
        nonce=nonce_2,
        to_address=exec_cs,
        data=tx2_calldata,
        gas_limit=_DEFAULT_EXEC_GAS_LIMIT,
        max_fee_per_gas_wei=max_fee,
        max_priority_fee_per_gas_wei=0,
        access_list=al2 or None,
    )
    raw_txs_out.append(hex_1)
    raw_txs_out.append(hex_2)

    # Mine tx1 (nonce n) and tx2 (nonce n+1) sequentially in ONE Osaka block.
    _rpc_request(w3, "evm_setAutomine", [False])
    try:
        _rpc_request(w3, "anvil_setNextBlockBaseFeePerGas", [hex(execution_base_fee_wei)])
        tx1_hash = w3.eth.send_raw_transaction(raw_1)
        tx2_hash = w3.eth.send_raw_transaction(raw_2)
        _rpc_request(w3, "evm_mine", [])
    finally:
        _rpc_request(w3, "evm_setAutomine", [True])

    r1 = w3.eth.wait_for_transaction_receipt(tx1_hash, timeout=30)
    r2 = w3.eth.wait_for_transaction_receipt(tx2_hash, timeout=30)
    b1 = w3.eth.get_block(r1["blockNumber"])
    b2 = w3.eth.get_block(r2["blockNumber"])

    exec_eth_after = int(w3.eth.get_balance(exec_cs))
    exec_reth_after = int(reth_contract.functions.balanceOf(exec_cs).call())
    exec_weth_after = int(weth_contract.functions.balanceOf(exec_cs).call())
    exec_wsteth_after = int(wsteth_contract.functions.balanceOf(exec_cs).call())
    op_eth_after = int(w3.eth.get_balance(op_cs))
    cb_eth_after = int(w3.eth.get_balance(cb_cs))

    st1 = int(r1["status"])
    st2 = int(r2["status"])
    g1 = int(r1["gasUsed"])
    g2 = int(r2["gasUsed"])
    combined_gas = g1 + g2
    eff_p1 = int(r1.get("effectiveGasPrice", 0))
    eff_p2 = int(r2.get("effectiveGasPrice", 0))
    bf1 = int(b1.get("baseFeePerGas", 0))
    bf2 = int(b2.get("baseFeePerGas", 0))
    fee1 = g1 * eff_p1
    fee2 = g2 * eff_p2
    total_tx_fee = fee1 + fee2
    tip1 = max(0, eff_p1 - bf1)
    tip2 = max(0, eff_p2 - bf2)
    bribe1_paid = tx1_bribe_wei if st1 == 1 else 0
    bribe2_paid = tx2_bribe_wei if st2 == 1 else 0
    total_bribe = bribe1_paid + bribe2_paid

    p1 = _parse_single_tx_logs(
        logs=list(r1["logs"]),
        reth_cs=reth_cs,
        ekubo_cs=ekubo_cs,
        univ4_cs=univ4_cs,
        wsteth_cs=wsteth_cs,
        atomic_executor_cs=atomic_executor_cs,
        expected_reth_burn_wei=q_ek_split_wei,
        expected_ekubo_pool_id=expected_direct_ekubo_pool_id,
        expected_univ4_pool_id=None,
        is_twohop=False,
    )
    p2 = _parse_single_tx_logs(
        logs=list(r2["logs"]),
        reth_cs=reth_cs,
        ekubo_cs=ekubo_cs,
        univ4_cs=univ4_cs,
        wsteth_cs=wsteth_cs,
        atomic_executor_cs=atomic_executor_cs,
        expected_reth_burn_wei=q_ws_split_wei,
        expected_ekubo_pool_id=expected_twohop_ekubo_pool_id,
        expected_univ4_pool_id=expected_twohop_univ4_pool_id,
        is_twohop=True,
    )

    tx1_reth = int(p1["reth_burned_wei"])
    tx1_owed = int(p1["eth_owed_wei"])
    tx1_red = int(p1["eth_redeemed_wei"])
    tx1_gross = (
        tx1_red - tx1_owed
        if (st1 == 1 and p1["single_burn_verified"] and p1["all_venue_swaps_verified"])
        else 0
    )

    tx2_reth = int(p2["reth_burned_wei"])
    tx2_owed = int(p2["eth_owed_wei"])
    tx2_red = int(p2["eth_redeemed_wei"])
    tx2_gross = (
        tx2_red - tx2_owed
        if (st2 == 1 and p2["single_burn_verified"] and p2["all_venue_swaps_verified"])
        else 0
    )

    total_reth = tx1_reth + tx2_reth
    total_owed = tx1_owed + tx2_owed
    total_red = tx1_red + tx2_red
    total_gross = tx1_gross + tx2_gross
    net_at_exec = total_gross - total_tx_fee

    exec_eth_delta = exec_eth_after - exec_eth_before
    both_ok = st1 == 1 and st2 == 1
    exec_eth_residual = exec_eth_delta - (total_gross - total_bribe) if both_ok else 0
    coinbase_residual = (cb_eth_after - cb_eth_before) - (total_bribe + g1 * tip1 + g2 * tip2)
    operator_residual = (op_eth_before - op_eth_after) - total_tx_fee
    swaps_ok = bool(p1["all_venue_swaps_verified"] and p2["all_venue_swaps_verified"])
    tokens_burned_total = int(p1["tokens_burned_event_count"]) + int(
        p2["tokens_burned_event_count"]
    )
    two_burns_ok = bool(
        p1["single_burn_verified"]
        and p2["single_burn_verified"]
        and p1["tokens_burned_matches_expected"]
        and p2["tokens_burned_matches_expected"]
        and tokens_burned_total == 2
    )
    log_reth_residual = (
        total_reth - (int(p1["reth_swapped_wei"]) + int(p2["reth_swapped_wei"]))
        if (two_burns_ok and swaps_ok)
        else 0
    )
    log_eth_residual = (
        (exec_eth_delta + total_bribe + total_owed) - total_red
        if (both_ok and two_burns_ok and swaps_ok)
        else 0
    )

    tx1_ek_pid = p1["ekubo_pool_id"]
    tx2_ek_pid = p2["ekubo_pool_id"]
    tx2_v4_pid = p2["univ4_pool_id"]
    pool_disjoint_ok = bool(
        p1["ekubo_swap_verified"]
        and p2["ekubo_swap_verified"]
        and p2["univ4_swap_verified"]
        and tx1_ek_pid == expected_direct_ekubo_pool_id.lower()
        and tx2_ek_pid == expected_twohop_ekubo_pool_id.lower()
        and tx2_v4_pid == expected_twohop_univ4_pool_id.lower()
        and tx1_ek_pid != tx2_ek_pid
        and tx1_ek_pid != tx2_v4_pid
        and tx2_ek_pid != tx2_v4_pid
    )

    blk1 = int(r1["blockNumber"])
    blk2 = int(r2["blockNumber"])
    idx1 = int(r1["transactionIndex"])
    idx2 = int(r2["transactionIndex"])
    same_block_ok = bool(blk1 == blk2 and idx1 < idx2)
    consec_nonce_ok = bool(nonce_2 == nonce_1 + 1)

    zero_inventory_start = (
        exec_eth_before == 0
        and exec_reth_before == 0
        and exec_weth_before == 0
        and exec_wsteth_before == 0
    )
    zero_wei_residuals = bool(
        both_ok
        and zero_inventory_start
        and exec_reth_after == 0
        and exec_weth_after == 0
        and exec_wsteth_after == 0
        and exec_eth_residual == 0
        and coinbase_residual == 0
        and operator_residual == 0
        and log_reth_residual == 0
        and log_eth_residual == 0
        and two_burns_ok
        and swaps_ok
    )
    passed = bool(
        zero_wei_residuals
        and same_block_ok
        and consec_nonce_ok
        and pool_disjoint_ok
        and bf1 == execution_base_fee_wei
        and bf2 == execution_base_fee_wei
        and tx1_gross > 0
        and tx2_gross > 0
        and total_gross == tx1_gross + tx2_gross
    )

    ek_bps, ws_bps = _compute_dual_shares_bps(tx1_reth, tx2_reth)
    return {
        "strategy": STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
        "tx_count": 2,
        "paths": ["executeAtomicBurnEkuboPacked", "executeAtomicBurnWstethTwoHopPacked"],
        "executed_on_fork": True,
        "dual_split_executed": True,
        "skip_reason": None,
        "passed": passed,
        "executor_address": normalize_address(atomic_executor_cs),
        "same_block_verified": same_block_ok,
        "consecutive_nonces_verified": consec_nonce_ok,
        "pool_disjointness_verified": pool_disjoint_ok,
        "tx1_ekubo_pool_id": tx1_ek_pid,
        "tx2_ekubo_pool_id": tx2_ek_pid,
        "tx2_univ4_pool_id": tx2_v4_pid,
        "tx1_gas_used": g1,
        "tx2_gas_used": g2,
        "combined_gas_used": combined_gas,
        "tx1_calldata_bytes": tx1_cd_bytes,
        "tx2_calldata_bytes": tx2_cd_bytes,
        "combined_calldata_bytes": tx1_cd_bytes + tx2_cd_bytes,
        "tx1_reth_burned_wei": str(tx1_reth),
        "tx2_reth_burned_wei": str(tx2_reth),
        "total_reth_burned_wei": str(total_reth),
        "ekubo_share_bps": ek_bps,
        "wsteth_share_bps": ws_bps,
        "total_eth_owed_wei": str(total_owed),
        "total_eth_redeemed_wei": str(total_red),
        "total_gross_profit_wei": str(total_gross),
        "total_bribe_paid_wei": str(total_bribe),
        "total_tx_gas_fee_wei": str(total_tx_fee),
        "net_profit_at_execution_wei": str(net_at_exec),
        "tokens_burned_event_count": tokens_burned_total,
        "two_tokens_burned_verified": two_burns_ok,
        "zero_inventory_start": zero_inventory_start,
        "zero_wei_residuals": zero_wei_residuals,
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
        "counterfactual_1tx_gas_bound": {
            "counterfactual_only": True,
            "counterfactual_1tx_gas_estimate": counterfactual_1tx_gas_estimate,
            "combined_2tx_gas_used": combined_gas,
            "gas_savings_vs_2tx": combined_gas - counterfactual_1tx_gas_estimate,
        },
        "tx1": {
            "path": "executeAtomicBurnEkuboPacked",
            "tx_hash": _receipt_tx_hash_hex(r1),
            "block_number": blk1,
            "transaction_index": idx1,
            "nonce": nonce_1,
            "status": st1,
            "gas_used": g1,
            "calldata_bytes": tx1_cd_bytes,
            "access_list_entries": len(al1),
            "effective_gas_price_wei": str(eff_p1),
            "block_base_fee_wei": str(bf1),
            "tx_gas_fee_wei": str(fee1),
            "expected_reth_burn_wei": str(q_ek_split_wei),
            "reth_burned_wei": str(tx1_reth),
            "eth_owed_wei": str(tx1_owed),
            "eth_redeemed_wei": str(tx1_red),
            "gross_profit_wei": str(tx1_gross),
            "bribe_paid_wei": str(bribe1_paid),
            "tokens_burned_event_count": int(p1["tokens_burned_event_count"]),
            "single_burn_verified": bool(p1["single_burn_verified"]),
            "ekubo_pool_id": tx1_ek_pid,
            "ekubo_swap_verified": bool(p1["ekubo_swap_verified"]),
        },
        "tx2": {
            "path": "executeAtomicBurnWstethTwoHopPacked",
            "tx_hash": _receipt_tx_hash_hex(r2),
            "block_number": blk2,
            "transaction_index": idx2,
            "nonce": nonce_2,
            "status": st2,
            "gas_used": g2,
            "calldata_bytes": tx2_cd_bytes,
            "access_list_entries": len(al2),
            "effective_gas_price_wei": str(eff_p2),
            "block_base_fee_wei": str(bf2),
            "tx_gas_fee_wei": str(fee2),
            "expected_reth_burn_wei": str(q_ws_split_wei),
            "reth_burned_wei": str(tx2_reth),
            "eth_owed_wei": str(tx2_owed),
            "eth_redeemed_wei": str(tx2_red),
            "gross_profit_wei": str(tx2_gross),
            "bribe_paid_wei": str(bribe2_paid),
            "tokens_burned_event_count": int(p2["tokens_burned_event_count"]),
            "single_burn_verified": bool(p2["single_burn_verified"]),
            "ekubo_pool_id": tx2_ek_pid,
            "ekubo_swap_verified": bool(p2["ekubo_swap_verified"]),
            "univ4_pool_id": tx2_v4_pid,
            "univ4_swap_verified": bool(p2["univ4_swap_verified"]),
            "two_hop_conservation": p2["wsteth_conservation"],
        },
    }


def _build_skipped_dual_2tx(
    *,
    atomic_executor_cs: str,
    reason: str,
    counterfactual_1tx_gas_estimate: int,
) -> dict[str, Any]:
    return {
        "strategy": STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
        "tx_count": 2,
        "paths": ["executeAtomicBurnEkuboPacked", "executeAtomicBurnWstethTwoHopPacked"],
        "executed_on_fork": False,
        "dual_split_executed": False,
        "skip_reason": reason,
        "passed": False,
        "executor_address": normalize_address(atomic_executor_cs),
        "same_block_verified": False,
        "consecutive_nonces_verified": False,
        "pool_disjointness_verified": False,
        "tx1_ekubo_pool_id": None,
        "tx2_ekubo_pool_id": None,
        "tx2_univ4_pool_id": None,
        "tx1_gas_used": 0,
        "tx2_gas_used": 0,
        "combined_gas_used": 0,
        "tx1_calldata_bytes": 0,
        "tx2_calldata_bytes": 0,
        "combined_calldata_bytes": 0,
        "tx1_reth_burned_wei": "0",
        "tx2_reth_burned_wei": "0",
        "total_reth_burned_wei": "0",
        "ekubo_share_bps": 0,
        "wsteth_share_bps": 0,
        "total_eth_owed_wei": "0",
        "total_eth_redeemed_wei": "0",
        "total_gross_profit_wei": "0",
        "total_bribe_paid_wei": "0",
        "total_tx_gas_fee_wei": "0",
        "net_profit_at_execution_wei": "0",
        "tokens_burned_event_count": 0,
        "two_tokens_burned_verified": False,
        "zero_inventory_start": True,
        "zero_wei_residuals": False,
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
        "counterfactual_1tx_gas_bound": {
            "counterfactual_only": True,
            "counterfactual_1tx_gas_estimate": counterfactual_1tx_gas_estimate,
            "combined_2tx_gas_used": 0,
            "gas_savings_vs_2tx": 0,
        },
        "tx1": None,
        "tx2": None,
    }


# ---------------------------------------------------------------------------
# End-to-end orchestration on an active loopback Anvil Web3
# ---------------------------------------------------------------------------


def run_dual_deep_2tx_osaka_drill_on_w3(
    w3: Web3,
    *,
    anvil_backend: Literal["local", "docker"],
    fork_url: str,
    hardfork: str = DEFAULT_HARDFORK,
    artifacts_dir: Path = DEFAULT_ARTIFACTS_DIR,
    reth_address: str = ROCKET_TOKEN_RETH_ADDRESS,
    ekubo_core_address: str = EKUBO_CORE_ADDRESS,
    univ4_pool_manager_address: str = UNIV4_POOL_MANAGER_ADDRESS,
    weth_address: str = WETH_ADDRESS,
    wsteth_address: str = WSTETH_ADDRESS,
    surge_deposits_eth: str = DEFAULT_SURGE_DEPOSITS_ETH_STR,
    base_fees_gwei: str = DEFAULT_BASE_FEES_GWEI_STR,
    bribe_wei: int = DEFAULT_BRIBE_WEI,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    execution_base_fee_wei: int = DEFAULT_EXECUTION_BASE_FEE_WEI,
    sizing_grid_steps: int = DEFAULT_SIZING_GRID_STEPS,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    counterfactual_1tx_gas_estimate: int = DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE,
    use_access_list: bool = True,
    slippage_bps: int = DEFAULT_SLIPPAGE_BPS,
    ekubo_per_crossed_tick_gas: int = 0,
    wsteth_per_crossed_tick_gas: int = 0,
) -> dict[str, Any]:
    """Run the multi-surge 2-tx dual-deep whale Osaka drill on an active loopback Anvil Web3."""
    validated = validate_dual_deep_2tx_params(
        anvil_backend=anvil_backend,
        hardfork=hardfork,
        fork_url=fork_url,
        fork_block=1,
        surge_deposits_eth=surge_deposits_eth,
        base_fees_gwei=base_fees_gwei,
        bribe_wei=bribe_wei,
        bribe_share_bps=bribe_share_bps,
        execution_base_fee_wei=execution_base_fee_wei,
        sizing_grid_steps=sizing_grid_steps,
        min_dual_leg_reth_wei=min_dual_leg_reth_wei,
        counterfactual_1tx_gas_estimate=counterfactual_1tx_gas_estimate,
        startup_timeout_s=1,
        slippage_bps=slippage_bps,
        ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
        wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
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
    weth_cs = Web3.to_checksum_address(normalize_address(weth_address))
    wsteth_cs = Web3.to_checksum_address(normalize_address(wsteth_address))
    if int(normalize_address(wsteth_cs), 16) >= int(normalize_address(reth_cs), 16):
        raise ValueError("wsteth_address must be strictly less than reth_address for UniV4")

    code_map: dict[str, bytes] = {}
    for label, addr_cs in (
        ("rETH", reth_cs),
        ("Ekubo Core", ekubo_cs),
        ("Uniswap v4 PoolManager", univ4_cs),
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
        require_wsteth_two_hop=True,
    )
    atomic_fn_names = {
        item.get("name")
        for item in atomic_abi
        if isinstance(item, Mapping) and item.get("type") == "function"
    }
    for req_fn in (
        "executeAtomicBurnEkubo",
        "executeAtomicBurnEkuboPacked",
        "executeAtomicBurnWstethTwoHop",
        "executeAtomicBurnWstethTwoHopPacked",
    ):
        if req_fn not in atomic_fn_names:
            raise ValueError(
                f"OasisAtomicRethBurnExecutor artifact missing {req_fn}; rebuild contracts"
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

    reth_contract = w3.eth.contract(address=reth_cs, abi=_RETH_DRILL_ABI)
    weth_contract = w3.eth.contract(address=weth_cs, abi=_ERC20_BALANCE_ABI)
    wsteth_contract = w3.eth.contract(address=wsteth_cs, abi=_ERC20_BALANCE_ABI)

    reth_eth_before_injection = int(w3.eth.get_balance(reth_cs))
    exchange_rate_wad, _one_reth_eth, rate_source = _read_reth_exchange_rate_wad(
        reth_contract,
        WAD,
    )

    direct_pool_config_bytes = parse_pool_config(DEFAULT_EKUBO_POOL_CONFIG_HEX)
    twohop_pool_config_bytes = parse_pool_config(DEFAULT_WSTETH_TWO_HOP_EKUBO_POOL_CONFIG)
    sqrt_ratio_limit = parse_sqrt_ratio_limit(DEFAULT_SQRT_RATIO_LIMIT_HEX)
    univ4_sqrt_price_limit_x96 = parse_sqrt_price_limit_x96(DEFAULT_UNIV4_SQRT_PRICE_LIMIT_X96)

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
    atomic_executor_cs = Web3.to_checksum_address(atomic_exec.address)
    if (
        int(w3.eth.get_balance(atomic_executor_cs)) != 0
        or int(reth_contract.functions.balanceOf(atomic_executor_cs).call()) != 0
        or int(weth_contract.functions.balanceOf(atomic_executor_cs).call()) != 0
        or int(wsteth_contract.functions.balanceOf(atomic_executor_cs).call()) != 0
    ):
        raise RuntimeError("atomic executor must start with 0 wei ETH/rETH/WETH/wstETH")

    expected_direct_ekubo_pool_id = derive_ekubo_pool_id(
        token0=_ZERO_ADDRESS,
        token1=reth_cs,
        pool_config=direct_pool_config_bytes,
    ).lower()
    expected_twohop_ekubo_pool_id = derive_ekubo_pool_id(
        token0=_ZERO_ADDRESS,
        token1=wsteth_cs,
        pool_config=twohop_pool_config_bytes,
    ).lower()
    expected_twohop_univ4_pool_id = derive_univ4_pool_id(
        currency0=wsteth_cs,
        reth_address=reth_cs,
        fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
        tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
    ).lower()
    pool_disjointness_verified = (
        expected_direct_ekubo_pool_id != expected_twohop_ekubo_pool_id
        and expected_direct_ekubo_pool_id != expected_twohop_univ4_pool_id
        and expected_twohop_ekubo_pool_id != expected_twohop_univ4_pool_id
    )
    if not pool_disjointness_verified:
        raise RuntimeError("Ekubo Direct and wstETH Two-Hop pool IDs are not strictly disjoint")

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
        raise RuntimeError(f"deadline {deadline} exceeds packed uint32/uint64 safety bound")

    # Capture pristine base snapshot BEFORE any synthetic collateral surge injection.
    base_snapshot_id = _rpc_request(w3, "evm_snapshot", [])

    def _revert_to_base_snapshot() -> None:
        nonlocal base_snapshot_id
        reverted = _rpc_request(w3, "evm_revert", [base_snapshot_id])
        if not reverted:
            raise RuntimeError(f"evm_revert failed for base snapshot {base_snapshot_id}")
        base_snapshot_id = _rpc_request(w3, "evm_snapshot", [])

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
            univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
            univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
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

    surges_wei: tuple[int, ...] = validated["surge_deposits_eth_wei"]
    base_fees_wei: tuple[int, ...] = validated["base_fees_wei"]
    exec_bf: int = validated["execution_base_fee_wei"]
    grid_steps: int = validated["sizing_grid_steps"]
    min_dual_leg: int = validated["min_dual_leg_reth_wei"]
    effective_min_dual_leg: int = min_dual_leg if min_dual_leg > 0 else 1
    cf_1tx_gas: int = validated["counterfactual_1tx_gas_estimate"]
    bribe_share_bps_val: int = validated["bribe_share_bps"]
    slippage_bps_val: int = validated["slippage_bps"]

    def _apply_slippage(eth_in_wei: int) -> int:
        if slippage_bps_val == 0:
            return eth_in_wei
        return min(
            _MAX_UINT96,
            (eth_in_wei * (BPS_DENOM + slippage_bps_val) + BPS_DENOM - 1) // BPS_DENOM,
        )

    all_raw_txs: list[str] = []
    per_surge_results: list[dict[str, Any]] = []

    for surge_idx, surge_dep_wei in enumerate(surges_wei, 1):
        _revert_to_base_snapshot()

        reth_eth_after_injection = reth_eth_before_injection + surge_dep_wei
        _rpc_request(w3, "anvil_setBalance", [reth_cs, hex(reth_eth_after_injection)])
        if int(w3.eth.get_balance(reth_cs)) != reth_eth_after_injection:
            raise RuntimeError(
                f"anvil_setBalance failed for surge_{surge_idx:02d} ({surge_dep_wei} wei)"
            )

        max_burnable = _safe_max_burnable_reth_wei(
            reth_contract,
            reth_eth_balance_wei=reth_eth_after_injection,
            exchange_rate_wad=exchange_rate_wad,
        )
        if max_burnable > _MAX_UINT96 or max_burnable > _MAX_INT128:
            raise RuntimeError(
                f"max_burnable_reth_wei {max_burnable} exceeds packed uint96/int128 bounds"
            )

        # Optimize all 3 strategies on the exact live Mainnet pool state for this surge.
        ek_best, _ = optimize_single_venue_exact_out(
            _quote_ekubo,
            max_reth_wei=max_burnable,
            grid_steps=grid_steps,
        )
        ws_best, _ = optimize_single_venue_exact_out(
            _quote_twohop,
            max_reth_wei=max_burnable,
            grid_steps=grid_steps,
        )
        dual_plan = optimize_dual_deep_split_exact_out(
            quote_ekubo=_quote_ekubo,
            quote_twohop=_quote_twohop,
            max_reth_wei=max_burnable,
            min_leg_reth_wei=min_dual_leg,
            grid_steps=grid_steps,
            ekubo_single_best=ek_best,
            twohop_single_best=ws_best,
        )

        # Guard against 1-wei rETH exchange-rate rounding between tx1 and tx2 when fully saturated.
        if (
            dual_plan.feasible
            and dual_plan.ekubo_leg_quote is not None
            and dual_plan.wsteth_leg_quote is not None
        ):
            e1 = int(reth_contract.functions.getEthValue(dual_plan.q_ek_split_wei).call())
            e2 = int(reth_contract.functions.getEthValue(dual_plan.q_ws_split_wei).call())
            if e1 + e2 + _RATE_ROUNDING_CUSHION_ETH_WEI > reth_eth_after_injection:
                trim_q = max(1, (_RATE_ROUNDING_CUSHION_ETH_WEI * WAD) // exchange_rate_wad + 1)
                if dual_plan.q_ws_split_wei > trim_q:
                    adj_ws = dual_plan.q_ws_split_wei - trim_q
                    adj_ws_quote = _quote_twohop(adj_ws)
                    if adj_ws_quote.feasible and adj_ws_quote.positive_spread:
                        dual_plan = DualSplitPlan(
                            feasible=True,
                            unconstrained_split_preferred_both_venues=(
                                dual_plan.unconstrained_split_preferred_both_venues
                            ),
                            q_ek_split_wei=dual_plan.q_ek_split_wei,
                            q_ws_split_wei=adj_ws,
                            ekubo_leg_quote=dual_plan.ekubo_leg_quote,
                            wsteth_leg_quote=adj_ws_quote,
                            skip_reason=None,
                        )

        surge_snapshot_id = _rpc_request(w3, "evm_snapshot", [])

        def _revert_to_surge_snapshot() -> None:
            nonlocal surge_snapshot_id
            ok_rev = _rpc_request(w3, "evm_revert", [surge_snapshot_id])
            if not ok_rev:
                raise RuntimeError(f"evm_revert failed for surge snapshot {surge_snapshot_id}")
            surge_snapshot_id = _rpc_request(w3, "evm_snapshot", [])

        strategies_out: dict[str, dict[str, Any]] = {}

        # Strategy 1: ekubo_direct_only_1tx (100B packed)
        _revert_to_surge_snapshot()
        if ek_best.feasible and ek_best.positive_spread:
            ek_bribe = (
                min(requested_bribe, ek_best.gross_spread_wei - 1)
                if ek_best.gross_spread_wei > 1
                else 0
            )
            ek_cd = encode_atomic_ekubo_packed_calldata(
                pool_config=direct_pool_config_bytes,
                abs_swap_amount_wei=ek_best.reth_out_wei,
                sqrt_ratio_limit=sqrt_ratio_limit,
                bribe_wei=ek_bribe,
                min_reth_out_wei=ek_best.reth_out_wei,
                deadline=deadline,
                min_net_eth_after_bribe_wei=1,
                skip_ahead=0,
                minipools=(),
            )
            strategies_out[STRATEGY_EKUBO_DIRECT_1TX] = _execute_and_verify_single_1tx_on_w3(
                w3,
                strategy_name=STRATEGY_EKUBO_DIRECT_1TX,
                path_name="executeAtomicBurnEkuboPacked",
                reth_contract=reth_contract,
                weth_contract=weth_contract,
                wsteth_contract=wsteth_contract,
                reth_cs=reth_cs,
                ekubo_cs=ekubo_cs,
                univ4_cs=univ4_cs,
                wsteth_cs=wsteth_cs,
                atomic_executor_cs=atomic_executor_cs,
                operator=operator,
                coinbase_cs=coinbase_cs,
                calldata=ek_cd,
                expected_calldata_bytes=ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
                expected_reth_burn_wei=ek_best.reth_out_wei,
                expected_ekubo_pool_id=expected_direct_ekubo_pool_id,
                expected_univ4_pool_id=None,
                is_twohop=False,
                applied_bribe_wei=ek_bribe,
                execution_base_fee_wei=exec_bf,
                use_access_list=use_access_list,
                raw_txs_out=all_raw_txs,
            )
        else:
            strategies_out[STRATEGY_EKUBO_DIRECT_1TX] = _build_skipped_single_1tx(
                strategy_name=STRATEGY_EKUBO_DIRECT_1TX,
                path_name="executeAtomicBurnEkuboPacked",
                atomic_executor_cs=atomic_executor_cs,
                reason=ek_best.revert_reason or "no_positive_spread_on_fork",
                is_twohop=False,
            )

        # Strategy 2: wsteth_two_hop_only_1tx (164B packed)
        _revert_to_surge_snapshot()
        if ws_best.feasible and ws_best.positive_spread:
            ws_bribe = (
                min(requested_bribe, ws_best.gross_spread_wei - 1)
                if ws_best.gross_spread_wei > 1
                else 0
            )
            ws_cd = encode_atomic_wsteth_two_hop_packed_calldata(
                ekubo_pool_config=twohop_pool_config_bytes,
                intermediate_token=wsteth_cs,
                univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
                univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
                ekubo_skip_ahead=0,
                reth_out_wei=ws_best.reth_out_wei,
                ekubo_sqrt_ratio_limit=sqrt_ratio_limit,
                bribe_wei=ws_bribe,
                max_eth_owed_wei=_apply_slippage(ws_best.eth_in_wei),
                min_reth_out_wei=ws_best.reth_out_wei,
                deadline=deadline,
                univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
                min_net_eth_after_bribe_wei=1,
                univ4_hooks=_ZERO_ADDRESS,
                minipools=(),
                reth_address=reth_cs,
            )
            strategies_out[STRATEGY_WSTETH_TWO_HOP_1TX] = _execute_and_verify_single_1tx_on_w3(
                w3,
                strategy_name=STRATEGY_WSTETH_TWO_HOP_1TX,
                path_name="executeAtomicBurnWstethTwoHopPacked",
                reth_contract=reth_contract,
                weth_contract=weth_contract,
                wsteth_contract=wsteth_contract,
                reth_cs=reth_cs,
                ekubo_cs=ekubo_cs,
                univ4_cs=univ4_cs,
                wsteth_cs=wsteth_cs,
                atomic_executor_cs=atomic_executor_cs,
                operator=operator,
                coinbase_cs=coinbase_cs,
                calldata=ws_cd,
                expected_calldata_bytes=ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
                expected_reth_burn_wei=ws_best.reth_out_wei,
                expected_ekubo_pool_id=expected_twohop_ekubo_pool_id,
                expected_univ4_pool_id=expected_twohop_univ4_pool_id,
                is_twohop=True,
                applied_bribe_wei=ws_bribe,
                execution_base_fee_wei=exec_bf,
                use_access_list=use_access_list,
                raw_txs_out=all_raw_txs,
            )
        else:
            strategies_out[STRATEGY_WSTETH_TWO_HOP_1TX] = _build_skipped_single_1tx(
                strategy_name=STRATEGY_WSTETH_TWO_HOP_1TX,
                path_name="executeAtomicBurnWstethTwoHopPacked",
                atomic_executor_cs=atomic_executor_cs,
                reason=ws_best.revert_reason or "no_positive_spread_on_fork",
                is_twohop=True,
            )

        # Strategy 3: dual_deep_sequential_2tx (tx1=100B Ekubo + tx2=164B wstETH in ONE block)
        _revert_to_surge_snapshot()
        if (
            dual_plan.feasible
            and dual_plan.ekubo_leg_quote is not None
            and dual_plan.wsteth_leg_quote is not None
        ):
            ek_leg_q = dual_plan.ekubo_leg_quote
            ws_leg_q = dual_plan.wsteth_leg_quote
            tx1_bribe = (
                min(requested_bribe, ek_leg_q.gross_spread_wei - 1)
                if ek_leg_q.gross_spread_wei > 1
                else 0
            )
            tx2_bribe = (
                min(requested_bribe, ws_leg_q.gross_spread_wei - 1)
                if ws_leg_q.gross_spread_wei > 1
                else 0
            )
            tx1_cd = encode_atomic_ekubo_packed_calldata(
                pool_config=direct_pool_config_bytes,
                abs_swap_amount_wei=dual_plan.q_ek_split_wei,
                sqrt_ratio_limit=sqrt_ratio_limit,
                bribe_wei=tx1_bribe,
                min_reth_out_wei=dual_plan.q_ek_split_wei,
                deadline=deadline,
                min_net_eth_after_bribe_wei=1,
                skip_ahead=0,
                minipools=(),
            )
            tx2_cd = encode_atomic_wsteth_two_hop_packed_calldata(
                ekubo_pool_config=twohop_pool_config_bytes,
                intermediate_token=wsteth_cs,
                univ4_fee=DEFAULT_WSTETH_TWO_HOP_UNIV4_FEE,
                univ4_tick_spacing=DEFAULT_WSTETH_TWO_HOP_UNIV4_TICK_SPACING,
                ekubo_skip_ahead=0,
                reth_out_wei=dual_plan.q_ws_split_wei,
                ekubo_sqrt_ratio_limit=sqrt_ratio_limit,
                bribe_wei=tx2_bribe,
                max_eth_owed_wei=_apply_slippage(ws_leg_q.eth_in_wei),
                min_reth_out_wei=dual_plan.q_ws_split_wei,
                deadline=deadline,
                univ4_sqrt_price_limit_x96=univ4_sqrt_price_limit_x96,
                min_net_eth_after_bribe_wei=1,
                univ4_hooks=_ZERO_ADDRESS,
                minipools=(),
                reth_address=reth_cs,
            )
            strategies_out[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX] = _execute_and_verify_dual_2tx_on_w3(
                w3,
                reth_contract=reth_contract,
                weth_contract=weth_contract,
                wsteth_contract=wsteth_contract,
                reth_cs=reth_cs,
                ekubo_cs=ekubo_cs,
                univ4_cs=univ4_cs,
                wsteth_cs=wsteth_cs,
                atomic_executor_cs=atomic_executor_cs,
                operator=operator,
                coinbase_cs=coinbase_cs,
                tx1_calldata=tx1_cd,
                tx2_calldata=tx2_cd,
                q_ek_split_wei=dual_plan.q_ek_split_wei,
                q_ws_split_wei=dual_plan.q_ws_split_wei,
                expected_direct_ekubo_pool_id=expected_direct_ekubo_pool_id,
                expected_twohop_ekubo_pool_id=expected_twohop_ekubo_pool_id,
                expected_twohop_univ4_pool_id=expected_twohop_univ4_pool_id,
                tx1_bribe_wei=tx1_bribe,
                tx2_bribe_wei=tx2_bribe,
                execution_base_fee_wei=exec_bf,
                counterfactual_1tx_gas_estimate=cf_1tx_gas,
                use_access_list=use_access_list,
                raw_txs_out=all_raw_txs,
            )
        else:
            strategies_out[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX] = _build_skipped_dual_2tx(
                atomic_executor_cs=atomic_executor_cs,
                reason=dual_plan.skip_reason or "insufficient_dual_venue_positive_spread",
                counterfactual_1tx_gas_estimate=cf_1tx_gas,
            )

        multi_bf = compute_surge_multi_base_fee_comparison(
            strategies=strategies_out,
            base_fees_wei=base_fees_wei,
            bribe_share_bps=bribe_share_bps_val,
            counterfactual_1tx_gas_estimate=cf_1tx_gas,
        )

        executed_any = any(strategies_out[n]["executed_on_fork"] is True for n in STRATEGY_NAMES)
        all_executed_passed = all(
            strategies_out[n]["passed"] is True
            for n in STRATEGY_NAMES
            if strategies_out[n]["executed_on_fork"] is True
        )
        surge_passed = bool(executed_any and all_executed_passed)

        per_surge_results.append(
            {
                "surge_id": f"surge_{surge_idx:02d}",
                "synthetic_surge_deposit_eth_wei": str(surge_dep_wei),
                "reth_eth_balance_after_injection_wei": str(reth_eth_after_injection),
                "max_burnable_reth_wei": str(max_burnable),
                "sizing_quotes": {
                    STRATEGY_EKUBO_DIRECT_1TX: ek_best.to_dict(),
                    STRATEGY_WSTETH_TWO_HOP_1TX: ws_best.to_dict(),
                    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: dual_plan.to_dict(),
                },
                "strategies": strategies_out,
                "multi_base_fee_comparison": multi_bf,
                "surge_passed": surge_passed,
            }
        )

    summary = compute_drill_summary(
        per_surge_results=per_surge_results,
        base_fees_wei=base_fees_wei,
        counterfactual_1tx_gas_estimate=cf_1tx_gas,
    )

    report: dict[str, Any] = {
        "schema": DRILL_SCHEMA,
        "generated_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "disclaimer": DISCLAIMER,
        "real_state_only": False,
        "raw_signed_tx_redacted": True,
        "all_surges_passed": summary["all_surges_passed"],
        "all_invariants_passed": summary["all_invariants_passed"],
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
            "weth_address": normalize_address(weth_cs),
            "weth_code_sha256": sha256_hex(code_map["WETH9"]),
            "wsteth_address": normalize_address(wsteth_cs),
            "wsteth_code_sha256": sha256_hex(code_map["wstETH"]),
            "atomic_executor_address": normalize_address(atomic_executor_cs),
            "ekubo_direct_pool_id": expected_direct_ekubo_pool_id,
            "wsteth_leg1_pool_id": expected_twohop_ekubo_pool_id,
            "wsteth_leg2_pool_id": expected_twohop_univ4_pool_id,
            "pool_disjointness_verified": True,
            "reth_eth_balance_before_injection_wei": str(reth_eth_before_injection),
            "exchange_rate_wad": str(exchange_rate_wad),
            "exchange_rate_source": rate_source,
            "surge_deposits_eth_wei": [str(d) for d in surges_wei],
            "base_fees_wei": [str(bf) for bf in base_fees_wei],
            "bribe_wei": str(requested_bribe),
            "bribe_share_bps": bribe_share_bps_val,
            "sizing_grid_steps": grid_steps,
            "min_dual_leg_reth_wei": str(effective_min_dual_leg),
            "counterfactual_1tx_gas_estimate": cf_1tx_gas,
            "counterfactual_only": True,
        },
        "per_surge_results": per_surge_results,
        "summary": summary,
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
    return type(value) is str and bool(pattern.fullmatch(value))


def _is_nonzero_hash32(value: object) -> bool:
    return type(value) is str and bool(_HASH32_RE.fullmatch(value)) and value != _ZERO_HASH32


def _verify_single_1tx_record(
    rec: object,
    *,
    expected_name: str,
    expected_path: str,
    expected_calldata_bytes: int,
    expected_ekubo_pool_id: str,
    expected_univ4_pool_id: str | None,
    max_burn: int,
) -> bool:
    if not isinstance(rec, Mapping):
        return False
    if (
        rec.get("strategy") != expected_name
        or rec.get("tx_count") != 1
        or rec.get("path") != expected_path
    ):
        return False
    executed = rec.get("executed_on_fork")
    passed = rec.get("passed")
    if type(executed) is not bool or type(passed) is not bool:
        return False
    gas_u = rec.get("gas_used")
    cd_b = rec.get("calldata_bytes")
    al_e = rec.get("access_list_entries")
    if type(gas_u) is not int or type(cd_b) is not int or type(al_e) is not int:
        return False
    if gas_u < 0 or cd_b < 0 or al_e < 0:
        return False
    for nn_k in (
        "total_reth_burned_wei",
        "total_eth_owed_wei",
        "total_eth_redeemed_wei",
        "total_bribe_paid_wei",
        "tx_gas_fee_wei",
    ):
        if not _is_dec_str(rec.get(nn_k), pattern=_NONNEG_DEC_RE):
            return False
    for sg_k in ("total_gross_profit_wei", "net_profit_at_execution_wei"):
        if not _is_dec_str(rec.get(sg_k), pattern=_SIGNED_DEC_RE):
            return False
    if not executed:
        return (
            not passed
            and gas_u == 0
            and cd_b == 0
            and rec.get("tx_hash") is None
            and rec.get("status") is None
            and rec.get("total_reth_burned_wei") == "0"
            and rec.get("total_gross_profit_wei") == "0"
        )
    if (
        not _is_nonzero_hash32(rec.get("tx_hash"))
        or type(rec.get("status")) is not int
        or rec["status"] not in (0, 1)
        or gas_u < _MIN_TX_GAS
        or cd_b != expected_calldata_bytes
    ):
        return False
    reth_b = int(rec["total_reth_burned_wei"], 10)
    eth_owed = int(rec["total_eth_owed_wei"], 10)
    eth_red = int(rec["total_eth_redeemed_wei"], 10)
    gross_p = int(rec["total_gross_profit_wei"], 10)
    tx_fee = int(rec["tx_gas_fee_wei"], 10)
    if reth_b > max_burn:
        return False
    if passed:
        res_map = rec.get("residuals_wei")
        if (
            rec["status"] != 1
            or rec.get("zero_wei_residuals") is not True
            or rec.get("single_burn_verified") is not True
            or rec.get("tokens_burned_event_count") != 1
            or rec.get("zero_inventory_start") is not True
            or rec.get("executor_reth_after_wei") != "0"
            or rec.get("executor_weth_after_wei") != "0"
            or rec.get("executor_wsteth_after_wei") != "0"
            or not isinstance(res_map, Mapping)
            or not res_map
            or any(v != "0" for v in res_map.values())
            or rec.get("ekubo_pool_id") != expected_ekubo_pool_id
            or gross_p <= 0
            or gross_p != eth_red - eth_owed
            or int(rec["net_profit_at_execution_wei"], 10) != gross_p - tx_fee
        ):
            return False
        if expected_univ4_pool_id is not None:
            thc = rec.get("two_hop_conservation")
            if (
                rec.get("univ4_pool_id") != expected_univ4_pool_id
                or not isinstance(thc, Mapping)
                or thc.get("wsteth_conservation_verified") is not True
            ):
                return False
    return True


def _verify_dual_2tx_record(
    rec: object,
    *,
    expected_direct_ekubo_pool_id: str,
    expected_twohop_ekubo_pool_id: str,
    expected_twohop_univ4_pool_id: str,
    max_burn: int,
    cf_1tx_gas: int,
) -> bool:
    if not isinstance(rec, Mapping):
        return False
    if (
        rec.get("strategy") != STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
        or rec.get("tx_count") != 2
        or rec.get("paths")
        != ["executeAtomicBurnEkuboPacked", "executeAtomicBurnWstethTwoHopPacked"]
    ):
        return False
    executed = rec.get("executed_on_fork")
    dual_exec = rec.get("dual_split_executed")
    passed = rec.get("passed")
    if (
        type(executed) is not bool
        or type(dual_exec) is not bool
        or executed is not dual_exec
        or type(passed) is not bool
    ):
        return False

    for int_k in (
        "tx1_gas_used",
        "tx2_gas_used",
        "combined_gas_used",
        "tx1_calldata_bytes",
        "tx2_calldata_bytes",
        "combined_calldata_bytes",
        "ekubo_share_bps",
        "wsteth_share_bps",
        "tokens_burned_event_count",
    ):
        v = rec.get(int_k)
        if type(v) is not int or v < 0:
            return False

    g1 = rec["tx1_gas_used"]
    g2 = rec["tx2_gas_used"]
    comb_g = rec["combined_gas_used"]
    if comb_g != g1 + g2:
        return False
    if rec["combined_calldata_bytes"] != rec["tx1_calldata_bytes"] + rec["tx2_calldata_bytes"]:
        return False

    cf_bound = rec.get("counterfactual_1tx_gas_bound")
    if (
        not isinstance(cf_bound, Mapping)
        or cf_bound.get("counterfactual_only") is not True
        or cf_bound.get("counterfactual_1tx_gas_estimate") != cf_1tx_gas
        or cf_bound.get("combined_2tx_gas_used") != comb_g
        or type(cf_bound.get("gas_savings_vs_2tx")) is not int
    ):
        return False
    exp_saved = comb_g - cf_1tx_gas if executed else 0
    if cf_bound["gas_savings_vs_2tx"] != exp_saved:
        return False

    for nn_k in (
        "tx1_reth_burned_wei",
        "tx2_reth_burned_wei",
        "total_reth_burned_wei",
        "total_eth_owed_wei",
        "total_eth_redeemed_wei",
        "total_bribe_paid_wei",
        "total_tx_gas_fee_wei",
    ):
        if not _is_dec_str(rec.get(nn_k), pattern=_NONNEG_DEC_RE):
            return False
    for sg_k in ("total_gross_profit_wei", "net_profit_at_execution_wei"):
        if not _is_dec_str(rec.get(sg_k), pattern=_SIGNED_DEC_RE):
            return False

    if not executed:
        return (
            not passed
            and type(rec.get("skip_reason")) is str
            and bool(rec["skip_reason"])
            and comb_g == 0
            and rec["combined_calldata_bytes"] == 0
            and rec["total_reth_burned_wei"] == "0"
            and rec["total_gross_profit_wei"] == "0"
            and rec.get("tx1") is None
            and rec.get("tx2") is None
        )

    if rec.get("skip_reason") is not None:
        return False
    if (
        g1 < _MIN_TX_GAS
        or g2 < _MIN_TX_GAS
        or rec["tx1_calldata_bytes"] != ATOMIC_EKUBO_PACKED_CALLDATA_BYTES
        or rec["tx2_calldata_bytes"] != ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
    ):
        return False

    q1 = int(rec["tx1_reth_burned_wei"], 10)
    q2 = int(rec["tx2_reth_burned_wei"], 10)
    q_tot = int(rec["total_reth_burned_wei"], 10)
    if q_tot != q1 + q2 or q_tot > max_burn:
        return False

    tx1 = rec.get("tx1")
    tx2 = rec.get("tx2")
    if not isinstance(tx1, Mapping) or not isinstance(tx2, Mapping):
        return False
    if (
        not _is_nonzero_hash32(tx1.get("tx_hash"))
        or not _is_nonzero_hash32(tx2.get("tx_hash"))
        or tx1["tx_hash"] == tx2["tx_hash"]
        or tx1.get("gas_used") != g1
        or tx2.get("gas_used") != g2
        or tx1.get("calldata_bytes") != ATOMIC_EKUBO_PACKED_CALLDATA_BYTES
        or tx2.get("calldata_bytes") != ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
        or tx1.get("reth_burned_wei") != rec["tx1_reth_burned_wei"]
        or tx2.get("reth_burned_wei") != rec["tx2_reth_burned_wei"]
    ):
        return False

    if passed:
        if q1 <= 0 or q2 <= 0:
            return False
        exp_ek_bps, exp_ws_bps = _compute_dual_shares_bps(q1, q2)
        if rec["ekubo_share_bps"] != exp_ek_bps or rec["wsteth_share_bps"] != exp_ws_bps:
            return False
        res_map = rec.get("residuals_wei")
        if (
            tx1.get("status") != 1
            or tx2.get("status") != 1
            or type(tx1.get("block_number")) is not int
            or type(tx2.get("block_number")) is not int
            or tx1["block_number"] != tx2["block_number"]
            or type(tx1.get("transaction_index")) is not int
            or type(tx2.get("transaction_index")) is not int
            or tx1["transaction_index"] >= tx2["transaction_index"]
            or type(tx1.get("nonce")) is not int
            or type(tx2.get("nonce")) is not int
            or tx2["nonce"] != tx1["nonce"] + 1
            or rec.get("same_block_verified") is not True
            or rec.get("consecutive_nonces_verified") is not True
            or rec.get("pool_disjointness_verified") is not True
            or rec.get("tx1_ekubo_pool_id") != expected_direct_ekubo_pool_id
            or rec.get("tx2_ekubo_pool_id") != expected_twohop_ekubo_pool_id
            or rec.get("tx2_univ4_pool_id") != expected_twohop_univ4_pool_id
            or rec["tx1_ekubo_pool_id"] == rec["tx2_ekubo_pool_id"]
            or rec.get("tokens_burned_event_count") != 2
            or rec.get("two_tokens_burned_verified") is not True
            or rec.get("zero_inventory_start") is not True
            or rec.get("zero_wei_residuals") is not True
            or rec.get("executor_reth_after_wei") != "0"
            or rec.get("executor_weth_after_wei") != "0"
            or rec.get("executor_wsteth_after_wei") != "0"
            or not isinstance(res_map, Mapping)
            or not res_map
            or any(v != "0" for v in res_map.values())
        ):
            return False
        thc = tx2.get("two_hop_conservation")
        if not isinstance(thc, Mapping) or thc.get("wsteth_conservation_verified") is not True:
            return False
        tot_owed = int(rec["total_eth_owed_wei"], 10)
        tot_red = int(rec["total_eth_redeemed_wei"], 10)
        tot_gross = int(rec["total_gross_profit_wei"], 10)
        tot_fee = int(rec["total_tx_gas_fee_wei"], 10)
        if (
            tot_gross <= 0
            or tot_gross != tot_red - tot_owed
            or int(rec["net_profit_at_execution_wei"], 10) != tot_gross - tot_fee
        ):
            return False
    return True


def verify_dual_deep_2tx_osaka_drill_report(payload: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-dual-deep-2tx-osaka-drill.v1`` reports."""
    if not isinstance(payload, Mapping):
        return False
    if _contains_float(payload) or _has_unlocked_nested_authority(payload):
        return False
    if payload.get("schema") != DRILL_SCHEMA:
        return False
    if (
        payload.get("shadow_only") is not True
        or payload.get("real_state_only") is not False
        or payload.get("raw_signed_tx_redacted") is not True
    ):
        return False
    for flag in _AUTHORITY_FLAG_KEYS:
        if payload.get(flag) is not False:
            return False

    digest = payload.get("report_sha256")
    if type(digest) is not str or _SHA256_RE.fullmatch(digest) is None:
        return False
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != digest:
        return False

    prov = payload.get("fork_provenance")
    if not isinstance(prov, Mapping):
        return False
    if (
        prov.get("chain_id") != ETHEREUM_MAINNET_CHAIN_ID
        or prov.get("hardfork") not in SUPPORTED_HARDFORKS
        or prov.get("anvil_backend") not in ("local", "docker")
        or prov.get("pool_disjointness_verified") is not True
        or prov.get("counterfactual_only") is not True
    ):
        return False
    for blk_k in ("fork_block_number", "state_block_number"):
        v = prov.get(blk_k)
        if type(v) is not int or v < 1:
            return False
    for h_k in (
        "fork_block_hash",
        "state_block_hash",
        "ekubo_direct_pool_id",
        "wsteth_leg1_pool_id",
        "wsteth_leg2_pool_id",
    ):
        if not _is_nonzero_hash32(prov.get(h_k)):
            return False
    p_ek_direct = str(prov["ekubo_direct_pool_id"])
    p_ws_leg1 = str(prov["wsteth_leg1_pool_id"])
    p_ws_leg2 = str(prov["wsteth_leg2_pool_id"])
    if len({p_ek_direct, p_ws_leg1, p_ws_leg2}) != 3:
        return False
    for sha_k in (
        "reth_code_sha256",
        "ekubo_code_sha256",
        "univ4_code_sha256",
        "weth_code_sha256",
        "wsteth_code_sha256",
    ):
        sv = prov.get(sha_k)
        if type(sv) is not str or _SHA256_RE.fullmatch(sv) is None:
            return False
    for addr_k in (
        "reth_address",
        "ekubo_core_address",
        "univ4_pool_manager_address",
        "weth_address",
        "wsteth_address",
        "atomic_executor_address",
    ):
        av = prov.get(addr_k)
        if type(av) is not str or _LOWER_ADDR_RE.fullmatch(av) is None:
            return False

    if (
        not _is_dec_str(prov.get("reth_eth_balance_before_injection_wei"), pattern=_NONNEG_DEC_RE)
        or not _is_dec_str(prov.get("exchange_rate_wad"), pattern=_POS_DEC_RE)
        or not _is_dec_str(prov.get("execution_base_fee_wei"), pattern=_POS_DEC_RE)
        or not _is_dec_str(prov.get("min_dual_leg_reth_wei"), pattern=_POS_DEC_RE)
        or not _is_dec_str(prov.get("bribe_wei"), pattern=_NONNEG_DEC_RE)
    ):
        return False
    bal_before = int(prov["reth_eth_balance_before_injection_wei"], 10)
    ex_rate = int(prov["exchange_rate_wad"], 10)

    bribe_share_bps = prov.get("bribe_share_bps")
    cf_1tx_gas = prov.get("counterfactual_1tx_gas_estimate")
    if type(bribe_share_bps) is not int or not (0 <= bribe_share_bps <= BPS_DENOM):
        return False
    if type(cf_1tx_gas) is not int or cf_1tx_gas < _MIN_TX_GAS:
        return False

    raw_surges = prov.get("surge_deposits_eth_wei")
    raw_bfs = prov.get("base_fees_wei")
    if (
        not isinstance(raw_surges, list)
        or not raw_surges
        or len(raw_surges) > MAX_SURGE_COUNT
        or not all(_is_dec_str(x, pattern=_POS_DEC_RE) for x in raw_surges)
    ):
        return False
    if (
        not isinstance(raw_bfs, list)
        or not raw_bfs
        or not all(_is_dec_str(x, pattern=_POS_DEC_RE) for x in raw_bfs)
    ):
        return False
    surges_ints = [int(x, 10) for x in raw_surges]
    bfs_ints = [int(x, 10) for x in raw_bfs]
    if surges_ints != sorted(set(surges_ints)) or bfs_ints != sorted(set(bfs_ints)):
        return False

    per_surges = payload.get("per_surge_results")
    if not isinstance(per_surges, list) or len(per_surges) != len(surges_ints):
        return False

    for idx, (surge, exp_dep) in enumerate(zip(per_surges, surges_ints, strict=True), 1):
        if not isinstance(surge, Mapping):
            return False
        if surge.get("surge_id") != f"surge_{idx:02d}":
            return False
        if (
            not _is_dec_str(surge.get("synthetic_surge_deposit_eth_wei"), pattern=_POS_DEC_RE)
            or int(surge["synthetic_surge_deposit_eth_wei"], 10) != exp_dep
            or not _is_dec_str(
                surge.get("reth_eth_balance_after_injection_wei"), pattern=_POS_DEC_RE
            )
            or not _is_dec_str(surge.get("max_burnable_reth_wei"), pattern=_POS_DEC_RE)
        ):
            return False
        bal_after = int(surge["reth_eth_balance_after_injection_wei"], 10)
        max_burn = int(surge["max_burnable_reth_wei"], 10)
        if bal_after != bal_before + exp_dep or max_burn > (bal_after * WAD) // ex_rate:
            return False

        strats = surge.get("strategies")
        if not isinstance(strats, Mapping) or set(strats) != _STRATEGY_SET:
            return False

        if not _verify_single_1tx_record(
            strats[STRATEGY_EKUBO_DIRECT_1TX],
            expected_name=STRATEGY_EKUBO_DIRECT_1TX,
            expected_path="executeAtomicBurnEkuboPacked",
            expected_calldata_bytes=ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
            expected_ekubo_pool_id=p_ek_direct,
            expected_univ4_pool_id=None,
            max_burn=max_burn,
        ):
            return False
        if not _verify_single_1tx_record(
            strats[STRATEGY_WSTETH_TWO_HOP_1TX],
            expected_name=STRATEGY_WSTETH_TWO_HOP_1TX,
            expected_path="executeAtomicBurnWstethTwoHopPacked",
            expected_calldata_bytes=ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
            expected_ekubo_pool_id=p_ws_leg1,
            expected_univ4_pool_id=p_ws_leg2,
            max_burn=max_burn,
        ):
            return False
        if not _verify_dual_2tx_record(
            strats[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX],
            expected_direct_ekubo_pool_id=p_ek_direct,
            expected_twohop_ekubo_pool_id=p_ws_leg1,
            expected_twohop_univ4_pool_id=p_ws_leg2,
            max_burn=max_burn,
            cf_1tx_gas=cf_1tx_gas,
        ):
            return False

        exec_any = any(strats[n]["executed_on_fork"] is True for n in STRATEGY_NAMES)
        all_exec_pass = all(
            strats[n]["passed"] is True
            for n in STRATEGY_NAMES
            if strats[n]["executed_on_fork"] is True
        )
        if surge.get("surge_passed") is not bool(exec_any and all_exec_pass):
            return False

        table = surge.get("multi_base_fee_comparison")
        if not isinstance(table, list):
            return False
        expected_table = compute_surge_multi_base_fee_comparison(
            strategies=strats,
            base_fees_wei=bfs_ints,
            bribe_share_bps=bribe_share_bps,
            counterfactual_1tx_gas_estimate=cf_1tx_gas,
        )
        if canonical_json(table) != canonical_json(expected_table):
            return False

    expected_summary = compute_drill_summary(
        per_surge_results=per_surges,
        base_fees_wei=bfs_ints,
        counterfactual_1tx_gas_estimate=cf_1tx_gas,
    )
    if (
        payload.get("all_surges_passed") is not expected_summary["all_surges_passed"]
        or payload.get("all_invariants_passed") is not expected_summary["all_invariants_passed"]
    ):
        return False
    return bool(payload.get("summary") == expected_summary)


def render_dual_deep_2tx_osaka_drill_markdown(report: Mapping[str, Any]) -> str:
    """Render deterministic pure-integer Markdown summary of a verified 2-tx Osaka drill report."""
    if not verify_dual_deep_2tx_osaka_drill_report(report):
        raise ValueError("cannot render Markdown for unverified dual-deep 2-tx Osaka drill report")

    prov = report["fork_provenance"]
    summary = report["summary"]

    def _fmt_eth(val_str: object, *, frac: int = 6) -> str:
        return format_fixed_decimal(int(str(val_str), 10), decimals=18, frac_digits=frac)

    lines: list[str] = [
        "# Wave 51 Mainnet Osaka Anvil 2-tx Sequential Dual-Deep Whale Execution Drill",
        "",
        f"- **Schema**: `{report['schema']}`",
        f"- **Report SHA-256**: `{report['report_sha256']}`",
        f"- **Generated (UTC)**: `{report['generated_at_utc']}`",
        f"- **Fork Block**: `{prov['fork_block_number']}` (`{prov['fork_block_hash']}`)",
        f"- **Hardfork / Backend**: `{prov['hardfork']}` / `{prov['anvil_backend']}`",
        f"- **Real State Only**: `{report['real_state_only']}` (synthetic collateral sweep)",
        (
            f"- **Pool Disjointness Verified**: `{prov['pool_disjointness_verified']}` "
            f"(Ekubo Direct `{prov['ekubo_direct_pool_id'][:14]}...` != "
            f"wstETH Leg1 `{prov['wsteth_leg1_pool_id'][:14]}...` != "
            f"wstETH Leg2 `{prov['wsteth_leg2_pool_id'][:14]}...`)"
        ),
        (
            f"- **Authority Locks**: `shadow_only={report['shadow_only']}`, "
            f"`execution_eligible={report['execution_eligible']}`, "
            f"`release_permitted={report['release_permitted']}`, "
            f"`promotion_evaluated={report['promotion_evaluated']}`, "
            f"`counts_toward_direct_5bps_gate={report['counts_toward_direct_5bps_gate']}`, "
            f"`raw_signed_tx_redacted={report['raw_signed_tx_redacted']}`"
        ),
        (
            f"- **Surges Passed / Invariants Passed**: "
            f"`{summary['surges_passed_count']}/{summary['surge_count']}` / "
            f"`{summary['all_invariants_passed']}` "
            f"(2-tx Executed: `{summary['dual_splits_executed_count']}/{summary['surge_count']}`, "
            f"2-tx Wins: `{summary['dual_2tx_wins_count']}/{summary['total_cells']}` cells)"
        ),
        (
            f"- **Max Dual 2-tx Gain vs Best Single**: "
            f"`+{_fmt_eth(summary['max_dual_2tx_gain_vs_best_single_wei'])} ETH`"
        ),
        (
            f"- **Counterfactual 1-tx Gas Savings Bound (`counterfactual_only: true`, "
            f"est `{summary['counterfactual_1tx_gas_estimate']:,}` gas)**: "
            f"up to `{_fmt_eth(summary['max_counterfactual_1tx_gas_savings_wei'])} ETH`"
        ),
        "",
        "## On-Chain Execution & Gas Profile per Surge",
        "",
        (
            "| Surge | Deposit (ETH) | Max rETH | Ekubo 1tx Gas | wstETH 1tx Gas | "
            "Dual 2tx (tx1 + tx2 = Combined) | Split (Ek/ws) | Same Block | 2 Burns | Residuals |"
        ),
        "| --- | ---: | ---: | ---: | ---: | ---: | --- | --- | --- | --- |",
    ]

    for surge in report["per_surge_results"]:
        st = surge["strategies"]
        ek = st[STRATEGY_EKUBO_DIRECT_1TX]
        ws = st[STRATEGY_WSTETH_TWO_HOP_1TX]
        du = st[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
        split_txt = (
            f"{format_fixed_decimal(du['ekubo_share_bps'], decimals=2, frac_digits=2)}% / "
            f"{format_fixed_decimal(du['wsteth_share_bps'], decimals=2, frac_digits=2)}%"
            if du["dual_split_executed"]
            else f"skipped ({du['skip_reason']})"
        )
        gas_2tx_txt = (
            f"{du['tx1_gas_used']} + {du['tx2_gas_used']} = {du['combined_gas_used']}"
            if du["dual_split_executed"]
            else "skipped"
        )
        lines.append(
            f"| `{surge['surge_id']}` | "
            f"`{_fmt_eth(surge['synthetic_surge_deposit_eth_wei'], frac=2)}` | "
            f"`{_fmt_eth(surge['max_burnable_reth_wei'], frac=4)}` | "
            f"`{ek['gas_used']}` | `{ws['gas_used']}` | `{gas_2tx_txt}` | `{split_txt}` | "
            f"`{du['same_block_verified']}` | `{du['two_tokens_burned_verified']}` | "
            f"`{du['zero_wei_residuals']}` |"
        )

    lines.extend(
        [
            "",
            "## First 2-tx Crossover Surge by Base Fee",
            "",
            "| Base Fee (Gwei) | First 2-tx Crossover Surge (ETH) |",
            "| ---: | ---: |",
        ]
    )
    fc = summary["first_2tx_crossover_surge_eth_wei_by_base_fee"]
    for bf_s in prov["base_fees_wei"]:
        c_val = "none" if fc[bf_s] is None else f"{_fmt_eth(fc[bf_s], frac=2)} ETH"
        lines.append(f"| `{format_base_fee_gwei(int(bf_s, 10))}` | `{c_val}` |")

    lines.extend(
        [
            "",
            "## Multi-BaseFee Net Profit Comparison Matrix",
            "",
            (
                "| Surge (ETH) | Base Fee (Gwei) | Ekubo 1tx Net (ETH) | wstETH 1tx Net (ETH) | "
                "Dual 2tx Net (ETH) | Dual Gain vs Best Single (ETH) | "
                "CF 1tx Gas Save (ETH, `counterfactual_only`) | Winner |"
            ),
            "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
        ]
    )
    for surge in report["per_surge_results"]:
        dep_txt = _fmt_eth(surge["synthetic_surge_deposit_eth_wei"], frac=2)
        for row in surge["multi_base_fee_comparison"]:
            s_map = row["strategies"]
            lines.append(
                f"| `{dep_txt}` | `{row['base_fee_gwei_display']}` | "
                f"`{_fmt_eth(s_map[STRATEGY_EKUBO_DIRECT_1TX]['net_profit_wei'])}` | "
                f"`{_fmt_eth(s_map[STRATEGY_WSTETH_TWO_HOP_1TX]['net_profit_wei'])}` | "
                f"`{_fmt_eth(s_map[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]['net_profit_wei'])}` | "
                f"`{_fmt_eth(row['dual_2tx_gain_vs_best_single_wei'])}` | "
                f"`{_fmt_eth(row['counterfactual_1tx_gas_savings']['gas_savings_wei'])}` | "
                f"`{row['winner_strategy']}` |"
            )

    lines.extend(["", f"> {report['disclaimer']}", ""])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Process lifecycle & CLI entrypoint
# ---------------------------------------------------------------------------


def run_dual_deep_2tx_osaka_drill(
    *,
    out_path: Path,
    markdown_out_path: Path | None = None,
    anvil_backend: str = "local",
    hardfork: str = DEFAULT_HARDFORK,
    docker_image: str = DEFAULT_DOCKER_IMAGE,
    fork_url: str = DEFAULT_FORK_URL,
    fork_block: int = DEFAULT_FORK_BLOCK,
    artifacts_dir: Path = DEFAULT_ARTIFACTS_DIR,
    surge_deposits_eth: str = DEFAULT_SURGE_DEPOSITS_ETH_STR,
    base_fees_gwei: str = DEFAULT_BASE_FEES_GWEI_STR,
    bribe_wei: int = DEFAULT_BRIBE_WEI,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    execution_base_fee_wei: int = DEFAULT_EXECUTION_BASE_FEE_WEI,
    sizing_grid_steps: int = DEFAULT_SIZING_GRID_STEPS,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    counterfactual_1tx_gas_estimate: int = DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE,
    startup_timeout_s: int = DEFAULT_STARTUP_TIMEOUT_S,
    use_access_list: bool = True,
    slippage_bps: int = DEFAULT_SLIPPAGE_BPS,
    ekubo_per_crossed_tick_gas: int = 0,
    wsteth_per_crossed_tick_gas: int = 0,
) -> dict[str, Any]:
    """Validate inputs, preflight exclusive outputs, run loopback Osaka Anvil 2-tx drill."""
    _preflight_exclusive_output(out_path, "--out")
    if markdown_out_path is not None:
        _preflight_exclusive_output(markdown_out_path, "--markdown-out")
        if markdown_out_path.absolute() == out_path.absolute():
            raise ValueError("--markdown-out must differ from --out")

    validated = validate_dual_deep_2tx_params(
        anvil_backend=anvil_backend,
        hardfork=hardfork,
        fork_url=fork_url,
        fork_block=fork_block,
        surge_deposits_eth=surge_deposits_eth,
        base_fees_gwei=base_fees_gwei,
        bribe_wei=bribe_wei,
        bribe_share_bps=bribe_share_bps,
        execution_base_fee_wei=execution_base_fee_wei,
        sizing_grid_steps=sizing_grid_steps,
        min_dual_leg_reth_wei=min_dual_leg_reth_wei,
        counterfactual_1tx_gas_estimate=counterfactual_1tx_gas_estimate,
        startup_timeout_s=startup_timeout_s,
        slippage_bps=slippage_bps,
        ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
        wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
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

        report = run_dual_deep_2tx_osaka_drill_on_w3(
            w3,
            anvil_backend=backend,
            fork_url=validated["fork_url"],
            hardfork=validated["hardfork"],
            artifacts_dir=artifacts_dir,
            surge_deposits_eth=surge_deposits_eth,
            base_fees_gwei=base_fees_gwei,
            bribe_wei=validated["bribe_wei"],
            bribe_share_bps=validated["bribe_share_bps"],
            execution_base_fee_wei=validated["execution_base_fee_wei"],
            sizing_grid_steps=validated["sizing_grid_steps"],
            min_dual_leg_reth_wei=validated["min_dual_leg_reth_wei"],
            counterfactual_1tx_gas_estimate=validated["counterfactual_1tx_gas_estimate"],
            use_access_list=use_access_list,
            slippage_bps=validated["slippage_bps"],
            ekubo_per_crossed_tick_gas=validated["ekubo_per_crossed_tick_gas"],
            wsteth_per_crossed_tick_gas=validated["wsteth_per_crossed_tick_gas"],
        )
    finally:
        commands.stop_anvil(proc, container_name)

    if not verify_dual_deep_2tx_osaka_drill_report(report):
        raise RuntimeError(
            "internal self-verification failed for dual-deep 2-tx Osaka drill report"
        )

    md_content = (
        render_dual_deep_2tx_osaka_drill_markdown(report) if markdown_out_path is not None else None
    )
    write_exclusive_canonical_json(out_path, report)
    if markdown_out_path is not None and md_content is not None:
        write_exclusive_markdown(markdown_out_path, md_content)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        report = run_dual_deep_2tx_osaka_drill(
            out_path=args.out,
            markdown_out_path=args.markdown_out,
            anvil_backend=args.anvil_backend,
            hardfork=args.hardfork,
            docker_image=args.docker_image,
            fork_url=args.fork_url,
            fork_block=args.fork_block,
            artifacts_dir=args.artifacts_dir,
            surge_deposits_eth=args.surge_deposits_eth,
            base_fees_gwei=args.base_fees_gwei,
            bribe_wei=args.bribe_wei,
            bribe_share_bps=args.bribe_share_bps,
            execution_base_fee_wei=args.execution_base_fee_wei,
            sizing_grid_steps=args.sizing_grid_steps,
            min_dual_leg_reth_wei=args.min_dual_leg_reth_wei,
            counterfactual_1tx_gas_estimate=args.counterfactual_1tx_gas,
            startup_timeout_s=args.startup_timeout_s,
            use_access_list=not args.no_access_list,
            slippage_bps=args.slippage_bps,
            ekubo_per_crossed_tick_gas=args.ekubo_per_crossed_tick_gas,
            wsteth_per_crossed_tick_gas=args.wsteth_per_crossed_tick_gas,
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
        "all_surges_passed": report["all_surges_passed"],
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


__all__ = [
    "DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE",
    "DEFAULT_MIN_DUAL_LEG_RETH_WEI",
    "DEFAULT_SURGE_DEPOSITS_ETH_STR",
    "DEFAULT_SURGE_DEPOSITS_ETH_WEI",
    "DRILL_SCHEMA",
    "SINGLE_STRATEGY_NAMES",
    "STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX",
    "STRATEGY_EKUBO_DIRECT_1TX",
    "STRATEGY_NAMES",
    "STRATEGY_WSTETH_TWO_HOP_1TX",
    "WINNER_NAMES",
    "WINNER_NONE_PROFITABLE",
    "DualSplitPlan",
    "build_arg_parser",
    "compute_drill_summary",
    "compute_surge_multi_base_fee_comparison",
    "main",
    "optimize_dual_deep_split_exact_out",
    "render_dual_deep_2tx_osaka_drill_markdown",
    "run_dual_deep_2tx_osaka_drill",
    "run_dual_deep_2tx_osaka_drill_on_w3",
    "validate_dual_deep_2tx_params",
    "verify_dual_deep_2tx_osaka_drill_report",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]

if __name__ == "__main__":
    raise SystemExit(main())
