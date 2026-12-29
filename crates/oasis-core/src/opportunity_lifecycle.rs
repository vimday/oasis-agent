//! Pure checked-integer, zero-float empirical opportunity lifecycle, survival, decay,
//! and deterministic 4-tier scheduling classifier.
//!
//! Maintains bit-for-bit parity (including canonical JSON `model_sha256` sealing) with
//! `src/oasis_agent/fastpath/opportunity_lifecycle.py`:
//! - Strictly block-height contiguous pair matching `obs_next.block_number - obs_cur.block_number == k`
//!   (NEVER interpolates across missing block gaps).
//! - Exact checked-integer (`U256` / `U512` / `SignedU512`) and Stein-GCD reduced rational
//!   arithmetic — ZERO floats, ZERO panics.
//! - Exact floor midpoint integer median and nearest-rank p95 percentile.
//! - Deterministic 4-tier scheduling classifier (`fast_only`, `bounded_combo`, `deep_combo`,
//!   `insufficient_evidence`) with exact classification reason strings.
//! - Zero network, RPC, private key, signing, broadcast, or execution authority: every sealed
//!   model permanently locks `execution_eligible = false`, `release_permitted = false`,
//!   `promotion_evaluated = false`, and `counts_toward_direct_5bps_gate = false`.

use std::borrow::Cow;
use std::collections::BTreeMap;

use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use sha2::{Digest, Sha256};
use thiserror::Error;

use crate::reth_arbiter::{SignedU512, binary_gcd_u64, checked_mul_u512_u64};
use crate::u256_math::{U256, U512, div_rem_u512};

pub const LIFECYCLE_MODEL_SCHEMA: &str = "oasis.opportunity-lifecycle-model.v1";
pub const BPS_DENOM_U64: u64 = 10_000;
pub const BPS_DENOM_U128: u128 = 10_000;

pub const DEFAULT_LAGS: [u64; 4] = [1, 2, 3, 5];
pub const DEFAULT_MIN_SAMPLES: u64 = 10;

pub const FAST_ONLY_SURVIVAL_THRESHOLD_BPS: u64 = 6_000;
pub const FAST_ONLY_PRICE_CHURN_THRESHOLD_BPS: u64 = 5_000;
pub const DEEP_COMBO_SURVIVAL_THRESHOLD_BPS: u64 = 9_000;
pub const DEEP_COMBO_PRICE_CHURN_THRESHOLD_BPS: u64 = 2_500;

pub const MAX_OBSERVATIONS: usize = 262_144;
pub const MAX_LAGS: usize = 64;

#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum OpportunityLifecycleError {
    #[error("invalid input: {0}")]
    InvalidInput(String),
    #[error("arithmetic overflow in {0}")]
    Overflow(&'static str),
    #[error("division by zero in {0}")]
    DivisionByZero(&'static str),
}

// --------------------------------------------------------------------------- enums & rationals

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum LifecycleRouteFamily {
    DirectSingle,
    WstethTwoHop,
    DirectSplit,
    Other,
}

impl LifecycleRouteFamily {
    pub fn parse(raw: &str) -> Result<Self, OpportunityLifecycleError> {
        match raw {
            "direct_single" => Ok(Self::DirectSingle),
            "wsteth_two_hop" => Ok(Self::WstethTwoHop),
            "direct_split" => Ok(Self::DirectSplit),
            "other" => Ok(Self::Other),
            _ => Err(OpportunityLifecycleError::InvalidInput(format!(
                "route_family must be one of ('direct_single', 'wsteth_two_hop', \
                 'direct_split', 'other'), got {raw:?}"
            ))),
        }
    }

    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::DirectSingle => "direct_single",
            Self::WstethTwoHop => "wsteth_two_hop",
            Self::DirectSplit => "direct_split",
            Self::Other => "other",
        }
    }
}

impl Serialize for LifecycleRouteFamily {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(self.as_str())
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum SchedulingTier {
    FastOnly,
    BoundedCombo,
    DeepCombo,
    InsufficientEvidence,
}

impl SchedulingTier {
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::FastOnly => "fast_only",
            Self::BoundedCombo => "bounded_combo",
            Self::DeepCombo => "deep_combo",
            Self::InsufficientEvidence => "insufficient_evidence",
        }
    }
}

impl Serialize for SchedulingTier {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(self.as_str())
    }
}

/// Exact reduced non-negative rational `numerator / denominator` (`denominator >= 1`, `gcd == 1`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
pub struct ExactU64Ratio {
    pub numerator: u64,
    pub denominator: u64,
}

impl ExactU64Ratio {
    #[must_use]
    pub const fn from_u64(numerator: u64, denominator: u64) -> Option<Self> {
        if denominator == 0 {
            return None;
        }
        if numerator == 0 {
            return Some(Self {
                numerator: 0,
                denominator: 1,
            });
        }
        let g = binary_gcd_u64(numerator, denominator);
        Some(Self {
            numerator: numerator / g,
            denominator: denominator / g,
        })
    }
}

// --------------------------------------------------------------------------- fast decimal formatters

const DEC_DIGITS_LUT: &[u8; 200] = b"\
    0001020304050607080910111213141516171819\
    2021222324252627282930313233343536373839\
    4041424344454647484950515253545556575859\
    6061626364656667686970717273747576777879\
    8081828384858687888990919293949596979899";
const E19_U64: u64 = 10_000_000_000_000_000_000;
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
fn format_u128_into(val: u128, buf: &mut [u8]) -> usize {
    let mut idx = buf.len();
    if val < E19_U128 {
        return write_u64_unpadded(val as u64, buf, idx);
    }
    let lo = (val % E19_U128) as u64;
    let hi = val / E19_U128;
    idx = write_u64_padded19(lo, buf, idx);
    if hi < E19_U128 {
        return write_u64_unpadded(hi as u64, buf, idx);
    }
    let mid = (hi % E19_U128) as u64;
    let top = (hi / E19_U128) as u64;
    idx = write_u64_padded19(mid, buf, idx);
    write_u64_unpadded(top, buf, idx)
}

#[inline]
fn format_u512_into(val: U512, buf: &mut [u8; 160]) -> usize {
    if val.0[2] == 0
        && val.0[3] == 0
        && val.0[4] == 0
        && val.0[5] == 0
        && val.0[6] == 0
        && val.0[7] == 0
    {
        let v128 = u128::from(val.0[0]) | (u128::from(val.0[1]) << 64);
        return format_u128_into(v128, buf);
    }
    let mut limbs = val.0;
    let mut idx = buf.len();
    while limbs[7] != 0
        || limbs[6] != 0
        || limbs[5] != 0
        || limbs[4] != 0
        || limbs[3] != 0
        || limbs[2] != 0
        || limbs[1] != 0
        || limbs[0] >= E19_U64
    {
        let mut rem = 0u128;
        for limb in limbs.iter_mut().rev() {
            let cur = (rem << 64) | u128::from(*limb);
            *limb = (cur / E19_U128) as u64;
            rem = cur % E19_U128;
        }
        idx = write_u64_padded19(rem as u64, buf, idx);
    }
    write_u64_unpadded(limbs[0], buf, idx)
}

// --------------------------------------------------------------------------- strict integer parsers

#[inline]
fn is_canonical_unsigned_bytes(bytes: &[u8]) -> bool {
    if bytes.is_empty() {
        return false;
    }
    if bytes.len() == 1 {
        return bytes[0].is_ascii_digit();
    }
    (b'1'..=b'9').contains(&bytes[0]) && bytes[1..].iter().all(u8::is_ascii_digit)
}

fn parse_strict_u64_bytes(bytes: &[u8], field: &str) -> Result<u64, OpportunityLifecycleError> {
    if !is_canonical_unsigned_bytes(bytes) {
        return Err(OpportunityLifecycleError::InvalidInput(format!(
            "{field} must be a canonical unsigned base-10 integer"
        )));
    }
    if bytes.len() <= 19 {
        let mut acc = 0u64;
        for &b in bytes {
            acc = acc * 10 + u64::from(b - b'0');
        }
        return Ok(acc);
    }
    if bytes.len() == 20 {
        let mut acc = 0u64;
        for &b in bytes {
            acc = acc
                .checked_mul(10)
                .and_then(|v| v.checked_add(u64::from(b - b'0')))
                .ok_or_else(|| {
                    OpportunityLifecycleError::InvalidInput(format!("{field} overflows u64"))
                })?;
        }
        return Ok(acc);
    }
    Err(OpportunityLifecycleError::InvalidInput(format!(
        "{field} overflows u64"
    )))
}

fn parse_strict_u256_bytes(bytes: &[u8], field: &str) -> Result<U256, OpportunityLifecycleError> {
    if !is_canonical_unsigned_bytes(bytes) {
        return Err(OpportunityLifecycleError::InvalidInput(format!(
            "{field} must be a canonical unsigned base-10 integer"
        )));
    }
    if bytes.len() <= 19 {
        let mut acc = 0u64;
        for &b in bytes {
            acc = acc * 10 + u64::from(b - b'0');
        }
        return Ok(U256::from_u64(acc));
    }
    if bytes.len() <= 38 {
        let mut acc = 0u128;
        for &b in bytes {
            acc = acc * 10 + u128::from(b - b'0');
        }
        return Ok(U256::from_u128(acc));
    }
    let mut acc = U256::ZERO;
    let mut pos = 0usize;
    while pos < bytes.len() {
        let end = (pos + 18).min(bytes.len());
        let chunk_len = end - pos;
        let mut chunk_val = 0u64;
        for &b in &bytes[pos..end] {
            chunk_val = chunk_val * 10 + u64::from(b - b'0');
        }
        let mult = 10u64.pow(chunk_len as u32);
        let mut carry = u128::from(chunk_val);
        let mut out = [0u64; 4];
        for i in 0..4 {
            let prod = u128::from(acc.0[i]) * u128::from(mult) + carry;
            out[i] = prod as u64;
            carry = prod >> 64;
        }
        if carry != 0 {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "{field} overflows U256"
            )));
        }
        acc = U256(out);
        pos = end;
    }
    Ok(acc)
}

fn parse_strict_u512_bytes(bytes: &[u8], field: &str) -> Result<U512, OpportunityLifecycleError> {
    if !is_canonical_unsigned_bytes(bytes) {
        return Err(OpportunityLifecycleError::InvalidInput(format!(
            "{field} must be a canonical unsigned base-10 integer"
        )));
    }
    if bytes.len() <= 19 {
        let mut acc = 0u64;
        for &b in bytes {
            acc = acc * 10 + u64::from(b - b'0');
        }
        return Ok(U512::from_u64(acc));
    }
    if bytes.len() <= 38 {
        let mut acc = 0u128;
        for &b in bytes {
            acc = acc * 10 + u128::from(b - b'0');
        }
        return Ok(U512::from_u128(acc));
    }
    let mut acc = U512::ZERO;
    let mut pos = 0usize;
    while pos < bytes.len() {
        let end = (pos + 18).min(bytes.len());
        let chunk_len = end - pos;
        let mut chunk_val = 0u64;
        for &b in &bytes[pos..end] {
            chunk_val = chunk_val * 10 + u64::from(b - b'0');
        }
        let mult = 10u64.pow(chunk_len as u32);
        let mut carry = u128::from(chunk_val);
        let mut out = [0u64; 8];
        for i in 0..8 {
            let prod = u128::from(acc.0[i]) * u128::from(mult) + carry;
            out[i] = prod as u64;
            carry = prod >> 64;
        }
        if carry != 0 {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "{field} overflows U512"
            )));
        }
        acc = U512(out);
        pos = end;
    }
    Ok(acc)
}

fn parse_strict_signed_u512_bytes(
    bytes: &[u8],
    field: &str,
) -> Result<SignedU512, OpportunityLifecycleError> {
    if bytes.is_empty() {
        return Err(OpportunityLifecycleError::InvalidInput(format!(
            "{field} must be a canonical signed base-10 integer"
        )));
    }
    if bytes[0] == b'-' {
        let digits = &bytes[1..];
        if digits.is_empty() || digits[0] == b'0' || !digits.iter().all(u8::is_ascii_digit) {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "{field} must be a canonical signed base-10 integer"
            )));
        }
        let mag = parse_strict_u512_bytes(digits, field)?;
        Ok(SignedU512::new(true, mag))
    } else {
        let mag = parse_strict_u512_bytes(bytes, field)?;
        Ok(SignedU512::new(false, mag))
    }
}

fn validate_nonempty_str(raw: &str, field: &str) -> Result<(), OpportunityLifecycleError> {
    if raw.is_empty() || raw != raw.trim() {
        return Err(OpportunityLifecycleError::InvalidInput(format!(
            "{field} must be a non-empty string without leading/trailing whitespace"
        )));
    }
    if raw.chars().any(|ch| (ch as u32) < 32) {
        return Err(OpportunityLifecycleError::InvalidInput(format!(
            "{field} must not contain control characters"
        )));
    }
    Ok(())
}

fn validate_lags(lags: &[u64]) -> Result<Vec<u64>, OpportunityLifecycleError> {
    if lags.is_empty() {
        return Err(OpportunityLifecycleError::InvalidInput(
            "lags must be non-empty".to_owned(),
        ));
    }
    if lags.len() > MAX_LAGS {
        return Err(OpportunityLifecycleError::InvalidInput(format!(
            "lags count ({}) exceeds limit ({MAX_LAGS})",
            lags.len()
        )));
    }
    let mut prev = 0u64;
    for (idx, &lag) in lags.iter().enumerate() {
        if lag == 0 {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "lags[{idx}] must be >= 1, got 0"
            )));
        }
        if lag == prev {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "duplicate lag {lag} in lags"
            )));
        }
        if lag < prev {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "lags must be sorted strictly ascending: lags[{idx}]={lag} < previous {prev}"
            )));
        }
        prev = lag;
    }
    Ok(lags.to_vec())
}

// --------------------------------------------------------------------------- serde DTOs

fn default_lags_vec() -> Vec<u64> {
    DEFAULT_LAGS.to_vec()
}

