//! Unified single-FFI full-block Rocket Pool rETH decision engine.
//!
//! Executes in ONE resident C-ABI JSON call (`oasis_evaluate_reth_block_json`):
//! 1. Optional Pass-1 hardware `tickBitmap` scan (`cl_bitmap::scan_tick_bitmaps`),
//! 2. Single-parse batched multi-tick cross-venue split ladder (`cl_multitick::optimize_cl_split_ladder`)
//!    with full Uniswap v4 `protocolFee` and Wave 18 `route_gas` support,
//! 3. Per-size pure-integer rETH burn regime, hierarchical win-probability EV, and 6-band
//!    empirical builder bribe evaluation (`reth_burn` + exact `burn_win_model` / `burn_bribe_model`
//!    0-wei parity), plus deterministic best-EV size selection.
//!
//! Safety invariants:
//! - 100% pure checked integer math (`u64`/`u128`/`i128`/`U256`/`U512`), ZERO floats (`f32`/`f64`).
//! - Fail-closed on malformed, unknown, conflicting, overflowed, or mismatched inputs
//!   (including `ladder.base_fee_wei != base_fee_wei` and `ladder.exchange_rate_wad != protocol_rate_wad`).
//! - Zero signing, key, RPC, or broadcast authority: every output carries
//!   `execution_eligible = false` and `release_permitted = false`.

use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use thiserror::Error;

use crate::cl_bitmap::{
    ClBitmapError, TickBitmapScanRequest, TickBitmapScanResponse, scan_tick_bitmaps,
};
use crate::cl_depth::{ClDepthError, Protocol};
use crate::cl_multitick::{
    ClRouteGas, ClSplitLadderRequest, ClSplitLadderResponse, MultiVenueSplitPlan,
    optimize_cl_split_ladder,
};
use crate::reth_burn::{
    BPS_SCALE, BPS_SCALE_U64, ExecutionMode, GasProfile, InventoryRiskPolicy, InventoryState,
    MAX_MINIPOOL_COUNT, RegimeDecision, RethBurnDecision, RethBurnError, RethBurnOpportunity,
    RethBurnRequest, WAD, WIN_PPM_SCALE, WIN_PPM_SCALE_U64, WinLevel, WinOverride,
    calibrated_reth_gas_profile, evaluate_inventory_vs_atomic_regime, evaluate_reth_burn_ev,
};
use crate::u256_math::{U256, mul_div_down, mul_div_up};

pub type ClBitmapScanRequest = TickBitmapScanRequest;
pub type ClBitmapScanResult = TickBitmapScanResponse;
pub type ClSplitLadderResult = ClSplitLadderResponse;

pub const RETH_BLOCK_EVAL_SCHEMA: &str = "oasis.rust-reth-block-eval.v1";
pub const BRIBE_SOURCE_STATIC: &str = "static_share";
pub const BRIBE_SOURCE_EMPIRICAL: &str = "empirical_traces";

pub const DEFAULT_CHAIN_ID: u64 = 1;
pub const DEFAULT_MINIPOOL_COUNT: u64 = 1;
pub const DEFAULT_ETH_PRICE_USD_MICROS: u128 = 3_000_000_000;
pub const DEFAULT_EXPECTED_FILLS_PER_REBALANCE: u64 = 8;
pub const DEFAULT_EXPECTED_HOLD_SECONDS: u64 = 3_600;
pub const DEFAULT_COMPETITOR_BRIBE_SHARE_BPS: u64 = 8_500;

/// Canonical 6 base-fee bands matching `burn_competition.BASE_FEE_BANDS_WEI`.
pub const BASE_FEE_BAND_LABELS: [&str; 6] = [
    "0-0.05gwei",
    "0.05-0.1gwei",
    "0.1-0.2gwei",
    "0.2-0.4gwei",
    "0.4-0.8gwei",
    "0.8gwei+",
];
const BASE_FEE_BAND_UPPER_WEI: [u128; 5] = [
    50_000_000,
    100_000_000,
    200_000_000,
    400_000_000,
    800_000_000,
];

/// Canonical 5 burn-size buckets matching `burn_competition.SIZE_BUCKETS_WEI`.
pub const SIZE_BUCKET_LABELS: [&str; 5] = [
    "0-0.01reth",
    "0.01-0.1reth",
    "0.1-1reth",
    "1-10reth",
    "10reth+",
];
const SIZE_BUCKET_UPPER_WEI: [u128; 4] = [
    10_000_000_000_000_000,     // 0.01 rETH
    100_000_000_000_000_000,    // 0.1 rETH
    1_000_000_000_000_000_000,  // 1 rETH
    10_000_000_000_000_000_000, // 10 rETH
];

const ALL_LABEL: &str = "all";

// Wilson score constants for z = 1.96 matching `burn_win_model.py` exactly.
const Z_SQUARED_NUM: u128 = 38_416;
const Z_SQUARED_DEN: u128 = 10_000;
const WILSON_CENTER_OFFSET: u128 = Z_SQUARED_NUM / 2;
const WILSON_HALF_COEFF: u128 = 98;
const WILSON_SQRT_SCALE: u128 = WIN_PPM_SCALE * WIN_PPM_SCALE;

#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum RethBlockError {
    #[error("invalid input: {0}")]
    InvalidInput(String),
    #[error("arithmetic overflow in {0}")]
    Overflow(&'static str),
    #[error("division by zero in {0}")]
    DivisionByZero(&'static str),
    #[error("bitmap scan failed: {0}")]
    Bitmap(#[from] ClBitmapError),
    #[error("split ladder failed: {0}")]
    SplitLadder(#[from] ClDepthError),
    #[error("reth burn evaluation failed: {0}")]
    RethBurn(#[from] RethBurnError),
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

fn parse_strict_u128_str(s: &str) -> Result<u128, &'static str> {
    if !is_canonical_unsigned_decimal(s) {
        return Err("expected canonical unsigned base-10 integer string");
    }
    s.parse::<u128>().map_err(|_| "u128 overflow")
}

mod serde_strict_u64 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &u64, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_u64(*val)
    }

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
                u64::try_from(v).map_err(|_| E::custom("negative or out-of-range integer for u64"))
            }

            fn visit_f64<E: de::Error>(self, _v: f64) -> Result<Self::Value, E> {
                Err(E::custom(
                    "floating-point JSON number not permitted; use integer or decimal string",
                ))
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

    pub fn serialize<S: Serializer>(val: &Option<u64>, serializer: S) -> Result<S::Ok, S::Error> {
        match val {
            Some(v) => serializer.serialize_u64(*v),
            None => serializer.serialize_none(),
        }
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<u64>, D::Error> {
        Option::<StrictU64>::deserialize(deserializer).map(|opt| opt.map(|v| v.0))
    }
}

#[inline]
fn serialize_u128_dec<S: Serializer>(val: u128, serializer: S) -> Result<S::Ok, S::Error> {
    let mut buf = [0u8; 40];
    let mut n = val;
    let mut idx = buf.len();
    loop {
        idx -= 1;
        buf[idx] = b'0' + (n % 10) as u8;
        n /= 10;
        if n == 0 {
            break;
        }
    }
    let s = std::str::from_utf8(&buf[idx..]).expect("ASCII decimal digits");
    serializer.serialize_str(s)
}

#[inline]
fn serialize_i128_dec<S: Serializer>(val: i128, serializer: S) -> Result<S::Ok, S::Error> {
    let mut buf = [0u8; 41];
    let neg = val < 0;
    let mut n = val.unsigned_abs();
    let mut idx = buf.len();
    loop {
        idx -= 1;
        buf[idx] = b'0' + (n % 10) as u8;
        n /= 10;
        if n == 0 {
            break;
        }
    }
    if neg {
        idx -= 1;
        buf[idx] = b'-';
    }
    let s = std::str::from_utf8(&buf[idx..]).expect("ASCII signed decimal digits");
    serializer.serialize_str(s)
}

mod serde_strict_u128 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &u128, serializer: S) -> Result<S::Ok, S::Error> {
        serialize_u128_dec(*val, serializer)
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<u128, D::Error> {
        struct Visitor;
        impl de::Visitor<'_> for Visitor {
            type Value = u128;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a non-negative u128 integer or canonical base-10 decimal string")
            }

            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> {
                Ok(u128::from(v))
            }

            fn visit_u128<E: de::Error>(self, v: u128) -> Result<Self::Value, E> {
                Ok(v)
            }

            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
                u128::try_from(v)
                    .map_err(|_| E::custom("negative integer not allowed for unsigned field"))
            }

            fn visit_i128<E: de::Error>(self, v: i128) -> Result<Self::Value, E> {
                u128::try_from(v)
                    .map_err(|_| E::custom("negative integer not allowed for unsigned field"))
            }

            fn visit_f64<E: de::Error>(self, _v: f64) -> Result<Self::Value, E> {
                Err(E::custom(
                    "floating-point or >u64 JSON number not permitted; encode large integers as base-10 strings",
                ))
            }

            fn visit_bool<E: de::Error>(self, _v: bool) -> Result<Self::Value, E> {
                Err(E::custom("boolean not permitted where integer expected"))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_u128_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

struct StrictU128(u128);

impl<'de> Deserialize<'de> for StrictU128 {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        serde_strict_u128::deserialize(deserializer).map(Self)
    }
}

mod serde_strict_opt_u128 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &Option<u128>, serializer: S) -> Result<S::Ok, S::Error> {
        match val {
            Some(v) => serialize_u128_dec(*v, serializer),
            None => serializer.serialize_none(),
        }
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<u128>, D::Error> {
        Option::<StrictU128>::deserialize(deserializer).map(|opt| opt.map(|v| v.0))
    }
}

mod serde_strict_i128 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &i128, serializer: S) -> Result<S::Ok, S::Error> {
        serialize_i128_dec(*val, serializer)
    }
}

mod serde_strict_u256 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &U256, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(&val.to_dec_string())
    }
}

mod serde_strict_opt_u256 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &Option<U256>, serializer: S) -> Result<S::Ok, S::Error> {
        match val {
            Some(v) => serializer.serialize_str(&v.to_dec_string()),
            None => serializer.serialize_none(),
        }
    }
}

// --------------------------------------------------------------------------- checked math helpers

fn u128_to_i128(v: u128, ctx: &'static str) -> Result<i128, RethBlockError> {
    i128::try_from(v).map_err(|_| RethBlockError::Overflow(ctx))
}

fn negate_u128_to_i128(mag: u128, ctx: &'static str) -> Result<i128, RethBlockError> {
    let max_pos = i128::MAX as u128;
    if mag <= max_pos {
        return Ok(-(mag as i128));
    }
    if mag == max_pos + 1 {
        return Ok(i128::MIN);
    }
    Err(RethBlockError::Overflow(ctx))
}

fn mul_div_down_u128(
    a: u128,
    b: u128,
    denom: u128,
    ctx: &'static str,
) -> Result<u128, RethBlockError> {
    if denom == 0 {
        return Err(RethBlockError::DivisionByZero(ctx));
    }
    let q = mul_div_down(
        U256::from_u128(a),
        U256::from_u128(b),
        U256::from_u128(denom),
    )
    .ok_or(RethBlockError::Overflow(ctx))?;
    q.to_u128().ok_or(RethBlockError::Overflow(ctx))
}

fn mul_div_up_u128(
    a: u128,
    b: u128,
    denom: u128,
    ctx: &'static str,
) -> Result<u128, RethBlockError> {
    if denom == 0 {
        return Err(RethBlockError::DivisionByZero(ctx));
    }
    let q = mul_div_up(
        U256::from_u128(a),
        U256::from_u128(b),
        U256::from_u128(denom),
    )
    .ok_or(RethBlockError::Overflow(ctx))?;
    q.to_u128().ok_or(RethBlockError::Overflow(ctx))
}

fn mul_div_floor_u128_i128(
    a: u128,
    b: i128,
    denom: u128,
    ctx: &'static str,
) -> Result<i128, RethBlockError> {
    if b >= 0 {
        let q = mul_div_down_u128(a, b as u128, denom, ctx)?;
        u128_to_i128(q, ctx)
    } else {
        let q_up = mul_div_up_u128(a, b.unsigned_abs(), denom, ctx)?;
        negate_u128_to_i128(q_up, ctx)
    }
}

