#!/usr/bin/env python3
"""Aleph Linux x86_64 hardware stress test and free read-only live Base shadow validation.

Modes:
  --hardware-stress   100% offline, 0 RPC: verifies Linux CPU pinning (`os.sched_setaffinity`),
                      runs a 200-block fast/slow isolation stress test (unpinned vs pinned) under
                      concurrent Rust `ResidentPoolGraph.optimize_combo` mega-pack load, and runs
                      a 50-iteration resident vs stateless vs Python 0-wei differential benchmark.
  --live-base-shadow  Read-only live Base Denim 200 ms public-WS shadow window (USD 0). Every
                      WS/HTTP request is reserved on an original SQLite `RpcBudget` ledger first;
                      the first refusal or HTTP 429 stops the run one-shot.

Zero private keys, zero `.env` access, zero signing or broadcast.
All outputs carry `execution_eligible = False` and `release_permitted = False`.
"""

import argparse
import json
import os
import platform
import re
import ssl
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from queue import Empty, Full, Queue
from typing import Any

import certifi
import httpx
from eth_abi.abi import decode, encode
from websockets.sync.client import connect

from oasis_agent.execution.batch_bundle import (
    BaseValidityPredicate,
    BatchCycleIntent,
    CycleSpec,
    PrecheckGuardSpec,
    SwapLegSpec,
    encode_execute_batch_calldata,
)
from oasis_agent.execution.candidate_arbiter import (
    ArbiterCandidate,
    ArbiterLane,
    ArbiterPolicy,
    UnifiedCandidateArbiter,
)
from oasis_agent.fastpath.base_log_state import (
    BASE_CHAIN_ID,
    CONFIRM_LAG,
    BaseLogState,
    ClDepth,
    StreamHead,
    cl_interval_node,
    decode_stream_head,
    decode_stream_log,
    depth_node,
    depth_window,
    stream_topic_filter,
    topic_name,
)
from oasis_agent.fastpath.base_mixed_snapshot import address_roster
from oasis_agent.fastpath.bridge import FastpathBridge
from oasis_agent.fastpath.combo_optimizer import (
    ComboBatchReport,
    ComboOptimizeOptions,
    ComboRouteInput,
    ComboRouteStep,
    optimize_combo_routes_native,
    optimize_megapack,
    simulate_route_batch_native,
)
from oasis_agent.fastpath.conflict_graph import ConflictNode, build_conflict_graph
from oasis_agent.fastpath.dual_path_engine import (
    DualPathArbitrageEngine,
    DualPathConfig,
    MarketStateSnapshot,
    pin_current_thread_cpu,
)
from oasis_agent.fastpath.lifecycle_model import OpportunityLifecycleModel
from oasis_agent.fastpath.live_shadow_runner import (
    decode_aero_factory_fee_pips,
    decode_aero_get_reserves,
    decode_l1_fee_wei,
    decode_liquidity_word,
    decode_slipstream_fee_pips,
    decode_slot0_words,
)
from oasis_agent.fastpath.multicall_universe import (
    MULTICALL3,
    DiscoveredPool,
    _decode_aggregate3_results,
    _encode_aggregate3_calldata,
    _selector,
)
from oasis_agent.fastpath.numeraire import (
    DEFAULT_BASE_USDC_ADDRESS,
    DEFAULT_BASE_WETH_ADDRESS,
    derive_base_weth_usdc_price_book,
    rank_candidates_by_numeraire,
)
from oasis_agent.fastpath.pga_bidder import (
    PgaBidPolicy,
    PgaCompetitorPoint,
    calibrate_pga_ladder_from_w3000,
    select_optimal_pga_bid,
)
from oasis_agent.fastpath.pool_graph import CycleCandidate, PoolKind, PoolNode
from oasis_agent.fastpath.resident_graph import AnchorScan, GraphBlock, ResidentPoolGraph
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget

_REPO_ROOT = Path(__file__).resolve().parents[1]
_WS_URL = "wss://base-rpc.publicnode.com"
_HTTP_URLS = {
    "seed": "https://base-rpc.publicnode.com",
    "fee": "https://base-rpc.publicnode.com",
    "audit": "https://mainnet.base.org",
}
_DEFAULT_ROSTER = Path(
    "reports/research/base-resident-forward-20261123/run/multihop_replay/manifest.json"
)
_ORACLE = "0x420000000000000000000000000000000000000f"
_FAST_ACCOUNT = "0x" + "11" * 20
_SLOW_ACCOUNT = "0x" + "22" * 20
_EXECUTOR_ADDR = "0x" + "aa" * 20
_EXECUTOR_CODE_HASH = "0x" + "bb" * 32

_AUDIT_EVERY = 32
_FEE_EVERY = 8
_FULL_SCAN_EVERY = 20
_SETTLE_NS = 80_000_000
_TIP_WEI = 1_000_000
_BASE_GAS = 80_000
_CL_HOP_GAS = 420_000
_V2_HOP_GAS = 160_000
_HALF_WORDS = 1
_TICKS_PER_SIDE = 16
_MAX_DEPTH_TICKS = 8_000
_DEPTH_CHUNK = 1_400

_SLOT0 = _selector("slot0()")
_LIQ = _selector("liquidity()")
_FEE = _selector("fee()")
_SPACING = _selector("tickSpacing()")
_FEE_TIER = _selector("feeAmountTickSpacing(uint24)")
_RESERVES = _selector("getReserves()")
_BITMAP = _selector("tickBitmap(int16)")
_TICKS = _selector("ticks(int24)")
_GET_FEE = _selector("getFee(address,bool)")
_L1_FEE = _selector("getL1FeeUpperBound(uint256)")

_E18 = 10**18
_TOK_A = "0x" + "00" * 19 + "0a"
_TOK_B = "0x" + "00" * 19 + "0b"
_TOK_C = "0x" + "00" * 19 + "0c"
_POOL_1 = "0x" + "00" * 18 + "0101"
_POOL_2 = "0x" + "00" * 18 + "0102"
_POOL_3 = "0x" + "00" * 18 + "0103"
_POOL_4 = "0x" + "00" * 18 + "0104"
_POOL_5 = "0x" + "00" * 18 + "0105"


def build_live_shadow_policies(heads: int) -> tuple[BudgetPolicy, ...]:
    """Construct strict free-only RPC budget policies bounded by requested head count."""
    if type(heads) is not int or heads <= 0:
        raise ValueError("heads must be a positive integer")
    audit_limit = (heads // _AUDIT_EVERY + 2) * 3
    fee_limit = heads // _FEE_EVERY + 4
    return (
        BudgetPolicy("ws", 4, 0),
        BudgetPolicy("seed", 10, 250),
        BudgetPolicy("fee", fee_limit, 250),
        BudgetPolicy("audit", audit_limit, 250),
    )


def _nearest_rank_us(samples_ns: Sequence[int], percentile: int) -> int:
    if not samples_ns:
        return 0
    ordered = sorted(samples_ns)
    idx = (len(ordered) * percentile + 99) // 100 - 1
    clamped = max(0, min(idx, len(ordered) - 1))
    return ordered[clamped] // 1_000


def _stats_us(samples_ns: Sequence[int]) -> dict[str, int]:
    if not samples_ns:
        return {"min_us": 0, "p50_us": 0, "p95_us": 0, "p99_us": 0, "max_us": 0}
    return {
        "min_us": min(samples_ns) // 1_000,
        "p50_us": _nearest_rank_us(samples_ns, 50),
        "p95_us": _nearest_rank_us(samples_ns, 95),
        "p99_us": _nearest_rank_us(samples_ns, 99),
        "max_us": max(samples_ns) // 1_000,
    }


def _batch_outcomes_equal(a: ComboBatchReport, b: ComboBatchReport) -> bool:
    if (
        a.ordered_total_net_signed != b.ordered_total_net_signed
        or a.independent_total_net_signed != b.independent_total_net_signed
        or a.ordered_executed_count != b.ordered_executed_count
        or a.warm_pools_reused_total != b.warm_pools_reused_total
        or len(a.ordered_outcomes) != len(b.ordered_outcomes)
        or len(a.independent_outcomes) != len(b.independent_outcomes)
    ):
        return False
    for left, right in zip(a.ordered_outcomes, b.ordered_outcomes, strict=True):
        if (
            left.route_id != right.route_id
            or left.status != right.status
            or left.amount_out != right.amount_out
            or left.gross_profit_signed != right.gross_profit_signed
            or left.effective_cost != right.effective_cost
            or left.net_profit_signed != right.net_profit_signed
            or left.cold_pools_touched != right.cold_pools_touched
            or left.warm_pools_reused != right.warm_pools_reused
        ):
            return False
    return True


def _build_stress_fixture(
    block_number: int,
) -> tuple[tuple[PoolNode, ...], tuple[ComboRouteInput, ...]]:
    pools = (
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_1,
            kind=PoolKind.V2,
            token0=_TOK_A,
            token1=_TOK_B,
            decimals0=18,
            decimals1=18,
            fee_pips=3000,
            block_number=block_number,
            reserve0=100 * _E18,
            reserve1=150 * _E18,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_2,
            kind=PoolKind.V2,
            token0=_TOK_A,
            token1=_TOK_B,
            decimals0=18,
            decimals1=18,
            fee_pips=3000,
            block_number=block_number,
            reserve0=120 * _E18,
            reserve1=120 * _E18,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_3,
            kind=PoolKind.V2,
            token0=_TOK_A,
            token1=_TOK_B,
            decimals0=18,
            decimals1=18,
            fee_pips=3000,
            block_number=block_number,
            reserve0=140 * _E18,
            reserve1=130 * _E18,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_4,
            kind=PoolKind.AERODROME_STABLE,
            token0=_TOK_B,
            token1=_TOK_C,
            decimals0=18,
            decimals1=6,
            fee_pips=400,
            block_number=block_number,
            reserve0=500_000 * _E18,
            reserve1=510_000 * 10**6,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_POOL_5,
            kind=PoolKind.AERODROME_STABLE,
            token0=_TOK_A,
            token1=_TOK_C,
            decimals0=18,
            decimals1=6,
            fee_pips=400,
            block_number=block_number,
            reserve0=500_000 * _E18,
            reserve1=500_000 * 10**6,
        ),
    )
    common: dict[str, Any] = {
        "anchor_token": _TOK_A,
        "gas_cost_in_anchor": 10**15,
        "failure_cost_in_anchor": 10**14,
        "min_net_in_anchor": 1,
        "warm_pool_discount_in_anchor": 2 * 10**14,
        "base_tx_amortization_in_anchor": 5 * 10**14,
    }
    routes = (
        ComboRouteInput(
            route_id="r1_fwd_12",
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_B),
            ),
            amount_in=1 * _E18,
            **common,
        ),
        ComboRouteInput(
            route_id="r2_fwd_12_lg",
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_B),
            ),
            amount_in=3 * _E18,
            **common,
        ),
        ComboRouteInput(
            route_id="r3_rev_21",
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_2, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_B),
            ),
            amount_in=1 * _E18,
            **common,
        ),
        ComboRouteInput(
            route_id="r4_fwd_13",
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_3, _TOK_B),
            ),
            amount_in=1 * _E18,
            **common,
        ),
        ComboRouteInput(
            route_id="r5_mixed_stable",
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_4, _TOK_B),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_5, _TOK_C),
            ),
            amount_in=1 * _E18,
            **common,
        ),
        ComboRouteInput(
            route_id="r6_rev_31",
            steps=(
                ComboRouteStep(BASE_CHAIN_ID, _POOL_3, _TOK_A),
                ComboRouteStep(BASE_CHAIN_ID, _POOL_1, _TOK_B),
            ),
            amount_in=1 * _E18,
            **common,
        ),
    )
    return pools, routes


