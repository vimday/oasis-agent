use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::sync::OnceLock;
use std::time::Instant;

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use thiserror::Error;

use crate::pool_math::{
    ClSteps, FEE_PIPS_DENOM, MAX_SQRT_PRICE, MAX_TICK, MAX_V4_TICK_SPACING, MIN_SQRT_PRICE,
    MIN_TICK, PoolMathError, TickLiquidity, aerodrome_stable_swap_exact_in,
    cl_swap_exact_in_prevalidated, serde_u128_str, sqrt_price_at_tick, v2_swap_exact_in,
    validate_sorted_ticks,
};
use crate::u256_math::{U256, U512, div_rem_u256, div_rem_u512, mul_u256_to_u512};

#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum GraphArbError {
    #[error("pool validation failed: {0}")]
    InvalidPool(String),
    #[error("pool not found for chain_id={chain_id} pool_id={pool_id}")]
    PoolNotFound { chain_id: u64, pool_id: String },
    #[error(
        "conflicting pool snapshot for chain_id={chain_id} pool_id={pool_id} at block {block_number}"
    )]
    ConflictingPoolSnapshot {
        chain_id: u64,
        pool_id: String,
        block_number: u64,
    },
    #[error("token {token} does not belong to pool {pool_id}")]
    TokenNotInPool { pool_id: String, token: String },
    #[error("route cannot be empty")]
    EmptyRoute,
    #[error("route hop token mismatch: expected {expected}, got {actual}")]
    RouteTokenMismatch { expected: String, actual: String },
    #[error("base_tokens cannot be empty")]
    EmptyBaseTokens,
    #[error("max_hops must be between 2 and 4, got {0}")]
    InvalidMaxHops(usize),
    #[error("invalid search bounds: min_amount_in must be > 0 and <= max_amount_in")]
    InvalidAmountBounds,
    #[error("batch simulation validation failed: {0}")]
    InvalidBatch(String),
    #[error("invalid signed integer: {0}")]
    InvalidSignedInt(String),
    #[error("math overflow")]
    Overflow,
    #[error("pool math error: {0}")]
    Math(#[from] PoolMathError),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum PoolKind {
    V2,
    AerodromeStable,
    V3,
    Slipstream,
    V4,
}

pub mod serde_opt_u128_str {
    use super::*;
    use serde::{Deserializer, Serializer, de};