const fn default_min_samples_u64() -> u64 {
    DEFAULT_MIN_SAMPLES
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
                u64::try_from(v).map_err(|_| E::custom("negative or out-of-range integer for u64"))
            }

            fn visit_f64<E: de::Error>(self, _v: f64) -> Result<Self::Value, E> {
                Err(E::custom("floating-point number not permitted"))
            }

            fn visit_bool<E: de::Error>(self, _v: bool) -> Result<Self::Value, E> {
                Err(E::custom("boolean not permitted where integer expected"))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_u64_bytes(v.as_bytes(), "integer").map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

#[derive(Debug, Clone, Copy)]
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

mod serde_strict_vec_u64 {
    use super::*;

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<Vec<u64>, D::Error> {
        let items = Vec::<StrictU64>::deserialize(deserializer)?;
        Ok(items.into_iter().map(|v| v.0).collect())
    }
}

mod serde_strict_u256 {
    use super::*;

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<U256, D::Error> {
        struct Visitor;
        impl de::Visitor<'_> for Visitor {
            type Value = U256;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a non-negative U256 integer or canonical base-10 decimal string")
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
                parse_strict_u256_bytes(v.as_bytes(), "U256").map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

mod serde_strict_signed_u512 {
    use super::*;

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<SignedU512, D::Error> {
        struct Visitor;
        impl de::Visitor<'_> for Visitor {
            type Value = SignedU512;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a signed integer or canonical base-10 decimal string")
            }

            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> {
                Ok(SignedU512::new(false, U512::from_u64(v)))
            }

            fn visit_u128<E: de::Error>(self, v: u128) -> Result<Self::Value, E> {
                Ok(SignedU512::new(false, U512::from_u128(v)))
            }

            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
                Ok(SignedU512::new(v < 0, U512::from_u64(v.unsigned_abs())))
            }

            fn visit_i128<E: de::Error>(self, v: i128) -> Result<Self::Value, E> {
                Ok(SignedU512::new(v < 0, U512::from_u128(v.unsigned_abs())))
            }

            fn visit_f64<E: de::Error>(self, _v: f64) -> Result<Self::Value, E> {
                Err(E::custom("floating-point number not permitted"))
            }

            fn visit_bool<E: de::Error>(self, _v: bool) -> Result<Self::Value, E> {
                Err(E::custom("boolean not permitted where integer expected"))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_signed_u512_bytes(v.as_bytes(), "SignedU512").map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PoolBlockObservationInput {
    #[serde(deserialize_with = "serde_strict_u64::deserialize")]
    pub block_number: u64,
    pub pool_id: String,
    pub venue: String,
    pub route_family: String,
    #[serde(deserialize_with = "serde_strict_u256::deserialize")]
    pub price_wad: U256,
    #[serde(deserialize_with = "serde_strict_u256::deserialize")]
    pub liquidity: U256,
    #[serde(deserialize_with = "serde_strict_signed_u512::deserialize")]
    pub gross_spread_wei: SignedU512,
    #[serde(deserialize_with = "serde_strict_signed_u512::deserialize")]
    pub net_before_bribe_wei: SignedU512,
    #[serde(default, deserialize_with = "serde_strict_opt_u64::deserialize")]
    pub observed_at_ms: Option<u64>,
    #[serde(default)]
    pub burn_observed: bool,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct OpportunityLifecycleRequest {
    pub observations: Vec<PoolBlockObservationInput>,
    #[serde(
        default = "default_lags_vec",
        deserialize_with = "serde_strict_vec_u64::deserialize"
    )]
    pub lags: Vec<u64>,
    #[serde(
        default = "default_min_samples_u64",
        deserialize_with = "serde_strict_u64::deserialize"
    )]
    pub min_samples: u64,
}

// --------------------------------------------------------------------------- validated model types

#[derive(Clone, Copy, Debug)]
struct PoolBlockRow {
    block_number: u64,
    price_wad: U256,
    liquidity: U256,
    gross_spread_wei: SignedU512,
    net_before_bribe_wei: SignedU512,
    burn_observed: bool,
}

#[derive(Clone, Debug)]
struct PoolAccum {
    venue: String,
    route_family: LifecycleRouteFamily,
    rows: Vec<PoolBlockRow>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LagSurvivalMetrics {
    pub lag_blocks: u64,
    pub total_lag_pairs: u64,
    pub positive_spread_opportunities: u64,
    pub survived_gross_count: u64,
    pub survival_gross_rate_bps: Option<u64>,
    pub survival_gross_exact: Option<ExactU64Ratio>,
    pub positive_net_opportunities: u64,
    pub survived_net_count: u64,
    pub survival_net_rate_bps: Option<u64>,
    pub survival_net_exact: Option<ExactU64Ratio>,
    pub median_residual_net_retention_bps: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PoolLifecycleProfile {
    pub pool_id: String,
    pub venue: String,
    pub route_family: LifecycleRouteFamily,
    pub observations_count: u64,
    pub first_block_number: u64,
    pub last_block_number: u64,
    pub block_gaps_count: u64,
    pub contiguous_step_pairs: u64,
    pub price_change_count: u64,
    pub price_change_rate_bps: Option<u64>,
    pub price_change_rate_exact: Option<ExactU64Ratio>,
    pub liquidity_change_count: u64,
    pub liquidity_change_rate_bps: Option<u64>,
    pub liquidity_change_rate_exact: Option<ExactU64Ratio>,
    pub median_abs_price_delta_bps: Option<U512>,
    pub p95_abs_price_delta_bps: Option<U512>,
    pub burn_competition_blocks: u64,
    pub burn_competition_rate_bps: u64,
    pub burn_competition_rate_exact: ExactU64Ratio,
    /// Keyed by canonical base-10 string of `lag_blocks` (lexicographically sorted via `BTreeMap`).
    pub lag_metrics: BTreeMap<String, LagSurvivalMetrics>,
    pub lag1_positive_net_opportunities: u64,
    pub lag1_survival_net_rate_bps: Option<u64>,
    pub min_samples: u64,
    pub sufficient_samples: bool,
    pub scheduling_tier: SchedulingTier,
    pub classification_reason: &'static str,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct TierCounts {
    pub fast_only: u64,
    pub bounded_combo: u64,
    pub deep_combo: u64,
    pub insufficient_evidence: u64,
}

impl TierCounts {
    fn increment(&mut self, tier: SchedulingTier) {
        match tier {
            SchedulingTier::FastOnly => self.fast_only += 1,
            SchedulingTier::BoundedCombo => self.bounded_combo += 1,
            SchedulingTier::DeepCombo => self.deep_combo += 1,
            SchedulingTier::InsufficientEvidence => self.insufficient_evidence += 1,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct OpportunityLifecycleModel {
    pub schema: &'static str,
    pub lags: Vec<u64>,
    pub min_samples: u64,
    pub total_observations: u64,
    pub pool_count: u64,
    pub tier_counts: TierCounts,
    pub pools: BTreeMap<String, PoolLifecycleProfile>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
    pub counts_toward_direct_5bps_gate: bool,
    pub model_sha256: String,
}

// --------------------------------------------------------------------------- core pure-integer math

#[inline]
fn rate_bps_and_exact(numerator: u64, denominator: u64) -> (Option<u64>, Option<ExactU64Ratio>) {
    if denominator == 0 {
        return (None, None);
    }
    let bps = ((u128::from(numerator) * BPS_DENOM_U128) / u128::from(denominator)) as u64;
    let exact = ExactU64Ratio::from_u64(numerator, denominator);
    (Some(bps), exact)
}

#[inline]
fn price_delta_bps(prev_price: U256, next_price: U256) -> Result<U512, OpportunityLifecycleError> {
    let abs_delta = if next_price >= prev_price {
        next_price
            .checked_sub(prev_price)
            .ok_or(OpportunityLifecycleError::Overflow("price_delta_sub"))?
    } else {
        prev_price
            .checked_sub(next_price)
            .ok_or(OpportunityLifecycleError::Overflow("price_delta_sub"))?
    };

    // Fast path when both values fit in u128 and abs_delta * 10_000 fits in u128.
    if let (Some(d128), Some(p128)) = (abs_delta.to_u128(), prev_price.to_u128())
        && d128 <= u128::MAX / BPS_DENOM_U128
    {
        return Ok(U512::from_u128((d128 * BPS_DENOM_U128) / p128));
    }

    let scaled = checked_mul_u512_u64(abs_delta.to_u512(), BPS_DENOM_U64)
        .ok_or(OpportunityLifecycleError::Overflow("price_delta_bps_mul"))?;
    let (quotient, _) = div_rem_u512(scaled, prev_price.to_u512())
        .ok_or(OpportunityLifecycleError::DivisionByZero("price_wad"))?;
    Ok(quotient)
}

#[inline]
fn clamped_residual_retention_bps(
    cur_net: SignedU512,
    next_net: SignedU512,
) -> Result<u64, OpportunityLifecycleError> {
    if !next_net.is_positive() {
        return Ok(0);
    }
    if next_net.mag >= cur_net.mag {
        return Ok(BPS_DENOM_U64);
    }
    // Fast path when both magnitudes fit in u128 and next * 10_000 fits in u128.
    if cur_net.mag.0[2..].iter().all(|&x| x == 0) {
        let cur128 = u128::from(cur_net.mag.0[0]) | (u128::from(cur_net.mag.0[1]) << 64);
        let next128 = u128::from(next_net.mag.0[0]) | (u128::from(next_net.mag.0[1]) << 64);
        if next128 <= u128::MAX / BPS_DENOM_U128 {
            return Ok(((next128 * BPS_DENOM_U128) / cur128) as u64);
        }
    }
    let scaled = checked_mul_u512_u64(next_net.mag, BPS_DENOM_U64).ok_or(
        OpportunityLifecycleError::Overflow("residual_net_retention_mul"),
    )?;
    let (q, _) = div_rem_u512(scaled, cur_net.mag).ok_or(
        OpportunityLifecycleError::DivisionByZero("cur_net_before_bribe_wei"),
    )?;
    Ok(q.0[0].min(BPS_DENOM_U64))
}

#[inline]
fn integer_median_u64(values: &mut [u64]) -> Option<u64> {
    if values.is_empty() {
        return None;
    }
    values.sort_unstable();
    let count = values.len();
    // Every retention value is in 0..=10_000, so sum fits easily in u64.
    Some((values[(count - 1) / 2] + values[count / 2]) / 2)
}

fn integer_median_and_p95_u512(
    values: &mut [U512],
) -> Result<(Option<U512>, Option<U512>), OpportunityLifecycleError> {
    if values.is_empty() {
        return Ok((None, None));
    }
    values.sort_unstable();
    let count = values.len();
    let lo = values[(count - 1) / 2];
    let hi = values[count / 2];
    let sum = lo
        .checked_add(hi)
        .ok_or(OpportunityLifecycleError::Overflow(
            "median_abs_price_delta",
        ))?;
    let median = sum
        .checked_shr(1)
        .ok_or(OpportunityLifecycleError::Overflow(
            "median_abs_price_delta",
        ))?;

    // Exact nearest-rank percentile matching Python: max(1, -(-(95 * count) // 100)).
    let num = (95u128)
        .checked_mul(count as u128)
        .and_then(|v| v.checked_add(99))
        .ok_or(OpportunityLifecycleError::Overflow("p95_rank"))?;
    let rank = ((num / 100) as usize).max(1).min(count);
    let p95 = values[rank - 1];
    Ok((Some(median), Some(p95)))
}

fn compute_lag_metrics(
    ordered: &[PoolBlockRow],
    lag_blocks: u64,
    retention_buf: &mut Vec<u64>,
) -> Result<LagSurvivalMetrics, OpportunityLifecycleError> {
    retention_buf.clear();
    let mut total_lag_pairs = 0u64;
    let mut positive_spread_opportunities = 0u64;
    let mut survived_gross_count = 0u64;
    let mut positive_net_opportunities = 0u64;
    let mut survived_net_count = 0u64;

    // Linear O(n) two-pointer contiguous-height exact pair matching (NEVER interpolates gaps).
    let len = ordered.len();
    let mut j = 0usize;
    for (i, obs_cur) in ordered.iter().enumerate() {
        let Some(target) = obs_cur.block_number.checked_add(lag_blocks) else {
            break;
        };
        if j <= i {
            j = i + 1;
        }
        while j < len && ordered[j].block_number < target {
            j += 1;
        }
        if j >= len {
            break;
        }
        let obs_next = &ordered[j];
        if obs_next.block_number != target {
            continue;
        }

        total_lag_pairs += 1;
        if obs_cur.gross_spread_wei.is_positive() {
            positive_spread_opportunities += 1;
            if obs_next.gross_spread_wei.is_positive() {
                survived_gross_count += 1;
            }
        }
        if obs_cur.net_before_bribe_wei.is_positive() {
            positive_net_opportunities += 1;
            if obs_next.net_before_bribe_wei.is_positive() {
                survived_net_count += 1;
            }
            let clamped = clamped_residual_retention_bps(
                obs_cur.net_before_bribe_wei,
                obs_next.net_before_bribe_wei,
            )?;
            retention_buf.push(clamped);
        }
    }

    let (survival_gross_rate_bps, survival_gross_exact) =
        rate_bps_and_exact(survived_gross_count, positive_spread_opportunities);
    let (survival_net_rate_bps, survival_net_exact) =
        rate_bps_and_exact(survived_net_count, positive_net_opportunities);
    let median_residual_net_retention_bps = integer_median_u64(retention_buf);

    Ok(LagSurvivalMetrics {
        lag_blocks,
        total_lag_pairs,
        positive_spread_opportunities,
        survived_gross_count,
        survival_gross_rate_bps,
        survival_gross_exact,
        positive_net_opportunities,
        survived_net_count,
        survival_net_rate_bps,
        survival_net_exact,
        median_residual_net_retention_bps,
    })
}

fn classify_scheduling_tier(
    lag1_positive_net_opportunities: u64,
    lag1_survival_net_rate_bps: Option<u64>,
    price_change_rate_bps: Option<u64>,
    min_samples: u64,
) -> (SchedulingTier, bool, &'static str) {
    let (Some(surv_bps), Some(churn_bps)) = (lag1_survival_net_rate_bps, price_change_rate_bps)
    else {
        return (
            SchedulingTier::InsufficientEvidence,
            false,
            "insufficient_lag1_positive_net_samples",
        );
    };
    if lag1_positive_net_opportunities < min_samples {
        return (
            SchedulingTier::InsufficientEvidence,
            false,
            "insufficient_lag1_positive_net_samples",
        );
    }

    let low_survival = surv_bps < FAST_ONLY_SURVIVAL_THRESHOLD_BPS;
    let high_churn = churn_bps >= FAST_ONLY_PRICE_CHURN_THRESHOLD_BPS;
    if low_survival || high_churn {
        let reason = if low_survival && high_churn {
            "low_lag1_net_survival_and_high_price_churn"
        } else if low_survival {
            "low_lag1_net_survival"
        } else {
            "high_price_churn"
        };
        return (SchedulingTier::FastOnly, true, reason);
    }

    if surv_bps >= DEEP_COMBO_SURVIVAL_THRESHOLD_BPS
        && churn_bps < DEEP_COMBO_PRICE_CHURN_THRESHOLD_BPS
    {
        return (
            SchedulingTier::DeepCombo,
            true,
            "high_lag1_net_survival_and_low_price_churn",
        );
    }

    if surv_bps < DEEP_COMBO_SURVIVAL_THRESHOLD_BPS {
        return (
            SchedulingTier::BoundedCombo,
            true,
            "moderate_lag1_net_survival",
        );
    }

    (
        SchedulingTier::BoundedCombo,
        true,
        "high_lag1_net_survival_with_moderate_price_churn",
    )
}

// --------------------------------------------------------------------------- canonical JSON + SHA-256

fn push_json_str(out: &mut String, s: &str) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            c => out.push(c),
        }
    }
    out.push('"');
}

fn push_json_u64(out: &mut String, v: u64) {
    let mut buf = [0u8; 24];
    let len = buf.len();
    let idx = write_u64_unpadded(v, &mut buf, len);
    out.push_str(std::str::from_utf8(&buf[idx..]).expect("ASCII digits"));
}

fn push_json_opt_u64(out: &mut String, opt: Option<u64>) {
    match opt {
        Some(v) => push_json_u64(out, v),
        None => out.push_str("null"),
    }
}

fn push_json_u512(out: &mut String, v: U512) {
    let mut buf = [0u8; 160];
    let idx = format_u512_into(v, &mut buf);
    out.push_str(std::str::from_utf8(&buf[idx..]).expect("ASCII digits"));
}

fn push_json_opt_u512(out: &mut String, opt: Option<U512>) {
    match opt {
        Some(v) => push_json_u512(out, v),
        None => out.push_str("null"),
    }
}

fn push_json_bool(out: &mut String, v: bool) {
    out.push_str(if v { "true" } else { "false" });
}

fn push_canonical_ratio(out: &mut String, r: ExactU64Ratio) {
    // Alphabetical key order: denominator, numerator.
    out.push_str("{\"denominator\":");
    push_json_u64(out, r.denominator);
    out.push_str(",\"numerator\":");
    push_json_u64(out, r.numerator);
    out.push('}');
}

fn push_canonical_opt_ratio(out: &mut String, opt: Option<ExactU64Ratio>) {
    match opt {
        Some(r) => push_canonical_ratio(out, r),
        None => out.push_str("null"),
    }
}

fn push_canonical_lag_metrics(out: &mut String, m: &LagSurvivalMetrics) {
    // Exact alphabetical key order matching Python canonical_json(LagSurvivalMetrics.to_dict()).
    out.push_str("{\"lag_blocks\":");
    push_json_u64(out, m.lag_blocks);
    out.push_str(",\"median_residual_net_retention_bps\":");
    push_json_opt_u64(out, m.median_residual_net_retention_bps);
    out.push_str(",\"positive_net_opportunities\":");
    push_json_u64(out, m.positive_net_opportunities);
    out.push_str(",\"positive_spread_opportunities\":");
    push_json_u64(out, m.positive_spread_opportunities);
    out.push_str(",\"survival_gross_exact\":");
    push_canonical_opt_ratio(out, m.survival_gross_exact);
    out.push_str(",\"survival_gross_rate_bps\":");
    push_json_opt_u64(out, m.survival_gross_rate_bps);
    out.push_str(",\"survival_net_exact\":");
    push_canonical_opt_ratio(out, m.survival_net_exact);
    out.push_str(",\"survival_net_rate_bps\":");
    push_json_opt_u64(out, m.survival_net_rate_bps);
    out.push_str(",\"survived_gross_count\":");
    push_json_u64(out, m.survived_gross_count);
    out.push_str(",\"survived_net_count\":");
    push_json_u64(out, m.survived_net_count);
    out.push_str(",\"total_lag_pairs\":");
    push_json_u64(out, m.total_lag_pairs);
    out.push('}');
}

fn push_canonical_pool_profile(out: &mut String, p: &PoolLifecycleProfile) {
    // Exact alphabetical key order matching Python canonical_json(PoolLifecycleProfile.to_dict()).
    out.push_str("{\"block_gaps_count\":");
    push_json_u64(out, p.block_gaps_count);
    out.push_str(",\"burn_competition_blocks\":");
    push_json_u64(out, p.burn_competition_blocks);
    out.push_str(",\"burn_competition_rate_bps\":");
    push_json_u64(out, p.burn_competition_rate_bps);
    out.push_str(",\"burn_competition_rate_exact\":");
    push_canonical_ratio(out, p.burn_competition_rate_exact);
    out.push_str(",\"classification_reason\":");
    push_json_str(out, p.classification_reason);
    out.push_str(",\"contiguous_step_pairs\":");
    push_json_u64(out, p.contiguous_step_pairs);
    out.push_str(",\"first_block_number\":");
    push_json_u64(out, p.first_block_number);
    out.push_str(",\"lag1_positive_net_opportunities\":");
    push_json_u64(out, p.lag1_positive_net_opportunities);
    out.push_str(",\"lag1_survival_net_rate_bps\":");
    push_json_opt_u64(out, p.lag1_survival_net_rate_bps);
    out.push_str(",\"lag_metrics\":{");
    for (idx, (lag_key, metrics)) in p.lag_metrics.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        push_json_str(out, lag_key);
        out.push(':');
        push_canonical_lag_metrics(out, metrics);
    }
    out.push_str("},\"last_block_number\":");
    push_json_u64(out, p.last_block_number);
    out.push_str(",\"liquidity_change_count\":");
    push_json_u64(out, p.liquidity_change_count);
    out.push_str(",\"liquidity_change_rate_bps\":");
    push_json_opt_u64(out, p.liquidity_change_rate_bps);
    out.push_str(",\"liquidity_change_rate_exact\":");
    push_canonical_opt_ratio(out, p.liquidity_change_rate_exact);
    out.push_str(",\"median_abs_price_delta_bps\":");
    push_json_opt_u512(out, p.median_abs_price_delta_bps);
    out.push_str(",\"min_samples\":");
    push_json_u64(out, p.min_samples);
    out.push_str(",\"observations_count\":");
    push_json_u64(out, p.observations_count);
    out.push_str(",\"p95_abs_price_delta_bps\":");
    push_json_opt_u512(out, p.p95_abs_price_delta_bps);
    out.push_str(",\"pool_id\":");
    push_json_str(out, &p.pool_id);
    out.push_str(",\"price_change_count\":");
    push_json_u64(out, p.price_change_count);
    out.push_str(",\"price_change_rate_bps\":");
    push_json_opt_u64(out, p.price_change_rate_bps);
    out.push_str(",\"price_change_rate_exact\":");
    push_canonical_opt_ratio(out, p.price_change_rate_exact);
    out.push_str(",\"route_family\":");
    push_json_str(out, p.route_family.as_str());
    out.push_str(",\"scheduling_tier\":");
    push_json_str(out, p.scheduling_tier.as_str());
    out.push_str(",\"sufficient_samples\":");
    push_json_bool(out, p.sufficient_samples);
    out.push_str(",\"venue\":");
    push_json_str(out, &p.venue);
    out.push('}');
}

fn push_canonical_unsigned_body(
    out: &mut String,
    lags: &[u64],
    min_samples: u64,
    total_observations: u64,
    pool_count: u64,
    tier_counts: TierCounts,
    pools: &BTreeMap<String, PoolLifecycleProfile>,
) {
    // Exact alphabetical key order matching Python canonical_json(OpportunityLifecycleModel._unsigned_body()).
    out.push_str(
        "{\"counts_toward_direct_5bps_gate\":false,\"execution_eligible\":false,\"lags\":[",
    );
    for (idx, &lag) in lags.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        push_json_u64(out, lag);
    }
    out.push_str("],\"min_samples\":");
    push_json_u64(out, min_samples);
    out.push_str(",\"pool_count\":");
    push_json_u64(out, pool_count);
    out.push_str(",\"pools\":{");
    for (idx, (pool_id, profile)) in pools.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        push_json_str(out, pool_id);
        out.push(':');
        push_canonical_pool_profile(out, profile);
    }
    out.push_str("},\"promotion_evaluated\":false,\"release_permitted\":false,\"schema\":");
    push_json_str(out, LIFECYCLE_MODEL_SCHEMA);
    // Alphabetical key order for tier_counts: bounded_combo, deep_combo, fast_only, insufficient_evidence.
    out.push_str(",\"tier_counts\":{\"bounded_combo\":");
    push_json_u64(out, tier_counts.bounded_combo);
    out.push_str(",\"deep_combo\":");
    push_json_u64(out, tier_counts.deep_combo);
    out.push_str(",\"fast_only\":");
    push_json_u64(out, tier_counts.fast_only);
    out.push_str(",\"insufficient_evidence\":");
    push_json_u64(out, tier_counts.insufficient_evidence);
    out.push_str("},\"total_observations\":");
    push_json_u64(out, total_observations);
    out.push('}');
}

