"""Unified Opportunity Radar CLI across all Oasis-Agent subsystems (v2).

Runs deterministic offline/shadow orchestration (never signs, broadcasts, or mutates
external hosts) across:
1. Rust `oasis-core` sub-ms multi-DEX cycle graph + Python differential & latency benchmark
   paired with `OasisAtomicExecutor` bundle encoding and tiered revert-budget telemetry;
2. Incremental EVM pool log state sync (`V2`/`V3`/`V4`) with reorg rollback + atomic
   flash-loan liquidation discovery (`Morpho Blue` / `Aave V3`);
3. Base Denim `BaseTime` (`0x4200...0030`) single-block predeploy verification probe;
4. Equation News (`eqn.news`) 14-channel catalyst intelligence + Base Denim
   `LaunchpadSafetyGate` & `SpotAgent` evaluator drill;
5. `UniswapX V3DutchOrderReactor` shadow filler + read-only `/v2/orders` orderbook poll;
6. `AlephTX` `ALEPHTX_SHM_V12` cross-language bridge + read-only WSL `aleph`
   lakehouse probe + `HedgeGroup` / CEX-DEX lead-lag / funding-basis evaluators;
7. Stage 7 Cross-Strategy Portfolio Capital Allocator with segregated reserves and shared
   failure-domain exposure caps.
"""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from oasis_agent import commands
from oasis_agent.cross_venue.aleph_bridge import (
    AlephShmReader,
    SyntheticBboSlot,
    probe_remote_aleph_lakehouse,
    write_synthetic_aleph_shm_v12,
)
from oasis_agent.cross_venue.funding_basis import SessionStatus, evaluate_funding_basis
from oasis_agent.cross_venue.hedge_group import (
    AuthoritativePositionMismatch,
    FillConfirmed,
    FillLeg,
    FillRecord,
    HedgeGroup,
    HedgeGroupState,
    HedgePolicy,
    PrimaryAck,
    ReserveCapital,
    StartQuoting,
    apply_hedge_event,
)
from oasis_agent.cross_venue.lead_lag import LeadLagDirection, evaluate_cex_dex_lead_lag
from oasis_agent.errors import RpcError
from oasis_agent.evidence.base_denim import BASE_TIME
from oasis_agent.evidence.base_time_probe import verify_base_time_predeploy
from oasis_agent.execution.atomic_bundle import (
    AtomicCycleIntent,
    PrecheckGuardSpec,
    SwapLegSpec,
    encode_execute_cycle_calldata,
)
from oasis_agent.fastpath.bridge import FastpathBridge
from oasis_agent.fastpath.liquidation import (
    BorrowerPositionSnapshot,
    FlashLiquidationConfig,
    FlashLiquidationScanner,
)
from oasis_agent.fastpath.opportunity_lifecycle import (
    BPS_DENOM as _LIFECYCLE_BPS_DENOM,
)
from oasis_agent.fastpath.opportunity_lifecycle import (
    LIFECYCLE_MODEL_SCHEMA as _OPPORTUNITY_LIFECYCLE_MODEL_SCHEMA,
)
from oasis_agent.fastpath.opportunity_lifecycle import (
    SCHEDULING_TIERS as _LIFECYCLE_SCHEDULING_TIERS,
)
from oasis_agent.fastpath.opportunity_lifecycle import (
    verify_lifecycle_model_seal,
)
from oasis_agent.fastpath.pool_graph import (
    CycleCandidate,
    FastpathPoolGraph,
    PoolKind,
    PoolNode,
    TickLiquidity,
)
from oasis_agent.fastpath.state_sync import (
    V2_SYNC_TOPIC,
    V3_SWAP_TOPIC,
    EvmPoolLogEvent,
    IncrementalPoolStateSynchronizer,
    ReorgDetectedError,
)
from oasis_agent.intelligence.catalyst_scorer import classify_catalyst
from oasis_agent.intelligence.discovery_bridge import (
    EqnDiscoveryProvider,
    VerifiedSymbolEntry,
    VerifiedSymbolRegistry,
)
from oasis_agent.intelligence.eqn_catalog import EQN_CHANNEL_KEYS, parse_news_payload
from oasis_agent.intelligence.eqn_client import EqnClient, EqnFetchError
from oasis_agent.intents.dutch_v3 import (
    BASE_CHAIN_ID,
    DEPRECATED_PRIORITY_REACTOR_BASE,
    DutchV3Curve,
    DutchV3Order,
    DutchV3Output,
    validate_dutch_v3_reactor,
)
from oasis_agent.intents.filler_shadow import evaluate_dutch_v3_fill
from oasis_agent.intents.uniswapx_client import UniswapXClientError, UniswapXOrderbookClient
from oasis_agent.launch.launchpad_safety import (
    DecisionStatus,
    LaunchpadArchetype,
    LaunchpadSafetyEvidence,
    LaunchpadSafetyPolicy,
    evaluate_launchpad_safety,
)
from oasis_agent.launch.opportunity import Market
from oasis_agent.launch.spot_agent import make_launchpad_safety_evaluator
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.portfolio.allocator import PortfolioAllocator, PortfolioAllocatorConfig
from oasis_agent.portfolio.models import (
    ExposureDomainCap,
    PortfolioReserves,
    StrategyTrackCandidate,
)
from oasis_agent.risk.revert_budget import (
    CYCLE_EXECUTED_TOPIC0,
    EARLY_ABORTED_TOPIC0,
    ReceiptClassificationInput,
    ReceiptLog,
    RollingRevertBudgetPolicy,
    RollingRevertBudgetTracker,
    classify_execution_receipt,
)
from oasis_agent.uniswap_v4 import liquidity_math

RADAR_SCHEMA_VERSION = "oasis-opportunity-radar-v2"
DEFAULT_BASE_RPC_URL = "https://base-rpc.publicnode.com"
_RETH_ARTIFACT_JSON_LIMIT = 32 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CANONICAL_UINT_STR_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")
_CANONICAL_POS_UINT_STR_RE = re.compile(r"^[1-9][0-9]*$")
_MINIPOOL_ORACLE_SCHEMA = "oasis.reth-minipool-oracle-backtest.v1"
_WSTETH_FORWARD_SCHEMA = "oasis.reth-wsteth-forward-replay.v1"
_ROUTE_ARBITER_ANALYSIS_SCHEMA = "oasis.reth-route-arbiter-analysis.v1"
_ROUTE_ARBITER_JOINT_REPLAY_SCHEMA = "oasis.reth-joint-arbiter-replay.v1"
_ROUTE_ARBITER_SCHEMAS = frozenset(
    {_ROUTE_ARBITER_ANALYSIS_SCHEMA, _ROUTE_ARBITER_JOINT_REPLAY_SCHEMA}
)
_OPPORTUNITY_LIFECYCLE_REPORT_SCHEMA = "oasis.opportunity-lifecycle-report.v1"
_LIFECYCLE_SCHEDULING_TIER_SET = frozenset(_LIFECYCLE_SCHEDULING_TIERS)
_CAMPAIGN_ATTRIBUTION_SCHEMA = "oasis.reth-campaign-attribution.v1"
_ATTRIBUTION_ROUTE_CLASSES = (
    "inventory_only",
    "direct_eth_reth",
    "wsteth_two_hop",
    "other_multi_venue",
    "unverified_conservation",
)
_ATTRIBUTION_ROUTE_CLASS_SET = frozenset(_ATTRIBUTION_ROUTE_CLASSES)
_ATTRIBUTION_BASE_FEE_BUCKETS = (
    "lt_0_1_gwei",
    "0_1_to_0_3_gwei",
    "0_3_to_0_6_gwei",
    "0_6_to_1_5_gwei",
    "gte_1_5_gwei",
)
_ATTRIBUTION_BASE_FEE_BUCKET_SET = frozenset(_ATTRIBUTION_BASE_FEE_BUCKETS)
_ATTRIBUTION_BASE_FEE_BOUNDS: dict[str, tuple[str, str | None]] = {
    "lt_0_1_gwei": ("0", "100000000"),
    "0_1_to_0_3_gwei": ("100000000", "300000000"),
    "0_3_to_0_6_gwei": ("300000000", "600000000"),
    "0_6_to_1_5_gwei": ("600000000", "1500000000"),
    "gte_1_5_gwei": ("1500000000", None),
}
_ATTRIBUTION_GAS_QUANTILE_KEYS = ("min", "p25", "median", "p75", "max")
_ATTRIBUTION_BURN_SIZE_BUCKETS = (
    "lt_0_05_reth",
    "0_05_to_0_2_reth",
    "0_2_to_1_0_reth",
    "gte_1_0_reth",
)
_ATTRIBUTION_BURN_SIZE_BUCKET_SET = frozenset(_ATTRIBUTION_BURN_SIZE_BUCKETS)
_MAX_ATTRIBUTION_TOP_BURNERS = 50
_GWEI_DECIMAL_STR_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")
_MINIPOOL_SHARE_SOURCES = frozenset(
    {"onchain_multicall_verified", "offline_protocol_formula_diagnostic", "mixed"}
)
_DIRECT_QUOTE_STATUSES = frozenset(
    {"within_threshold", "outside_threshold", "insufficient_evidence"}
)
_DIRECT_BLOCKER_KEYS = frozenset(
    {
        "pools_without_level_matches",
        "burns_in_capture_gaps",
        "burns_outside_panel",
        "transactions_without_level_match",
    }
)


def _addr(byte_hex: str) -> str:
    return "0x" + byte_hex * 20


def _topic_addr(byte_hex: str) -> str:
    return "0x" + ("00" * 12) + (byte_hex * 20)


def _u256_word(value: int) -> str:
    return value.to_bytes(32, "big").hex()


def _i256_word(value: int) -> str:
    return (value & ((1 << 256) - 1)).to_bytes(32, "big").hex()


def _hash32(label: bytes) -> str:
    return "0x" + hashlib.sha256(label).hexdigest()