fn expected_value_wei(
    win_ppm: u64,
    net_wei: i128,
    revert_cost_wei: u128,
    opportunity_cost_wei: u128,
) -> Result<i128, RethBlockError> {
    if win_ppm > WIN_PPM_SCALE_U64 {
        return Err(RethBlockError::InvalidInput(String::from(
            "win_ppm must be in 0..=1_000_000",
        )));
    }
    let gain = mul_div_floor_u128_i128(u128::from(win_ppm), net_wei, WIN_PPM_SCALE, "ev_gain")?;
    let lose_ppm = u128::from(WIN_PPM_SCALE_U64 - win_ppm);
    let loss_u128 = mul_div_up_u128(lose_ppm, revert_cost_wei, WIN_PPM_SCALE, "ev_loss")?;
    let loss = u128_to_i128(loss_u128, "ev_loss")?;
    let opp_cost = u128_to_i128(opportunity_cost_wei, "opportunity_cost_wei")?;
    gain.checked_sub(loss)
        .ok_or(RethBlockError::Overflow("ev_gain_minus_loss"))?
        .checked_sub(opp_cost)
        .ok_or(RethBlockError::Overflow("ev_minus_opportunity_cost"))
}

/// Exact floored signed spread in bps matching `cl_multitick_router._compute_spread_bps`
/// and `inventory_regime` (floored toward `-infinity`).
pub fn compute_spread_bps(
    protocol_rate_wad: U256,
    dex_cost_wad: U256,
) -> Result<i128, RethBlockError> {
    if protocol_rate_wad.is_zero() {
        return Err(RethBlockError::DivisionByZero("spread_bps"));
    }
    if protocol_rate_wad >= dex_cost_wad {
        let diff = protocol_rate_wad
            .checked_sub(dex_cost_wad)
            .ok_or(RethBlockError::Overflow("spread_bps_diff"))?;
        let bps = mul_div_down(diff, U256::from_u64(BPS_SCALE_U64), protocol_rate_wad)
            .ok_or(RethBlockError::Overflow("spread_bps_pos"))?;
        let bps_u128 = bps
            .to_u128()
            .ok_or(RethBlockError::Overflow("spread_bps_pos_u128"))?;
        u128_to_i128(bps_u128, "spread_bps_pos_i128")
    } else {
        let neg_diff = dex_cost_wad
            .checked_sub(protocol_rate_wad)
            .ok_or(RethBlockError::Overflow("spread_bps_neg_diff"))?;
        let mag = mul_div_up(neg_diff, U256::from_u64(BPS_SCALE_U64), protocol_rate_wad)
            .ok_or(RethBlockError::Overflow("spread_bps_neg"))?;
        let mag_u128 = mag
            .to_u128()
            .ok_or(RethBlockError::Overflow("spread_bps_neg_u128"))?;
        negate_u128_to_i128(mag_u128, "spread_bps_neg_i128")
    }
}

/// Return the canonical base-fee band label for `base_fee_wei`.
#[must_use]
pub fn assign_base_fee_band_label(base_fee_wei: u128) -> &'static str {
    for (idx, &upper) in BASE_FEE_BAND_UPPER_WEI.iter().enumerate() {
        if base_fee_wei < upper {
            return BASE_FEE_BAND_LABELS[idx];
        }
    }
    BASE_FEE_BAND_LABELS[5]
}

/// Return the canonical burn-size bucket label for `reth_wei`.
#[must_use]
pub fn assign_size_bucket_label(reth_wei: u128) -> &'static str {
    for (idx, &upper) in SIZE_BUCKET_UPPER_WEI.iter().enumerate() {
        if reth_wei < upper {
            return SIZE_BUCKET_LABELS[idx];
        }
    }
    SIZE_BUCKET_LABELS[4]
}

/// Floored Beta-smoothed win probability in ppm matching `burn_win_model.smoothed_win_ppm`.
pub fn smoothed_win_ppm(
    wins: u64,
    trials: u64,
    prior_wins_ppm: u64,
    prior_strength: u64,
) -> Result<u64, RethBlockError> {
    if wins > trials {
        return Err(RethBlockError::InvalidInput(String::from(
            "wins must be <= trials",
        )));
    }
    if prior_wins_ppm > WIN_PPM_SCALE_U64 {
        return Err(RethBlockError::InvalidInput(String::from(
            "prior_wins_ppm must be in 0..=1_000_000",
        )));
    }
    let denom = u128::from(trials)
        .checked_add(u128::from(prior_strength))
        .ok_or(RethBlockError::Overflow("smoothed_win_denom"))?;
    if denom == 0 {
        return Ok(prior_wins_ppm);
    }
    let w_term = U256::from_u64(wins)
        .checked_mul(U256::from_u64(WIN_PPM_SCALE_U64))
        .ok_or(RethBlockError::Overflow("smoothed_win_num"))?;
    let p_term = U256::from_u64(prior_wins_ppm)
        .checked_mul(U256::from_u64(prior_strength))
        .ok_or(RethBlockError::Overflow("smoothed_win_prior"))?;
    let num = w_term
        .checked_add(p_term)
        .ok_or(RethBlockError::Overflow("smoothed_win_sum"))?;
    let q = num
        .checked_div(U256::from_u128(denom))
        .ok_or(RethBlockError::DivisionByZero("smoothed_win_ppm"))?;
    q.to_u64()
        .ok_or(RethBlockError::Overflow("smoothed_win_ppm"))
}

/// Outward-rounded 95% Wilson score interval `(lower_ppm, upper_ppm)` matching
/// `burn_win_model.wilson_bounds_ppm` bit-for-bit.
pub fn wilson_bounds_ppm(wins: u64, trials: u64) -> Result<(u64, u64), RethBlockError> {
    if wins > trials {
        return Err(RethBlockError::InvalidInput(String::from(
            "wins must be <= trials",
        )));
    }
    if trials == 0 {
        return Ok((0, WIN_PPM_SCALE_U64));
    }
    let n = U256::from_u64(trials);
    let w = U256::from_u64(wins);
    let n_minus_w = U256::from_u64(trials - wins);

    // x = 40_000 * w * (n - w) + 38_416 * n
    let term1 = U256::from_u64(40_000)
        .checked_mul(w)
        .and_then(|v| v.checked_mul(n_minus_w))
        .ok_or(RethBlockError::Overflow("wilson_x_term1"))?;
    let term2 = U256::from_u128(Z_SQUARED_NUM)
        .checked_mul(n)
        .ok_or(RethBlockError::Overflow("wilson_x_term2"))?;
    let x = term1
        .checked_add(term2)
        .ok_or(RethBlockError::Overflow("wilson_x"))?;

    // root = ceil_isqrt(ceil_div(10^12 * x, n))
    let scaled_x = mul_div_up(U256::from_u128(WILSON_SQRT_SCALE), x, n)
        .ok_or(RethBlockError::Overflow("wilson_scaled_x"))?;
    let isqrt_floor = scaled_x.isqrt();
    let isqrt_sq = isqrt_floor
        .checked_mul(isqrt_floor)
        .ok_or(RethBlockError::Overflow("wilson_isqrt_sq"))?;
    let root = if isqrt_sq == scaled_x {
        isqrt_floor
    } else {
        isqrt_floor
            .checked_add(U256::ONE)
            .ok_or(RethBlockError::Overflow("wilson_isqrt_ceil"))?
    };

    // center_num = 1_000_000 * (10_000 * w + 19_208)
    let center_inner = U256::from_u128(Z_SQUARED_DEN)
        .checked_mul(w)
        .and_then(|v| v.checked_add(U256::from_u128(WILSON_CENTER_OFFSET)))
        .ok_or(RethBlockError::Overflow("wilson_center_inner"))?;
    let center_num = U256::from_u64(WIN_PPM_SCALE_U64)
        .checked_mul(center_inner)
        .ok_or(RethBlockError::Overflow("wilson_center_num"))?;

    // half_num = 98 * root
    let half_num = U256::from_u128(WILSON_HALF_COEFF)
        .checked_mul(root)
        .ok_or(RethBlockError::Overflow("wilson_half_num"))?;

    // denominator = 10_000 * n + 38_416
    let denom = U256::from_u128(Z_SQUARED_DEN)
        .checked_mul(n)
        .and_then(|v| v.checked_add(U256::from_u128(Z_SQUARED_NUM)))
        .ok_or(RethBlockError::Overflow("wilson_denom"))?;

    let lower = if center_num <= half_num {
        0
    } else {
        let diff = center_num
            .checked_sub(half_num)
            .ok_or(RethBlockError::Overflow("wilson_lower_diff"))?;
        diff.checked_div(denom)
            .ok_or(RethBlockError::DivisionByZero("wilson_lower"))?
            .to_u64()
            .ok_or(RethBlockError::Overflow("wilson_lower_u64"))?
            .min(WIN_PPM_SCALE_U64)
    };

    let upper_sum = center_num
        .checked_add(half_num)
        .ok_or(RethBlockError::Overflow("wilson_upper_sum"))?;
    let upper_raw = upper_sum
        .ceil_div(denom)
        .ok_or(RethBlockError::Overflow("wilson_upper"))?;
    let upper = upper_raw
        .to_u64()
        .unwrap_or(WIN_PPM_SCALE_U64)
        .min(WIN_PPM_SCALE_U64);

    Ok((lower, upper))
}

// --------------------------------------------------------------------------- default helpers

const fn default_chain_id() -> u64 {
    DEFAULT_CHAIN_ID
}

const fn default_minipool_count() -> u64 {
    DEFAULT_MINIPOOL_COUNT
}

const fn default_eth_price_usd_micros() -> u128 {
    DEFAULT_ETH_PRICE_USD_MICROS
}

const fn default_expected_fills_per_rebalance() -> u64 {
    DEFAULT_EXPECTED_FILLS_PER_REBALANCE
}

const fn default_expected_hold_seconds() -> u64 {
    DEFAULT_EXPECTED_HOLD_SECONDS
}

const fn default_competitor_bribe_share_bps() -> u64 {
    DEFAULT_COMPETITOR_BRIBE_SHARE_BPS
}

const fn default_true() -> bool {
    true
}

// --------------------------------------------------------------------------- win & bribe models

/// One `(size_bucket, base_fee_band, burner_class)` win/trial cell matching `burn_win_model.WinCell`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WinModelCellInput {
    pub size_bucket: String,
    pub base_fee_band: String,
    pub burner_class: String,
    #[serde(with = "serde_strict_u64")]
    pub wins: u64,
    #[serde(with = "serde_strict_u64")]
    pub trials: u64,
}

/// Hierarchical pure-integer win-probability model matching `burn_win_model.BurnWinModel`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RethBlockWinModel {
    #[serde(with = "serde_strict_u64")]
    pub prior_wins_ppm: u64,
    #[serde(with = "serde_strict_u64")]
    pub prior_strength: u64,
    #[serde(with = "serde_strict_u64")]
    pub min_trials: u64,
    pub cells: Vec<WinModelCellInput>,
    pub size_marginals: Vec<WinModelCellInput>,
    pub global_cells: Vec<WinModelCellInput>,
}

#[inline]
fn size_bucket_index(s: &str) -> Option<usize> {
    match s {
        "0-0.01reth" => Some(0),
        "0.01-0.1reth" => Some(1),
        "0.1-1reth" => Some(2),
        "1-10reth" => Some(3),
        "10reth+" => Some(4),
        _ => None,
    }
}

#[inline]
fn base_fee_band_index(s: &str) -> Option<usize> {
    match s {
        "0-0.05gwei" => Some(0),
        "0.05-0.1gwei" => Some(1),
        "0.1-0.2gwei" => Some(2),
        "0.2-0.4gwei" => Some(3),
        "0.4-0.8gwei" => Some(4),
        "0.8gwei+" => Some(5),
        _ => None,
    }
}

#[inline]
fn win_class_index(s: &str) -> Option<usize> {
    match s {
        "inventory_like" => Some(0),
        "atomic_like" => Some(1),
        "unknown" => Some(2),
        "non_inventory" => Some(3),
        _ => None,
    }
}

#[inline]
fn bribe_class_index(s: &str) -> Option<usize> {
    match s {
        "inventory_like" => Some(0),
        "atomic_like" => Some(1),
        "unknown" => Some(2),
        _ => None,
    }
}