// --------------------------------------------------------------------------- core calibration engine

fn calibrate_from_grouped(
    grouped: BTreeMap<String, PoolAccum>,
    validated_lags: Vec<u64>,
    min_samples: u64,
    total_observations: u64,
) -> Result<(OpportunityLifecycleModel, String), OpportunityLifecycleError> {
    let mut profiles: BTreeMap<String, PoolLifecycleProfile> = BTreeMap::new();
    let mut tier_counts = TierCounts::default();
    let mut retention_buf: Vec<u64> = Vec::new();
    let mut price_deltas_buf: Vec<U512> = Vec::new();

    for (pool_id, mut accum) in grouped {
        accum.rows.sort_unstable_by_key(|row| row.block_number);
        let ordered = &accum.rows;
        let observations_count = ordered.len() as u64;

        // Check duplicate (pool_id, block_number) in O(n) on sorted rows.
        for idx in 1..ordered.len() {
            if ordered[idx].block_number == ordered[idx - 1].block_number {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "duplicate observation for pool_id={pool_id:?}, block_number={}",
                    ordered[idx].block_number
                )));
            }
        }

        let first_block_number = ordered[0].block_number;
        let last_block_number = ordered[ordered.len() - 1].block_number;

        let mut block_gaps_count = 0u64;
        let mut contiguous_step_pairs = 0u64;
        let mut price_change_count = 0u64;
        let mut liquidity_change_count = 0u64;
        price_deltas_buf.clear();

        for idx in 0..ordered.len().saturating_sub(1) {
            let obs_cur = &ordered[idx];
            let obs_next = &ordered[idx + 1];
            let delta_blocks = obs_next.block_number - obs_cur.block_number;
            if delta_blocks > 1 {
                block_gaps_count += 1;
                continue;
            }
            contiguous_step_pairs += 1;
            if obs_next.price_wad != obs_cur.price_wad {
                price_change_count += 1;
                price_deltas_buf.push(price_delta_bps(obs_cur.price_wad, obs_next.price_wad)?);
            }
            if obs_next.liquidity != obs_cur.liquidity {
                liquidity_change_count += 1;
            }
        }

        let (price_change_rate_bps, price_change_rate_exact) =
            rate_bps_and_exact(price_change_count, contiguous_step_pairs);
        let (liquidity_change_rate_bps, liquidity_change_rate_exact) =
            rate_bps_and_exact(liquidity_change_count, contiguous_step_pairs);
        let (median_abs_price_delta_bps, p95_abs_price_delta_bps) =
            integer_median_and_p95_u512(&mut price_deltas_buf)?;

        let burn_competition_blocks = ordered.iter().filter(|row| row.burn_observed).count() as u64;
        let burn_competition_rate_bps = ((u128::from(burn_competition_blocks) * BPS_DENOM_U128)
            / u128::from(observations_count)) as u64;
        let burn_competition_rate_exact =
            ExactU64Ratio::from_u64(burn_competition_blocks, observations_count).ok_or(
                OpportunityLifecycleError::DivisionByZero("observations_count"),
            )?;

        let mut lag_metrics: BTreeMap<String, LagSurvivalMetrics> = BTreeMap::new();
        let mut lag1_opt: Option<(u64, Option<u64>)> = None;
        for &lag in &validated_lags {
            let metrics = compute_lag_metrics(ordered, lag, &mut retention_buf)?;
            if lag == 1 {
                lag1_opt = Some((
                    metrics.positive_net_opportunities,
                    metrics.survival_net_rate_bps,
                ));
            }
            lag_metrics.insert(lag.to_string(), metrics);
        }

        let (lag1_positive_net_opportunities, lag1_survival_net_rate_bps) = match lag1_opt {
            Some(pair) => pair,
            None => {
                let m1 = compute_lag_metrics(ordered, 1, &mut retention_buf)?;
                (m1.positive_net_opportunities, m1.survival_net_rate_bps)
            }
        };

        let (scheduling_tier, sufficient_samples, classification_reason) = classify_scheduling_tier(
            lag1_positive_net_opportunities,
            lag1_survival_net_rate_bps,
            price_change_rate_bps,
            min_samples,
        );
        tier_counts.increment(scheduling_tier);

        profiles.insert(
            pool_id.clone(),
            PoolLifecycleProfile {
                pool_id,
                venue: accum.venue,
                route_family: accum.route_family,
                observations_count,
                first_block_number,
                last_block_number,
                block_gaps_count,
                contiguous_step_pairs,
                price_change_count,
                price_change_rate_bps,
                price_change_rate_exact,
                liquidity_change_count,
                liquidity_change_rate_bps,
                liquidity_change_rate_exact,
                median_abs_price_delta_bps,
                p95_abs_price_delta_bps,
                burn_competition_blocks,
                burn_competition_rate_bps,
                burn_competition_rate_exact,
                lag_metrics,
                lag1_positive_net_opportunities,
                lag1_survival_net_rate_bps,
                min_samples,
                sufficient_samples,
                scheduling_tier,
                classification_reason,
            },
        );
    }

    let pool_count = profiles.len() as u64;
    let mut canonical_unsigned = String::with_capacity(512 + profiles.len() * 1024);
    push_canonical_unsigned_body(
        &mut canonical_unsigned,
        &validated_lags,
        min_samples,
        total_observations,
        pool_count,
        tier_counts,
        &profiles,
    );
    let model_sha256 = hex::encode(Sha256::digest(canonical_unsigned.as_bytes()));

    let model = OpportunityLifecycleModel {
        schema: LIFECYCLE_MODEL_SCHEMA,
        lags: validated_lags,
        min_samples,
        total_observations,
        pool_count,
        tier_counts,
        pools: profiles,
        execution_eligible: false,
        release_permitted: false,
        promotion_evaluated: false,
        counts_toward_direct_5bps_gate: false,
        model_sha256,
    };

    Ok((model, canonical_unsigned))
}