def _run_dual_path_stress_arm(
    *,
    block_count: int,
    pin_core: int | None,
    bridge: FastpathBridge,
    pools: tuple[PoolNode, ...],
    routes: tuple[ComboRouteInput, ...],
    options: ComboOptimizeOptions,
) -> dict[str, Any]:
    block = GraphBlock(
        chain_id=BASE_CHAIN_ID,
        block_number=63_623_165,
        block_hash="0x" + "11" * 32,
        parent_hash="0x" + "00" * 31 + "01",
    )
    with ResidentPoolGraph(block, pools, bridge=bridge) as rg:
        arbiter = UnifiedCandidateArbiter(
            ArbiterPolicy(
                global_cap_usd_micros=500_000_000,
                fast_lane_cap_usd_micros=250_000_000,
                slow_lane_cap_usd_micros=250_000_000,
            )
        )

        def fast_fn(
            snap: MarketStateSnapshot, _cancel: threading.Event
        ) -> tuple[ArbiterCandidate, ...]:
            rg.simulate_batch(block, routes[:2])
            return (
                ArbiterCandidate(
                    candidate_id=f"fast-{snap.epoch_id}",
                    lane=ArbiterLane.FAST,
                    chain_id=BASE_CHAIN_ID,
                    account=_FAST_ACCOUNT,
                    epoch_id=snap.epoch_id,
                    block_number=snap.block_number,
                    block_hash=snap.block_hash,
                    pools=frozenset({_POOL_1, _POOL_2}),
                    route_ids=("r1_fwd_12",),
                    anchor_token=_TOK_A,
                    principal_base_units=_E18 // 10,
                    capital_usd_micros=200_000_000,
                    net_profit_usd_micros=80_000,
                    ev_usd_micros=60_000,
                    revert_cost_usd_micros=5_000,
                    gas_limit=155_000,
                    priority_fee_per_gas_wei=1_000_000,
                ),
            )

        def slow_fn(
            snap: MarketStateSnapshot, cancel: threading.Event
        ) -> tuple[ArbiterCandidate, ...]:
            if cancel.is_set():
                return ()
            res = rg.optimize_combo(block, routes, options)
            if cancel.is_set() or not res.selected_route_ids:
                return ()
            return (
                ArbiterCandidate(
                    candidate_id=f"slow-{snap.epoch_id}",
                    lane=ArbiterLane.SLOW,
                    chain_id=BASE_CHAIN_ID,
                    account=_SLOW_ACCOUNT,
                    epoch_id=snap.epoch_id,
                    block_number=snap.block_number,
                    block_hash=snap.block_hash,
                    pools=frozenset({_POOL_1, _POOL_2, _POOL_4, _POOL_5}),
                    route_ids=res.selected_route_ids,
                    anchor_token=_TOK_A,
                    principal_base_units=_E18 // 10,
                    capital_usd_micros=200_000_000,
                    net_profit_usd_micros=150_000,
                    ev_usd_micros=120_000,
                    revert_cost_usd_micros=8_000,
                    gas_limit=249_363,
                    priority_fee_per_gas_wei=1_000_000,
                ),
            )

        cfg = DualPathConfig(
            fast_budget_ms=40,
            slow_budget_ms=160,
            slow_max_workers=2,
            pin_fast_cpu_core=pin_core,
            drop_stale_fast=True,
            cancel_slow_on_new_epoch=True,
        )
        with DualPathArbitrageEngine(fast_fn, slow_fn, arbiter, config=cfg) as engine:
            for i in range(1, block_count + 1):
                snap = MarketStateSnapshot(
                    chain_id=BASE_CHAIN_ID,
                    block_number=63_623_165 + i,
                    block_hash=f"0x{i:064x}",
                    parent_hash=f"0x{(i - 1):064x}",
                    timestamp_ms=1_700_000_000_000 + i * 200,
                    observed_ns=time.monotonic_ns(),
                    epoch_id=i,
                    pools=pools,
                    changed_pools=(_POOL_1,),
                    base_fee_per_gas=5_000_000,
                    l1_fee_wei=100_000_000_000,
                )
                engine.publish_snapshot(snap)
            time.sleep(0.05)
            tel = engine.telemetry()
            arb = arbiter.metrics()

    return {
        "pin_fast_cpu_core": pin_core,
        "blocks": block_count,
        "fast_latency_us": _stats_us(tel.fast_latencies_ns),
        "fast_deadline_drops": tel.fast_deadline_drops,
        "slow_completed": tel.slow_completed,
        "slow_cancelled_stale": tel.slow_cancelled_stale,
        "slow_dropped_superseded": tel.slow_dropped_superseded,
        "slow_promoted_over_fast": tel.slow_promoted_over_fast,
        "duplicate_bids_prevented": arb.duplicate_bids_prevented,
    }