impl RethBlockWinModel {
    pub fn validate(&self) -> Result<(), RethBlockError> {
        if self.prior_wins_ppm > WIN_PPM_SCALE_U64 {
            return Err(RethBlockError::InvalidInput(String::from(
                "win_model.prior_wins_ppm must be in 0..=1_000_000",
            )));
        }
        if self.min_trials == 0 {
            return Err(RethBlockError::InvalidInput(String::from(
                "win_model.min_trials must be >= 1",
            )));
        }

        // Fixed 5 x 6 x 4 = 120 coordinate space: stack bitsets avoid all HashSet allocations.
        let mut seen_cells = [false; 120];
        for cell in &self.cells {
            let Some(si) = size_bucket_index(&cell.size_bucket) else {
                return Err(RethBlockError::InvalidInput(format!(
                    "win_model.cells unknown size_bucket '{}'",
                    cell.size_bucket
                )));
            };
            let Some(bi) = base_fee_band_index(&cell.base_fee_band) else {
                return Err(RethBlockError::InvalidInput(format!(
                    "win_model.cells unknown base_fee_band '{}'",
                    cell.base_fee_band
                )));
            };
            let Some(ci) = win_class_index(&cell.burner_class) else {
                return Err(RethBlockError::InvalidInput(format!(
                    "win_model.cells unknown burner_class '{}'",
                    cell.burner_class
                )));
            };
            if cell.wins > cell.trials {
                return Err(RethBlockError::InvalidInput(String::from(
                    "win_model.cells wins must be <= trials",
                )));
            }
            let slot = (si * 6 + bi) * 4 + ci;
            if seen_cells[slot] {
                return Err(RethBlockError::InvalidInput(format!(
                    "duplicate win_model cell ({}, {}, {})",
                    cell.size_bucket, cell.base_fee_band, cell.burner_class
                )));
            }
            seen_cells[slot] = true;
        }

        let mut seen_marginals = [false; 20];
        for cell in &self.size_marginals {
            let Some(si) = size_bucket_index(&cell.size_bucket) else {
                return Err(RethBlockError::InvalidInput(format!(
                    "win_model.size_marginals unknown size_bucket '{}'",
                    cell.size_bucket
                )));
            };
            if cell.base_fee_band != ALL_LABEL {
                return Err(RethBlockError::InvalidInput(format!(
                    "win_model.size_marginals base_fee_band must be 'all', got '{}'",
                    cell.base_fee_band
                )));
            }
            let Some(ci) = win_class_index(&cell.burner_class) else {
                return Err(RethBlockError::InvalidInput(format!(
                    "win_model.size_marginals unknown burner_class '{}'",
                    cell.burner_class
                )));
            };
            if cell.wins > cell.trials {
                return Err(RethBlockError::InvalidInput(String::from(
                    "win_model.size_marginals wins must be <= trials",
                )));
            }
            let slot = si * 4 + ci;
            if seen_marginals[slot] {
                return Err(RethBlockError::InvalidInput(format!(
                    "duplicate win_model size_marginal ({}, {})",
                    cell.size_bucket, cell.burner_class
                )));
            }
            seen_marginals[slot] = true;
        }

        let mut seen_globals = [false; 4];
        for cell in &self.global_cells {
            if cell.size_bucket != ALL_LABEL || cell.base_fee_band != ALL_LABEL {
                return Err(RethBlockError::InvalidInput(String::from(
                    "win_model.global_cells must have size_bucket='all' and base_fee_band='all'",
                )));
            }
            let Some(ci) = win_class_index(&cell.burner_class) else {
                return Err(RethBlockError::InvalidInput(format!(
                    "win_model.global_cells unknown burner_class '{}'",
                    cell.burner_class
                )));
            };
            if cell.wins > cell.trials {
                return Err(RethBlockError::InvalidInput(String::from(
                    "win_model.global_cells wins must be <= trials",
                )));
            }
            if seen_globals[ci] {
                return Err(RethBlockError::InvalidInput(format!(
                    "duplicate win_model global cell ({})",
                    cell.burner_class
                )));
            }
            seen_globals[ci] = true;
        }

        // Verify all required lookup coordinates exist for inventory_like (0) and non_inventory (3).
        for (ci, cls) in [(0usize, "inventory_like"), (3usize, "non_inventory")] {
            if !seen_globals[ci] {
                return Err(RethBlockError::InvalidInput(format!(
                    "win_model missing global cell for '{cls}'"
                )));
            }
            for (si, size) in SIZE_BUCKET_LABELS.iter().enumerate() {
                if !seen_marginals[si * 4 + ci] {
                    return Err(RethBlockError::InvalidInput(format!(
                        "win_model missing size_marginal for ({size}, {cls})"
                    )));
                }
                for (bi, band) in BASE_FEE_BAND_LABELS.iter().enumerate() {
                    if !seen_cells[(si * 6 + bi) * 4 + ci] {
                        return Err(RethBlockError::InvalidInput(format!(
                            "win_model missing cell for ({size}, {band}, {cls})"
                        )));
                    }
                }
            }
        }

        Ok(())
    }

    fn estimate(&self, cell: &WinModelCellInput) -> Result<(u64, u64, u64), RethBlockError> {
        let point = smoothed_win_ppm(
            cell.wins,
            cell.trials,
            self.prior_wins_ppm,
            self.prior_strength,
        )?;
        let (lower, upper) = wilson_bounds_ppm(cell.wins, cell.trials)?;
        Ok((point, lower.min(point), upper.max(point)))
    }

    fn find_cell<'a>(
        cells: &'a [WinModelCellInput],
        size: &str,
        band: &str,
        cls: &str,
    ) -> Result<&'a WinModelCellInput, RethBlockError> {
        cells
            .iter()
            .find(|c| c.size_bucket == size && c.base_fee_band == band && c.burner_class == cls)
            .ok_or_else(|| {
                RethBlockError::InvalidInput(format!(
                    "win_model missing cell ({size}, {band}, {cls})"
                ))
            })
    }

    pub fn win_probability_ppm(
        &self,
        size_wei: u128,
        base_fee_wei: u128,
        burner_class: &str,
    ) -> Result<(u64, u64, u64, WinLevel), RethBlockError> {
        let size = assign_size_bucket_label(size_wei);
        let band = assign_base_fee_band_label(base_fee_wei);
        for (level, slice, s_key, b_key) in [
            (WinLevel::Cell, self.cells.as_slice(), size, band),
            (
                WinLevel::SizeBucket,
                self.size_marginals.as_slice(),
                size,
                ALL_LABEL,
            ),
            (
                WinLevel::Global,
                self.global_cells.as_slice(),
                ALL_LABEL,
                ALL_LABEL,
            ),
        ] {
            let cell = Self::find_cell(slice, s_key, b_key, burner_class)?;
            if cell.trials >= self.min_trials {
                let (p, lo, hi) = self.estimate(cell)?;
                return Ok((p, lo, hi, level));
            }
        }
        Ok((self.prior_wins_ppm, 0, WIN_PPM_SCALE_U64, WinLevel::Prior))
    }

    pub fn resolve_win_override(
        &self,
        size_wei: u128,
        base_fee_wei: u128,
        use_lower_bound: bool,
    ) -> Result<WinOverride, RethBlockError> {
        let (inv_p, inv_lo, inv_hi, inv_lvl) =
            self.win_probability_ppm(size_wei, base_fee_wei, "inventory_like")?;
        let (atm_p, atm_lo, atm_hi, atm_lvl) =
            self.win_probability_ppm(size_wei, base_fee_wei, "non_inventory")?;
        Ok(WinOverride {
            inventory_win_ppm: inv_p,
            inventory_lower_ppm: inv_lo,
            inventory_upper_ppm: Some(inv_hi),
            inventory_win_level: Some(inv_lvl),
            atomic_win_ppm: atm_p,
            atomic_lower_ppm: Some(atm_lo),
            atomic_upper_ppm: Some(atm_hi),
            atomic_win_level: Some(atm_lvl),
            use_lower_bound,
        })
    }
}

/// Supported empirical nearest-rank quantile labels matching `burn_bribe_model.BribeQuantile`.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BribeQuantile {
    P25,
    #[default]
    P50,
    P75,
    P90,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BribeQuantileValuesU128 {
    #[serde(default, with = "serde_strict_opt_u128")]
    pub p25: Option<u128>,
    #[serde(default, with = "serde_strict_opt_u128")]
    pub p50: Option<u128>,
    #[serde(default, with = "serde_strict_opt_u128")]
    pub p75: Option<u128>,
    #[serde(default, with = "serde_strict_opt_u128")]
    pub p90: Option<u128>,
}

impl BribeQuantileValuesU128 {
    #[must_use]
    pub const fn get(&self, q: BribeQuantile) -> Option<u128> {
        match q {
            BribeQuantile::P25 => self.p25,
            BribeQuantile::P50 => self.p50,
            BribeQuantile::P75 => self.p75,
            BribeQuantile::P90 => self.p90,
        }
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BribeQuantileValuesU64 {
    #[serde(default, with = "serde_strict_opt_u64")]
    pub p25: Option<u64>,
    #[serde(default, with = "serde_strict_opt_u64")]
    pub p50: Option<u64>,
    #[serde(default, with = "serde_strict_opt_u64")]
    pub p75: Option<u64>,
    #[serde(default, with = "serde_strict_opt_u64")]
    pub p90: Option<u64>,
}

impl BribeQuantileValuesU64 {
    #[must_use]
    pub const fn get(&self, q: BribeQuantile) -> Option<u64> {
        match q {
            BribeQuantile::P25 => self.p25,
            BribeQuantile::P50 => self.p50,
            BribeQuantile::P75 => self.p75,
            BribeQuantile::P90 => self.p90,
        }
    }
}

/// One `(burner_class, base_fee_band)` empirical builder-payment cell matching `burn_bribe_model.BribeCell`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RethBlockBribeCell {
    pub burner_class: String,
    pub base_fee_band: String,
    #[serde(with = "serde_strict_u64")]
    pub n: u64,
    pub total_builder_payment_wei: BribeQuantileValuesU128,
    pub builder_payment_bps_of_eth_redeemed: BribeQuantileValuesU64,
}

/// 6-band empirical builder bribe model with deterministic `cell -> class -> global` fallback.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RethBlockBribeModel {
    #[serde(with = "serde_strict_u64")]
    pub min_samples: u64,
    #[serde(default)]
    pub quantile: BribeQuantile,
    pub cells: Vec<RethBlockBribeCell>,
    pub class_marginals: Vec<RethBlockBribeCell>,
    pub global_cell: RethBlockBribeCell,
}

impl RethBlockBribeModel {
    pub fn validate(&self) -> Result<(), RethBlockError> {
        if self.min_samples == 0 {
            return Err(RethBlockError::InvalidInput(String::from(
                "bribe_model.min_samples must be >= 1",
            )));
        }
        if self.global_cell.burner_class != ALL_LABEL || self.global_cell.base_fee_band != ALL_LABEL
        {
            return Err(RethBlockError::InvalidInput(String::from(
                "bribe_model.global_cell must have burner_class='all' and base_fee_band='all'",
            )));
        }
        if self
            .global_cell
            .total_builder_payment_wei
            .get(self.quantile)
            .is_none()
        {
            return Err(RethBlockError::InvalidInput(String::from(
                "bribe_model.global_cell missing total_builder_payment_wei for selected quantile",
            )));
        }

        // Fixed 3 x 6 = 18 coordinate space: stack bitsets avoid all HashSet allocations.
        let mut seen_cells = [false; 18];
        for cell in &self.cells {
            let Some(ci) = bribe_class_index(&cell.burner_class) else {
                return Err(RethBlockError::InvalidInput(format!(
                    "bribe_model.cells unknown burner_class '{}'",
                    cell.burner_class
                )));
            };
            let Some(bi) = base_fee_band_index(&cell.base_fee_band) else {
                return Err(RethBlockError::InvalidInput(format!(
                    "bribe_model.cells unknown base_fee_band '{}'",
                    cell.base_fee_band
                )));
            };
            let slot = ci * 6 + bi;
            if seen_cells[slot] {
                return Err(RethBlockError::InvalidInput(format!(
                    "duplicate bribe_model cell ({}, {})",
                    cell.burner_class, cell.base_fee_band
                )));
            }
            seen_cells[slot] = true;
            if cell.n >= self.min_samples
                && cell.total_builder_payment_wei.get(self.quantile).is_none()
            {
                return Err(RethBlockError::InvalidInput(format!(
                    "bribe_model cell ({}, {}) has n >= min_samples but missing payment quantile",
                    cell.burner_class, cell.base_fee_band
                )));
            }
        }

        let mut seen_marginals = [false; 3];
        for cell in &self.class_marginals {
            let Some(ci) = bribe_class_index(&cell.burner_class) else {
                return Err(RethBlockError::InvalidInput(format!(
                    "bribe_model.class_marginals unknown burner_class '{}'",
                    cell.burner_class
                )));
            };
            if cell.base_fee_band != ALL_LABEL {
                return Err(RethBlockError::InvalidInput(format!(
                    "bribe_model.class_marginals base_fee_band must be 'all', got '{}'",
                    cell.base_fee_band
                )));
            }
            if seen_marginals[ci] {
                return Err(RethBlockError::InvalidInput(format!(
                    "duplicate bribe_model class_marginal ({})",
                    cell.burner_class
                )));
            }
            seen_marginals[ci] = true;
            if cell.n >= self.min_samples
                && cell.total_builder_payment_wei.get(self.quantile).is_none()
            {
                return Err(RethBlockError::InvalidInput(format!(
                    "bribe_model class_marginal ({}) has n >= min_samples but missing payment quantile",
                    cell.burner_class
                )));
            }
        }

        for (ci, cls) in [(0usize, "inventory_like"), (1usize, "atomic_like")] {
            if !seen_marginals[ci] {
                return Err(RethBlockError::InvalidInput(format!(
                    "bribe_model missing class_marginal for '{cls}'"
                )));
            }
            for (bi, band) in BASE_FEE_BAND_LABELS.iter().enumerate() {
                if !seen_cells[ci * 6 + bi] {
                    return Err(RethBlockError::InvalidInput(format!(
                        "bribe_model missing cell ({cls}, {band})"
                    )));
                }
            }
        }

        Ok(())
    }

