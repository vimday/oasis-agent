use std::collections::{HashMap, HashSet};
use std::ffi::CString;
use std::os::raw::c_char;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::Path;
use std::sync::{Arc, LazyLock, Mutex};

use anyhow::{anyhow, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::aleph_shm::{AlephShmReader, SyntheticBboUpdate, write_synthetic_shm_v12};
use crate::audit_ring::{AuditHeaderSnapshot, OasisAuditRing};
use crate::cl_bitmap::{TickBitmapScanRequest, scan_tick_bitmaps};
use crate::cl_depth::{ClDepthRequest, build_venue_size_ladder};
use crate::cl_multitick::{
    ClSplitLadderRequest, build_multivenue_split_ladder, optimize_cl_split_ladder,
};
use crate::graph_arb::{
    BatchRouteInput, BatchSimulationReport, ComboOptimizeOptions, ComboOptimizeReport,
    CycleCandidate, CycleScanReport, CycleScanRequest, PoolGraph, PoolState, ScanCyclesOptions,
};
use crate::opportunity_lifecycle::calibrate_opportunity_lifecycle_wire_json;
use crate::pool_math::{
    amount0_delta, amount1_delta, amounts_for_liquidity, serde_u128_str, sqrt_price_at_tick,
};
use crate::reth_arbiter::{RethArbiterRequest, evaluate_reth_arbiter_wire_json};
use crate::reth_block::{RethBlockEvalRequest, evaluate_reth_block};
use crate::reth_burn::{RethBurnRequest, evaluate_reth_burn_ev};
use crate::reth_dual_deep_2tx::evaluate_reth_dual_deep_2tx_wire_json;
use crate::reth_joint_block::{
    RethJointBlockRequest, evaluate_reth_joint_block_size_sweep_wire_json,
    evaluate_reth_joint_block_verdict_wire_json, evaluate_reth_joint_block_wire_json,
};
use crate::reth_minipool_batch::schedule_reth_heterogeneous_batch_wire_json;
use crate::u256_math::U256;
use crate::wsteth_two_hop::{WstethTwoHopRequest, evaluate_wsteth_two_hop};

const MAX_FFI_JSON_BYTES: usize = 64 * 1024 * 1024;
const MAX_GRAPH_SESSIONS: usize = 16;
const MAX_GRAPH_SESSION_POOLS: usize = 4_096;
const MAX_GRAPH_SCAN_ANCHORS: usize = 16;
const MAX_GRAPH_SESSION_TICKS: usize = 262_144;
const GRAPH_SESSION_ABI: u32 = 1;
const GRAPH_SESSION_CAPABILITIES: &[&str] = &[
    "graph_session_v1",
    "atomic_successor_updates",
    "batched_anchor_scan",
    "shadow_only",
    "v4_bitmap_steps",
    "legacy_bitmap_steps",
    "stateful_batch_simulation",
    "combo_route_optimization",
];

static GRAPH_SESSION_BUILD_ID: LazyLock<String> = LazyLock::new(|| {
    // Source and build-mode identity. Callers can separately pin the loaded library bytes.
    let sources: &[&[u8]] = &[
        include_bytes!("../../Cargo.toml"),
        include_bytes!("../../Cargo.lock"),
        include_bytes!("../Cargo.toml"),
        include_bytes!("aleph_shm.rs"),
        include_bytes!("audit_ring.rs"),
        include_bytes!("cl_bitmap.rs"),
        include_bytes!("cl_depth.rs"),
        include_bytes!("cl_multitick.rs"),
        include_bytes!("ffi.rs"),
        include_bytes!("graph_arb.rs"),
        include_bytes!("lib.rs"),
        include_bytes!("pool_math.rs"),
        include_bytes!("reth_burn.rs"),
        include_bytes!("reth_dual_deep_2tx.rs"),
        include_bytes!("reth_minipool_batch.rs"),
        include_bytes!("u256_math.rs"),
        std::env::consts::ARCH.as_bytes(),
        std::env::consts::OS.as_bytes(),
        &[u8::from(cfg!(debug_assertions))],
    ];
    let mut hasher = Sha256::new();
    for source in sources {
        hasher.update((source.len() as u64).to_be_bytes());
        hasher.update(source);
    }
    hex::encode(hasher.finalize())
});

#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(deny_unknown_fields)]
struct GraphSessionBlock {
    chain_id: u64,
    block_number: u64,
    block_hash: String,
    parent_hash: String,
}

impl GraphSessionBlock {
    fn validate(&self) -> anyhow::Result<()> {
        ensure!(self.chain_id != 0, "graph block chain ID must be positive");
        let block = parse_graph_hash(&self.block_hash)?;
        let parent = parse_graph_hash(&self.parent_hash)?;
        ensure!(
            block != [0; 32] && block != parent,
            "invalid graph block hash"
        );
        ensure!(
            (parent == [0; 32]) == (self.block_number == 0),
            "invalid graph parent hash for height"
        );
        Ok(())
    }
}

fn parse_graph_hash(text: &str) -> anyhow::Result<[u8; 32]> {
    let hex = text
        .strip_prefix("0x")
        .ok_or_else(|| anyhow!("invalid graph block hash"))?;
    ensure!(
        hex.len() == 64
            && hex
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)),
        "graph block hash must be 32-byte lowercase hex"
    );
    let mut hash = [0; 32];
    hex::decode_to_slice(hex, &mut hash)?;
    Ok(hash)
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct GraphSessionOpenRequest {
    block: GraphSessionBlock,
    pools: Vec<PoolState>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct GraphSessionUpdateRequest {
    session_id: u64,
    block: GraphSessionBlock,
    pools: Vec<PoolState>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct GraphSessionHandle {
    session_id: u64,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct GraphSessionCapabilitiesRequest {}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct GraphSessionScanRequest {
    session_id: u64,
    block: GraphSessionBlock,
    anchors: Vec<GraphSessionAnchor>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct SimulateRouteBatchRequest {
    pools: Vec<PoolState>,
    routes: Vec<BatchRouteInput>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct OptimizeComboRoutesRequest {
    pools: Vec<PoolState>,
    candidates: Vec<BatchRouteInput>,
    options: ComboOptimizeOptions,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct GraphSessionSimulateBatchRequest {
    session_id: u64,
    block: GraphSessionBlock,
    routes: Vec<BatchRouteInput>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct GraphSessionOptimizeComboRequest {
    session_id: u64,
    block: GraphSessionBlock,
    candidates: Vec<BatchRouteInput>,
    options: ComboOptimizeOptions,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct GraphSessionAnchor {
    base_token: String,
    max_hops: usize,
    min_amount_in: U256,
    max_amount_in: U256,
    gas_cost_in_base: U256,
    l1_fee_in_base: U256,
    min_net_profit: U256,
    #[serde(default)]
    per_hop_gas_cost_in_base: U256,
    #[serde(default)]
    v2_hop_gas_cost_in_base: Option<U256>,
    #[serde(default)]
    cl_hop_gas_cost_in_base: Option<U256>,
    #[serde(default)]
    deduplicate_cycles: bool,
    #[serde(default)]
    changed_pools: Option<Vec<String>>,
}

impl From<GraphSessionAnchor> for CycleScanRequest {
    fn from(anchor: GraphSessionAnchor) -> Self {
        Self {
            base_tokens: vec![anchor.base_token],
            max_hops: anchor.max_hops,
            min_amount_in: anchor.min_amount_in,
            max_amount_in: anchor.max_amount_in,
            gas_cost_in_base: anchor.gas_cost_in_base,
            l1_fee_in_base: anchor.l1_fee_in_base,
            min_net_profit: anchor.min_net_profit,
            options: ScanCyclesOptions {
                per_hop_gas_cost_in_base: anchor.per_hop_gas_cost_in_base,
                v2_hop_gas_cost_in_base: anchor.v2_hop_gas_cost_in_base,
                cl_hop_gas_cost_in_base: anchor.cl_hop_gas_cost_in_base,
                deduplicate_cycles: anchor.deduplicate_cycles,
                changed_pools: anchor.changed_pools,
            },
        }
    }
}

#[derive(Serialize)]
struct GraphSessionStatus {
    session_id: u64,
    block: GraphSessionBlock,
    pool_count: usize,
    valid: bool,
}

#[derive(Serialize)]
struct GraphSessionScanResult {
    #[serde(flatten)]
    status: GraphSessionStatus,
    base_tokens: Vec<String>,
    reports: Vec<CycleScanReport>,
}

#[derive(Serialize)]
struct GraphSessionSimulateBatchResult {
    #[serde(flatten)]
    status: GraphSessionStatus,
    report: BatchSimulationReport,
}

#[derive(Serialize)]
struct GraphSessionOptimizeComboResult {
    #[serde(flatten)]
    status: GraphSessionStatus,
    report: ComboOptimizeReport,
}

struct GraphSession {
    block: GraphSessionBlock,
    graph: PoolGraph,
    tick_count: usize,
    valid: bool,
}

impl GraphSession {
    fn open(block: GraphSessionBlock, pools: Vec<PoolState>) -> anyhow::Result<Self> {
        block.validate()?;
        validate_graph_pool_batch(&block, &pools)?;
        let tick_count = pools.iter().map(|pool| pool.ticks.len()).sum();
        ensure!(
            tick_count <= MAX_GRAPH_SESSION_TICKS,
            "graph session tick limit exceeded"
        );
        let mut graph = PoolGraph::new();
        graph.upsert_pools(pools)?;
        Ok(Self {
            block,
            graph,
            tick_count,
            valid: true,
        })
    }

    fn status(&self, session_id: u64) -> GraphSessionStatus {
        GraphSessionStatus {
            session_id,
            block: self.block.clone(),
            pool_count: self.graph.len(),
            valid: self.valid,
        }
    }

    fn validate_advance(
        &self,
        block: &GraphSessionBlock,
        pools: &[PoolState],
    ) -> anyhow::Result<usize> {
        ensure!(
            self.valid,
            "graph session invalid; replace with a full snapshot"
        );
        block.validate()?;
        ensure!(
            self.block.chain_id == block.chain_id
                && self.block.block_number.checked_add(1) == Some(block.block_number)
                && self.block.block_hash == block.parent_hash
                && self.block.block_hash != block.block_hash,
            "graph block is not the current direct successor"
        );
        validate_graph_pool_batch(block, pools)?;
        let mut tick_count = self.tick_count;
        for pool in pools {
            let existing = self
                .graph
                .get_pool(block.chain_id, &pool.pool_id)
                .ok_or_else(|| {
                    anyhow!("graph delta refers to an unknown pool; replace the snapshot")
                })?;
            ensure!(
                existing.kind == pool.kind
                    && existing.token0 == canonical_graph_id(&pool.token0)
                    && existing.token1 == canonical_graph_id(&pool.token1)
                    && existing.decimals0 == pool.decimals0
                    && existing.decimals1 == pool.decimals1,
                "graph delta changes pool topology; replace the snapshot"
            );
            tick_count = tick_count - existing.ticks.len() + pool.ticks.len();
        }
        ensure!(
            tick_count <= MAX_GRAPH_SESSION_TICKS,
            "graph session tick limit exceeded"
        );
        Ok(tick_count)
    }

    fn advance(&mut self, block: GraphSessionBlock, pools: Vec<PoolState>) -> anyhow::Result<()> {
        let result = self
            .validate_advance(&block, &pools)
            .and_then(|tick_count| {
                self.graph.upsert_pools(pools)?;
                Ok(tick_count)
            });
        match result {
            Ok(tick_count) => {
                self.block = block;
                self.tick_count = tick_count;
                Ok(())
            }
            Err(error) => {
                self.valid = false;
                Err(error)
            }
        }
    }

    fn replace(&mut self, block: GraphSessionBlock, pools: Vec<PoolState>) -> anyhow::Result<()> {
        self.valid = false;
        ensure!(
            self.block.chain_id == block.chain_id,
            "graph replacement changes chain ID"
        );
        *self = Self::open(block, pools)?;
        Ok(())
    }

    fn scan(&mut self, input: GraphSessionScanRequest) -> anyhow::Result<GraphSessionScanResult> {
        ensure!(
            self.valid,
            "graph session invalid; replace with a full snapshot"
        );
        if input.block != self.block {
            self.valid = false;
            anyhow::bail!("graph scan expectation does not match the current block");
        }
        ensure!(
            (1..=MAX_GRAPH_SCAN_ANCHORS).contains(&input.anchors.len()),
            "graph scan anchor count out of bounds"
        );
        for anchor in &input.anchors {
            if let Some(changed) = &anchor.changed_pools {
                ensure!(
                    changed.len() <= MAX_GRAPH_SESSION_POOLS,
                    "graph scan pool limit exceeded"
                );
                ensure!(
                    changed
                        .iter()
                        .all(|id| self.graph.get_pool(self.block.chain_id, id).is_some()),
                    "graph scan changed pool is unknown"
                );
            }
        }
        let base_tokens = input
            .anchors
            .iter()
            .map(|anchor| canonical_graph_id(&anchor.base_token))
            .collect();
        let requests: Vec<_> = input
            .anchors
            .into_iter()
            .map(CycleScanRequest::from)
            .collect();
        let reports = self.graph.scan_cycles_batch(&requests)?;
        Ok(GraphSessionScanResult {
            status: self.status(input.session_id),
            base_tokens,
            reports,
        })
    }

    fn simulate_batch(
        &mut self,
        input: GraphSessionSimulateBatchRequest,
    ) -> anyhow::Result<GraphSessionSimulateBatchResult> {
        ensure!(
            self.valid,
            "graph session invalid; replace with a full snapshot"
        );
        if input.block != self.block {
            self.valid = false;
            anyhow::bail!("graph batch expectation does not match the current block");
        }
        let report = self.graph.simulate_route_batch(&input.routes)?;
        Ok(GraphSessionSimulateBatchResult {
            status: self.status(input.session_id),
            report,
        })
    }

    fn optimize_combo(
        &mut self,
        input: GraphSessionOptimizeComboRequest,
    ) -> anyhow::Result<GraphSessionOptimizeComboResult> {
        ensure!(
            self.valid,
            "graph session invalid; replace with a full snapshot"
        );
        if input.block != self.block {
            self.valid = false;
            anyhow::bail!("graph combo expectation does not match the current block");
        }
        let report = self
            .graph
            .optimize_combo_routes(&input.candidates, &input.options)?;
        Ok(GraphSessionOptimizeComboResult {
            status: self.status(input.session_id),
            report,
        })
    }
}

fn canonical_graph_id(id: &str) -> String {
    id.trim().to_ascii_lowercase()
}

fn validate_graph_pool_batch(block: &GraphSessionBlock, pools: &[PoolState]) -> anyhow::Result<()> {
    ensure!(
        pools.len() <= MAX_GRAPH_SESSION_POOLS,
        "graph session pool limit exceeded"
    );
    let mut seen = HashSet::with_capacity(pools.len());
    for pool in pools {
        ensure!(
            pool.chain_id == block.chain_id && pool.block_number == block.block_number,
            "graph pool observation does not match the bound block"
        );
        ensure!(
            seen.insert(canonical_graph_id(&pool.pool_id)),
            "duplicate graph pool identity"
        );
    }
    Ok(())
}

type SharedGraphSession = Arc<Mutex<Option<GraphSession>>>;

#[derive(Default)]
struct GraphSessions {
    last_id: u64,
    sessions: HashMap<u64, SharedGraphSession>,
}

static GRAPH_SESSIONS: LazyLock<Mutex<GraphSessions>> = LazyLock::new(Mutex::default);

fn open_graph_session(input: GraphSessionOpenRequest) -> anyhow::Result<GraphSessionStatus> {
    let session = GraphSession::open(input.block, input.pools)?;
    let mut state = GRAPH_SESSIONS
        .lock()
        .map_err(|_| anyhow!("graph registry unavailable"))?;
    ensure!(
        state.sessions.len() < MAX_GRAPH_SESSIONS,
        "graph session limit exceeded"
    );
    let session_id = state
        .last_id
        .checked_add(1)
        .ok_or_else(|| anyhow!("graph session ID exhausted"))?;
    let status = session.status(session_id);
    state.last_id = session_id;
    state
        .sessions
        .insert(session_id, Arc::new(Mutex::new(Some(session))));
    Ok(status)
}

fn with_graph_session<T>(
    id: u64,
    f: impl FnOnce(&mut GraphSession) -> anyhow::Result<T>,
) -> anyhow::Result<T> {
    let session = GRAPH_SESSIONS
        .lock()
        .map_err(|_| anyhow!("graph registry unavailable"))?
        .sessions
        .get(&id)
        .cloned()
        .ok_or_else(|| anyhow!("unknown graph session"))?;
    let mut guard = session
        .lock()
        .map_err(|_| anyhow!("graph session unavailable"))?;
    f(guard
        .as_mut()
        .ok_or_else(|| anyhow!("closed graph session"))?)
}

fn close_graph_session(id: u64) -> anyhow::Result<()> {
    let session = GRAPH_SESSIONS
        .lock()
        .map_err(|_| anyhow!("graph registry unavailable"))?
        .sessions
        .remove(&id)
        .ok_or_else(|| anyhow!("unknown graph session"))?;
    let mut guard = session
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    *guard = None;
    Ok(())
}

#[derive(Debug, Clone, Deserialize)]
pub struct ScanCyclesInput {
    pub pools: Vec<PoolState>,
    pub base_tokens: Vec<String>,
    pub max_hops: usize,
    pub min_amount_in: U256,
    pub max_amount_in: U256,
    pub gas_cost_in_base: U256,
    pub l1_fee_in_base: U256,
    pub min_net_profit: U256,
    #[serde(default)]
    pub audit_ring_path: Option<String>,
    #[serde(default)]
    pub block_number: Option<u64>,
    #[serde(default)]
    pub timestamp_ns: Option<u64>,
    #[serde(default)]
    pub per_hop_gas_cost_in_base: U256,
    #[serde(default)]
    pub v2_hop_gas_cost_in_base: Option<U256>,
    #[serde(default)]
    pub cl_hop_gas_cost_in_base: Option<U256>,
    #[serde(default)]
    pub deduplicate_cycles: bool,
    #[serde(default)]
    pub changed_pools: Option<Vec<String>>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct SyntheticBboUpdateDto {
    pub symbol_id: u16,
    pub exchange_id: u8,
    pub msg_type: u8,
    pub seqlock: u32,
    pub timestamp_ns: u64,
    pub bid_price: f64,
    pub bid_size: f64,
    pub ask_price: f64,
    pub ask_size: f64,
    pub version: u64,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "cmd", rename_all = "snake_case")]
enum FfiRequest {
    Ping,
    GraphSessionCapabilities(GraphSessionCapabilitiesRequest),
    GraphSessionOpen(GraphSessionOpenRequest),
    GraphSessionAdvance(GraphSessionUpdateRequest),
    GraphSessionReplace(GraphSessionUpdateRequest),
    GraphSessionStatus(GraphSessionHandle),
    GraphSessionScan(GraphSessionScanRequest),
    GraphSessionSimulateBatch(GraphSessionSimulateBatchRequest),
    GraphSessionOptimizeCombo(GraphSessionOptimizeComboRequest),
    GraphSessionClose(GraphSessionHandle),
    SimulateRouteBatch(SimulateRouteBatchRequest),
    OptimizeComboRoutes(OptimizeComboRoutesRequest),
    SqrtPriceAtTick {
        tick: i32,
    },
    AmountDeltas {
        sqrt_price_a_x96: U256,
        sqrt_price_b_x96: U256,
        #[serde(with = "serde_u128_str")]
        liquidity: u128,
        round_up: bool,
    },
    AmountsForLiquidity {
        sqrt_price_x96: U256,
        sqrt_price_lower_x96: U256,
        sqrt_price_upper_x96: U256,
        #[serde(with = "serde_u128_str")]
        liquidity: u128,
        round_up: bool,
    },
    QuotePool {
        pool: PoolState,
        token_in: String,
        amount_in: U256,
    },
    ScanCycles(ScanCyclesInput),
    ReadAlephBbo {
        path: String,
        num_symbols: usize,
        symbol_id: u16,
        exchange_id: u8,
    },
    WriteSyntheticAlephShm {
        path: String,
        num_symbols: usize,
        updates: Vec<SyntheticBboUpdateDto>,
    },
    AuditRingInit {
        path: String,
    },
    AuditRingEmit {
        path: String,
        candidate: CycleCandidate,
        block_number: u64,
        timestamp_ns: u64,
    },
}

#[derive(Serialize)]
struct FfiSuccess<T: Serialize> {
    ok: bool,
    result: T,
}

#[derive(Serialize)]
struct FfiError {
    ok: bool,
    error: String,
}

#[derive(Serialize)]
struct PingResult {
    service: &'static str,
    version: &'static str,
}

#[derive(Serialize)]
struct SqrtPriceResult {
    sqrt_price_x96: U256,
}

#[derive(Serialize)]
struct AmountDeltasResult {
    amount0: U256,
    amount1: U256,
}

#[derive(Serialize)]
struct AlephBboResult {
    seqlock: u32,
    msg_type: u8,
    exchange_id: u8,
    symbol_id: u16,
    timestamp_ns: u64,
    bid_price: f64,
    bid_size: f64,
    ask_price: f64,
    ask_size: f64,
}

#[derive(Serialize)]
struct AuditEmitResult {
    seq_id: u64,
}

pub fn execute_scan_cycles(input: ScanCyclesInput) -> anyhow::Result<CycleScanReport> {
    let mut ring = match input.audit_ring_path.as_deref() {
        Some(path) => {
            let r = OasisAuditRing::create_or_open(Path::new(path))?;
            r.check_not_halted()?;
            Some(r)
        }
        None => None,
    };

    let mut graph = PoolGraph::new();
    for pool in input.pools {
        graph.upsert_pool(pool)?;
    }

    let options = ScanCyclesOptions {
        per_hop_gas_cost_in_base: input.per_hop_gas_cost_in_base,
        v2_hop_gas_cost_in_base: input.v2_hop_gas_cost_in_base,
        cl_hop_gas_cost_in_base: input.cl_hop_gas_cost_in_base,
        deduplicate_cycles: input.deduplicate_cycles,
        changed_pools: input.changed_pools,
    };

    let report = graph.scan_cycles_with_options(
        &input.base_tokens,
        input.max_hops,
        input.min_amount_in,
        input.max_amount_in,
        input.gas_cost_in_base,
        input.l1_fee_in_base,
        input.min_net_profit,
        &options,
    )?;

    if let Some(ref mut audit_ring) = ring {
        let block_num = input.block_number.unwrap_or(0);
        let ts_ns = input.timestamp_ns.unwrap_or(0);
        for candidate in &report.candidates {
            audit_ring.emit_candidate(candidate, block_num, ts_ns)?;
        }
    }

    Ok(report)
}

fn eval_json_inner(raw: &str) -> anyhow::Result<String> {
    let req: FfiRequest = serde_json::from_str(raw)?;
    match req {
        FfiRequest::Ping => serialize_ok(PingResult {
            service: "oasis-core",
            version: env!("CARGO_PKG_VERSION"),
        }),
        FfiRequest::GraphSessionCapabilities(_) => serialize_ok(serde_json::json!({
            "service": "oasis-core",
            "version": env!("CARGO_PKG_VERSION"),
            "abi_version": GRAPH_SESSION_ABI,
            "build_id": GRAPH_SESSION_BUILD_ID.as_str(),
            "capabilities": GRAPH_SESSION_CAPABILITIES,
            "max_sessions": MAX_GRAPH_SESSIONS,
            "max_pools": MAX_GRAPH_SESSION_POOLS,
            "max_anchors": MAX_GRAPH_SCAN_ANCHORS,
            "max_ticks": MAX_GRAPH_SESSION_TICKS,
        })),
        FfiRequest::GraphSessionOpen(input) => serialize_ok(open_graph_session(input)?),
        FfiRequest::GraphSessionAdvance(input) => {
            let session_id = input.session_id;
            let status = with_graph_session(session_id, |session| {
                session.advance(input.block, input.pools)?;
                Ok(session.status(session_id))
            })?;
            serialize_ok(status)
        }
        FfiRequest::GraphSessionReplace(input) => {
            let session_id = input.session_id;
            let status = with_graph_session(session_id, |session| {
                session.replace(input.block, input.pools)?;
                Ok(session.status(session_id))
            })?;
            serialize_ok(status)
        }
        FfiRequest::GraphSessionStatus(input) => {
            let session_id = input.session_id;
            serialize_ok(with_graph_session(session_id, |session| {
                Ok(session.status(session_id))
            })?)
        }
        FfiRequest::GraphSessionScan(input) => {
            serialize_ok(with_graph_session(input.session_id, |session| {
                session.scan(input)
            })?)
        }
        FfiRequest::GraphSessionSimulateBatch(input) => {
            serialize_ok(with_graph_session(input.session_id, |session| {
                session.simulate_batch(input)
            })?)
        }
        FfiRequest::GraphSessionOptimizeCombo(input) => {
            serialize_ok(with_graph_session(input.session_id, |session| {
                session.optimize_combo(input)
            })?)
        }
        FfiRequest::GraphSessionClose(input) => {
            close_graph_session(input.session_id)?;
            serialize_ok(serde_json::json!({ "session_id": input.session_id, "closed": true }))
        }
        FfiRequest::SimulateRouteBatch(input) => {
            let mut graph = PoolGraph::new();
            graph.upsert_pools(input.pools)?;
            serialize_ok(graph.simulate_route_batch(&input.routes)?)
        }
        FfiRequest::OptimizeComboRoutes(input) => {
            let mut graph = PoolGraph::new();
            graph.upsert_pools(input.pools)?;
            serialize_ok(graph.optimize_combo_routes(&input.candidates, &input.options)?)
        }
        FfiRequest::SqrtPriceAtTick { tick } => {
            let sqrt_price_x96 = sqrt_price_at_tick(tick)?;
            serialize_ok(SqrtPriceResult { sqrt_price_x96 })
        }
        FfiRequest::AmountDeltas {
            sqrt_price_a_x96,
            sqrt_price_b_x96,
            liquidity,
            round_up,
        } => {
            let amount0 = amount0_delta(sqrt_price_a_x96, sqrt_price_b_x96, liquidity, round_up)?;
            let amount1 = amount1_delta(sqrt_price_a_x96, sqrt_price_b_x96, liquidity, round_up)?;
            serialize_ok(AmountDeltasResult { amount0, amount1 })
        }
        FfiRequest::AmountsForLiquidity {
            sqrt_price_x96,
            sqrt_price_lower_x96,
            sqrt_price_upper_x96,
            liquidity,
            round_up,
        } => {
            let (amount0, amount1) = amounts_for_liquidity(
                sqrt_price_x96,
                sqrt_price_lower_x96,
                sqrt_price_upper_x96,
                liquidity,
                round_up,
            )?;
            serialize_ok(AmountDeltasResult { amount0, amount1 })
        }
        FfiRequest::QuotePool {
            pool,
            token_in,
            amount_in,
        } => {
            let chain_id = pool.chain_id;
            let pool_id = pool.pool_id.clone();
            let mut graph = PoolGraph::new();
            graph.upsert_pool(pool)?;
            let out = graph.quote_pool(chain_id, &pool_id, &token_in, amount_in)?;
            serialize_ok(out)
        }
        FfiRequest::ScanCycles(input) => {
            let report = execute_scan_cycles(input)?;
            serialize_ok(report)
        }
        FfiRequest::ReadAlephBbo {
            path,
            num_symbols,
            symbol_id,
            exchange_id,
        } => {
            let mut reader = AlephShmReader::open(Path::new(&path), num_symbols)?;
            let msg = reader.read_slot(symbol_id, exchange_id)?;
            serialize_ok(AlephBboResult {
                seqlock: msg.seqlock,
                msg_type: msg.msg_type,
                exchange_id: msg.exchange_id,
                symbol_id: msg.symbol_id,
                timestamp_ns: msg.timestamp_ns,
                bid_price: msg.bid_price,
                bid_size: msg.bid_size,
                ask_price: msg.ask_price,
                ask_size: msg.ask_size,
            })
        }
        FfiRequest::WriteSyntheticAlephShm {
            path,
            num_symbols,
            updates,
        } => {
            let mapped: Vec<SyntheticBboUpdate> = updates
                .into_iter()
                .map(|u| SyntheticBboUpdate {
                    symbol_id: u.symbol_id,
                    exchange_id: u.exchange_id,
                    msg_type: u.msg_type,
                    seqlock: u.seqlock,
                    timestamp_ns: u.timestamp_ns,
                    bid_price: u.bid_price,
                    bid_size: u.bid_size,
                    ask_price: u.ask_price,
                    ask_size: u.ask_size,
                    version: u.version,
                })
                .collect();
            write_synthetic_shm_v12(Path::new(&path), num_symbols, &mapped)?;
            serialize_ok(serde_json::json!({ "written": mapped.len() }))
        }
        FfiRequest::AuditRingInit { path } => {
            let ring = OasisAuditRing::create_or_open(Path::new(&path))?;
            let snapshot: AuditHeaderSnapshot = ring.header_snapshot();
            serialize_ok(snapshot)
        }
        FfiRequest::AuditRingEmit {
            path,
            candidate,
            block_number,
            timestamp_ns,
        } => {
            let mut ring = OasisAuditRing::create_or_open(Path::new(&path))?;
            let seq_id = ring.emit_candidate(&candidate, block_number, timestamp_ns)?;
            serialize_ok(AuditEmitResult { seq_id })
        }
    }
}

fn serialize_ok<T: Serialize>(result: T) -> anyhow::Result<String> {
    Ok(serde_json::to_string(&FfiSuccess { ok: true, result })?)
}

fn serialize_err(msg: &str) -> String {
    serde_json::to_string(&FfiError {
        ok: false,
        error: msg.to_string(),
    })
    .unwrap_or_else(|_| String::from(r#"{"ok":false,"error":"serialization_failed"}"#))
}

fn into_c_string_ptr(s: String) -> *mut c_char {
    match CString::new(s) {
        Ok(cstr) => cstr.into_raw(),
        Err(_) => CString::new(r#"{"ok":false,"error":"interior_nul_in_response"}"#)
            .expect("static JSON contains no NUL")
            .into_raw(),
    }
}

/// Evaluate a JSON command and return a heap-allocated NUL-terminated JSON string.
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// If `len > 0`, `ptr` must point to `len` valid, readable bytes for the duration of this call.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_core_eval_json(ptr: *const u8, len: usize) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if ptr.is_null() || len == 0 || len > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: null, empty, or oversized buffer");
        }
        // SAFETY: Caller guarantees `ptr` points to `len` valid readable bytes.
        let bytes = unsafe { std::slice::from_raw_parts(ptr, len) };
        match std::str::from_utf8(bytes) {
            Ok(text) => match eval_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

fn evaluate_reth_burn_json_inner(raw: &str) -> anyhow::Result<String> {
    let req: RethBurnRequest = serde_json::from_str(raw)?;
    let decision = evaluate_reth_burn_ev(&req)?;
    serialize_ok(decision)
}

/// Evaluate a Rocket Pool rETH burn regime + EV request from a NUL-terminated UTF-8 JSON string.
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// `request_json` must either be null or point to a valid NUL-terminated C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_evaluate_reth_burn_json(request_json: *const c_char) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if request_json.is_null() {
            return serialize_err("invalid_input: null request_json");
        }
        // SAFETY: Caller guarantees `request_json` points to a valid NUL-terminated C string.
        let cstr = unsafe { std::ffi::CStr::from_ptr(request_json) };
        let bytes = cstr.to_bytes();
        if bytes.is_empty() || bytes.len() > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: empty or oversized buffer");
        }
        match std::str::from_utf8(bytes) {
            Ok(text) => match evaluate_reth_burn_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

fn evaluate_cl_depth_json_inner(raw: &str) -> anyhow::Result<String> {
    let req: ClDepthRequest = serde_json::from_str(raw)?;
    let report = build_venue_size_ladder(&req)?;
    serialize_ok(report)
}

/// Evaluate a concentrated-liquidity single-tick depth & multi-venue size-ladder request
/// from a NUL-terminated UTF-8 JSON string.
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// `request_json` must either be null or point to a valid NUL-terminated C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_evaluate_cl_depth_json(request_json: *const c_char) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if request_json.is_null() {
            return serialize_err("invalid_input: null request_json");
        }
        // SAFETY: Caller guarantees `request_json` points to a valid NUL-terminated C string.
        let cstr = unsafe { std::ffi::CStr::from_ptr(request_json) };
        let bytes = cstr.to_bytes();
        if bytes.is_empty() || bytes.len() > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: empty or oversized buffer");
        }
        match std::str::from_utf8(bytes) {
            Ok(text) => match evaluate_cl_depth_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

fn optimize_cl_split_json_inner(raw: &str) -> anyhow::Result<String> {
    let req: ClSplitLadderRequest = serde_json::from_str(raw)?;
    let report = build_multivenue_split_ladder(&req)?;
    serialize_ok(report)
}

/// Evaluate a multi-tick concentrated-liquidity gas-aware cross-venue split-order ladder
/// from a NUL-terminated UTF-8 JSON string.
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// `request_json` must either be null or point to a valid NUL-terminated C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_optimize_cl_split_json(request_json: *const c_char) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if request_json.is_null() {
            return serialize_err("invalid_input: null request_json");
        }
        // SAFETY: Caller guarantees `request_json` points to a valid NUL-terminated C string.
        let cstr = unsafe { std::ffi::CStr::from_ptr(request_json) };
        let bytes = cstr.to_bytes();
        if bytes.is_empty() || bytes.len() > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: empty or oversized buffer");
        }
        match std::str::from_utf8(bytes) {
            Ok(text) => match optimize_cl_split_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

fn optimize_cl_split_ladder_json_inner(raw: &str) -> anyhow::Result<String> {
    let req: ClSplitLadderRequest = serde_json::from_str(raw)?;
    let report = optimize_cl_split_ladder(&req)?;
    serialize_ok(report)
}

/// Evaluate a batched multi-size concentrated-liquidity split ladder in ONE C-ABI call,
/// pre-parsing pools and multi-tick schedules once across up to 32 probe sizes.
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// `request_json` must either be null or point to a valid NUL-terminated C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_optimize_cl_split_ladder_json(
    request_json: *const c_char,
) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if request_json.is_null() {
            return serialize_err("invalid_input: null request_json");
        }
        // SAFETY: Caller guarantees `request_json` points to a valid NUL-terminated C string.
        let cstr = unsafe { std::ffi::CStr::from_ptr(request_json) };
        let bytes = cstr.to_bytes();
        if bytes.is_empty() || bytes.len() > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: empty or oversized buffer");
        }
        match std::str::from_utf8(bytes) {
            Ok(text) => match optimize_cl_split_ladder_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

fn scan_tick_bitmaps_json_inner(raw: &str) -> anyhow::Result<String> {
    let req: TickBitmapScanRequest = serde_json::from_str(raw)?;
    let report = scan_tick_bitmaps(&req)?;
    serialize_ok(report)
}

/// Scan Uniswap v3/v4 `tickBitmap` words into exact aligned initialized ticks in trade-traversal
/// order from a NUL-terminated UTF-8 JSON string.
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// `input_json` must either be null or point to a valid NUL-terminated C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_scan_tick_bitmaps_json(input_json: *const c_char) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if input_json.is_null() {
            return serialize_err("invalid_input: null input_json");
        }
        // SAFETY: Caller guarantees `input_json` points to a valid NUL-terminated C string.
        let cstr = unsafe { std::ffi::CStr::from_ptr(input_json) };
        let bytes = cstr.to_bytes();
        if bytes.is_empty() || bytes.len() > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: empty or oversized buffer");
        }
        match std::str::from_utf8(bytes) {
            Ok(text) => match scan_tick_bitmaps_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

fn evaluate_reth_block_json_inner(raw: &str) -> anyhow::Result<String> {
    let req: RethBlockEvalRequest = serde_json::from_str(raw)?;
    let report = evaluate_reth_block(&req)?;
    serialize_ok(report)
}

/// Evaluate a unified full-block Rocket Pool rETH decision (optional hardware `tickBitmap` scan,
/// batched multi-tick split ladder with `ProtocolFee` + Wave 18 `route_gas`, and per-size EV +
/// empirical bribe ranking) in ONE C-ABI JSON call.
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// `request_json` must either be null or point to a valid NUL-terminated C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_evaluate_reth_block_json(
    request_json: *const c_char,
) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if request_json.is_null() {
            return serialize_err("invalid_input: null request_json");
        }
        // SAFETY: Caller guarantees `request_json` points to a valid NUL-terminated C string.
        let cstr = unsafe { std::ffi::CStr::from_ptr(request_json) };
        let bytes = cstr.to_bytes();
        if bytes.is_empty() || bytes.len() > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: empty or oversized buffer");
        }
        match std::str::from_utf8(bytes) {
            Ok(text) => match evaluate_reth_block_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

fn evaluate_wsteth_two_hop_json_inner(raw: &str) -> anyhow::Result<String> {
    let req: WstethTwoHopRequest = serde_json::from_str(raw)?;
    let report = evaluate_wsteth_two_hop(&req)?;
    serialize_ok(report)
}

/// Evaluate a batched `ETH -> wstETH -> rETH` two-hop multi-tick exact-output quote,
/// best-pool selector, and gas break-even check in ONE C-ABI JSON call.
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// `request_json` must either be null or point to a valid NUL-terminated C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_evaluate_wsteth_two_hop_json(
    request_json: *const c_char,
) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if request_json.is_null() {
            return serialize_err("invalid_input: null request_json");
        }
        // SAFETY: Caller guarantees `request_json` points to a valid NUL-terminated C string.
        let cstr = unsafe { std::ffi::CStr::from_ptr(request_json) };
        let bytes = cstr.to_bytes();
        if bytes.is_empty() || bytes.len() > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: empty or oversized buffer");
        }
        match std::str::from_utf8(bytes) {
            Ok(text) => match evaluate_wsteth_two_hop_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

fn arbitrate_reth_burn_json_inner(raw: &str) -> anyhow::Result<String> {
    let req: RethArbiterRequest = serde_json::from_str(raw)?;
    Ok(evaluate_reth_arbiter_wire_json(&req)?)
}

fn evaluate_reth_joint_block_json_inner(raw: &str) -> anyhow::Result<String> {
    let req: RethJointBlockRequest = serde_json::from_str(raw)?;
    Ok(evaluate_reth_joint_block_wire_json(req)?)
}

fn evaluate_reth_joint_block_verdict_json_inner(raw: &str) -> anyhow::Result<String> {
    Ok(evaluate_reth_joint_block_verdict_wire_json(raw)?)
}

fn evaluate_reth_joint_block_size_sweep_json_inner(raw: &str) -> anyhow::Result<String> {
    Ok(evaluate_reth_joint_block_size_sweep_wire_json(raw)?)
}

fn schedule_reth_heterogeneous_batch_json_inner(raw: &str) -> anyhow::Result<String> {
    Ok(schedule_reth_heterogeneous_batch_wire_json(raw)?)
}

fn evaluate_reth_dual_deep_2tx_json_inner(raw: &str) -> anyhow::Result<String> {
    Ok(evaluate_reth_dual_deep_2tx_wire_json(raw)?)
}

/// Evaluate all `(surge x base_fee)` cells for disjoint dual-deep whale splits
/// (`Ekubo Direct ETH/rETH` + disjoint `wstETH Two-Hop ETH->wstETH->rETH`) in ONE panic-safe
/// pure checked-integer Rust C-ABI call with ZERO intermediate FFI round-trips, returning a
/// canonically sealed `oasis.rust-reth-dual-deep-2tx.v1` response with locked authority flags.
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// `request_json` must either be null or point to a valid NUL-terminated C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_evaluate_reth_dual_deep_2tx_json(
    request_json: *const c_char,
) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if request_json.is_null() {
            return serialize_err("invalid_input: null request_json");
        }
        // SAFETY: Caller guarantees `request_json` points to a valid NUL-terminated C string.
        let cstr = unsafe { std::ffi::CStr::from_ptr(request_json) };
        let bytes = cstr.to_bytes();
        if bytes.is_empty() || bytes.len() > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: empty or oversized buffer");
        }
        match std::str::from_utf8(bytes) {
            Ok(text) => match evaluate_reth_dual_deep_2tx_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

/// Execute the full 3-class heterogeneous (`minipool_v3`/`minipool_legacy`, `megapool`,
/// `node_distributor`) `k = 0..8` Pareto-pruned inflow batch scheduler in ONE panic-safe C-ABI
/// call, invoking `reth_joint_block::evaluate_reth_joint_block_size_sweep` directly in memory
/// with ZERO intermediate JSON round-trips and returning a canonically sealed
/// `oasis.rust-reth-heterogeneous-batch.v1` response with locked non-authority flags.
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// `request_json` must either be null or point to a valid NUL-terminated C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_schedule_reth_heterogeneous_batch_json(
    request_json: *const c_char,
) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if request_json.is_null() {
            return serialize_err("invalid_input: null request_json");
        }
        // SAFETY: Caller guarantees `request_json` points to a valid NUL-terminated C string.
        let cstr = unsafe { std::ffi::CStr::from_ptr(request_json) };
        let bytes = cstr.to_bytes();
        if bytes.is_empty() || bytes.len() > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: empty or oversized buffer");
        }
        match std::str::from_utf8(bytes) {
            Ok(text) => match schedule_reth_heterogeneous_batch_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

/// Evaluate a multi-size Rocket Pool rETH burn-size & route sweep (`1..=32` unique sizes) in ONE
/// panic-safe C-ABI call, parsing all direct + `wstETH` multi-tick pools ONCE, evaluating the
/// full `wstETH` two-hop ladder ONCE, running exact canonical arbitration + `decision_sha256` at
/// every size, and selecting the globally optimal `(size_reth_wei, route)` with locked
/// non-authority flags (`oasis.rust-reth-joint-block-size-sweep.v1`).
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// If `req_len > 0`, `req_ptr` must point to `req_len` valid, readable bytes for the duration
/// of this call.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_evaluate_reth_joint_block_size_sweep_json(
    req_ptr: *const c_char,
    req_len: usize,
) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if req_ptr.is_null() || req_len == 0 || req_len > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: null, empty, or oversized buffer");
        }
        // SAFETY: Caller guarantees `req_ptr` points to `req_len` valid readable bytes.
        let bytes = unsafe { std::slice::from_raw_parts(req_ptr.cast::<u8>(), req_len) };
        if bytes.contains(&0) {
            return serialize_err("invalid_input: request contains interior NUL byte");
        }
        match std::str::from_utf8(bytes) {
            Ok(text) => match evaluate_reth_joint_block_size_sweep_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

/// Evaluate all three Rocket Pool rETH joint-block stages and emit ONLY the compact zero-float
/// slim verdict JSON (`oasis.rust-reth-joint-block-verdict.v1`) with exact `decision_sha256`
/// seals, primary winner, winning quote summary, stress verdicts, and exact rational family
/// crossovers in ONE panic-safe C-ABI call.
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// If `req_len > 0`, `req_ptr` must point to `req_len` valid, readable bytes for the duration
/// of this call.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_evaluate_reth_joint_block_verdict_json(
    req_ptr: *const c_char,
    req_len: usize,
) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if req_ptr.is_null() || req_len == 0 || req_len > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: null, empty, or oversized buffer");
        }
        // SAFETY: Caller guarantees `req_ptr` points to `req_len` valid readable bytes.
        let bytes = unsafe { std::slice::from_raw_parts(req_ptr.cast::<u8>(), req_len) };
        if bytes.contains(&0) {
            return serialize_err("invalid_input: request contains interior NUL byte");
        }
        match std::str::from_utf8(bytes) {
            Ok(text) => match evaluate_reth_joint_block_verdict_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

/// Evaluate all three Rocket Pool rETH joint-block stages (direct CL depth pools,
/// batched `ETH -> wstETH -> rETH` two-hop ladder, canonical candidate assembly with optional
/// lifecycle adjustments, and unified route arbitration + stress sweep + family crossovers)
/// in ONE C-ABI JSON call with zero intermediate JSON roundtrips.
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// `request_json` must either be null or point to a valid NUL-terminated C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_evaluate_reth_joint_block_json(
    request_json: *const c_char,
) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if request_json.is_null() {
            return serialize_err("invalid_input: null request_json");
        }
        // SAFETY: Caller guarantees `request_json` points to a valid NUL-terminated C string.
        let cstr = unsafe { std::ffi::CStr::from_ptr(request_json) };
        let bytes = cstr.to_bytes();
        if bytes.is_empty() || bytes.len() > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: empty or oversized buffer");
        }
        match std::str::from_utf8(bytes) {
            Ok(text) => match evaluate_reth_joint_block_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

/// Evaluate a unified cross-venue Rocket Pool rETH burn route arbitration decision
/// (plus optional multi-regime base-fee stress sweep, pairwise route-family crossovers,
/// and stateless bidirectional anti-self-bid arrival-order audit) in ONE C-ABI JSON call.
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// `request_json` must either be null or point to a valid NUL-terminated C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_arbitrate_reth_burn_json(
    request_json: *const c_char,
) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if request_json.is_null() {
            return serialize_err("invalid_input: null request_json");
        }
        // SAFETY: Caller guarantees `request_json` points to a valid NUL-terminated C string.
        let cstr = unsafe { std::ffi::CStr::from_ptr(request_json) };
        let bytes = cstr.to_bytes();
        if bytes.is_empty() || bytes.len() > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: empty or oversized buffer");
        }
        match std::str::from_utf8(bytes) {
            Ok(text) => match arbitrate_reth_burn_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

fn calibrate_opportunity_lifecycle_json_inner(raw: &str) -> anyhow::Result<String> {
    Ok(calibrate_opportunity_lifecycle_wire_json(raw)?)
}

/// Calibrate empirical pool opportunity lifecycle, block-lag survival, residual net retention,
/// price/liquidity churn, burn competition, and deterministic 4-tier scheduling classification
/// (with canonical `model_sha256` sealing) in ONE C-ABI JSON call.
/// Callers must free the returned pointer with `oasis_core_free_str`.
///
/// # Safety
/// `request_json` must either be null or point to a valid NUL-terminated C string.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_calibrate_opportunity_lifecycle_json(
    request_json: *const c_char,
) -> *mut c_char {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        if request_json.is_null() {
            return serialize_err("invalid_input: null request_json");
        }
        // SAFETY: Caller guarantees `request_json` points to a valid NUL-terminated C string.
        let cstr = unsafe { std::ffi::CStr::from_ptr(request_json) };
        let bytes = cstr.to_bytes();
        if bytes.is_empty() || bytes.len() > MAX_FFI_JSON_BYTES {
            return serialize_err("invalid_input: empty or oversized buffer");
        }
        match std::str::from_utf8(bytes) {
            Ok(text) => match calibrate_opportunity_lifecycle_json_inner(text) {
                Ok(json_out) => json_out,
                Err(err) => serialize_err(&err.to_string()),
            },
            Err(err) => serialize_err(&format!("invalid_utf8: {err}")),
        }
    }));

    match outcome {
        Ok(json_out) => into_c_string_ptr(json_out),
        Err(_) => into_c_string_ptr(String::from(r#"{"ok":false,"error":"internal_panic"}"#)),
    }
}

/// Free a string previously returned by `oasis_core_eval_json`,
/// `oasis_evaluate_reth_burn_json`, `oasis_evaluate_cl_depth_json`,
/// `oasis_optimize_cl_split_json`, `oasis_optimize_cl_split_ladder_json`,
/// `oasis_scan_tick_bitmaps_json`, `oasis_evaluate_reth_block_json`,
/// `oasis_evaluate_wsteth_two_hop_json`, `oasis_arbitrate_reth_burn_json`,
/// or `oasis_calibrate_opportunity_lifecycle_json`.
///
/// # Safety
/// `ptr` must either be null or a pointer previously returned by `oasis_core_eval_json`,
/// `oasis_evaluate_reth_burn_json`, `oasis_evaluate_cl_depth_json`,
/// `oasis_optimize_cl_split_json`, `oasis_optimize_cl_split_ladder_json`,
/// `oasis_scan_tick_bitmaps_json`, `oasis_evaluate_reth_block_json`,
/// `oasis_evaluate_wsteth_two_hop_json`, `oasis_evaluate_reth_joint_block_json`,
/// `oasis_evaluate_reth_joint_block_verdict_json`, `oasis_arbitrate_reth_burn_json`,
/// or `oasis_calibrate_opportunity_lifecycle_json` that has not already been freed.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn oasis_core_free_str(ptr: *mut c_char) {
    if ptr.is_null() {
        return;
    }
    let _ = catch_unwind(AssertUnwindSafe(|| {
        // SAFETY: `ptr` was allocated via `CString::into_raw` by `oasis_core_eval_json`.
        unsafe {
            drop(CString::from_raw(ptr));
        }
    }));
}