def run_hardware_stress(
    *, out_dir: Path, blocks: int = 200, iterations: int = 50
) -> dict[str, Any]:
    """Run offline CPU-pinning, fast/slow isolation, and resident FFI parity stress tests."""
    bridge = FastpathBridge()
    caps = bridge.eval_json({"cmd": "graph_session_capabilities"}).get("capabilities", [])
    if "stateful_batch_simulation" not in caps or "combo_route_optimization" not in caps:
        raise RuntimeError(f"native oasis-core missing batch/combo capabilities: {caps}")

    cpu_pin_ok = pin_current_thread_cpu(0)
    get_aff = getattr(os, "sched_getaffinity", None)
    affinity_after = sorted(get_aff(0)) if get_aff is not None else []

    pools, routes = _build_stress_fixture(63_623_165)
    options = ComboOptimizeOptions(
        max_bundle_size=3,
        beam_width=8,
        max_evals=256,
        allow_conditional_negative_standalone=True,
        min_marginal_net=1,
    )

    block = GraphBlock(
        chain_id=BASE_CHAIN_ID,
        block_number=63_623_165,
        block_hash="0x" + "11" * 32,
        parent_hash="0x" + "00" * 31 + "01",
    )
    stateless_batch = simulate_route_batch_native(bridge, pools, routes)
    stateless_combo = optimize_combo_routes_native(bridge, pools, routes, options)
    py_combo = optimize_megapack(pools, routes, options)

    resident_wall_ns: list[int] = []
    resident_inner_ns: list[int] = []
    stateless_wall_ns: list[int] = []
    stateless_inner_ns: list[int] = []
    py_wall_ns: list[int] = []

    with ResidentPoolGraph(block, pools, bridge=bridge) as rg:
        resident_batch = rg.simulate_batch(block, routes)
        resident_combo = rg.optimize_combo(block, routes, options)
        batch_parity = _batch_outcomes_equal(resident_batch, stateless_batch)
        combo_parity = (
            resident_combo.selected_route_ids
            == stateless_combo.selected_route_ids
            == py_combo.selected_route_ids
            and _batch_outcomes_equal(resident_combo.ordered_report, stateless_combo.ordered_report)
            and _batch_outcomes_equal(resident_combo.ordered_report, py_combo.ordered_report)
        )
        if not batch_parity or not combo_parity:
            raise RuntimeError("Linux x86_64 Rust/Python differential parity check failed!")
        for _ in range(iterations):
            t0 = time.monotonic_ns()
            r_res = rg.optimize_combo(block, routes, options)
            resident_wall_ns.append(time.monotonic_ns() - t0)
            resident_inner_ns.append(r_res.elapsed_ns)

            t1 = time.monotonic_ns()
            s_res = optimize_combo_routes_native(bridge, pools, routes, options)
            stateless_wall_ns.append(time.monotonic_ns() - t1)
            stateless_inner_ns.append(s_res.elapsed_ns)

            t2 = time.monotonic_ns()
            optimize_megapack(pools, routes, options)
            py_wall_ns.append(time.monotonic_ns() - t2)

    unpinned_arm = _run_dual_path_stress_arm(
        block_count=blocks,
        pin_core=None,
        bridge=bridge,
        pools=pools,
        routes=routes,
        options=options,
    )
    pinned_arm = _run_dual_path_stress_arm(
        block_count=blocks,
        pin_core=0,
        bridge=bridge,
        pools=pools,
        routes=routes,
        options=options,
    )

    summary: dict[str, Any] = {
        "schema": "oasis.aleph-mev-validation.v1",
        "mode": "hardware_stress",
        "execution_eligible": False,
        "release_permitted": False,
        "usd": 0,
        "host": {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "cpu_count": os.cpu_count(),
            "cpu_pinning_supported": cpu_pin_ok,
            "affinity_after_pin_0": affinity_after,
            "native_lib": bridge.lib_path.name,
        },
        "ffi_benchmark": {
            "iterations": iterations,
            "resident_batch_zero_wei_parity": batch_parity,
            "combo_zero_wei_parity": combo_parity,
            "selected_route_ids": list(resident_combo.selected_route_ids),
            "incremental_net_signed": str(resident_combo.incremental_net_over_best_standalone),
            "resident_ffi_wall_us": _stats_us(resident_wall_ns),
            "resident_inner_us": _stats_us(resident_inner_ns),
            "stateless_ffi_wall_us": _stats_us(stateless_wall_ns),
            "stateless_inner_us": _stats_us(stateless_inner_ns),
            "python_ref_us": _stats_us(py_wall_ns),
        },
        "dual_path_isolation_stress": {
            "unpinned": unpinned_arm,
            "pinned_core_0": pinned_arm,
        },
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "summary.json"
    out_file.write_bytes(canonical_json(summary))
    return summary


class _LedgerLane:
    def __init__(
        self,
        root: Path,
        key: str,
        pol: tuple[BudgetPolicy, ...],
        client: httpx.Client,
        *,
        ledger_lock: threading.Lock | None = None,
    ) -> None:
        self.root, self.key, self.pol, self.client, self.count = root, key, pol, client, 0
        self._ledger_lock = ledger_lock if ledger_lock is not None else threading.Lock()
        self._count_lock = threading.Lock()

    def call(self, method: str, params: list[object]) -> object:
        with self._count_lock:
            self.count += 1
            call_id = self.count
        prefix = self.root / "rpc" / f"{self.key}-{call_id:03d}-{method}"
        # Serialize SQLite RpcBudget reservations across threads so the original ledger is intact.
        while True:
            with (
                self._ledger_lock,
                RpcBudget(
                    self.root / "original.sqlite3", self.pol, require_existing=True
                ) as budget,
            ):
                wait = budget.reserve(self.key, now_ms=time.time_ns() // 1_000_000)
            if not wait:
                break
            time.sleep(wait / 1000 + 0.001)
        body = canonical_json({"jsonrpc": "2.0", "id": call_id, "method": method, "params": params})
        prefix.with_suffix(".request").write_bytes(body)
        sent = time.monotonic_ns()
        reply = self.client.post(
            _HTTP_URLS[self.key], content=body, headers={"Content-Type": "application/json"}
        )
        raw = reply.content
        prefix.with_suffix(".response").write_bytes(raw)
        meta = {
            "status": reply.status_code,
            "sent_ns": sent,
            "received_ns": time.monotonic_ns(),
            "request_sha256": sha256_hex(body),
            "response_sha256": sha256_hex(raw),
        }
        prefix.with_suffix(".meta").write_bytes(canonical_json(meta))
        if reply.status_code != 200:
            raise RuntimeError(f"{self.key} HTTP refusal {reply.status_code}")
        env = json.loads(raw)
        if env.get("id") != call_id or "error" in env or "result" not in env:
            raise RuntimeError(f"{self.key} RPC refusal {env.get('error')}")
        return env["result"]


@dataclass(frozen=True, slots=True)
class _FeeSnapshot:
    block_height: int
    block_hash: str
    pool_fees: dict[str, int]
    l1_fee_wei: int
    base_fee_per_gas: int


@dataclass(frozen=True, slots=True)
class _FeeJob:
    height: int
    block_hash: str
    base_fee_per_gas: int


@dataclass(frozen=True, slots=True)
class _AuditJob:
    height: int
    block_hash: str
    confirmed_nodes: dict[str, PoolNode]


class _AsyncHttpLaneWorker:
    """Off-critical-path HTTP worker with bounded Queue(maxsize=4) and fee coalescing.

    - Coalesces/drops stale queued `fee` refresh jobs so slow HTTP never backs up the WS loop.
    - Propagates HTTP 429, RPC refusals, and audit mismatches one-shot via a fatal Event + slot.
    - Publishes refreshed pool fees, `l1_fee_wei`, and `base_fee_per_gas` atomically under lock.
    """

    def __init__(
        self,
        *,
        fee_fn: Callable[[_FeeJob], _FeeSnapshot],
        audit_fn: Callable[[_AuditJob], dict[str, Any]],
        max_queue_size: int = 4,
    ) -> None:
        if type(max_queue_size) is not int or max_queue_size <= 0:
            raise ValueError("max_queue_size must be a positive integer")
        self._fee_fn = fee_fn
        self._audit_fn = audit_fn
        self._queue: Queue[tuple[str, _AuditJob | None]] = Queue(maxsize=max_queue_size)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._fatal_event = threading.Event()
        self._fatal_error: str | None = None
        self._closed = False

        self._pending_fee_job: _FeeJob | None = None
        self._fee_marker_queued = False
        self._latest_fee_snapshot: _FeeSnapshot | None = None

        self._fee_refreshes = 0
        self._fee_coalesced = 0
        self._audit_checks = 0
        self._audit_mismatches = 0
        self._audits: list[dict[str, Any]] = []

        self._thread = threading.Thread(target=self._run, name="oasis-async-http-lane", daemon=True)
        self._thread.start()

    @property
    def fatal_event(self) -> threading.Event:
        return self._fatal_event

    @property
    def fault(self) -> str | None:
        with self._lock:
            return self._fatal_error

    def check_fault(self) -> None:
        """Fail closed immediately on the WS thread if any background job faulted."""
        if self._fatal_event.is_set():
            with self._lock:
                msg = self._fatal_error or "async HTTP lane worker faulted"
            raise RuntimeError(msg)

    def _record_fatal(self, message: str) -> None:
        with self._lock:
            if self._fatal_error is None:
                self._fatal_error = message
            self._fatal_event.set()
            self._stop.set()
            self._pending_fee_job = None
            self._fee_marker_queued = False

    def submit_fee(self, height: int, block_hash: str, base_fee_per_gas: int) -> bool:
        """Queue a fee/L1 refresh non-blockingly, coalescing any stale queued fee job."""
        job = _FeeJob(height=height, block_hash=block_hash, base_fee_per_gas=base_fee_per_gas)
        with self._lock:
            if self._fatal_event.is_set() or self._closed:
                return False
            if self._fee_marker_queued:
                self._pending_fee_job = job
                self._fee_coalesced += 1
                return True
            self._pending_fee_job = job
            try:
                self._queue.put_nowait(("fee", None))
                self._fee_marker_queued = True
            except Full:
                # Queue is full with audit/control work; coalesce cleanly without blocking WS.
                self._fee_coalesced += 1
            return True

    def submit_audit(
        self, height: int, block_hash: str, confirmed_nodes: dict[str, PoolNode]
    ) -> bool:
        """Queue a pinned state audit non-blockingly; overflow fails closed."""
        with self._lock:
            if self._fatal_event.is_set() or self._closed:
                return False
        job = _AuditJob(height=height, block_hash=block_hash, confirmed_nodes=dict(confirmed_nodes))
        try:
            self._queue.put_nowait(("audit", job))
        except Full:
            self._record_fatal("RuntimeError: async HTTP audit queue overflow")
            return False
        return True

    def latest_fee_snapshot(self) -> _FeeSnapshot | None:
        """Return the most recently published immutable fee snapshot without blocking."""
        with self._lock:
            return self._latest_fee_snapshot

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "background_fee_refreshes": self._fee_refreshes,
                "background_fee_coalesced": self._fee_coalesced,
                "background_audit_checks": self._audit_checks,
                "audit_mismatches": self._audit_mismatches,
                "audits": list(self._audits),
                "async_http_worker_fault": self._fatal_error,
            }

    def _run_fee_if_pending(self) -> None:
        with self._lock:
            job = self._pending_fee_job
            self._pending_fee_job = None
            self._fee_marker_queued = False
        if job is None or self._fatal_event.is_set():
            return
        snapshot = self._fee_fn(job)
        with self._lock:
            self._latest_fee_snapshot = snapshot
            self._fee_refreshes += 1

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                kind, payload = self._queue.get(timeout=0.05)
            except Empty:
                # Pick up any fee job that was coalesced while queue was temporarily full.
                try:
                    self._run_fee_if_pending()
                except Exception as exc:  # noqa: BLE001
                    self._record_fatal(f"{type(exc).__name__}: {exc}")
                    return
                continue

            if self._stop.is_set() or self._fatal_event.is_set():
                return

            try:
                if kind == "fee":
                    self._run_fee_if_pending()
                elif kind == "audit" and payload is not None:
                    record = self._audit_fn(payload)
                    mismatched = record.get("mismatched", [])
                    with self._lock:
                        self._audits.append(record)
                        self._audit_checks += 1
                        self._audit_mismatches += len(mismatched)
                    if mismatched:
                        self._record_fatal(
                            f"RuntimeError: audit mismatch at {payload.height}: {mismatched[:5]}"
                        )
                        return
            except Exception as exc:  # noqa: BLE001
                self._record_fatal(f"{type(exc).__name__}: {exc}")
                return

    def close(self, timeout: float = 3.0) -> None:
        with self._lock:
            self._closed = True
            self._stop.set()
        self._thread.join(timeout=timeout)


def _fields(node: PoolNode) -> dict[str, object]:
    return {name: getattr(node, name) for name in node.__dataclass_fields__}


def _load_roster(roster_path: Path) -> tuple[DiscoveredPool, ...]:
    raw = json.loads(roster_path.read_bytes())
    specs_raw = raw["pool_specs"]
    if len(specs_raw) <= 58:
        return address_roster(specs_raw)
    base = address_roster(specs_raw[:58])
    extra = tuple(
        DiscoveredPool(
            pool_id=row["pool_id"],
            label=row["label"],
            venue=row["venue"],
            kind=PoolKind(row["kind"]),
            token0=row["token0"],
            token1=row["token1"],
            decimals0=row["decimals0"],
            decimals1=row["decimals1"],
            fixed_fee_pips=row["fixed_fee_pips"],
            tick_spacing=row["tick_spacing"],
            factory=row["factory"],
            reserve0=row["reserve0"],
            reserve1=row["reserve1"],
        )
        for row in specs_raw[58:]
    )
    return base + extra


def _multicall(
    lane: _LedgerLane, calls: list[tuple[str, bool, bytes]], block_hash: str
) -> list[bytes]:
    pin = {"blockHash": block_hash, "requireCanonical": True}
    raw = lane.call(
        "eth_call", [{"to": MULTICALL3, "data": _encode_aggregate3_calldata(calls)}, pin]
    )
    if not isinstance(raw, str) or not re.fullmatch(r"0x(?:[0-9a-fA-F]{2})+", raw):
        raise ValueError("invalid aggregate3 RPC byte string")
    results = _decode_aggregate3_results(bytes.fromhex(raw[2:]), len(calls))
    if not all(ok for ok, _ in results):
        raise RuntimeError("pinned Multicall had a failed subcall")
    return [data for _, data in results]


def _pinned_read(
    lane: _LedgerLane, specs: tuple[DiscoveredPool, ...], block_hash: str, height: int
) -> tuple[dict[str, PoolNode], dict[str, int | None], int]:
    calls: list[tuple[str, bool, bytes]] = [
        (_ORACLE, False, bytes.fromhex(_L1_FEE[2:]) + encode(["uint256"], [600])),
        (MULTICALL3, False, bytes.fromhex(_selector("getChainId()")[2:])),
    ]
    slices = []
    for spec in specs:
        start = len(calls)
        if spec.kind in (PoolKind.V3, PoolKind.SLIPSTREAM):
            calls.extend(
                (spec.pool_id, False, bytes.fromhex(sel[2:]))
                for sel in (_SLOT0, _LIQ, _FEE, _SPACING)
            )
            if spec.kind == PoolKind.V3:
                tier = bytes.fromhex(_FEE_TIER[2:]) + encode(["uint24"], [spec.fixed_fee_pips])
                calls.append((spec.factory, False, tier))
        else:
            calls.append((spec.pool_id, False, bytes.fromhex(_RESERVES[2:])))
            fee_cd = bytes.fromhex(_GET_FEE[2:]) + encode(
                ["address", "bool"], [spec.pool_id, False]
            )
            calls.append((spec.factory, False, fee_cd))
        slices.append((spec, start))
    results = _multicall(lane, calls, block_hash)
    if int.from_bytes(results[1], "big") != BASE_CHAIN_ID:
        raise RuntimeError("pinned read chain mismatch")
    l1_fee = decode_l1_fee_wei(results[0])
    nodes: dict[str, PoolNode] = {}
    spacings: dict[str, int | None] = {}
    for spec, start in slices:
        base = PoolNode(
            BASE_CHAIN_ID,
            spec.pool_id,
            spec.kind,
            spec.token0,
            spec.token1,
            spec.decimals0,
            spec.decimals1,
            1,
            height,
        )
        if spec.kind in (PoolKind.V3, PoolKind.SLIPSTREAM):
            sqrt_p, tick = decode_slot0_words(results[start])
            raw_liq = results[start + 1]
            liq = 0 if len(raw_liq) == 32 and not any(raw_liq) else decode_liquidity_word(raw_liq)
            fee = decode_slipstream_fee_pips(results[start + 2])
            (spacing,) = decode(["int24"], results[start + 3])
            if spec.kind == PoolKind.V3:
                (tier_spacing,) = decode(["int24"], results[start + 4])
                if fee != spec.fixed_fee_pips or tier_spacing != spacing:
                    raise RuntimeError(f"{spec.label} fee tier disagrees with its factory")
            node = cl_interval_node(
                PoolNode(**{**_fields(base), "fee_pips": fee}),
                sqrt_price_x96=sqrt_p,
                tick=tick,
                liquidity=liq,
                spacing=spacing,
                height=height,
            )
            spacings[spec.pool_id] = spacing
        else:
            r0, r1, _ = decode_aero_get_reserves(results[start])
            fee = decode_aero_factory_fee_pips(results[start + 1])
            node = PoolNode(**{**_fields(base), "fee_pips": fee, "reserve0": r0, "reserve1": r1})
            spacings[spec.pool_id] = None
        nodes[spec.pool_id] = node
    return nodes, spacings, l1_fee


def _depth_read(
    lane: _LedgerLane,
    nodes: dict[str, PoolNode],
    spacings: dict[str, int | None],
    block_hash: str,
) -> dict[str, ClDepth]:
    v3_types = ["uint128", "int128", "uint256", "uint256", "int56", "uint160", "uint32", "bool"]
    slip_types = [
        "uint128",
        "int128",
        "int128",
        "uint256",
        "uint256",
        "uint256",
        "int56",
        "uint160",
        "uint32",
        "bool",
    ]
    windows = {}
    calls: list[tuple[str, bool, bytes]] = []
    for key, node in nodes.items():
        spacing = spacings[key]
        if spacing is None or node.tick is None:
            continue
        lower, upper, words = depth_window(node.tick, spacing, _HALF_WORDS)
        windows[key] = (spacing, lower, upper, words, len(calls))
        calls.extend(
            (key, False, bytes.fromhex(_BITMAP[2:]) + encode(["int16"], [w])) for w in words
        )
    bitmaps = _multicall(lane, calls, block_hash)
    tick_calls: list[tuple[str, bool, bytes]] = []
    owners: list[tuple[str, int]] = []
    bounded = {}
    for key, (spacing, lower, upper, words, start) in windows.items():
        initialized = []
        for offset, word in enumerate(words):
            bits = int.from_bytes(bitmaps[start + offset], "big")
            while bits:
                bit = (bits & -bits).bit_length() - 1
                bits &= bits - 1
                initialized.append((word * 256 + bit) * spacing)
        tick = nodes[key].tick
        if tick is None:
            raise ValueError("initialized tick coverage requires a current tick")
        below = [t for t in initialized if t <= tick][-(_TICKS_PER_SIDE + 1) :]
        above = [t for t in initialized if t > tick][: _TICKS_PER_SIDE + 1]
        low = below[0] if len(below) > _TICKS_PER_SIDE else lower
        high = above[-1] if len(above) > _TICKS_PER_SIDE else upper
        bounded[key] = (spacing, low, high)
        for t in initialized:
            if low < t < high:
                owners.append((key, t))
                tick_calls.append((key, False, bytes.fromhex(_TICKS[2:]) + encode(["int24"], [t])))
    if len(tick_calls) > _MAX_DEPTH_TICKS:
        raise RuntimeError(f"depth read would need {len(tick_calls)} tick calls")
    values: list[bytes] = []
    for start in range(0, len(tick_calls), _DEPTH_CHUNK):
        values.extend(_multicall(lane, tick_calls[start : start + _DEPTH_CHUNK], block_hash))
    nets: dict[str, dict[int, int]] = {key: {} for key in windows}
    for (key, tick), raw in zip(owners, values, strict=True):
        types = v3_types if nodes[key].kind == PoolKind.V3 else slip_types
        gross, net, *_, initialized = decode(types, raw)
        if not initialized or gross <= 0 or abs(net) > gross:
            raise RuntimeError("bitmap marks an uninitialized or inconsistent tick")
        nets[key][tick] = net
    return {
        key: ClDepth(spacing, low, high, nets[key]) for key, (spacing, low, high) in bounded.items()
    }


def _fee_read(
    lane: _LedgerLane, specs: tuple[DiscoveredPool, ...], block_hash: str
) -> dict[str, int]:
    cl = [spec for spec in specs if spec.kind in (PoolKind.V3, PoolKind.SLIPSTREAM)]
    calls = [(spec.pool_id, False, bytes.fromhex(_FEE[2:])) for spec in cl]
    results = _multicall(lane, calls, block_hash)
    return {
        spec.pool_id: decode_slipstream_fee_pips(data)
        for spec, data in zip(cl, results, strict=True)
    }


def _fee_and_l1_read(
    lane: _LedgerLane, specs: tuple[DiscoveredPool, ...], block_hash: str
) -> tuple[dict[str, int], int]:
    """Fetch dynamic CL pool fees and L1 upper-bound fee in a single pinned Multicall3 call."""
    cl = [spec for spec in specs if spec.kind in (PoolKind.V3, PoolKind.SLIPSTREAM)]
    calls: list[tuple[str, bool, bytes]] = [
        (_ORACLE, False, bytes.fromhex(_L1_FEE[2:]) + encode(["uint256"], [600])),
    ]
    calls.extend((spec.pool_id, False, bytes.fromhex(_FEE[2:])) for spec in cl)
    results = _multicall(lane, calls, block_hash)
    l1_fee = decode_l1_fee_wei(results[0])
    pool_fees = {
        spec.pool_id: decode_slipstream_fee_pips(data)
        for spec, data in zip(cl, results[1:], strict=True)
    }
    return pool_fees, l1_fee


def _price_key(node: PoolNode) -> tuple[object, ...]:
    return (node.reserve0, node.reserve1, node.sqrt_price_x96, node.tick, node.liquidity)


def _model_key(node: PoolNode) -> tuple[object, ...]:
    return (
        node.fee_pips,
        node.reserve0,
        node.reserve1,
        node.sqrt_price_x96,
        node.tick,
        node.liquidity,
        node.ticks,
    )


def _stream_base(
    root: Path,
    pol: tuple[BudgetPolicy, ...],
    out: Queue[Any],
    stop: threading.Event,
    ledger_lock: threading.Lock,
) -> None:
    frames = (root / "frames.jsonl").open("xb")
    try:
        with (
            ledger_lock,
            RpcBudget(root / "original.sqlite3", pol, require_existing=True) as budget,
        ):
            for _ in range(3):
                if budget.reserve("ws", now_ms=time.time_ns() // 1_000_000):
                    raise RuntimeError("ws budget pacing")
        with connect(
            _WS_URL,
            proxy=None,
            ssl=ssl.create_default_context(cafile=certifi.where()),
            open_timeout=10,
            close_timeout=2,
            max_size=4 << 20,
            compression=None,
            ping_interval=None,
        ) as ws:
            ws.send(
                canonical_json(
                    {"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["newHeads"]}
                )
            )
            ws.send(
                canonical_json(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "eth_subscribe",
                        "params": ["logs", stream_topic_filter()],
                    }
                )
            )
            roles: dict[str, str] = {}
            while not stop.is_set():
                try:
                    raw = ws.recv(timeout=8)
                except TimeoutError:
                    raise RuntimeError("ws receive deadline") from None
                now = time.monotonic_ns()
                data = raw if isinstance(raw, bytes) else raw.encode()
                frames.write(canonical_json({"mono_ns": now, "frame": data.decode()}) + b"\n")
                frames.flush()
                msg = json.loads(data)
                if "id" in msg:
                    if "error" in msg:
                        raise RuntimeError(f"subscription refused {msg['error']}")
                    roles[msg["result"]] = "head" if msg["id"] == 1 else "log"
                    continue
                params = msg["params"]
                out.put((roles[params["subscription"]], params["result"], now))
    except Exception as exc:  # noqa: BLE001
        out.put(("error", f"{type(exc).__name__}: {exc}", time.monotonic_ns()))
    finally:
        frames.close()


def _make_anchors(
    eth_micro_usdc: int,
    head: StreamHead,
    l1_fee: int,
    *,
    max_hops: int,
    changed: tuple[str, ...] | None,
) -> tuple[AnchorScan, ...]:
    wei = head.base_fee_per_gas + _TIP_WEI

    def usdc_conv(x: int) -> int:
        return (x * eth_micro_usdc + _E18 - 1) // _E18

    def anchor(token: str, low: int, high: int, conv: Any) -> AnchorScan:
        return AnchorScan(
            token,
            low,
            high,
            gas_cost_in_base=conv(_BASE_GAS * wei),
            l1_fee_in_base=conv(l1_fee),
            cl_hop_gas_cost_in_base=conv(_CL_HOP_GAS * wei),
            v2_hop_gas_cost_in_base=conv(_V2_HOP_GAS * wei),
            max_hops=max_hops,
            changed_pools=changed,
        )

    return (
        anchor(DEFAULT_BASE_WETH_ADDRESS, 10**15, 10**18, lambda x: x),
        anchor(DEFAULT_BASE_USDC_ADDRESS, 5_000_000, 2_000_000_000, usdc_conv),
    )


def _encode_shadow_intent(
    *,
    cand: CycleCandidate,
    pools_by_id: dict[str, PoolNode],
    block_number: int,
    timestamp_ms: int,
    nonce: int,
    validity_block_offset: int = 1,
) -> str:
    legs: list[SwapLegSpec] = []
    for hop in cand.hops:
        pool = pools_by_id[hop.pool_id.lower()]
        zfo = hop.token_in.lower() == pool.token0.lower()
        legs.append(
            SwapLegSpec(
                pool=hop.pool_id,
                token_in=hop.token_in,
                token_out=hop.token_out,
                zero_for_one=zfo,
                sqrt_price_limit_x96=0,
                v2_fee_bps=(pool.fee_pips // 100)
                if pool.kind in (PoolKind.V2, PoolKind.AERODROME_STABLE)
                else 0,
            )
        )
    intent = BatchCycleIntent(
        chain_id=BASE_CHAIN_ID,
        executor_address=_EXECUTOR_ADDR,
        executor_code_hash=_EXECUTOR_CODE_HASH,
        nonce=nonce,
        deadline=(timestamp_ms // 1000) + 12,
        profit_token=cand.base_token,
        min_net_profit=max(0, cand.net_profit),
        guard=PrecheckGuardSpec(pool="0x" + "00" * 20),
        cycles=(CycleSpec(initial_amount=cand.optimal_amount_in, legs=tuple(legs)),),
        validity=BaseValidityPredicate(block_number_max=block_number + validity_block_offset),
    )
    _, digest = encode_execute_batch_calldata(intent)
    return digest


def _encode_megapack_shadow_intent(
    *,
    cycles: tuple[CycleSpec, ...],
    profit_token: str,
    min_net_profit: int,
    block_number: int,
    timestamp_ms: int,
    nonce: int,
    validity_block_offset: int = 2,
) -> str:
    intent = BatchCycleIntent(
        chain_id=BASE_CHAIN_ID,
        executor_address=_EXECUTOR_ADDR,
        executor_code_hash=_EXECUTOR_CODE_HASH,
        nonce=nonce,
        deadline=(timestamp_ms // 1000) + 12,
        profit_token=profit_token,
        min_net_profit=max(0, min_net_profit),
        guard=PrecheckGuardSpec(pool="0x" + "00" * 20),
        cycles=cycles,
        validity=BaseValidityPredicate(block_number_max=block_number + validity_block_offset),
    )
    _, digest = encode_execute_batch_calldata(intent)
    return digest


def _cycle_spec_from_hops(
    amount_in: int,
    hops: Sequence[Any],
    pools_by_id: dict[str, PoolNode],
) -> CycleSpec:
    legs: list[SwapLegSpec] = []
    for hop in hops:
        pool = pools_by_id[hop.pool_id.lower()]
        zfo = hop.token_in.lower() == pool.token0.lower()
        legs.append(
            SwapLegSpec(
                pool=hop.pool_id,
                token_in=hop.token_in,
                token_out=hop.token_out,
                zero_for_one=zfo,
                sqrt_price_limit_x96=0,
                v2_fee_bps=(pool.fee_pips // 100)
                if pool.kind in (PoolKind.V2, PoolKind.AERODROME_STABLE)
                else 0,
            )
        )
    return CycleSpec(initial_amount=amount_in, legs=tuple(legs))


class _ShadowObservingArbiter:
    """Forwards to UnifiedCandidateArbiter and records encoded calldata on acceptance."""

    def __init__(self, inner: UnifiedCandidateArbiter) -> None:
        self._inner = inner
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[tuple[CycleSpec, ...], str, int, int, int]] = {}
        self._nonce = 0
        self.shadow_intents_encoded = 0
        self.encoded_digests: list[str] = []

    def register_pending(
        self,
        candidate_id: str,
        *,
        cycles: tuple[CycleSpec, ...],
        profit_token: str,
        min_net_profit: int,
        block_number: int,
        timestamp_ms: int,
    ) -> None:
        with self._lock:
            self._pending[candidate_id] = (
                cycles,
                profit_token,
                min_net_profit,
                block_number,
                timestamp_ms,
            )

    def submit_candidate(self, candidate: ArbiterCandidate, *, current_epoch: int) -> Any:
        decision = self._inner.submit_candidate(candidate, current_epoch=current_epoch)
        with self._lock:
            spec = self._pending.pop(candidate.candidate_id, None)
            if decision.accepted and spec is not None:
                cycles, profit_token, min_net_profit, block_number, timestamp_ms = spec
                self._nonce += 1
                nonce = self._nonce
                digest = _encode_megapack_shadow_intent(
                    cycles=cycles,
                    profit_token=profit_token,
                    min_net_profit=min_net_profit,
                    block_number=block_number,
                    timestamp_ms=timestamp_ms,
                    nonce=nonce,
                    validity_block_offset=2,
                )
                self.shadow_intents_encoded += 1
                self.encoded_digests.append(digest)
        return decision


def run_live_base_shadow(
    *,
    out_dir: Path,
    roster_path: Path,
    heads: int,
    pga_fills_path: Path | None,
) -> dict[str, Any]:
    """Run a bounded free-only live Base Denim 200 ms shadow validation window on Aleph."""
    if out_dir.exists() and any(out_dir.iterdir()):
        raise FileExistsError(f"output directory must be empty/new: {out_dir}")
    (out_dir / "rpc").mkdir(parents=True, exist_ok=True)
    pol = build_live_shadow_policies(heads)
    with RpcBudget(out_dir / "original.sqlite3", pol):
        pass

    specs = _load_roster(roster_path)
    ladder: tuple[PgaCompetitorPoint, ...] = ()
    if pga_fills_path is not None and pga_fills_path.is_file():
        ladder = calibrate_pga_ladder_from_w3000(pga_fills_path)
    bid_policy = PgaBidPolicy(
        max_bid_share_ppm=500_000,
        max_priority_fee_wei=50_000_000,
        min_priority_fee_wei=1_000_000,
        min_ev_usd_micros=1,
        early_abort_gas=63_111,
        deep_revert_gas=374_448,
        early_abort_guard_enabled=True,
    )
    lifecycle = OpportunityLifecycleModel()
    arbiter = UnifiedCandidateArbiter(
        ArbiterPolicy(
            global_cap_usd_micros=500_000_000,
            fast_lane_cap_usd_micros=250_000_000,
            slow_lane_cap_usd_micros=250_000_000,
        ),
        db_path=out_dir / "arbiter.sqlite3",
    )

    plan = {
        "schema": "oasis.aleph-mev-validation.v1",
        "mode": "live_base_shadow",
        "chain_id": BASE_CHAIN_ID,
        "usd": 0,
        "execution_eligible": False,
        "release_permitted": False,
        "ws": _WS_URL,
        "http": _HTTP_URLS,
        "heads": heads,
        "pools": len(specs),
        "roster": str(roster_path),
        "roster_sha256": sha256_hex(roster_path.read_bytes()),
        "driver_sha256": sha256_hex(Path(__file__).read_bytes()),
        "budgets": {p.source: p.max_requests for p in pol},
        "pga_ladder_points": len(ladder),
    }
    (out_dir / "plan.json").write_bytes(canonical_json(plan))

    ledger_lock = threading.Lock()
    events: Queue[Any] = Queue()
    stop = threading.Event()
    ws_thread = threading.Thread(
        target=_stream_base, args=(out_dir, pol, events, stop, ledger_lock), daemon=True
    )
    ws_thread.start()

    fault: str | None = None
    first_scan_before_child = 0
    first_scan_total = 0
    fast_latencies_ns: list[int] = []
    slow_latencies_ns: list[int] = []
    p0_candidates_valued = 0
    p0_winner_inversions = 0
    p2_components_total = 0
    p2_conflicts_total = 0
    pga_quotes_count = 0
    tracked_logs_topic: Counter[str] = Counter()
    confirmed_blocks = 0
    first_height: int | None = None
    last_height: int | None = None
    child_ns: dict[int, int] = {}
    first_scan_done_ns: dict[int, int] = {}
    head_base_fees: dict[int, int] = {}
    epoch_counter = 0
    metrics_lock = threading.Lock()
    slow_fault_holder: list[str] = []
    http_stats: dict[str, Any] = {
        "background_fee_refreshes": 0,
        "background_fee_coalesced": 0,
        "background_audit_checks": 0,
        "audit_mismatches": 0,
        "audits": [],
        "async_http_worker_fault": None,
    }
    slow_lane_completed = 0
    slow_lane_cancelled_stale = 0
    shadow_observer = _ShadowObservingArbiter(arbiter)

    with httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
        seed_lane = _LedgerLane(out_dir, "seed", pol, client, ledger_lock=ledger_lock)
        fee_lane = _LedgerLane(out_dir, "fee", pol, client, ledger_lock=ledger_lock)
        audit_lane = _LedgerLane(out_dir, "audit", pol, client, ledger_lock=ledger_lock)
        fast_graph: ResidentPoolGraph | None = None
        slow_graph: ResidentPoolGraph | None = None
        http_worker: _AsyncHttpLaneWorker | None = None
        try:
            kind, first, received = events.get(timeout=15)
            while kind != "head":
                if kind == "error":
                    raise RuntimeError(first)
                kind, first, received = events.get(timeout=15)
            seed_head = decode_stream_head(first, received)
            head_base_fees[seed_head.height] = seed_head.base_fee_per_gas
            nodes, spacings, l1_fee = _pinned_read(
                seed_lane, specs, seed_head.block_hash, seed_head.height
            )
            depths = _depth_read(seed_lane, nodes, spacings, seed_head.block_hash)
            for key, depth in depths.items():
                n = nodes[key]
                if n.sqrt_price_x96 is None or n.tick is None or n.liquidity is None:
                    raise ValueError("incomplete concentrated liquidity state")
                nodes[key] = depth_node(
                    n,
                    sqrt_price_x96=n.sqrt_price_x96,
                    tick=n.tick,
                    liquidity=n.liquidity,
                    depth=depth,
                    height=seed_head.height,
                )
            state = BaseLogState(
                seed_head.height,
                seed_head.block_hash,
                tuple(nodes.values()),
                spacings,
                history=64,
                depths=depths,
            )
            seed_block = GraphBlock(
                BASE_CHAIN_ID, seed_head.height, seed_head.block_hash, seed_head.parent_hash
            )
            # Dedicated ResidentPoolGraph per lane avoids RLock contention between fast and slow.
            fast_graph = ResidentPoolGraph(seed_block, tuple(nodes.values()))
            slow_graph = ResidentPoolGraph(seed_block, tuple(nodes.values()))
            fast_state: dict[str, Any] = {
                "block": seed_block,
                "nodes": dict(nodes),
                "last_full": -(1 << 62),
            }
            slow_state: dict[str, Any] = {
                "block": seed_block,
                "nodes": dict(nodes),
            }
            seed_fees = {k: n.fee_pips for k, n in nodes.items()}
            current_fees = dict(seed_fees)
            current_l1_fee = l1_fee
            first_height = seed_head.height
            last_height = seed_head.height

            def _do_fee_refresh(job: _FeeJob) -> _FeeSnapshot:
                fresh_fees, fresh_l1 = _fee_and_l1_read(fee_lane, specs, job.block_hash)
                return _FeeSnapshot(
                    block_height=job.height,
                    block_hash=job.block_hash,
                    pool_fees=fresh_fees,
                    l1_fee_wei=fresh_l1,
                    base_fee_per_gas=job.base_fee_per_gas,
                )

            def _do_audit(job: _AuditJob) -> dict[str, Any]:
                aud_nodes, _, _ = _pinned_read(audit_lane, specs, job.block_hash, job.height)
                mismatched = [
                    k
                    for k in aud_nodes
                    if _price_key(aud_nodes[k]) != _price_key(job.confirmed_nodes[k])
                ]
                return {
                    "height": job.height,
                    "block_hash": job.block_hash,
                    "pools": len(aud_nodes),
                    "mismatched": mismatched,
                }

            http_worker = _AsyncHttpLaneWorker(
                fee_fn=_do_fee_refresh,
                audit_fn=_do_audit,
                max_queue_size=4,
            )

            combo_options = ComboOptimizeOptions(
                max_bundle_size=3,
                beam_width=8,
                max_evals=256,
                allow_conditional_negative_standalone=True,
                min_marginal_net=1,
            )

            def _sync_lane_graph(
                lane_graph: ResidentPoolGraph,
                lane_state: dict[str, Any],
                snap: MarketStateSnapshot,
            ) -> GraphBlock:
                gblock = GraphBlock(
                    BASE_CHAIN_ID, snap.block_number, snap.block_hash, snap.parent_hash
                )
                prev_block: GraphBlock = lane_state["block"]
                view_map = {p.pool_id: p for p in snap.pools}
                prev_nodes: dict[str, PoolNode] = lane_state["nodes"]
                if (
                    prev_block.block_number == gblock.block_number - 1
                    and prev_block.block_hash == gblock.parent_hash
                ):
                    changed_nodes = [
                        n for k, n in view_map.items() if _model_key(prev_nodes[k]) != _model_key(n)
                    ]
                    lane_graph.advance(gblock, changed_nodes)
                else:
                    lane_graph.replace(gblock, snap.pools)
                lane_state["block"] = gblock
                lane_state["nodes"] = view_map
                return gblock

            def fast_lane_fn(
                snap: MarketStateSnapshot, cancel: threading.Event
            ) -> tuple[ArbiterCandidate, ...]:
                nonlocal p0_candidates_valued, p0_winner_inversions
                nonlocal p2_components_total, p2_conflicts_total, pga_quotes_count
                if fast_graph is None:
                    raise ValueError("fast pool graph is unavailable")
                if cancel.is_set():
                    return ()
                t_scan0 = time.monotonic_ns()
                gblock = _sync_lane_graph(fast_graph, fast_state, snap)
                use_full = snap.block_number - fast_state["last_full"] >= _FULL_SCAN_EVERY
                changed_ids = None if use_full else snap.changed_pools
                if use_full:
                    fast_state["last_full"] = snap.block_number

                price_book = derive_base_weth_usdc_price_book(
                    snap.pools,
                    block_number=snap.block_number,
                    timestamp_ms=snap.timestamp_ms,
                )
                eth_rate = price_book.get_rate(
                    BASE_CHAIN_ID,
                    DEFAULT_BASE_WETH_ADDRESS,
                    as_of_ms=snap.timestamp_ms,
                )
                eth_micro = eth_rate.rate_numerator
                pseudo_head = StreamHead(
                    height=snap.block_number,
                    block_hash=snap.block_hash,
                    parent_hash=snap.parent_hash,
                    timestamp_ms=snap.timestamp_ms,
                    base_fee_per_gas=snap.base_fee_per_gas,
                    logs_bloom=0,
                    received_ns=snap.observed_ns,
                )
                fast_anchors = _make_anchors(
                    eth_micro, pseudo_head, snap.l1_fee_wei, max_hops=2, changed=changed_ids
                )
                fast_reports = fast_graph.scan(gblock, fast_anchors)
                scan_done = time.monotonic_ns()
                with metrics_lock:
                    fast_latencies_ns.append(scan_done - t_scan0)
                    if snap.block_number not in first_scan_done_ns:
                        first_scan_done_ns[snap.block_number] = scan_done

                all_cands = tuple(
                    c for rep in fast_reports for c in rep.candidates if c.net_profit > 0
                )
                if not all_cands:
                    return ()

                valued = rank_candidates_by_numeraire(
                    all_cands, price_book, as_of_ms=snap.timestamp_ms
                )
                naive_top = max(all_cands, key=lambda c: c.net_profit)
                inverted = valued[0].candidate.base_token != naive_top.base_token or tuple(
                    h.pool_id for h in valued[0].candidate.hops
                ) != tuple(h.pool_id for h in naive_top.hops)
                c_nodes = tuple(
                    ConflictNode(
                        candidate_id=f"{snap.block_number}:{idx}",
                        route_key=v.route_key,
                        anchor_token=v.candidate.base_token,
                        pool_ids=frozenset(h.pool_id for h in v.candidate.hops),
                        hop_count=len(v.candidate.hops),
                        net_profit_usd_micros=v.net_profit_usd_micros,
                        ev_usd_micros=v.net_profit_usd_micros,
                    )
                    for idx, v in enumerate(valued)
                )
                cg = build_conflict_graph(c_nodes)
                with metrics_lock:
                    p0_candidates_valued += len(valued)
                    if inverted:
                        p0_winner_inversions += 1
                    p2_components_total += cg.component_count
                    p2_conflicts_total += cg.total_edges

                top = valued[0]
                ev_bd = lifecycle.compute_expected_value(
                    p_win_ppm=500_000,
                    p_revert_ppm=500_000,
                    win_net_usd_micros=top.net_profit_usd_micros,
                    revert_cost_usd_micros=5_000,
                )
                if ladder:
                    quote = select_optimal_pga_bid(
                        gross_edge_usd_micros=top.gross_profit_usd_micros,
                        base_fee_per_gas_wei=snap.base_fee_per_gas,
                        l1_fee_wei=snap.l1_fee_wei,
                        win_gas=249_363,
                        eth_price_micro_usdc=eth_micro,
                        survival_ppm=500_000,
                        ladder=ladder,
                        policy=bid_policy,
                    )
                    with metrics_lock:
                        pga_quotes_count += 1
                    tip = quote.optimal_priority_fee_wei if quote.should_bid else 0
                else:
                    tip = _TIP_WEI

                if not (
                    ev_bd.estimable and ev_bd.ev_usd_micros is not None and ev_bd.ev_usd_micros > 0
                ):
                    return ()

                view_by_id = {p.pool_id.lower(): p for p in snap.pools}
                cid = f"fast-{snap.block_number}-{snap.epoch_id}"
                cycle = _cycle_spec_from_hops(
                    top.candidate.optimal_amount_in, top.candidate.hops, view_by_id
                )
                shadow_observer.register_pending(
                    cid,
                    cycles=(cycle,),
                    profit_token=top.candidate.base_token,
                    min_net_profit=max(0, top.candidate.net_profit),
                    block_number=snap.block_number,
                    timestamp_ms=snap.timestamp_ms,
                )
                return (
                    ArbiterCandidate(
                        candidate_id=cid,
                        lane=ArbiterLane.FAST,
                        chain_id=BASE_CHAIN_ID,
                        account=_FAST_ACCOUNT,
                        epoch_id=snap.epoch_id,
                        block_number=snap.block_number,
                        block_hash=snap.block_hash,
                        pools=frozenset(h.pool_id for h in top.candidate.hops),
                        route_ids=(top.route_key,),
                        anchor_token=top.candidate.base_token,
                        principal_base_units=top.candidate.optimal_amount_in,
                        capital_usd_micros=max(1, top.principal_usd_micros),
                        net_profit_usd_micros=top.net_profit_usd_micros,
                        ev_usd_micros=ev_bd.ev_usd_micros,
                        revert_cost_usd_micros=5_000,
                        gas_limit=249_363,
                        priority_fee_per_gas_wei=tip,
                        compute_elapsed_ns=scan_done - t_scan0,
                    ),
                )

            def slow_lane_fn(
                snap: MarketStateSnapshot, cancel: threading.Event
            ) -> tuple[ArbiterCandidate, ...]:
                nonlocal pga_quotes_count
                if slow_graph is None:
                    raise ValueError("slow pool graph is unavailable")
                if cancel.is_set():
                    return ()
                t_slow0 = time.monotonic_ns()
                try:
                    gblock = _sync_lane_graph(slow_graph, slow_state, snap)
                    if cancel.is_set():
                        return ()
                    price_book = derive_base_weth_usdc_price_book(
                        snap.pools,
                        block_number=snap.block_number,
                        timestamp_ms=snap.timestamp_ms,
                    )
                    eth_rate = price_book.get_rate(
                        BASE_CHAIN_ID,
                        DEFAULT_BASE_WETH_ADDRESS,
                        as_of_ms=snap.timestamp_ms,
                    )
                    eth_micro = eth_rate.rate_numerator
                    pseudo_head = StreamHead(
                        height=snap.block_number,
                        block_hash=snap.block_hash,
                        parent_hash=snap.parent_hash,
                        timestamp_ms=snap.timestamp_ms,
                        base_fee_per_gas=snap.base_fee_per_gas,
                        logs_bloom=0,
                        received_ns=snap.observed_ns,
                    )
                    slow_anchors = _make_anchors(
                        eth_micro, pseudo_head, snap.l1_fee_wei, max_hops=3, changed=None
                    )
                    slow_reports = slow_graph.scan(gblock, slow_anchors)
                    if cancel.is_set():
                        return ()
                    all_cands = tuple(
                        c for rep in slow_reports for c in rep.candidates if c.net_profit > 0
                    )
                    if not all_cands:
                        return ()

                    routes_by_anchor: dict[str, list[ComboRouteInput]] = {}
                    for idx, cand in enumerate(all_cands):
                        routes_by_anchor.setdefault(cand.base_token.lower(), []).append(
                            ComboRouteInput(
                                route_id=f"slow-{snap.epoch_id}-{idx}",
                                anchor_token=cand.base_token,
                                steps=tuple(
                                    ComboRouteStep(
                                        chain_id=BASE_CHAIN_ID,
                                        pool_id=hop.pool_id,
                                        token_in=hop.token_in,
                                    )
                                    for hop in cand.hops
                                ),
                                amount_in=cand.optimal_amount_in,
                                gas_cost_in_anchor=cand.gas_cost_in_base + cand.l1_fee_in_base,
                                failure_cost_in_anchor=0,
                                min_net_in_anchor=1,
                                warm_pool_discount_in_anchor=0,
                                base_tx_amortization_in_anchor=0,
                                estimated_gas_limit=_BASE_GAS + len(cand.hops) * 90_000,
                            )
                        )

                    view_by_id = {p.pool_id.lower(): p for p in snap.pools}
                    out_candidates: list[ArbiterCandidate] = []
                    for anchor_token in sorted(routes_by_anchor):
                        if cancel.is_set():
                            return ()
                        pack = slow_graph.optimize_combo(
                            gblock, tuple(routes_by_anchor[anchor_token]), combo_options
                        )
                        if cancel.is_set():
                            return ()
                        executed = tuple(
                            o
                            for o in pack.ordered_report.ordered_outcomes
                            if o.status == "executed"
                        )
                        if not executed:
                            continue
                        total_net_raw = sum(o.net_profit_signed for o in executed)
                        total_principal_raw = sum(o.amount_in for o in executed)
                        net_usd = price_book.value_profit_usd_micros(
                            BASE_CHAIN_ID,
                            anchor_token,
                            total_net_raw,
                            as_of_ms=snap.timestamp_ms,
                        )
                        principal_usd = price_book.value_cost_usd_micros(
                            BASE_CHAIN_ID,
                            anchor_token,
                            total_principal_raw,
                            as_of_ms=snap.timestamp_ms,
                        )
                        ev_bd = lifecycle.compute_expected_value(
                            p_win_ppm=500_000,
                            p_revert_ppm=500_000,
                            win_net_usd_micros=net_usd,
                            revert_cost_usd_micros=8_000,
                        )
                        if not (
                            ev_bd.estimable
                            and ev_bd.ev_usd_micros is not None
                            and ev_bd.ev_usd_micros > 0
                        ):
                            continue
                        gas_limit = max(249_363, pack.total_gas_limit)
                        if ladder:
                            quote = select_optimal_pga_bid(
                                gross_edge_usd_micros=max(net_usd, 1),
                                base_fee_per_gas_wei=snap.base_fee_per_gas,
                                l1_fee_wei=snap.l1_fee_wei,
                                win_gas=gas_limit,
                                eth_price_micro_usdc=eth_micro,
                                survival_ppm=500_000,
                                ladder=ladder,
                                policy=bid_policy,
                            )
                            with metrics_lock:
                                pga_quotes_count += 1
                            tip = quote.optimal_priority_fee_wei if quote.should_bid else 0
                        else:
                            tip = _TIP_WEI
                        cycles = tuple(
                            _cycle_spec_from_hops(o.amount_in, o.hops, view_by_id) for o in executed
                        )
                        cid = f"slow-{snap.block_number}-{snap.epoch_id}-{anchor_token[-6:]}"
                        shadow_observer.register_pending(
                            cid,
                            cycles=cycles,
                            profit_token=anchor_token,
                            min_net_profit=max(0, total_net_raw),
                            block_number=snap.block_number,
                            timestamp_ms=snap.timestamp_ms,
                        )
                        out_candidates.append(
                            ArbiterCandidate(
                                candidate_id=cid,
                                lane=ArbiterLane.SLOW,
                                chain_id=BASE_CHAIN_ID,
                                account=_SLOW_ACCOUNT,
                                epoch_id=snap.epoch_id,
                                block_number=snap.block_number,
                                block_hash=snap.block_hash,
                                pools=frozenset(h.pool_id for o in executed for h in o.hops),
                                route_ids=tuple(o.route_id for o in executed),
                                anchor_token=anchor_token,
                                principal_base_units=total_principal_raw,
                                capital_usd_micros=max(1, principal_usd),
                                net_profit_usd_micros=net_usd,
                                ev_usd_micros=ev_bd.ev_usd_micros,
                                revert_cost_usd_micros=8_000,
                                gas_limit=gas_limit,
                                priority_fee_per_gas_wei=tip,
                                compute_elapsed_ns=time.monotonic_ns() - t_slow0,
                            )
                        )
                    return tuple(out_candidates)
                except Exception as exc:  # noqa: BLE001
                    with metrics_lock:
                        if not slow_fault_holder:
                            slow_fault_holder.append(f"{type(exc).__name__}: {exc}")
                    return ()
                finally:
                    elapsed_slow = time.monotonic_ns() - t_slow0
                    with metrics_lock:
                        slow_latencies_ns.append(elapsed_slow)

            dp_cfg = DualPathConfig(
                fast_budget_ms=40,
                slow_budget_ms=160,
                slow_max_workers=1,
                pin_fast_cpu_core=0,
                drop_stale_fast=True,
                cancel_slow_on_new_epoch=True,
            )
            cpu_pin_ok = pin_current_thread_cpu(0)
            heads_seen = 1
            open_head: StreamHead | None = None
            prev_view_nodes: dict[str, PoolNode] = dict(nodes)
            with DualPathArbitrageEngine(
                fast_lane_fn,
                slow_lane_fn,
                shadow_observer,  # type: ignore[arg-type]
                config=dp_cfg,
            ) as engine:
                while heads_seen < heads:
                    http_worker.check_fault()
                    with metrics_lock:
                        if slow_fault_holder:
                            raise RuntimeError(f"slow lane fault: {slow_fault_holder[0]}")
                    try:
                        kind, payload, recv_ns = events.get(timeout=10)
                    except Empty:
                        raise RuntimeError("event stream stalled") from None
                    http_worker.check_fault()
                    if kind == "error":
                        raise RuntimeError(str(payload))
                    if kind == "log":
                        log = decode_stream_log(payload, recv_ns)
                        if state.on_log(log):
                            tracked_logs_topic[topic_name(log.topics[0])] += 1
                        continue
                    head = decode_stream_head(payload, recv_ns)
                    head_base_fees[head.height] = head.base_fee_per_gas
                    heads_seen += 1
                    last_height = head.height
                    child_ns[head.height - 1] = recv_ns

                    report = state.on_head(head)
                    if report is not None:
                        confirmed_blocks += 1
                        if report.height % _FEE_EVERY == 0:
                            conf_base_fee = head_base_fees.get(report.height, head.base_fee_per_gas)
                            http_worker.submit_fee(report.height, report.block_hash, conf_base_fee)
                        if report.height % _AUDIT_EVERY == 0:
                            _, conf_nodes = state.confirmed(report.height)
                            http_worker.submit_audit(
                                report.height, report.block_hash, dict(conf_nodes)
                            )

                    # Pull latest atomically published fee/L1 snapshot without ever blocking WS.
                    fee_snap = http_worker.latest_fee_snapshot()
                    if fee_snap is not None:
                        current_fees.update(fee_snap.pool_fees)
                        current_l1_fee = fee_snap.l1_fee_wei

                    if state.height < head.height <= state.height + CONFIRM_LAG:
                        open_head = head
                        raw_view, _ = state.view(open_head.height)
                        view = {
                            k: replace(
                                n,
                                block_number=open_head.height,
                                timestamp_ms=open_head.timestamp_ms,
                                fee_pips=current_fees[k],
                            )
                            for k, n in raw_view.items()
                        }
                        changed_ids = tuple(
                            k
                            for k, n in view.items()
                            if _model_key(prev_view_nodes[k]) != _model_key(n)
                        )
                        prev_view_nodes = view
                        epoch_counter += 1
                        snap = MarketStateSnapshot(
                            chain_id=BASE_CHAIN_ID,
                            block_number=open_head.height,
                            block_hash=open_head.block_hash,
                            parent_hash=open_head.parent_hash,
                            timestamp_ms=open_head.timestamp_ms,
                            observed_ns=recv_ns,
                            epoch_id=epoch_counter,
                            pools=tuple(view.values()),
                            changed_pools=changed_ids,
                            base_fee_per_gas=open_head.base_fee_per_gas,
                            l1_fee_wei=current_l1_fee,
                        )
                        engine.publish_snapshot(snap)
                dp_tel = engine.telemetry()
                slow_lane_completed = dp_tel.slow_completed
                slow_lane_cancelled_stale = dp_tel.slow_cancelled_stale
        except Exception as exc:  # noqa: BLE001
            fault = f"{type(exc).__name__}: {exc}"
        finally:
            if http_worker is not None:
                http_worker.close(timeout=3.0)
                http_stats = http_worker.stats()
                if fault is None and http_stats["async_http_worker_fault"]:
                    fault = str(http_stats["async_http_worker_fault"])
            for h, done_ns in first_scan_done_ns.items():
                if h in child_ns:
                    first_scan_total += 1
                    if done_ns < child_ns[h]:
                        first_scan_before_child += 1
            stop.set()
            ws_thread.join(timeout=3)
            if fast_graph is not None:
                fast_graph.close()
            if slow_graph is not None:
                slow_graph.close()
            arbiter_metrics = arbiter.metrics()
            arbiter.close()

    with ledger_lock, RpcBudget(out_dir / "original.sqlite3", pol, read_only=True) as budget:
        ledger_counts = budget.counts()

    frames_sha = (
        sha256_hex((out_dir / "frames.jsonl").read_bytes())
        if (out_dir / "frames.jsonl").exists()
        else ""
    )
    fast_stats = _stats_us(fast_latencies_ns)
    slow_stats = _stats_us(slow_latencies_ns)
    summary = {
        "schema": "oasis.aleph-mev-validation.v1",
        "mode": "live_base_shadow",
        "execution_eligible": False,
        "release_permitted": False,
        "usd": 0,
        "fault": fault,
        "first_scan_before_child": first_scan_before_child,
        "slow_lane_completed": slow_lane_completed,
        "slow_lane_cancelled_stale": slow_lane_cancelled_stale,
        "background_fee_refreshes": http_stats["background_fee_refreshes"],
        "background_audit_checks": http_stats["background_audit_checks"],
        "audit_mismatches": http_stats["audit_mismatches"],
        "async_http_worker_fault": http_stats["async_http_worker_fault"],
        "host": {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
            "cpu_pinning_supported": locals().get("cpu_pin_ok", False),
        },
        "window": {
            "first_height": first_height,
            "last_height": last_height,
            "confirmed_blocks": confirmed_blocks,
            "pools": len(specs),
            "roster": str(roster_path),
            "roster_sha256": sha256_hex(roster_path.read_bytes()),
            "frames_sha256": frames_sha,
            "first_scan_before_child": first_scan_before_child,
            "first_scan_total": first_scan_total,
            "tracked_logs_by_topic": dict(tracked_logs_topic),
        },
        "fast_scan_latency_us": fast_stats,
        "fast_lane_latency_us": fast_stats,
        "slow_lane_latency_us": slow_stats,
        "mev_counters": {
            "p0_candidates_valued": p0_candidates_valued,
            "p0_winner_inversions": p0_winner_inversions,
            "p2_components_total": p2_components_total,
            "p2_conflicts_total": p2_conflicts_total,
            "pga_quotes_count": pga_quotes_count,
            "shadow_intents_encoded": shadow_observer.shadow_intents_encoded,
            "arbiter_accepted": arbiter_metrics.accepted_count,
            "arbiter_duplicate_bids_prevented": arbiter_metrics.duplicate_bids_prevented,
            "background_fee_coalesced": http_stats["background_fee_coalesced"],
        },
        "audits": {
            "count": len(http_stats["audits"]),
            "total_mismatches": http_stats["audit_mismatches"],
            "records": http_stats["audits"],
        },
        "ledger": ledger_counts,
    }
    (out_dir / "summary.json").write_bytes(canonical_json(summary))
    return summary


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--hardware-stress", action="store_true")
    mode.add_argument("--live-base-shadow", action="store_true")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--blocks", type=int, default=200)
    parser.add_argument("--iterations", type=int, default=50)
    parser.add_argument("--heads", type=int, default=300)
    parser.add_argument("--roster", type=Path, default=_DEFAULT_ROSTER)
    parser.add_argument("--pga-fills", type=Path, default=None)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    out_dir = args.out if args.out.is_absolute() else _REPO_ROOT / args.out
    if args.hardware_stress:
        result = run_hardware_stress(
            out_dir=out_dir, blocks=args.blocks, iterations=args.iterations
        )
    else:
        roster = args.roster if args.roster.is_absolute() else _REPO_ROOT / args.roster
        fills = (
            None
            if args.pga_fills is None
            else (args.pga_fills if args.pga_fills.is_absolute() else _REPO_ROOT / args.pga_fills)
        )
        result = run_live_base_shadow(
            out_dir=out_dir, roster_path=roster, heads=args.heads, pga_fills_path=fills
        )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 1 if result.get("fault") else 0


if __name__ == "__main__":
    raise SystemExit(main())