/// Calibrate per-pool empirical lifecycle, decay, churn, and deterministic scheduling tiers
/// from a validated `OpportunityLifecycleRequest`.
pub fn calibrate_pool_lifecycle(
    req: &OpportunityLifecycleRequest,
) -> Result<OpportunityLifecycleModel, OpportunityLifecycleError> {
    let validated_lags = validate_lags(&req.lags)?;
    if req.min_samples == 0 {
        return Err(OpportunityLifecycleError::InvalidInput(
            "min_samples must be >= 1, got 0".to_owned(),
        ));
    }
    if req.observations.is_empty() {
        return Err(OpportunityLifecycleError::InvalidInput(
            "observations must be non-empty".to_owned(),
        ));
    }
    if req.observations.len() > MAX_OBSERVATIONS {
        return Err(OpportunityLifecycleError::InvalidInput(format!(
            "observations count ({}) exceeds limit ({MAX_OBSERVATIONS})",
            req.observations.len()
        )));
    }

    let mut grouped: BTreeMap<String, PoolAccum> = BTreeMap::new();
    for obs in &req.observations {
        if obs.block_number == 0 {
            return Err(OpportunityLifecycleError::InvalidInput(
                "block_number must be >= 1, got 0".to_owned(),
            ));
        }
        validate_nonempty_str(&obs.pool_id, "pool_id")?;
        validate_nonempty_str(&obs.venue, "venue")?;
        let route_family = LifecycleRouteFamily::parse(&obs.route_family)?;
        if obs.price_wad.is_zero() {
            return Err(OpportunityLifecycleError::InvalidInput(
                "price_wad must be >= 1, got 0".to_owned(),
            ));
        }
        if let Some(ts) = obs.observed_at_ms
            && ts == 0
        {
            return Err(OpportunityLifecycleError::InvalidInput(
                "observed_at_ms must be >= 1, got 0".to_owned(),
            ));
        }
        let norm_pool = obs.pool_id.to_lowercase();
        let row = PoolBlockRow {
            block_number: obs.block_number,
            price_wad: obs.price_wad,
            liquidity: obs.liquidity,
            gross_spread_wei: obs.gross_spread_wei,
            net_before_bribe_wei: obs.net_before_bribe_wei,
            burn_observed: obs.burn_observed,
        };
        insert_pool_row(&mut grouped, norm_pool, &obs.venue, route_family, row)?;
    }

    let total_observations = req.observations.len() as u64;
    let (model, _) =
        calibrate_from_grouped(grouped, validated_lags, req.min_samples, total_observations)?;
    Ok(model)
}

fn insert_pool_row(
    grouped: &mut BTreeMap<String, PoolAccum>,
    norm_pool: String,
    venue: &str,
    route_family: LifecycleRouteFamily,
    row: PoolBlockRow,
) -> Result<(), OpportunityLifecycleError> {
    match grouped.get_mut(&norm_pool) {
        Some(accum) => {
            if accum.route_family != route_family {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "conflicting route_family for pool_id={norm_pool:?}: {:?} vs {:?}",
                    accum.route_family.as_str(),
                    route_family.as_str()
                )));
            }
            if accum.venue != venue {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "conflicting venue for pool_id={norm_pool:?}: {:?} vs {venue:?}",
                    accum.venue
                )));
            }
            accum.rows.push(row);
        }
        None => {
            grouped.insert(
                norm_pool,
                PoolAccum {
                    venue: venue.to_owned(),
                    route_family,
                    rows: vec![row],
                },
            );
        }
    }
    Ok(())
}

// --------------------------------------------------------------------------- zero-copy strict JSON parser

struct StrictJsonParser<'a> {
    src: &'a str,
    bytes: &'a [u8],
    pos: usize,
}

struct ParsedLifecycleRoot {
    grouped: BTreeMap<String, PoolAccum>,
    total_observations: u64,
    validated_lags: Vec<u64>,
    min_samples: u64,
}

impl<'a> StrictJsonParser<'a> {
    fn new(src: &'a str) -> Self {
        Self {
            src,
            bytes: src.as_bytes(),
            pos: 0,
        }
    }

    #[inline(always)]
    fn skip_ws(&mut self) {
        if self.pos < self.bytes.len() && self.bytes[self.pos] > b' ' {
            return;
        }
        while self.pos < self.bytes.len() {
            match self.bytes[self.pos] {
                b' ' | b'\t' | b'\r' | b'\n' => self.pos += 1,
                _ => break,
            }
        }
    }

    #[inline]
    fn peek(&mut self) -> Option<u8> {
        self.skip_ws();
        self.bytes.get(self.pos).copied()
    }

    #[inline]
    fn expect_byte(&mut self, expected: u8) -> Result<(), OpportunityLifecycleError> {
        self.skip_ws();
        match self.bytes.get(self.pos) {
            Some(&b) if b == expected => {
                self.pos += 1;
                Ok(())
            }
            Some(&b) => Err(OpportunityLifecycleError::InvalidInput(format!(
                "expected '{}' at byte {}, got '{}'",
                expected as char, self.pos, b as char
            ))),
            None => Err(OpportunityLifecycleError::InvalidInput(format!(
                "unexpected EOF expecting '{}'",
                expected as char
            ))),
        }
    }