    pub fn estimate_required_builder_payment_wei(
        &self,
        burner_class: &str,
        base_fee_wei: u128,
        eth_redeemed_wei: u128,
    ) -> Result<u128, RethBlockError> {
        let band = assign_base_fee_band_label(base_fee_wei);
        let cell = self
            .cells
            .iter()
            .find(|c| c.burner_class == burner_class && c.base_fee_band == band)
            .ok_or_else(|| {
                RethBlockError::InvalidInput(format!(
                    "bribe_model missing cell ({burner_class}, {band})"
                ))
            })?;
        let class_cell = self
            .class_marginals
            .iter()
            .find(|c| c.burner_class == burner_class)
            .ok_or_else(|| {
                RethBlockError::InvalidInput(format!(
                    "bribe_model missing class_marginal ({burner_class})"
                ))
            })?;

        let chosen = if cell.n >= self.min_samples {
            cell
        } else if class_cell.n >= self.min_samples {
            class_cell
        } else {
            &self.global_cell
        };

        let abs_wei = chosen
            .total_builder_payment_wei
            .get(self.quantile)
            .ok_or_else(|| {
                RethBlockError::InvalidInput(String::from(
                    "selected bribe cell has no total_builder_payment_wei samples",
                ))
            })?;
        let bps_based_wei = match chosen
            .builder_payment_bps_of_eth_redeemed
            .get(self.quantile)
        {
            None => 0,
            Some(bps) => mul_div_up_u128(
                eth_redeemed_wei,
                u128::from(bps),
                BPS_SCALE,
                "bribe_bps_wei",
            )?,
        };
        Ok(abs_wei.max(bps_based_wei))
    }
}

// --------------------------------------------------------------------------- request / response types

/// Shared per-block EV parameters applied across every feasible plan in the split ladder.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RethBlockEvConfig {
    pub inventory_state: InventoryState,
    pub risk_policy: InventoryRiskPolicy,
    #[serde(default)]
    pub win_model: Option<RethBlockWinModel>,
    #[serde(default)]
    pub win_override: Option<WinOverride>,
    #[serde(default)]
    pub bribe_model: Option<RethBlockBribeModel>,
    #[serde(default, with = "serde_strict_opt_u128")]
    pub bribe_override_wei: Option<u128>,
    #[serde(default)]
    pub gas_profile: Option<GasProfile>,
    #[serde(default = "default_chain_id", with = "serde_strict_u64")]
    pub chain_id: u64,
    #[serde(default = "default_minipool_count", with = "serde_strict_u64")]
    pub minipool_count: u64,
    #[serde(default = "default_eth_price_usd_micros", with = "serde_strict_u128")]
    pub eth_price_usd_micros: u128,
    #[serde(
        default = "default_expected_fills_per_rebalance",
        with = "serde_strict_u64"
    )]
    pub expected_fills_per_rebalance: u64,
    #[serde(default = "default_expected_hold_seconds", with = "serde_strict_u64")]
    pub expected_hold_seconds: u64,
    #[serde(
        default = "default_competitor_bribe_share_bps",
        with = "serde_strict_u64"
    )]
    pub competitor_bribe_share_bps: u64,
    #[serde(default = "default_true")]
    pub use_lower_bound: bool,
    #[serde(default, with = "serde_strict_u128")]
    pub revert_cost_wei: u128,
    #[serde(default, with = "serde_strict_u128")]
    pub opportunity_cost_wei: u128,
}

impl RethBlockEvConfig {
    pub fn validate(&self) -> Result<GasProfile, RethBlockError> {
        if self.chain_id == 0 {
            return Err(RethBlockError::InvalidInput(String::from(
                "ev_config.chain_id must be positive",
            )));
        }
        if self.minipool_count > MAX_MINIPOOL_COUNT {
            return Err(RethBlockError::InvalidInput(format!(
                "ev_config.minipool_count must be in 0..={MAX_MINIPOOL_COUNT}"
            )));
        }
        if self.eth_price_usd_micros == 0 {
            return Err(RethBlockError::InvalidInput(String::from(
                "ev_config.eth_price_usd_micros must be positive",
            )));
        }
        if self.expected_fills_per_rebalance == 0 {
            return Err(RethBlockError::InvalidInput(String::from(
                "ev_config.expected_fills_per_rebalance must be positive",
            )));
        }
        if self.competitor_bribe_share_bps > BPS_SCALE_U64 {
            return Err(RethBlockError::InvalidInput(String::from(
                "ev_config.competitor_bribe_share_bps must be in 0..=10_000",
            )));
        }
        self.risk_policy.validate()?;
        let base_gp = match self.gas_profile {
            Some(gp) => {
                gp.validate()?;
                gp
            }
            None => calibrated_reth_gas_profile(self.minipool_count)?,
        };
        let _ = u128_to_i128(self.revert_cost_wei, "revert_cost_wei")?;
        let _ = u128_to_i128(self.opportunity_cost_wei, "opportunity_cost_wei")?;

        if self.win_model.is_some() && self.win_override.is_some() {
            return Err(RethBlockError::InvalidInput(String::from(
                "ev_config.win_model and ev_config.win_override are mutually exclusive",
            )));
        }
        if let Some(wm) = &self.win_model {
            wm.validate()?;
        }
        if let Some(wo) = &self.win_override {
            wo.validate()?;
        }
        if self.bribe_model.is_some() && self.bribe_override_wei.is_some() {
            return Err(RethBlockError::InvalidInput(String::from(
                "ev_config.bribe_model and ev_config.bribe_override_wei are mutually exclusive",
            )));
        }
        if let Some(bm) = &self.bribe_model {
            bm.validate()?;
        }
        if let Some(bo) = self.bribe_override_wei {
            let _ = u128_to_i128(bo, "bribe_override_wei")?;
        }
        Ok(base_gp)
    }
}

/// Strict unified full-block evaluation request accepted by `oasis_evaluate_reth_block_json`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RethBlockEvalRequest {
    #[serde(with = "serde_strict_u64")]
    pub block_number: u64,
    #[serde(with = "serde_strict_u128")]
    pub base_fee_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub protocol_rate_wad: u128,
    #[serde(default)]
    pub bitmap_scan: Option<ClBitmapScanRequest>,
    pub ladder: ClSplitLadderRequest,
    #[serde(default)]
    pub ev_config: Option<RethBlockEvConfig>,
}

/// Per-size EV decision output preserving exact `RethBurnDecision` + `burn_win_model` empirical
/// bribe fields.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct RethBlockBurnDecision {
    pub mode: ExecutionMode,
    pub regime_mode: ExecutionMode,
    #[serde(with = "serde_strict_i128")]
    pub inventory_ev_wei: i128,
    #[serde(with = "serde_strict_i128")]
    pub atomic_ev_wei: i128,
    #[serde(with = "serde_strict_i128")]
    pub inventory_net_wei: i128,
    #[serde(with = "serde_strict_i128")]
    pub atomic_net_wei: i128,
    pub inventory_win_ppm: u64,
    pub inventory_lower_ppm: u64,
    pub inventory_upper_ppm: u64,
    pub inventory_win_used_ppm: u64,
    pub inventory_win_level: WinLevel,
    pub atomic_win_ppm: u64,
    pub atomic_lower_ppm: u64,
    pub atomic_upper_ppm: u64,
    pub atomic_win_level: WinLevel,
    #[serde(with = "serde_strict_u128")]
    pub revert_cost_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub opportunity_cost_wei: u128,
    #[serde(with = "serde_strict_opt_u128")]
    pub bribe_override_wei: Option<u128>,
    pub bribe_source: &'static str,
    #[serde(with = "serde_strict_opt_u128")]
    pub empirical_inventory_bribe_wei: Option<u128>,
    #[serde(with = "serde_strict_opt_u128")]
    pub empirical_atomic_bribe_wei: Option<u128>,
    #[serde(with = "serde_strict_u128")]
    pub recommended_inventory_reth_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub recommended_atomic_reth_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub recommended_bribe_wei: u128,
    #[serde(with = "serde_strict_i128")]
    pub expected_net_profit_wei: i128,
    pub reasons: Vec<String>,
    pub regime: RegimeDecision,
    pub execution_eligible: bool,
    pub release_permitted: bool,
}

impl From<RethBurnDecision> for RethBlockBurnDecision {
    fn from(d: RethBurnDecision) -> Self {
        Self {
            mode: d.mode,
            regime_mode: d.regime_mode,
            inventory_ev_wei: d.inventory_ev_wei,
            atomic_ev_wei: d.atomic_ev_wei,
            inventory_net_wei: d.inventory_net_wei,
            atomic_net_wei: d.atomic_net_wei,
            inventory_win_ppm: d.inventory_win_ppm,
            inventory_lower_ppm: d.inventory_lower_ppm,
            inventory_upper_ppm: d.inventory_upper_ppm,
            inventory_win_used_ppm: d.inventory_win_used_ppm,
            inventory_win_level: d.inventory_win_level,
            atomic_win_ppm: d.atomic_win_ppm,
            atomic_lower_ppm: d.atomic_lower_ppm,
            atomic_upper_ppm: d.atomic_upper_ppm,
            atomic_win_level: d.atomic_win_level,
            revert_cost_wei: d.revert_cost_wei,
            opportunity_cost_wei: d.opportunity_cost_wei,
            bribe_override_wei: d.bribe_override_wei,
            bribe_source: BRIBE_SOURCE_STATIC,
            empirical_inventory_bribe_wei: None,
            empirical_atomic_bribe_wei: None,
            recommended_inventory_reth_wei: d.recommended_inventory_reth_wei,
            recommended_atomic_reth_wei: d.recommended_atomic_reth_wei,
            recommended_bribe_wei: d.recommended_bribe_wei,
            expected_net_profit_wei: d.expected_net_profit_wei,
            reasons: d.reasons,
            regime: d.regime,
            execution_eligible: false,
            release_permitted: false,
        }
    }
}

/// One per-size evaluation entry aligned 1:1 with `ladder.ladder`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct RethBlockSizeDecision {
    #[serde(with = "serde_strict_u256")]
    pub reth_out_wei: U256,
    pub feasible: bool,
    pub leg_count: usize,
    pub atomic_gas: Option<u64>,
    #[serde(with = "serde_strict_opt_u256")]
    pub dex_rate_wad: Option<U256>,
    pub spread_bps: Option<i128>,
    #[serde(with = "serde_strict_i128")]
    pub selected_ev_wei: i128,
    pub decision: Option<RethBlockBurnDecision>,
}

/// Strict JSON response returned by `oasis_evaluate_reth_block_json` and `evaluate_reth_block`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct RethBlockEvalResponse {
    pub schema: &'static str,
    pub block_number: u64,
    #[serde(with = "serde_strict_u128")]
    pub base_fee_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub protocol_rate_wad: u128,
    pub bitmap_scan: Option<ClBitmapScanResult>,
    pub ladder: ClSplitLadderResult,
    pub size_decisions: Vec<RethBlockSizeDecision>,
    #[serde(with = "serde_strict_opt_u256")]
    pub best_size_reth_wei: Option<U256>,
    pub best_mode: String,
    #[serde(with = "serde_strict_i128")]
    pub best_ev_wei: i128,
    pub execution_eligible: bool,
    pub release_permitted: bool,
}

// --------------------------------------------------------------------------- core engine

fn resolve_plan_atomic_gas(
    plan: &MultiVenueSplitPlan,
    route_gas: Option<ClRouteGas>,
    incremental_leg_gas: U256,
    base_gp: &GasProfile,
) -> Result<u64, RethBlockError> {
    let leg_count = plan.legs.len();
    if leg_count == 0 {
        return Err(RethBlockError::InvalidInput(String::from(
            "feasible split plan has zero legs",
        )));
    }
    if let Some(rg) = route_gas {
        let units = match leg_count {
            1 => {
                if plan.legs[0].protocol == Protocol::Ekubo {
                    rg.ekubo_single
                } else {
                    rg.single
                }
            }
            2 => rg.dual,
            3 => rg.tri,
            _ => {
                return Err(RethBlockError::InvalidInput(format!(
                    "unsupported route_gas leg count {leg_count}"
                )));
            }
        };
        return units
            .to_u64()
            .ok_or(RethBlockError::Overflow("route_gas_atomic_gas_u64"));
    }

    let inc_u64 = incremental_leg_gas
        .to_u64()
        .ok_or(RethBlockError::Overflow("incremental_leg_gas_u64"))?;
    let extra_legs = u64::try_from(leg_count.saturating_sub(1))
        .map_err(|_| RethBlockError::Overflow("extra_legs_u64"))?;
    let extra_gas = extra_legs
        .checked_mul(inc_u64)
        .ok_or(RethBlockError::Overflow("extra_leg_gas"))?;
    base_gp
        .atomic_gas
        .checked_add(extra_gas)
        .ok_or(RethBlockError::Overflow("plan_atomic_gas"))
}

