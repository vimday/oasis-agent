#!/usr/bin/env python3
"""Multi-block live 2-tx shadow rolling-window drift monitor & Osaka parity CLI.

Supports composable, strictly read-only, USD 0 modes:

1. **Offline retained-bundle composition (`0 RPC`)**:
   ``--existing-shadow-bundle-json <bundle.json>`` (repeatable) plus optional
   ``--existing-osaka-drill-json <drill.json>`` (repeatable) for offline-vs-EVM parity.
2. **Live historical/recent offset sampling (`1 + 8 * K` free RPC calls)**:
   ``--live-sample-offsets 40,20,2`` queries ``eth_blockNumber`` once (strict HTTPS, zero retries,
   reserved on ``--ledger-path``) and runs same-block 8-call free ``Multicall3`` capture +
   ``build_dual_deep_2tx_shadow_bundle`` at each ``latest - offset`` block.
3. **Live sequential head polling (`<= max_polls + 8 * N` free RPC calls)**:
   ``--live-poll-blocks N --poll-interval-s S [--max-polls P]`` polls ``eth_blockNumber`` with
   strict ``max_polls`` bound and zero retries on error/429 until ``N`` distinct new live blocks
   are captured and sealed.
4. **Optional live head-block Osaka Anvil parity verification (`--live-osaka-verify-latest`)**:
   When enabled alongside live capture, runs an unmodified-bytecode Osaka Anvil ``2-tx`` drill on
   the highest live-captured block number for the exact monitored ``--surge-eth``, verifies all
   invariants and ``fork_block_hash`` fail-closed, writes ``live_osaka_drill_blk<block>.json``
   and ``live_osaka_drill_blk<block>.md`` exclusively into ``--evidence-dir``, and feeds the drill
   into ``aggregate_dual_deep_2tx_shadow_bundles`` without altering the sealed monitor schema.

Modes compose freely (e.g. retained Wave 53 bundles + live window offsets + retained Osaka drills).

Hard safety invariants:
- ZERO private keys, ZERO signing, ZERO raw signed transactions, ZERO broadcasts, NEVER reads
  wallet configs or credential files.
- 100% pure Python ``int`` accounting (ZERO ``float``, ZERO ``assert``).
- Original SQLite ``RpcBudget`` ledger (``--ledger-path``): worst-case quota preflight checked
  before the first RPC; every request reserved BEFORE I/O and never refunded.
- Zero retries on HTTP 429, non-200, transport error, JSON-RPC error, or block-hash drift.
- Symlink-safe exclusive atomic writes (``O_CREAT | O_EXCL`` staging + atomic ``os.link``).
- Self-verifies the sealed ``oasis.reth-dual-deep-2tx-shadow-monitor.v1`` report before writing.
"""

import argparse
import inspect
import os
import re
import secrets
import shutil
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, Literal, Protocol

import httpx
from web3.exceptions import ContractLogicError, Web3Exception

# Keep the direct script entry point usable outside the repository working directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.fastpath.bridge import FastpathCallError, FastpathUnavailableError
from oasis_agent.fastpath.burn_competition import MAINNET_CHAIN_ID
from oasis_agent.fastpath.pbs_bundle import (
    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
)
from oasis_agent.fastpath.reth_dual_deep_shadow import (
    BRIBE_CONCENTRATION_MODE_FINAL_TX,
    BRIBE_POLICY_NONE,
    BRIBE_POLICY_SINGLE_TX,
    BRIBE_POLICY_TX2_FULL,
    BRIBE_POLICY_TX2_SOLVENT_SPLIT,
    CAPTURE_MODE_LIVE_MULTICALL3,
    CAPTURE_MODE_OFFLINE,
    COMPUTE_BACKEND_RUST,
    DEFAULT_DEADLINE_OFFSET_S,
    DEFAULT_SHADOW_EXECUTOR_ADDRESS,
    DEFAULT_SLIPPAGE_BPS,
    DUAL_2TX_TOTAL_CALLDATA_BYTES,
    MAX_DEADLINE_OFFSET_S,
    MAX_SLIPPAGE_BPS,
    MIN_DEADLINE_OFFSET_S,
    MIN_SLIPPAGE_BPS,
    VALID_CAPTURE_MODES,
    VALID_COMPUTE_BACKENDS,
    build_dual_deep_2tx_shadow_bundle,
    verify_dual_deep_2tx_shadow_bundle_report,
)
from oasis_agent.fastpath.reth_dual_deep_shadow_monitor import (
    DEFAULT_MAX_ANVIL_PARITY_DRIFT_BPS,
    DEFAULT_PARITY_SCOPE,
    MAX_ALLOWED_PARITY_DRIFT_BPS,
    MAX_SAMPLES,
    PARITY_SCOPE_DUAL_2TX,
    PARITY_SCOPE_SELECTED_ROUTE,
    PARITY_STATUS_EXCEEDED,
    PARITY_STATUS_NOT_EVALUATED,
    PARITY_STATUS_VERIFIED,
    VALID_PARITY_SCOPES,
    VALID_PARITY_STATUSES,
    StrictJsonError,
    aggregate_dual_deep_2tx_shadow_bundles,
    compute_parity_drift_bps,
    render_dual_deep_2tx_shadow_monitor_markdown,
    strict_json_loads,
    verify_dual_deep_2tx_shadow_monitor_report,
    verify_osaka_drill_for_parity_scope,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    BPS_SCALE,
    DEFAULT_BRIBE_SHARE_BPS,
    DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_SPLIT_GRID_STEPS,
    DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
    EXTERNAL_SINGLE_TX_INCUMBENT,
    MAX_MIN_DUAL_LEG_RETH_WEI,
    MAX_PER_CROSSED_TICK_GAS,
    MAX_SPLIT_GRID_STEPS,
    MIN_SPLIT_GRID_STEPS,
    RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
    STRATEGY_EKUBO_DIRECT_ONLY,
    STRATEGY_WSTETH_TWO_HOP_ONLY,
    WINNER_NONE_PROFITABLE,
    RustDualDeep2TxBridge,
    parse_decimal_scaled_int,
    parse_osaka_whale_drill,
)
from oasis_agent.fastpath.reth_whale_exit_split import parse_decimal_sweep
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from oasis_agent.rpc.reth_public import HttpPost, bounded_post, validate_rpc_url
from scripts.probe_reth_wsteth_pools_snapshot import (
    DEFAULT_EKUBO_STEPS,
    DEFAULT_HTTP_TIMEOUT_S,
    DEFAULT_MAX_TICKS_PER_POOL,
    DEFAULT_MIN_INTERVAL_MS,
    DEFAULT_RPC_URL,
    DEFAULT_WORDS_PER_POOL,
    MAX_EKUBO_STEPS,
    MAX_HTTP_TIMEOUT_S,
    MAX_MAX_REQUESTS,
    MAX_MAX_TICKS_PER_POOL,
    MAX_MIN_INTERVAL_MS,
    MAX_WORDS_PER_POOL,
    MIN_EKUBO_STEPS,
    MIN_HTTP_TIMEOUT_S,
    MIN_MAX_TICKS_PER_POOL,
    MIN_WORDS_PER_POOL,
    SOURCE_ALIAS,
    parse_block_tag,
    redact_rpc_url,
)
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    MAX_SURGE_DEPOSIT_ETH_WEI,
    render_dual_deep_2tx_osaka_drill_markdown,
    run_dual_deep_2tx_osaka_drill,
    verify_dual_deep_2tx_osaka_drill_report,
)
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX as DRILL_STRATEGY_DUAL_2TX,
)
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    STRATEGY_EKUBO_DIRECT_1TX as DRILL_STRATEGY_EKUBO_1TX,
)
from scripts.run_reth_dual_deep_2tx_osaka_drill import (
    STRATEGY_WSTETH_TWO_HOP_1TX as DRILL_STRATEGY_WSTETH_1TX,
)
from scripts.run_reth_dual_deep_2tx_shadow import (
    LiveCaptureFault,
    _capture_live_same_block_snapshots,
)
from scripts.run_reth_whale_exit_osaka_drill import (
    DEFAULT_BASE_FEES_GWEI_STR,
    DEFAULT_DOCKER_IMAGE,
    DEFAULT_HARDFORK,
)

DEFAULT_SURGE_ETH_STR: Final[str] = "72"
DEFAULT_MONITOR_MAX_REQUESTS: Final[int] = 64
MIN_MONITOR_MAX_REQUESTS: Final[int] = 9
DEFAULT_POLL_INTERVAL_S: Final[int] = 12
MAX_POLL_INTERVAL_S: Final[int] = 300
MAX_POLLS_CAP: Final[int] = 128

LIVE_OSAKA_ANVIL_MODES: Final[tuple[str, ...]] = ("auto", "docker", "host")
PARITY_SCOPE_CHOICES: Final[tuple[str, ...]] = (
    PARITY_SCOPE_DUAL_2TX,
    PARITY_SCOPE_SELECTED_ROUTE,
)
DEFAULT_LIVE_OSAKA_ANVIL_MODE: Final[str] = "auto"
DEFAULT_LIVE_OSAKA_DOCKER_IMAGE: Final[str] = DEFAULT_DOCKER_IMAGE
DEFAULT_LIVE_OSAKA_BASE_FEES_GWEI: Final[str] = DEFAULT_BASE_FEES_GWEI_STR
DEFAULT_LIVE_OSAKA_TIMEOUT_S: Final[int] = 300
MIN_LIVE_OSAKA_TIMEOUT_S: Final[int] = 1
MAX_LIVE_OSAKA_TIMEOUT_S: Final[int] = 600
_WEI_PER_ETH: Final[int] = 10**18

CL_PROBE_CALLS_PER_BLOCK: Final[int] = 4
WSTETH_POOLS_CALLS_PER_BLOCK: Final[int] = 4
TOTAL_CALLS_PER_BLOCK: Final[int] = CL_PROBE_CALLS_PER_BLOCK + WSTETH_POOLS_CALLS_PER_BLOCK
MIN_SWEEP_MAX_REQUESTS: Final[int] = TOTAL_CALLS_PER_BLOCK

CROSSOVER_SWEEP_SCHEMA: Final[str] = "oasis.reth-dual-deep-2tx-crossover-sweep.v1"
MIN_SURGE_SWEEP_COUNT: Final[int] = 2
MAX_SURGE_SWEEP_COUNT: Final[int] = 16
CROSSOVER_SWEEP_DISCLAIMER: Final[str] = (
    "Read-only single-capture / single-fork multi-surge 1-tx vs 2-tx dual-deep rETH burn "
    "crossover sweep. Reuses ONE same-block Multicall3 snapshot (8 free RPC calls, USD 0) or "
    "sealed offline snapshots (0 RPC) across all surge sizes and at most ONE unmodified-bytecode "
    "Osaka Anvil fork under selected_route parity. Pure integer accounting; grants ZERO signing, "
    "broadcast, capital, deployment, promotion, or release authority."
)

_SWEEP_AUTHORITY_FLAG_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_ZERO_HASH32: Final[str] = "0x" + "0" * 64
_SWEEP_OFFLINE_TO_DRILL_STRATEGY: Final[dict[str, str]] = {
    STRATEGY_EKUBO_DIRECT_ONLY: DRILL_STRATEGY_EKUBO_1TX,
    STRATEGY_WSTETH_TWO_HOP_ONLY: DRILL_STRATEGY_WSTETH_1TX,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: DRILL_STRATEGY_DUAL_2TX,
}
_SWEEP_SELECTED_PLAN_TIE_RANK: Final[dict[str, int]] = {
    STRATEGY_EKUBO_DIRECT_ONLY: 3,
    STRATEGY_WSTETH_TWO_HOP_ONLY: 2,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: 1,
}
_SWEEP_SINGLE_TX_PLANS: Final[frozenset[str]] = frozenset(
    {STRATEGY_EKUBO_DIRECT_ONLY, STRATEGY_WSTETH_TWO_HOP_ONLY}
)
_SWEEP_VALID_EVM_PLANS: Final[frozenset[str]] = frozenset(
    {
        STRATEGY_EKUBO_DIRECT_ONLY,
        STRATEGY_WSTETH_TWO_HOP_ONLY,
        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
        WINNER_NONE_PROFITABLE,
    }
)
_SWEEP_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "shadow_only",
        "unsigned_only",
        "raw_signed_tx_present",
        "broadcast_attempted",
        "rpc_cost_usd_micros",
        *_SWEEP_AUTHORITY_FLAG_KEYS,
        "block_binding",
        "provenance",
        "parameters",
        "per_surge_results",
        "crossover_summary",
        "safety_invariants",
        "report_sha256",
    }
)
_SWEEP_BLOCK_BINDING_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "block_number",
        "block_hash",
        "same_block_verified",
        "block_timestamp",
        "reference_timestamp",
        "effective_base_fee_wei",
        "exchange_rate_wad",
    }
)
_SWEEP_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "sweep_capture_mode",
        "capture_requests_used",
        "head_query_requests_used",
        "total_rpc_requests_used",
        "capture_rpc_url_redacted",
        "cl_probe_report_sha256",
        "cl_probe_file_sha256",
        "wsteth_pools_report_sha256",
        "wsteth_pools_file_sha256",
        "osaka_whale_drill_report_sha256",
        "osaka_whale_drill_file_sha256",
        "osaka_drill_invocations",
        "source_osaka_drill_report_sha256",
        "source_osaka_drill_file_sha256",
        "compute_backend",
        "rust_kernel_used",
    }
)
_SWEEP_PARAMETERS_KEYS: Final[frozenset[str]] = frozenset(
    {
        "surge_sweep_eth_wei",
        "surge_count",
        "base_fee_wei",
        "bribe_share_bps",
        "slippage_bps",
        "split_grid_steps",
        "min_net_profit_wei",
        "min_dual_leg_reth_wei",
        "ekubo_per_crossed_tick_gas",
        "wsteth_per_crossed_tick_gas",
        "include_pbs_bundle_spec",
        "concentrate_bribe_on_final_tx",
        "max_anvil_parity_drift_bps",
        "parity_scope",
    }
)
_SWEEP_BRIBE_CONC_KEYS: Final[frozenset[str]] = frozenset(
    {
        "mode",
        "combined_bribe_wei",
        "tx1_bribe_wei",
        "tx2_bribe_wei",
        "tx2_max_bribe_headroom_wei",
        "fully_concentrated_on_final_tx",
        "final_tx_bribe_share_bps",
    }
)
_SWEEP_OSAKA_PARITY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "drill_surge_id",
        "evm_selected_plan",
        "winner_agreement",
        "offline_net_profit_wei",
        "evm_executed",
        "evm_gross_profit_wei",
        "evm_gas_used",
        "evm_net_profit_wei",
        "net_profit_diff_wei",
        "abs_diff_wei",
        "abs_diff_bps",
        "abs_diff_bps_of_surge",
        "abs_diff_bps_of_evm_profit",
        "gas_diff",
        "within_drift_threshold",
    }
)
_SWEEP_ROW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "surge_deposit_eth_wei",
        "surge_eth_label",
        "shadow_bundle_sha256",
        "shadow_bundle_file_sha256",
        "plan_sha256",
        "selected_plan",
        "tx_count",
        "selected_net_profit_wei",
        "dual_2tx_net_profit_wei",
        "incumbent_single_tx_route",
        "incumbent_single_tx_net_profit_wei",
        "dual_2tx_gain_vs_incumbent_wei",
        "ekubo_share_bps",
        "wsteth_share_bps",
        "ekubo_reth_wei",
        "wsteth_reth_wei",
        "total_reth_wei",
        "total_estimated_gas",
        "total_calldata_bytes",
        "bundle_calldata_sha256",
        "policy_max_bribe_wei",
        "total_bribe_wei",
        "tx1_bribe_wei",
        "tx2_bribe_wei",
        "final_tx_bribe_share_bps",
        "bribe_allocation_policy",
        "bribe_concentration_policy",
        "pbs_bundle_spec_sha256",
        "disjoint_pools_verified",
        "self_bid_collisions_admitted",
        "rust_plan_us",
        "total_compute_us",
        "osaka_parity",
    }
)
_SWEEP_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "surge_count",
        "single_tx_count",
        "dual_2tx_count",
        "none_profitable_count",
        "largest_single_tx_eth_wei",
        "smallest_dual_2tx_eth_wei",
        "crossover_detected",
        "monotonic_crossover",
        "osaka_parity_evaluated",
        "osaka_parity_status",
        "matched_osaka_surge_count",
        "winner_agreement_count",
        "all_surges_winner_agreed",
        "all_surges_within_drift_threshold",
        "max_observed_abs_diff_wei",
        "max_observed_abs_diff_bps",
        "max_observed_abs_diff_bps_of_surge",
        "max_observed_abs_diff_bps_of_evm_profit",
    }
)
_SWEEP_SAFETY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "all_bundles_verified",
        "all_same_block_verified",
        "all_disjoint_pools_verified",
        "total_self_bid_collisions_admitted",
        "all_unsigned_only",
        "any_raw_signed_tx_present",
        "any_broadcast_attempted",
        "all_safety_invariants_passed",
        *_SWEEP_AUTHORITY_FLAG_KEYS,
    }
)

MAX_RPC_RESPONSE_BYTES: Final[int] = 1 * 1024 * 1024
_HEX_QTY_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-fA-F]{1,64}$")
_MAX_PACE_SPINS: Final[int] = 64


class LiveMonitorFault(RuntimeError):
    """Fail-closed stop condition during live RPC head polling, budget check, or capture."""


class _HeadRpcSizeError(ValueError):
    """Raised when an ``eth_blockNumber`` reply exceeds the bounded byte limit."""


class _LegacyLiveOsakaDrillRunner(Protocol):
    """Legacy 9-argument injectable runner signature for Osaka Anvil 2-tx drills."""

    def __call__(
        self,
        *,
        fork_block_number: int,
        rpc_url: str,
        surges_eth_wei: tuple[int, ...],
        anvil_mode: str,
        docker_image: str,
        base_fees_gwei: str,
        timeout_s: int,
        output_json: Path,
        output_md: Path,
    ) -> Mapping[str, Any]: ...


class _ParityLiveOsakaDrillRunner(Protocol):
    """Extended injectable runner receiving shadow-bundle parity & tick-gas configuration."""

    def __call__(
        self,
        *,
        fork_block_number: int,
        rpc_url: str,
        surges_eth_wei: tuple[int, ...],
        anvil_mode: str,
        docker_image: str,
        base_fees_gwei: str,
        timeout_s: int,
        output_json: Path,
        output_md: Path,
        min_dual_leg_reth_wei: int = ...,
        split_grid_steps: int = ...,
        bribe_share_bps: int = ...,
        slippage_bps: int = ...,
        ekubo_per_crossed_tick_gas: int = ...,
        wsteth_per_crossed_tick_gas: int = ...,
    ) -> Mapping[str, Any]: ...


LiveOsakaDrillRunner = (
    _LegacyLiveOsakaDrillRunner | _ParityLiveOsakaDrillRunner | Callable[..., Mapping[str, Any]]
)