    fn parse_str(&mut self, field: &str) -> Result<Cow<'a, str>, OpportunityLifecycleError> {
        self.skip_ws();
        if self.bytes.get(self.pos) != Some(&b'"') {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "expected string for {field} at byte {}",
                self.pos
            )));
        }
        self.pos += 1;
        let start = self.pos;
        while self.pos < self.bytes.len() {
            let b = self.bytes[self.pos];
            if b == b'"' {
                let slice = &self.src[start..self.pos];
                self.pos += 1;
                return Ok(Cow::Borrowed(slice));
            }
            if b == b'\\' {
                return self.parse_escaped_str(start, field);
            }
            if b < 0x20 {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "unescaped control character in {field}"
                )));
            }
            self.pos += 1;
        }
        Err(OpportunityLifecycleError::InvalidInput(format!(
            "unterminated string for {field}"
        )))
    }

    fn parse_escaped_str(
        &mut self,
        start: usize,
        field: &str,
    ) -> Result<Cow<'a, str>, OpportunityLifecycleError> {
        let mut out = String::from(&self.src[start..self.pos]);
        while self.pos < self.bytes.len() {
            let b = self.bytes[self.pos];
            if b == b'"' {
                self.pos += 1;
                return Ok(Cow::Owned(out));
            }
            if b < 0x20 {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "unescaped control character in {field}"
                )));
            }
            if b != b'\\' {
                // Advance one full UTF-8 character safely.
                let ch = self.src[self.pos..].chars().next().ok_or_else(|| {
                    OpportunityLifecycleError::InvalidInput(format!(
                        "invalid UTF-8 in string {field}"
                    ))
                })?;
                out.push(ch);
                self.pos += ch.len_utf8();
                continue;
            }
            self.pos += 1;
            let esc = *self.bytes.get(self.pos).ok_or_else(|| {
                OpportunityLifecycleError::InvalidInput(format!(
                    "unterminated escape sequence in {field}"
                ))
            })?;
            self.pos += 1;
            match esc {
                b'"' => out.push('"'),
                b'\\' => out.push('\\'),
                b'/' => out.push('/'),
                b'b' => out.push('\u{0008}'),
                b'f' => out.push('\u{000C}'),
                b'n' => out.push('\n'),
                b'r' => out.push('\r'),
                b't' => out.push('\t'),
                b'u' => {
                    let code1 = self.parse_hex4(field)?;
                    if (0xD800..=0xDBFF).contains(&code1) {
                        if self.bytes.get(self.pos..self.pos + 2) != Some(b"\\u") {
                            return Err(OpportunityLifecycleError::InvalidInput(format!(
                                "unpaired high surrogate in {field}"
                            )));
                        }
                        self.pos += 2;
                        let code2 = self.parse_hex4(field)?;
                        if !(0xDC00..=0xDFFF).contains(&code2) {
                            return Err(OpportunityLifecycleError::InvalidInput(format!(
                                "invalid low surrogate in {field}"
                            )));
                        }
                        let combined = 0x10000
                            + ((u32::from(code1 - 0xD800)) << 10)
                            + u32::from(code2 - 0xDC00);
                        let ch = char::from_u32(combined).ok_or_else(|| {
                            OpportunityLifecycleError::InvalidInput(format!(
                                "invalid unicode scalar in {field}"
                            ))
                        })?;
                        out.push(ch);
                    } else if (0xDC00..=0xDFFF).contains(&code1) {
                        return Err(OpportunityLifecycleError::InvalidInput(format!(
                            "unpaired low surrogate in {field}"
                        )));
                    } else {
                        let ch = char::from_u32(u32::from(code1)).ok_or_else(|| {
                            OpportunityLifecycleError::InvalidInput(format!(
                                "invalid unicode scalar in {field}"
                            ))
                        })?;
                        out.push(ch);
                    }
                }
                _ => {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "invalid escape sequence '\\{}' in {field}",
                        esc as char
                    )));
                }
            }
        }
        Err(OpportunityLifecycleError::InvalidInput(format!(
            "unterminated string for {field}"
        )))
    }

    fn parse_hex4(&mut self, field: &str) -> Result<u16, OpportunityLifecycleError> {
        let slice = self.bytes.get(self.pos..self.pos + 4).ok_or_else(|| {
            OpportunityLifecycleError::InvalidInput(format!("truncated \\u escape in {field}"))
        })?;
        self.pos += 4;
        let mut val = 0u16;
        for &b in slice {
            let nibble = match b {
                b'0'..=b'9' => u16::from(b - b'0'),
                b'a'..=b'f' => u16::from(b - b'a' + 10),
                b'A'..=b'F' => u16::from(b - b'A' + 10),
                _ => {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "invalid hex digit in \\u escape in {field}"
                    )));
                }
            };
            val = (val << 4) | nibble;
        }
        Ok(val)
    }

    fn parse_bool(&mut self, field: &str) -> Result<bool, OpportunityLifecycleError> {
        self.skip_ws();
        if self.bytes.get(self.pos..self.pos + 4) == Some(b"true") {
            self.pos += 4;
            return Ok(true);
        }
        if self.bytes.get(self.pos..self.pos + 5) == Some(b"false") {
            self.pos += 5;
            return Ok(false);
        }
        Err(OpportunityLifecycleError::InvalidInput(format!(
            "{field} must be a strict boolean"
        )))
    }

    fn consume_null(&mut self) -> bool {
        self.skip_ws();
        if self.bytes.get(self.pos..self.pos + 4) == Some(b"null") {
            self.pos += 4;
            true
        } else {
            false
        }
    }

    #[inline]
    fn parse_u64(&mut self, field: &str) -> Result<u64, OpportunityLifecycleError> {
        self.skip_ws();
        let bytes = self.bytes;
        let len = bytes.len();
        let b = *bytes.get(self.pos).ok_or_else(|| {
            OpportunityLifecycleError::InvalidInput(format!("unexpected EOF parsing {field}"))
        })?;
        let quoted = if b == b'"' {
            self.pos += 1;
            true
        } else {
            false
        };
        let first = *bytes.get(self.pos).ok_or_else(|| {
            OpportunityLifecycleError::InvalidInput(format!("unexpected EOF parsing {field}"))
        })?;
        if first == b'-' {
            if bytes.get(self.pos + 1) == Some(&b'I') {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "floating-point number not permitted for {field}"
                )));
            }
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "negative integer not allowed for {field}"
            )));
        }
        if first == b't' || first == b'f' {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "boolean not permitted where integer expected for {field}"
            )));
        }
        if first == b'N' || first == b'I' {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "floating-point number not permitted for {field}"
            )));
        }
        if !first.is_ascii_digit() {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "{field} must be a canonical unsigned base-10 integer"
            )));
        }
        let start = self.pos;
        if first == b'0' {
            self.pos += 1;
            if let Some(&next) = bytes.get(self.pos) {
                if next == b'.' || next == b'e' || next == b'E' {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "floating-point number not permitted for {field}"
                    )));
                }
                if next.is_ascii_digit() {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "{field} must be a canonical unsigned base-10 integer"
                    )));
                }
            }
            if quoted {
                if bytes.get(self.pos) != Some(&b'"') {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "{field} must be a canonical unsigned base-10 integer"
                    )));
                }
                self.pos += 1;
            }
            return Ok(0);
        }

        let mut acc = u64::from(first - b'0');
        self.pos += 1;
        while self.pos < len {
            let d = bytes[self.pos];
            if !d.is_ascii_digit() {
                break;
            }
            if self.pos - start < 19 {
                acc = acc * 10 + u64::from(d - b'0');
            } else {
                acc = acc
                    .checked_mul(10)
                    .and_then(|v| v.checked_add(u64::from(d - b'0')))
                    .ok_or_else(|| {
                        OpportunityLifecycleError::InvalidInput(format!("{field} overflows u64"))
                    })?;
            }
            self.pos += 1;
        }
        if let Some(&next) = bytes.get(self.pos)
            && (next == b'.' || next == b'e' || next == b'E')
        {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "floating-point number not permitted for {field}"
            )));
        }
        if quoted {
            if bytes.get(self.pos) != Some(&b'"') {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "{field} must be a canonical unsigned base-10 integer"
                )));
            }
            self.pos += 1;
        }
        Ok(acc)
    }

    #[inline]
    fn parse_u256(&mut self, field: &str) -> Result<U256, OpportunityLifecycleError> {
        self.skip_ws();
        let bytes = self.bytes;
        let len = bytes.len();
        let b = *bytes.get(self.pos).ok_or_else(|| {
            OpportunityLifecycleError::InvalidInput(format!("unexpected EOF parsing {field}"))
        })?;
        let quoted = if b == b'"' {
            self.pos += 1;
            true
        } else {
            false
        };
        let first = *bytes.get(self.pos).ok_or_else(|| {
            OpportunityLifecycleError::InvalidInput(format!("unexpected EOF parsing {field}"))
        })?;
        if first == b'-' {
            if bytes.get(self.pos + 1) == Some(&b'I') {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "floating-point number not permitted for {field}"
                )));
            }
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "negative integer not allowed for {field}"
            )));
        }
        if first == b't' || first == b'f' {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "boolean not permitted where integer expected for {field}"
            )));
        }
        if first == b'N' || first == b'I' {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "floating-point number not permitted for {field}"
            )));
        }
        if !first.is_ascii_digit() {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "{field} must be a canonical unsigned base-10 integer"
            )));
        }
        let start = self.pos;
        if first == b'0' {
            self.pos += 1;
            if let Some(&next) = bytes.get(self.pos) {
                if next == b'.' || next == b'e' || next == b'E' {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "floating-point number not permitted for {field}"
                    )));
                }
                if next.is_ascii_digit() {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "{field} must be a canonical unsigned base-10 integer"
                    )));
                }
            }
            if quoted {
                if bytes.get(self.pos) != Some(&b'"') {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "{field} must be a canonical unsigned base-10 integer"
                    )));
                }
                self.pos += 1;
            }
            return Ok(U256::ZERO);
        }

        let mut acc64 = u64::from(first - b'0');
        self.pos += 1;
        let mut count = 1usize;
        while self.pos < len && count < 19 {
            let d = bytes[self.pos];
            if !d.is_ascii_digit() {
                break;
            }
            acc64 = acc64 * 10 + u64::from(d - b'0');
            self.pos += 1;
            count += 1;
        }
        let val = if self.pos == len || !bytes[self.pos].is_ascii_digit() {
            U256::from_u64(acc64)
        } else {
            let mut acc128 = u128::from(acc64);
            while self.pos < len && count < 38 {
                let d = bytes[self.pos];
                if !d.is_ascii_digit() {
                    break;
                }
                acc128 = acc128 * 10 + u128::from(d - b'0');
                self.pos += 1;
                count += 1;
            }
            if self.pos == len || !bytes[self.pos].is_ascii_digit() {
                U256::from_u128(acc128)
            } else {
                while self.pos < len && bytes[self.pos].is_ascii_digit() {
                    self.pos += 1;
                }
                parse_strict_u256_bytes(&bytes[start..self.pos], field)?
            }
        };
        if let Some(&next) = bytes.get(self.pos)
            && (next == b'.' || next == b'e' || next == b'E')
        {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "floating-point number not permitted for {field}"
            )));
        }
        if quoted {
            if bytes.get(self.pos) != Some(&b'"') {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "{field} must be a canonical unsigned base-10 integer"
                )));
            }
            self.pos += 1;
        }
        Ok(val)
    }

    #[inline]
    fn parse_signed_u512(&mut self, field: &str) -> Result<SignedU512, OpportunityLifecycleError> {
        self.skip_ws();
        let bytes = self.bytes;
        let len = bytes.len();
        let b = *bytes.get(self.pos).ok_or_else(|| {
            OpportunityLifecycleError::InvalidInput(format!("unexpected EOF parsing {field}"))
        })?;
        let quoted = if b == b'"' {
            self.pos += 1;
            true
        } else {
            false
        };
        let mut first = *bytes.get(self.pos).ok_or_else(|| {
            OpportunityLifecycleError::InvalidInput(format!("unexpected EOF parsing {field}"))
        })?;
        let neg = if first == b'-' {
            self.pos += 1;
            first = *bytes.get(self.pos).ok_or_else(|| {
                OpportunityLifecycleError::InvalidInput(format!("unexpected EOF parsing {field}"))
            })?;
            true
        } else {
            false
        };
        if first == b't' || first == b'f' {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "boolean not permitted where integer expected for {field}"
            )));
        }
        if first == b'N' || first == b'I' {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "floating-point number not permitted for {field}"
            )));
        }
        if !first.is_ascii_digit() {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "{field} must be a canonical signed base-10 integer"
            )));
        }
        let digit_start = self.pos;
        if first == b'0' {
            if neg {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "{field} must be a canonical signed base-10 integer"
                )));
            }
            self.pos += 1;
            if let Some(&next) = bytes.get(self.pos) {
                if next == b'.' || next == b'e' || next == b'E' {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "floating-point number not permitted for {field}"
                    )));
                }
                if next.is_ascii_digit() {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "{field} must be a canonical signed base-10 integer"
                    )));
                }
            }
            if quoted {
                if bytes.get(self.pos) != Some(&b'"') {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "{field} must be a canonical signed base-10 integer"
                    )));
                }
                self.pos += 1;
            }
            return Ok(SignedU512::ZERO);
        }

        let mut acc64 = u64::from(first - b'0');
        self.pos += 1;
        let mut count = 1usize;
        while self.pos < len && count < 19 {
            let d = bytes[self.pos];
            if !d.is_ascii_digit() {
                break;
            }
            acc64 = acc64 * 10 + u64::from(d - b'0');
            self.pos += 1;
            count += 1;
        }
        let mag = if self.pos == len || !bytes[self.pos].is_ascii_digit() {
            U512::from_u64(acc64)
        } else {
            let mut acc128 = u128::from(acc64);
            while self.pos < len && count < 38 {
                let d = bytes[self.pos];
                if !d.is_ascii_digit() {
                    break;
                }
                acc128 = acc128 * 10 + u128::from(d - b'0');
                self.pos += 1;
                count += 1;
            }
            if self.pos == len || !bytes[self.pos].is_ascii_digit() {
                U512::from_u128(acc128)
            } else {
                while self.pos < len && bytes[self.pos].is_ascii_digit() {
                    self.pos += 1;
                }
                parse_strict_u512_bytes(&bytes[digit_start..self.pos], field)?
            }
        };
        if let Some(&next) = bytes.get(self.pos)
            && (next == b'.' || next == b'e' || next == b'E')
        {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "floating-point number not permitted for {field}"
            )));
        }
        if quoted {
            if bytes.get(self.pos) != Some(&b'"') {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "{field} must be a canonical signed base-10 integer"
                )));
            }
            self.pos += 1;
        }
        Ok(SignedU512::new(neg, mag))
    }

    fn parse_lags_array(&mut self) -> Result<Vec<u64>, OpportunityLifecycleError> {
        self.expect_byte(b'[')?;
        let mut lags = Vec::new();
        if self.peek() == Some(b']') {
            self.pos += 1;
            return Ok(lags);
        }
        loop {
            if lags.len() >= MAX_LAGS {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "lags count exceeds limit ({MAX_LAGS})"
                )));
            }
            lags.push(self.parse_u64("lags")?);
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b']') => {
                    self.pos += 1;
                    return Ok(lags);
                }
                _ => {
                    return Err(OpportunityLifecycleError::InvalidInput(
                        "expected ',' or ']' in lags array".to_owned(),
                    ));
                }
            }
        }
    }

    fn parse_observations_array(
        &mut self,
    ) -> Result<(BTreeMap<String, PoolAccum>, u64), OpportunityLifecycleError> {
        self.expect_byte(b'[')?;
        let mut grouped: BTreeMap<String, PoolAccum> = BTreeMap::new();
        let mut total = 0u64;
        if self.peek() == Some(b']') {
            self.pos += 1;
            return Ok((grouped, total));
        }
        loop {
            if total as usize >= MAX_OBSERVATIONS {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "observations count exceeds limit ({MAX_OBSERVATIONS})"
                )));
            }
            self.parse_observation_object(&mut grouped)?;
            total += 1;
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b']') => {
                    self.pos += 1;
                    return Ok((grouped, total));
                }
                _ => {
                    return Err(OpportunityLifecycleError::InvalidInput(
                        "expected ',' or ']' in observations array".to_owned(),
                    ));
                }
            }
        }
    }

    fn parse_observation_object(
        &mut self,
        grouped: &mut BTreeMap<String, PoolAccum>,
    ) -> Result<(), OpportunityLifecycleError> {
        self.expect_byte(b'{')?;
        let mut seen_mask = 0u16;
        let mut block_number = 0u64;
        let mut pool_id: Option<Cow<'a, str>> = None;
        let mut venue: Option<Cow<'a, str>> = None;
        let mut route_family: Option<LifecycleRouteFamily> = None;
        let mut price_wad = U256::ZERO;
        let mut liquidity = U256::ZERO;
        let mut gross_spread_wei = SignedU512::ZERO;
        let mut net_before_bribe_wei = SignedU512::ZERO;
        let mut burn_observed = false;

        if self.peek() == Some(b'}') {
            self.pos += 1;
            return Err(OpportunityLifecycleError::InvalidInput(
                "observation missing required fields".to_owned(),
            ));
        }

        loop {
            let key = self.parse_str("observation key")?;
            self.expect_byte(b':')?;
            let bit: u16 = match key.as_ref() {
                "block_number" => {
                    block_number = self.parse_u64("block_number")?;
                    if block_number == 0 {
                        return Err(OpportunityLifecycleError::InvalidInput(
                            "block_number must be >= 1, got 0".to_owned(),
                        ));
                    }
                    1 << 0
                }
                "pool_id" => {
                    let s = self.parse_str("pool_id")?;
                    validate_nonempty_str(s.as_ref(), "pool_id")?;
                    pool_id = Some(s);
                    1 << 1
                }
                "venue" => {
                    let s = self.parse_str("venue")?;
                    validate_nonempty_str(s.as_ref(), "venue")?;
                    venue = Some(s);
                    1 << 2
                }
                "route_family" => {
                    let s = self.parse_str("route_family")?;
                    route_family = Some(LifecycleRouteFamily::parse(s.as_ref())?);
                    1 << 3
                }
                "price_wad" => {
                    price_wad = self.parse_u256("price_wad")?;
                    if price_wad.is_zero() {
                        return Err(OpportunityLifecycleError::InvalidInput(
                            "price_wad must be >= 1, got 0".to_owned(),
                        ));
                    }
                    1 << 4
                }
                "liquidity" => {
                    liquidity = self.parse_u256("liquidity")?;
                    1 << 5
                }
                "gross_spread_wei" => {
                    gross_spread_wei = self.parse_signed_u512("gross_spread_wei")?;
                    1 << 6
                }
                "net_before_bribe_wei" => {
                    net_before_bribe_wei = self.parse_signed_u512("net_before_bribe_wei")?;
                    1 << 7
                }
                "observed_at_ms" => {
                    if !self.consume_null() {
                        let ts = self.parse_u64("observed_at_ms")?;
                        if ts == 0 {
                            return Err(OpportunityLifecycleError::InvalidInput(
                                "observed_at_ms must be >= 1, got 0".to_owned(),
                            ));
                        }
                    }
                    1 << 8
                }
                "burn_observed" => {
                    burn_observed = self.parse_bool("burn_observed")?;
                    1 << 9
                }
                other => {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "unknown field `{other}` in observation"
                    )));
                }
            };
            if (seen_mask & bit) != 0 {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "duplicate field `{key}` in observation"
                )));
            }
            seen_mask |= bit;

            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b'}') => {
                    self.pos += 1;
                    break;
                }
                _ => {
                    return Err(OpportunityLifecycleError::InvalidInput(
                        "expected ',' or '}' in observation object".to_owned(),
                    ));
                }
            }
        }

        const REQUIRED_MASK: u16 = 0b00_1111_1111;
        if (seen_mask & REQUIRED_MASK) != REQUIRED_MASK {
            return Err(OpportunityLifecycleError::InvalidInput(
                "observation missing one or more required fields".to_owned(),
            ));
        }

        let norm_pool = pool_id
            .expect("REQUIRED_MASK verifies pool_id")
            .to_lowercase();
        let venue_str = venue.expect("REQUIRED_MASK verifies venue");
        let rf = route_family.expect("REQUIRED_MASK verifies route_family");

        insert_pool_row(
            grouped,
            norm_pool,
            venue_str.as_ref(),
            rf,
            PoolBlockRow {
                block_number,
                price_wad,
                liquidity,
                gross_spread_wei,
                net_before_bribe_wei,
                burn_observed,
            },
        )
    }

    fn parse_vec_with<T>(
        &mut self,
        expected_len: Option<usize>,
        field: &str,
        mut parse_elem: impl FnMut(&mut Self) -> Result<T, OpportunityLifecycleError>,
    ) -> Result<Vec<T>, OpportunityLifecycleError> {
        self.expect_byte(b'[')?;
        let mut out = Vec::with_capacity(expected_len.unwrap_or(0));
        if self.peek() == Some(b']') {
            self.pos += 1;
            if let Some(exp) = expected_len
                && exp != 0
            {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "compact_columns.{field} length 0 != expected {exp}"
                )));
            }
            return Ok(out);
        }
        loop {
            if out.len() >= MAX_OBSERVATIONS {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "observations count exceeds limit ({MAX_OBSERVATIONS})"
                )));
            }
            out.push(parse_elem(self)?);
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b']') => {
                    self.pos += 1;
                    if let Some(exp) = expected_len
                        && out.len() != exp
                    {
                        return Err(OpportunityLifecycleError::InvalidInput(format!(
                            "compact_columns.{field} length {} != expected {exp}",
                            out.len()
                        )));
                    }
                    return Ok(out);
                }
                _ => {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "expected ',' or ']' in compact_columns.{field}"
                    )));
                }
            }
        }
    }

    fn parse_rle_column<T>(
        &mut self,
        expected_total: usize,
        field: &str,
        mut parse_val: impl FnMut(&mut Self) -> Result<T, OpportunityLifecycleError>,
    ) -> Result<Vec<(T, usize)>, OpportunityLifecycleError> {
        self.expect_byte(b'[')?;
        let mut runs: Vec<(T, usize)> = Vec::new();
        let mut total = 0usize;
        if self.peek() == Some(b']') {
            self.pos += 1;
            if expected_total != 0 {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "compact_columns.{field} length 0 != expected {expected_total}"
                )));
            }
            return Ok(runs);
        }
        loop {
            self.expect_byte(b'[')?;
            let val = parse_val(self)?;
            self.expect_byte(b',')?;
            let count_u64 = self.parse_u64(field)?;
            if count_u64 == 0 {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "compact_columns.{field} run length must be >= 1"
                )));
            }
            let count = usize::try_from(count_u64).map_err(|_| {
                OpportunityLifecycleError::InvalidInput(format!(
                    "compact_columns.{field} run length overflow"
                ))
            })?;
            total = total.checked_add(count).ok_or_else(|| {
                OpportunityLifecycleError::InvalidInput(format!(
                    "compact_columns.{field} run total overflow"
                ))
            })?;
            if total > expected_total {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "compact_columns.{field} total {total} exceeds expected {expected_total}"
                )));
            }
            self.expect_byte(b']')?;
            runs.push((val, count));
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b']') => {
                    self.pos += 1;
                    if total != expected_total {
                        return Err(OpportunityLifecycleError::InvalidInput(format!(
                            "compact_columns.{field} length {total} != expected {expected_total}"
                        )));
                    }
                    return Ok(runs);
                }
                _ => {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "expected ',' or ']' in compact_columns.{field}"
                    )));
                }
            }
        }
    }

    fn parse_compact_columns(
        &mut self,
    ) -> Result<(BTreeMap<String, PoolAccum>, u64), OpportunityLifecycleError> {
        self.expect_byte(b'[')?;
        let blocks = self.parse_vec_with(None, "block_number", |p| {
            let b = p.parse_u64("block_number")?;
            if b == 0 {
                return Err(OpportunityLifecycleError::InvalidInput(
                    "block_number must be >= 1, got 0".to_owned(),
                ));
            }
            Ok(b)
        })?;
        let n = blocks.len();
        if n == 0 {
            return Err(OpportunityLifecycleError::InvalidInput(
                "observations must be non-empty".to_owned(),
            ));
        }
        self.expect_byte(b',')?;
        let pool_runs = self.parse_rle_column(n, "pool_id", |p| {
            let s = p.parse_str("pool_id")?;
            validate_nonempty_str(s.as_ref(), "pool_id")?;
            Ok(s.to_lowercase())
        })?;
        self.expect_byte(b',')?;
        let venue_runs = self.parse_rle_column(n, "venue", |p| {
            let s = p.parse_str("venue")?;
            validate_nonempty_str(s.as_ref(), "venue")?;
            Ok(s)
        })?;
        self.expect_byte(b',')?;
        let rf_runs = self.parse_rle_column(n, "route_family", |p| {
            let s = p.parse_str("route_family")?;
            LifecycleRouteFamily::parse(s.as_ref())
        })?;
        self.expect_byte(b',')?;
        let prices = self.parse_vec_with(Some(n), "price_wad", |p| {
            let v = p.parse_u256("price_wad")?;
            if v.is_zero() {
                return Err(OpportunityLifecycleError::InvalidInput(
                    "price_wad must be >= 1, got 0".to_owned(),
                ));
            }
            Ok(v)
        })?;
        self.expect_byte(b',')?;
        let liq_runs = self.parse_rle_column(n, "liquidity", |p| p.parse_u256("liquidity"))?;
        self.expect_byte(b',')?;
        let gross_spreads = self.parse_vec_with(Some(n), "gross_spread_wei", |p| {
            p.parse_signed_u512("gross_spread_wei")
        })?;
        self.expect_byte(b',')?;
        let net_spreads = self.parse_vec_with(Some(n), "net_before_bribe_wei", |p| {
            p.parse_signed_u512("net_before_bribe_wei")
        })?;
        self.expect_byte(b',')?;
        if !self.consume_null() {
            let _observed_at = self.parse_vec_with(Some(n), "observed_at_ms", |p| {
                if p.consume_null() {
                    Ok(())
                } else {
                    let ts = p.parse_u64("observed_at_ms")?;
                    if ts == 0 {
                        return Err(OpportunityLifecycleError::InvalidInput(
                            "observed_at_ms must be >= 1, got 0".to_owned(),
                        ));
                    }
                    Ok(())
                }
            })?;
        }
        self.expect_byte(b',')?;
        let burn_runs: Option<Vec<(bool, usize)>> = if self.consume_null() {
            None
        } else {
            Some(self.parse_rle_column(n, "burn_observed", |p| p.parse_bool("burn_observed"))?)
        };
        self.expect_byte(b']')?;

        let mut grouped: BTreeMap<String, PoolAccum> = BTreeMap::new();
        let mut ven_idx = 0usize;
        let mut ven_rem = venue_runs[0].1;
        let mut rf_idx = 0usize;
        let mut rf_rem = rf_runs[0].1;
        let mut liq_idx = 0usize;
        let mut liq_rem = liq_runs[0].1;
        let mut burn_idx = 0usize;
        let mut burn_rem = burn_runs.as_ref().map_or(n, |runs| runs[0].1);

        let mut row_pos = 0usize;
        for (norm_pool, mut pool_rem) in pool_runs {
            while pool_rem > 0 {
                let chunk = pool_rem.min(ven_rem).min(rf_rem).min(liq_rem).min(burn_rem);
                let venue_ref = venue_runs[ven_idx].0.as_ref();
                let rf = rf_runs[rf_idx].0;
                let liq = liq_runs[liq_idx].0;
                let burn_observed = burn_runs.as_ref().is_some_and(|runs| runs[burn_idx].0);

                let accum = match grouped.get_mut(&norm_pool) {
                    Some(existing) => {
                        if existing.route_family != rf {
                            return Err(OpportunityLifecycleError::InvalidInput(format!(
                                "conflicting route_family for pool_id={norm_pool:?}: {:?} vs {:?}",
                                existing.route_family.as_str(),
                                rf.as_str()
                            )));
                        }
                        if existing.venue != venue_ref {
                            return Err(OpportunityLifecycleError::InvalidInput(format!(
                                "conflicting venue for pool_id={norm_pool:?}: {:?} vs {venue_ref:?}",
                                existing.venue
                            )));
                        }
                        existing
                    }
                    None => grouped
                        .entry(norm_pool.clone())
                        .or_insert_with(|| PoolAccum {
                            venue: venue_ref.to_owned(),
                            route_family: rf,
                            rows: Vec::with_capacity(pool_rem),
                        }),
                };

                accum.rows.reserve(chunk);
                for idx in row_pos..row_pos + chunk {
                    accum.rows.push(PoolBlockRow {
                        block_number: blocks[idx],
                        price_wad: prices[idx],
                        liquidity: liq,
                        gross_spread_wei: gross_spreads[idx],
                        net_before_bribe_wei: net_spreads[idx],
                        burn_observed,
                    });
                }

                row_pos += chunk;
                pool_rem -= chunk;
                ven_rem -= chunk;
                if ven_rem == 0 && ven_idx + 1 < venue_runs.len() {
                    ven_idx += 1;
                    ven_rem = venue_runs[ven_idx].1;
                }
                rf_rem -= chunk;
                if rf_rem == 0 && rf_idx + 1 < rf_runs.len() {
                    rf_idx += 1;
                    rf_rem = rf_runs[rf_idx].1;
                }
                liq_rem -= chunk;
                if liq_rem == 0 && liq_idx + 1 < liq_runs.len() {
                    liq_idx += 1;
                    liq_rem = liq_runs[liq_idx].1;
                }
                burn_rem -= chunk;
                if burn_rem == 0
                    && let Some(ref runs) = burn_runs
                    && burn_idx + 1 < runs.len()
                {
                    burn_idx += 1;
                    burn_rem = runs[burn_idx].1;
                }
            }
        }
        Ok((grouped, n as u64))
    }

    fn parse_root(&mut self) -> Result<ParsedLifecycleRoot, OpportunityLifecycleError> {
        self.expect_byte(b'{')?;
        let mut seen_mask = 0u8;
        let mut grouped_and_total: Option<(BTreeMap<String, PoolAccum>, u64)> = None;
        let mut lags: Option<Vec<u64>> = None;
        let mut min_samples = DEFAULT_MIN_SAMPLES;

        if self.peek() == Some(b'}') {
            self.pos += 1;
            return Err(OpportunityLifecycleError::InvalidInput(
                "missing required field `observations`".to_owned(),
            ));
        }

        loop {
            let key = self.parse_str("request key")?;
            self.expect_byte(b':')?;
            let bit: u8 = match key.as_ref() {
                "observations" => {
                    if grouped_and_total.is_some() {
                        return Err(OpportunityLifecycleError::InvalidInput(
                            "cannot specify both `observations` and `compact_columns`".to_owned(),
                        ));
                    }
                    grouped_and_total = Some(self.parse_observations_array()?);
                    1 << 0
                }
                "compact_columns" => {
                    if grouped_and_total.is_some() {
                        return Err(OpportunityLifecycleError::InvalidInput(
                            "cannot specify both `observations` and `compact_columns`".to_owned(),
                        ));
                    }
                    grouped_and_total = Some(self.parse_compact_columns()?);
                    1 << 1
                }
                "lags" => {
                    lags = Some(self.parse_lags_array()?);
                    1 << 2
                }
                "min_samples" => {
                    min_samples = self.parse_u64("min_samples")?;
                    1 << 3
                }
                other => {
                    return Err(OpportunityLifecycleError::InvalidInput(format!(
                        "unknown field `{other}` in opportunity_lifecycle request"
                    )));
                }
            };
            if (seen_mask & bit) != 0 {
                return Err(OpportunityLifecycleError::InvalidInput(format!(
                    "duplicate field `{key}` in opportunity_lifecycle request"
                )));
            }
            seen_mask |= bit;

            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b'}') => {
                    self.pos += 1;
                    break;
                }
                _ => {
                    return Err(OpportunityLifecycleError::InvalidInput(
                        "expected ',' or '}' in request object".to_owned(),
                    ));
                }
            }
        }

        self.skip_ws();
        if self.pos != self.bytes.len() {
            return Err(OpportunityLifecycleError::InvalidInput(format!(
                "trailing bytes after JSON request at byte {}",
                self.pos
            )));
        }

        let (grouped, total_observations) = grouped_and_total.ok_or_else(|| {
            OpportunityLifecycleError::InvalidInput(
                "missing required field `observations`".to_owned(),
            )
        })?;

        if total_observations == 0 {
            return Err(OpportunityLifecycleError::InvalidInput(
                "observations must be non-empty".to_owned(),
            ));
        }

        let raw_lags = lags.unwrap_or_else(default_lags_vec);
        let validated_lags = validate_lags(&raw_lags)?;

        if min_samples == 0 {
            return Err(OpportunityLifecycleError::InvalidInput(
                "min_samples must be >= 1, got 0".to_owned(),
            ));
        }

        Ok(ParsedLifecycleRoot {
            grouped,
            total_observations,
            validated_lags,
            min_samples,
        })
    }
}