struct DerivedRegimeNets {
    atomic_surplus: i128,
    atomic_net: i128,
    inventory_surplus: i128,
    inventory_net: i128,
}

fn derive_regime_nets(
    regime: &RegimeDecision,
    opp: &RethBurnOpportunity,
    policy: &InventoryRiskPolicy,
) -> Result<DerivedRegimeNets, RethBlockError> {
    let share_bps = u128::from(
        opp.competitor_bribe_share_bps
            .min(policy.max_bribe_share_bps),
    );
    let gross = u128_to_i128(regime.gross_spread_wei, "gross_spread_wei")?;
    let atomic_gas = u128_to_i128(regime.atomic_gas_cost_wei, "atomic_gas_cost_wei")?;
    let inv_gas = u128_to_i128(regime.inventory_gas_cost_wei, "inventory_gas_cost_wei")?;
    let rebal = u128_to_i128(regime.amortized_rebal_cost_wei, "amortized_rebal_cost_wei")?;

    let atomic_surplus = gross
        .checked_sub(atomic_gas)
        .ok_or(RethBlockError::Overflow("atomic_surplus"))?;
    let inventory_surplus = gross
        .checked_sub(inv_gas)
        .ok_or(RethBlockError::Overflow("inventory_surplus"))?
        .checked_sub(rebal)
        .ok_or(RethBlockError::Overflow("inventory_surplus"))?
        .checked_add(regime.net_carry_and_risk_wei)
        .ok_or(RethBlockError::Overflow("inventory_surplus"))?;

    let atomic_bribe = if atomic_surplus > 0 {
        mul_div_down_u128(atomic_surplus as u128, share_bps, BPS_SCALE, "atomic_bribe")?
    } else {
        0
    };
    let inventory_bribe = if inventory_surplus > 0 {
        mul_div_down_u128(
            inventory_surplus as u128,
            share_bps,
            BPS_SCALE,
            "inventory_bribe",
        )?
    } else {
        0
    };
    let atomic_net = atomic_surplus
        .checked_sub(u128_to_i128(atomic_bribe, "atomic_bribe")?)
        .ok_or(RethBlockError::Overflow("atomic_net"))?;
    let inventory_net = inventory_surplus
        .checked_sub(u128_to_i128(inventory_bribe, "inventory_bribe")?)
        .ok_or(RethBlockError::Overflow("inventory_net"))?;

    Ok(DerivedRegimeNets {
        atomic_surplus,
        atomic_net,
        inventory_surplus,
        inventory_net,
    })
}

/// Evaluate EV with empirical 6-band builder bribes, matching `burn_win_model.decide_with_win_model`
/// bit-for-bit (0 wei diff, identical reason strings and tie-breaks).
fn evaluate_plan_with_empirical_bribe_model(
    opp: &RethBurnOpportunity,
    ev: &RethBlockEvConfig,
    plan_gp: &GasProfile,
    bribe_model: &RethBlockBribeModel,
    resolved_win: Option<WinOverride>,
) -> Result<RethBlockBurnDecision, RethBlockError> {
    let regime = evaluate_inventory_vs_atomic_regime(
        opp,
        &ev.inventory_state,
        &ev.risk_policy,
        Some(plan_gp),
    )?;
    if regime.mode == ExecutionMode::Reject {
        let mut reasons = regime.rejection_reasons.clone();
        if resolved_win.is_some() {
            reasons.push(String::from("regime_reject"));
        }
        return Ok(RethBlockBurnDecision {
            mode: ExecutionMode::Reject,
            regime_mode: regime.mode,
            inventory_ev_wei: 0,
            atomic_ev_wei: 0,
            inventory_net_wei: 0,
            atomic_net_wei: 0,
            inventory_win_ppm: 0,
            inventory_lower_ppm: 0,
            inventory_upper_ppm: 0,
            inventory_win_used_ppm: 0,
            inventory_win_level: WinLevel::NotEvaluated,
            atomic_win_ppm: 0,
            atomic_lower_ppm: 0,
            atomic_upper_ppm: 0,
            atomic_win_level: WinLevel::NotEvaluated,
            revert_cost_wei: ev.revert_cost_wei,
            opportunity_cost_wei: ev.opportunity_cost_wei,
            bribe_override_wei: None,
            bribe_source: BRIBE_SOURCE_EMPIRICAL,
            empirical_inventory_bribe_wei: None,
            empirical_atomic_bribe_wei: None,
            recommended_inventory_reth_wei: 0,
            recommended_atomic_reth_wei: 0,
            recommended_bribe_wei: 0,
            expected_net_profit_wei: 0,
            reasons,
            regime,
            execution_eligible: false,
            release_permitted: false,
        });
    }

    let (inv_p, inv_lo, inv_hi, inv_used, inv_level, atm_p, atm_lo, atm_hi, atm_level) =
        if let Some(win) = resolved_win {
            let ip = win.inventory_win_ppm;
            let ilo = win.inventory_lower_ppm;
            let ihi = win.inventory_upper_ppm.unwrap_or(ip);
            let iused = if win.use_lower_bound { ilo } else { ip };
            let ilvl = win.inventory_win_level.unwrap_or(WinLevel::Cell);
            let ap = win.atomic_win_ppm;
            let alo = win.atomic_lower_ppm.unwrap_or(ap);
            let ahi = win.atomic_upper_ppm.unwrap_or(ap);
            let alvl = win.atomic_win_level.unwrap_or(WinLevel::Cell);
            (ip, ilo, ihi, iused, ilvl, ap, alo, ahi, alvl)
        } else {
            (
                WIN_PPM_SCALE_U64,
                WIN_PPM_SCALE_U64,
                WIN_PPM_SCALE_U64,
                WIN_PPM_SCALE_U64,
                WinLevel::NotEvaluated,
                WIN_PPM_SCALE_U64,
                WIN_PPM_SCALE_U64,
                WIN_PPM_SCALE_U64,
                WinLevel::NotEvaluated,
            )
        };

    let raw_nets = derive_regime_nets(&regime, opp, &ev.risk_policy)?;
    let expected_regime_net = if regime.mode == ExecutionMode::PureAtomic {
        raw_nets.atomic_net
    } else {
        raw_nets.inventory_net
    };
    if regime.expected_net_profit_wei != expected_regime_net {
        return Ok(RethBlockBurnDecision {
            mode: ExecutionMode::Reject,
            regime_mode: regime.mode,
            inventory_ev_wei: 0,
            atomic_ev_wei: 0,
            inventory_net_wei: 0,
            atomic_net_wei: 0,
            inventory_win_ppm: inv_p,
            inventory_lower_ppm: inv_lo,
            inventory_upper_ppm: inv_hi,
            inventory_win_used_ppm: inv_used,
            inventory_win_level: inv_level,
            atomic_win_ppm: atm_p,
            atomic_lower_ppm: atm_lo,
            atomic_upper_ppm: atm_hi,
            atomic_win_level: atm_level,
            revert_cost_wei: ev.revert_cost_wei,
            opportunity_cost_wei: ev.opportunity_cost_wei,
            bribe_override_wei: None,
            bribe_source: BRIBE_SOURCE_EMPIRICAL,
            empirical_inventory_bribe_wei: None,
            empirical_atomic_bribe_wei: None,
            recommended_inventory_reth_wei: 0,
            recommended_atomic_reth_wei: 0,
            recommended_bribe_wei: 0,
            expected_net_profit_wei: 0,
            reasons: vec![String::from("regime_net_mismatch")],
            regime,
            execution_eligible: false,
            release_permitted: false,
        });
    }

    let amount = opp.reth_burn_amount_wei as u128;
    let proto_u128 = opp.protocol_exchange_rate_wad as u128;
    let dex_u128 = opp.secondary_dex_rate_wad as u128;
    let eth_redeemed_wei = mul_div_down_u128(amount, proto_u128, WAD, "eth_redeemed_wei")?;

    let emp_inv_bribe = bribe_model.estimate_required_builder_payment_wei(
        "inventory_like",
        opp.base_fee_wei,
        eth_redeemed_wei,
    )?;
    let emp_atm_bribe = bribe_model.estimate_required_builder_payment_wei(
        "atomic_like",
        opp.base_fee_wei,
        eth_redeemed_wei,
    )?;
    let emp_inv_i128 = u128_to_i128(emp_inv_bribe, "empirical_inventory_bribe_wei")?;
    let emp_atm_i128 = u128_to_i128(emp_atm_bribe, "empirical_atomic_bribe_wei")?;

    let inventory_net = raw_nets
        .inventory_surplus
        .checked_sub(emp_inv_i128)
        .ok_or(RethBlockError::Overflow("empirical_inventory_net"))?;
    let atomic_net = raw_nets
        .atomic_surplus
        .checked_sub(emp_atm_i128)
        .ok_or(RethBlockError::Overflow("empirical_atomic_net"))?;

    let inventory_ev = expected_value_wei(
        inv_used,
        inventory_net,
        ev.revert_cost_wei,
        ev.opportunity_cost_wei,
    )?;
    let atomic_ev = expected_value_wei(
        atm_p,
        atomic_net,
        ev.revert_cost_wei,
        ev.opportunity_cost_wei,
    )?;

    let usable = ev
        .inventory_state
        .reth_balance_wei
        .saturating_sub(ev.risk_policy.min_dust_sentinel_wei);
    let spread_wad = proto_u128 - dex_u128;
    let spread_bps = mul_div_down_u128(spread_wad, BPS_SCALE, proto_u128, "spread_bps")?;
    let min_net_profit_i128 =
        u128_to_i128(ev.risk_policy.min_net_profit_wei, "min_net_profit_wei")?;

    let mut reasons = Vec::new();
    if usable == 0 {
        reasons.push(String::from("inventory_unavailable"));
    }
    if spread_bps > u128::from(ev.risk_policy.max_basis_stress_bps) {
        reasons.push(String::from("inventory_basis_stress"));
    }
    if inventory_net < min_net_profit_i128 {
        reasons.push(String::from("inventory_below_min_net_profit"));
    }
    if raw_nets.inventory_surplus <= 0 || emp_inv_i128 > raw_nets.inventory_surplus {
        reasons.push(String::from("inventory_empirical_bribe_unprofitable"));
    } else if emp_inv_bribe > regime.inventory_max_bribe_wei {
        reasons.push(String::from("inventory_bribe_exceeds_max_share"));
    }
    if inv_level == WinLevel::Prior {
        reasons.push(String::from("inventory_win_prior_only"));
    }
    let inventory_feasible = reasons.is_empty();

    let mut atomic_reasons = Vec::new();
    if raw_nets.atomic_surplus <= 0 || atomic_net < min_net_profit_i128 {
        atomic_reasons.push(String::from("atomic_below_min_net_profit"));
    }
    if raw_nets.atomic_surplus <= 0 || emp_atm_i128 > raw_nets.atomic_surplus {
        atomic_reasons.push(String::from("atomic_empirical_bribe_unprofitable"));
    } else if emp_atm_bribe > regime.atomic_max_bribe_wei {
        atomic_reasons.push(String::from("atomic_bribe_exceeds_max_share"));
    }
    if atm_level == WinLevel::Prior {
        atomic_reasons.push(String::from("atomic_win_prior_only"));
    }
    let atomic_feasible = atomic_reasons.is_empty();
    reasons.extend(atomic_reasons);

    let inventory_mode = if amount <= usable {
        ExecutionMode::LightInventory
    } else {
        ExecutionMode::HybridSplit
    };
    let inventory_ok = inventory_feasible && inventory_ev > 0;
    let atomic_ok = atomic_feasible && atomic_ev > 0;
    if inventory_feasible && !inventory_ok {
        reasons.push(String::from("inventory_ev_non_positive"));
    }
    if atomic_feasible && !atomic_ok {
        reasons.push(String::from("atomic_ev_non_positive"));
    }

    let mode = if regime.mode == ExecutionMode::HybridSplit && inventory_ok {
        reasons.push(String::from("regime_hybrid_preserved"));
        ExecutionMode::HybridSplit
    } else if inventory_ok && (!atomic_ok || inventory_ev > atomic_ev) {
        reasons.push(String::from("inventory_ev_selected"));
        inventory_mode
    } else if atomic_ok {
        reasons.push(String::from("atomic_ev_selected"));
        ExecutionMode::PureAtomic
    } else {
        return Ok(RethBlockBurnDecision {
            mode: ExecutionMode::Reject,
            regime_mode: regime.mode,
            inventory_ev_wei: inventory_ev,
            atomic_ev_wei: atomic_ev,
            inventory_net_wei: inventory_net,
            atomic_net_wei: atomic_net,
            inventory_win_ppm: inv_p,
            inventory_lower_ppm: inv_lo,
            inventory_upper_ppm: inv_hi,
            inventory_win_used_ppm: inv_used,
            inventory_win_level: inv_level,
            atomic_win_ppm: atm_p,
            atomic_lower_ppm: atm_lo,
            atomic_upper_ppm: atm_hi,
            atomic_win_level: atm_level,
            revert_cost_wei: ev.revert_cost_wei,
            opportunity_cost_wei: ev.opportunity_cost_wei,
            bribe_override_wei: None,
            bribe_source: BRIBE_SOURCE_EMPIRICAL,
            empirical_inventory_bribe_wei: Some(emp_inv_bribe),
            empirical_atomic_bribe_wei: Some(emp_atm_bribe),
            recommended_inventory_reth_wei: 0,
            recommended_atomic_reth_wei: 0,
            recommended_bribe_wei: 0,
            expected_net_profit_wei: 0,
            reasons,
            regime,
            execution_eligible: false,
            release_permitted: false,
        });
    };

    if mode != regime.mode {
        reasons.push(format!("regime_{}_overridden", regime.mode.as_str()));
    }

    let (inv_size, atm_size, bribe, net) = match mode {
        ExecutionMode::PureAtomic => (0, amount, emp_atm_bribe, atomic_net),
        ExecutionMode::LightInventory => (amount, 0, emp_inv_bribe, inventory_net),
        ExecutionMode::HybridSplit => (
            usable,
            amount
                .checked_sub(usable)
                .ok_or(RethBlockError::Overflow("hybrid_atomic_overflow"))?,
            emp_inv_bribe,
            inventory_net,
        ),
        ExecutionMode::Reject => (0, 0, 0, 0),
    };

    Ok(RethBlockBurnDecision {
        mode,
        regime_mode: regime.mode,
        inventory_ev_wei: inventory_ev,
        atomic_ev_wei: atomic_ev,
        inventory_net_wei: inventory_net,
        atomic_net_wei: atomic_net,
        inventory_win_ppm: inv_p,
        inventory_lower_ppm: inv_lo,
        inventory_upper_ppm: inv_hi,
        inventory_win_used_ppm: inv_used,
        inventory_win_level: inv_level,
        atomic_win_ppm: atm_p,
        atomic_lower_ppm: atm_lo,
        atomic_upper_ppm: atm_hi,
        atomic_win_level: atm_level,
        revert_cost_wei: ev.revert_cost_wei,
        opportunity_cost_wei: ev.opportunity_cost_wei,
        bribe_override_wei: None,
        bribe_source: BRIBE_SOURCE_EMPIRICAL,
        empirical_inventory_bribe_wei: Some(emp_inv_bribe),
        empirical_atomic_bribe_wei: Some(emp_atm_bribe),
        recommended_inventory_reth_wei: inv_size,
        recommended_atomic_reth_wei: atm_size,
        recommended_bribe_wei: bribe,
        expected_net_profit_wei: net,
        reasons,
        regime,
        execution_eligible: false,
        release_permitted: false,
    })
}

