#![forbid(unsafe_code)]
//! Pure checked-integer, zero-float single-FFI Disjoint Dual-Deep 2-tx Whale Split &
//! Joint-Block Arbitrator kernel (`oasis_evaluate_reth_dual_deep_2tx_json`).
//!
//! Maintains 0-wei bit-for-bit parity against Python
//! `src/oasis_agent/fastpath/reth_dual_deep_whale.py` (`explicit_pool_snapshot` mode):
//! - Pre-parses and pre-segments Ekubo Direct (`ETH -> rETH`) ONCE via
//!   `PreparedEkuboDirectMultiTick` (precomputing tick-boundary `fixed_sqrt_ratio_x128`,
//!   segment prefix capacities/costs, and Möller-Granlund reciprocals) for ZERO-allocation
//!   O(1)/O(log T) exact-output stepping matching `crate::cl_multitick::quote_pool_multitick_exact_out`
//!   to 0 wei.
//! - Pre-parses and pre-segments disjoint `wstETH` Two-Hop (`ETH -> wstETH` on Ekubo +
//!   `wstETH -> rETH` on Uniswap v4) ONCE via `crate::wsteth_two_hop::PreparedWstethTwoHopPools`,
//!   quoting directly via `quote_best_exact_out` with ZERO intermediate `WstethTwoHopResponse`
//!   or `String` allocations.
//! - Memoizes per-size quotes in RAM (`HashMap<U256, Option<...>>`) using compact `Copy` values
//!   (`usize` venue index instead of `String`) and fast checked arithmetic across all surges.
//! - Exact pure-integer 2D grid + marginal water-fill + capacity/peak boundaries + 128-iter
//!   coordinate/transfer refinement, exact `_STRATEGY_TIE_RANK` tie-breaking, exact summary
//!   aggregation, locked authority flags, and single-pass canonical sorted-key `result_sha256`.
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
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::hash::{BuildHasher, Hasher};

use serde::{Deserialize, Deserializer, Serialize, de};
use sha2::{Digest, Sha256};
use thiserror::Error;