def _write_new(path: Path, payload: bytes) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symlink output path: {path}")
    with path.open("xb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())


def _sample_eqn_payload(now_ms: int) -> bytes:
    payload = {
        "items": [
            {
                "id": "radar-synth-oi-1",
                "no": 1,
                "path": "/monitor/1",
                "published_ts": now_ms - 15_000,
                "channels": ["oi", "binance"],
                "kind": "oi",
                "source": {"slug": "price_oi_move"},
                "i18n": {
                    "en": "[ETHUSDT] Binance Futures listing & OI +18.5%, price +7.2%",
                    "zh": "[ETHUSDT] 币安合约上新及持仓异动",
                },
                "coins": [{"symbol": "ETH"}],
                "data": {
                    "signal": "price_oi_move",
                    "symbol": "ETHUSDT",
                    "base": "ETH",
                    "exchange": "binance",
                    "market": "perp",
                    "window": 3600,
                    "price_pct": 7.2,
                    "oi_pct": 18.5,
                    "direction": "up",
                    "oi_usd": 120_000_000.0,
                    "market_cap": 300_000_000.0,
                    "oi_mc_ratio": 0.40,
                    "vol_24h_usd": 500_000_000.0,
                    "funding_rate_pct": -0.012,
                },
            },
            {
                "id": "radar-synth-sec-2",
                "no": 2,
                "path": "/main/2",
                "published_ts": now_ms - 5_000,
                "channels": ["main"],
                "kind": "news",
                "source": {"slug": "security_alert"},
                "i18n": {
                    "en": "URGENT: Protocol BadToken exploit & emergency pause freeze",
                    "zh": "紧急安全告警 BadToken 漏洞攻击并冻结",
                },
                "coins": [{"symbol": "BAD"}],
            },
        ],
        "next_cursor": None,
    }
    return canonical_json(payload)


def _run_rust_and_executor_engine(
    *,
    bench_iters: int,
    now_ms: int,
    bridge: FastpathBridge | None = None,
) -> dict[str, Any]:
    active_bridge = bridge if bridge is not None else FastpathBridge()
    weth = _addr("11")
    usdc = _addr("22")
    usdt = _addr("33")

    tick_v3 = -196_258
    tick_ss = -195_770
    sqrt_v3 = active_bridge.sqrt_price_at_tick(tick_v3)
    sqrt_ss = active_bridge.sqrt_price_at_tick(tick_ss)

    pools = [
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_addr("a1"),
            kind=PoolKind.V3,
            token0=weth,
            token1=usdc,
            decimals0=18,
            decimals1=6,
            fee_pips=500,
            sqrt_price_x96=sqrt_v3,
            tick=tick_v3,
            liquidity=20_000_000_000_000_000,
            ticks=(
                TickLiquidity(tick=-196_800, liquidity_net=10_000_000_000_000_000),
                TickLiquidity(tick=-195_800, liquidity_net=-10_000_000_000_000_000),
            ),
            block_number=57_800_000,
            timestamp_ms=now_ms,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_addr("a2"),
            kind=PoolKind.AERODROME_STABLE,
            token0=usdc,
            token1=usdt,
            decimals0=6,
            decimals1=6,
            fee_pips=100,
            reserve0=5_000_000_000_000,
            reserve1=5_050_000_000_000,
            block_number=57_800_000,
            timestamp_ms=now_ms,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_addr("a3"),
            kind=PoolKind.SLIPSTREAM,
            token0=weth,
            token1=usdc,
            decimals0=18,
            decimals1=6,
            fee_pips=500,
            sqrt_price_x96=sqrt_ss,
            tick=tick_ss,
            liquidity=20_000_000_000_000_000,
            ticks=(
                TickLiquidity(tick=-196_500, liquidity_net=5_000_000_000_000_000),
                TickLiquidity(tick=-195_200, liquidity_net=-5_000_000_000_000_000),
            ),
            block_number=57_800_000,
            timestamp_ms=now_ms,
        ),
        PoolNode(
            chain_id=BASE_CHAIN_ID,
            pool_id=_addr("a4"),
            kind=PoolKind.V2,
            token0=weth,
            token1=usdt,
            decimals0=18,
            decimals1=6,
            fee_pips=3000,
            reserve0=100 * 10**18,
            reserve1=325_000 * 10**6,
            block_number=57_800_000,
            timestamp_ms=now_ms,
        ),
    ]

    graph = FastpathPoolGraph(bridge=active_bridge)
    for pool in pools:
        graph.upsert_pool(pool)

    gas_l2 = 2 * 10**14
    gas_l1 = 5 * 10**13
    report = graph.scan_cycles(
        [weth],
        max_hops=3,
        min_amount_in=10**16,
        max_amount_in=5 * 10**18,
        gas_cost_in_base=gas_l2,
        l1_fee_in_base=gas_l1,
        min_net_profit=10**14,
        block_number=57_800_000,
        timestamp_ns=now_ms * 1_000_000,
    )

    # Bit-exact differential check + isolated timing: Python vs Rust FFI & native binary
    sample_ticks = [-887_272, -196_258, -1, 0, 1, 195_770, 887_272]
    mismatches = 0
    for tick in sample_ticks:
        sq_py = liquidity_math.sqrt_price_at_tick(tick)
        sq_rs = active_bridge.sqrt_price_at_tick(tick)
        a0_py = liquidity_math.amount0_delta(
            sq_py, sq_py + 1_000_000_000_000, 10**18, round_up=True
        )
        a0_rs = active_bridge.amount0_delta(sq_rs, sq_rs + 1_000_000_000_000, 10**18, round_up=True)
        if sq_rs != sq_py or a0_rs != a0_py:
            mismatches += 1

    t_py0 = time.perf_counter_ns()
    for _ in range(bench_iters):
        for tick in sample_ticks:
            sq = liquidity_math.sqrt_price_at_tick(tick)
            liquidity_math.amount0_delta(sq, sq + 1_000_000_000_000, 10**18, round_up=True)
    py_ns = max(1, time.perf_counter_ns() - t_py0)

    t_rs0 = time.perf_counter_ns()
    for _ in range(bench_iters):
        for tick in sample_ticks:
            sq_rs = active_bridge.sqrt_price_at_tick(tick)
            active_bridge.amount0_delta(sq_rs, sq_rs + 1_000_000_000_000, 10**18, round_up=True)
    rs_ffi_ns = max(1, time.perf_counter_ns() - t_rs0)

    fastpath_bin = (
        Path(__file__).resolve().parents[1] / "crates" / "target" / "release" / "oasis-fastpath"
    )
    native_ns_per_scan: int | None = None
    if fastpath_bin.is_file():
        proc = commands.run(
            [str(fastpath_bin), "benchmark", "--iterations", str(bench_iters), "--hops", "3"],
            check=True,
            text=True,
            timeout=30,
        )
        bench_out = json.loads(proc.stdout)
        raw_ns = bench_out.get("ns_per_scan")
        if type(raw_ns) is int:
            native_ns_per_scan = raw_ns

    top: CycleCandidate = report.candidates[0]
    legs = tuple(
        SwapLegSpec(
            pool=hop.pool_id,
            token_in=hop.token_in,
            token_out=hop.token_out,
            zero_for_one=(hop.token_in < hop.token_out),
            sqrt_price_limit_x96=0,
            v2_fee_bps=30 if hop.kind is PoolKind.V2 else 0,
        )
        for hop in top.hops
    )
    executor_addr = _addr("e1")
    intent = AtomicCycleIntent(
        chain_id=BASE_CHAIN_ID,
        executor_address=executor_addr,
        executor_code_hash=_hash32(b"oasis-atomic-executor-v1"),
        nonce=1,
        deadline=(now_ms // 1000) + 12,
        profit_token=top.base_token,
        initial_amount=top.optimal_amount_in,
        min_net_profit=top.net_profit,
        guard=PrecheckGuardSpec(
            pool=pools[0].pool_id,
            min_sqrt_price_x96=max(1, sqrt_v3 - (sqrt_v3 // 100)),
            max_sqrt_price_x96=sqrt_v3 + (sqrt_v3 // 100),
        ),
        legs=legs,
    )
    calldata, calldata_sha256 = encode_execute_cycle_calldata(intent)

    tracker = RollingRevertBudgetTracker(
        RollingRevertBudgetPolicy(
            max_hourly_gas_burn_usd_micros=5_000_000,
            max_deep_reverts_per_hour=3,
            max_early_abort_gas=65_000,
        )
    )
    early_outcome = classify_execution_receipt(
        ReceiptClassificationInput(
            executor_address=executor_addr,
            status=1,
            gas_used=62_422,
            logs=(
                ReceiptLog(
                    address=executor_addr,
                    topics=(EARLY_ABORTED_TOPIC0,),
                    data="0x",
                ),
            ),
        ),
        tracker.policy,
    )
    success_outcome = classify_execution_receipt(
        ReceiptClassificationInput(
            executor_address=executor_addr,
            status=1,
            gas_used=138_000,
            logs=(
                ReceiptLog(
                    address=executor_addr,
                    topics=(CYCLE_EXECUTED_TOPIC0,),
                    data="0x",
                ),
            ),
        ),
        tracker.policy,
    )
    now_s = now_ms // 1000
    tracker.record(
        timestamp_s=now_s,
        outcome=early_outcome,
        gas_cost_usd_micros=15_000,
        realized_profit_usd_micros=0,
    )
    snap = tracker.record(
        timestamp_s=now_s + 1,
        outcome=success_outcome,
        gas_cost_usd_micros=35_000,
        realized_profit_usd_micros=450_000,
    )

    return {
        "cycles_evaluated": report.cycles_evaluated,
        "candidates_found": len(report.candidates),
        "rust_scan_elapsed_ns": report.elapsed_ns,
        "top_candidate": {
            "base_token": top.base_token,
            "hops": [hop.pool_id for hop in top.hops],
            "optimal_amount_in": str(top.optimal_amount_in),
            "amount_out": str(top.amount_out),
            "net_profit": str(top.net_profit),
        },
        "differential": {
            "bench_iters": bench_iters,
            "samples_checked": len(sample_ticks),
            "mismatches": mismatches,
            "bit_exact": mismatches == 0,
            "python_pure_ns": py_ns,
            "rust_ffi_ns": rs_ffi_ns,
            "rust_native_ns_per_cycle_scan": native_ns_per_scan,
        },
        "atomic_executor_bundle": {
            "intent_hash": intent.intent_hash,
            "calldata_bytes": len(calldata),
            "calldata_sha256": calldata_sha256,
            "revert_budget_status": snap.status.value,
            "early_abort_count": snap.early_abort_count,
            "net_gas_burn_usd_micros": snap.net_gas_burn_usd_micros,
        },
    }


def _run_eqn_and_launchpad_engine(
    *,
    mode: str,
    now_ms: int,
    eqn_channel: str,
    eqn_limit: int,
    eqn_client: EqnClient | None = None,
) -> tuple[dict[str, Any], bytes | None]:
    raw_bytes: bytes | None = None
    fetch_status = "synthetic_replay"
    fetch_error: str | None = None

    if mode == "public-shadow":
        try:
            if eqn_client is not None:
                batch = eqn_client.fetch_news(
                    channel=eqn_channel, limit=eqn_limit, received_ts_ms=now_ms
                )
            else:
                with EqnClient(max_requests=1, timeout_s=10.0) as client:
                    batch = client.fetch_news(
                        channel=eqn_channel, limit=eqn_limit, received_ts_ms=now_ms
                    )
            fetch_status = "ok"
            raw_bytes = canonical_json(
                {
                    "capture_id": batch.capture_id,
                    "channel": batch.channel,
                    "raw_sha256": batch.raw_sha256,
                    "item_count": len(batch.items),
                    "items": [asdict(item) for item in batch.items],
                }
            )
        except (EqnFetchError, ValueError, TypeError) as exc:
            fetch_status = "error"
            fetch_error = str(exc)
            batch = None
    else:
        raw_bytes = _sample_eqn_payload(now_ms)
        batch = parse_news_payload(
            raw_bytes,
            channel=eqn_channel,
            request_url="https://eqn.news/api/v1/news",
            received_ts_ms=now_ms,
        )

    registry = VerifiedSymbolRegistry(
        entries=(
            VerifiedSymbolEntry(
                chain_id=BASE_CHAIN_ID,
                symbol="ETH",
                token_address=_addr("11"),
                code_sha256=sha256_hex(b"verified-weth-base"),
            ),
            VerifiedSymbolEntry(
                chain_id=BASE_CHAIN_ID,
                symbol="BAD",
                token_address=_addr("ba"),
                code_sha256=sha256_hex(b"verified-bad-token"),
            ),
        )
    )

    eqn_summary: dict[str, Any]
    if batch is not None:
        signals = tuple(classify_catalyst(item) for item in batch.items)
        provider = EqnDiscoveryProvider(
            registry=registry,
            items=batch.items,
            max_age_ms=86_400_000,
            clock_ms=lambda: now_ms,
        )
        nominated = provider.nominate(BASE_CHAIN_ID)
        counts = dict(sorted(Counter(sig.kind.value for sig in signals).items()))
        top_items = [
            {
                "id": sig.item_id,
                "kind": sig.kind.value,
                "direction": sig.direction.value,
                "confidence_bps": sig.confidence_bps,
                "symbols": list(sig.symbols),
                "channels": list(sig.channels),
                "risk_freeze": sig.risk_freeze,
                "actionable": (not sig.risk_freeze and sig.confidence_bps >= 6_000),
                "reason": sig.reason,
            }
            for sig in sorted(signals, key=lambda s: (-s.confidence_bps, s.item_id))[:20]
        ]
        eqn_summary = {
            "status": fetch_status,
            "error": fetch_error,
            "catalog_channels": len(EQN_CHANNEL_KEYS),
            "channel": eqn_channel,
            "raw_sha256": batch.raw_sha256,
            "item_count": len(batch.items),
            "counts_by_kind": counts,
            "risk_freeze_count": sum(1 for sig in signals if sig.risk_freeze),
            "nominated_verified_addresses": nominated,
            "frozen_symbols": list(provider.frozen_symbols),
            "unmapped_symbols": list(provider.unmapped_symbols),
            "top_items": top_items,
        }
    else:
        eqn_summary = {
            "status": fetch_status,
            "error": fetch_error,
            "catalog_channels": len(EQN_CHANNEL_KEYS),
            "channel": eqn_channel,
            "raw_sha256": None,
            "item_count": 0,
            "counts_by_kind": {},
            "risk_freeze_count": 0,
            "nominated_verified_addresses": [],
            "frozen_symbols": [],
            "unmapped_symbols": [],
            "top_items": [],
        }

    # Base Denim LaunchpadSafetyGate triad: active decay (DEFER), safe entry (APPROVED), soft rug
    block_s = (now_ms // 1000) - 2
    genesis_ms = (block_s - 2) * 1000
    defer_evidence = LaunchpadSafetyEvidence(
        chain_id=BASE_CHAIN_ID,
        token=_addr("d1"),
        pool=_addr("d2"),
        archetype=LaunchpadArchetype.DOPPLER_MULTICURVE,
        block_number=57_800_010,
        block_hash=_hash32(b"denim-block-defer"),
        block_timestamp_s=block_s,
        block_timestamp_ms=block_s * 1000 + 400,
        observed_at_ms=block_s * 1000 + 600,
        source_count=2,
        buy_tax_bps=6_000,
        sell_tax_bps=120,
        sell_enabled=True,
        unlock_timestamp_ms=genesis_ms,
        genesis_timestamp_ms=genesis_ms,
        decay_start_fee_bps=8_000,
        decay_end_fee_bps=120,
        decay_duration_ms=10_000,
        simulated_buy_in=1_000_000,
        simulated_buy_out=395_000,
        simulated_sell_out=390_000,
        exit_liquidity_usd_micros=60_000_000_000,
        creator_same_block_buy_bps=150,
        bundled_cluster_bps=400,
        creator_prior_rug_count=0,
        raw_sha256=sha256_hex(b"doppler-defer"),
    )
    approved_evidence = LaunchpadSafetyEvidence(
        chain_id=BASE_CHAIN_ID,
        token=_addr("d1"),
        pool=_addr("d2"),
        archetype=LaunchpadArchetype.DOPPLER_MULTICURVE,
        block_number=57_800_060,
        block_hash=_hash32(b"denim-block-approved"),
        block_timestamp_s=block_s + 12,
        block_timestamp_ms=(block_s + 12) * 1000 + 200,
        observed_at_ms=(block_s + 12) * 1000 + 350,
        source_count=2,
        buy_tax_bps=120,
        sell_tax_bps=120,
        sell_enabled=True,
        unlock_timestamp_ms=genesis_ms,
        genesis_timestamp_ms=genesis_ms,
        decay_start_fee_bps=8_000,
        decay_end_fee_bps=120,
        decay_duration_ms=10_000,
        simulated_buy_in=1_000_000,
        simulated_buy_out=988_000,
        simulated_sell_out=972_000,
        exit_liquidity_usd_micros=60_000_000_000,
        creator_same_block_buy_bps=150,
        bundled_cluster_bps=400,
        creator_prior_rug_count=0,
        raw_sha256=sha256_hex(b"doppler-approved"),
    )
    rug_evidence = LaunchpadSafetyEvidence(
        chain_id=BASE_CHAIN_ID,
        token=_addr("d3"),
        pool=_addr("d4"),
        archetype=LaunchpadArchetype.CLANKER_V4,
        block_number=57_800_061,
        block_hash=_hash32(b"denim-block-rug"),
        block_timestamp_s=block_s + 12,
        block_timestamp_ms=(block_s + 12) * 1000 + 400,
        observed_at_ms=(block_s + 12) * 1000 + 500,
        source_count=2,
        buy_tax_bps=100,
        sell_tax_bps=100,
        sell_enabled=True,
        unlock_timestamp_ms=genesis_ms,
        genesis_timestamp_ms=genesis_ms,
        decay_start_fee_bps=8_000,
        decay_end_fee_bps=100,
        decay_duration_ms=10_000,
        simulated_buy_in=1_000_000,
        simulated_buy_out=985_000,
        simulated_sell_out=970_000,
        exit_liquidity_usd_micros=60_000_000_000,
        creator_same_block_buy_bps=1_200,
        bundled_cluster_bps=4_500,
        creator_prior_rug_count=1,
        raw_sha256=sha256_hex(b"clanker-soft-rug"),
    )
    policy = LaunchpadSafetyPolicy()
    d_defer = evaluate_launchpad_safety(defer_evidence, policy)
    d_ok = evaluate_launchpad_safety(approved_evidence, policy)
    d_rug = evaluate_launchpad_safety(rug_evidence, policy)

    evidence_by_token_and_block = {
        (defer_evidence.token, block_s): defer_evidence,
        (approved_evidence.token, block_s + 12): approved_evidence,
        (rug_evidence.token, block_s + 13): rug_evidence,
    }
    spot_evaluator = make_launchpad_safety_evaluator(
        policy,
        lambda market, ts: evidence_by_token_and_block.get((market.token, ts)),
        fail_closed_on_missing=True,
    )
    drill_defer = spot_evaluator(
        Market(
            token=defer_evidence.token,
            symbol="DOPL",
            observed_at=block_s,
            liquidity_usd_micros=60_000_000_000,
            market_cap_usd_micros=500_000_000_000,
            holders=300,
            top10_bps=2_200,
            unique_traders=90,
            buys=60,
            sells=30,
            first_trade_at=genesis_ms // 1000,
        ),
        block_s,
    )
    drill_ok = spot_evaluator(
        Market(
            token=approved_evidence.token,
            symbol="DOPL",
            observed_at=block_s + 12,
            liquidity_usd_micros=60_000_000_000,
            market_cap_usd_micros=500_000_000_000,
            holders=300,
            top10_bps=2_200,
            unique_traders=90,
            buys=60,
            sells=30,
            first_trade_at=genesis_ms // 1000,
        ),
        block_s + 12,
    )
    drill_rug = spot_evaluator(
        Market(
            token=rug_evidence.token,
            symbol="RUG",
            observed_at=block_s + 13,
            liquidity_usd_micros=60_000_000_000,
            market_cap_usd_micros=500_000_000_000,
            holders=300,
            top10_bps=5_500,
            unique_traders=90,
            buys=60,
            sells=30,
            first_trade_at=genesis_ms // 1000,
        ),
        block_s + 13,
    )

    return (
        {
            "eqn_news": eqn_summary,
            "launchpad_safety_gate": {
                "defer_case": {
                    "status": d_defer.status.value,
                    "earliest_safe_entry_ms": d_defer.earliest_safe_entry_ms,
                    "reasons": list(d_defer.reasons),
                },
                "approved_case": {
                    "status": d_ok.status.value,
                    "effective_buy_tax_bps": d_ok.effective_buy_tax_bps,
                    "round_trip_loss_bps": d_ok.round_trip_loss_bps,
                },
                "soft_rug_case": {
                    "status": d_rug.status.value,
                    "reasons": list(d_rug.reasons),
                },
                "spot_agent_gate_drill": {
                    "defer_status": drill_defer.status.value if drill_defer else None,
                    "approved_status": drill_ok.status.value if drill_ok else None,
                    "rug_status": drill_rug.status.value if drill_rug else None,
                    "parity_ok": (
                        drill_defer is not None
                        and drill_defer.status is DecisionStatus.DEFER_UNTIL_DECAY
                        and drill_ok is not None
                        and drill_ok.status is DecisionStatus.APPROVED
                        and drill_rug is not None
                        and drill_rug.status is DecisionStatus.REJECTED
                    ),
                },
                "all_expected_statuses_ok": (
                    d_defer.status is DecisionStatus.DEFER_UNTIL_DECAY
                    and d_ok.status is DecisionStatus.APPROVED
                    and d_rug.status is DecisionStatus.REJECTED
                ),
            },
        },
        raw_bytes,
    )


def _run_uniswapx_intent_engine(
    *,
    mode: str,
    now_ms: int,
    uniswapx_client: UniswapXOrderbookClient | None = None,
) -> dict[str, Any]:
    reactor_addr = _addr("31")
    validate_dutch_v3_reactor(reactor_addr, chain_id=BASE_CHAIN_ID)
    deprecated_rejected = False
    try:
        validate_dutch_v3_reactor(DEPRECATED_PRIORITY_REACTOR_BASE, chain_id=BASE_CHAIN_ID)
    except ValueError:
        deprecated_rejected = True

    order = DutchV3Order(
        order_hash=_hash32(b"radar-uniswapx-v3-order"),
        chain_id=BASE_CHAIN_ID,
        reactor_address=reactor_addr,
        swapper=_addr("41"),
        nonce=11,
        decay_start_block=57_800_000,
        decay_end_block=57_800_030,
        deadline_block=57_800_045,
        exclusivity_end_block=57_800_010,
        exclusive_filler=_addr("51"),
        exclusivity_override_bps=50,
        input_token=_addr("11"),
        input_start_amount=10**18,
        input_end_amount=10**18,
        outputs=(
            DutchV3Output(
                token=_addr("22"),
                start_amount=2_540_000_000,
                end_amount=2_470_000_000,
                recipient=_addr("41"),
                curve=DutchV3Curve(
                    relative_blocks=(10, 30),
                    relative_amounts=(40_000_000, 70_000_000),
                ),
            ),
        ),
    )

    decision = evaluate_dutch_v3_fill(
        order=order,
        fill_block=57_800_022,
        filler_address=_addr("61"),
        input_token_decimals=18,
        input_hedge_bid_usd_micros=2_505_000_000,
        output_token_decimals=(6,),
        output_hedge_ask_usd_micros=(1_000_000,),
        hedge_fee_bps=2,
        hedge_slippage_bps=3,
        reactor_callback_gas_usd_micros=15_000,
        quote_latency_ms=180,
        amm_baseline_fee_bps=5,
        sla_budget_ms=500,
        min_net_edge_bps=5,
    )
    if mode == "public-shadow":
        try:
            active_client = (
                uniswapx_client
                if uniswapx_client is not None
                else UniswapXOrderbookClient(max_requests=1, timeout_s=8.0)
            )
            poll = active_client.poll_open_orders(limit=20, polled_at_ms=now_ms)
            live_poll = {
                "status": "ok",
                "order_count": len(poll.orders),
                "raw_sha256": poll.raw_sha256,
                "request_url": poll.request_url,
                "error": None,
            }
        except (UniswapXClientError, OSError, ValueError) as exc:
            live_poll = {
                "status": "error",
                "order_count": 0,
                "raw_sha256": None,
                "request_url": None,
                "error": str(exc),
            }
    else:
        live_poll = {
            "status": "synthetic_skip",
            "order_count": 0,
            "raw_sha256": None,
            "request_url": None,
            "error": None,
        }

    return {
        "deprecated_priority_reactor_rejected": deprecated_rejected,
        "order_hash": decision.order_hash,
        "fill_block": decision.fill_block,
        "approved": decision.approved,
        "worst_case_net_usd_micros": decision.worst_case_net_usd_micros,
        "net_edge_bps": decision.net_edge_bps,
        "saved_amm_fee_bps": decision.saved_amm_fee_bps,
        "saved_amm_fee_usd_micros": decision.saved_amm_fee_usd_micros,
        "quote_latency_ms": decision.quote_latency_ms,
        "sla_budget_ms": decision.sla_budget_ms,
        "live_orderbook_poll": live_poll,
        "execution_eligible": decision.execution_eligible,
    }


def _run_cross_venue_and_aleph_engine(
    *,
    mode: str,
    out_dir: Path,
    now_ms: int,
    ssh_host: str,
    bridge: FastpathBridge | None = None,
) -> dict[str, Any]:
    active_bridge = bridge if bridge is not None else FastpathBridge()
    shm_path = out_dir / "aleph_shm_v12_probe.bin"
    now_ns = now_ms * 1_000_000
    slot_ts_ns = now_ns - 15_000_000  # 15 ms fresh

    write_synthetic_aleph_shm_v12(
        shm_path,
        num_symbols=16,
        slots=(
            SyntheticBboSlot(
                symbol_id=0,
                exchange_id=1,
                timestamp_ns=slot_ts_ns,
                bid_price=2_504.50,
                bid_size=12.0,
                ask_price=2_505.00,
                ask_size=10.0,
            ),
            SyntheticBboSlot(
                symbol_id=0,
                exchange_id=6,
                timestamp_ns=slot_ts_ns,
                bid_price=2_505.25,
                bid_size=25.0,
                ask_price=2_505.50,
                ask_size=20.0,
            ),
        ),
    )

    py_reader = AlephShmReader(shm_path, num_symbols=16)
    try:
        py_binance = py_reader.read_slot(0, 6, now_ns=now_ns, max_age_ns=1_000_000_000)
        py_hl = py_reader.read_slot(0, 1, now_ns=now_ns, max_age_ns=1_000_000_000)
    finally:
        py_reader.close()

    rs_binance = active_bridge.read_aleph_bbo(shm_path, num_symbols=16, symbol_id=0, exchange_id=6)
    rs_hl = active_bridge.read_aleph_bbo(shm_path, num_symbols=16, symbol_id=0, exchange_id=1)

    lead_lag = evaluate_cex_dex_lead_lag(
        instrument="ETH-USDC",
        direction=LeadLagDirection.DEX_BUY_CEX_SELL,
        qty_base=2 * 10**18,
        base_decimals=18,
        dex_quote_usd_micros=2_498_000_000,
        dex_executable_depth_base=10 * 10**18,
        dex_quote_age_ms=80,
        cex_bbo=py_binance,
        dex_pool_fee_bps=5,
        cex_taker_fee_bps=3,
        hedge_slippage_bps=2,
        base_l2_gas_usd_micros=10_000,
        base_l1_gas_usd_micros=8_000,
        latency_drift_bps=2,
        min_net_edge_bps=5,
    )

    basis = evaluate_funding_basis(
        instrument="XYZ-NVDA-PERP",
        proceeds_bid_s_usd_micros=10_050_000_000,
        cost_ask_b_usd_micros=10_000_000_000,
        expected_funding_usd_micros=8_000_000,
        fees_usd_micros=6_000_000,
        borrow_usd_micros=2_000_000,
        gas_usd_micros=500_000,
        hedge_slippage_usd_micros=2_000_000,
        gap_reserve_usd_micros=3_000_000,
        tail_charge_usd_micros=2_000_000,
        session_status=SessionStatus.REGULAR,
        liquidation_distance_bps=3_500,
        min_liquidation_distance_bps=1_500,
        min_net_edge_bps=10,
    )

    # HedgeGroup saga: duplicate fill dedup + stale-position phantom-delta HALT drill
    policy = HedgePolicy(
        max_child_order_base=5 * 10**18,
        min_hedge_notional_usd_micros=100_000_000,
        max_accumulate_wait_ms=1_000,
        max_unhedged_notional_ms=30_000 * 5_000_000_000,
        base_decimals=18,
    )
    group = HedgeGroup(
        group_id="radar-saga-1",
        instrument="ETH-USDC",
        primary_venue="base_slipstream",
        hedge_venue="hyperliquid",
        target_qty_base=2 * 10**18,
    )
    group, _ = apply_hedge_event(group, ReserveCapital(now_ms, "res-1", 6_000_000_000), policy)
    group, _ = apply_hedge_event(group, StartQuoting(now_ms + 1, "ord-p1"), policy)
    group, d_ack = apply_hedge_event(group, PrimaryAck(now_ms + 2, "ord-p1", 2 * 10**18), policy)
    fill_evt = FillConfirmed(
        now_ms + 10,
        FillRecord(
            "base_slipstream",
            "ord-p1",
            "fill-1",
            FillLeg.PRIMARY,
            10**18,
            2_500_000_000,
            now_ms + 10,
        ),
    )
    group, d_fill1 = apply_hedge_event(group, fill_evt, policy)
    group, d_dup = apply_hedge_event(group, fill_evt, policy)
    group, d_halt = apply_hedge_event(
        group,
        AuthoritativePositionMismatch(
            event_ms=now_ms + 20,
            authoritative_primary_base=3 * 10**18,
            authoritative_hedge_base=0,
            reconciliation_version=1,
        ),
        policy,
    )

    if mode == "public-shadow":
        lakehouse = probe_remote_aleph_lakehouse(ssh_host=ssh_host, timeout_s=5)
        lakehouse_dict = {
            "probed": True,
            "ssh_host": lakehouse.ssh_host,
            "reachable": lakehouse.reachable,
            "subdirectories": lakehouse.subdirectories,
            "error": lakehouse.error,
        }
    else:
        lakehouse_dict = {
            "probed": False,
            "ssh_host": ssh_host,
            "reachable": None,
            "subdirectories": {},
            "error": None,
        }

    shm_sha256 = sha256_hex(shm_path.read_bytes())

    return {
        "aleph_shm_v12": {
            "file_name": shm_path.name,
            "file_sha256": shm_sha256,
            "python_binance_bid_micros": py_binance.bid_usd_micros if py_binance else None,
            "rust_binance_bid_price": rs_binance["bid_price"],
            "python_hl_bid_micros": py_hl.bid_usd_micros if py_hl else None,
            "rust_hl_bid_price": rs_hl["bid_price"],
            "cross_language_match": (
                py_binance is not None
                and py_hl is not None
                and py_binance.bid_usd_micros == round(float(rs_binance["bid_price"]) * 1_000_000)
                and py_hl.bid_usd_micros == round(float(rs_hl["bid_price"]) * 1_000_000)
            ),
        },
        "remote_lakehouse_probe": lakehouse_dict,
        "cex_dex_lead_lag": {
            "approved": lead_lag.approved,
            "gross_spread_usd_micros": lead_lag.gross_spread_usd_micros,
            "worst_case_net_usd_micros": lead_lag.worst_case_net_usd_micros,
            "edge_bps": lead_lag.edge_bps,
        },
        "funding_basis": {
            "approved": basis.approved,
            "net_edge_usd_micros": basis.net_edge_usd_micros,
            "edge_bps": basis.edge_bps,
        },
        "hedge_group_saga": {
            "ack_generated_hedge": len(d_ack) > 0,
            "first_fill_generated_hedge": len(d_fill1) == 1,
            "duplicate_fill_was_noop": len(d_dup) == 0,
            "phantom_delta_state": group.state.value,
            "halt_directives": len(d_halt),
            "halted_cleanly": group.state is HedgeGroupState.HALTED,
        },
    }


def _run_evm_sync_and_liquidation_engine(
    *,
    now_ms: int,
    bridge: FastpathBridge | None = None,
) -> dict[str, Any]:
    active_bridge = bridge if bridge is not None else FastpathBridge()
    weth = _addr("11")
    usdc = _addr("22")
    pool_v2_id = _addr("f1")
    pool_v3_id = _addr("f2")

    head0 = 57_800_000
    hash0 = _hash32(b"radar-evm-sync-b0")
    hash1 = _hash32(b"radar-evm-sync-b1")
    hash2_fork = _hash32(b"radar-evm-sync-b2-fork")
    tick_init = -196_000
    sqrt_init = active_bridge.sqrt_price_at_tick(tick_init)

    sync = IncrementalPoolStateSynchronizer(
        initial_pools=(
            PoolNode(
                chain_id=BASE_CHAIN_ID,
                pool_id=pool_v2_id,
                kind=PoolKind.V2,
                token0=weth,
                token1=usdc,
                decimals0=18,
                decimals1=6,
                fee_pips=3000,
                reserve0=100 * 10**18,
                reserve1=320_000 * 10**6,
                block_number=head0,
                timestamp_ms=now_ms,
            ),
            PoolNode(
                chain_id=BASE_CHAIN_ID,
                pool_id=pool_v3_id,
                kind=PoolKind.V3,
                token0=weth,
                token1=usdc,
                decimals0=18,
                decimals1=6,
                fee_pips=500,
                sqrt_price_x96=sqrt_init,
                tick=tick_init,
                liquidity=10_000_000_000_000_000,
                ticks=(
                    TickLiquidity(tick=-197_000, liquidity_net=10_000_000_000_000_000),
                    TickLiquidity(tick=-195_000, liquidity_net=-10_000_000_000_000_000),
                ),
                block_number=head0,
                timestamp_ms=now_ms,
            ),
        ),
        head_block_number=head0,
        head_block_hash=hash0,
    )

    tick_post = -195_950
    sqrt_post = active_bridge.sqrt_price_at_tick(tick_post)
    events_b1 = (
        EvmPoolLogEvent(
            chain_id=BASE_CHAIN_ID,
            block_number=head0 + 1,
            block_hash=hash1,
            parent_hash=hash0,
            tx_index=0,
            log_index=0,
            pool_id=pool_v2_id,
            topic0=V2_SYNC_TOPIC,
            topics=(V2_SYNC_TOPIC,),
            data_hex="0x" + _u256_word(120 * 10**18) + _u256_word(408_000 * 10**6),
        ),
        EvmPoolLogEvent(
            chain_id=BASE_CHAIN_ID,
            block_number=head0 + 1,
            block_hash=hash1,
            parent_hash=hash0,
            tx_index=1,
            log_index=0,
            pool_id=pool_v3_id,
            topic0=V3_SWAP_TOPIC,
            topics=(V3_SWAP_TOPIC, _topic_addr("aa"), _topic_addr("bb")),
            data_hex=(
                "0x"
                + _i256_word(-(10**18))
                + _i256_word(3_400 * 10**6)
                + _u256_word(sqrt_post)
                + _u256_word(10_000_000_000_000_000)
                + _i256_word(tick_post)
            ),
        ),
    )
    applied_b1 = sync.apply_block_logs(head0 + 1, hash1, hash0, events_b1)
    sync.apply_block_logs(head0 + 2, hash2_fork, hash1, ())

    reorg_detected = False
    try:
        sync.apply_block_logs(head0 + 3, _hash32(b"radar-evm-sync-b3-conflict"), hash1, ())
    except ReorgDetectedError:
        reorg_detected = True
    sync.rollback_to_block(head0 + 1, hash1)

    synced_graph = sync.to_fastpath_graph(bridge=active_bridge)
    oracle_weth_in_usdc_wad = 3_150 * 10**6  # 1e18 WETH = 3,150e6 USDC
    positions = (
        BorrowerPositionSnapshot(
            protocol="morpho_blue",
            market_id=_hash32(b"morpho-weth-usdc-base"),
            borrower=_addr("71"),
            debt_token=usdc,
            collateral_token=weth,
            debt_amount_raw=20_000 * 10**6,
            collateral_amount_raw=8 * 10**18,
            health_factor_wad=92 * 10**16,
            close_factor_bps=5_000,
            liquidation_bonus_bps=500,
            oracle_price_collateral_in_debt_wad=oracle_weth_in_usdc_wad,
            block_number=head0 + 1,
            block_hash=hash1,
        ),
        BorrowerPositionSnapshot(
            protocol="aave_v3",
            market_id=_addr("82"),
            borrower=_addr("72"),
            debt_token=usdc,
            collateral_token=weth,
            debt_amount_raw=5_000 * 10**6,
            collateral_amount_raw=5 * 10**18,
            health_factor_wad=115 * 10**16,  # healthy -> skipped
            close_factor_bps=5_000,
            liquidation_bonus_bps=500,
            oracle_price_collateral_in_debt_wad=oracle_weth_in_usdc_wad,
            block_number=head0 + 1,
            block_hash=hash1,
        ),
    )
    liq_candidates = FlashLiquidationScanner.scan(
        positions,
        synced_graph,
        FlashLiquidationConfig(
            flash_fee_bps=0,
            gas_cost_in_debt_raw=100_000,
            min_net_profit_debt_raw=1_000_000,
            max_repay_debt_raw=15_000 * 10**6,
        ),
    )
    top_liq = liq_candidates[0] if liq_candidates else None
    return {
        "head_block_number": sync.head_block_number,
        "head_block_hash": sync.head_block_hash,
        "sync_events_applied": applied_b1,
        "reorg_detected": reorg_detected,
        "rollback_restored_head": sync.head_block_number == head0 + 1
        and sync.head_block_hash == hash1,
        "positions_evaluated": len(positions),
        "liquidation_candidates_found": len(liq_candidates),
        "top_liquidation": (
            {
                "protocol": top_liq.protocol,
                "borrower": top_liq.borrower,
                "repay_debt_raw": top_liq.repay_debt_raw,
                "seized_collateral_raw": top_liq.seized_collateral_raw,
                "swap_pool_id": top_liq.swap_pool_id,
                "swap_out_debt_raw": top_liq.swap_out_debt_raw,
                "net_profit_debt_raw": top_liq.net_profit_debt_raw,
                "execution_eligible": top_liq.execution_eligible,
            }
            if top_liq is not None
            else None
        ),
        "execution_eligible": False,
    }


def _synthetic_base_time_transport(now_ms: int) -> Callable[[str, bytes, float], bytes]:
    sec = now_ms // 1000
    millis_part = 400
    ts_ms = sec * 1000 + millis_part
    block_num = 57_800_000
    block_hash = _hash32(b"radar-basetime-synthetic-block")

    def _transport(_url: str, body: bytes, _timeout: float) -> bytes:
        decoded = json.loads(body.decode("utf-8"))
        if isinstance(decoded, dict):
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": decoded["id"],
                    "result": {
                        "number": hex(block_num),
                        "hash": block_hash,
                        "timestamp": hex(sec),
                        "timestampMs": hex(ts_ms),
                    },
                }
            ).encode("utf-8")
        return json.dumps(
            [
                {"jsonrpc": "2.0", "id": 2, "result": "0x" + _u256_word(ts_ms)},
                {"jsonrpc": "2.0", "id": 3, "result": "0x" + _u256_word(millis_part)},
            ]
        ).encode("utf-8")

    return _transport


def _run_base_time_predeploy_engine(
    *,
    mode: str,
    now_ms: int,
    base_rpc_url: str,
    transport: Callable[[str, bytes, float], bytes] | None = None,
) -> dict[str, Any]:
    active_transport = (
        transport
        if transport is not None
        else (_synthetic_base_time_transport(now_ms) if mode == "synthetic" else None)
    )
    try:
        receipt = verify_base_time_predeploy(
            base_rpc_url,
            block_tag="latest",
            timeout_s=8.0,
            max_requests=4,
            transport=active_transport,
        )
        return {
            "status": "synthetic_verified" if mode == "synthetic" else "ok",
            "predeploy_address": BASE_TIME,
            "chain_id": receipt.chain_id,
            "rpc_origin": receipt.rpc_origin,
            "block_number": receipt.block_number,
            "block_hash": receipt.block_hash,
            "header_timestamp": receipt.header_timestamp,
            "header_timestamp_ms": receipt.header_timestamp_ms,
            "predeploy_timestamp_ms": receipt.predeploy_timestamp_ms,
            "predeploy_millis_part": receipt.predeploy_millis_part,
            "header_matches_predeploy": (
                receipt.header_timestamp_ms == receipt.predeploy_timestamp_ms
                if receipt.header_timestamp_ms is not None
                else None
            ),
            "requests_used": receipt.requests_used,
            "max_requests": receipt.max_requests,
            "header_request_sha256": receipt.header_request_sha256,
            "header_response_sha256": receipt.header_response_sha256,
            "batch_request_sha256": receipt.batch_request_sha256,
            "batch_response_sha256": receipt.batch_response_sha256,
            "error": None,
            "execution_eligible": False,
        }
    except (RpcError, OSError, ValueError) as exc:
        return {
            "status": "error",
            "predeploy_address": BASE_TIME,
            "chain_id": BASE_CHAIN_ID,
            "rpc_origin": base_rpc_url,
            "block_number": None,
            "block_hash": None,
            "header_timestamp": None,
            "header_timestamp_ms": None,
            "predeploy_timestamp_ms": None,
            "predeploy_millis_part": None,
            "header_matches_predeploy": None,
            "requests_used": 0,
            "max_requests": 4,
            "header_request_sha256": None,
            "header_response_sha256": None,
            "batch_request_sha256": None,
            "batch_response_sha256": None,
            "error": str(exc),
            "execution_eligible": False,
        }


def _run_stage7_portfolio_allocator_engine() -> dict[str, Any]:
    allocator = PortfolioAllocator(
        PortfolioAllocatorConfig(
            min_lcb_edge_bps=5,
            max_tail_loss_99_bps=1_500,
            max_single_strategy_share_bps=5_000,
        )
    )
    reserves = PortfolioReserves(
        lp_unwind_gas_usd_micros=25_000_000,
        perp_margin_buffer_usd_micros=50_000_000,
        incident_cash_usd_micros=50_000_000,
        ops_reserve_usd_micros=25_000_000,
    )
    domain_caps = (
        ExposureDomainCap("chain", "base", 300_000_000),
        ExposureDomainCap("sequencer", "base", 300_000_000),
        ExposureDomainCap("stablecoin", "usdc", 320_000_000),
        ExposureDomainCap("venue", "uniswapx", 175_000_000),
    )
    tracks = (
        StrategyTrackCandidate(
            strategy_id="base_dutch_v3_filler_shadow",
            stage=3,
            current_allocation_usd_micros=100_000_000,
            capacity_usd_micros=200_000_000,
            max_step_up_usd_micros=75_000_000,
            lcb_net_edge_bps=24,
            expected_drawdown_bps=120,
            tail_loss_99_bps=350,
            evidence_age_seconds=120,
            max_evidence_age_seconds=900,
            exposures=(("chain", "base"), ("sequencer", "base"), ("venue", "uniswapx")),
        ),
        StrategyTrackCandidate(
            strategy_id="base_v4_atomic_liq_shadow",
            stage=2,
            current_allocation_usd_micros=50_000_000,
            capacity_usd_micros=180_000_000,
            max_step_up_usd_micros=75_000_000,
            lcb_net_edge_bps=18,
            expected_drawdown_bps=150,
            tail_loss_99_bps=400,
            evidence_age_seconds=60,
            max_evidence_age_seconds=900,
            exposures=(("chain", "base"), ("sequencer", "base"), ("stablecoin", "usdc")),
        ),
        StrategyTrackCandidate(
            strategy_id="aleph_cross_venue_basis_shadow",
            stage=4,
            current_allocation_usd_micros=50_000_000,
            capacity_usd_micros=150_000_000,
            max_step_up_usd_micros=60_000_000,
            lcb_net_edge_bps=14,
            expected_drawdown_bps=180,
            tail_loss_99_bps=500,
            evidence_age_seconds=45,
            max_evidence_age_seconds=900,
            exposures=(("stablecoin", "usdc"), ("venue", "hyperliquid")),
        ),
        StrategyTrackCandidate(
            strategy_id="base_launchpad_unvetted_legacy",
            stage=6,
            current_allocation_usd_micros=25_000_000,
            capacity_usd_micros=100_000_000,
            max_step_up_usd_micros=10_000_000,
            lcb_net_edge_bps=-15,
            expected_drawdown_bps=600,
            tail_loss_99_bps=2_500,
            evidence_age_seconds=100,
            max_evidence_age_seconds=900,
            exposures=(("chain", "base"),),
        ),
    )
    report = allocator.allocate(
        total_nav_usd_micros=500_000_000,
        reserves=reserves,
        tracks=tracks,
        domain_caps=domain_caps,
    )
    return {
        "total_nav_usd_micros": report.total_nav_usd_micros,
        "segregated_reserves_usd_micros": report.segregated_reserves_usd_micros,
        "deployable_budget_usd_micros": report.deployable_budget_usd_micros,
        "allocated_total_usd_micros": report.allocated_total_usd_micros,
        "unallocated_cash_usd_micros": report.unallocated_cash_usd_micros,
        "reserve_deficit_usd_micros": report.reserve_deficit_usd_micros,
        "domain_utilization_usd_micros": report.domain_utilization_usd_micros,
        "report_sha256": report.report_sha256,
        "decisions": [
            {
                **asdict(d),
                "reasons": list(d.reasons),
                "binding_constraints": list(d.binding_constraints),
            }
            for d in report.decisions
        ],
        "execution_eligible": report.execution_eligible,
    }


def _strict_reth_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key in rETH research JSON")
    for key in ("execution_eligible", "release_permitted"):
        if key in obj and obj[key] is not False:
            raise ValueError(f"rETH research {key} must be false")
    return obj


def _reject_reth_float(token: str) -> Any:
    raise ValueError(f"floating-point literal forbidden in rETH research JSON: {token!r}")


def _read_verified_reth_artifact(path: Path, *, hash_key: str, label: str) -> dict[str, Any]:
    """Read a non-symlink bounded rETH JSON artifact and verify non-authority + self-hash."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > _RETH_ARTIFACT_JSON_LIMIT:
            raise ValueError(f"{label} must be a bounded regular JSON file")
        raw = handle.read(_RETH_ARTIFACT_JSON_LIMIT + 1)
    if len(raw) > _RETH_ARTIFACT_JSON_LIMIT:
        raise ValueError(f"{label} exceeds bounded size limit")
    parsed = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_strict_reth_object,
        parse_constant=_reject_reth_float,
        parse_float=_reject_reth_float,
    )
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} must be a JSON object")
    if parsed.get("execution_eligible") is not False:
        raise ValueError(f"{label} execution_eligible must be false")
    if parsed.get("release_permitted") is not False:
        raise ValueError(f"{label} release_permitted must be false")
    if "promotion_evaluated" in parsed and parsed["promotion_evaluated"] is not False:
        raise ValueError(f"{label} promotion_evaluated must be false")
    declared_hash = parsed.get(hash_key)
    if not isinstance(declared_hash, str) or _SHA256_RE.fullmatch(declared_hash) is None:
        raise ValueError(f"{label} missing valid {hash_key}")
    body = {k: v for k, v in parsed.items() if k != hash_key}
    expected_hash = sha256_hex(canonical_json(body))
    if declared_hash != expected_hash:
        raise ValueError(f"{label} {hash_key} mismatch")
    return parsed


def _reth_opt_nonneg_int(section: dict[str, Any], key: str, label: str) -> int | None:
    if key not in section or section[key] is None:
        return None
    val = section[key]
    if type(val) is not int or val < 0:
        raise ValueError(f"{label}.{key} must be a non-negative strict integer")
    return val


def _reth_opt_nonneg_uint_or_str(section: dict[str, Any], key: str, label: str) -> int | None:
    if key not in section or section[key] is None:
        return None
    val = section[key]
    if type(val) is int:
        if val < 0:
            raise ValueError(f"{label}.{key} must be non-negative")
        return val
    if isinstance(val, str) and _CANONICAL_UINT_STR_RE.fullmatch(val) is not None:
        return int(val)
    raise ValueError(f"{label}.{key} must be a non-negative integer or canonical decimal string")


def _reth_opt_bool(section: dict[str, Any], key: str, label: str) -> bool | None:
    if key not in section or section[key] is None:
        return None
    val = section[key]
    if type(val) is not bool:
        raise ValueError(f"{label}.{key} must be a boolean")
    return val


def _reth_req_nonneg_int(section: dict[str, Any], key: str, label: str) -> int:
    val = section.get(key)
    if type(val) is not int or val < 0:
        raise ValueError(f"{label}.{key} must be a non-negative strict integer")
    return val


def _require_nested_non_authority(
    obj: Any,
    label: str,
    *,
    require_direct_gate_false: bool = False,
) -> None:
    if isinstance(obj, dict):
        for flag in ("execution_eligible", "release_permitted", "promotion_evaluated"):
            if flag in obj and obj[flag] is not False:
                raise ValueError(f"{label} nested {flag} must be false")
        if (
            require_direct_gate_false
            and "counts_toward_direct_5bps_gate" in obj
            and obj["counts_toward_direct_5bps_gate"] is not False
        ):
            raise ValueError(f"{label} nested counts_toward_direct_5bps_gate must be false")
        for child in obj.values():
            _require_nested_non_authority(
                child,
                label,
                require_direct_gate_false=require_direct_gate_false,
            )
    elif isinstance(obj, list):
        for child in obj:
            _require_nested_non_authority(
                child,
                label,
                require_direct_gate_false=require_direct_gate_false,
            )


def _parse_opt_ratio_dict(raw: Any, label: str) -> dict[str, str] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"numerator", "denominator"}:
        raise ValueError(f"{label} must be a rational {{numerator, denominator}} object or null")
    num = raw["numerator"]
    den = raw["denominator"]
    if (
        not isinstance(num, str)
        or _CANONICAL_UINT_STR_RE.fullmatch(num) is None
        or not isinstance(den, str)
        or _CANONICAL_POS_UINT_STR_RE.fullmatch(den) is None
    ):
        raise ValueError(f"{label} carries invalid rational numerator/denominator")
    return {"numerator": num, "denominator": den}


def _empty_reth_campaign_summary() -> dict[str, Any]:
    return {
        "available": False,
        "dashboard_sha256": None,
        "from_block": None,
        "to_block": None,
        "block_span": None,
        "input_slices": None,
        "burns": None,
        "receipts": None,
        "requests_used": None,
        "phase1_gates_passed": None,
        "phase1_gates_total": None,
        "gates": {},
        "promotion_evaluated": False,
    }


def _empty_reth_direct_quote_summary() -> dict[str, Any]:
    return {
        "available": False,
        "report_sha256": None,
        "status": None,
        "plan_pin_matched": None,
        "level_matches": None,
        "curve_pairs": None,
        "paired_transactions": None,
        "known_direct_transactions": None,
        "paired_share_of_known_direct_bps": None,
        "pooled_median_abs_error_bps": None,
        "fixed_size_blockers": [],
    }


def _empty_reth_split_routing_summary() -> dict[str, Any]:
    return {
        "available": False,
        "report_sha256": None,
        "burns_evaluated": None,
        "multitick_feasible": None,
        "single_tick_feasible": None,
        "mega_burns_rescued": None,
        "split_wins_count": None,
        "tri_split_3leg_gas": None,
        "savings_vs_best_single_wei": None,
        "rust_parity_mismatches": None,
    }


def _normalize_reth_gate_entry(gate_name: str, gate_obj: Any) -> dict[str, Any]:
    if not isinstance(gate_name, str) or not gate_name.strip():
        raise ValueError("campaign gate name must be a non-empty string")
    if not isinstance(gate_obj, dict):
        raise ValueError(f"campaign gate {gate_name!r} must be a JSON object")
    passed = gate_obj.get("passed")
    if type(passed) is not bool:
        raise ValueError(f"campaign gate {gate_name!r} passed must be a boolean")
    status = gate_obj.get("status")
    if status is not None and not isinstance(status, str):
        raise ValueError(f"campaign gate {gate_name!r} status must be a string")
    detail = gate_obj.get("detail")
    if detail is not None and not isinstance(detail, str):
        raise ValueError(f"campaign gate {gate_name!r} detail must be a string")
    value: int | str | None = None
    if "value" in gate_obj and gate_obj["value"] is not None:
        raw_val = gate_obj["value"]
        if type(raw_val) is not int and not isinstance(raw_val, str):
            raise ValueError(f"campaign gate {gate_name!r} value must be int or str")
        value = raw_val
    elif "current" in gate_obj and gate_obj["current"] is not None:
        value = _reth_opt_nonneg_int(gate_obj, "current", f"campaign.gates.{gate_name}")
    elif "gap_count" in gate_obj and gate_obj["gap_count"] is not None:
        value = _reth_opt_nonneg_int(gate_obj, "gap_count", f"campaign.gates.{gate_name}")

    if detail is None:
        prefix = status or ("PASS" if passed else "FAIL")
        current = _reth_opt_nonneg_int(gate_obj, "current", f"campaign.gates.{gate_name}")
        target = _reth_opt_nonneg_int(gate_obj, "target", f"campaign.gates.{gate_name}")
        gap_count = _reth_opt_nonneg_int(gate_obj, "gap_count", f"campaign.gates.{gate_name}")
        missing_blocks = _reth_opt_nonneg_int(
            gate_obj, "missing_blocks", f"campaign.gates.{gate_name}"
        )
        if current is not None and target is not None:
            detail = f"{prefix} ({current}/{target})"
        elif gap_count is not None:
            if missing_blocks is not None:
                detail = f"{prefix} (gaps={gap_count}, missing_blocks={missing_blocks})"
            else:
                detail = f"{prefix} (gaps={gap_count})"
        else:
            detail = prefix

    entry: dict[str, Any] = {"passed": passed, "detail": detail}
    if status is not None:
        entry["status"] = status
    if value is not None:
        entry["value"] = value
    return entry


def _ingest_reth_dashboard(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="dashboard_sha256", label="reth dashboard")
    panel = doc.get("panel_summary")
    phase1 = doc.get("phase1_gates")
    if not isinstance(panel, dict) or not isinstance(phase1, dict):
        raise ValueError("reth dashboard missing panel_summary or phase1_gates objects")
    if "promotion_evaluated" in phase1 and phase1["promotion_evaluated"] is not False:
        raise ValueError("reth dashboard phase1_gates.promotion_evaluated must be false")
    from_block = _reth_opt_nonneg_int(panel, "from_block", "panel_summary")
    to_block = _reth_opt_nonneg_int(panel, "to_block", "panel_summary")
    block_span = _reth_opt_nonneg_int(panel, "block_span", "panel_summary")
    if from_block is not None and to_block is not None:
        if to_block < from_block:
            raise ValueError("reth dashboard to_block precedes from_block")
        if block_span is not None and block_span != to_block - from_block + 1:
            raise ValueError("reth dashboard block_span conflicts with block range")
    raw_gates = phase1.get("gates")
    if not isinstance(raw_gates, dict):
        raise ValueError("reth dashboard phase1_gates.gates must be a JSON object")
    gates = {name: _normalize_reth_gate_entry(name, obj) for name, obj in raw_gates.items()}
    passed_count = _reth_opt_nonneg_int(phase1, "passed_count", "phase1_gates")
    total_count = _reth_opt_nonneg_int(phase1, "total_count", "phase1_gates")
    if gates:
        counted_passed = sum(1 for item in gates.values() if item["passed"] is True)
        counted_total = len(gates)
        if total_count is not None and total_count != counted_total:
            raise ValueError("reth dashboard phase1_gates.total_count conflicts with gates")
        if passed_count is not None and passed_count != counted_passed:
            raise ValueError("reth dashboard phase1_gates.passed_count conflicts with gates")
    return {
        "available": True,
        "dashboard_sha256": doc["dashboard_sha256"],
        "from_block": from_block,
        "to_block": to_block,
        "block_span": block_span,
        "input_slices": _reth_opt_nonneg_int(panel, "input_slices", "panel_summary"),
        "burns": _reth_opt_nonneg_int(panel, "burns", "panel_summary"),
        "receipts": _reth_opt_nonneg_int(panel, "receipts", "panel_summary"),
        "requests_used": _reth_opt_nonneg_int(panel, "requests_used", "panel_summary"),
        "phase1_gates_passed": passed_count,
        "phase1_gates_total": total_count,
        "gates": gates,
        "promotion_evaluated": False,
    }


def _normalize_direct_blockers(raw_blockers: Any, reason: Any) -> list[str]:
    if raw_blockers is None:
        if isinstance(reason, str) and reason.strip():
            return [reason]
        return []
    if isinstance(raw_blockers, list):
        if not all(isinstance(item, str) and item.strip() for item in raw_blockers):
            raise ValueError("direct replay fixed_size_blockers list must contain strings")
        return list(raw_blockers)
    if isinstance(raw_blockers, dict):
        unknown = set(raw_blockers) - _DIRECT_BLOCKER_KEYS
        if unknown:
            raise ValueError(f"unknown direct replay fixed_size_blockers keys: {sorted(unknown)}")
        out: list[str] = []
        pools = raw_blockers.get("pools_without_level_matches", [])
        if not isinstance(pools, list) or not all(isinstance(p, str) and p.strip() for p in pools):
            raise ValueError("pools_without_level_matches must be a list of strings")
        if pools:
            out.append(f"pools_without_level_matches:{len(pools)}")
        gaps = _reth_opt_nonneg_int(raw_blockers, "burns_in_capture_gaps", "fixed_size_blockers")
        if gaps:
            out.append(f"burns_in_capture_gaps:{gaps}")
        outside = _reth_opt_nonneg_int(raw_blockers, "burns_outside_panel", "fixed_size_blockers")
        if outside:
            out.append(f"burns_outside_panel:{outside}")
        unmatched = raw_blockers.get("transactions_without_level_match", {})
        if not isinstance(unmatched, dict):
            raise ValueError("transactions_without_level_match must be a JSON object")
        for kind, count in sorted(unmatched.items()):
            if not isinstance(kind, str) or not kind.strip():
                raise ValueError("transactions_without_level_match key must be non-empty string")
            if type(count) is not int or count < 0:
                raise ValueError("transactions_without_level_match count must be non-negative int")
            if count > 0:
                out.append(f"transactions_without_level_match:{kind}={count}")
        return out
    raise ValueError("direct replay fixed_size_blockers must be a list or object")


def _pick_consistent_int(
    primary: dict[str, Any],
    primary_key: str,
    secondary: dict[str, Any],
    secondary_key: str,
    label: str,
) -> int | None:
    a = _reth_opt_nonneg_int(primary, primary_key, label)
    b = _reth_opt_nonneg_int(secondary, secondary_key, label)
    if a is not None and b is not None and a != b:
        raise ValueError(f"conflicting {label} values for {primary_key}/{secondary_key}")
    return a if a is not None else b


def _ingest_reth_direct_replay(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth direct replay")
    dqv = doc.get("direct_quote_validation")
    if dqv is None:
        dqv = doc
    if not isinstance(dqv, dict):
        raise ValueError("reth direct replay direct_quote_validation must be a JSON object")
    if "promotion_evaluated" in dqv and dqv["promotion_evaluated"] is not False:
        raise ValueError("reth direct replay promotion_evaluated must be false")
    status = dqv.get("status")
    if not isinstance(status, str) or status not in _DIRECT_QUOTE_STATUSES:
        raise ValueError("reth direct replay status invalid")
    coverage_raw = dqv.get("coverage")
    if coverage_raw is not None and not isinstance(coverage_raw, dict):
        raise ValueError("reth direct replay coverage must be a JSON object")
    coverage: dict[str, Any] = coverage_raw or {}
    level_matches = _pick_consistent_int(
        coverage, "level_matches", dqv, "level_matches", "direct_quote_validation"
    )
    curve_pairs = _pick_consistent_int(
        coverage, "curve_pairs", dqv, "curve_pairs", "direct_quote_validation"
    )
    paired_tx = _pick_consistent_int(
        coverage, "paired_transactions", dqv, "paired_transactions", "direct_quote_validation"
    )
    known_direct = _pick_consistent_int(
        coverage,
        "known_direct_transactions",
        dqv,
        "known_direct_transactions",
        "direct_quote_validation",
    )
    paired_share_bps = _pick_consistent_int(
        coverage,
        "paired_share_of_known_direct_bps",
        dqv,
        "paired_share_of_known_direct_bps",
        "direct_quote_validation",
    )
    pooled_median_bps = _pick_consistent_int(
        dqv,
        "pooled_median_abs_error_bps",
        dqv,
        "median_absolute_error_bps",
        "direct_quote_validation",
    )
    blockers = _normalize_direct_blockers(dqv.get("fixed_size_blockers"), dqv.get("reason"))
    if (
        level_matches is not None
        and curve_pairs is not None
        and paired_tx is not None
        and level_matches + curve_pairs != paired_tx
    ):
        raise ValueError("reth direct replay paired_transactions mismatch")
    if paired_tx is not None and known_direct is not None and paired_tx > known_direct:
        raise ValueError("reth direct replay paired_transactions exceeds known_direct_transactions")
    if paired_share_bps is not None and paired_share_bps > 10_000:
        raise ValueError("reth direct replay paired_share_of_known_direct_bps exceeds 10000")
    if status == "within_threshold" and blockers:
        raise ValueError("reth direct replay within_threshold cannot have blockers")
    return {
        "available": True,
        "report_sha256": doc["report_sha256"],
        "status": status,
        "plan_pin_matched": _reth_opt_bool(dqv, "plan_pin_matched", "direct_quote_validation"),
        "level_matches": level_matches,
        "curve_pairs": curve_pairs,
        "paired_transactions": paired_tx,
        "known_direct_transactions": known_direct,
        "paired_share_of_known_direct_bps": paired_share_bps,
        "pooled_median_abs_error_bps": pooled_median_bps,
        "fixed_size_blockers": blockers,
    }


def _ingest_reth_split_backtest(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth split backtest")
    totals = doc.get("totals")
    if not isinstance(totals, dict):
        raise ValueError("reth split backtest totals must be a JSON object")
    parameters_raw = doc.get("parameters")
    if parameters_raw is not None and not isinstance(parameters_raw, dict):
        raise ValueError("reth split backtest parameters must be a JSON object")
    parameters: dict[str, Any] = parameters_raw or {}
    route_gas_raw = parameters.get("route_gas_units")
    if route_gas_raw is not None and not isinstance(route_gas_raw, dict):
        raise ValueError("reth split backtest route_gas_units must be a JSON object")
    route_gas: dict[str, Any] = route_gas_raw or {}
    route_engine_raw = doc.get("route_engine")
    if route_engine_raw is not None and not isinstance(route_engine_raw, dict):
        raise ValueError("reth split backtest route_engine must be a JSON object")
    route_engine: dict[str, Any] = route_engine_raw or {}
    rust_kernel_raw = route_engine.get("rust_kernel")
    if rust_kernel_raw is not None and not isinstance(rust_kernel_raw, dict):
        raise ValueError("reth split backtest rust_kernel must be a JSON object")
    rust_kernel: dict[str, Any] = rust_kernel_raw or {}

    burns_evaluated = _pick_consistent_int(
        totals, "total_burns_replayed", totals, "burns_evaluated", "split_routing"
    )
    multitick = _pick_consistent_int(
        totals, "bitmap_feasible_burns", totals, "multitick_feasible", "split_routing"
    )
    single_tick = _pick_consistent_int(
        totals, "single_tick_feasible_burns", totals, "single_tick_feasible", "split_routing"
    )
    mega_rescued = _pick_consistent_int(
        totals, "bitmap_rescued_megaburns", totals, "mega_burns_rescued", "split_routing"
    )
    split_wins = _pick_consistent_int(
        totals, "split_beats_single_burns", totals, "split_wins_count", "split_routing"
    )
    tri_gas = _pick_consistent_int(
        parameters, "tri_split_3leg_gas", route_gas, "tri", "split_routing"
    )
    savings_a = _reth_opt_nonneg_uint_or_str(
        totals, "total_split_vs_single_venue_savings_wei", "split_routing"
    )
    savings_b = _reth_opt_nonneg_uint_or_str(totals, "savings_vs_best_single_wei", "split_routing")
    if savings_a is not None and savings_b is not None and savings_a != savings_b:
        raise ValueError("conflicting split_routing savings_vs_best_single_wei values")
    savings_wei = savings_a if savings_a is not None else savings_b
    rust_mismatches = _pick_consistent_int(
        rust_kernel, "rust_parity_mismatches", totals, "rust_parity_mismatches", "split_routing"
    )

    if burns_evaluated is not None:
        for count in (multitick, single_tick, mega_rescued, split_wins):
            if count is not None and count > burns_evaluated:
                raise ValueError("reth split backtest count exceeds burns_evaluated")
    if multitick is not None:
        if mega_rescued is not None and mega_rescued > multitick:
            raise ValueError("reth split backtest mega_burns_rescued exceeds multitick_feasible")
        if split_wins is not None and split_wins > multitick:
            raise ValueError("reth split backtest split_wins_count exceeds multitick_feasible")
    if (
        burns_evaluated is not None
        and single_tick is not None
        and mega_rescued is not None
        and single_tick + mega_rescued > burns_evaluated
    ):
        raise ValueError("reth split backtest rescued + single_tick exceeds burns_evaluated")

    return {
        "available": True,
        "report_sha256": doc["report_sha256"],
        "burns_evaluated": burns_evaluated,
        "multitick_feasible": multitick,
        "single_tick_feasible": single_tick,
        "mega_burns_rescued": mega_rescued,
        "split_wins_count": split_wins,
        "tri_split_3leg_gas": tri_gas,
        "savings_vs_best_single_wei": savings_wei,
        "rust_parity_mismatches": rust_mismatches,
    }


def _ingest_reth_burn_research(
    *,
    dashboard_json: Path | None,
    direct_replay_json: Path | None,
    split_backtest_json: Path | None,
) -> dict[str, Any] | None:
    if dashboard_json is None and direct_replay_json is None and split_backtest_json is None:
        return None
    campaign = (
        _ingest_reth_dashboard(dashboard_json)
        if dashboard_json is not None
        else _empty_reth_campaign_summary()
    )
    direct_quote = (
        _ingest_reth_direct_replay(direct_replay_json)
        if direct_replay_json is not None
        else _empty_reth_direct_quote_summary()
    )
    split_routing = (
        _ingest_reth_split_backtest(split_backtest_json)
        if split_backtest_json is not None
        else _empty_reth_split_routing_summary()
    )
    return {
        "available": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "campaign": campaign,
        "direct_quote_validation": direct_quote,
        "split_routing": split_routing,
    }


def _ingest_reth_minipool_oracle(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth minipool oracle")
    _require_nested_non_authority(doc, "reth minipool oracle", require_direct_gate_false=True)
    if doc.get("schema") != _MINIPOOL_ORACLE_SCHEMA:
        raise ValueError(f"reth minipool oracle schema must be {_MINIPOOL_ORACLE_SCHEMA!r}")
    if doc.get("counts_toward_direct_5bps_gate") is not False:
        raise ValueError("reth minipool oracle counts_toward_direct_5bps_gate must be false")
    if doc.get("promotion_evaluated") is not False:
        raise ValueError("reth minipool oracle promotion_evaluated must be false")

    share_source = doc.get("share_source")
    if not isinstance(share_source, str) or share_source not in _MINIPOOL_SHARE_SOURCES:
        raise ValueError("reth minipool oracle share_source invalid")
    strictly_causal = doc.get("strictly_causal_onchain_verified")
    if type(strictly_causal) is not bool:
        raise ValueError("reth minipool oracle strictly_causal_onchain_verified must be a boolean")
    if strictly_causal and share_source != "onchain_multicall_verified":
        raise ValueError(
            "reth minipool oracle strictly_causal_onchain_verified conflicts with share_source"
        )

    evaluation = doc.get("evaluation")
    if not isinstance(evaluation, dict):
        raise ValueError("reth minipool oracle evaluation must be a JSON object")
    if evaluation.get("counts_toward_direct_5bps_gate") is not False:
        raise ValueError(
            "reth minipool oracle evaluation.counts_toward_direct_5bps_gate must be false"
        )

    transactions = _reth_req_nonneg_int(evaluation, "transactions", "minipool_oracle.evaluation")
    floor_obj = evaluation.get("floor")
    any_cand_obj = evaluation.get("any_candidate")
    nat32_obj = evaluation.get("natural_32")
    if (
        not isinstance(floor_obj, dict)
        or not isinstance(any_cand_obj, dict)
        or not isinstance(nat32_obj, dict)
    ):
        raise ValueError(
            "reth minipool oracle evaluation missing floor, any_candidate, or natural_32 objects"
        )
    floor_exact_hits = _reth_req_nonneg_int(floor_obj, "exact_hits", "minipool_oracle.floor")
    any_candidate_exact_hits = _reth_req_nonneg_int(
        any_cand_obj, "exact_hits", "minipool_oracle.any_candidate"
    )
    natural_32_exact_hits = _reth_req_nonneg_int(
        nat32_obj, "exact_hits", "minipool_oracle.natural_32"
    )

    comp_static = evaluation.get("comparison_vs_static")
    if comp_static is not None:
        if not isinstance(comp_static, dict):
            raise ValueError("reth minipool oracle comparison_vs_static must be a JSON object")
        for static_key, expected_val in (
            ("oracle_floor_exact_hits", floor_exact_hits),
            ("oracle_any_candidate_exact_hits", any_candidate_exact_hits),
            ("natural_32_exact_hits", natural_32_exact_hits),
        ):
            if static_key in comp_static:
                checked = _reth_req_nonneg_int(
                    comp_static, static_key, "minipool_oracle.comparison_vs_static"
                )
                if checked != expected_val:
                    raise ValueError(f"reth minipool oracle {static_key} conflicts with summary")

    if floor_exact_hits > any_candidate_exact_hits or any_candidate_exact_hits > transactions:
        raise ValueError("reth minipool oracle exact hit counts exceed bounds")
    if natural_32_exact_hits > transactions:
        raise ValueError("reth minipool oracle natural_32_exact_hits exceeds transactions")

    return {
        "available": True,
        "schema": _MINIPOOL_ORACLE_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "share_source": share_source,
        "strictly_causal_onchain_verified": strictly_causal,
        "transactions": transactions,
        "floor_exact_hits": floor_exact_hits,
        "any_candidate_exact_hits": any_candidate_exact_hits,
        "natural_32_exact_hits": natural_32_exact_hits,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _summarize_natural_v4_validation(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("reth wsteth forward natural_v4_swap_validation must be a JSON object")
    for flag in (
        "counts_toward_direct_5bps_gate",
        "counts_toward_two_hop_threshold",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    ):
        if raw.get(flag) is not False:
            raise ValueError(f"natural_v4_swap_validation.{flag} must be false")

    total_natural_buys = _reth_req_nonneg_int(
        raw, "total_natural_buys", "natural_v4_swap_validation"
    )
    timely_paired_buys = _reth_req_nonneg_int(
        raw, "timely_paired_buys", "natural_v4_swap_validation"
    )
    if timely_paired_buys > total_natural_buys:
        raise ValueError("natural_v4_swap_validation timely_paired_buys exceeds total_natural_buys")
    median_err = _parse_opt_ratio_dict(
        raw.get("median_leg2_error_bps"), "natural_v4_swap_validation.median_leg2_error_bps"
    )
    max_err = _parse_opt_ratio_dict(
        raw.get("max_leg2_error_bps"), "natural_v4_swap_validation.max_leg2_error_bps"
    )
    if timely_paired_buys == 0 and (median_err is not None or max_err is not None):
        raise ValueError("natural_v4_swap_validation errors must be null when timely_paired_buys=0")
    if timely_paired_buys > 0 and (median_err is None or max_err is None):
        raise ValueError("natural_v4_swap_validation missing error metrics for paired buys")

    by_pool_summary: dict[str, dict[str, Any]] = {}
    raw_by_pool = raw.get("by_pool")
    if raw_by_pool is not None:
        if not isinstance(raw_by_pool, dict):
            raise ValueError("natural_v4_swap_validation.by_pool must be a JSON object")
        for pool_id, entry in sorted(raw_by_pool.items()):
            if not isinstance(pool_id, str) or not pool_id.strip() or not isinstance(entry, dict):
                raise ValueError("natural_v4_swap_validation.by_pool entry invalid")
            for flag in (
                "counts_toward_direct_5bps_gate",
                "counts_toward_two_hop_threshold",
                "execution_eligible",
                "release_permitted",
                "promotion_evaluated",
            ):
                if entry.get(flag) is not False:
                    raise ValueError(f"natural_v4_swap_validation.by_pool[{pool_id}].{flag} bad")
            p_total = _reth_req_nonneg_int(
                entry, "total_natural_buys", f"natural_v4_swap_validation.by_pool[{pool_id}]"
            )
            p_paired = _reth_req_nonneg_int(
                entry, "timely_paired_buys", f"natural_v4_swap_validation.by_pool[{pool_id}]"
            )
            if p_paired > p_total:
                raise ValueError(
                    f"natural_v4_swap_validation.by_pool[{pool_id}] paired exceeds total"
                )
            p_median = _parse_opt_ratio_dict(
                entry.get("median_leg2_error_bps"),
                f"natural_v4_swap_validation.by_pool[{pool_id}].median_leg2_error_bps",
            )
            p_max = _parse_opt_ratio_dict(
                entry.get("max_leg2_error_bps"),
                f"natural_v4_swap_validation.by_pool[{pool_id}].max_leg2_error_bps",
            )
            if p_paired == 0 and (p_median is not None or p_max is not None):
                raise ValueError(
                    f"natural_v4_swap_validation.by_pool[{pool_id}] errors must be null when 0"
                )
            if p_paired > 0 and (p_median is None or p_max is None):
                raise ValueError(
                    f"natural_v4_swap_validation.by_pool[{pool_id}] missing paired error metrics"
                )
            by_pool_summary[pool_id] = {
                "total_natural_buys": p_total,
                "timely_paired_buys": p_paired,
                "median_leg2_error_bps": p_median,
                "max_leg2_error_bps": p_max,
            }
        if by_pool_summary:
            if sum(item["total_natural_buys"] for item in by_pool_summary.values()) != (
                total_natural_buys
            ):
                raise ValueError(
                    "natural_v4_swap_validation.by_pool total_natural_buys disagrees with total"
                )
            if sum(item["timely_paired_buys"] for item in by_pool_summary.values()) != (
                timely_paired_buys
            ):
                raise ValueError(
                    "natural_v4_swap_validation.by_pool timely_paired_buys disagrees with total"
                )

    return {
        "total_natural_buys": total_natural_buys,
        "timely_paired_buys": timely_paired_buys,
        "median_leg2_error_bps": median_err,
        "max_leg2_error_bps": max_err,
        "by_pool": by_pool_summary,
        "counts_toward_direct_5bps_gate": False,
        "counts_toward_two_hop_threshold": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _ingest_reth_wsteth_forward(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth wsteth forward")
    _require_nested_non_authority(doc, "reth wsteth forward", require_direct_gate_false=True)
    if doc.get("schema") != _WSTETH_FORWARD_SCHEMA:
        raise ValueError(f"reth wsteth forward schema must be {_WSTETH_FORWARD_SCHEMA!r}")
    if doc.get("counts_toward_direct_5bps_gate") is not False:
        raise ValueError("reth wsteth forward counts_toward_direct_5bps_gate must be false")
    if doc.get("promotion_evaluated") is not False:
        raise ValueError("reth wsteth forward promotion_evaluated must be false")

    blocks_verified = _reth_req_nonneg_int(doc, "blocks_verified", "wsteth_forward")
    timely_pairs = _reth_req_nonneg_int(doc, "timely_publication_confirmed_pairs", "wsteth_forward")
    if blocks_verified < 1:
        raise ValueError("reth wsteth forward blocks_verified must be >= 1")
    if timely_pairs > blocks_verified - 1:
        raise ValueError(
            "reth wsteth forward timely_publication_confirmed_pairs exceeds blocks_verified - 1"
        )

    two_hop = doc.get("two_hop_validation")
    if not isinstance(two_hop, dict):
        raise ValueError("reth wsteth forward two_hop_validation must be a JSON object")
    if two_hop.get("counts_toward_direct_5bps_gate") is not False:
        raise ValueError(
            "reth wsteth forward two_hop_validation.counts_toward_direct_5bps_gate must be false"
        )
    total_two_hop_fills = _reth_req_nonneg_int(
        two_hop, "total_two_hop_fills", "wsteth_forward.two_hop_validation"
    )
    pp_hits_obj = two_hop.get("parent_predicted_exact_hits")
    if not isinstance(pp_hits_obj, dict):
        raise ValueError(
            "reth wsteth forward two_hop_validation.parent_predicted_exact_hits must be an object"
        )
    parent_predicted_exact_hits = _reth_req_nonneg_int(
        pp_hits_obj, "count", "wsteth_forward.parent_predicted_exact_hits"
    )
    if parent_predicted_exact_hits > total_two_hop_fills:
        raise ValueError(
            "reth wsteth forward parent_predicted_exact_hits exceeds total_two_hop_fills"
        )

    natural_v4_summary = _summarize_natural_v4_validation(doc.get("natural_v4_swap_validation"))

    return {
        "available": True,
        "schema": _WSTETH_FORWARD_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "blocks_verified": blocks_verified,
        "timely_publication_confirmed_pairs": timely_pairs,
        "total_two_hop_fills": total_two_hop_fills,
        "parent_predicted_exact_hits": parent_predicted_exact_hits,
        "natural_v4_swap_validation": natural_v4_summary,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _format_ratio_decimal(numerator: int, denominator: int, *, places: int = 9) -> str:
    """Format a non-negative rational numerator/denominator as a pure-integer decimal string."""
    scale = 10**places
    scaled = (numerator * scale) // denominator
    whole, frac = divmod(scaled, scale)
    frac_text = f"{frac:0{places}d}".rstrip("0")
    return f"{whole}.{frac_text}" if frac_text else str(whole)


def _parse_opt_int_ratio_pair(raw: Any, label: str) -> tuple[int, int] | None:
    """Validate an optional rational ``{numerator, denominator}`` with int or decimal str fields."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"numerator", "denominator"}:
        raise ValueError(f"{label} must be a rational {{numerator, denominator}} object or null")
    num = _reth_opt_nonneg_uint_or_str(raw, "numerator", label)
    den = _reth_opt_nonneg_uint_or_str(raw, "denominator", label)
    if num is None or den is None or den <= 0:
        raise ValueError(f"{label} carries invalid rational numerator/denominator")
    return num, den


def _extract_crossover_medians_gwei(raw_crossovers: Any) -> dict[str, str]:
    """Validate ``family_crossovers`` and extract concise median crossover Gwei strings."""
    if not isinstance(raw_crossovers, dict):
        raise ValueError("reth route arbiter family_crossovers must be a JSON object")
    medians: dict[str, str] = {}
    for pair_key, entry in sorted(raw_crossovers.items()):
        if (
            type(pair_key) is not str
            or not pair_key
            or pair_key != pair_key.strip()
            or any(ord(ch) < 32 for ch in pair_key)
        ):
            raise ValueError("reth route arbiter family_crossovers key must be a non-empty string")
        if not isinstance(entry, dict):
            raise ValueError(
                f"reth route arbiter family_crossovers[{pair_key!r}] must be a JSON object"
            )
        pair_label = f"route_arbiter.family_crossovers[{pair_key}]"
        crossover_blocks = _reth_opt_nonneg_int(entry, "crossover_blocks", pair_label)
        exact_pair = _parse_opt_int_ratio_pair(
            entry.get("median_crossover_gwei_exact"),
            f"{pair_label}.median_crossover_gwei_exact",
        )
        median_str: str | None = None
        found_str_key = False
        for key in (
            "median_crossover_gwei_decimal",
            "median_crossover_gwei",
            "median_gwei_decimal",
            "median_gwei",
        ):
            if key in entry:
                found_str_key = True
                raw_val = entry[key]
                if raw_val is None:
                    median_str = None
                elif type(raw_val) is str and _GWEI_DECIMAL_STR_RE.fullmatch(raw_val) is not None:
                    median_str = raw_val
                else:
                    raise ValueError(
                        f"{pair_label}.{key} must be a non-negative Gwei decimal string or null"
                    )
                break
        if not found_str_key and exact_pair is not None:
            median_str = _format_ratio_decimal(exact_pair[0], exact_pair[1], places=9)
        if crossover_blocks == 0 and median_str is not None:
            raise ValueError(f"{pair_label} carries median crossover with crossover_blocks=0")
        if median_str is not None:
            medians[pair_key] = median_str
    return medians


def _ingest_reth_route_arbiter(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(path, hash_key="report_sha256", label="reth route arbiter")
    _require_nested_non_authority(doc, "reth route arbiter", require_direct_gate_false=True)
    schema = doc.get("schema")
    if type(schema) is not str or schema not in _ROUTE_ARBITER_SCHEMAS:
        raise ValueError(
            f"reth route arbiter schema must be one of {sorted(_ROUTE_ARBITER_SCHEMAS)!r}"
        )
    if doc.get("counts_toward_direct_5bps_gate") is not False:
        raise ValueError("reth route arbiter counts_toward_direct_5bps_gate must be false")
    if doc.get("promotion_evaluated") is not False:
        raise ValueError("reth route arbiter promotion_evaluated must be false")

    if schema == _ROUTE_ARBITER_ANALYSIS_SCHEMA:
        summary = doc.get("summary")
        if not isinstance(summary, dict):
            raise ValueError("reth route arbiter summary must be a JSON object")
        blocks_evaluated = _reth_req_nonneg_int(
            summary, "blocks_evaluated", "route_arbiter.summary"
        )
        raw_win_counts = summary.get("route_win_counts")
    else:
        blocks_evaluated = _reth_req_nonneg_int(doc, "blocks_verified", "route_arbiter")
        raw_win_counts = doc.get("route_win_counts")

    overlap_blocks_count = _reth_req_nonneg_int(doc, "overlap_blocks_count", "route_arbiter")
    if overlap_blocks_count > blocks_evaluated:
        raise ValueError("reth route arbiter overlap_blocks_count exceeds blocks_evaluated")

    if not isinstance(raw_win_counts, dict):
        raise ValueError("reth route arbiter route_win_counts must be a JSON object")
    route_win_counts: dict[str, int] = {}
    for family, count in sorted(raw_win_counts.items()):
        if (
            type(family) is not str
            or not family
            or family != family.strip()
            or any(ord(ch) < 32 for ch in family)
        ):
            raise ValueError("reth route arbiter route_win_counts keys must be non-empty strings")
        if type(count) is not int or count < 0:
            raise ValueError(
                f"reth route arbiter route_win_counts[{family!r}] must be a non-negative strict int"
            )
        route_win_counts[family] = count
    total_wins = sum(route_win_counts.values())
    if total_wins > blocks_evaluated:
        raise ValueError("reth route arbiter route_win_counts sum exceeds blocks_evaluated")
    if "none" in route_win_counts and total_wins != blocks_evaluated:
        raise ValueError("reth route arbiter route_win_counts sum disagrees with blocks_evaluated")

    ledger = doc.get("anti_self_bid_ledger")
    if not isinstance(ledger, dict):
        raise ValueError("reth route arbiter anti_self_bid_ledger must be a JSON object")
    self_bid_collisions_admitted = _reth_req_nonneg_int(
        ledger, "self_bid_collisions_admitted", "route_arbiter.anti_self_bid_ledger"
    )
    _reth_opt_nonneg_int(
        ledger, "self_bid_collisions_prevented", "route_arbiter.anti_self_bid_ledger"
    )

    crossover_medians_gwei = _extract_crossover_medians_gwei(doc.get("family_crossovers"))
    rust_parity = _extract_route_arbiter_rust_parity(doc, blocks_evaluated=blocks_evaluated)

    out: dict[str, Any] = {
        "available": True,
        "schema": schema,
        "report_sha256": doc["report_sha256"],
        "blocks_evaluated": blocks_evaluated,
        "overlap_blocks_count": overlap_blocks_count,
        "route_win_counts": route_win_counts,
        "self_bid_collisions_admitted": self_bid_collisions_admitted,
        "crossover_medians_gwei": crossover_medians_gwei,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    if rust_parity is not None:
        out["rust_parity"] = rust_parity
    return out


def _reth_req_bool(section: dict[str, Any], key: str, label: str) -> bool:
    val = section.get(key)
    if type(val) is not bool:
        raise ValueError(f"{label}.{key} must be a boolean")
    return val


def _reth_req_sha256(section: dict[str, Any], key: str, label: str) -> str:
    val = section.get(key)
    if type(val) is not str or _SHA256_RE.fullmatch(val) is None:
        raise ValueError(f"{label}.{key} must be a lowercase 64-hex SHA-256 digest")
    return val


def _reth_req_uint_str(section: dict[str, Any], key: str, label: str) -> str:
    val = section.get(key)
    if type(val) is not str or _CANONICAL_UINT_STR_RE.fullmatch(val) is None:
        raise ValueError(f"{label}.{key} must be a canonical non-negative decimal uint string")
    return val


def _reth_opt_uint_str(section: dict[str, Any], key: str, label: str) -> str | None:
    if key not in section or section[key] is None:
        return None
    return _reth_req_uint_str(section, key, label)


def _require_locked_non_authority(section: dict[str, Any], label: str) -> None:
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        if section.get(flag) is not False:
            raise ValueError(f"{label}.{flag} must be false")


def _parse_opt_int_speedup_ratio(raw: Any, label: str) -> dict[str, int] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"numerator", "denominator"}:
        raise ValueError(f"{label} must be a rational {{numerator, denominator}} object or null")
    num = raw["numerator"]
    den = raw["denominator"]
    if type(num) is not int or num < 0 or type(den) is not int or den < 1:
        raise ValueError(f"{label} must carry non-neg int numerator and pos int denominator")
    return {"numerator": num, "denominator": den}


def _parse_rust_direct_shadow(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_locked_non_authority(raw, label)

    blocks_compared = _reth_req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_exact = _reth_req_nonneg_int(raw, "blocks_exact_zero_wei", label)
    if blocks_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_exact_zero_wei exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_exact
    blocks_mismatched = _reth_req_nonneg_int(raw, "blocks_mismatched", label)
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_pools_compared = _reth_req_nonneg_int(raw, "total_pools_compared", label)
    if blocks_compared == 0 and total_pools_compared != 0:
        raise ValueError(f"{label}.total_pools_compared must be 0 when blocks_compared=0")

    total_mismatches = _reth_req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")
    if total_mismatches < blocks_mismatched:
        raise ValueError(f"{label}.total_mismatches is below blocks_mismatched")
    if total_mismatches > total_pools_compared:
        raise ValueError(f"{label}.total_mismatches exceeds total_pools_compared")

    max_abs_diff_wei = _reth_req_uint_str(raw, "max_abs_diff_wei", label)
    if int(max_abs_diff_wei) > 0 and total_mismatches == 0:
        raise ValueError(f"{label}.max_abs_diff_wei > 0 conflicts with total_mismatches=0")

    all_zero_wei_matched = _reth_req_bool(raw, "all_zero_wei_matched", label)
    expected_all = (
        blocks_compared > 0
        and blocks_mismatched == 0
        and total_mismatches == 0
        and max_abs_diff_wei == "0"
    )
    if all_zero_wei_matched is not expected_all:
        raise ValueError(f"{label}.all_zero_wei_matched conflicts with parity counts")

    median_python_us = _reth_req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _reth_req_nonneg_int(raw, "median_rust_us", label)
    total_python_us = _reth_req_nonneg_int(raw, "total_python_us", label)
    total_rust_us = _reth_req_nonneg_int(raw, "total_rust_us", label)
    if blocks_compared == 0 and any(
        val != 0 for val in (median_python_us, median_rust_us, total_python_us, total_rust_us)
    ):
        raise ValueError(f"{label} timings must be 0 when blocks_compared=0")
    if median_python_us > total_python_us or median_rust_us > total_rust_us:
        raise ValueError(f"{label} median latency exceeds total latency")

    speedup_ratio = _parse_opt_int_speedup_ratio(raw.get("speedup_ratio"), f"{label}.speedup_ratio")
    if total_rust_us == 0:
        if speedup_ratio is not None:
            raise ValueError(f"{label}.speedup_ratio must be null when total_rust_us=0")
    else:
        if speedup_ratio is None:
            raise ValueError(f"{label}.speedup_ratio must be present when total_rust_us>0")
        if total_python_us > 0 and speedup_ratio["numerator"] < 1:
            raise ValueError(f"{label}.speedup_ratio.numerator must be >= 1 when total_python_us>0")
        if total_python_us == 0 and speedup_ratio["numerator"] != 0:
            raise ValueError(f"{label}.speedup_ratio.numerator must be 0 when total_python_us=0")

    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_exact_zero_wei": blocks_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_pools_compared": total_pools_compared,
        "total_mismatches": total_mismatches,
        "max_abs_diff_wei": max_abs_diff_wei,
        "all_zero_wei_matched": all_zero_wei_matched,
        "median_python_us": median_python_us,
        "median_rust_us": median_rust_us,
        "total_python_us": total_python_us,
        "total_rust_us": total_rust_us,
        "speedup_ratio": speedup_ratio,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _parse_rust_two_hop_shadow(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_locked_non_authority(raw, label)

    blocks_compared = _reth_req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_exact = _reth_req_nonneg_int(raw, "blocks_exact_zero_wei", label)
    if blocks_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_exact_zero_wei exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_exact
    blocks_mismatched = (
        _reth_req_nonneg_int(raw, "blocks_mismatched", label)
        if "blocks_mismatched" in raw
        else expected_mismatched
    )
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_mismatches = _reth_req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")

    total_rungs_compared = _reth_opt_nonneg_int(raw, "total_rungs_compared", label)
    if total_rungs_compared is not None and total_mismatches > total_rungs_compared:
        raise ValueError(f"{label}.total_mismatches exceeds total_rungs_compared")

    max_abs_diff_wei = _reth_opt_uint_str(raw, "max_abs_diff_wei", label)
    if max_abs_diff_wei is not None and int(max_abs_diff_wei) > 0 and total_mismatches == 0:
        raise ValueError(f"{label}.max_abs_diff_wei > 0 conflicts with total_mismatches=0")

    all_zero_wei_matched = _reth_req_bool(raw, "all_zero_wei_matched", label)
    expected_all = (
        blocks_compared > 0
        and blocks_mismatched == 0
        and total_mismatches == 0
        and (max_abs_diff_wei is None or max_abs_diff_wei == "0")
    )
    if all_zero_wei_matched is not expected_all:
        raise ValueError(f"{label}.all_zero_wei_matched conflicts with parity counts")

    median_python_us = _reth_req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _reth_req_nonneg_int(raw, "median_rust_us", label)
    _reth_opt_nonneg_int(raw, "total_python_us", label)
    _reth_opt_nonneg_int(raw, "total_rust_us", label)
    speedup_ratio = _parse_opt_int_speedup_ratio(raw.get("speedup_ratio"), f"{label}.speedup_ratio")

    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_exact_zero_wei": blocks_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_rungs_compared": total_rungs_compared,
        "total_mismatches": total_mismatches,
        "max_abs_diff_wei": max_abs_diff_wei,
        "all_zero_wei_matched": all_zero_wei_matched,
        "median_python_us": median_python_us,
        "median_rust_us": median_rust_us,
        "speedup_ratio": speedup_ratio,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _parse_rust_arbiter_shadow(
    raw: Any,
    *,
    blocks_evaluated: int,
    label: str,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_locked_non_authority(raw, label)

    blocks_compared = _reth_req_nonneg_int(raw, "blocks_compared", label)
    if blocks_compared > blocks_evaluated:
        raise ValueError(f"{label}.blocks_compared exceeds blocks_evaluated")
    blocks_exact = _reth_req_nonneg_int(raw, "blocks_exact_sha256_matched", label)
    if blocks_exact > blocks_compared:
        raise ValueError(f"{label}.blocks_exact_sha256_matched exceeds blocks_compared")
    expected_mismatched = blocks_compared - blocks_exact
    blocks_mismatched = (
        _reth_req_nonneg_int(raw, "blocks_mismatched", label)
        if "blocks_mismatched" in raw
        else expected_mismatched
    )
    if blocks_mismatched != expected_mismatched:
        raise ValueError(f"{label}.blocks_mismatched conflicts with blocks_compared")

    total_mismatches = _reth_req_nonneg_int(raw, "total_mismatches", label)
    if (blocks_mismatched > 0) != (total_mismatches > 0):
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")

    total_stress = _reth_opt_nonneg_int(raw, "total_stress_regimes_compared", label)
    total_crossovers = _reth_opt_nonneg_int(raw, "total_crossovers_compared", label)

    all_exact_sha256_matched = _reth_req_bool(raw, "all_exact_sha256_matched", label)
    expected_all = blocks_compared > 0 and blocks_mismatched == 0 and total_mismatches == 0
    if all_exact_sha256_matched is not expected_all:
        raise ValueError(f"{label}.all_exact_sha256_matched conflicts with parity counts")

    median_python_us = _reth_req_nonneg_int(raw, "median_python_us", label)
    median_rust_us = _reth_req_nonneg_int(raw, "median_rust_us", label)
    _reth_opt_nonneg_int(raw, "total_python_us", label)
    _reth_opt_nonneg_int(raw, "total_rust_us", label)
    speedup_ratio = _parse_opt_int_speedup_ratio(raw.get("speedup_ratio"), f"{label}.speedup_ratio")

    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_exact_sha256_matched": blocks_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_stress_regimes_compared": total_stress,
        "total_crossovers_compared": total_crossovers,
        "total_mismatches": total_mismatches,
        "all_exact_sha256_matched": all_exact_sha256_matched,
        "median_python_us": median_python_us,
        "median_rust_us": median_rust_us,
        "speedup_ratio": speedup_ratio,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _extract_route_arbiter_rust_parity(
    doc: dict[str, Any],
    *,
    blocks_evaluated: int,
) -> dict[str, Any] | None:
    raw_direct = doc.get("rust_direct_shadow")
    raw_two_hop = doc.get("rust_two_hop_shadow")
    raw_arbiter = doc.get("rust_arbiter_shadow")
    if raw_direct is None and raw_two_hop is None and raw_arbiter is None:
        return None
    direct = (
        _parse_rust_direct_shadow(
            raw_direct,
            blocks_evaluated=blocks_evaluated,
            label="route_arbiter.rust_direct_shadow",
        )
        if raw_direct is not None
        else None
    )
    two_hop = (
        _parse_rust_two_hop_shadow(
            raw_two_hop,
            blocks_evaluated=blocks_evaluated,
            label="route_arbiter.rust_two_hop_shadow",
        )
        if raw_two_hop is not None
        else None
    )
    arbiter = (
        _parse_rust_arbiter_shadow(
            raw_arbiter,
            blocks_evaluated=blocks_evaluated,
            label="route_arbiter.rust_arbiter_shadow",
        )
        if raw_arbiter is not None
        else None
    )
    all_matched = (
        (direct["all_zero_wei_matched"] if direct is not None else True)
        and (two_hop["all_zero_wei_matched"] if two_hop is not None else True)
        and (arbiter["all_exact_sha256_matched"] if arbiter is not None else True)
    )
    total_mismatches = (
        (direct["total_mismatches"] if direct is not None else 0)
        + (two_hop["total_mismatches"] if two_hop is not None else 0)
        + (arbiter["total_mismatches"] if arbiter is not None else 0)
    )
    out: dict[str, Any] = {
        "mode": "shadow",
        "two_hop": two_hop,
        "arbiter": arbiter,
        "all_matched": all_matched,
        "total_mismatches": total_mismatches,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    if direct is not None:
        out["direct"] = direct
    return out


def _extract_lifecycle_rust_parity(
    raw: Any,
    *,
    model_sha256: str,
    pool_count: int,
    min_observations: int,
) -> dict[str, Any] | None:
    if raw is None:
        return None
    label = "opportunity_lifecycle.rust_lifecycle_shadow"
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")
    _require_locked_non_authority(raw, label)

    python_model_sha256 = _reth_req_sha256(raw, "python_model_sha256", label)
    if python_model_sha256 != model_sha256:
        raise ValueError(f"{label}.python_model_sha256 conflicts with lifecycle_model.model_sha256")
    raw_rust_sha = raw.get("rust_model_sha256")
    rust_model_sha256: str | None = (
        None
        if raw_rust_sha is None
        else _validate_clean_nonempty_str(raw_rust_sha, f"{label}.rust_model_sha256")
    )

    exact_model_sha256_matched = _reth_req_bool(raw, "exact_model_sha256_matched", label)
    if exact_model_sha256_matched and (
        rust_model_sha256 is None
        or _SHA256_RE.fullmatch(rust_model_sha256) is None
        or rust_model_sha256 != python_model_sha256
    ):
        raise ValueError(f"{label}.exact_model_sha256_matched conflicts with model digests")
    exact_dict_matched = _reth_req_bool(raw, "exact_dict_matched", label)
    if exact_dict_matched and not exact_model_sha256_matched:
        raise ValueError(
            f"{label}.exact_dict_matched cannot be true when exact_model_sha256_matched is false"
        )

    observations_count = _reth_req_nonneg_int(raw, "observations_count", label)
    if observations_count < min_observations:
        raise ValueError(f"{label}.observations_count is below observed pool count sum")
    rust_pool_count = _reth_req_nonneg_int(raw, "pool_count", label)
    if rust_pool_count != pool_count:
        raise ValueError(f"{label}.pool_count conflicts with lifecycle_model.pool_count")

    python_lifecycle_us = _reth_req_nonneg_int(raw, "python_lifecycle_us", label)
    rust_lifecycle_us = _reth_req_nonneg_int(raw, "rust_lifecycle_us", label)
    speedup_ratio = _parse_opt_int_speedup_ratio(raw.get("speedup_ratio"), f"{label}.speedup_ratio")

    mismatches_count = _reth_req_nonneg_int(raw, "mismatches_count", label)
    all_matched = exact_model_sha256_matched and exact_dict_matched
    if all_matched and mismatches_count != 0:
        raise ValueError(f"{label}.mismatches_count must be 0 when parity matched")
    if not all_matched and mismatches_count == 0:
        raise ValueError(f"{label}.mismatches_count must be >= 1 when parity diverged")

    return {
        "mode": "shadow",
        "exact_model_sha256_matched": exact_model_sha256_matched,
        "exact_dict_matched": exact_dict_matched,
        "python_model_sha256": python_model_sha256,
        "rust_model_sha256": rust_model_sha256,
        "observations_count": observations_count,
        "pool_count": rust_pool_count,
        "python_lifecycle_us": python_lifecycle_us,
        "rust_lifecycle_us": rust_lifecycle_us,
        "speedup_ratio": speedup_ratio,
        "mismatches_count": mismatches_count,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _validate_clean_nonempty_str(value: Any, label: str) -> str:
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or any(ord(ch) < 32 for ch in value)
    ):
        raise ValueError(f"{label} must be a non-empty printable string")
    return value


def _reth_opt_bps_int(section: dict[str, Any], key: str, label: str) -> int | None:
    if key not in section or section[key] is None:
        return None
    val = section[key]
    if type(val) is not int or val < 0 or val > _LIFECYCLE_BPS_DENOM:
        raise ValueError(f"{label}.{key} must be a strict int in 0..{_LIFECYCLE_BPS_DENOM}")
    return val


def _reth_req_bps_int(section: dict[str, Any], key: str, label: str) -> int:
    val = section.get(key)
    if type(val) is not int or val < 0 or val > _LIFECYCLE_BPS_DENOM:
        raise ValueError(f"{label}.{key} must be a strict int in 0..{_LIFECYCLE_BPS_DENOM}")
    return val


def _ingest_opportunity_lifecycle(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="opportunity lifecycle"
    )
    _require_nested_non_authority(doc, "opportunity lifecycle", require_direct_gate_false=True)
    if doc.get("schema") != _OPPORTUNITY_LIFECYCLE_REPORT_SCHEMA:
        raise ValueError(
            f"opportunity lifecycle schema must be {_OPPORTUNITY_LIFECYCLE_REPORT_SCHEMA!r}"
        )
    if doc.get("counts_toward_direct_5bps_gate") is not False:
        raise ValueError("opportunity lifecycle counts_toward_direct_5bps_gate must be false")
    if doc.get("promotion_evaluated") is not False:
        raise ValueError("opportunity lifecycle promotion_evaluated must be false")
    requests_used = _reth_req_nonneg_int(doc, "requests_used", "opportunity_lifecycle")
    if requests_used != 0:
        raise ValueError("opportunity lifecycle requests_used must be 0")

    merged_blocks_count = _reth_req_nonneg_int(doc, "merged_blocks_count", "opportunity_lifecycle")
    lifecycle_model = doc.get("lifecycle_model")
    if not isinstance(lifecycle_model, dict):
        raise ValueError("opportunity lifecycle lifecycle_model must be a JSON object")
    if lifecycle_model.get("schema") != _OPPORTUNITY_LIFECYCLE_MODEL_SCHEMA:
        raise ValueError(
            "opportunity lifecycle lifecycle_model.schema must be "
            f"{_OPPORTUNITY_LIFECYCLE_MODEL_SCHEMA!r}"
        )
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        if lifecycle_model.get(flag) is not False:
            raise ValueError(f"opportunity lifecycle lifecycle_model.{flag} must be false")
    if not verify_lifecycle_model_seal(lifecycle_model):
        raise ValueError("opportunity lifecycle lifecycle_model.model_sha256 verification failed")
    model_sha256 = lifecycle_model.get("model_sha256")
    if type(model_sha256) is not str or _SHA256_RE.fullmatch(model_sha256) is None:
        raise ValueError("opportunity lifecycle lifecycle_model.model_sha256 invalid")

    pool_count = _reth_req_nonneg_int(
        lifecycle_model, "pool_count", "opportunity_lifecycle.lifecycle_model"
    )
    raw_tier_counts = lifecycle_model.get("tier_counts")
    if (
        not isinstance(raw_tier_counts, dict)
        or set(raw_tier_counts) != _LIFECYCLE_SCHEDULING_TIER_SET
    ):
        raise ValueError(
            "opportunity lifecycle lifecycle_model.tier_counts must carry exact scheduling tiers"
        )
    tier_counts: dict[str, int] = {
        tier: _reth_req_nonneg_int(
            raw_tier_counts, tier, "opportunity_lifecycle.lifecycle_model.tier_counts"
        )
        for tier in _LIFECYCLE_SCHEDULING_TIERS
    }
    if sum(tier_counts.values()) != pool_count:
        raise ValueError("opportunity lifecycle tier_counts sum disagrees with pool_count")

    raw_pools = lifecycle_model.get("pools")
    if not isinstance(raw_pools, dict):
        raise ValueError("opportunity lifecycle lifecycle_model.pools must be a JSON object")
    if len(raw_pools) != pool_count:
        raise ValueError("opportunity lifecycle pools count disagrees with pool_count")

    pools_summary: dict[str, dict[str, Any]] = {}
    counted_tiers: dict[str, int] = dict.fromkeys(_LIFECYCLE_SCHEDULING_TIERS, 0)
    for pool_id, profile in sorted(raw_pools.items()):
        clean_pool_id = _validate_clean_nonempty_str(pool_id, "opportunity_lifecycle.pools key")
        if not isinstance(profile, dict):
            raise ValueError(
                f"opportunity lifecycle lifecycle_model.pools[{clean_pool_id!r}] must be an object"
            )
        p_label = f"opportunity_lifecycle.pools[{clean_pool_id}]"
        if "pool_id" in profile and profile["pool_id"] != clean_pool_id:
            raise ValueError(f"{p_label}.pool_id mismatch")
        venue = _validate_clean_nonempty_str(profile.get("venue"), f"{p_label}.venue")
        observations_count = _reth_req_nonneg_int(profile, "observations_count", p_label)
        if observations_count < 1:
            raise ValueError(f"{p_label}.observations_count must be >= 1")
        if observations_count > merged_blocks_count:
            raise ValueError(f"{p_label}.observations_count exceeds merged_blocks_count")
        scheduling_tier = profile.get("scheduling_tier")
        if (
            type(scheduling_tier) is not str
            or scheduling_tier not in _LIFECYCLE_SCHEDULING_TIER_SET
        ):
            raise ValueError(f"{p_label}.scheduling_tier invalid")
        counted_tiers[scheduling_tier] += 1

        price_change_rate_bps = _reth_opt_bps_int(profile, "price_change_rate_bps", p_label)
        liquidity_change_rate_bps = _reth_opt_bps_int(profile, "liquidity_change_rate_bps", p_label)
        burn_competition_rate_bps = _reth_req_bps_int(profile, "burn_competition_rate_bps", p_label)
        lag1_survival_net_rate_bps = _reth_opt_bps_int(
            profile, "lag1_survival_net_rate_bps", p_label
        )

        raw_lag_metrics = profile.get("lag_metrics")
        if not isinstance(raw_lag_metrics, dict):
            raise ValueError(f"{p_label}.lag_metrics must be a JSON object")
        if "1" in raw_lag_metrics:
            lag1_entry = raw_lag_metrics["1"]
            if not isinstance(lag1_entry, dict):
                raise ValueError(f"{p_label}.lag_metrics['1'] must be a JSON object")
            lag1_metric_bps = _reth_opt_bps_int(
                lag1_entry, "survival_net_rate_bps", f"{p_label}.lag_metrics['1']"
            )
            if lag1_metric_bps != lag1_survival_net_rate_bps:
                raise ValueError(
                    f"{p_label}.lag1_survival_net_rate_bps conflicts with lag_metrics['1']"
                )

        lag5_survival_net_rate_bps: int | None = None
        if "5" in raw_lag_metrics:
            lag5_entry = raw_lag_metrics["5"]
            if not isinstance(lag5_entry, dict):
                raise ValueError(f"{p_label}.lag_metrics['5'] must be a JSON object")
            lag5_survival_net_rate_bps = _reth_opt_bps_int(
                lag5_entry, "survival_net_rate_bps", f"{p_label}.lag_metrics['5']"
            )

        pools_summary[clean_pool_id] = {
            "venue": venue,
            "observations_count": observations_count,
            "scheduling_tier": scheduling_tier,
            "price_change_rate_bps": price_change_rate_bps,
            "liquidity_change_rate_bps": liquidity_change_rate_bps,
            "burn_competition_rate_bps": burn_competition_rate_bps,
            "lag1_survival_net_rate_bps": lag1_survival_net_rate_bps,
            "lag5_survival_net_rate_bps": lag5_survival_net_rate_bps,
        }

    if counted_tiers != tier_counts:
        raise ValueError("opportunity lifecycle tier_counts disagrees with pools")

    ev_comparison = doc.get("fast_vs_slow_ev_comparison")
    if not isinstance(ev_comparison, dict):
        raise ValueError("opportunity lifecycle fast_vs_slow_ev_comparison must be a JSON object")
    slow_to_fast_flips = _reth_req_nonneg_int(
        ev_comparison, "slow_to_fast_flips", "opportunity_lifecycle.fast_vs_slow_ev_comparison"
    )
    blocks_evaluated = _reth_opt_nonneg_int(
        ev_comparison, "blocks_evaluated", "opportunity_lifecycle.fast_vs_slow_ev_comparison"
    )
    if blocks_evaluated is not None and (
        blocks_evaluated > merged_blocks_count or slow_to_fast_flips > blocks_evaluated
    ):
        raise ValueError("opportunity lifecycle fast_vs_slow_ev_comparison counts out of bounds")
    if slow_to_fast_flips > merged_blocks_count:
        raise ValueError("opportunity lifecycle slow_to_fast_flips exceeds merged_blocks_count")

    min_observations = sum(item["observations_count"] for item in pools_summary.values())
    rust_parity = _extract_lifecycle_rust_parity(
        doc.get("rust_lifecycle_shadow"),
        model_sha256=model_sha256,
        pool_count=pool_count,
        min_observations=min_observations,
    )

    out: dict[str, Any] = {
        "available": True,
        "schema": _OPPORTUNITY_LIFECYCLE_REPORT_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "model_sha256": model_sha256,
        "merged_blocks_count": merged_blocks_count,
        "pool_count": pool_count,
        "tier_counts": tier_counts,
        "slow_to_fast_flips": slow_to_fast_flips,
        "pools_summary": pools_summary,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    if rust_parity is not None:
        out["rust_parity"] = rust_parity
    return out


def _validate_attribution_route_counts(
    raw: Any,
    *,
    expected_total: int,
    label: str,
) -> dict[str, int]:
    if not isinstance(raw, dict) or set(raw) != _ATTRIBUTION_ROUTE_CLASS_SET:
        raise ValueError(f"{label} must carry exact 5 route classes")
    counts = {rc: _reth_req_nonneg_int(raw, rc, label) for rc in _ATTRIBUTION_ROUTE_CLASSES}
    if sum(counts.values()) != expected_total:
        raise ValueError(f"{label} sum disagrees with total receipts ({expected_total})")
    return counts


def _validate_attribution_share_bps(
    raw: Any,
    *,
    counts: dict[str, int],
    total: int,
    label: str,
) -> dict[str, int]:
    if not isinstance(raw, dict) or set(raw) != _ATTRIBUTION_ROUTE_CLASS_SET:
        raise ValueError(f"{label} must carry exact 5 route classes")
    shares: dict[str, int] = {}
    for rc in _ATTRIBUTION_ROUTE_CLASSES:
        bps = _reth_req_bps_int(raw, rc, label)
        expected = (counts[rc] * _LIFECYCLE_BPS_DENOM) // total if total > 0 else 0
        if bps != expected:
            raise ValueError(f"{label}.{rc} ({bps}) disagrees with floor bps ({expected})")
        shares[rc] = bps
    return shares


def _validate_str_nonneg_int_map(raw: Any, label: str) -> dict[str, int]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    out: dict[str, int] = {}
    for key, count in sorted(raw.items()):
        clean_key = _validate_clean_nonempty_str(key, f"{label} key")
        if type(count) is not int or count < 0:
            raise ValueError(f"{label}[{clean_key!r}] must be a non-negative strict integer")
        out[clean_key] = count
    return out


def _validate_attribution_matrix(
    raw: Any,
    *,
    expected_keys: tuple[str, ...],
    expected_key_set: frozenset[str],
    label: str,
    expected_bounds: dict[str, tuple[str, str | None]] | None = None,
) -> tuple[dict[str, dict[str, Any]], int, dict[str, int], int]:
    if not isinstance(raw, dict) or set(raw) != expected_key_set:
        raise ValueError(f"{label} must carry exact bucket keys {list(expected_keys)!r}")
    normalized: dict[str, dict[str, Any]] = {}
    total_receipts_sum = 0
    class_sums: dict[str, int] = dict.fromkeys(_ATTRIBUTION_ROUTE_CLASSES, 0)
    burned_wei_sum = 0
    for bucket_key in expected_keys:
        bucket = raw[bucket_key]
        b_label = f"{label}[{bucket_key}]"
        if not isinstance(bucket, dict):
            raise ValueError(f"{b_label} must be a JSON object")
        min_wei: str | None
        if expected_bounds is not None:
            if "min_wei" not in bucket or "max_wei_exclusive" not in bucket:
                raise ValueError(f"{b_label} must carry min_wei and max_wei_exclusive")
            exp_min, exp_max = expected_bounds[bucket_key]
            min_wei = _reth_req_uint_str(bucket, "min_wei", b_label)
            max_wei = _reth_opt_uint_str(bucket, "max_wei_exclusive", b_label)
            if min_wei != exp_min or max_wei != exp_max:
                raise ValueError(f"{b_label} bucket bounds disagree with canonical regime")
        else:
            min_wei = _reth_opt_uint_str(bucket, "min_wei", b_label)
            max_wei = _reth_opt_uint_str(bucket, "max_wei_exclusive", b_label)
            if min_wei is not None and max_wei is not None and int(max_wei) <= int(min_wei):
                raise ValueError(f"{b_label}.max_wei_exclusive must exceed min_wei")
        total_receipts = _reth_req_nonneg_int(bucket, "total_receipts", b_label)
        rc_counts = _validate_attribution_route_counts(
            bucket.get("route_class_counts"),
            expected_total=total_receipts,
            label=f"{b_label}.route_class_counts",
        )
        rc_shares = _validate_attribution_share_bps(
            bucket.get("route_class_share_bps"),
            counts=rc_counts,
            total=total_receipts,
            label=f"{b_label}.route_class_share_bps",
        )
        burned_wei = _reth_req_uint_str(bucket, "total_reth_burned_wei", b_label)
        if total_receipts == 0 and burned_wei != "0":
            raise ValueError(f"{b_label}.total_reth_burned_wei must be '0' when total_receipts=0")
        total_receipts_sum += total_receipts
        for rc in _ATTRIBUTION_ROUTE_CLASSES:
            class_sums[rc] += rc_counts[rc]
        burned_wei_sum += int(burned_wei)
        entry: dict[str, Any] = {
            "total_receipts": total_receipts,
            "route_class_counts": rc_counts,
            "route_class_share_bps": rc_shares,
            "total_reth_burned_wei": burned_wei,
        }
        if expected_bounds is not None:
            entry = {
                "min_wei": min_wei,
                "max_wei_exclusive": max_wei,
                **entry,
            }
        normalized[bucket_key] = entry
    return normalized, total_receipts_sum, class_sums, burned_wei_sum


def _validate_bidding_channel_matrix(
    raw: Any,
    *,
    route_class_counts: dict[str, int],
    label: str,
) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict) or set(raw) != _ATTRIBUTION_ROUTE_CLASS_SET:
        raise ValueError(f"{label} must carry exact 5 route classes")
    normalized: dict[str, dict[str, Any]] = {}
    for rc in _ATTRIBUTION_ROUTE_CLASSES:
        entry = raw[rc]
        e_label = f"{label}[{rc}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{e_label} must be a JSON object")
        known = _reth_req_nonneg_int(entry, "known_priority_fee_count", e_label)
        unknown = _reth_req_nonneg_int(entry, "unknown_priority_fee_count", e_label)
        zero = _reth_req_nonneg_int(entry, "zero_priority_fee_count", e_label)
        positive = _reth_req_nonneg_int(entry, "positive_priority_fee_count", e_label)
        if known + unknown != route_class_counts[rc]:
            raise ValueError(
                f"{e_label} known+unknown ({known + unknown}) disagrees with route_class_counts"
            )
        if zero + positive != known:
            raise ValueError(f"{e_label} zero+positive ({zero + positive}) disagrees with known")
        zero_bps = _reth_req_bps_int(entry, "zero_priority_share_bps", e_label)
        expected_zero_bps = (zero * _LIFECYCLE_BPS_DENOM) // known if known > 0 else 0
        if zero_bps != expected_zero_bps:
            raise ValueError(
                f"{e_label}.zero_priority_share_bps ({zero_bps}) disagrees with floor bps "
                f"({expected_zero_bps})"
            )
        paid_sum_wei = _reth_req_uint_str(entry, "priority_fee_paid_sum_wei", e_label)
        if positive == 0 and paid_sum_wei != "0":
            raise ValueError(
                f"{e_label}.priority_fee_paid_sum_wei must be '0' when positive count is 0"
            )
        if "median_priority_fee_wei" not in entry:
            raise ValueError(f"{e_label}.median_priority_fee_wei is required")
        raw_median = entry["median_priority_fee_wei"]
        median_priority: int | None
        if known == 0:
            if raw_median is not None:
                raise ValueError(f"{e_label}.median_priority_fee_wei must be null when known=0")
            median_priority = None
        else:
            if type(raw_median) is not int or raw_median < 0:
                raise ValueError(
                    f"{e_label}.median_priority_fee_wei must be a non-negative strict integer"
                )
            median_priority = raw_median
            if positive == 0 and median_priority != 0:
                raise ValueError(
                    f"{e_label}.median_priority_fee_wei must be 0 when positive count is 0"
                )
            if zero == 0 and median_priority == 0:
                raise ValueError(
                    f"{e_label}.median_priority_fee_wei must be > 0 when zero_priority_fee_count=0"
                )
        normalized[rc] = {
            "known_priority_fee_count": known,
            "unknown_priority_fee_count": unknown,
            "zero_priority_fee_count": zero,
            "positive_priority_fee_count": positive,
            "zero_priority_share_bps": zero_bps,
            "priority_fee_paid_sum_wei": paid_sum_wei,
            "median_priority_fee_wei": median_priority,
        }
    return normalized


def _validate_gas_used_by_route_class(
    raw: Any,
    *,
    route_class_counts: dict[str, int],
    label: str,
) -> dict[str, dict[str, int | None]]:
    if not isinstance(raw, dict) or set(raw) != _ATTRIBUTION_ROUTE_CLASS_SET:
        raise ValueError(f"{label} must carry exact 5 route classes")
    normalized: dict[str, dict[str, int | None]] = {}
    for rc in _ATTRIBUTION_ROUTE_CLASSES:
        entry = raw[rc]
        e_label = f"{label}[{rc}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{e_label} must be a JSON object")
        n = _reth_req_nonneg_int(entry, "n", e_label)
        if n != route_class_counts[rc]:
            raise ValueError(f"{e_label}.n ({n}) disagrees with route_class_counts")
        for qkey in _ATTRIBUTION_GAS_QUANTILE_KEYS:
            if qkey not in entry:
                raise ValueError(f"{e_label}.{qkey} is required")
        if n == 0:
            for qkey in _ATTRIBUTION_GAS_QUANTILE_KEYS:
                if entry[qkey] is not None:
                    raise ValueError(f"{e_label}.{qkey} must be null when n=0")
            normalized[rc] = {
                "n": 0,
                "min": None,
                "p25": None,
                "median": None,
                "p75": None,
                "max": None,
            }
        else:
            q_min = _reth_req_nonneg_int(entry, "min", e_label)
            q_p25 = _reth_req_nonneg_int(entry, "p25", e_label)
            q_median = _reth_req_nonneg_int(entry, "median", e_label)
            q_p75 = _reth_req_nonneg_int(entry, "p75", e_label)
            q_max = _reth_req_nonneg_int(entry, "max", e_label)
            if not (q_min <= q_p25 <= q_median <= q_p75 <= q_max):
                raise ValueError(f"{e_label} gas quantiles must satisfy min<=p25<=median<=p75<=max")
            if n == 1 and q_min != q_max:
                raise ValueError(f"{e_label} gas quantiles must all match when n=1")
            normalized[rc] = {
                "n": n,
                "min": q_min,
                "p25": q_p25,
                "median": q_median,
                "p75": q_p75,
                "max": q_max,
            }
    return normalized


def _ingest_reth_campaign_attribution(path: Path) -> dict[str, Any]:
    doc = _read_verified_reth_artifact(
        path, hash_key="report_sha256", label="reth campaign attribution"
    )
    _require_nested_non_authority(doc, "reth campaign attribution", require_direct_gate_false=True)
    _require_locked_non_authority(doc, "reth campaign attribution")
    if doc.get("schema") != _CAMPAIGN_ATTRIBUTION_SCHEMA:
        raise ValueError(
            f"reth campaign attribution schema must be {_CAMPAIGN_ATTRIBUTION_SCHEMA!r}"
        )
    chain_id = _reth_req_nonneg_int(doc, "chain_id", "reth_campaign_attribution")
    if chain_id != 1:
        raise ValueError("reth campaign attribution chain_id must be 1")
    requests_used = _reth_req_nonneg_int(doc, "requests_used", "reth_campaign_attribution")
    if requests_used != 0:
        raise ValueError("reth campaign attribution requests_used must be 0")

    runs_scanned = _reth_req_nonneg_int(doc, "runs_scanned", "reth_campaign_attribution")
    if runs_scanned < 1:
        raise ValueError("reth campaign attribution runs_scanned must be >= 1")
    raw_logs_verified_runs = _reth_req_nonneg_int(
        doc, "raw_logs_verified_runs", "reth_campaign_attribution"
    )
    if raw_logs_verified_runs > runs_scanned:
        raise ValueError("reth campaign attribution raw_logs_verified_runs exceeds runs_scanned")

    from_block = _reth_opt_nonneg_int(doc, "from_block", "reth_campaign_attribution")
    to_block = _reth_opt_nonneg_int(doc, "to_block", "reth_campaign_attribution")
    if (from_block is None) != (to_block is None):
        raise ValueError("reth campaign attribution from_block and to_block must match nullability")
    if from_block is not None and to_block is not None and to_block < from_block:
        raise ValueError("reth campaign attribution to_block precedes from_block")

    raw_run_digests = doc.get("run_digests")
    if raw_run_digests is not None and (
        not isinstance(raw_run_digests, list)
        or len(raw_run_digests) != runs_scanned
        or not all(isinstance(item, dict) for item in raw_run_digests)
    ):
        raise ValueError("reth campaign attribution run_digests must match runs_scanned")

    summary = doc.get("summary")
    if not isinstance(summary, dict):
        raise ValueError("reth campaign attribution summary must be a JSON object")

    unique_receipts = _reth_req_nonneg_int(
        summary, "unique_receipts", "reth_campaign_attribution.summary"
    )
    conservation_verified_count = _reth_req_nonneg_int(
        summary, "conservation_verified_count", "reth_campaign_attribution.summary"
    )
    if conservation_verified_count > unique_receipts:
        raise ValueError(
            "reth campaign attribution conservation_verified_count exceeds unique_receipts"
        )

    route_class_counts = _validate_attribution_route_counts(
        summary.get("route_class_counts"),
        expected_total=unique_receipts,
        label="reth_campaign_attribution.summary.route_class_counts",
    )
    route_class_share_bps = _validate_attribution_share_bps(
        summary.get("route_class_share_bps"),
        counts=route_class_counts,
        total=unique_receipts,
        label="reth_campaign_attribution.summary.route_class_share_bps",
    )

    raw_rc_burned = summary.get("route_class_reth_burned_wei")
    if not isinstance(raw_rc_burned, dict) or set(raw_rc_burned) != _ATTRIBUTION_ROUTE_CLASS_SET:
        raise ValueError(
            "reth campaign attribution route_class_reth_burned_wei must carry exact 5 route classes"
        )
    route_class_reth_burned_wei = {
        rc: _reth_req_uint_str(
            raw_rc_burned,
            rc,
            "reth_campaign_attribution.summary.route_class_reth_burned_wei",
        )
        for rc in _ATTRIBUTION_ROUTE_CLASSES
    }
    for rc in _ATTRIBUTION_ROUTE_CLASSES:
        if route_class_counts[rc] == 0 and route_class_reth_burned_wei[rc] != "0":
            raise ValueError(
                f"reth campaign attribution route_class_reth_burned_wei.{rc} must be '0' "
                "when route_class_counts is 0"
            )
    total_reth_burned_wei = _reth_req_uint_str(
        summary, "total_reth_burned_wei", "reth_campaign_attribution.summary"
    )
    total_reth_burned_int = int(total_reth_burned_wei)
    if sum(int(v) for v in route_class_reth_burned_wei.values()) != total_reth_burned_int:
        raise ValueError(
            "reth campaign attribution route_class_reth_burned_wei sum disagrees with total"
        )
    total_eth_redeemed_wei = _reth_req_uint_str(
        summary, "total_eth_redeemed_wei", "reth_campaign_attribution.summary"
    )
    if unique_receipts == 0 and total_eth_redeemed_wei != "0":
        raise ValueError(
            "reth campaign attribution total_eth_redeemed_wei must be '0' with 0 receipts"
        )

    direct_pool_counts = _validate_str_nonneg_int_map(
        summary.get("direct_pool_counts"),
        "reth_campaign_attribution.summary.direct_pool_counts",
    )
    wsteth_pool_pair_counts = _validate_str_nonneg_int_map(
        summary.get("wsteth_pool_pair_counts"),
        "reth_campaign_attribution.summary.wsteth_pool_pair_counts",
    )

    (
        base_fee_regime_matrix,
        bf_total,
        bf_class_totals,
        bf_burned_sum,
    ) = _validate_attribution_matrix(
        summary.get("base_fee_regime_matrix"),
        expected_keys=_ATTRIBUTION_BASE_FEE_BUCKETS,
        expected_key_set=_ATTRIBUTION_BASE_FEE_BUCKET_SET,
        label="reth_campaign_attribution.summary.base_fee_regime_matrix",
    )
    if bf_total != unique_receipts:
        raise ValueError(
            "reth campaign attribution base_fee_regime_matrix total disagrees with unique_receipts"
        )
    if bf_class_totals != route_class_counts:
        raise ValueError(
            "reth campaign attribution base_fee_regime_matrix class sums disagree with summary"
        )
    if bf_burned_sum != total_reth_burned_int:
        raise ValueError(
            "reth campaign attribution base_fee_regime_matrix burned wei disagrees with total"
        )

    unknown_burn_size_count = _reth_req_nonneg_int(
        summary, "unknown_burn_size_count", "reth_campaign_attribution.summary"
    )
    if unknown_burn_size_count > unique_receipts:
        raise ValueError(
            "reth campaign attribution unknown_burn_size_count exceeds unique_receipts"
        )

    (
        burn_size_matrix,
        bs_total,
        bs_class_totals,
        bs_burned_sum,
    ) = _validate_attribution_matrix(
        summary.get("burn_size_matrix"),
        expected_keys=_ATTRIBUTION_BURN_SIZE_BUCKETS,
        expected_key_set=_ATTRIBUTION_BURN_SIZE_BUCKET_SET,
        label="reth_campaign_attribution.summary.burn_size_matrix",
    )
    if bs_total != unique_receipts - unknown_burn_size_count:
        raise ValueError(
            "reth campaign attribution burn_size_matrix total disagrees with known-size receipts"
        )
    if any(bs_class_totals[rc] > route_class_counts[rc] for rc in _ATTRIBUTION_ROUTE_CLASSES):
        raise ValueError(
            "reth campaign attribution burn_size_matrix class sum exceeds route_class_counts"
        )
    if bs_burned_sum != total_reth_burned_int:
        raise ValueError(
            "reth campaign attribution burn_size_matrix burned wei disagrees with total"
        )

    raw_top_burners = summary.get("top_burners")
    if not isinstance(raw_top_burners, list) or len(raw_top_burners) > _MAX_ATTRIBUTION_TOP_BURNERS:
        raise ValueError("reth campaign attribution top_burners must be a bounded list")
    if unique_receipts == 0 and raw_top_burners:
        raise ValueError("reth campaign attribution top_burners must be empty with 0 receipts")

    top_burners: list[dict[str, Any]] = []
    seen_burners: set[str] = set()
    burners_receipt_sum = 0
    burners_wei_sum = 0
    for idx, entry in enumerate(raw_top_burners):
        b_label = f"reth_campaign_attribution.summary.top_burners[{idx}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{b_label} must be a JSON object")
        address = _validate_clean_nonempty_str(entry.get("address"), f"{b_label}.address")
        if address in seen_burners:
            raise ValueError(f"{b_label} duplicates burner address {address!r}")
        seen_burners.add(address)
        receipt_count = _reth_req_nonneg_int(entry, "receipt_count", b_label)
        if receipt_count < 1 or receipt_count > unique_receipts:
            raise ValueError(f"{b_label}.receipt_count out of bounds")
        share_bps = _reth_req_bps_int(entry, "share_bps", b_label)
        expected_share = (receipt_count * _LIFECYCLE_BPS_DENOM) // unique_receipts
        if abs(share_bps - expected_share) > 1:
            raise ValueError(f"{b_label}.share_bps conflicts with receipt_count / unique_receipts")
        burned_wei = _reth_req_uint_str(entry, "total_reth_burned_wei", b_label)
        burned_wei_int = int(burned_wei)
        if burned_wei_int > total_reth_burned_int:
            raise ValueError(f"{b_label}.total_reth_burned_wei exceeds total_reth_burned_wei")
        raw_burner_rc = entry.get("route_class_counts")
        burner_rc = (
            _validate_attribution_route_counts(
                raw_burner_rc,
                expected_total=receipt_count,
                label=f"{b_label}.route_class_counts",
            )
            if raw_burner_rc is not None
            else {}
        )
        burners_receipt_sum += receipt_count
        burners_wei_sum += burned_wei_int
        top_burners.append(
            {
                "address": address,
                "receipt_count": receipt_count,
                "share_bps": share_bps,
                "total_reth_burned_wei": burned_wei,
                "route_class_counts": burner_rc,
            }
        )
    if burners_receipt_sum > unique_receipts:
        raise ValueError("reth campaign attribution top_burners receipt sum exceeds total")
    if burners_wei_sum > total_reth_burned_int:
        raise ValueError("reth campaign attribution top_burners burned wei sum exceeds total")

    has_true_bf = "true_base_fee_regime_matrix" in summary
    has_unknown_bf = "unknown_base_fee_count" in summary
    if has_true_bf != has_unknown_bf:
        raise ValueError(
            "reth campaign attribution true_base_fee_regime_matrix and unknown_base_fee_count "
            "must be present together"
        )
    true_base_fee_regime_matrix: dict[str, dict[str, Any]] | None = None
    unknown_base_fee_count: int | None = None
    if has_true_bf:
        unknown_base_fee_count = _reth_req_nonneg_int(
            summary, "unknown_base_fee_count", "reth_campaign_attribution.summary"
        )
        if unknown_base_fee_count > unique_receipts:
            raise ValueError(
                "reth campaign attribution unknown_base_fee_count exceeds unique_receipts"
            )
        (
            true_base_fee_regime_matrix,
            tbf_total,
            tbf_class_totals,
            tbf_burned_sum,
        ) = _validate_attribution_matrix(
            summary.get("true_base_fee_regime_matrix"),
            expected_keys=_ATTRIBUTION_BASE_FEE_BUCKETS,
            expected_key_set=_ATTRIBUTION_BASE_FEE_BUCKET_SET,
            label="reth_campaign_attribution.summary.true_base_fee_regime_matrix",
            expected_bounds=_ATTRIBUTION_BASE_FEE_BOUNDS,
        )
        if tbf_total + unknown_base_fee_count != unique_receipts:
            raise ValueError(
                "reth campaign attribution true_base_fee_regime_matrix + unknown_base_fee_count "
                "disagrees with unique_receipts"
            )
        if unknown_base_fee_count == 0:
            if tbf_class_totals != route_class_counts:
                raise ValueError(
                    "reth campaign attribution true_base_fee_regime_matrix class sums disagree "
                    "with summary"
                )
            if tbf_burned_sum != total_reth_burned_int:
                raise ValueError(
                    "reth campaign attribution true_base_fee_regime_matrix burned wei disagrees "
                    "with total"
                )
        else:
            if any(
                tbf_class_totals[rc] > route_class_counts[rc] for rc in _ATTRIBUTION_ROUTE_CLASSES
            ):
                raise ValueError(
                    "reth campaign attribution true_base_fee_regime_matrix class sum exceeds "
                    "route_class_counts"
                )
            if tbf_burned_sum > total_reth_burned_int:
                raise ValueError(
                    "reth campaign attribution true_base_fee_regime_matrix burned wei exceeds total"
                )

    bidding_channel_matrix: dict[str, dict[str, Any]] | None = None
    if "bidding_channel_matrix" in summary:
        bidding_channel_matrix = _validate_bidding_channel_matrix(
            summary.get("bidding_channel_matrix"),
            route_class_counts=route_class_counts,
            label="reth_campaign_attribution.summary.bidding_channel_matrix",
        )
        if unknown_base_fee_count is not None:
            total_unknown_priority = sum(
                bidding_channel_matrix[rc]["unknown_priority_fee_count"]
                for rc in _ATTRIBUTION_ROUTE_CLASSES
            )
            if total_unknown_priority != unknown_base_fee_count:
                raise ValueError(
                    "reth campaign attribution bidding_channel_matrix unknown_priority_fee_count "
                    "sum disagrees with unknown_base_fee_count"
                )

    gas_used_by_route_class: dict[str, dict[str, int | None]] | None = None
    if "gas_used_by_route_class" in summary:
        gas_used_by_route_class = _validate_gas_used_by_route_class(
            summary.get("gas_used_by_route_class"),
            route_class_counts=route_class_counts,
            label="reth_campaign_attribution.summary.gas_used_by_route_class",
        )

    out: dict[str, Any] = {
        "available": True,
        "schema": _CAMPAIGN_ATTRIBUTION_SCHEMA,
        "report_sha256": doc["report_sha256"],
        "chain_id": 1,
        "requests_used": 0,
        "runs_scanned": runs_scanned,
        "raw_logs_verified_runs": raw_logs_verified_runs,
        "from_block": from_block,
        "to_block": to_block,
        "unique_receipts": unique_receipts,
        "conservation_verified_count": conservation_verified_count,
        "route_class_counts": route_class_counts,
        "route_class_share_bps": route_class_share_bps,
        "route_class_reth_burned_wei": route_class_reth_burned_wei,
        "total_reth_burned_wei": total_reth_burned_wei,
        "total_eth_redeemed_wei": total_eth_redeemed_wei,
        "direct_pool_counts": direct_pool_counts,
        "wsteth_pool_pair_counts": wsteth_pool_pair_counts,
        "base_fee_regime_matrix": base_fee_regime_matrix,
        "burn_size_matrix": burn_size_matrix,
        "unknown_burn_size_count": unknown_burn_size_count,
        "top_burners": top_burners,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }
    if true_base_fee_regime_matrix is not None and unknown_base_fee_count is not None:
        out["true_base_fee_regime_matrix"] = true_base_fee_regime_matrix
        out["unknown_base_fee_count"] = unknown_base_fee_count
    if bidding_channel_matrix is not None:
        out["bidding_channel_matrix"] = bidding_channel_matrix
    if gas_used_by_route_class is not None:
        out["gas_used_by_route_class"] = gas_used_by_route_class
    return out


def run_radar(
    *,
    mode: str,
    out_dir: Path,
    ssh_host: str = "aleph",
    eqn_channel: str = "all",
    eqn_limit: int = 20,
    now_ms: int | None = None,
    bench_iters: int = 50,
    base_rpc_url: str = DEFAULT_BASE_RPC_URL,
    bridge: FastpathBridge | None = None,
    eqn_client: EqnClient | None = None,
    base_time_transport: Callable[[str, bytes, float], bytes] | None = None,
    uniswapx_client: UniswapXOrderbookClient | None = None,
    reth_dashboard_json: Path | None = None,
    reth_direct_replay_json: Path | None = None,
    reth_split_backtest_json: Path | None = None,
    reth_minipool_oracle_json: Path | None = None,
    reth_wsteth_forward_json: Path | None = None,
    reth_route_arbiter_json: Path | None = None,
    opportunity_lifecycle_json: Path | None = None,
    reth_campaign_attribution_json: Path | None = None,
) -> dict[str, Any]:
    """Run all Oasis-Agent subsystems into an immutable read-only/shadow directory."""
    if mode not in {"synthetic", "public-shadow"}:
        raise ValueError(f"unsupported mode: {mode!r}")
    if out_dir.is_symlink():
        raise ValueError(f"refusing symlink output directory: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("radar_report.json", "evidence_manifest.json", "aleph_shm_v12_probe.bin"):
        if (out_dir / fname).exists():
            raise FileExistsError(f"refusing to overwrite existing output file: {fname}")

    obs_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if type(obs_ms) is not int or obs_ms <= 0:
        raise ValueError("now_ms must be a positive integer")

    # Verify optional offline rETH research artifacts fail-closed before running engines.
    reth_burn_report = _ingest_reth_burn_research(
        dashboard_json=reth_dashboard_json,
        direct_replay_json=reth_direct_replay_json,
        split_backtest_json=reth_split_backtest_json,
    )
    reth_minipool_oracle_report = (
        _ingest_reth_minipool_oracle(reth_minipool_oracle_json)
        if reth_minipool_oracle_json is not None
        else None
    )
    reth_wsteth_forward_report = (
        _ingest_reth_wsteth_forward(reth_wsteth_forward_json)
        if reth_wsteth_forward_json is not None
        else None
    )
    reth_route_arbiter_report = (
        _ingest_reth_route_arbiter(reth_route_arbiter_json)
        if reth_route_arbiter_json is not None
        else None
    )
    opportunity_lifecycle_report = (
        _ingest_opportunity_lifecycle(opportunity_lifecycle_json)
        if opportunity_lifecycle_json is not None
        else None
    )
    reth_campaign_attribution_report = (
        _ingest_reth_campaign_attribution(reth_campaign_attribution_json)
        if reth_campaign_attribution_json is not None
        else None
    )

    rust_report = _run_rust_and_executor_engine(
        bench_iters=bench_iters, now_ms=obs_ms, bridge=bridge
    )
    evm_sync_liq_report = _run_evm_sync_and_liquidation_engine(now_ms=obs_ms, bridge=bridge)
    base_time_report = _run_base_time_predeploy_engine(
        mode=mode,
        now_ms=obs_ms,
        base_rpc_url=base_rpc_url,
        transport=base_time_transport,
    )
    eqn_report, eqn_raw_bytes = _run_eqn_and_launchpad_engine(
        mode=mode,
        now_ms=obs_ms,
        eqn_channel=eqn_channel,
        eqn_limit=eqn_limit,
        eqn_client=eqn_client,
    )
    intent_report = _run_uniswapx_intent_engine(
        mode=mode,
        now_ms=obs_ms,
        uniswapx_client=uniswapx_client,
    )
    cross_venue_report = _run_cross_venue_and_aleph_engine(
        mode=mode,
        out_dir=out_dir,
        now_ms=obs_ms,
        ssh_host=ssh_host,
        bridge=bridge,
    )
    portfolio_report = _run_stage7_portfolio_allocator_engine()

    if eqn_raw_bytes is not None and not (out_dir / "eqn_snapshot.json").exists():
        _write_new(out_dir / "eqn_snapshot.json", eqn_raw_bytes)

    report: dict[str, Any] = {
        "schema_version": RADAR_SCHEMA_VERSION,
        "mode": mode,
        "observed_at_ms": obs_ms,
        "execution_eligible": False,
        "rust_fastpath_and_atomic_executor": rust_report,
        "evm_log_state_sync_and_liquidation": evm_sync_liq_report,
        "base_time_predeploy_verification": base_time_report,
        "eqn_intelligence_and_launchpad_gate": eqn_report,
        "uniswapx_dutch_v3_intent_shadow": intent_report,
        "aleph_cross_venue_and_saga": cross_venue_report,
        "stage7_portfolio_allocator": portfolio_report,
    }
    if reth_burn_report is not None:
        report["reth_burn_research"] = reth_burn_report
    if reth_minipool_oracle_report is not None:
        report["reth_minipool_oracle"] = reth_minipool_oracle_report
    if reth_wsteth_forward_report is not None:
        report["reth_wsteth_forward"] = reth_wsteth_forward_report
    if reth_route_arbiter_report is not None:
        report["reth_route_arbiter"] = reth_route_arbiter_report
    if opportunity_lifecycle_report is not None:
        report["opportunity_lifecycle"] = opportunity_lifecycle_report
    if reth_campaign_attribution_report is not None:
        report["reth_campaign_attribution"] = reth_campaign_attribution_report
    report_bytes = canonical_json(report) + b"\n"
    report_sha256 = sha256_hex(report_bytes)
    _write_new(out_dir / "radar_report.json", report_bytes)

    manifest: dict[str, Any] = {
        "schema_version": "oasis-opportunity-radar-manifest-v1",
        "mode": mode,
        "observed_at_ms": obs_ms,
        "execution_eligible": False,
        "radar_report_sha256": report_sha256,
        "aleph_shm_probe_sha256": cross_venue_report["aleph_shm_v12"]["file_sha256"],
        "eqn_raw_sha256": eqn_report["eqn_news"]["raw_sha256"],
        "base_time_batch_response_sha256": base_time_report["batch_response_sha256"],
        "portfolio_allocation_sha256": portfolio_report["report_sha256"],
    }
    if reth_burn_report is not None:
        if reth_burn_report["campaign"]["available"]:
            manifest["reth_dashboard_sha256"] = reth_burn_report["campaign"]["dashboard_sha256"]
        if reth_burn_report["direct_quote_validation"]["available"]:
            manifest["reth_direct_replay_sha256"] = reth_burn_report["direct_quote_validation"][
                "report_sha256"
            ]
        if reth_burn_report["split_routing"]["available"]:
            manifest["reth_split_backtest_sha256"] = reth_burn_report["split_routing"][
                "report_sha256"
            ]
    if reth_minipool_oracle_report is not None:
        manifest["reth_minipool_oracle_sha256"] = reth_minipool_oracle_report["report_sha256"]
    if reth_wsteth_forward_report is not None:
        manifest["reth_wsteth_forward_sha256"] = reth_wsteth_forward_report["report_sha256"]
    if reth_route_arbiter_report is not None:
        manifest["reth_route_arbiter_sha256"] = reth_route_arbiter_report["report_sha256"]
    if opportunity_lifecycle_report is not None:
        manifest["opportunity_lifecycle_sha256"] = opportunity_lifecycle_report["report_sha256"]
    if reth_campaign_attribution_report is not None:
        manifest["reth_campaign_attribution_sha256"] = reth_campaign_attribution_report[
            "report_sha256"
        ]
    _write_new(out_dir / "evidence_manifest.json", canonical_json(manifest) + b"\n")
    return manifest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=("synthetic", "public-shadow"),
        default="synthetic",
        help="Offline synthetic mode or bounded read-only public-shadow mode.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Output directory for immutable radar_report.json and evidence_manifest.json.",
    )
    parser.add_argument("--ssh-host", default="aleph", help="Read-only AlephTX WSL host alias.")
    parser.add_argument("--eqn-channel", default="all", help="Equation News channel or 'all'.")
    parser.add_argument("--eqn-limit", type=int, default=20, help="EQN items limit (1..100).")
    parser.add_argument("--now-ms", type=int, default=None, help="Explicit ms timestamp.")
    parser.add_argument("--bench-iters", type=int, default=50, help="Differential bench iters.")
    parser.add_argument(
        "--base-rpc-url",
        default=DEFAULT_BASE_RPC_URL,
        help="Read-only Base HTTPS JSON-RPC URL for bounded BaseTime predeploy verification.",
    )
    parser.add_argument(
        "--reth-dashboard-json",
        type=Path,
        default=None,
        help="Optional offline rETH burn campaign dashboard JSON (self-hash verified).",
    )
    parser.add_argument(
        "--reth-direct-replay-json",
        type=Path,
        default=None,
        help="Optional offline rETH direct-quote replay JSON (self-hash verified).",
    )
    parser.add_argument(
        "--reth-split-backtest-json",
        type=Path,
        default=None,
        help="Optional offline rETH split-routing backtest JSON (self-hash verified).",
    )
    parser.add_argument(
        "--reth-minipool-oracle-json",
        type=Path,
        default=None,
        help="Optional offline rETH minipool parent-oracle backtest JSON (self-hash verified).",
    )
    parser.add_argument(
        "--reth-wsteth-forward-json",
        type=Path,
        default=None,
        help="Optional offline rETH wstETH two-hop forward replay JSON (self-hash verified).",
    )
    parser.add_argument(
        "--reth-route-arbiter-json",
        type=Path,
        default=None,
        help=(
            "Optional offline rETH cross-venue route arbiter analysis or joint replay JSON "
            "(self-hash verified)."
        ),
    )
    parser.add_argument(
        "--opportunity-lifecycle-json",
        type=Path,
        default=None,
        help=(
            "Optional offline opportunity lifecycle calibration report JSON "
            "(report_sha256 and lifecycle_model.model_sha256 verified)."
        ),
    )
    parser.add_argument(
        "--reth-campaign-attribution-json",
        type=Path,
        default=None,
        help=(
            "Optional offline rETH multi-run campaign attribution report JSON "
            "(oasis.reth-campaign-attribution.v1, self-hash verified)."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        manifest = run_radar(
            mode=args.mode,
            out_dir=args.out,
            ssh_host=args.ssh_host,
            eqn_channel=args.eqn_channel,
            eqn_limit=args.eqn_limit,
            now_ms=args.now_ms,
            bench_iters=args.bench_iters,
            base_rpc_url=args.base_rpc_url,
            reth_dashboard_json=args.reth_dashboard_json,
            reth_direct_replay_json=args.reth_direct_replay_json,
            reth_split_backtest_json=args.reth_split_backtest_json,
            reth_minipool_oracle_json=args.reth_minipool_oracle_json,
            reth_wsteth_forward_json=args.reth_wsteth_forward_json,
            reth_route_arbiter_json=args.reth_route_arbiter_json,
            opportunity_lifecycle_json=args.opportunity_lifecycle_json,
            reth_campaign_attribution_json=args.reth_campaign_attribution_json,
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError, EqnFetchError) as exc:
        print(f"opportunity radar failed: {exc}", file=sys.stderr)
        return 2
    print(
        f"opportunity-radar mode={manifest['mode']} "
        f"report_sha256={manifest['radar_report_sha256']} execution_eligible=false"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