/// Parse raw JSON request, calibrate empirical pool lifecycles & scheduling tiers,
/// seal with canonical `model_sha256`, and return the single-pass FFI envelope
/// `{"ok":true,"result":{...,"model_sha256":"<64-hex>"}}`.
pub fn calibrate_opportunity_lifecycle_wire_json(
    raw: &str,
) -> Result<String, OpportunityLifecycleError> {
    let mut parser = StrictJsonParser::new(raw);
    let parsed = parser.parse_root()?;
    let (model, canonical_unsigned) = calibrate_from_grouped(
        parsed.grouped,
        parsed.validated_lags,
        parsed.min_samples,
        parsed.total_observations,
    )?;

    // Reuse exact canonical unsigned JSON body directly (strip trailing '}' and append model_sha256).
    let body_without_close = canonical_unsigned.strip_suffix('}').ok_or_else(|| {
        OpportunityLifecycleError::InvalidInput("internal canonical body format error".to_owned())
    })?;
    let mut out = String::with_capacity(canonical_unsigned.len() + 112);
    out.push_str("{\"ok\":true,\"result\":");
    out.push_str(body_without_close);
    out.push_str(",\"model_sha256\":\"");
    out.push_str(&model.model_sha256);
    out.push_str("\"}}");
    Ok(out)
}