use crate::cl_depth::{
    BPS_SCALE, ClDepthError, ClDepthPoolInput, EKUBO_ETH_RETH_FEE_U64, EKUBO_ETH_RETH_VENUE,
    EKUBO_MAX_TICK, EKUBO_MIN_TICK, Orientation, Protocol, Q64, WAD, decode_ekubo_pool_state_word,
    default_venue_orientation, default_venue_tick_spacing, ekubo_to_fixed_x128,
};
use crate::cl_multitick::{DEFAULT_MAX_TICK_STEPS, TickLiquidityDelta};
use crate::reth_arbiter::{SignedU512, checked_mul_u512_u64, div_rem_u512_by_u64};
use crate::u256_math::{U256, U512, div_rem_u256};
use crate::wsteth_two_hop::{
    EkuboWstethPoolInput, MAX_TICKS_PER_POOL, MIN_TICKS_PER_POOL, PreparedWstethTwoHopPools,
    UNIV4_WSTETH_RETH_PRIMARY_VENUE, UniV4WstethPoolInput, WstethTickInput, WstethTwoHopError,
    div2by1, div3by2, ekubo_tick_to_fixed_sqrt_ratio_x128_fast, format_u256_into,
    mul_div_down_fast, mul_div_up_fast, mul_u128_limbs_to_u256, mul_u256_to_u512_fast,
    reciprocal_2by1, reciprocal_3by2, u512_ceil_div_u256_fast, u512_div_core,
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
pub const DEFAULT_EKUBO_PER_CROSSED_TICK_GAS: u64 = 0;
pub const DEFAULT_WSTETH_PER_CROSSED_TICK_GAS: u64 = 0;
pub const MAX_PER_CROSSED_TICK_GAS: u64 = 200_000;
pub const DEFAULT_MIN_DUAL_LEG_RETH_WEI: U256 = U256::ZERO;
pub const RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI: U256 = U256::from_u128(100_000_000_000_000_000);
pub const MAX_MIN_DUAL_LEG_RETH_WEI: U256 = U256::from_u128(100 * WAD);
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

// --------------------------------------------------------------------------- fast deterministic U256 cache hasher

#[derive(Clone, Copy, Default)]
struct FastU256Hasher(u64);

impl Hasher for FastU256Hasher {
    #[inline(always)]
    fn finish(&self) -> u64 {
        self.0
    }

    #[inline(always)]
    fn write(&mut self, bytes: &[u8]) {
        let mut h = self.0;
        for &b in bytes {
            h = (h ^ u64::from(b)).wrapping_mul(0x517c_c1b7_2722_0a95);
        }
        self.0 = h;
    }

    #[inline(always)]
    fn write_u64(&mut self, i: u64) {
        self.0 = (self.0.rotate_left(5) ^ i).wrapping_mul(0x517c_c1b7_2722_0a95);
    }
}

#[derive(Clone, Copy, Default)]
struct FastU256HasherBuilder;

impl BuildHasher for FastU256HasherBuilder {
    type Hasher = FastU256Hasher;

    #[inline(always)]
    fn build_hasher(&self) -> Self::Hasher {
        FastU256Hasher(0x9e37_79b9_7f4a_7c15)
    }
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
    if s.len() <= 38 {
        let v = s.parse::<u128>().map_err(|_| "U256 overflow")?;
        return Ok(U256::from_u128(v));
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

const fn default_min_dual_leg_reth_wei() -> U256 {
    DEFAULT_MIN_DUAL_LEG_RETH_WEI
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
    #[serde(default, deserialize_with = "serde_strict_u64::deserialize")]
    pub ekubo_per_crossed_tick_gas: u64,
    #[serde(default, deserialize_with = "serde_strict_u64::deserialize")]
    pub wsteth_per_crossed_tick_gas: u64,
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
        default = "default_min_dual_leg_reth_wei",
        deserialize_with = "serde_strict_u256::deserialize"
    )]
    pub min_dual_leg_reth_wei: U256,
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
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ekubo_per_crossed_tick_gas: Option<u64>,
    pub exchange_rate_wad: String,
    pub max_ticks_per_pool: usize,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub min_dual_leg_reth_wei: Option<String>,
    pub min_net_profit_wei: String,
    pub recommend_1tx_savings_threshold_wei: String,
    pub sequential_2tx_gas: u64,
    pub split_grid_steps: usize,
    pub surge_deposits_eth_wei: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub wsteth_per_crossed_tick_gas: Option<u64>,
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
    #[serde(skip_serializing_if = "Option::is_none")]
    pub wsteth_ticks_crossed: Option<usize>,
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

/// First 7 canonical body fields (strictly before `result_sha256` in A-Z order).
#[derive(Serialize)]
struct RethDualDeep2TxCanonicalPrefix<'a> {
    capacity_diagnostics: &'a CapacityDiagnostics,
    counts_toward_direct_5bps_gate: bool,
    execution_eligible: bool,
    parameters: &'a DualDeep2TxParameters,
    per_surge_results: &'a [SurgeResult],
    promotion_evaluated: bool,
    release_permitted: bool,
}

/// Final 3 canonical body fields (strictly after `result_sha256` in A-Z order).
#[derive(Serialize)]
struct RethDualDeep2TxCanonicalSuffix<'a> {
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

const DEC_DIGITS_LUT: &[u8; 200] = b"\
    0001020304050607080910111213141516171819\
    2021222324252627282930313233343536373839\
    4041424344454647484950515253545556575859\
    6061626364656667686970717273747576777879\
    8081828384858687888990919293949596979899";
const E19_U128: u128 = 10_000_000_000_000_000_000;

#[inline(always)]
fn write_u64_unpadded(mut n: u64, buf: &mut [u8], mut idx: usize) -> usize {
    while n >= 100 {
        let d = ((n % 100) as usize) * 2;
        n /= 100;
        idx -= 2;
        buf[idx] = DEC_DIGITS_LUT[d];
        buf[idx + 1] = DEC_DIGITS_LUT[d + 1];
    }
    if n >= 10 {
        let d = (n as usize) * 2;
        idx -= 2;
        buf[idx] = DEC_DIGITS_LUT[d];
        buf[idx + 1] = DEC_DIGITS_LUT[d + 1];
    } else {
        idx -= 1;
        buf[idx] = b'0' + (n as u8);
    }
    idx
}

#[inline(always)]
fn write_u64_padded19(mut n: u64, buf: &mut [u8], mut idx: usize) -> usize {
    for _ in 0..9 {
        let d = ((n % 100) as usize) * 2;
        n /= 100;
        idx -= 2;
        buf[idx] = DEC_DIGITS_LUT[d];
        buf[idx + 1] = DEC_DIGITS_LUT[d + 1];
    }
    idx -= 1;
    buf[idx] = b'0' + (n as u8);
    idx
}

#[inline]
fn u256_to_dec_string_fast(val: U256) -> String {
    let mut buf = [0u8; 80];
    let idx = format_u256_into(val, &mut buf);
    std::str::from_utf8(&buf[idx..]).unwrap_or("0").to_owned()
}

#[inline]
fn format_u512_into(val: U512, buf: &mut [u8; 160]) -> usize {
    if (val.0[4] | val.0[5] | val.0[6] | val.0[7]) == 0 {
        return format_u256_into(U256([val.0[0], val.0[1], val.0[2], val.0[3]]), buf);
    }
    let mut limbs = val.0;
    let mut idx = buf.len();
    loop {
        let mut rem = 0u128;
        for limb in limbs.iter_mut().rev() {
            let cur = (rem << 64) | u128::from(*limb);
            *limb = (cur / E19_U128) as u64;
            rem = cur % E19_U128;
        }
        let all_zero =
            (limbs[0] | limbs[1] | limbs[2] | limbs[3] | limbs[4] | limbs[5] | limbs[6] | limbs[7])
                == 0;
        if all_zero {
            return write_u64_unpadded(rem as u64, buf, idx);
        }
        idx = write_u64_padded19(rem as u64, buf, idx);
    }
}

#[inline]
fn u512_to_dec_string(val: U512) -> String {
    if val.is_zero() {
        return String::from("0");
    }
    let mut buf = [0u8; 160];
    let idx = format_u512_into(val, &mut buf);
    std::str::from_utf8(&buf[idx..]).unwrap_or("0").to_owned()
}

#[inline]
fn signed_u512_to_dec_string(val: SignedU512) -> String {
    if val.is_zero() {
        return String::from("0");
    }
    let mut buf = [0u8; 161];
    let mut inner = [0u8; 160];
    let idx = format_u512_into(val.mag, &mut inner);
    let len = 160 - idx;
    if val.neg {
        buf[0] = b'-';
        buf[1..=len].copy_from_slice(&inner[idx..]);
        std::str::from_utf8(&buf[..=len]).unwrap_or("0").to_owned()
    } else {
        std::str::from_utf8(&inner[idx..]).unwrap_or("0").to_owned()
    }
}

fn fmt_wei_eth_6(val: U512) -> Result<String, RethDualDeep2TxError> {
    let (whole, rem) =
        div_rem_u512_by_u64(val, WAD_U64).ok_or(RethDualDeep2TxError::Overflow("fmt_wei_eth_6"))?;
    let frac = rem / WEI_TO_6DEC_DIVISOR;
    Ok(format!("{}.{frac:06}", u512_to_dec_string(whole)))
}

#[inline(always)]
fn div_u256_by_u64(val: U256, d: u64) -> Result<U256, RethDualDeep2TxError> {
    if d == 0 {
        return Err(RethDualDeep2TxError::Overflow("div_u256_by_u64"));
    }
    if (val.0[2] | val.0[3]) == 0 {
        let v128 = u128::from(val.0[0]) | (u128::from(val.0[1]) << 64);
        return Ok(U256::from_u128(v128 / u128::from(d)));
    }
    let (q, _) = div_rem_u512_by_u64(val.to_u512(), d)
        .ok_or(RethDualDeep2TxError::Overflow("div_u256_by_u64"))?;
    q.to_u256()
        .ok_or(RethDualDeep2TxError::Overflow("div_u256_by_u64_narrow"))
}

#[inline(always)]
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

#[inline(always)]
fn eth_redeemed_for_reth(
    reth_wei: U256,
    exchange_rate_wad: U256,
) -> Result<U256, RethDualDeep2TxError> {
    if (reth_wei.0[2] | reth_wei.0[3] | exchange_rate_wad.0[2] | exchange_rate_wad.0[3]) == 0 {
        let r128 = u128::from(reth_wei.0[0]) | (u128::from(reth_wei.0[1]) << 64);
        let e128 = u128::from(exchange_rate_wad.0[0]) | (u128::from(exchange_rate_wad.0[1]) << 64);
        if let Some(prod) = r128.checked_mul(e128) {
            return Ok(U256::from_u128(prod / WAD));
        }
    }
    let prod = mul_u256_to_u512_fast(reth_wei, exchange_rate_wad);
    let (q, _) = div_rem_u512_by_u64(prod, WAD_U64)
        .ok_or(RethDualDeep2TxError::Overflow("eth_redeemed_wei"))?;
    q.to_u256()
        .ok_or(RethDualDeep2TxError::Overflow("eth_redeemed_wei"))
}

// --------------------------------------------------------------------------- pre-parsed zero-alloc Ekubo Direct multi-tick stepper

/// Register-only exact `ceil((r0 << 256 | r1 << 320) / [d0, d1, d2, d3])` when `d3 != 0`.
#[inline(always)]
fn ceil_div_shl256_by_4limb(r0: u64, r1: u64, d0: u64, d1: u64, d2: u64, d3: u64) -> Option<U256> {
    let shift = d3.leading_zeros();
    let (v0, v1, v2, v3, u4, u5, u6) = if shift == 0 {
        (d0, d1, d2, d3, r0, r1, 0u64)
    } else {
        let rshift = 64 - shift;
        (
            d0 << shift,
            (d1 << shift) | (d0 >> rshift),
            (d2 << shift) | (d1 >> rshift),
            (d3 << shift) | (d2 >> rshift),
            r0 << shift,
            (r1 << shift) | (r0 >> rshift),
            r1 >> rshift,
        )
    };
    if u6 == 0 && u5 == 0 && u4 < v3 {
        let v_recip = reciprocal_2by1(v3);
        let (mut qhat, rhat_u64) = div2by1(u4, 0, v3, v_recip);
        let mut rhat = u128::from(rhat_u64);
        while rhat < (1u128 << 64) && u128::from(qhat) * u128::from(v2) > (rhat << 64) {
            qhat -= 1;
            rhat += u128::from(v3);
        }
        let q128 = u128::from(qhat);
        let m0 = q128 * u128::from(v0);
        let m1 = q128 * u128::from(v1) + (m0 >> 64);
        let m2 = q128 * u128::from(v2) + (m1 >> 64);
        let m3 = q128 * u128::from(v3) + (m2 >> 64);
        let p0 = m0 as u64;
        let p1 = m1 as u64;
        let p2 = m2 as u64;
        let p3 = m3 as u64;
        let p4 = (m3 >> 64) as u64;
        if p4 > u4 || (p4 == u4 && (p3 | p2 | p1 | p0) != 0) {
            let exact = p0 == v0 && p1 == v1 && p2 == v2 && p3 == v3 && p4 == u4;
            return Some(U256::from_u64(if exact { qhat - 1 } else { qhat }));
        }
        let exact = p4 == u4 && (p3 | p2 | p1 | p0) == 0;
        return if exact {
            Some(U256::from_u64(qhat))
        } else {
            U256::from_u64(qhat).checked_add(U256::ONE)
        };
    }
    u512_ceil_div_u256_fast(
        U512([0, 0, 0, 0, r0, r1, 0, 0]),
        U512([d0, d1, d2, d3, 0, 0, 0, 0]),
    )
}

#[inline(always)]
fn u512_ceil_shr128(val: U512) -> Option<U256> {
    let q = val.checked_shr(128)?.to_u256()?;
    if (val.0[0] | val.0[1]) != 0 {
        q.checked_add(U256::ONE)
    } else {
        Some(q)
    }
}

/// Precomputed reciprocal divisor for a constant Ekubo segment liquidity (`> 0`).
#[derive(Clone, Copy, Debug)]
enum PrecompEkuboLiqDiv {
    U64 {
        shift: u32,
        d_norm: u64,
        v_recip: u64,
    },
    U128 {
        shift: u32,
        d1: u64,
        d0: u64,
        v_recip: u64,
    },
}

impl PrecompEkuboLiqDiv {
    #[inline]
    const fn new(cur_liq: u128) -> Self {
        let hi = (cur_liq >> 64) as u64;
        let lo = cur_liq as u64;
        if hi == 0 {
            let shift = lo.leading_zeros();
            let d_norm = lo << shift;
            Self::U64 {
                shift,
                d_norm,
                v_recip: reciprocal_2by1(d_norm),
            }
        } else {
            let shift = hi.leading_zeros();
            let (d1, d0) = if shift == 0 {
                (hi, lo)
            } else {
                ((hi << shift) | (lo >> (64 - shift)), lo << shift)
            };
            Self::U128 {
                shift,
                d1,
                d0,
                v_recip: reciprocal_3by2(d1, d0),
            }
        }
    }

    /// Exact `ceil((rem << 128) / cur_liq)` as `Option<U256>` (register-only fast path).
    #[inline(always)]
    fn ceil_div_shl128(self, rem: U256) -> Option<U256> {
        if rem.is_zero() {
            return Some(U256::ZERO);
        }
        if (rem.0[2] | rem.0[3]) == 0 {
            let r0 = rem.0[0];
            let r1 = rem.0[1];
            match self {
                Self::U64 {
                    shift,
                    d_norm,
                    v_recip,
                } => {
                    let (u4, u3, u2) = if shift == 0 {
                        (0u64, r1, r0)
                    } else {
                        let rs = 64 - shift;
                        (r1 >> rs, (r1 << shift) | (r0 >> rs), r0 << shift)
                    };
                    if u4 < d_norm {
                        let (q3, r) = if u4 == 0 && u3 < d_norm {
                            (0, u3)
                        } else {
                            div2by1(u4, u3, d_norm, v_recip)
                        };
                        let (q2, r) = if r == 0 && u2 < d_norm {
                            (0, u2)
                        } else {
                            div2by1(r, u2, d_norm, v_recip)
                        };
                        let (q1, r) = if r == 0 {
                            (0, 0)
                        } else {
                            div2by1(r, 0, d_norm, v_recip)
                        };
                        let (q0, r) = if r == 0 {
                            (0, 0)
                        } else {
                            div2by1(r, 0, d_norm, v_recip)
                        };
                        let q = U256([q0, q1, q2, q3]);
                        return if r == 0 {
                            Some(q)
                        } else {
                            q.checked_add(U256::ONE)
                        };
                    }
                }
                Self::U128 {
                    shift,
                    d1,
                    d0,
                    v_recip,
                } => {
                    let (u4, u3, u2) = if shift == 0 {
                        (0u64, r1, r0)
                    } else {
                        let rs = 64 - shift;
                        (r1 >> rs, (r1 << shift) | (r0 >> rs), r0 << shift)
                    };
                    if u4 < d1 {
                        let (q2, rem1, rem0) = if u4 == 0 && (u3 < d1 || (u3 == d1 && u2 < d0)) {
                            (0, u3, u2)
                        } else {
                            div3by2(u4, u3, u2, d1, d0, v_recip)
                        };
                        let (q1, rem1, rem0) =
                            if rem1 == 0 && (rem0 < d1 || (rem0 == d1 && d0 != 0)) {
                                (0, rem0, 0)
                            } else {
                                div3by2(rem1, rem0, 0, d1, d0, v_recip)
                            };
                        let (q0, rem1, rem0) =
                            if rem1 == 0 && (rem0 < d1 || (rem0 == d1 && d0 != 0)) {
                                (0, rem0, 0)
                            } else {
                                div3by2(rem1, rem0, 0, d1, d0, v_recip)
                            };
                        let q = U256([q0, q1, q2, 0]);
                        return if (rem1 | rem0) == 0 {
                            Some(q)
                        } else {
                            q.checked_add(U256::ONE)
                        };
                    }
                }
            }
        }
        let num = rem.to_u512().checked_shl(128)?;
        let den = match self {
            Self::U64 { shift, d_norm, .. } => U512::from_u64(d_norm >> shift),
            Self::U128 { shift, d1, d0, .. } => {
                U512::from_u128(((u128::from(d1) << 64) | u128::from(d0)) >> shift)
            }
        };
        u512_ceil_div_u256_fast(num, den)
    }
}

/// Precomputed exact Ekubo fee ceiling divider `ceil((no_fee << 64) / (2^64 - fee_u64))`.
#[derive(Clone, Copy, Debug)]
enum PrecompEkuboFeeDiv {
    ZeroFee,
    Shift64ByU64 {
        shift: u32,
        d_norm: u64,
        v_recip: u64,
    },
}

impl PrecompEkuboFeeDiv {
    #[inline]
    const fn new(fee_u64: u64) -> Self {
        if fee_u64 == 0 {
            return Self::ZeroFee;
        }
        let fee_comp = (Q64 - (fee_u64 as u128)) as u64;
        let shift = fee_comp.leading_zeros();
        let d_norm = fee_comp << shift;
        Self::Shift64ByU64 {
            shift,
            d_norm,
            v_recip: reciprocal_2by1(d_norm),
        }
    }

    #[inline(always)]
    fn ceil_div(self, no_fee: U256) -> Option<U256> {
        if no_fee.is_zero() {
            return Some(U256::ZERO);
        }
        match self {
            Self::ZeroFee => Some(no_fee),
            Self::Shift64ByU64 {
                shift,
                d_norm,
                v_recip,
            } => {
                if (no_fee.0[2] | no_fee.0[3]) == 0 {
                    let a0 = no_fee.0[0];
                    let a1 = no_fee.0[1];
                    if shift == 0 {
                        if a1 == 0 {
                            if a0 < d_norm {
                                let (q0, r) = div2by1(a0, 0, d_norm, v_recip);
                                let res = U256::from_u64(q0);
                                return if r == 0 {
                                    Some(res)
                                } else {
                                    res.checked_add(U256::ONE)
                                };
                            }
                            let (q1, r1) = div2by1(0, a0, d_norm, v_recip);
                            let (q0, r0) = div2by1(r1, 0, d_norm, v_recip);
                            let res = U256([q0, q1, 0, 0]);
                            return if r0 == 0 {
                                Some(res)
                            } else {
                                res.checked_add(U256::ONE)
                            };
                        }
                        let (q2, r2) = div2by1(0, a1, d_norm, v_recip);
                        let (q1, r1) = div2by1(r2, a0, d_norm, v_recip);
                        let (q0, r0) = div2by1(r1, 0, d_norm, v_recip);
                        let res = U256([q0, q1, q2, 0]);
                        return if r0 == 0 {
                            Some(res)
                        } else {
                            res.checked_add(U256::ONE)
                        };
                    }
                    let rshift = 64 - shift;
                    let u3 = a1 >> rshift;
                    let u2 = (a1 << shift) | (a0 >> rshift);
                    let u1 = a0 << shift;
                    let (q2, r2) = div2by1(u3, u2, d_norm, v_recip);
                    let (q1, r1) = div2by1(r2, u1, d_norm, v_recip);
                    let (q0, r0) = div2by1(r1, 0, d_norm, v_recip);
                    let res = U256([q0, q1, q2, 0]);
                    return if r0 == 0 {
                        Some(res)
                    } else {
                        res.checked_add(U256::ONE)
                    };
                }
                let fee_comp = u128::from(d_norm >> shift);
                mul_div_up_fast(no_fee, U256::from_u128(Q64), U256::from_u128(fee_comp))
            }
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct EkuboFilledQuote {
    eth_in_wei: U256,
    ticks_crossed: usize,
}

#[derive(Clone, Copy, Debug)]
struct EkuboSegmentPrefix {
    sqrt_start: U256,
    liquidity: u128,
    liq_div: PrecompEkuboLiqDiv,
    liq_q: U256,
    liq_q_times_sqrt: U512,
    cum_reth_before: U256,
    cum_reth_after: U256,
    cum_eth_in_before: U256,
    ticks_crossed: usize,
    exact_cap_eth_in: Option<U256>,
}

/// Pre-validated and pre-segmented Ekubo Direct (`ETH/rETH`) multi-tick prefix table.
///
/// Constructed ONCE per request (matching `cl_multitick::parse_usable_pool` and
/// `cl_multitick::TickPrefixTable` bit-for-bit to 0 wei), enabling ZERO-allocation O(1)/O(log T)
/// exact-output queries without re-parsing pools/ticks or constructing `ClSplitLadderRequest`.
struct PreparedEkuboDirectMultiTick {
    is_down: bool,
    fee_div: PrecompEkuboFeeDiv,
    segments: Vec<EkuboSegmentPrefix>,
    total_max_reth_out: U256,
    terminal_error: Option<ClDepthError>,
}

fn parse_hash32_hex(text: &str, field_name: &str) -> Result<(String, [u8; 32]), ClDepthError> {
    let Some(hex_body) = text.strip_prefix("0x") else {
        return Err(ClDepthError::InvalidInput(format!(
            "{field_name} must be a 32-byte 0x-prefixed hex string"
        )));
    };
    if hex_body.len() != 64 || !hex_body.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(ClDepthError::InvalidInput(format!(
            "{field_name} must be a 32-byte 0x-prefixed hex string"
        )));
    }
    let mut bytes = [0u8; 32];
    hex::decode_to_slice(hex_body, &mut bytes).map_err(|_| {
        ClDepthError::InvalidInput(format!(
            "{field_name} must be a 32-byte 0x-prefixed hex string"
        ))
    })?;
    Ok((format!("0x{}", hex_body.to_ascii_lowercase()), bytes))
}

fn parse_orientation_strict(s: &str) -> Result<Orientation, ClDepthError> {
    match s {
        "eth_reth" => Ok(Orientation::EthReth),
        "reth_weth" => Ok(Orientation::RethWeth),
        _ => Err(ClDepthError::InvalidInput(format!(
            "orientation must be 'eth_reth' or 'reth_weth', got '{s}'"
        ))),
    }
}

fn parse_protocol_strict(s: &str) -> Result<Protocol, ClDepthError> {
    match s {
        "ekubo" => Ok(Protocol::Ekubo),
        "univ4" => Ok(Protocol::Univ4),
        "univ3" => Ok(Protocol::Univ3),
        _ => Err(ClDepthError::InvalidInput(format!(
            "protocol must be 'ekubo', 'univ4', or 'univ3', got '{s}'"
        ))),
    }
}

fn ekubo_tick_sqrt_cl(tick: i32) -> Result<U256, ClDepthError> {
    ekubo_tick_to_fixed_sqrt_ratio_x128_fast(tick)
        .map_err(|e| ClDepthError::InvalidInput(e.to_string()))
}

fn compute_ekubo_segment_cap(
    is_down: bool,
    cur_liq: u128,
    sqrt_curr: U256,
    sqrt_target: U256,
) -> Result<U256, ClDepthError> {
    if is_down {
        if cur_liq == 0 || sqrt_curr <= sqrt_target {
            Ok(U256::ZERO)
        } else {
            let delta_p = sqrt_curr
                .checked_sub(sqrt_target)
                .ok_or(ClDepthError::Overflow("multitick_eth_reth_cap_delta"))?;
            mul_u256_to_u512_fast(U256::from_u128(cur_liq), delta_p)
                .checked_shr(128)
                .and_then(|v| v.to_u256())
                .ok_or(ClDepthError::Overflow("multitick_eth_reth_cap"))
        }
    } else if cur_liq == 0 || sqrt_target <= sqrt_curr {
        Ok(U256::ZERO)
    } else {
        let delta_p = sqrt_target
            .checked_sub(sqrt_curr)
            .ok_or(ClDepthError::Overflow("multitick_reth_weth_cap_delta"))?;
        let liq_q = U256([0, 0, cur_liq as u64, (cur_liq >> 64) as u64]);
        let cap_num = mul_u256_to_u512_fast(liq_q, delta_p);
        let cap_den = mul_u256_to_u512_fast(sqrt_curr, sqrt_target);
        let (q, _, _) = u512_div_core(cap_num, cap_den, false)
            .ok_or(ClDepthError::DivisionByZero("multitick_reth_weth_cap"))?;
        q.to_u256()
            .ok_or(ClDepthError::Overflow("multitick_reth_weth_cap_u256"))
    }
}

#[inline(always)]
fn eval_ekubo_partial_segment(
    is_down: bool,
    seg: &EkuboSegmentPrefix,
    residual: U256,
) -> Result<Option<U256>, ClDepthError> {
    let sqrt_curr = seg.sqrt_start;
    if is_down {
        let Some(delta_sqrt) = seg.liq_div.ceil_div_shl128(residual) else {
            return Ok(None);
        };
        if delta_sqrt >= sqrt_curr {
            return Ok(None);
        }
        let next_p = sqrt_curr
            .checked_sub(delta_sqrt)
            .ok_or(ClDepthError::Overflow("multitick_eth_reth_sqrt_next"))?;
        let no_fee = if (sqrt_curr.0[2]
            | sqrt_curr.0[3]
            | next_p.0[2]
            | next_p.0[3]
            | residual.0[2]
            | residual.0[3])
            == 0
        {
            let den =
                mul_u128_limbs_to_u256(sqrt_curr.0[0], sqrt_curr.0[1], next_p.0[0], next_p.0[1]);
            if den.0[3] != 0 {
                ceil_div_shl256_by_4limb(
                    residual.0[0],
                    residual.0[1],
                    den.0[0],
                    den.0[1],
                    den.0[2],
                    den.0[3],
                )
            } else {
                u512_ceil_div_u256_fast(
                    U512([0, 0, 0, 0, residual.0[0], residual.0[1], 0, 0]),
                    den.to_u512(),
                )
            }
        } else {
            let no_fee_num = residual
                .to_u512()
                .checked_shl(256)
                .ok_or(ClDepthError::Overflow("multitick_eth_reth_no_fee_num"))?;
            let no_fee_den = mul_u256_to_u512_fast(sqrt_curr, next_p);
            u512_ceil_div_u256_fast(no_fee_num, no_fee_den)
        }
        .ok_or(ClDepthError::Overflow("multitick_eth_reth_no_fee_u256"))?;
        Ok(Some(no_fee))
    } else {
        let rem_sqrt = mul_u256_to_u512_fast(residual, sqrt_curr);
        let liq_q_u512 = seg.liq_q.to_u512();
        if rem_sqrt >= liq_q_u512 {
            return Ok(None);
        }
        let denom = liq_q_u512
            .checked_sub(rem_sqrt)
            .ok_or(ClDepthError::Overflow("multitick_reth_weth_denom"))?;
        let mut next_p = u512_ceil_div_u256_fast(seg.liq_q_times_sqrt, denom)
            .ok_or(ClDepthError::Overflow("multitick_reth_weth_sqrt_next_u256"))?;
        if next_p <= sqrt_curr {
            next_p = sqrt_curr
                .checked_add(U256::ONE)
                .ok_or(ClDepthError::Overflow("multitick_reth_weth_sqrt_next_inc"))?;
        }
        let delta_p = next_p
            .checked_sub(sqrt_curr)
            .ok_or(ClDepthError::Overflow("multitick_reth_weth_delta_p"))?;
        let no_fee_num = mul_u256_to_u512_fast(U256::from_u128(seg.liquidity), delta_p);
        let no_fee = u512_ceil_shr128(no_fee_num)
            .ok_or(ClDepthError::Overflow("multitick_reth_weth_no_fee"))?;
        Ok(Some(no_fee))
    }
}

fn apply_ekubo_liquidity_net(
    cur_liq: u128,
    liquidity_net: i128,
    is_down: bool,
    target_tick: i32,
    orientation: Orientation,
) -> Result<u128, ClDepthError> {
    let next = if is_down {
        if liquidity_net >= 0 {
            cur_liq.checked_sub(liquidity_net as u128)
        } else {
            cur_liq.checked_add(liquidity_net.unsigned_abs())
        }
    } else if liquidity_net >= 0 {
        cur_liq.checked_add(liquidity_net as u128)
    } else {
        cur_liq.checked_sub(liquidity_net.unsigned_abs())
    };
    next.ok_or_else(|| {
        ClDepthError::InvalidInput(format!(
            "invalid liquidity after crossing tick {target_tick} (orientation={orientation:?}, liquidity_net={liquidity_net})"
        ))
    })
}

impl PreparedEkuboDirectMultiTick {
    fn new(
        pool: &ClDepthPoolInput,
        tick_deltas: &[TickLiquidityDelta],
        max_tick_steps: usize,
    ) -> Result<Option<Self>, ClDepthError> {
        let validated_pool_id = match pool.pool_id.as_deref() {
            Some(pid) => Some(parse_hash32_hex(pid, "pool.pool_id")?.0),
            None => None,
        };
        let decoded_ekubo_word = match pool.ekubo_state_word_hex.as_deref() {
            Some(word_hex) => {
                let (_, word_bytes) = parse_hash32_hex(word_hex, "pool.ekubo_state_word_hex")?;
                let pid = validated_pool_id.as_deref().unwrap_or(
                    "0x0000000000000000000000000000000000000000000000000000000000000000",
                );
                let fee = pool.fee_u64.unwrap_or(EKUBO_ETH_RETH_FEE_U64);
                Some(decode_ekubo_pool_state_word(&word_bytes, pid, fee)?)
            }
            None => None,
        };

        if !pool.usable {
            return Ok(None);
        }
        if pool.venue.is_empty() {
            return Err(ClDepthError::InvalidInput(String::from(
                "pool.venue must be a non-empty string",
            )));
        }

        let liq = match (pool.liquidity, decoded_ekubo_word.as_ref()) {
            (Some(explicit), Some(decoded)) => {
                if explicit != decoded.liquidity {
                    return Err(ClDepthError::InvalidInput(String::from(
                        "pool.liquidity disagrees with ekubo_state_word_hex",
                    )));
                }
                explicit
            }
            (Some(explicit), None) => explicit,
            (None, Some(decoded)) => decoded.liquidity,
            (None, None) => {
                return Err(ClDepthError::InvalidInput(format!(
                    "{}.liquidity is required for usable pool",
                    pool.venue
                )));
            }
        };

        let tick_spacing = match pool
            .tick_spacing
            .or_else(|| default_venue_tick_spacing(&pool.venue))
        {
            Some(ts) if ts >= 1 => ts,
            Some(_) => {
                return Err(ClDepthError::InvalidInput(format!(
                    "{}.tick_spacing must be >= 1",
                    pool.venue
                )));
            }
            None => {
                return Err(ClDepthError::InvalidInput(format!(
                    "unknown tick_spacing for venue '{}'",
                    pool.venue
                )));
            }
        };

        let orientation = match pool.orientation.as_deref() {
            Some(raw) => parse_orientation_strict(raw)?,
            None => default_venue_orientation(&pool.venue).ok_or_else(|| {
                ClDepthError::InvalidInput(format!(
                    "invalid orientation for venue '{}'",
                    pool.venue
                ))
            })?,
        };

        let explicit_protocol = match pool.protocol.as_deref() {
            Some(raw) => Some(parse_protocol_strict(raw)?),
            None => None,
        };
        if matches!(explicit_protocol, Some(Protocol::Univ3 | Protocol::Univ4)) {
            return Err(ClDepthError::InvalidInput(format!(
                "{} protocol mismatch for Ekubo pool",
                pool.venue
            )));
        }
        if pool.sqrt_price_x96.is_some() || pool.fee_pips.is_some() {
            return Err(ClDepthError::InvalidInput(format!(
                "{} cannot mix Ekubo and Uniswap price/fee fields",
                pool.venue
            )));
        }

        let tick = match (pool.tick, decoded_ekubo_word.as_ref()) {
            (Some(explicit), Some(decoded)) => {
                if explicit != decoded.tick {
                    return Err(ClDepthError::InvalidInput(String::from(
                        "pool.tick disagrees with ekubo_state_word_hex",
                    )));
                }
                explicit
            }
            (Some(explicit), None) => explicit,
            (None, Some(decoded)) => decoded.tick,
            (None, None) => {
                return Err(ClDepthError::InvalidInput(format!(
                    "{}.tick is required for usable pool",
                    pool.venue
                )));
            }
        };

        let mut resolved_fixed = decoded_ekubo_word.as_ref().map(|d| d.fixed_sqrt_ratio_x128);
        if let Some(raw_sqrt) = pool.sqrt_ratio_raw {
            let from_raw = ekubo_to_fixed_x128(raw_sqrt)?;
            if let Some(word_fixed) = resolved_fixed
                && word_fixed != from_raw
            {
                return Err(ClDepthError::InvalidInput(String::from(
                    "pool.sqrt_ratio_raw disagrees with ekubo_state_word_hex",
                )));
            }
            resolved_fixed = Some(from_raw);
        }
        let sqrt_price = match (pool.fixed_sqrt_ratio_x128, resolved_fixed) {
            (Some(explicit), Some(derived)) => {
                if explicit != derived {
                    return Err(ClDepthError::InvalidInput(String::from(
                        "pool.fixed_sqrt_ratio_x128 disagrees with sqrt_ratio_raw / state word",
                    )));
                }
                explicit
            }
            (Some(explicit), None) => explicit,
            (None, Some(derived)) => derived,
            (None, None) => {
                return Err(ClDepthError::InvalidInput(format!(
                    "{}.fixed_sqrt_ratio_x128 is required",
                    pool.venue
                )));
            }
        };

        let fee_u64 = pool.fee_u64.ok_or_else(|| {
            ClDepthError::InvalidInput(format!("{}.fee_u64 is required", pool.venue))
        })?;

        if !(EKUBO_MIN_TICK..=EKUBO_MAX_TICK).contains(&tick) {
            return Err(ClDepthError::InvalidInput(format!(
                "{}.tick must be in {EKUBO_MIN_TICK}..={EKUBO_MAX_TICK}, got {tick}",
                pool.venue
            )));
        }
        if sqrt_price.is_zero() || !sqrt_price.fits_bits(192) {
            return Err(ClDepthError::InvalidInput(format!(
                "{} sqrt_price must be in 1..=(2^192 - 1)",
                pool.venue
            )));
        }

        // Validate tick deltas strictly ascending, aligned, and within Ekubo bounds.
        let spacing_i128 = i128::from(tick_spacing);
        let mut prev_tick: Option<i32> = None;
        for (idx, entry) in tick_deltas.iter().enumerate() {
            if !(EKUBO_MIN_TICK..=EKUBO_MAX_TICK).contains(&entry.tick) {
                return Err(ClDepthError::InvalidInput(format!(
                    "tick_deltas[{idx}].tick {} outside protocol bounds [{EKUBO_MIN_TICK}, {EKUBO_MAX_TICK}]",
                    entry.tick
                )));
            }
            if i128::from(entry.tick).rem_euclid(spacing_i128) != 0 {
                return Err(ClDepthError::InvalidInput(format!(
                    "tick_deltas[{idx}].tick {} violates tick_spacing {tick_spacing}",
                    entry.tick
                )));
            }
            if let Some(prev) = prev_tick {
                if entry.tick == prev {
                    return Err(ClDepthError::InvalidInput(format!(
                        "duplicate tick {} in tick_deltas",
                        entry.tick
                    )));
                }
                if entry.tick < prev {
                    return Err(ClDepthError::InvalidInput(format!(
                        "tick_deltas must be strictly ascending by tick ({prev} -> {})",
                        entry.tick
                    )));
                }
            }
            prev_tick = Some(entry.tick);
        }

        let is_down = orientation == Orientation::EthReth;
        let tick_i128 = i128::from(tick);
        let active_bound = if is_down {
            (tick_i128.div_euclid(spacing_i128) * spacing_i128).max(i128::from(EKUBO_MIN_TICK))
                as i32
        } else {
            ((tick_i128.div_euclid(spacing_i128) + 1) * spacing_i128)
                .min(i128::from(EKUBO_MAX_TICK)) as i32
        };
        let active_bound_sqrt = ekubo_tick_sqrt_cl(active_bound)?;

        // Precompute directional tick-boundary sqrt ratios ONCE.
        let mut directional: Vec<(TickLiquidityDelta, U256)> =
            Vec::with_capacity(tick_deltas.len());
        if is_down {
            for &delta in tick_deltas.iter().rev() {
                if delta.tick <= active_bound {
                    directional.push((delta, ekubo_tick_sqrt_cl(delta.tick)?));
                }
            }
        } else {
            for &delta in tick_deltas {
                if delta.tick >= active_bound {
                    directional.push((delta, ekubo_tick_sqrt_cl(delta.tick)?));
                }
            }
        }

        let tail_target = if let Some(&(last, _)) = directional.last() {
            let last_tick = last.tick;
            let next_tick = if is_down {
                (i128::from(last_tick) - spacing_i128).max(i128::from(EKUBO_MIN_TICK)) as i32
            } else {
                (i128::from(last_tick) + spacing_i128).min(i128::from(EKUBO_MAX_TICK)) as i32
            };
            if next_tick == last_tick {
                None
            } else {
                Some((next_tick, ekubo_tick_sqrt_cl(next_tick)?))
            }
        } else {
            None
        };

        if liq == 0 && directional.is_empty() {
            return Ok(None);
        }

        let fee_div = PrecompEkuboFeeDiv::new(fee_u64);
        let mut cur_liq = liq;
        let mut sqrt_curr = sqrt_price;
        let mut cum_reth = U256::ZERO;
        let mut total_eth_in = U256::ZERO;
        let mut ticks_crossed: usize = 0;
        let mut delta_idx: usize = 0;
        let num_deltas = directional.len();
        let mut segments = Vec::with_capacity(num_deltas.min(max_tick_steps) + 2);
        let mut terminal_error: Option<ClDepthError> = None;

        loop {
            let (next_delta, target_tick, sqrt_target, has_boundary_delta) =
                if let Some(&(entry, sqrt_p)) = directional.get(delta_idx) {
                    (Some(entry), entry.tick, sqrt_p, true)
                } else if ticks_crossed == 0 {
                    (None, active_bound, active_bound_sqrt, false)
                } else {
                    if cur_liq == 0 {
                        break;
                    }
                    let Some((tail_tick, tail_sqrt)) = tail_target else {
                        break;
                    };
                    (None, tail_tick, tail_sqrt, false)
                };

            let step_cap = match compute_ekubo_segment_cap(is_down, cur_liq, sqrt_curr, sqrt_target)
            {
                Ok(cap) => cap,
                Err(err) => {
                    terminal_error = Some(err);
                    break;
                }
            };

            if cur_liq > 0 && !step_cap.is_zero() {
                let Some(cum_reth_after) = cum_reth.checked_add(step_cap) else {
                    terminal_error = Some(ClDepthError::Overflow("multitick_prefix_cum_reth"));
                    break;
                };
                let liq_div = PrecompEkuboLiqDiv::new(cur_liq);
                let liq_q = U256([0, 0, cur_liq as u64, (cur_liq >> 64) as u64]);
                let liq_q_times_sqrt = if is_down {
                    U512::ZERO
                } else {
                    mul_u256_to_u512_fast(liq_q, sqrt_curr)
                };
                let mut seg = EkuboSegmentPrefix {
                    sqrt_start: sqrt_curr,
                    liquidity: cur_liq,
                    liq_div,
                    liq_q,
                    liq_q_times_sqrt,
                    cum_reth_before: cum_reth,
                    cum_reth_after,
                    cum_eth_in_before: total_eth_in,
                    ticks_crossed,
                    exact_cap_eth_in: None,
                };
                if let Ok(Some(cap_step_no_fee)) =
                    eval_ekubo_partial_segment(is_down, &seg, step_cap)
                    && let Some(cap_step_eth_in) = fee_div.ceil_div(cap_step_no_fee)
                    && let Some(cap_total_eth_in) = total_eth_in.checked_add(cap_step_eth_in)
                {
                    seg.exact_cap_eth_in = Some(cap_total_eth_in);
                }
                segments.push(seg);
            }

            let can_cross =
                has_boundary_delta && next_delta.is_some() && ticks_crossed < max_tick_steps;
            if step_cap.is_zero() && !can_cross {
                break;
            }
            if cur_liq > 0 {
                if is_down && sqrt_curr > sqrt_target {
                    let exhaust_res = (|| -> Result<(), ClDepthError> {
                        let liq_q = U256([0, 0, cur_liq as u64, (cur_liq >> 64) as u64]);
                        let delta_p = sqrt_curr
                            .checked_sub(sqrt_target)
                            .ok_or(ClDepthError::Overflow("multitick_seg_eth_reth_delta_p"))?;
                        let num = mul_u256_to_u512_fast(liq_q, delta_p);
                        let den = mul_u256_to_u512_fast(sqrt_curr, sqrt_target);
                        let step_no_fee = u512_ceil_div_u256_fast(num, den)
                            .ok_or(ClDepthError::Overflow("multitick_seg_eth_reth_u256"))?;
                        let step_eth_in = fee_div
                            .ceil_div(step_no_fee)
                            .ok_or(ClDepthError::Overflow("multitick_seg_eth_in"))?;
                        total_eth_in = total_eth_in
                            .checked_add(step_eth_in)
                            .ok_or(ClDepthError::Overflow("multitick_total_eth_in"))?;
                        cum_reth = cum_reth
                            .checked_add(step_cap)
                            .ok_or(ClDepthError::Overflow("multitick_prefix_cum_reth"))?;
                        sqrt_curr = sqrt_target;
                        Ok(())
                    })();
                    if let Err(err) = exhaust_res {
                        terminal_error = Some(err);
                        break;
                    }
                } else if !is_down && sqrt_target > sqrt_curr {
                    let exhaust_res = (|| -> Result<(), ClDepthError> {
                        let delta_p = sqrt_target
                            .checked_sub(sqrt_curr)
                            .ok_or(ClDepthError::Overflow("multitick_seg_reth_weth_delta_p"))?;
                        let num = mul_u256_to_u512_fast(U256::from_u128(cur_liq), delta_p);
                        let step_no_fee = u512_ceil_shr128(num)
                            .ok_or(ClDepthError::Overflow("multitick_seg_reth_weth"))?;
                        let step_eth_in = fee_div
                            .ceil_div(step_no_fee)
                            .ok_or(ClDepthError::Overflow("multitick_seg_eth_in"))?;
                        total_eth_in = total_eth_in
                            .checked_add(step_eth_in)
                            .ok_or(ClDepthError::Overflow("multitick_total_eth_in"))?;
                        cum_reth = cum_reth
                            .checked_add(step_cap)
                            .ok_or(ClDepthError::Overflow("multitick_prefix_cum_reth"))?;
                        sqrt_curr = sqrt_target;
                        Ok(())
                    })();
                    if let Err(err) = exhaust_res {
                        terminal_error = Some(err);
                        break;
                    }
                }
            } else if can_cross
                && ((is_down && sqrt_curr > sqrt_target) || (!is_down && sqrt_target > sqrt_curr))
            {
                sqrt_curr = sqrt_target;
            }

            let Some(delta_entry) = next_delta else {
                break;
            };
            if !can_cross {
                break;
            }

            match apply_ekubo_liquidity_net(
                cur_liq,
                delta_entry.liquidity_net,
                is_down,
                target_tick,
                orientation,
            ) {
                Ok(next_liq) => cur_liq = next_liq,
                Err(err) => {
                    terminal_error = Some(err);
                    break;
                }
            }
            ticks_crossed += 1;
            delta_idx += 1;
        }

        let total_max_reth_out = segments.last().map_or(U256::ZERO, |s| s.cum_reth_after);
        Ok(Some(Self {
            is_down,
            fee_div,
            segments,
            total_max_reth_out,
            terminal_error,
        }))
    }

    #[inline(always)]
    fn locate_segment(&self, reth_out_wei: U256) -> Option<&EkuboSegmentPrefix> {
        let first = self.segments.first()?;
        if self.segments.len() == 1 || reth_out_wei <= first.cum_reth_after {
            return Some(first);
        }
        let idx = self
            .segments
            .partition_point(|s| s.cum_reth_after < reth_out_wei);
        self.segments.get(idx)
    }

    /// Zero-allocation O(1) / O(log T) exact-output quote matching `cl_multitick` to 0 wei.
    #[inline(always)]
    fn quote_cost_and_ticks(
        &self,
        reth_out_wei: U256,
    ) -> Result<Option<EkuboFilledQuote>, ClDepthError> {
        if reth_out_wei.is_zero() {
            return Ok(None);
        }
        if reth_out_wei > self.total_max_reth_out {
            if let Some(ref err) = self.terminal_error {
                return Err(err.clone());
            }
            return Ok(None);
        }
        let Some(seg) = self.locate_segment(reth_out_wei) else {
            return Ok(None);
        };
        if reth_out_wei == seg.cum_reth_after
            && let Some(exact_eth_in) = seg.exact_cap_eth_in
        {
            return Ok(Some(EkuboFilledQuote {
                eth_in_wei: exact_eth_in,
                ticks_crossed: seg.ticks_crossed,
            }));
        }
        let residual = reth_out_wei
            .checked_sub(seg.cum_reth_before)
            .ok_or(ClDepthError::Overflow("multitick_prefix_residual"))?;
        let Some(step_no_fee) = eval_ekubo_partial_segment(self.is_down, seg, residual)? else {
            return Ok(None);
        };
        let step_eth_in = self
            .fee_div
            .ceil_div(step_no_fee)
            .ok_or(ClDepthError::Overflow("multitick_step_eth_in"))?;
        let total_eth_in = seg
            .cum_eth_in_before
            .checked_add(step_eth_in)
            .ok_or(ClDepthError::Overflow("multitick_total_eth_in"))?;
        Ok(Some(EkuboFilledQuote {
            eth_in_wei: total_eth_in,
            ticks_crossed: seg.ticks_crossed,
        }))
    }
}

// --------------------------------------------------------------------------- memoized pre-parsed oracles

struct EkuboDirectOracle {
    prepared: Option<PreparedEkuboDirectMultiTick>,
    cache: HashMap<U256, Option<EkuboFilledQuote>, FastU256HasherBuilder>,
}

impl EkuboDirectOracle {
    fn new(
        pool: &ClDepthPoolInput,
        ticks: &[TickLiquidityDelta],
    ) -> Result<Self, RethDualDeep2TxError> {
        let max_tick_steps = DEFAULT_MAX_TICK_STEPS.max(ticks.len().saturating_add(1));
        let prepared = PreparedEkuboDirectMultiTick::new(pool, ticks, max_tick_steps)?;
        Ok(Self {
            prepared,
            cache: HashMap::with_capacity_and_hasher(512, FastU256HasherBuilder),
        })
    }

    #[inline]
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
        let Some(ref prepared) = self.prepared else {
            return Ok(None);
        };
        let entry = prepared.quote_cost_and_ticks(reth_out_wei)?;
        self.cache.insert(reth_out_wei, entry);
        Ok(entry)
    }

    fn max_fillable_up_to(&mut self, cap: U256) -> Result<U256, RethDualDeep2TxError> {
        let Some(ref prepared) = self.prepared else {
            self.cache.insert(cap, None);
            return Ok(U256::ZERO);
        };
        if cap > prepared.total_max_reth_out {
            if let Some(ref err) = prepared.terminal_error {
                return Err(err.clone().into());
            }
            self.cache.insert(cap, None);
            let filled = prepared.total_max_reth_out;
            if filled.is_zero() {
                return Ok(U256::ZERO);
            }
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
            return Ok(lo);
        }

        if let Some(quote) = prepared.quote_cost_and_ticks(cap)? {
            self.cache.insert(cap, Some(quote));
            return Ok(cap);
        }
        self.cache.insert(cap, None);
        let filled = prepared
            .locate_segment(cap)
            .map_or(U256::ZERO, |s| s.cum_reth_before);
        if filled.is_zero() {
            return Ok(U256::ZERO);
        }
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
    wsteth_intermediate_wei: U256,
    leg2_venue_idx: usize,
    total_ticks_crossed: usize,
}

struct WstethTwoHopOracle {
    prepared: PreparedWstethTwoHopPools,
    cache: HashMap<U256, Option<WstethQuotedPoint>, FastU256HasherBuilder>,
}

impl WstethTwoHopOracle {
    fn new(
        ekubo_pool: &EkuboWstethPoolInput,
        ekubo_ticks: &[WstethTickInput],
        v4_pools: &[UniV4WstethPoolInput],
        v4_ticks_by_pool: &BTreeMap<String, Vec<WstethTickInput>>,
        max_ticks_per_pool: usize,
    ) -> Result<Self, RethDualDeep2TxError> {
        let prepared = PreparedWstethTwoHopPools::new(
            ekubo_pool,
            ekubo_ticks,
            v4_pools,
            v4_ticks_by_pool,
            max_ticks_per_pool,
        )?;
        Ok(Self {
            prepared,
            cache: HashMap::with_capacity_and_hasher(512, FastU256HasherBuilder),
        })
    }

    #[inline]
    fn venue_name(&self, idx: usize) -> &'static str {
        let name = self.prepared.venue_name(idx);
        if name.is_empty() {
            UNIV4_WSTETH_RETH_PRIMARY_VENUE
        } else {
            name
        }
    }

    #[inline]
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
        let entry = self
            .prepared
            .quote_best_exact_out(reth_out_wei)?
            .map(|q| WstethQuotedPoint {
                eth_in_wei: q.eth_in_wei,
                wsteth_intermediate_wei: q.wsteth_intermediate_wei,
                leg2_venue_idx: q.selected_v4_venue_idx,
                total_ticks_crossed: q.total_ticks_crossed,
            });
        self.cache.insert(reth_out_wei, entry);
        Ok(entry)
    }

    fn max_fillable_up_to(&mut self, cap: U256) -> Result<U256, RethDualDeep2TxError> {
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

#[inline]
fn checked_cross_tick_gas(
    ekubo_ticks_crossed: usize,
    ekubo_per_crossed_tick_gas: u64,
    wsteth_ticks_crossed: usize,
    wsteth_per_crossed_tick_gas: u64,
) -> Result<u64, RethDualDeep2TxError> {
    let ek_extra = if ekubo_per_crossed_tick_gas == 0 || ekubo_ticks_crossed == 0 {
        0u64
    } else {
        let ek_ticks_u64 = u64::try_from(ekubo_ticks_crossed)
            .map_err(|_| RethDualDeep2TxError::Overflow("ekubo_ticks_crossed_u64"))?;
        ek_ticks_u64
            .checked_mul(ekubo_per_crossed_tick_gas)
            .ok_or(RethDualDeep2TxError::Overflow("ekubo_cross_tick_gas"))?
    };
    let ws_extra = if wsteth_per_crossed_tick_gas == 0 || wsteth_ticks_crossed == 0 {
        0u64
    } else {
        let ws_ticks_u64 = u64::try_from(wsteth_ticks_crossed)
            .map_err(|_| RethDualDeep2TxError::Overflow("wsteth_ticks_crossed_u64"))?;
        ws_ticks_u64
            .checked_mul(wsteth_per_crossed_tick_gas)
            .ok_or(RethDualDeep2TxError::Overflow("wsteth_cross_tick_gas"))?
    };
    ek_extra
        .checked_add(ws_extra)
        .ok_or(RethDualDeep2TxError::Overflow("total_cross_tick_gas"))
}

#[inline]
fn checked_effective_gas(
    base_gas: u64,
    ekubo_ticks_crossed: usize,
    ekubo_per_crossed_tick_gas: u64,
    wsteth_ticks_crossed: usize,
    wsteth_per_crossed_tick_gas: u64,
) -> Result<u64, RethDualDeep2TxError> {
    let extra = checked_cross_tick_gas(
        ekubo_ticks_crossed,
        ekubo_per_crossed_tick_gas,
        wsteth_ticks_crossed,
        wsteth_per_crossed_tick_gas,
    )?;
    base_gas
        .checked_add(extra)
        .ok_or(RethDualDeep2TxError::Overflow("effective_gas_used"))
}

#[inline]
fn checked_objective_wei(
    gross_profit_wei: SignedU512,
    ekubo_ticks_crossed: usize,
    ekubo_per_crossed_tick_gas: u64,
    wsteth_ticks_crossed: usize,
    wsteth_per_crossed_tick_gas: u64,
    base_fee_wei: U256,
) -> Result<SignedU512, RethDualDeep2TxError> {
    if (ekubo_per_crossed_tick_gas == 0 && wsteth_per_crossed_tick_gas == 0)
        || base_fee_wei.is_zero()
    {
        return Ok(gross_profit_wei);
    }
    let extra_gas = checked_cross_tick_gas(
        ekubo_ticks_crossed,
        ekubo_per_crossed_tick_gas,
        wsteth_ticks_crossed,
        wsteth_per_crossed_tick_gas,
    )?;
    if extra_gas == 0 {
        return Ok(gross_profit_wei);
    }
    let extra_cost = mul_u256_to_u512_fast(U256::from_u64(extra_gas), base_fee_wei);
    gross_profit_wei
        .checked_sub_u512(extra_cost)
        .ok_or(RethDualDeep2TxError::Overflow("tick_gas_objective_wei"))
}

#[inline]
fn checked_effective_leg_cost_u512(
    eth_in_wei: U256,
    ticks_crossed: usize,
    per_crossed_tick_gas: u64,
    base_fee_wei: U256,
) -> Result<U512, RethDualDeep2TxError> {
    if per_crossed_tick_gas == 0 || ticks_crossed == 0 || base_fee_wei.is_zero() {
        return Ok(eth_in_wei.to_u512());
    }
    let ticks_u64 = u64::try_from(ticks_crossed)
        .map_err(|_| RethDualDeep2TxError::Overflow("leg_ticks_crossed_u64"))?;
    let extra_gas = ticks_u64
        .checked_mul(per_crossed_tick_gas)
        .ok_or(RethDualDeep2TxError::Overflow("leg_cross_tick_gas"))?;
    let extra_cost = mul_u256_to_u512_fast(U256::from_u64(extra_gas), base_fee_wei);
    eth_in_wei
        .to_u512()
        .checked_add(extra_cost)
        .ok_or(RethDualDeep2TxError::Overflow("leg_effective_cost_wei"))
}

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
    objective_wei: SignedU512,
    ekubo_ticks_crossed: usize,
    wsteth_ticks_crossed: usize,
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
            objective_wei: SignedU512::ZERO,
            ekubo_ticks_crossed: 0,
            wsteth_ticks_crossed: 0,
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
    objective_wei: SignedU512,
    total_reth_burned_wei: U256,
    ekubo_reth_burned_wei: U256,
}

impl Ord for AllocRank {
    #[inline]
    fn cmp(&self, other: &Self) -> Ordering {
        self.objective_wei
            .cmp(&other.objective_wei)
            .then_with(|| other.total_reth_burned_wei.cmp(&self.total_reth_burned_wei))
            .then_with(|| self.ekubo_reth_burned_wei.cmp(&other.ekubo_reth_burned_wei))
    }
}

impl PartialOrd for AllocRank {
    #[inline]
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

#[inline]
fn alloc_rank(alloc: RawAllocation) -> Result<AllocRank, RethDualDeep2TxError> {
    Ok(AllocRank {
        objective_wei: alloc.objective_wei,
        total_reth_burned_wei: alloc.total_reth_burned_wei()?,
        ekubo_reth_burned_wei: alloc.ekubo_reth_burned_wei,
    })
}

/// Strictly sorted unique 1D grid points matching `sorted({1, cap, floor(cap * k / grid_steps)})`.
fn build_1d_grid(cap: U256, grid_steps: usize) -> Result<Vec<U256>, RethDualDeep2TxError> {
    let denom =
        u64::try_from(grid_steps).map_err(|_| RethDualDeep2TxError::Overflow("grid_steps_u64"))?;
    let mut out: Vec<U256> = Vec::with_capacity(grid_steps + 2);
    out.push(U256::ONE);
    let mut last = U256::ONE;
    for k in 1..=grid_steps {
        let k_u64 = u64::try_from(k).map_err(|_| RethDualDeep2TxError::Overflow("grid_k_u64"))?;
        let num = mul_u256_to_u512_fast(cap, U256::from_u64(k_u64));
        let (q_u512, _) =
            div_rem_u512_by_u64(num, denom).ok_or(RethDualDeep2TxError::Overflow("grid_div"))?;
        let q = q_u512
            .to_u256()
            .ok_or(RethDualDeep2TxError::Overflow("grid_q_u256"))?;
        if q > last {
            out.push(q);
            last = q;
        }
    }
    if cap > last {
        out.push(cap);
    }
    Ok(out)
}

#[inline]
fn eval_ekubo_single(
    ekubo: &mut EkuboDirectOracle,
    q_e: U256,
    exchange_rate_wad: U256,
    ekubo_per_crossed_tick_gas: u64,
    base_fee_wei: U256,
) -> Result<Option<RawAllocation>, RethDualDeep2TxError> {
    let Some(quote) = ekubo.quote_filled(q_e)? else {
        return Ok(None);
    };
    let redeemed = eth_redeemed_for_reth(q_e, exchange_rate_wad)?;
    let gross = SignedU512::from_u256_diff(redeemed, quote.eth_in_wei);
    let objective = checked_objective_wei(
        gross,
        quote.ticks_crossed,
        ekubo_per_crossed_tick_gas,
        0,
        0,
        base_fee_wei,
    )?;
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
        gross_profit_wei: gross,
        objective_wei: objective,
        ekubo_ticks_crossed: quote.ticks_crossed,
        wsteth_ticks_crossed: 0,
    }))
}