def _invoke_custom_live_osaka_drill_runner(
    runner: LiveOsakaDrillRunner,
    *,
    base_kwargs: Mapping[str, Any],
    optional_kwargs: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Invoke a custom ``LiveOsakaDrillRunner`` forwarding every parity kwarg it accepts."""
    sig = inspect.signature(runner)
    params = sig.parameters
    accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    call_kwargs: dict[str, Any] = dict(base_kwargs)
    if accepts_var_kw:
        call_kwargs.update(optional_kwargs)
    else:
        for key, value in optional_kwargs.items():
            param = params.get(key)
            if param is not None and param.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            ):
                call_kwargs[key] = value
    return runner(**call_kwargs)


def _format_wei_as_decimal_eth(wei: int) -> str:
    """Format a strictly positive wei integer as an exact canonical decimal ETH string."""
    if type(wei) is not int or wei <= 0:
        raise ValueError(f"wei must be a positive strict int, got {wei!r}")
    whole, frac = divmod(wei, _WEI_PER_ETH)
    if frac == 0:
        return str(whole)
    frac_str = f"{frac:018d}".rstrip("0")
    return f"{whole}.{frac_str}"


def resolve_live_osaka_anvil_backend(
    mode: str,
    *,
    which_fn: Callable[[str], str | None] | None = None,
) -> Literal["local", "docker"]:
    """Resolve ``auto|docker|host`` into ``run_dual_deep_2tx_osaka_drill``'s ``local|docker``."""
    if mode not in LIVE_OSAKA_ANVIL_MODES:
        raise ValueError(
            f"--live-osaka-anvil-mode must be one of {LIVE_OSAKA_ANVIL_MODES}, got {mode!r}"
        )
    resolver = shutil.which if which_fn is None else which_fn
    has_anvil = resolver("anvil") is not None
    has_docker = resolver("docker") is not None
    if mode == "host":
        if not has_anvil:
            raise RuntimeError("requested --live-osaka-anvil-mode host, but `anvil` is not on PATH")
        return "local"
    if mode == "docker":
        if not has_docker:
            raise RuntimeError(
                "requested --live-osaka-anvil-mode docker, but `docker` is not on PATH"
            )
        return "docker"
    if has_anvil:
        return "local"
    if has_docker:
        return "docker"
    raise RuntimeError(
        "requested --live-osaka-anvil-mode auto, but neither `anvil` nor `docker` is on PATH"
    )


def _default_live_osaka_drill_runner(
    *,
    fork_block_number: int,
    rpc_url: str,
    surges_eth_wei: tuple[int, ...],
    anvil_mode: str,
    docker_image: str,
    base_fees_gwei: str,
    timeout_s: int,
    output_json: Path,
    output_md: Path,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    split_grid_steps: int = DEFAULT_SPLIT_GRID_STEPS,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    slippage_bps: int = DEFAULT_SLIPPAGE_BPS,
    ekubo_per_crossed_tick_gas: int = DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    wsteth_per_crossed_tick_gas: int = DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
) -> Mapping[str, Any]:
    """Execute unmodified-bytecode Osaka Anvil 2-tx drill via ``run_dual_deep_2tx_osaka_drill``."""
    if not surges_eth_wei:
        raise ValueError("surges_eth_wei must be non-empty")
    surge_deposits_eth = ",".join(_format_wei_as_decimal_eth(wei) for wei in surges_eth_wei)
    anvil_backend = resolve_live_osaka_anvil_backend(anvil_mode)
    try:
        return run_dual_deep_2tx_osaka_drill(
            out_path=output_json,
            markdown_out_path=output_md,
            anvil_backend=anvil_backend,
            hardfork=DEFAULT_HARDFORK,
            docker_image=docker_image,
            fork_url=rpc_url,
            fork_block=fork_block_number,
            surge_deposits_eth=surge_deposits_eth,
            base_fees_gwei=base_fees_gwei,
            startup_timeout_s=timeout_s,
            min_dual_leg_reth_wei=min_dual_leg_reth_wei,
            sizing_grid_steps=split_grid_steps,
            bribe_share_bps=bribe_share_bps,
            slippage_bps=slippage_bps,
            ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
            wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
        )
    except (ContractLogicError, Web3Exception) as exc:
        raise RuntimeError(
            f"live Osaka drill web3 failure at block {fork_block_number}: {exc}"
        ) from exc


# ---------------------------------------------------------------------------
# Pure-integer CLI parsers, symlink-safe exclusive I/O & strict JSON loading
# ---------------------------------------------------------------------------


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _sleep_ms_int(wait_ms: int) -> None:
    if wait_ms <= 0:
        return
    time.sleep((wait_ms + 999) // 1_000)


def _sleep_s_int(seconds: int) -> None:
    if seconds <= 0:
        return
    time.sleep(seconds)


def _noop_sleep_ms(_: int) -> None:
    return None


def _noop_sleep_s(_: int) -> None:
    return None


def _nonneg_int_arg(text: str) -> int:
    if not text or not text.isdigit() or not text.isascii():
        raise argparse.ArgumentTypeError(f"expected non-negative base-10 integer, got {text!r}")
    return int(text, 10)


def _pos_int_arg(text: str) -> int:
    value = _nonneg_int_arg(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected positive base-10 integer, got {text!r}")
    return value


def _signed_int_arg(text: str) -> int:
    if not text or not text.isascii():
        raise argparse.ArgumentTypeError(f"expected base-10 integer, got {text!r}")
    body = text.removeprefix("-")
    if not body or not body.isdigit():
        raise argparse.ArgumentTypeError(f"expected base-10 integer, got {text!r}")
    return int(text, 10)


def _per_crossed_tick_gas_arg(text: str) -> int:
    value = _nonneg_int_arg(text)
    if value > MAX_PER_CROSSED_TICK_GAS:
        raise argparse.ArgumentTypeError(
            f"expected integer in 0..{MAX_PER_CROSSED_TICK_GAS}, got {text!r}"
        )
    return value


def _min_dual_leg_reth_wei_arg(text: str) -> int:
    value = _nonneg_int_arg(text)
    if value > MAX_MIN_DUAL_LEG_RETH_WEI:
        raise argparse.ArgumentTypeError(
            f"expected integer in 0..{MAX_MIN_DUAL_LEG_RETH_WEI}, got {text!r}"
        )
    return value


def parse_csv_nonneg_int_list(raw: str, *, name: str) -> tuple[int, ...]:
    """Parse a non-empty comma-separated list of unique non-negative base-10 integers."""
    if type(raw) is not str or not raw.strip():
        raise ValueError(f"{name} must be a non-empty comma-separated integer list")
    parsed: list[int] = []
    seen: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token or not token.isascii() or not token.isdigit():
            raise ValueError(f"{name} contains invalid non-negative integer token: {token!r}")
        val = int(token, 10)
        if val in seen:
            raise ValueError(f"{name} contains duplicate integer value: {val}")
        seen.add(val)
        parsed.append(val)
    return tuple(parsed)


def parse_surge_sweep_eth(raw: str) -> tuple[int, ...]:
    """Parse ``--surge-sweep-eth`` into 2..16 strictly positive sorted unique wei sizes."""
    values = parse_decimal_sweep(raw, decimals=18, name="--surge-sweep-eth")
    if len(values) < MIN_SURGE_SWEEP_COUNT or len(values) > MAX_SURGE_SWEEP_COUNT:
        raise ValueError(
            f"--surge-sweep-eth requires {MIN_SURGE_SWEEP_COUNT}..{MAX_SURGE_SWEEP_COUNT} "
            f"distinct sizes, got {len(values)}"
        )
    for idx, val in enumerate(values):
        if val <= 0:
            raise ValueError(f"--surge-sweep-eth[{idx}] must be > 0, got {val}")
    return values


def _sweep_contains_float(value: object) -> bool:
    if isinstance(value, float):
        return True
    if isinstance(value, Mapping):
        return any(_sweep_contains_float(k) or _sweep_contains_float(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_sweep_contains_float(item) for item in value)
    return False


def _sweep_has_unlocked_authority(value: object) -> bool:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key in _SWEEP_AUTHORITY_FLAG_KEYS and item is not False:
                return True
            if _sweep_has_unlocked_authority(item):
                return True
    elif isinstance(value, (list, tuple)):
        return any(_sweep_has_unlocked_authority(item) for item in value)
    return False


def _is_nonneg_int(value: object) -> bool:
    return type(value) is int and value >= 0


def _is_pos_int(value: object) -> bool:
    return type(value) is int and value > 0


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _is_opt_sha256(value: object) -> bool:
    return value is None or _is_sha256(value)


def _is_nonzero_hash32(value: object) -> bool:
    return type(value) is str and _HASH32_RE.fullmatch(value) is not None and value != _ZERO_HASH32


def _select_evm_winner_plan_for_sweep(
    strategies: Mapping[str, Mapping[str, Any]],
    *,
    effective_base_fee_wei: int,
) -> tuple[str, dict[str, tuple[bool, int, int, int]]]:
    """Compute exact EVM winner across all 3 Osaka drill strategies at ``base_fee``."""
    metrics_by_plan: dict[str, tuple[bool, int, int, int]] = {}
    profitable_plans: list[str] = []
    for offline_plan, drill_key in _SWEEP_OFFLINE_TO_DRILL_STRATEGY.items():
        rec = strategies[drill_key]
        is_dual = drill_key == DRILL_STRATEGY_DUAL_2TX
        executed = bool(rec["executed_on_fork"] is True and rec["passed"] is True)
        if executed:
            gross = int(rec["total_gross_profit_wei"], 10)
            gas_used = int(rec["combined_gas_used"]) if is_dual else int(rec["gas_used"])
            net = gross - gas_used * effective_base_fee_wei
        else:
            gross, gas_used, net = 0, 0, 0
        metrics_by_plan[offline_plan] = (executed, gross, gas_used, net)
        if executed and net > 0:
            profitable_plans.append(offline_plan)
    if profitable_plans:
        evm_winner = max(
            profitable_plans,
            key=lambda name: (metrics_by_plan[name][3], _SWEEP_SELECTED_PLAN_TIE_RANK[name]),
        )
    else:
        evm_winner = WINNER_NONE_PROFITABLE
    return evm_winner, metrics_by_plan


def _evaluate_sweep_surge_osaka_parity(
    *,
    surge_wei: int,
    effective_base_fee_wei: int,
    offline_selected_plan: str,
    offline_net_profit_wei: int,
    offline_estimated_gas: int,
    drill_surge_rec: Mapping[str, Any],
    max_anvil_parity_drift_bps: int,
) -> dict[str, Any]:
    """Evaluate exact integer ``selected_route`` Osaka Anvil parity for one surge row."""
    evm_selected_plan, metrics_by_plan = _select_evm_winner_plan_for_sweep(
        drill_surge_rec["strategies"],
        effective_base_fee_wei=effective_base_fee_wei,
    )
    winner_agreement = bool(offline_selected_plan == evm_selected_plan)
    if offline_selected_plan in metrics_by_plan:
        evm_exec, evm_gross, evm_gas, evm_net = metrics_by_plan[offline_selected_plan]
    else:
        evm_exec, evm_gross, evm_gas, evm_net = False, 0, 0, 0

    net_diff = offline_net_profit_wei - evm_net
    abs_diff = abs(net_diff)
    abs_bps_surge = compute_parity_drift_bps(abs_diff, surge_wei)
    abs_bps_evm: int | None = compute_parity_drift_bps(abs_diff, evm_net) if evm_net > 0 else None
    abs_diff_bps = abs_bps_evm if abs_bps_evm is not None else abs_bps_surge
    if evm_net > 0 and abs_bps_evm is not None:
        within_threshold = bool(
            abs_bps_surge <= max_anvil_parity_drift_bps
            and abs_bps_evm <= max_anvil_parity_drift_bps
        )
    else:
        within_threshold = bool(abs_diff == 0 and abs_bps_surge <= max_anvil_parity_drift_bps)

    return {
        "drill_surge_id": str(drill_surge_rec["surge_id"]),
        "evm_selected_plan": evm_selected_plan,
        "winner_agreement": winner_agreement,
        "offline_net_profit_wei": offline_net_profit_wei,
        "evm_executed": evm_exec,
        "evm_gross_profit_wei": evm_gross,
        "evm_gas_used": evm_gas,
        "evm_net_profit_wei": evm_net,
        "net_profit_diff_wei": net_diff,
        "abs_diff_wei": abs_diff,
        "abs_diff_bps": abs_diff_bps,
        "abs_diff_bps_of_surge": abs_bps_surge,
        "abs_diff_bps_of_evm_profit": abs_bps_evm,
        "gas_diff": offline_estimated_gas - evm_gas,
        "within_drift_threshold": within_threshold,
    }


def _compute_sweep_crossover_summary(
    rows: Sequence[Mapping[str, Any]],
    *,
    osaka_parity_evaluated: bool,
) -> dict[str, Any]:
    """Deterministically compute crossover boundary & parity summary from per-surge rows."""
    single_sizes: list[int] = []
    dual_sizes: list[int] = []
    none_count = 0
    for row in rows:
        plan = str(row["selected_plan"])
        surge_wei = int(row["surge_deposit_eth_wei"])
        if plan in _SWEEP_SINGLE_TX_PLANS:
            single_sizes.append(surge_wei)
        elif plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
            dual_sizes.append(surge_wei)
        elif plan == WINNER_NONE_PROFITABLE:
            none_count += 1

    largest_single: int | None = max(single_sizes) if single_sizes else None
    smallest_dual: int | None = min(dual_sizes) if dual_sizes else None
    crossover_detected = largest_single is not None and smallest_dual is not None
    monotonic_crossover = (
        (largest_single < smallest_dual)
        if (largest_single is not None and smallest_dual is not None)
        else True
    )

    if not osaka_parity_evaluated:
        return {
            "surge_count": len(rows),
            "single_tx_count": len(single_sizes),
            "dual_2tx_count": len(dual_sizes),
            "none_profitable_count": none_count,
            "largest_single_tx_eth_wei": largest_single,
            "smallest_dual_2tx_eth_wei": smallest_dual,
            "crossover_detected": crossover_detected,
            "monotonic_crossover": monotonic_crossover,
            "osaka_parity_evaluated": False,
            "osaka_parity_status": PARITY_STATUS_NOT_EVALUATED,
            "matched_osaka_surge_count": 0,
            "winner_agreement_count": None,
            "all_surges_winner_agreed": None,
            "all_surges_within_drift_threshold": None,
            "max_observed_abs_diff_wei": None,
            "max_observed_abs_diff_bps": None,
            "max_observed_abs_diff_bps_of_surge": None,
            "max_observed_abs_diff_bps_of_evm_profit": None,
        }

    parities = [row["osaka_parity"] for row in rows]
    winner_agreed_count = sum(1 for p in parities if p["winner_agreement"] is True)
    all_winner_agreed = winner_agreed_count == len(rows)
    all_within_drift = all(p["within_drift_threshold"] is True for p in parities)
    parity_status = (
        PARITY_STATUS_VERIFIED
        if (all_winner_agreed and all_within_drift)
        else PARITY_STATUS_EXCEEDED
    )
    max_abs_wei = max(int(p["abs_diff_wei"]) for p in parities)
    max_abs_bps = max(int(p["abs_diff_bps"]) for p in parities)
    max_abs_bps_surge = max(int(p["abs_diff_bps_of_surge"]) for p in parities)
    evm_bps_vals = [
        int(p["abs_diff_bps_of_evm_profit"])
        for p in parities
        if p["abs_diff_bps_of_evm_profit"] is not None
    ]
    max_abs_bps_evm: int | None = max(evm_bps_vals) if evm_bps_vals else None

    return {
        "surge_count": len(rows),
        "single_tx_count": len(single_sizes),
        "dual_2tx_count": len(dual_sizes),
        "none_profitable_count": none_count,
        "largest_single_tx_eth_wei": largest_single,
        "smallest_dual_2tx_eth_wei": smallest_dual,
        "crossover_detected": crossover_detected,
        "monotonic_crossover": monotonic_crossover,
        "osaka_parity_evaluated": True,
        "osaka_parity_status": parity_status,
        "matched_osaka_surge_count": len(rows),
        "winner_agreement_count": winner_agreed_count,
        "all_surges_winner_agreed": all_winner_agreed,
        "all_surges_within_drift_threshold": all_within_drift,
        "max_observed_abs_diff_wei": max_abs_wei,
        "max_observed_abs_diff_bps": max_abs_bps,
        "max_observed_abs_diff_bps_of_surge": max_abs_bps_surge,
        "max_observed_abs_diff_bps_of_evm_profit": max_abs_bps_evm,
    }


def build_dual_deep_2tx_crossover_sweep_report(
    *,
    surges_eth_wei: Sequence[int],
    bundles_by_surge: Sequence[Mapping[str, Any]],
    bundle_file_sha256s: Sequence[str | None] | None = None,
    osaka_drill: Mapping[str, Any] | None = None,
    osaka_drill_file_sha256: str | None = None,
    max_anvil_parity_drift_bps: int = DEFAULT_MAX_ANVIL_PARITY_DRIFT_BPS,
    cl_probe_file_sha256: str | None = None,
    wsteth_pools_file_sha256: str | None = None,
    osaka_whale_drill_file_sha256: str | None = None,
    sweep_capture_mode: str = CAPTURE_MODE_OFFLINE,
    capture_requests_used: int = 0,
    head_query_requests_used: int = 0,
    capture_rpc_url_redacted: str | None = None,
    include_pbs_bundle_spec: bool = False,
    concentrate_bribe_on_final_tx: bool = False,
) -> dict[str, Any]:
    """Assemble and seal a single-capture / single-fork multi-surge crossover sweep report."""
    surges = list(surges_eth_wei)
    if len(surges) < MIN_SURGE_SWEEP_COUNT or len(surges) > MAX_SURGE_SWEEP_COUNT:
        raise ValueError(
            f"surges_eth_wei requires {MIN_SURGE_SWEEP_COUNT}..{MAX_SURGE_SWEEP_COUNT} entries, "
            f"got {len(surges)}"
        )
    for idx, val in enumerate(surges):
        if not _is_pos_int(val):
            raise ValueError(f"surges_eth_wei[{idx}] must be a positive strict int")
        if idx > 0 and val <= surges[idx - 1]:
            raise ValueError("surges_eth_wei must be strictly ascending and distinct")
    if len(bundles_by_surge) != len(surges):
        raise ValueError(
            f"bundles_by_surge length ({len(bundles_by_surge)}) != surges_eth_wei ({len(surges)})"
        )
    if bundle_file_sha256s is not None and len(bundle_file_sha256s) != len(surges):
        raise ValueError("bundle_file_sha256s length must match surges_eth_wei")
    if type(max_anvil_parity_drift_bps) is not int or not (
        0 <= max_anvil_parity_drift_bps <= MAX_ALLOWED_PARITY_DRIFT_BPS
    ):
        raise ValueError(f"max_anvil_parity_drift_bps must be in 0..{MAX_ALLOWED_PARITY_DRIFT_BPS}")
    if sweep_capture_mode not in VALID_CAPTURE_MODES:
        raise ValueError(f"sweep_capture_mode must be one of {sorted(VALID_CAPTURE_MODES)}")
    if not _is_nonneg_int(capture_requests_used) or not _is_nonneg_int(head_query_requests_used):
        raise ValueError("capture_requests_used and head_query_requests_used must be non-neg ints")
    if sweep_capture_mode == CAPTURE_MODE_OFFLINE and (
        capture_requests_used != 0 or head_query_requests_used != 0
    ):
        raise ValueError("offline crossover sweep must have 0 RPC requests used")
    if type(include_pbs_bundle_spec) is not bool:
        raise TypeError("include_pbs_bundle_spec must be a strict bool")
    if type(concentrate_bribe_on_final_tx) is not bool:
        raise TypeError("concentrate_bribe_on_final_tx must be a strict bool")

    file_shas: list[str | None] = (
        [None] * len(surges) if bundle_file_sha256s is None else list(bundle_file_sha256s)
    )
    for fsha in (
        cl_probe_file_sha256,
        wsteth_pools_file_sha256,
        osaka_whale_drill_file_sha256,
        osaka_drill_file_sha256,
        *file_shas,
    ):
        if not _is_opt_sha256(fsha):
            raise ValueError(f"invalid optional SHA-256 hex digest: {fsha!r}")

    for idx, (surge_wei, bundle) in enumerate(zip(surges, bundles_by_surge, strict=True)):
        if not verify_dual_deep_2tx_shadow_bundle_report(bundle):
            raise ValueError(f"bundles_by_surge[{idx}] failed shadow bundle verification")
        if int(bundle["parameters"]["surge_deposit_eth_wei"]) != surge_wei:
            raise ValueError(
                f"bundles_by_surge[{idx}] surge mismatch: "
                f"{bundle['parameters']['surge_deposit_eth_wei']} != {surge_wei}"
            )

    ref_bundle = bundles_by_surge[0]
    ref_blk = ref_bundle["block_binding"]
    ref_prov = ref_bundle["provenance"]
    ref_params = ref_bundle["parameters"]
    block_number = int(ref_blk["block_number"])
    block_hash = str(ref_blk["block_hash"])
    effective_base_fee_wei = int(ref_blk["effective_base_fee_wei"])
    exchange_rate_wad = int(ref_blk["exchange_rate_wad"])
    ref_min_dual_leg = int(ref_params.get("min_dual_leg_reth_wei", 0))
    ref_ek_tick_gas = int(ref_params.get("ekubo_per_crossed_tick_gas", 0))
    ref_ws_tick_gas = int(ref_params.get("wsteth_per_crossed_tick_gas", 0))

    for idx, bundle in enumerate(bundles_by_surge[1:], start=1):
        blk = bundle["block_binding"]
        prov = bundle["provenance"]
        params = bundle["parameters"]
        if (
            blk["chain_id"] != ref_blk["chain_id"]
            or blk["block_number"] != block_number
            or blk["block_hash"] != block_hash
            or blk["block_timestamp"] != ref_blk["block_timestamp"]
            or blk["reference_timestamp"] != ref_blk["reference_timestamp"]
            or blk["effective_base_fee_wei"] != effective_base_fee_wei
            or blk["exchange_rate_wad"] != exchange_rate_wad
            or prov["cl_probe_report_sha256"] != ref_prov["cl_probe_report_sha256"]
            or prov["wsteth_pools_report_sha256"] != ref_prov["wsteth_pools_report_sha256"]
            or prov["osaka_whale_drill_report_sha256"]
            != ref_prov["osaka_whale_drill_report_sha256"]
            or prov["compute_backend"] != ref_prov["compute_backend"]
            or prov["rust_kernel_used"] != ref_prov["rust_kernel_used"]
            or params["bribe_share_bps"] != ref_params["bribe_share_bps"]
            or params["slippage_bps"] != ref_params["slippage_bps"]
            or params["split_grid_steps"] != ref_params["split_grid_steps"]
            or params["min_net_profit_wei"] != ref_params["min_net_profit_wei"]
            or int(params.get("min_dual_leg_reth_wei", 0)) != ref_min_dual_leg
            or int(params.get("ekubo_per_crossed_tick_gas", 0)) != ref_ek_tick_gas
            or int(params.get("wsteth_per_crossed_tick_gas", 0)) != ref_ws_tick_gas
        ):
            raise ValueError(
                f"bundles_by_surge[{idx}] diverged from pinned single-capture block or parameters"
            )

    drill_surges_by_wei: dict[int, Mapping[str, Any]] = {}
    drill_report_sha: str | None = None
    if osaka_drill is not None:
        if not verify_osaka_drill_for_parity_scope(
            osaka_drill, parity_scope=PARITY_SCOPE_SELECTED_ROUTE
        ):
            raise ValueError("osaka_drill failed selected_route fail-closed verification")
        drill_prov = osaka_drill["fork_provenance"]
        if int(drill_prov["fork_block_number"]) != block_number:
            raise ValueError(
                f"osaka_drill fork_block_number ({drill_prov['fork_block_number']}) != "
                f"pinned sweep block ({block_number})"
            )
        if str(drill_prov["fork_block_hash"]) != block_hash:
            raise ValueError(
                f"osaka_drill fork_block_hash ({drill_prov['fork_block_hash']}) != "
                f"pinned sweep block_hash ({block_hash})"
            )
        for rec in osaka_drill["per_surge_results"]:
            rec_wei = int(rec["synthetic_surge_deposit_eth_wei"], 10)
            if rec_wei in drill_surges_by_wei:
                raise ValueError(f"duplicate surge {rec_wei} wei in osaka_drill")
            drill_surges_by_wei[rec_wei] = rec
        missing = [s for s in surges if s not in drill_surges_by_wei]
        if missing:
            raise ValueError(f"osaka_drill missing required sweep surges: {missing}")
        drill_report_sha = str(osaka_drill["report_sha256"])

    per_surge_rows: list[dict[str, Any]] = []
    for surge_wei, bundle, bundle_fsha in zip(surges, bundles_by_surge, file_shas, strict=True):
        plan = bundle["plan"]
        sb = bundle["shadow_bundle"]
        ledger = bundle["anti_self_bid_ledger"]
        tel = bundle["telemetry"]
        txs = sb["transactions"]
        selected_plan = str(plan["selected_plan"])
        tx_count = int(sb["tx_count"])
        total_bribe = int(sb["total_bribe_wei"])

        if selected_plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
            if include_pbs_bundle_spec != ("pbs_bundle_spec" in sb):
                raise ValueError(
                    f"surge {surge_wei} pbs_bundle_spec presence disagrees with "
                    f"include_pbs_bundle_spec={include_pbs_bundle_spec}"
                )
            if concentrate_bribe_on_final_tx != ("bribe_concentration_policy" in sb):
                raise ValueError(
                    f"surge {surge_wei} bribe_concentration_policy presence disagrees with "
                    f"concentrate_bribe_on_final_tx={concentrate_bribe_on_final_tx}"
                )

        if tx_count == 2:
            tx1_bribe = int(txs[0]["bribe_wei"])
            tx2_bribe = int(txs[1]["bribe_wei"])
            final_share_bps = (tx2_bribe * BPS_SCALE) // total_bribe if total_bribe > 0 else 0
        elif tx_count == 1:
            tx1_bribe = int(txs[0]["bribe_wei"])
            tx2_bribe = 0
            final_share_bps = BPS_SCALE if total_bribe > 0 else 0
        else:
            tx1_bribe = 0
            tx2_bribe = 0
            final_share_bps = 0

        conc_raw = sb.get("bribe_concentration_policy")
        conc_copy: dict[str, Any] | None = dict(conc_raw) if isinstance(conc_raw, Mapping) else None
        pbs_raw = sb.get("pbs_bundle_spec")
        pbs_sha: str | None = str(pbs_raw["spec_sha256"]) if isinstance(pbs_raw, Mapping) else None

        osaka_parity: dict[str, Any] | None = None
        if osaka_drill is not None:
            osaka_parity = _evaluate_sweep_surge_osaka_parity(
                surge_wei=surge_wei,
                effective_base_fee_wei=effective_base_fee_wei,
                offline_selected_plan=selected_plan,
                offline_net_profit_wei=int(plan["selected_net_profit_wei"]),
                offline_estimated_gas=int(sb["total_estimated_gas"]),
                drill_surge_rec=drill_surges_by_wei[surge_wei],
                max_anvil_parity_drift_bps=max_anvil_parity_drift_bps,
            )

        per_surge_rows.append(
            {
                "surge_deposit_eth_wei": surge_wei,
                "surge_eth_label": _format_wei_as_decimal_eth(surge_wei),
                "shadow_bundle_sha256": str(bundle["report_sha256"]),
                "shadow_bundle_file_sha256": bundle_fsha,
                "plan_sha256": str(plan["plan_sha256"]),
                "selected_plan": selected_plan,
                "tx_count": tx_count,
                "selected_net_profit_wei": int(plan["selected_net_profit_wei"]),
                "dual_2tx_net_profit_wei": int(plan["dual_2tx_net_profit_wei"]),
                "incumbent_single_tx_route": str(plan["incumbent_single_tx_route"]),
                "incumbent_single_tx_net_profit_wei": int(
                    plan["incumbent_single_tx_net_profit_wei"]
                ),
                "dual_2tx_gain_vs_incumbent_wei": int(plan["dual_2tx_gain_vs_incumbent_wei"]),
                "ekubo_share_bps": int(plan["ekubo_share_bps"]),
                "wsteth_share_bps": int(plan["wsteth_share_bps"]),
                "ekubo_reth_wei": int(plan["ekubo_reth_wei"]),
                "wsteth_reth_wei": int(plan["wsteth_reth_wei"]),
                "total_reth_wei": int(plan["total_reth_wei"]),
                "total_estimated_gas": int(sb["total_estimated_gas"]),
                "total_calldata_bytes": int(sb["total_calldata_bytes"]),
                "bundle_calldata_sha256": (
                    None
                    if sb["bundle_calldata_sha256"] is None
                    else str(sb["bundle_calldata_sha256"])
                ),
                "policy_max_bribe_wei": int(sb["policy_max_bribe_wei"]),
                "total_bribe_wei": total_bribe,
                "tx1_bribe_wei": tx1_bribe,
                "tx2_bribe_wei": tx2_bribe,
                "final_tx_bribe_share_bps": final_share_bps,
                "bribe_allocation_policy": str(sb["bribe_allocation_policy"]),
                "bribe_concentration_policy": conc_copy,
                "pbs_bundle_spec_sha256": pbs_sha,
                "disjoint_pools_verified": bool(ledger["disjoint_pools_verified"]),
                "self_bid_collisions_admitted": int(ledger["self_bid_collisions_admitted"]),
                "rust_plan_us": int(tel["rust_plan_us"]),
                "total_compute_us": int(tel["total_compute_us"]),
                "osaka_parity": osaka_parity,
            }
        )

    crossover_summary = _compute_sweep_crossover_summary(
        per_surge_rows, osaka_parity_evaluated=(osaka_drill is not None)
    )
    locked_flags = dict.fromkeys(_SWEEP_AUTHORITY_FLAG_KEYS, False)
    body: dict[str, Any] = {
        "schema": CROSSOVER_SWEEP_SCHEMA,
        "disclaimer": CROSSOVER_SWEEP_DISCLAIMER,
        "shadow_only": True,
        "unsigned_only": True,
        "raw_signed_tx_present": False,
        "broadcast_attempted": False,
        "rpc_cost_usd_micros": 0,
        **locked_flags,
        "block_binding": {
            "chain_id": MAINNET_CHAIN_ID,
            "block_number": block_number,
            "block_hash": block_hash,
            "same_block_verified": True,
            "block_timestamp": (
                None if ref_blk["block_timestamp"] is None else int(ref_blk["block_timestamp"])
            ),
            "reference_timestamp": int(ref_blk["reference_timestamp"]),
            "effective_base_fee_wei": effective_base_fee_wei,
            "exchange_rate_wad": exchange_rate_wad,
        },
        "provenance": {
            "sweep_capture_mode": sweep_capture_mode,
            "capture_requests_used": capture_requests_used,
            "head_query_requests_used": head_query_requests_used,
            "total_rpc_requests_used": capture_requests_used + head_query_requests_used,
            "capture_rpc_url_redacted": capture_rpc_url_redacted,
            "cl_probe_report_sha256": str(ref_prov["cl_probe_report_sha256"]),
            "cl_probe_file_sha256": cl_probe_file_sha256,
            "wsteth_pools_report_sha256": str(ref_prov["wsteth_pools_report_sha256"]),
            "wsteth_pools_file_sha256": wsteth_pools_file_sha256,
            "osaka_whale_drill_report_sha256": ref_prov["osaka_whale_drill_report_sha256"],
            "osaka_whale_drill_file_sha256": osaka_whale_drill_file_sha256,
            "osaka_drill_invocations": 1 if osaka_drill is not None else 0,
            "source_osaka_drill_report_sha256": drill_report_sha,
            "source_osaka_drill_file_sha256": (
                osaka_drill_file_sha256 if osaka_drill is not None else None
            ),
            "compute_backend": str(ref_prov["compute_backend"]),
            "rust_kernel_used": bool(ref_prov["rust_kernel_used"]),
        },
        "parameters": {
            "surge_sweep_eth_wei": surges,
            "surge_count": len(surges),
            "base_fee_wei": effective_base_fee_wei,
            "bribe_share_bps": int(ref_params["bribe_share_bps"]),
            "slippage_bps": int(ref_params["slippage_bps"]),
            "split_grid_steps": int(ref_params["split_grid_steps"]),
            "min_net_profit_wei": int(ref_params["min_net_profit_wei"]),
            "min_dual_leg_reth_wei": ref_min_dual_leg,
            "ekubo_per_crossed_tick_gas": ref_ek_tick_gas,
            "wsteth_per_crossed_tick_gas": ref_ws_tick_gas,
            "include_pbs_bundle_spec": include_pbs_bundle_spec,
            "concentrate_bribe_on_final_tx": concentrate_bribe_on_final_tx,
            "max_anvil_parity_drift_bps": max_anvil_parity_drift_bps,
            "parity_scope": PARITY_SCOPE_SELECTED_ROUTE,
        },
        "per_surge_results": per_surge_rows,
        "crossover_summary": crossover_summary,
        "safety_invariants": {
            "all_bundles_verified": True,
            "all_same_block_verified": True,
            "all_disjoint_pools_verified": True,
            "total_self_bid_collisions_admitted": 0,
            "all_unsigned_only": True,
            "any_raw_signed_tx_present": False,
            "any_broadcast_attempted": False,
            "all_safety_invariants_passed": True,
            **locked_flags,
        },
    }
    if _sweep_contains_float(body) or _sweep_has_unlocked_authority(body):
        raise RuntimeError("internal invariant violated: float or unlocked authority in sweep")

    report: dict[str, Any] = {**body, "report_sha256": sha256_hex(canonical_json(body))}
    if not verify_dual_deep_2tx_crossover_sweep_report(report):
        raise RuntimeError("internal self-verification failed for crossover sweep report")
    return report


def _verify_sweep_row(
    row: object,
    *,
    expected_surge_wei: int,
    include_pbs_bundle_spec: bool,
    concentrate_bribe_on_final_tx: bool,
    osaka_parity_evaluated: bool,
    max_anvil_parity_drift_bps: int,
) -> bool:
    if not isinstance(row, Mapping) or set(row.keys()) != _SWEEP_ROW_KEYS:
        return False
    if (
        row["surge_deposit_eth_wei"] != expected_surge_wei
        or type(row["surge_deposit_eth_wei"]) is not int
        or row["surge_eth_label"] != _format_wei_as_decimal_eth(expected_surge_wei)
        or not _is_sha256(row["shadow_bundle_sha256"])
        or not _is_opt_sha256(row["shadow_bundle_file_sha256"])
        or not _is_sha256(row["plan_sha256"])
        or type(row["selected_plan"]) is not str
        or not row["selected_plan"]
        or not _is_nonneg_int(row["tx_count"])
        or type(row["selected_net_profit_wei"]) is not int
        or type(row["dual_2tx_net_profit_wei"]) is not int
        or type(row["incumbent_single_tx_route"]) is not str
        or not row["incumbent_single_tx_route"]
        or type(row["incumbent_single_tx_net_profit_wei"]) is not int
        or type(row["dual_2tx_gain_vs_incumbent_wei"]) is not int
        or not _is_nonneg_int(row["ekubo_share_bps"])
        or row["ekubo_share_bps"] > BPS_SCALE
        or not _is_nonneg_int(row["wsteth_share_bps"])
        or row["wsteth_share_bps"] > BPS_SCALE
        or not _is_nonneg_int(row["ekubo_reth_wei"])
        or not _is_nonneg_int(row["wsteth_reth_wei"])
        or not _is_nonneg_int(row["total_reth_wei"])
        or row["ekubo_reth_wei"] + row["wsteth_reth_wei"] != row["total_reth_wei"]
        or not _is_nonneg_int(row["total_estimated_gas"])
        or not _is_nonneg_int(row["total_calldata_bytes"])
        or not _is_opt_sha256(row["bundle_calldata_sha256"])
        or not _is_nonneg_int(row["policy_max_bribe_wei"])
        or not _is_nonneg_int(row["total_bribe_wei"])
        or not _is_nonneg_int(row["tx1_bribe_wei"])
        or not _is_nonneg_int(row["tx2_bribe_wei"])
        or not _is_nonneg_int(row["final_tx_bribe_share_bps"])
        or row["final_tx_bribe_share_bps"] > BPS_SCALE
        or not _is_opt_sha256(row["pbs_bundle_spec_sha256"])
        or row["disjoint_pools_verified"] is not True
        or type(row["self_bid_collisions_admitted"]) is not int
        or row["self_bid_collisions_admitted"] != 0
        or not _is_nonneg_int(row["rust_plan_us"])
        or not _is_nonneg_int(row["total_compute_us"])
    ):
        return False

    plan = row["selected_plan"]
    tx_count = row["tx_count"]
    total_bribe = row["total_bribe_wei"]
    tx1_b = row["tx1_bribe_wei"]
    tx2_b = row["tx2_bribe_wei"]
    conc = row["bribe_concentration_policy"]

    if plan == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
        if (
            tx_count != 2
            or row["total_calldata_bytes"] != DUAL_2TX_TOTAL_CALLDATA_BYTES
            or row["bundle_calldata_sha256"] is None
            or total_bribe != row["policy_max_bribe_wei"]
            or tx1_b + tx2_b != total_bribe
            or row["bribe_allocation_policy"]
            not in (BRIBE_POLICY_TX2_FULL, BRIBE_POLICY_TX2_SOLVENT_SPLIT)
            or (row["bribe_allocation_policy"] == BRIBE_POLICY_TX2_FULL and tx1_b != 0)
        ):
            return False
        exp_final_bps = (tx2_b * BPS_SCALE) // total_bribe if total_bribe > 0 else 0
        if row["final_tx_bribe_share_bps"] != exp_final_bps:
            return False
        if (row["pbs_bundle_spec_sha256"] is not None) != include_pbs_bundle_spec:
            return False
        if concentrate_bribe_on_final_tx:
            if not isinstance(conc, Mapping) or set(conc.keys()) != _SWEEP_BRIBE_CONC_KEYS:
                return False
            if (
                conc["mode"] != BRIBE_CONCENTRATION_MODE_FINAL_TX
                or not _is_nonneg_int(conc["combined_bribe_wei"])
                or not _is_nonneg_int(conc["tx1_bribe_wei"])
                or not _is_nonneg_int(conc["tx2_bribe_wei"])
                or not _is_nonneg_int(conc["tx2_max_bribe_headroom_wei"])
                or type(conc["fully_concentrated_on_final_tx"]) is not bool
                or not _is_nonneg_int(conc["final_tx_bribe_share_bps"])
            ):
                return False
            exp_tx2 = min(total_bribe, int(conc["tx2_max_bribe_headroom_wei"]))
            exp_tx1 = total_bribe - exp_tx2
            exp_full = exp_tx1 == 0 and exp_tx2 > 0
            if (
                conc["combined_bribe_wei"] != total_bribe
                or conc["tx2_bribe_wei"] != exp_tx2
                or conc["tx1_bribe_wei"] != exp_tx1
                or conc["tx1_bribe_wei"] != tx1_b
                or conc["tx2_bribe_wei"] != tx2_b
                or conc["fully_concentrated_on_final_tx"] is not exp_full
                or conc["final_tx_bribe_share_bps"] != exp_final_bps
            ):
                return False
        elif conc is not None:
            return False
    elif plan in _SWEEP_SINGLE_TX_PLANS:
        exp_cd_bytes = (
            ATOMIC_EKUBO_PACKED_CALLDATA_BYTES
            if plan == STRATEGY_EKUBO_DIRECT_ONLY
            else ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
        )
        exp_final_bps = BPS_SCALE if total_bribe > 0 else 0
        if (
            tx_count != 1
            or row["total_calldata_bytes"] != exp_cd_bytes
            or row["bundle_calldata_sha256"] is None
            or total_bribe != row["policy_max_bribe_wei"]
            or tx1_b != total_bribe
            or tx2_b != 0
            or row["final_tx_bribe_share_bps"] != exp_final_bps
            or row["bribe_allocation_policy"] != BRIBE_POLICY_SINGLE_TX
            or conc is not None
            or row["pbs_bundle_spec_sha256"] is not None
        ):
            return False
    else:
        if (
            tx_count != 0
            or row["total_calldata_bytes"] != 0
            or row["bundle_calldata_sha256"] is not None
            or total_bribe != 0
            or tx1_b != 0
            or tx2_b != 0
            or row["final_tx_bribe_share_bps"] != 0
            or row["bribe_allocation_policy"] != BRIBE_POLICY_NONE
            or conc is not None
            or row["pbs_bundle_spec_sha256"] is not None
        ):
            return False

    parity = row["osaka_parity"]
    if not osaka_parity_evaluated:
        return parity is None
    if not isinstance(parity, Mapping) or set(parity.keys()) != _SWEEP_OSAKA_PARITY_KEYS:
        return False
    if (
        type(parity["drill_surge_id"]) is not str
        or not parity["drill_surge_id"]
        or parity["evm_selected_plan"] not in _SWEEP_VALID_EVM_PLANS
        or type(parity["winner_agreement"]) is not bool
        or type(parity["offline_net_profit_wei"]) is not int
        or parity["offline_net_profit_wei"] != row["selected_net_profit_wei"]
        or type(parity["evm_executed"]) is not bool
        or type(parity["evm_gross_profit_wei"]) is not int
        or not _is_nonneg_int(parity["evm_gas_used"])
        or type(parity["evm_net_profit_wei"]) is not int
        or type(parity["net_profit_diff_wei"]) is not int
        or not _is_nonneg_int(parity["abs_diff_wei"])
        or not _is_nonneg_int(parity["abs_diff_bps"])
        or not _is_nonneg_int(parity["abs_diff_bps_of_surge"])
        or (
            parity["abs_diff_bps_of_evm_profit"] is not None
            and not _is_nonneg_int(parity["abs_diff_bps_of_evm_profit"])
        )
        or type(parity["gas_diff"]) is not int
        or type(parity["within_drift_threshold"]) is not bool
    ):
        return False

    exp_agree = plan == parity["evm_selected_plan"]
    exp_net_diff = parity["offline_net_profit_wei"] - parity["evm_net_profit_wei"]
    exp_abs_diff = abs(exp_net_diff)
    exp_bps_surge = compute_parity_drift_bps(exp_abs_diff, expected_surge_wei)
    evm_net = parity["evm_net_profit_wei"]
    exp_bps_evm = compute_parity_drift_bps(exp_abs_diff, evm_net) if evm_net > 0 else None
    exp_bps = exp_bps_evm if exp_bps_evm is not None else exp_bps_surge
    if evm_net > 0 and exp_bps_evm is not None:
        exp_within = (
            exp_bps_surge <= max_anvil_parity_drift_bps
            and exp_bps_evm <= max_anvil_parity_drift_bps
        )
    else:
        exp_within = exp_abs_diff == 0 and exp_bps_surge <= max_anvil_parity_drift_bps
    return bool(
        parity["winner_agreement"] is exp_agree
        and parity["net_profit_diff_wei"] == exp_net_diff
        and parity["abs_diff_wei"] == exp_abs_diff
        and parity["abs_diff_bps_of_surge"] == exp_bps_surge
        and parity["abs_diff_bps_of_evm_profit"] == exp_bps_evm
        and parity["abs_diff_bps"] == exp_bps
        and parity["gas_diff"] == row["total_estimated_gas"] - parity["evm_gas_used"]
        and parity["within_drift_threshold"] is exp_within
    )


def verify_dual_deep_2tx_crossover_sweep_report(payload: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-dual-deep-2tx-crossover-sweep.v1`` reports."""
    if not isinstance(payload, Mapping) or _sweep_contains_float(payload):
        return False
    if _sweep_has_unlocked_authority(payload):
        return False
    if set(payload.keys()) != _SWEEP_REPORT_KEYS:
        return False
    if (
        payload["schema"] != CROSSOVER_SWEEP_SCHEMA
        or type(payload["disclaimer"]) is not str
        or not payload["disclaimer"]
        or payload["shadow_only"] is not True
        or payload["unsigned_only"] is not True
        or payload["raw_signed_tx_present"] is not False
        or payload["broadcast_attempted"] is not False
        or type(payload["rpc_cost_usd_micros"]) is not int
        or payload["rpc_cost_usd_micros"] != 0
        or any(payload[flag] is not False for flag in _SWEEP_AUTHORITY_FLAG_KEYS)
    ):
        return False

    digest = payload["report_sha256"]
    if not _is_sha256(digest):
        return False
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != digest:
        return False

    blk = payload["block_binding"]
    if not isinstance(blk, Mapping) or set(blk.keys()) != _SWEEP_BLOCK_BINDING_KEYS:
        return False
    if (
        blk["chain_id"] != MAINNET_CHAIN_ID
        or type(blk["chain_id"]) is not int
        or not _is_pos_int(blk["block_number"])
        or not _is_nonzero_hash32(blk["block_hash"])
        or blk["same_block_verified"] is not True
        or (blk["block_timestamp"] is not None and not _is_pos_int(blk["block_timestamp"]))
        or not _is_pos_int(blk["reference_timestamp"])
        or not _is_nonneg_int(blk["effective_base_fee_wei"])
        or not _is_pos_int(blk["exchange_rate_wad"])
    ):
        return False

    prov = payload["provenance"]
    if not isinstance(prov, Mapping) or set(prov.keys()) != _SWEEP_PROVENANCE_KEYS:
        return False
    if (
        prov["sweep_capture_mode"] not in VALID_CAPTURE_MODES
        or not _is_nonneg_int(prov["capture_requests_used"])
        or not _is_nonneg_int(prov["head_query_requests_used"])
        or not _is_nonneg_int(prov["total_rpc_requests_used"])
        or prov["total_rpc_requests_used"]
        != prov["capture_requests_used"] + prov["head_query_requests_used"]
        or (
            prov["sweep_capture_mode"] == CAPTURE_MODE_OFFLINE
            and prov["total_rpc_requests_used"] != 0
        )
        or (
            prov["capture_rpc_url_redacted"] is not None
            and (
                type(prov["capture_rpc_url_redacted"]) is not str
                or not prov["capture_rpc_url_redacted"]
            )
        )
        or not _is_sha256(prov["cl_probe_report_sha256"])
        or not _is_opt_sha256(prov["cl_probe_file_sha256"])
        or not _is_sha256(prov["wsteth_pools_report_sha256"])
        or not _is_opt_sha256(prov["wsteth_pools_file_sha256"])
        or not _is_opt_sha256(prov["osaka_whale_drill_report_sha256"])
        or not _is_opt_sha256(prov["osaka_whale_drill_file_sha256"])
        or type(prov["osaka_drill_invocations"]) is not int
        or prov["osaka_drill_invocations"] not in (0, 1)
        or not _is_opt_sha256(prov["source_osaka_drill_report_sha256"])
        or not _is_opt_sha256(prov["source_osaka_drill_file_sha256"])
        or (prov["osaka_drill_invocations"] == 1)
        != (prov["source_osaka_drill_report_sha256"] is not None)
        or (
            prov["osaka_drill_invocations"] == 0
            and prov["source_osaka_drill_file_sha256"] is not None
        )
        or prov["compute_backend"] not in VALID_COMPUTE_BACKENDS
        or type(prov["rust_kernel_used"]) is not bool
        or prov["rust_kernel_used"] != (prov["compute_backend"] == COMPUTE_BACKEND_RUST)
    ):
        return False

    params = payload["parameters"]
    if not isinstance(params, Mapping) or set(params.keys()) != _SWEEP_PARAMETERS_KEYS:
        return False
    surges = params["surge_sweep_eth_wei"]
    if (
        not isinstance(surges, list)
        or not (MIN_SURGE_SWEEP_COUNT <= len(surges) <= MAX_SURGE_SWEEP_COUNT)
        or any(not _is_pos_int(s) for s in surges)
        or any(surges[i] <= surges[i - 1] for i in range(1, len(surges)))
        or type(params["surge_count"]) is not int
        or params["surge_count"] != len(surges)
        or params["base_fee_wei"] != blk["effective_base_fee_wei"]
        or not _is_nonneg_int(params["bribe_share_bps"])
        or params["bribe_share_bps"] > BPS_SCALE
        or not _is_nonneg_int(params["slippage_bps"])
        or params["slippage_bps"] > MAX_SLIPPAGE_BPS
        or not _is_pos_int(params["split_grid_steps"])
        or not (MIN_SPLIT_GRID_STEPS <= params["split_grid_steps"] <= MAX_SPLIT_GRID_STEPS)
        or not _is_pos_int(params["min_net_profit_wei"])
        or not _is_nonneg_int(params["min_dual_leg_reth_wei"])
        or params["min_dual_leg_reth_wei"] > MAX_MIN_DUAL_LEG_RETH_WEI
        or not _is_nonneg_int(params["ekubo_per_crossed_tick_gas"])
        or params["ekubo_per_crossed_tick_gas"] > MAX_PER_CROSSED_TICK_GAS
        or not _is_nonneg_int(params["wsteth_per_crossed_tick_gas"])
        or params["wsteth_per_crossed_tick_gas"] > MAX_PER_CROSSED_TICK_GAS
        or type(params["include_pbs_bundle_spec"]) is not bool
        or type(params["concentrate_bribe_on_final_tx"]) is not bool
        or not _is_nonneg_int(params["max_anvil_parity_drift_bps"])
        or params["max_anvil_parity_drift_bps"] > MAX_ALLOWED_PARITY_DRIFT_BPS
        or params["parity_scope"] != PARITY_SCOPE_SELECTED_ROUTE
    ):
        return False

    rows = payload["per_surge_results"]
    if not isinstance(rows, list) or len(rows) != len(surges):
        return False
    osaka_evaluated = prov["osaka_drill_invocations"] == 1
    for surge_wei, row in zip(surges, rows, strict=True):
        if not _verify_sweep_row(
            row,
            expected_surge_wei=surge_wei,
            include_pbs_bundle_spec=params["include_pbs_bundle_spec"],
            concentrate_bribe_on_final_tx=params["concentrate_bribe_on_final_tx"],
            osaka_parity_evaluated=osaka_evaluated,
            max_anvil_parity_drift_bps=params["max_anvil_parity_drift_bps"],
        ):
            return False

    summary = payload["crossover_summary"]
    if not isinstance(summary, Mapping) or set(summary.keys()) != _SWEEP_SUMMARY_KEYS:
        return False
    if summary["osaka_parity_status"] not in VALID_PARITY_STATUSES:
        return False
    expected_summary = _compute_sweep_crossover_summary(
        rows, osaka_parity_evaluated=osaka_evaluated
    )
    if dict(summary) != expected_summary:
        return False

    safety = payload["safety_invariants"]
    if not isinstance(safety, Mapping) or set(safety.keys()) != _SWEEP_SAFETY_KEYS:
        return False
    return bool(
        safety["all_bundles_verified"] is True
        and safety["all_same_block_verified"] is True
        and safety["all_disjoint_pools_verified"] is True
        and type(safety["total_self_bid_collisions_admitted"]) is int
        and safety["total_self_bid_collisions_admitted"] == 0
        and safety["all_unsigned_only"] is True
        and safety["any_raw_signed_tx_present"] is False
        and safety["any_broadcast_attempted"] is False
        and safety["all_safety_invariants_passed"] is True
        and all(safety[flag] is False for flag in _SWEEP_AUTHORITY_FLAG_KEYS)
    )


def _fmt_sweep_scaled(value: int, decimals: int, frac_digits: int) -> str:
    sign = "-" if value < 0 else ""
    scale: int = 10**decimals
    whole, rem = divmod(abs(value), scale)
    frac_full = f"{rem:0{decimals}d}"
    return f"{sign}{whole:,}.{frac_full[:frac_digits]}"


def _fmt_sweep_eth(wei: int) -> str:
    return _fmt_sweep_scaled(wei, 18, 6)


def _fmt_sweep_gwei(wei: int) -> str:
    return _fmt_sweep_scaled(wei, 9, 4)


def _fmt_sweep_bps_pct(bps: int) -> str:
    whole, rem = divmod(bps, 100)
    return f"{whole}.{rem:02d}%"


def render_dual_deep_2tx_crossover_sweep_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic zero-float Markdown summary of a verified crossover sweep report."""
    if not verify_dual_deep_2tx_crossover_sweep_report(report):
        raise ValueError("refusing to render unverified crossover sweep report")

    blk = report["block_binding"]
    prov = report["provenance"]
    params = report["parameters"]
    summary = report["crossover_summary"]
    rows = report["per_surge_results"]

    largest_single_txt = (
        "none"
        if summary["largest_single_tx_eth_wei"] is None
        else f"{_format_wei_as_decimal_eth(summary['largest_single_tx_eth_wei'])} ETH"
    )
    smallest_dual_txt = (
        "none"
        if summary["smallest_dual_2tx_eth_wei"] is None
        else f"{_format_wei_as_decimal_eth(summary['smallest_dual_2tx_eth_wei'])} ETH"
    )

    lines: list[str] = [
        "# Single-Capture / Single-Fork Dual-Deep 2-tx Crossover Sweep Report",
        "",
        (
            "> Read-only crossover sweep (`shadow_only=true`, `unsigned_only=true`, "
            "`raw_signed_tx_present=false`, `broadcast_attempted=false`, "
            "`execution_eligible=false`, `release_permitted=false`, "
            "`promotion_evaluated=false`, `counts_toward_direct_5bps_gate=false`, "
            "`rpc_cost_usd_micros=0`)."
        ),
        "",
        "## 1. Single-Capture Provenance & Crossover Boundary",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| Report SHA-256 | `{report['report_sha256']}` |",
        f"| Pinned Block | `{blk['block_number']:,}` (`{blk['block_hash']}`) |",
        f"| Effective Base Fee | `{_fmt_sweep_gwei(blk['effective_base_fee_wei'])} gwei` |",
        f"| rETH Exchange Rate | `{_fmt_sweep_eth(blk['exchange_rate_wad'])} ETH/rETH` |",
        (
            f"| Capture Mode / RPC Calls | `{prov['sweep_capture_mode']}` "
            f"(`{prov['total_rpc_requests_used']}` total free RPCs = "
            f"`{prov['head_query_requests_used']}` head + `{prov['capture_requests_used']}` "
            f"snapshot, `USD 0`) |"
        ),
        (
            f"| Osaka Drill Invocations | `{prov['osaka_drill_invocations']}` "
            f"(`status={summary['osaka_parity_status']}`, "
            f"`all_surges_winner_agreed={summary['all_surges_winner_agreed']}`, "
            f"`all_surges_within_drift_threshold={summary['all_surges_within_drift_threshold']}`) |"
        ),
        (
            f"| Bribe Concentration / PBS Spec | "
            f"`concentrate_bribe_on_final_tx={params['concentrate_bribe_on_final_tx']}`, "
            f"`include_pbs_bundle_spec={params['include_pbs_bundle_spec']}` |"
        ),
        (
            f"| Crossover Boundary | `largest_single_tx={largest_single_txt}` -> "
            f"`smallest_dual_2tx={smallest_dual_txt}` "
            f"(`crossover_detected={summary['crossover_detected']}`, "
            f"`monotonic={summary['monotonic_crossover']}`) |"
        ),
        "",
        "## 2. Per-Surge Results",
        "",
    ]

    if summary["osaka_parity_evaluated"]:
        lines.extend(
            [
                (
                    "| Surge (ETH) | Selected Plan | Tx / Bytes | Selected Net (ETH) | "
                    "Dual Gain (ETH) | Final-Tx Bribe Share | EVM Winner | Winner Agreed | "
                    "Abs Diff (ETH / bps) | Within Drift |"
                ),
                "| ---: | --- | --- | ---: | ---: | ---: | --- | --- | ---: | --- |",
            ]
        )
        for row in rows:
            p = row["osaka_parity"]
            lines.append(
                f"| `{row['surge_eth_label']}` | `{row['selected_plan']}` | "
                f"`{row['tx_count']} tx / {row['total_calldata_bytes']} B` | "
                f"`{_fmt_sweep_eth(row['selected_net_profit_wei'])}` | "
                f"`{_fmt_sweep_eth(row['dual_2tx_gain_vs_incumbent_wei'])}` | "
                f"`{_fmt_sweep_bps_pct(row['final_tx_bribe_share_bps'])}` | "
                f"`{p['evm_selected_plan']}` | `{p['winner_agreement']}` | "
                f"`{_fmt_sweep_eth(p['abs_diff_wei'])}` (`{p['abs_diff_bps']} bps`) | "
                f"`{p['within_drift_threshold']}` |"
            )
    else:
        lines.extend(
            [
                (
                    "| Surge (ETH) | Selected Plan | Tx / Bytes | Selected Net (ETH) | "
                    "Dual Gain (ETH) | Bribe Policy | Final-Tx Bribe Share | Compute (us) |"
                ),
                "| ---: | --- | --- | ---: | ---: | --- | ---: | ---: |",
            ]
        )
        lines.extend(
            f"| `{row['surge_eth_label']}` | `{row['selected_plan']}` | "
            f"`{row['tx_count']} tx / {row['total_calldata_bytes']} B` | "
            f"`{_fmt_sweep_eth(row['selected_net_profit_wei'])}` | "
            f"`{_fmt_sweep_eth(row['dual_2tx_gain_vs_incumbent_wei'])}` | "
            f"`{row['bribe_allocation_policy']}` | "
            f"`{_fmt_sweep_bps_pct(row['final_tx_bribe_share_bps'])}` | "
            f"`{row['total_compute_us']}` |"
            for row in rows
        )

    lines.append("")
    return "\n".join(lines) + "\n"


def _is_macos_system_alias(part: Path) -> bool:
    return (
        sys.platform == "darwin"
        and part.parent == Path("/")
        and part.name in {"var", "tmp"}
        and part.resolve() == Path("/private").joinpath(part.name)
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


def _preflight_directory(dir_path: Path, label: str) -> None:
    _reject_symlink_ancestors(dir_path, label)
    if dir_path.is_symlink():
        raise ValueError(f"refusing symlink directory ({label}): {dir_path}")
    if dir_path.exists() and not dir_path.is_dir():
        raise ValueError(f"{label} exists and is not a directory: {dir_path}")


def _write_exclusive_bytes(out_path: Path, encoded: bytes, *, label: str, suffix: str) -> None:
    """Atomically write bytes via O_CREAT|O_EXCL staging + fsync + atomic os.link."""
    parent = _preflight_exclusive_output(out_path, label)
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_ancestors(parent, f"{label} parent")
    if not parent.is_dir():
        raise ValueError(f"{label} parent is not a directory: {parent}")

    stage_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    tmp_path = parent.joinpath(f".tmp-shadow-monitor-{secrets.token_hex(8)}{suffix}")
    fd = os.open(tmp_path, stage_flags, 0o644)
    try:
        try:
            view = memoryview(encoded)
            written = 0
            while written < len(encoded):
                written += os.write(fd, view[written:])
            os.fchmod(fd, 0o644)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.link(tmp_path, out_path)
    finally:
        if tmp_path.exists() or tmp_path.is_symlink():
            tmp_path.unlink()


def write_exclusive_canonical_json(out_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write canonical JSON (0644) to a new path; refuse symlinks and overwrites."""
    encoded = canonical_json(payload) + b"\n"
    _write_exclusive_bytes(out_path, encoded, label="--output-json", suffix=".json")


def write_exclusive_markdown(out_path: Path, content: str) -> None:
    """Atomically write UTF-8 Markdown (0644) to a new path; refuse symlinks and overwrites."""
    encoded = content.encode("utf-8")
    _write_exclusive_bytes(out_path, encoded, label="--output-md", suffix=".md")


def _load_strict_regular_json(path: Path, label: str) -> tuple[Mapping[str, Any], str]:
    _reject_symlink_ancestors(path, label)
    if path.is_symlink():
        raise ValueError(f"refusing symlink input ({label}): {path}")
    if not path.is_file():
        raise FileNotFoundError(f"input file does not exist or is not regular ({label}): {path}")
    raw = path.read_bytes()
    doc = strict_json_loads(raw)
    if not isinstance(doc, Mapping):
        raise ValueError(f"{label} root must be a JSON object: {path}")
    return doc, sha256_hex(raw)


# ---------------------------------------------------------------------------
# Original-ledger RpcBudget preflight, reservation & single-shot head query
# ---------------------------------------------------------------------------


def _prepare_ledger(*, ledger_path: Path, policy: BudgetPolicy) -> int:
    """Prepare or validate original SQLite RpcBudget ledger; return remaining quota."""
    _reject_symlink_ancestors(ledger_path, "--ledger-path")
    if ledger_path.is_symlink():
        raise ValueError(f"refusing symlink ledger: {ledger_path}")
    if ledger_path.exists():
        if not ledger_path.is_file():
            raise ValueError(f"ledger path is not a regular file: {ledger_path}")
        with RpcBudget(ledger_path, (policy,), require_existing=True) as budget:
            used = budget.counts()[SOURCE_ALIAS]
    else:
        parent = ledger_path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_ancestors(parent, "ledger parent")
        with RpcBudget(ledger_path, (policy,)) as budget:
            used = budget.counts()[SOURCE_ALIAS]
    return policy.max_requests - used


def _remaining_on_ledger(*, ledger_path: Path, policy: BudgetPolicy) -> int:
    with RpcBudget(ledger_path, (policy,), read_only=True) as budget:
        return policy.max_requests - budget.counts()[SOURCE_ALIAS]


def _reserve_slots_on_ledger(
    *,
    ledger_path: Path,
    policy: BudgetPolicy,
    count: int,
    clock: Callable[[], int],
    sleep_ms: Callable[[int], None],
) -> None:
    """Reserve ``count`` requests BEFORE I/O on the original SQLite ledger (never refunded)."""
    for _ in range(count):
        spins = 0
        while True:
            try:
                with RpcBudget(ledger_path, (policy,), require_existing=True) as budget:
                    wait = budget.reserve_now(SOURCE_ALIAS, clock=clock)
            except ValueError as exc:
                raise LiveMonitorFault(f"budget refused: {exc}") from exc
            if not wait:
                break
            spins += 1
            if spins > _MAX_PACE_SPINS:
                raise LiveMonitorFault("budget pacing clock failed to advance")
            sleep_ms(wait)


def fetch_latest_block_number_budgeted(
    *,
    rpc_url: str,
    ledger_path: Path,
    policy: BudgetPolicy,
    timeout_s: int = DEFAULT_HTTP_TIMEOUT_S,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] = _wall_ms,
    sleep_ms: Callable[[int], None] = _sleep_ms_int,
) -> int:
    """Reserve 1 slot BEFORE I/O on ``ledger_path`` and run single-shot ``eth_blockNumber``."""
    safe_url = validate_rpc_url(rpc_url)
    redacted = redact_rpc_url(safe_url)
    if type(timeout_s) is not int or not (MIN_HTTP_TIMEOUT_S <= timeout_s <= MAX_HTTP_TIMEOUT_S):
        raise ValueError(
            f"http_timeout_s must be an integer in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}"
        )

    _reserve_slots_on_ledger(
        ledger_path=ledger_path,
        policy=policy,
        count=1,
        clock=clock,
        sleep_ms=sleep_ms,
    )

    req_body = canonical_json(
        {"id": 1, "jsonrpc": "2.0", "method": "eth_blockNumber", "params": []}
    )
    if http_post is not None:
        try:
            status_code, raw_resp = http_post(safe_url, req_body)
        except LiveMonitorFault:
            raise
        except (httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
            raise LiveMonitorFault(
                f"eth_blockNumber transport failed for {redacted}: {type(exc).__name__}"
            ) from exc
    else:
        transport = httpx.HTTPTransport(retries=0)
        with httpx.Client(
            timeout=httpx.Timeout(timeout_s),
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            post_fn = bounded_post(client, MAX_RPC_RESPONSE_BYTES, _HeadRpcSizeError)
            try:
                status_code, raw_resp = post_fn(safe_url, req_body)
            except _HeadRpcSizeError as exc:
                raise LiveMonitorFault(f"eth_blockNumber size cap exceeded: {exc}") from exc
            except httpx.HTTPError as exc:
                raise LiveMonitorFault(
                    f"eth_blockNumber request failed for {redacted}: {type(exc).__name__}"
                ) from exc

    if status_code == 429:
        raise LiveMonitorFault(
            f"eth_blockNumber rate-limited (HTTP 429) from {redacted}; stopping without retry"
        )
    if status_code != 200:
        raise LiveMonitorFault(f"eth_blockNumber returned HTTP {status_code} from {redacted}")
    if len(raw_resp) > MAX_RPC_RESPONSE_BYTES:
        raise LiveMonitorFault(f"eth_blockNumber response exceeds byte cap from {redacted}")

    try:
        parsed = strict_json_loads(raw_resp)
    except StrictJsonError as exc:
        raise LiveMonitorFault(
            f"eth_blockNumber returned invalid JSON from {redacted}: {exc}"
        ) from exc

    if not isinstance(parsed, Mapping):
        raise LiveMonitorFault(f"eth_blockNumber response must be a JSON object from {redacted}")
    if parsed.get("jsonrpc") != "2.0" or parsed.get("id") != 1:
        raise LiveMonitorFault(f"eth_blockNumber jsonrpc/id mismatch from {redacted}")
    if "error" in parsed:
        raise LiveMonitorFault(f"eth_blockNumber returned JSON-RPC error from {redacted}")

    result = parsed.get("result")
    if type(result) is not str or _HEX_QTY_RE.fullmatch(result) is None:
        raise LiveMonitorFault(f"eth_blockNumber result must be hex quantity from {redacted}")
    block_num = int(result, 16)
    if block_num < 1:
        raise LiveMonitorFault(
            f"eth_blockNumber returned non-positive block {block_num} from {redacted}"
        )
    return block_num


# ---------------------------------------------------------------------------
# CLI argument parser & composable execution orchestrator
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Multi-block live 2-tx dual-deep rETH shadow rolling-window drift monitor & "
            "sampled Osaka Anvil EVM parity verifier (oasis.reth-dual-deep-2tx-shadow-monitor.v1)."
        ),
        allow_abbrev=False,
    )
    # Composable input sources
    parser.add_argument(
        "--existing-shadow-bundle-json",
        type=Path,
        action="append",
        default=[],
        help=(
            "Path to a retained sealed oasis.reth-dual-deep-2tx-shadow-bundle.v1 JSON "
            "(repeatable; 0 RPC)."
        ),
    )
    parser.add_argument(
        "--live-sample-offsets",
        type=str,
        default=None,
        help=(
            "Optional comma-separated non-negative block offsets behind head (e.g. '40,20,2'); "
            "queries eth_blockNumber once and captures 8-call free Multicall3 per offset."
        ),
    )
    parser.add_argument(
        "--live-block",
        type=str,
        default=None,
        help=(
            "Sweep mode (--surge-sweep-eth) only: single-block live 8-call Multicall3 capture "
            "('latest' or positive block number, USD 0; avoids extra eth_blockNumber query)."
        ),
    )
    parser.add_argument(
        "--cl-probe-json",
        type=Path,
        default=None,
        help=(
            "Sweep mode (--surge-sweep-eth) offline 0-RPC input: sealed "
            "oasis.reth-cl-tick-bitmaps.v1 JSON."
        ),
    )
    parser.add_argument(
        "--wsteth-pools-json",
        type=Path,
        default=None,
        help=(
            "Sweep mode (--surge-sweep-eth) offline 0-RPC input: sealed "
            "oasis.reth-wsteth-pools-snapshot.v1 JSON."
        ),
    )
    parser.add_argument(
        "--live-poll-blocks",
        type=_pos_int_arg,
        default=None,
        help=(
            "Optional number of distinct sequential live blocks to capture by polling "
            "eth_blockNumber with strict --max-polls bound and zero retries."
        ),
    )
    parser.add_argument(
        "--poll-interval-s",
        type=_nonneg_int_arg,
        default=DEFAULT_POLL_INTERVAL_S,
        help=(
            f"Integer sleep seconds between sequential head polls when --live-poll-blocks is set "
            f"(0..{MAX_POLL_INTERVAL_S}, default: {DEFAULT_POLL_INTERVAL_S})."
        ),
    )
    parser.add_argument(
        "--max-polls",
        type=_pos_int_arg,
        default=None,
        help=(
            "Optional strict ceiling on eth_blockNumber polls for --live-poll-blocks "
            f"(default: min({MAX_POLLS_CAP}, max(4*N, N+4)), max: {MAX_POLLS_CAP})."
        ),
    )
    parser.add_argument(
        "--existing-osaka-drill-json",
        type=Path,
        action="append",
        default=[],
        help=(
            "Optional retained sealed oasis.reth-dual-deep-2tx-osaka-drill.v1 JSON for "
            "sampled offline-vs-EVM parity cross-checking (repeatable; 0 RPC)."
        ),
    )
    parser.add_argument(
        "--osaka-whale-drill-json",
        type=Path,
        default=None,
        help=(
            "Sealed oasis.reth-whale-exit-osaka-drill.v1 JSON supplying calibrated Osaka gas "
            "constants (required when live capture is enabled)."
        ),
    )
    # Automated live head-block unmodified-bytecode Osaka Anvil parity verification
    parser.add_argument(
        "--live-osaka-verify-latest",
        action="store_true",
        default=False,
        help=(
            "Live mode only: automatically run an unmodified-bytecode Osaka Anvil 2-tx drill on "
            "the highest live-captured block number matching --surge-eth and cross-check parity."
        ),
    )
    parser.add_argument(
        "--live-osaka-anvil-mode",
        choices=LIVE_OSAKA_ANVIL_MODES,
        default=DEFAULT_LIVE_OSAKA_ANVIL_MODE,
        help=(
            "Osaka Anvil execution backend for --live-osaka-verify-latest "
            f"(default: {DEFAULT_LIVE_OSAKA_ANVIL_MODE})."
        ),
    )
    parser.add_argument(
        "--live-osaka-docker-image",
        type=str,
        default=DEFAULT_LIVE_OSAKA_DOCKER_IMAGE,
        help=(
            "Pinned Foundry/Osaka Docker image for --live-osaka-verify-latest "
            f"(default: {DEFAULT_LIVE_OSAKA_DOCKER_IMAGE})."
        ),
    )
    parser.add_argument(
        "--live-osaka-base-fees-gwei",
        type=str,
        default=DEFAULT_LIVE_OSAKA_BASE_FEES_GWEI,
        help=(
            "Comma-separated positive decimal base fees in Gwei for --live-osaka-verify-latest "
            f"(default: {DEFAULT_LIVE_OSAKA_BASE_FEES_GWEI})."
        ),
    )
    parser.add_argument(
        "--live-osaka-timeout-s",
        type=_pos_int_arg,
        default=DEFAULT_LIVE_OSAKA_TIMEOUT_S,
        help=(
            "Positive integer Anvil startup timeout in seconds for --live-osaka-verify-latest "
            f"({MIN_LIVE_OSAKA_TIMEOUT_S}..{MAX_LIVE_OSAKA_TIMEOUT_S}, "
            f"default: {DEFAULT_LIVE_OSAKA_TIMEOUT_S})."
        ),
    )
    # Strategy & parity parameters (pure integer)
    parser.add_argument(
        "--surge-eth",
        type=str,
        default=None,
        help=(
            "Positive decimal ETH collateral surge size parsed strictly to wei "
            f"(default in single-surge mode: {DEFAULT_SURGE_ETH_STR}; mutually exclusive with "
            "--surge-sweep-eth)."
        ),
    )
    parser.add_argument(
        "--surge-sweep-eth",
        type=str,
        default=None,
        help=(
            "Single-capture / single-fork multi-surge crossover sweep: comma-separated positive "
            f"decimal ETH sizes ({MIN_SURGE_SWEEP_COUNT}..{MAX_SURGE_SWEEP_COUNT} distinct sorted "
            "sizes, e.g. '16,20,24,28,56'; mutually exclusive with --surge-eth). Produces sealed "
            f"{CROSSOVER_SWEEP_SCHEMA} reusing ONE snapshot and at most ONE Osaka Anvil fork."
        ),
    )
    parser.add_argument(
        "--max-anvil-parity-drift-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_MAX_ANVIL_PARITY_DRIFT_BPS,
        help=(
            "Maximum allowed offline-vs-Osaka-EVM drift in bps "
            f"(0..{MAX_ALLOWED_PARITY_DRIFT_BPS}, default: {DEFAULT_MAX_ANVIL_PARITY_DRIFT_BPS})."
        ),
    )
    parser.add_argument(
        "--parity-scope",
        choices=PARITY_SCOPE_CHOICES,
        default=DEFAULT_PARITY_SCOPE,
        help=(
            "Osaka Anvil parity evaluation scope: 'dual_2tx' (default, Wave 54-57 bit-exact "
            "dual-2tx check) or 'selected_route' (evaluates winner agreement plus offline-vs-EVM "
            "parity on the selected 1-tx or 2-tx route)."
        ),
    )
    parser.add_argument(
        "--verify-python-parity",
        action="store_true",
        default=False,
        help=(
            "Cross-verify Rust vs Python parity on live captured blocks (default: False so live "
            "runs measure true hot-path compute latency without Python parity overhead)."
        ),
    )
    parser.add_argument(
        "--allow-python-fallback",
        action="store_true",
        default=False,
        help="Explicitly allow pure-Python fallback when no compiled Rust library is provided.",
    )
    # Live RPC, evidence & budget parameters
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=None,
        help="Live mode: directory storing per-block Multicall3 snapshots & sealed bundles.",
    )
    parser.add_argument(
        "--rpc-url",
        type=str,
        default=DEFAULT_RPC_URL,
        help=f"Live mode: plain HTTPS Mainnet JSON-RPC URL (default: {DEFAULT_RPC_URL}).",
    )
    parser.add_argument(
        "--ledger-path",
        type=Path,
        default=None,
        help="Live mode: original SQLite RpcBudget ledger path (reserved before I/O).",
    )
    parser.add_argument(
        "--max-requests",
        type=_pos_int_arg,
        default=DEFAULT_MONITOR_MAX_REQUESTS,
        help=(
            f"Live mode: cumulative RpcBudget cap ({MIN_MONITOR_MAX_REQUESTS}..{MAX_MAX_REQUESTS}, "
            f"default: {DEFAULT_MONITOR_MAX_REQUESTS})."
        ),
    )
    parser.add_argument(
        "--min-interval-ms",
        type=_nonneg_int_arg,
        default=DEFAULT_MIN_INTERVAL_MS,
        help=(
            f"Live mode: minimum integer ms between RPC calls "
            f"(0..{MAX_MIN_INTERVAL_MS}, default: {DEFAULT_MIN_INTERVAL_MS})."
        ),
    )
    parser.add_argument(
        "--http-timeout-s",
        type=_pos_int_arg,
        default=DEFAULT_HTTP_TIMEOUT_S,
        help=(
            f"Live mode: HTTP timeout in seconds ({MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}, "
            f"default: {DEFAULT_HTTP_TIMEOUT_S})."
        ),
    )
    parser.add_argument(
        "--words-per-pool",
        type=_pos_int_arg,
        default=DEFAULT_WORDS_PER_POOL,
        help=(
            f"Live mode: tickBitmap words per pool ({MIN_WORDS_PER_POOL}..{MAX_WORDS_PER_POOL}, "
            f"default: {DEFAULT_WORDS_PER_POOL})."
        ),
    )
    parser.add_argument(
        "--max-ticks-per-pool",
        type=_pos_int_arg,
        default=DEFAULT_MAX_TICKS_PER_POOL,
        help=(
            f"Live mode: max initialized ticks per pool "
            f"({MIN_MAX_TICKS_PER_POOL}..{MAX_MAX_TICKS_PER_POOL}, "
            f"default: {DEFAULT_MAX_TICKS_PER_POOL})."
        ),
    )
    parser.add_argument(
        "--ekubo-steps",
        type=_pos_int_arg,
        default=DEFAULT_EKUBO_STEPS,
        help=(
            f"Live mode: contiguous Ekubo tick steps ({MIN_EKUBO_STEPS}..{MAX_EKUBO_STEPS}, "
            f"default: {DEFAULT_EKUBO_STEPS})."
        ),
    )
    # Bundle parameters forwarded to build_dual_deep_2tx_shadow_bundle in live mode
    parser.add_argument(
        "--executor-address",
        type=str,
        default=None,
        help=(
            "Optional non-zero 20-byte executor target address "
            f"(default shadow placeholder: {DEFAULT_SHADOW_EXECUTOR_ADDRESS})."
        ),
    )
    parser.add_argument(
        "--deadline-offset-s",
        type=_pos_int_arg,
        default=DEFAULT_DEADLINE_OFFSET_S,
        help=(
            f"Deadline offset seconds ({MIN_DEADLINE_OFFSET_S}..{MAX_DEADLINE_OFFSET_S}, "
            f"default: {DEFAULT_DEADLINE_OFFSET_S})."
        ),
    )
    parser.add_argument(
        "--slippage-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_SLIPPAGE_BPS,
        help=(
            f"Slippage tolerance bps ({MIN_SLIPPAGE_BPS}..{MAX_SLIPPAGE_BPS}, "
            f"default: {DEFAULT_SLIPPAGE_BPS})."
        ),
    )
    parser.add_argument(
        "--bribe-share-bps",
        type=_nonneg_int_arg,
        default=DEFAULT_BRIBE_SHARE_BPS,
        help=f"Maximum policy bribe share in bps (default: {DEFAULT_BRIBE_SHARE_BPS}).",
    )
    parser.add_argument(
        "--split-grid-steps",
        type=_pos_int_arg,
        default=DEFAULT_SPLIT_GRID_STEPS,
        help=(
            f"Split grid steps ({MIN_SPLIT_GRID_STEPS}..{MAX_SPLIT_GRID_STEPS}, "
            f"default: {DEFAULT_SPLIT_GRID_STEPS})."
        ),
    )
    parser.add_argument(
        "--min-net-profit-wei",
        type=_pos_int_arg,
        default=DEFAULT_MIN_NET_PROFIT_WEI,
        help=f"Minimum net profit floor in wei (default: {DEFAULT_MIN_NET_PROFIT_WEI}).",
    )
    parser.add_argument(
        "--min-dual-leg-reth-wei",
        type=_min_dual_leg_reth_wei_arg,
        default=DEFAULT_MIN_DUAL_LEG_RETH_WEI,
        help=(
            "Optional minimum per-leg rETH floor in wei for live dual_deep_sequential_2tx "
            f"shadow bundles (0..{MAX_MIN_DUAL_LEG_RETH_WEI}, "
            f"default: {DEFAULT_MIN_DUAL_LEG_RETH_WEI}, "
            f"recommended Osaka: {RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI})."
        ),
    )
    parser.add_argument(
        "--ekubo-per-crossed-tick-gas",
        type=_per_crossed_tick_gas_arg,
        default=DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
        help=(
            "Optional dynamic gas added per crossed Ekubo tick for live shadow bundles "
            f"(0..{MAX_PER_CROSSED_TICK_GAS}, default: {DEFAULT_EKUBO_PER_CROSSED_TICK_GAS})."
        ),
    )
    parser.add_argument(
        "--wsteth-per-crossed-tick-gas",
        type=_per_crossed_tick_gas_arg,
        default=DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
        help=(
            "Optional dynamic gas added per crossed wstETH two-hop tick for live shadow bundles "
            f"(0..{MAX_PER_CROSSED_TICK_GAS}, default: {DEFAULT_WSTETH_PER_CROSSED_TICK_GAS})."
        ),
    )
    parser.add_argument(
        "--single-tx-best-net-profit-wei",
        type=_signed_int_arg,
        default=None,
        help="Optional external single-tx incumbent net profit in wei.",
    )
    parser.add_argument(
        "--single-tx-incumbent-route",
        type=str,
        default=EXTERNAL_SINGLE_TX_INCUMBENT,
        help=f"External single-tx incumbent route name (default: {EXTERNAL_SINGLE_TX_INCUMBENT}).",
    )
    parser.add_argument(
        "--include-pbs-bundle-spec",
        action="store_true",
        default=False,
        help=(
            "Opt-in: attach verified unsigned non-splitting 2-tx sequential PBS bundle spec "
            "(BuilderNet v1.3+ / Titan / Beaverbuild) inside live dual_deep_sequential_2tx "
            "shadow bundles (default: False for Wave 53-60 bit-exact backward compatibility)."
        ),
    )
    parser.add_argument(
        "--concentrate-bribe-on-final-tx",
        action="store_true",
        default=False,
        help=(
            "Opt-in: shift as much of combined_bribe_wei as safely possible onto final tx2 "
            "(wstETH two-hop, capped at tx2 pre-bribe net profit headroom) for Titan refundIndex "
            "& Beaverbuild refundTxHashes alignment (default: False for Wave 53-61 bit-exact "
            "backward compatibility)."
        ),
    )
    # Outputs (symlink-safe exclusive atomic writes)
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help=(
            "New output path for sealed canonical JSON report (required in single-surge mode; "
            "optional alternative to --sweep-output-json in --surge-sweep-eth mode; refuses "
            "overwrite & symlinks)."
        ),
    )
    parser.add_argument(
        "--sweep-output-json",
        type=Path,
        default=None,
        help=(
            "Sweep mode (--surge-sweep-eth) output path for sealed "
            f"{CROSSOVER_SWEEP_SCHEMA} JSON (alternative to --output-json; refuses overwrite "
            "& symlinks)."
        ),
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional new output path for deterministic zero-float Markdown summary.",
    )
    return parser


def _capture_and_build_live_bundle(
    *,
    block_number: int,
    args: argparse.Namespace,
    ledger_path: Path,
    evidence_dir: Path,
    policy: BudgetPolicy,
    surge_deposit_eth_wei: int,
    osaka_whale_drill_doc: Mapping[str, Any],
    osaka_whale_drill_file_sha: str,
    bridge: RustDualDeep2TxBridge | None,
    http_post: HttpPost | None,
    clock: Callable[[], int],
    sleep_ms: Callable[[int], None],
    perf_counter_ns: Callable[[], int],
) -> tuple[dict[str, Any], str]:
    """Reserve budget, capture 8-call same-block snapshots, build & persist sealed shadow bundle."""
    remaining = _remaining_on_ledger(ledger_path=ledger_path, policy=policy)
    if remaining < TOTAL_CALLS_PER_BLOCK:
        raise LiveMonitorFault(
            f"remaining ledger quota ({remaining}) below required ({TOTAL_CALLS_PER_BLOCK}) "
            f"before capturing block {block_number}"
        )

    block_ev_dir = evidence_dir.joinpath(f"block_{block_number}")
    bundle_out_path = evidence_dir.joinpath(f"shadow_bundle_block_{block_number}.json")
    _reject_symlink_ancestors(block_ev_dir, f"block {block_number} evidence dir")
    if block_ev_dir.exists() or block_ev_dir.is_symlink():
        raise FileExistsError(f"refusing to reuse existing block evidence dir: {block_ev_dir}")
    _preflight_exclusive_output(bundle_out_path, f"block {block_number} shadow bundle output")

    # Reserve the 4 cl_probe calls on the original monitor ledger BEFORE any I/O.
    # The remaining 4 wsteth_pools calls are reserved directly on ledger_path inside
    # probe_wsteth_pools_snapshot before their I/O, keeping total ledger usage exact (8/block).
    _reserve_slots_on_ledger(
        ledger_path=ledger_path,
        policy=policy,
        count=CL_PROBE_CALLS_PER_BLOCK,
        clock=clock,
        sleep_ms=sleep_ms,
    )

    try:
        (
            cl_probe_doc,
            cl_probe_file_sha,
            wsteth_pools_doc,
            wsteth_pools_file_sha,
            capture_requests_used,
            capture_rpc_url_redacted,
        ) = _capture_live_same_block_snapshots(
            live_block=str(block_number),
            rpc_url=args.rpc_url,
            ledger_path=ledger_path,
            evidence_dir=block_ev_dir,
            words_per_pool=args.words_per_pool,
            max_ticks_per_pool=args.max_ticks_per_pool,
            ekubo_steps=args.ekubo_steps,
            max_requests=args.max_requests,
            min_interval_ms=args.min_interval_ms,
            http_timeout_s=args.http_timeout_s,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
            perf_counter_ns=perf_counter_ns,
        )
    except LiveCaptureFault as exc:
        raise LiveMonitorFault(f"block {block_number} capture failed: {exc}") from exc

    bundle = build_dual_deep_2tx_shadow_bundle(
        cl_probe=cl_probe_doc,
        wsteth_pools=wsteth_pools_doc,
        surge_deposit_eth_wei=surge_deposit_eth_wei,
        osaka_whale_drill=osaka_whale_drill_doc,
        bridge=bridge,
        allow_python_fallback=args.allow_python_fallback,
        executor_address=args.executor_address,
        deadline_offset_s=args.deadline_offset_s,
        slippage_bps=args.slippage_bps,
        bribe_share_bps=args.bribe_share_bps,
        single_tx_best_net_profit_wei=args.single_tx_best_net_profit_wei,
        single_tx_incumbent_route=args.single_tx_incumbent_route,
        ekubo_per_crossed_tick_gas=getattr(
            args, "ekubo_per_crossed_tick_gas", DEFAULT_EKUBO_PER_CROSSED_TICK_GAS
        ),
        wsteth_per_crossed_tick_gas=getattr(
            args, "wsteth_per_crossed_tick_gas", DEFAULT_WSTETH_PER_CROSSED_TICK_GAS
        ),
        split_grid_steps=args.split_grid_steps,
        min_net_profit_wei=args.min_net_profit_wei,
        min_dual_leg_reth_wei=getattr(args, "min_dual_leg_reth_wei", DEFAULT_MIN_DUAL_LEG_RETH_WEI),
        verify_input_sha256=True,
        verify_python_parity=args.verify_python_parity,
        cl_probe_file_sha256=cl_probe_file_sha,
        wsteth_pools_file_sha256=wsteth_pools_file_sha,
        osaka_whale_drill_file_sha256=osaka_whale_drill_file_sha,
        capture_mode=CAPTURE_MODE_LIVE_MULTICALL3,
        capture_requests_used=capture_requests_used,
        capture_rpc_url_redacted=capture_rpc_url_redacted,
        include_pbs_bundle_spec=bool(getattr(args, "include_pbs_bundle_spec", False)),
        concentrate_bribe_on_final_tx=bool(getattr(args, "concentrate_bribe_on_final_tx", False)),
        perf_counter_ns=perf_counter_ns,
    )
    if not verify_dual_deep_2tx_shadow_bundle_report(bundle):
        raise RuntimeError(f"internal verification failed for live bundle at block {block_number}")

    write_exclusive_canonical_json(bundle_out_path, bundle)
    bundle_file_sha = sha256_hex(bundle_out_path.read_bytes())
    return bundle, bundle_file_sha


def _preflight_live_osaka_outputs(
    *,
    evidence_dir: Path,
    block_number: int,
    out_resolved: Path,
    md_resolved: Path | None,
    ledger_res: Path,
    input_resolved: set[Path],
) -> tuple[Path, Path]:
    """Preflight exclusive live Osaka drill JSON & Markdown output paths inside evidence_dir."""
    live_drill_json = evidence_dir.joinpath(f"live_osaka_drill_blk{block_number}.json")
    live_drill_md = evidence_dir.joinpath(f"live_osaka_drill_blk{block_number}.md")
    _preflight_exclusive_output(live_drill_json, "live Osaka drill JSON output")
    _preflight_exclusive_output(live_drill_md, "live Osaka drill Markdown output")
    json_res = live_drill_json.resolve(strict=False)
    md_res = live_drill_md.resolve(strict=False)
    protected = {out_resolved, ledger_res, *input_resolved}
    if md_resolved is not None:
        protected.add(md_resolved)
    if json_res in protected or md_res in protected or json_res == md_res:
        raise ValueError(
            f"live Osaka drill output paths for block {block_number} collide with protected paths"
        )
    return live_drill_json, live_drill_md


def _run_and_verify_live_osaka_drill(
    *,
    latest_live_block: int,
    latest_live_bundle: Mapping[str, Any],
    seen_drill_blocks: set[int],
    surges_eth_wei: tuple[int, ...],
    rpc_url: str,
    anvil_mode: str,
    docker_image: str,
    base_fees_gwei: str,
    timeout_s: int,
    evidence_dir: Path,
    out_resolved: Path,
    md_resolved: Path | None,
    ledger_res: Path,
    input_resolved: set[Path],
    osaka_drill_runner: LiveOsakaDrillRunner | None,
    parity_scope: str = DEFAULT_PARITY_SCOPE,
    min_dual_leg_reth_wei: int = DEFAULT_MIN_DUAL_LEG_RETH_WEI,
    split_grid_steps: int = DEFAULT_SPLIT_GRID_STEPS,
    bribe_share_bps: int = DEFAULT_BRIBE_SHARE_BPS,
    slippage_bps: int = DEFAULT_SLIPPAGE_BPS,
    ekubo_per_crossed_tick_gas: int = DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
    wsteth_per_crossed_tick_gas: int = DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
) -> tuple[Mapping[str, Any], str, Path]:
    """Run, exclusively store, and fail-closed verify live Osaka Anvil drill on head block."""
    if not surges_eth_wei:
        raise ValueError("surges_eth_wei must be non-empty")
    if latest_live_block in seen_drill_blocks:
        raise ValueError(
            f"duplicate fork_block_number ({latest_live_block}): "
            "--existing-osaka-drill-json already covers the latest live-captured block"
        )

    live_drill_json_path, live_drill_md_path = _preflight_live_osaka_outputs(
        evidence_dir=evidence_dir,
        block_number=latest_live_block,
        out_resolved=out_resolved,
        md_resolved=md_resolved,
        ledger_res=ledger_res,
        input_resolved=input_resolved,
    )

    if osaka_drill_runner is None:
        live_drill_raw = _default_live_osaka_drill_runner(
            fork_block_number=latest_live_block,
            rpc_url=rpc_url,
            surges_eth_wei=surges_eth_wei,
            anvil_mode=anvil_mode,
            docker_image=docker_image,
            base_fees_gwei=base_fees_gwei,
            timeout_s=timeout_s,
            output_json=live_drill_json_path,
            output_md=live_drill_md_path,
            min_dual_leg_reth_wei=min_dual_leg_reth_wei,
            split_grid_steps=split_grid_steps,
            bribe_share_bps=bribe_share_bps,
            slippage_bps=slippage_bps,
            ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
            wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
        )
    else:
        live_drill_raw = _invoke_custom_live_osaka_drill_runner(
            osaka_drill_runner,
            base_kwargs={
                "fork_block_number": latest_live_block,
                "rpc_url": rpc_url,
                "surges_eth_wei": surges_eth_wei,
                "anvil_mode": anvil_mode,
                "docker_image": docker_image,
                "base_fees_gwei": base_fees_gwei,
                "timeout_s": timeout_s,
                "output_json": live_drill_json_path,
                "output_md": live_drill_md_path,
            },
            optional_kwargs={
                "min_dual_leg_reth_wei": min_dual_leg_reth_wei,
                "split_grid_steps": split_grid_steps,
                "bribe_share_bps": bribe_share_bps,
                "slippage_bps": slippage_bps,
                "ekubo_per_crossed_tick_gas": ekubo_per_crossed_tick_gas,
                "wsteth_per_crossed_tick_gas": wsteth_per_crossed_tick_gas,
            },
        )
    if not isinstance(live_drill_raw, Mapping):
        raise RuntimeError(
            f"live Osaka drill runner at block {latest_live_block} did not return a JSON object"
        )

    if not verify_osaka_drill_for_parity_scope(live_drill_raw, parity_scope=parity_scope):
        raise RuntimeError(
            f"live Osaka drill at block {latest_live_block} failed fail-closed verification "
            "or invariants"
        )

    prov = live_drill_raw["fork_provenance"]
    actual_drill_blk = int(prov["fork_block_number"])
    if actual_drill_blk != latest_live_block:
        raise RuntimeError(
            f"live Osaka drill fork_block_number mismatch: expected {latest_live_block}, "
            f"got {actual_drill_blk}"
        )

    expected_live_hash = str(latest_live_bundle["block_binding"]["block_hash"])
    actual_drill_hash = str(prov["fork_block_hash"])
    if actual_drill_hash != expected_live_hash:
        raise RuntimeError(
            f"live Osaka drill fork_block_hash mismatch at block {latest_live_block}: "
            f"drill={actual_drill_hash} != shadow_bundle={expected_live_hash}"
        )

    present_surges = {
        int(rec["synthetic_surge_deposit_eth_wei"], 10)
        for rec in live_drill_raw["per_surge_results"]
    }
    missing_surges = [s for s in surges_eth_wei if s not in present_surges]
    if missing_surges:
        raise RuntimeError(
            f"live Osaka drill at block {latest_live_block} is missing required surges "
            f"{missing_surges}"
        )

    _reject_symlink_ancestors(live_drill_md_path, "live Osaka drill Markdown output")
    if live_drill_md_path.is_symlink():
        raise ValueError(f"refusing symlink live Osaka drill Markdown output: {live_drill_md_path}")
    _reject_symlink_ancestors(live_drill_json_path, "live Osaka drill JSON output")
    if live_drill_json_path.is_symlink():
        raise ValueError(f"refusing symlink live Osaka drill JSON output: {live_drill_json_path}")

    verified_drill: Mapping[str, Any]
    if live_drill_json_path.exists():
        disk_drill, live_drill_file_sha = _load_strict_regular_json(
            live_drill_json_path, "live Osaka drill JSON output"
        )
        if not verify_osaka_drill_for_parity_scope(disk_drill, parity_scope=parity_scope):
            raise RuntimeError(
                f"on-disk live Osaka drill failed verification: {live_drill_json_path}"
            )
        if str(disk_drill["report_sha256"]) != str(live_drill_raw["report_sha256"]):
            raise RuntimeError(
                f"on-disk live Osaka drill report_sha256 disagrees with returned drill: "
                f"{live_drill_json_path}"
            )
        verified_drill = disk_drill
    else:
        _write_exclusive_bytes(
            live_drill_json_path,
            canonical_json(live_drill_raw) + b"\n",
            label="live Osaka drill JSON output",
            suffix=".json",
        )
        live_drill_file_sha = sha256_hex(live_drill_json_path.read_bytes())
        verified_drill = live_drill_raw

    if not live_drill_md_path.exists() and verify_dual_deep_2tx_osaka_drill_report(verified_drill):
        md_text = render_dual_deep_2tx_osaka_drill_markdown(verified_drill)
        _write_exclusive_bytes(
            live_drill_md_path,
            md_text.encode("utf-8"),
            label="live Osaka drill Markdown output",
            suffix=".md",
        )

    return verified_drill, live_drill_file_sha, live_drill_json_path


def _execute_crossover_sweep_with_metadata(
    args: argparse.Namespace,
    *,
    bridge: RustDualDeep2TxBridge | None,
    http_post: HttpPost | None,
    clock: Callable[[], int] | None,
    sleep_ms: Callable[[int], None] | None,
    perf_counter_ns: Callable[[], int],
    osaka_drill_runner: LiveOsakaDrillRunner | None,
) -> tuple[dict[str, Any], int | None, Path | None, Path]:
    """Execute single-capture / single-fork multi-surge crossover sweep and write sealed report."""
    surge_sweep_raw = getattr(args, "surge_sweep_eth", None)
    if type(surge_sweep_raw) is not str:
        raise ValueError("--surge-sweep-eth must be a comma-separated string of positive ETH sizes")
    if getattr(args, "surge_eth", None) is not None:
        raise ValueError("--surge-sweep-eth and --surge-eth are mutually exclusive")

    surges_wei = parse_surge_sweep_eth(surge_sweep_raw)

    existing_bundle_paths: list[Path] = list(getattr(args, "existing_shadow_bundle_json", ()) or ())
    existing_drill_paths: list[Path] = list(getattr(args, "existing_osaka_drill_json", ()) or ())
    live_poll_blocks: int | None = getattr(args, "live_poll_blocks", None)
    if existing_bundle_paths:
        raise ValueError(
            "--existing-shadow-bundle-json cannot be combined with --surge-sweep-eth "
            "(use --cl-probe-json + --wsteth-pools-json for 0-RPC offline sweeps)"
        )
    if live_poll_blocks is not None:
        raise ValueError("--live-poll-blocks cannot be combined with --surge-sweep-eth")
    if len(existing_drill_paths) > 1:
        raise ValueError(
            "--surge-sweep-eth accepts at most one --existing-osaka-drill-json for the pinned block"
        )

    out_json_arg: Path | None = getattr(args, "output_json", None)
    sweep_out_arg: Path | None = getattr(args, "sweep_output_json", None)
    if out_json_arg is not None and sweep_out_arg is not None:
        raise ValueError(
            "specify either --sweep-output-json or --output-json with --surge-sweep-eth, not both"
        )
    effective_out_json = sweep_out_arg if sweep_out_arg is not None else out_json_arg
    if effective_out_json is None:
        raise ValueError("--surge-sweep-eth requires --sweep-output-json or --output-json")

    if not (0 <= args.max_anvil_parity_drift_bps <= MAX_ALLOWED_PARITY_DRIFT_BPS):
        raise ValueError(
            f"--max-anvil-parity-drift-bps must be in 0..{MAX_ALLOWED_PARITY_DRIFT_BPS}"
        )
    ekubo_per_crossed_tick_gas = getattr(
        args, "ekubo_per_crossed_tick_gas", DEFAULT_EKUBO_PER_CROSSED_TICK_GAS
    )
    wsteth_per_crossed_tick_gas = getattr(
        args, "wsteth_per_crossed_tick_gas", DEFAULT_WSTETH_PER_CROSSED_TICK_GAS
    )
    if type(ekubo_per_crossed_tick_gas) is not int or not (
        0 <= ekubo_per_crossed_tick_gas <= MAX_PER_CROSSED_TICK_GAS
    ):
        raise ValueError(
            f"--ekubo-per-crossed-tick-gas must be an integer in "
            f"0..{MAX_PER_CROSSED_TICK_GAS}, got {ekubo_per_crossed_tick_gas!r}"
        )
    if type(wsteth_per_crossed_tick_gas) is not int or not (
        0 <= wsteth_per_crossed_tick_gas <= MAX_PER_CROSSED_TICK_GAS
    ):
        raise ValueError(
            f"--wsteth-per-crossed-tick-gas must be an integer in "
            f"0..{MAX_PER_CROSSED_TICK_GAS}, got {wsteth_per_crossed_tick_gas!r}"
        )
    min_dual_leg_reth_wei = getattr(args, "min_dual_leg_reth_wei", DEFAULT_MIN_DUAL_LEG_RETH_WEI)
    if type(min_dual_leg_reth_wei) is not int or not (
        0 <= min_dual_leg_reth_wei <= MAX_MIN_DUAL_LEG_RETH_WEI
    ):
        raise ValueError(
            f"--min-dual-leg-reth-wei must be an integer in "
            f"0..{MAX_MIN_DUAL_LEG_RETH_WEI}, got {min_dual_leg_reth_wei!r}"
        )
    include_pbs_bundle_spec = getattr(args, "include_pbs_bundle_spec", False)
    if type(include_pbs_bundle_spec) is not bool:
        raise TypeError(
            f"--include-pbs-bundle-spec must be a strict bool, "
            f"got {type(include_pbs_bundle_spec).__name__}"
        )
    concentrate_bribe_on_final_tx = getattr(args, "concentrate_bribe_on_final_tx", False)
    if type(concentrate_bribe_on_final_tx) is not bool:
        raise TypeError(
            f"--concentrate-bribe-on-final-tx must be a strict bool, "
            f"got {type(concentrate_bribe_on_final_tx).__name__}"
        )

    cl_probe_path: Path | None = getattr(args, "cl_probe_json", None)
    wsteth_pools_path: Path | None = getattr(args, "wsteth_pools_json", None)
    live_block_arg: str | None = getattr(args, "live_block", None)
    live_offsets = (
        parse_csv_nonneg_int_list(args.live_sample_offsets, name="--live-sample-offsets")
        if args.live_sample_offsets is not None
        else ()
    )
    has_offline = cl_probe_path is not None or wsteth_pools_path is not None
    has_live = live_block_arg is not None or bool(live_offsets)

    if has_offline and has_live:
        raise ValueError(
            "--surge-sweep-eth accepts either offline snapshots "
            "(--cl-probe-json + --wsteth-pools-json) or one live capture "
            "(--live-block or single --live-sample-offsets), not both"
        )
    if not has_offline and not has_live:
        raise ValueError(
            "--surge-sweep-eth requires either offline snapshots "
            "(--cl-probe-json + --wsteth-pools-json) or live capture "
            "(--live-block or single --live-sample-offsets)"
        )
    if has_offline and (cl_probe_path is None or wsteth_pools_path is None):
        raise ValueError(
            "offline --surge-sweep-eth requires both --cl-probe-json and --wsteth-pools-json"
        )
    if live_block_arg is not None and live_offsets:
        raise ValueError("choose either --live-block or --live-sample-offsets, not both")
    if len(live_offsets) > 1:
        raise ValueError(
            "--surge-sweep-eth with --live-sample-offsets requires exactly 1 offset "
            f"(single capture), got {len(live_offsets)}"
        )

    live_osaka_verify_latest = bool(getattr(args, "live_osaka_verify_latest", False))
    live_osaka_anvil_mode = str(
        getattr(args, "live_osaka_anvil_mode", DEFAULT_LIVE_OSAKA_ANVIL_MODE)
    )
    live_osaka_docker_image = str(
        getattr(args, "live_osaka_docker_image", DEFAULT_LIVE_OSAKA_DOCKER_IMAGE)
    )
    live_osaka_base_fees_gwei = str(
        getattr(args, "live_osaka_base_fees_gwei", DEFAULT_LIVE_OSAKA_BASE_FEES_GWEI)
    )
    live_osaka_timeout_s = getattr(args, "live_osaka_timeout_s", DEFAULT_LIVE_OSAKA_TIMEOUT_S)

    if live_osaka_anvil_mode not in LIVE_OSAKA_ANVIL_MODES:
        raise ValueError(
            f"--live-osaka-anvil-mode must be one of {LIVE_OSAKA_ANVIL_MODES}, "
            f"got {live_osaka_anvil_mode!r}"
        )
    if not live_osaka_docker_image.strip() or any(ch.isspace() for ch in live_osaka_docker_image):
        raise ValueError("--live-osaka-docker-image must be a non-empty image reference")
    parsed_live_osaka_bfs = parse_decimal_sweep(
        live_osaka_base_fees_gwei, decimals=9, name="--live-osaka-base-fees-gwei"
    )
    if any(bf <= 0 for bf in parsed_live_osaka_bfs):
        raise ValueError("--live-osaka-base-fees-gwei must contain strictly positive values")
    if type(live_osaka_timeout_s) is not int or not (
        MIN_LIVE_OSAKA_TIMEOUT_S <= live_osaka_timeout_s <= MAX_LIVE_OSAKA_TIMEOUT_S
    ):
        raise ValueError(
            f"--live-osaka-timeout-s must be an integer in "
            f"{MIN_LIVE_OSAKA_TIMEOUT_S}..{MAX_LIVE_OSAKA_TIMEOUT_S}, got {live_osaka_timeout_s!r}"
        )

    if live_osaka_verify_latest and not has_live:
        raise ValueError(
            "--live-osaka-verify-latest requires live capture (--live-block or "
            "--live-sample-offsets) plus --evidence-dir and --rpc-url"
        )
    if live_osaka_verify_latest and existing_drill_paths:
        raise ValueError(
            "cannot combine --live-osaka-verify-latest with --existing-osaka-drill-json in "
            "--surge-sweep-eth mode"
        )
    if live_osaka_verify_latest and max(surges_wei) > MAX_SURGE_DEPOSIT_ETH_WEI:
        raise ValueError(
            f"--surge-sweep-eth max size ({max(surges_wei)} wei) exceeds Osaka drill limit "
            f"({MAX_SURGE_DEPOSIT_ETH_WEI} wei)"
        )
    if has_offline and (args.ledger_path is not None or args.evidence_dir is not None):
        raise ValueError(
            "--ledger-path and --evidence-dir are only valid with live capture in "
            "--surge-sweep-eth mode"
        )

    # Preflight exclusive outputs & non-aliasing BEFORE any I/O.
    out_label = "--sweep-output-json" if sweep_out_arg is not None else "--output-json"
    _preflight_exclusive_output(effective_out_json, out_label)
    out_resolved = effective_out_json.resolve(strict=False)
    input_resolved: set[Path] = {p.resolve(strict=False) for p in existing_drill_paths}
    if cl_probe_path is not None:
        input_resolved.add(cl_probe_path.resolve(strict=False))
    if wsteth_pools_path is not None:
        input_resolved.add(wsteth_pools_path.resolve(strict=False))
    if args.osaka_whale_drill_json is not None:
        input_resolved.add(args.osaka_whale_drill_json.resolve(strict=False))
    if out_resolved in input_resolved:
        raise ValueError(f"{out_label} must differ from all input JSON paths")

    md_resolved: Path | None = None
    if args.output_md is not None:
        _preflight_exclusive_output(args.output_md, "--output-md")
        md_resolved = args.output_md.resolve(strict=False)
        if md_resolved == out_resolved or md_resolved in input_resolved:
            raise ValueError(f"--output-md must differ from {out_label} and all input paths")

    # Pre-verify optional retained Osaka drill BEFORE any network I/O.
    osaka_drill_doc: Mapping[str, Any] | None = None
    osaka_drill_fsha: str | None = None
    seen_drill_blocks: set[int] = set()
    if existing_drill_paths:
        osaka_drill_doc, osaka_drill_fsha = _load_strict_regular_json(
            existing_drill_paths[0], "--existing-osaka-drill-json[0]"
        )
        if not verify_osaka_drill_for_parity_scope(
            osaka_drill_doc, parity_scope=PARITY_SCOPE_SELECTED_ROUTE
        ):
            raise ValueError(
                f"--existing-osaka-drill-json[0] failed selected_route verification: "
                f"{existing_drill_paths[0]}"
            )
        seen_drill_blocks.add(int(osaka_drill_doc["fork_provenance"]["fork_block_number"]))

    whale_drill_doc: Mapping[str, Any] | None = None
    whale_drill_fsha: str | None = None
    if args.osaka_whale_drill_json is not None:
        whale_drill_doc, whale_drill_fsha = _load_strict_regular_json(
            args.osaka_whale_drill_json, "--osaka-whale-drill-json"
        )
        parse_osaka_whale_drill(whale_drill_doc, verify_report_sha256=True)

    head_query_requests_used = 0
    capture_requests_used = 0
    capture_rpc_url_redacted: str | None = None
    live_osaka_verified_block: int | None = None
    live_osaka_drill_json_path: Path | None = None
    bundle_file_shas: list[str | None] = []
    bundles_by_surge: list[dict[str, Any]] = []

    if has_offline:
        if cl_probe_path is None or wsteth_pools_path is None:
            raise ValueError(
                "offline --surge-sweep-eth requires both --cl-probe-json and --wsteth-pools-json"
            )
        cl_probe_doc, cl_probe_file_sha = _load_strict_regular_json(
            cl_probe_path, "--cl-probe-json"
        )
        wsteth_pools_doc, wsteth_pools_file_sha = _load_strict_regular_json(
            wsteth_pools_path, "--wsteth-pools-json"
        )
        sweep_capture_mode = CAPTURE_MODE_OFFLINE

        for surge_wei in surges_wei:
            bundle = build_dual_deep_2tx_shadow_bundle(
                cl_probe=cl_probe_doc,
                wsteth_pools=wsteth_pools_doc,
                surge_deposit_eth_wei=surge_wei,
                osaka_whale_drill=whale_drill_doc,
                bridge=bridge,
                allow_python_fallback=args.allow_python_fallback,
                executor_address=args.executor_address,
                deadline_offset_s=args.deadline_offset_s,
                slippage_bps=args.slippage_bps,
                bribe_share_bps=args.bribe_share_bps,
                single_tx_best_net_profit_wei=args.single_tx_best_net_profit_wei,
                single_tx_incumbent_route=args.single_tx_incumbent_route,
                ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
                wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
                split_grid_steps=args.split_grid_steps,
                min_net_profit_wei=args.min_net_profit_wei,
                min_dual_leg_reth_wei=min_dual_leg_reth_wei,
                verify_input_sha256=True,
                verify_python_parity=args.verify_python_parity,
                cl_probe_file_sha256=cl_probe_file_sha,
                wsteth_pools_file_sha256=wsteth_pools_file_sha,
                osaka_whale_drill_file_sha256=whale_drill_fsha,
                capture_mode=CAPTURE_MODE_OFFLINE,
                capture_requests_used=0,
                capture_rpc_url_redacted=None,
                include_pbs_bundle_spec=include_pbs_bundle_spec,
                concentrate_bribe_on_final_tx=concentrate_bribe_on_final_tx,
                perf_counter_ns=perf_counter_ns,
            )
            if not verify_dual_deep_2tx_shadow_bundle_report(bundle):
                raise RuntimeError(
                    f"internal verification failed for offline sweep bundle at {surge_wei} wei"
                )
            bundles_by_surge.append(bundle)
            bundle_file_shas.append(None)
    else:
        ledger_path: Path | None = args.ledger_path
        evidence_dir: Path | None = args.evidence_dir
        if ledger_path is None or evidence_dir is None:
            raise ValueError("live --surge-sweep-eth requires --ledger-path and --evidence-dir")
        if whale_drill_doc is None or whale_drill_fsha is None:
            raise ValueError(
                "live --surge-sweep-eth requires --osaka-whale-drill-json for calibrated Osaka "
                "gas constants"
            )

        validate_rpc_url(args.rpc_url)
        if live_osaka_verify_latest and osaka_drill_runner is None:
            resolve_live_osaka_anvil_backend(live_osaka_anvil_mode)

        min_req_needed = MIN_MONITOR_MAX_REQUESTS if live_offsets else MIN_SWEEP_MAX_REQUESTS
        if not (min_req_needed <= args.max_requests <= MAX_MAX_REQUESTS):
            raise ValueError(
                f"--max-requests must be in {min_req_needed}..{MAX_MAX_REQUESTS}, "
                f"got {args.max_requests}"
            )
        if not (0 <= args.min_interval_ms <= MAX_MIN_INTERVAL_MS):
            raise ValueError(f"--min-interval-ms must be in 0..{MAX_MIN_INTERVAL_MS}")
        if not (MIN_HTTP_TIMEOUT_S <= args.http_timeout_s <= MAX_HTTP_TIMEOUT_S):
            raise ValueError(
                f"--http-timeout-s must be in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}"
            )

        parsed_live_blk_expected: int | None = None
        if live_block_arg is not None:
            _, parsed_live_blk_expected = parse_block_tag(live_block_arg)

        _preflight_directory(evidence_dir, "--evidence-dir")
        _reject_symlink_ancestors(ledger_path, "--ledger-path")
        ledger_res = ledger_path.resolve(strict=False)
        ev_res = evidence_dir.resolve(strict=False)
        if out_resolved in (ledger_res, ev_res):
            raise ValueError(f"{out_label} must differ from --ledger-path and --evidence-dir")
        if md_resolved is not None and md_resolved in (ledger_res, ev_res):
            raise ValueError("--output-md must differ from --ledger-path and --evidence-dir")

        policy = BudgetPolicy(SOURCE_ALIAS, args.max_requests, args.min_interval_ms)
        remaining_quota = _prepare_ledger(ledger_path=ledger_path, policy=policy)
        worst_head_queries = 1 if live_offsets else 0
        worst_case_total_rpcs = worst_head_queries + TOTAL_CALLS_PER_BLOCK
        if remaining_quota < worst_case_total_rpcs:
            raise LiveMonitorFault(
                f"insufficient RpcBudget quota before I/O: remaining={remaining_quota} < "
                f"worst_case_required={worst_case_total_rpcs}"
            )

        effective_clock = _wall_ms if clock is None else clock
        if sleep_ms is not None:
            effective_sleep_ms = sleep_ms
        elif http_post is not None:
            effective_sleep_ms = _noop_sleep_ms
        else:
            effective_sleep_ms = _sleep_ms_int

        evidence_dir.mkdir(parents=True, exist_ok=True)
        if live_offsets:
            latest_head = fetch_latest_block_number_budgeted(
                rpc_url=args.rpc_url,
                ledger_path=ledger_path,
                policy=policy,
                timeout_s=args.http_timeout_s,
                http_post=http_post,
                clock=effective_clock,
                sleep_ms=effective_sleep_ms,
            )
            head_query_requests_used = 1
            target_blk = latest_head - live_offsets[0]
            if target_blk < 1:
                raise ValueError(
                    f"live sample offset {live_offsets[0]} exceeds latest block {latest_head}"
                )
            resolved_live_block_str = str(target_blk)
            snap_ev_dir = evidence_dir.joinpath(f"block_{target_blk}")
        else:
            resolved_live_block_str = str(live_block_arg)
            snap_name = (
                "sweep_block_latest"
                if parsed_live_blk_expected is None
                else f"block_{parsed_live_blk_expected}"
            )
            snap_ev_dir = evidence_dir.joinpath(snap_name)

        _reject_symlink_ancestors(snap_ev_dir, "sweep snapshot evidence dir")
        if snap_ev_dir.exists() or snap_ev_dir.is_symlink():
            raise FileExistsError(
                f"refusing to reuse existing sweep snapshot evidence dir: {snap_ev_dir}"
            )

        remaining_before_cap = _remaining_on_ledger(ledger_path=ledger_path, policy=policy)
        if remaining_before_cap < TOTAL_CALLS_PER_BLOCK:
            raise LiveMonitorFault(
                f"remaining ledger quota ({remaining_before_cap}) below required "
                f"({TOTAL_CALLS_PER_BLOCK}) before single-block sweep capture"
            )
        _reserve_slots_on_ledger(
            ledger_path=ledger_path,
            policy=policy,
            count=CL_PROBE_CALLS_PER_BLOCK,
            clock=effective_clock,
            sleep_ms=effective_sleep_ms,
        )
        try:
            (
                cl_probe_doc,
                cl_probe_file_sha,
                wsteth_pools_doc,
                wsteth_pools_file_sha,
                capture_requests_used,
                capture_rpc_url_redacted,
            ) = _capture_live_same_block_snapshots(
                live_block=resolved_live_block_str,
                rpc_url=args.rpc_url,
                ledger_path=ledger_path,
                evidence_dir=snap_ev_dir,
                words_per_pool=args.words_per_pool,
                max_ticks_per_pool=args.max_ticks_per_pool,
                ekubo_steps=args.ekubo_steps,
                max_requests=args.max_requests,
                min_interval_ms=args.min_interval_ms,
                http_timeout_s=args.http_timeout_s,
                http_post=http_post,
                clock=effective_clock,
                sleep_ms=effective_sleep_ms,
                perf_counter_ns=perf_counter_ns,
            )
        except LiveCaptureFault as exc:
            raise LiveMonitorFault(f"sweep single-block capture failed: {exc}") from exc

        sweep_capture_mode = CAPTURE_MODE_LIVE_MULTICALL3
        pinned_blk = int(cl_probe_doc["block"]["block_number"])

        # Preflight all per-surge shadow bundle outputs before writing any.
        surge_bundle_paths: list[Path] = []
        for surge_wei in surges_wei:
            label_safe = _format_wei_as_decimal_eth(surge_wei).replace(".", "_")
            b_path = evidence_dir.joinpath(
                f"shadow_bundle_block_{pinned_blk}_surge_{label_safe}eth.json"
            )
            _preflight_exclusive_output(b_path, f"sweep shadow bundle output ({label_safe} ETH)")
            surge_bundle_paths.append(b_path)

        for surge_wei, b_path in zip(surges_wei, surge_bundle_paths, strict=True):
            bundle = build_dual_deep_2tx_shadow_bundle(
                cl_probe=cl_probe_doc,
                wsteth_pools=wsteth_pools_doc,
                surge_deposit_eth_wei=surge_wei,
                osaka_whale_drill=whale_drill_doc,
                bridge=bridge,
                allow_python_fallback=args.allow_python_fallback,
                executor_address=args.executor_address,
                deadline_offset_s=args.deadline_offset_s,
                slippage_bps=args.slippage_bps,
                bribe_share_bps=args.bribe_share_bps,
                single_tx_best_net_profit_wei=args.single_tx_best_net_profit_wei,
                single_tx_incumbent_route=args.single_tx_incumbent_route,
                ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
                wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
                split_grid_steps=args.split_grid_steps,
                min_net_profit_wei=args.min_net_profit_wei,
                min_dual_leg_reth_wei=min_dual_leg_reth_wei,
                verify_input_sha256=True,
                verify_python_parity=args.verify_python_parity,
                cl_probe_file_sha256=cl_probe_file_sha,
                wsteth_pools_file_sha256=wsteth_pools_file_sha,
                osaka_whale_drill_file_sha256=whale_drill_fsha,
                capture_mode=CAPTURE_MODE_LIVE_MULTICALL3,
                capture_requests_used=capture_requests_used,
                capture_rpc_url_redacted=capture_rpc_url_redacted,
                include_pbs_bundle_spec=include_pbs_bundle_spec,
                concentrate_bribe_on_final_tx=concentrate_bribe_on_final_tx,
                perf_counter_ns=perf_counter_ns,
            )
            if not verify_dual_deep_2tx_shadow_bundle_report(bundle):
                raise RuntimeError(
                    f"internal verification failed for live sweep bundle at {surge_wei} wei"
                )
            write_exclusive_canonical_json(b_path, bundle)
            bundles_by_surge.append(bundle)
            bundle_file_shas.append(sha256_hex(b_path.read_bytes()))

        if live_osaka_verify_latest:
            osaka_drill_doc, osaka_drill_fsha, live_osaka_drill_json_path = (
                _run_and_verify_live_osaka_drill(
                    latest_live_block=pinned_blk,
                    latest_live_bundle=bundles_by_surge[0],
                    seen_drill_blocks=seen_drill_blocks,
                    surges_eth_wei=surges_wei,
                    rpc_url=args.rpc_url,
                    anvil_mode=live_osaka_anvil_mode,
                    docker_image=live_osaka_docker_image,
                    base_fees_gwei=live_osaka_base_fees_gwei,
                    timeout_s=live_osaka_timeout_s,
                    evidence_dir=evidence_dir,
                    out_resolved=out_resolved,
                    md_resolved=md_resolved,
                    ledger_res=ledger_res,
                    input_resolved=input_resolved,
                    osaka_drill_runner=osaka_drill_runner,
                    parity_scope=PARITY_SCOPE_SELECTED_ROUTE,
                    min_dual_leg_reth_wei=min_dual_leg_reth_wei,
                    split_grid_steps=args.split_grid_steps,
                    bribe_share_bps=args.bribe_share_bps,
                    slippage_bps=args.slippage_bps,
                    ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
                    wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
                )
            )
            live_osaka_verified_block = pinned_blk

    report = build_dual_deep_2tx_crossover_sweep_report(
        surges_eth_wei=surges_wei,
        bundles_by_surge=bundles_by_surge,
        bundle_file_sha256s=bundle_file_shas,
        osaka_drill=osaka_drill_doc,
        osaka_drill_file_sha256=osaka_drill_fsha,
        max_anvil_parity_drift_bps=args.max_anvil_parity_drift_bps,
        cl_probe_file_sha256=cl_probe_file_sha,
        wsteth_pools_file_sha256=wsteth_pools_file_sha,
        osaka_whale_drill_file_sha256=whale_drill_fsha,
        sweep_capture_mode=sweep_capture_mode,
        capture_requests_used=capture_requests_used,
        head_query_requests_used=head_query_requests_used,
        capture_rpc_url_redacted=capture_rpc_url_redacted,
        include_pbs_bundle_spec=include_pbs_bundle_spec,
        concentrate_bribe_on_final_tx=concentrate_bribe_on_final_tx,
    )
    if not verify_dual_deep_2tx_crossover_sweep_report(report):
        raise RuntimeError("internal self-verification failed for crossover sweep report")

    md_content: str | None = (
        render_dual_deep_2tx_crossover_sweep_markdown(report)
        if args.output_md is not None
        else None
    )
    _write_exclusive_bytes(
        effective_out_json,
        canonical_json(report) + b"\n",
        label=out_label,
        suffix=".json",
    )
    if args.output_md is not None and md_content is not None:
        write_exclusive_markdown(args.output_md, md_content)
    return report, live_osaka_verified_block, live_osaka_drill_json_path, effective_out_json


def _execute_cli_with_metadata(
    args: argparse.Namespace,
    *,
    bridge: RustDualDeep2TxBridge | None = None,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
    sleep_s: Callable[[int], None] | None = None,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
    osaka_drill_runner: LiveOsakaDrillRunner | None = None,
) -> tuple[dict[str, Any], int | None, Path | None, Path]:
    """Validate inputs & budget BEFORE I/O, gather shadow bundles, verify parity, and write."""
    if getattr(args, "surge_sweep_eth", None) is not None:
        return _execute_crossover_sweep_with_metadata(
            args,
            bridge=bridge,
            http_post=http_post,
            clock=clock,
            sleep_ms=sleep_ms,
            perf_counter_ns=perf_counter_ns,
            osaka_drill_runner=osaka_drill_runner,
        )

    if getattr(args, "sweep_output_json", None) is not None:
        raise ValueError("--sweep-output-json is only valid with --surge-sweep-eth")
    if getattr(args, "cl_probe_json", None) is not None or (
        getattr(args, "wsteth_pools_json", None) is not None
    ):
        raise ValueError(
            "--cl-probe-json and --wsteth-pools-json are only valid with --surge-sweep-eth"
        )
    if getattr(args, "live_block", None) is not None:
        raise ValueError("--live-block is only valid with --surge-sweep-eth")
    if args.output_json is None:
        raise ValueError("--output-json is required")
    existing_bundle_paths: list[Path] = list(args.existing_shadow_bundle_json or ())
    existing_drill_paths: list[Path] = list(args.existing_osaka_drill_json or ())
    live_offsets = (
        parse_csv_nonneg_int_list(args.live_sample_offsets, name="--live-sample-offsets")
        if args.live_sample_offsets is not None
        else ()
    )
    live_poll_blocks: int | None = args.live_poll_blocks

    if not existing_bundle_paths and not live_offsets and live_poll_blocks is None:
        raise ValueError(
            "must supply at least one source: --existing-shadow-bundle-json, "
            "--live-sample-offsets, or --live-poll-blocks"
        )

    planned_samples = len(existing_bundle_paths) + len(live_offsets) + (live_poll_blocks or 0)
    if planned_samples > MAX_SAMPLES:
        raise ValueError(
            f"total planned samples ({planned_samples}) exceeds maximum ({MAX_SAMPLES})"
        )

    if not (0 <= args.max_anvil_parity_drift_bps <= MAX_ALLOWED_PARITY_DRIFT_BPS):
        raise ValueError(
            f"--max-anvil-parity-drift-bps must be in 0..{MAX_ALLOWED_PARITY_DRIFT_BPS}"
        )
    parity_scope = getattr(args, "parity_scope", DEFAULT_PARITY_SCOPE)
    if type(parity_scope) is not str or parity_scope not in VALID_PARITY_SCOPES:
        raise ValueError(
            f"--parity-scope must be one of {sorted(VALID_PARITY_SCOPES)}, got {parity_scope!r}"
        )
    if not (0 <= args.poll_interval_s <= MAX_POLL_INTERVAL_S):
        raise ValueError(f"--poll-interval-s must be in 0..{MAX_POLL_INTERVAL_S}")

    ekubo_per_crossed_tick_gas = getattr(
        args, "ekubo_per_crossed_tick_gas", DEFAULT_EKUBO_PER_CROSSED_TICK_GAS
    )
    wsteth_per_crossed_tick_gas = getattr(
        args, "wsteth_per_crossed_tick_gas", DEFAULT_WSTETH_PER_CROSSED_TICK_GAS
    )
    if type(ekubo_per_crossed_tick_gas) is not int or not (
        0 <= ekubo_per_crossed_tick_gas <= MAX_PER_CROSSED_TICK_GAS
    ):
        raise ValueError(
            f"--ekubo-per-crossed-tick-gas must be an integer in "
            f"0..{MAX_PER_CROSSED_TICK_GAS}, got {ekubo_per_crossed_tick_gas!r}"
        )
    if type(wsteth_per_crossed_tick_gas) is not int or not (
        0 <= wsteth_per_crossed_tick_gas <= MAX_PER_CROSSED_TICK_GAS
    ):
        raise ValueError(
            f"--wsteth-per-crossed-tick-gas must be an integer in "
            f"0..{MAX_PER_CROSSED_TICK_GAS}, got {wsteth_per_crossed_tick_gas!r}"
        )
    min_dual_leg_reth_wei = getattr(args, "min_dual_leg_reth_wei", DEFAULT_MIN_DUAL_LEG_RETH_WEI)
    if type(min_dual_leg_reth_wei) is not int or not (
        0 <= min_dual_leg_reth_wei <= MAX_MIN_DUAL_LEG_RETH_WEI
    ):
        raise ValueError(
            f"--min-dual-leg-reth-wei must be an integer in "
            f"0..{MAX_MIN_DUAL_LEG_RETH_WEI}, got {min_dual_leg_reth_wei!r}"
        )
    include_pbs_bundle_spec = getattr(args, "include_pbs_bundle_spec", False)
    if type(include_pbs_bundle_spec) is not bool:
        raise TypeError(
            f"--include-pbs-bundle-spec must be a strict bool, "
            f"got {type(include_pbs_bundle_spec).__name__}"
        )
    concentrate_bribe_on_final_tx = getattr(args, "concentrate_bribe_on_final_tx", False)
    if type(concentrate_bribe_on_final_tx) is not bool:
        raise TypeError(
            f"--concentrate-bribe-on-final-tx must be a strict bool, "
            f"got {type(concentrate_bribe_on_final_tx).__name__}"
        )

    raw_surge_eth = DEFAULT_SURGE_ETH_STR if args.surge_eth is None else args.surge_eth
    surge_deposit_eth_wei = parse_decimal_scaled_int(raw_surge_eth, decimals=18, name="--surge-eth")
    if surge_deposit_eth_wei <= 0:
        raise ValueError("--surge-eth must be > 0")

    effective_max_polls = 0
    if live_poll_blocks is not None:
        if args.max_polls is None:
            effective_max_polls = min(
                MAX_POLLS_CAP, max(live_poll_blocks * 4, live_poll_blocks + 4)
            )
        else:
            effective_max_polls = int(args.max_polls)
        if effective_max_polls < live_poll_blocks or effective_max_polls > MAX_POLLS_CAP:
            raise ValueError(
                f"--max-polls ({effective_max_polls}) must be in "
                f"{live_poll_blocks}..{MAX_POLLS_CAP}"
            )

    # Preflight exclusive outputs & non-aliasing BEFORE any I/O.
    _preflight_exclusive_output(args.output_json, "--output-json")
    out_resolved = args.output_json.resolve(strict=False)
    input_resolved = {
        p.resolve(strict=False) for p in (*existing_bundle_paths, *existing_drill_paths)
    }
    if args.osaka_whale_drill_json is not None:
        input_resolved.add(args.osaka_whale_drill_json.resolve(strict=False))
    if out_resolved in input_resolved:
        raise ValueError("--output-json must differ from all input JSON paths")

    md_resolved: Path | None = None
    if args.output_md is not None:
        _preflight_exclusive_output(args.output_md, "--output-md")
        md_resolved = args.output_md.resolve(strict=False)
        if md_resolved == out_resolved or md_resolved in input_resolved:
            raise ValueError("--output-md must differ from --output-json and all input paths")

    needs_live = bool(live_offsets or live_poll_blocks is not None)
    live_osaka_verify_latest = bool(getattr(args, "live_osaka_verify_latest", False))
    live_osaka_anvil_mode = str(
        getattr(args, "live_osaka_anvil_mode", DEFAULT_LIVE_OSAKA_ANVIL_MODE)
    )
    live_osaka_docker_image = str(
        getattr(args, "live_osaka_docker_image", DEFAULT_LIVE_OSAKA_DOCKER_IMAGE)
    )
    live_osaka_base_fees_gwei = str(
        getattr(args, "live_osaka_base_fees_gwei", DEFAULT_LIVE_OSAKA_BASE_FEES_GWEI)
    )
    live_osaka_timeout_s = getattr(args, "live_osaka_timeout_s", DEFAULT_LIVE_OSAKA_TIMEOUT_S)

    if live_osaka_anvil_mode not in LIVE_OSAKA_ANVIL_MODES:
        raise ValueError(
            f"--live-osaka-anvil-mode must be one of {LIVE_OSAKA_ANVIL_MODES}, "
            f"got {live_osaka_anvil_mode!r}"
        )
    if not live_osaka_docker_image.strip() or any(ch.isspace() for ch in live_osaka_docker_image):
        raise ValueError("--live-osaka-docker-image must be a non-empty image reference")
    parsed_live_osaka_bfs = parse_decimal_sweep(
        live_osaka_base_fees_gwei, decimals=9, name="--live-osaka-base-fees-gwei"
    )
    if any(bf <= 0 for bf in parsed_live_osaka_bfs):
        raise ValueError("--live-osaka-base-fees-gwei must contain strictly positive values")
    if type(live_osaka_timeout_s) is not int or not (
        MIN_LIVE_OSAKA_TIMEOUT_S <= live_osaka_timeout_s <= MAX_LIVE_OSAKA_TIMEOUT_S
    ):
        raise ValueError(
            f"--live-osaka-timeout-s must be an integer in "
            f"{MIN_LIVE_OSAKA_TIMEOUT_S}..{MAX_LIVE_OSAKA_TIMEOUT_S}, got {live_osaka_timeout_s!r}"
        )

    if live_osaka_verify_latest and not needs_live:
        raise ValueError(
            "--live-osaka-verify-latest requires live capture "
            "(--live-sample-offsets or --live-poll-blocks) plus --evidence-dir and --rpc-url"
        )
    if live_osaka_verify_latest and surge_deposit_eth_wei > MAX_SURGE_DEPOSIT_ETH_WEI:
        raise ValueError(
            f"--surge-eth ({surge_deposit_eth_wei} wei) exceeds Osaka drill limit "
            f"({MAX_SURGE_DEPOSIT_ETH_WEI} wei)"
        )
    if not needs_live and (args.ledger_path is not None or args.evidence_dir is not None):
        raise ValueError(
            "--ledger-path and --evidence-dir are only valid with "
            "--live-sample-offsets or --live-poll-blocks"
        )

    # Load & verify every retained shadow bundle BEFORE any network call.
    all_bundles: list[Mapping[str, Any]] = []
    all_bundle_fshas: list[str] = []
    seen_blocks: set[int] = set()
    existing_block_hashes: dict[int, str] = {}
    ref_existing_surge: int | None = None

    for idx, path in enumerate(existing_bundle_paths):
        label = f"--existing-shadow-bundle-json[{idx}]"
        doc, fsha = _load_strict_regular_json(path, label)
        if not verify_dual_deep_2tx_shadow_bundle_report(doc):
            raise ValueError(f"{label} failed shadow bundle verification: {path}")
        blk_num = int(doc["block_binding"]["block_number"])
        blk_hash = str(doc["block_binding"]["block_hash"])
        bundle_surge = int(doc["parameters"]["surge_deposit_eth_wei"])
        if blk_num in seen_blocks:
            raise ValueError(f"duplicate block_number ({blk_num}) in --existing-shadow-bundle-json")
        if ref_existing_surge is None:
            ref_existing_surge = bundle_surge
        elif bundle_surge != ref_existing_surge:
            raise ValueError(
                f"mismatched surge_deposit_eth_wei in {label} (block {blk_num}): "
                f"{bundle_surge} != {ref_existing_surge}"
            )
        seen_blocks.add(blk_num)
        existing_block_hashes[blk_num] = blk_hash
        all_bundles.append(doc)
        all_bundle_fshas.append(fsha)

    if (
        needs_live
        and ref_existing_surge is not None
        and ref_existing_surge != surge_deposit_eth_wei
    ):
        raise ValueError(
            f"--surge-eth ({surge_deposit_eth_wei} wei) disagrees with existing shadow bundles "
            f"({ref_existing_surge} wei)"
        )

    # Load & verify every optional retained Osaka drill BEFORE any network call.
    osaka_drills: list[Mapping[str, Any]] = []
    osaka_drill_fshas: list[str] = []
    seen_drill_blocks: set[int] = set()
    for idx, path in enumerate(existing_drill_paths):
        label = f"--existing-osaka-drill-json[{idx}]"
        doc, fsha = _load_strict_regular_json(path, label)
        if not verify_osaka_drill_for_parity_scope(doc, parity_scope=parity_scope):
            raise ValueError(f"{label} failed Osaka drill verification or invariants: {path}")
        drill_blk = int(doc["fork_provenance"]["fork_block_number"])
        drill_hash = str(doc["fork_provenance"]["fork_block_hash"])
        if drill_blk in seen_drill_blocks:
            raise ValueError(
                f"duplicate fork_block_number ({drill_blk}) in --existing-osaka-drill-json"
            )
        if drill_blk in existing_block_hashes and existing_block_hashes[drill_blk] != drill_hash:
            raise ValueError(
                f"{label} block_hash mismatch at block {drill_blk}: "
                f"{drill_hash} != {existing_block_hashes[drill_blk]}"
            )
        seen_drill_blocks.add(drill_blk)
        osaka_drills.append(doc)
        osaka_drill_fshas.append(fsha)

    head_query_requests_used = 0
    monitor_rpc_url_redacted: str | None = None
    live_osaka_verified_block: int | None = None
    live_osaka_drill_json_path: Path | None = None

    if needs_live:
        ledger_path: Path | None = args.ledger_path
        evidence_dir: Path | None = args.evidence_dir
        whale_drill_path: Path | None = args.osaka_whale_drill_json
        if ledger_path is None or evidence_dir is None:
            raise ValueError("live capture requires --ledger-path and --evidence-dir")
        if whale_drill_path is None:
            raise ValueError(
                "live capture requires --osaka-whale-drill-json for calibrated Osaka gas constants"
            )

        validate_rpc_url(args.rpc_url)
        monitor_rpc_url_redacted = redact_rpc_url(args.rpc_url)

        if live_osaka_verify_latest and osaka_drill_runner is None:
            resolve_live_osaka_anvil_backend(live_osaka_anvil_mode)

        if not (MIN_MONITOR_MAX_REQUESTS <= args.max_requests <= MAX_MAX_REQUESTS):
            raise ValueError(
                f"--max-requests must be in {MIN_MONITOR_MAX_REQUESTS}..{MAX_MAX_REQUESTS}, "
                f"got {args.max_requests}"
            )
        if not (0 <= args.min_interval_ms <= MAX_MIN_INTERVAL_MS):
            raise ValueError(f"--min-interval-ms must be in 0..{MAX_MIN_INTERVAL_MS}")
        if not (MIN_HTTP_TIMEOUT_S <= args.http_timeout_s <= MAX_HTTP_TIMEOUT_S):
            raise ValueError(
                f"--http-timeout-s must be in {MIN_HTTP_TIMEOUT_S}..{MAX_HTTP_TIMEOUT_S}"
            )

        _preflight_directory(evidence_dir, "--evidence-dir")
        _reject_symlink_ancestors(ledger_path, "--ledger-path")
        ledger_res = ledger_path.resolve(strict=False)
        ev_res = evidence_dir.resolve(strict=False)
        if out_resolved in (ledger_res, ev_res):
            raise ValueError("--output-json must differ from --ledger-path and --evidence-dir")
        if md_resolved is not None and md_resolved in (ledger_res, ev_res):
            raise ValueError("--output-md must differ from --ledger-path and --evidence-dir")

        whale_drill_doc, whale_drill_fsha = _load_strict_regular_json(
            whale_drill_path, "--osaka-whale-drill-json"
        )
        # Validate calibrated Osaka whale drill upfront before spending any RPC quota.
        parse_osaka_whale_drill(whale_drill_doc, verify_report_sha256=True)

        policy = BudgetPolicy(SOURCE_ALIAS, args.max_requests, args.min_interval_ms)
        remaining_quota = _prepare_ledger(ledger_path=ledger_path, policy=policy)

        # Strict worst-case RPC preflight BEFORE the very first network call.
        worst_head_queries = (1 if live_offsets else 0) + effective_max_polls
        planned_live_blocks = len(live_offsets) + (live_poll_blocks or 0)
        worst_case_total_rpcs = worst_head_queries + planned_live_blocks * TOTAL_CALLS_PER_BLOCK
        if remaining_quota < worst_case_total_rpcs:
            raise LiveMonitorFault(
                f"insufficient RpcBudget quota before I/O: remaining={remaining_quota} < "
                f"worst_case_required={worst_case_total_rpcs} "
                f"(head_queries<={worst_head_queries} + "
                f"{planned_live_blocks} blocks * {TOTAL_CALLS_PER_BLOCK} calls)"
            )

        effective_clock = _wall_ms if clock is None else clock
        effective_sleep_ms: Callable[[int], None]
        if sleep_ms is not None:
            effective_sleep_ms = sleep_ms
        elif http_post is not None:
            effective_sleep_ms = _noop_sleep_ms
        else:
            effective_sleep_ms = _sleep_ms_int

        effective_sleep_s: Callable[[int], None]
        if sleep_s is not None:
            effective_sleep_s = sleep_s
        elif http_post is not None:
            effective_sleep_s = _noop_sleep_s
        else:
            effective_sleep_s = _sleep_s_int

        evidence_dir.mkdir(parents=True, exist_ok=True)
        live_captured_by_block: dict[int, Mapping[str, Any]] = {}

        # Live Mode A: --live-sample-offsets (single eth_blockNumber + 8 calls per offset).
        if live_offsets:
            latest_head = fetch_latest_block_number_budgeted(
                rpc_url=args.rpc_url,
                ledger_path=ledger_path,
                policy=policy,
                timeout_s=args.http_timeout_s,
                http_post=http_post,
                clock=effective_clock,
                sleep_ms=effective_sleep_ms,
            )
            head_query_requests_used += 1

            offset_targets: list[int] = []
            for off in live_offsets:
                target_blk = latest_head - off
                if target_blk < 1:
                    raise ValueError(f"live sample offset {off} exceeds latest block {latest_head}")
                if target_blk in seen_blocks:
                    raise ValueError(
                        f"duplicate block number ({target_blk}) resolved from "
                        "--live-sample-offsets against existing shadow bundles"
                    )
                offset_targets.append(target_blk)

            if live_osaka_verify_latest and live_poll_blocks is None:
                planned_latest_live_blk = max(offset_targets)
                if planned_latest_live_blk in seen_drill_blocks:
                    raise ValueError(
                        f"duplicate fork_block_number ({planned_latest_live_blk}): "
                        "--existing-osaka-drill-json already covers the latest live-captured block"
                    )
                _preflight_live_osaka_outputs(
                    evidence_dir=evidence_dir,
                    block_number=planned_latest_live_blk,
                    out_resolved=out_resolved,
                    md_resolved=md_resolved,
                    ledger_res=ledger_res,
                    input_resolved=input_resolved,
                )

            for target_blk in sorted(offset_targets):
                seen_blocks.add(target_blk)
                bundle, bundle_fsha = _capture_and_build_live_bundle(
                    block_number=target_blk,
                    args=args,
                    ledger_path=ledger_path,
                    evidence_dir=evidence_dir,
                    policy=policy,
                    surge_deposit_eth_wei=surge_deposit_eth_wei,
                    osaka_whale_drill_doc=whale_drill_doc,
                    osaka_whale_drill_file_sha=whale_drill_fsha,
                    bridge=bridge,
                    http_post=http_post,
                    clock=effective_clock,
                    sleep_ms=effective_sleep_ms,
                    perf_counter_ns=perf_counter_ns,
                )
                all_bundles.append(bundle)
                all_bundle_fshas.append(bundle_fsha)
                live_captured_by_block[target_blk] = bundle

        # Live Mode B: --live-poll-blocks N (bounded sequential head polling, zero retries).
        if live_poll_blocks is not None:
            polled_captured = 0
            polls_used = 0
            last_polled_head: int | None = None

            while polled_captured < live_poll_blocks:
                if polls_used >= effective_max_polls:
                    raise LiveMonitorFault(
                        f"max_polls ({effective_max_polls}) exhausted after capturing "
                        f"{polled_captured}/{live_poll_blocks} distinct live blocks"
                    )
                if polls_used > 0 and args.poll_interval_s > 0:
                    effective_sleep_s(args.poll_interval_s)

                polls_used += 1
                head = fetch_latest_block_number_budgeted(
                    rpc_url=args.rpc_url,
                    ledger_path=ledger_path,
                    policy=policy,
                    timeout_s=args.http_timeout_s,
                    http_post=http_post,
                    clock=effective_clock,
                    sleep_ms=effective_sleep_ms,
                )
                head_query_requests_used += 1

                if last_polled_head is not None and head < last_polled_head:
                    raise LiveMonitorFault(f"live head regressed from {last_polled_head} to {head}")
                last_polled_head = head

                if head in seen_blocks:
                    continue

                seen_blocks.add(head)
                bundle, bundle_fsha = _capture_and_build_live_bundle(
                    block_number=head,
                    args=args,
                    ledger_path=ledger_path,
                    evidence_dir=evidence_dir,
                    policy=policy,
                    surge_deposit_eth_wei=surge_deposit_eth_wei,
                    osaka_whale_drill_doc=whale_drill_doc,
                    osaka_whale_drill_file_sha=whale_drill_fsha,
                    bridge=bridge,
                    http_post=http_post,
                    clock=effective_clock,
                    sleep_ms=effective_sleep_ms,
                    perf_counter_ns=perf_counter_ns,
                )
                all_bundles.append(bundle)
                all_bundle_fshas.append(bundle_fsha)
                live_captured_by_block[head] = bundle
                polled_captured += 1

        if live_osaka_verify_latest:
            if not live_captured_by_block:
                raise RuntimeError(
                    "--live-osaka-verify-latest enabled, but no live blocks were captured"
                )
            latest_live_block = max(live_captured_by_block)
            latest_live_bundle = live_captured_by_block[latest_live_block]
            live_drill, live_drill_fsha, live_osaka_drill_json_path = (
                _run_and_verify_live_osaka_drill(
                    latest_live_block=latest_live_block,
                    latest_live_bundle=latest_live_bundle,
                    seen_drill_blocks=seen_drill_blocks,
                    surges_eth_wei=(surge_deposit_eth_wei,),
                    rpc_url=args.rpc_url,
                    anvil_mode=live_osaka_anvil_mode,
                    docker_image=live_osaka_docker_image,
                    base_fees_gwei=live_osaka_base_fees_gwei,
                    timeout_s=live_osaka_timeout_s,
                    evidence_dir=evidence_dir,
                    out_resolved=out_resolved,
                    md_resolved=md_resolved,
                    ledger_res=ledger_res,
                    input_resolved=input_resolved,
                    osaka_drill_runner=osaka_drill_runner,
                    parity_scope=parity_scope,
                    min_dual_leg_reth_wei=min_dual_leg_reth_wei,
                    split_grid_steps=args.split_grid_steps,
                    bribe_share_bps=args.bribe_share_bps,
                    slippage_bps=args.slippage_bps,
                    ekubo_per_crossed_tick_gas=ekubo_per_crossed_tick_gas,
                    wsteth_per_crossed_tick_gas=wsteth_per_crossed_tick_gas,
                )
            )
            seen_drill_blocks.add(latest_live_block)
            osaka_drills.append(live_drill)
            osaka_drill_fshas.append(live_drill_fsha)
            live_osaka_verified_block = latest_live_block

    report = aggregate_dual_deep_2tx_shadow_bundles(
        all_bundles,
        osaka_drills=osaka_drills,
        max_anvil_parity_drift_bps=args.max_anvil_parity_drift_bps,
        parity_scope=parity_scope,
        source_bundle_file_sha256s=all_bundle_fshas,
        source_osaka_drill_file_sha256s=osaka_drill_fshas if osaka_drills else None,
        head_query_requests_used=head_query_requests_used,
        monitor_rpc_url_redacted=monitor_rpc_url_redacted,
    )
    if not verify_dual_deep_2tx_shadow_monitor_report(report):
        raise RuntimeError("internal self-verification failed for shadow monitor report")

    md_content: str | None = (
        render_dual_deep_2tx_shadow_monitor_markdown(report) if args.output_md is not None else None
    )
    write_exclusive_canonical_json(args.output_json, report)
    if args.output_md is not None and md_content is not None:
        write_exclusive_markdown(args.output_md, md_content)
    return report, live_osaka_verified_block, live_osaka_drill_json_path, args.output_json


def execute_cli(
    args: argparse.Namespace,
    *,
    bridge: RustDualDeep2TxBridge | None = None,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
    sleep_s: Callable[[int], None] | None = None,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
    osaka_drill_runner: LiveOsakaDrillRunner | None = None,
) -> dict[str, Any]:
    """Validate inputs & budget BEFORE I/O, gather shadow bundles, verify parity, and write."""
    report, _, _, _ = _execute_cli_with_metadata(
        args,
        bridge=bridge,
        http_post=http_post,
        clock=clock,
        sleep_ms=sleep_ms,
        sleep_s=sleep_s,
        perf_counter_ns=perf_counter_ns,
        osaka_drill_runner=osaka_drill_runner,
    )
    return report


def main(
    argv: Sequence[str] | None = None,
    *,
    bridge: RustDualDeep2TxBridge | None = None,
    http_post: HttpPost | None = None,
    clock: Callable[[], int] | None = None,
    sleep_ms: Callable[[int], None] | None = None,
    sleep_s: Callable[[int], None] | None = None,
    perf_counter_ns: Callable[[], int] = time.perf_counter_ns,
    osaka_drill_runner: LiveOsakaDrillRunner | None = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        report, live_osaka_verified_block, live_osaka_drill_json_path, effective_out_json = (
            _execute_cli_with_metadata(
                args,
                bridge=bridge,
                http_post=http_post,
                clock=clock,
                sleep_ms=sleep_ms,
                sleep_s=sleep_s,
                perf_counter_ns=perf_counter_ns,
                osaka_drill_runner=osaka_drill_runner,
            )
        )
    except LiveMonitorFault as exc:
        print(f"live monitor fault: {exc}", file=sys.stderr)
        return 1
    except (
        FileExistsError,
        FileNotFoundError,
        IsADirectoryError,
        OSError,
        StrictJsonError,
        FastpathCallError,
        FastpathUnavailableError,
        ValueError,
        TypeError,
        RuntimeError,
    ) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    if report["schema"] == CROSSOVER_SWEEP_SCHEMA:
        blk = report["block_binding"]
        prov = report["provenance"]
        params = report["parameters"]
        summary = report["crossover_summary"]
        sweep_stdout: dict[str, Any] = {
            "schema": report["schema"],
            "output_json": str(effective_out_json),
            "output_md": None if args.output_md is None else str(args.output_md),
            "sweep_capture_mode": prov["sweep_capture_mode"],
            "block_number": blk["block_number"],
            "block_hash": blk["block_hash"],
            "surge_count": summary["surge_count"],
            "total_rpc_requests_used": prov["total_rpc_requests_used"],
            "osaka_drill_invocations": prov["osaka_drill_invocations"],
            "single_tx_count": summary["single_tx_count"],
            "dual_2tx_count": summary["dual_2tx_count"],
            "largest_single_tx_eth_wei": summary["largest_single_tx_eth_wei"],
            "smallest_dual_2tx_eth_wei": summary["smallest_dual_2tx_eth_wei"],
            "crossover_detected": summary["crossover_detected"],
            "monotonic_crossover": summary["monotonic_crossover"],
            "osaka_parity_evaluated": summary["osaka_parity_evaluated"],
            "osaka_parity_status": summary["osaka_parity_status"],
            "all_surges_winner_agreed": summary["all_surges_winner_agreed"],
            "all_surges_within_drift_threshold": summary["all_surges_within_drift_threshold"],
            "concentrate_bribe_on_final_tx": params["concentrate_bribe_on_final_tx"],
            "include_pbs_bundle_spec": params["include_pbs_bundle_spec"],
            "live_osaka_verified_block": live_osaka_verified_block,
            "live_osaka_drill_json": (
                None if live_osaka_drill_json_path is None else str(live_osaka_drill_json_path)
            ),
            "report_sha256": report["report_sha256"],
            "shadow_only": report["shadow_only"],
            "unsigned_only": report["unsigned_only"],
            "raw_signed_tx_present": report["raw_signed_tx_present"],
            "broadcast_attempted": report["broadcast_attempted"],
            "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
            "execution_eligible": report["execution_eligible"],
            "release_permitted": report["release_permitted"],
            "promotion_evaluated": report["promotion_evaluated"],
            "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
        }
        print(canonical_json(sweep_stdout).decode("utf-8"))
        return 0

    ws = report["window_summary"]
    dm = report["drift_metrics"]
    lt = report["latency_telemetry"]
    si = report["safety_invariants"]
    parity = report["osaka_anvil_parity"]
    stdout_payload: dict[str, Any] = {
        "schema": report["schema"],
        "output_json": str(args.output_json),
        "output_md": None if args.output_md is None else str(args.output_md),
        "monitor_capture_mode": report["provenance"]["monitor_capture_mode"],
        "sample_count": ws["sample_count"],
        "min_block_number": ws["min_block_number"],
        "max_block_number": ws["max_block_number"],
        "block_span": ws["block_span"],
        "total_capture_requests_used": ws["total_capture_requests_used"],
        "dual_2tx_selected_count": ws["dual_2tx_selected_count"],
        "dual_2tx_win_rate_bps": ws["dual_2tx_win_rate_bps"],
        "net_profit_drift_bps": dm["net_profit_wei"]["drift_bps"],
        "ekubo_share_drift_bps": dm["ekubo_share_bps"]["drift_bps"],
        "exchange_rate_regime_count": dm["exchange_rate_wad"]["regime_count"],
        "hotpath_only_sample_count": lt["hotpath_only_samples"]["sample_count"],
        "hotpath_total_compute_p50_us": (
            None
            if lt["hotpath_only_samples"]["total_compute_us"] is None
            else lt["hotpath_only_samples"]["total_compute_us"]["p50"]
        ),
        "all_safety_invariants_passed": si["all_safety_invariants_passed"],
        "osaka_parity_status": parity["parity_status"],
        "osaka_matched_blocks": parity["matched_block_count"],
        "live_osaka_verified_block": live_osaka_verified_block,
        "live_osaka_drill_json": (
            None if live_osaka_drill_json_path is None else str(live_osaka_drill_json_path)
        ),
        "report_sha256": report["report_sha256"],
        "shadow_only": report["shadow_only"],
        "unsigned_only": report["unsigned_only"],
        "raw_signed_tx_present": report["raw_signed_tx_present"],
        "broadcast_attempted": report["broadcast_attempted"],
        "rpc_cost_usd_micros": report["rpc_cost_usd_micros"],
        "execution_eligible": report["execution_eligible"],
        "release_permitted": report["release_permitted"],
        "promotion_evaluated": report["promotion_evaluated"],
        "counts_toward_direct_5bps_gate": report["counts_toward_direct_5bps_gate"],
    }
    if parity.get("parity_scope") == PARITY_SCOPE_SELECTED_ROUTE:
        stdout_payload["osaka_parity_scope"] = PARITY_SCOPE_SELECTED_ROUTE
        stdout_payload["osaka_all_matched_winner_agreed"] = parity["all_matched_winner_agreed"]
        stdout_payload["osaka_winner_agreement_count"] = parity["winner_agreement_count"]
    print(canonical_json(stdout_payload).decode("utf-8"))
    return 0


__all__ = [
    "CL_PROBE_CALLS_PER_BLOCK",
    "CROSSOVER_SWEEP_DISCLAIMER",
    "CROSSOVER_SWEEP_SCHEMA",
    "DEFAULT_LIVE_OSAKA_ANVIL_MODE",
    "DEFAULT_LIVE_OSAKA_BASE_FEES_GWEI",
    "DEFAULT_LIVE_OSAKA_DOCKER_IMAGE",
    "DEFAULT_LIVE_OSAKA_TIMEOUT_S",
    "DEFAULT_MONITOR_MAX_REQUESTS",
    "DEFAULT_POLL_INTERVAL_S",
    "DEFAULT_SURGE_ETH_STR",
    "LIVE_OSAKA_ANVIL_MODES",
    "MAX_LIVE_OSAKA_TIMEOUT_S",
    "MAX_POLLS_CAP",
    "MAX_POLL_INTERVAL_S",
    "MAX_SURGE_SWEEP_COUNT",
    "MIN_LIVE_OSAKA_TIMEOUT_S",
    "MIN_MONITOR_MAX_REQUESTS",
    "MIN_SURGE_SWEEP_COUNT",
    "MIN_SWEEP_MAX_REQUESTS",
    "PARITY_SCOPE_CHOICES",
    "TOTAL_CALLS_PER_BLOCK",
    "WSTETH_POOLS_CALLS_PER_BLOCK",
    "LiveMonitorFault",
    "LiveOsakaDrillRunner",
    "build_arg_parser",
    "build_dual_deep_2tx_crossover_sweep_report",
    "execute_cli",
    "fetch_latest_block_number_budgeted",
    "main",
    "parse_csv_nonneg_int_list",
    "parse_surge_sweep_eth",
    "render_dual_deep_2tx_crossover_sweep_markdown",
    "resolve_live_osaka_anvil_backend",
    "verify_dual_deep_2tx_crossover_sweep_report",
    "write_exclusive_canonical_json",
    "write_exclusive_markdown",
]


if __name__ == "__main__":
    raise SystemExit(main())