fn evaluate_plan_ev(
    opp: &RethBurnOpportunity,
    ev: &RethBlockEvConfig,
    plan_gp: &GasProfile,
) -> Result<RethBlockBurnDecision, RethBlockError> {
    let amount_u128 = opp.reth_burn_amount_wei as u128;
    let resolved_win = match (&ev.win_model, ev.win_override) {
        (Some(wm), None) => {
            Some(wm.resolve_win_override(amount_u128, opp.base_fee_wei, ev.use_lower_bound)?)
        }
        (None, Some(wo)) => Some(wo),
        (None, None) => None,
        (Some(_), Some(_)) => {
            return Err(RethBlockError::InvalidInput(String::from(
                "ev_config.win_model and ev_config.win_override are mutually exclusive",
            )));
        }
    };

    if let Some(bm) = &ev.bribe_model {
        return evaluate_plan_with_empirical_bribe_model(opp, ev, plan_gp, bm, resolved_win);
    }

    let burn_req = RethBurnRequest {
        opportunity: *opp,
        state: ev.inventory_state,
        policy: ev.risk_policy,
        gas_profile: Some(*plan_gp),
        win_override: resolved_win,
        bribe_override_wei: ev.bribe_override_wei,
        revert_cost_wei: ev.revert_cost_wei,
        opportunity_cost_wei: ev.opportunity_cost_wei,
    };
    let decision = evaluate_reth_burn_ev(&burn_req)?;
    Ok(RethBlockBurnDecision::from(decision))
}

fn selected_decision_ev_wei(decision: &RethBlockBurnDecision) -> i128 {
    match decision.mode {
        ExecutionMode::PureAtomic => decision.atomic_ev_wei,
        ExecutionMode::LightInventory | ExecutionMode::HybridSplit => decision.inventory_ev_wei,
        ExecutionMode::Reject => 0,
    }
}