/// Read back a C string pointer (test helper for Rust tests).
#[cfg(test)]
fn read_and_free(ptr: *mut c_char) -> String {
    assert!(!ptr.is_null());
    let text = unsafe { std::ffi::CStr::from_ptr(ptr) }
        .to_str()
        .expect("valid UTF-8")
        .to_string();
    unsafe { oasis_core_free_str(ptr) };
    text
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{Value, json};

    fn ffi(request: Value) -> Value {
        let data = serde_json::to_vec(&request).unwrap();
        let response = unsafe { oasis_core_eval_json(data.as_ptr(), data.len()) };
        serde_json::from_str(&read_and_free(response)).unwrap()
    }

    fn ok(request: Value) -> Value {
        let response = ffi(request);
        assert_eq!(response["ok"], true, "{response}");
        response["result"].clone()
    }

    fn rejected(request: Value, message: &str) {
        let response = ffi(request);
        assert_eq!(response["ok"], false, "{response}");
        assert!(
            response["error"].as_str().unwrap().contains(message),
            "{response}"
        );
    }

    fn test_block(number: u64, hash: u64, parent: u64) -> Value {
        json!({
            "chain_id": 8453, "block_number": number,
            "block_hash": format!("0x{hash:064x}"), "parent_hash": format!("0x{parent:064x}"),
        })
    }

    fn test_pool(id: &str, number: u64, reserve1: &str) -> Value {
        json!({
            "chain_id": 8453, "pool_id": id, "kind": "V2", "token0": "a", "token1": "b",
            "decimals0": 18, "decimals1": 18, "fee_pips": 3000,
            "reserve0": "1000", "reserve1": reserve1, "block_number": number,
        })
    }

    fn test_anchor(token: &str) -> Value {
        json!({
            "base_token": token, "max_hops": 2, "min_amount_in": "20", "max_amount_in": "40",
            "gas_cost_in_base": "2", "l1_fee_in_base": "1", "min_net_profit": "1",
        })
    }

    fn without_time(mut report: Value) -> Value {
        report.as_object_mut().unwrap().remove("elapsed_ns");
        report
    }

    #[test]
    fn ffi_ping_and_null_safety() {
        let null_res = unsafe { oasis_core_eval_json(std::ptr::null(), 0) };
        let null_txt = read_and_free(null_res);
        assert!(null_txt.contains(r#""ok":false"#));

        let req = br#"{"cmd":"ping"}"#;
        let ok_res = unsafe { oasis_core_eval_json(req.as_ptr(), req.len()) };
        let ok_txt = read_and_free(ok_res);
        assert!(ok_txt.contains(r#""ok":true"#));
        assert!(ok_txt.contains(r#""service":"oasis-core""#));
    }

    #[test]
    fn graph_session_capabilities_and_ordered_batch_match_stateless_scan() {
        let info = ok(json!({"cmd": "graph_session_capabilities"}));
        assert_eq!(info["abi_version"], 1);
        assert_eq!(info["capabilities"], json!(GRAPH_SESSION_CAPABILITIES));
        assert_eq!(info["max_pools"], MAX_GRAPH_SESSION_POOLS);
        parse_graph_hash(&format!("0x{}", info["build_id"].as_str().unwrap())).unwrap();
        rejected(
            json!({"cmd": "graph_session_capabilities", "extra": true}),
            "unknown field",
        );

        let block = test_block(2, 102, 101);
        let pools = vec![test_pool("p1", 2, "1900"), test_pool("p2", 2, "1000")];
        let status = ok(json!({"cmd": "graph_session_open", "block": block, "pools": pools}));
        assert_eq!(status["block"], block);
        assert_eq!(status["pool_count"], 2);
        assert_eq!(status["valid"], true);
        let id = &status["session_id"];
        rejected(
            json!({"cmd": "graph_session_scan", "session_id": id, "block": block,
                "anchors": [test_anchor("a")], "audit_ring_path": "ignored"}),
            "unknown field",
        );
        let tokens = ["B", "missing", "a"];
        let batch = ok(
            json!({"cmd": "graph_session_scan", "session_id": id, "block": block,
            "anchors": tokens.map(test_anchor)}),
        );
        assert_eq!(batch["base_tokens"], json!(["b", "missing", "a"]));
        assert_eq!(batch["block"], block);
        assert_eq!(batch["reports"].as_array().unwrap().len(), 3);
        for (index, anchor) in tokens.iter().enumerate() {
            let mut stateless = test_anchor(anchor);
            let fields = stateless.as_object_mut().unwrap();
            fields.remove("base_token");
            fields.insert("cmd".into(), json!("scan_cycles"));
            fields.insert("pools".into(), json!(pools));
            fields.insert("base_tokens".into(), json!([anchor]));
            assert_eq!(
                without_time(batch["reports"][index].clone()),
                without_time(ok(stateless))
            );
        }
        assert_eq!(batch["reports"][1]["candidates"], json!([]));
        assert_ne!(batch["reports"][2]["candidates"], json!([]));
        assert_eq!(
            ok(json!({"cmd": "graph_session_close", "session_id": id}))["closed"],
            true
        );
        rejected(
            json!({"cmd": "graph_session_status", "session_id": id}),
            "unknown graph session",
        );
    }

    #[test]
    fn graph_session_bad_delta_keeps_graph_and_invalidates_until_replaced() {
        let block = test_block(2, 202, 201);
        let child = test_block(3, 203, 202);
        let original = test_pool("p1", 2, "1800");
        let opened = ok(json!({"cmd": "graph_session_open", "block": block,
            "pools": [original, test_pool("p2", 2, "1000")]}));
        let id = opened["session_id"].as_u64().unwrap();
        let mut bad_delta = test_pool("p2", 3, "1900");
        bad_delta["reserve1"] = Value::Null;
        rejected(
            json!({"cmd": "graph_session_advance", "session_id": id, "block": child,
                "pools": [test_pool("p1", 3, "1200"), bad_delta]}),
            "require reserve0 and reserve1",
        );
        let status = ok(json!({"cmd": "graph_session_status", "session_id": id}));
        assert_eq!(status["valid"], false);
        assert_eq!(status["block"], block);
        with_graph_session(id, |session| {
            let original: PoolState = serde_json::from_value(original).unwrap();
            assert_eq!(session.graph.get_pool(8453, "p1"), Some(&original));
            Ok(())
        })
        .unwrap();
        rejected(
            json!({"cmd": "graph_session_scan", "session_id": id, "block": block,
            "anchors": [test_anchor("a")]}),
            "graph session invalid",
        );
        let fork = test_block(15, 215, 214);
        let replacement = ok(
            json!({"cmd": "graph_session_replace", "session_id": id, "block": fork,
            "pools": [test_pool("replacement", 15, "1800")]}),
        );
        assert_eq!(replacement["valid"], true);
        assert_eq!(replacement["session_id"], id);
        assert_eq!(replacement["pool_count"], 1);
        let direct = test_block(16, 216, 215);
        let status = ok(
            json!({"cmd": "graph_session_advance", "session_id": id, "block": direct,
            "pools": []}),
        );
        assert_eq!(status["block"], direct);
        assert_eq!(status["valid"], true);
        rejected(
            json!({"cmd": "graph_session_advance", "session_id": id, "block": test_block(17, 217, 216),
            "pools": [test_pool("unknown", 17, "1800")]}),
            "unknown pool",
        );
        assert_eq!(
            ok(json!({"cmd": "graph_session_status", "session_id": id}))["valid"],
            false
        );
        ok(json!({"cmd": "graph_session_close", "session_id": id}));
    }

    #[test]
    fn session_pins_full_expected_block_and_rejects_malformed_identity() {
        let block = test_block(2, 302, 301);
        rejected(
            json!({"cmd": "graph_session_open", "block": test_block(2, 302, 302), "pools": []}),
            "invalid graph block hash",
        );
        rejected(
            json!({"cmd": "graph_session_open", "block": block, "pools": [test_pool("p1", 1, "1000")]}),
            "observation does not match",
        );
        rejected(
            json!({"cmd": "graph_session_open", "block": block,
            "pools": [test_pool("p1", 2, "1000"), test_pool("P1", 2, "1000")]}),
            "duplicate graph pool identity",
        );
        let opened = ok(json!({"cmd": "graph_session_open", "block": block, "pools": []}));
        let id = &opened["session_id"];
        rejected(
            json!({"cmd": "graph_session_scan", "session_id": id,
            "block": test_block(2, 302, 399), "anchors": [test_anchor("a")]}),
            "expectation does not match",
        );
        assert_eq!(
            ok(json!({"cmd": "graph_session_status", "session_id": id}))["valid"],
            false
        );
        ok(json!({"cmd": "graph_session_replace", "session_id": id, "block": block, "pools": []}));
        rejected(
            json!({"cmd": "graph_session_advance", "session_id": id, "block": test_block(4, 304, 302),
            "pools": []}),
            "not the current direct successor",
        );
        assert_eq!(
            ok(json!({"cmd": "graph_session_status", "session_id": id}))["valid"],
            false
        );
        ok(json!({"cmd": "graph_session_close", "session_id": id}));
    }

    #[test]
    fn ffi_batch_simulation_and_combo_optimize_roundtrip_and_deny_unknown() {
        let info = ok(json!({"cmd": "graph_session_capabilities"}));
        assert_eq!(info["abi_version"], 1);
        let caps = info["capabilities"].as_array().unwrap();
        assert!(caps.contains(&json!("stateful_batch_simulation")));
        assert!(caps.contains(&json!("combo_route_optimization")));

        let block = test_block(2, 402, 401);
        let pools = vec![test_pool("p1", 2, "2200"), test_pool("p2", 2, "1000")];
        let routes = json!([
            {
                "route_id": "r1",
                "anchor_token": "a",
                "steps": [
                    {"chain_id": 8453, "pool_id": "p1", "token_in": "a"},
                    {"chain_id": 8453, "pool_id": "p2", "token_in": "b"}
                ],
                "amount_in": "100",
                "gas_cost_in_anchor": "5",
                "failure_cost_in_anchor": "2",
                "min_net_in_anchor": "0",
                "warm_pool_discount_in_anchor": "1",
                "base_tx_amortization_in_anchor": "1"
            },
            {
                "route_id": "r2",
                "anchor_token": "a",
                "steps": [
                    {"chain_id": 8453, "pool_id": "p1", "token_in": "a"},
                    {"chain_id": 8453, "pool_id": "p2", "token_in": "b"}
                ],
                "amount_in": "40",
                "gas_cost_in_anchor": "5",
                "failure_cost_in_anchor": "2",
                "min_net_in_anchor": "0",
                "warm_pool_discount_in_anchor": "2",
                "base_tx_amortization_in_anchor": "1"
            }
        ]);
        let options = json!({
            "max_bundle_size": 2,
            "beam_width": 8,
            "max_evals": 100,
            "allow_conditional_negative_standalone": true,
            "min_marginal_net": "0"
        });

        // Unknown field rejection on stateless commands and nested structs
        rejected(
            json!({"cmd": "simulate_route_batch", "pools": pools, "routes": routes, "extra": 1}),
            "unknown field",
        );
        let mut bad_routes = routes.clone();
        bad_routes[0]["extra_route_field"] = json!(true);
        rejected(
            json!({"cmd": "simulate_route_batch", "pools": pools, "routes": bad_routes}),
            "unknown field",
        );
        let mut bad_step_routes = routes.clone();
        bad_step_routes[0]["steps"][0]["extra_step_field"] = json!(true);
        rejected(
            json!({"cmd": "simulate_route_batch", "pools": pools, "routes": bad_step_routes}),
            "unknown field",
        );
        let mut bad_opts = options.clone();
        bad_opts["unknown_opt"] = json!(true);
        rejected(
            json!({"cmd": "optimize_combo_routes", "pools": pools, "candidates": routes, "options": bad_opts}),
            "unknown field",
        );

        let stateless_batch = ok(json!({
            "cmd": "simulate_route_batch",
            "pools": pools,
            "routes": routes,
        }));
        assert_eq!(stateless_batch["ordered_executed_count"], 2);
        assert_eq!(stateless_batch["warm_pools_reused_total"], 2);

        let stateless_combo = ok(json!({
            "cmd": "optimize_combo_routes",
            "pools": pools,
            "candidates": routes,
            "options": options,
        }));
        assert_eq!(stateless_combo["conflict_component_count"], 1);
        assert!(
            !stateless_combo["selected_route_ids"]
                .as_array()
                .unwrap()
                .is_empty()
        );

        // Session round-trips match stateless
        let opened = ok(json!({"cmd": "graph_session_open", "block": block, "pools": pools}));
        let id = opened["session_id"].as_u64().unwrap();
        let sess_batch = ok(json!({
            "cmd": "graph_session_simulate_batch",
            "session_id": id,
            "block": block,
            "routes": routes,
        }));
        assert_eq!(sess_batch["block"], block);
        assert_eq!(
            without_time(sess_batch["report"].clone()),
            without_time(stateless_batch)
        );
        let sess_combo = ok(json!({
            "cmd": "graph_session_optimize_combo",
            "session_id": id,
            "block": block,
            "candidates": routes,
            "options": options,
        }));
        assert_eq!(sess_combo["block"], block);
        let mut s_rep = without_time(sess_combo["report"].clone());
        let mut st_rep = without_time(stateless_combo);
        s_rep["ordered_report"] = without_time(s_rep["ordered_report"].clone());
        st_rep["ordered_report"] = without_time(st_rep["ordered_report"].clone());
        assert_eq!(s_rep, st_rep);

        // Mismatched block invalidates session
        rejected(
            json!({
                "cmd": "graph_session_simulate_batch",
                "session_id": id,
                "block": test_block(2, 402, 499),
                "routes": routes,
            }),
            "expectation does not match",
        );
        assert_eq!(
            ok(json!({"cmd": "graph_session_status", "session_id": id}))["valid"],
            false
        );
        ok(json!({"cmd": "graph_session_close", "session_id": id}));
    }

    #[test]
    fn ffi_evaluate_reth_burn_json_roundtrip_and_fail_closed() {
        let null_ptr = unsafe { oasis_evaluate_reth_burn_json(std::ptr::null()) };
        let null_resp: Value = serde_json::from_str(&read_and_free(null_ptr)).unwrap();
        assert_eq!(null_resp["ok"], false);

        let empty = CString::new("").unwrap();
        let empty_ptr = unsafe { oasis_evaluate_reth_burn_json(empty.as_ptr()) };
        let empty_resp: Value = serde_json::from_str(&read_and_free(empty_ptr)).unwrap();
        assert_eq!(empty_resp["ok"], false);

        let float_req = CString::new(
            r#"{"opportunity":{"chain_id":1,"block_number":21500000,"base_fee_wei":1.5,"minipool_count":0,"reth_burn_amount_wei":"52680000000000000","protocol_exchange_rate_wad":"1130000000000000000","secondary_dex_rate_wad":"1127740000000000000","eth_price_usd_micros":"3200000000"},"state":{"reth_balance_wei":"1000000000000000001","eth_balance_wei":"2000000000000000000"},"policy":{"max_inventory_eth_wei":"5000000000000000000"}}"#,
        )
        .unwrap();
        let float_ptr = unsafe { oasis_evaluate_reth_burn_json(float_req.as_ptr()) };
        let float_resp: Value = serde_json::from_str(&read_and_free(float_ptr)).unwrap();
        assert_eq!(float_resp["ok"], false);

        let valid_req = CString::new(
            serde_json::to_string(&json!({
                "opportunity": {
                    "chain_id": 1,
                    "block_number": 21_500_000,
                    "base_fee_wei": "300000000",
                    "minipool_count": 0,
                    "reth_burn_amount_wei": "52680000000000000",
                    "protocol_exchange_rate_wad": "1130000000000000000",
                    "secondary_dex_rate_wad": "1127740000000000000",
                    "eth_price_usd_micros": "3200000000"
                },
                "state": {
                    "reth_balance_wei": "1000000000000000001",
                    "eth_balance_wei": "2000000000000000000"
                },
                "policy": {
                    "max_inventory_eth_wei": "5000000000000000000"
                }
            }))
            .unwrap(),
        )
        .unwrap();
        let valid_ptr = unsafe { oasis_evaluate_reth_burn_json(valid_req.as_ptr()) };
        let valid_resp: Value = serde_json::from_str(&read_and_free(valid_ptr)).unwrap();
        assert_eq!(valid_resp["ok"], true, "{valid_resp}");
        assert_eq!(valid_resp["result"]["mode"], "light_inventory");
        assert_eq!(valid_resp["result"]["execution_eligible"], false);
        assert_eq!(valid_resp["result"]["release_permitted"], false);
    }

    #[test]
    fn ffi_evaluate_cl_depth_json_roundtrip_and_fail_closed() {
        let null_ptr = unsafe { oasis_evaluate_cl_depth_json(std::ptr::null()) };
        let null_resp: Value = serde_json::from_str(&read_and_free(null_ptr)).unwrap();
        assert_eq!(null_resp["ok"], false);

        let empty = CString::new("").unwrap();
        let empty_ptr = unsafe { oasis_evaluate_cl_depth_json(empty.as_ptr()) };
        let empty_resp: Value = serde_json::from_str(&read_and_free(empty_ptr)).unwrap();
        assert_eq!(empty_resp["ok"], false);

        let float_req = CString::new(
            r#"{"exchange_rate_wad":1.5,"pools":[],"probe_sizes_reth_wei":["10000000000000000"]}"#,
        )
        .unwrap();
        let float_ptr = unsafe { oasis_evaluate_cl_depth_json(float_req.as_ptr()) };
        let float_resp: Value = serde_json::from_str(&read_and_free(float_ptr)).unwrap();
        assert_eq!(float_resp["ok"], false);

        let unknown_req = CString::new(
            r#"{"exchange_rate_wad":"1178355175113986108","pools":[],"probe_sizes_reth_wei":["10000000000000000"],"rogue":1}"#,
        )
        .unwrap();
        let unknown_ptr = unsafe { oasis_evaluate_cl_depth_json(unknown_req.as_ptr()) };
        let unknown_resp: Value = serde_json::from_str(&read_and_free(unknown_ptr)).unwrap();
        assert_eq!(unknown_resp["ok"], false);
        assert!(
            unknown_resp["error"]
                .as_str()
                .unwrap()
                .contains("unknown field")
        );

        let valid_req = CString::new(
            serde_json::to_string(&json!({
                "exchange_rate_wad": "1178355175113986108",
                "pools": [
                    {
                        "venue": "univ4_eth_reth_c1acf514",
                        "usable": true,
                        "orientation": "eth_reth",
                        "tick": -1321,
                        "tick_spacing": 205,
                        "liquidity": "3644117579514972831030",
                        "sqrt_price_x96": "74167827843546299488755410891",
                        "fee_pips": 20500
                    },
                    {
                        "venue": "ekubo_eth_reth_964a1828",
                        "usable": true,
                        "orientation": "eth_reth",
                        "tick": -153471,
                        "tick_spacing": 1000,
                        "liquidity": "3366815367523331029232",
                        "fixed_sqrt_ratio_x128": "315147490929457355681905441370911277056",
                        "fee_u64": "9223372036854775"
                    }
                ],
                "probe_sizes_reth_wei": ["100000000000000000", "1000000000000000000"]
            }))
            .unwrap(),
        )
        .unwrap();
        let valid_ptr = unsafe { oasis_evaluate_cl_depth_json(valid_req.as_ptr()) };
        let valid_resp: Value = serde_json::from_str(&read_and_free(valid_ptr)).unwrap();
        assert_eq!(valid_resp["ok"], true, "{valid_resp}");
        assert_eq!(valid_resp["result"]["execution_eligible"], false);
        assert_eq!(valid_resp["result"]["release_permitted"], false);
        let ladder = valid_resp["result"]["ladder"].as_array().unwrap();
        assert_eq!(ladder.len(), 2);
        assert_eq!(ladder[0]["selected_venue"], "univ4_eth_reth_c1acf514");
        assert_eq!(ladder[0]["executable_venues_count"], 2);
        assert_eq!(ladder[1]["executable_venues_count"], 1);
    }

    #[test]
    fn ffi_optimize_cl_split_json_roundtrip_and_fail_closed() {
        let null_ptr = unsafe { oasis_optimize_cl_split_json(std::ptr::null()) };
        let null_resp: Value = serde_json::from_str(&read_and_free(null_ptr)).unwrap();
        assert_eq!(null_resp["ok"], false);

        let empty = CString::new("").unwrap();
        let empty_ptr = unsafe { oasis_optimize_cl_split_json(empty.as_ptr()) };
        let empty_resp: Value = serde_json::from_str(&read_and_free(empty_ptr)).unwrap();
        assert_eq!(empty_resp["ok"], false);

        let float_req = CString::new(
            r#"{"exchange_rate_wad":1.5,"base_fee_wei":"1","pools":[],"probe_sizes_reth_wei":["1"]}"#,
        )
        .unwrap();
        let float_ptr = unsafe { oasis_optimize_cl_split_json(float_req.as_ptr()) };
        let float_resp: Value = serde_json::from_str(&read_and_free(float_ptr)).unwrap();
        assert_eq!(float_resp["ok"], false);

        let unknown_req = CString::new(
            r#"{"exchange_rate_wad":"1178355175113986108","base_fee_wei":"77582936","pools":[],"rogue":true}"#,
        )
        .unwrap();
        let unknown_ptr = unsafe { oasis_optimize_cl_split_json(unknown_req.as_ptr()) };
        let unknown_resp: Value = serde_json::from_str(&read_and_free(unknown_ptr)).unwrap();
        assert_eq!(unknown_resp["ok"], false);
        assert!(
            unknown_resp["error"]
                .as_str()
                .unwrap()
                .contains("unknown field")
        );

        let valid_req = CString::new(
            serde_json::to_string(&json!({
                "exchange_rate_wad": "1178355175113986108",
                "base_fee_wei": "77582936",
                "pools": [
                    {
                        "venue": "univ3_100",
                        "usable": true,
                        "orientation": "reth_weth",
                        "tick": 1556,
                        "tick_spacing": 1,
                        "liquidity": "32424063113306559001106",
                        "sqrt_price_x96": "85637899232427994812340728318",
                        "fee_pips": 100
                    },
                    {
                        "venue": "univ3_500",
                        "usable": true,
                        "orientation": "reth_weth",
                        "tick": 1531,
                        "tick_spacing": 10,
                        "liquidity": "37547080933288728225",
                        "sqrt_price_x96": "85531887928628282335259110219",
                        "fee_pips": 500
                    },
                    {
                        "venue": "univ4_eth_reth_c1acf514",
                        "usable": true,
                        "orientation": "eth_reth",
                        "tick": -1323,
                        "tick_spacing": 205,
                        "liquidity": "3644117579514972831030",
                        "sqrt_price_x96": "74158673277967533755567048507",
                        "fee_pips": 20500
                    },
                    {
                        "venue": "univ4_eth_reth_e8cd99d0",
                        "usable": true,
                        "orientation": "eth_reth",
                        "tick": -1533,
                        "tick_spacing": 10,
                        "liquidity": "31192864407995508831",
                        "sqrt_price_x96": "73384767977960210892943286471",
                        "fee_pips": 500
                    },
                    {
                        "venue": "ekubo_eth_reth_964a1828",
                        "usable": true,
                        "orientation": "eth_reth",
                        "tick": -153467,
                        "tick_spacing": 1000,
                        "liquidity": "3312280389726018400965",
                        "fixed_sqrt_ratio_x128": "315147980928863361557753503771493662720",
                        "fee_u64": "9223372036854775"
                    }
                ]
            }))
            .unwrap(),
        )
        .unwrap();
        let valid_ptr = unsafe { oasis_optimize_cl_split_json(valid_req.as_ptr()) };
        let valid_resp: Value = serde_json::from_str(&read_and_free(valid_ptr)).unwrap();
        assert_eq!(valid_resp["ok"], true, "{valid_resp}");
        assert_eq!(valid_resp["result"]["execution_eligible"], false);
        assert_eq!(valid_resp["result"]["release_permitted"], false);
        let ladder = valid_resp["result"]["ladder"].as_array().unwrap();
        assert_eq!(ladder.len(), 5);
        assert_eq!(ladder[2]["is_split"], true);
        assert_eq!(ladder[2]["savings_vs_best_single_wei"], "9123289213506");
        assert_eq!(ladder[3]["is_split"], true);
        assert_eq!(ladder[3]["savings_vs_best_single_wei"], "1373810844820164");
        assert_eq!(ladder[4]["feasible"], true);
        assert_eq!(ladder[4]["is_split"], true);
        assert_eq!(ladder[4]["best_single_venue"], Value::Null);

        // Express the legacy schedule as explicit route totals, setting the
        // fallback to zero so silently ignoring route_gas cannot pass.
        let mut explicit: Value = serde_json::from_slice(valid_req.as_bytes()).unwrap();
        explicit["incremental_leg_gas"] = json!(0);
        explicit["route_gas"] = json!({
            "single": 0, "ekubo_single": "0", "dual": 55_000, "tri": "110000"
        });
        let explicit = CString::new(explicit.to_string()).unwrap();
        for entry in [
            oasis_optimize_cl_split_json,
            oasis_optimize_cl_split_ladder_json,
        ] {
            let ptr = unsafe { entry(explicit.as_ptr()) };
            let response: Value = serde_json::from_str(&read_and_free(ptr)).unwrap();
            assert_eq!(response, valid_resp);
        }
    }

    #[test]
    fn ffi_scan_tick_bitmaps_and_optimize_cl_split_ladder_roundtrip_and_fail_closed() {
        // 1. oasis_scan_tick_bitmaps_json null / empty / float / unknown field fail-closed.
        let null_ptr = unsafe { oasis_scan_tick_bitmaps_json(std::ptr::null()) };
        let null_resp: Value = serde_json::from_str(&read_and_free(null_ptr)).unwrap();
        assert_eq!(null_resp["ok"], false);

        let empty = CString::new("").unwrap();
        let empty_ptr = unsafe { oasis_scan_tick_bitmaps_json(empty.as_ptr()) };
        let empty_resp: Value = serde_json::from_str(&read_and_free(empty_ptr)).unwrap();
        assert_eq!(empty_resp["ok"], false);

        let float_bm = CString::new(r#"{"venues":[],"max_ticks_per_venue":1.5}"#).unwrap();
        let float_ptr = unsafe { oasis_scan_tick_bitmaps_json(float_bm.as_ptr()) };
        let float_resp: Value = serde_json::from_str(&read_and_free(float_ptr)).unwrap();
        assert_eq!(float_resp["ok"], false);

        let unknown_bm = CString::new(r#"{"venues":[],"rogue":1}"#).unwrap();
        let unknown_ptr = unsafe { oasis_scan_tick_bitmaps_json(unknown_bm.as_ptr()) };
        let unknown_resp: Value = serde_json::from_str(&read_and_free(unknown_ptr)).unwrap();
        assert_eq!(unknown_resp["ok"], false);
        assert!(
            unknown_resp["error"]
                .as_str()
                .unwrap()
                .contains("unknown field")
        );

        let bm_req = CString::new(
            serde_json::to_string(&json!({
                "max_ticks_per_venue": 8,
                "venues": [
                    {
                        "venue": "univ4_eth_reth_c1acf514",
                        "orientation": "eth_reth",
                        "tick": -1369,
                        "tick_spacing": 205,
                        "words": [
                            {
                                "word_pos": -1,
                                "word": "0x0200000000000000000000000000000000000000000000000000000000000000"
                            },
                            {
                                "word_pos": -2,
                                "word": "0"
                            }
                        ],
                        "initial_liquidity": "3644117579514972831030",
                        "tick_liquidity_deltas": [
                            {"tick": -1435, "liquidity_net": "3644117579514972831030"}
                        ]
                    }
                ]
            }))
            .unwrap(),
        )
        .unwrap();
        let bm_ptr = unsafe { oasis_scan_tick_bitmaps_json(bm_req.as_ptr()) };
        let bm_resp: Value = serde_json::from_str(&read_and_free(bm_ptr)).unwrap();
        assert_eq!(bm_resp["ok"], true, "{bm_resp}");
        assert_eq!(bm_resp["result"]["execution_eligible"], false);
        assert_eq!(bm_resp["result"]["release_permitted"], false);
        let r0 = &bm_resp["result"]["results"][0];
        assert_eq!(r0["initialized_ticks"], json!([-1435]));
        assert_eq!(r0["total_initialized_ticks_in_window"], 1);
        assert_eq!(r0["liquidity_cliff_tick"], -1435);
        assert_eq!(r0["liquidity_path"], json!(["0"]));

        // 2. oasis_optimize_cl_split_ladder_json null / >32 sizes / valid block 26,701,700 w/ protocol_fee.
        let null_lad = unsafe { oasis_optimize_cl_split_ladder_json(std::ptr::null()) };
        let null_lad_resp: Value = serde_json::from_str(&read_and_free(null_lad)).unwrap();
        assert_eq!(null_lad_resp["ok"], false);

        let too_many = CString::new(
            serde_json::to_string(&json!({
                "exchange_rate_wad": "1178421092960049621",
                "base_fee_wei": "180903106",
                "pools": [],
                "probe_sizes_reth_wei": vec!["1000"; 33]
            }))
            .unwrap(),
        )
        .unwrap();
        let too_many_ptr = unsafe { oasis_optimize_cl_split_ladder_json(too_many.as_ptr()) };
        let too_many_resp: Value = serde_json::from_str(&read_and_free(too_many_ptr)).unwrap();
        assert_eq!(too_many_resp["ok"], false);

        let c1_req = CString::new(
            serde_json::to_string(&json!({
                "exchange_rate_wad": "1178421092960049621",
                "base_fee_wei": "180903106",
                "pools": [
                    {
                        "venue": "univ4_eth_reth_c1acf514",
                        "usable": true,
                        "orientation": "eth_reth",
                        "protocol": "univ4",
                        "tick": -1369,
                        "tick_spacing": 205,
                        "liquidity": "3644117579514972831030",
                        "sqrt_price_x96": "73988455748230334615423663893",
                        "fee_pips": 20500,
                        "protocol_fee": 4097000
                    }
                ],
                "probe_sizes_reth_wei": ["5084749900694520684"]
            }))
            .unwrap(),
        )
        .unwrap();
        let lad_ptr = unsafe { oasis_optimize_cl_split_ladder_json(c1_req.as_ptr()) };
        let lad_resp: Value = serde_json::from_str(&read_and_free(lad_ptr)).unwrap();
        assert_eq!(lad_resp["ok"], true, "{lad_resp}");
        assert_eq!(lad_resp["result"]["execution_eligible"], false);
        assert_eq!(lad_resp["result"]["release_permitted"], false);
        assert_eq!(
            lad_resp["result"]["ladder"][0]["total_eth_in_wei"],
            "5967336322398841549"
        );
    }

    #[test]
    fn ffi_evaluate_reth_block_json_roundtrip_and_fail_closed() {
        // 1. Null, empty, malformed JSON, float, unknown field, and base_fee mismatch fail closed.
        let null_ptr = unsafe { oasis_evaluate_reth_block_json(std::ptr::null()) };
        let null_resp: Value = serde_json::from_str(&read_and_free(null_ptr)).unwrap();
        assert_eq!(null_resp["ok"], false);

        let empty = CString::new("").unwrap();
        let empty_ptr = unsafe { oasis_evaluate_reth_block_json(empty.as_ptr()) };
        let empty_resp: Value = serde_json::from_str(&read_and_free(empty_ptr)).unwrap();
        assert_eq!(empty_resp["ok"], false);

        let float_req = CString::new(
            r#"{"block_number":26701700,"base_fee_wei":1.5,"protocol_rate_wad":"1178421092960049621","ladder":{"exchange_rate_wad":"1178421092960049621","base_fee_wei":"180903106","pools":[]}}"#,
        )
        .unwrap();
        let float_ptr = unsafe { oasis_evaluate_reth_block_json(float_req.as_ptr()) };
        let float_resp: Value = serde_json::from_str(&read_and_free(float_ptr)).unwrap();
        assert_eq!(float_resp["ok"], false);

        let unknown_req = CString::new(
            r#"{"block_number":26701700,"base_fee_wei":"180903106","protocol_rate_wad":"1178421092960049621","rogue":1,"ladder":{"exchange_rate_wad":"1178421092960049621","base_fee_wei":"180903106","pools":[]}}"#,
        )
        .unwrap();
        let unknown_ptr = unsafe { oasis_evaluate_reth_block_json(unknown_req.as_ptr()) };
        let unknown_resp: Value = serde_json::from_str(&read_and_free(unknown_ptr)).unwrap();
        assert_eq!(unknown_resp["ok"], false);
        assert!(
            unknown_resp["error"]
                .as_str()
                .unwrap()
                .contains("unknown field")
        );

        let mismatch_req = CString::new(
            serde_json::to_string(&json!({
                "block_number": 26_701_700,
                "base_fee_wei": "180903106",
                "protocol_rate_wad": "1178421092960049621",
                "ladder": {
                    "exchange_rate_wad": "1178421092960049621",
                    "base_fee_wei": "180903107",
                    "pools": [],
                    "probe_sizes_reth_wei": ["100000000000000000"]
                }
            }))
            .unwrap(),
        )
        .unwrap();
        let mismatch_ptr = unsafe { oasis_evaluate_reth_block_json(mismatch_req.as_ptr()) };
        let mismatch_resp: Value = serde_json::from_str(&read_and_free(mismatch_ptr)).unwrap();
        assert_eq!(mismatch_resp["ok"], false);
        assert!(
            mismatch_resp["error"]
                .as_str()
                .unwrap()
                .contains("base_fee_wei")
        );

        // 2. Full unified round-trip: bitmap scan + ladder (with protocol_fee & route_gas) + EV!
        let valid_req = CString::new(
            serde_json::to_string(&json!({
                "block_number": 26_701_700,
                "base_fee_wei": "180903106",
                "protocol_rate_wad": "1178421092960049621",
                "bitmap_scan": {
                    "max_ticks_per_venue": 8,
                    "venues": [
                        {
                            "venue": "univ4_eth_reth_c1acf514",
                            "orientation": "eth_reth",
                            "tick": -1369,
                            "tick_spacing": 205,
                            "words": [
                                {
                                    "word_pos": -1,
                                    "word": "0x0200000000000000000000000000000000000000000000000000000000000000"
                                }
                            ]
                        }
                    ]
                },
                "ladder": {
                    "exchange_rate_wad": "1178421092960049621",
                    "base_fee_wei": "180903106",
                    "pools": [
                        {
                            "venue": "univ4_eth_reth_c1acf514",
                            "usable": true,
                            "orientation": "eth_reth",
                            "protocol": "univ4",
                            "tick": -1369,
                            "tick_spacing": 205,
                            "liquidity": "3644117579514972831030",
                            "sqrt_price_x96": "73988455748230334615423663893",
                            "fee_pips": 20500,
                            "protocol_fee": 4097000
                        }
                    ],
                    "probe_sizes_reth_wei": ["100000000000000000", "5084749900694520684"],
                    "route_gas": {
                        "single": 215320,
                        "ekubo_single": 326836,
                        "dual": 263820,
                        "tri": 406678
                    }
                },
                "ev_config": {
                    "inventory_state": {
                        "reth_balance_wei": "1077000000000000001",
                        "eth_balance_wei": "652000000000000000"
                    },
                    "risk_policy": {
                        "max_inventory_eth_wei": "5000000000000000000",
                        "max_basis_stress_bps": 200
                    },
                    "gas_profile": {
                        "atomic_gas": 215320,
                        "inventory_gas": 201968,
                        "replenish_swap_gas": 130000,
                        "dust_sentinel_saved_gas": 17100
                    },
                    "win_override": {
                        "inventory_win_ppm": 800000,
                        "inventory_lower_ppm": 600000,
                        "inventory_upper_ppm": 950000,
                        "inventory_win_level": "cell",
                        "atomic_win_ppm": 500000,
                        "atomic_lower_ppm": 300000,
                        "atomic_upper_ppm": 700000,
                        "atomic_win_level": "cell",
                        "use_lower_bound": true
                    }
                }
            }))
            .unwrap(),
        )
        .unwrap();
        let valid_ptr = unsafe { oasis_evaluate_reth_block_json(valid_req.as_ptr()) };
        let valid_resp: Value = serde_json::from_str(&read_and_free(valid_ptr)).unwrap();
        assert_eq!(valid_resp["ok"], true, "{valid_resp}");
        let res = &valid_resp["result"];
        assert_eq!(res["schema"], "oasis.rust-reth-block-eval.v1");
        assert_eq!(res["block_number"], 26_701_700);
        assert_eq!(res["base_fee_wei"], "180903106");
        assert_eq!(res["protocol_rate_wad"], "1178421092960049621");
        assert_eq!(res["execution_eligible"], false);
        assert_eq!(res["release_permitted"], false);
        assert_eq!(
            res["bitmap_scan"]["results"][0]["initialized_ticks"],
            json!([-1435])
        );
        assert_eq!(
            res["ladder"]["ladder"][1]["total_eth_in_wei"],
            "5967336322398841549"
        );
        let size_decisions = res["size_decisions"].as_array().unwrap();
        assert_eq!(size_decisions.len(), 2);
        assert_eq!(size_decisions[0]["atomic_gas"], 215320);
        assert_eq!(size_decisions[1]["atomic_gas"], 215320);
        assert!(res["best_size_reth_wei"].is_string());
        assert_ne!(res["best_mode"], "skip");
        assert!(
            res["best_ev_wei"]
                .as_str()
                .unwrap()
                .parse::<i128>()
                .unwrap()
                > 0
        );
    }

    #[test]
    fn ffi_evaluate_wsteth_two_hop_json_roundtrip_and_fail_closed() {
        let null_ptr = unsafe { oasis_evaluate_wsteth_two_hop_json(std::ptr::null()) };
        let null_resp: Value = serde_json::from_str(&read_and_free(null_ptr)).unwrap();
        assert_eq!(null_resp["ok"], false);

        let empty = CString::new("").unwrap();
        let empty_ptr = unsafe { oasis_evaluate_wsteth_two_hop_json(empty.as_ptr()) };
        let empty_resp: Value = serde_json::from_str(&read_and_free(empty_ptr)).unwrap();
        assert_eq!(empty_resp["ok"], false);

        let float_req =
            CString::new(r#"{"ekubo_pool":{},"v4_pools":[],"reth_out_sizes_wei":[1.5]}"#).unwrap();
        let float_ptr = unsafe { oasis_evaluate_wsteth_two_hop_json(float_req.as_ptr()) };
        let float_resp: Value = serde_json::from_str(&read_and_free(float_ptr)).unwrap();
        assert_eq!(float_resp["ok"], false);

        let valid_req = CString::new(
            serde_json::to_string(&json!({
                "ekubo_pool": {
                    "pool_id": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_POOL_ID,
                    "venue": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_VENUE,
                    "protocol": "ekubo",
                    "address": crate::wsteth_two_hop::EKUBO_CORE,
                    "orientation": "eth_wsteth",
                    "token0": crate::wsteth_two_hop::ZERO_ADDRESS,
                    "token1": crate::wsteth_two_hop::WSTETH_TOKEN,
                    "pool_config": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_POOL_CONFIG,
                    "tick_spacing": 100,
                    "fee_u64": "922337203685478",
                    "sqrt_ratio_raw": "37507896968367369079062658470",
                    "fixed_sqrt_ratio_x128": "304098396362563123369168418422101377024",
                    "tick": -224849,
                    "liquidity": "1280718491661846044347444",
                    "usable": true,
                    "status": "ok"
                },
                "v4_pools": [
                    {
                        "pool_id": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                        "venue": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_PRIMARY_VENUE,
                        "protocol": "univ4",
                        "address": crate::wsteth_two_hop::UNIV4_POOL_MANAGER,
                        "orientation": "wsteth_reth",
                        "currency0": crate::wsteth_two_hop::WSTETH_TOKEN,
                        "currency1": crate::wsteth_two_hop::RETH_TOKEN,
                        "hooks": crate::wsteth_two_hop::ZERO_ADDRESS,
                        "lp_fee_pips": 100,
                        "protocol_fee": 102425,
                        "swap_fee_pips": 125,
                        "tick_spacing": 1,
                        "sqrt_price_x96": "82344928861601755522932526453",
                        "tick": 771,
                        "liquidity": "22736421999769337835184",
                        "usable": true,
                        "status": "ok"
                    },
                    {
                        "pool_id": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
                        "venue": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_SECONDARY_VENUE,
                        "protocol": "univ4",
                        "address": crate::wsteth_two_hop::UNIV4_POOL_MANAGER,
                        "orientation": "wsteth_reth",
                        "currency0": crate::wsteth_two_hop::WSTETH_TOKEN,
                        "currency1": crate::wsteth_two_hop::RETH_TOKEN,
                        "hooks": crate::wsteth_two_hop::ZERO_ADDRESS,
                        "lp_fee_pips": 2500,
                        "protocol_fee": 1638800,
                        "swap_fee_pips": 2899,
                        "tick_spacing": 25,
                        "sqrt_price_x96": "82381538302586703777898095756",
                        "tick": 780,
                        "liquidity": "6439470205406877788495",
                        "usable": true,
                        "status": "ok"
                    }
                ],
                "reth_out_sizes_wei": [
                    "100000000000000000",
                    "1000000000000000000"
                ],
                "exchange_rate_wad": "1178627113708307255",
                "gas_used": 271555,
                "base_fee_wei": "53413247"
            }))
            .unwrap(),
        )
        .unwrap();
        let valid_ptr = unsafe { oasis_evaluate_wsteth_two_hop_json(valid_req.as_ptr()) };
        let valid_resp: Value = serde_json::from_str(&read_and_free(valid_ptr)).unwrap();
        assert_eq!(valid_resp["ok"], true, "{valid_resp}");
        let res = &valid_resp["result"];
        assert_eq!(res["schema"], "oasis.rust-wsteth-two-hop-eval.v1");
        assert_eq!(res["counts_toward_direct_5bps_gate"], false);
        assert_eq!(res["execution_eligible"], false);
        assert_eq!(res["release_permitted"], false);
        assert_eq!(res["promotion_evaluated"], false);
        let rows = res["results"].as_array().unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0]["wsteth_intermediate_wei"], "92585201934505763");
        assert_eq!(rows[0]["eth_in_wei"], "115934837770908812");
        assert_eq!(
            rows[1]["selected_v4_pool_id"],
            crate::wsteth_two_hop::UNIV4_WSTETH_RETH_SECONDARY_POOL_ID
        );
        assert_eq!(rows[1]["eth_in_wei"], "1161710151682273311");
    }

    #[test]
    fn ffi_arbitrate_reth_burn_json_roundtrip_and_fail_closed() {
        let null_ptr = unsafe { oasis_arbitrate_reth_burn_json(std::ptr::null()) };
        let null_resp: Value = serde_json::from_str(&read_and_free(null_ptr)).unwrap();
        assert_eq!(null_resp["ok"], false);

        let empty = CString::new("").unwrap();
        let empty_ptr = unsafe { oasis_arbitrate_reth_burn_json(empty.as_ptr()) };
        let empty_resp: Value = serde_json::from_str(&read_and_free(empty_ptr)).unwrap();
        assert_eq!(empty_resp["ok"], false);

        let float_req = CString::new(
            r#"{"block_number":26734269,"block_hash":"0x034365810000000000000000000000000000000000000000000000000000646f","collateral_epoch_id":"e","reth_burn_wei":1.5,"exchange_rate_wad":"1178627113708307255","base_fee_wei":"1671000","candidates":[]}"#,
        )
        .unwrap();
        let float_ptr = unsafe { oasis_arbitrate_reth_burn_json(float_req.as_ptr()) };
        let float_resp: Value = serde_json::from_str(&read_and_free(float_ptr)).unwrap();
        assert_eq!(float_resp["ok"], false);

        let unknown_req = CString::new(
            r#"{"block_number":26734269,"block_hash":"0x034365810000000000000000000000000000000000000000000000000000646f","collateral_epoch_id":"e","reth_burn_wei":"100000000000000000","exchange_rate_wad":"1178627113708307255","base_fee_wei":"1671000","candidates":[],"rogue":1}"#,
        )
        .unwrap();
        let unknown_ptr = unsafe { oasis_arbitrate_reth_burn_json(unknown_req.as_ptr()) };
        let unknown_resp: Value = serde_json::from_str(&read_and_free(unknown_ptr)).unwrap();
        assert_eq!(unknown_resp["ok"], false);
        assert!(
            unknown_resp["error"]
                .as_str()
                .unwrap()
                .contains("unknown field")
        );

        let valid_req = CString::new(
            serde_json::to_string(&json!({
                "block_number": 26_734_269,
                "block_hash": "0x034365810000000000000000000000000000000000000000000000000000646f",
                "collateral_epoch_id": "epoch:26734269:ffi",
                "reth_burn_wei": "100000000000000000",
                "exchange_rate_wad": "1178627113708307255",
                "base_fee_wei": "1671000",
                "inventory_reth_wei": "100000000000000000",
                "candidates": [
                    {
                        "route_id": "direct_single:ekubo",
                        "route_family": "direct_single",
                        "path_tier": "fast",
                        "venue": "ekubo_eth_reth_964a1828",
                        "pool_ids": ["0x964a18288a782464b13c6e3b3f0e067008c3267f2e7f6556f36f7e0f693e696d"],
                        "reth_burn_wei": "100000000000000000",
                        "eth_in_wei": "115446365845826484",
                        "gas_used": 195113
                    },
                    {
                        "route_id": "wsteth_two_hop:0xf24af07c",
                        "route_family": "wsteth_two_hop",
                        "path_tier": "slow",
                        "venue": "wsteth_two_hop:0xf24af07c",
                        "pool_ids": [
                            "0xb89fdd4fd0d3c76a4fd33d668df345c590e66a33a38d33d1a5fce19b441f31a1",
                            "0xf24af07c4397096fc200645ae2f8b2676428fdea5e52bdef7772827b095b4f4d"
                        ],
                        "reth_burn_wei": "100000000000000000",
                        "eth_in_wei": "115446066278673448",
                        "gas_used": 272428
                    }
                ],
                "stress_base_fees_wei": ["1671000", "100000000"],
                "anti_self_bid_audit": {
                    "min_replacement_gain_wei": "1",
                    "run_bidirectional_audit": true
                }
            }))
            .unwrap(),
        )
        .unwrap();
        let valid_ptr = unsafe { oasis_arbitrate_reth_burn_json(valid_req.as_ptr()) };
        let valid_resp: Value = serde_json::from_str(&read_and_free(valid_ptr)).unwrap();
        assert_eq!(valid_resp["ok"], true, "{valid_resp}");
        let res = &valid_resp["result"];
        assert_eq!(res["schema"], "oasis.rust-reth-arbiter-eval.v1");
        assert_eq!(res["execution_eligible"], false);
        assert_eq!(res["release_permitted"], false);
        assert_eq!(res["promotion_evaluated"], false);
        assert_eq!(res["counts_toward_direct_5bps_gate"], false);
        assert_eq!(
            res["decision"]["selected_route_id"],
            "wsteth_two_hop:0xf24af07c"
        );
        assert_eq!(
            res["stress_decisions"][1]["selected_route_id"],
            "direct_single:ekubo"
        );
        assert_eq!(
            res["anti_self_bid_audit"]["bidirectional"]["all_locked_self_bids_blocked"],
            true
        );
    }

    #[test]
    fn ffi_calibrate_opportunity_lifecycle_json_roundtrip_and_fail_closed() {
        let null_ptr = unsafe { oasis_calibrate_opportunity_lifecycle_json(std::ptr::null()) };
        let null_resp: Value = serde_json::from_str(&read_and_free(null_ptr)).unwrap();
        assert_eq!(null_resp["ok"], false);

        let empty = CString::new("").unwrap();
        let empty_ptr = unsafe { oasis_calibrate_opportunity_lifecycle_json(empty.as_ptr()) };
        let empty_resp: Value = serde_json::from_str(&read_and_free(empty_ptr)).unwrap();
        assert_eq!(empty_resp["ok"], false);

        let float_req = CString::new(
            r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"ekubo","route_family":"direct_single","price_wad":1.5,"liquidity":0,"gross_spread_wei":10,"net_before_bribe_wei":5}]}"#,
        )
        .unwrap();
        let float_ptr = unsafe { oasis_calibrate_opportunity_lifecycle_json(float_req.as_ptr()) };
        let float_resp: Value = serde_json::from_str(&read_and_free(float_ptr)).unwrap();
        assert_eq!(float_resp["ok"], false);

        let unknown_req = CString::new(
            r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"ekubo","route_family":"direct_single","price_wad":1,"liquidity":0,"gross_spread_wei":10,"net_before_bribe_wei":5}],"rogue":1}"#,
        )
        .unwrap();
        let unknown_ptr =
            unsafe { oasis_calibrate_opportunity_lifecycle_json(unknown_req.as_ptr()) };
        let unknown_resp: Value = serde_json::from_str(&read_and_free(unknown_ptr)).unwrap();
        assert_eq!(unknown_resp["ok"], false);
        assert!(
            unknown_resp["error"]
                .as_str()
                .unwrap()
                .contains("unknown field")
        );

        let empty_obs = CString::new(r#"{"observations":[]}"#).unwrap();
        let empty_obs_ptr =
            unsafe { oasis_calibrate_opportunity_lifecycle_json(empty_obs.as_ptr()) };
        let empty_obs_resp: Value = serde_json::from_str(&read_and_free(empty_obs_ptr)).unwrap();
        assert_eq!(empty_obs_resp["ok"], false);

        let valid_req = CString::new(
            serde_json::to_string(&json!({
                "observations": [
                    {
                        "block_number": 100,
                        "pool_id": "0xAbCd",
                        "venue": "ekubo_eth_reth",
                        "route_family": "direct_single",
                        "price_wad": "1000000000000000000",
                        "liquidity": "50000000000000000000000",
                        "gross_spread_wei": 100,
                        "net_before_bribe_wei": 80,
                        "observed_at_ms": 1_798_500_000_000u64,
                        "burn_observed": true
                    },
                    {
                        "block_number": 101,
                        "pool_id": "0xabcd",
                        "venue": "ekubo_eth_reth",
                        "route_family": "direct_single",
                        "price_wad": "1000000000000000000",
                        "liquidity": "50000000000000000000000",
                        "gross_spread_wei": 100,
                        "net_before_bribe_wei": 80,
                        "observed_at_ms": 1_798_500_012_000u64,
                        "burn_observed": false
                    }
                ],
                "lags": [1, 2],
                "min_samples": 1
            }))
            .unwrap(),
        )
        .unwrap();
        let valid_ptr = unsafe { oasis_calibrate_opportunity_lifecycle_json(valid_req.as_ptr()) };
        let valid_resp: Value = serde_json::from_str(&read_and_free(valid_ptr)).unwrap();
        assert_eq!(valid_resp["ok"], true, "{valid_resp}");
        let res = &valid_resp["result"];
        assert_eq!(res["schema"], "oasis.opportunity-lifecycle-model.v1");
        assert_eq!(res["execution_eligible"], false);
        assert_eq!(res["release_permitted"], false);
        assert_eq!(res["promotion_evaluated"], false);
        assert_eq!(res["counts_toward_direct_5bps_gate"], false);
        assert_eq!(res["pool_count"], 1);
        assert_eq!(res["total_observations"], 2);
        assert_eq!(res["pools"]["0xabcd"]["scheduling_tier"], "deep_combo");
        assert_eq!(res["model_sha256"].as_str().unwrap().len(), 64);
    }

    #[test]
    fn ffi_evaluate_reth_joint_block_json_roundtrip_and_fail_closed() {
        let null_ptr = unsafe { oasis_evaluate_reth_joint_block_json(std::ptr::null()) };
        let null_resp: Value = serde_json::from_str(&read_and_free(null_ptr)).unwrap();
        assert_eq!(null_resp["ok"], false);

        let empty = CString::new("").unwrap();
        let empty_ptr = unsafe { oasis_evaluate_reth_joint_block_json(empty.as_ptr()) };
        let empty_resp: Value = serde_json::from_str(&read_and_free(empty_ptr)).unwrap();
        assert_eq!(empty_resp["ok"], false);

        let float_req = CString::new(
            r#"{"block_number":26734269,"block_hash":"0x000000000000000000000000000000000000000000000000000000000197e8ad","collateral_epoch_id":"e","probe_size_reth_wei":1.5,"exchange_rate_wad":"1178627113708307255","base_fee_wei":"1671000","direct_pools":[],"wsteth_two_hop":{}}"#,
        )
        .unwrap();
        let float_ptr = unsafe { oasis_evaluate_reth_joint_block_json(float_req.as_ptr()) };
        let float_resp: Value = serde_json::from_str(&read_and_free(float_ptr)).unwrap();
        assert_eq!(float_resp["ok"], false);

        let unknown_req = CString::new(
            r#"{"rogue":1,"block_number":26734269,"block_hash":"0x000000000000000000000000000000000000000000000000000000000197e8ad","collateral_epoch_id":"e","probe_size_reth_wei":"100000000000000000","exchange_rate_wad":"1178627113708307255","base_fee_wei":"1671000","direct_pools":[],"wsteth_two_hop":{}}"#,
        )
        .unwrap();
        let unknown_ptr = unsafe { oasis_evaluate_reth_joint_block_json(unknown_req.as_ptr()) };
        let unknown_resp: Value = serde_json::from_str(&read_and_free(unknown_ptr)).unwrap();
        assert_eq!(unknown_resp["ok"], false);
        assert!(
            unknown_resp["error"]
                .as_str()
                .unwrap()
                .contains("unknown field")
        );

        let valid_req = CString::new(
            serde_json::to_string(&json!({
                "block_number": 26_734_269,
                "block_hash": "0x000000000000000000000000000000000000000000000000000000000197e8ad",
                "collateral_epoch_id": "block:26734269:probe:100000000000000000",
                "probe_size_reth_wei": "100000000000000000",
                "exchange_rate_wad": "1178627113708307255",
                "base_fee_wei": "1671000",
                "inventory_reth_wei": "100000000000000000",
                "inventory_refill_cost_bps": 5,
                "min_net_profit_wei": "1",
                "max_bribe_share_bps": 9500,
                "stress_base_fees_wei": ["50000000", "2000000000"],
                "include_crossovers": true,
                "direct_pools": [
                    {
                        "venue": crate::cl_depth::EKUBO_ETH_RETH_VENUE,
                        "usable": true,
                        "orientation": "eth_reth",
                        "protocol": "ekubo",
                        "tick": -148_523,
                        "tick_spacing": 1000,
                        "liquidity": "3149251304998771085901",
                        "sqrt_ratio_raw": "38196471971014548047673516972",
                        "fee_u64": crate::cl_depth::EKUBO_ETH_RETH_FEE_U64.to_string(),
                        "pool_id": crate::reth_joint_block::EKUBO_ETH_RETH_POOL_ID
                    }
                ],
                "wsteth_two_hop": {
                    "ekubo_pool": {
                        "pool_id": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_POOL_ID,
                        "venue": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_VENUE,
                        "protocol": "ekubo",
                        "address": crate::wsteth_two_hop::EKUBO_CORE,
                        "orientation": "eth_wsteth",
                        "token0": crate::wsteth_two_hop::ZERO_ADDRESS,
                        "token1": crate::wsteth_two_hop::WSTETH_TOKEN,
                        "pool_config": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_POOL_CONFIG,
                        "tick_spacing": 100,
                        "fee_u64": "922337203685478",
                        "sqrt_ratio_raw": "37507896968367369079062658470",
                        "fixed_sqrt_ratio_x128": "304098396362563123369168418422101377024",
                        "tick": -224_849,
                        "liquidity": "1280718491661846044347444",
                        "usable": true,
                        "status": "ok"
                    },
                    "v4_pools": [
                        {
                            "pool_id": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                            "venue": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_PRIMARY_VENUE,
                            "protocol": "univ4",
                            "address": crate::wsteth_two_hop::UNIV4_POOL_MANAGER,
                            "orientation": "wsteth_reth",
                            "currency0": crate::wsteth_two_hop::WSTETH_TOKEN,
                            "currency1": crate::wsteth_two_hop::RETH_TOKEN,
                            "hooks": crate::wsteth_two_hop::ZERO_ADDRESS,
                            "lp_fee_pips": 100,
                            "protocol_fee": 102_425,
                            "swap_fee_pips": 125,
                            "tick_spacing": 1,
                            "sqrt_price_x96": "82344928861601755522932526453",
                            "tick": 771,
                            "liquidity": "22736421999769337835184",
                            "usable": true,
                            "status": "ok"
                        },
                        {
                            "pool_id": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
                            "venue": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_SECONDARY_VENUE,
                            "protocol": "univ4",
                            "address": crate::wsteth_two_hop::UNIV4_POOL_MANAGER,
                            "orientation": "wsteth_reth",
                            "currency0": crate::wsteth_two_hop::WSTETH_TOKEN,
                            "currency1": crate::wsteth_two_hop::RETH_TOKEN,
                            "hooks": crate::wsteth_two_hop::ZERO_ADDRESS,
                            "lp_fee_pips": 2500,
                            "protocol_fee": 1_638_800,
                            "swap_fee_pips": 2899,
                            "tick_spacing": 25,
                            "sqrt_price_x96": "82381538302586703777898095756",
                            "tick": 780,
                            "liquidity": "6439470205406877788495",
                            "usable": true,
                            "status": "ok"
                        }
                    ],
                    "reth_out_sizes_wei": ["100000000000000000"],
                    "exchange_rate_wad": "1178627113708307255",
                    "gas_used": 271_555,
                    "base_fee_wei": "1671000"
                }
            }))
            .unwrap(),
        )
        .unwrap();
        let valid_ptr = unsafe { oasis_evaluate_reth_joint_block_json(valid_req.as_ptr()) };
        let valid_resp: Value = serde_json::from_str(&read_and_free(valid_ptr)).unwrap();
        assert_eq!(valid_resp["ok"], true, "{valid_resp}");
        let res = &valid_resp["result"];
        assert_eq!(res["schema"], "oasis.rust-reth-joint-block.v1");
        assert_eq!(res["execution_eligible"], false);
        assert_eq!(res["release_permitted"], false);
        assert_eq!(res["promotion_evaluated"], false);
        assert_eq!(res["counts_toward_direct_5bps_gate"], false);
        assert_eq!(res["direct_quotes"].as_array().unwrap().len(), 1);
        assert_eq!(res["direct_quotes"][0]["status"], "quoted");
        assert_eq!(res["stress_regimes"].as_array().unwrap().len(), 2);
        assert_eq!(
            res["decision"]["decision_sha256"].as_str().unwrap().len(),
            64
        );

        // Slim verdict C-ABI export returns identical decision_sha256 & locked flags.
        let valid_bytes = valid_req.as_bytes();
        let verdict_ptr = unsafe {
            oasis_evaluate_reth_joint_block_verdict_json(
                valid_bytes.as_ptr().cast::<c_char>(),
                valid_bytes.len(),
            )
        };
        let verdict_resp: Value = serde_json::from_str(&read_and_free(verdict_ptr)).unwrap();
        assert_eq!(verdict_resp["ok"], true, "{verdict_resp}");
        let vres = &verdict_resp["result"];
        assert_eq!(vres["schema"], "oasis.rust-reth-joint-block-verdict.v1");
        assert_eq!(vres["chain_id"], 1);
        assert_eq!(vres["decision_sha256"], res["decision"]["decision_sha256"]);
        assert_eq!(vres["execution_eligible"], false);
        assert_eq!(vres["release_permitted"], false);
        assert_eq!(vres["promotion_evaluated"], false);
        assert_eq!(vres["counts_toward_direct_5bps_gate"], false);
        assert_eq!(vres["stress_verdicts"].as_array().unwrap().len(), 2);
        assert_eq!(
            vres["stress_verdicts"][0]["decision_sha256"],
            res["stress_regimes"][0]["decision_sha256"]
        );
        assert_eq!(
            vres["stress_verdicts"][1]["decision_sha256"],
            res["stress_regimes"][1]["decision_sha256"]
        );
    }

    #[test]
    fn ffi_evaluate_reth_joint_block_verdict_json_fail_closed_guards() {
        let null_ptr =
            unsafe { oasis_evaluate_reth_joint_block_verdict_json(std::ptr::null(), 10) };
        let null_resp: Value = serde_json::from_str(&read_and_free(null_ptr)).unwrap();
        assert_eq!(null_resp["ok"], false);

        let sample = b"{}";
        let zero_ptr = unsafe {
            oasis_evaluate_reth_joint_block_verdict_json(sample.as_ptr().cast::<c_char>(), 0)
        };
        let zero_resp: Value = serde_json::from_str(&read_and_free(zero_ptr)).unwrap();
        assert_eq!(zero_resp["ok"], false);

        let over_ptr = unsafe {
            oasis_evaluate_reth_joint_block_verdict_json(
                sample.as_ptr().cast::<c_char>(),
                MAX_FFI_JSON_BYTES + 1,
            )
        };
        let over_resp: Value = serde_json::from_str(&read_and_free(over_ptr)).unwrap();
        assert_eq!(over_resp["ok"], false);

        let with_nul = b"{\"a\":\0}";
        let nul_ptr = unsafe {
            oasis_evaluate_reth_joint_block_verdict_json(
                with_nul.as_ptr().cast::<c_char>(),
                with_nul.len(),
            )
        };
        let nul_resp: Value = serde_json::from_str(&read_and_free(nul_ptr)).unwrap();
        assert_eq!(nul_resp["ok"], false);
        assert!(nul_resp["error"].as_str().unwrap().contains("NUL"));

        let bad_utf8: [u8; 4] = [0xFF, 0xFE, 0xFD, 0xFC];
        let utf8_ptr = unsafe {
            oasis_evaluate_reth_joint_block_verdict_json(
                bad_utf8.as_ptr().cast::<c_char>(),
                bad_utf8.len(),
            )
        };
        let utf8_resp: Value = serde_json::from_str(&read_and_free(utf8_ptr)).unwrap();
        assert_eq!(utf8_resp["ok"], false);
        assert!(
            utf8_resp["error"]
                .as_str()
                .unwrap()
                .contains("invalid_utf8")
        );

        let float_bytes = br#"{"block_number":26734269,"block_hash":"0x000000000000000000000000000000000000000000000000000000000197e8ad","collateral_epoch_id":"e","probe_size_reth_wei":1.5,"exchange_rate_wad":"1178627113708307255","base_fee_wei":"1671000","direct_pools":[],"wsteth_two_hop":{}}"#;
        let float_ptr = unsafe {
            oasis_evaluate_reth_joint_block_verdict_json(
                float_bytes.as_ptr().cast::<c_char>(),
                float_bytes.len(),
            )
        };
        let float_resp: Value = serde_json::from_str(&read_and_free(float_ptr)).unwrap();
        assert_eq!(float_resp["ok"], false);
    }

    #[test]
    fn ffi_evaluate_reth_joint_block_size_sweep_json_parity_and_fail_closed_guards() {
        let sweep_req = serde_json::to_vec(&serde_json::json!({
            "block_number": 26_734_269u64,
            "block_hash": "0x000000000000000000000000000000000000000000000000000000000197e8ad",
            "collateral_epoch_id": "block:26734269:ffi-sweep",
            "sweep_sizes_reth_wei": [
                "137421900000000000",
                "100000000000000000",
                "500000000000000000"
            ],
            "exchange_rate_wad": "1178627113708307255",
            "base_fee_wei": "1671000",
            "inventory_reth_wei": "100000000000000000",
            "direct_pools": [
                {
                    "venue": "ekubo_eth_reth",
                    "protocol": "ekubo",
                    "orientation": "eth_reth",
                    "usable": true,
                    "tick": -164_500,
                    "tick_spacing": 1000,
                    "liquidity": "3149251304998771085901",
                    "sqrt_ratio_raw": "38196471971014548047673516972",
                    "fee_u64": crate::cl_depth::EKUBO_ETH_RETH_FEE_U64.to_string(),
                    "pool_id": crate::reth_joint_block::EKUBO_ETH_RETH_POOL_ID
                }
            ],
            "wsteth_two_hop": {
                "ekubo_pool": {
                    "pool_id": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_POOL_ID,
                    "venue": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_VENUE,
                    "protocol": "ekubo",
                    "address": crate::wsteth_two_hop::EKUBO_CORE,
                    "orientation": "eth_wsteth",
                    "token0": crate::wsteth_two_hop::ZERO_ADDRESS,
                    "token1": crate::wsteth_two_hop::WSTETH_TOKEN,
                    "pool_config": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_POOL_CONFIG,
                    "tick_spacing": 100,
                    "fee_u64": "922337203685478",
                    "sqrt_ratio_raw": "37507896968367369079062658470",
                    "fixed_sqrt_ratio_x128": "304098396362563123369168418422101377024",
                    "tick": -224_849,
                    "liquidity": "1280718491661846044347444",
                    "usable": true,
                    "status": "ok"
                },
                "v4_pools": [
                    {
                        "pool_id": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                        "venue": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_PRIMARY_VENUE,
                        "protocol": "univ4",
                        "address": crate::wsteth_two_hop::UNIV4_POOL_MANAGER,
                        "orientation": "wsteth_reth",
                        "currency0": crate::wsteth_two_hop::WSTETH_TOKEN,
                        "currency1": crate::wsteth_two_hop::RETH_TOKEN,
                        "hooks": crate::wsteth_two_hop::ZERO_ADDRESS,
                        "lp_fee_pips": 100,
                        "protocol_fee": 102_425,
                        "swap_fee_pips": 125,
                        "tick_spacing": 1,
                        "sqrt_price_x96": "82344928861601755522932526453",
                        "tick": 771,
                        "liquidity": "22736421999769337835184",
                        "usable": true,
                        "status": "ok"
                    },
                    {
                        "pool_id": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
                        "venue": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_SECONDARY_VENUE,
                        "protocol": "univ4",
                        "address": crate::wsteth_two_hop::UNIV4_POOL_MANAGER,
                        "orientation": "wsteth_reth",
                        "currency0": crate::wsteth_two_hop::WSTETH_TOKEN,
                        "currency1": crate::wsteth_two_hop::RETH_TOKEN,
                        "hooks": crate::wsteth_two_hop::ZERO_ADDRESS,
                        "lp_fee_pips": 2500,
                        "protocol_fee": 1_638_800,
                        "swap_fee_pips": 2899,
                        "tick_spacing": 25,
                        "sqrt_price_x96": "82381538302586703777898095756",
                        "tick": 780,
                        "liquidity": "6439470205406877788495",
                        "usable": true,
                        "status": "ok"
                    }
                ],
                "exchange_rate_wad": "1178627113708307255",
                "gas_used": 271_555,
                "base_fee_wei": "1671000"
            }
        }))
        .unwrap();

        let ptr = unsafe {
            oasis_evaluate_reth_joint_block_size_sweep_json(
                sweep_req.as_ptr().cast::<c_char>(),
                sweep_req.len(),
            )
        };
        let resp: Value = serde_json::from_str(&read_and_free(ptr)).unwrap();
        assert_eq!(resp["ok"], true, "{resp}");
        let res = &resp["result"];
        assert_eq!(res["schema"], "oasis.rust-reth-joint-block-size-sweep.v1");
        assert_eq!(res["chain_id"], 1);
        assert_eq!(res["sizes_evaluated"], 3);
        assert_eq!(res["has_optimal"], true);
        assert_eq!(res["execution_eligible"], false);
        assert_eq!(res["release_permitted"], false);
        assert_eq!(res["promotion_evaluated"], false);
        assert_eq!(res["counts_toward_direct_5bps_gate"], false);
        assert_eq!(res["results"].as_array().unwrap().len(), 3);
        assert_eq!(
            res["results"][0]["size_reth_wei"],
            100_000_000_000_000_000u64
        );
        assert_eq!(
            res["results"][1]["size_reth_wei"],
            137_421_900_000_000_000u64
        );
        assert_eq!(
            res["results"][2]["size_reth_wei"],
            500_000_000_000_000_000u64
        );

        // Fail-closed C-ABI boundary checks.
        let null_ptr =
            unsafe { oasis_evaluate_reth_joint_block_size_sweep_json(std::ptr::null(), 10) };
        let null_resp: Value = serde_json::from_str(&read_and_free(null_ptr)).unwrap();
        assert_eq!(null_resp["ok"], false);

        let sample = b"{}";
        let zero_ptr = unsafe {
            oasis_evaluate_reth_joint_block_size_sweep_json(sample.as_ptr().cast::<c_char>(), 0)
        };
        assert_eq!(
            serde_json::from_str::<Value>(&read_and_free(zero_ptr)).unwrap()["ok"],
            false
        );

        let over_ptr = unsafe {
            oasis_evaluate_reth_joint_block_size_sweep_json(
                sample.as_ptr().cast::<c_char>(),
                MAX_FFI_JSON_BYTES + 1,
            )
        };
        assert_eq!(
            serde_json::from_str::<Value>(&read_and_free(over_ptr)).unwrap()["ok"],
            false
        );

        let with_nul = b"{\"a\":\0}";
        let nul_ptr = unsafe {
            oasis_evaluate_reth_joint_block_size_sweep_json(
                with_nul.as_ptr().cast::<c_char>(),
                with_nul.len(),
            )
        };
        let nul_resp: Value = serde_json::from_str(&read_and_free(nul_ptr)).unwrap();
        assert_eq!(nul_resp["ok"], false);
        assert!(nul_resp["error"].as_str().unwrap().contains("NUL"));

        let bad_utf8: [u8; 4] = [0xFF, 0xFE, 0xFD, 0xFC];
        let utf8_ptr = unsafe {
            oasis_evaluate_reth_joint_block_size_sweep_json(
                bad_utf8.as_ptr().cast::<c_char>(),
                bad_utf8.len(),
            )
        };
        let utf8_resp: Value = serde_json::from_str(&read_and_free(utf8_ptr)).unwrap();
        assert_eq!(utf8_resp["ok"], false);
        assert!(
            utf8_resp["error"]
                .as_str()
                .unwrap()
                .contains("invalid_utf8")
        );
    }

    #[test]
    fn ffi_schedule_reth_heterogeneous_batch_json_roundtrip_and_fail_closed() {
        let null_ptr = unsafe { oasis_schedule_reth_heterogeneous_batch_json(std::ptr::null()) };
        let null_resp: Value = serde_json::from_str(&read_and_free(null_ptr)).unwrap();
        assert_eq!(null_resp["ok"], false);

        let empty = CString::new("").unwrap();
        let empty_ptr = unsafe { oasis_schedule_reth_heterogeneous_batch_json(empty.as_ptr()) };
        let empty_resp: Value = serde_json::from_str(&read_and_free(empty_ptr)).unwrap();
        assert_eq!(empty_resp["ok"], false);

        let bad_utf8: [u8; 5] = [0xFF, 0xFE, 0xFD, 0xFC, 0x00];
        let utf8_ptr = unsafe {
            oasis_schedule_reth_heterogeneous_batch_json(bad_utf8.as_ptr().cast::<c_char>())
        };
        let utf8_resp: Value = serde_json::from_str(&read_and_free(utf8_ptr)).unwrap();
        assert_eq!(utf8_resp["ok"], false);
        assert!(
            utf8_resp["error"]
                .as_str()
                .unwrap()
                .contains("invalid_utf8")
        );

        let unknown_req = CString::new(r#"{"rogue":1}"#).unwrap();
        let unknown_ptr =
            unsafe { oasis_schedule_reth_heterogeneous_batch_json(unknown_req.as_ptr()) };
        let unknown_resp: Value = serde_json::from_str(&read_and_free(unknown_ptr)).unwrap();
        assert_eq!(unknown_resp["ok"], false);
        assert!(
            unknown_resp["error"]
                .as_str()
                .unwrap()
                .contains("unknown field")
        );

        let req_str = serde_json::to_string(&json!({
            "base_request": {
                "block_number": 26_734_269u64,
                "block_hash": format!("0x{:064x}", 26_734_269u64),
                "collateral_epoch_id": "block:26734269:ffi-hetero-batch",
                "exchange_rate_wad": "1178627113708307255",
                "base_fee_wei": "30000000000",
                "inventory_reth_wei": "2000000000000000000",
                "inventory_refill_cost_bps": 2,
                "min_net_profit_wei": "1",
                "max_bribe_share_bps": 9500,
                "direct_pools": [
                    {
                        "venue": "ekubo_eth_reth_964a1828",
                        "usable": true,
                        "orientation": "eth_reth",
                        "protocol": "ekubo",
                        "tick": -151_500,
                        "tick_spacing": 1000,
                        "liquidity": "50000000000000000000000",
                        "fixed_sqrt_ratio_x128": "315457219129457355681905441370911277056",
                        "fee_u64": "9223372036854775",
                        "pool_id": crate::reth_joint_block::EKUBO_ETH_RETH_POOL_ID
                    }
                ],
                "wsteth_two_hop": {
                    "ekubo_pool": {
                        "pool_id": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_POOL_ID,
                        "venue": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_VENUE,
                        "protocol": "ekubo",
                        "address": crate::wsteth_two_hop::EKUBO_CORE,
                        "orientation": "eth_wsteth",
                        "token0": crate::wsteth_two_hop::ZERO_ADDRESS,
                        "token1": crate::wsteth_two_hop::WSTETH_TOKEN,
                        "pool_config": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_POOL_CONFIG,
                        "tick_spacing": 100,
                        "fee_u64": "922337203685478",
                        "sqrt_ratio_raw": "37507896968367369079062658470",
                        "fixed_sqrt_ratio_x128": "304098396362563123369168418422101377024",
                        "tick": -224_849,
                        "liquidity": "1280718491661846044347444",
                        "usable": true,
                        "status": "ok"
                    },
                    "v4_pools": [
                        {
                            "pool_id": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                            "venue": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_PRIMARY_VENUE,
                            "protocol": "univ4",
                            "address": crate::wsteth_two_hop::UNIV4_POOL_MANAGER,
                            "orientation": "wsteth_reth",
                            "currency0": crate::wsteth_two_hop::WSTETH_TOKEN,
                            "currency1": crate::wsteth_two_hop::RETH_TOKEN,
                            "hooks": crate::wsteth_two_hop::ZERO_ADDRESS,
                            "lp_fee_pips": 100,
                            "protocol_fee": 102_425,
                            "swap_fee_pips": 125,
                            "tick_spacing": 1,
                            "sqrt_price_x96": "82344928861601755522932526453",
                            "tick": 771,
                            "liquidity": "22736421999769337835184",
                            "usable": true,
                            "status": "ok"
                        }
                    ],
                    "max_ticks": 4,
                    "exchange_rate_wad": "1178627113708307255",
                    "gas_used": 271_555,
                    "base_fee_wei": "30000000000"
                }
            },
            "base_sweep_sizes_reth_wei": [
                "100000000000000000",
                "250000000000000000",
                "500000000000000000",
                "1000000000000000000"
            ],
            "existing_collateral_eth_wei": "600000000000000000",
            "candidates": [
                {
                    "address": format!("0x{:040x}", 881u64),
                    "eth_balance_wei": "1000000000000000000",
                    "protocol_share_eth_wei": "250000000000000000",
                    "gas_cost": 99_254,
                    "source_kind": "megapool",
                    "allowlisted": true
                },
                {
                    "address": format!("0x{:040x}", 882u64),
                    "eth_balance_wei": "1000000000000000000",
                    "protocol_share_eth_wei": "105000000000000000",
                    "gas_cost": 42_731,
                    "source_kind": "minipool_v3",
                    "allowlisted": true
                }
            ],
            "max_minipools": 8,
            "max_subset_candidates": 12,
            "min_net_profit_wei": "1"
        }))
        .unwrap();
        let req_cstr = CString::new(req_str).unwrap();
        let ptr = unsafe { oasis_schedule_reth_heterogeneous_batch_json(req_cstr.as_ptr()) };
        let resp: Value = serde_json::from_str(&read_and_free(ptr)).unwrap();
        assert_eq!(resp["ok"], true, "{resp}");
        let res = &resp["result"];
        assert_eq!(res["schema"], "oasis.rust-reth-heterogeneous-batch.v1");
        assert_eq!(
            res["schedule_schema"],
            "oasis.reth-heterogeneous-inflow-schedule.v1"
        );
        assert_eq!(res["has_optimal"], true);
        assert_eq!(res["optimal_k"], 1);
        assert_eq!(
            res["selected_addresses"],
            json!([format!("0x{:040x}", 882u64)])
        );
        assert_eq!(res["skipped_higher_ranked_candidate"], true);
        assert_eq!(res["execution_eligible"], false);
        assert_eq!(res["release_permitted"], false);
        assert_eq!(res["promotion_evaluated"], false);
        assert_eq!(res["counts_toward_direct_5bps_gate"], false);
    }

    #[test]
    fn ffi_evaluate_reth_dual_deep_2tx_json_roundtrip_and_fail_closed() {
        let null_ptr = unsafe { oasis_evaluate_reth_dual_deep_2tx_json(std::ptr::null()) };
        let null_resp: Value = serde_json::from_str(&read_and_free(null_ptr)).unwrap();
        assert_eq!(null_resp["ok"], false);

        let empty = CString::new("").unwrap();
        let empty_ptr = unsafe { oasis_evaluate_reth_dual_deep_2tx_json(empty.as_ptr()) };
        let empty_resp: Value = serde_json::from_str(&read_and_free(empty_ptr)).unwrap();
        assert_eq!(empty_resp["ok"], false);

        let bad_utf8: [u8; 5] = [0xFF, 0xFE, 0xFD, 0xFC, 0x00];
        let utf8_ptr =
            unsafe { oasis_evaluate_reth_dual_deep_2tx_json(bad_utf8.as_ptr().cast::<c_char>()) };
        let utf8_resp: Value = serde_json::from_str(&read_and_free(utf8_ptr)).unwrap();
        assert_eq!(utf8_resp["ok"], false);
        assert!(
            utf8_resp["error"]
                .as_str()
                .unwrap()
                .contains("invalid_utf8")
        );

        let unknown_req = CString::new(r#"{"rogue":1}"#).unwrap();
        let unknown_ptr = unsafe { oasis_evaluate_reth_dual_deep_2tx_json(unknown_req.as_ptr()) };
        let unknown_resp: Value = serde_json::from_str(&read_and_free(unknown_ptr)).unwrap();
        assert_eq!(unknown_resp["ok"], false);
        assert!(
            unknown_resp["error"]
                .as_str()
                .unwrap()
                .contains("unknown field")
        );

        let req_str = serde_json::to_string(&json!({
            "ekubo_direct_pool": {
                "venue": crate::cl_depth::EKUBO_ETH_RETH_VENUE,
                "usable": true,
                "orientation": "eth_reth",
                "protocol": "ekubo",
                "tick": -145_500,
                "tick_spacing": 1_000,
                "liquidity": "24000000000000000000000",
                "fixed_sqrt_ratio_x128": "316375176385861378067311441391003598848",
                "fee_u64": crate::cl_depth::EKUBO_ETH_RETH_FEE_U64.to_string(),
                "pool_id": crate::reth_joint_block::EKUBO_ETH_RETH_POOL_ID
            },
            "ekubo_direct_ticks": [
                {"tick": -146_000, "liquidity_net": "24000000000000000000000"}
            ],
            "ekubo_eth_wsteth_pool": {
                "pool_id": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_POOL_ID,
                "venue": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_VENUE,
                "protocol": "ekubo",
                "address": crate::wsteth_two_hop::EKUBO_CORE,
                "orientation": "eth_wsteth",
                "token0": crate::wsteth_two_hop::ZERO_ADDRESS,
                "token1": crate::wsteth_two_hop::WSTETH_TOKEN,
                "pool_config": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_POOL_CONFIG,
                "tick_spacing": 100,
                "fee_u64": "922337203685478",
                "sqrt_ratio_raw": "37507896968367369079062658470",
                "fixed_sqrt_ratio_x128": "304098396362563123369168418422101377024",
                "tick": -224_849,
                "liquidity": "1280718491661846044347444",
                "usable": true,
                "status": "ok"
            },
            "ekubo_eth_wsteth_ticks": [],
            "univ4_wsteth_reth_pools": [
                {
                    "pool_id": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                    "venue": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_PRIMARY_VENUE,
                    "protocol": "univ4",
                    "address": crate::wsteth_two_hop::UNIV4_POOL_MANAGER,
                    "orientation": "wsteth_reth",
                    "currency0": crate::wsteth_two_hop::WSTETH_TOKEN,
                    "currency1": crate::wsteth_two_hop::RETH_TOKEN,
                    "hooks": crate::wsteth_two_hop::ZERO_ADDRESS,
                    "lp_fee_pips": 100,
                    "protocol_fee": 102_425,
                    "swap_fee_pips": 125,
                    "tick_spacing": 1,
                    "sqrt_price_x96": "81864668802076715727670314381",
                    "tick": 654,
                    "liquidity": "120000000000000000000000",
                    "usable": true,
                    "status": "ok"
                }
            ],
            "univ4_wsteth_reth_ticks_by_pool": {},
            "max_ticks_per_pool": 64,
            "exchange_rate_wad": "1178845000000000000",
            "surge_deposits_eth_wei": ["24000000000000000000", "72000000000000000000"],
            "base_fees_wei": ["50000000", "1000000000"]
        }))
        .unwrap();
        let req_cstr = CString::new(req_str).unwrap();
        let ptr = unsafe { oasis_evaluate_reth_dual_deep_2tx_json(req_cstr.as_ptr()) };
        let resp: Value = serde_json::from_str(&read_and_free(ptr)).unwrap();
        assert_eq!(resp["ok"], true, "{resp}");
        let res = &resp["result"];
        assert_eq!(res["schema"], "oasis.rust-reth-dual-deep-2tx.v1");
        assert_eq!(res["shadow_only"], true);
        assert_eq!(res["execution_eligible"], false);
        assert_eq!(res["release_permitted"], false);
        assert_eq!(res["promotion_evaluated"], false);
        assert_eq!(res["counts_toward_direct_5bps_gate"], false);
        assert_eq!(res["result_sha256"].as_str().unwrap().len(), 64);
        assert_eq!(res["summary"]["total_cells"], 4);
    }
}
