#![forbid(unsafe_code)]
//! Pure checked-integer, zero-float single-FFI Disjoint Dual-Deep 2-tx Whale Split &
//! Joint-Block Arbitrator kernel (`oasis_evaluate_reth_dual_deep_2tx_json`).
//!
//! Maintains 0-wei bit-for-bit parity against Python
//! `src/oasis_agent/fastpath/reth_dual_deep_whale.py` (`explicit_pool_snapshot` mode):
//! - Reuses `crate::cl_multitick::{quote_pool_multitick_exact_out, optimize_cl_split_ladder}`
//!   for Ekubo Direct (`ETH -> rETH`) with ZERO duplicated concentrated-liquidity math.
//! - Reuses `crate::wsteth_two_hop::evaluate_wsteth_two_hop` for disjoint `wstETH` Two-Hop
//!   (`ETH -> wstETH` on Ekubo + `wstETH -> rETH` on Uniswap v4) with ZERO duplicated math
//!   and ZERO intermediate FFI round-trips.
//! - Memoizes per-size quotes in RAM (`HashMap<U256, Option<...>>`) and pre-warms Stage-1
//!   grid points across all surges in full 32-size batches so multi-surge & multi-base-fee
//!   sweeps run in microseconds/milliseconds.
//! - Exact pure-integer 2D grid + marginal water-fill + capacity/peak boundaries + 128-iter
//!   coordinate/transfer refinement, exact `_STRATEGY_TIE_RANK` tie-breaking, exact summary
//!   aggregation, locked authority flags, and canonical sorted-key `result_sha256`.
//!
//! Safety invariants:
//! - Zero floating-point arithmetic (`f32`/`f64` are never used; JSON floats fail closed).
//! - Zero `unsafe` code (`#![forbid(unsafe_code)]`).
//! - Zero `unwrap()` / `expect()` panics in library code; all arithmetic is checked
//!   (`U256` / `U512` / `SignedU512` / `u64`).
//! - Zero signing, key, RPC, or broadcast authority: every response permanently locks
//!   `shadow_only = true`, `execution_eligible = false`, `release_permitted = false`,
//!   `promotion_evaluated = false`, and `counts_toward_direct_5bps_gate = false`.

use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use serde::{Deserialize, Deserializer, Serialize, de};
use sha2::{Digest, Sha256};
use thiserror::Error;

use crate::cl_depth::{BPS_SCALE, ClDepthError, ClDepthPoolInput, EKUBO_ETH_RETH_VENUE, WAD};
use crate::cl_multitick::{
    ClSplitLadderRequest, DEFAULT_MAX_TICK_STEPS, MAX_SPLIT_LADDER_PROBE_SIZES, TickLiquidityDelta,
    optimize_cl_split_ladder, quote_pool_multitick_exact_out,
};
use crate::reth_arbiter::{SignedU512, checked_mul_u512_u64, div_rem_u512_by_u64};
use crate::u256_math::{U256, U512, div_rem_u256, mul_div_down, mul_u256_to_u512};
use crate::wsteth_two_hop::{
    EkuboWstethPoolInput, MAX_SIZES_PER_BATCH, MAX_TICKS_PER_POOL, MIN_TICKS_PER_POOL,
    UNIV4_WSTETH_RETH_PRIMARY_VENUE, UniV4WstethPoolInput, WstethTickInput, WstethTwoHopError,
    WstethTwoHopRequest, evaluate_wsteth_two_hop,
};

pub const RETH_DUAL_DEEP_2TX_SCHEMA: &str = "oasis.rust-reth-dual-deep-2tx.v1";
pub const CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT: &str = "explicit_pool_snapshot";

pub const WAD_U256: U256 = U256::from_u128(WAD);
pub const MIN_TX_GAS: u64 = 21_000;
pub const MAX_SURGES: usize = 32;
pub const MAX_BASE_FEES: usize = 16;
pub const MIN_SPLIT_GRID_STEPS: usize = 4;
pub const MAX_SPLIT_GRID_STEPS: usize = 100;
pub const DEFAULT_SPLIT_GRID_STEPS: usize = 40;
pub const DEFAULT_BRIBE_SHARE_BPS: u64 = 9_000;
pub const DEFAULT_EKUBO_0D_GAS: u64 = 225_950;
pub const DEFAULT_WSTETH_TWO_HOP_0D_GAS: u64 = 334_495;
pub const DEFAULT_SEQUENTIAL_2TX_GAS: u64 = DEFAULT_EKUBO_0D_GAS + DEFAULT_WSTETH_TWO_HOP_0D_GAS;
pub const DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS: u64 = 395_000;
pub const DEFAULT_MIN_NET_PROFIT_WEI: u64 = 1;
pub const DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI: u64 = 1_000_000_000_000_000;

pub const STRATEGY_EKUBO_DIRECT_ONLY: &str = "ekubo_direct_only";
pub const STRATEGY_WSTETH_TWO_HOP_ONLY: &str = "wsteth_two_hop_only";
pub const STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: &str = "dual_deep_sequential_2tx";
pub const STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL: &str =
    "dual_deep_atomic_1tx_counterfactual";
pub const WINNER_NONE_PROFITABLE: &str = "none_profitable";

const INT128_BOUND_U256: U256 = U256::from_u128(1u128 << 127);
const WAD_U64: u64 = 1_000_000_000_000_000_000;
const WEI_TO_6DEC_DIVISOR: u64 = 1_000_000_000_000;
const MAX_REFINE_ITERS: usize = 128;

#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum RethDualDeep2TxError {
    #[error("invalid input: {0}")]
    InvalidInput(String),
    #[error("cl_multitick error: {0}")]
    ClMultitick(#[from] ClDepthError),
    #[error("wsteth_two_hop error: {0}")]
    WstethTwoHop(#[from] WstethTwoHopError),
    #[error("arithmetic overflow in {0}")]
    Overflow(&'static str),
    #[error("serialization error: {0}")]
    Serialization(String),
}

// --------------------------------------------------------------------------- strict serde helpers

fn is_canonical_unsigned_decimal(s: &str) -> bool {
    let bytes = s.as_bytes();
    if bytes.is_empty() {
        return false;
    }
    if bytes.len() == 1 {
        return bytes[0].is_ascii_digit();
    }
    (b'1'..=b'9').contains(&bytes[0]) && bytes[1..].iter().all(u8::is_ascii_digit)
}

fn parse_strict_u64_str(s: &str) -> Result<u64, &'static str> {
    if !is_canonical_unsigned_decimal(s) {
        return Err("expected canonical unsigned base-10 integer string");
    }
    s.parse::<u64>().map_err(|_| "u64 overflow")
}

fn parse_strict_usize_str(s: &str) -> Result<usize, &'static str> {
    if !is_canonical_unsigned_decimal(s) {
        return Err("expected canonical unsigned base-10 integer string");
    }
    s.parse::<usize>().map_err(|_| "usize overflow")
}

fn parse_strict_u256_str(s: &str) -> Result<U256, &'static str> {
    if !is_canonical_unsigned_decimal(s) {
        return Err("expected canonical unsigned base-10 integer string");
    }
    U256::from_dec_str(s).map_err(|_| "U256 overflow")
}

mod serde_strict_u64 {
    use super::*;

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<u64, D::Error> {
        struct Visitor;
        impl de::Visitor<'_> for Visitor {
            type Value = u64;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a non-negative u64 integer or canonical base-10 decimal string")
            }

            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> {
                Ok(v)
            }

            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
                u64::try_from(v)
                    .map_err(|_| E::custom("negative integer not allowed for unsigned field"))
            }

            fn visit_u128<E: de::Error>(self, v: u128) -> Result<Self::Value, E> {
                u64::try_from(v).map_err(|_| E::custom("u64 overflow"))
            }

            fn visit_i128<E: de::Error>(self, v: i128) -> Result<Self::Value, E> {
                u64::try_from(v).map_err(|_| E::custom("negative or out-of-range u64"))
            }

            fn visit_f64<E: de::Error>(self, _v: f64) -> Result<Self::Value, E> {
                Err(E::custom("floating-point number not permitted"))
            }

            fn visit_bool<E: de::Error>(self, _v: bool) -> Result<Self::Value, E> {
                Err(E::custom("boolean not permitted where integer expected"))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_u64_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

struct StrictU64(u64);

impl<'de> Deserialize<'de> for StrictU64 {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        serde_strict_u64::deserialize(deserializer).map(Self)
    }
}

mod serde_strict_opt_u64 {
    use super::*;

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<u64>, D::Error> {
        Option::<StrictU64>::deserialize(deserializer).map(|opt| opt.map(|v| v.0))
    }
}

mod serde_strict_usize {
    use super::*;

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<usize, D::Error> {
        struct Visitor;
        impl de::Visitor<'_> for Visitor {
            type Value = usize;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a non-negative usize integer or canonical base-10 decimal string")
            }

            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> {
                usize::try_from(v).map_err(|_| E::custom("usize overflow"))
            }

            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
                usize::try_from(v)
                    .map_err(|_| E::custom("negative integer not allowed for unsigned field"))
            }

            fn visit_u128<E: de::Error>(self, v: u128) -> Result<Self::Value, E> {
                usize::try_from(v).map_err(|_| E::custom("usize overflow"))
            }

            fn visit_i128<E: de::Error>(self, v: i128) -> Result<Self::Value, E> {
                usize::try_from(v).map_err(|_| E::custom("negative or out-of-range usize"))
            }

            fn visit_f64<E: de::Error>(self, _v: f64) -> Result<Self::Value, E> {
                Err(E::custom("floating-point number not permitted"))
            }

            fn visit_bool<E: de::Error>(self, _v: bool) -> Result<Self::Value, E> {
                Err(E::custom("boolean not permitted where integer expected"))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_usize_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

mod serde_strict_u256 {
    use super::*;

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<U256, D::Error> {
        struct Visitor;
        impl de::Visitor<'_> for Visitor {
            type Value = U256;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a non-negative uint256 integer or canonical base-10 decimal string")
            }

            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> {
                Ok(U256::from_u64(v))
            }

            fn visit_u128<E: de::Error>(self, v: u128) -> Result<Self::Value, E> {
                Ok(U256::from_u128(v))
            }

            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
                u64::try_from(v)
                    .map(U256::from_u64)
                    .map_err(|_| E::custom("negative integer not allowed for unsigned field"))
            }

            fn visit_i128<E: de::Error>(self, v: i128) -> Result<Self::Value, E> {
                u128::try_from(v)
                    .map(U256::from_u128)
                    .map_err(|_| E::custom("negative integer not allowed for unsigned field"))
            }

            fn visit_f64<E: de::Error>(self, _v: f64) -> Result<Self::Value, E> {
                Err(E::custom("floating-point number not permitted"))
            }

            fn visit_bool<E: de::Error>(self, _v: bool) -> Result<Self::Value, E> {
                Err(E::custom("boolean not permitted where integer expected"))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_u256_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

struct StrictU256(U256);

impl<'de> Deserialize<'de> for StrictU256 {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        serde_strict_u256::deserialize(deserializer).map(Self)
    }
}

mod serde_strict_vec_u256 {
    use super::*;

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<Vec<U256>, D::Error> {
        let items = Vec::<StrictU256>::deserialize(deserializer)?;
        Ok(items.into_iter().map(|v| v.0).collect())
    }
}

// --------------------------------------------------------------------------- defaults

const fn default_max_ticks_per_pool() -> usize {
    MAX_TICKS_PER_POOL
}

const fn default_ekubo_0d_gas() -> u64 {
    DEFAULT_EKUBO_0D_GAS
}

const fn default_wsteth_two_hop_0d_gas() -> u64 {
    DEFAULT_WSTETH_TWO_HOP_0D_GAS
}

const fn default_atomic_1tx_counterfactual_gas() -> u64 {
    DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS
}

const fn default_bribe_share_bps() -> u64 {
    DEFAULT_BRIBE_SHARE_BPS
}

const fn default_split_grid_steps() -> usize {
    DEFAULT_SPLIT_GRID_STEPS
}

const fn default_min_net_profit_wei() -> U256 {
    U256::from_u64(DEFAULT_MIN_NET_PROFIT_WEI)
}

const fn default_recommend_1tx_savings_threshold_wei() -> U256 {
    U256::from_u64(DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI)
}

// --------------------------------------------------------------------------- request DTO

/// Strict pure-integer single-FFI request for `evaluate_reth_dual_deep_2tx`.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RethDualDeep2TxRequest {
    pub ekubo_direct_pool: ClDepthPoolInput,
    #[serde(default)]
    pub ekubo_direct_ticks: Vec<TickLiquidityDelta>,
    pub ekubo_eth_wsteth_pool: EkuboWstethPoolInput,
    #[serde(default)]
    pub ekubo_eth_wsteth_ticks: Vec<WstethTickInput>,
    pub univ4_wsteth_reth_pools: Vec<UniV4WstethPoolInput>,
    #[serde(default)]
    pub univ4_wsteth_reth_ticks_by_pool: BTreeMap<String, Vec<WstethTickInput>>,
    #[serde(
        default = "default_max_ticks_per_pool",
        deserialize_with = "serde_strict_usize::deserialize"
    )]
    pub max_ticks_per_pool: usize,
    #[serde(deserialize_with = "serde_strict_u256::deserialize")]
    pub exchange_rate_wad: U256,
    #[serde(deserialize_with = "serde_strict_vec_u256::deserialize")]
    pub surge_deposits_eth_wei: Vec<U256>,
    #[serde(deserialize_with = "serde_strict_vec_u256::deserialize")]
    pub base_fees_wei: Vec<U256>,
    #[serde(
        default = "default_ekubo_0d_gas",
        deserialize_with = "serde_strict_u64::deserialize"
    )]
    pub ekubo_0d_gas: u64,
    #[serde(
        default = "default_wsteth_two_hop_0d_gas",
        deserialize_with = "serde_strict_u64::deserialize"
    )]
    pub wsteth_two_hop_0d_gas: u64,
    #[serde(default, deserialize_with = "serde_strict_opt_u64::deserialize")]
    pub sequential_2tx_gas: Option<u64>,
    #[serde(
        default = "default_atomic_1tx_counterfactual_gas",
        deserialize_with = "serde_strict_u64::deserialize"
    )]
    pub atomic_1tx_counterfactual_gas: u64,
    #[serde(
        default = "default_bribe_share_bps",
        deserialize_with = "serde_strict_u64::deserialize"
    )]
    pub bribe_share_bps: u64,
    #[serde(
        default = "default_split_grid_steps",
        deserialize_with = "serde_strict_usize::deserialize"
    )]
    pub split_grid_steps: usize,
    #[serde(
        default = "default_min_net_profit_wei",
        deserialize_with = "serde_strict_u256::deserialize"
    )]
    pub min_net_profit_wei: U256,
    #[serde(
        default = "default_recommend_1tx_savings_threshold_wei",
        deserialize_with = "serde_strict_u256::deserialize"
    )]
    pub recommend_1tx_savings_threshold_wei: U256,
}