fn optimize_ekubo_single(
    ekubo: &mut EkuboDirectOracle,
    max_burn: U256,
    ekubo_max_fillable_wei: U256,
    exchange_rate_wad: U256,
    grid_steps: usize,
    ekubo_per_crossed_tick_gas: u64,
    base_fee_wei: U256,
) -> Result<RawAllocation, RethDualDeep2TxError> {
    let cap = max_burn.min(ekubo_max_fillable_wei);
    if cap.is_zero() {
        return Ok(RawAllocation::infeasible(
            "ekubo_direct_zero_fillable_depth",
        ));
    }
    let grid = build_1d_grid(cap, grid_steps)?;

    let mut best: Option<(RawAllocation, AllocRank)> = None;
    let mut best_idx: usize = 0;
    let mut evaluated: Vec<U256> = Vec::with_capacity(grid.len());
    for q_e in grid {
        let Some(cand) = eval_ekubo_single(
            ekubo,
            q_e,
            exchange_rate_wad,
            ekubo_per_crossed_tick_gas,
            base_fee_wei,
        )?
        else {
            continue;
        };
        let rank = alloc_rank(cand)?;
        evaluated.push(q_e);
        if best.is_none_or(|(_, br)| rank > br) {
            best = Some((cand, rank));
            best_idx = evaluated.len().saturating_sub(1);
        }
    }
    let Some((mut best_alloc, mut best_rank)) = best else {
        return Ok(RawAllocation::infeasible("ekubo_direct_unfillable"));
    };

    let mut lo = if best_idx > 0 {
        evaluated.get(best_idx - 1).copied().unwrap_or(U256::ONE)
    } else {
        U256::ONE
    };
    let mut hi = evaluated
        .get((best_idx + 1).min(evaluated.len().saturating_sub(1)))
        .copied()
        .unwrap_or(cap);
    let tol = div_u256_by_u64(cap, BPS_SCALE)?.max(U256::ONE);

    while hi.checked_sub(lo).is_some_and(|d| d > tol) {
        let span = hi
            .checked_sub(lo)
            .ok_or(RethDualDeep2TxError::Overflow("ternary_span"))?;
        let third = div_u256_by_u64(span, 3)?;
        let m1 = lo
            .checked_add(third)
            .ok_or(RethDualDeep2TxError::Overflow("ternary_m1"))?;
        let m2 = hi
            .checked_sub(third)
            .ok_or(RethDualDeep2TxError::Overflow("ternary_m2"))?;

        let r1 = match eval_ekubo_single(
            ekubo,
            m1,
            exchange_rate_wad,
            ekubo_per_crossed_tick_gas,
            base_fee_wei,
        )? {
            Some(a) => {
                let r = alloc_rank(a)?;
                if r > best_rank {
                    best_alloc = a;
                    best_rank = r;
                }
                Some(r)
            }
            None => None,
        };
        let r2 = match eval_ekubo_single(
            ekubo,
            m2,
            exchange_rate_wad,
            ekubo_per_crossed_tick_gas,
            base_fee_wei,
        )? {
            Some(a) => {
                let r = alloc_rank(a)?;
                if r > best_rank {
                    best_alloc = a;
                    best_rank = r;
                }
                Some(r)
            }
            None => None,
        };
        if r1.is_none() && r2.is_none() {
            break;
        }
        match (r1, r2) {
            (_, None) => hi = m2,
            (Some(rv1), Some(rv2)) if rv1 >= rv2 => hi = m2,
            _ => lo = m1,
        }
    }

    let mid = midpoint_u256(lo, hi)?;
    for edge in [lo, mid, hi] {
        if edge >= U256::ONE
            && edge <= cap
            && let Some(cand) = eval_ekubo_single(
                ekubo,
                edge,
                exchange_rate_wad,
                ekubo_per_crossed_tick_gas,
                base_fee_wei,
            )?
        {
            let rank = alloc_rank(cand)?;
            if rank > best_rank {
                best_alloc = cand;
                best_rank = rank;
            }
        }
    }

    Ok(best_alloc)
}