    pub fn serialize<S: Serializer>(val: &Option<u128>, serializer: S) -> Result<S::Ok, S::Error> {
        match val {
            Some(v) => serde_u128_str::serialize(v, serializer),
            None => serializer.serialize_none(),
        }
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<u128>, D::Error> {
        struct OptVisitor;
        impl<'de> de::Visitor<'de> for OptVisitor {
            type Value = Option<u128>;

            fn expecting(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                formatter.write_str("null or an unsigned integer string")
            }

            fn visit_none<E: de::Error>(self) -> Result<Self::Value, E> {
                Ok(None)
            }

            fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> {
                Ok(None)
            }

            fn visit_some<D2: Deserializer<'de>>(
                self,
                deserializer: D2,
            ) -> Result<Self::Value, D2::Error> {
                serde_u128_str::deserialize(deserializer).map(Some)
            }
        }
        deserializer.deserialize_option(OptVisitor)
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct PoolState {
    pub chain_id: u64,
    pub pool_id: String,
    pub kind: PoolKind,
    pub token0: String,
    pub token1: String,
    pub decimals0: u8,
    pub decimals1: u8,
    pub fee_pips: u32,
    #[serde(default)]
    pub reserve0: Option<U256>,
    #[serde(default)]
    pub reserve1: Option<U256>,
    #[serde(default)]
    pub sqrt_price_x96: Option<U256>,
    #[serde(default)]
    pub tick: Option<i32>,
    #[serde(default, with = "serde_opt_u128_str")]
    pub liquidity: Option<u128>,
    #[serde(default)]
    pub ticks: Vec<TickLiquidity>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub v4_tick_spacing: Option<i32>,
    /// V3/Slipstream tick spacing. When set, swaps stop at `TickBitmap` word edges as on chain.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bitmap_tick_spacing: Option<i32>,
    #[serde(default)]
    pub block_number: u64,
    #[serde(default)]
    pub timestamp_ms: u64,
}

impl PoolState {
    fn normalized_and_validated(mut self) -> Result<Self, GraphArbError> {
        if self.chain_id == 0 {
            return Err(GraphArbError::InvalidPool("chain_id must be > 0".into()));
        }
        self.pool_id = normalize_id(&self.pool_id);
        self.token0 = normalize_id(&self.token0);
        self.token1 = normalize_id(&self.token1);
        if self.pool_id.is_empty() || self.token0.is_empty() || self.token1.is_empty() {
            return Err(GraphArbError::InvalidPool(
                "pool_id, token0, and token1 must be non-empty".into(),
            ));
        }
        if self.token0 == self.token1 {
            return Err(GraphArbError::InvalidPool(
                "token0 and token1 must be distinct".into(),
            ));
        }
        if self.decimals0 > 36 || self.decimals1 > 36 {
            return Err(GraphArbError::InvalidPool(
                "token decimals must be <= 36".into(),
            ));
        }
        if self.fee_pips >= FEE_PIPS_DENOM {
            return Err(GraphArbError::InvalidPool(
                "fee_pips must be < 1_000_000".into(),
            ));
        }
        if self.v4_tick_spacing.is_some_and(|spacing| {
            self.kind != PoolKind::V4
                || !(1..=MAX_V4_TICK_SPACING).contains(&spacing)
                || self.ticks.iter().any(|tick| {
                    tick.tick != MIN_TICK && tick.tick != MAX_TICK && tick.tick % spacing != 0
                })
        }) {
            return Err(GraphArbError::InvalidPool(
                "V4 bitmap steps require a V4 pool and spacing-aligned ticks".into(),
            ));
        }
        if self.bitmap_tick_spacing.is_some_and(|spacing| {
            !matches!(self.kind, PoolKind::V3 | PoolKind::Slipstream)
                || !(1..=MAX_V4_TICK_SPACING).contains(&spacing)
        }) {
            return Err(GraphArbError::InvalidPool(
                "legacy bitmap steps require a V3 or Slipstream pool and spacing 1..32767".into(),
            ));
        }
        match self.kind {
            PoolKind::V2 | PoolKind::AerodromeStable => {
                if self.reserve0.is_none() || self.reserve1.is_none() {
                    return Err(GraphArbError::InvalidPool(
                        "V2/AerodromeStable pools require reserve0 and reserve1".into(),
                    ));
                }
            }
            PoolKind::V3 | PoolKind::Slipstream | PoolKind::V4 => {
                let sqrt_p = self.sqrt_price_x96.ok_or_else(|| {
                    GraphArbError::InvalidPool("CL pool requires sqrt_price_x96".into())
                })?;
                let tick = self
                    .tick
                    .ok_or_else(|| GraphArbError::InvalidPool("CL pool requires tick".into()))?;
                if self.liquidity.is_none() {
                    return Err(GraphArbError::InvalidPool(
                        "CL pool requires liquidity".into(),
                    ));
                }
                if !(MIN_TICK..=MAX_TICK).contains(&tick) {
                    return Err(GraphArbError::Math(PoolMathError::TickOutOfBounds(tick)));
                }
                if sqrt_p < MIN_SQRT_PRICE || sqrt_p > MAX_SQRT_PRICE {
                    return Err(GraphArbError::Math(PoolMathError::SqrtPriceOutOfBounds));
                }
                if sqrt_p < sqrt_price_at_tick(tick)? {
                    return Err(GraphArbError::Math(PoolMathError::TickPriceMismatch));
                }
                if tick < MAX_TICK && sqrt_p > sqrt_price_at_tick(tick + 1)? {
                    return Err(GraphArbError::Math(PoolMathError::TickPriceMismatch));
                }
                self.ticks.sort_by_key(|t| t.tick);
                validate_sorted_ticks(&self.ticks)?;
            }
        }
        Ok(self)
    }

    fn cl_steps(&self) -> ClSteps {
        match (self.v4_tick_spacing, self.bitmap_tick_spacing) {
            (Some(spacing), _) => ClSteps::V4Bitmap(spacing),
            (None, Some(spacing)) => ClSteps::LegacyBitmap(spacing),
            (None, None) => ClSteps::Listed,
        }
    }

    fn quote_exact_in_direction(
        &self,
        zero_for_one: bool,
        amount_in: U256,
    ) -> Result<(U256, U256), GraphArbError> {
        match self.kind {
            PoolKind::V2 => {
                let r0 = self.reserve0.ok_or(PoolMathError::InsufficientLiquidity)?;
                let r1 = self.reserve1.ok_or(PoolMathError::InsufficientLiquidity)?;
                let (rin, rout) = if zero_for_one { (r0, r1) } else { (r1, r0) };
                let res = v2_swap_exact_in(rin, rout, self.fee_pips, amount_in)?;
                Ok((res.amount_out, res.fee_paid))
            }
            PoolKind::AerodromeStable => {
                let r0 = self.reserve0.ok_or(PoolMathError::InsufficientLiquidity)?;
                let r1 = self.reserve1.ok_or(PoolMathError::InsufficientLiquidity)?;
                let (rin, rout, dec_in, dec_out) = if zero_for_one {
                    (r0, r1, self.decimals0, self.decimals1)
                } else {
                    (r1, r0, self.decimals1, self.decimals0)
                };
                let res = aerodrome_stable_swap_exact_in(
                    rin,
                    rout,
                    dec_in,
                    dec_out,
                    self.fee_pips,
                    amount_in,
                )?;
                Ok((res.amount_out, res.fee_paid))
            }
            PoolKind::V3 | PoolKind::Slipstream | PoolKind::V4 => {
                let sqrt_p = self
                    .sqrt_price_x96
                    .ok_or(PoolMathError::InsufficientLiquidity)?;
                let tick = self.tick.ok_or(PoolMathError::InsufficientLiquidity)?;
                let liq = self.liquidity.ok_or(PoolMathError::InsufficientLiquidity)?;
                let res = cl_swap_exact_in_prevalidated(
                    sqrt_p,
                    tick,
                    liq,
                    &self.ticks,
                    self.fee_pips,
                    zero_for_one,
                    amount_in,
                    self.cl_steps(),
                )?;
                Ok((res.amount_out, res.fee_paid))
            }
        }
    }

    fn resolve_token_direction(
        &self,
        token_in: &str,
    ) -> Result<(bool, String, String), GraphArbError> {
        let token_in_norm = normalize_id(token_in);
        if token_in_norm == self.token0 {
            Ok((true, token_in_norm, self.token1.clone()))
        } else if token_in_norm == self.token1 {
            Ok((false, token_in_norm, self.token0.clone()))
        } else {
            Err(GraphArbError::TokenNotInPool {
                pool_id: self.pool_id.clone(),
                token: token_in.to_string(),
            })
        }
    }

    pub fn apply_exact_in_direction(
        &self,
        zero_for_one: bool,
        amount_in: U256,
    ) -> Result<(PoolState, U256, U256), GraphArbError> {
        match self.kind {
            PoolKind::V2 | PoolKind::AerodromeStable => {
                let r0 = self.reserve0.ok_or(PoolMathError::InsufficientLiquidity)?;
                let r1 = self.reserve1.ok_or(PoolMathError::InsufficientLiquidity)?;
                let (rin, rout) = if zero_for_one { (r0, r1) } else { (r1, r0) };
                let res = match self.kind {
                    PoolKind::V2 => v2_swap_exact_in(rin, rout, self.fee_pips, amount_in)?,
                    PoolKind::AerodromeStable => {
                        let (dec_in, dec_out) = if zero_for_one {
                            (self.decimals0, self.decimals1)
                        } else {
                            (self.decimals1, self.decimals0)
                        };
                        aerodrome_stable_swap_exact_in(
                            rin,
                            rout,
                            dec_in,
                            dec_out,
                            self.fee_pips,
                            amount_in,
                        )?
                    }
                    _ => unreachable!("matched V2 or AerodromeStable"),
                };
                let new_in = rin
                    .checked_add(amount_in)
                    .ok_or(PoolMathError::MathOverflow)?;
                let new_out = rout
                    .checked_sub(res.amount_out)
                    .ok_or(PoolMathError::InsufficientLiquidity)?;
                if new_out.is_zero() {
                    return Err(PoolMathError::InsufficientLiquidity.into());
                }
                let mut next = self.clone();
                if zero_for_one {
                    next.reserve0 = Some(new_in);
                    next.reserve1 = Some(new_out);
                } else {
                    next.reserve1 = Some(new_in);
                    next.reserve0 = Some(new_out);
                }
                Ok((next, res.amount_out, res.fee_paid))
            }
            PoolKind::V3 | PoolKind::Slipstream | PoolKind::V4 => {
                let sqrt_p = self
                    .sqrt_price_x96
                    .ok_or(PoolMathError::InsufficientLiquidity)?;
                let tick = self.tick.ok_or(PoolMathError::InsufficientLiquidity)?;
                let liq = self.liquidity.ok_or(PoolMathError::InsufficientLiquidity)?;
                let res = cl_swap_exact_in_prevalidated(
                    sqrt_p,
                    tick,
                    liq,
                    &self.ticks,
                    self.fee_pips,
                    zero_for_one,
                    amount_in,
                    self.cl_steps(),
                )?;
                let mut next = self.clone();
                next.sqrt_price_x96 = Some(res.sqrt_price_after_x96);
                next.tick = Some(res.tick_after);
                next.liquidity = Some(res.liquidity_after);
                Ok((next, res.amount_out, res.fee_paid))
            }
        }
    }

    pub fn apply_exact_in(
        &self,
        token_in: &str,
        amount_in: U256,
    ) -> Result<(PoolState, PoolQuoteOutput), GraphArbError> {
        let (zero_for_one, token_in_norm, token_out) = self.resolve_token_direction(token_in)?;
        let (next, amount_out, fee_paid) =
            self.apply_exact_in_direction(zero_for_one, amount_in)?;
        Ok((
            next,
            PoolQuoteOutput {
                pool_id: self.pool_id.clone(),
                kind: self.kind,
                token_in: token_in_norm,
                token_out,
                amount_in,
                amount_out,
                fee_paid,
            },
        ))
    }

    pub fn quote_exact_in(
        &self,
        token_in: &str,
        amount_in: U256,
    ) -> Result<PoolQuoteOutput, GraphArbError> {
        let (zero_for_one, token_in_norm, token_out) = self.resolve_token_direction(token_in)?;
        let (amount_out, fee_paid) = self.quote_exact_in_direction(zero_for_one, amount_in)?;

        Ok(PoolQuoteOutput {
            pool_id: self.pool_id.clone(),
            kind: self.kind,
            token_in: token_in_norm,
            token_out,
            amount_in,
            amount_out,
            fee_paid,
        })
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct PoolQuoteOutput {
    pub pool_id: String,
    pub kind: PoolKind,
    pub token_in: String,
    pub token_out: String,
    pub amount_in: U256,
    pub amount_out: U256,
    pub fee_paid: U256,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct CycleHop {
    pub pool_id: String,
    pub kind: PoolKind,
    pub token_in: String,
    pub token_out: String,
    pub amount_in: U256,
    pub amount_out: U256,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct CycleCandidate {
    pub chain_id: u64,
    pub base_token: String,
    pub hops: Vec<CycleHop>,
    pub optimal_amount_in: U256,
    pub amount_out: U256,
    pub gas_cost_in_base: U256,
    pub l1_fee_in_base: U256,
    pub net_profit: U256,
}

impl CycleCandidate {
    #[must_use]
    pub fn route_hash(&self) -> [u8; 32] {
        let mut hasher = Sha256::new();
        hasher.update(self.chain_id.to_le_bytes());
        hasher.update(self.base_token.as_bytes());
        for hop in &self.hops {
            hasher.update(b"|");
            hasher.update(hop.pool_id.as_bytes());
            hasher.update(b":");
            hasher.update(hop.token_in.as_bytes());
            hasher.update(b"->");
            hasher.update(hop.token_out.as_bytes());
        }
        hasher.finalize().into()
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct CycleScanReport {
    pub candidates: Vec<CycleCandidate>,
    pub cycles_evaluated: usize,
    pub elapsed_ns: u64,
    /// Evaluated routes whose sizing could not rule out a qualifying or better result.
    pub sizing_residuals: Vec<CycleSizingResidual>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct CycleSizingResidual {
    pub chain_id: u64,
    pub base_token: String,
    pub pool_ids: Vec<String>,
    /// A containing interval; it can include amounts already ruled out.
    pub min_amount_in: U256,
    pub max_amount_in: U256,
    pub net_profit_upper: U256,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RouteStep {
    pub chain_id: u64,
    pub pool_id: String,
    pub token_in: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BatchRouteInput {
    pub route_id: String,
    pub anchor_token: String,
    pub steps: Vec<RouteStep>,
    pub amount_in: U256,
    pub gas_cost_in_anchor: U256,
    pub failure_cost_in_anchor: U256,
    pub min_net_in_anchor: String,
    #[serde(default)]
    pub warm_pool_discount_in_anchor: U256,
    #[serde(default)]
    pub base_tx_amortization_in_anchor: U256,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BatchRouteOutcome {
    pub route_id: String,
    pub status: String,
    pub hops: Vec<CycleHop>,
    pub amount_in: U256,
    pub amount_out: U256,
    pub gross_profit_signed: String,
    pub effective_cost: U256,
    pub net_profit_signed: String,
    pub failure_hop: Option<usize>,
    pub cold_pools_touched: usize,
    pub warm_pools_reused: usize,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BatchSimulationReport {
    pub ordered_outcomes: Vec<BatchRouteOutcome>,
    pub independent_outcomes: Vec<BatchRouteOutcome>,
    pub ordered_total_net_signed: String,
    pub independent_total_net_signed: String,
    pub ordered_executed_count: usize,
    pub warm_pools_reused_total: usize,
    pub elapsed_ns: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ComboOptimizeOptions {
    pub max_bundle_size: usize,
    pub beam_width: usize,
    pub max_evals: usize,
    #[serde(default)]
    pub allow_conditional_negative_standalone: bool,
    #[serde(default)]
    pub min_marginal_net: U256,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ComboOptimizeReport {
    pub selected_route_ids: Vec<String>,
    pub ordered_report: BatchSimulationReport,
    pub best_standalone_route_id: Option<String>,
    pub best_standalone_net_signed: String,
    pub incremental_net_signed: String,
    pub conflict_component_count: usize,
    pub evals_used: usize,
    pub elapsed_ns: u64,
}

const STATUS_EXECUTED: &str = "executed";
const STATUS_REVERTED: &str = "reverted";
const STATUS_BELOW_MIN_NET: &str = "below_min_net";
const MAX_COMBO_BUNDLE_SIZE: usize = 8;
const MAX_COMBO_BEAM_WIDTH: usize = 64;
const MAX_COMBO_EVALS: usize = 10_000;

struct PreparedRouteStep {
    key: (u64, String),
    token_in: String,
}

struct PreparedBatchRoute<'a> {
    input: &'a BatchRouteInput,
    steps: Vec<PreparedRouteStep>,
    distinct_pools: Vec<(u64, String)>,
    min_net: SignedU512,
}

struct EvaluatedRouteStep {
    outcome: BatchRouteOutcome,
    net: SignedU512,
    staged: HashMap<(u64, String), PoolState>,
}

struct UnionFind {
    parent: Vec<usize>,
    rank: Vec<u8>,
}

impl UnionFind {
    fn new(len: usize) -> Self {
        Self {
            parent: (0..len).collect(),
            rank: vec![0; len],
        }
    }

    fn find(&mut self, mut x: usize) -> usize {
        while self.parent[x] != x {
            let p = self.parent[x];
            self.parent[x] = self.parent[p];
            x = p;
        }
        x
    }

    fn union(&mut self, a: usize, b: usize) {
        let ra = self.find(a);
        let rb = self.find(b);
        if ra == rb {
            return;
        }
        match self.rank[ra].cmp(&self.rank[rb]) {
            Ordering::Less => self.parent[ra] = rb,
            Ordering::Greater => self.parent[rb] = ra,
            Ordering::Equal => {
                self.parent[rb] = ra;
                self.rank[ra] = self.rank[ra].saturating_add(1);
            }
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RouteQuote {
    pub hops: Vec<CycleHop>,
    pub amount_in: U256,
    pub amount_out: U256,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct SignedU512 {
    negative: bool,
    mag: U512,
}

impl SignedU512 {
    const ZERO: Self = Self {
        negative: false,
        mag: U512::ZERO,
    };

    fn from_u256(val: U256) -> Self {
        Self {
            negative: false,
            mag: val.to_u512(),
        }
    }

    fn canonical(negative: bool, mag: U512) -> Self {
        if mag.is_zero() {
            Self::ZERO
        } else {
            Self { negative, mag }
        }
    }

    fn is_positive(self) -> bool {
        !self.negative && !self.mag.is_zero()
    }

    fn diff(positive: U512, subtract: U512) -> Self {
        if positive >= subtract {
            Self::canonical(
                false,
                positive
                    .checked_sub(subtract)
                    .expect("positive >= subtract"),
            )
        } else {
            Self::canonical(
                true,
                subtract.checked_sub(positive).expect("subtract > positive"),
            )
        }
    }

    fn checked_add(self, rhs: Self) -> Option<Self> {
        if self.negative == rhs.negative {
            let mag = self.mag.checked_add(rhs.mag)?;
            Some(Self::canonical(self.negative, mag))
        } else if self.mag >= rhs.mag {
            let mag = self.mag.checked_sub(rhs.mag)?;
            Some(Self::canonical(self.negative, mag))
        } else {
            let mag = rhs.mag.checked_sub(self.mag)?;
            Some(Self::canonical(rhs.negative, mag))
        }
    }

    fn checked_sub(self, rhs: Self) -> Option<Self> {
        self.checked_add(Self::canonical(!rhs.negative, rhs.mag))
    }

    fn from_dec_str(s: &str) -> Result<Self, GraphArbError> {
        if s.is_empty() {
            return Err(GraphArbError::InvalidSignedInt("empty string".into()));
        }
        let (negative, digits) = if let Some(rest) = s.strip_prefix('-') {
            (true, rest)
        } else if let Some(rest) = s.strip_prefix('+') {
            (false, rest)
        } else {
            (false, s)
        };
        if digits.is_empty() {
            return Err(GraphArbError::InvalidSignedInt(format!(
                "missing digits in '{s}'"
            )));
        }
        let mut mag = U512::ZERO;
        for &byte in digits.as_bytes() {
            if !byte.is_ascii_digit() {
                return Err(GraphArbError::InvalidSignedInt(format!(
                    "non-digit character in '{s}'"
                )));
            }
            let x8 = mag
                .checked_shl(3)
                .ok_or_else(|| GraphArbError::InvalidSignedInt(format!("overflow in '{s}'")))?;
            let x2 = mag
                .checked_shl(1)
                .ok_or_else(|| GraphArbError::InvalidSignedInt(format!("overflow in '{s}'")))?;
            let x10 = x8
                .checked_add(x2)
                .ok_or_else(|| GraphArbError::InvalidSignedInt(format!("overflow in '{s}'")))?;
            mag = x10
                .checked_add(U512::from_u64(u64::from(byte - b'0')))
                .ok_or_else(|| GraphArbError::InvalidSignedInt(format!("overflow in '{s}'")))?;
        }
        Ok(Self::canonical(negative, mag))
    }

    fn to_dec_string(self) -> String {
        if self.mag.is_zero() {
            return String::from("0");
        }
        let mut cur = self.mag;
        let mut chunks: Vec<u64> = Vec::new();
        let base = U512::from_u64(1_000_000_000_000_000_000);
        while !cur.is_zero() {
            let (q, r) = div_rem_u512(cur, base).expect("base is non-zero");
            chunks.push(r.0[0]);
            cur = q;
        }
        let mut out = String::new();
        if self.negative {
            out.push('-');
        }
        if let Some(&top) = chunks.last() {
            out.push_str(&top.to_string());
        }
        for &chunk in chunks.iter().rev().skip(1) {
            use std::fmt::Write as _;
            let _ = write!(out, "{chunk:018}");
        }
        out
    }
}

impl Ord for SignedU512 {
    fn cmp(&self, other: &Self) -> Ordering {
        match (self.negative, other.negative) {
            (false, true) => Ordering::Greater,
            (true, false) => Ordering::Less,
            (false, false) => self.mag.cmp(&other.mag),
            (true, true) => other.mag.cmp(&self.mag),
        }
    }
}

impl PartialOrd for SignedU512 {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

const MAX_SUPPORTED_HOPS: usize = 4;
const EXACT_SIZING_MAX_SPAN: U256 = U256::from_u64(255);
const V2_SIZING_REFINEMENT_LIMIT: usize = 12;
const SPOT_UPPER_SAFETY_MULT: f64 = 1.000_001;

#[allow(clippy::cast_precision_loss)]
fn u256_to_f64_lossy(v: U256) -> f64 {
    const TWO_POW_64: f64 = 18_446_744_073_709_551_616.0;
    const TWO_POW_128: f64 = TWO_POW_64 * TWO_POW_64;
    const TWO_POW_192: f64 = TWO_POW_128 * TWO_POW_64;
    (v.0[0] as f64)
        + (v.0[1] as f64) * TWO_POW_64
        + (v.0[2] as f64) * TWO_POW_128
        + (v.0[3] as f64) * TWO_POW_192
}

fn edge_max_rate_upper(pool: &PoolState, zero_for_one: bool) -> f64 {
    let fee_mult = f64::from(FEE_PIPS_DENOM - pool.fee_pips) / f64::from(FEE_PIPS_DENOM);
    match pool.kind {
        PoolKind::AerodromeStable => f64::INFINITY,
        PoolKind::V2 => {
            let (Some(r0), Some(r1)) = (pool.reserve0, pool.reserve1) else {
                return f64::INFINITY;
            };
            let (rin, rout) = if zero_for_one { (r0, r1) } else { (r1, r0) };
            if rin.is_zero() || rout.is_zero() {
                return f64::INFINITY;
            }
            let rin_f64 = u256_to_f64_lossy(rin);
            let rout_f64 = u256_to_f64_lossy(rout);
            if !rin_f64.is_finite() || rin_f64 <= 0.0 || !rout_f64.is_finite() || rout_f64 <= 0.0 {
                return f64::INFINITY;
            }
            let val = (rout_f64 / rin_f64) * fee_mult * SPOT_UPPER_SAFETY_MULT;
            if !val.is_finite() || val <= 0.0 {
                f64::INFINITY
            } else {
                val
            }
        }
        PoolKind::V3 | PoolKind::Slipstream | PoolKind::V4 => {
            let Some(sqrt_p) = pool.sqrt_price_x96 else {
                return f64::INFINITY;
            };
            if sqrt_p.is_zero() {
                return f64::INFINITY;
            }
            let sp = u256_to_f64_lossy(sqrt_p) / 2.0_f64.powi(96);
            if !sp.is_finite() || sp <= 0.0 {
                return f64::INFINITY;
            }
            let sp2 = sp * sp;
            if !sp2.is_finite() || sp2 <= 0.0 {
                return f64::INFINITY;
            }
            let raw_rate = if zero_for_one { sp2 } else { 1.0 / sp2 };
            let val = raw_rate * fee_mult * SPOT_UPPER_SAFETY_MULT;
            if !val.is_finite() || val <= 0.0 {
                f64::INFINITY
            } else {
                val
            }
        }
    }
}

#[derive(Clone, Copy, Debug)]
struct IndexedEdge {
    to_token: usize,
    pool_idx: usize,
    zero_for_one: bool,
    max_rate_upper: f64,
}

#[derive(Clone, Copy, Debug, Default)]
struct IndexedStep {
    pool_idx: usize,
    zero_for_one: bool,
}

#[derive(Clone, Copy, Debug)]
struct EvaluatedIndexedPoint {
    amount_in: U256,
    amount_out: U256,
    net_profit: SignedU512,
}

#[derive(Debug, Default)]
struct IndexedTopology {
    tokens: Vec<String>,
    token_ids: HashMap<String, usize>,
    adj: Vec<Vec<IndexedEdge>>,
    pool_edges: Vec<(String, [(usize, usize); 2])>,
}

impl IndexedTopology {
    // Keep pool and adjacency order identical to the ascending pool map used by the scanner.
    fn add_pool(&mut self, pool: &PoolState) {
        let pool_idx = self.pool_edges.len();
        let t0 = self.intern_token(&pool.token0);
        let t1 = self.intern_token(&pool.token1);
        let positions = [(t0, self.adj[t0].len()), (t1, self.adj[t1].len())];
        self.adj[t0].push(IndexedEdge {
            to_token: t1,
            pool_idx,
            zero_for_one: true,
            max_rate_upper: edge_max_rate_upper(pool, true),
        });
        self.adj[t1].push(IndexedEdge {
            to_token: t0,
            pool_idx,
            zero_for_one: false,
            max_rate_upper: edge_max_rate_upper(pool, false),
        });
        self.pool_edges.push((pool.pool_id.clone(), positions));
    }

    fn intern_token(&mut self, token: &str) -> usize {
        if let Some(&id) = self.token_ids.get(token) {
            return id;
        }
        let id = self.tokens.len();
        self.tokens.push(token.to_owned());
        self.token_ids.insert(token.to_owned(), id);
        self.adj.push(Vec::new());
        id
    }

    fn refresh_rates(&mut self, pool: &PoolState) {
        let pool_index = self
            .pool_edges
            .binary_search_by(|(pool_id, _)| pool_id.cmp(&pool.pool_id))
            .expect("existing pool belongs to indexed topology");
        for (token_index, edge_index) in self.pool_edges[pool_index].1 {
            let edge = &mut self.adj[token_index][edge_index];
            edge.max_rate_upper = edge_max_rate_upper(pool, edge.zero_for_one);
        }
    }
}

struct IndexedGraph<'a> {
    chain_id: u64,
    pools: Vec<&'a PoolState>,
    topology: &'a IndexedTopology,
}

impl IndexedGraph<'_> {
    fn materialize_candidate(
        &self,
        base_id: usize,
        steps: &[IndexedStep],
        best: EvaluatedIndexedPoint,
        gas_cost_in_base: U256,
        l1_fee_in_base: U256,
    ) -> Result<CycleCandidate, GraphArbError> {
        let mut hops = Vec::with_capacity(steps.len());
        let mut cur_amount = best.amount_in;
        for step in steps {
            let pool = self.pools[step.pool_idx];
            let (amount_out, _) = pool.quote_exact_in_direction(step.zero_for_one, cur_amount)?;
            let (token_in, token_out) = if step.zero_for_one {
                (pool.token0.clone(), pool.token1.clone())
            } else {
                (pool.token1.clone(), pool.token0.clone())
            };
            hops.push(CycleHop {
                pool_id: pool.pool_id.clone(),
                kind: pool.kind,
                token_in,
                token_out,
                amount_in: cur_amount,
                amount_out,
            });
            cur_amount = amount_out;
        }
        let net_profit = best
            .net_profit
            .mag
            .to_u256()
            .expect("positive net_profit <= amount_out fits U256");
        Ok(CycleCandidate {
            chain_id: self.chain_id,
            base_token: self.topology.tokens[base_id].clone(),
            hops,
            optimal_amount_in: best.amount_in,
            amount_out: best.amount_out,
            gas_cost_in_base,
            l1_fee_in_base,
            net_profit,
        })
    }
}

#[derive(Default, Debug)]
pub struct PoolGraph {
    pools: BTreeMap<(u64, String), PoolState>,
    topology: OnceLock<BTreeMap<u64, IndexedTopology>>,
}

impl PoolGraph {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    pub fn upsert_pool(&mut self, pool: PoolState) -> Result<(), GraphArbError> {
        let normalized = pool.normalized_and_validated()?;
        let key = (normalized.chain_id, normalized.pool_id.clone());
        Self::validate_pool_update(self.pools.get(&key), &normalized)?;
        self.install_pool(key, normalized);
        Ok(())
    }

    /// Validate a sequence of observations before applying any of them.
    pub fn upsert_pools(&mut self, pools: Vec<PoolState>) -> Result<(), GraphArbError> {
        let mut pending = BTreeMap::new();
        for pool in pools {
            let normalized = pool.normalized_and_validated()?;
            let key = (normalized.chain_id, normalized.pool_id.clone());
            Self::validate_pool_update(
                pending.get(&key).or_else(|| self.pools.get(&key)),
                &normalized,
            )?;
            pending.insert(key, normalized);
        }
        for (key, pool) in pending {
            self.install_pool(key, pool);
        }
        Ok(())
    }

    fn validate_pool_update(
        existing: Option<&PoolState>,
        normalized: &PoolState,
    ) -> Result<(), GraphArbError> {
        if let Some(existing) = existing {
            if existing.block_number == normalized.block_number && existing != normalized {
                return Err(GraphArbError::ConflictingPoolSnapshot {
                    chain_id: normalized.chain_id,
                    pool_id: normalized.pool_id.clone(),
                    block_number: normalized.block_number,
                });
            }
            if normalized.block_number < existing.block_number {
                return Err(GraphArbError::InvalidPool(format!(
                    "stale pool snapshot for chain_id={} pool_id={}: block {} < {}",
                    normalized.chain_id,
                    normalized.pool_id,
                    normalized.block_number,
                    existing.block_number
                )));
            }
        }
        Ok(())
    }

    fn install_pool(&mut self, key: (u64, String), pool: PoolState) {
        let same_endpoints = self.pools.get(&key).is_some_and(|previous| {
            previous.token0 == pool.token0 && previous.token1 == pool.token1
        });
        if same_endpoints {
            if let Some(topologies) = self.topology.get_mut() {
                topologies
                    .get_mut(&pool.chain_id)
                    .expect("existing chain belongs to indexed topology")
                    .refresh_rates(&pool);
            }
        } else {
            self.topology.take();
        }
        self.pools.insert(key, pool);
    }

    fn indexed_topologies(&self) -> &BTreeMap<u64, IndexedTopology> {
        self.topology.get_or_init(|| {
            let mut indexes = BTreeMap::<u64, IndexedTopology>::new();
            for pool in self.pools.values() {
                indexes.entry(pool.chain_id).or_default().add_pool(pool);
            }
            indexes
        })
    }

    fn indexed_chain<'a>(
        &'a self,
        chain_id: u64,
        topology: &'a IndexedTopology,
    ) -> IndexedGraph<'a> {
        let pools = self
            .pools
            .range((chain_id, String::new())..)
            .map(|(_, pool)| pool)
            .take_while(|pool| pool.chain_id == chain_id)
            .collect();
        IndexedGraph {
            chain_id,
            pools,
            topology,
        }
    }

    #[must_use]
    pub fn len(&self) -> usize {
        self.pools.len()
    }

    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.pools.is_empty()
    }

    pub fn get_pool(&self, chain_id: u64, pool_id: &str) -> Option<&PoolState> {
        self.pools.get(&(chain_id, normalize_id(pool_id)))
    }

    pub fn quote_pool(
        &self,
        chain_id: u64,
        pool_id: &str,
        token_in: &str,
        amount_in: U256,
    ) -> Result<PoolQuoteOutput, GraphArbError> {
        let pool_key = normalize_id(pool_id);
        let pool =
            self.pools
                .get(&(chain_id, pool_key.clone()))
                .ok_or(GraphArbError::PoolNotFound {
                    chain_id,
                    pool_id: pool_key,
                })?;
        pool.quote_exact_in(token_in, amount_in)
    }

    pub fn quote_route(
        &self,
        route: &[RouteStep],
        amount_in: U256,
    ) -> Result<RouteQuote, GraphArbError> {
        if route.is_empty() {
            return Err(GraphArbError::EmptyRoute);
        }
        let mut cur_amount = amount_in;
        let mut expected_token = normalize_id(&route[0].token_in);
        let mut hops = Vec::with_capacity(route.len());

        for step in route {
            let step_token = normalize_id(&step.token_in);
            if step_token != expected_token {
                return Err(GraphArbError::RouteTokenMismatch {
                    expected: expected_token,
                    actual: step_token,
                });
            }
            let out = self.quote_pool(step.chain_id, &step.pool_id, &step_token, cur_amount)?;
            expected_token = out.token_out.clone();
            cur_amount = out.amount_out;
            hops.push(CycleHop {
                pool_id: out.pool_id,
                kind: out.kind,
                token_in: out.token_in,
                token_out: out.token_out,
                amount_in: out.amount_in,
                amount_out: out.amount_out,
            });
        }

        Ok(RouteQuote {
            hops,
            amount_in,
            amount_out: cur_amount,
        })
    }

    fn prepare_batch_routes<'a>(
        &self,
        routes: &'a [BatchRouteInput],
    ) -> Result<Vec<PreparedBatchRoute<'a>>, GraphArbError> {
        if routes.is_empty() {
            return Err(GraphArbError::InvalidBatch("routes cannot be empty".into()));
        }
        let mut seen_ids = HashSet::with_capacity(routes.len());
        let mut prepared = Vec::with_capacity(routes.len());
        for route in routes {
            let route_id_key = route.route_id.trim();
            if route_id_key.is_empty() {
                return Err(GraphArbError::InvalidBatch(
                    "route_id cannot be empty".into(),
                ));
            }
            if !seen_ids.insert(route_id_key.to_owned()) {
                return Err(GraphArbError::InvalidBatch(format!(
                    "duplicate route_id: {}",
                    route.route_id
                )));
            }
            let anchor_token = normalize_id(&route.anchor_token);
            if anchor_token.is_empty() {
                return Err(GraphArbError::InvalidBatch(format!(
                    "anchor_token cannot be empty for route {}",
                    route.route_id
                )));
            }
            if route.steps.is_empty() {
                return Err(GraphArbError::EmptyRoute);
            }
            if route.amount_in.is_zero() {
                return Err(GraphArbError::InvalidBatch(format!(
                    "amount_in must be > 0 for route {}",
                    route.route_id
                )));
            }
            let min_net = SignedU512::from_dec_str(&route.min_net_in_anchor)?;
            let mut expected_token = anchor_token.clone();
            let mut steps = Vec::with_capacity(route.steps.len());
            let mut seen_pools = HashSet::with_capacity(route.steps.len());
            let mut distinct_pools = Vec::with_capacity(route.steps.len());
            for step in &route.steps {
                if step.chain_id == 0 {
                    return Err(GraphArbError::InvalidBatch(format!(
                        "chain_id must be > 0 for route {}",
                        route.route_id
                    )));
                }
                let pool_id = normalize_id(&step.pool_id);
                let token_in = normalize_id(&step.token_in);
                if pool_id.is_empty() || token_in.is_empty() {
                    return Err(GraphArbError::InvalidBatch(format!(
                        "pool_id and token_in must be non-empty for route {}",
                        route.route_id
                    )));
                }
                if token_in != expected_token {
                    return Err(GraphArbError::RouteTokenMismatch {
                        expected: expected_token,
                        actual: token_in,
                    });
                }
                let key = (step.chain_id, pool_id.clone());
                let pool = self.pools.get(&key).ok_or(GraphArbError::PoolNotFound {
                    chain_id: step.chain_id,
                    pool_id,
                })?;
                let (_, _, token_out) = pool.resolve_token_direction(&token_in)?;
                expected_token = token_out;
                if seen_pools.insert(key.clone()) {
                    distinct_pools.push(key.clone());
                }
                steps.push(PreparedRouteStep { key, token_in });
            }
            if expected_token != anchor_token {
                return Err(GraphArbError::RouteTokenMismatch {
                    expected: anchor_token,
                    actual: expected_token,
                });
            }
            prepared.push(PreparedBatchRoute {
                input: route,
                steps,
                distinct_pools,
                min_net,
            });
        }
        Ok(prepared)
    }

    fn eval_prepared_route(
        &self,
        route: &PreparedBatchRoute<'_>,
        working_pools: &HashMap<(u64, String), PoolState>,
        warm_set: &HashSet<(u64, String)>,
        executed_so_far: usize,
    ) -> Result<EvaluatedRouteStep, GraphArbError> {
        let mut warm_pools_reused = 0usize;
        let mut cold_pools_touched = 0usize;
        for pool_key in &route.distinct_pools {
            if warm_set.contains(pool_key) {
                warm_pools_reused += 1;
            } else {
                cold_pools_touched += 1;
            }
        }
        let warm_discount = mul_u256_to_u512(
            U256::from_u64(warm_pools_reused as u64),
            route.input.warm_pool_discount_in_anchor,
        );
        let amortization = if executed_so_far > 0 {
            route.input.base_tx_amortization_in_anchor.to_u512()
        } else {
            U512::ZERO
        };
        let total_discount = warm_discount
            .checked_add(amortization)
            .ok_or(GraphArbError::Overflow)?;
        let effective_cost = route
            .input
            .gas_cost_in_anchor
            .to_u512()
            .checked_sub(total_discount)
            .unwrap_or(U512::ZERO)
            .to_u256()
            .expect("effective_cost <= gas_cost_in_anchor fits U256");

        let mut staged: HashMap<(u64, String), PoolState> = HashMap::new();
        let mut hops = Vec::with_capacity(route.steps.len());
        let mut cur_amount = route.input.amount_in;
        for (hop_idx, step) in route.steps.iter().enumerate() {
            let pool = staged
                .get(&step.key)
                .or_else(|| working_pools.get(&step.key))
                .or_else(|| self.pools.get(&step.key))
                .expect("validated pool exists in graph");
            match pool.apply_exact_in(&step.token_in, cur_amount) {
                Ok((updated_pool, quote_out)) => {
                    staged.insert(step.key.clone(), updated_pool);
                    cur_amount = quote_out.amount_out;
                    hops.push(CycleHop {
                        pool_id: quote_out.pool_id,
                        kind: quote_out.kind,
                        token_in: quote_out.token_in,
                        token_out: quote_out.token_out,
                        amount_in: quote_out.amount_in,
                        amount_out: quote_out.amount_out,
                    });
                }
                Err(_) => {
                    let net =
                        SignedU512::diff(U512::ZERO, route.input.failure_cost_in_anchor.to_u512());
                    return Ok(EvaluatedRouteStep {
                        outcome: BatchRouteOutcome {
                            route_id: route.input.route_id.clone(),
                            status: STATUS_REVERTED.to_string(),
                            hops,
                            amount_in: route.input.amount_in,
                            amount_out: U256::ZERO,
                            gross_profit_signed: "0".to_string(),
                            effective_cost: route.input.failure_cost_in_anchor,
                            net_profit_signed: net.to_dec_string(),
                            failure_hop: Some(hop_idx),
                            cold_pools_touched,
                            warm_pools_reused,
                        },
                        net,
                        staged: HashMap::new(),
                    });
                }
            }
        }

        let gross = SignedU512::diff(cur_amount.to_u512(), route.input.amount_in.to_u512());
        let net = gross
            .checked_sub(SignedU512::from_u256(effective_cost))
            .ok_or(GraphArbError::Overflow)?;
        let status = if net >= route.min_net {
            STATUS_EXECUTED
        } else {
            STATUS_BELOW_MIN_NET
        };
        let keep_staged = if status == STATUS_EXECUTED {
            staged
        } else {
            HashMap::new()
        };
        Ok(EvaluatedRouteStep {
            outcome: BatchRouteOutcome {
                route_id: route.input.route_id.clone(),
                status: status.to_string(),
                hops,
                amount_in: route.input.amount_in,
                amount_out: cur_amount,
                gross_profit_signed: gross.to_dec_string(),
                effective_cost,
                net_profit_signed: net.to_dec_string(),
                failure_hop: None,
                cold_pools_touched,
                warm_pools_reused,
            },
            net,
            staged: keep_staged,
        })
    }

    pub fn simulate_route_batch(
        &self,
        routes: &[BatchRouteInput],
    ) -> Result<BatchSimulationReport, GraphArbError> {
        let start = Instant::now();
        let prepared = self.prepare_batch_routes(routes)?;
        let empty_pools: HashMap<(u64, String), PoolState> = HashMap::new();
        let empty_warm: HashSet<(u64, String)> = HashSet::new();

        let mut working_pools: HashMap<(u64, String), PoolState> = HashMap::new();
        let mut warm_set: HashSet<(u64, String)> = HashSet::new();
        let mut ordered_outcomes = Vec::with_capacity(prepared.len());
        let mut independent_outcomes = Vec::with_capacity(prepared.len());
        let mut ordered_total_net = SignedU512::ZERO;
        let mut independent_total_net = SignedU512::ZERO;
        let mut ordered_executed_count = 0usize;
        let mut warm_pools_reused_total = 0usize;

        for route in &prepared {
            let ord_step =
                self.eval_prepared_route(route, &working_pools, &warm_set, ordered_executed_count)?;
            match ord_step.outcome.status.as_str() {
                STATUS_EXECUTED => {
                    for (k, v) in ord_step.staged {
                        working_pools.insert(k, v);
                    }
                    for pool_key in &route.distinct_pools {
                        warm_set.insert(pool_key.clone());
                    }
                    ordered_executed_count += 1;
                    warm_pools_reused_total += ord_step.outcome.warm_pools_reused;
                    ordered_total_net = ordered_total_net
                        .checked_add(ord_step.net)
                        .ok_or(GraphArbError::Overflow)?;
                }
                STATUS_REVERTED => {
                    ordered_total_net = ordered_total_net
                        .checked_add(ord_step.net)
                        .ok_or(GraphArbError::Overflow)?;
                }
                STATUS_BELOW_MIN_NET => {}
                _ => unreachable!("status is one of executed/reverted/below_min_net"),
            }
            ordered_outcomes.push(ord_step.outcome);

            let ind_step = self.eval_prepared_route(route, &empty_pools, &empty_warm, 0)?;
            if matches!(
                ind_step.outcome.status.as_str(),
                STATUS_EXECUTED | STATUS_REVERTED
            ) {
                independent_total_net = independent_total_net
                    .checked_add(ind_step.net)
                    .ok_or(GraphArbError::Overflow)?;
            }
            independent_outcomes.push(ind_step.outcome);
        }

        let elapsed_ns = u64::try_from(start.elapsed().as_nanos()).unwrap_or(u64::MAX);
        Ok(BatchSimulationReport {
            ordered_outcomes,
            independent_outcomes,
            ordered_total_net_signed: ordered_total_net.to_dec_string(),
            independent_total_net_signed: independent_total_net.to_dec_string(),
            ordered_executed_count,
            warm_pools_reused_total,
            elapsed_ns,
        })
    }

    pub fn optimize_combo_routes(
        &self,
        candidates: &[BatchRouteInput],
        options: &ComboOptimizeOptions,
    ) -> Result<ComboOptimizeReport, GraphArbError> {
        let start = Instant::now();
        if !(1..=MAX_COMBO_BUNDLE_SIZE).contains(&options.max_bundle_size) {
            return Err(GraphArbError::InvalidBatch(format!(
                "max_bundle_size must be in 1..={MAX_COMBO_BUNDLE_SIZE}, got {}",
                options.max_bundle_size
            )));
        }
        if !(1..=MAX_COMBO_BEAM_WIDTH).contains(&options.beam_width) {
            return Err(GraphArbError::InvalidBatch(format!(
                "beam_width must be in 1..={MAX_COMBO_BEAM_WIDTH}, got {}",
                options.beam_width
            )));
        }
        if !(1..=MAX_COMBO_EVALS).contains(&options.max_evals) {
            return Err(GraphArbError::InvalidBatch(format!(
                "max_evals must be in 1..={MAX_COMBO_EVALS}, got {}",
                options.max_evals
            )));
        }

        let prepared = self.prepare_batch_routes(candidates)?;
        let empty_pools: HashMap<(u64, String), PoolState> = HashMap::new();
        let empty_warm: HashSet<(u64, String)> = HashSet::new();
        let min_marginal_u512 = options.min_marginal_net.to_u512();

        let mut standalone = Vec::with_capacity(prepared.len());
        let mut best_standalone_idx: Option<usize> = None;
        let mut best_standalone_net = SignedU512::ZERO;
        for (idx, route) in prepared.iter().enumerate() {
            let eval = self.eval_prepared_route(route, &empty_pools, &empty_warm, 0)?;
            if eval.outcome.status == STATUS_EXECUTED
                && eval.net.is_positive()
                && (best_standalone_idx.is_none() || eval.net > best_standalone_net)
            {
                best_standalone_idx = Some(idx);
                best_standalone_net = eval.net;
            }
            standalone.push(eval);
        }

        let mut dsu = UnionFind::new(prepared.len());
        let mut pool_owner: HashMap<(u64, String), usize> = HashMap::new();
        for (idx, route) in prepared.iter().enumerate() {
            for pool_key in &route.distinct_pools {
                if let Some(&owner) = pool_owner.get(pool_key) {
                    dsu.union(owner, idx);
                } else {
                    pool_owner.insert(pool_key.clone(), idx);
                }
            }
        }
        let mut component_map: BTreeMap<usize, Vec<usize>> = BTreeMap::new();
        for idx in 0..prepared.len() {
            let root = dsu.find(idx);
            component_map.entry(root).or_default().push(idx);
        }
        let conflict_component_count = component_map.len();

        let mut evals_used = 0usize;
        let mut selected_indices: Vec<usize> = Vec::new();

        #[derive(Clone)]
        struct BeamState {
            route_indices: Vec<usize>,
            working_pools: HashMap<(u64, String), PoolState>,
            warm_set: HashSet<(u64, String)>,
            total_net: SignedU512,
        }

        for mut comp_routes in component_map.into_values() {
            comp_routes.sort_by(|&a, &b| standalone[b].net.cmp(&standalone[a].net).then(a.cmp(&b)));

            let mut best_bundle: Vec<usize> = Vec::new();
            let mut best_bundle_net = SignedU512::ZERO;
            for &idx in &comp_routes {
                if standalone[idx].outcome.status == STATUS_EXECUTED
                    && standalone[idx].net.is_positive()
                    && (best_bundle.is_empty() || standalone[idx].net > best_bundle_net)
                {
                    best_bundle = vec![idx];
                    best_bundle_net = standalone[idx].net;
                }
            }

            if options.max_bundle_size == 2 {
                for &i in &comp_routes {
                    if standalone[i].outcome.status != STATUS_EXECUTED {
                        continue;
                    }
                    if !options.allow_conditional_negative_standalone
                        && !standalone[i].net.is_positive()
                    {
                        continue;
                    }
                    let mut warm_after_i: HashSet<(u64, String)> = HashSet::new();
                    for pool_key in &prepared[i].distinct_pools {
                        warm_after_i.insert(pool_key.clone());
                    }
                    for &j in &comp_routes {
                        if i == j {
                            continue;
                        }
                        if evals_used >= options.max_evals {
                            break;
                        }
                        let j_standalone_positive = standalone[j].outcome.status == STATUS_EXECUTED
                            && standalone[j].net.is_positive();
                        if !j_standalone_positive && !options.allow_conditional_negative_standalone
                        {
                            continue;
                        }
                        evals_used += 1;
                        let step_j = self.eval_prepared_route(
                            &prepared[j],
                            &standalone[i].staged,
                            &warm_after_i,
                            1,
                        )?;
                        if step_j.outcome.status != STATUS_EXECUTED {
                            continue;
                        }
                        let marginal = step_j.net;
                        if !marginal.is_positive() || marginal.mag < min_marginal_u512 {
                            continue;
                        }
                        let total_net = standalone[i]
                            .net
                            .checked_add(marginal)
                            .ok_or(GraphArbError::Overflow)?;
                        if total_net.is_positive()
                            && (best_bundle.is_empty()
                                || total_net > best_bundle_net
                                || (total_net == best_bundle_net
                                    && [i, j].as_slice() < best_bundle.as_slice()))
                        {
                            best_bundle = vec![i, j];
                            best_bundle_net = total_net;
                        }
                    }
                    if evals_used >= options.max_evals {
                        break;
                    }
                }
            } else if options.max_bundle_size > 2 {
                let mut beam: Vec<BeamState> = Vec::new();
                for &idx in &comp_routes {
                    if standalone[idx].outcome.status != STATUS_EXECUTED {
                        continue;
                    }
                    if !options.allow_conditional_negative_standalone
                        && !standalone[idx].net.is_positive()
                    {
                        continue;
                    }
                    let mut warm_set: HashSet<(u64, String)> = HashSet::new();
                    for pool_key in &prepared[idx].distinct_pools {
                        warm_set.insert(pool_key.clone());
                    }
                    beam.push(BeamState {
                        route_indices: vec![idx],
                        working_pools: standalone[idx].staged.clone(),
                        warm_set,
                        total_net: standalone[idx].net,
                    });
                    if beam.len() >= options.beam_width {
                        break;
                    }
                }

                for _depth in 2..=options.max_bundle_size {
                    if evals_used >= options.max_evals || beam.is_empty() {
                        break;
                    }
                    let mut next_beam: Vec<BeamState> = Vec::new();
                    for state in &beam {
                        for &cand_idx in &comp_routes {
                            if evals_used >= options.max_evals {
                                break;
                            }
                            if state.route_indices.contains(&cand_idx) {
                                continue;
                            }
                            let standalone_pos = standalone[cand_idx].outcome.status
                                == STATUS_EXECUTED
                                && standalone[cand_idx].net.is_positive();
                            if !standalone_pos {
                                if !options.allow_conditional_negative_standalone {
                                    continue;
                                }
                                let shares_pool = prepared[cand_idx]
                                    .distinct_pools
                                    .iter()
                                    .any(|p| state.warm_set.contains(p));
                                if !shares_pool {
                                    continue;
                                }
                            }
                            evals_used += 1;
                            let step = self.eval_prepared_route(
                                &prepared[cand_idx],
                                &state.working_pools,
                                &state.warm_set,
                                state.route_indices.len(),
                            )?;
                            if step.outcome.status != STATUS_EXECUTED {
                                continue;
                            }
                            let marginal = step.net;
                            if !marginal.is_positive() || marginal.mag < min_marginal_u512 {
                                continue;
                            }
                            let total_net = state
                                .total_net
                                .checked_add(marginal)
                                .ok_or(GraphArbError::Overflow)?;
                            let mut next_indices = state.route_indices.clone();
                            next_indices.push(cand_idx);
                            let mut next_pools = state.working_pools.clone();
                            for (k, v) in step.staged {
                                next_pools.insert(k, v);
                            }
                            let mut next_warm = state.warm_set.clone();
                            for pool_key in &prepared[cand_idx].distinct_pools {
                                next_warm.insert(pool_key.clone());
                            }
                            if total_net.is_positive()
                                && (best_bundle.is_empty()
                                    || total_net > best_bundle_net
                                    || (total_net == best_bundle_net
                                        && next_indices.as_slice() < best_bundle.as_slice()))
                            {
                                best_bundle = next_indices.clone();
                                best_bundle_net = total_net;
                            }
                            next_beam.push(BeamState {
                                route_indices: next_indices,
                                working_pools: next_pools,
                                warm_set: next_warm,
                                total_net,
                            });
                        }
                        if evals_used >= options.max_evals {
                            break;
                        }
                    }
                    next_beam.sort_by(|a, b| {
                        b.total_net
                            .cmp(&a.total_net)
                            .then_with(|| a.route_indices.cmp(&b.route_indices))
                    });
                    next_beam.truncate(options.beam_width);
                    beam = next_beam;
                }
            }

            selected_indices.extend(best_bundle);
        }

        let selected_inputs: Vec<BatchRouteInput> = selected_indices
            .iter()
            .map(|&idx| candidates[idx].clone())
            .collect();
        let selected_route_ids: Vec<String> =
            selected_inputs.iter().map(|r| r.route_id.clone()).collect();
        let ordered_report = if selected_inputs.is_empty() {
            BatchSimulationReport {
                ordered_outcomes: Vec::new(),
                independent_outcomes: Vec::new(),
                ordered_total_net_signed: "0".to_string(),
                independent_total_net_signed: "0".to_string(),
                ordered_executed_count: 0,
                warm_pools_reused_total: 0,
                elapsed_ns: 0,
            }
        } else {
            self.simulate_route_batch(&selected_inputs)?
        };
        let ordered_total_net = SignedU512::from_dec_str(&ordered_report.ordered_total_net_signed)?;
        let incremental_net = ordered_total_net
            .checked_sub(best_standalone_net)
            .ok_or(GraphArbError::Overflow)?;
        let best_standalone_route_id =
            best_standalone_idx.map(|idx| candidates[idx].route_id.clone());
        let elapsed_ns = u64::try_from(start.elapsed().as_nanos()).unwrap_or(u64::MAX);

        Ok(ComboOptimizeReport {
            selected_route_ids,
            ordered_report,
            best_standalone_route_id,
            best_standalone_net_signed: best_standalone_net.to_dec_string(),
            incremental_net_signed: incremental_net.to_dec_string(),
            conflict_component_count,
            evals_used,
            elapsed_ns,
        })
    }

    /// Enumerates simple 2-hop to 4-hop cycles starting & ending at each `base_token`.
    /// Reports amount ranges that may contain a qualifying or better net result.
    #[allow(clippy::too_many_arguments)]
    pub fn scan_cycles(
        &self,
        base_tokens: &[String],
        max_hops: usize,
        min_amount_in: U256,
        max_amount_in: U256,
        gas_cost_in_base: U256,
        l1_fee_in_base: U256,
        min_net_profit: U256,
    ) -> Result<CycleScanReport, GraphArbError> {
        self.scan_cycles_with_options(
            base_tokens,
            max_hops,
            min_amount_in,
            max_amount_in,
            gas_cost_in_base,
            l1_fee_in_base,
            min_net_profit,
            &ScanCyclesOptions::default(),
        )
    }

    /// Enumerates simple 2-hop to 4-hop cycles with configurable per-hop/pool-kind gas,
    /// cross-base canonical deduplication, and `changed_pools` incremental filtering.
    #[allow(clippy::too_many_arguments)]
    pub fn scan_cycles_with_options(
        &self,
        base_tokens: &[String],
        max_hops: usize,
        min_amount_in: U256,
        max_amount_in: U256,
        gas_cost_in_base: U256,
        l1_fee_in_base: U256,
        min_net_profit: U256,
        options: &ScanCyclesOptions,
    ) -> Result<CycleScanReport, GraphArbError> {
        let start = Instant::now();
        let scan = ValidatedScan::new(
            base_tokens,
            max_hops,
            min_amount_in,
            max_amount_in,
            gas_cost_in_base,
            l1_fee_in_base,
            min_net_profit,
            options,
        )?;
        let mut outcome = IndexedScanOutcome::default();
        for (&chain_id, topology) in self.indexed_topologies() {
            let graph = self.indexed_chain(chain_id, topology);
            scan_indexed_chain(&graph, &scan, &mut outcome)?;
        }
        let mut report = outcome.into_report(options.deduplicate_cycles);
        report.elapsed_ns = u64::try_from(start.elapsed().as_nanos()).unwrap_or(u64::MAX);
        Ok(report)
    }

    /// Scan multiple independent requests over one pool snapshot.
    ///
    /// Reports follow request order. Each `elapsed_ns` covers the same batch
    /// wall time, including shared graph preparation. Costs and candidate
    /// deduplication apply within each request.
    pub fn scan_cycles_batch(
        &self,
        requests: &[CycleScanRequest],
    ) -> Result<Vec<CycleScanReport>, GraphArbError> {
        let start = Instant::now();
        let mut scans = Vec::with_capacity(requests.len());
        for request in requests {
            let scan = ValidatedScan::new(
                &request.base_tokens,
                request.max_hops,
                request.min_amount_in,
                request.max_amount_in,
                request.gas_cost_in_base,
                request.l1_fee_in_base,
                request.min_net_profit,
                &request.options,
            )?;
            scans.push((scan, IndexedScanOutcome::default()));
        }
        if scans.is_empty() {
            return Ok(Vec::new());
        }
        for (&chain_id, topology) in self.indexed_topologies() {
            let graph = self.indexed_chain(chain_id, topology);
            for (scan, outcome) in &mut scans {
                scan_indexed_chain(&graph, scan, outcome)?;
            }
        }
        let mut reports: Vec<_> = scans
            .into_iter()
            .map(|(scan, outcome)| outcome.into_report(scan.options.deduplicate_cycles))
            .collect();
        let elapsed_ns = u64::try_from(start.elapsed().as_nanos()).unwrap_or(u64::MAX);
        for report in &mut reports {
            report.elapsed_ns = elapsed_ns;
        }
        Ok(reports)
    }
}

#[derive(Clone, Debug)]
pub struct CycleScanRequest {
    pub base_tokens: Vec<String>,
    pub max_hops: usize,
    pub min_amount_in: U256,
    pub max_amount_in: U256,
    pub gas_cost_in_base: U256,
    pub l1_fee_in_base: U256,
    pub min_net_profit: U256,
    pub options: ScanCyclesOptions,
}

struct ValidatedScan<'a> {
    normalized_bases: BTreeSet<String>,
    changed_pool_set: Option<BTreeSet<String>>,
    max_hops: usize,
    min_amount_in: U256,
    max_amount_in: U256,
    gas_cost_in_base: U256,
    l1_fee_in_base: U256,
    min_profit_u512: U512,
    options: &'a ScanCyclesOptions,
}

impl<'a> ValidatedScan<'a> {
    #[allow(clippy::too_many_arguments)]
    fn new(
        base_tokens: &[String],
        max_hops: usize,
        min_amount_in: U256,
        max_amount_in: U256,
        gas_cost_in_base: U256,
        l1_fee_in_base: U256,
        min_net_profit: U256,
        options: &'a ScanCyclesOptions,
    ) -> Result<Self, GraphArbError> {
        if base_tokens.is_empty() {
            return Err(GraphArbError::EmptyBaseTokens);
        }
        if !(2..=MAX_SUPPORTED_HOPS).contains(&max_hops) {
            return Err(GraphArbError::InvalidMaxHops(max_hops));
        }
        if min_amount_in.is_zero() || min_amount_in > max_amount_in {
            return Err(GraphArbError::InvalidAmountBounds);
        }

        let normalized_bases: BTreeSet<String> =
            base_tokens.iter().map(|t| normalize_id(t)).collect();
        if normalized_bases.iter().any(String::is_empty) {
            return Err(GraphArbError::EmptyBaseTokens);
        }

        let changed_pool_set: Option<BTreeSet<String>> = options.changed_pools.as_ref().map(|ps| {
            ps.iter()
                .map(|p| normalize_id(p))
                .filter(|p| !p.is_empty())
                .collect()
        });
        Ok(Self {
            normalized_bases,
            changed_pool_set,
            max_hops,
            min_amount_in,
            max_amount_in,
            gas_cost_in_base,
            l1_fee_in_base,
            min_profit_u512: min_net_profit.to_u512(),
            options,
        })
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScanCyclesOptions {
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

impl ScanCyclesOptions {
    #[must_use]
    pub fn hop_gas_for_kind(&self, kind: PoolKind) -> U256 {
        match kind {
            PoolKind::V2 | PoolKind::AerodromeStable => self
                .v2_hop_gas_cost_in_base
                .unwrap_or(self.per_hop_gas_cost_in_base),
            PoolKind::V3 | PoolKind::Slipstream | PoolKind::V4 => self
                .cl_hop_gas_cost_in_base
                .unwrap_or(self.per_hop_gas_cost_in_base),
        }
    }

    fn cycle_gas_cost(
        &self,
        base_gas_cost: U256,
        graph: &IndexedGraph<'_>,
        steps: &[IndexedStep],
    ) -> U256 {
        let mut total = base_gas_cost;
        for step in steps {
            let hop_gas = self.hop_gas_for_kind(graph.pools[step.pool_idx].kind);
            total = total.checked_add(hop_gas).unwrap_or(U256::MAX);
        }
        total
    }
}

type CanonicalHopKey = (String, String, String);

fn canonical_hop_rotation(hops: &[CycleHop]) -> Vec<CanonicalHopKey> {
    let n = hops.len();
    if n == 0 {
        return Vec::new();
    }
    let directed: Vec<CanonicalHopKey> = hops
        .iter()
        .map(|h| (h.pool_id.clone(), h.token_in.clone(), h.token_out.clone()))
        .collect();
    let mut best_offset = 0usize;
    for offset in 1..n {
        for idx in 0..n {
            let cand = &directed[(offset + idx) % n];
            let best = &directed[(best_offset + idx) % n];
            match cand.cmp(best) {
                Ordering::Less => {
                    best_offset = offset;
                    break;
                }
                Ordering::Greater => break,
                Ordering::Equal => {}
            }
        }
    }
    let mut rotated = Vec::with_capacity(n);
    for idx in 0..n {
        rotated.push(directed[(best_offset + idx) % n].clone());
    }
    rotated
}

fn deduplicate_cycle_candidates(candidates: Vec<CycleCandidate>) -> Vec<CycleCandidate> {
    let mut best_by_rotation: BTreeMap<(u64, Vec<CanonicalHopKey>), CycleCandidate> =
        BTreeMap::new();
    for cand in candidates {
        let key = (cand.chain_id, canonical_hop_rotation(&cand.hops));
        match best_by_rotation.get(&key) {
            Some(prev) => {
                let better = match cand.net_profit.cmp(&prev.net_profit) {
                    Ordering::Greater => true,
                    Ordering::Less => false,
                    Ordering::Equal => cand.base_token < prev.base_token,
                };
                if better {
                    best_by_rotation.insert(key, cand);
                }
            }
            None => {
                best_by_rotation.insert(key, cand);
            }
        }
    }
    best_by_rotation.into_values().collect()
}

struct IndexedScanParams<'a> {
    max_hops: usize,
    min_amount_in: U256,
    max_amount_in: U256,
    base_gas_cost_in_base: U256,
    l1_fee_in_base: U256,
    min_profit_u512: U512,
    options: &'a ScanCyclesOptions,
    base_rank_by_token: Option<&'a [Option<usize>]>,
    pool_changed: Option<&'a [bool]>,
}

#[derive(Default)]
struct IndexedScanOutcome {
    candidates: Vec<CycleCandidate>,
    cycles_evaluated: usize,
    sizing_residuals: Vec<CycleSizingResidual>,
}

impl IndexedScanOutcome {
    fn into_report(mut self, deduplicate_cycles: bool) -> CycleScanReport {
        if deduplicate_cycles && self.candidates.len() > 1 {
            self.candidates = deduplicate_cycle_candidates(self.candidates);
        }
        self.candidates.sort_by(|a, b| {
            b.net_profit
                .cmp(&a.net_profit)
                .then_with(|| a.chain_id.cmp(&b.chain_id))
                .then_with(|| a.base_token.cmp(&b.base_token))
                .then_with(|| a.hops.len().cmp(&b.hops.len()))
        });
        CycleScanReport {
            candidates: self.candidates,
            cycles_evaluated: self.cycles_evaluated,
            elapsed_ns: 0,
            sizing_residuals: self.sizing_residuals,
        }
    }
}

fn scan_indexed_chain(
    graph: &IndexedGraph<'_>,
    scan: &ValidatedScan<'_>,
    outcome: &mut IndexedScanOutcome,
) -> Result<(), GraphArbError> {
    let token_ids = &graph.topology.token_ids;
    let base_rank_vec: Option<Vec<Option<usize>>> = if scan.options.deduplicate_cycles {
        let mut ranks = vec![None; graph.topology.tokens.len()];
        for (rank, base) in scan.normalized_bases.iter().enumerate() {
            if let Some(&id) = token_ids.get(base) {
                ranks[id] = Some(rank);
            }
        }
        Some(ranks)
    } else {
        None
    };

    let pool_changed_vec: Option<Vec<bool>> = scan.changed_pool_set.as_ref().map(|set| {
        graph
            .pools
            .iter()
            .map(|pool| set.contains(&pool.pool_id))
            .collect()
    });

    let params = IndexedScanParams {
        max_hops: scan.max_hops,
        min_amount_in: scan.min_amount_in,
        max_amount_in: scan.max_amount_in,
        base_gas_cost_in_base: scan.gas_cost_in_base,
        l1_fee_in_base: scan.l1_fee_in_base,
        min_profit_u512: scan.min_profit_u512,
        options: scan.options,
        base_rank_by_token: base_rank_vec.as_deref(),
        pool_changed: pool_changed_vec.as_deref(),
    };

    for (base_rank, base) in scan.normalized_bases.iter().enumerate() {
        let Some(&base_id) = token_ids.get(base) else {
            continue;
        };
        let mut visited_tokens = [0usize; MAX_SUPPORTED_HOPS];
        visited_tokens[0] = base_id;
        let mut used_pools = [0usize; MAX_SUPPORTED_HOPS];
        let mut current_steps = [IndexedStep::default(); MAX_SUPPORTED_HOPS];

        enumerate_indexed_cycles(
            graph,
            base_id,
            base_rank,
            base_id,
            0,
            1,
            1.0_f64,
            false,
            &mut visited_tokens,
            &mut used_pools,
            &mut current_steps,
            &params,
            outcome,
        )?;
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn enumerate_indexed_cycles(
    graph: &IndexedGraph<'_>,
    base_id: usize,
    base_rank: usize,
    current_token: usize,
    depth: usize,
    visited_len: usize,
    running_upper_rate: f64,
    touched_changed_pool: bool,
    visited_tokens: &mut [usize; MAX_SUPPORTED_HOPS],
    used_pools: &mut [usize; MAX_SUPPORTED_HOPS],
    current_steps: &mut [IndexedStep; MAX_SUPPORTED_HOPS],
    params: &IndexedScanParams<'_>,
    outcome: &mut IndexedScanOutcome,
) -> Result<(), GraphArbError> {
    let edges = &graph.topology.adj[current_token];
    let next_depth = depth + 1;
    for &edge in edges {
        if used_pools[..depth].contains(&edge.pool_idx) {
            continue;
        }
        let next_touched = params
            .pool_changed
            .is_none_or(|mask| touched_changed_pool || mask[edge.pool_idx]);
        if edge.to_token == base_id {
            if next_depth >= 2 {
                if !next_touched {
                    continue;
                }
                current_steps[depth] = IndexedStep {
                    pool_idx: edge.pool_idx,
                    zero_for_one: edge.zero_for_one,
                };
                outcome.cycles_evaluated += 1;
                let cycle_upper = running_upper_rate * edge.max_rate_upper;
                if cycle_upper > 0.0 && cycle_upper.is_finite() && cycle_upper <= 1.0 {
                    continue;
                }
                let cycle_steps = &current_steps[..next_depth];
                let cycle_gas_cost =
                    params
                        .options
                        .cycle_gas_cost(params.base_gas_cost_in_base, graph, cycle_steps);
                let cycle_total_gas = cycle_gas_cost
                    .to_u512()
                    .checked_add(params.l1_fee_in_base.to_u512())
                    .expect("sum of two U256 values fits U512");
                let sizing = size_indexed_cycle(
                    graph,
                    cycle_steps,
                    params.min_amount_in,
                    params.max_amount_in,
                    cycle_total_gas,
                    params.min_profit_u512,
                );
                if let Some(best) = sizing.best {
                    outcome.candidates.push(graph.materialize_candidate(
                        base_id,
                        cycle_steps,
                        best,
                        cycle_gas_cost,
                        params.l1_fee_in_base,
                    )?);
                }
                if let Some((min_amount_in, max_amount_in, net_profit_upper)) = sizing.residual {
                    outcome.sizing_residuals.push(CycleSizingResidual {
                        chain_id: graph.chain_id,
                        base_token: graph.topology.tokens[base_id].clone(),
                        pool_ids: cycle_steps
                            .iter()
                            .map(|step| graph.pools[step.pool_idx].pool_id.clone())
                            .collect(),
                        min_amount_in,
                        max_amount_in,
                        net_profit_upper,
                    });
                }
            }
            continue;
        }
        if next_depth >= params.max_hops || visited_tokens[..visited_len].contains(&edge.to_token) {
            continue;
        }
        if let Some(ranks) = params.base_rank_by_token
            && let Some(target_rank) = ranks[edge.to_token]
            && target_rank < base_rank
        {
            continue;
        }
        visited_tokens[visited_len] = edge.to_token;
        used_pools[depth] = edge.pool_idx;
        current_steps[depth] = IndexedStep {
            pool_idx: edge.pool_idx,
            zero_for_one: edge.zero_for_one,
        };

        enumerate_indexed_cycles(
            graph,
            base_id,
            base_rank,
            edge.to_token,
            next_depth,
            visited_len + 1,
            running_upper_rate * edge.max_rate_upper,
            next_touched,
            visited_tokens,
            used_pools,
            current_steps,
            params,
            outcome,
        )?;
    }
    Ok(())
}

fn evaluate_indexed_cycle_in(
    graph: &IndexedGraph<'_>,
    steps: &[IndexedStep],
    amount_in: U256,
    total_gas: U512,
) -> Result<EvaluatedIndexedPoint, GraphArbError> {
    let mut cur_amount = amount_in;
    for step in steps {
        let pool = graph.pools[step.pool_idx];
        let (amount_out, _) = pool.quote_exact_in_direction(step.zero_for_one, cur_amount)?;
        cur_amount = amount_out;
    }
    let total_cost = amount_in
        .to_u512()
        .checked_add(total_gas)
        .expect("amount_in + two U256 fees fits U512");
    let net_profit = SignedU512::diff(cur_amount.to_u512(), total_cost);
    Ok(EvaluatedIndexedPoint {
        amount_in,
        amount_out: cur_amount,
        net_profit,
    })
}

fn keep_better_point(best: &mut Option<EvaluatedIndexedPoint>, point: EvaluatedIndexedPoint) {
    if best.is_none_or(|previous| point.net_profit > previous.net_profit) {
        *best = Some(point);
    }
}

struct CycleSizing {
    best: Option<EvaluatedIndexedPoint>,
    residual: Option<(U256, U256, U256)>,
}

/// Exact continuous CPMM composition F(x) = a*x / (b + c*x). Each simulated
/// hop rounds toward zero, so F bounds the realized output from above.
struct ContinuousV2Cycle {
    a: U256,
    b: U256,
    c: U256,
}

impl ContinuousV2Cycle {
    fn from_steps(graph: &IndexedGraph<'_>, steps: &[IndexedStep]) -> Option<Self> {
        let mut curve = Self {
            a: U256::ONE,
            b: U256::ONE,
            c: U256::ZERO,
        };
        for step in steps {
            let pool = graph.pools[step.pool_idx];
            if pool.kind != PoolKind::V2 {
                return None;
            }
            let (reserve_in, reserve_out) = if step.zero_for_one {
                (pool.reserve0?, pool.reserve1?)
            } else {
                (pool.reserve1?, pool.reserve0?)
            };
            if reserve_in.is_zero() || reserve_out.is_zero() {
                return None;
            }
            let kept_fee = FEE_PIPS_DENOM - pool.fee_pips;
            let (mut divisor, mut remainder) = (FEE_PIPS_DENOM, kept_fee);
            while remainder != 0 {
                (divisor, remainder) = (remainder, divisor % remainder);
            }
            let fee_factor = U256::from_u64(u64::from(kept_fee / divisor));
            let input_weight =
                reserve_in.checked_mul(U256::from_u64(u64::from(FEE_PIPS_DENOM / divisor)))?;
            let weighted_a = fee_factor.checked_mul(curve.a)?;
            curve.a = reserve_out.checked_mul(weighted_a)?;
            curve.b = input_weight.checked_mul(curve.b)?;
            curve.c = input_weight.checked_mul(curve.c)?.checked_add(weighted_a)?;
        }
        Some(curve)
    }

    /// F(x) - x >= cost iff x * (a - b - c*cost - c*x) >= b*cost.
    /// The quadratic peaks at one of the two integers next to its vertex.
    fn possible_amount(&self, lo: U256, hi: U256, cost: U256) -> Option<U256> {
        let linear = self
            .a
            .checked_sub(self.b)?
            .checked_sub(mul_u256_to_u512(self.c, cost).to_u256()?)?;
        let floor_vertex = self.c.checked_add(self.c).map_or(U256::ZERO, |twice_c| {
            linear
                .checked_div(twice_c)
                .expect("positive CPMM curve coefficient")
        });
        let min_product = mul_u256_to_u512(self.b, cost);
        for point in [
            floor_vertex.clamp(lo, hi),
            floor_vertex
                .checked_add(U256::ONE)
                .unwrap_or(floor_vertex)
                .clamp(lo, hi),
        ] {
            if let Some(second_factor) = self
                .c
                .checked_mul(point)
                .and_then(|curvature| linear.checked_sub(curvature))
                && mul_u256_to_u512(point, second_factor) >= min_product
            {
                return Some(point);
            }
        }
        None
    }

    fn output_upper(&self, x: U256) -> U256 {
        let denom = mul_u256_to_u512(self.c, x)
            .checked_add(self.b.to_u512())
            .expect("a U256 product plus a U256 fits in U512");
        div_rem_u512(mul_u256_to_u512(self.a, x), denom)
            .and_then(|(quotient, _)| quotient.to_u256())
            .unwrap_or(U256::MAX)
    }
}

fn minimum_improving_profit(best: Option<EvaluatedIndexedPoint>, minimum: U512) -> U512 {
    best.filter(|point| !point.net_profit.negative && point.net_profit.mag >= minimum)
        .map_or(minimum, |point| {
            point
                .net_profit
                .mag
                .checked_add(U512::ONE)
                .expect("net output fits U256")
        })
}

fn size_indexed_cycle(
    graph: &IndexedGraph<'_>,
    steps: &[IndexedStep],
    lo: U256,
    hi: U256,
    total_gas: U512,
    min_profit: U512,
) -> CycleSizing {
    let mut residual = None;
    let mut best = None;
    let output_cap = steps.last().map_or(U256::MAX, |step| {
        let pool = graph.pools[step.pool_idx];
        if pool.kind == PoolKind::V2 {
            let reserve_out = if step.zero_for_one {
                pool.reserve1
            } else {
                pool.reserve0
            };
            reserve_out
                .and_then(|amount| amount.checked_sub(U256::ONE))
                .unwrap_or(U256::MAX)
        } else {
            U256::MAX
        }
    });
    let mut record_residual = |lower: U256, upper: U256, bound: U256| {
        residual = Some(residual.map_or(
            (lower, upper, bound),
            |(prev_lower, prev_upper, prev_bound): (U256, U256, U256)| {
                (
                    prev_lower.min(lower),
                    prev_upper.max(upper),
                    prev_bound.max(bound),
                )
            },
        ));
    };
    let profit_upper = |lower: U256, output_upper: U256| {
        output_upper
            .min(output_cap)
            .to_u512()
            .checked_sub(lower.to_u512())?
            .checked_sub(total_gas)?
            .to_u256()
    };
    if profit_upper(lo, output_cap).is_none_or(|bound| bound.to_u512() < min_profit) {
        return CycleSizing { best, residual };
    }

    if hi.checked_sub(lo).expect("validated amount range") <= EXACT_SIZING_MAX_SPAN {
        let mut amount = lo;
        loop {
            match evaluate_indexed_cycle_in(graph, steps, amount, total_gas) {
                Ok(point) => keep_better_point(&mut best, point),
                Err(GraphArbError::Math(PoolMathError::ZeroAmount)) => (),
                Err(_) => {
                    if let Some(upper) = profit_upper(amount, output_cap) {
                        record_residual(amount, amount, upper);
                    }
                }
            }
            if amount == hi {
                break;
            }
            amount = amount.checked_add(U256::ONE).expect("amount below hi");
        }
    } else {
        // Ternary search supplies a good lower bound on smooth routes. Its
        // discarded intervals remain unproven until checked separately.
        best = ternary_search_indexed(graph, steps, lo, hi, total_gas);
        if let Some(curve) = ContinuousV2Cycle::from_steps(graph, steps) {
            let mut intervals = [(U256::ZERO, U256::ZERO); V2_SIZING_REFINEMENT_LIMIT + 1];
            intervals[0] = (lo, hi);
            let mut used = 1;
            for _ in 0..V2_SIZING_REFINEMENT_LIMIT {
                if used == 0 {
                    break;
                }
                used -= 1;
                let (lower, upper) = intervals[used];
                let Some(cost) = total_gas
                    .checked_add(minimum_improving_profit(best, min_profit))
                    .and_then(U512::to_u256)
                else {
                    break;
                };
                let Some(amount) = curve.possible_amount(lower, upper, cost) else {
                    continue;
                };
                match evaluate_indexed_cycle_in(graph, steps, amount, total_gas) {
                    Ok(point) => keep_better_point(&mut best, point),
                    Err(GraphArbError::Math(PoolMathError::ZeroAmount)) => (),
                    Err(_) => {
                        if let Some(bound) = profit_upper(amount, curve.output_upper(amount)) {
                            record_residual(amount, amount, bound);
                        }
                    }
                }
                if amount < upper {
                    intervals[used] = (amount.checked_add(U256::ONE).expect("below upper"), upper);
                    used += 1;
                }
                if amount > lower {
                    intervals[used] = (lower, amount.checked_sub(U256::ONE).expect("above lower"));
                    used += 1;
                }
            }
            for &(lower, upper) in &intervals[..used] {
                if let Some(bound) = profit_upper(lower, curve.output_upper(upper)) {
                    record_residual(lower, upper, bound);
                }
            }
        } else if let Some(bound) = profit_upper(lo, output_cap) {
            record_residual(lo, hi, bound);
        }
    }
    let required = minimum_improving_profit(best, min_profit);
    CycleSizing {
        best: best.filter(|point| !point.net_profit.negative && point.net_profit.mag >= min_profit),
        residual: residual.filter(|(_, _, upper)| upper.to_u512() >= required),
    }
}

fn ternary_search_indexed(
    graph: &IndexedGraph<'_>,
    steps: &[IndexedStep],
    min_amount_in: U256,
    max_amount_in: U256,
    total_gas: U512,
) -> Option<EvaluatedIndexedPoint> {
    let mut lo = min_amount_in;
    let mut hi = max_amount_in;
    let mut best: Option<EvaluatedIndexedPoint> = None;

    if let Ok(lo_pt) = evaluate_indexed_cycle_in(graph, steps, lo, total_gas) {
        keep_better_point(&mut best, lo_pt);
    }

    let three = U256::from_u64(3);
    let two = U256::from_u64(2);

    for _ in 0..48 {
        let Some(span) = hi.checked_sub(lo) else {
            break;
        };
        if span <= two {
            break;
        }
        let (third, _) = div_rem_u256(span, three).expect("divisor 3 is non-zero");
        let m1 = lo.checked_add(third)?;
        let m2 = hi.checked_sub(third)?;

        match (
            evaluate_indexed_cycle_in(graph, steps, m1, total_gas),
            evaluate_indexed_cycle_in(graph, steps, m2, total_gas),
        ) {
            (Ok(p1), Ok(p2)) => {
                let cmp = p1.net_profit.cmp(&p2.net_profit);
                keep_better_point(&mut best, p1);
                keep_better_point(&mut best, p2);
                match cmp {
                    Ordering::Less => lo = m1,
                    Ordering::Greater => hi = m2,
                    Ordering::Equal => {
                        lo = m1;
                        hi = m2;
                    }
                }
            }
            (Ok(p1), Err(_)) => {
                keep_better_point(&mut best, p1);
                hi = m2.checked_sub(U256::ONE).unwrap_or(m1);
            }
            (Err(_), Ok(p2)) => {
                keep_better_point(&mut best, p2);
                lo = m1.checked_add(U256::ONE).unwrap_or(m2);
            }
            (Err(_), Err(_)) => {
                if m1 <= lo {
                    break;
                }
                hi = m1.checked_sub(U256::ONE).unwrap_or(lo);
            }
        }
    }

    if let Some(span) = hi.checked_sub(lo) {
        if span <= U256::from_u64(4) {
            let mut cur = lo;
            while cur <= hi {
                if let Ok(pt) = evaluate_indexed_cycle_in(graph, steps, cur, total_gas) {
                    keep_better_point(&mut best, pt);
                }
                let Some(next) = cur.checked_add(U256::ONE) else {
                    break;
                };
                cur = next;
            }
        } else {
            let (half, _) = div_rem_u256(span, two).expect("divisor 2 is non-zero");
            let mid = lo.checked_add(half).unwrap_or(lo);
            for probe in [lo, mid, hi] {
                if let Ok(pt) = evaluate_indexed_cycle_in(graph, steps, probe, total_gas) {
                    keep_better_point(&mut best, pt);
                }
            }
        }
    }

    best
}

#[must_use]
fn normalize_id(raw: &str) -> String {
    raw.trim().to_ascii_lowercase()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn token(byte: &str) -> String {
        format!("0x{}", byte.repeat(20))
    }

    #[test]
    fn v4_bitmap_quote_keeps_word_step_rounding_and_bounded_liquidity() {
        for (start, end, zero_for_one, amount) in [(254, 257, false, 5), (-254, -258, true, 6)] {
            let mut pool = PoolState {
                chain_id: 8453,
                pool_id: "bitmap-v4".into(),
                kind: PoolKind::V4,
                token0: "token0".into(),
                token1: "token1".into(),
                decimals0: 18,
                decimals1: 18,
                fee_pips: 3000,
                reserve0: None,
                reserve1: None,
                sqrt_price_x96: Some(sqrt_price_at_tick(start).unwrap()),
                tick: Some(start),
                liquidity: Some(10_000),
                ticks: vec![TickLiquidity {
                    tick: end,
                    liquidity_net: if zero_for_one { 10_000 } else { -10_000 },
                }],
                v4_tick_spacing: Some(1),
                bitmap_tick_spacing: None,
                block_number: 100,
                timestamp_ms: 1_000_000,
            }
            .normalized_and_validated()
            .unwrap();
            let token = if zero_for_one { "token0" } else { "token1" };
            let exact = pool.quote_exact_in(token, U256::from_u64(amount)).unwrap();
            assert_eq!(exact.amount_out, U256::ZERO);
            assert_eq!(exact.fee_paid, U256::from_u64(2));
            assert!(matches!(
                pool.quote_exact_in(token, U256::from_u64(amount + 1)),
                Err(GraphArbError::Math(PoolMathError::InsufficientLiquidity))
            ));
            pool.v4_tick_spacing = None;
            let legacy = pool
                .quote_exact_in(token, U256::from_u64(amount - 2))
                .unwrap();
            assert_eq!(legacy.amount_out, U256::ONE);
        }
    }

    /// Retained Base Slipstream states where the listed-tick walk was one unit above the pool.
    /// Real `swap` stops at each `TickBitmap` word edge; legacy step rounding at that stop
    /// removes the unit. Values are from eth_call reads pinned to the probed block hashes.
    #[test]
    #[allow(clippy::type_complexity)]
    fn slipstream_bitmap_steps_match_retained_onchain_outputs() {
        let cases: [(
            &str,
            &str,
            &str,
            &str,
            i32,
            &str,
            u32,
            &[(i32, &str)],
            &str,
            &str,
            &str,
        ); 2] = [
            (
                "0x4e392fbfe4d0557c82d2f97f02ec39daa31516dd",
                "0x4200000000000000000000000000000000000006",
                "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
                "3241957204950610927963838",
                -202_089,
                "33021261954185",
                80,
                &[
                    (-202_496, "2516827065681"),
                    (-202_093, "30504434888504"),
                    (-202_079, "-30504434888504"),
                    (-201_728, "-2516827065681"),
                ],
                "0x4200000000000000000000000000000000000006",
                "1000000000000000",
                "1655907",
            ),
            (
                "0x6b0f53cbd9272d8117e9535fe25371dedf39a1be",
                "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
                "0xbf927b841994731c573bdf09ceb0c6b0aa887cdd",
                "246214535973932938982488545979411657",
                299_002,
                "433206523933537961",
                100,
                &[
                    (298_496, "433206523933537961"),
                    (298_622, "853851706735116590"),
                    (298_625, "-853851706735116590"),
                    (299_169, "-9252873619951"),
                    (299_264, "-433197271059918010"),
                ],
                "0xbf927b841994731c573bdf09ceb0c6b0aa887cdd",
                "529763106401382252587",
                "54827597",
            ),
        ];
        for (pool_id, t0, t1, sqrt_p, tick, liq, fee, ticks, token_in, amount, onchain) in cases {
            let mut pool = PoolState {
                chain_id: 8453,
                pool_id: pool_id.into(),
                kind: PoolKind::Slipstream,
                token0: t0.into(),
                token1: t1.into(),
                decimals0: 18,
                decimals1: 18,
                fee_pips: fee,
                reserve0: None,
                reserve1: None,
                sqrt_price_x96: Some(U256::from_dec_str(sqrt_p).unwrap()),
                tick: Some(tick),
                liquidity: Some(liq.parse().unwrap()),
                ticks: ticks
                    .iter()
                    .map(|&(tick, net)| TickLiquidity {
                        tick,
                        liquidity_net: net.parse().unwrap(),
                    })
                    .collect(),
                v4_tick_spacing: None,
                bitmap_tick_spacing: Some(1),
                block_number: 1,
                timestamp_ms: 0,
            }
            .normalized_and_validated()
            .unwrap();
            let amount = U256::from_dec_str(amount).unwrap();
            let onchain = U256::from_dec_str(onchain).unwrap();
            assert_eq!(
                pool.quote_exact_in(token_in, amount).unwrap().amount_out,
                onchain
            );
            pool.bitmap_tick_spacing = None;
            let listed = pool.quote_exact_in(token_in, amount).unwrap().amount_out;
            assert_eq!(listed, onchain.checked_add(U256::ONE).unwrap());
        }
    }

    #[test]
    fn legacy_bitmap_steps_reject_non_legacy_pools_and_bad_spacing() {
        let base = PoolState {
            chain_id: 8453,
            pool_id: "p".into(),
            kind: PoolKind::V4,
            token0: "token0".into(),
            token1: "token1".into(),
            decimals0: 18,
            decimals1: 18,
            fee_pips: 100,
            reserve0: None,
            reserve1: None,
            sqrt_price_x96: Some(U256::Q96),
            tick: Some(0),
            liquidity: Some(1),
            ticks: vec![],
            v4_tick_spacing: None,
            bitmap_tick_spacing: Some(1),
            block_number: 1,
            timestamp_ms: 0,
        };
        assert!(base.clone().normalized_and_validated().is_err());
        for spacing in [0, -1, 32_768] {
            let pool = PoolState {
                kind: PoolKind::V3,
                bitmap_tick_spacing: Some(spacing),
                ..base.clone()
            };
            assert!(pool.normalized_and_validated().is_err());
        }
    }

    #[test]
    fn finds_profitable_cycle_and_rejects_negative_ev() {
        let mut graph = PoolGraph::new();
        let weth = token("11");
        let usdc = token("22");
        let aero = token("33");

        // Pool 1: V2 WETH/USDC cheap WETH (1 WETH = 2000 USDC)
        graph
            .upsert_pool(PoolState {
                chain_id: 8453,
                pool_id: token("a1"),
                kind: PoolKind::V2,
                token0: weth.clone(),
                token1: usdc.clone(),
                decimals0: 18,
                decimals1: 6,
                fee_pips: 3000,
                reserve0: Some(U256::from_u128(100_000_000_000_000_000_000)),
                reserve1: Some(U256::from_u128(200_000_000_000)),
                sqrt_price_x96: None,
                tick: None,
                liquidity: None,
                ticks: vec![],
                block_number: 100,
                v4_tick_spacing: None,
                bitmap_tick_spacing: None,
                timestamp_ms: 1_000_000,
            })
            .unwrap();

        // Pool 2: Slipstream USDC/AERO (1 USDC = 2 AERO, sqrtPriceX96 at tick where price=2e12)
        // Here decimals0=6, decimals1=18, tick 276324 -> ~1e12 raw ratio => 1 USDC = 1 AERO
        // Let's use tick 283255 => ~2e12 raw ratio => 1 USDC = 2 AERO
        let tick2 = 283_255;
        graph
            .upsert_pool(PoolState {
                chain_id: 8453,
                pool_id: token("a2"),
                kind: PoolKind::Slipstream,
                token0: usdc.clone(),
                token1: aero.clone(),
                decimals0: 6,
                decimals1: 18,
                fee_pips: 500,
                reserve0: None,
                reserve1: None,
                sqrt_price_x96: Some(sqrt_price_at_tick(tick2).unwrap()),
                tick: Some(tick2),
                liquidity: Some(1_000_000_000_000_000_000_000),
                ticks: vec![],
                block_number: 100,
                v4_tick_spacing: None,
                bitmap_tick_spacing: None,
                timestamp_ms: 1_000_000,
            })
            .unwrap();

        // Pool 3: V3 WETH/AERO mispriced (1 WETH = 3600 AERO -> selling 4000 AERO returns > 1.1 WETH!)
        // Wait: decimals0=18 (WETH), decimals1=18 (AERO), tick 81890 => 1.0001^81890 ~= 3600
        let tick3 = 81_890;
        graph
            .upsert_pool(PoolState {
                chain_id: 8453,
                pool_id: token("a3"),
                kind: PoolKind::V3,
                token0: weth.clone(),
                token1: aero.clone(),
                decimals0: 18,
                decimals1: 18,
                fee_pips: 500,
                reserve0: None,
                reserve1: None,
                sqrt_price_x96: Some(sqrt_price_at_tick(tick3).unwrap()),
                tick: Some(tick3),
                liquidity: Some(1_000_000_000_000_000_000_000),
                ticks: vec![],
                block_number: 100,
                v4_tick_spacing: None,
                bitmap_tick_spacing: None,
                timestamp_ms: 1_000_000,
            })
            .unwrap();

        let report = graph
            .scan_cycles(
                std::slice::from_ref(&weth),
                3,
                U256::from_u128(10_000_000_000_000_000), // 0.01 WETH
                U256::from_u128(10_000_000_000_000_000_000), // 10 WETH
                U256::from_u128(500_000_000_000_000),    // 0.0005 WETH L2 gas
                U256::from_u128(100_000_000_000_000),    // 0.0001 WETH L1 fee
                U256::from_u128(1_000_000_000_000_000),  // 0.001 WETH min profit
            )
            .unwrap();

        assert_eq!(report.cycles_evaluated, 2); // forward and reverse 3-hop
        assert_eq!(report.candidates.len(), 1);
        let best = &report.candidates[0];
        assert!(best.net_profit >= U256::from_u128(1_000_000_000_000_000));
        assert_eq!(best.hops.len(), 3);

        // Huge gas fee rejects all cycles
        let blocked = graph
            .scan_cycles(
                &[weth],
                3,
                U256::from_u128(10_000_000_000_000_000),
                U256::from_u128(10_000_000_000_000_000_000),
                U256::from_u128(5_000_000_000_000_000_000),
                U256::ZERO,
                U256::ONE,
            )
            .unwrap();
        assert!(blocked.candidates.is_empty());
    }

    #[derive(Clone, Debug)]
    struct ReferenceEvaluatedPoint {
        quote: RouteQuote,
        net_profit: SignedU512,
    }

    #[test]
    fn small_integer_sizing_matches_exhaustive_v2_profit_at_threshold() {
        let mut graph = PoolGraph::new();
        let token_a = token("11");
        let token_b = token("22");
        let pool_ids = [token("aa"), token("bb")];
        for (pool_id, (reserve0, reserve1)) in pool_ids.iter().zip([(615, 1497), (1730, 1521)]) {
            graph
                .upsert_pool(PoolState {
                    chain_id: 8453,
                    pool_id: pool_id.clone(),
                    kind: PoolKind::V2,
                    token0: token_a.clone(),
                    token1: token_b.clone(),
                    decimals0: 6,
                    decimals1: 8,
                    fee_pips: 3000,
                    reserve0: Some(U256::from_u64(reserve0)),
                    reserve1: Some(U256::from_u64(reserve1)),
                    sqrt_price_x96: None,
                    tick: None,
                    liquidity: None,
                    ticks: vec![],
                    block_number: 1,
                    v4_tick_spacing: None,
                    bitmap_tick_spacing: None,
                    timestamp_ms: 1,
                })
                .unwrap();
        }
        let swap = |input: u64, reserve_in: u64, reserve_out: u64| {
            input * 997 * reserve_out / (1000 * reserve_in + 997 * input)
        };
        for (base, first, second, expected_first, expected_second) in [
            (
                &token_a,
                (615, 1497),
                (1521, 1730),
                &pool_ids[0],
                &pool_ids[1],
            ),
            (
                &token_b,
                (1521, 1730),
                (615, 1497),
                &pool_ids[1],
                &pool_ids[0],
            ),
        ] {
            let exhaustive_profit = (1..=250)
                .map(|amount| {
                    swap(swap(amount, first.0, first.1), second.0, second.1).saturating_sub(amount)
                })
                .max()
                .unwrap();
            for profit_threshold in [exhaustive_profit, exhaustive_profit + 1] {
                let report = graph
                    .scan_cycles(
                        std::slice::from_ref(base),
                        2,
                        U256::ONE,
                        U256::from_u64(250),
                        U256::ZERO,
                        U256::ZERO,
                        U256::from_u64(profit_threshold),
                    )
                    .unwrap();
                assert!(report.sizing_residuals.is_empty());
                if profit_threshold > exhaustive_profit {
                    assert!(report.candidates.is_empty());
                    continue;
                }
                assert_eq!(report.candidates.len(), 1);
                let candidate = &report.candidates[0];
                assert_eq!(candidate.net_profit, U256::from_u64(exhaustive_profit));
                assert_eq!(&candidate.hops[0].pool_id, expected_first);
                assert_eq!(&candidate.hops[1].pool_id, expected_second);
                if base == &token_a {
                    assert_eq!(candidate.net_profit, U256::from_u64(135));
                    assert!(matches!(
                        candidate.optimal_amount_in.to_u64(),
                        Some(204 | 207)
                    ));
                }
            }
        }

        let indexed = graph.indexed_chain(8453, &graph.indexed_topologies()[&8453]);
        let curve = ContinuousV2Cycle::from_steps(
            &indexed,
            &[
                IndexedStep {
                    pool_idx: 0,
                    zero_for_one: true,
                },
                IndexedStep {
                    pool_idx: 1,
                    zero_for_one: false,
                },
            ],
        )
        .unwrap();
        // Independently compose the two continuous swaps by cross-multiplication.
        for (lo, hi) in [(1, 100), (199, 203), (204, 207), (208, 500), (500, 1000)] {
            for cost in 130..=140 {
                let qualifies = |amount: u64| {
                    let first_num = amount * 997 * 1497;
                    let first_denom = 615 * 1000 + amount * 997;
                    let cycle_num = first_num * 997 * 1730;
                    let cycle_denom = first_denom * 1521 * 1000 + first_num * 997;
                    cycle_num >= (amount + cost) * cycle_denom
                };
                let possible = curve.possible_amount(
                    U256::from_u64(lo),
                    U256::from_u64(hi),
                    U256::from_u64(cost),
                );
                assert_eq!(possible.is_some(), (lo..=hi).any(qualifies));
                if let Some(amount) = possible {
                    assert!(qualifies(amount.to_u64().unwrap()));
                }
            }
        }
    }

    #[test]
    fn bounded_cl_sizing_matches_direct_quotes_across_ticks() {
        let mut graph = PoolGraph::new();
        let token_a = token("11");
        let token_b = token("22");
        let pool_ids = [token("aa"), token("bb")];
        for (index, (pool_id, tick)) in pool_ids.iter().zip([0, -3000]).enumerate() {
            let ticks = if index == 0 {
                vec![TickLiquidity {
                    tick: -100,
                    liquidity_net: 3000,
                }]
            } else {
                vec![]
            };
            graph
                .upsert_pool(PoolState {
                    chain_id: 8453,
                    pool_id: pool_id.clone(),
                    kind: PoolKind::V3,
                    token0: token_a.clone(),
                    token1: token_b.clone(),
                    decimals0: 6,
                    decimals1: 6,
                    fee_pips: 500,
                    reserve0: None,
                    reserve1: None,
                    sqrt_price_x96: Some(sqrt_price_at_tick(tick).unwrap()),
                    tick: Some(tick),
                    liquidity: Some(10_000),
                    ticks,
                    block_number: 1,
                    v4_tick_spacing: None,
                    bitmap_tick_spacing: None,
                    timestamp_ms: 1,
                })
                .unwrap();
        }
        let route = [
            RouteStep {
                chain_id: 8453,
                pool_id: pool_ids[0].clone(),
                token_in: token_a.clone(),
            },
            RouteStep {
                chain_id: 8453,
                pool_id: pool_ids[1].clone(),
                token_in: token_b,
            },
        ];
        // An amount of 250 crosses the first pool's initialized tick.
        let pool = &graph.pools[&(8453, pool_ids[0].clone())];
        let mut without_tick = pool.clone();
        without_tick.ticks.clear();
        let upper = U256::from_u64(250);
        assert_ne!(
            pool.quote_exact_in_direction(true, upper).unwrap().0,
            without_tick
                .quote_exact_in_direction(true, upper)
                .unwrap()
                .0,
        );

        let reference_profit = (1..=250)
            .filter_map(|raw| {
                let amount = U256::from_u64(raw);
                graph
                    .quote_route(&route, amount)
                    .ok()?
                    .amount_out
                    .checked_sub(amount)
            })
            .max()
            .unwrap();
        assert!(reference_profit > U256::ZERO);
        let scan = |max_amount_in| {
            graph
                .scan_cycles(
                    std::slice::from_ref(&token_a),
                    2,
                    U256::ONE,
                    max_amount_in,
                    U256::ZERO,
                    U256::ZERO,
                    reference_profit,
                )
                .unwrap()
        };
        let bounded = scan(upper);
        assert!(bounded.sizing_residuals.is_empty());
        assert_eq!(bounded.candidates[0].net_profit, reference_profit);
        let wider = scan(U256::from_u64(500));
        assert_eq!(wider.sizing_residuals[0].pool_ids, pool_ids);
        assert_eq!(wider.sizing_residuals[0].min_amount_in, U256::ONE);
        assert_eq!(wider.sizing_residuals[0].max_amount_in, U256::from_u64(500));
        assert!(wider.sizing_residuals[0].net_profit_upper >= reference_profit);
    }

    #[allow(clippy::too_many_arguments)]
    fn reference_enumerate_cycles(
        chain_id: u64,
        base: &str,
        current_token: &str,
        max_hops: usize,
        adj: &HashMap<String, Vec<(String, String)>>,
        visited_tokens: &mut Vec<String>,
        used_pools: &mut Vec<String>,
        current_route: &mut Vec<RouteStep>,
        out_routes: &mut Vec<Vec<RouteStep>>,
    ) {
        let Some(edges) = adj.get(current_token) else {
            return;
        };
        let depth = current_route.len() + 1;
        for (pool_id, next_token) in edges {
            if used_pools.contains(pool_id) {
                continue;
            }
            if next_token == base {
                if depth >= 2 {
                    let mut completed = current_route.clone();
                    completed.push(RouteStep {
                        chain_id,
                        pool_id: pool_id.clone(),
                        token_in: current_token.to_string(),
                    });
                    out_routes.push(completed);
                }
                continue;
            }
            if depth >= max_hops || visited_tokens.contains(next_token) {
                continue;
            }
            visited_tokens.push(next_token.clone());
            used_pools.push(pool_id.clone());
            current_route.push(RouteStep {
                chain_id,
                pool_id: pool_id.clone(),
                token_in: current_token.to_string(),
            });

            reference_enumerate_cycles(
                chain_id,
                base,
                next_token,
                max_hops,
                adj,
                visited_tokens,
                used_pools,
                current_route,
                out_routes,
            );

            current_route.pop();
            used_pools.pop();
            visited_tokens.pop();
        }
    }

    fn reference_eval_point(
        graph: &PoolGraph,
        route: &[RouteStep],
        amount_in: U256,
        total_gas: U512,
    ) -> Result<ReferenceEvaluatedPoint, GraphArbError> {
        let quote = graph.quote_route(route, amount_in)?;
        let total_cost = amount_in
            .to_u512()
            .checked_add(total_gas)
            .expect("amount_in + two U256 fees fits U512");
        let net_profit = SignedU512::diff(quote.amount_out.to_u512(), total_cost);
        Ok(ReferenceEvaluatedPoint { quote, net_profit })
    }

    fn reference_optimize_route(
        graph: &PoolGraph,
        route: &[RouteStep],
        min_amount_in: U256,
        max_amount_in: U256,
        total_gas: U512,
        min_profit_u512: U512,
    ) -> Option<ReferenceEvaluatedPoint> {
        let mut lo = min_amount_in;
        let mut hi = max_amount_in;
        let mut best: Option<ReferenceEvaluatedPoint> = None;

        let update_best = |best_slot: &mut Option<ReferenceEvaluatedPoint>,
                           cand: ReferenceEvaluatedPoint| {
            let replace = match best_slot {
                None => true,
                Some(prev) => cand.net_profit > prev.net_profit,
            };
            if replace {
                *best_slot = Some(cand);
            }
        };

        if let Ok(lo_pt) = reference_eval_point(graph, route, lo, total_gas) {
            update_best(&mut best, lo_pt);
        }

        let three = U256::from_u64(3);
        let two = U256::from_u64(2);

        for _ in 0..48 {
            let Some(span) = hi.checked_sub(lo) else {
                break;
            };
            if span <= two {
                break;
            }
            let (third, _) = div_rem_u256(span, three).expect("divisor 3 is non-zero");
            let m1 = lo.checked_add(third)?;
            let m2 = hi.checked_sub(third)?;

            match (
                reference_eval_point(graph, route, m1, total_gas),
                reference_eval_point(graph, route, m2, total_gas),
            ) {
                (Ok(p1), Ok(p2)) => {
                    let cmp = p1.net_profit.cmp(&p2.net_profit);
                    update_best(&mut best, p1);
                    update_best(&mut best, p2);
                    match cmp {
                        Ordering::Less => lo = m1,
                        Ordering::Greater => hi = m2,
                        Ordering::Equal => {
                            lo = m1;
                            hi = m2;
                        }
                    }
                }
                (Ok(p1), Err(_)) => {
                    update_best(&mut best, p1);
                    hi = m2.checked_sub(U256::ONE).unwrap_or(m1);
                }
                (Err(_), Ok(p2)) => {
                    update_best(&mut best, p2);
                    lo = m1.checked_add(U256::ONE).unwrap_or(m2);
                }
                (Err(_), Err(_)) => {
                    if m1 <= lo {
                        break;
                    }
                    hi = m1.checked_sub(U256::ONE).unwrap_or(lo);
                }
            }
        }

        if let Some(span) = hi.checked_sub(lo) {
            if span <= U256::from_u64(4) {
                let mut cur = lo;
                while cur <= hi {
                    if let Ok(pt) = reference_eval_point(graph, route, cur, total_gas) {
                        update_best(&mut best, pt);
                    }
                    let Some(next) = cur.checked_add(U256::ONE) else {
                        break;
                    };
                    cur = next;
                }
            } else {
                let (half, _) = div_rem_u256(span, two).expect("divisor 2 is non-zero");
                let mid = lo.checked_add(half).unwrap_or(lo);
                for probe in [lo, mid, hi] {
                    if let Ok(pt) = reference_eval_point(graph, route, probe, total_gas) {
                        update_best(&mut best, pt);
                    }
                }
            }
        }

        let candidate = best?;
        if candidate.net_profit.negative || candidate.net_profit.mag < min_profit_u512 {
            return None;
        }
        Some(candidate)
    }

    #[allow(clippy::too_many_arguments)]
    fn reference_scan_cycles(
        graph: &PoolGraph,
        base_tokens: &[String],
        max_hops: usize,
        min_amount_in: U256,
        max_amount_in: U256,
        gas_cost_in_base: U256,
        l1_fee_in_base: U256,
        min_net_profit: U256,
    ) -> CycleScanReport {
        let normalized_bases: BTreeSet<String> =
            base_tokens.iter().map(|t| normalize_id(t)).collect();
        let mut by_chain: BTreeMap<u64, HashMap<String, Vec<(String, String)>>> = BTreeMap::new();
        for ((chain_id, _), pool) in &graph.pools {
            let adj = by_chain.entry(*chain_id).or_default();
            adj.entry(pool.token0.clone())
                .or_default()
                .push((pool.pool_id.clone(), pool.token1.clone()));
            adj.entry(pool.token1.clone())
                .or_default()
                .push((pool.pool_id.clone(), pool.token0.clone()));
        }

        let total_gas = gas_cost_in_base
            .to_u512()
            .checked_add(l1_fee_in_base.to_u512())
            .expect("sum fits U512");
        let min_profit_u512 = min_net_profit.to_u512();
        let mut cycles_evaluated = 0usize;
        let mut candidates = Vec::new();

        for (chain_id, adj) in &by_chain {
            for base in &normalized_bases {
                if !adj.contains_key(base) {
                    continue;
                }
                let mut routes = Vec::new();
                let mut current_route = Vec::new();
                let mut visited_tokens = vec![base.clone()];
                let mut used_pools = Vec::new();
                reference_enumerate_cycles(
                    *chain_id,
                    base,
                    base,
                    max_hops,
                    adj,
                    &mut visited_tokens,
                    &mut used_pools,
                    &mut current_route,
                    &mut routes,
                );
                for route in routes {
                    cycles_evaluated += 1;
                    if let Some(best) = reference_optimize_route(
                        graph,
                        &route,
                        min_amount_in,
                        max_amount_in,
                        total_gas,
                        min_profit_u512,
                    ) {
                        candidates.push(CycleCandidate {
                            chain_id: *chain_id,
                            base_token: base.clone(),
                            hops: best.quote.hops,
                            optimal_amount_in: best.quote.amount_in,
                            amount_out: best.quote.amount_out,
                            gas_cost_in_base,
                            l1_fee_in_base,
                            net_profit: best.net_profit.mag.to_u256().unwrap(),
                        });
                    }
                }
            }
        }
        candidates.sort_by(|a, b| {
            b.net_profit
                .cmp(&a.net_profit)
                .then_with(|| a.chain_id.cmp(&b.chain_id))
                .then_with(|| a.base_token.cmp(&b.base_token))
                .then_with(|| a.hops.len().cmp(&b.hops.len()))
        });
        CycleScanReport {
            candidates,
            cycles_evaluated,
            elapsed_ns: 0,
            sizing_residuals: Vec::new(),
        }
    }

    fn build_six_pool_multidex_graph() -> (PoolGraph, String, String) {
        let mut graph = PoolGraph::new();
        let weth = token("11");
        let usdc = token("22");
        let usdt = token("33");
        let aero = token("44");

        // Pool 1: V3 WETH/USDC (~3000 USDC/WETH)
        let tick_v3 = -196_258;
        graph
            .upsert_pool(PoolState {
                chain_id: 8453,
                pool_id: token("a1"),
                kind: PoolKind::V3,
                token0: weth.clone(),
                token1: usdc.clone(),
                decimals0: 18,
                decimals1: 6,
                fee_pips: 500,
                reserve0: None,
                reserve1: None,
                sqrt_price_x96: Some(sqrt_price_at_tick(tick_v3).unwrap()),
                tick: Some(tick_v3),
                liquidity: Some(20_000_000_000_000_000),
                ticks: vec![
                    TickLiquidity {
                        tick: -196_800,
                        liquidity_net: 10_000_000_000_000_000,
                    },
                    TickLiquidity {
                        tick: -195_800,
                        liquidity_net: -10_000_000_000_000_000,
                    },
                ],
                block_number: 21_000_000,
                v4_tick_spacing: None,
                bitmap_tick_spacing: None,
                timestamp_ms: 1_760_000_000_000,
            })
            .unwrap();

        // Pool 2: AerodromeStable USDC/USDT (slightly imbalanced)
        graph
            .upsert_pool(PoolState {
                chain_id: 8453,
                pool_id: token("a2"),
                kind: PoolKind::AerodromeStable,
                token0: usdc.clone(),
                token1: usdt.clone(),
                decimals0: 6,
                decimals1: 6,
                fee_pips: 100,
                reserve0: Some(U256::from_u64(5_000_000_000_000)),
                reserve1: Some(U256::from_u64(5_050_000_000_000)),
                sqrt_price_x96: None,
                tick: None,
                liquidity: None,
                ticks: vec![],
                block_number: 21_000_000,
                v4_tick_spacing: None,
                bitmap_tick_spacing: None,
                timestamp_ms: 1_760_000_000_000,
            })
            .unwrap();

        // Pool 3: Slipstream WETH/USDC (~3150 USDC/WETH)
        let tick_ss = -195_770;
        graph
            .upsert_pool(PoolState {
                chain_id: 8453,
                pool_id: token("a3"),
                kind: PoolKind::Slipstream,
                token0: weth.clone(),
                token1: usdc.clone(),
                decimals0: 18,
                decimals1: 6,
                fee_pips: 500,
                reserve0: None,
                reserve1: None,
                sqrt_price_x96: Some(sqrt_price_at_tick(tick_ss).unwrap()),
                tick: Some(tick_ss),
                liquidity: Some(20_000_000_000_000_000),
                ticks: vec![
                    TickLiquidity {
                        tick: -196_500,
                        liquidity_net: 5_000_000_000_000_000,
                    },
                    TickLiquidity {
                        tick: -195_200,
                        liquidity_net: -5_000_000_000_000_000,
                    },
                ],
                block_number: 21_000_000,
                v4_tick_spacing: None,
                bitmap_tick_spacing: None,
                timestamp_ms: 1_760_000_000_000,
            })
            .unwrap();

        // Pool 4: V2 WETH/USDT (3250 USDT/WETH)
        graph
            .upsert_pool(PoolState {
                chain_id: 8453,
                pool_id: token("a4"),
                kind: PoolKind::V2,
                token0: weth.clone(),
                token1: usdt.clone(),
                decimals0: 18,
                decimals1: 6,
                fee_pips: 3000,
                reserve0: Some(U256::from_u128(100_000_000_000_000_000_000)),
                reserve1: Some(U256::from_u128(325_000_000_000)),
                sqrt_price_x96: None,
                tick: None,
                liquidity: None,
                ticks: vec![],
                block_number: 21_000_000,
                v4_tick_spacing: None,
                bitmap_tick_spacing: None,
                timestamp_ms: 1_760_000_000_000,
            })
            .unwrap();

        // Pool 5: V4 USDC/AERO (~2 AERO per USDC)
        let tick_v4 = 283_255;
        graph
            .upsert_pool(PoolState {
                chain_id: 8453,
                pool_id: format!("0x{}", "a5".repeat(32)),
                kind: PoolKind::V4,
                token0: usdc.clone(),
                token1: aero.clone(),
                decimals0: 6,
                decimals1: 18,
                fee_pips: 500,
                reserve0: None,
                reserve1: None,
                sqrt_price_x96: Some(sqrt_price_at_tick(tick_v4).unwrap()),
                tick: Some(tick_v4),
                liquidity: Some(1_000_000_000_000_000_000_000),
                ticks: vec![],
                block_number: 21_000_000,
                v4_tick_spacing: None,
                bitmap_tick_spacing: None,
                timestamp_ms: 1_760_000_000_000,
            })
            .unwrap();

        // Pool 6: V2 WETH/AERO (1 WETH = 5800 AERO)
        graph
            .upsert_pool(PoolState {
                chain_id: 8453,
                pool_id: token("a6"),
                kind: PoolKind::V2,
                token0: weth.clone(),
                token1: aero,
                decimals0: 18,
                decimals1: 18,
                fee_pips: 3000,
                reserve0: Some(U256::from_u128(50_000_000_000_000_000_000)),
                reserve1: Some(U256::from_u128(290_000_000_000_000_000_000_000)),
                sqrt_price_x96: None,
                tick: None,
                liquidity: None,
                ticks: vec![],
                block_number: 21_000_000,
                v4_tick_spacing: None,
                bitmap_tick_spacing: None,
                timestamp_ms: 1_760_000_000_000,
            })
            .unwrap();

        (graph, weth, usdt)
    }

    #[test]
    fn indexed_hot_loop_matches_reference_bit_for_bit_and_meets_latency_budget() {
        let (graph, weth, usdt) = build_six_pool_multidex_graph();
        let min_in = U256::from_u128(10_000_000_000_000_000);
        let max_in = U256::from_u128(5_000_000_000_000_000_000);
        let gas_l2 = U256::from_u128(200_000_000_000_000);
        let gas_l1 = U256::from_u128(50_000_000_000_000);
        let min_profit = U256::from_u128(100_000_000_000_000);

        for max_hops in [2usize, 3, 4] {
            let bases = [weth.to_ascii_uppercase(), usdt.clone()];
            let actual = graph
                .scan_cycles(&bases, max_hops, min_in, max_in, gas_l2, gas_l1, min_profit)
                .unwrap();
            let expected = reference_scan_cycles(
                &graph, &bases, max_hops, min_in, max_in, gas_l2, gas_l1, min_profit,
            );

            assert_eq!(actual.cycles_evaluated, expected.cycles_evaluated);
            assert_eq!(actual.candidates, expected.candidates);
            assert!(!actual.candidates.is_empty());
            for (act, exp) in actual.candidates.iter().zip(expected.candidates.iter()) {
                assert_eq!(act.route_hash(), exp.route_hash());
            }
        }

        // Measure scan latency across a 6-pool multi-DEX graph (V2, V3, Slipstream, V4)
        let mut perf_graph = PoolGraph::new();
        let p_weth = token("11");
        let p_usdc = token("22");
        let p_usdt = token("33");
        for (idx, r1, fee) in [
            ("b1", 295_000u128, 3000u32),
            ("b2", 315_000u128, 500u32),
            ("b6", 320_000u128, 3000u32),
        ] {
            perf_graph
                .upsert_pool(PoolState {
                    chain_id: 8453,
                    pool_id: token(idx),
                    kind: PoolKind::V2,
                    token0: p_weth.clone(),
                    token1: p_usdc.clone(),
                    decimals0: 18,
                    decimals1: 6,
                    fee_pips: fee,
                    reserve0: Some(U256::from_u128(100_000_000_000_000_000_000)),
                    reserve1: Some(U256::from_u128(r1 * 1_000_000)),
                    sqrt_price_x96: None,
                    tick: None,
                    liquidity: None,
                    ticks: vec![],
                    block_number: 21_000_000,
                    v4_tick_spacing: None,
                    bitmap_tick_spacing: None,
                    timestamp_ms: 1_760_000_000_000,
                })
                .unwrap();
        }
        for (idx, kind, tok0, tok1) in [
            ("b3", PoolKind::V3, p_usdc.clone(), p_usdt.clone()),
            ("b4", PoolKind::Slipstream, p_usdc.clone(), p_usdt.clone()),
            ("b5", PoolKind::V4, p_usdc.clone(), p_usdt.clone()),
        ] {
            let pid = if kind == PoolKind::V4 {
                format!("0x{}", idx.repeat(32))
            } else {
                token(idx)
            };
            perf_graph
                .upsert_pool(PoolState {
                    chain_id: 8453,
                    pool_id: pid,
                    kind,
                    token0: tok0,
                    token1: tok1,
                    decimals0: 6,
                    decimals1: 6,
                    fee_pips: 500,
                    reserve0: None,
                    reserve1: None,
                    sqrt_price_x96: Some(sqrt_price_at_tick(0).unwrap()),
                    tick: Some(0),
                    liquidity: Some(20_000_000_000_000_000),
                    ticks: vec![],
                    block_number: 21_000_000,
                    v4_tick_spacing: None,
                    bitmap_tick_spacing: None,
                    timestamp_ms: 1_760_000_000_000,
                })
                .unwrap();
        }

        let iterations = 20u32;
        let t0 = Instant::now();
        let mut last_cycles = 0usize;
        let mut last_candidates = 0usize;
        for _ in 0..iterations {
            let report = perf_graph
                .scan_cycles(
                    std::slice::from_ref(&p_weth),
                    2,
                    min_in,
                    max_in,
                    gas_l2,
                    gas_l1,
                    min_profit,
                )
                .unwrap();
            last_cycles = report.cycles_evaluated;
            last_candidates = report.candidates.len();
        }
        let avg_us = t0.elapsed().as_micros() / u128::from(iterations);
        eprintln!(
            "6-pool multi-DEX 2-hop ({last_cycles} cycles, {last_candidates} candidates): indexed={avg_us} us/scan"
        );
        assert_eq!(last_cycles, 6);
        assert!(last_candidates >= 1);
        let budget_us: u128 = if cfg!(debug_assertions) {
            10_000
        } else {
            2_000
        };
        assert!(
            avg_us < budget_us,
            "indexed scan_cycles took {avg_us} us/scan (budget < {budget_us} us)"
        );
    }

    #[test]
    fn prefilter_matches_unpruned_reference_with_one_wei_truncation() {
        assert_eq!(u256_to_f64_lossy(U256::ZERO), 0.0);
        assert_eq!(u256_to_f64_lossy(U256::ONE), 1.0);
        assert_eq!(u256_to_f64_lossy(U256::Q96), 2.0_f64.powi(96));
        assert!(u256_to_f64_lossy(U256::MAX).is_finite());

        let (mut graph, weth, usdt) = build_six_pool_multidex_graph();
        let usdc = token("22");
        let aero = token("44");
        let cbbtc = token("55");

        // Add a V2 WETH/USDC pool where 1 wei WETH truncates to 0 USDC,
        // yet 1 WETH swaps to ~2991 USDC and completes profitable multi-hop cycles.
        let trunc_pool_id = token("c1");
        graph
            .upsert_pool(PoolState {
                chain_id: 8453,
                pool_id: trunc_pool_id.clone(),
                kind: PoolKind::V2,
                token0: weth.clone(),
                token1: usdc.clone(),
                decimals0: 18,
                decimals1: 6,
                fee_pips: 3000,
                reserve0: Some(U256::from_u128(100_000_000_000_000_000_000)),
                reserve1: Some(U256::from_u128(300_000_000_000)),
                sqrt_price_x96: None,
                tick: None,
                liquidity: None,
                ticks: vec![],
                block_number: 21_000_000,
                v4_tick_spacing: None,
                bitmap_tick_spacing: None,
                timestamp_ms: 1_760_000_000_000,
            })
            .unwrap();

        // Confirm hop 1 literally truncates to 0 at min_amount_in = 1 wei.
        let one_wei_quote = graph
            .quote_pool(8453, &trunc_pool_id, &weth, U256::ONE)
            .unwrap();
        assert_eq!(one_wei_quote.amount_out, U256::ZERO);

        // Add aligned & slightly negative-spread cbBTC/WETH/USDC/AERO pools across
        // Slipstream and V3 to exercise pruning without false negatives.
        // 1 WETH = 0.05 cbBTC (8 dec vs 18 dec -> raw ratio 5e-12 -> tick ~ -260_234).
        graph
            .upsert_pool(PoolState {
                chain_id: 8453,
                pool_id: token("c2"),
                kind: PoolKind::V3,
                token0: weth.clone(),
                token1: cbbtc.clone(),
                decimals0: 18,
                decimals1: 8,
                fee_pips: 500,
                reserve0: None,
                reserve1: None,
                sqrt_price_x96: Some(sqrt_price_at_tick(-260_234).unwrap()),
                tick: Some(-260_234),
                liquidity: Some(1_000_000_000_000_000_000),
                ticks: vec![],
                block_number: 21_000_000,
                v4_tick_spacing: None,
                bitmap_tick_spacing: None,
                timestamp_ms: 1_760_000_000_000,
            })
            .unwrap();
        // 1 cbBTC = 60_000 USDC (8 dec vs 6 dec -> raw ratio 600 -> tick ~ 63_972).
        graph
            .upsert_pool(PoolState {
                chain_id: 8453,
                pool_id: token("c3"),
                kind: PoolKind::Slipstream,
                token0: cbbtc.clone(),
                token1: usdc.clone(),
                decimals0: 8,
                decimals1: 6,
                fee_pips: 500,
                reserve0: None,
                reserve1: None,
                sqrt_price_x96: Some(sqrt_price_at_tick(63_972).unwrap()),
                tick: Some(63_972),
                liquidity: Some(1_000_000_000_000_000),
                ticks: vec![],
                block_number: 21_000_000,
                v4_tick_spacing: None,
                bitmap_tick_spacing: None,
                timestamp_ms: 1_760_000_000_000,
            })
            .unwrap();
        // 0-fee exact break-even V2 pool pair to verify safety margin around rate=1.0.
        graph
            .upsert_pool(PoolState {
                chain_id: 8453,
                pool_id: token("c4"),
                kind: PoolKind::V2,
                token0: weth.clone(),
                token1: aero.clone(),
                decimals0: 18,
                decimals1: 18,
                fee_pips: 0,
                reserve0: Some(U256::from_u128(50_000_000_000_000_000_000)),
                reserve1: Some(U256::from_u128(300_000_000_000_000_000_000_000)),
                sqrt_price_x96: None,
                tick: None,
                liquidity: None,
                ticks: vec![],
                block_number: 21_000_000,
                v4_tick_spacing: None,
                bitmap_tick_spacing: None,
                timestamp_ms: 1_760_000_000_000,
            })
            .unwrap();

        let min_in = U256::ONE;
        let max_in = U256::from_u128(5_000_000_000_000_000_000);
        let bases = [weth.clone(), usdt];

        for max_hops in [2usize, 3, 4] {
            for (gas_l2, gas_l1, min_profit) in [
                (U256::ZERO, U256::ZERO, U256::ZERO),
                (
                    U256::from_u128(200_000_000_000_000),
                    U256::from_u128(50_000_000_000_000),
                    U256::from_u128(100_000_000_000_000),
                ),
            ] {
                let actual = graph
                    .scan_cycles(&bases, max_hops, min_in, max_in, gas_l2, gas_l1, min_profit)
                    .unwrap();
                let expected = reference_scan_cycles(
                    &graph, &bases, max_hops, min_in, max_in, gas_l2, gas_l1, min_profit,
                );
                assert_eq!(actual.cycles_evaluated, expected.cycles_evaluated);
                assert_eq!(actual.candidates, expected.candidates);
                assert!(!actual.candidates.is_empty());
            }
        }

        // Verify the 1-wei-truncating pool participates in a winning candidate.
        let report_1wei = graph
            .scan_cycles(
                std::slice::from_ref(&weth),
                3,
                min_in,
                max_in,
                U256::ZERO,
                U256::ZERO,
                U256::ONE,
            )
            .unwrap();
        assert!(
            report_1wei
                .candidates
                .iter()
                .any(|c| c.hops[0].pool_id == trunc_pool_id
                    && c.optimal_amount_in > U256::from_u64(1_000_000_000_000))
        );
    }

    #[test]
    fn prefilter_30_plus_pool_multidex_benchmark() {
        let mut graph = PoolGraph::new();
        let tokens: Vec<String> = (1u8..=6).map(|i| token(&format!("{i:02x}"))).collect();

        // Build 34 pools across all 15 pairs of 6 tokens (V2, V3, Slipstream, V4), aligned at
        // 1:1 raw ratio with 30 bps V2 / 15 bps CL fees, plus one +25 bps dislocated Slipstream
        // pool on (0, 1) and one tight 5 bps V3 pool on (0, 1) so 2-hop arb exists while
        // multi-hop aligned cycles (>=1000) are pruned by the spot upper-bound prefilter.
        let mut pool_counter = 1u16;
        let mut next_pool_id = |is_v4: bool| -> String {
            let id = pool_counter;
            pool_counter += 1;
            if is_v4 {
                format!("0x{id:064x}")
            } else {
                format!("0x{id:040x}")
            }
        };

        for i in 0..tokens.len() {
            for j in (i + 1)..tokens.len() {
                // Pool A: V2 aligned at 1:1 with 30 bps fee
                graph
                    .upsert_pool(PoolState {
                        chain_id: 8453,
                        pool_id: next_pool_id(false),
                        kind: PoolKind::V2,
                        token0: tokens[i].clone(),
                        token1: tokens[j].clone(),
                        decimals0: 18,
                        decimals1: 18,
                        fee_pips: 3000,
                        reserve0: Some(U256::from_u128(1_000_000_000_000_000_000_000)),
                        reserve1: Some(U256::from_u128(1_000_000_000_000_000_000_000)),
                        sqrt_price_x96: None,
                        tick: None,
                        liquidity: None,
                        ticks: vec![],
                        block_number: 22_000_000,
                        v4_tick_spacing: None,
                        bitmap_tick_spacing: None,
                        timestamp_ms: 1_794_000_000_000,
                    })
                    .unwrap();

                // Pool B: alternate across V3, Slipstream, and V4 (aligned at tick=0, 15 bps fee)
                let kind = match (i + j) % 3 {
                    0 => PoolKind::V3,
                    1 => PoolKind::Slipstream,
                    _ => PoolKind::V4,
                };
                graph
                    .upsert_pool(PoolState {
                        chain_id: 8453,
                        pool_id: next_pool_id(kind == PoolKind::V4),
                        kind,
                        token0: tokens[i].clone(),
                        token1: tokens[j].clone(),
                        decimals0: 18,
                        decimals1: 18,
                        fee_pips: 1500,
                        reserve0: None,
                        reserve1: None,
                        sqrt_price_x96: Some(sqrt_price_at_tick(0).unwrap()),
                        tick: Some(0),
                        liquidity: Some(500_000_000_000_000_000_000),
                        ticks: vec![],
                        block_number: 22_000_000,
                        v4_tick_spacing: None,
                        bitmap_tick_spacing: None,
                        timestamp_ms: 1_794_000_000_000,
                    })
                    .unwrap();
            }
        }

        // Add 4 extra pools (total 34 pools): one dislocated Slipstream (0, 1) at +28 ticks
        // (1 bps fee) paired with a 5 bps V3 (0, 1) at tick=0, plus two aligned Slipstream pools.
        for &(a, b, tick, fee) in &[
            (0usize, 1usize, 28i32, 100u32),
            (0, 1, 0, 500),
            (2, 3, 0, 500),
            (3, 4, 0, 500),
        ] {
            graph
                .upsert_pool(PoolState {
                    chain_id: 8453,
                    pool_id: next_pool_id(false),
                    kind: PoolKind::Slipstream,
                    token0: tokens[a].clone(),
                    token1: tokens[b].clone(),
                    decimals0: 18,
                    decimals1: 18,
                    fee_pips: fee,
                    reserve0: None,
                    reserve1: None,
                    sqrt_price_x96: Some(sqrt_price_at_tick(tick).unwrap()),
                    tick: Some(tick),
                    liquidity: Some(5_000_000_000_000_000_000_000),
                    ticks: vec![],
                    block_number: 22_000_000,
                    v4_tick_spacing: None,
                    bitmap_tick_spacing: None,
                    timestamp_ms: 1_794_000_000_000,
                })
                .unwrap();
        }
        assert!(graph.len() >= 30);

        let min_in = U256::from_u128(10_000_000_000_000_000);
        let max_in = U256::from_u128(10_000_000_000_000_000_000);
        let gas_l2 = U256::from_u128(200_000_000_000_000);
        let gas_l1 = U256::from_u128(50_000_000_000_000);
        let min_profit = U256::from_u128(100_000_000_000_000);

        let iterations = 5u32;
        let t0 = Instant::now();
        let mut last_cycles = 0usize;
        let mut last_candidates = 0usize;
        for _ in 0..iterations {
            let report = graph
                .scan_cycles(
                    std::slice::from_ref(&tokens[0]),
                    4,
                    min_in,
                    max_in,
                    gas_l2,
                    gas_l1,
                    min_profit,
                )
                .unwrap();
            last_cycles = report.cycles_evaluated;
            last_candidates = report.candidates.len();
        }
        let avg_us = t0.elapsed().as_micros() / u128::from(iterations);
        eprintln!(
            "34-pool 6-token 4-hop ({last_cycles} cycles, {last_candidates} candidates): prefiltered={avg_us} us/scan"
        );
        assert!(
            last_cycles >= 1000,
            "expected >= 1000 cycles, got {last_cycles}"
        );
        assert!(last_candidates >= 1);
        let budget_us: u128 = if cfg!(debug_assertions) {
            250_000
        } else {
            50_000
        };
        assert!(
            avg_us < budget_us,
            "34-pool scan_cycles took {avg_us} us/scan (budget < {budget_us} us)"
        );
    }

    #[test]
    fn per_hop_and_pool_kind_gas_model_scales_with_hops_and_penalizes_long_thin_cycles() {
        let (graph, weth, _) = build_six_pool_multidex_graph();
        let min_in = U256::from_u128(10_000_000_000_000_000);
        let max_in = U256::from_u128(5_000_000_000_000_000_000);
        let base_gas = U256::from_u128(100_000_000_000_000); // 0.0001 WETH fixed base
        let gas_l1 = U256::from_u128(50_000_000_000_000);
        let min_profit = U256::from_u128(100_000_000_000_000);
        let v2_hop_gas = U256::from_u128(200_000_000_000_000); // 0.0002 WETH per V2/Stable hop
        let cl_hop_gas = U256::from_u128(400_000_000_000_000); // 0.0004 WETH per V3/Slipstream/V4 hop

        let constant_report = graph
            .scan_cycles(
                std::slice::from_ref(&weth),
                4,
                min_in,
                max_in,
                base_gas,
                gas_l1,
                min_profit,
            )
            .unwrap();
        let per_hop_opts = ScanCyclesOptions {
            per_hop_gas_cost_in_base: v2_hop_gas,
            v2_hop_gas_cost_in_base: Some(v2_hop_gas),
            cl_hop_gas_cost_in_base: Some(cl_hop_gas),
            deduplicate_cycles: false,
            changed_pools: None,
        };
        let scaled_report = graph
            .scan_cycles_with_options(
                std::slice::from_ref(&weth),
                4,
                min_in,
                max_in,
                base_gas,
                gas_l1,
                min_profit,
                &per_hop_opts,
            )
            .unwrap();

        assert!(!constant_report.candidates.is_empty());
        assert!(!scaled_report.candidates.is_empty());
        assert!(scaled_report.candidates.len() <= constant_report.candidates.len());

        for cand in &scaled_report.candidates {
            let mut expected_gas = base_gas;
            for hop in &cand.hops {
                expected_gas = expected_gas
                    .checked_add(match hop.kind {
                        PoolKind::V2 | PoolKind::AerodromeStable => v2_hop_gas,
                        PoolKind::V3 | PoolKind::Slipstream | PoolKind::V4 => cl_hop_gas,
                    })
                    .unwrap();
            }
            assert_eq!(cand.gas_cost_in_base, expected_gas);
            assert_eq!(
                cand.amount_out
                    .checked_sub(cand.optimal_amount_in)
                    .unwrap()
                    .checked_sub(cand.gas_cost_in_base)
                    .unwrap()
                    .checked_sub(cand.l1_fee_in_base)
                    .unwrap(),
                cand.net_profit
            );
        }

        // Large per-hop CL penalty prunes 3/4-hop CL cycles while preserving strictly higher-edge short paths
        // when those clear the threshold, or rejects thin cycles whose per-hop cost exceeds gross spread.
        let prohibitive_cl_opts = ScanCyclesOptions {
            per_hop_gas_cost_in_base: v2_hop_gas,
            v2_hop_gas_cost_in_base: Some(v2_hop_gas),
            cl_hop_gas_cost_in_base: Some(U256::from_u128(5_000_000_000_000_000_000)),
            deduplicate_cycles: false,
            changed_pools: None,
        };
        let blocked_report = graph
            .scan_cycles_with_options(
                std::slice::from_ref(&weth),
                4,
                min_in,
                max_in,
                base_gas,
                gas_l1,
                min_profit,
                &prohibitive_cl_opts,
            )
            .unwrap();
        assert!(
            blocked_report.candidates.iter().all(|c| c
                .hops
                .iter()
                .all(|h| matches!(h.kind, PoolKind::V2 | PoolKind::AerodromeStable))),
            "CL-containing cycles exceeding gas must be rejected"
        );
    }

    #[test]
    fn deduplicate_cycles_eliminates_multi_base_rotated_duplicates() {
        let (graph, weth, _) = build_six_pool_multidex_graph();
        let aero = token("44");
        let min_in = U256::from_u128(10_000_000_000_000_000);
        let max_in = U256::from_u128(5_000_000_000_000_000_000);
        let gas_l2 = U256::from_u128(200_000_000_000_000);
        let gas_l1 = U256::from_u128(50_000_000_000_000);
        let min_profit = U256::from_u128(100_000_000_000_000);
        let bases = [weth, aero];

        let raw_report = graph
            .scan_cycles(&bases, 4, min_in, max_in, gas_l2, gas_l1, min_profit)
            .unwrap();
        let dedup_report = graph
            .scan_cycles_with_options(
                &bases,
                4,
                min_in,
                max_in,
                gas_l2,
                gas_l1,
                min_profit,
                &ScanCyclesOptions {
                    deduplicate_cycles: true,
                    ..ScanCyclesOptions::default()
                },
            )
            .unwrap();

        assert!(dedup_report.cycles_evaluated < raw_report.cycles_evaluated);
        assert!(dedup_report.candidates.len() < raw_report.candidates.len());

        let mut seen_rotations = BTreeSet::new();
        for cand in &dedup_report.candidates {
            let rot = canonical_hop_rotation(&cand.hops);
            assert!(
                seen_rotations.insert((cand.chain_id, rot)),
                "duplicate rotated cycle emitted"
            );
        }
    }

    #[test]
    fn incremental_changed_pools_scan_matches_full_scan_on_affected_routes_with_fewer_evaluations()
    {
        let (graph, weth, usdt) = build_six_pool_multidex_graph();
        let min_in = U256::from_u128(10_000_000_000_000_000);
        let max_in = U256::from_u128(5_000_000_000_000_000_000);
        let gas_l2 = U256::from_u128(200_000_000_000_000);
        let gas_l1 = U256::from_u128(50_000_000_000_000);
        let min_profit = U256::from_u128(100_000_000_000_000);
        let bases = [weth, usdt];
        let changed_pool = format!("0x{}", "a5".repeat(32));

        let full_report = graph
            .scan_cycles(&bases, 4, min_in, max_in, gas_l2, gas_l1, min_profit)
            .unwrap();
        let expected_affected: Vec<CycleCandidate> = full_report
            .candidates
            .iter()
            .filter(|c| c.hops.iter().any(|h| h.pool_id == changed_pool))
            .cloned()
            .collect();
        assert!(!expected_affected.is_empty());
        assert!(expected_affected.len() < full_report.candidates.len());

        let inc_report = graph
            .scan_cycles_with_options(
                &bases,
                4,
                min_in,
                max_in,
                gas_l2,
                gas_l1,
                min_profit,
                &ScanCyclesOptions {
                    changed_pools: Some(vec![changed_pool.to_ascii_uppercase()]),
                    ..ScanCyclesOptions::default()
                },
            )
            .unwrap();

        assert_eq!(inc_report.candidates, expected_affected);
        assert!(inc_report.cycles_evaluated < full_report.cycles_evaluated);

        // Empty changed_pools skips every route cleanly.
        let empty_inc = graph
            .scan_cycles_with_options(
                &bases,
                4,
                min_in,
                max_in,
                gas_l2,
                gas_l1,
                min_profit,
                &ScanCyclesOptions {
                    changed_pools: Some(Vec::new()),
                    ..ScanCyclesOptions::default()
                },
            )
            .unwrap();
        assert_eq!(empty_inc.cycles_evaluated, 0);
        assert!(empty_inc.candidates.is_empty());
    }

    #[test]
    fn batch_matches_independent_scans_with_distinct_anchors_and_costs() {
        let (graph, weth, usdt) = build_six_pool_multidex_graph();
        let first = CycleScanRequest {
            base_tokens: vec![weth],
            max_hops: 4,
            min_amount_in: U256::from_u128(10_000_000_000_000_000),
            max_amount_in: U256::from_u128(5_000_000_000_000_000_000),
            gas_cost_in_base: U256::from_u128(200_000_000_000_000),
            l1_fee_in_base: U256::from_u128(50_000_000_000_000),
            min_net_profit: U256::ONE,
            options: ScanCyclesOptions::default(),
        };
        let second = CycleScanRequest {
            base_tokens: vec![usdt],
            min_amount_in: U256::from_u64(5_000),
            max_amount_in: U256::from_u64(5_015),
            gas_cost_in_base: U256::from_u64(3),
            l1_fee_in_base: U256::ONE,
            options: ScanCyclesOptions {
                changed_pools: Some(vec![token("a1").to_ascii_uppercase()]),
                v2_hop_gas_cost_in_base: Some(U256::from_u64(2)),
                ..Default::default()
            },
            ..first.clone()
        };
        let scans = [first, second];
        let reports = graph.scan_cycles_batch(&scans).unwrap();
        assert_eq!(reports.len(), 2);
        assert_eq!(reports[0].elapsed_ns, reports[1].elapsed_ns);
        assert!(!reports[0].candidates.is_empty());
        assert!(!reports[0].sizing_residuals.is_empty());

        for (mut actual, request) in reports.into_iter().zip(scans) {
            let expected = graph
                .scan_cycles_with_options(
                    &request.base_tokens,
                    request.max_hops,
                    request.min_amount_in,
                    request.max_amount_in,
                    request.gas_cost_in_base,
                    request.l1_fee_in_base,
                    request.min_net_profit,
                    &request.options,
                )
                .unwrap();
            actual.elapsed_ns = expected.elapsed_ns;
            assert_eq!(actual, expected);
        }
    }

    #[test]
    fn resident_graph_refreshes_rates_and_rejects_partial_updates() {
        let anchor = token("11");
        let make_pool = |id, r0, r1| PoolState {
            chain_id: 8453,
            pool_id: token(id),
            kind: PoolKind::V2,
            token0: anchor.clone(),
            token1: token("22"),
            decimals0: 18,
            decimals1: 18,
            fee_pips: 3000,
            reserve0: Some(U256::from_u64(r0)),
            reserve1: Some(U256::from_u64(r1)),
            sqrt_price_x96: None,
            tick: None,
            liquidity: None,
            ticks: Vec::new(),
            block_number: 1,
            v4_tick_spacing: None,
            bitmap_tick_spacing: None,
            timestamp_ms: 1,
        };
        let initial = make_pool("a1", 615, 1497);
        let other = make_pool("a2", 615, 1497);
        let mut graph = PoolGraph::new();
        graph
            .upsert_pools(vec![initial.clone(), other.clone()])
            .unwrap();
        let scan = |graph: &PoolGraph| {
            graph
                .scan_cycles(
                    std::slice::from_ref(&anchor),
                    2,
                    U256::ONE,
                    U256::from_u64(250),
                    U256::ZERO,
                    U256::ZERO,
                    U256::ONE,
                )
                .unwrap()
        };
        assert!(scan(&graph).candidates.is_empty());
        assert!(graph.topology.get().is_some());

        let mut repriced = make_pool("a2", 1730, 1521);
        repriced.block_number = 2;
        let conflict = make_pool("a1", 616, 1497);
        assert!(matches!(
            graph.upsert_pools(vec![repriced.clone(), conflict]),
            Err(GraphArbError::ConflictingPoolSnapshot { .. })
        ));
        assert_eq!(graph.get_pool(8453, &other.pool_id), Some(&other));
        assert!(scan(&graph).candidates.is_empty());

        graph.upsert_pools(vec![repriced.clone()]).unwrap();
        assert!(graph.topology.get().is_some());
        let mut warm = scan(&graph);
        assert_eq!(warm.candidates[0].net_profit, U256::from_u64(135));
        let mut rebuilt = PoolGraph::new();
        rebuilt
            .upsert_pools(vec![repriced.clone(), initial])
            .unwrap();
        let cold = scan(&rebuilt);
        warm.elapsed_ns = cold.elapsed_ns;
        assert_eq!(warm, cold);

        let mut high_fee = repriced.clone();
        high_fee.block_number = 3;
        high_fee.fee_pips = 900_000;
        graph.upsert_pool(high_fee).unwrap();
        assert!(graph.topology.get().is_some());
        assert!(scan(&graph).candidates.is_empty());
        repriced.block_number = 4;
        graph.upsert_pool(repriced).unwrap();
        assert!(graph.topology.get().is_some());
        assert_eq!(scan(&graph).candidates, cold.candidates);

        graph.upsert_pool(make_pool("a0", 615, 1497)).unwrap();
        assert!(graph.topology.get().is_none());
        assert_eq!(scan(&graph).cycles_evaluated, 6);
    }

    fn make_v2_pool_named(id: &str, token0: &str, token1: &str, r0: u128, r1: u128) -> PoolState {
        PoolState {
            chain_id: 8453,
            pool_id: id.into(),
            kind: PoolKind::V2,
            token0: token0.into(),
            token1: token1.into(),
            decimals0: 18,
            decimals1: 18,
            fee_pips: 3000,
            reserve0: Some(U256::from_u128(r0)),
            reserve1: Some(U256::from_u128(r1)),
            sqrt_price_x96: None,
            tick: None,
            liquidity: None,
            ticks: Vec::new(),
            v4_tick_spacing: None,
            bitmap_tick_spacing: None,
            block_number: 100,
            timestamp_ms: 1_000_000,
        }
    }

    fn make_cl_pool(id: &str, kind: PoolKind, tick: i32, liquidity: u128) -> PoolState {
        PoolState {
            chain_id: 8453,
            pool_id: id.into(),
            kind,
            token0: "t0".into(),
            token1: "t1".into(),
            decimals0: 18,
            decimals1: 18,
            fee_pips: 3000,
            reserve0: None,
            reserve1: None,
            sqrt_price_x96: Some(sqrt_price_at_tick(tick).unwrap()),
            tick: Some(tick),
            liquidity: Some(liquidity),
            ticks: Vec::new(),
            v4_tick_spacing: None,
            bitmap_tick_spacing: None,
            block_number: 100,
            timestamp_ms: 1_000_000,
        }
        .normalized_and_validated()
        .unwrap()
    }

    fn make_route(
        id: &str,
        anchor: &str,
        steps: Vec<(&str, &str)>,
        amount_in: u128,
        gas_cost: u128,
        failure_cost: u128,
        min_net: &str,
    ) -> BatchRouteInput {
        BatchRouteInput {
            route_id: id.into(),
            anchor_token: anchor.into(),
            steps: steps
                .into_iter()
                .map(|(pool_id, token_in)| RouteStep {
                    chain_id: 8453,
                    pool_id: pool_id.into(),
                    token_in: token_in.into(),
                })
                .collect(),
            amount_in: U256::from_u128(amount_in),
            gas_cost_in_anchor: U256::from_u128(gas_cost),
            failure_cost_in_anchor: U256::from_u128(failure_cost),
            min_net_in_anchor: min_net.into(),
            warm_pool_discount_in_anchor: U256::ZERO,
            base_tx_amortization_in_anchor: U256::ZERO,
        }
    }

    #[test]
    fn signed_u512_handles_beyond_i128_and_invalid_inputs() {
        let big = U256::MAX;
        let doubled = SignedU512::from_u256(big)
            .checked_add(SignedU512::from_u256(big))
            .unwrap();
        let dec = doubled.to_dec_string();
        assert_eq!(SignedU512::from_dec_str(&dec).unwrap(), doubled);
        let neg_doubled = SignedU512::ZERO.checked_sub(doubled).unwrap();
        let neg_dec = neg_doubled.to_dec_string();
        assert!(neg_dec.starts_with('-'));
        assert_eq!(SignedU512::from_dec_str(&neg_dec).unwrap(), neg_doubled);
        assert!(neg_doubled < SignedU512::ZERO);
        assert!(SignedU512::ZERO < doubled);
        assert_eq!(SignedU512::from_dec_str("-0").unwrap(), SignedU512::ZERO);
        assert_eq!(SignedU512::from_dec_str("+0").unwrap(), SignedU512::ZERO);
        assert_eq!(SignedU512::ZERO.to_dec_string(), "0");
        for bad in ["", "-", "+", "abc", " 1", "1 ", "--1"] {
            assert!(
                matches!(
                    SignedU512::from_dec_str(bad),
                    Err(GraphArbError::InvalidSignedInt(_))
                ),
                "expected error for {bad:?}"
            );
        }
    }

    #[test]
    fn apply_exact_in_mutates_state_for_all_pool_kinds() {
        // V2
        let v2 = make_v2_pool_named("v2", "t0", "t1", 1_000_000, 2_000_000);
        let q0 = v2.quote_exact_in("t0", U256::from_u64(100_000)).unwrap();
        let (v2_after, q1) = v2.apply_exact_in("t0", U256::from_u64(100_000)).unwrap();
        assert_eq!(q0, q1);
        assert_eq!(v2_after.reserve0, Some(U256::from_u64(1_100_000)));
        assert_eq!(
            v2_after.reserve1,
            Some(
                U256::from_u64(2_000_000)
                    .checked_sub(q1.amount_out)
                    .unwrap()
            )
        );
        let q_next = v2_after
            .quote_exact_in("t0", U256::from_u64(100_000))
            .unwrap();
        assert!(q_next.amount_out < q1.amount_out);
        let q_rev_before = v2.quote_exact_in("t1", U256::from_u64(100_000)).unwrap();
        let q_rev_after = v2_after
            .quote_exact_in("t1", U256::from_u64(100_000))
            .unwrap();
        assert!(q_rev_after.amount_out > q_rev_before.amount_out);

        // AerodromeStable
        let mut stable = make_v2_pool_named(
            "st",
            "t0",
            "t1",
            1_000_000_000_000_000_000_000,
            1_000_000_000_000_000_000_000,
        );
        stable.kind = PoolKind::AerodromeStable;
        stable.fee_pips = 400;
        let stable_in = U256::from_u128(200_000_000_000_000_000_000);
        let sq0 = stable.quote_exact_in("t0", stable_in).unwrap();
        let (stable_after, sq1) = stable.apply_exact_in("t0", stable_in).unwrap();
        assert_eq!(sq0, sq1);
        assert_eq!(
            stable_after.reserve0,
            Some(U256::from_u128(1_200_000_000_000_000_000_000))
        );
        assert_eq!(
            stable_after.reserve1,
            Some(
                U256::from_u128(1_000_000_000_000_000_000_000)
                    .checked_sub(sq1.amount_out)
                    .unwrap()
            )
        );
        let sq_next = stable_after.quote_exact_in("t0", stable_in).unwrap();
        assert!(sq_next.amount_out < sq1.amount_out);

        // V3, Slipstream, V4
        for kind in [PoolKind::V3, PoolKind::Slipstream, PoolKind::V4] {
            let pool = make_cl_pool("cl", kind, 0, 10_000_000);
            let before_p = pool.sqrt_price_x96.unwrap();
            let cq0 = pool.quote_exact_in("t0", U256::from_u64(500_000)).unwrap();
            let (after_zfo, cq1) = pool.apply_exact_in("t0", U256::from_u64(500_000)).unwrap();
            assert_eq!(cq0, cq1);
            assert!(after_zfo.sqrt_price_x96.unwrap() < before_p);
            assert!(after_zfo.tick.unwrap() <= pool.tick.unwrap());
            assert_eq!(after_zfo.liquidity, pool.liquidity);
            let cq_next = after_zfo
                .quote_exact_in("t0", U256::from_u64(500_000))
                .unwrap();
            assert!(cq_next.amount_out < cq1.amount_out);

            let (after_ofz, _) = pool.apply_exact_in("t1", U256::from_u64(500_000)).unwrap();
            assert!(after_ofz.sqrt_price_x96.unwrap() > before_p);
        }
    }

    #[test]
    fn batch_sim_validation_rejects_malformed_inputs() {
        let mut graph = PoolGraph::new();
        graph
            .upsert_pools(vec![
                make_v2_pool_named("p1", "a", "b", 10_000, 20_000),
                make_v2_pool_named("p2", "a", "b", 10_000, 10_000),
            ])
            .unwrap();
        assert!(matches!(
            graph.simulate_route_batch(&[]),
            Err(GraphArbError::InvalidBatch(_))
        ));
        let good = make_route("r1", "a", vec![("p1", "a"), ("p2", "b")], 100, 0, 5, "0");
        assert!(matches!(
            graph.simulate_route_batch(&[good.clone(), good.clone()]),
            Err(GraphArbError::InvalidBatch(_))
        ));
        let mut empty_steps = good.clone();
        empty_steps.steps.clear();
        assert!(matches!(
            graph.simulate_route_batch(&[empty_steps]),
            Err(GraphArbError::EmptyRoute)
        ));
        let bad_anchor = make_route("r_anchor", "a", vec![("p1", "a")], 100, 0, 5, "0");
        assert!(matches!(
            graph.simulate_route_batch(&[bad_anchor]),
            Err(GraphArbError::RouteTokenMismatch { .. })
        ));
        let mut bad_signed = good;
        bad_signed.min_net_in_anchor = "nope".into();
        assert!(matches!(
            graph.simulate_route_batch(&[bad_signed]),
            Err(GraphArbError::InvalidSignedInt(_))
        ));
    }

    #[test]
    fn batch_sim_shared_pool_contention_and_order_dependence() {
        let mut graph = PoolGraph::new();
        graph
            .upsert_pools(vec![
                make_v2_pool_named("p_rich", "a", "b", 1_000, 2_200),
                make_v2_pool_named("p_ref", "a", "b", 1_000, 1_000),
            ])
            .unwrap();
        let r_big = make_route(
            "big",
            "a",
            vec![("p_rich", "a"), ("p_ref", "b")],
            180,
            10,
            5,
            "0",
        );
        let r_small = make_route(
            "small",
            "a",
            vec![("p_rich", "a"), ("p_ref", "b")],
            60,
            10,
            5,
            "0",
        );

        let report_big_first = graph
            .simulate_route_batch(&[r_big.clone(), r_small.clone()])
            .unwrap();
        let report_small_first = graph.simulate_route_batch(&[r_small, r_big]).unwrap();

        assert_eq!(report_big_first.independent_outcomes[0].status, "executed");
        assert_eq!(report_big_first.independent_outcomes[1].status, "executed");
        let ord_tot_big =
            SignedU512::from_dec_str(&report_big_first.ordered_total_net_signed).unwrap();
        let ind_tot_big =
            SignedU512::from_dec_str(&report_big_first.independent_total_net_signed).unwrap();
        assert!(ord_tot_big < ind_tot_big);

        let ord_tot_small =
            SignedU512::from_dec_str(&report_small_first.ordered_total_net_signed).unwrap();
        assert_ne!(ord_tot_big, ord_tot_small);
        assert_ne!(
            report_big_first.ordered_outcomes[0].amount_out,
            report_small_first.ordered_outcomes[1].amount_out
        );
    }

    #[test]
    fn batch_sim_warm_pool_discount_and_base_tx_amortization() {
        let mut graph = PoolGraph::new();
        graph
            .upsert_pools(vec![
                make_v2_pool_named("p1", "a", "b", 10_000, 20_000),
                make_v2_pool_named("p2", "a", "b", 10_000, 10_000),
                make_v2_pool_named("p3", "a", "b", 10_000, 20_000),
            ])
            .unwrap();
        let mut r1 = make_route("r1", "a", vec![("p1", "a"), ("p2", "b")], 100, 20, 5, "0");
        r1.warm_pool_discount_in_anchor = U256::from_u64(7);
        r1.base_tx_amortization_in_anchor = U256::from_u64(10);

        let mut r2 = make_route("r2", "a", vec![("p3", "a"), ("p2", "b")], 100, 20, 5, "0");
        r2.warm_pool_discount_in_anchor = U256::from_u64(7);
        r2.base_tx_amortization_in_anchor = U256::from_u64(10);

        // r3 exceeds gas cost with discounts -> effective_cost saturates to 0
        let mut r3 = make_route("r3", "a", vec![("p1", "a"), ("p2", "b")], 50, 20, 5, "0");
        r3.warm_pool_discount_in_anchor = U256::from_u64(15);
        r3.base_tx_amortization_in_anchor = U256::from_u64(10);

        let report = graph.simulate_route_batch(&[r1, r2, r3]).unwrap();
        assert_eq!(report.ordered_executed_count, 3);
        assert_eq!(report.ordered_outcomes[0].cold_pools_touched, 2);
        assert_eq!(report.ordered_outcomes[0].warm_pools_reused, 0);
        assert_eq!(
            report.ordered_outcomes[0].effective_cost,
            U256::from_u64(20)
        );

        assert_eq!(report.ordered_outcomes[1].cold_pools_touched, 1);
        assert_eq!(report.ordered_outcomes[1].warm_pools_reused, 1);
        // 20 - 1*7 - 10 = 3
        assert_eq!(report.ordered_outcomes[1].effective_cost, U256::from_u64(3));

        assert_eq!(report.ordered_outcomes[2].cold_pools_touched, 0);
        assert_eq!(report.ordered_outcomes[2].warm_pools_reused, 2);
        // 20 - 2*15 - 10 -> saturates at 0
        assert_eq!(report.ordered_outcomes[2].effective_cost, U256::ZERO);
        assert_eq!(report.warm_pools_reused_total, 3);
    }

    #[test]
    fn batch_sim_reverted_and_below_min_net_preserve_state_and_warm_set() {
        let mut graph = PoolGraph::new();
        let cl_tiny = PoolState {
            chain_id: 8453,
            pool_id: "cl_tiny".into(),
            kind: PoolKind::V4,
            token0: "t0".into(),
            token1: "t1".into(),
            decimals0: 18,
            decimals1: 18,
            fee_pips: 3000,
            reserve0: None,
            reserve1: None,
            sqrt_price_x96: Some(sqrt_price_at_tick(-254).unwrap()),
            tick: Some(-254),
            liquidity: Some(10_000),
            ticks: vec![TickLiquidity {
                tick: -258,
                liquidity_net: 10_000,
            }],
            v4_tick_spacing: Some(1),
            bitmap_tick_spacing: None,
            block_number: 100,
            timestamp_ms: 1_000_000,
        }
        .normalized_and_validated()
        .unwrap();
        graph
            .upsert_pools(vec![
                make_v2_pool_named("p1", "a", "b", 10_000, 20_000),
                make_v2_pool_named("p2", "a", "b", 10_000, 10_000),
                make_v2_pool_named("p_t0", "a", "t0", 10_000, 10_000),
                make_v2_pool_named("p_t1", "t1", "a", 10_000, 10_000),
                cl_tiny,
            ])
            .unwrap();

        let r_revert = make_route(
            "revert",
            "a",
            vec![("p_t0", "a"), ("cl_tiny", "t0"), ("p_t1", "t1")],
            500,
            10,
            7,
            "0",
        );
        let r_below = make_route(
            "below",
            "a",
            vec![("p1", "a"), ("p2", "b")],
            100,
            10,
            5,
            "999999",
        );
        let mut r_after = make_route(
            "after",
            "a",
            vec![("p1", "a"), ("p2", "b")],
            100,
            10,
            5,
            "0",
        );
        r_after.warm_pool_discount_in_anchor = U256::from_u64(5);
        r_after.base_tx_amortization_in_anchor = U256::from_u64(5);

        let report = graph
            .simulate_route_batch(&[r_revert, r_below, r_after])
            .unwrap();
        assert_eq!(report.ordered_outcomes[0].status, "reverted");
        assert_eq!(report.ordered_outcomes[0].failure_hop, Some(1));
        assert_eq!(report.ordered_outcomes[0].gross_profit_signed, "0");
        assert_eq!(report.ordered_outcomes[0].effective_cost, U256::from_u64(7));
        assert_eq!(report.ordered_outcomes[0].net_profit_signed, "-7");

        assert_eq!(report.ordered_outcomes[1].status, "below_min_net");
        assert_eq!(report.ordered_outcomes[1].failure_hop, None);

        // r_after must see unmutated pool state and cold pools (neither r_revert nor r_below executed).
        assert_eq!(report.ordered_outcomes[2].status, "executed");
        assert_eq!(report.ordered_outcomes[2].warm_pools_reused, 0);
        assert_eq!(report.ordered_outcomes[2].cold_pools_touched, 2);
        assert_eq!(
            report.ordered_outcomes[2].effective_cost,
            U256::from_u64(10)
        );
        assert_eq!(
            report.ordered_outcomes[2].amount_out,
            report.independent_outcomes[2].amount_out
        );
        assert_eq!(report.ordered_executed_count, 1);
        assert_eq!(report.warm_pools_reused_total, 0);

        let after_net =
            SignedU512::from_dec_str(&report.ordered_outcomes[2].net_profit_signed).unwrap();
        let expected_total = after_net
            .checked_add(SignedU512::from_dec_str("-7").unwrap())
            .unwrap();
        assert_eq!(
            report.ordered_total_net_signed,
            expected_total.to_dec_string()
        );
    }

    #[test]
    fn combo_optimize_rescues_conditional_route_and_splits_components() {
        let mut graph = PoolGraph::new();
        graph
            .upsert_pools(vec![
                make_v2_pool_named("p1", "a", "b", 10_000, 22_000),
                make_v2_pool_named("p2", "a", "b", 10_000, 10_000),
                // Disjoint component
                make_v2_pool_named("q1", "a", "c", 10_000, 22_000),
                make_v2_pool_named("q2", "a", "c", 10_000, 10_000),
            ])
            .unwrap();

        let r_a = make_route("A", "a", vec![("p1", "a"), ("p2", "b")], 200, 20, 5, "0");
        // Standalone net of B is slightly negative because cold gas=60 exceeds gross (~50),
        // but when executed after A it gets warm_pool_discount=25 per pool (2 pools = 50)
        // + base_tx_amortization=10 -> effective_cost = 0 -> positive marginal net!
        let mut r_b = make_route("B", "a", vec![("p1", "a"), ("p2", "b")], 50, 60, 5, "0");
        r_b.warm_pool_discount_in_anchor = U256::from_u64(25);
        r_b.base_tx_amortization_in_anchor = U256::from_u64(10);

        let r_c = make_route("C", "a", vec![("q1", "a"), ("q2", "c")], 150, 15, 5, "0");

        let candidates = vec![r_a, r_b, r_c];

        // With allow_conditional_negative_standalone = false, B is skipped
        let opts_strict = ComboOptimizeOptions {
            max_bundle_size: 2,
            beam_width: 8,
            max_evals: 100,
            allow_conditional_negative_standalone: false,
            min_marginal_net: U256::ZERO,
        };
        let strict_rep = graph
            .optimize_combo_routes(&candidates, &opts_strict)
            .unwrap();
        assert_eq!(strict_rep.conflict_component_count, 2);
        assert!(!strict_rep.selected_route_ids.contains(&"B".to_string()));
        assert!(strict_rep.selected_route_ids.contains(&"A".to_string()));
        assert!(strict_rep.selected_route_ids.contains(&"C".to_string()));

        // With allow_conditional_negative_standalone = true, B is rescued for BOTH size=2 and size=3
        for max_bundle_size in [2, 3] {
            let opts_rescue = ComboOptimizeOptions {
                max_bundle_size,
                beam_width: 8,
                max_evals: 100,
                allow_conditional_negative_standalone: true,
                min_marginal_net: U256::ZERO,
            };
            let rescue_rep = graph
                .optimize_combo_routes(&candidates, &opts_rescue)
                .unwrap();
            assert_eq!(rescue_rep.conflict_component_count, 2);
            assert!(rescue_rep.selected_route_ids.contains(&"A".to_string()));
            assert!(rescue_rep.selected_route_ids.contains(&"B".to_string()));
            assert!(rescue_rep.selected_route_ids.contains(&"C".to_string()));
            let a_pos = rescue_rep
                .selected_route_ids
                .iter()
                .position(|id| id == "A")
                .unwrap();
            let b_pos = rescue_rep
                .selected_route_ids
                .iter()
                .position(|id| id == "B")
                .unwrap();
            assert!(a_pos < b_pos);
            let strict_tot =
                SignedU512::from_dec_str(&strict_rep.ordered_report.ordered_total_net_signed)
                    .unwrap();
            let rescue_tot =
                SignedU512::from_dec_str(&rescue_rep.ordered_report.ordered_total_net_signed)
                    .unwrap();
            assert!(rescue_tot > strict_tot);
            let inc = SignedU512::from_dec_str(&rescue_rep.incremental_net_signed).unwrap();
            let best_sa = SignedU512::from_dec_str(&rescue_rep.best_standalone_net_signed).unwrap();
            assert_eq!(rescue_tot.checked_sub(best_sa).unwrap(), inc);
        }

        // High min_marginal_net blocks B rescue
        let opts_high_min = ComboOptimizeOptions {
            max_bundle_size: 2,
            beam_width: 8,
            max_evals: 100,
            allow_conditional_negative_standalone: true,
            min_marginal_net: U256::from_u64(10_000),
        };
        let high_min_rep = graph
            .optimize_combo_routes(&candidates, &opts_high_min)
            .unwrap();
        assert!(!high_min_rep.selected_route_ids.contains(&"B".to_string()));
    }

    #[test]
    fn combo_optimize_price_shift_rescue_without_gas_discounts() {
        // Route A adds b and removes a on p_mid, shifting its price so route B
        // (a -> b on p_mid, b -> a on p_exit) flips from negative standalone net
        // to positive conditional net with zero gas discounts.
        let mut graph = PoolGraph::new();
        graph
            .upsert_pools(vec![
                make_v2_pool_named("p_rich_b", "a", "b", 1_000, 5_000),
                make_v2_pool_named("p_mid", "a", "b", 1_000, 1_000),
                make_v2_pool_named("p_exit", "a", "b", 1_000, 900),
            ])
            .unwrap();
        // A: a -> b on p_rich_b, b -> a on p_mid (adds lots of b to p_mid!)
        let r_a = make_route(
            "shift_a",
            "a",
            vec![("p_rich_b", "a"), ("p_mid", "b")],
            400,
            10,
            5,
            "0",
        );
        // B: a -> b on p_mid, b -> a on p_exit.
        // Standalone: p_mid (1000/1000) -> p_exit (1000/900) is borderline/negative after gas=10.
        // After A pushes b into p_mid, p_mid has much more b per a -> B becomes strongly profitable!
        let r_b = make_route(
            "rescued_b",
            "a",
            vec![("p_mid", "a"), ("p_exit", "b")],
            100,
            10,
            5,
            "0",
        );

        let standalone = graph
            .simulate_route_batch(&[r_a.clone(), r_b.clone()])
            .unwrap();
        assert_eq!(standalone.independent_outcomes[0].status, "executed");
        assert_eq!(standalone.independent_outcomes[1].status, "below_min_net");
        let b_standalone_net =
            SignedU512::from_dec_str(&standalone.independent_outcomes[1].net_profit_signed)
                .unwrap();
        assert!(b_standalone_net < SignedU512::ZERO);
        assert_eq!(standalone.ordered_outcomes[1].status, "executed");
        let b_after_a_net =
            SignedU512::from_dec_str(&standalone.ordered_outcomes[1].net_profit_signed).unwrap();
        assert!(b_after_a_net > SignedU512::ZERO);

        let report = graph
            .optimize_combo_routes(
                &[r_b, r_a],
                &ComboOptimizeOptions {
                    max_bundle_size: 2,
                    beam_width: 8,
                    max_evals: 100,
                    allow_conditional_negative_standalone: true,
                    min_marginal_net: U256::ZERO,
                },
            )
            .unwrap();
        assert_eq!(report.selected_route_ids, vec!["shift_a", "rescued_b"]);
        assert_eq!(report.best_standalone_route_id.as_deref(), Some("shift_a"));
        let inc = SignedU512::from_dec_str(&report.incremental_net_signed).unwrap();
        assert_eq!(inc, b_after_a_net);
    }
}