// --------------------------------------------------------------------------- unit tests

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{Value, json};

    #[allow(clippy::too_many_arguments)]
    fn make_obs(
        block_number: u64,
        pool_id: &str,
        venue: &str,
        route_family: &str,
        price_wad: u128,
        liquidity: u128,
        gross_spread_wei: i128,
        net_before_bribe_wei: i128,
        burn_observed: bool,
    ) -> PoolBlockObservationInput {
        PoolBlockObservationInput {
            block_number,
            pool_id: pool_id.to_owned(),
            venue: venue.to_owned(),
            route_family: route_family.to_owned(),
            price_wad: U256::from_u128(price_wad),
            liquidity: U256::from_u128(liquidity),
            gross_spread_wei: SignedU512::new(
                gross_spread_wei < 0,
                U512::from_u128(gross_spread_wei.unsigned_abs()),
            ),
            net_before_bribe_wei: SignedU512::new(
                net_before_bribe_wei < 0,
                U512::from_u128(net_before_bribe_wei.unsigned_abs()),
            ),
            observed_at_ms: Some(1_798_500_000_000 + block_number),
            burn_observed,
        }
    }

    fn make_series(
        pool_id: &str,
        venue: &str,
        net_pattern: &[i128],
        price_change_flags: &[bool],
        start_block: u64,
    ) -> Vec<PoolBlockObservationInput> {
        assert_eq!(price_change_flags.len(), net_pattern.len() - 1);
        let mut price = 1_000_000_000_000_000_000u128;
        let mut rows = Vec::with_capacity(net_pattern.len());
        for (idx, &net) in net_pattern.iter().enumerate() {
            if idx > 0 && price_change_flags[idx - 1] {
                price += 1_000_000_000_000_000;
            }
            rows.push(make_obs(
                start_block + idx as u64,
                pool_id,
                venue,
                "direct_single",
                price,
                10_000,
                net + 100,
                net,
                false,
            ));
        }
        rows
    }

    #[test]
    fn contiguous_pairs_never_interpolate_across_block_gaps() {
        let pool_id = format!("0x{}", "AA".repeat(32));
        let norm_pool = pool_id.to_lowercase();
        // Scrambled two-island series: [100, 101, 102] and [110, 111, 112].
        let req = OpportunityLifecycleRequest {
            observations: vec![
                make_obs(
                    112,
                    &pool_id,
                    "pool_gap_test",
                    "direct_single",
                    2_000_000_000_000_000_000,
                    9_000,
                    100,
                    -10,
                    false,
                ),
                make_obs(
                    110,
                    &norm_pool,
                    "pool_gap_test",
                    "direct_single",
                    2_000_000_000_000_000_000,
                    9_000,
                    100,
                    100,
                    true,
                ),
                make_obs(
                    111,
                    &pool_id,
                    "pool_gap_test",
                    "direct_single",
                    2_020_000_000_000_000_000,
                    9_000,
                    100,
                    50,
                    false,
                ),
                make_obs(
                    101,
                    &norm_pool,
                    "pool_gap_test",
                    "direct_single",
                    1_000_000_000_000_000_000,
                    1_000,
                    200,
                    200,
                    false,
                ),
                make_obs(
                    100,
                    &pool_id,
                    "pool_gap_test",
                    "direct_single",
                    1_000_000_000_000_000_000,
                    1_000,
                    100,
                    100,
                    true,
                ),
                make_obs(
                    102,
                    &norm_pool,
                    "pool_gap_test",
                    "direct_single",
                    1_050_000_000_000_000_000,
                    1_500,
                    -50,
                    -100,
                    false,
                ),
            ],
            lags: vec![1, 2, 3, 5],
            min_samples: 10,
        };

        let model = calibrate_pool_lifecycle(&req).unwrap();
        assert_eq!(model.schema, LIFECYCLE_MODEL_SCHEMA);
        assert_eq!(model.total_observations, 6);
        assert_eq!(model.pool_count, 1);
        assert!(!model.execution_eligible);
        assert!(!model.release_permitted);
        assert!(!model.promotion_evaluated);
        assert!(!model.counts_toward_direct_5bps_gate);
        assert_eq!(model.model_sha256.len(), 64);

        let p = &model.pools[&norm_pool];
        assert_eq!(p.observations_count, 6);
        assert_eq!(p.first_block_number, 100);
        assert_eq!(p.last_block_number, 112);
        assert_eq!(p.block_gaps_count, 1);
        assert_eq!(p.contiguous_step_pairs, 4);
        assert_eq!(p.price_change_count, 3);
        assert_eq!(p.price_change_rate_bps, Some(7_500));
        assert_eq!(
            p.price_change_rate_exact,
            Some(ExactU64Ratio {
                numerator: 3,
                denominator: 4
            })
        );
        assert_eq!(p.median_abs_price_delta_bps, Some(U512::from_u64(100)));
        assert_eq!(p.p95_abs_price_delta_bps, Some(U512::from_u64(500)));
        assert_eq!(p.liquidity_change_count, 1);
        assert_eq!(p.liquidity_change_rate_bps, Some(2_500));
        assert_eq!(
            p.liquidity_change_rate_exact,
            Some(ExactU64Ratio {
                numerator: 1,
                denominator: 4
            })
        );
        assert_eq!(p.burn_competition_blocks, 2);
        assert_eq!(p.burn_competition_rate_bps, 3_333);
        assert_eq!(
            p.burn_competition_rate_exact,
            ExactU64Ratio {
                numerator: 1,
                denominator: 3
            }
        );

        let lag1 = &p.lag_metrics["1"];
        assert_eq!(lag1.total_lag_pairs, 4);
        assert_eq!(lag1.positive_spread_opportunities, 4);
        assert_eq!(lag1.survived_gross_count, 3);
        assert_eq!(lag1.survival_gross_rate_bps, Some(7_500));
        assert_eq!(lag1.positive_net_opportunities, 4);
        assert_eq!(lag1.survived_net_count, 2);
        assert_eq!(lag1.survival_net_rate_bps, Some(5_000));
        assert_eq!(
            lag1.survival_net_exact,
            Some(ExactU64Ratio {
                numerator: 1,
                denominator: 2
            })
        );
        assert_eq!(lag1.median_residual_net_retention_bps, Some(2_500));

        let lag2 = &p.lag_metrics["2"];
        assert_eq!(lag2.total_lag_pairs, 2);
        assert_eq!(lag2.survived_gross_count, 1);
        assert_eq!(lag2.survived_net_count, 0);
        assert_eq!(lag2.survival_net_rate_bps, Some(0));
        assert_eq!(
            lag2.survival_net_exact,
            Some(ExactU64Ratio {
                numerator: 0,
                denominator: 1
            })
        );
        assert_eq!(lag2.median_residual_net_retention_bps, Some(0));

        for k in ["3", "5"] {
            let lm = &p.lag_metrics[k];
            assert_eq!(lm.total_lag_pairs, 0);
            assert_eq!(lm.survival_gross_rate_bps, None);
            assert_eq!(lm.survival_gross_exact, None);
            assert_eq!(lm.survival_net_rate_bps, None);
            assert_eq!(lm.survival_net_exact, None);
            assert_eq!(lm.median_residual_net_retention_bps, None);
        }
    }

    #[test]
    fn all_four_scheduling_tiers_and_all_seven_classification_reasons() {
        let mut obs = Vec::new();
        // 1. insufficient_evidence (9 positive-net lag-1 opps < 10)
        obs.extend(make_series(
            &format!("0x{}", "01".repeat(32)),
            "insuff",
            &[100; 10],
            &[false; 9],
            1_000,
        ));
        // 2. fast_only: low_lag1_net_survival (5/10 = 5000 bps, 0% churn)
        let low_surv_pat = [
            100, 100, 100, 100, 100, 100, -10, 100, -10, 100, -10, 100, -10, 100, -10,
        ];
        obs.extend(make_series(
            &format!("0x{}", "02".repeat(32)),
            "fast_low_surv",
            &low_surv_pat,
            &vec![false; low_surv_pat.len() - 1],
            1_000,
        ));
        // 3. fast_only: high_price_churn (10/10 = 10000 bps, 5/10 = 5000 bps churn)
        obs.extend(make_series(
            &format!("0x{}", "03".repeat(32)),
            "fast_high_churn",
            &[100; 11],
            &[
                true, false, true, false, true, false, true, false, true, false,
            ],
            1_000,
        ));
        // 4. fast_only: low_lag1_net_survival_and_high_price_churn
        obs.extend(make_series(
            &format!("0x{}", "04".repeat(32)),
            "fast_both",
            &low_surv_pat,
            &vec![true; low_surv_pat.len() - 1],
            1_000,
        ));
        // 5. bounded_combo: moderate_lag1_net_survival (7/10 = 7000 bps, low churn)
        let mod_surv_pat = [
            100, 100, 100, 100, 100, 100, 100, 100, -10, 100, -10, 100, -10,
        ];
        let mut mod_surv_flags = vec![false; mod_surv_pat.len() - 1];
        mod_surv_flags[0] = true;
        obs.extend(make_series(
            &format!("0x{}", "05".repeat(32)),
            "bounded_mod_surv",
            &mod_surv_pat,
            &mod_surv_flags,
            1_000,
        ));
        // 6. bounded_combo: high_lag1_net_survival_with_moderate_price_churn (10/10, 3/10 = 3000 bps)
        obs.extend(make_series(
            &format!("0x{}", "06".repeat(32)),
            "bounded_mod_churn",
            &[100; 11],
            &[
                true, true, true, false, false, false, false, false, false, false,
            ],
            1_000,
        ));
        // 7. deep_combo: high_lag1_net_survival_and_low_price_churn (10/10, 2/10 = 2000 bps)
        obs.extend(make_series(
            &format!("0x{}", "07".repeat(32)),
            "deep_combo",
            &[100; 11],
            &[
                true, true, false, false, false, false, false, false, false, false,
            ],
            1_000,
        ));

        let model = calibrate_pool_lifecycle(&OpportunityLifecycleRequest {
            observations: obs,
            lags: vec![1, 2],
            min_samples: 10,
        })
        .unwrap();

        assert_eq!(model.pool_count, 7);
        assert_eq!(
            model.tier_counts,
            TierCounts {
                fast_only: 3,
                bounded_combo: 2,
                deep_combo: 1,
                insufficient_evidence: 1,
            }
        );

        let expected: [(&str, SchedulingTier, bool, &str); 7] = [
            (
                "01",
                SchedulingTier::InsufficientEvidence,
                false,
                "insufficient_lag1_positive_net_samples",
            ),
            (
                "02",
                SchedulingTier::FastOnly,
                true,
                "low_lag1_net_survival",
            ),
            ("03", SchedulingTier::FastOnly, true, "high_price_churn"),
            (
                "04",
                SchedulingTier::FastOnly,
                true,
                "low_lag1_net_survival_and_high_price_churn",
            ),
            (
                "05",
                SchedulingTier::BoundedCombo,
                true,
                "moderate_lag1_net_survival",
            ),
            (
                "06",
                SchedulingTier::BoundedCombo,
                true,
                "high_lag1_net_survival_with_moderate_price_churn",
            ),
            (
                "07",
                SchedulingTier::DeepCombo,
                true,
                "high_lag1_net_survival_and_low_price_churn",
            ),
        ];

        for (tag, tier, suff, reason) in expected {
            let p = &model.pools[&format!("0x{}", tag.repeat(32))];
            assert_eq!(p.scheduling_tier, tier);
            assert_eq!(p.sufficient_samples, suff);
            assert_eq!(p.classification_reason, reason);
        }
    }

    #[test]
    fn lags_without_lag1_and_multidigit_lexicographic_canonical_seal() {
        let pool_id = format!("0x{}", "12".repeat(32));
        let obs = make_series(&pool_id, "lag_test", &[100; 15], &[false; 14], 500);
        let model = calibrate_pool_lifecycle(&OpportunityLifecycleRequest {
            observations: obs,
            lags: vec![2, 10],
            min_samples: 10,
        })
        .unwrap();
        let p = &model.pools[&pool_id];
        // lag_metrics contains ONLY requested lags, sorted lexicographically: "10" before "2"!
        let keys: Vec<&String> = p.lag_metrics.keys().collect();
        assert_eq!(keys, vec!["10", "2"]);
        // lag1 is still computed internally for scheduling classification!
        assert_eq!(p.lag1_positive_net_opportunities, 14);
        assert_eq!(p.lag1_survival_net_rate_bps, Some(10_000));
        assert_eq!(p.scheduling_tier, SchedulingTier::DeepCombo);
    }

    #[test]
    fn wide_u256_spreads_prices_and_retention_clamping() {
        let pool_id = format!("0x{}", "fe".repeat(32));
        let wide_a = U512::from_u128(u128::MAX)
            .checked_add(U512::from_u64(1_000_000))
            .unwrap();
        let wide_half = wide_a.checked_shr(1).unwrap();
        let wide_double = wide_a.checked_shl(1).unwrap();

        let obs = vec![
            PoolBlockObservationInput {
                block_number: 10,
                pool_id: pool_id.clone(),
                venue: "whale".to_owned(),
                route_family: "wsteth_two_hop".to_owned(),
                price_wad: U256::from_dec_str("10000000000000000000000000000000000000000").unwrap(),
                liquidity: U256::from_dec_str("999999999999999999999999999999999999999999")
                    .unwrap(),
                gross_spread_wei: SignedU512::new(false, wide_a),
                net_before_bribe_wei: SignedU512::new(false, wide_a),
                observed_at_ms: None,
                burn_observed: false,
            },
            PoolBlockObservationInput {
                block_number: 11,
                pool_id: pool_id.clone(),
                venue: "whale".to_owned(),
                route_family: "wsteth_two_hop".to_owned(),
                price_wad: U256::from_dec_str("10100000000000000000000000000000000000000").unwrap(),
                liquidity: U256::ZERO,
                gross_spread_wei: SignedU512::new(false, wide_half),
                net_before_bribe_wei: SignedU512::new(false, wide_half),
                observed_at_ms: None,
                burn_observed: true,
            },
            PoolBlockObservationInput {
                block_number: 12,
                pool_id: pool_id.clone(),
                venue: "whale".to_owned(),
                route_family: "wsteth_two_hop".to_owned(),
                price_wad: U256::from_dec_str("10100000000000000000000000000000000000000").unwrap(),
                liquidity: U256::ZERO,
                gross_spread_wei: SignedU512::new(false, wide_double),
                net_before_bribe_wei: SignedU512::new(false, wide_double),
                observed_at_ms: None,
                burn_observed: false,
            },
            PoolBlockObservationInput {
                block_number: 13,
                pool_id: pool_id.clone(),
                venue: "whale".to_owned(),
                route_family: "wsteth_two_hop".to_owned(),
                price_wad: U256::from_dec_str("10100000000000000000000000000000000000000").unwrap(),
                liquidity: U256::ZERO,
                gross_spread_wei: SignedU512::new(true, wide_a),
                net_before_bribe_wei: SignedU512::new(true, wide_a),
                observed_at_ms: None,
                burn_observed: false,
            },
        ];

        let model = calibrate_pool_lifecycle(&OpportunityLifecycleRequest {
            observations: obs,
            lags: vec![1],
            min_samples: 1,
        })
        .unwrap();
        let p = &model.pools[&pool_id];
        assert_eq!(p.median_abs_price_delta_bps, Some(U512::from_u64(100)));
        assert_eq!(p.p95_abs_price_delta_bps, Some(U512::from_u64(100)));
        // Retentions for (10->11: ~4999 bps), (11->12: clamped 10000), (12->13: clamped 0).
        // Sorted: [0, 4999, 10000] -> median = 4999!
        let lag1 = &p.lag_metrics["1"];
        assert_eq!(lag1.positive_net_opportunities, 3);
        assert_eq!(lag1.survived_net_count, 2);
        assert_eq!(lag1.median_residual_net_retention_bps, Some(4_999));
    }

    #[test]
    fn nearest_rank_p95_and_floor_median_exact_boundaries() {
        let mut vals_20: Vec<U512> = (1u64..=20).map(U512::from_u64).collect();
        let (med20, p95_20) = integer_median_and_p95_u512(&mut vals_20).unwrap();
        // (10 + 11) // 2 == 10; ceil(95 * 20 / 100) = 19 -> value 19.
        assert_eq!(med20, Some(U512::from_u64(10)));
        assert_eq!(p95_20, Some(U512::from_u64(19)));

        let mut vals_21: Vec<U512> = (1u64..=21).map(U512::from_u64).collect();
        let (med21, p95_21) = integer_median_and_p95_u512(&mut vals_21).unwrap();
        // Middle element = 11; ceil(95 * 21 / 100) = ceil(19.95) = 20 -> value 20.
        assert_eq!(med21, Some(U512::from_u64(11)));
        assert_eq!(p95_21, Some(U512::from_u64(20)));

        let mut vals_1 = vec![U512::from_u64(42)];
        let (med1, p95_1) = integer_median_and_p95_u512(&mut vals_1).unwrap();
        assert_eq!(med1, Some(U512::from_u64(42)));
        assert_eq!(p95_1, Some(U512::from_u64(42)));
    }

    #[test]
    fn wire_json_and_compact_columns_produce_identical_model_sha256() {
        let standard_json = serde_json::to_string(&json!({
            "observations": [
                {
                    "block_number": 200,
                    "pool_id": "0xAbCd",
                    "venue": "ekubo",
                    "route_family": "direct_single",
                    "price_wad": 1_000_000_000_000_000_000u64,
                    "liquidity": "50000000000000000000000",
                    "gross_spread_wei": 500,
                    "net_before_bribe_wei": 400,
                    "observed_at_ms": 1_798_500_000_001u64,
                    "burn_observed": true
                },
                {
                    "block_number": 201,
                    "pool_id": "0xabcd",
                    "venue": "ekubo",
                    "route_family": "direct_single",
                    "price_wad": "1020000000000000000",
                    "liquidity": "50000000000000000000001",
                    "gross_spread_wei": "-10",
                    "net_before_bribe_wei": -50,
                    "observed_at_ms": null,
                    "burn_observed": false
                }
            ],
            "lags": [1, 2],
            "min_samples": 1
        }))
        .unwrap();

        let compact_json = serde_json::to_string(&json!({
            "compact_columns": [
                [200, 201],
                [["0xAbCd", 1], ["0xabcd", 1]],
                [["ekubo", 2]],
                [["direct_single", 2]],
                [1_000_000_000_000_000_000u64, "1020000000000000000"],
                [["50000000000000000000000", 1], ["50000000000000000000001", 1]],
                [500, "-10"],
                [400, -50],
                [1_798_500_000_001u64, null],
                [[true, 1], [false, 1]]
            ],
            "lags": [1, 2],
            "min_samples": 1
        }))
        .unwrap();

        let out_std = calibrate_opportunity_lifecycle_wire_json(&standard_json).unwrap();
        let out_cmp = calibrate_opportunity_lifecycle_wire_json(&compact_json).unwrap();
        assert_eq!(out_std, out_cmp);

        let parsed: Value = serde_json::from_str(&out_std).unwrap();
        assert_eq!(parsed["ok"], true);
        let res = &parsed["result"];
        assert_eq!(res["schema"], LIFECYCLE_MODEL_SCHEMA);
        assert_eq!(res["execution_eligible"], false);
        assert_eq!(res["release_permitted"], false);
        assert_eq!(res["promotion_evaluated"], false);
        assert_eq!(res["counts_toward_direct_5bps_gate"], false);
        assert_eq!(res["pools"]["0xabcd"]["price_change_rate_bps"], 10_000);
        assert_eq!(res["pools"]["0xabcd"]["median_abs_price_delta_bps"], 200);
    }

    #[test]
    fn hostile_fail_closed_inputs_rejected() {
        let valid_obs = json!({
            "block_number": 100,
            "pool_id": "0x11",
            "venue": "v1",
            "route_family": "direct_single",
            "price_wad": "1000000000000000000",
            "liquidity": "1000",
            "gross_spread_wei": "100",
            "net_before_bribe_wei": "50",
            "burn_observed": false
        });

        let bad_cases: Vec<(String, &str)> = vec![
            // Empty observations
            (
                serde_json::to_string(&json!({"observations": []})).unwrap(),
                "non-empty",
            ),
            // Duplicate (pool_id, block_number) across case
            (
                serde_json::to_string(&json!({
                    "observations": [
                        valid_obs,
                        {
                            "block_number": 100,
                            "pool_id": "0x11".to_uppercase().replace("0X", "0x"),
                            "venue": "v1",
                            "route_family": "direct_single",
                            "price_wad": "1000000000000000000",
                            "liquidity": "1000",
                            "gross_spread_wei": "100",
                            "net_before_bribe_wei": "50"
                        }
                    ]
                }))
                .unwrap(),
                "duplicate observation",
            ),
            // Conflicting venue
            (
                serde_json::to_string(&json!({
                    "observations": [
                        valid_obs,
                        {
                            "block_number": 101,
                            "pool_id": "0x11",
                            "venue": "v2",
                            "route_family": "direct_single",
                            "price_wad": "1000000000000000000",
                            "liquidity": "1000",
                            "gross_spread_wei": "100",
                            "net_before_bribe_wei": "50"
                        }
                    ]
                }))
                .unwrap(),
                "conflicting venue",
            ),
            // Conflicting route_family
            (
                serde_json::to_string(&json!({
                    "observations": [
                        valid_obs,
                        {
                            "block_number": 101,
                            "pool_id": "0x11",
                            "venue": "v1",
                            "route_family": "other",
                            "price_wad": "1000000000000000000",
                            "liquidity": "1000",
                            "gross_spread_wei": "100",
                            "net_before_bribe_wei": "50"
                        }
                    ]
                }))
                .unwrap(),
                "conflicting route_family",
            ),
            // Unsorted lags
            (
                serde_json::to_string(&json!({"observations": [valid_obs], "lags": [3, 1]}))
                    .unwrap(),
                "sorted strictly ascending",
            ),
            // Duplicate lags
            (
                serde_json::to_string(&json!({"observations": [valid_obs], "lags": [1, 1]}))
                    .unwrap(),
                "duplicate lag",
            ),
            // Zero lag
            (
                serde_json::to_string(&json!({"observations": [valid_obs], "lags": [0, 1]}))
                    .unwrap(),
                "must be >= 1",
            ),
            // Empty lags
            (
                serde_json::to_string(&json!({"observations": [valid_obs], "lags": []})).unwrap(),
                "lags must be non-empty",
            ),
            // Zero min_samples
            (
                serde_json::to_string(&json!({"observations": [valid_obs], "min_samples": 0}))
                    .unwrap(),
                "min_samples must be >= 1",
            ),
            // Unknown top-level field
            (
                serde_json::to_string(&json!({"observations": [valid_obs], "rogue": 1})).unwrap(),
                "unknown field",
            ),
            // Unknown observation field
            (
                r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"v1","route_family":"direct_single","price_wad":1,"liquidity":0,"gross_spread_wei":0,"net_before_bribe_wei":0,"extra":1}]}"#.to_owned(),
                "unknown field",
            ),
            // Float in price_wad
            (
                r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"v1","route_family":"direct_single","price_wad":1.5,"liquidity":0,"gross_spread_wei":0,"net_before_bribe_wei":0}]}"#.to_owned(),
                "floating-point",
            ),
            // Scientific notation float
            (
                r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"v1","route_family":"direct_single","price_wad":1e18,"liquidity":0,"gross_spread_wei":0,"net_before_bribe_wei":0}]}"#.to_owned(),
                "floating-point",
            ),
            // Bool in numeric field
            (
                r#"{"observations":[{"block_number":true,"pool_id":"0x11","venue":"v1","route_family":"direct_single","price_wad":1,"liquidity":0,"gross_spread_wei":0,"net_before_bribe_wei":0}]}"#.to_owned(),
                "boolean",
            ),
            // Int in burn_observed
            (
                r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"v1","route_family":"direct_single","price_wad":1,"liquidity":0,"gross_spread_wei":0,"net_before_bribe_wei":0,"burn_observed":1}]}"#.to_owned(),
                "strict boolean",
            ),
            // Negative liquidity
            (
                r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"v1","route_family":"direct_single","price_wad":1,"liquidity":-1,"gross_spread_wei":0,"net_before_bribe_wei":0}]}"#.to_owned(),
                "negative",
            ),
            // Zero price_wad
            (
                r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"v1","route_family":"direct_single","price_wad":0,"liquidity":0,"gross_spread_wei":0,"net_before_bribe_wei":0}]}"#.to_owned(),
                "price_wad must be >= 1",
            ),
            // Zero block_number
            (
                r#"{"observations":[{"block_number":0,"pool_id":"0x11","venue":"v1","route_family":"direct_single","price_wad":1,"liquidity":0,"gross_spread_wei":0,"net_before_bribe_wei":0}]}"#.to_owned(),
                "block_number must be >= 1",
            ),
            // Zero observed_at_ms
            (
                r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"v1","route_family":"direct_single","price_wad":1,"liquidity":0,"gross_spread_wei":0,"net_before_bribe_wei":0,"observed_at_ms":0}]}"#.to_owned(),
                "observed_at_ms must be >= 1",
            ),
            // Leading zero integer string & -0
            (
                r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"v1","route_family":"direct_single","price_wad":"010","liquidity":0,"gross_spread_wei":0,"net_before_bribe_wei":0}]}"#.to_owned(),
                "canonical",
            ),
            (
                r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"v1","route_family":"direct_single","price_wad":1,"liquidity":0,"gross_spread_wei":"-0","net_before_bribe_wei":0}]}"#.to_owned(),
                "canonical",
            ),
            // Duplicate JSON key
            (
                r#"{"observations":[{"block_number":100,"block_number":100,"pool_id":"0x11","venue":"v1","route_family":"direct_single","price_wad":1,"liquidity":0,"gross_spread_wei":0,"net_before_bribe_wei":0}]}"#.to_owned(),
                "duplicate field",
            ),
            // Invalid route_family
            (
                r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"v1","route_family":"light_inventory","price_wad":1,"liquidity":0,"gross_spread_wei":0,"net_before_bribe_wei":0}]}"#.to_owned(),
                "route_family",
            ),
            // Control character in venue via \u000a escape
            (
                r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"v1\u000a","route_family":"direct_single","price_wad":1,"liquidity":0,"gross_spread_wei":0,"net_before_bribe_wei":0}]}"#.to_owned(),
                "whitespace",
            ),
            // Control character in middle of venue via \u0001 escape
            (
                r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"v\u00011","route_family":"direct_single","price_wad":1,"liquidity":0,"gross_spread_wei":0,"net_before_bribe_wei":0}]}"#.to_owned(),
                "control characters",
            ),
            // Trailing garbage
            (
                r#"{"observations":[{"block_number":100,"pool_id":"0x11","venue":"v1","route_family":"direct_single","price_wad":1,"liquidity":0,"gross_spread_wei":0,"net_before_bribe_wei":0}]} trailing"#.to_owned(),
                "trailing",
            ),
        ];

        for (raw, expected) in bad_cases {
            let err = calibrate_opportunity_lifecycle_wire_json(&raw)
                .expect_err(&format!("expected failure for: {raw}"));
            let msg = err.to_string();
            assert!(
                msg.contains(expected),
                "expected error containing {expected:?}, got {msg:?} for {raw}"
            );
        }
    }

    #[test]
    fn json_string_escapes_and_raw_bigint_tokens_parse_cleanly() {
        let raw = r#"{"observations":[{"block_number":100,"pool_id":"0xab\"cd","venue":"v\\1\u0020x","route_family":"other","price_wad":10000000000000000000000000000000000000000,"liquidity":50000000000000000000000000000000000000000,"gross_spread_wei":-99999999999999999999999999999999999999999,"net_before_bribe_wei":12345678901234567890123456789012345678901}],"lags":[1],"min_samples":1}"#;
        let out = calibrate_opportunity_lifecycle_wire_json(raw).unwrap();
        let parsed: Value = serde_json::from_str(&out).unwrap();
        assert_eq!(parsed["ok"], true);
        let pool = &parsed["result"]["pools"]["0xab\"cd"];
        assert_eq!(pool["venue"], "v\\1 x");
        assert_eq!(pool["observations_count"], 1);
    }

    #[test]
    fn serde_request_deserialize_rejects_floats_and_unknown_fields() {
        let float_json = r#"{"observations":[],"min_samples":1.5}"#;
        assert!(serde_json::from_str::<OpportunityLifecycleRequest>(float_json).is_err());

        let unknown_json = r#"{"observations":[],"extra":true}"#;
        assert!(serde_json::from_str::<OpportunityLifecycleRequest>(unknown_json).is_err());
    }

    #[test]
    fn single_missing_block_gap_and_zero_price_changes_yields_none_rates() {
        let pool_id = format!("0x{}", "bb".repeat(32));
        let req = OpportunityLifecycleRequest {
            observations: vec![
                make_obs(
                    200,
                    &pool_id,
                    "sparse_pool",
                    "other",
                    1_000_000_000_000_000_000,
                    500,
                    100,
                    80,
                    false,
                ),
                make_obs(
                    202,
                    &pool_id,
                    "sparse_pool",
                    "other",
                    1_000_000_000_000_000_000,
                    500,
                    100,
                    40,
                    false,
                ),
            ],
            lags: vec![1, 2],
            min_samples: 1,
        };
        let model = calibrate_pool_lifecycle(&req).unwrap();
        let p = &model.pools[&pool_id];
        assert_eq!(p.block_gaps_count, 1);
        assert_eq!(p.contiguous_step_pairs, 0);
        assert_eq!(p.price_change_rate_bps, None);
        assert_eq!(p.price_change_rate_exact, None);
        assert_eq!(p.median_abs_price_delta_bps, None);
        assert_eq!(p.p95_abs_price_delta_bps, None);
        assert_eq!(p.lag_metrics["1"].total_lag_pairs, 0);
        assert_eq!(p.lag_metrics["2"].total_lag_pairs, 1);
        assert_eq!(p.lag_metrics["2"].survival_net_rate_bps, Some(10_000));
        assert_eq!(
            p.lag_metrics["2"].median_residual_net_retention_bps,
            Some(5_000)
        );
        assert_eq!(p.scheduling_tier, SchedulingTier::InsufficientEvidence);
        assert!(!p.sufficient_samples);
    }

    #[test]
    fn compact_columns_null_optional_cols_and_mismatched_lengths() {
        let compact_nulls = serde_json::to_string(&json!({
            "compact_columns": [
                [10, 11],
                [["0x01", 2]],
                [["v", 2]],
                [["direct_split", 2]],
                [1000, 1000],
                [[0, 2]],
                [50, 50],
                [25, 25],
                null,
                null
            ],
            "lags": [1],
            "min_samples": 1
        }))
        .unwrap();
        let standard_defaults = serde_json::to_string(&json!({
            "observations": [
                {
                    "block_number": 10,
                    "pool_id": "0x01",
                    "venue": "v",
                    "route_family": "direct_split",
                    "price_wad": 1000,
                    "liquidity": 0,
                    "gross_spread_wei": 50,
                    "net_before_bribe_wei": 25
                },
                {
                    "block_number": 11,
                    "pool_id": "0x01",
                    "venue": "v",
                    "route_family": "direct_split",
                    "price_wad": 1000,
                    "liquidity": 0,
                    "gross_spread_wei": 50,
                    "net_before_bribe_wei": 25
                }
            ],
            "lags": [1],
            "min_samples": 1
        }))
        .unwrap();
        assert_eq!(
            calibrate_opportunity_lifecycle_wire_json(&compact_nulls).unwrap(),
            calibrate_opportunity_lifecycle_wire_json(&standard_defaults).unwrap()
        );

        let mismatch_len = serde_json::to_string(&json!({
            "compact_columns": [
                [10, 11],
                [["0x01", 1]],
                [["v", 2]],
                [["direct_split", 2]],
                [1000, 1000],
                [[0, 2]],
                [50, 50],
                [25, 25],
                null,
                null
            ]
        }))
        .unwrap();
        assert!(calibrate_opportunity_lifecycle_wire_json(&mismatch_len).is_err());

        let both_fields = serde_json::to_string(&json!({
            "observations": [],
            "compact_columns": [[10],[["0x01",1]],[["v",1]],[["other",1]],[1],[[0,1]],[0],[0],null,null]
        }))
        .unwrap();
        assert!(calibrate_opportunity_lifecycle_wire_json(&both_fields).is_err());
    }
}