#[inline]
fn eval_wsteth_single(
    wsteth: &mut WstethTwoHopOracle,
    q_w: U256,
    exchange_rate_wad: U256,
    wsteth_per_crossed_tick_gas: u64,
    base_fee_wei: U256,
) -> Result<Option<RawAllocation>, RethDualDeep2TxError> {
    let Some(pt) = wsteth.quote_exact_out(q_w)? else {
        return Ok(None);
    };
    let leg2_venue = wsteth.venue_name(pt.leg2_venue_idx);
    let redeemed = eth_redeemed_for_reth(q_w, exchange_rate_wad)?;
    let gross = SignedU512::from_u256_diff(redeemed, pt.eth_in_wei);
    let objective = checked_objective_wei(
        gross,
        0,
        0,
        pt.total_ticks_crossed,
        wsteth_per_crossed_tick_gas,
        base_fee_wei,
    )?;
    Ok(Some(RawAllocation {
        feasible: true,
        infeasible_reason: None,
        ekubo_reth_burned_wei: U256::ZERO,
        wsteth_reth_burned_wei: q_w,
        ekubo_eth_in_wei: U256::ZERO,
        wsteth_eth_in_wei: pt.eth_in_wei,
        wsteth_intermediate_wei: Some(pt.wsteth_intermediate_wei),
        wsteth_leg2_venue: Some(leg2_venue),
        eth_redeemed_wei: redeemed,
        gross_profit_wei: gross,
        objective_wei: objective,
        ekubo_ticks_crossed: 0,
        wsteth_ticks_crossed: pt.total_ticks_crossed,
    }))
}

fn optimize_wsteth_single(
    wsteth: &mut WstethTwoHopOracle,
    max_burn: U256,
    wsteth_max_fillable_wei: U256,
    exchange_rate_wad: U256,
    grid_steps: usize,
    wsteth_per_crossed_tick_gas: u64,
    base_fee_wei: U256,
) -> Result<RawAllocation, RethDualDeep2TxError> {
    let cap = max_burn.min(wsteth_max_fillable_wei);
    if cap.is_zero() {
        return Ok(RawAllocation::infeasible(
            "wsteth_two_hop_zero_fillable_depth",
        ));
    }
    let grid = build_1d_grid(cap, grid_steps)?;

    let mut best: Option<(RawAllocation, AllocRank)> = None;
    let mut best_idx: usize = 0;
    let mut evaluated: Vec<U256> = Vec::with_capacity(grid.len());
    for q_w in grid {
        let Some(cand) = eval_wsteth_single(
            wsteth,
            q_w,
            exchange_rate_wad,
            wsteth_per_crossed_tick_gas,
            base_fee_wei,
        )?
        else {
            continue;
        };
        let rank = alloc_rank(cand)?;
        evaluated.push(q_w);
        if best.is_none_or(|(_, br)| rank > br) {
            best = Some((cand, rank));
            best_idx = evaluated.len().saturating_sub(1);
        }
    }
    let Some((mut best_alloc, mut best_rank)) = best else {
        return Ok(RawAllocation::infeasible("wsteth_two_hop_unfillable"));
    };

    let mut lo = if best_idx > 0 {
        evaluated.get(best_idx - 1).copied().unwrap_or(U256::ONE)
    } else {
        U256::ONE
    };
    let mut hi = evaluated
        .get((best_idx + 1).min(evaluated.len().saturating_sub(1)))
        .copied()
        .unwrap_or(cap);
    let tol = div_u256_by_u64(cap, BPS_SCALE)?.max(U256::ONE);

    while hi.checked_sub(lo).is_some_and(|d| d > tol) {
        let span = hi
            .checked_sub(lo)
            .ok_or(RethDualDeep2TxError::Overflow("ws_ternary_span"))?;
        let third = div_u256_by_u64(span, 3)?;
        let m1 = lo
            .checked_add(third)
            .ok_or(RethDualDeep2TxError::Overflow("ws_ternary_m1"))?;
        let m2 = hi
            .checked_sub(third)
            .ok_or(RethDualDeep2TxError::Overflow("ws_ternary_m2"))?;

        let r1 = match eval_wsteth_single(
            wsteth,
            m1,
            exchange_rate_wad,
            wsteth_per_crossed_tick_gas,
            base_fee_wei,
        )? {
            Some(a) => {
                let r = alloc_rank(a)?;
                if r > best_rank {
                    best_alloc = a;
                    best_rank = r;
                }
                Some(r)
            }
            None => None,
        };
        let r2 = match eval_wsteth_single(
            wsteth,
            m2,
            exchange_rate_wad,
            wsteth_per_crossed_tick_gas,
            base_fee_wei,
        )? {
            Some(a) => {
                let r = alloc_rank(a)?;
                if r > best_rank {
                    best_alloc = a;
                    best_rank = r;
                }
                Some(r)
            }
            None => None,
        };
        if r1.is_none() && r2.is_none() {
            break;
        }
        match (r1, r2) {
            (_, None) => hi = m2,
            (Some(rv1), Some(rv2)) if rv1 >= rv2 => hi = m2,
            _ => lo = m1,
        }
    }

    let mid = midpoint_u256(lo, hi)?;
    for edge in [lo, mid, hi] {
        if edge >= U256::ONE
            && edge <= cap
            && let Some(cand) = eval_wsteth_single(
                wsteth,
                edge,
                exchange_rate_wad,
                wsteth_per_crossed_tick_gas,
                base_fee_wei,
            )?
        {
            let rank = alloc_rank(cand)?;
            if rank > best_rank {
                best_alloc = cand;
                best_rank = rank;
            }
        }
    }

    Ok(best_alloc)
}