/// Evaluate an entire rETH block in ONE resident Rust pass: optional hardware tickBitmap scan,
/// single-parse batched multi-tick split ladder (`ProtocolFee` + Wave 18 `route_gas`), and
/// per-size regime + win-model + 6-band empirical bribe EV ranking.
///
/// Always enforces `execution_eligible = false` and `release_permitted = false`.
pub fn evaluate_reth_block(
    req: &RethBlockEvalRequest,
) -> Result<RethBlockEvalResponse, RethBlockError> {
    if req.protocol_rate_wad == 0 {
        return Err(RethBlockError::InvalidInput(String::from(
            "protocol_rate_wad must be >= 1",
        )));
    }
    let proto_i128 = u128_to_i128(req.protocol_rate_wad, "protocol_rate_wad")?;
    let base_fee_u256 = U256::from_u128(req.base_fee_wei);
    let proto_u256 = U256::from_u128(req.protocol_rate_wad);

    if req.ladder.base_fee_wei != base_fee_u256 {
        return Err(RethBlockError::InvalidInput(format!(
            "ladder.base_fee_wei ({}) does not match block base_fee_wei ({})",
            req.ladder.base_fee_wei.to_dec_string(),
            req.base_fee_wei
        )));
    }
    if req.ladder.exchange_rate_wad != proto_u256 {
        return Err(RethBlockError::InvalidInput(format!(
            "ladder.exchange_rate_wad ({}) does not match block protocol_rate_wad ({})",
            req.ladder.exchange_rate_wad.to_dec_string(),
            req.protocol_rate_wad
        )));
    }

    // Validate EV config upfront so malformed configs fail closed regardless of ladder feasibility.
    let base_gp = match &req.ev_config {
        Some(ev) => Some(ev.validate()?),
        None => None,
    };

    // 1. Optional Pass-1 hardware tickBitmap scan in the same FFI call.
    let bitmap_scan = match &req.bitmap_scan {
        Some(bm_req) => Some(scan_tick_bitmaps(bm_req)?),
        None => None,
    };

    // 2. Single-parse batched multi-tick split ladder with full ProtocolFee + Wave 18 route_gas.
    let ladder = optimize_cl_split_ladder(&req.ladder)?;

    // 3. Per-size EV evaluation & deterministic best-EV winner selection.
    let wad_u256 = U256::from_u128(WAD);
    let mut size_decisions = Vec::with_capacity(ladder.ladder.len());
    let mut best: Option<(i128, U256, &'static str)> = None;

    for plan in &ladder.ladder {
        let reth_out_wei = plan.total_reth_out_wei;
        let leg_count = plan.legs.len();

        let Some(total_eth_in_wei) = plan
            .total_eth_in_wei
            .filter(|_| plan.feasible && leg_count > 0)
        else {
            size_decisions.push(RethBlockSizeDecision {
                reth_out_wei,
                feasible: plan.feasible,
                leg_count,
                atomic_gas: None,
                dex_rate_wad: None,
                spread_bps: None,
                selected_ev_wei: 0,
                decision: None,
            });
            continue;
        };

        let dex_rate_wad = mul_div_up(total_eth_in_wei, wad_u256, reth_out_wei)
            .ok_or(RethBlockError::Overflow("dex_rate_wad"))?;
        let spread_bps = compute_spread_bps(proto_u256, dex_rate_wad)?;

        let (Some(ev), Some(gp_base)) = (&req.ev_config, &base_gp) else {
            size_decisions.push(RethBlockSizeDecision {
                reth_out_wei,
                feasible: true,
                leg_count,
                atomic_gas: None,
                dex_rate_wad: Some(dex_rate_wad),
                spread_bps: Some(spread_bps),
                selected_ev_wei: 0,
                decision: None,
            });
            continue;
        };

        let plan_atomic_gas = resolve_plan_atomic_gas(
            plan,
            req.ladder.route_gas,
            req.ladder.incremental_leg_gas,
            gp_base,
        )?;
        let plan_gp = GasProfile {
            atomic_gas: plan_atomic_gas,
            inventory_gas: gp_base.inventory_gas,
            replenish_swap_gas: gp_base.replenish_swap_gas,
            dust_sentinel_saved_gas: gp_base.dust_sentinel_saved_gas,
        };
        plan_gp.validate()?;

        let amount_u128 = reth_out_wei
            .to_u128()
            .ok_or(RethBlockError::Overflow("reth_out_wei_u128"))?;
        let amount_i128 = u128_to_i128(amount_u128, "reth_out_wei_i128")?;

        // Extreme negative-spread quote exceeding i128::MAX cannot be profitable; skip cleanly.
        let Some(dex_rate_i128) = dex_rate_wad.to_u128().and_then(|v| i128::try_from(v).ok())
        else {
            size_decisions.push(RethBlockSizeDecision {
                reth_out_wei,
                feasible: true,
                leg_count,
                atomic_gas: Some(plan_atomic_gas),
                dex_rate_wad: Some(dex_rate_wad),
                spread_bps: Some(spread_bps),
                selected_ev_wei: 0,
                decision: None,
            });
            continue;
        };

        let opp = RethBurnOpportunity {
            chain_id: ev.chain_id,
            block_number: req.block_number,
            base_fee_wei: req.base_fee_wei,
            minipool_count: ev.minipool_count,
            reth_burn_amount_wei: amount_i128,
            protocol_exchange_rate_wad: proto_i128,
            secondary_dex_rate_wad: dex_rate_i128,
            eth_price_usd_micros: ev.eth_price_usd_micros,
            expected_fills_per_rebalance: ev.expected_fills_per_rebalance,
            expected_hold_seconds: ev.expected_hold_seconds,
            competitor_bribe_share_bps: ev.competitor_bribe_share_bps,
        };

        let decision = evaluate_plan_ev(&opp, ev, &plan_gp)?;
        let selected_ev_wei = selected_decision_ev_wei(&decision);

        if decision.mode != ExecutionMode::Reject && selected_ev_wei > 0 {
            let is_better = match best {
                None => true,
                Some((best_ev, best_size, _)) => {
                    selected_ev_wei > best_ev
                        || (selected_ev_wei == best_ev && reth_out_wei < best_size)
                }
            };
            if is_better {
                best = Some((selected_ev_wei, reth_out_wei, decision.mode.as_str()));
            }
        }

        size_decisions.push(RethBlockSizeDecision {
            reth_out_wei,
            feasible: true,
            leg_count,
            atomic_gas: Some(plan_atomic_gas),
            dex_rate_wad: Some(dex_rate_wad),
            spread_bps: Some(spread_bps),
            selected_ev_wei,
            decision: Some(decision),
        });
    }

    let (best_size_reth_wei, best_mode, best_ev_wei) = match best {
        Some((ev_wei, size, mode_str)) => (Some(size), String::from(mode_str), ev_wei),
        None => (None, String::from("skip"), 0),
    };

    Ok(RethBlockEvalResponse {
        schema: RETH_BLOCK_EVAL_SCHEMA,
        block_number: req.block_number,
        base_fee_wei: req.base_fee_wei,
        protocol_rate_wad: req.protocol_rate_wad,
        bitmap_scan,
        ladder,
        size_decisions,
        best_size_reth_wei,
        best_mode,
        best_ev_wei,
        execution_eligible: false,
        release_permitted: false,
    })
}

// --------------------------------------------------------------------------- unit tests

#[cfg(test)]
mod tests {
    use std::collections::BTreeMap;

    use super::*;
    use crate::cl_bitmap::{BitmapWordInput, VenueBitmapScanInput};
    use crate::cl_depth::{
        ClDepthPoolInput, EKUBO_ETH_RETH_FEE_U64, EKUBO_ETH_RETH_VENUE, Orientation,
    };
    use crate::cl_multitick::TickLiquidityDelta;

    const BLOCK_26701700_NUMBER: u64 = 26_701_700;
    const BLOCK_26701700_RATE_WAD: u128 = 1_178_421_092_960_049_621;
    const BLOCK_26701700_BASE_FEE_WEI: u128 = 180_903_106;
    const BLOCK_26701700_EKUBO_FIXED_DEC: &str = "314407131969620132676481290300135833600";

    fn block_26701700_pools() -> Vec<ClDepthPoolInput> {
        vec![
            ClDepthPoolInput {
                venue: String::from("univ3_100"),
                usable: true,
                orientation: Some(String::from("reth_weth")),
                protocol: Some(String::from("univ3")),
                tick: Some(1_571),
                tick_spacing: Some(1),
                liquidity: Some(207_231_076_146_990_996_711),
                sqrt_price_x96: Some(U256::from_u128(85_702_342_881_059_841_580_779_280_873)),
                fee_pips: Some(100),
                protocol_fee: None,
                fixed_sqrt_ratio_x128: None,
                sqrt_ratio_raw: None,
                fee_u64: None,
                ekubo_state_word_hex: None,
                pool_id: None,
            },
            ClDepthPoolInput {
                venue: String::from("univ3_500"),
                usable: true,
                orientation: Some(String::from("reth_weth")),
                protocol: Some(String::from("univ3")),
                tick: Some(1_565),
                tick_spacing: Some(10),
                liquidity: Some(37_547_080_933_288_728_225),
                sqrt_price_x96: Some(U256::from_u128(85_676_865_908_652_619_632_824_780_235)),
                fee_pips: Some(500),
                protocol_fee: None,
                fixed_sqrt_ratio_x128: None,
                sqrt_ratio_raw: None,
                fee_u64: None,
                ekubo_state_word_hex: None,
                pool_id: None,
            },
            ClDepthPoolInput {
                venue: String::from("univ4_eth_reth_c1acf514"),
                usable: true,
                orientation: Some(String::from("eth_reth")),
                protocol: Some(String::from("univ4")),
                tick: Some(-1_369),
                tick_spacing: Some(205),
                liquidity: Some(3_644_117_579_514_972_831_030),
                sqrt_price_x96: Some(U256::from_u128(73_988_455_748_230_334_615_423_663_893)),
                fee_pips: Some(20_500),
                protocol_fee: Some(4_097_000),
                fixed_sqrt_ratio_x128: None,
                sqrt_ratio_raw: None,
                fee_u64: None,
                ekubo_state_word_hex: None,
                pool_id: None,
            },
            ClDepthPoolInput {
                venue: String::from("univ4_eth_reth_e8cd99d0"),
                usable: true,
                orientation: Some(String::from("eth_reth")),
                protocol: Some(String::from("univ4")),
                tick: Some(-1_563),
                tick_spacing: Some(10),
                liquidity: Some(12_664_809_691_715_895_223),
                sqrt_price_x96: Some(U256::from_u128(73_273_101_186_649_378_996_118_074_412)),
                fee_pips: Some(500),
                protocol_fee: Some(512_125),
                fixed_sqrt_ratio_x128: None,
                sqrt_ratio_raw: None,
                fee_u64: None,
                ekubo_state_word_hex: None,
                pool_id: None,
            },
            ClDepthPoolInput {
                venue: String::from(EKUBO_ETH_RETH_VENUE),
                usable: true,
                orientation: Some(String::from("eth_reth")),
                protocol: Some(String::from("ekubo")),
                tick: Some(-158_175),
                tick_spacing: Some(1_000),
                liquidity: Some(2_998_579_885_061_731_080_014),
                sqrt_price_x96: None,
                fee_pips: None,
                protocol_fee: None,
                fixed_sqrt_ratio_x128: Some(
                    U256::from_dec_str(BLOCK_26701700_EKUBO_FIXED_DEC).unwrap(),
                ),
                sqrt_ratio_raw: None,
                fee_u64: Some(EKUBO_ETH_RETH_FEE_U64),
                ekubo_state_word_hex: None,
                pool_id: None,
            },
        ]
    }

    fn block_26701700_deltas() -> BTreeMap<String, Vec<TickLiquidityDelta>> {
        BTreeMap::from([
            (
                String::from(EKUBO_ETH_RETH_VENUE),
                vec![
                    TickLiquidityDelta::new(-166_000, 0),
                    TickLiquidityDelta::new(-165_000, 663_471_091_074_101_103_983),
                    TickLiquidityDelta::new(-164_000, 1_231_518_171_624_183_143_352),
                    TickLiquidityDelta::new(-163_000, 44_800_224_225_427_293_606),
                    TickLiquidityDelta::new(-162_000, 107_122_770_778_636_906_343),
                    TickLiquidityDelta::new(-161_000, 0),
                    TickLiquidityDelta::new(-160_000, 0),
                    TickLiquidityDelta::new(-159_000, 0),
                ],
            ),
            (
                String::from("univ3_100"),
                vec![
                    TickLiquidityDelta::new(1_572, -207_230_842_049_758_324_360),
                    TickLiquidityDelta::new(1_604, 467_414_764_884_382_081_086_822),
                    TickLiquidityDelta::new(1_609, -467_414_764_884_382_081_086_822),
                    TickLiquidityDelta::new(1_612, 41_018_424_576_100_028_816_951),
                    TickLiquidityDelta::new(1_616, 43_326_871_069_278_439_063_297),
                    TickLiquidityDelta::new(1_618, 46_140_120_558_218_580_558_699),
                    TickLiquidityDelta::new(1_619, 897_680_878_300_143_488_732_965),
                    TickLiquidityDelta::new(1_620, 20_818_451_687_712_353_092_153),
                ],
            ),
            (
                String::from("univ3_500"),
                vec![
                    TickLiquidityDelta::new(1_590, 145_184_812_197_075_760_684),
                    TickLiquidityDelta::new(1_690, -145_184_812_197_075_760_684),
                    TickLiquidityDelta::new(1_930, -30_746_583_760_054_322_625),
                    TickLiquidityDelta::new(2_870, -6_787_419_675_110_510_402),
                ],
            ),
            (
                String::from("univ4_eth_reth_c1acf514"),
                vec![TickLiquidityDelta::new(
                    -1_435,
                    3_644_117_579_514_972_831_030,
                )],
            ),
            (
                String::from("univ4_eth_reth_e8cd99d0"),
                vec![
                    TickLiquidityDelta::new(-3_570, 12_090_889_806_664_868_265),
                    TickLiquidityDelta::new(-1_830, 410_327_087_092_509_836),
                    TickLiquidityDelta::new(-1_660, 163_592_797_958_517_122),
                ],
            ),
        ])
    }

    fn sample_win_model() -> RethBlockWinModel {
        let mut cells = Vec::new();
        let mut size_marginals = Vec::new();
        for size in SIZE_BUCKET_LABELS {
            for band in BASE_FEE_BAND_LABELS {
                let (inv_w, atm_w, n) = if size == "0.1-1reth" || size == "0.01-0.1reth" {
                    (8, 2, 10)
                } else {
                    (2, 8, 10)
                };
                cells.push(WinModelCellInput {
                    size_bucket: String::from(size),
                    base_fee_band: String::from(band),
                    burner_class: String::from("inventory_like"),
                    wins: inv_w,
                    trials: n,
                });
                cells.push(WinModelCellInput {
                    size_bucket: String::from(size),
                    base_fee_band: String::from(band),
                    burner_class: String::from("non_inventory"),
                    wins: atm_w,
                    trials: n,
                });
            }
            size_marginals.push(WinModelCellInput {
                size_bucket: String::from(size),
                base_fee_band: String::from("all"),
                burner_class: String::from("inventory_like"),
                wins: 24,
                trials: 60,
            });
            size_marginals.push(WinModelCellInput {
                size_bucket: String::from(size),
                base_fee_band: String::from("all"),
                burner_class: String::from("non_inventory"),
                wins: 36,
                trials: 60,
            });
        }
        let global_cells = vec![
            WinModelCellInput {
                size_bucket: String::from("all"),
                base_fee_band: String::from("all"),
                burner_class: String::from("inventory_like"),
                wins: 120,
                trials: 300,
            },
            WinModelCellInput {
                size_bucket: String::from("all"),
                base_fee_band: String::from("all"),
                burner_class: String::from("non_inventory"),
                wins: 180,
                trials: 300,
            },
        ];
        RethBlockWinModel {
            prior_wins_ppm: 500_000,
            prior_strength: 2,
            min_trials: 1,
            cells,
            size_marginals,
            global_cells,
        }
    }

    fn sample_bribe_model() -> RethBlockBribeModel {
        let mut cells = Vec::new();
        for cls in ["inventory_like", "atomic_like"] {
            for (idx, band) in BASE_FEE_BAND_LABELS.iter().enumerate() {
                let abs_wei = if cls == "inventory_like" {
                    20_000_000_000_000u128 + (idx as u128) * 5_000_000_000_000
                } else {
                    50_000_000_000_000u128 + (idx as u128) * 10_000_000_000_000
                };
                let bps = if cls == "inventory_like" { 2u64 } else { 4u64 };
                cells.push(RethBlockBribeCell {
                    burner_class: String::from(cls),
                    base_fee_band: String::from(*band),
                    n: 5,
                    total_builder_payment_wei: BribeQuantileValuesU128 {
                        p25: Some(abs_wei / 2),
                        p50: Some(abs_wei),
                        p75: Some(abs_wei * 2),
                        p90: Some(abs_wei * 3),
                    },
                    builder_payment_bps_of_eth_redeemed: BribeQuantileValuesU64 {
                        p25: Some(bps),
                        p50: Some(bps),
                        p75: Some(bps + 1),
                        p90: Some(bps + 2),
                    },
                });
            }
        }
        let class_marginals = vec![
            RethBlockBribeCell {
                burner_class: String::from("inventory_like"),
                base_fee_band: String::from("all"),
                n: 30,
                total_builder_payment_wei: BribeQuantileValuesU128 {
                    p25: Some(15_000_000_000_000),
                    p50: Some(30_000_000_000_000),
                    p75: Some(60_000_000_000_000),
                    p90: Some(90_000_000_000_000),
                },
                builder_payment_bps_of_eth_redeemed: BribeQuantileValuesU64 {
                    p25: Some(2),
                    p50: Some(2),
                    p75: Some(3),
                    p90: Some(4),
                },
            },
            RethBlockBribeCell {
                burner_class: String::from("atomic_like"),
                base_fee_band: String::from("all"),
                n: 30,
                total_builder_payment_wei: BribeQuantileValuesU128 {
                    p25: Some(35_000_000_000_000),
                    p50: Some(70_000_000_000_000),
                    p75: Some(140_000_000_000_000),
                    p90: Some(210_000_000_000_000),
                },
                builder_payment_bps_of_eth_redeemed: BribeQuantileValuesU64 {
                    p25: Some(4),
                    p50: Some(4),
                    p75: Some(5),
                    p90: Some(6),
                },
            },
        ];
        let global_cell = RethBlockBribeCell {
            burner_class: String::from("all"),
            base_fee_band: String::from("all"),
            n: 60,
            total_builder_payment_wei: BribeQuantileValuesU128 {
                p25: Some(25_000_000_000_000),
                p50: Some(50_000_000_000_000),
                p75: Some(100_000_000_000_000),
                p90: Some(150_000_000_000_000),
            },
            builder_payment_bps_of_eth_redeemed: BribeQuantileValuesU64 {
                p25: Some(3),
                p50: Some(3),
                p75: Some(4),
                p90: Some(5),
            },
        };
        RethBlockBribeModel {
            min_samples: 1,
            quantile: BribeQuantile::P50,
            cells,
            class_marginals,
            global_cell,
        }
    }

    fn sample_ev_config(with_bribe_model: bool) -> RethBlockEvConfig {
        RethBlockEvConfig {
            inventory_state: InventoryState {
                reth_balance_wei: 1_077_000_000_000_000_001,
                eth_balance_wei: 652_000_000_000_000_000,
                cumulative_burned_reth_wei: 0,
                unrebalanced_fill_count: 0,
                last_rebal_timestamp_s: 0,
            },
            risk_policy: InventoryRiskPolicy {
                max_inventory_eth_wei: 5 * WAD,
                min_dust_sentinel_wei: 1,
                max_basis_stress_bps: 200,
                max_unrebalanced_fills: 8,
                target_rebal_base_fee_wei: 100_000_000,
                annual_staking_carry_bps: 300,
                annual_capital_cost_bps: 500,
                min_net_profit_wei: 1,
                max_bribe_share_bps: 9_500,
            },
            win_model: Some(sample_win_model()),
            win_override: None,
            bribe_model: if with_bribe_model {
                Some(sample_bribe_model())
            } else {
                None
            },
            bribe_override_wei: None,
            gas_profile: Some(GasProfile {
                atomic_gas: 215_320,
                inventory_gas: 201_968,
                replenish_swap_gas: 130_000,
                dust_sentinel_saved_gas: 17_100,
            }),
            chain_id: 1,
            minipool_count: 1,
            eth_price_usd_micros: 3_000_000_000,
            expected_fills_per_rebalance: 8,
            expected_hold_seconds: 3_600,
            competitor_bribe_share_bps: 8_500,
            use_lower_bound: true,
            revert_cost_wei: 0,
            opportunity_cost_wei: 0,
        }
    }

    #[test]
    fn full_block_26701700_bitmap_ladder_route_gas_and_empirical_bribe() {
        let route_gas = ClRouteGas {
            single: U256::from_u64(215_320),
            ekubo_single: U256::from_u64(326_836),
            dual: U256::from_u64(263_820),
            tri: U256::from_u64(406_678),
        };
        let req = RethBlockEvalRequest {
            block_number: BLOCK_26701700_NUMBER,
            base_fee_wei: BLOCK_26701700_BASE_FEE_WEI,
            protocol_rate_wad: BLOCK_26701700_RATE_WAD,
            bitmap_scan: Some(ClBitmapScanRequest {
                max_ticks_per_venue: 8,
                venues: vec![VenueBitmapScanInput {
                    venue: String::from("univ4_eth_reth_c1acf514"),
                    orientation: Orientation::EthReth,
                    tick: -1_369,
                    tick_spacing: 205,
                    words: vec![BitmapWordInput {
                        word_pos: -1,
                        word: U256::ONE.checked_shl(249).unwrap(),
                    }],
                    max_ticks_per_venue: None,
                    initial_liquidity: Some(3_644_117_579_514_972_831_030),
                    tick_liquidity_deltas: Some(vec![TickLiquidityDelta::new(
                        -1_435,
                        3_644_117_579_514_972_831_030,
                    )]),
                }],
            }),
            ladder: ClSplitLadderRequest {
                exchange_rate_wad: U256::from_u128(BLOCK_26701700_RATE_WAD),
                base_fee_wei: U256::from_u128(BLOCK_26701700_BASE_FEE_WEI),
                pools: block_26701700_pools(),
                probe_sizes_reth_wei: vec![
                    U256::from_u128(100_000_000_000_000_000),
                    U256::from_u128(1_000_000_000_000_000_000),
                    U256::from_u128(5_000_000_000_000_000_000),
                    U256::from_u128(20_000_000_000_000_000_000),
                ],
                incremental_leg_gas: U256::from_u64(48_500),
                route_gas: Some(route_gas),
                max_legs: 3,
                grid_chunks: 20,
                max_tick_steps: 64,
                tick_deltas_by_venue: Some(block_26701700_deltas()),
            },
            ev_config: Some(sample_ev_config(true)),
        };

        let resp = evaluate_reth_block(&req).expect("block eval succeeds");
        assert_eq!(resp.schema, RETH_BLOCK_EVAL_SCHEMA);
        assert_eq!(resp.block_number, BLOCK_26701700_NUMBER);
        assert_eq!(resp.base_fee_wei, BLOCK_26701700_BASE_FEE_WEI);
        assert_eq!(resp.protocol_rate_wad, BLOCK_26701700_RATE_WAD);
        assert!(!resp.execution_eligible);
        assert!(!resp.release_permitted);

        let bm = resp.bitmap_scan.as_ref().expect("bitmap scan populated");
        assert_eq!(bm.results[0].initialized_ticks, vec![-1_435]);
        assert_eq!(bm.results[0].liquidity_cliff_tick, Some(-1_435));

        assert_eq!(resp.size_decisions.len(), 4);
        for (sd, plan) in resp.size_decisions.iter().zip(resp.ladder.ladder.iter()) {
            assert_eq!(sd.reth_out_wei, plan.total_reth_out_wei);
            assert_eq!(sd.feasible, plan.feasible);
            assert_eq!(sd.leg_count, plan.legs.len());
            assert!(sd.feasible);
            let expected_gas = match plan.legs.len() {
                1 => {
                    if plan.legs[0].protocol == Protocol::Ekubo {
                        326_836
                    } else {
                        215_320
                    }
                }
                2 => 263_820,
                3 => 406_678,
                _ => unreachable!(),
            };
            assert_eq!(sd.atomic_gas, Some(expected_gas));
            let dec = sd.decision.as_ref().expect("decision present");
            assert_eq!(dec.bribe_source, BRIBE_SOURCE_EMPIRICAL);
            assert!(!dec.execution_eligible);
            assert!(!dec.release_permitted);
        }
        assert!(resp.best_size_reth_wei.is_some());
        assert_ne!(resp.best_mode, "skip");
        assert!(resp.best_ev_wei > 0);
    }

    #[test]
    fn negative_spread_and_infeasible_plans_skip_cleanly_without_panicking() {
        // Set protocol_rate_wad far BELOW pool price (~1.178) so every feasible size has negative spread.
        let low_rate = 1_000_000_000_000_000_000u128; // 1.0 ETH/rETH -> huge negative spread!
        let req = RethBlockEvalRequest {
            block_number: BLOCK_26701700_NUMBER,
            base_fee_wei: BLOCK_26701700_BASE_FEE_WEI,
            protocol_rate_wad: low_rate,
            bitmap_scan: None,
            ladder: ClSplitLadderRequest {
                exchange_rate_wad: U256::from_u128(low_rate),
                base_fee_wei: U256::from_u128(BLOCK_26701700_BASE_FEE_WEI),
                pools: block_26701700_pools(),
                probe_sizes_reth_wei: vec![
                    U256::from_u128(100_000_000_000_000_000),
                    U256::from_u128(5_000_000_000_000_000_000_000_000), // unfillable huge size
                ],
                incremental_leg_gas: U256::from_u64(48_500),
                route_gas: None,
                max_legs: 3,
                grid_chunks: 20,
                max_tick_steps: 64,
                tick_deltas_by_venue: Some(block_26701700_deltas()),
            },
            ev_config: Some(sample_ev_config(false)),
        };

        let resp = evaluate_reth_block(&req).expect("negative spread must not panic");
        assert_eq!(resp.best_size_reth_wei, None);
        assert_eq!(resp.best_mode, "skip");
        assert_eq!(resp.best_ev_wei, 0);

        // Size 0: feasible but negative spread -> rejected cleanly.
        assert!(resp.size_decisions[0].feasible);
        assert!(resp.size_decisions[0].spread_bps.unwrap() < 0);
        assert_eq!(resp.size_decisions[0].selected_ev_wei, 0);
        assert_eq!(
            resp.size_decisions[0].decision.as_ref().unwrap().mode,
            ExecutionMode::Reject
        );
        // Size 1: infeasible -> decision is None.
        assert!(!resp.size_decisions[1].feasible);
        assert_eq!(resp.size_decisions[1].spread_bps, None);
        assert_eq!(resp.size_decisions[1].decision, None);
    }

    #[test]
    fn mismatch_base_fee_or_protocol_rate_fails_closed() {
        let base_req = RethBlockEvalRequest {
            block_number: BLOCK_26701700_NUMBER,
            base_fee_wei: BLOCK_26701700_BASE_FEE_WEI,
            protocol_rate_wad: BLOCK_26701700_RATE_WAD,
            bitmap_scan: None,
            ladder: ClSplitLadderRequest {
                exchange_rate_wad: U256::from_u128(BLOCK_26701700_RATE_WAD),
                base_fee_wei: U256::from_u128(BLOCK_26701700_BASE_FEE_WEI + 1),
                pools: block_26701700_pools(),
                probe_sizes_reth_wei: vec![U256::from_u128(100_000_000_000_000_000)],
                incremental_leg_gas: U256::from_u64(48_500),
                route_gas: None,
                max_legs: 3,
                grid_chunks: 20,
                max_tick_steps: 64,
                tick_deltas_by_venue: None,
            },
            ev_config: None,
        };
        let err = evaluate_reth_block(&base_req).unwrap_err();
        assert!(err.to_string().contains("base_fee_wei"));

        let mut rate_mismatch = base_req;
        rate_mismatch.ladder.base_fee_wei = U256::from_u128(BLOCK_26701700_BASE_FEE_WEI);
        rate_mismatch.ladder.exchange_rate_wad = U256::from_u128(BLOCK_26701700_RATE_WAD - 1);
        let err = evaluate_reth_block(&rate_mismatch).unwrap_err();
        assert!(err.to_string().contains("exchange_rate_wad"));
    }

    #[test]
    fn wilson_bounds_and_deterministic_tie_break() {
        // Known Wilson 95% exact integer checks matching burn_win_model.py.
        assert_eq!(wilson_bounds_ppm(0, 0).unwrap(), (0, 1_000_000));
        let (lo, hi) = wilson_bounds_ppm(8, 10).unwrap();
        assert!(lo < 800_000 && hi > 800_000);
        assert_eq!(smoothed_win_ppm(8, 10, 500_000, 2).unwrap(), 750_000);

        // Deterministic tie-break: duplicate identical sizes (or equal EV sizes) pick smallest size.
        let mut req = RethBlockEvalRequest {
            block_number: BLOCK_26701700_NUMBER,
            base_fee_wei: BLOCK_26701700_BASE_FEE_WEI,
            protocol_rate_wad: BLOCK_26701700_RATE_WAD,
            bitmap_scan: None,
            ladder: ClSplitLadderRequest {
                exchange_rate_wad: U256::from_u128(BLOCK_26701700_RATE_WAD),
                base_fee_wei: U256::from_u128(BLOCK_26701700_BASE_FEE_WEI),
                pools: block_26701700_pools(),
                probe_sizes_reth_wei: vec![
                    U256::from_u128(1_000_000_000_000_000_000),
                    U256::from_u128(1_000_000_000_000_000_000),
                ],
                incremental_leg_gas: U256::from_u64(48_500),
                route_gas: None,
                max_legs: 3,
                grid_chunks: 20,
                max_tick_steps: 64,
                tick_deltas_by_venue: Some(block_26701700_deltas()),
            },
            ev_config: Some(sample_ev_config(false)),
        };
        let resp = evaluate_reth_block(&req).unwrap();
        assert_eq!(
            resp.best_size_reth_wei,
            Some(U256::from_u128(1_000_000_000_000_000_000))
        );

        // Legacy atomic_gas without route_gas adds incremental_leg_gas per extra leg.
        req.ladder.probe_sizes_reth_wei = vec![U256::from_u128(20_000_000_000_000_000_000)];
        let resp_legacy = evaluate_reth_block(&req).unwrap();
        assert_eq!(resp_legacy.size_decisions[0].leg_count, 3);
        assert_eq!(
            resp_legacy.size_decisions[0].atomic_gas,
            Some(215_320 + 2 * 48_500)
        );
    }

    #[test]
    fn hostile_serde_and_mutually_exclusive_configs_fail_closed() {
        // Float rejected
        let float_json = r#"{"block_number":1,"base_fee_wei":1.5,"protocol_rate_wad":"1","ladder":{"exchange_rate_wad":"1","base_fee_wei":"1","pools":[]}}"#;
        assert!(serde_json::from_str::<RethBlockEvalRequest>(float_json).is_err());

        // Unknown field rejected
        let unknown_json = r#"{"block_number":1,"base_fee_wei":"1","protocol_rate_wad":"1","rogue":1,"ladder":{"exchange_rate_wad":"1","base_fee_wei":"1","pools":[]}}"#;
        assert!(serde_json::from_str::<RethBlockEvalRequest>(unknown_json).is_err());

        // Mutually exclusive win_model & win_override rejected
        let mut ev = sample_ev_config(false);
        ev.win_override = Some(WinOverride {
            inventory_win_ppm: 500_000,
            inventory_lower_ppm: 400_000,
            inventory_upper_ppm: Some(600_000),
            inventory_win_level: Some(WinLevel::Cell),
            atomic_win_ppm: 500_000,
            atomic_lower_ppm: Some(400_000),
            atomic_upper_ppm: Some(600_000),
            atomic_win_level: Some(WinLevel::Cell),
            use_lower_bound: true,
        });
        assert!(ev.validate().is_err());

        // Mutually exclusive bribe_model & bribe_override_wei rejected
        let mut ev2 = sample_ev_config(true);
        ev2.bribe_override_wei = Some(1);
        assert!(ev2.validate().is_err());
    }
}