// --------------------------------------------------------------------------- response DTOs (strict A-Z field order for canonical JSON!)

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct DualDeep2TxParameters {
    pub atomic_1tx_counterfactual_gas: u64,
    pub base_fees_wei: Vec<String>,
    pub bribe_share_bps: u64,
    pub ekubo_0d_gas: u64,
    pub exchange_rate_wad: String,
    pub max_ticks_per_pool: usize,
    pub min_net_profit_wei: String,
    pub recommend_1tx_savings_threshold_wei: String,
    pub sequential_2tx_gas: u64,
    pub split_grid_steps: usize,
    pub surge_deposits_eth_wei: Vec<String>,
    pub wsteth_two_hop_0d_gas: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct CapacityDiagnostics {
    pub combined_disjoint_max_fillable_reth_wei: String,
    pub ekubo_direct_max_fillable_reth_wei: String,
    pub max_surge_burnable_reth_wei: String,
    pub max_surge_deposit_eth_wei: String,
    pub wsteth_two_hop_max_fillable_reth_wei: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct StrategyEvaluation {
    pub breakeven_base_fee_wei: String,
    pub capacity_utilization_bps: u64,
    pub counterfactual_only: bool,
    pub deployable_today: bool,
    pub ekubo_eth_in_wei: String,
    pub ekubo_reth_burned_wei: String,
    pub ekubo_share_bps: u64,
    pub ekubo_ticks_crossed: usize,
    pub eth_redeemed_wei: String,
    pub feasible: bool,
    pub gas_cost_wei: String,
    pub gas_used: u64,
    pub gross_profit_wei: String,
    pub infeasible_reason: Option<&'static str>,
    pub net_profit_wei: String,
    pub policy_max_bribe_wei: String,
    pub profitable: bool,
    pub strategy: &'static str,
    pub total_eth_in_wei: String,
    pub total_reth_burned_wei: String,
    pub tx_count: u8,
    pub wsteth_eth_in_wei: String,
    pub wsteth_intermediate_wei: Option<String>,
    pub wsteth_leg2_venue: Option<&'static str>,
    pub wsteth_reth_burned_wei: String,
    pub wsteth_share_bps: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct RegimeStrategies {
    pub dual_deep_atomic_1tx_counterfactual: StrategyEvaluation,
    pub dual_deep_sequential_2tx: StrategyEvaluation,
    pub ekubo_direct_only: StrategyEvaluation,
    pub wsteth_two_hop_only: StrategyEvaluation,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct RegimeResult {
    pub atomic_1tx_vs_2tx_actionable_net_gain_wei: String,
    pub atomic_1tx_vs_2tx_gas_savings_wei: String,
    pub base_fee_wei: String,
    pub best_single_net_profit_wei: String,
    pub best_single_venue: &'static str,
    pub counterfactual_1tx_flips_winner: bool,
    pub dual_1tx_gain_vs_best_single_wei: String,
    pub dual_2tx_gain_vs_best_single_wei: String,
    pub strategies: RegimeStrategies,
    pub winner_deployable_today: &'static str,
    pub winner_deployable_today_net_profit_wei: String,
    pub winner_deployable_today_policy_max_bribe_wei: String,
    pub winner_with_counterfactual_1tx: &'static str,
    pub winner_with_counterfactual_1tx_net_profit_wei: String,
    pub winner_with_counterfactual_1tx_policy_max_bribe_wei: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct SurgeResult {
    pub max_burnable_reth_wei: String,
    pub regimes: Vec<RegimeResult>,
    pub surge_deposit_eth_wei: String,
    pub surge_id: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct BestDual2TxCell {
    pub base_fee_wei: String,
    pub dual_2tx_gain_vs_best_single_wei: String,
    pub ekubo_share_bps: u64,
    pub net_profit_wei: String,
    pub surge_deposit_eth_wei: String,
    pub wsteth_share_bps: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct DualDeep2TxSummary {
    pub base_fee_count: usize,
    pub best_dual_2tx_cell: Option<BestDual2TxCell>,
    pub counterfactual_1tx_winner_flip_count: usize,
    pub counts_toward_direct_5bps_gate: bool,
    pub dual_1tx_wins_count: usize,
    pub dual_2tx_wins_count: usize,
    pub execution_eligible: bool,
    pub first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee:
        BTreeMap<String, Option<String>>,
    pub first_crossover_surge_eth_wei_by_base_fee: BTreeMap<String, Option<String>>,
    pub max_atomic_1tx_gas_savings_wei: String,
    pub max_dual_1tx_gain_vs_single_wei: String,
    pub max_dual_2tx_gain_vs_single_wei: String,
    pub max_feasible_1tx_gas_savings_wei: String,
    pub promotion_evaluated: bool,
    pub recommend_1tx_savings_threshold_wei: String,
    pub recommend_new_1tx_contract_entrypoint: bool,
    pub recommendation_rationale: String,
    pub release_permitted: bool,
    pub shadow_only: bool,
    pub surge_count: usize,
    pub total_cells: usize,
    pub winner_deployable_today_counts: BTreeMap<&'static str, usize>,
    pub winner_with_counterfactual_1tx_counts: BTreeMap<&'static str, usize>,
    pub wsteth_curve_source: &'static str,
}

/// Canonical response body (exact alphabetical key order for SHA-256 sealing).
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
struct RethDualDeep2TxCanonicalBody<'a> {
    capacity_diagnostics: &'a CapacityDiagnostics,
    counts_toward_direct_5bps_gate: bool,
    execution_eligible: bool,
    parameters: &'a DualDeep2TxParameters,
    per_surge_results: &'a [SurgeResult],
    promotion_evaluated: bool,
    release_permitted: bool,
    schema: &'static str,
    shadow_only: bool,
    summary: &'a DualDeep2TxSummary,
}

/// Top-level response returned by `evaluate_reth_dual_deep_2tx` and FFI.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct RethDualDeep2TxResponse {
    pub capacity_diagnostics: CapacityDiagnostics,
    pub counts_toward_direct_5bps_gate: bool,
    pub execution_eligible: bool,
    pub parameters: DualDeep2TxParameters,
    pub per_surge_results: Vec<SurgeResult>,
    pub promotion_evaluated: bool,
    pub release_permitted: bool,
    pub result_sha256: String,
    pub schema: &'static str,
    pub shadow_only: bool,
    pub summary: DualDeep2TxSummary,
}

// --------------------------------------------------------------------------- checked formatting & integer helpers

fn u512_to_dec_string(val: U512) -> String {
    if val.is_zero() {
        return String::from("0");
    }
    if (val.0[2] | val.0[3] | val.0[4] | val.0[5] | val.0[6] | val.0[7]) == 0 {
        let lo = u128::from(val.0[0]) | (u128::from(val.0[1]) << 64);
        return lo.to_string();
    }
    const E19: u64 = 10_000_000_000_000_000_000;
    let mut cur = val;
    let mut chunks: Vec<u64> = Vec::with_capacity(9);
    while !cur.is_zero() {
        match div_rem_u512_by_u64(cur, E19) {
            Some((q, r)) => {
                chunks.push(r);
                cur = q;
            }
            None => break,
        }
    }
    let mut out = String::with_capacity(chunks.len() * 19);
    if let Some((&last, rest)) = chunks.split_last() {
        out.push_str(&last.to_string());
        for &chunk in rest.iter().rev() {
            out.push_str(&format!("{chunk:019}"));
        }
    }
    out
}

fn signed_u512_to_dec_string(val: SignedU512) -> String {
    if val.is_zero() {
        return String::from("0");
    }
    let digits = u512_to_dec_string(val.mag);
    if val.neg {
        let mut out = String::with_capacity(digits.len() + 1);
        out.push('-');
        out.push_str(&digits);
        out
    } else {
        digits
    }
}

fn fmt_wei_eth_6(val: U512) -> Result<String, RethDualDeep2TxError> {
    let (whole, rem) =
        div_rem_u512_by_u64(val, WAD_U64).ok_or(RethDualDeep2TxError::Overflow("fmt_wei_eth_6"))?;
    let frac = rem / WEI_TO_6DEC_DIVISOR;
    Ok(format!("{}.{frac:06}", u512_to_dec_string(whole)))
}

#[inline]
fn div_u256_by_u64(val: U256, d: u64) -> Result<U256, RethDualDeep2TxError> {
    let (q, _) = div_rem_u512_by_u64(val.to_u512(), d)
        .ok_or(RethDualDeep2TxError::Overflow("div_u256_by_u64"))?;
    q.to_u256()
        .ok_or(RethDualDeep2TxError::Overflow("div_u256_by_u64_narrow"))
}

#[inline]
fn midpoint_u256(lo: U256, hi: U256) -> Result<U256, RethDualDeep2TxError> {
    let diff = hi
        .checked_sub(lo)
        .ok_or(RethDualDeep2TxError::Overflow("midpoint_diff"))?;
    let half = diff
        .checked_shr(1)
        .ok_or(RethDualDeep2TxError::Overflow("midpoint_shr"))?;
    lo.checked_add(half)
        .ok_or(RethDualDeep2TxError::Overflow("midpoint_add"))
}

#[inline]
fn mul_u256_by_usize(val: U256, k: usize) -> Result<U256, RethDualDeep2TxError> {
    let k_u64 = u64::try_from(k).map_err(|_| RethDualDeep2TxError::Overflow("usize_to_u64"))?;
    val.checked_mul(U256::from_u64(k_u64))
        .ok_or(RethDualDeep2TxError::Overflow("mul_u256_by_usize"))
}

#[inline]
fn eth_redeemed_for_reth(
    reth_wei: U256,
    exchange_rate_wad: U256,
) -> Result<U256, RethDualDeep2TxError> {
    mul_div_down(reth_wei, exchange_rate_wad, WAD_U256)
        .ok_or(RethDualDeep2TxError::Overflow("eth_redeemed_wei"))
}

// --------------------------------------------------------------------------- memoized oracles (zero duplicated CL math!)

#[derive(Clone, Copy, Debug)]
struct EkuboFilledQuote {
    eth_in_wei: U256,
    ticks_crossed: usize,
}

struct EkuboDirectOracle<'a> {
    pool: &'a ClDepthPoolInput,
    ticks: &'a [TickLiquidityDelta],
    max_tick_steps: usize,
    exchange_rate_wad: U256,
    batch_req: ClSplitLadderRequest,
    cache: HashMap<U256, Option<EkuboFilledQuote>>,
}

impl<'a> EkuboDirectOracle<'a> {
    fn new(
        pool: &'a ClDepthPoolInput,
        ticks: &'a [TickLiquidityDelta],
        exchange_rate_wad: U256,
    ) -> Self {
        let max_tick_steps = DEFAULT_MAX_TICK_STEPS.max(ticks.len().saturating_add(1));
        let mut tick_map = BTreeMap::new();
        tick_map.insert(pool.venue.clone(), ticks.to_vec());
        let batch_req = ClSplitLadderRequest {
            exchange_rate_wad,
            base_fee_wei: U256::ZERO,
            pools: vec![pool.clone()],
            probe_sizes_reth_wei: Vec::with_capacity(MAX_SPLIT_LADDER_PROBE_SIZES),
            incremental_leg_gas: U256::ZERO,
            route_gas: None,
            max_legs: 1,
            grid_chunks: 2,
            max_tick_steps,
            tick_deltas_by_venue: Some(tick_map),
        };
        Self {
            pool,
            ticks,
            max_tick_steps,
            exchange_rate_wad,
            batch_req,
            cache: HashMap::with_capacity(512),
        }
    }

    fn prefetch_batch(&mut self, sizes: &[U256]) -> Result<(), RethDualDeep2TxError> {
        let mut pending: Vec<U256> = Vec::new();
        let mut seen: HashSet<U256> = HashSet::new();
        for &size in sizes {
            if !size.is_zero() && !self.cache.contains_key(&size) && seen.insert(size) {
                pending.push(size);
            }
        }
        for chunk in pending.chunks(MAX_SPLIT_LADDER_PROBE_SIZES) {
            self.batch_req.probe_sizes_reth_wei.clear();
            self.batch_req.probe_sizes_reth_wei.extend_from_slice(chunk);
            let resp = optimize_cl_split_ladder(&self.batch_req)?;
            for (&size, plan) in chunk.iter().zip(resp.ladder.iter()) {
                let entry = if plan.feasible {
                    plan.legs.first().map(|leg| EkuboFilledQuote {
                        eth_in_wei: leg.eth_in_wei,
                        ticks_crossed: leg.ticks_crossed,
                    })
                } else {
                    None
                };
                self.cache.insert(size, entry);
            }
        }
        Ok(())
    }

    fn quote_filled(
        &mut self,
        reth_out_wei: U256,
    ) -> Result<Option<EkuboFilledQuote>, RethDualDeep2TxError> {
        if reth_out_wei.is_zero() {
            return Ok(None);
        }
        if let Some(&cached) = self.cache.get(&reth_out_wei) {
            return Ok(cached);
        }
        self.prefetch_batch(&[reth_out_wei])?;
        Ok(self.cache.get(&reth_out_wei).copied().flatten())
    }

    fn max_fillable_up_to(&mut self, cap: U256) -> Result<U256, RethDualDeep2TxError> {
        let raw = quote_pool_multitick_exact_out(
            self.pool,
            cap,
            self.ticks,
            self.max_tick_steps,
            Some(self.exchange_rate_wad),
        )?;
        let Some(probe) = raw else {
            self.cache.insert(cap, None);
            return Ok(U256::ZERO);
        };
        if probe.filled_reth_wei.is_zero() {
            self.cache.insert(cap, None);
            return Ok(U256::ZERO);
        }
        if probe.fully_filled {
            self.cache.insert(
                cap,
                Some(EkuboFilledQuote {
                    eth_in_wei: probe.eth_in_wei,
                    ticks_crossed: probe.ticks_crossed,
                }),
            );
            return Ok(cap);
        }
        self.cache.insert(cap, None);
        let filled = probe.filled_reth_wei;
        if self.quote_filled(filled)?.is_some() {
            return Ok(filled);
        }
        let mut lo = U256::ZERO;
        let mut hi = filled;
        while hi.checked_sub(lo).is_some_and(|d| d > U256::ONE) {
            let mid = midpoint_u256(lo, hi)?;
            if self.quote_filled(mid)?.is_some() {
                lo = mid;
            } else {
                hi = mid;
            }
        }
        Ok(lo)
    }
}

#[derive(Clone, Copy, Debug)]
struct WstethQuotedPoint {
    eth_in_wei: U256,
    wsteth_intermediate_wei: Option<U256>,
    leg2_venue: &'static str,
}

struct WstethTwoHopOracle {
    batch_req: WstethTwoHopRequest,
    cache: HashMap<U256, Option<WstethQuotedPoint>>,
}

impl WstethTwoHopOracle {
    fn new(
        ekubo_pool: EkuboWstethPoolInput,
        ekubo_ticks: Vec<WstethTickInput>,
        v4_pools: Vec<UniV4WstethPoolInput>,
        v4_ticks_by_pool: BTreeMap<String, Vec<WstethTickInput>>,
        max_ticks_per_pool: usize,
    ) -> Self {
        let batch_req = WstethTwoHopRequest {
            ekubo_pool,
            v4_pools,
            reth_out_sizes_wei: Vec::with_capacity(MAX_SIZES_PER_BATCH),
            ekubo_ticks,
            v4_ticks_by_pool,
            max_ticks: max_ticks_per_pool,
            exchange_rate_wad: None,
            gas_used: None,
            base_fee_wei: None,
            atomic_gas_used: None,
            competitor_gas_used: None,
            compact_wire: false,
        };
        Self {
            batch_req,
            cache: HashMap::with_capacity(512),
        }
    }

    fn prefetch_batch(&mut self, sizes: &[U256]) -> Result<(), RethDualDeep2TxError> {
        let mut pending: Vec<U256> = Vec::new();
        let mut seen: HashSet<U256> = HashSet::new();
        for &size in sizes {
            if size.is_zero() || size >= INT128_BOUND_U256 {
                self.cache.insert(size, None);
                continue;
            }
            if !self.cache.contains_key(&size) && seen.insert(size) {
                pending.push(size);
            }
        }
        for chunk in pending.chunks(MAX_SIZES_PER_BATCH) {
            self.batch_req.reth_out_sizes_wei.clear();
            self.batch_req.reth_out_sizes_wei.extend_from_slice(chunk);
            let resp = evaluate_wsteth_two_hop(&self.batch_req)?;
            for (&size, sel) in chunk.iter().zip(resp.results.iter()) {
                let entry = if sel.status == "quoted" {
                    sel.eth_in_wei.map(|eth_in| WstethQuotedPoint {
                        eth_in_wei: eth_in,
                        wsteth_intermediate_wei: sel.wsteth_intermediate_wei,
                        leg2_venue: sel
                            .selected_v4_venue
                            .filter(|v| !v.is_empty())
                            .unwrap_or(UNIV4_WSTETH_RETH_PRIMARY_VENUE),
                    })
                } else {
                    None
                };
                self.cache.insert(size, entry);
            }
        }
        Ok(())
    }

    fn quote_exact_out(
        &mut self,
        reth_out_wei: U256,
    ) -> Result<Option<WstethQuotedPoint>, RethDualDeep2TxError> {
        if reth_out_wei.is_zero() || reth_out_wei >= INT128_BOUND_U256 {
            return Ok(None);
        }
        if let Some(&cached) = self.cache.get(&reth_out_wei) {
            return Ok(cached);
        }
        self.prefetch_batch(&[reth_out_wei])?;
        Ok(self.cache.get(&reth_out_wei).copied().flatten())
    }

    fn max_fillable_up_to(&mut self, cap: U256) -> Result<U256, RethDualDeep2TxError> {
        // Validate pool config even if `cap >= INT128_BOUND_U256` by always quoting at least `1`.
        if cap < INT128_BOUND_U256 && self.quote_exact_out(cap)?.is_some() {
            return Ok(cap);
        }
        if self.quote_exact_out(U256::ONE)?.is_none() {
            return Ok(U256::ZERO);
        }
        let mut lo = U256::ONE;
        let mut hi = cap;
        while hi.checked_sub(lo).is_some_and(|d| d > U256::ONE) {
            let mid = midpoint_u256(lo, hi)?;
            if self.quote_exact_out(mid)?.is_some() {
                lo = mid;
            } else {
                hi = mid;
            }
        }
        Ok(lo)
    }
}

// --------------------------------------------------------------------------- pure-integer optimization (0-wei match to Python)

#[derive(Clone, Copy, Debug)]
struct RawAllocation {
    feasible: bool,
    infeasible_reason: Option<&'static str>,
    ekubo_reth_burned_wei: U256,
    wsteth_reth_burned_wei: U256,
    ekubo_eth_in_wei: U256,
    wsteth_eth_in_wei: U256,
    wsteth_intermediate_wei: Option<U256>,
    wsteth_leg2_venue: Option<&'static str>,
    eth_redeemed_wei: U256,
    gross_profit_wei: SignedU512,
    ekubo_ticks_crossed: usize,
}

impl RawAllocation {
    const fn infeasible(reason: &'static str) -> Self {
        Self {
            feasible: false,
            infeasible_reason: Some(reason),
            ekubo_reth_burned_wei: U256::ZERO,
            wsteth_reth_burned_wei: U256::ZERO,
            ekubo_eth_in_wei: U256::ZERO,
            wsteth_eth_in_wei: U256::ZERO,
            wsteth_intermediate_wei: None,
            wsteth_leg2_venue: None,
            eth_redeemed_wei: U256::ZERO,
            gross_profit_wei: SignedU512::ZERO,
            ekubo_ticks_crossed: 0,
        }
    }

    fn total_reth_burned_wei(self) -> Result<U256, RethDualDeep2TxError> {
        self.ekubo_reth_burned_wei
            .checked_add(self.wsteth_reth_burned_wei)
            .ok_or(RethDualDeep2TxError::Overflow("total_reth_burned_wei"))
    }

    fn total_eth_in_wei(self) -> Result<U256, RethDualDeep2TxError> {
        self.ekubo_eth_in_wei
            .checked_add(self.wsteth_eth_in_wei)
            .ok_or(RethDualDeep2TxError::Overflow("total_eth_in_wei"))
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct AllocRank {
    gross_profit_wei: SignedU512,
    total_reth_burned_wei: U256,
    ekubo_reth_burned_wei: U256,
}

impl Ord for AllocRank {
    fn cmp(&self, other: &Self) -> Ordering {
        self.gross_profit_wei
            .cmp(&other.gross_profit_wei)
            .then_with(|| other.total_reth_burned_wei.cmp(&self.total_reth_burned_wei))
            .then_with(|| self.ekubo_reth_burned_wei.cmp(&other.ekubo_reth_burned_wei))
    }
}

impl PartialOrd for AllocRank {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

fn alloc_rank(alloc: RawAllocation) -> Result<AllocRank, RethDualDeep2TxError> {
    Ok(AllocRank {
        gross_profit_wei: alloc.gross_profit_wei,
        total_reth_burned_wei: alloc.total_reth_burned_wei()?,
        ekubo_reth_burned_wei: alloc.ekubo_reth_burned_wei,
    })
}

fn build_1d_grid(cap: U256, grid_steps: usize) -> Result<Vec<U256>, RethDualDeep2TxError> {
    let mut set = BTreeSet::new();
    set.insert(U256::ONE);
    set.insert(cap);
    let denom =
        u64::try_from(grid_steps).map_err(|_| RethDualDeep2TxError::Overflow("grid_steps_u64"))?;
    for k in 1..=grid_steps {
        let num = mul_u256_to_u512(
            cap,
            U256::from_u64(
                u64::try_from(k).map_err(|_| RethDualDeep2TxError::Overflow("grid_k_u64"))?,
            ),
        );
        let (q_u512, _) =
            div_rem_u512_by_u64(num, denom).ok_or(RethDualDeep2TxError::Overflow("grid_div"))?;
        let q = q_u512
            .to_u256()
            .ok_or(RethDualDeep2TxError::Overflow("grid_q_u256"))?;
        if !q.is_zero() {
            set.insert(q);
        }
    }
    Ok(set.into_iter().collect())
}

fn eval_ekubo_single(
    ekubo: &mut EkuboDirectOracle<'_>,
    q_e: U256,
    exchange_rate_wad: U256,
) -> Result<Option<RawAllocation>, RethDualDeep2TxError> {
    let Some(quote) = ekubo.quote_filled(q_e)? else {
        return Ok(None);
    };
    let redeemed = eth_redeemed_for_reth(q_e, exchange_rate_wad)?;
    Ok(Some(RawAllocation {
        feasible: true,
        infeasible_reason: None,
        ekubo_reth_burned_wei: q_e,
        wsteth_reth_burned_wei: U256::ZERO,
        ekubo_eth_in_wei: quote.eth_in_wei,
        wsteth_eth_in_wei: U256::ZERO,
        wsteth_intermediate_wei: None,
        wsteth_leg2_venue: None,
        eth_redeemed_wei: redeemed,
        gross_profit_wei: SignedU512::from_u256_diff(redeemed, quote.eth_in_wei),
        ekubo_ticks_crossed: quote.ticks_crossed,
    }))
}

struct SingleOptState {
    cap: U256,
    best_alloc: RawAllocation,
    best_rank: AllocRank,
    lo: U256,
    hi: U256,
    tol: U256,
    active: bool,
}

fn optimize_ekubo_single_all(
    ekubo: &mut EkuboDirectOracle<'_>,
    max_burnables: &[U256],
    ekubo_max_fillable_wei: U256,
    exchange_rate_wad: U256,
    grid_steps: usize,
) -> Result<Vec<RawAllocation>, RethDualDeep2TxError> {
    let n = max_burnables.len();
    let mut results: Vec<Option<RawAllocation>> = vec![None; n];
    let mut states: Vec<Option<SingleOptState>> = Vec::with_capacity(n);

    for (idx, &max_burn) in max_burnables.iter().enumerate() {
        let cap = max_burn.min(ekubo_max_fillable_wei);
        if cap.is_zero() {
            if let Some(slot) = results.get_mut(idx) {
                *slot = Some(RawAllocation::infeasible(
                    "ekubo_direct_zero_fillable_depth",
                ));
            }
            states.push(None);
            continue;
        }
        let grid = build_1d_grid(cap, grid_steps)?;
        ekubo.prefetch_batch(&grid)?;

        let mut best: Option<(RawAllocation, AllocRank)> = None;
        let mut best_idx: usize = 0;
        let mut evaluated: Vec<U256> = Vec::with_capacity(grid.len());
        for q_e in grid {
            let Some(cand) = eval_ekubo_single(ekubo, q_e, exchange_rate_wad)? else {
                continue;
            };
            let rank = alloc_rank(cand)?;
            evaluated.push(q_e);
            if best.is_none_or(|(_, br)| rank > br) {
                best = Some((cand, rank));
                best_idx = evaluated.len().saturating_sub(1);
            }
        }
        let Some((best_alloc, best_rank)) = best else {
            if let Some(slot) = results.get_mut(idx) {
                *slot = Some(RawAllocation::infeasible("ekubo_direct_unfillable"));
            }
            states.push(None);
            continue;
        };
        let lo = if best_idx > 0 {
            evaluated.get(best_idx - 1).copied().unwrap_or(U256::ONE)
        } else {
            U256::ONE
        };
        let hi = evaluated
            .get((best_idx + 1).min(evaluated.len().saturating_sub(1)))
            .copied()
            .unwrap_or(cap);
        let tol = div_u256_by_u64(cap, BPS_SCALE)?.max(U256::ONE);
        let active = hi.checked_sub(lo).is_some_and(|d| d > tol);
        states.push(Some(SingleOptState {
            cap,
            best_alloc,
            best_rank,
            lo,
            hi,
            tol,
            active,
        }));
    }

    let mut batch: Vec<U256> = Vec::with_capacity(n * 2);
    loop {
        batch.clear();
        for st in states.iter().flatten() {
            if !st.active {
                continue;
            }
            let span = st
                .hi
                .checked_sub(st.lo)
                .ok_or(RethDualDeep2TxError::Overflow("ternary_span"))?;
            let third = div_u256_by_u64(span, 3)?;
            let m1 = st
                .lo
                .checked_add(third)
                .ok_or(RethDualDeep2TxError::Overflow("ternary_m1"))?;
            let m2 = st
                .hi
                .checked_sub(third)
                .ok_or(RethDualDeep2TxError::Overflow("ternary_m2"))?;
            batch.push(m1);
            batch.push(m2);
        }
        if batch.is_empty() {
            break;
        }
        ekubo.prefetch_batch(&batch)?;
        for st in states.iter_mut().flatten() {
            if !st.active {
                continue;
            }
            let span = st
                .hi
                .checked_sub(st.lo)
                .ok_or(RethDualDeep2TxError::Overflow("ternary_span"))?;
            let third = div_u256_by_u64(span, 3)?;
            let m1 = st
                .lo
                .checked_add(third)
                .ok_or(RethDualDeep2TxError::Overflow("ternary_m1"))?;
            let m2 = st
                .hi
                .checked_sub(third)
                .ok_or(RethDualDeep2TxError::Overflow("ternary_m2"))?;
            let c1 = eval_ekubo_single(ekubo, m1, exchange_rate_wad)?;
            let c2 = eval_ekubo_single(ekubo, m2, exchange_rate_wad)?;
            let r1 = match c1 {
                Some(a) => {
                    let r = alloc_rank(a)?;
                    if r > st.best_rank {
                        st.best_alloc = a;
                        st.best_rank = r;
                    }
                    Some(r)
                }
                None => None,
            };
            let r2 = match c2 {
                Some(a) => {
                    let r = alloc_rank(a)?;
                    if r > st.best_rank {
                        st.best_alloc = a;
                        st.best_rank = r;
                    }
                    Some(r)
                }
                None => None,
            };
            if r1.is_none() && r2.is_none() {
                st.active = false;
                continue;
            }
            match (r1, r2) {
                (_, None) => st.hi = m2,
                (Some(rv1), Some(rv2)) if rv1 >= rv2 => st.hi = m2,
                _ => st.lo = m1,
            }
            st.active = st.hi.checked_sub(st.lo).is_some_and(|d| d > st.tol);
        }
    }

    batch.clear();
    for st in states.iter().flatten() {
        let mid = midpoint_u256(st.lo, st.hi)?;
        for edge in [st.lo, mid, st.hi] {
            if edge >= U256::ONE && edge <= st.cap {
                batch.push(edge);
            }
        }
    }
    ekubo.prefetch_batch(&batch)?;
    for (idx, st_opt) in states.into_iter().enumerate() {
        if let Some(mut st) = st_opt {
            let mid = midpoint_u256(st.lo, st.hi)?;
            for edge in [st.lo, mid, st.hi] {
                if edge >= U256::ONE
                    && edge <= st.cap
                    && let Some(cand) = eval_ekubo_single(ekubo, edge, exchange_rate_wad)?
                {
                    let rank = alloc_rank(cand)?;
                    if rank > st.best_rank {
                        st.best_alloc = cand;
                        st.best_rank = rank;
                    }
                }
            }
            if let Some(slot) = results.get_mut(idx) {
                *slot = Some(st.best_alloc);
            }
        }
    }

    Ok(results
        .into_iter()
        .map(|opt| opt.unwrap_or_else(|| RawAllocation::infeasible("ekubo_direct_unfillable")))
        .collect())
}

fn eval_wsteth_single(
    wsteth: &mut WstethTwoHopOracle,
    q_w: U256,
    exchange_rate_wad: U256,
) -> Result<Option<RawAllocation>, RethDualDeep2TxError> {
    let Some(pt) = wsteth.quote_exact_out(q_w)? else {
        return Ok(None);
    };
    let redeemed = eth_redeemed_for_reth(q_w, exchange_rate_wad)?;
    Ok(Some(RawAllocation {
        feasible: true,
        infeasible_reason: None,
        ekubo_reth_burned_wei: U256::ZERO,
        wsteth_reth_burned_wei: q_w,
        ekubo_eth_in_wei: U256::ZERO,
        wsteth_eth_in_wei: pt.eth_in_wei,
        wsteth_intermediate_wei: pt.wsteth_intermediate_wei,
        wsteth_leg2_venue: Some(pt.leg2_venue),
        eth_redeemed_wei: redeemed,
        gross_profit_wei: SignedU512::from_u256_diff(redeemed, pt.eth_in_wei),
        ekubo_ticks_crossed: 0,
    }))
}

fn optimize_wsteth_single_all(
    wsteth: &mut WstethTwoHopOracle,
    max_burnables: &[U256],
    wsteth_max_fillable_wei: U256,
    exchange_rate_wad: U256,
    grid_steps: usize,
) -> Result<Vec<RawAllocation>, RethDualDeep2TxError> {
    let n = max_burnables.len();
    let mut results: Vec<Option<RawAllocation>> = vec![None; n];
    let mut states: Vec<Option<SingleOptState>> = Vec::with_capacity(n);

    for (idx, &max_burn) in max_burnables.iter().enumerate() {
        let cap = max_burn.min(wsteth_max_fillable_wei);
        if cap.is_zero() {
            if let Some(slot) = results.get_mut(idx) {
                *slot = Some(RawAllocation::infeasible(
                    "wsteth_two_hop_zero_fillable_depth",
                ));
            }
            states.push(None);
            continue;
        }
        let grid = build_1d_grid(cap, grid_steps)?;
        wsteth.prefetch_batch(&grid)?;

        let mut best: Option<(RawAllocation, AllocRank)> = None;
        let mut best_idx: usize = 0;
        let mut evaluated: Vec<U256> = Vec::with_capacity(grid.len());
        for q_w in grid {
            let Some(cand) = eval_wsteth_single(wsteth, q_w, exchange_rate_wad)? else {
                continue;
            };
            let rank = alloc_rank(cand)?;
            evaluated.push(q_w);
            if best.is_none_or(|(_, br)| rank > br) {
                best = Some((cand, rank));
                best_idx = evaluated.len().saturating_sub(1);
            }
        }
        let Some((best_alloc, best_rank)) = best else {
            if let Some(slot) = results.get_mut(idx) {
                *slot = Some(RawAllocation::infeasible("wsteth_two_hop_unfillable"));
            }
            states.push(None);
            continue;
        };
        let lo = if best_idx > 0 {
            evaluated.get(best_idx - 1).copied().unwrap_or(U256::ONE)
        } else {
            U256::ONE
        };
        let hi = evaluated
            .get((best_idx + 1).min(evaluated.len().saturating_sub(1)))
            .copied()
            .unwrap_or(cap);
        let tol = div_u256_by_u64(cap, BPS_SCALE)?.max(U256::ONE);
        let active = hi.checked_sub(lo).is_some_and(|d| d > tol);
        states.push(Some(SingleOptState {
            cap,
            best_alloc,
            best_rank,
            lo,
            hi,
            tol,
            active,
        }));
    }

    let mut batch: Vec<U256> = Vec::with_capacity(n * 2);
    loop {
        batch.clear();
        for st in states.iter().flatten() {
            if !st.active {
                continue;
            }
            let span = st
                .hi
                .checked_sub(st.lo)
                .ok_or(RethDualDeep2TxError::Overflow("ws_ternary_span"))?;
            let third = div_u256_by_u64(span, 3)?;
            let m1 = st
                .lo
                .checked_add(third)
                .ok_or(RethDualDeep2TxError::Overflow("ws_ternary_m1"))?;
            let m2 = st
                .hi
                .checked_sub(third)
                .ok_or(RethDualDeep2TxError::Overflow("ws_ternary_m2"))?;
            batch.push(m1);
            batch.push(m2);
        }
        if batch.is_empty() {
            break;
        }
        wsteth.prefetch_batch(&batch)?;
        for st in states.iter_mut().flatten() {
            if !st.active {
                continue;
            }
            let span = st
                .hi
                .checked_sub(st.lo)
                .ok_or(RethDualDeep2TxError::Overflow("ws_ternary_span"))?;
            let third = div_u256_by_u64(span, 3)?;
            let m1 = st
                .lo
                .checked_add(third)
                .ok_or(RethDualDeep2TxError::Overflow("ws_ternary_m1"))?;
            let m2 = st
                .hi
                .checked_sub(third)
                .ok_or(RethDualDeep2TxError::Overflow("ws_ternary_m2"))?;
            let c1 = eval_wsteth_single(wsteth, m1, exchange_rate_wad)?;
            let c2 = eval_wsteth_single(wsteth, m2, exchange_rate_wad)?;
            let r1 = match c1 {
                Some(a) => {
                    let r = alloc_rank(a)?;
                    if r > st.best_rank {
                        st.best_alloc = a;
                        st.best_rank = r;
                    }
                    Some(r)
                }
                None => None,
            };
            let r2 = match c2 {
                Some(a) => {
                    let r = alloc_rank(a)?;
                    if r > st.best_rank {
                        st.best_alloc = a;
                        st.best_rank = r;
                    }
                    Some(r)
                }
                None => None,
            };
            if r1.is_none() && r2.is_none() {
                st.active = false;
                continue;
            }
            match (r1, r2) {
                (_, None) => st.hi = m2,
                (Some(rv1), Some(rv2)) if rv1 >= rv2 => st.hi = m2,
                _ => st.lo = m1,
            }
            st.active = st.hi.checked_sub(st.lo).is_some_and(|d| d > st.tol);
        }
    }

    batch.clear();
    for st in states.iter().flatten() {
        let mid = midpoint_u256(st.lo, st.hi)?;
        for edge in [st.lo, mid, st.hi] {
            if edge >= U256::ONE && edge <= st.cap {
                batch.push(edge);
            }
        }
    }
    wsteth.prefetch_batch(&batch)?;
    for (idx, st_opt) in states.into_iter().enumerate() {
        if let Some(mut st) = st_opt {
            let mid = midpoint_u256(st.lo, st.hi)?;
            for edge in [st.lo, mid, st.hi] {
                if edge >= U256::ONE
                    && edge <= st.cap
                    && let Some(cand) = eval_wsteth_single(wsteth, edge, exchange_rate_wad)?
                {
                    let rank = alloc_rank(cand)?;
                    if rank > st.best_rank {
                        st.best_alloc = cand;
                        st.best_rank = rank;
                    }
                }
            }
            if let Some(slot) = results.get_mut(idx) {
                *slot = Some(st.best_alloc);
            }
        }
    }

    Ok(results
        .into_iter()
        .map(|opt| opt.unwrap_or_else(|| RawAllocation::infeasible("wsteth_two_hop_unfillable")))
        .collect())
}

#[allow(clippy::too_many_arguments)]
fn eval_dual_pair(
    ekubo: &mut EkuboDirectOracle<'_>,
    wsteth: &mut WstethTwoHopOracle,
    q_e: U256,
    q_w: U256,
    cap_e: U256,
    cap_w: U256,
    max_burnable_reth_wei: U256,
    exchange_rate_wad: U256,
) -> Result<Option<RawAllocation>, RethDualDeep2TxError> {
    if q_e.is_zero() || q_w.is_zero() || q_e > cap_e || q_w > cap_w {
        return Ok(None);
    }
    let Some(total_reth) = q_e.checked_add(q_w) else {
        return Ok(None);
    };
    if total_reth > max_burnable_reth_wei {
        return Ok(None);
    }
    let Some(eq) = ekubo.quote_filled(q_e)? else {
        return Ok(None);
    };
    let Some(wq) = wsteth.quote_exact_out(q_w)? else {
        return Ok(None);
    };
    let redeemed = eth_redeemed_for_reth(total_reth, exchange_rate_wad)?;
    let total_eth_in = eq
        .eth_in_wei
        .checked_add(wq.eth_in_wei)
        .ok_or(RethDualDeep2TxError::Overflow("dual_total_eth_in"))?;
    Ok(Some(RawAllocation {
        feasible: true,
        infeasible_reason: None,
        ekubo_reth_burned_wei: q_e,
        wsteth_reth_burned_wei: q_w,
        ekubo_eth_in_wei: eq.eth_in_wei,
        wsteth_eth_in_wei: wq.eth_in_wei,
        wsteth_intermediate_wei: wq.wsteth_intermediate_wei,
        wsteth_leg2_venue: Some(wq.leg2_venue),
        eth_redeemed_wei: redeemed,
        gross_profit_wei: SignedU512::from_u256_diff(redeemed, total_eth_in),
        ekubo_ticks_crossed: eq.ticks_crossed,
    }))
}

struct DualRefineState {
    max_burnable: U256,
    cap_e: U256,
    cap_w: U256,
    best_alloc: RawAllocation,
    best_rank: AllocRank,
    delta: U256,
    min_delta: U256,
    active: bool,
}

fn collect_dual_neighbors(
    cur_e: U256,
    cur_w: U256,
    delta: U256,
    cap_e: U256,
    cap_w: U256,
    max_burnable: U256,
) -> Vec<(U256, U256)> {
    let mut neighbors: Vec<(U256, U256)> = Vec::with_capacity(8);
    if let Some(ep) = cur_e.checked_add(delta) {
        neighbors.push((ep, cur_w));
    }
    if let Some(em) = cur_e.checked_sub(delta)
        && !em.is_zero()
    {
        neighbors.push((em, cur_w));
    }
    if let Some(wp) = cur_w.checked_add(delta) {
        neighbors.push((cur_e, wp));
    }
    if let Some(wm) = cur_w.checked_sub(delta)
        && !wm.is_zero()
    {
        neighbors.push((cur_e, wm));
    }
    if let (Some(ep), Some(wm)) = (cur_e.checked_add(delta), cur_w.checked_sub(delta))
        && !wm.is_zero()
    {
        neighbors.push((ep, wm));
    }
    if let (Some(em), Some(wp)) = (cur_e.checked_sub(delta), cur_w.checked_add(delta))
        && !em.is_zero()
    {
        neighbors.push((em, wp));
    }
    if let Some(rem_e) = max_burnable.checked_sub(cur_e) {
        neighbors.push((cur_e, cap_w.min(rem_e)));
    }
    if let Some(rem_w) = max_burnable.checked_sub(cur_w) {
        neighbors.push((cap_e.min(rem_w), cur_w));
    }
    neighbors
}

#[allow(clippy::too_many_arguments)]
fn optimize_dual_disjoint_split_all(
    ekubo: &mut EkuboDirectOracle<'_>,
    wsteth: &mut WstethTwoHopOracle,
    max_burnables: &[U256],
    ekubo_max_fillable_wei: U256,
    wsteth_max_fillable_wei: U256,
    ekubo_single_opts: &[RawAllocation],
    wsteth_single_opts: &[RawAllocation],
    exchange_rate_wad: U256,
    grid_steps: usize,
) -> Result<Vec<RawAllocation>, RethDualDeep2TxError> {
    let n = max_burnables.len();
    let grid_steps_u64 =
        u64::try_from(grid_steps).map_err(|_| RethDualDeep2TxError::Overflow("grid_steps_u64"))?;
    let mut results: Vec<Option<RawAllocation>> = vec![None; n];

    struct Stage1Work {
        idx: usize,
        max_burnable: U256,
        cap_e: U256,
        cap_w: U256,
        step: U256,
        extra_pairs: Vec<(U256, U256)>,
        best: Option<(RawAllocation, AllocRank)>,
    }

    let mut stage1_list: Vec<Stage1Work> = Vec::with_capacity(n);
    let mut all_extra_ek: Vec<U256> = Vec::new();
    let mut all_extra_ws: Vec<U256> = Vec::new();

    for (idx, (&max_burnable_reth_wei, (&ekubo_single_opt, &wsteth_single_opt))) in max_burnables
        .iter()
        .zip(ekubo_single_opts.iter().zip(wsteth_single_opts.iter()))
        .enumerate()
    {
        if max_burnable_reth_wei < U256::from_u64(2) {
            if let Some(slot) = results.get_mut(idx) {
                *slot = Some(RawAllocation::infeasible(
                    "max_burnable_too_small_for_dual_split",
                ));
            }
            continue;
        }
        let max_minus_1 = max_burnable_reth_wei
            .checked_sub(U256::ONE)
            .ok_or(RethDualDeep2TxError::Overflow("max_burn_minus_1"))?;
        let cap_e = max_minus_1.min(ekubo_max_fillable_wei);
        let cap_w = max_minus_1.min(wsteth_max_fillable_wei);
        if cap_e.is_zero() || cap_w.is_zero() {
            if let Some(slot) = results.get_mut(idx) {
                *slot = Some(RawAllocation::infeasible(
                    "one_or_both_venues_zero_fillable_depth",
                ));
            }
            continue;
        }

        let step = div_u256_by_u64(max_burnable_reth_wei, grid_steps_u64)?.max(U256::ONE);
        let (quot_steps, _) = div_rem_u256(max_burnable_reth_wei, step)
            .ok_or(RethDualDeep2TxError::Overflow("max_k_div"))?;
        let max_k: usize = match quot_steps.to_u64() {
            Some(v) => usize::try_from(v).unwrap_or(grid_steps).min(grid_steps),
            None => grid_steps,
        };

        let mut ek_grid: BTreeMap<usize, EkuboFilledQuote> = BTreeMap::new();
        let mut ws_grid: BTreeMap<usize, WstethQuotedPoint> = BTreeMap::new();
        for k in 1..max_k {
            let q = mul_u256_by_usize(step, k)?;
            if q <= cap_e
                && let Some(eq) = ekubo.quote_filled(q)?
            {
                ek_grid.insert(k, eq);
            }
            if q <= cap_w
                && let Some(wq) = wsteth.quote_exact_out(q)?
            {
                ws_grid.insert(k, wq);
            }
        }

        let mut best: Option<(RawAllocation, AllocRank)> = None;
        let mut consider = |cand: Option<RawAllocation>| -> Result<(), RethDualDeep2TxError> {
            if let Some(alloc) = cand {
                let rank = alloc_rank(alloc)?;
                if best.is_none_or(|(_, br)| rank > br) {
                    best = Some((alloc, rank));
                }
            }
            Ok(())
        };

        let mut best_grid_pair: Option<(U256, U256)> = None;
        let mut best_grid_rank: Option<AllocRank> = None;
        for (&k_e, &eq) in &ek_grid {
            let q_e = mul_u256_by_usize(step, k_e)?;
            for (&k_w, &wq) in &ws_grid {
                if k_e + k_w > max_k {
                    break;
                }
                let q_w = mul_u256_by_usize(step, k_w)?;
                let total_q = q_e
                    .checked_add(q_w)
                    .ok_or(RethDualDeep2TxError::Overflow("grid_total_q"))?;
                if total_q > max_burnable_reth_wei {
                    break;
                }
                let redeemed = eth_redeemed_for_reth(total_q, exchange_rate_wad)?;
                let total_in = eq
                    .eth_in_wei
                    .checked_add(wq.eth_in_wei)
                    .ok_or(RethDualDeep2TxError::Overflow("grid_total_in"))?;
                let gross = SignedU512::from_u256_diff(redeemed, total_in);
                let rank = AllocRank {
                    gross_profit_wei: gross,
                    total_reth_burned_wei: total_q,
                    ekubo_reth_burned_wei: q_e,
                };
                if best_grid_rank.is_none_or(|br| rank > br) {
                    best_grid_rank = Some(rank);
                    best_grid_pair = Some((q_e, q_w));
                }
            }
        }
        if let Some((q_e, q_w)) = best_grid_pair {
            let cand = eval_dual_pair(
                ekubo,
                wsteth,
                q_e,
                q_w,
                cap_e,
                cap_w,
                max_burnable_reth_wei,
                exchange_rate_wad,
            )?;
            consider(cand)?;
        }

        let mut extra_pairs: Vec<(U256, U256)> =
            Vec::with_capacity(ek_grid.len() + ws_grid.len() + 8);
        let two_step = step
            .checked_add(step)
            .ok_or(RethDualDeep2TxError::Overflow("two_step"))?;
        if ek_grid.contains_key(&1) && ws_grid.contains_key(&1) && two_step <= max_burnable_reth_wei
        {
            let mut k_e: usize = 1;
            let mut k_w: usize = 1;
            let init_cand = eval_dual_pair(
                ekubo,
                wsteth,
                step,
                step,
                cap_e,
                cap_w,
                max_burnable_reth_wei,
                exchange_rate_wad,
            )?;
            consider(init_cand)?;

            while k_e + k_w < max_k {
                let next_e = ek_grid.get(&(k_e + 1)).copied();
                let next_w = ws_grid.get(&(k_w + 1)).copied();
                if next_e.is_none() && next_w.is_none() {
                    break;
                }
                let mc_e = match (next_e, ek_grid.get(&k_e).copied()) {
                    (Some(nv), Some(cv)) => {
                        Some(SignedU512::from_u256_diff(nv.eth_in_wei, cv.eth_in_wei))
                    }
                    _ => None,
                };
                let mc_w = match (next_w, ws_grid.get(&k_w).copied()) {
                    (Some(nv), Some(cv)) => {
                        Some(SignedU512::from_u256_diff(nv.eth_in_wei, cv.eth_in_wei))
                    }
                    _ => None,
                };
                let cur_tot = mul_u256_by_usize(step, k_e + k_w)?;
                let next_tot = cur_tot
                    .checked_add(step)
                    .ok_or(RethDualDeep2TxError::Overflow("wf_next_tot"))?;
                if next_tot > max_burnable_reth_wei {
                    break;
                }
                let cur_red = eth_redeemed_for_reth(cur_tot, exchange_rate_wad)?;
                let next_red = eth_redeemed_for_reth(next_tot, exchange_rate_wad)?;
                let mv = SignedU512::from_u256_diff(next_red, cur_red);

                match (mc_e, mc_w) {
                    (Some(me), None) => {
                        if me >= mv {
                            break;
                        }
                        k_e += 1;
                    }
                    (Some(me), Some(mw)) if me <= mw => {
                        if me >= mv {
                            break;
                        }
                        k_e += 1;
                    }
                    (_, Some(mw)) => {
                        if mw >= mv {
                            break;
                        }
                        k_w += 1;
                    }
                    (None, None) => break,
                }
                let q_e = mul_u256_by_usize(step, k_e)?;
                let q_w = mul_u256_by_usize(step, k_w)?;
                let cand = eval_dual_pair(
                    ekubo,
                    wsteth,
                    q_e,
                    q_w,
                    cap_e,
                    cap_w,
                    max_burnable_reth_wei,
                    exchange_rate_wad,
                )?;
                consider(cand)?;
            }

            let tot_wf = mul_u256_by_usize(step, k_e + k_w)?;
            if let Some(rem) = max_burnable_reth_wei.checked_sub(tot_wf)
                && !rem.is_zero()
            {
                let base_e = mul_u256_by_usize(step, k_e)?;
                let base_w = mul_u256_by_usize(step, k_w)?;
                if let Some(e_plus) = base_e.checked_add(rem) {
                    extra_pairs.push((e_plus, base_w));
                }
                if let Some(w_plus) = base_w.checked_add(rem) {
                    extra_pairs.push((base_e, w_plus));
                }
            }
        }

        if let Some(rem_from_e) = max_burnable_reth_wei.checked_sub(cap_e) {
            extra_pairs.push((cap_e, cap_w.min(rem_from_e)));
        }
        if let Some(rem_from_w) = max_burnable_reth_wei.checked_sub(cap_w) {
            extra_pairs.push((cap_e.min(rem_from_w), cap_w));
        }
        for &k_w in ws_grid.keys() {
            let q_w = mul_u256_by_usize(step, k_w)?;
            if cap_e
                .checked_add(q_w)
                .is_some_and(|t| t <= max_burnable_reth_wei)
            {
                extra_pairs.push((cap_e, q_w));
            }
        }
        for &k_e in ek_grid.keys() {
            let q_e = mul_u256_by_usize(step, k_e)?;
            if q_e
                .checked_add(cap_w)
                .is_some_and(|t| t <= max_burnable_reth_wei)
            {
                extra_pairs.push((q_e, cap_w));
            }
        }
        if ekubo_single_opt.feasible && wsteth_single_opt.feasible {
            let pe = cap_e.min(ekubo_single_opt.ekubo_reth_burned_wei);
            let pw = cap_w.min(wsteth_single_opt.wsteth_reth_burned_wei);
            if pe
                .checked_add(pw)
                .is_some_and(|t| t <= max_burnable_reth_wei)
            {
                extra_pairs.push((pe, pw));
            } else {
                if let Some(rem_e) = max_burnable_reth_wei.checked_sub(pe) {
                    extra_pairs.push((pe, cap_w.min(rem_e)));
                }
                if let Some(rem_w) = max_burnable_reth_wei.checked_sub(pw) {
                    extra_pairs.push((cap_e.min(rem_w), pw));
                }
            }
        } else if ekubo_single_opt.feasible {
            let pe = cap_e.min(ekubo_single_opt.ekubo_reth_burned_wei);
            if let Some(rem_e) = max_burnable_reth_wei.checked_sub(pe) {
                extra_pairs.push((pe, cap_w.min(rem_e)));
            }
        } else if wsteth_single_opt.feasible {
            let pw = cap_w.min(wsteth_single_opt.wsteth_reth_burned_wei);
            if let Some(rem_w) = max_burnable_reth_wei.checked_sub(pw) {
                extra_pairs.push((cap_e.min(rem_w), pw));
            }
        }

        for &(b_e, b_w) in &extra_pairs {
            if !b_e.is_zero()
                && !b_w.is_zero()
                && b_e <= cap_e
                && b_w <= cap_w
                && b_e
                    .checked_add(b_w)
                    .is_some_and(|t| t <= max_burnable_reth_wei)
            {
                all_extra_ek.push(b_e);
                all_extra_ws.push(b_w);
            }
        }

        stage1_list.push(Stage1Work {
            idx,
            max_burnable: max_burnable_reth_wei,
            cap_e,
            cap_w,
            step,
            extra_pairs,
            best,
        });
    }

    ekubo.prefetch_batch(&all_extra_ek)?;
    wsteth.prefetch_batch(&all_extra_ws)?;

    let mut refine_states: Vec<Option<DualRefineState>> = Vec::with_capacity(n);
    refine_states.resize_with(n, || None);
    for mut work in stage1_list {
        for (b_e, b_w) in work.extra_pairs {
            if let Some(cand) = eval_dual_pair(
                ekubo,
                wsteth,
                b_e,
                b_w,
                work.cap_e,
                work.cap_w,
                work.max_burnable,
                exchange_rate_wad,
            )? {
                let rank = alloc_rank(cand)?;
                if work.best.is_none_or(|(_, br)| rank > br) {
                    work.best = Some((cand, rank));
                }
            }
        }
        let Some((best_alloc, best_rank)) = work.best else {
            if let Some(slot) = results.get_mut(work.idx) {
                *slot = Some(RawAllocation::infeasible("dual_split_no_feasible_pair"));
            }
            continue;
        };
        let delta = work
            .step
            .checked_shr(1)
            .ok_or(RethDualDeep2TxError::Overflow("delta_init"))?
            .max(U256::ONE);
        let min_delta = div_u256_by_u64(work.max_burnable, BPS_SCALE)?.max(U256::ONE);
        if let Some(slot) = refine_states.get_mut(work.idx) {
            *slot = Some(DualRefineState {
                max_burnable: work.max_burnable,
                cap_e: work.cap_e,
                cap_w: work.cap_w,
                best_alloc,
                best_rank,
                delta,
                min_delta,
                active: true,
            });
        }
    }

    // Stage 2: lockstep 2D coordinate & transfer refinement across all active surges.
    let mut batch_ek: Vec<U256> = Vec::with_capacity(n * 8);
    let mut batch_ws: Vec<U256> = Vec::with_capacity(n * 8);
    let mut cached_neighbors: Vec<Vec<(U256, U256)>> = vec![Vec::new(); n];

    for _ in 0..MAX_REFINE_ITERS {
        batch_ek.clear();
        batch_ws.clear();
        let mut any_active = false;

        for (idx, st_opt) in refine_states.iter().enumerate() {
            let Some(st) = st_opt else {
                continue;
            };
            if !st.active {
                continue;
            }
            any_active = true;
            let cur_e = st.best_alloc.ekubo_reth_burned_wei;
            let cur_w = st.best_alloc.wsteth_reth_burned_wei;
            let neighbors =
                collect_dual_neighbors(cur_e, cur_w, st.delta, st.cap_e, st.cap_w, st.max_burnable);
            for &(n_e, n_w) in &neighbors {
                if (n_e != cur_e || n_w != cur_w)
                    && !n_e.is_zero()
                    && !n_w.is_zero()
                    && n_e <= st.cap_e
                    && n_w <= st.cap_w
                    && n_e.checked_add(n_w).is_some_and(|t| t <= st.max_burnable)
                {
                    batch_ek.push(n_e);
                    batch_ws.push(n_w);
                }
            }
            if let Some(slot) = cached_neighbors.get_mut(idx) {
                *slot = neighbors;
            }
        }
        if !any_active {
            break;
        }
        ekubo.prefetch_batch(&batch_ek)?;
        wsteth.prefetch_batch(&batch_ws)?;

        for (idx, st_opt) in refine_states.iter_mut().enumerate() {
            let Some(st) = st_opt else {
                continue;
            };
            if !st.active {
                continue;
            }
            let cur_e = st.best_alloc.ekubo_reth_burned_wei;
            let cur_w = st.best_alloc.wsteth_reth_burned_wei;
            let mut improved = false;
            if let Some(neighbors) = cached_neighbors.get(idx) {
                for &(n_e, n_w) in neighbors {
                    if n_e == cur_e && n_w == cur_w {
                        continue;
                    }
                    if let Some(cand) = eval_dual_pair(
                        ekubo,
                        wsteth,
                        n_e,
                        n_w,
                        st.cap_e,
                        st.cap_w,
                        st.max_burnable,
                        exchange_rate_wad,
                    )? {
                        let rank = alloc_rank(cand)?;
                        if rank > st.best_rank {
                            st.best_alloc = cand;
                            st.best_rank = rank;
                            improved = true;
                        }
                    }
                }
            }
            if improved {
                continue;
            }
            if st.delta <= st.min_delta {
                st.active = false;
                continue;
            }
            let half = st
                .delta
                .checked_shr(1)
                .ok_or(RethDualDeep2TxError::Overflow("delta_half"))?;
            st.delta = half.max(st.min_delta);
        }
    }

    for (idx, st_opt) in refine_states.into_iter().enumerate() {
        if let Some(st) = st_opt
            && let Some(slot) = results.get_mut(idx)
        {
            *slot = Some(st.best_alloc);
        }
    }

    Ok(results
        .into_iter()
        .map(|opt| opt.unwrap_or_else(|| RawAllocation::infeasible("dual_split_no_feasible_pair")))
        .collect())
}

// --------------------------------------------------------------------------- strategy & regime evaluation

const fn strategy_tie_rank(strategy: &str) -> u8 {
    match strategy.as_bytes() {
        b"ekubo_direct_only" => 4,
        b"wsteth_two_hop_only" => 3,
        b"dual_deep_atomic_1tx_counterfactual" => 2,
        b"dual_deep_sequential_2tx" => 1,
        _ => 0,
    }
}

fn compute_shares_bps(
    ekubo_reth: U256,
    wsteth_reth: U256,
) -> Result<(u64, u64), RethDualDeep2TxError> {
    let total = ekubo_reth
        .checked_add(wsteth_reth)
        .ok_or(RethDualDeep2TxError::Overflow("shares_total"))?;
    if total.is_zero() {
        return Ok((0, 0));
    }
    if wsteth_reth.is_zero() {
        return Ok((BPS_SCALE, 0));
    }
    if ekubo_reth.is_zero() {
        return Ok((0, BPS_SCALE));
    }
    let ek_bps = mul_div_down(ekubo_reth, U256::from_u64(BPS_SCALE), total)
        .and_then(U256::to_u64)
        .ok_or(RethDualDeep2TxError::Overflow("ekubo_share_bps"))?;
    let ws_bps = BPS_SCALE
        .checked_sub(ek_bps)
        .ok_or(RethDualDeep2TxError::Overflow("wsteth_share_bps"))?;
    Ok((ek_bps, ws_bps))
}

fn compute_policy_max_bribe_wei(
    profitable: bool,
    net_profit_wei: SignedU512,
    bribe_share_bps: u64,
    min_net_profit_wei: U256,
) -> Result<U512, RethDualDeep2TxError> {
    if !profitable || !net_profit_wei.is_positive() {
        return Ok(U512::ZERO);
    }
    let raw_cap = net_profit_wei
        .mag
        .checked_sub(min_net_profit_wei.to_u512())
        .unwrap_or(U512::ZERO);
    let num = checked_mul_u512_u64(net_profit_wei.mag, bribe_share_bps)
        .ok_or(RethDualDeep2TxError::Overflow("bribe_share_mul"))?;
    let (share_cap, _) = div_rem_u512_by_u64(num, BPS_SCALE)
        .ok_or(RethDualDeep2TxError::Overflow("bribe_share_div"))?;
    Ok(raw_cap.min(share_cap))
}

fn compute_breakeven_base_fee_wei(
    feasible: bool,
    gross_profit_wei: SignedU512,
    gas_used: u64,
    min_net_profit_wei: U256,
) -> Result<U512, RethDualDeep2TxError> {
    if !feasible || gas_used == 0 || gross_profit_wei < SignedU512::from_u256(min_net_profit_wei) {
        return Ok(U512::ZERO);
    }
    let diff = gross_profit_wei
        .mag
        .checked_sub(min_net_profit_wei.to_u512())
        .unwrap_or(U512::ZERO);
    let (q, _) = div_rem_u512_by_u64(diff, gas_used)
        .ok_or(RethDualDeep2TxError::Overflow("breakeven_base_fee_div"))?;
    Ok(q)
}

#[derive(Clone, Debug)]
struct BuiltStrategy {
    dto: StrategyEvaluation,
    gas_cost_wei: U512,
    net_profit_wei: SignedU512,
    policy_max_bribe_wei: U512,
}

impl BuiltStrategy {
    fn actionable_net(&self) -> SignedU512 {
        if self.dto.profitable {
            self.net_profit_wei
        } else {
            SignedU512::ZERO
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn build_strategy_entry(
    strategy: &'static str,
    alloc: RawAllocation,
    max_burnable_reth_wei: U256,
    gas_used: u64,
    base_fee_wei: U256,
    bribe_share_bps: u64,
    min_net_profit_wei: U256,
) -> Result<BuiltStrategy, RethDualDeep2TxError> {
    let counterfactual_only = strategy == STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL;
    let deployable_today = !counterfactual_only;
    let tx_count: u8 = if strategy == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX {
        2
    } else {
        1
    };

    let total_reth = alloc.total_reth_burned_wei()?;
    let total_eth_in = alloc.total_eth_in_wei()?;
    let gas_cost_wei = mul_u256_to_u512(U256::from_u64(gas_used), base_fee_wei);

    let (net_profit_wei, profitable, ek_bps, ws_bps, util_bps) = if alloc.feasible {
        let net = alloc
            .gross_profit_wei
            .checked_sub_u512(gas_cost_wei)
            .ok_or(RethDualDeep2TxError::Overflow("net_profit_wei"))?;
        let prof = net >= SignedU512::from_u256(min_net_profit_wei);
        let (ek_b, ws_b) =
            compute_shares_bps(alloc.ekubo_reth_burned_wei, alloc.wsteth_reth_burned_wei)?;
        let util = mul_div_down(total_reth, U256::from_u64(BPS_SCALE), max_burnable_reth_wei)
            .and_then(U256::to_u64)
            .ok_or(RethDualDeep2TxError::Overflow("capacity_utilization_bps"))?;
        (net, prof, ek_b, ws_b, util)
    } else {
        (SignedU512::new(true, gas_cost_wei), false, 0, 0, 0)
    };

    let max_bribe = compute_policy_max_bribe_wei(
        profitable,
        net_profit_wei,
        bribe_share_bps,
        min_net_profit_wei,
    )?;
    let breakeven_bf = compute_breakeven_base_fee_wei(
        alloc.feasible,
        alloc.gross_profit_wei,
        gas_used,
        min_net_profit_wei,
    )?;

    let dto = StrategyEvaluation {
        breakeven_base_fee_wei: u512_to_dec_string(breakeven_bf),
        capacity_utilization_bps: util_bps,
        counterfactual_only,
        deployable_today,
        ekubo_eth_in_wei: alloc.ekubo_eth_in_wei.to_dec_string(),
        ekubo_reth_burned_wei: alloc.ekubo_reth_burned_wei.to_dec_string(),
        ekubo_share_bps: ek_bps,
        ekubo_ticks_crossed: alloc.ekubo_ticks_crossed,
        eth_redeemed_wei: alloc.eth_redeemed_wei.to_dec_string(),
        feasible: alloc.feasible,
        gas_cost_wei: u512_to_dec_string(gas_cost_wei),
        gas_used,
        gross_profit_wei: signed_u512_to_dec_string(alloc.gross_profit_wei),
        infeasible_reason: alloc.infeasible_reason,
        net_profit_wei: signed_u512_to_dec_string(net_profit_wei),
        policy_max_bribe_wei: u512_to_dec_string(max_bribe),
        profitable,
        strategy,
        total_eth_in_wei: total_eth_in.to_dec_string(),
        total_reth_burned_wei: total_reth.to_dec_string(),
        tx_count,
        wsteth_eth_in_wei: alloc.wsteth_eth_in_wei.to_dec_string(),
        wsteth_intermediate_wei: alloc.wsteth_intermediate_wei.map(U256::to_dec_string),
        wsteth_leg2_venue: alloc.wsteth_leg2_venue,
        wsteth_reth_burned_wei: alloc.wsteth_reth_burned_wei.to_dec_string(),
        wsteth_share_bps: ws_bps,
    };

    Ok(BuiltStrategy {
        dto,
        gas_cost_wei,
        net_profit_wei,
        policy_max_bribe_wei: max_bribe,
    })
}

fn select_winner(candidates: &[&BuiltStrategy]) -> (&'static str, SignedU512, U512) {
    let mut best_name: &'static str = WINNER_NONE_PROFITABLE;
    let mut best_rank: Option<(SignedU512, u8)> = None;
    let mut best_net = SignedU512::ZERO;
    let mut best_bribe = U512::ZERO;

    for cand in candidates {
        if !cand.dto.profitable {
            continue;
        }
        let rank = (cand.net_profit_wei, strategy_tie_rank(cand.dto.strategy));
        if best_rank.is_none_or(|br| rank > br) {
            best_rank = Some(rank);
            best_name = cand.dto.strategy;
            best_net = cand.net_profit_wei;
            best_bribe = cand.policy_max_bribe_wei;
        }
    }
    (best_name, best_net, best_bribe)
}

// --------------------------------------------------------------------------- top-level kernel

/// Evaluate all `(surge × base_fee)` cells for disjoint dual-deep whale splits
/// (`explicit_pool_snapshot` mode) in ONE pure checked-integer Rust call.
pub fn evaluate_reth_dual_deep_2tx(
    req: RethDualDeep2TxRequest,
) -> Result<RethDualDeep2TxResponse, RethDualDeep2TxError> {
    // 1. Fail-closed parameter validation matching Python `analyze_dual_deep_whale_splits`.
    if req.exchange_rate_wad.is_zero() {
        return Err(RethDualDeep2TxError::InvalidInput(String::from(
            "exchange_rate_wad must be >= 1",
        )));
    }
    if req.bribe_share_bps > BPS_SCALE {
        return Err(RethDualDeep2TxError::InvalidInput(format!(
            "bribe_share_bps must be in 0..={BPS_SCALE}, got {}",
            req.bribe_share_bps
        )));
    }
    if !(MIN_SPLIT_GRID_STEPS..=MAX_SPLIT_GRID_STEPS).contains(&req.split_grid_steps) {
        return Err(RethDualDeep2TxError::InvalidInput(format!(
            "split_grid_steps must be in {MIN_SPLIT_GRID_STEPS}..={MAX_SPLIT_GRID_STEPS}, got {}",
            req.split_grid_steps
        )));
    }
    if req.recommend_1tx_savings_threshold_wei.is_zero() {
        return Err(RethDualDeep2TxError::InvalidInput(String::from(
            "recommend_1tx_savings_threshold_wei must be >= 1",
        )));
    }
    if req.ekubo_0d_gas < MIN_TX_GAS {
        return Err(RethDualDeep2TxError::InvalidInput(format!(
            "ekubo_0d_gas must be >= {MIN_TX_GAS}, got {}",
            req.ekubo_0d_gas
        )));
    }
    if req.wsteth_two_hop_0d_gas < MIN_TX_GAS {
        return Err(RethDualDeep2TxError::InvalidInput(format!(
            "wsteth_two_hop_0d_gas must be >= {MIN_TX_GAS}, got {}",
            req.wsteth_two_hop_0d_gas
        )));
    }
    let sequential_2tx_gas = match req.sequential_2tx_gas {
        Some(v) => {
            if v < 2 * MIN_TX_GAS {
                return Err(RethDualDeep2TxError::InvalidInput(format!(
                    "sequential_2tx_gas must be >= {}, got {v}",
                    2 * MIN_TX_GAS
                )));
            }
            v
        }
        None => req
            .ekubo_0d_gas
            .checked_add(req.wsteth_two_hop_0d_gas)
            .ok_or(RethDualDeep2TxError::Overflow("sequential_2tx_gas"))?,
    };
    if req.atomic_1tx_counterfactual_gas < MIN_TX_GAS {
        return Err(RethDualDeep2TxError::InvalidInput(format!(
            "atomic_1tx_counterfactual_gas must be >= {MIN_TX_GAS}, got {}",
            req.atomic_1tx_counterfactual_gas
        )));
    }
    if !(MIN_TICKS_PER_POOL..=MAX_TICKS_PER_POOL).contains(&req.max_ticks_per_pool) {
        return Err(RethDualDeep2TxError::InvalidInput(format!(
            "max_ticks_per_pool must be in {MIN_TICKS_PER_POOL}..={MAX_TICKS_PER_POOL}, got {}",
            req.max_ticks_per_pool
        )));
    }
    if req.ekubo_direct_pool.venue != EKUBO_ETH_RETH_VENUE {
        return Err(RethDualDeep2TxError::InvalidInput(format!(
            "ekubo_direct_pool.venue must be {EKUBO_ETH_RETH_VENUE:?}, got {:?}",
            req.ekubo_direct_pool.venue
        )));
    }
    if !req.ekubo_direct_pool.usable {
        return Err(RethDualDeep2TxError::InvalidInput(String::from(
            "ekubo_direct_pool.usable must be true",
        )));
    }
    if req.univ4_wsteth_reth_pools.is_empty() {
        return Err(RethDualDeep2TxError::InvalidInput(String::from(
            "univ4_wsteth_reth_pools must be non-empty",
        )));
    }

    if req.surge_deposits_eth_wei.is_empty() || req.surge_deposits_eth_wei.len() > MAX_SURGES {
        return Err(RethDualDeep2TxError::InvalidInput(format!(
            "surge_deposits_eth_wei must contain 1..={MAX_SURGES} entries, got {}",
            req.surge_deposits_eth_wei.len()
        )));
    }
    let mut surge_set: BTreeSet<U256> = BTreeSet::new();
    for (idx, &dep) in req.surge_deposits_eth_wei.iter().enumerate() {
        if dep.is_zero() {
            return Err(RethDualDeep2TxError::InvalidInput(format!(
                "surge_deposits_eth_wei[{idx}] must be >= 1"
            )));
        }
        if !surge_set.insert(dep) {
            return Err(RethDualDeep2TxError::InvalidInput(String::from(
                "surge_deposits_eth_wei must contain unique values",
            )));
        }
    }
    let sorted_surges: Vec<U256> = surge_set.into_iter().collect();

    if req.base_fees_wei.is_empty() || req.base_fees_wei.len() > MAX_BASE_FEES {
        return Err(RethDualDeep2TxError::InvalidInput(format!(
            "base_fees_wei must contain 1..={MAX_BASE_FEES} entries, got {}",
            req.base_fees_wei.len()
        )));
    }
    let mut fee_set: BTreeSet<U256> = BTreeSet::new();
    for &fee in &req.base_fees_wei {
        if !fee_set.insert(fee) {
            return Err(RethDualDeep2TxError::InvalidInput(String::from(
                "base_fees_wei must contain unique values",
            )));
        }
    }
    let sorted_fees: Vec<U256> = fee_set.into_iter().collect();

    let mut max_burnables: Vec<U256> = Vec::with_capacity(sorted_surges.len());
    for &dep in &sorted_surges {
        let max_b = mul_div_down(dep, WAD_U256, req.exchange_rate_wad)
            .ok_or(RethDualDeep2TxError::Overflow("max_burnable_reth_wei"))?;
        if max_b.is_zero() {
            return Err(RethDualDeep2TxError::InvalidInput(format!(
                "surge deposit {} yields 0 max_burnable_reth_wei at rate {}",
                dep.to_dec_string(),
                req.exchange_rate_wad.to_dec_string()
            )));
        }
        max_burnables.push(max_b);
    }

    let max_surge_deposit = sorted_surges
        .last()
        .copied()
        .ok_or_else(|| RethDualDeep2TxError::InvalidInput(String::from("empty surges")))?;
    let max_global_burnable = max_burnables
        .iter()
        .copied()
        .max()
        .ok_or_else(|| RethDualDeep2TxError::InvalidInput(String::from("empty surges")))?;

    // 2. Build memoized oracles reusing `cl_multitick` & `wsteth_two_hop` directly in RAM.
    let mut ekubo_oracle = EkuboDirectOracle::new(
        &req.ekubo_direct_pool,
        &req.ekubo_direct_ticks,
        req.exchange_rate_wad,
    );
    let mut wsteth_oracle = WstethTwoHopOracle::new(
        req.ekubo_eth_wsteth_pool,
        req.ekubo_eth_wsteth_ticks,
        req.univ4_wsteth_reth_pools,
        req.univ4_wsteth_reth_ticks_by_pool,
        req.max_ticks_per_pool,
    );

    let ekubo_max_fillable = ekubo_oracle.max_fillable_up_to(max_global_burnable)?;
    let wsteth_max_fillable = wsteth_oracle.max_fillable_up_to(max_global_burnable)?;
    let combined_max_fillable = ekubo_max_fillable
        .to_u512()
        .checked_add(wsteth_max_fillable.to_u512())
        .ok_or(RethDualDeep2TxError::Overflow("combined_max_fillable"))?;

    // 3. Pre-warm Stage-1 grid sizes across ALL surges in full 32-size batches so repeated
    //    grid calls across surges share minimal pool-parse overhead.
    let mut prewarm_ek: Vec<U256> =
        Vec::with_capacity(sorted_surges.len() * (req.split_grid_steps + 2));
    let mut prewarm_ws: Vec<U256> =
        Vec::with_capacity(sorted_surges.len() * (req.split_grid_steps + 2));
    let grid_steps_u64 = u64::try_from(req.split_grid_steps)
        .map_err(|_| RethDualDeep2TxError::Overflow("grid_steps_u64"))?;
    for &max_burn in &max_burnables {
        let cap_e_single = max_burn.min(ekubo_max_fillable);
        if !cap_e_single.is_zero() {
            prewarm_ek.extend(build_1d_grid(cap_e_single, req.split_grid_steps)?);
        }
        let cap_w_single = max_burn.min(wsteth_max_fillable);
        if !cap_w_single.is_zero() {
            prewarm_ws.extend(build_1d_grid(cap_w_single, req.split_grid_steps)?);
        }
        if max_burn >= U256::from_u64(2) {
            let max_m1 = max_burn
                .checked_sub(U256::ONE)
                .ok_or(RethDualDeep2TxError::Overflow("prewarm_max_m1"))?;
            let cap_e_dual = max_m1.min(ekubo_max_fillable);
            let cap_w_dual = max_m1.min(wsteth_max_fillable);
            if !cap_e_dual.is_zero() && !cap_w_dual.is_zero() {
                let step = div_u256_by_u64(max_burn, grid_steps_u64)?.max(U256::ONE);
                let (q_steps, _) = div_rem_u256(max_burn, step)
                    .ok_or(RethDualDeep2TxError::Overflow("prewarm_max_k"))?;
                let max_k: usize = match q_steps.to_u64() {
                    Some(v) => usize::try_from(v)
                        .unwrap_or(req.split_grid_steps)
                        .min(req.split_grid_steps),
                    None => req.split_grid_steps,
                };
                for k in 1..max_k {
                    let q = mul_u256_by_usize(step, k)?;
                    if q <= cap_e_dual {
                        prewarm_ek.push(q);
                    }
                    if q <= cap_w_dual {
                        prewarm_ws.push(q);
                    }
                }
            }
        }
    }
    ekubo_oracle.prefetch_batch(&prewarm_ek)?;
    wsteth_oracle.prefetch_batch(&prewarm_ws)?;

    // 4. Optimize across all surges in lockstep (base-fee-invariant) & evaluate all base fees.
    let ek_opts = optimize_ekubo_single_all(
        &mut ekubo_oracle,
        &max_burnables,
        ekubo_max_fillable,
        req.exchange_rate_wad,
        req.split_grid_steps,
    )?;
    let ws_opts = optimize_wsteth_single_all(
        &mut wsteth_oracle,
        &max_burnables,
        wsteth_max_fillable,
        req.exchange_rate_wad,
        req.split_grid_steps,
    )?;
    let dual_opts = optimize_dual_disjoint_split_all(
        &mut ekubo_oracle,
        &mut wsteth_oracle,
        &max_burnables,
        ekubo_max_fillable,
        wsteth_max_fillable,
        &ek_opts,
        &ws_opts,
        req.exchange_rate_wad,
        req.split_grid_steps,
    )?;

    let fee_strings: Vec<String> = sorted_fees.iter().map(|f| f.to_dec_string()).collect();

    let mut deployable_counts: BTreeMap<&'static str, usize> = BTreeMap::from([
        (STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX, 0),
        (STRATEGY_EKUBO_DIRECT_ONLY, 0),
        (WINNER_NONE_PROFITABLE, 0),
        (STRATEGY_WSTETH_TWO_HOP_ONLY, 0),
    ]);
    let mut counterfactual_counts: BTreeMap<&'static str, usize> = BTreeMap::from([
        (STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL, 0),
        (STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX, 0),
        (STRATEGY_EKUBO_DIRECT_ONLY, 0),
        (WINNER_NONE_PROFITABLE, 0),
        (STRATEGY_WSTETH_TWO_HOP_ONLY, 0),
    ]);
    let mut first_crossover_2tx: BTreeMap<String, Option<String>> =
        fee_strings.iter().map(|s| (s.clone(), None)).collect();
    let mut first_crossover_1tx: BTreeMap<String, Option<String>> =
        fee_strings.iter().map(|s| (s.clone(), None)).collect();

    let mut dual_2tx_wins: usize = 0;
    let mut dual_1tx_wins: usize = 0;
    let mut flips_by_1tx: usize = 0;
    let mut max_dual_2tx_gain = SignedU512::ZERO;
    let mut max_dual_1tx_gain = SignedU512::ZERO;
    let mut max_winning_1tx_savings = SignedU512::ZERO;
    let mut max_feasible_1tx_savings = SignedU512::ZERO;
    let mut best_dual_2tx_cell: Option<BestDual2TxCell> = None;
    let mut total_cells: usize = 0;

    let mut per_surge_results: Vec<SurgeResult> = Vec::with_capacity(sorted_surges.len());
    for (idx, (&dep_wei, &max_burn)) in sorted_surges.iter().zip(max_burnables.iter()).enumerate() {
        let dep_str = dep_wei.to_dec_string();
        let ek_opt = ek_opts
            .get(idx)
            .copied()
            .unwrap_or_else(|| RawAllocation::infeasible("ekubo_direct_unfillable"));
        let ws_opt = ws_opts
            .get(idx)
            .copied()
            .unwrap_or_else(|| RawAllocation::infeasible("wsteth_two_hop_unfillable"));
        let dual_opt = dual_opts
            .get(idx)
            .copied()
            .unwrap_or_else(|| RawAllocation::infeasible("dual_split_no_feasible_pair"));

        let mut regimes: Vec<RegimeResult> = Vec::with_capacity(sorted_fees.len());
        for (&fee, bf_str) in sorted_fees.iter().zip(fee_strings.iter()) {
            total_cells += 1;

            let s_ek = build_strategy_entry(
                STRATEGY_EKUBO_DIRECT_ONLY,
                ek_opt,
                max_burn,
                req.ekubo_0d_gas,
                fee,
                req.bribe_share_bps,
                req.min_net_profit_wei,
            )?;
            let s_ws = build_strategy_entry(
                STRATEGY_WSTETH_TWO_HOP_ONLY,
                ws_opt,
                max_burn,
                req.wsteth_two_hop_0d_gas,
                fee,
                req.bribe_share_bps,
                req.min_net_profit_wei,
            )?;
            let s_2tx = build_strategy_entry(
                STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
                dual_opt,
                max_burn,
                sequential_2tx_gas,
                fee,
                req.bribe_share_bps,
                req.min_net_profit_wei,
            )?;
            let s_1tx = build_strategy_entry(
                STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL,
                dual_opt,
                max_burn,
                req.atomic_1tx_counterfactual_gas,
                fee,
                req.bribe_share_bps,
                req.min_net_profit_wei,
            )?;

            let (best_single_venue, best_single_net, _) = select_winner(&[&s_ek, &s_ws]);
            let (w_dep, w_dep_net, w_dep_bribe) = select_winner(&[&s_ek, &s_ws, &s_2tx]);
            let (w_cf, w_cf_net, w_cf_bribe) = select_winner(&[&s_ek, &s_ws, &s_2tx, &s_1tx]);

            let act_2tx = s_2tx.actionable_net();
            let act_1tx = s_1tx.actionable_net();
            let dual_2tx_gain = act_2tx
                .checked_sub(best_single_net)
                .ok_or(RethDualDeep2TxError::Overflow("dual_2tx_gain"))?;
            let dual_1tx_gain = act_1tx
                .checked_sub(best_single_net)
                .ok_or(RethDualDeep2TxError::Overflow("dual_1tx_gain"))?;
            let gas_savings_1tx = if dual_opt.feasible {
                SignedU512::from_u512_diff(s_2tx.gas_cost_wei, s_1tx.gas_cost_wei)
            } else {
                SignedU512::ZERO
            };
            let actionable_1tx_gain = act_1tx
                .checked_sub(act_2tx)
                .ok_or(RethDualDeep2TxError::Overflow("actionable_1tx_gain"))?;
            let flips = w_dep != STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
                && w_cf == STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL;

            // Update summary accumulators matching Python `_compute_summary`.
            if let Some(cnt) = deployable_counts.get_mut(w_dep) {
                *cnt += 1;
            }
            if let Some(cnt) = counterfactual_counts.get_mut(w_cf) {
                *cnt += 1;
            }
            if gas_savings_1tx > max_feasible_1tx_savings {
                max_feasible_1tx_savings = gas_savings_1tx;
            }
            if dual_2tx_gain > max_dual_2tx_gain {
                max_dual_2tx_gain = dual_2tx_gain;
                best_dual_2tx_cell = Some(BestDual2TxCell {
                    base_fee_wei: bf_str.clone(),
                    dual_2tx_gain_vs_best_single_wei: signed_u512_to_dec_string(dual_2tx_gain),
                    ekubo_share_bps: s_2tx.dto.ekubo_share_bps,
                    net_profit_wei: s_2tx.dto.net_profit_wei.clone(),
                    surge_deposit_eth_wei: dep_str.clone(),
                    wsteth_share_bps: s_2tx.dto.wsteth_share_bps,
                });
            }
            if dual_1tx_gain > max_dual_1tx_gain {
                max_dual_1tx_gain = dual_1tx_gain;
            }
            if w_dep == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX {
                dual_2tx_wins += 1;
                if let Some(slot) = first_crossover_2tx.get_mut(bf_str)
                    && slot.is_none()
                {
                    *slot = Some(dep_str.clone());
                }
            }
            if w_cf == STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL {
                dual_1tx_wins += 1;
                if let Some(slot) = first_crossover_1tx.get_mut(bf_str)
                    && slot.is_none()
                {
                    *slot = Some(dep_str.clone());
                }
                if gas_savings_1tx > max_winning_1tx_savings {
                    max_winning_1tx_savings = gas_savings_1tx;
                }
            }
            if flips {
                flips_by_1tx += 1;
            }

            regimes.push(RegimeResult {
                atomic_1tx_vs_2tx_actionable_net_gain_wei: signed_u512_to_dec_string(
                    actionable_1tx_gain,
                ),
                atomic_1tx_vs_2tx_gas_savings_wei: signed_u512_to_dec_string(gas_savings_1tx),
                base_fee_wei: bf_str.clone(),
                best_single_net_profit_wei: signed_u512_to_dec_string(best_single_net),
                best_single_venue,
                counterfactual_1tx_flips_winner: flips,
                dual_1tx_gain_vs_best_single_wei: signed_u512_to_dec_string(dual_1tx_gain),
                dual_2tx_gain_vs_best_single_wei: signed_u512_to_dec_string(dual_2tx_gain),
                strategies: RegimeStrategies {
                    dual_deep_atomic_1tx_counterfactual: s_1tx.dto,
                    dual_deep_sequential_2tx: s_2tx.dto,
                    ekubo_direct_only: s_ek.dto,
                    wsteth_two_hop_only: s_ws.dto,
                },
                winner_deployable_today: w_dep,
                winner_deployable_today_net_profit_wei: signed_u512_to_dec_string(w_dep_net),
                winner_deployable_today_policy_max_bribe_wei: u512_to_dec_string(w_dep_bribe),
                winner_with_counterfactual_1tx: w_cf,
                winner_with_counterfactual_1tx_net_profit_wei: signed_u512_to_dec_string(w_cf_net),
                winner_with_counterfactual_1tx_policy_max_bribe_wei: u512_to_dec_string(w_cf_bribe),
            });
        }

        per_surge_results.push(SurgeResult {
            max_burnable_reth_wei: max_burn.to_dec_string(),
            regimes,
            surge_deposit_eth_wei: dep_str,
            surge_id: format!("surge_{:02}", idx + 1),
        });
    }

    let thresh_signed = SignedU512::from_u256(req.recommend_1tx_savings_threshold_wei);
    let recommend_1tx = max_winning_1tx_savings.is_positive()
        && (flips_by_1tx > 0 || max_winning_1tx_savings >= thresh_signed);

    let rationale = if dual_1tx_wins == 0 {
        String::from(
            "Counterfactual 1-tx dual-deep split wins 0 cells; keep existing single-venue \
             deployed contracts and preserve EIP-170 headroom.",
        )
    } else if recommend_1tx {
        format!(
            "Counterfactual 1-tx dual-deep split wins {dual_1tx_wins}/{total_cells} cells, \
             flips {flips_by_1tx} winner cells, and saves up to {} ETH vs 2-tx sequential bundle \
             (threshold {} ETH).",
            fmt_wei_eth_6(max_winning_1tx_savings.mag)?,
            fmt_wei_eth_6(req.recommend_1tx_savings_threshold_wei.to_u512())?,
        )
    } else {
        format!(
            "2-tx sequential bundle already captures dual-deep wins \
             ({dual_2tx_wins}/{total_cells} cells, 0 winner flips by 1-tx); counterfactual 1-tx \
             saves at most {} ETH (< threshold {} ETH), so preserve EIP-170 \
             margin on OasisAtomicRethBurnExecutor.sol.",
            fmt_wei_eth_6(max_winning_1tx_savings.mag)?,
            fmt_wei_eth_6(req.recommend_1tx_savings_threshold_wei.to_u512())?,
        )
    };

    let parameters = DualDeep2TxParameters {
        atomic_1tx_counterfactual_gas: req.atomic_1tx_counterfactual_gas,
        base_fees_wei: fee_strings,
        bribe_share_bps: req.bribe_share_bps,
        ekubo_0d_gas: req.ekubo_0d_gas,
        exchange_rate_wad: req.exchange_rate_wad.to_dec_string(),
        max_ticks_per_pool: req.max_ticks_per_pool,
        min_net_profit_wei: req.min_net_profit_wei.to_dec_string(),
        recommend_1tx_savings_threshold_wei: req
            .recommend_1tx_savings_threshold_wei
            .to_dec_string(),
        sequential_2tx_gas,
        split_grid_steps: req.split_grid_steps,
        surge_deposits_eth_wei: sorted_surges.iter().map(|s| s.to_dec_string()).collect(),
        wsteth_two_hop_0d_gas: req.wsteth_two_hop_0d_gas,
    };

    let capacity_diagnostics = CapacityDiagnostics {
        combined_disjoint_max_fillable_reth_wei: u512_to_dec_string(combined_max_fillable),
        ekubo_direct_max_fillable_reth_wei: ekubo_max_fillable.to_dec_string(),
        max_surge_burnable_reth_wei: max_global_burnable.to_dec_string(),
        max_surge_deposit_eth_wei: max_surge_deposit.to_dec_string(),
        wsteth_two_hop_max_fillable_reth_wei: wsteth_max_fillable.to_dec_string(),
    };

    let summary = DualDeep2TxSummary {
        base_fee_count: sorted_fees.len(),
        best_dual_2tx_cell,
        counterfactual_1tx_winner_flip_count: flips_by_1tx,
        counts_toward_direct_5bps_gate: false,
        dual_1tx_wins_count: dual_1tx_wins,
        dual_2tx_wins_count: dual_2tx_wins,
        execution_eligible: false,
        first_counterfactual_1tx_crossover_surge_eth_wei_by_base_fee: first_crossover_1tx,
        first_crossover_surge_eth_wei_by_base_fee: first_crossover_2tx,
        max_atomic_1tx_gas_savings_wei: signed_u512_to_dec_string(max_winning_1tx_savings),
        max_dual_1tx_gain_vs_single_wei: signed_u512_to_dec_string(max_dual_1tx_gain),
        max_dual_2tx_gain_vs_single_wei: signed_u512_to_dec_string(max_dual_2tx_gain),
        max_feasible_1tx_gas_savings_wei: signed_u512_to_dec_string(max_feasible_1tx_savings),
        promotion_evaluated: false,
        recommend_1tx_savings_threshold_wei: req
            .recommend_1tx_savings_threshold_wei
            .to_dec_string(),
        recommend_new_1tx_contract_entrypoint: recommend_1tx,
        recommendation_rationale: rationale,
        release_permitted: false,
        shadow_only: true,
        surge_count: per_surge_results.len(),
        total_cells,
        winner_deployable_today_counts: deployable_counts,
        winner_with_counterfactual_1tx_counts: counterfactual_counts,
        wsteth_curve_source: CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT,
    };

    let canonical_body = RethDualDeep2TxCanonicalBody {
        capacity_diagnostics: &capacity_diagnostics,
        counts_toward_direct_5bps_gate: false,
        execution_eligible: false,
        parameters: &parameters,
        per_surge_results: &per_surge_results,
        promotion_evaluated: false,
        release_permitted: false,
        schema: RETH_DUAL_DEEP_2TX_SCHEMA,
        shadow_only: true,
        summary: &summary,
    };
    let canonical_json = serde_json::to_string(&canonical_body)
        .map_err(|e| RethDualDeep2TxError::Serialization(e.to_string()))?;
    let result_sha256 = hex::encode(Sha256::digest(canonical_json.as_bytes()));

    Ok(RethDualDeep2TxResponse {
        capacity_diagnostics,
        counts_toward_direct_5bps_gate: false,
        execution_eligible: false,
        parameters,
        per_surge_results,
        promotion_evaluated: false,
        release_permitted: false,
        result_sha256,
        schema: RETH_DUAL_DEEP_2TX_SCHEMA,
        shadow_only: true,
        summary,
    })
}

/// Wire JSON entrypoint invoked by `oasis_evaluate_reth_dual_deep_2tx_json`.
pub fn evaluate_reth_dual_deep_2tx_wire_json(raw: &str) -> Result<String, RethDualDeep2TxError> {
    let req: RethDualDeep2TxRequest =
        serde_json::from_str(raw).map_err(|e| RethDualDeep2TxError::InvalidInput(e.to_string()))?;
    let resp = evaluate_reth_dual_deep_2tx(req)?;

    #[derive(Serialize)]
    struct WireOk<'a> {
        ok: bool,
        result: &'a RethDualDeep2TxResponse,
    }

    serde_json::to_string(&WireOk {
        ok: true,
        result: &resp,
    })
    .map_err(|e| RethDualDeep2TxError::Serialization(e.to_string()))
}

// --------------------------------------------------------------------------- unit tests

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cl_depth::{
        EKUBO_ETH_RETH_FEE_U64, ekubo_tick_to_fixed_sqrt_ratio_x128, ekubo_to_fixed_x128,
    };
    use crate::wsteth_two_hop::{
        EKUBO_CORE, EKUBO_ETH_WSTETH_FEE_U64, EKUBO_ETH_WSTETH_POOL_CONFIG,
        EKUBO_ETH_WSTETH_POOL_ID, EKUBO_ETH_WSTETH_TICK_SPACING, EKUBO_ETH_WSTETH_VENUE,
        RETH_TOKEN, UNIV4_POOL_MANAGER, UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        UNIV4_WSTETH_RETH_PRIMARY_POOL_ID, UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        UNIV4_WSTETH_RETH_PRIMARY_VENUE, UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        UNIV4_WSTETH_RETH_SECONDARY_POOL_ID, UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        UNIV4_WSTETH_RETH_SECONDARY_VENUE, WSTETH_TOKEN, ZERO_ADDRESS,
    };
    use serde_json::{Value, json};

    const WAVE49_EXCHANGE_RATE_WAD: u128 = 1_178_845_000_000_000_000;
    const EKUBO_DIRECT_POOL_ID: &str =
        "0x964a1828ae0e55c939c302b3647a65d77f93f950f14723c0ddbc9e7479758116";

    fn encode_ekubo_raw_mid(tick: i32) -> u128 {
        let lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick).unwrap();
        let hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1).unwrap();
        let mid = lo.checked_add(hi).unwrap().checked_shr(1).unwrap();
        let shifted = mid.checked_shr(34).unwrap().to_u128().unwrap();
        (1u128 << 94) | shifted
    }

    fn sample_request(multi_v4: bool) -> RethDualDeep2TxRequest {
        let ek_tick = -145_500;
        let ek_raw = encode_ekubo_raw_mid(ek_tick);
        let ek_fixed = ekubo_to_fixed_x128(ek_raw).unwrap();
        let ek_liq: u128 = 24_000 * WAD;
        let active_lower = ek_tick.div_euclid(1_000) * 1_000;
        let l1 = (ek_liq * 3) / 4;
        let l2 = ek_liq / 2;
        let l3 = ek_liq / 4;
        let l4 = ek_liq / 8;

        let ekubo_direct_pool = ClDepthPoolInput {
            venue: String::from(EKUBO_ETH_RETH_VENUE),
            usable: true,
            orientation: Some(String::from("eth_reth")),
            protocol: Some(String::from("ekubo")),
            tick: Some(ek_tick),
            tick_spacing: Some(1_000),
            liquidity: Some(ek_liq),
            sqrt_price_x96: None,
            fee_pips: None,
            protocol_fee: None,
            fixed_sqrt_ratio_x128: Some(ek_fixed),
            sqrt_ratio_raw: Some(ek_raw),
            fee_u64: Some(EKUBO_ETH_RETH_FEE_U64),
            ekubo_state_word_hex: None,
            pool_id: Some(String::from(EKUBO_DIRECT_POOL_ID)),
        };
        let ekubo_direct_ticks = vec![
            TickLiquidityDelta::new(active_lower - 4_000, l4 as i128),
            TickLiquidityDelta::new(active_lower - 3_000, (l3 - l4) as i128),
            TickLiquidityDelta::new(active_lower - 2_000, (l2 - l3) as i128),
            TickLiquidityDelta::new(active_lower - 1_000, (l1 - l2) as i128),
            TickLiquidityDelta::new(active_lower, (ek_liq - l1) as i128),
        ];

        let ws_ek_tick = -216_750;
        let ws_ek_raw = encode_ekubo_raw_mid(ws_ek_tick);
        let ws_ek_fixed = ekubo_to_fixed_x128(ws_ek_raw).unwrap();
        let ws_ek_liq: u128 = 80_000 * WAD;
        let ws_ek_lower = ws_ek_tick.div_euclid(100) * 100;
        let ws_l1 = (ws_ek_liq * 3) / 2;
        let ws_l2 = ws_ek_liq * 2;

        let ekubo_eth_wsteth_pool = EkuboWstethPoolInput {
            pool_id: String::from(EKUBO_ETH_WSTETH_POOL_ID),
            venue: Some(String::from(EKUBO_ETH_WSTETH_VENUE)),
            protocol: Some(String::from("ekubo")),
            address: Some(String::from(EKUBO_CORE)),
            orientation: String::from("eth_wsteth"),
            token0: Some(String::from(ZERO_ADDRESS)),
            token1: Some(String::from(WSTETH_TOKEN)),
            pool_config: Some(String::from(EKUBO_ETH_WSTETH_POOL_CONFIG)),
            tick_spacing: EKUBO_ETH_WSTETH_TICK_SPACING,
            fee_u64: EKUBO_ETH_WSTETH_FEE_U64,
            sqrt_ratio_raw: ws_ek_raw,
            fixed_sqrt_ratio_x128: Some(ws_ek_fixed),
            tick: ws_ek_tick,
            liquidity: ws_ek_liq,
            protocol_fee: None,
            usable: true,
            status: Some(String::from("ok")),
        };
        let ekubo_eth_wsteth_ticks = vec![
            WstethTickInput {
                tick: ws_ek_lower,
                liquidity_net: (ws_ek_liq as i128) - (ws_l1 as i128),
                initialized: true,
                liquidity_gross: None,
            },
            WstethTickInput {
                tick: ws_ek_lower - 100,
                liquidity_net: (ws_l1 as i128) - (ws_l2 as i128),
                initialized: true,
                liquidity_gross: None,
            },
            WstethTickInput {
                tick: ws_ek_lower - 200,
                liquidity_net: 0,
                initialized: false,
                liquidity_gross: None,
            },
            WstethTickInput {
                tick: ws_ek_lower - 300,
                liquidity_net: 0,
                initialized: false,
                liquidity_gross: None,
            },
            WstethTickInput {
                tick: ws_ek_lower - 400,
                liquidity_net: ws_l2 as i128,
                initialized: true,
                liquidity_gross: None,
            },
        ];

        let v4_liq: u128 = 120_000 * WAD;
        let v4_l1 = (v4_liq * 4) / 5;
        let v4_l2 = (v4_liq * 3) / 5;
        let v4_l3 = (v4_liq * 2) / 5;
        let v4_primary = UniV4WstethPoolInput {
            pool_id: String::from(UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
            venue: Some(String::from(UNIV4_WSTETH_RETH_PRIMARY_VENUE)),
            protocol: Some(String::from("univ4")),
            address: Some(String::from(UNIV4_POOL_MANAGER)),
            orientation: String::from("wsteth_reth"),
            currency0: Some(String::from(WSTETH_TOKEN)),
            currency1: Some(String::from(RETH_TOKEN)),
            token0: None,
            token1: None,
            hooks: Some(String::from(ZERO_ADDRESS)),
            lp_fee_pips: Some(UNIV4_WSTETH_RETH_PRIMARY_LP_FEE),
            fee_pips: Some(UNIV4_WSTETH_RETH_PRIMARY_LP_FEE),
            lp_fee: None,
            protocol_fee: 102_425,
            swap_fee_pips: Some(125),
            tick_spacing: UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
            sqrt_price_x96: U256::from_dec_str("81864668802076715727670314381").unwrap(),
            tick: 654,
            liquidity: v4_liq,
            usable: true,
            status: Some(String::from("ok")),
        };
        let v4_primary_ticks = vec![
            WstethTickInput {
                tick: 654,
                liquidity_net: (v4_liq - v4_l1) as i128,
                initialized: true,
                liquidity_gross: None,
            },
            WstethTickInput {
                tick: 650,
                liquidity_net: (v4_l1 - v4_l2) as i128,
                initialized: true,
                liquidity_gross: None,
            },
            WstethTickInput {
                tick: 640,
                liquidity_net: (v4_l2 - v4_l3) as i128,
                initialized: true,
                liquidity_gross: None,
            },
            WstethTickInput {
                tick: 600,
                liquidity_net: v4_l3 as i128,
                initialized: true,
                liquidity_gross: None,
            },
        ];

        let mut univ4_wsteth_reth_pools = vec![v4_primary];
        let mut univ4_wsteth_reth_ticks_by_pool = BTreeMap::new();
        univ4_wsteth_reth_ticks_by_pool.insert(
            String::from(UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
            v4_primary_ticks,
        );

        if multi_v4 {
            let v4_secondary = UniV4WstethPoolInput {
                pool_id: String::from(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID),
                venue: Some(String::from(UNIV4_WSTETH_RETH_SECONDARY_VENUE)),
                protocol: Some(String::from("univ4")),
                address: Some(String::from(UNIV4_POOL_MANAGER)),
                orientation: String::from("wsteth_reth"),
                currency0: Some(String::from(WSTETH_TOKEN)),
                currency1: Some(String::from(RETH_TOKEN)),
                token0: None,
                token1: None,
                hooks: Some(String::from(ZERO_ADDRESS)),
                lp_fee_pips: Some(UNIV4_WSTETH_RETH_SECONDARY_LP_FEE),
                fee_pips: Some(UNIV4_WSTETH_RETH_SECONDARY_LP_FEE),
                lp_fee: None,
                protocol_fee: 1_638_800,
                swap_fee_pips: Some(2_899),
                tick_spacing: UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
                sqrt_price_x96: U256::from_dec_str("81878401383083203901138180977").unwrap(),
                tick: 658,
                liquidity: 8_000 * WAD,
                usable: true,
                status: Some(String::from("ok")),
            };
            univ4_wsteth_reth_pools.push(v4_secondary);
            univ4_wsteth_reth_ticks_by_pool.insert(
                String::from(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID),
                vec![WstethTickInput {
                    tick: 650,
                    liquidity_net: (8_000 * WAD) as i128,
                    initialized: true,
                    liquidity_gross: None,
                }],
            );
        }

        RethDualDeep2TxRequest {
            ekubo_direct_pool,
            ekubo_direct_ticks,
            ekubo_eth_wsteth_pool,
            ekubo_eth_wsteth_ticks,
            univ4_wsteth_reth_pools,
            univ4_wsteth_reth_ticks_by_pool,
            max_ticks_per_pool: MAX_TICKS_PER_POOL,
            exchange_rate_wad: U256::from_u128(WAVE49_EXCHANGE_RATE_WAD),
            surge_deposits_eth_wei: vec![
                U256::from_u128(24 * WAD),
                U256::from_u128(72 * WAD),
                U256::from_u128(120 * WAD),
            ],
            base_fees_wei: vec![U256::from_u64(50_000_000), U256::from_u64(1_000_000_000)],
            ekubo_0d_gas: DEFAULT_EKUBO_0D_GAS,
            wsteth_two_hop_0d_gas: DEFAULT_WSTETH_TWO_HOP_0D_GAS,
            sequential_2tx_gas: Some(DEFAULT_SEQUENTIAL_2TX_GAS),
            atomic_1tx_counterfactual_gas: DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS,
            bribe_share_bps: DEFAULT_BRIBE_SHARE_BPS,
            split_grid_steps: DEFAULT_SPLIT_GRID_STEPS,
            min_net_profit_wei: U256::from_u64(DEFAULT_MIN_NET_PROFIT_WEI),
            recommend_1tx_savings_threshold_wei: U256::from_u64(
                DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
            ),
        }
    }

    fn sort_json_value(v: &Value) -> Value {
        match v {
            Value::Object(map) => {
                let mut btree = serde_json::Map::new();
                let mut keys: Vec<&String> = map.keys().collect();
                keys.sort();
                for k in keys {
                    btree.insert(k.clone(), sort_json_value(&map[k]));
                }
                Value::Object(btree)
            }
            Value::Array(arr) => Value::Array(arr.iter().map(sort_json_value).collect()),
            other => other.clone(),
        }
    }

    #[test]
    fn canonical_sha256_and_authority_locks_verified() {
        let resp = evaluate_reth_dual_deep_2tx(sample_request(true)).unwrap();
        assert_eq!(resp.schema, RETH_DUAL_DEEP_2TX_SCHEMA);
        assert!(resp.shadow_only);
        assert!(!resp.execution_eligible);
        assert!(!resp.release_permitted);
        assert!(!resp.promotion_evaluated);
        assert!(!resp.counts_toward_direct_5bps_gate);
        assert_eq!(resp.result_sha256.len(), 64);

        // Verify exact sorted-key canonical JSON SHA-256 matches `result_sha256`.
        let mut full_val = serde_json::to_value(&resp).unwrap();
        let obj = full_val.as_object_mut().unwrap();
        let reported_sha = obj.remove("result_sha256").unwrap();
        let sorted = sort_json_value(&full_val);
        let canonical_str = serde_json::to_string(&sorted).unwrap();
        let expected_sha = hex::encode(Sha256::digest(canonical_str.as_bytes()));
        assert_eq!(reported_sha, json!(expected_sha));

        // Verify deterministic repeatability & surge/base_fee sorting invariance.
        let mut req_unsorted = sample_request(true);
        req_unsorted.surge_deposits_eth_wei.reverse();
        req_unsorted.base_fees_wei.reverse();
        let resp2 = evaluate_reth_dual_deep_2tx(req_unsorted).unwrap();
        assert_eq!(resp.result_sha256, resp2.result_sha256);
        assert_eq!(resp, resp2);
    }

    #[test]
    fn crossover_dual_2tx_wins_and_recommend_1tx_threshold() {
        let resp = evaluate_reth_dual_deep_2tx(sample_request(false)).unwrap();
        assert_eq!(resp.summary.surge_count, 3);
        assert_eq!(resp.summary.base_fee_count, 2);
        assert_eq!(resp.summary.total_cells, 6);
        assert!(resp.summary.dual_2tx_wins_count > 0);
        assert_eq!(
            resp.summary.wsteth_curve_source,
            CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT
        );

        // At 10 Gwei, 1-tx gas savings = 165_445 * 10e9 = 1.65445e15 >= 1e15 -> recommend = true.
        let mut high_bf = sample_request(false);
        high_bf.base_fees_wei = vec![U256::from_u64(10_000_000_000)];
        let high_resp = evaluate_reth_dual_deep_2tx(high_bf).unwrap();
        assert!(high_resp.summary.recommend_new_1tx_contract_entrypoint);
        assert_eq!(
            high_resp.summary.max_atomic_1tx_gas_savings_wei,
            ((DEFAULT_SEQUENTIAL_2TX_GAS - DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS) as u128
                * 10_000_000_000u128)
                .to_string()
        );
    }

    #[test]
    fn fail_closed_on_invalid_bounds_floats_and_unknown_fields() {
        let float_err = evaluate_reth_dual_deep_2tx_wire_json(
            r#"{"exchange_rate_wad":1.5,"surge_deposits_eth_wei":["1"],"base_fees_wei":["0"]}"#,
        );
        assert!(float_err.is_err());

        let unknown_err = evaluate_reth_dual_deep_2tx_wire_json(r#"{"rogue":1}"#);
        assert!(unknown_err.is_err());

        let mut dup_surge = sample_request(false);
        dup_surge.surge_deposits_eth_wei =
            vec![U256::from_u128(24 * WAD), U256::from_u128(24 * WAD)];
        assert!(evaluate_reth_dual_deep_2tx(dup_surge).is_err());

        let mut bad_grid = sample_request(false);
        bad_grid.split_grid_steps = 3;
        assert!(evaluate_reth_dual_deep_2tx(bad_grid).is_err());

        let mut too_many_surges = sample_request(false);
        too_many_surges.surge_deposits_eth_wei =
            (1u128..=33).map(|i| U256::from_u128(i * WAD)).collect();
        assert!(evaluate_reth_dual_deep_2tx(too_many_surges).is_err());

        let mut too_many_fees = sample_request(false);
        too_many_fees.base_fees_wei = (0u64..=16).map(U256::from_u64).collect();
        assert!(evaluate_reth_dual_deep_2tx(too_many_fees).is_err());

        let mut wrong_venue = sample_request(false);
        wrong_venue.ekubo_direct_pool.venue = String::from("univ3_100");
        assert!(evaluate_reth_dual_deep_2tx(wrong_venue).is_err());
    }

    #[test]
    fn edge_cases_default_2tx_gas_zero_base_fee_infeasible_wsteth_and_negative_1tx_savings() {
        // 1. sequential_2tx_gas omitted defaults to ekubo_0d_gas + wsteth_two_hop_0d_gas,
        //    and base_fee_wei = 0 works with exact zero gas cost.
        let mut req_default = sample_request(false);
        req_default.sequential_2tx_gas = None;
        req_default.base_fees_wei = vec![U256::ZERO];
        let resp_default = evaluate_reth_dual_deep_2tx(req_default).unwrap();
        assert_eq!(
            resp_default.parameters.sequential_2tx_gas,
            DEFAULT_EKUBO_0D_GAS + DEFAULT_WSTETH_TWO_HOP_0D_GAS
        );
        let reg0 = &resp_default.per_surge_results[0].regimes[0];
        assert_eq!(reg0.base_fee_wei, "0");
        assert_eq!(reg0.strategies.ekubo_direct_only.gas_cost_wei, "0");
        assert_eq!(reg0.strategies.dual_deep_sequential_2tx.gas_cost_wei, "0");
        assert_eq!(reg0.atomic_1tx_vs_2tx_gas_savings_wei, "0");

        // 2. Unusable wstETH Leg 2 pool marks wstETH single & dual-deep infeasible cleanly,
        //    while Ekubo Direct still wins.
        let mut req_no_ws = sample_request(false);
        req_no_ws.univ4_wsteth_reth_pools[0].usable = false;
        let resp_no_ws = evaluate_reth_dual_deep_2tx(req_no_ws).unwrap();
        assert_eq!(
            resp_no_ws
                .capacity_diagnostics
                .wsteth_two_hop_max_fillable_reth_wei,
            "0"
        );
        let reg_no_ws = &resp_no_ws.per_surge_results[0].regimes[0];
        assert!(!reg_no_ws.strategies.wsteth_two_hop_only.feasible);
        assert_eq!(
            reg_no_ws.strategies.wsteth_two_hop_only.infeasible_reason,
            Some("wsteth_two_hop_zero_fillable_depth")
        );
        assert!(!reg_no_ws.strategies.dual_deep_sequential_2tx.feasible);
        assert_eq!(
            reg_no_ws
                .strategies
                .dual_deep_sequential_2tx
                .infeasible_reason,
            Some("one_or_both_venues_zero_fillable_depth")
        );
        assert_eq!(
            reg_no_ws.winner_deployable_today,
            STRATEGY_EKUBO_DIRECT_ONLY
        );
        assert_eq!(resp_no_ws.summary.dual_2tx_wins_count, 0);
        assert!(!resp_no_ws.summary.recommend_new_1tx_contract_entrypoint);

        // 3. Counterfactual 1-tx gas > sequential 2-tx gas produces negative gas savings without overflow.
        let mut req_worse_1tx = sample_request(false);
        req_worse_1tx.atomic_1tx_counterfactual_gas = DEFAULT_SEQUENTIAL_2TX_GAS + 10_000;
        let resp_worse = evaluate_reth_dual_deep_2tx(req_worse_1tx).unwrap();
        let sav = &resp_worse.per_surge_results[2].regimes[1].atomic_1tx_vs_2tx_gas_savings_wei;
        assert!(sav.starts_with('-'), "expected negative savings, got {sav}");
    }
}