#[allow(clippy::too_many_arguments)]
#[inline]
fn eval_dual_pair(
    ekubo: &mut EkuboDirectOracle,
    wsteth: &mut WstethTwoHopOracle,
    q_e: U256,
    q_w: U256,
    min_leg: U256,
    cap_e: U256,
    cap_w: U256,
    max_burnable_reth_wei: U256,
    exchange_rate_wad: U256,
    ekubo_per_crossed_tick_gas: u64,
    wsteth_per_crossed_tick_gas: u64,
    base_fee_wei: U256,
) -> Result<Option<RawAllocation>, RethDualDeep2TxError> {
    if q_e < min_leg || q_w < min_leg || q_e > cap_e || q_w > cap_w {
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
    let leg2_venue = wsteth.venue_name(wq.leg2_venue_idx);
    let redeemed = eth_redeemed_for_reth(total_reth, exchange_rate_wad)?;
    let total_eth_in = eq
        .eth_in_wei
        .checked_add(wq.eth_in_wei)
        .ok_or(RethDualDeep2TxError::Overflow("dual_total_eth_in"))?;
    let gross = SignedU512::from_u256_diff(redeemed, total_eth_in);
    let objective = checked_objective_wei(
        gross,
        eq.ticks_crossed,
        ekubo_per_crossed_tick_gas,
        wq.total_ticks_crossed,
        wsteth_per_crossed_tick_gas,
        base_fee_wei,
    )?;
    Ok(Some(RawAllocation {
        feasible: true,
        infeasible_reason: None,
        ekubo_reth_burned_wei: q_e,
        wsteth_reth_burned_wei: q_w,
        ekubo_eth_in_wei: eq.eth_in_wei,
        wsteth_eth_in_wei: wq.eth_in_wei,
        wsteth_intermediate_wei: Some(wq.wsteth_intermediate_wei),
        wsteth_leg2_venue: Some(leg2_venue),
        eth_redeemed_wei: redeemed,
        gross_profit_wei: gross,
        objective_wei: objective,
        ekubo_ticks_crossed: eq.ticks_crossed,
        wsteth_ticks_crossed: wq.total_ticks_crossed,
    }))
}

/// Stack-allocated 8-neighbor collector (zero heap allocations in 128-iter refinement loop).
#[inline]
fn collect_dual_neighbors_stack(
    cur_e: U256,
    cur_w: U256,
    delta: U256,
    min_dual_leg_reth_wei: U256,
    cap_e: U256,
    cap_w: U256,
    max_burnable: U256,
) -> ([(U256, U256); 8], usize) {
    let mut out = [(U256::ZERO, U256::ZERO); 8];
    let mut len = 0usize;
    let mut push = |pair: (U256, U256)| {
        if len < out.len() {
            out[len] = pair;
            len += 1;
        }
    };
    if min_dual_leg_reth_wei.is_zero() {
        if let Some(ep) = cur_e.checked_add(delta) {
            push((ep, cur_w));
        }
        if let Some(em) = cur_e.checked_sub(delta)
            && !em.is_zero()
        {
            push((em, cur_w));
        }
        if let Some(wp) = cur_w.checked_add(delta) {
            push((cur_e, wp));
        }
        if let Some(wm) = cur_w.checked_sub(delta)
            && !wm.is_zero()
        {
            push((cur_e, wm));
        }
        if let (Some(ep), Some(wm)) = (cur_e.checked_add(delta), cur_w.checked_sub(delta))
            && !wm.is_zero()
        {
            push((ep, wm));
        }
        if let (Some(em), Some(wp)) = (cur_e.checked_sub(delta), cur_w.checked_add(delta))
            && !em.is_zero()
        {
            push((em, wp));
        }
    } else {
        let min_leg = min_dual_leg_reth_wei;
        let shift_e = cur_e
            .checked_sub(min_leg)
            .map_or(U256::ZERO, |avail| delta.min(avail));
        let shift_w = cur_w
            .checked_sub(min_leg)
            .map_or(U256::ZERO, |avail| delta.min(avail));
        if let Some(ep) = cur_e.checked_add(delta) {
            push((ep, cur_w));
        }
        if !shift_e.is_zero()
            && let Some(em) = cur_e.checked_sub(shift_e)
        {
            push((em, cur_w));
        }
        if let Some(wp) = cur_w.checked_add(delta) {
            push((cur_e, wp));
        }
        if !shift_w.is_zero()
            && let Some(wm) = cur_w.checked_sub(shift_w)
        {
            push((cur_e, wm));
        }
        if !shift_w.is_zero()
            && let (Some(ep), Some(wm)) = (cur_e.checked_add(shift_w), cur_w.checked_sub(shift_w))
        {
            push((ep, wm));
        }
        if !shift_e.is_zero()
            && let (Some(em), Some(wp)) = (cur_e.checked_sub(shift_e), cur_w.checked_add(shift_e))
        {
            push((em, wp));
        }
    }
    if let Some(rem_e) = max_burnable.checked_sub(cur_e) {
        push((cur_e, cap_w.min(rem_e)));
    }
    if let Some(rem_w) = max_burnable.checked_sub(cur_w) {
        push((cap_e.min(rem_w), cur_w));
    }
    (out, len)
}

#[allow(clippy::too_many_arguments)]
fn optimize_dual_disjoint_split(
    ekubo: &mut EkuboDirectOracle,
    wsteth: &mut WstethTwoHopOracle,
    max_burnable_reth_wei: U256,
    ekubo_max_fillable_wei: U256,
    wsteth_max_fillable_wei: U256,
    ekubo_single_opt: RawAllocation,
    wsteth_single_opt: RawAllocation,
    exchange_rate_wad: U256,
    grid_steps: usize,
    ekubo_per_crossed_tick_gas: u64,
    wsteth_per_crossed_tick_gas: u64,
    base_fee_wei: U256,
    min_dual_leg_reth_wei: U256,
) -> Result<RawAllocation, RethDualDeep2TxError> {
    let has_floor = !min_dual_leg_reth_wei.is_zero();
    let min_leg = if has_floor {
        min_dual_leg_reth_wei
    } else {
        U256::ONE
    };
    let two_min_leg = min_leg
        .checked_add(min_leg)
        .ok_or(RethDualDeep2TxError::Overflow("two_min_leg"))?;
    if max_burnable_reth_wei < two_min_leg {
        return Ok(RawAllocation::infeasible(if has_floor {
            "max_burnable_below_min_dual_leg_floor"
        } else {
            "max_burnable_too_small_for_dual_split"
        }));
    }
    if ekubo_max_fillable_wei.is_zero() || wsteth_max_fillable_wei.is_zero() {
        return Ok(RawAllocation::infeasible(
            "one_or_both_venues_zero_fillable_depth",
        ));
    }
    let max_single_leg = max_burnable_reth_wei
        .checked_sub(min_leg)
        .ok_or(RethDualDeep2TxError::Overflow("max_single_leg"))?;
    let cap_e = max_single_leg.min(ekubo_max_fillable_wei);
    let cap_w = max_single_leg.min(wsteth_max_fillable_wei);
    if cap_e < min_leg || cap_w < min_leg {
        return Ok(RawAllocation::infeasible(
            "venue_fillable_depth_below_min_dual_leg_floor",
        ));
    }

    let grid_steps_u64 =
        u64::try_from(grid_steps).map_err(|_| RethDualDeep2TxError::Overflow("grid_steps_u64"))?;

    if has_floor {
        let surplus = max_burnable_reth_wei
            .checked_sub(two_min_leg)
            .ok_or(RethDualDeep2TxError::Overflow("dual_floor_surplus"))?;
        if surplus.is_zero() {
            return match eval_dual_pair(
                ekubo,
                wsteth,
                min_leg,
                min_leg,
                min_leg,
                cap_e,
                cap_w,
                max_burnable_reth_wei,
                exchange_rate_wad,
                ekubo_per_crossed_tick_gas,
                wsteth_per_crossed_tick_gas,
                base_fee_wei,
            )? {
                Some(alloc) => Ok(alloc),
                None => Ok(RawAllocation::infeasible("dual_split_no_feasible_pair")),
            };
        }

        let step = div_u256_by_u64(surplus, grid_steps_u64)?.max(U256::ONE);
        let (quot_steps, _) =
            div_rem_u256(surplus, step).ok_or(RethDualDeep2TxError::Overflow("floor_max_k_div"))?;
        let max_k: usize = match quot_steps.to_u64() {
            Some(v) => usize::try_from(v).unwrap_or(grid_steps).min(grid_steps),
            None => grid_steps,
        };

        let mut q_by_k = [U256::ZERO; MAX_SPLIT_GRID_STEPS + 1];
        let mut tot_by_k = [U256::ZERO; MAX_SPLIT_GRID_STEPS + 1];
        let mut redeemed_by_k = [U256::ZERO; MAX_SPLIT_GRID_STEPS + 1];
        let mut ek_grid: [Option<EkuboFilledQuote>; MAX_SPLIT_GRID_STEPS + 1] =
            [None; MAX_SPLIT_GRID_STEPS + 1];
        let mut ws_grid: [Option<WstethQuotedPoint>; MAX_SPLIT_GRID_STEPS + 1] =
            [None; MAX_SPLIT_GRID_STEPS + 1];

        let mut offset = U256::ZERO;
        for k in 0..=max_k {
            let cur_q = min_leg
                .checked_add(offset)
                .ok_or(RethDualDeep2TxError::Overflow("floor_grid_q"))?;
            let cur_tot = two_min_leg
                .checked_add(offset)
                .ok_or(RethDualDeep2TxError::Overflow("floor_grid_tot"))?;
            q_by_k[k] = cur_q;
            tot_by_k[k] = cur_tot;
            if cur_tot <= max_burnable_reth_wei {
                redeemed_by_k[k] = eth_redeemed_for_reth(cur_tot, exchange_rate_wad)?;
            }
            if cur_q <= cap_e {
                ek_grid[k] = ekubo.quote_filled(cur_q)?;
            }
            if cur_q <= cap_w {
                ws_grid[k] = wsteth.quote_exact_out(cur_q)?;
            }
            if k < max_k {
                offset = offset
                    .checked_add(step)
                    .ok_or(RethDualDeep2TxError::Overflow("floor_grid_step_acc"))?;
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

        // 1a. Exact 2D grid scan over `0 <= k_e, k_w, k_e + k_w <= max_k`.
        let mut best_grid_pair: Option<(U256, U256)> = None;
        let mut best_grid_rank: Option<AllocRank> = None;
        for k_e in 0..=max_k {
            let Some(eq) = ek_grid[k_e] else {
                continue;
            };
            let q_e = q_by_k[k_e];
            let max_kw = max_k - k_e;
            for k_w in 0..=max_kw {
                let Some(wq) = ws_grid[k_w] else {
                    continue;
                };
                let k_tot = k_e + k_w;
                let total_q = tot_by_k[k_tot];
                if total_q > max_burnable_reth_wei {
                    break;
                }
                let redeemed = redeemed_by_k[k_tot];
                let total_in = eq
                    .eth_in_wei
                    .checked_add(wq.eth_in_wei)
                    .ok_or(RethDualDeep2TxError::Overflow("floor_grid_total_in"))?;
                let gross = SignedU512::from_u256_diff(redeemed, total_in);
                let objective = checked_objective_wei(
                    gross,
                    eq.ticks_crossed,
                    ekubo_per_crossed_tick_gas,
                    wq.total_ticks_crossed,
                    wsteth_per_crossed_tick_gas,
                    base_fee_wei,
                )?;
                let rank = AllocRank {
                    objective_wei: objective,
                    total_reth_burned_wei: total_q,
                    ekubo_reth_burned_wei: q_e,
                };
                if best_grid_rank.is_none_or(|br| rank > br) {
                    best_grid_rank = Some(rank);
                    best_grid_pair = Some((q_e, q_by_k[k_w]));
                }
            }
        }
        if let Some((q_e, q_w)) = best_grid_pair {
            let cand = eval_dual_pair(
                ekubo,
                wsteth,
                q_e,
                q_w,
                min_leg,
                cap_e,
                cap_w,
                max_burnable_reth_wei,
                exchange_rate_wad,
                ekubo_per_crossed_tick_gas,
                wsteth_per_crossed_tick_gas,
                base_fee_wei,
            )?;
            consider(cand)?;
        }

        // 1b. Exact greedy marginal water-fill starting at `(min_leg, min_leg)`.
        if ek_grid[0].is_some() && ws_grid[0].is_some() {
            let mut k_e: usize = 0;
            let mut k_w: usize = 0;
            let init_cand = eval_dual_pair(
                ekubo,
                wsteth,
                q_by_k[0],
                q_by_k[0],
                min_leg,
                cap_e,
                cap_w,
                max_burnable_reth_wei,
                exchange_rate_wad,
                ekubo_per_crossed_tick_gas,
                wsteth_per_crossed_tick_gas,
                base_fee_wei,
            )?;
            consider(init_cand)?;

            while k_e + k_w < max_k {
                let next_e = ek_grid[k_e + 1];
                let next_w = ws_grid[k_w + 1];
                if next_e.is_none() && next_w.is_none() {
                    break;
                }
                let mc_e = match (next_e, ek_grid[k_e]) {
                    (Some(nv), Some(cv)) => {
                        let c_next = checked_effective_leg_cost_u512(
                            nv.eth_in_wei,
                            nv.ticks_crossed,
                            ekubo_per_crossed_tick_gas,
                            base_fee_wei,
                        )?;
                        let c_cur = checked_effective_leg_cost_u512(
                            cv.eth_in_wei,
                            cv.ticks_crossed,
                            ekubo_per_crossed_tick_gas,
                            base_fee_wei,
                        )?;
                        Some(SignedU512::from_u512_diff(c_next, c_cur))
                    }
                    _ => None,
                };
                let mc_w = match (next_w, ws_grid[k_w]) {
                    (Some(nv), Some(cv)) => {
                        let c_next = checked_effective_leg_cost_u512(
                            nv.eth_in_wei,
                            nv.total_ticks_crossed,
                            wsteth_per_crossed_tick_gas,
                            base_fee_wei,
                        )?;
                        let c_cur = checked_effective_leg_cost_u512(
                            cv.eth_in_wei,
                            cv.total_ticks_crossed,
                            wsteth_per_crossed_tick_gas,
                            base_fee_wei,
                        )?;
                        Some(SignedU512::from_u512_diff(c_next, c_cur))
                    }
                    _ => None,
                };
                let k_tot = k_e + k_w;
                let next_tot = tot_by_k[k_tot + 1];
                if next_tot > max_burnable_reth_wei {
                    break;
                }
                let mv = SignedU512::from_u256_diff(redeemed_by_k[k_tot + 1], redeemed_by_k[k_tot]);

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
                let cand = eval_dual_pair(
                    ekubo,
                    wsteth,
                    q_by_k[k_e],
                    q_by_k[k_w],
                    min_leg,
                    cap_e,
                    cap_w,
                    max_burnable_reth_wei,
                    exchange_rate_wad,
                    ekubo_per_crossed_tick_gas,
                    wsteth_per_crossed_tick_gas,
                    base_fee_wei,
                )?;
                consider(cand)?;
            }

            let tot_wf = tot_by_k[k_e + k_w];
            if let Some(rem) = max_burnable_reth_wei.checked_sub(tot_wf)
                && !rem.is_zero()
            {
                let base_e = q_by_k[k_e];
                let base_w = q_by_k[k_w];
                if let Some(e_plus) = base_e.checked_add(rem) {
                    let c = eval_dual_pair(
                        ekubo,
                        wsteth,
                        e_plus,
                        base_w,
                        min_leg,
                        cap_e,
                        cap_w,
                        max_burnable_reth_wei,
                        exchange_rate_wad,
                        ekubo_per_crossed_tick_gas,
                        wsteth_per_crossed_tick_gas,
                        base_fee_wei,
                    )?;
                    consider(c)?;
                }
                if let Some(w_plus) = base_w.checked_add(rem) {
                    let c = eval_dual_pair(
                        ekubo,
                        wsteth,
                        base_e,
                        w_plus,
                        min_leg,
                        cap_e,
                        cap_w,
                        max_burnable_reth_wei,
                        exchange_rate_wad,
                        ekubo_per_crossed_tick_gas,
                        wsteth_per_crossed_tick_gas,
                        base_fee_wei,
                    )?;
                    consider(c)?;
                }
            }
        }

        // 1c. Floor boundary, capacity-wall, and single-venue peak seed pairs.
        let mut eval_extra = |b_e: U256,
                              b_w: U256,
                              ekubo: &mut EkuboDirectOracle,
                              wsteth: &mut WstethTwoHopOracle|
         -> Result<(), RethDualDeep2TxError> {
            let c = eval_dual_pair(
                ekubo,
                wsteth,
                b_e,
                b_w,
                min_leg,
                cap_e,
                cap_w,
                max_burnable_reth_wei,
                exchange_rate_wad,
                ekubo_per_crossed_tick_gas,
                wsteth_per_crossed_tick_gas,
                base_fee_wei,
            )?;
            consider(c)
        };

        eval_extra(min_leg, min_leg, ekubo, wsteth)?;
        eval_extra(cap_e, min_leg, ekubo, wsteth)?;
        eval_extra(min_leg, cap_w, ekubo, wsteth)?;
        if let Some(rem_from_e) = max_burnable_reth_wei.checked_sub(cap_e) {
            eval_extra(cap_e, cap_w.min(rem_from_e), ekubo, wsteth)?;
        }
        if let Some(rem_from_w) = max_burnable_reth_wei.checked_sub(cap_w) {
            eval_extra(cap_e.min(rem_from_w), cap_w, ekubo, wsteth)?;
        }
        for k_w in 0..=max_k {
            if ws_grid[k_w].is_some() {
                let q_w = q_by_k[k_w];
                if cap_e
                    .checked_add(q_w)
                    .is_some_and(|t| t <= max_burnable_reth_wei)
                {
                    eval_extra(cap_e, q_w, ekubo, wsteth)?;
                }
            }
        }
        for k_e in 0..=max_k {
            if ek_grid[k_e].is_some() {
                let q_e = q_by_k[k_e];
                if q_e
                    .checked_add(cap_w)
                    .is_some_and(|t| t <= max_burnable_reth_wei)
                {
                    eval_extra(q_e, cap_w, ekubo, wsteth)?;
                }
            }
        }
        if ekubo_single_opt.feasible && wsteth_single_opt.feasible {
            let pe = ekubo_single_opt.ekubo_reth_burned_wei.clamp(min_leg, cap_e);
            let pw = wsteth_single_opt
                .wsteth_reth_burned_wei
                .clamp(min_leg, cap_w);
            eval_extra(pe, min_leg, ekubo, wsteth)?;
            eval_extra(min_leg, pw, ekubo, wsteth)?;
            if pe
                .checked_add(pw)
                .is_some_and(|t| t <= max_burnable_reth_wei)
            {
                eval_extra(pe, pw, ekubo, wsteth)?;
            } else {
                if let Some(rem_e) = max_burnable_reth_wei.checked_sub(pe) {
                    eval_extra(pe, cap_w.min(rem_e), ekubo, wsteth)?;
                }
                if let Some(rem_w) = max_burnable_reth_wei.checked_sub(pw) {
                    eval_extra(cap_e.min(rem_w), pw, ekubo, wsteth)?;
                }
            }
        } else if ekubo_single_opt.feasible {
            let pe = ekubo_single_opt.ekubo_reth_burned_wei.clamp(min_leg, cap_e);
            eval_extra(pe, min_leg, ekubo, wsteth)?;
            if let Some(rem_e) = max_burnable_reth_wei.checked_sub(pe) {
                eval_extra(pe, cap_w.min(rem_e), ekubo, wsteth)?;
            }
        } else if wsteth_single_opt.feasible {
            let pw = wsteth_single_opt
                .wsteth_reth_burned_wei
                .clamp(min_leg, cap_w);
            eval_extra(min_leg, pw, ekubo, wsteth)?;
            if let Some(rem_w) = max_burnable_reth_wei.checked_sub(pw) {
                eval_extra(cap_e.min(rem_w), pw, ekubo, wsteth)?;
            }
        }

        let Some((mut best_alloc, mut best_rank)) = best else {
            return Ok(RawAllocation::infeasible("dual_split_no_feasible_pair"));
        };

        // 2. Stage 2: 2D coordinate & transfer refinement with exact floor boundary clamping.
        let mut delta = step
            .checked_shr(1)
            .ok_or(RethDualDeep2TxError::Overflow("floor_delta_init"))?
            .max(U256::ONE);
        let min_delta = div_u256_by_u64(surplus, BPS_SCALE)?.max(U256::ONE);

        for _ in 0..MAX_REFINE_ITERS {
            let cur_e = best_alloc.ekubo_reth_burned_wei;
            let cur_w = best_alloc.wsteth_reth_burned_wei;
            let (neighbors, n_len) = collect_dual_neighbors_stack(
                cur_e,
                cur_w,
                delta,
                min_dual_leg_reth_wei,
                cap_e,
                cap_w,
                max_burnable_reth_wei,
            );
            let mut improved = false;
            for &(n_e, n_w) in &neighbors[..n_len] {
                if n_e == cur_e && n_w == cur_w {
                    continue;
                }
                if let Some(cand) = eval_dual_pair(
                    ekubo,
                    wsteth,
                    n_e,
                    n_w,
                    min_leg,
                    cap_e,
                    cap_w,
                    max_burnable_reth_wei,
                    exchange_rate_wad,
                    ekubo_per_crossed_tick_gas,
                    wsteth_per_crossed_tick_gas,
                    base_fee_wei,
                )? {
                    let rank = alloc_rank(cand)?;
                    if rank > best_rank {
                        best_alloc = cand;
                        best_rank = rank;
                        improved = true;
                    }
                }
            }
            if improved {
                continue;
            }
            if delta <= min_delta {
                break;
            }
            let half = delta
                .checked_shr(1)
                .ok_or(RethDualDeep2TxError::Overflow("floor_delta_half"))?;
            delta = half.max(min_delta);
        }

        return Ok(best_alloc);
    }

    let step = div_u256_by_u64(max_burnable_reth_wei, grid_steps_u64)?.max(U256::ONE);
    let (quot_steps, _) = div_rem_u256(max_burnable_reth_wei, step)
        .ok_or(RethDualDeep2TxError::Overflow("max_k_div"))?;
    let max_k: usize = match quot_steps.to_u64() {
        Some(v) => usize::try_from(v).unwrap_or(grid_steps).min(grid_steps),
        None => grid_steps,
    };

    // Stack arrays sized by `MAX_SPLIT_GRID_STEPS + 1` (101) eliminate BTreeMap allocations
    // and precompute `q_by_k[k] = step * k` and `redeemed_by_k[k]` ONCE per surge!
    let mut q_by_k = [U256::ZERO; MAX_SPLIT_GRID_STEPS + 1];
    let mut redeemed_by_k = [U256::ZERO; MAX_SPLIT_GRID_STEPS + 1];
    let mut ek_grid: [Option<EkuboFilledQuote>; MAX_SPLIT_GRID_STEPS + 1] =
        [None; MAX_SPLIT_GRID_STEPS + 1];
    let mut ws_grid: [Option<WstethQuotedPoint>; MAX_SPLIT_GRID_STEPS + 1] =
        [None; MAX_SPLIT_GRID_STEPS + 1];

    let mut cur_q = U256::ZERO;
    for k in 1..=max_k {
        cur_q = cur_q
            .checked_add(step)
            .ok_or(RethDualDeep2TxError::Overflow("grid_step_acc"))?;
        q_by_k[k] = cur_q;
        if cur_q <= max_burnable_reth_wei {
            redeemed_by_k[k] = eth_redeemed_for_reth(cur_q, exchange_rate_wad)?;
        }
        if k < max_k {
            if cur_q <= cap_e {
                ek_grid[k] = ekubo.quote_filled(cur_q)?;
            }
            if cur_q <= cap_w {
                ws_grid[k] = wsteth.quote_exact_out(cur_q)?;
            }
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

    // 1. Exact 2D grid scan over `k_e + k_w <= max_k` with O(1) precomputed `redeemed_by_k`.
    let mut best_grid_pair: Option<(U256, U256)> = None;
    let mut best_grid_rank: Option<AllocRank> = None;
    for k_e in 1..max_k {
        let Some(eq) = ek_grid[k_e] else {
            continue;
        };
        let q_e = q_by_k[k_e];
        let max_kw = max_k - k_e;
        for k_w in 1..=max_kw {
            let Some(wq) = ws_grid[k_w] else {
                continue;
            };
            let k_tot = k_e + k_w;
            let total_q = q_by_k[k_tot];
            if total_q > max_burnable_reth_wei {
                break;
            }
            let redeemed = redeemed_by_k[k_tot];
            let total_in = eq
                .eth_in_wei
                .checked_add(wq.eth_in_wei)
                .ok_or(RethDualDeep2TxError::Overflow("grid_total_in"))?;
            let gross = SignedU512::from_u256_diff(redeemed, total_in);
            let objective = checked_objective_wei(
                gross,
                eq.ticks_crossed,
                ekubo_per_crossed_tick_gas,
                wq.total_ticks_crossed,
                wsteth_per_crossed_tick_gas,
                base_fee_wei,
            )?;
            let rank = AllocRank {
                objective_wei: objective,
                total_reth_burned_wei: total_q,
                ekubo_reth_burned_wei: q_e,
            };
            if best_grid_rank.is_none_or(|br| rank > br) {
                best_grid_rank = Some(rank);
                best_grid_pair = Some((q_e, q_by_k[k_w]));
            }
        }
    }
    if let Some((q_e, q_w)) = best_grid_pair {
        let cand = eval_dual_pair(
            ekubo,
            wsteth,
            q_e,
            q_w,
            min_leg,
            cap_e,
            cap_w,
            max_burnable_reth_wei,
            exchange_rate_wad,
            ekubo_per_crossed_tick_gas,
            wsteth_per_crossed_tick_gas,
            base_fee_wei,
        )?;
        consider(cand)?;
    }

    // 2. Exact greedy marginal water-fill along grid steps.
    let two_step = step
        .checked_add(step)
        .ok_or(RethDualDeep2TxError::Overflow("two_step"))?;
    if ek_grid[1].is_some() && ws_grid[1].is_some() && two_step <= max_burnable_reth_wei {
        let mut k_e: usize = 1;
        let mut k_w: usize = 1;
        let init_cand = eval_dual_pair(
            ekubo,
            wsteth,
            step,
            step,
            min_leg,
            cap_e,
            cap_w,
            max_burnable_reth_wei,
            exchange_rate_wad,
            ekubo_per_crossed_tick_gas,
            wsteth_per_crossed_tick_gas,
            base_fee_wei,
        )?;
        consider(init_cand)?;

        while k_e + k_w < max_k {
            let next_e = ek_grid[k_e + 1];
            let next_w = ws_grid[k_w + 1];
            if next_e.is_none() && next_w.is_none() {
                break;
            }
            let mc_e = match (next_e, ek_grid[k_e]) {
                (Some(nv), Some(cv)) => {
                    let c_next = checked_effective_leg_cost_u512(
                        nv.eth_in_wei,
                        nv.ticks_crossed,
                        ekubo_per_crossed_tick_gas,
                        base_fee_wei,
                    )?;
                    let c_cur = checked_effective_leg_cost_u512(
                        cv.eth_in_wei,
                        cv.ticks_crossed,
                        ekubo_per_crossed_tick_gas,
                        base_fee_wei,
                    )?;
                    Some(SignedU512::from_u512_diff(c_next, c_cur))
                }
                _ => None,
            };
            let mc_w = match (next_w, ws_grid[k_w]) {
                (Some(nv), Some(cv)) => {
                    let c_next = checked_effective_leg_cost_u512(
                        nv.eth_in_wei,
                        nv.total_ticks_crossed,
                        wsteth_per_crossed_tick_gas,
                        base_fee_wei,
                    )?;
                    let c_cur = checked_effective_leg_cost_u512(
                        cv.eth_in_wei,
                        cv.total_ticks_crossed,
                        wsteth_per_crossed_tick_gas,
                        base_fee_wei,
                    )?;
                    Some(SignedU512::from_u512_diff(c_next, c_cur))
                }
                _ => None,
            };
            let k_tot = k_e + k_w;
            let next_tot = q_by_k[k_tot + 1];
            if next_tot > max_burnable_reth_wei {
                break;
            }
            let mv = SignedU512::from_u256_diff(redeemed_by_k[k_tot + 1], redeemed_by_k[k_tot]);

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
            let cand = eval_dual_pair(
                ekubo,
                wsteth,
                q_by_k[k_e],
                q_by_k[k_w],
                min_leg,
                cap_e,
                cap_w,
                max_burnable_reth_wei,
                exchange_rate_wad,
                ekubo_per_crossed_tick_gas,
                wsteth_per_crossed_tick_gas,
                base_fee_wei,
            )?;
            consider(cand)?;
        }

        let tot_wf = q_by_k[k_e + k_w];
        if let Some(rem) = max_burnable_reth_wei.checked_sub(tot_wf)
            && !rem.is_zero()
        {
            let base_e = q_by_k[k_e];
            let base_w = q_by_k[k_w];
            if let Some(e_plus) = base_e.checked_add(rem) {
                let c = eval_dual_pair(
                    ekubo,
                    wsteth,
                    e_plus,
                    base_w,
                    min_leg,
                    cap_e,
                    cap_w,
                    max_burnable_reth_wei,
                    exchange_rate_wad,
                    ekubo_per_crossed_tick_gas,
                    wsteth_per_crossed_tick_gas,
                    base_fee_wei,
                )?;
                consider(c)?;
            }
            if let Some(w_plus) = base_w.checked_add(rem) {
                let c = eval_dual_pair(
                    ekubo,
                    wsteth,
                    base_e,
                    w_plus,
                    min_leg,
                    cap_e,
                    cap_w,
                    max_burnable_reth_wei,
                    exchange_rate_wad,
                    ekubo_per_crossed_tick_gas,
                    wsteth_per_crossed_tick_gas,
                    base_fee_wei,
                )?;
                consider(c)?;
            }
        }
    }

    // 3. Capacity boundary & single-venue peak seed pairs.
    let mut eval_extra = |b_e: U256,
                          b_w: U256,
                          ekubo: &mut EkuboDirectOracle,
                          wsteth: &mut WstethTwoHopOracle|
     -> Result<(), RethDualDeep2TxError> {
        let c = eval_dual_pair(
            ekubo,
            wsteth,
            b_e,
            b_w,
            min_leg,
            cap_e,
            cap_w,
            max_burnable_reth_wei,
            exchange_rate_wad,
            ekubo_per_crossed_tick_gas,
            wsteth_per_crossed_tick_gas,
            base_fee_wei,
        )?;
        consider(c)
    };

    if let Some(rem_from_e) = max_burnable_reth_wei.checked_sub(cap_e) {
        eval_extra(cap_e, cap_w.min(rem_from_e), ekubo, wsteth)?;
    }
    if let Some(rem_from_w) = max_burnable_reth_wei.checked_sub(cap_w) {
        eval_extra(cap_e.min(rem_from_w), cap_w, ekubo, wsteth)?;
    }
    for k_w in 1..max_k {
        if ws_grid[k_w].is_some() {
            let q_w = q_by_k[k_w];
            if cap_e
                .checked_add(q_w)
                .is_some_and(|t| t <= max_burnable_reth_wei)
            {
                eval_extra(cap_e, q_w, ekubo, wsteth)?;
            }
        }
    }
    for k_e in 1..max_k {
        if ek_grid[k_e].is_some() {
            let q_e = q_by_k[k_e];
            if q_e
                .checked_add(cap_w)
                .is_some_and(|t| t <= max_burnable_reth_wei)
            {
                eval_extra(q_e, cap_w, ekubo, wsteth)?;
            }
        }
    }
    if ekubo_single_opt.feasible && wsteth_single_opt.feasible {
        let pe = cap_e.min(ekubo_single_opt.ekubo_reth_burned_wei);
        let pw = cap_w.min(wsteth_single_opt.wsteth_reth_burned_wei);
        if pe
            .checked_add(pw)
            .is_some_and(|t| t <= max_burnable_reth_wei)
        {
            eval_extra(pe, pw, ekubo, wsteth)?;
        } else {
            if let Some(rem_e) = max_burnable_reth_wei.checked_sub(pe) {
                eval_extra(pe, cap_w.min(rem_e), ekubo, wsteth)?;
            }
            if let Some(rem_w) = max_burnable_reth_wei.checked_sub(pw) {
                eval_extra(cap_e.min(rem_w), pw, ekubo, wsteth)?;
            }
        }
    } else if ekubo_single_opt.feasible {
        let pe = cap_e.min(ekubo_single_opt.ekubo_reth_burned_wei);
        if let Some(rem_e) = max_burnable_reth_wei.checked_sub(pe) {
            eval_extra(pe, cap_w.min(rem_e), ekubo, wsteth)?;
        }
    } else if wsteth_single_opt.feasible {
        let pw = cap_w.min(wsteth_single_opt.wsteth_reth_burned_wei);
        if let Some(rem_w) = max_burnable_reth_wei.checked_sub(pw) {
            eval_extra(cap_e.min(rem_w), pw, ekubo, wsteth)?;
        }
    }

    let Some((mut best_alloc, mut best_rank)) = best else {
        return Ok(RawAllocation::infeasible("dual_split_no_feasible_pair"));
    };

    // 4. Stage 2: 2D coordinate & transfer refinement (zero heap allocations).
    let mut delta = step
        .checked_shr(1)
        .ok_or(RethDualDeep2TxError::Overflow("delta_init"))?
        .max(U256::ONE);
    let min_delta = div_u256_by_u64(max_burnable_reth_wei, BPS_SCALE)?.max(U256::ONE);

    for _ in 0..MAX_REFINE_ITERS {
        let cur_e = best_alloc.ekubo_reth_burned_wei;
        let cur_w = best_alloc.wsteth_reth_burned_wei;
        let (neighbors, n_len) = collect_dual_neighbors_stack(
            cur_e,
            cur_w,
            delta,
            U256::ZERO,
            cap_e,
            cap_w,
            max_burnable_reth_wei,
        );
        let mut improved = false;
        for &(n_e, n_w) in &neighbors[..n_len] {
            if n_e == cur_e && n_w == cur_w {
                continue;
            }
            if let Some(cand) = eval_dual_pair(
                ekubo,
                wsteth,
                n_e,
                n_w,
                min_leg,
                cap_e,
                cap_w,
                max_burnable_reth_wei,
                exchange_rate_wad,
                ekubo_per_crossed_tick_gas,
                wsteth_per_crossed_tick_gas,
                base_fee_wei,
            )? {
                let rank = alloc_rank(cand)?;
                if rank > best_rank {
                    best_alloc = cand;
                    best_rank = rank;
                    improved = true;
                }
            }
        }
        if improved {
            continue;
        }
        if delta <= min_delta {
            break;
        }
        let half = delta
            .checked_shr(1)
            .ok_or(RethDualDeep2TxError::Overflow("delta_half"))?;
        delta = half.max(min_delta);
    }

    Ok(best_alloc)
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
    let ek_bps = mul_div_down_fast(ekubo_reth, U256::from_u64(BPS_SCALE), total)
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

/// Base-fee-invariant fields pre-formatted ONCE per `(surge, strategy)` and reused across base fees.
struct StrategyBaseTemplate {
    strategy: &'static str,
    counterfactual_only: bool,
    deployable_today: bool,
    tx_count: u8,
    gas_used: u64,
    alloc: RawAllocation,
    include_wsteth_ticks: bool,
    capacity_utilization_bps: u64,
    ekubo_share_bps: u64,
    wsteth_share_bps: u64,
    breakeven_base_fee_wei: String,
    ekubo_eth_in_wei: String,
    ekubo_reth_burned_wei: String,
    eth_redeemed_wei: String,
    gross_profit_wei: String,
    total_eth_in_wei: String,
    total_reth_burned_wei: String,
    wsteth_eth_in_wei: String,
    wsteth_intermediate_wei: Option<String>,
    wsteth_reth_burned_wei: String,
}

impl StrategyBaseTemplate {
    fn new(
        strategy: &'static str,
        alloc: RawAllocation,
        max_burnable_reth_wei: U256,
        gas_used: u64,
        min_net_profit_wei: U256,
        include_wsteth_ticks: bool,
    ) -> Result<Self, RethDualDeep2TxError> {
        let counterfactual_only = strategy == STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL;
        let deployable_today = !counterfactual_only;
        let tx_count: u8 = if strategy == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX {
            2
        } else {
            1
        };
        let total_reth = alloc.total_reth_burned_wei()?;
        let total_eth_in = alloc.total_eth_in_wei()?;
        let (ek_bps, ws_bps, util_bps) = if alloc.feasible {
            let (ek_b, ws_b) =
                compute_shares_bps(alloc.ekubo_reth_burned_wei, alloc.wsteth_reth_burned_wei)?;
            let util =
                mul_div_down_fast(total_reth, U256::from_u64(BPS_SCALE), max_burnable_reth_wei)
                    .and_then(U256::to_u64)
                    .ok_or(RethDualDeep2TxError::Overflow("capacity_utilization_bps"))?;
            (ek_b, ws_b, util)
        } else {
            (0, 0, 0)
        };
        let breakeven_bf = compute_breakeven_base_fee_wei(
            alloc.feasible,
            alloc.gross_profit_wei,
            gas_used,
            min_net_profit_wei,
        )?;
        Ok(Self {
            strategy,
            counterfactual_only,
            deployable_today,
            tx_count,
            gas_used,
            alloc,
            include_wsteth_ticks,
            capacity_utilization_bps: util_bps,
            ekubo_share_bps: ek_bps,
            wsteth_share_bps: ws_bps,
            breakeven_base_fee_wei: u512_to_dec_string(breakeven_bf),
            ekubo_eth_in_wei: u256_to_dec_string_fast(alloc.ekubo_eth_in_wei),
            ekubo_reth_burned_wei: u256_to_dec_string_fast(alloc.ekubo_reth_burned_wei),
            eth_redeemed_wei: u256_to_dec_string_fast(alloc.eth_redeemed_wei),
            gross_profit_wei: signed_u512_to_dec_string(alloc.gross_profit_wei),
            total_eth_in_wei: u256_to_dec_string_fast(total_eth_in),
            total_reth_burned_wei: u256_to_dec_string_fast(total_reth),
            wsteth_eth_in_wei: u256_to_dec_string_fast(alloc.wsteth_eth_in_wei),
            wsteth_intermediate_wei: alloc.wsteth_intermediate_wei.map(u256_to_dec_string_fast),
            wsteth_reth_burned_wei: u256_to_dec_string_fast(alloc.wsteth_reth_burned_wei),
        })
    }

    fn instantiate(
        &self,
        base_fee_wei: U256,
        bribe_share_bps: u64,
        min_net_profit_wei: U256,
    ) -> Result<BuiltStrategy, RethDualDeep2TxError> {
        let gas_cost_wei = mul_u256_to_u512_fast(U256::from_u64(self.gas_used), base_fee_wei);
        let (net_profit_wei, profitable) = if self.alloc.feasible {
            let net = self
                .alloc
                .gross_profit_wei
                .checked_sub_u512(gas_cost_wei)
                .ok_or(RethDualDeep2TxError::Overflow("net_profit_wei"))?;
            let prof = net >= SignedU512::from_u256(min_net_profit_wei);
            (net, prof)
        } else {
            (SignedU512::new(true, gas_cost_wei), false)
        };
        let max_bribe = compute_policy_max_bribe_wei(
            profitable,
            net_profit_wei,
            bribe_share_bps,
            min_net_profit_wei,
        )?;
        let dto = StrategyEvaluation {
            breakeven_base_fee_wei: self.breakeven_base_fee_wei.clone(),
            capacity_utilization_bps: self.capacity_utilization_bps,
            counterfactual_only: self.counterfactual_only,
            deployable_today: self.deployable_today,
            ekubo_eth_in_wei: self.ekubo_eth_in_wei.clone(),
            ekubo_reth_burned_wei: self.ekubo_reth_burned_wei.clone(),
            ekubo_share_bps: self.ekubo_share_bps,
            ekubo_ticks_crossed: self.alloc.ekubo_ticks_crossed,
            eth_redeemed_wei: self.eth_redeemed_wei.clone(),
            feasible: self.alloc.feasible,
            gas_cost_wei: u512_to_dec_string(gas_cost_wei),
            gas_used: self.gas_used,
            gross_profit_wei: self.gross_profit_wei.clone(),
            infeasible_reason: self.alloc.infeasible_reason,
            net_profit_wei: signed_u512_to_dec_string(net_profit_wei),
            policy_max_bribe_wei: u512_to_dec_string(max_bribe),
            profitable,
            strategy: self.strategy,
            total_eth_in_wei: self.total_eth_in_wei.clone(),
            total_reth_burned_wei: self.total_reth_burned_wei.clone(),
            tx_count: self.tx_count,
            wsteth_eth_in_wei: self.wsteth_eth_in_wei.clone(),
            wsteth_intermediate_wei: self.wsteth_intermediate_wei.clone(),
            wsteth_leg2_venue: self.alloc.wsteth_leg2_venue,
            wsteth_reth_burned_wei: self.wsteth_reth_burned_wei.clone(),
            wsteth_share_bps: self.wsteth_share_bps,
            wsteth_ticks_crossed: self
                .include_wsteth_ticks
                .then_some(self.alloc.wsteth_ticks_crossed),
        };
        Ok(BuiltStrategy {
            dto,
            gas_cost_wei,
            net_profit_wei,
            policy_max_bribe_wei: max_bribe,
        })
    }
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

struct ComputedDualDeep2Tx {
    capacity_diagnostics: CapacityDiagnostics,
    parameters: DualDeep2TxParameters,
    per_surge_results: Vec<SurgeResult>,
    summary: DualDeep2TxSummary,
}

fn compute_reth_dual_deep_2tx(
    req: &RethDualDeep2TxRequest,
) -> Result<ComputedDualDeep2Tx, RethDualDeep2TxError> {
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
    if req.ekubo_per_crossed_tick_gas > MAX_PER_CROSSED_TICK_GAS {
        return Err(RethDualDeep2TxError::InvalidInput(format!(
            "ekubo_per_crossed_tick_gas must be in 0..={MAX_PER_CROSSED_TICK_GAS}, got {}",
            req.ekubo_per_crossed_tick_gas
        )));
    }
    if req.wsteth_per_crossed_tick_gas > MAX_PER_CROSSED_TICK_GAS {
        return Err(RethDualDeep2TxError::InvalidInput(format!(
            "wsteth_per_crossed_tick_gas must be in 0..={MAX_PER_CROSSED_TICK_GAS}, got {}",
            req.wsteth_per_crossed_tick_gas
        )));
    }
    if req.min_dual_leg_reth_wei > MAX_MIN_DUAL_LEG_RETH_WEI {
        return Err(RethDualDeep2TxError::InvalidInput(format!(
            "min_dual_leg_reth_wei must be in 0..={}, got {}",
            u256_to_dec_string_fast(MAX_MIN_DUAL_LEG_RETH_WEI),
            u256_to_dec_string_fast(req.min_dual_leg_reth_wei)
        )));
    }
    let dynamic_tick_gas =
        req.ekubo_per_crossed_tick_gas > 0 || req.wsteth_per_crossed_tick_gas > 0;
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
        let max_b = mul_div_down_fast(dep, WAD_U256, req.exchange_rate_wad)
            .ok_or(RethDualDeep2TxError::Overflow("max_burnable_reth_wei"))?;
        if max_b.is_zero() {
            return Err(RethDualDeep2TxError::InvalidInput(format!(
                "surge deposit {} yields 0 max_burnable_reth_wei at rate {}",
                u256_to_dec_string_fast(dep),
                u256_to_dec_string_fast(req.exchange_rate_wad)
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

    // 2. Pre-parse & pre-segment BOTH venues ONCE into zero-alloc RAM steppers + caches.
    let mut ekubo_oracle = EkuboDirectOracle::new(&req.ekubo_direct_pool, &req.ekubo_direct_ticks)?;
    let mut wsteth_oracle = WstethTwoHopOracle::new(
        &req.ekubo_eth_wsteth_pool,
        &req.ekubo_eth_wsteth_ticks,
        &req.univ4_wsteth_reth_pools,
        &req.univ4_wsteth_reth_ticks_by_pool,
        req.max_ticks_per_pool,
    )?;

    let ekubo_max_fillable = ekubo_oracle.max_fillable_up_to(max_global_burnable)?;
    let wsteth_max_fillable = wsteth_oracle.max_fillable_up_to(max_global_burnable)?;
    let combined_max_fillable = ekubo_max_fillable
        .to_u512()
        .checked_add(wsteth_max_fillable.to_u512())
        .ok_or(RethDualDeep2TxError::Overflow("combined_max_fillable"))?;

    // 3. Optimize every surge directly against the pre-parsed zero-alloc oracles + RAM caches.
    let fee_strings: Vec<String> = sorted_fees
        .iter()
        .map(|&f| u256_to_dec_string_fast(f))
        .collect();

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
        let dep_str = u256_to_dec_string_fast(dep_wei);
        let static_templates = if !dynamic_tick_gas {
            let ek_opt = optimize_ekubo_single(
                &mut ekubo_oracle,
                max_burn,
                ekubo_max_fillable,
                req.exchange_rate_wad,
                req.split_grid_steps,
                0,
                U256::ZERO,
            )?;
            let ws_opt = optimize_wsteth_single(
                &mut wsteth_oracle,
                max_burn,
                wsteth_max_fillable,
                req.exchange_rate_wad,
                req.split_grid_steps,
                0,
                U256::ZERO,
            )?;
            let dual_opt = optimize_dual_disjoint_split(
                &mut ekubo_oracle,
                &mut wsteth_oracle,
                max_burn,
                ekubo_max_fillable,
                wsteth_max_fillable,
                ek_opt,
                ws_opt,
                req.exchange_rate_wad,
                req.split_grid_steps,
                0,
                0,
                U256::ZERO,
                req.min_dual_leg_reth_wei,
            )?;
            Some((
                StrategyBaseTemplate::new(
                    STRATEGY_EKUBO_DIRECT_ONLY,
                    ek_opt,
                    max_burn,
                    req.ekubo_0d_gas,
                    req.min_net_profit_wei,
                    false,
                )?,
                StrategyBaseTemplate::new(
                    STRATEGY_WSTETH_TWO_HOP_ONLY,
                    ws_opt,
                    max_burn,
                    req.wsteth_two_hop_0d_gas,
                    req.min_net_profit_wei,
                    false,
                )?,
                StrategyBaseTemplate::new(
                    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
                    dual_opt,
                    max_burn,
                    sequential_2tx_gas,
                    req.min_net_profit_wei,
                    false,
                )?,
                StrategyBaseTemplate::new(
                    STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL,
                    dual_opt,
                    max_burn,
                    req.atomic_1tx_counterfactual_gas,
                    req.min_net_profit_wei,
                    false,
                )?,
                dual_opt.feasible,
            ))
        } else {
            None
        };

        let ek_opt_const = if dynamic_tick_gas && req.ekubo_per_crossed_tick_gas == 0 {
            Some(optimize_ekubo_single(
                &mut ekubo_oracle,
                max_burn,
                ekubo_max_fillable,
                req.exchange_rate_wad,
                req.split_grid_steps,
                0,
                U256::ZERO,
            )?)
        } else {
            None
        };
        let ws_opt_const = if dynamic_tick_gas && req.wsteth_per_crossed_tick_gas == 0 {
            Some(optimize_wsteth_single(
                &mut wsteth_oracle,
                max_burn,
                wsteth_max_fillable,
                req.exchange_rate_wad,
                req.split_grid_steps,
                0,
                U256::ZERO,
            )?)
        } else {
            None
        };

        let mut regimes: Vec<RegimeResult> = Vec::with_capacity(sorted_fees.len());
        for (&fee, bf_str) in sorted_fees.iter().zip(fee_strings.iter()) {
            total_cells += 1;

            let (s_ek, s_ws, s_2tx, s_1tx, dual_feasible) =
                if let Some((ref tmpl_ek, ref tmpl_ws, ref tmpl_2tx, ref tmpl_1tx, d_feas)) =
                    static_templates
                {
                    (
                        tmpl_ek.instantiate(fee, req.bribe_share_bps, req.min_net_profit_wei)?,
                        tmpl_ws.instantiate(fee, req.bribe_share_bps, req.min_net_profit_wei)?,
                        tmpl_2tx.instantiate(fee, req.bribe_share_bps, req.min_net_profit_wei)?,
                        tmpl_1tx.instantiate(fee, req.bribe_share_bps, req.min_net_profit_wei)?,
                        d_feas,
                    )
                } else {
                    let ek_opt = match ek_opt_const {
                        Some(fixed) => fixed,
                        None => optimize_ekubo_single(
                            &mut ekubo_oracle,
                            max_burn,
                            ekubo_max_fillable,
                            req.exchange_rate_wad,
                            req.split_grid_steps,
                            req.ekubo_per_crossed_tick_gas,
                            fee,
                        )?,
                    };
                    let ws_opt = match ws_opt_const {
                        Some(fixed) => fixed,
                        None => optimize_wsteth_single(
                            &mut wsteth_oracle,
                            max_burn,
                            wsteth_max_fillable,
                            req.exchange_rate_wad,
                            req.split_grid_steps,
                            req.wsteth_per_crossed_tick_gas,
                            fee,
                        )?,
                    };
                    let dual_opt = optimize_dual_disjoint_split(
                        &mut ekubo_oracle,
                        &mut wsteth_oracle,
                        max_burn,
                        ekubo_max_fillable,
                        wsteth_max_fillable,
                        ek_opt,
                        ws_opt,
                        req.exchange_rate_wad,
                        req.split_grid_steps,
                        req.ekubo_per_crossed_tick_gas,
                        req.wsteth_per_crossed_tick_gas,
                        fee,
                        req.min_dual_leg_reth_wei,
                    )?;
                    let ek_eff_gas = checked_effective_gas(
                        req.ekubo_0d_gas,
                        ek_opt.ekubo_ticks_crossed,
                        req.ekubo_per_crossed_tick_gas,
                        0,
                        0,
                    )?;
                    let ws_eff_gas = checked_effective_gas(
                        req.wsteth_two_hop_0d_gas,
                        0,
                        0,
                        ws_opt.wsteth_ticks_crossed,
                        req.wsteth_per_crossed_tick_gas,
                    )?;
                    let dual_2tx_eff_gas = checked_effective_gas(
                        sequential_2tx_gas,
                        dual_opt.ekubo_ticks_crossed,
                        req.ekubo_per_crossed_tick_gas,
                        dual_opt.wsteth_ticks_crossed,
                        req.wsteth_per_crossed_tick_gas,
                    )?;
                    let dual_1tx_eff_gas = checked_effective_gas(
                        req.atomic_1tx_counterfactual_gas,
                        dual_opt.ekubo_ticks_crossed,
                        req.ekubo_per_crossed_tick_gas,
                        dual_opt.wsteth_ticks_crossed,
                        req.wsteth_per_crossed_tick_gas,
                    )?;
                    let t_ek = StrategyBaseTemplate::new(
                        STRATEGY_EKUBO_DIRECT_ONLY,
                        ek_opt,
                        max_burn,
                        ek_eff_gas,
                        req.min_net_profit_wei,
                        true,
                    )?;
                    let t_ws = StrategyBaseTemplate::new(
                        STRATEGY_WSTETH_TWO_HOP_ONLY,
                        ws_opt,
                        max_burn,
                        ws_eff_gas,
                        req.min_net_profit_wei,
                        true,
                    )?;
                    let t_2tx = StrategyBaseTemplate::new(
                        STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
                        dual_opt,
                        max_burn,
                        dual_2tx_eff_gas,
                        req.min_net_profit_wei,
                        true,
                    )?;
                    let t_1tx = StrategyBaseTemplate::new(
                        STRATEGY_DUAL_DEEP_ATOMIC_1TX_COUNTERFACTUAL,
                        dual_opt,
                        max_burn,
                        dual_1tx_eff_gas,
                        req.min_net_profit_wei,
                        true,
                    )?;
                    (
                        t_ek.instantiate(fee, req.bribe_share_bps, req.min_net_profit_wei)?,
                        t_ws.instantiate(fee, req.bribe_share_bps, req.min_net_profit_wei)?,
                        t_2tx.instantiate(fee, req.bribe_share_bps, req.min_net_profit_wei)?,
                        t_1tx.instantiate(fee, req.bribe_share_bps, req.min_net_profit_wei)?,
                        dual_opt.feasible,
                    )
                };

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
            let gas_savings_1tx = if dual_feasible {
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
            max_burnable_reth_wei: u256_to_dec_string_fast(max_burn),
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
        ekubo_per_crossed_tick_gas: dynamic_tick_gas.then_some(req.ekubo_per_crossed_tick_gas),
        exchange_rate_wad: u256_to_dec_string_fast(req.exchange_rate_wad),
        max_ticks_per_pool: req.max_ticks_per_pool,
        min_dual_leg_reth_wei: (!req.min_dual_leg_reth_wei.is_zero())
            .then(|| u256_to_dec_string_fast(req.min_dual_leg_reth_wei)),
        min_net_profit_wei: u256_to_dec_string_fast(req.min_net_profit_wei),
        recommend_1tx_savings_threshold_wei: u256_to_dec_string_fast(
            req.recommend_1tx_savings_threshold_wei,
        ),
        sequential_2tx_gas,
        split_grid_steps: req.split_grid_steps,
        surge_deposits_eth_wei: sorted_surges
            .iter()
            .map(|&s| u256_to_dec_string_fast(s))
            .collect(),
        wsteth_per_crossed_tick_gas: dynamic_tick_gas.then_some(req.wsteth_per_crossed_tick_gas),
        wsteth_two_hop_0d_gas: req.wsteth_two_hop_0d_gas,
    };

    let capacity_diagnostics = CapacityDiagnostics {
        combined_disjoint_max_fillable_reth_wei: u512_to_dec_string(combined_max_fillable),
        ekubo_direct_max_fillable_reth_wei: u256_to_dec_string_fast(ekubo_max_fillable),
        max_surge_burnable_reth_wei: u256_to_dec_string_fast(max_global_burnable),
        max_surge_deposit_eth_wei: u256_to_dec_string_fast(max_surge_deposit),
        wsteth_two_hop_max_fillable_reth_wei: u256_to_dec_string_fast(wsteth_max_fillable),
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
        recommend_1tx_savings_threshold_wei: u256_to_dec_string_fast(
            req.recommend_1tx_savings_threshold_wei,
        ),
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

    Ok(ComputedDualDeep2Tx {
        capacity_diagnostics,
        parameters,
        per_surge_results,
        summary,
    })
}

fn serialize_and_seal_canonical(
    computed: &ComputedDualDeep2Tx,
) -> Result<(String, String, String), RethDualDeep2TxError> {
    let prefix = RethDualDeep2TxCanonicalPrefix {
        capacity_diagnostics: &computed.capacity_diagnostics,
        counts_toward_direct_5bps_gate: false,
        execution_eligible: false,
        parameters: &computed.parameters,
        per_surge_results: &computed.per_surge_results,
        promotion_evaluated: false,
        release_permitted: false,
    };
    let suffix = RethDualDeep2TxCanonicalSuffix {
        schema: RETH_DUAL_DEEP_2TX_SCHEMA,
        shadow_only: true,
        summary: &computed.summary,
    };
    let prefix_json = serde_json::to_string(&prefix)
        .map_err(|e| RethDualDeep2TxError::Serialization(e.to_string()))?;
    let suffix_json = serde_json::to_string(&suffix)
        .map_err(|e| RethDualDeep2TxError::Serialization(e.to_string()))?;
    let prefix_open = prefix_json.strip_suffix('}').ok_or_else(|| {
        RethDualDeep2TxError::Serialization(String::from("canonical prefix missing closing brace"))
    })?;
    let suffix_tail = suffix_json.strip_prefix('{').ok_or_else(|| {
        RethDualDeep2TxError::Serialization(String::from("canonical suffix missing opening brace"))
    })?;

    let mut hasher = Sha256::new();
    hasher.update(prefix_open.as_bytes());
    hasher.update(b",");
    hasher.update(suffix_tail.as_bytes());
    let result_sha256 = hex::encode(hasher.finalize());
    Ok((prefix_json, suffix_json, result_sha256))
}

/// Evaluate all `(surge × base_fee)` cells for disjoint dual-deep whale splits
/// (`explicit_pool_snapshot` mode) in ONE pure checked-integer Rust call.
pub fn evaluate_reth_dual_deep_2tx(
    req: RethDualDeep2TxRequest,
) -> Result<RethDualDeep2TxResponse, RethDualDeep2TxError> {
    let computed = compute_reth_dual_deep_2tx(&req)?;
    let (_, _, result_sha256) = serialize_and_seal_canonical(&computed)?;

    Ok(RethDualDeep2TxResponse {
        capacity_diagnostics: computed.capacity_diagnostics,
        counts_toward_direct_5bps_gate: false,
        execution_eligible: false,
        parameters: computed.parameters,
        per_surge_results: computed.per_surge_results,
        promotion_evaluated: false,
        release_permitted: false,
        result_sha256,
        schema: RETH_DUAL_DEEP_2TX_SCHEMA,
        shadow_only: true,
        summary: computed.summary,
    })
}

/// Wire JSON entrypoint invoked by `oasis_evaluate_reth_dual_deep_2tx_json`.
///
/// Uses single-pass canonical JSON assembly so the response payload is serialized ONCE for both
/// SHA-256 sealing and FFI output (byte-for-byte identical to serializing `RethDualDeep2TxResponse`).
pub fn evaluate_reth_dual_deep_2tx_wire_json(raw: &str) -> Result<String, RethDualDeep2TxError> {
    let req: RethDualDeep2TxRequest =
        serde_json::from_str(raw).map_err(|e| RethDualDeep2TxError::InvalidInput(e.to_string()))?;
    let computed = compute_reth_dual_deep_2tx(&req)?;
    let (prefix_json, suffix_json, result_sha256) = serialize_and_seal_canonical(&computed)?;
    let prefix_open = prefix_json.strip_suffix('}').ok_or_else(|| {
        RethDualDeep2TxError::Serialization(String::from("canonical prefix missing closing brace"))
    })?;
    let suffix_tail = suffix_json.strip_prefix('{').ok_or_else(|| {
        RethDualDeep2TxError::Serialization(String::from("canonical suffix missing opening brace"))
    })?;

    let mut out = String::with_capacity(prefix_open.len() + suffix_tail.len() + 128);
    out.push_str(r#"{"ok":true,"result":"#);
    out.push_str(prefix_open);
    out.push_str(r#","result_sha256":""#);
    out.push_str(&result_sha256);
    out.push_str(r#"","#);
    out.push_str(suffix_tail);
    out.push('}');
    Ok(out)
}

// --------------------------------------------------------------------------- unit tests

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cl_depth::{
        EKUBO_ETH_RETH_FEE_U64, ekubo_tick_to_fixed_sqrt_ratio_x128, ekubo_to_fixed_x128,
        encode_ekubo_pool_state_word,
    };
    use crate::cl_multitick::{
        ClSplitLadderRequest, optimize_cl_split_ladder, quote_pool_multitick_exact_out,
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
            ekubo_per_crossed_tick_gas: DEFAULT_EKUBO_PER_CROSSED_TICK_GAS,
            wsteth_per_crossed_tick_gas: DEFAULT_WSTETH_PER_CROSSED_TICK_GAS,
            bribe_share_bps: DEFAULT_BRIBE_SHARE_BPS,
            split_grid_steps: DEFAULT_SPLIT_GRID_STEPS,
            min_net_profit_wei: U256::from_u64(DEFAULT_MIN_NET_PROFIT_WEI),
            min_dual_leg_reth_wei: DEFAULT_MIN_DUAL_LEG_RETH_WEI,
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
        let req = sample_request(true);
        let resp = evaluate_reth_dual_deep_2tx(req.clone()).unwrap();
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

        // Verify single-pass wire JSON assembly is byte-for-byte identical to standard serialization.
        #[derive(Serialize)]
        struct WireOkRef<'a> {
            ok: bool,
            result: &'a RethDualDeep2TxResponse,
        }
        let expected_wire = serde_json::to_string(&WireOkRef {
            ok: true,
            result: &resp,
        })
        .unwrap();
        let computed = compute_reth_dual_deep_2tx(&req).unwrap();
        let (prefix_json, suffix_json, sha) = serialize_and_seal_canonical(&computed).unwrap();
        let mut single_pass_wire = String::new();
        single_pass_wire.push_str(r#"{"ok":true,"result":"#);
        single_pass_wire.push_str(prefix_json.strip_suffix('}').unwrap());
        single_pass_wire.push_str(r#","result_sha256":""#);
        single_pass_wire.push_str(&sha);
        single_pass_wire.push_str(r#"","#);
        single_pass_wire.push_str(suffix_json.strip_prefix('{').unwrap());
        single_pass_wire.push('}');
        assert_eq!(single_pass_wire, expected_wire);

        // Verify deterministic repeatability & surge/base_fee sorting invariance.
        let mut req_unsorted = sample_request(true);
        req_unsorted.surge_deposits_eth_wei.reverse();
        req_unsorted.base_fees_wei.reverse();
        let resp2 = evaluate_reth_dual_deep_2tx(req_unsorted).unwrap();
        assert_eq!(resp.result_sha256, resp2.result_sha256);
        assert_eq!(resp, resp2);
    }

    #[test]
    fn prepared_ekubo_direct_multitick_matches_cl_multitick_zero_wei() {
        // 32 Ekubo Direct ticks including a zero-liquidity gap and exact boundary probes.
        let ek_tick = -145_500;
        let ek_raw = encode_ekubo_raw_mid(ek_tick);
        let ek_fixed = ekubo_to_fixed_x128(ek_raw).unwrap();
        let ek_lower = ek_tick.div_euclid(1_000) * 1_000;
        let mut liqs: Vec<u128> = (0..32)
            .map(|i| {
                if i == 5 {
                    0 // deliberate zero-liquidity gap
                } else {
                    (24_000u128.saturating_sub((i as u128) * 650)).max(2_000) * WAD
                }
            })
            .collect();
        liqs[0] = 24_000 * WAD;
        let mut deltas: Vec<TickLiquidityDelta> = Vec::with_capacity(32);
        for i in (0..32).rev() {
            let t = ek_lower - (i as i32) * 1_000;
            let l_above = liqs[i];
            let l_below = if i + 1 < 32 { liqs[i + 1] } else { 0 };
            deltas.push(TickLiquidityDelta::new(
                t,
                (l_above as i128) - (l_below as i128),
            ));
        }
        let state_word = encode_ekubo_pool_state_word(ek_raw, ek_tick, liqs[0]).unwrap();
        let pool = ClDepthPoolInput {
            venue: String::from(EKUBO_ETH_RETH_VENUE),
            usable: true,
            orientation: Some(String::from("eth_reth")),
            protocol: Some(String::from("ekubo")),
            tick: Some(ek_tick),
            tick_spacing: Some(1_000),
            liquidity: Some(liqs[0]),
            sqrt_price_x96: None,
            fee_pips: None,
            protocol_fee: None,
            fixed_sqrt_ratio_x128: Some(ek_fixed),
            sqrt_ratio_raw: Some(ek_raw),
            fee_u64: Some(EKUBO_ETH_RETH_FEE_U64),
            ekubo_state_word_hex: Some(format!("0x{}", hex::encode(state_word))),
            pool_id: Some(String::from(EKUBO_DIRECT_POOL_ID)),
        };

        let max_steps = DEFAULT_MAX_TICK_STEPS.max(deltas.len() + 1);
        let prepared = PreparedEkuboDirectMultiTick::new(&pool, &deltas, max_steps)
            .unwrap()
            .unwrap();
        let mut oracle = EkuboDirectOracle::new(&pool, &deltas).unwrap();

        // Collect boundary probes: exact segment boundaries +/- 1 wei, small, mid, large, overflow.
        let mut probes: Vec<U256> =
            vec![U256::ONE, U256::from_u128(WAD), U256::from_u128(50 * WAD)];
        for seg in &prepared.segments {
            if seg.cum_reth_after > U256::ONE {
                probes.push(seg.cum_reth_after.checked_sub(U256::ONE).unwrap());
            }
            probes.push(seg.cum_reth_after);
            probes.push(seg.cum_reth_after.checked_add(U256::ONE).unwrap());
        }
        probes.push(
            prepared
                .total_max_reth_out
                .checked_add(U256::from_u128(WAD))
                .unwrap(),
        );

        for &sz in &probes {
            let ref_q = quote_pool_multitick_exact_out(
                &pool,
                sz,
                &deltas,
                max_steps,
                Some(U256::from_u128(WAVE49_EXCHANGE_RATE_WAD)),
            )
            .unwrap()
            .unwrap();
            let fast_q = prepared.quote_cost_and_ticks(sz).unwrap();
            if ref_q.fully_filled {
                let fq = fast_q.expect("prepared must fill when reference fills");
                assert_eq!(fq.eth_in_wei, ref_q.eth_in_wei, "size={sz}");
                assert_eq!(fq.ticks_crossed, ref_q.ticks_crossed, "size={sz}");
            } else {
                assert_eq!(fast_q, None, "size={sz}");
            }
        }

        // Cross-check batch against `optimize_cl_split_ladder`.
        let mut tick_map = BTreeMap::new();
        tick_map.insert(pool.venue.clone(), deltas.clone());
        let ladder_sizes: Vec<U256> = probes.iter().copied().take(32).collect();
        let ladder_req = ClSplitLadderRequest {
            exchange_rate_wad: U256::from_u128(WAVE49_EXCHANGE_RATE_WAD),
            base_fee_wei: U256::ZERO,
            pools: vec![pool.clone()],
            probe_sizes_reth_wei: ladder_sizes.clone(),
            incremental_leg_gas: U256::ZERO,
            route_gas: None,
            max_legs: 1,
            grid_chunks: 2,
            max_tick_steps: max_steps,
            tick_deltas_by_venue: Some(tick_map),
        };
        let ladder_resp = optimize_cl_split_ladder(&ladder_req).unwrap();
        for (&sz, plan) in ladder_sizes.iter().zip(ladder_resp.ladder.iter()) {
            let got = oracle.quote_filled(sz).unwrap();
            if plan.feasible {
                let leg = plan.legs.first().unwrap();
                let fq = got.unwrap();
                assert_eq!(fq.eth_in_wei, leg.eth_in_wei);
                assert_eq!(fq.ticks_crossed, leg.ticks_crossed);
            } else {
                assert_eq!(got, None);
            }
        }

        // Check max_fillable_up_to exactness below and above total depth.
        assert_eq!(
            oracle
                .max_fillable_up_to(
                    prepared
                        .total_max_reth_out
                        .checked_add(U256::from_u128(10 * WAD))
                        .unwrap()
                )
                .unwrap(),
            prepared.total_max_reth_out
        );
        assert_eq!(
            oracle
                .max_fillable_up_to(U256::from_u128(25 * WAD))
                .unwrap(),
            U256::from_u128(25 * WAD)
        );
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

    #[test]
    fn cross_tick_dynamic_gas_canonical_hash_monotonicity_and_bounds() {
        // 1. Default 0 omits dynamic keys completely and preserves exact canonical JSON SHA-256.
        let req0 = sample_request(true);
        let resp0 = evaluate_reth_dual_deep_2tx(req0.clone()).unwrap();
        assert_eq!(resp0.parameters.ekubo_per_crossed_tick_gas, None);
        assert_eq!(resp0.parameters.wsteth_per_crossed_tick_gas, None);
        let val0 = serde_json::to_value(&resp0).unwrap();
        assert!(
            val0["parameters"]
                .get("ekubo_per_crossed_tick_gas")
                .is_none()
        );
        assert!(
            val0["parameters"]
                .get("wsteth_per_crossed_tick_gas")
                .is_none()
        );
        assert!(
            val0["per_surge_results"][0]["regimes"][0]["strategies"]["dual_deep_sequential_2tx"]
                .get("wsteth_ticks_crossed")
                .is_none()
        );

        // 2. Positive per-crossed-tick gas preserves exact sorted-key canonical JSON SHA-256
        //    and applies exact dynamic effective gas on every strategy entry.
        let mut req_cal = req0.clone();
        req_cal.ekubo_per_crossed_tick_gas = 15_000;
        req_cal.wsteth_per_crossed_tick_gas = 18_000;
        let resp_cal = evaluate_reth_dual_deep_2tx(req_cal.clone()).unwrap();
        assert_eq!(resp_cal.parameters.ekubo_per_crossed_tick_gas, Some(15_000));
        assert_eq!(
            resp_cal.parameters.wsteth_per_crossed_tick_gas,
            Some(18_000)
        );

        let mut val_cal = serde_json::to_value(&resp_cal).unwrap();
        let obj = val_cal.as_object_mut().unwrap();
        let reported_sha = obj.remove("result_sha256").unwrap();
        let canonical_str = serde_json::to_string(&sort_json_value(&val_cal)).unwrap();
        let expected_sha = hex::encode(Sha256::digest(canonical_str.as_bytes()));
        assert_eq!(reported_sha.as_str(), Some(expected_sha.as_str()));

        let wire_cal =
            evaluate_reth_dual_deep_2tx_wire_json(&serde_json::to_string(&serde_json::json!({
                "ekubo_direct_pool": req_cal.ekubo_direct_pool,
                "ekubo_direct_ticks": req_cal.ekubo_direct_ticks,
                "ekubo_eth_wsteth_pool": req_cal.ekubo_eth_wsteth_pool,
                "ekubo_eth_wsteth_ticks": req_cal.ekubo_eth_wsteth_ticks,
                "univ4_wsteth_reth_pools": req_cal.univ4_wsteth_reth_pools,
                "univ4_wsteth_reth_ticks_by_pool": req_cal.univ4_wsteth_reth_ticks_by_pool,
                "max_ticks_per_pool": req_cal.max_ticks_per_pool,
                "exchange_rate_wad": req_cal.exchange_rate_wad.to_dec_string(),
                "surge_deposits_eth_wei": req_cal.surge_deposits_eth_wei.iter().map(|v| v.to_dec_string()).collect::<Vec<_>>(),
                "base_fees_wei": req_cal.base_fees_wei.iter().map(|v| v.to_dec_string()).collect::<Vec<_>>(),
                "ekubo_0d_gas": req_cal.ekubo_0d_gas,
                "wsteth_two_hop_0d_gas": req_cal.wsteth_two_hop_0d_gas,
                "sequential_2tx_gas": req_cal.sequential_2tx_gas,
                "atomic_1tx_counterfactual_gas": req_cal.atomic_1tx_counterfactual_gas,
                "ekubo_per_crossed_tick_gas": 15_000,
                "wsteth_per_crossed_tick_gas": 18_000,
                "bribe_share_bps": req_cal.bribe_share_bps,
                "split_grid_steps": req_cal.split_grid_steps,
                "min_net_profit_wei": req_cal.min_net_profit_wei.to_dec_string(),
                "recommend_1tx_savings_threshold_wei": req_cal.recommend_1tx_savings_threshold_wei.to_dec_string(),
            })).unwrap())
            .unwrap();
        let parsed_wire: Value = serde_json::from_str(&wire_cal).unwrap();
        assert_eq!(parsed_wire["ok"].as_bool(), Some(true));
        assert_eq!(
            parsed_wire["result"]["result_sha256"].as_str(),
            Some(resp_cal.result_sha256.as_str())
        );

        for (s0, sc) in resp0
            .per_surge_results
            .iter()
            .zip(resp_cal.per_surge_results.iter())
        {
            for (r0, rc) in s0.regimes.iter().zip(sc.regimes.iter()) {
                let s2_c = &rc.strategies.dual_deep_sequential_2tx;
                let s1_c = &rc.strategies.dual_deep_atomic_1tx_counterfactual;
                let ek_c = &rc.strategies.ekubo_direct_only;
                let ws_c = &rc.strategies.wsteth_two_hop_only;
                assert_eq!(ek_c.wsteth_ticks_crossed, Some(0));
                assert_eq!(ws_c.ekubo_ticks_crossed, 0);
                let ws_ticks = ws_c.wsteth_ticks_crossed.unwrap();
                let d_ws_ticks = s2_c.wsteth_ticks_crossed.unwrap();
                assert_eq!(s1_c.wsteth_ticks_crossed, Some(d_ws_ticks));
                assert_eq!(s1_c.ekubo_ticks_crossed, s2_c.ekubo_ticks_crossed);
                assert_eq!(
                    ek_c.gas_used,
                    DEFAULT_EKUBO_0D_GAS + (ek_c.ekubo_ticks_crossed as u64) * 15_000
                );
                assert_eq!(
                    ws_c.gas_used,
                    DEFAULT_WSTETH_TWO_HOP_0D_GAS + (ws_ticks as u64) * 18_000
                );
                assert_eq!(
                    s2_c.gas_used,
                    DEFAULT_SEQUENTIAL_2TX_GAS
                        + (s2_c.ekubo_ticks_crossed as u64) * 15_000
                        + (d_ws_ticks as u64) * 18_000
                );
                assert_eq!(
                    s1_c.gas_used,
                    DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS
                        + (s1_c.ekubo_ticks_crossed as u64) * 15_000
                        + (d_ws_ticks as u64) * 18_000
                );
                // Net profit under positive per-tick gas must be <= default-0 net profit.
                let net0: i128 = r0
                    .strategies
                    .dual_deep_sequential_2tx
                    .net_profit_wei
                    .parse()
                    .unwrap();
                let netc: i128 = s2_c.net_profit_wei.parse().unwrap();
                assert!(netc <= net0);
                if s2_c.ekubo_ticks_crossed == 0 && d_ws_ticks == 0 {
                    assert_eq!(s2_c.gas_used, DEFAULT_SEQUENTIAL_2TX_GAS);
                    assert_eq!(netc, net0);
                }
            }
        }

        // 3. Fail-closed on > MAX_PER_CROSSED_TICK_GAS, negative, float, and bool inputs.
        let mut over_ek = req0.clone();
        over_ek.ekubo_per_crossed_tick_gas = MAX_PER_CROSSED_TICK_GAS + 1;
        assert!(evaluate_reth_dual_deep_2tx(over_ek).is_err());

        let mut over_ws = req0;
        over_ws.wsteth_per_crossed_tick_gas = MAX_PER_CROSSED_TICK_GAS + 1;
        assert!(evaluate_reth_dual_deep_2tx(over_ws).is_err());

        assert!(
            evaluate_reth_dual_deep_2tx_wire_json(r#"{"ekubo_per_crossed_tick_gas":-1}"#).is_err()
        );
        assert!(
            evaluate_reth_dual_deep_2tx_wire_json(r#"{"ekubo_per_crossed_tick_gas":1.5}"#).is_err()
        );
        assert!(
            evaluate_reth_dual_deep_2tx_wire_json(r#"{"wsteth_per_crossed_tick_gas":true}"#)
                .is_err()
        );
    }

    #[test]
    fn min_dual_leg_reth_wei_floor_canonical_dust_rejection_infeasible_and_bounds() {
        // 1. Default 0 omits min_dual_leg_reth_wei completely and matches explicit 0 wire JSON.
        let req0 = sample_request(true);
        let resp0 = evaluate_reth_dual_deep_2tx(req0.clone()).unwrap();
        assert_eq!(resp0.parameters.min_dual_leg_reth_wei, None);
        let val0 = serde_json::to_value(&resp0).unwrap();
        assert!(val0["parameters"].get("min_dual_leg_reth_wei").is_none());

        let wire_zero =
            evaluate_reth_dual_deep_2tx_wire_json(&serde_json::to_string(&serde_json::json!({
                "ekubo_direct_pool": req0.ekubo_direct_pool,
                "ekubo_direct_ticks": req0.ekubo_direct_ticks,
                "ekubo_eth_wsteth_pool": req0.ekubo_eth_wsteth_pool,
                "ekubo_eth_wsteth_ticks": req0.ekubo_eth_wsteth_ticks,
                "univ4_wsteth_reth_pools": req0.univ4_wsteth_reth_pools,
                "univ4_wsteth_reth_ticks_by_pool": req0.univ4_wsteth_reth_ticks_by_pool,
                "max_ticks_per_pool": req0.max_ticks_per_pool,
                "exchange_rate_wad": req0.exchange_rate_wad.to_dec_string(),
                "surge_deposits_eth_wei": req0.surge_deposits_eth_wei.iter().map(|v| v.to_dec_string()).collect::<Vec<_>>(),
                "base_fees_wei": req0.base_fees_wei.iter().map(|v| v.to_dec_string()).collect::<Vec<_>>(),
                "ekubo_0d_gas": req0.ekubo_0d_gas,
                "wsteth_two_hop_0d_gas": req0.wsteth_two_hop_0d_gas,
                "sequential_2tx_gas": req0.sequential_2tx_gas,
                "atomic_1tx_counterfactual_gas": req0.atomic_1tx_counterfactual_gas,
                "bribe_share_bps": req0.bribe_share_bps,
                "split_grid_steps": req0.split_grid_steps,
                "min_net_profit_wei": req0.min_net_profit_wei.to_dec_string(),
                "min_dual_leg_reth_wei": "0",
                "recommend_1tx_savings_threshold_wei": req0.recommend_1tx_savings_threshold_wei.to_dec_string(),
            })).unwrap())
            .unwrap();
        let parsed_zero: Value = serde_json::from_str(&wire_zero).unwrap();
        assert_eq!(
            parsed_zero["result"]["result_sha256"].as_str(),
            Some(resp0.result_sha256.as_str())
        );
        assert!(
            parsed_zero["result"]["parameters"]
                .get("min_dual_leg_reth_wei")
                .is_none()
        );

        // 2. Positive floor alone and combined with dynamic cross-tick gas preserves exact
        //    sorted-key canonical JSON SHA-256 and enforces q_ek >= floor && q_ws >= floor.
        for (ek_tg, ws_tg) in [(0u64, 0u64), (3_305u64, 3_305u64)] {
            let mut req_f = req0.clone();
            req_f.ekubo_per_crossed_tick_gas = ek_tg;
            req_f.wsteth_per_crossed_tick_gas = ws_tg;
            req_f.min_dual_leg_reth_wei = RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI;
            let resp_f = evaluate_reth_dual_deep_2tx(req_f).unwrap();
            assert_eq!(
                resp_f.parameters.min_dual_leg_reth_wei.as_deref(),
                Some("100000000000000000")
            );
            let mut val_f = serde_json::to_value(&resp_f).unwrap();
            let obj = val_f.as_object_mut().unwrap();
            let reported_sha = obj.remove("result_sha256").unwrap();
            let canonical_str = serde_json::to_string(&sort_json_value(&val_f)).unwrap();
            let expected_sha = hex::encode(Sha256::digest(canonical_str.as_bytes()));
            assert_eq!(reported_sha.as_str(), Some(expected_sha.as_str()));

            for surge in &resp_f.per_surge_results {
                for reg in &surge.regimes {
                    let s2 = &reg.strategies.dual_deep_sequential_2tx;
                    if s2.feasible {
                        let q_e = U256::from_dec_str(&s2.ekubo_reth_burned_wei).unwrap();
                        let q_w = U256::from_dec_str(&s2.wsteth_reth_burned_wei).unwrap();
                        assert!(q_e >= RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI);
                        assert!(q_w >= RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI);
                    }
                }
            }
        }

        // 3. Wave 58 7 ETH / 0.0765 Gwei dust-leg regression:
        //    Without floor, dual_deep_sequential_2tx takes a <0.1 rETH wstETH dust leg;
        //    with 0.1 rETH floor, ekubo_direct_only cleanly wins.
        let mut req_dust = sample_request(false);
        let ek_liq: u128 = 60_000 * WAD;
        let ek_lower = -146_000;
        req_dust.ekubo_direct_pool.liquidity = Some(ek_liq);
        req_dust.ekubo_direct_ticks = vec![
            TickLiquidityDelta::new(ek_lower - 4_000, (ek_liq / 8) as i128),
            TickLiquidityDelta::new(ek_lower - 3_000, (ek_liq / 4 - ek_liq / 8) as i128),
            TickLiquidityDelta::new(ek_lower - 2_000, (ek_liq / 2 - ek_liq / 4) as i128),
            TickLiquidityDelta::new(ek_lower - 1_000, ((ek_liq * 3) / 4 - ek_liq / 2) as i128),
            TickLiquidityDelta::new(ek_lower, (ek_liq - (ek_liq * 3) / 4) as i128),
        ];
        let v4_tick = 720i32;
        let v4_liq: u128 = 120 * WAD;
        let v4_sqrt = crate::cl_depth::uniswap_tick_to_sqrt_price_x96(v4_tick)
            .unwrap()
            .checked_add(crate::cl_depth::uniswap_tick_to_sqrt_price_x96(v4_tick + 1).unwrap())
            .unwrap()
            .checked_shr(1)
            .unwrap();
        req_dust.univ4_wsteth_reth_pools[0].tick = v4_tick;
        req_dust.univ4_wsteth_reth_pools[0].sqrt_price_x96 = v4_sqrt;
        req_dust.univ4_wsteth_reth_pools[0].liquidity = v4_liq;
        req_dust.univ4_wsteth_reth_ticks_by_pool.insert(
            String::from(UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
            vec![
                WstethTickInput {
                    tick: v4_tick,
                    liquidity_net: (v4_liq - (v4_liq * 4) / 5) as i128,
                    initialized: true,
                    liquidity_gross: None,
                },
                WstethTickInput {
                    tick: v4_tick - 4,
                    liquidity_net: ((v4_liq * 4) / 5 - (v4_liq * 3) / 5) as i128,
                    initialized: true,
                    liquidity_gross: None,
                },
                WstethTickInput {
                    tick: v4_tick - 14,
                    liquidity_net: ((v4_liq * 3) / 5 - (v4_liq * 2) / 5) as i128,
                    initialized: true,
                    liquidity_gross: None,
                },
                WstethTickInput {
                    tick: v4_tick - 54,
                    liquidity_net: ((v4_liq * 2) / 5) as i128,
                    initialized: true,
                    liquidity_gross: None,
                },
            ],
        );
        req_dust.surge_deposits_eth_wei = vec![U256::from_u128(7 * WAD)];
        req_dust.base_fees_wei = vec![U256::from_u64(76_500_000)];

        let resp_dust_0 = evaluate_reth_dual_deep_2tx(req_dust.clone()).unwrap();
        let reg_dust_0 = &resp_dust_0.per_surge_results[0].regimes[0];
        assert_eq!(
            reg_dust_0.winner_deployable_today,
            STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
        );
        let dust_ws = U256::from_dec_str(
            &reg_dust_0
                .strategies
                .dual_deep_sequential_2tx
                .wsteth_reth_burned_wei,
        )
        .unwrap();
        assert!(dust_ws < RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI);

        let mut req_dust_floor = req_dust;
        req_dust_floor.min_dual_leg_reth_wei = RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI;
        let resp_dust_floor = evaluate_reth_dual_deep_2tx(req_dust_floor).unwrap();
        let reg_dust_floor = &resp_dust_floor.per_surge_results[0].regimes[0];
        assert_eq!(
            reg_dust_floor.winner_deployable_today,
            STRATEGY_EKUBO_DIRECT_ONLY
        );
        let s2_floor = &reg_dust_floor.strategies.dual_deep_sequential_2tx;
        assert!(s2_floor.feasible);
        assert!(
            U256::from_dec_str(&s2_floor.wsteth_reth_burned_wei).unwrap()
                >= RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI
        );

        // 4. Surge with max_burnable < 2 * floor marks dual infeasible cleanly; single-tx wins.
        let mut req_small = req0.clone();
        req_small.surge_deposits_eth_wei = vec![U256::from_u128(WAD / 5)]; // ~0.169 rETH < 0.2 rETH
        req_small.min_dual_leg_reth_wei = RECOMMENDED_OSAKA_MIN_DUAL_LEG_RETH_WEI;
        let resp_small = evaluate_reth_dual_deep_2tx(req_small).unwrap();
        let reg_small = &resp_small.per_surge_results[0].regimes[0];
        assert!(!reg_small.strategies.dual_deep_sequential_2tx.feasible);
        assert!(!reg_small.strategies.dual_deep_sequential_2tx.profitable);
        assert_eq!(
            reg_small
                .strategies
                .dual_deep_sequential_2tx
                .infeasible_reason,
            Some("max_burnable_below_min_dual_leg_floor")
        );
        assert_eq!(
            reg_small
                .strategies
                .dual_deep_sequential_2tx
                .ekubo_reth_burned_wei,
            "0"
        );
        assert_eq!(
            reg_small
                .strategies
                .dual_deep_sequential_2tx
                .wsteth_reth_burned_wei,
            "0"
        );
        assert_eq!(
            reg_small.winner_deployable_today,
            STRATEGY_EKUBO_DIRECT_ONLY
        );

        // 5. Fail-closed on > MAX_MIN_DUAL_LEG_RETH_WEI, negative, float, bool, and non-canonical.
        let mut over_floor = req0;
        over_floor.min_dual_leg_reth_wei =
            MAX_MIN_DUAL_LEG_RETH_WEI.checked_add(U256::ONE).unwrap();
        assert!(evaluate_reth_dual_deep_2tx(over_floor).is_err());
        assert!(evaluate_reth_dual_deep_2tx_wire_json(r#"{"min_dual_leg_reth_wei":-1}"#).is_err());
        assert!(evaluate_reth_dual_deep_2tx_wire_json(r#"{"min_dual_leg_reth_wei":1.5}"#).is_err());
        assert!(
            evaluate_reth_dual_deep_2tx_wire_json(r#"{"min_dual_leg_reth_wei":true}"#).is_err()
        );
        assert!(
            evaluate_reth_dual_deep_2tx_wire_json(r#"{"min_dual_leg_reth_wei":"01"}"#).is_err()
        );
    }
}
