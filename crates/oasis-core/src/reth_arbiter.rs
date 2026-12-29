//! Pure checked-integer, zero-float Rocket Pool rETH burn cross-venue route arbiter,
//! exact base-fee crossover solver, and bidirectional anti-self-bidding ledger.
//!
//! Maintains 0-wei bit-for-bit parity (including canonical JSON `decision_sha256` sealing)
//! with `src/oasis_agent/fastpath/reth_burn_arbiter.py`:
//! - Four execution families: `direct_single`, `direct_split`, `wsteth_two_hop`,
//!   `light_inventory`.
//! - Exact integer & reduced rational arithmetic (`U256` / `U512` / `SignedU512` /
//!   `ExactRational` reduced via Stein's binary GCD) — ZERO floats, ZERO panics.
//! - Exact mathematical floor division (`ev_floor_wei`) matching Python's
//!   `Fraction.numerator // Fraction.denominator` for both positive and negative values.
//! - Exact deterministic ranking order:
//!   `(ev_floor_wei DESC, ev_exact DESC, max_bid_capacity_wei DESC, policy_max_bribe_wei DESC,
//!     gas_used ASC, fast before slow, route_id ASC)`.
//! - Exact `compute_base_fee_crossover_wei` with `always_a`, `always_b`, `crossover`, `identical`.
//! - Complete bidirectional `AntiSelfBidLedger` semantics (`admitted`, `replaced`,
//!   `submission_in_flight_locked`, `duplicate_collateral_epoch`,
//!   `lower_or_equal_ev_than_incumbent`, `shared_pool_contention`, `no_eligible_route`,
//!   `lock_submitted`, `release`).
//! - Zero signing, key, RPC, or broadcast authority: every output permanently locks
//!   `execution_eligible = false`, `release_permitted = false`, `promotion_evaluated = false`,
//!   and `counts_toward_direct_5bps_gate = false`.

use std::cmp::Ordering;
use std::collections::{BTreeMap, HashMap, HashSet};

use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use sha2::{Digest, Sha256};
use thiserror::Error;

use crate::u256_math::{U256, U512, mul_div_down, mul_u256_to_u512};

pub const RETH_ARBITER_SCHEMA: &str = "oasis.rust-reth-arbiter-eval.v1";
pub const RETH_ARBITER_COMPACT_SCHEMA: &str = "oasis.rust-reth-arbiter-eval.compact.v1";
pub const RETH_ARBITER_DECISION_SCHEMA: &str = "oasis.reth-burn-route-arbiter.v1";

pub const WAD_U64: u64 = 1_000_000_000_000_000_000;
pub const WAD_U256: U256 = U256::from_u64(WAD_U64);
pub const BPS_DENOM: u32 = 10_000;
pub const BPS_DENOM_U64: u64 = 10_000;

pub const DEFAULT_LIGHT_INVENTORY_GAS: u64 = 144_500;
pub const DEFAULT_DIRECT_EKUBO_GAS: u64 = 181_900;
pub const DEFAULT_DIRECT_UNIV4_GAS: u64 = 207_000;
pub const DEFAULT_DIRECT_SPLIT_GAS: u64 = 265_000;
pub const DEFAULT_WSTETH_TWO_HOP_GAS: u64 = 271_555;
pub const DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS: u64 = 419_655;

pub const DEFAULT_MIN_NET_PROFIT_WEI: u64 = 1;
pub const DEFAULT_MAX_BRIBE_SHARE_BPS: u32 = 9_500;
pub const DEFAULT_MIN_REPLACEMENT_GAIN_WEI: u64 = 1;

pub const MAX_CANDIDATES: usize = 256;
pub const MAX_STRESS_BASE_FEES: usize = 64;
pub const MAX_CROSSOVER_PAIRS: usize = 64;
pub const MAX_LEDGER_EVENTS: usize = 256;

#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum RethArbiterError {
    #[error("invalid input: {0}")]
    InvalidInput(String),
    #[error("arithmetic overflow in {0}")]
    Overflow(&'static str),
    #[error("division by zero in {0}")]
    DivisionByZero(&'static str),
}

// --------------------------------------------------------------------------- checked U512/SignedU512

/// Stein's binary GCD for `u64` (zero division, zero panics).
#[must_use]
pub const fn binary_gcd_u64(mut a: u64, mut b: u64) -> u64 {
    if a == 0 {
        return b;
    }
    if b == 0 {
        return a;
    }
    let shift = (a | b).trailing_zeros();
    a >>= a.trailing_zeros();
    loop {
        b >>= b.trailing_zeros();
        if a > b {
            std::mem::swap(&mut a, &mut b);
        }
        b -= a;
        if b == 0 {
            return a << shift;
        }
    }
}

/// Checked `U512 * u64 -> Option<U512>`.
#[must_use]
pub const fn checked_mul_u512_u64(val: U512, mul: u64) -> Option<U512> {
    if mul == 0 {
        return Some(U512::ZERO);
    }
    if mul == 1 {
        return Some(val);
    }
    let m = mul as u128;
    let mut out = [0u64; 8];
    let mut carry = 0u128;
    let mut i = 0;
    while i < 8 {
        let prod = (val.0[i] as u128) * m + carry;
        out[i] = prod as u64;
        carry = prod >> 64;
        i += 1;
    }
    if carry != 0 { None } else { Some(U512(out)) }
}

/// Exact `U512 / u64` returning `(quotient, remainder)`. Returns `None` if `divisor == 0`.
#[must_use]
pub const fn div_rem_u512_by_u64(val: U512, divisor: u64) -> Option<(U512, u64)> {
    if divisor == 0 {
        return None;
    }
    if divisor == 1 {
        return Some((val, 0));
    }
    // Fast path when value fits in u128 (99.9999% of real wei amounts).
    if val.0[2] == 0
        && val.0[3] == 0
        && val.0[4] == 0
        && val.0[5] == 0
        && val.0[6] == 0
        && val.0[7] == 0
    {
        let n = (val.0[0] as u128) | ((val.0[1] as u128) << 64);
        let d = divisor as u128;
        let q = n / d;
        let r = (n % d) as u64;
        return Some((U512::from_u128(q), r));
    }
    let d = divisor as u128;
    let mut out = [0u64; 8];
    let mut rem = 0u128;
    let mut i = 8;
    while i > 0 {
        i -= 1;
        let cur = (rem << 64) | (val.0[i] as u128);
        out[i] = (cur / d) as u64;
        rem = cur % d;
    }
    Some((U512(out), rem as u64))
}

/// Exact arbitrary-sign 512-bit magnitude integer serialized as canonical base-10 decimal string.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SignedU512 {
    pub neg: bool,
    pub mag: U512,
}

impl SignedU512 {
    pub const ZERO: Self = Self {
        neg: false,
        mag: U512::ZERO,
    };

    #[must_use]
    pub const fn new(neg: bool, mag: U512) -> Self {
        if mag.is_zero() {
            Self::ZERO
        } else {
            Self { neg, mag }
        }
    }

    #[must_use]
    pub const fn from_u512(mag: U512) -> Self {
        Self::new(false, mag)
    }

    #[must_use]
    pub const fn from_u256(val: U256) -> Self {
        Self::from_u512(val.to_u512())
    }

    #[must_use]
    pub fn from_u512_diff(lhs: U512, rhs: U512) -> Self {
        if lhs >= rhs {
            Self::new(false, lhs.checked_sub(rhs).unwrap_or(U512::ZERO))
        } else {
            Self::new(true, rhs.checked_sub(lhs).unwrap_or(U512::ZERO))
        }
    }

    #[must_use]
    pub fn from_u256_diff(lhs: U256, rhs: U256) -> Self {
        Self::from_u512_diff(lhs.to_u512(), rhs.to_u512())
    }

    #[must_use]
    pub const fn is_zero(self) -> bool {
        self.mag.is_zero()
    }

    #[must_use]
    pub const fn is_positive(self) -> bool {
        !self.neg && !self.mag.is_zero()
    }

    #[must_use]
    pub const fn is_negative(self) -> bool {
        self.neg && !self.mag.is_zero()
    }

    #[must_use]
    pub const fn negated(self) -> Self {
        Self::new(!self.neg, self.mag)
    }

    #[must_use]
    pub fn checked_add(self, rhs: Self) -> Option<Self> {
        if self.neg == rhs.neg {
            let mag = self.mag.checked_add(rhs.mag)?;
            Some(Self::new(self.neg, mag))
        } else if self.mag >= rhs.mag {
            let mag = self.mag.checked_sub(rhs.mag)?;
            Some(Self::new(self.neg, mag))
        } else {
            let mag = rhs.mag.checked_sub(self.mag)?;
            Some(Self::new(rhs.neg, mag))
        }
    }

    #[must_use]
    pub fn checked_sub(self, rhs: Self) -> Option<Self> {
        self.checked_add(rhs.negated())
    }

    #[must_use]
    pub fn checked_sub_u512(self, rhs: U512) -> Option<Self> {
        self.checked_sub(Self::from_u512(rhs))
    }

    #[must_use]
    pub const fn checked_mul_u64(self, mul: u64) -> Option<Self> {
        match checked_mul_u512_u64(self.mag, mul) {
            Some(mag) => Some(Self::new(self.neg, mag)),
            None => None,
        }
    }

    #[must_use]
    pub fn to_dec_string(self) -> String {
        let mut buf = [0u8; 160];
        let idx = format_signed_u512_into(self.neg, self.mag, &mut buf);
        std::str::from_utf8(&buf[idx..])
            .expect("ASCII signed decimal digits")
            .to_owned()
    }
}

impl Ord for SignedU512 {
    fn cmp(&self, other: &Self) -> Ordering {
        let self_neg = self.is_negative();
        let other_neg = other.is_negative();
        match (self_neg, other_neg) {
            (true, false) => Ordering::Less,
            (false, true) => Ordering::Greater,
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

impl Serialize for SignedU512 {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let mut buf = [0u8; 160];
        let idx = format_signed_u512_into(self.neg, self.mag, &mut buf);
        let s = std::str::from_utf8(&buf[idx..]).expect("ASCII signed decimal digits");
        serializer.serialize_str(s)
    }
}

/// Exact reduced rational `numerator / denominator` (`denominator > 0`, `gcd(|num|, den) == 1`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ExactRational {
    pub numerator: SignedU512,
    pub denominator: u64,
}

impl ExactRational {
    #[must_use]
    pub fn from_signed_u512_over_u64(num: SignedU512, den: u64) -> Option<Self> {
        if den == 0 {
            return None;
        }
        if num.is_zero() {
            return Some(Self {
                numerator: SignedU512::ZERO,
                denominator: 1,
            });
        }
        let (_, rem) = div_rem_u512_by_u64(num.mag, den)?;
        let g = binary_gcd_u64(rem, den);
        let (red_mag, _) = div_rem_u512_by_u64(num.mag, g)?;
        Some(Self {
            numerator: SignedU512::new(num.neg, red_mag),
            denominator: den / g,
        })
    }

    /// Exact mathematical floor division matching Python `Fraction.numerator // Fraction.denominator`.
    #[must_use]
    pub fn floor_signed_u512(self) -> Option<SignedU512> {
        let (q, r) = div_rem_u512_by_u64(self.numerator.mag, self.denominator)?;
        if !self.numerator.is_negative() {
            Some(SignedU512::from_u512(q))
        } else if r == 0 {
            Some(SignedU512::new(true, q))
        } else {
            let floored_mag = q.checked_add(U512::ONE)?;
            Some(SignedU512::new(true, floored_mag))
        }
    }

    /// Exact total comparison between two reduced rationals using checked cross-multiplication.
    #[must_use]
    pub fn checked_cmp(self, other: Self) -> Option<Ordering> {
        let a_neg = self.numerator.is_negative();
        let b_neg = other.numerator.is_negative();
        if self.numerator.is_zero() && other.numerator.is_zero() {
            return Some(Ordering::Equal);
        }
        if a_neg && !b_neg {
            return Some(Ordering::Less);
        }
        if !a_neg && b_neg {
            return Some(Ordering::Greater);
        }
        let lhs = checked_mul_u512_u64(self.numerator.mag, other.denominator)?;
        let rhs = checked_mul_u512_u64(other.numerator.mag, self.denominator)?;
        let ord = lhs.cmp(&rhs);
        Some(if a_neg { ord.reverse() } else { ord })
    }

    /// Exact check for `self - incumbent >= min_gain` with zero rounding or float conversion.
    #[must_use]
    pub fn gain_at_least_u256(self, incumbent: Self, min_gain: U256) -> Option<bool> {
        let lhs_a = self.numerator.checked_mul_u64(incumbent.denominator)?;
        let lhs_b = incumbent.numerator.checked_mul_u64(self.denominator)?;
        let diff = lhs_a.checked_sub(lhs_b)?;
        if diff.is_negative() {
            return Some(false);
        }
        let den_prod =
            u128::from(self.denominator).checked_mul(u128::from(incumbent.denominator))?;
        let rhs = mul_u256_to_u512(min_gain, U256::from_u128(den_prod));
        Some(diff.mag >= rhs)
    }
}

impl Serialize for ExactRational {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeStruct;
        let mut s = serializer.serialize_struct("ExactRational", 2)?;
        s.serialize_field("numerator", &self.numerator)?;
        let mut buf = [0u8; 24];
        let len = buf.len();
        let idx = write_u64_unpadded(self.denominator, &mut buf, len);
        let den_str = std::str::from_utf8(&buf[idx..]).expect("ASCII digits");
        s.serialize_field("denominator", den_str)?;
        s.end()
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
fn format_u256_into(val: U256, buf: &mut [u8]) -> usize {
    if val.0[2] == 0 && val.0[3] == 0 {
        let v128 = u128::from(val.0[0]) | (u128::from(val.0[1]) << 64);
        return format_u128_into(v128, buf);
    }
    let mut limbs = val.0;
    let mut idx = buf.len();
    while limbs[3] != 0 || limbs[2] != 0 || limbs[1] != 0 || limbs[0] >= E19_U64 {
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

#[inline]
fn format_u512_into(val: U512, buf: &mut [u8]) -> usize {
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

#[inline]
fn format_signed_u512_into(neg: bool, mag: U512, buf: &mut [u8; 160]) -> usize {
    if mag.is_zero() {
        buf[159] = b'0';
        return 159;
    }
    let mut idx = format_u512_into(mag, buf);
    if neg {
        idx -= 1;
        buf[idx] = b'-';
    }
    idx
}

#[inline]
fn serialize_u256_fast<S: Serializer>(val: &U256, serializer: S) -> Result<S::Ok, S::Error> {
    let mut buf = [0u8; 80];
    let idx = format_u256_into(*val, &mut buf);
    let s = std::str::from_utf8(&buf[idx..]).expect("ASCII decimal digits");
    serializer.serialize_str(s)
}

#[inline]
fn serialize_u512_fast<S: Serializer>(val: &U512, serializer: S) -> Result<S::Ok, S::Error> {
    let mut buf = [0u8; 160];
    let idx = format_u512_into(*val, &mut buf);
    let s = std::str::from_utf8(&buf[idx..]).expect("ASCII decimal digits");
    serializer.serialize_str(s)
}

#[inline]
fn serialize_opt_u512_fast<S: Serializer>(
    val: &Option<U512>,
    serializer: S,
) -> Result<S::Ok, S::Error> {
    match val {
        Some(v) => serialize_u512_fast(v, serializer),
        None => serializer.serialize_none(),
    }
}

#[inline]
fn serialize_i128_str<S: Serializer>(val: &i128, serializer: S) -> Result<S::Ok, S::Error> {
    let mut buf = [0u8; 44];
    let neg = *val < 0;
    let mag = val.unsigned_abs();
    let mut idx = format_u128_into(mag, &mut buf);
    if neg {
        idx -= 1;
        buf[idx] = b'-';
    }
    let s = std::str::from_utf8(&buf[idx..]).expect("ASCII signed decimal digits");
    serializer.serialize_str(s)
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

fn parse_strict_u32_str(s: &str) -> Result<u32, &'static str> {
    if !is_canonical_unsigned_decimal(s) {
        return Err("expected canonical unsigned base-10 integer string");
    }
    s.parse::<u32>().map_err(|_| "u32 overflow")
}

fn parse_strict_u64_str(s: &str) -> Result<u64, &'static str> {
    if !is_canonical_unsigned_decimal(s) {
        return Err("expected canonical unsigned base-10 integer string");
    }
    s.parse::<u64>().map_err(|_| "u64 overflow")
}

fn parse_strict_u256_str(s: &str) -> Result<U256, &'static str> {
    if !is_canonical_unsigned_decimal(s) {
        return Err("expected canonical unsigned base-10 integer string");
    }
    if s.len() <= 38 {
        let v = s.parse::<u128>().map_err(|_| "U256 overflow")?;
        return Ok(U256::from_u128(v));
    }
    let bytes = s.as_bytes();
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
            return Err("U256 overflow");
        }
        acc = U256(out);
        pos = end;
    }
    Ok(acc)
}

mod serde_strict_u32 {
    use super::*;

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<u32, D::Error> {
        struct Visitor;
        impl de::Visitor<'_> for Visitor {
            type Value = u32;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a non-negative u32 integer or canonical base-10 decimal string")
            }

            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> {
                u32::try_from(v).map_err(|_| E::custom("u32 overflow"))
            }

            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
                u32::try_from(v).map_err(|_| E::custom("negative or out-of-range integer for u32"))
            }

            fn visit_u128<E: de::Error>(self, v: u128) -> Result<Self::Value, E> {
                u32::try_from(v).map_err(|_| E::custom("u32 overflow"))
            }

            fn visit_i128<E: de::Error>(self, v: i128) -> Result<Self::Value, E> {
                u32::try_from(v).map_err(|_| E::custom("negative or out-of-range integer for u32"))
            }

            fn visit_f64<E: de::Error>(self, _v: f64) -> Result<Self::Value, E> {
                Err(E::custom("floating-point number not permitted"))
            }

            fn visit_bool<E: de::Error>(self, _v: bool) -> Result<Self::Value, E> {
                Err(E::custom("boolean not permitted where integer expected"))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_u32_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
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
                parse_strict_u64_str(v).map_err(E::custom)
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
                parse_strict_u256_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

#[derive(Debug, Clone, Copy)]
pub struct StrictU256(pub U256);

impl<'de> Deserialize<'de> for StrictU256 {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        serde_strict_u256::deserialize(deserializer).map(Self)
    }
}

mod serde_strict_opt_u256 {
    use super::*;

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<U256>, D::Error> {
        Option::<StrictU256>::deserialize(deserializer).map(|opt| opt.map(|v| v.0))
    }
}

fn default_min_net_profit_wei() -> U256 {
    U256::from_u64(DEFAULT_MIN_NET_PROFIT_WEI)
}

fn default_max_bribe_share_bps() -> u32 {
    DEFAULT_MAX_BRIBE_SHARE_BPS
}

fn default_win_prob_bps() -> u32 {
    BPS_DENOM
}

fn default_min_replacement_gain_wei() -> U256 {
    U256::from_u64(DEFAULT_MIN_REPLACEMENT_GAIN_WEI)
}

fn default_true() -> bool {
    true
}

// --------------------------------------------------------------------------- enums & validation

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum RouteFamily {
    DirectSingle,
    DirectSplit,
    LightInventory,
    WstethTwoHop,
}

impl RouteFamily {
    pub fn parse(raw: &str) -> Result<Self, RethArbiterError> {
        match raw {
            "direct_single" => Ok(Self::DirectSingle),
            "direct_split" => Ok(Self::DirectSplit),
            "wsteth_two_hop" => Ok(Self::WstethTwoHop),
            "light_inventory" => Ok(Self::LightInventory),
            _ => Err(RethArbiterError::InvalidInput(format!(
                "route_family must be one of ('direct_single', 'direct_split', \
                 'wsteth_two_hop', 'light_inventory'), got {raw:?}"
            ))),
        }
    }

    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::DirectSingle => "direct_single",
            Self::DirectSplit => "direct_split",
            Self::WstethTwoHop => "wsteth_two_hop",
            Self::LightInventory => "light_inventory",
        }
    }
}

impl Serialize for RouteFamily {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(self.as_str())
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum PathTier {
    Fast,
    Slow,
}

impl PathTier {
    pub fn parse(raw: &str) -> Result<Self, RethArbiterError> {
        match raw {
            "fast" => Ok(Self::Fast),
            "slow" => Ok(Self::Slow),
            _ => Err(RethArbiterError::InvalidInput(format!(
                "path_tier must be one of ('fast', 'slow'), got {raw:?}"
            ))),
        }
    }

    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Fast => "fast",
            Self::Slow => "slow",
        }
    }

    #[must_use]
    pub const fn rank(self) -> u8 {
        match self {
            Self::Fast => 0,
            Self::Slow => 1,
        }
    }
}

impl Serialize for PathTier {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(self.as_str())
    }
}

fn validate_nonempty_str(value: &str, name: &str) -> Result<String, RethArbiterError> {
    if value.is_empty() || value.trim() != value {
        return Err(RethArbiterError::InvalidInput(format!(
            "{name} must be a non-empty string without leading/trailing whitespace"
        )));
    }
    if value.chars().any(|c| (c as u32) < 32) {
        return Err(RethArbiterError::InvalidInput(format!(
            "{name} must not contain control characters"
        )));
    }
    Ok(value.to_owned())
}

fn validate_hash32(value: &str, name: &str) -> Result<String, RethArbiterError> {
    let Some(hex_part) = value.strip_prefix("0x") else {
        return Err(RethArbiterError::InvalidInput(format!(
            "{name} must be a 32-byte 0x-prefixed hex string"
        )));
    };
    if hex_part.len() != 64 || !hex_part.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(RethArbiterError::InvalidInput(format!(
            "{name} must be a 32-byte 0x-prefixed hex string"
        )));
    }
    Ok(value.to_ascii_lowercase())
}

// --------------------------------------------------------------------------- request DTOs

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RethArbiterCandidateInput {
    pub route_id: String,
    pub route_family: String,
    pub path_tier: String,
    pub venue: String,
    pub pool_ids: Vec<String>,
    #[serde(with = "serde_strict_u256")]
    pub reth_burn_wei: U256,
    #[serde(with = "serde_strict_u256")]
    pub eth_in_wei: U256,
    #[serde(with = "serde_strict_u64")]
    pub gas_used: u64,
    #[serde(default, with = "serde_strict_u256")]
    pub bribe_wei: U256,
    #[serde(default, with = "serde_strict_u256")]
    pub extra_cost_wei: U256,
    #[serde(default, with = "serde_strict_u256")]
    pub opportunity_cost_wei: U256,
    #[serde(default = "default_win_prob_bps", with = "serde_strict_u32")]
    pub win_prob_bps: u32,
    #[serde(default, with = "serde_strict_u32")]
    pub revert_prob_bps: u32,
    #[serde(default, with = "serde_strict_u64")]
    pub revert_gas_used: u64,
    #[serde(default, with = "serde_strict_u256")]
    pub requires_inventory_reth_wei: U256,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AntiSelfBidEventInput {
    pub op: String,
    #[serde(default, with = "serde_strict_opt_u64")]
    pub block_number: Option<u64>,
    #[serde(default)]
    pub collateral_epoch_id: Option<String>,
    #[serde(default)]
    pub route_ids: Option<Vec<String>>,
    #[serde(default, with = "serde_strict_opt_u256")]
    pub base_fee_wei: Option<U256>,
    #[serde(default)]
    pub mark_submitted: bool,
    #[serde(default, with = "serde_strict_opt_u256")]
    pub min_replacement_gain_wei: Option<U256>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AntiSelfBidAuditRequest {
    #[serde(
        default = "default_min_replacement_gain_wei",
        with = "serde_strict_u256"
    )]
    pub min_replacement_gain_wei: U256,
    #[serde(default = "default_true")]
    pub run_bidirectional_audit: bool,
    #[serde(default)]
    pub events: Vec<AntiSelfBidEventInput>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RethArbiterRequest {
    #[serde(with = "serde_strict_u64")]
    pub block_number: u64,
    pub block_hash: String,
    pub collateral_epoch_id: String,
    #[serde(with = "serde_strict_u256")]
    pub reth_burn_wei: U256,
    #[serde(with = "serde_strict_u256")]
    pub exchange_rate_wad: U256,
    #[serde(with = "serde_strict_u256")]
    pub base_fee_wei: U256,
    #[serde(default, with = "serde_strict_u256")]
    pub inventory_reth_wei: U256,
    #[serde(default = "default_min_net_profit_wei", with = "serde_strict_u256")]
    pub min_net_profit_wei: U256,
    #[serde(default = "default_max_bribe_share_bps", with = "serde_strict_u32")]
    pub max_bribe_share_bps: u32,
    pub candidates: Vec<RethArbiterCandidateInput>,
    #[serde(default)]
    pub stress_base_fees_wei: Vec<StrictU256>,
    #[serde(default)]
    pub crossover_pairs: Vec<[String; 2]>,
    #[serde(default)]
    pub anti_self_bid_audit: Option<AntiSelfBidAuditRequest>,
    #[serde(default)]
    pub compact_wire: bool,
}

// --------------------------------------------------------------------------- core domain types

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct RethBurnRouteCandidate {
    pub route_id: String,
    pub route_family: RouteFamily,
    pub path_tier: PathTier,
    pub venue: String,
    pub pool_ids: Vec<String>,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub reth_burn_wei: U256,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub eth_in_wei: U256,
    pub gas_used: u64,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub bribe_wei: U256,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub extra_cost_wei: U256,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub opportunity_cost_wei: U256,
    pub win_prob_bps: u32,
    pub revert_prob_bps: u32,
    pub revert_gas_used: u64,
    pub effective_revert_gas_used: u64,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub requires_inventory_reth_wei: U256,
}

impl RethBurnRouteCandidate {
    pub fn from_input(input: &RethArbiterCandidateInput) -> Result<Self, RethArbiterError> {
        let route_id = validate_nonempty_str(&input.route_id, "route_id")?;
        let route_family = RouteFamily::parse(&input.route_family)?;
        let path_tier = PathTier::parse(&input.path_tier)?;
        let venue = validate_nonempty_str(&input.venue, "venue")?;

        let mut normalized_pools = Vec::with_capacity(input.pool_ids.len());
        let mut seen_pools = HashSet::with_capacity(input.pool_ids.len());
        for (idx, raw_pool) in input.pool_ids.iter().enumerate() {
            let clean =
                validate_nonempty_str(raw_pool, &format!("pool_ids[{idx}]"))?.to_lowercase();
            if !seen_pools.insert(clean.clone()) {
                return Err(RethArbiterError::InvalidInput(format!(
                    "duplicate pool_id {clean:?} in pool_ids"
                )));
            }
            normalized_pools.push(clean);
        }
        if normalized_pools.is_empty() && route_family != RouteFamily::LightInventory {
            return Err(RethArbiterError::InvalidInput(format!(
                "route_family {:?} requires non-empty pool_ids",
                route_family.as_str()
            )));
        }

        if input.reth_burn_wei.is_zero() {
            return Err(RethArbiterError::InvalidInput(
                "reth_burn_wei must be >= 1".to_owned(),
            ));
        }
        if input.eth_in_wei.is_zero() {
            return Err(RethArbiterError::InvalidInput(
                "eth_in_wei must be >= 1".to_owned(),
            ));
        }
        if input.gas_used == 0 {
            return Err(RethArbiterError::InvalidInput(
                "gas_used must be >= 1".to_owned(),
            ));
        }
        if input.win_prob_bps > BPS_DENOM {
            return Err(RethArbiterError::InvalidInput(format!(
                "win_prob_bps must be <= {BPS_DENOM}, got {}",
                input.win_prob_bps
            )));
        }
        if input.revert_prob_bps > BPS_DENOM {
            return Err(RethArbiterError::InvalidInput(format!(
                "revert_prob_bps must be <= {BPS_DENOM}, got {}",
                input.revert_prob_bps
            )));
        }
        let prob_sum = input
            .win_prob_bps
            .checked_add(input.revert_prob_bps)
            .ok_or(RethArbiterError::Overflow("win_prob_bps + revert_prob_bps"))?;
        if prob_sum > BPS_DENOM {
            return Err(RethArbiterError::InvalidInput(format!(
                "win_prob_bps ({}) + revert_prob_bps ({}) must be <= {BPS_DENOM}",
                input.win_prob_bps, input.revert_prob_bps
            )));
        }
        if route_family == RouteFamily::LightInventory
            && input.requires_inventory_reth_wei < input.reth_burn_wei
        {
            return Err(RethArbiterError::InvalidInput(
                "light_inventory candidate requires_inventory_reth_wei must be >= reth_burn_wei"
                    .to_owned(),
            ));
        }

        let effective_revert_gas_used = if input.revert_prob_bps > 0 && input.revert_gas_used == 0 {
            input.gas_used
        } else {
            input.revert_gas_used
        };

        Ok(Self {
            route_id,
            route_family,
            path_tier,
            venue,
            pool_ids: normalized_pools,
            reth_burn_wei: input.reth_burn_wei,
            eth_in_wei: input.eth_in_wei,
            gas_used: input.gas_used,
            bribe_wei: input.bribe_wei,
            extra_cost_wei: input.extra_cost_wei,
            opportunity_cost_wei: input.opportunity_cost_wei,
            win_prob_bps: input.win_prob_bps,
            revert_prob_bps: input.revert_prob_bps,
            revert_gas_used: input.revert_gas_used,
            effective_revert_gas_used,
            requires_inventory_reth_wei: input.requires_inventory_reth_wei,
        })
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct EvaluatedRouteCandidate {
    pub route_id: String,
    pub route_family: RouteFamily,
    pub path_tier: PathTier,
    pub venue: String,
    pub pool_ids: Vec<String>,
    pub candidate: RethBurnRouteCandidate,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub eth_redeemed_wei: U256,
    pub gross_spread_wei: SignedU512,
    #[serde(serialize_with = "serialize_u512_fast")]
    pub gas_cost_wei: U512,
    pub net_before_bribe_wei: SignedU512,
    pub net_after_bribe_wei: SignedU512,
    #[serde(serialize_with = "serialize_u512_fast")]
    pub raw_max_bid_capacity_wei: U512,
    #[serde(serialize_with = "serialize_u512_fast")]
    pub policy_max_bribe_wei: U512,
    #[serde(serialize_with = "serialize_u512_fast")]
    pub max_bid_capacity_wei: U512,
    pub bribe_within_policy_cap: bool,
    pub effective_revert_gas_used: u64,
    #[serde(serialize_with = "serialize_u512_fast")]
    pub revert_gas_cost_wei: U512,
    pub ev_exact: ExactRational,
    pub ev_floor_wei: SignedU512,
    pub inventory_ok: bool,
    pub eligible: bool,
    pub rejection_reason: Option<&'static str>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct CrossoverResult {
    #[serde(serialize_with = "serialize_opt_u512_fast")]
    pub crossover_base_fee_wei: Option<U512>,
    pub crossover_exact_wei: Option<ExactRational>,
    pub lower_gas_route_id: String,
    pub higher_gas_route_id: String,
    pub dominance: &'static str,
    #[serde(serialize_with = "serialize_i128_str")]
    pub delta_gas: i128,
    pub delta_non_gas_cost_wei: SignedU512,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct PairCrossoverEntry {
    pub route_id_a: String,
    pub route_id_b: String,
    pub crossover: CrossoverResult,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct RethBurnArbitrationDecision {
    pub schema: &'static str,
    pub block_number: u64,
    pub block_hash: String,
    pub collateral_epoch_id: String,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub reth_burn_wei: U256,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub exchange_rate_wad: U256,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub base_fee_wei: U256,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub inventory_reth_wei: U256,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub min_net_profit_wei: U256,
    pub max_bribe_share_bps: u32,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub eth_redeemed_wei: U256,
    pub has_eligible_route: bool,
    pub selected_route_id: Option<String>,
    pub selected_route_family: Option<RouteFamily>,
    pub selected: Option<EvaluatedRouteCandidate>,
    pub ranked_eligible: Vec<EvaluatedRouteCandidate>,
    pub rejected: Vec<EvaluatedRouteCandidate>,
    pub runner_up_crossover: Option<CrossoverResult>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
    pub counts_toward_direct_5bps_gate: bool,
    pub decision_sha256: String,
}

// --------------------------------------------------------------------------- core math functions

/// Evaluate one validated `RethBurnRouteCandidate` with exact integer & rational math.
pub fn evaluate_route_candidate(
    candidate: &RethBurnRouteCandidate,
    reth_burn_wei: U256,
    exchange_rate_wad: U256,
    base_fee_wei: U256,
    inventory_reth_wei: U256,
    min_net_profit_wei: U256,
    max_bribe_share_bps: u32,
) -> Result<EvaluatedRouteCandidate, RethArbiterError> {
    if reth_burn_wei.is_zero() {
        return Err(RethArbiterError::InvalidInput(
            "reth_burn_wei must be >= 1".to_owned(),
        ));
    }
    if exchange_rate_wad.is_zero() {
        return Err(RethArbiterError::InvalidInput(
            "exchange_rate_wad must be >= 1".to_owned(),
        ));
    }
    if max_bribe_share_bps > BPS_DENOM {
        return Err(RethArbiterError::InvalidInput(format!(
            "max_bribe_share_bps must be <= {BPS_DENOM}, got {max_bribe_share_bps}"
        )));
    }
    if candidate.reth_burn_wei != reth_burn_wei {
        return Err(RethArbiterError::InvalidInput(format!(
            "candidate {:?} reth_burn_wei ({}) does not match arbitration reth_burn_wei ({})",
            candidate.route_id, candidate.reth_burn_wei, reth_burn_wei
        )));
    }

    let eth_redeemed_wei = mul_div_down(reth_burn_wei, exchange_rate_wad, WAD_U256)
        .ok_or(RethArbiterError::Overflow("eth_redeemed_wei"))?;
    let gross_spread_wei = SignedU512::from_u256_diff(eth_redeemed_wei, candidate.eth_in_wei);
    let gas_cost_wei = mul_u256_to_u512(U256::from_u64(candidate.gas_used), base_fee_wei);

    let net_before_bribe_wei = gross_spread_wei
        .checked_sub_u512(gas_cost_wei)
        .and_then(|v| v.checked_sub_u512(candidate.extra_cost_wei.to_u512()))
        .ok_or(RethArbiterError::Overflow("net_before_bribe_wei"))?;
    let net_after_bribe_wei = net_before_bribe_wei
        .checked_sub_u512(candidate.bribe_wei.to_u512())
        .ok_or(RethArbiterError::Overflow("net_after_bribe_wei"))?;

    let min_profit_u512 = min_net_profit_wei.to_u512();
    let raw_max_bid_capacity_wei =
        if !net_before_bribe_wei.is_negative() && net_before_bribe_wei.mag >= min_profit_u512 {
            net_before_bribe_wei
                .mag
                .checked_sub(min_profit_u512)
                .ok_or(RethArbiterError::Overflow("raw_max_bid_capacity_wei"))?
        } else {
            U512::ZERO
        };

    let share_capped_bribe_wei = if !net_before_bribe_wei.is_negative() {
        let scaled = checked_mul_u512_u64(net_before_bribe_wei.mag, u64::from(max_bribe_share_bps))
            .ok_or(RethArbiterError::Overflow("share_capped_bribe_wei"))?;
        let (q, _) = div_rem_u512_by_u64(scaled, BPS_DENOM_U64)
            .ok_or(RethArbiterError::DivisionByZero("BPS_DENOM"))?;
        q
    } else {
        U512::ZERO
    };

    let policy_max_bribe_wei = raw_max_bid_capacity_wei.min(share_capped_bribe_wei);
    let bribe_within_policy_cap = candidate.bribe_wei.to_u512() <= policy_max_bribe_wei;

    let revert_gas_eff = candidate.effective_revert_gas_used;
    let revert_gas_cost_wei = mul_u256_to_u512(U256::from_u64(revert_gas_eff), base_fee_wei);

    // Exact rational EV over common denominator BPS_DENOM = 10_000:
    // ev_exact = (win_prob_bps * net_after_bribe - revert_prob_bps * revert_gas_cost
    //             - BPS_DENOM * opportunity_cost) / BPS_DENOM
    let win_term = net_after_bribe_wei
        .checked_mul_u64(u64::from(candidate.win_prob_bps))
        .ok_or(RethArbiterError::Overflow("ev_win_term"))?;
    let revert_term =
        checked_mul_u512_u64(revert_gas_cost_wei, u64::from(candidate.revert_prob_bps))
            .ok_or(RethArbiterError::Overflow("ev_revert_term"))?;
    let opp_term = checked_mul_u512_u64(candidate.opportunity_cost_wei.to_u512(), BPS_DENOM_U64)
        .ok_or(RethArbiterError::Overflow("ev_opportunity_term"))?;
    let ev_raw_num = win_term
        .checked_sub_u512(revert_term)
        .and_then(|v| v.checked_sub_u512(opp_term))
        .ok_or(RethArbiterError::Overflow("ev_exact_numerator"))?;

    let ev_exact = ExactRational::from_signed_u512_over_u64(ev_raw_num, BPS_DENOM_U64)
        .ok_or(RethArbiterError::DivisionByZero("BPS_DENOM"))?;
    let ev_floor_wei = ev_exact
        .floor_signed_u512()
        .ok_or(RethArbiterError::Overflow("ev_floor_wei"))?;

    let inventory_ok = candidate.requires_inventory_reth_wei <= inventory_reth_wei;
    let min_profit_signed = SignedU512::from_u256(min_net_profit_wei);
    let net_before_ok = net_before_bribe_wei >= min_profit_signed;
    let net_after_ok = net_after_bribe_wei >= min_profit_signed;
    let ev_pos_ok = ev_floor_wei.is_positive();

    let rejection_reason = if !inventory_ok {
        Some("insufficient_reth_inventory")
    } else if !net_before_ok {
        Some("net_before_bribe_below_minimum")
    } else if !net_after_ok {
        Some("net_after_bribe_below_minimum")
    } else if !ev_pos_ok {
        Some("non_positive_ev")
    } else {
        None
    };

    let eligible = inventory_ok && net_before_ok && net_after_ok && ev_pos_ok;

    Ok(EvaluatedRouteCandidate {
        route_id: candidate.route_id.clone(),
        route_family: candidate.route_family,
        path_tier: candidate.path_tier,
        venue: candidate.venue.clone(),
        pool_ids: candidate.pool_ids.clone(),
        candidate: candidate.clone(),
        eth_redeemed_wei,
        gross_spread_wei,
        gas_cost_wei,
        net_before_bribe_wei,
        net_after_bribe_wei,
        raw_max_bid_capacity_wei,
        policy_max_bribe_wei,
        max_bid_capacity_wei: raw_max_bid_capacity_wei,
        bribe_within_policy_cap,
        effective_revert_gas_used: revert_gas_eff,
        revert_gas_cost_wei,
        ev_exact,
        ev_floor_wei,
        inventory_ok,
        eligible,
        rejection_reason,
    })
}

/// Exact base-fee crossover where `net_before_bribe(A) == net_before_bribe(B)`.
pub fn compute_base_fee_crossover_wei(
    candidate_a: &RethBurnRouteCandidate,
    candidate_b: &RethBurnRouteCandidate,
) -> Result<CrossoverResult, RethArbiterError> {
    if candidate_a.reth_burn_wei != candidate_b.reth_burn_wei {
        return Err(RethArbiterError::InvalidInput(format!(
            "candidates have mismatched reth_burn_wei: {} vs {}",
            candidate_a.reth_burn_wei, candidate_b.reth_burn_wei
        )));
    }

    let cost_a = candidate_a
        .eth_in_wei
        .to_u512()
        .checked_add(candidate_a.extra_cost_wei.to_u512())
        .ok_or(RethArbiterError::Overflow("cost_a"))?;
    let cost_b = candidate_b
        .eth_in_wei
        .to_u512()
        .checked_add(candidate_b.extra_cost_wei.to_u512())
        .ok_or(RethArbiterError::Overflow("cost_b"))?;
    let delta_cost_wei = SignedU512::from_u512_diff(cost_b, cost_a);
    let delta_gas = i128::from(candidate_a.gas_used) - i128::from(candidate_b.gas_used);

    if delta_gas == 0 {
        let dominance = if delta_cost_wei.is_zero() {
            "identical"
        } else if delta_cost_wei.is_positive() {
            "always_a"
        } else {
            "always_b"
        };
        return Ok(CrossoverResult {
            crossover_base_fee_wei: None,
            crossover_exact_wei: None,
            lower_gas_route_id: candidate_a.route_id.clone(),
            higher_gas_route_id: candidate_b.route_id.clone(),
            dominance,
            delta_gas: 0,
            delta_non_gas_cost_wei: delta_cost_wei,
        });
    }

    if delta_gas > 0 {
        let lower_gas_route_id = candidate_b.route_id.clone();
        let higher_gas_route_id = candidate_a.route_id.clone();
        if !delta_cost_wei.is_positive() {
            return Ok(CrossoverResult {
                crossover_base_fee_wei: None,
                crossover_exact_wei: None,
                lower_gas_route_id,
                higher_gas_route_id,
                dominance: "always_b",
                delta_gas,
                delta_non_gas_cost_wei: delta_cost_wei,
            });
        }
        let den =
            u64::try_from(delta_gas).map_err(|_| RethArbiterError::Overflow("delta_gas_u64"))?;
        let exact = ExactRational::from_signed_u512_over_u64(delta_cost_wei, den)
            .ok_or(RethArbiterError::DivisionByZero("delta_gas"))?;
        let (q, r) = div_rem_u512_by_u64(delta_cost_wei.mag, den)
            .ok_or(RethArbiterError::DivisionByZero("delta_gas"))?;
        let crossover_wei = if r == 0 {
            q
        } else {
            q.checked_add(U512::ONE)
                .ok_or(RethArbiterError::Overflow("crossover_ceil_div"))?
        };
        return Ok(CrossoverResult {
            crossover_base_fee_wei: Some(crossover_wei),
            crossover_exact_wei: Some(exact),
            lower_gas_route_id,
            higher_gas_route_id,
            dominance: "crossover",
            delta_gas,
            delta_non_gas_cost_wei: delta_cost_wei,
        });
    }

    // delta_gas < 0: candidate_a uses strictly less gas than candidate_b.
    let abs_delta_gas =
        u64::try_from(-delta_gas).map_err(|_| RethArbiterError::Overflow("abs_delta_gas_u64"))?;
    let b_cost_advantage = delta_cost_wei.negated();
    let lower_gas_route_id = candidate_a.route_id.clone();
    let higher_gas_route_id = candidate_b.route_id.clone();
    if !b_cost_advantage.is_positive() {
        return Ok(CrossoverResult {
            crossover_base_fee_wei: None,
            crossover_exact_wei: None,
            lower_gas_route_id,
            higher_gas_route_id,
            dominance: "always_a",
            delta_gas,
            delta_non_gas_cost_wei: delta_cost_wei,
        });
    }
    let exact = ExactRational::from_signed_u512_over_u64(b_cost_advantage, abs_delta_gas)
        .ok_or(RethArbiterError::DivisionByZero("abs_delta_gas"))?;
    let (q, r) = div_rem_u512_by_u64(b_cost_advantage.mag, abs_delta_gas)
        .ok_or(RethArbiterError::DivisionByZero("abs_delta_gas"))?;
    let crossover_wei = if r == 0 {
        q
    } else {
        q.checked_add(U512::ONE)
            .ok_or(RethArbiterError::Overflow("crossover_ceil_div"))?
    };
    Ok(CrossoverResult {
        crossover_base_fee_wei: Some(crossover_wei),
        crossover_exact_wei: Some(exact),
        lower_gas_route_id,
        higher_gas_route_id,
        dominance: "crossover",
        delta_gas,
        delta_non_gas_cost_wei: delta_cost_wei,
    })
}

/// Deterministic comparator matching Python `_ranking_key` exactly.
fn compare_ranked_candidates(
    a: &EvaluatedRouteCandidate,
    b: &EvaluatedRouteCandidate,
) -> Result<Ordering, RethArbiterError> {
    // 1. ev_floor_wei DESC
    match b.ev_floor_wei.cmp(&a.ev_floor_wei) {
        Ordering::Equal => {}
        ord => return Ok(ord),
    }
    // 2. ev_exact DESC
    let ev_ord = b
        .ev_exact
        .checked_cmp(a.ev_exact)
        .ok_or(RethArbiterError::Overflow("ev_exact_cmp"))?;
    match ev_ord {
        Ordering::Equal => {}
        ord => return Ok(ord),
    }
    // 3. max_bid_capacity_wei DESC
    match b.max_bid_capacity_wei.cmp(&a.max_bid_capacity_wei) {
        Ordering::Equal => {}
        ord => return Ok(ord),
    }
    // 4. policy_max_bribe_wei DESC
    match b.policy_max_bribe_wei.cmp(&a.policy_max_bribe_wei) {
        Ordering::Equal => {}
        ord => return Ok(ord),
    }
    // 5. gas_used ASC
    match a.candidate.gas_used.cmp(&b.candidate.gas_used) {
        Ordering::Equal => {}
        ord => return Ok(ord),
    }
    // 6. path_tier: fast (0) before slow (1)
    match a
        .candidate
        .path_tier
        .rank()
        .cmp(&b.candidate.path_tier.rank())
    {
        Ordering::Equal => {}
        ord => return Ok(ord),
    }
    // 7. route_id ASC
    Ok(a.candidate.route_id.cmp(&b.candidate.route_id))
}

// --------------------------------------------------------------------------- canonical SHA-256 seal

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

fn push_json_opt_str(out: &mut String, opt: Option<&str>) {
    match opt {
        Some(s) => push_json_str(out, s),
        None => out.push_str("null"),
    }
}

fn push_json_bool(out: &mut String, v: bool) {
    out.push_str(if v { "true" } else { "false" });
}

fn push_json_u64(out: &mut String, v: u64) {
    let mut buf = [0u8; 24];
    let len = buf.len();
    let idx = write_u64_unpadded(v, &mut buf, len);
    out.push_str(std::str::from_utf8(&buf[idx..]).expect("ASCII digits"));
}

fn push_json_i128(out: &mut String, v: i128) {
    let mut buf = [0u8; 44];
    let neg = v < 0;
    let mut idx = format_u128_into(v.unsigned_abs(), &mut buf);
    if neg {
        idx -= 1;
        buf[idx] = b'-';
    }
    out.push_str(std::str::from_utf8(&buf[idx..]).expect("ASCII signed digits"));
}

fn push_json_u256(out: &mut String, v: U256) {
    let mut buf = [0u8; 80];
    let idx = format_u256_into(v, &mut buf);
    out.push_str(std::str::from_utf8(&buf[idx..]).expect("ASCII digits"));
}

fn push_json_u512(out: &mut String, v: U512) {
    let mut buf = [0u8; 160];
    let idx = format_u512_into(v, &mut buf);
    out.push_str(std::str::from_utf8(&buf[idx..]).expect("ASCII digits"));
}

fn push_json_signed_u512(out: &mut String, v: SignedU512) {
    let mut buf = [0u8; 160];
    let idx = format_signed_u512_into(v.neg, v.mag, &mut buf);
    out.push_str(std::str::from_utf8(&buf[idx..]).expect("ASCII signed digits"));
}

fn push_json_str_list(out: &mut String, items: &[String]) {
    out.push('[');
    for (idx, item) in items.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        push_json_str(out, item);
    }
    out.push(']');
}

fn push_canonical_rational(out: &mut String, r: ExactRational) {
    // Keys sorted alphabetically: denominator, numerator.
    out.push_str("{\"denominator\":");
    push_json_u64(out, r.denominator);
    out.push_str(",\"numerator\":");
    push_json_signed_u512(out, r.numerator);
    out.push('}');
}

fn push_canonical_candidate(out: &mut String, c: &RethBurnRouteCandidate) {
    // Exact alphabetical key order matching Python canonical_json(candidate.to_dict()).
    out.push_str("{\"bribe_wei\":");
    push_json_u256(out, c.bribe_wei);
    out.push_str(",\"effective_revert_gas_used\":");
    push_json_u64(out, c.effective_revert_gas_used);
    out.push_str(",\"eth_in_wei\":");
    push_json_u256(out, c.eth_in_wei);
    out.push_str(",\"extra_cost_wei\":");
    push_json_u256(out, c.extra_cost_wei);
    out.push_str(",\"gas_used\":");
    push_json_u64(out, c.gas_used);
    out.push_str(",\"opportunity_cost_wei\":");
    push_json_u256(out, c.opportunity_cost_wei);
    out.push_str(",\"path_tier\":");
    push_json_str(out, c.path_tier.as_str());
    out.push_str(",\"pool_ids\":");
    push_json_str_list(out, &c.pool_ids);
    out.push_str(",\"requires_inventory_reth_wei\":");
    push_json_u256(out, c.requires_inventory_reth_wei);
    out.push_str(",\"reth_burn_wei\":");
    push_json_u256(out, c.reth_burn_wei);
    out.push_str(",\"revert_gas_used\":");
    push_json_u64(out, c.revert_gas_used);
    out.push_str(",\"revert_prob_bps\":");
    push_json_u64(out, u64::from(c.revert_prob_bps));
    out.push_str(",\"route_family\":");
    push_json_str(out, c.route_family.as_str());
    out.push_str(",\"route_id\":");
    push_json_str(out, &c.route_id);
    out.push_str(",\"venue\":");
    push_json_str(out, &c.venue);
    out.push_str(",\"win_prob_bps\":");
    push_json_u64(out, u64::from(c.win_prob_bps));
    out.push('}');
}

fn push_canonical_evaluated(
    out: &mut String,
    ev: &EvaluatedRouteCandidate,
    canonical_cand_json: Option<&str>,
) {
    // Exact alphabetical key order matching Python canonical_json(evaluated.to_dict()).
    out.push_str("{\"bribe_within_policy_cap\":");
    push_json_bool(out, ev.bribe_within_policy_cap);
    out.push_str(",\"candidate\":");
    match canonical_cand_json {
        Some(pre) => out.push_str(pre),
        None => push_canonical_candidate(out, &ev.candidate),
    }
    out.push_str(",\"effective_revert_gas_used\":");
    push_json_u64(out, ev.effective_revert_gas_used);
    out.push_str(",\"eligible\":");
    push_json_bool(out, ev.eligible);
    out.push_str(",\"eth_redeemed_wei\":");
    push_json_u256(out, ev.eth_redeemed_wei);
    out.push_str(",\"ev_exact\":");
    push_canonical_rational(out, ev.ev_exact);
    out.push_str(",\"ev_floor_wei\":");
    push_json_signed_u512(out, ev.ev_floor_wei);
    out.push_str(",\"gas_cost_wei\":");
    push_json_u512(out, ev.gas_cost_wei);
    out.push_str(",\"gross_spread_wei\":");
    push_json_signed_u512(out, ev.gross_spread_wei);
    out.push_str(",\"inventory_ok\":");
    push_json_bool(out, ev.inventory_ok);
    out.push_str(",\"max_bid_capacity_wei\":");
    push_json_u512(out, ev.max_bid_capacity_wei);
    out.push_str(",\"net_after_bribe_wei\":");
    push_json_signed_u512(out, ev.net_after_bribe_wei);
    out.push_str(",\"net_before_bribe_wei\":");
    push_json_signed_u512(out, ev.net_before_bribe_wei);
    out.push_str(",\"path_tier\":");
    push_json_str(out, ev.path_tier.as_str());
    out.push_str(",\"policy_max_bribe_wei\":");
    push_json_u512(out, ev.policy_max_bribe_wei);
    out.push_str(",\"pool_ids\":");
    push_json_str_list(out, &ev.pool_ids);
    out.push_str(",\"raw_max_bid_capacity_wei\":");
    push_json_u512(out, ev.raw_max_bid_capacity_wei);
    out.push_str(",\"rejection_reason\":");
    push_json_opt_str(out, ev.rejection_reason);
    out.push_str(",\"revert_gas_cost_wei\":");
    push_json_u512(out, ev.revert_gas_cost_wei);
    out.push_str(",\"route_family\":");
    push_json_str(out, ev.route_family.as_str());
    out.push_str(",\"route_id\":");
    push_json_str(out, &ev.route_id);
    out.push_str(",\"venue\":");
    push_json_str(out, &ev.venue);
    out.push('}');
}

fn push_canonical_crossover(out: &mut String, x: &CrossoverResult) {
    // Exact alphabetical key order matching Python canonical_json(crossover).
    out.push_str("{\"crossover_base_fee_wei\":");
    match x.crossover_base_fee_wei {
        Some(v) => push_json_u512(out, v),
        None => out.push_str("null"),
    }
    out.push_str(",\"crossover_exact_wei\":");
    match x.crossover_exact_wei {
        Some(r) => push_canonical_rational(out, r),
        None => out.push_str("null"),
    }
    out.push_str(",\"delta_gas\":");
    push_json_i128(out, x.delta_gas);
    out.push_str(",\"delta_non_gas_cost_wei\":");
    push_json_signed_u512(out, x.delta_non_gas_cost_wei);
    out.push_str(",\"dominance\":");
    push_json_str(out, x.dominance);
    out.push_str(",\"higher_gas_route_id\":");
    push_json_str(out, &x.higher_gas_route_id);
    out.push_str(",\"lower_gas_route_id\":");
    push_json_str(out, &x.lower_gas_route_id);
    out.push('}');
}

#[allow(clippy::too_many_arguments)]
fn compute_decision_sha256_with_buf(
    out: &mut String,
    block_number: u64,
    block_hash: &str,
    collateral_epoch_id: &str,
    reth_burn_wei: U256,
    exchange_rate_wad: U256,
    base_fee_wei: U256,
    inventory_reth_wei: U256,
    min_net_profit_wei: U256,
    max_bribe_share_bps: u32,
    eth_redeemed_wei: U256,
    selected: Option<&EvaluatedRouteCandidate>,
    ranked_eligible: &[EvaluatedRouteCandidate],
    rejected: &[EvaluatedRouteCandidate],
    runner_up_crossover: Option<&CrossoverResult>,
    cand_json_by_id: Option<&HashMap<&str, String>>,
) -> String {
    out.clear();
    // Exact alphabetical key order matching Python canonical_json(unsigned_body).
    out.push_str("{\"base_fee_wei\":");
    push_json_u256(out, base_fee_wei);
    out.push_str(",\"block_hash\":");
    push_json_str(out, block_hash);
    out.push_str(",\"block_number\":");
    push_json_u64(out, block_number);
    out.push_str(",\"collateral_epoch_id\":");
    push_json_str(out, collateral_epoch_id);
    out.push_str(",\"counts_toward_direct_5bps_gate\":false,\"eth_redeemed_wei\":");
    push_json_u256(out, eth_redeemed_wei);
    out.push_str(",\"exchange_rate_wad\":");
    push_json_u256(out, exchange_rate_wad);
    out.push_str(",\"execution_eligible\":false,\"has_eligible_route\":");
    push_json_bool(out, selected.is_some());
    out.push_str(",\"inventory_reth_wei\":");
    push_json_u256(out, inventory_reth_wei);
    out.push_str(",\"max_bribe_share_bps\":");
    push_json_u64(out, u64::from(max_bribe_share_bps));
    out.push_str(",\"min_net_profit_wei\":");
    push_json_u256(out, min_net_profit_wei);
    out.push_str(",\"promotion_evaluated\":false,\"ranked_eligible\":[");
    for (idx, item) in ranked_eligible.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        let pre = cand_json_by_id
            .and_then(|m| m.get(item.route_id.as_str()))
            .map(String::as_str);
        push_canonical_evaluated(out, item, pre);
    }
    out.push_str("],\"rejected\":[");
    for (idx, item) in rejected.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        let pre = cand_json_by_id
            .and_then(|m| m.get(item.route_id.as_str()))
            .map(String::as_str);
        push_canonical_evaluated(out, item, pre);
    }
    out.push_str("],\"release_permitted\":false,\"reth_burn_wei\":");
    push_json_u256(out, reth_burn_wei);
    out.push_str(",\"runner_up_crossover\":");
    match runner_up_crossover {
        Some(x) => push_canonical_crossover(out, x),
        None => out.push_str("null"),
    }
    out.push_str(",\"schema\":");
    push_json_str(out, RETH_ARBITER_DECISION_SCHEMA);
    out.push_str(",\"selected\":");
    match selected {
        Some(sel) => {
            let pre = cand_json_by_id
                .and_then(|m| m.get(sel.route_id.as_str()))
                .map(String::as_str);
            push_canonical_evaluated(out, sel, pre);
        }
        None => out.push_str("null"),
    }
    out.push_str(",\"selected_route_family\":");
    push_json_opt_str(out, selected.map(|s| s.route_family.as_str()));
    out.push_str(",\"selected_route_id\":");
    push_json_opt_str(out, selected.map(|s| s.route_id.as_str()));
    out.push('}');

    hex::encode(Sha256::digest(out.as_bytes()))
}

#[allow(clippy::too_many_arguments)]
fn compute_decision_sha256(
    block_number: u64,
    block_hash: &str,
    collateral_epoch_id: &str,
    reth_burn_wei: U256,
    exchange_rate_wad: U256,
    base_fee_wei: U256,
    inventory_reth_wei: U256,
    min_net_profit_wei: U256,
    max_bribe_share_bps: u32,
    eth_redeemed_wei: U256,
    selected: Option<&EvaluatedRouteCandidate>,
    ranked_eligible: &[EvaluatedRouteCandidate],
    rejected: &[EvaluatedRouteCandidate],
    runner_up_crossover: Option<&CrossoverResult>,
) -> String {
    let mut buf = String::with_capacity(2048);
    compute_decision_sha256_with_buf(
        &mut buf,
        block_number,
        block_hash,
        collateral_epoch_id,
        reth_burn_wei,
        exchange_rate_wad,
        base_fee_wei,
        inventory_reth_wei,
        min_net_profit_wei,
        max_bribe_share_bps,
        eth_redeemed_wei,
        selected,
        ranked_eligible,
        rejected,
        runner_up_crossover,
        None,
    )
}

/// Deterministically rank all validated route candidates and return a sealed decision.
#[allow(clippy::too_many_arguments)]
pub fn arbitrate_reth_burn_routes(
    block_number: u64,
    block_hash: &str,
    collateral_epoch_id: &str,
    reth_burn_wei: U256,
    exchange_rate_wad: U256,
    base_fee_wei: U256,
    candidates: &[RethBurnRouteCandidate],
    inventory_reth_wei: U256,
    min_net_profit_wei: U256,
    max_bribe_share_bps: u32,
) -> Result<RethBurnArbitrationDecision, RethArbiterError> {
    let norm_hash = validate_hash32(block_hash, "block_hash")?;
    let clean_epoch = validate_nonempty_str(collateral_epoch_id, "collateral_epoch_id")?;
    if reth_burn_wei.is_zero() {
        return Err(RethArbiterError::InvalidInput(
            "reth_burn_wei must be >= 1".to_owned(),
        ));
    }
    if exchange_rate_wad.is_zero() {
        return Err(RethArbiterError::InvalidInput(
            "exchange_rate_wad must be >= 1".to_owned(),
        ));
    }
    if max_bribe_share_bps > BPS_DENOM {
        return Err(RethArbiterError::InvalidInput(format!(
            "max_bribe_share_bps must be <= {BPS_DENOM}, got {max_bribe_share_bps}"
        )));
    }

    let mut seen_route_ids = HashSet::with_capacity(candidates.len());
    let mut ranked_eligible = Vec::with_capacity(candidates.len());
    let mut rejected = Vec::new();

    for cand in candidates {
        if !seen_route_ids.insert(cand.route_id.as_str()) {
            return Err(RethArbiterError::InvalidInput(format!(
                "duplicate route_id {:?} in candidates",
                cand.route_id
            )));
        }
        let evaluated = evaluate_route_candidate(
            cand,
            reth_burn_wei,
            exchange_rate_wad,
            base_fee_wei,
            inventory_reth_wei,
            min_net_profit_wei,
            max_bribe_share_bps,
        )?;
        if evaluated.eligible {
            ranked_eligible.push(evaluated);
        } else {
            rejected.push(evaluated);
        }
    }

    // Insertion sort on eligible routes using exact fallible comparator (never panics).
    for i in 1..ranked_eligible.len() {
        let mut j = i;
        while j > 0 {
            let ord = compare_ranked_candidates(&ranked_eligible[j - 1], &ranked_eligible[j])?;
            if ord == Ordering::Greater {
                ranked_eligible.swap(j - 1, j);
                j -= 1;
            } else {
                break;
            }
        }
    }
    rejected.sort_by(|a, b| a.route_id.cmp(&b.route_id));

    let selected = ranked_eligible.first().cloned();
    let runner_up_crossover = if ranked_eligible.len() >= 2 {
        Some(compute_base_fee_crossover_wei(
            &ranked_eligible[0].candidate,
            &ranked_eligible[1].candidate,
        )?)
    } else {
        None
    };

    let eth_redeemed_wei = mul_div_down(reth_burn_wei, exchange_rate_wad, WAD_U256)
        .ok_or(RethArbiterError::Overflow("eth_redeemed_wei"))?;

    let decision_sha256 = compute_decision_sha256(
        block_number,
        &norm_hash,
        &clean_epoch,
        reth_burn_wei,
        exchange_rate_wad,
        base_fee_wei,
        inventory_reth_wei,
        min_net_profit_wei,
        max_bribe_share_bps,
        eth_redeemed_wei,
        selected.as_ref(),
        &ranked_eligible,
        &rejected,
        runner_up_crossover.as_ref(),
    );

    Ok(RethBurnArbitrationDecision {
        schema: RETH_ARBITER_DECISION_SCHEMA,
        block_number,
        block_hash: norm_hash,
        collateral_epoch_id: clean_epoch,
        reth_burn_wei,
        exchange_rate_wad,
        base_fee_wei,
        inventory_reth_wei,
        min_net_profit_wei,
        max_bribe_share_bps,
        eth_redeemed_wei,
        has_eligible_route: selected.is_some(),
        selected_route_id: selected.as_ref().map(|s| s.route_id.clone()),
        selected_route_family: selected.as_ref().map(|s| s.route_family),
        selected,
        ranked_eligible,
        rejected,
        runner_up_crossover,
        execution_eligible: false,
        release_permitted: false,
        promotion_evaluated: false,
        counts_toward_direct_5bps_gate: false,
        decision_sha256,
    })
}

// --------------------------------------------------------------------------- AntiSelfBidLedger

const SELF_BID_REJECTION_REASONS: [&str; 4] = [
    "submission_in_flight_locked",
    "duplicate_collateral_epoch",
    "lower_or_equal_ev_than_incumbent",
    "shared_pool_contention",
];

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct AntiSelfBidReservation {
    pub block_number: u64,
    pub collateral_epoch_id: String,
    pub route_id: String,
    pub route_family: RouteFamily,
    pub path_tier: PathTier,
    pub pool_ids: Vec<String>,
    pub ev_exact: ExactRational,
    pub ev_floor_wei: SignedU512,
    pub decision_sha256: String,
    pub submitted_locked: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct AntiSelfBidAdmission {
    pub admitted: bool,
    pub action: &'static str,
    pub reason: Option<&'static str>,
    pub block_number: u64,
    pub collateral_epoch_id: String,
    pub route_id: Option<String>,
    pub replaced_route_id: Option<String>,
    pub incumbent_route_id: Option<String>,
    pub conflicting_pool_ids: Vec<String>,
    pub submitted_locked: bool,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
    pub counts_toward_direct_5bps_gate: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct AntiSelfBidSummary {
    pub admitted_count: u64,
    pub replaced_count: u64,
    pub locked_count: u64,
    pub released_count: u64,
    pub active_reservations: usize,
    pub active_pool_locks: usize,
    pub rejected_counts: BTreeMap<String, u64>,
    pub self_bid_collisions_prevented: u64,
    pub self_bid_collisions_admitted: u64,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
    pub counts_toward_direct_5bps_gate: bool,
}

#[derive(Clone, Debug)]
pub struct AntiSelfBidLedger {
    min_replacement_gain_wei: U256,
    reservations: BTreeMap<(u64, String), AntiSelfBidReservation>,
    pool_locks: BTreeMap<(u64, String), String>,
    admitted_count: u64,
    replaced_count: u64,
    released_count: u64,
    locked_count: u64,
    rejected_counts: BTreeMap<String, u64>,
}

impl AntiSelfBidLedger {
    pub fn new(min_replacement_gain_wei: U256) -> Result<Self, RethArbiterError> {
        if min_replacement_gain_wei.is_zero() {
            return Err(RethArbiterError::InvalidInput(
                "min_replacement_gain_wei must be >= 1".to_owned(),
            ));
        }
        Ok(Self {
            min_replacement_gain_wei,
            reservations: BTreeMap::new(),
            pool_locks: BTreeMap::new(),
            admitted_count: 0,
            replaced_count: 0,
            released_count: 0,
            locked_count: 0,
            rejected_counts: BTreeMap::new(),
        })
    }

    fn inc_rejected(&mut self, reason: &'static str) {
        *self.rejected_counts.entry(reason.to_owned()).or_insert(0) += 1;
    }

    pub fn try_admit(
        &mut self,
        decision: &RethBurnArbitrationDecision,
        mark_submitted: bool,
        min_replacement_gain_wei: Option<U256>,
    ) -> Result<AntiSelfBidAdmission, RethArbiterError> {
        let effective_min_gain = match min_replacement_gain_wei {
            Some(g) => {
                if g.is_zero() {
                    return Err(RethArbiterError::InvalidInput(
                        "min_replacement_gain_wei must be >= 1".to_owned(),
                    ));
                }
                g
            }
            None => self.min_replacement_gain_wei,
        };

        let block_number = decision.block_number;
        let epoch_id = decision.collateral_epoch_id.clone();
        let epoch_key = (block_number, epoch_id.clone());

        let Some(selected) = decision.selected.as_ref() else {
            self.inc_rejected("no_eligible_route");
            let existing = self.reservations.get(&epoch_key);
            return Ok(AntiSelfBidAdmission {
                admitted: false,
                action: "rejected",
                reason: Some("no_eligible_route"),
                block_number,
                collateral_epoch_id: epoch_id,
                route_id: None,
                replaced_route_id: None,
                incumbent_route_id: existing.map(|e| e.route_id.clone()),
                conflicting_pool_ids: Vec::new(),
                submitted_locked: existing.is_some_and(|e| e.submitted_locked),
                execution_eligible: false,
                release_permitted: false,
                promotion_evaluated: false,
                counts_toward_direct_5bps_gate: false,
            });
        };

        if !decision.has_eligible_route {
            self.inc_rejected("no_eligible_route");
            let existing = self.reservations.get(&epoch_key);
            return Ok(AntiSelfBidAdmission {
                admitted: false,
                action: "rejected",
                reason: Some("no_eligible_route"),
                block_number,
                collateral_epoch_id: epoch_id,
                route_id: None,
                replaced_route_id: None,
                incumbent_route_id: existing.map(|e| e.route_id.clone()),
                conflicting_pool_ids: Vec::new(),
                submitted_locked: existing.is_some_and(|e| e.submitted_locked),
                execution_eligible: false,
                release_permitted: false,
                promotion_evaluated: false,
                counts_toward_direct_5bps_gate: false,
            });
        }

        let challenger_route_id = selected.route_id.clone();
        let challenger_pools = &selected.candidate.pool_ids;

        let Some(incumbent) = self.reservations.get(&epoch_key).cloned() else {
            let mut conflicts = Vec::new();
            let mut first_owner_route_id = None;
            for pool_id in challenger_pools {
                if let Some(owner_epoch) = self.pool_locks.get(&(block_number, pool_id.clone()))
                    && owner_epoch != &epoch_id
                {
                    conflicts.push(pool_id.clone());
                    if first_owner_route_id.is_none() {
                        first_owner_route_id = self
                            .reservations
                            .get(&(block_number, owner_epoch.clone()))
                            .map(|res| res.route_id.clone());
                    }
                }
            }
            if !conflicts.is_empty() {
                conflicts.sort();
                self.inc_rejected("shared_pool_contention");
                return Ok(AntiSelfBidAdmission {
                    admitted: false,
                    action: "rejected",
                    reason: Some("shared_pool_contention"),
                    block_number,
                    collateral_epoch_id: epoch_id,
                    route_id: Some(challenger_route_id),
                    replaced_route_id: None,
                    incumbent_route_id: first_owner_route_id,
                    conflicting_pool_ids: conflicts,
                    submitted_locked: false,
                    execution_eligible: false,
                    release_permitted: false,
                    promotion_evaluated: false,
                    counts_toward_direct_5bps_gate: false,
                });
            }

            let reservation = AntiSelfBidReservation {
                block_number,
                collateral_epoch_id: epoch_id.clone(),
                route_id: challenger_route_id.clone(),
                route_family: selected.route_family,
                path_tier: selected.path_tier,
                pool_ids: challenger_pools.clone(),
                ev_exact: selected.ev_exact,
                ev_floor_wei: selected.ev_floor_wei,
                decision_sha256: decision.decision_sha256.clone(),
                submitted_locked: mark_submitted,
            };
            self.reservations.insert(epoch_key, reservation);
            for pool_id in challenger_pools {
                self.pool_locks
                    .insert((block_number, pool_id.clone()), epoch_id.clone());
            }
            self.admitted_count += 1;
            if mark_submitted {
                self.locked_count += 1;
            }
            return Ok(AntiSelfBidAdmission {
                admitted: true,
                action: "admitted",
                reason: None,
                block_number,
                collateral_epoch_id: epoch_id,
                route_id: Some(challenger_route_id),
                replaced_route_id: None,
                incumbent_route_id: None,
                conflicting_pool_ids: Vec::new(),
                submitted_locked: mark_submitted,
                execution_eligible: false,
                release_permitted: false,
                promotion_evaluated: false,
                counts_toward_direct_5bps_gate: false,
            });
        };

        // Incumbent already exists for (block_number, collateral_epoch_id).
        if incumbent.submitted_locked {
            self.inc_rejected("submission_in_flight_locked");
            return Ok(AntiSelfBidAdmission {
                admitted: false,
                action: "rejected",
                reason: Some("submission_in_flight_locked"),
                block_number,
                collateral_epoch_id: epoch_id,
                route_id: Some(challenger_route_id),
                replaced_route_id: None,
                incumbent_route_id: Some(incumbent.route_id),
                conflicting_pool_ids: Vec::new(),
                submitted_locked: true,
                execution_eligible: false,
                release_permitted: false,
                promotion_evaluated: false,
                counts_toward_direct_5bps_gate: false,
            });
        }

        let gain_ok = selected
            .ev_exact
            .gain_at_least_u256(incumbent.ev_exact, effective_min_gain)
            .ok_or(RethArbiterError::Overflow("anti_self_bid_ev_gain"))?;
        if !gain_ok {
            let reason = if challenger_route_id == incumbent.route_id {
                "duplicate_collateral_epoch"
            } else {
                "lower_or_equal_ev_than_incumbent"
            };
            self.inc_rejected(reason);
            return Ok(AntiSelfBidAdmission {
                admitted: false,
                action: "rejected",
                reason: Some(reason),
                block_number,
                collateral_epoch_id: epoch_id,
                route_id: Some(challenger_route_id),
                replaced_route_id: None,
                incumbent_route_id: Some(incumbent.route_id),
                conflicting_pool_ids: Vec::new(),
                submitted_locked: false,
                execution_eligible: false,
                release_permitted: false,
                promotion_evaluated: false,
                counts_toward_direct_5bps_gate: false,
            });
        }

        // Verify foreign pool contention BEFORE mutating incumbent state (atomic replacement).
        let mut foreign_conflicts = Vec::new();
        for pool_id in challenger_pools {
            if let Some(owner_epoch) = self.pool_locks.get(&(block_number, pool_id.clone()))
                && owner_epoch != &epoch_id
            {
                foreign_conflicts.push(pool_id.clone());
            }
        }
        if !foreign_conflicts.is_empty() {
            foreign_conflicts.sort();
            self.inc_rejected("shared_pool_contention");
            return Ok(AntiSelfBidAdmission {
                admitted: false,
                action: "rejected",
                reason: Some("shared_pool_contention"),
                block_number,
                collateral_epoch_id: epoch_id,
                route_id: Some(challenger_route_id),
                replaced_route_id: None,
                incumbent_route_id: Some(incumbent.route_id),
                conflicting_pool_ids: foreign_conflicts,
                submitted_locked: false,
                execution_eligible: false,
                release_permitted: false,
                promotion_evaluated: false,
                counts_toward_direct_5bps_gate: false,
            });
        }

        // Atomically release incumbent pools and install challenger pools.
        for old_pool_id in &incumbent.pool_ids {
            self.pool_locks.remove(&(block_number, old_pool_id.clone()));
        }
        let replacement = AntiSelfBidReservation {
            block_number,
            collateral_epoch_id: epoch_id.clone(),
            route_id: challenger_route_id.clone(),
            route_family: selected.route_family,
            path_tier: selected.path_tier,
            pool_ids: challenger_pools.clone(),
            ev_exact: selected.ev_exact,
            ev_floor_wei: selected.ev_floor_wei,
            decision_sha256: decision.decision_sha256.clone(),
            submitted_locked: mark_submitted,
        };
        self.reservations.insert(epoch_key, replacement);
        for new_pool_id in challenger_pools {
            self.pool_locks
                .insert((block_number, new_pool_id.clone()), epoch_id.clone());
        }
        self.replaced_count += 1;
        if mark_submitted {
            self.locked_count += 1;
        }
        Ok(AntiSelfBidAdmission {
            admitted: true,
            action: "replaced",
            reason: None,
            block_number,
            collateral_epoch_id: epoch_id,
            route_id: Some(challenger_route_id),
            replaced_route_id: Some(incumbent.route_id.clone()),
            incumbent_route_id: Some(incumbent.route_id),
            conflicting_pool_ids: Vec::new(),
            submitted_locked: mark_submitted,
            execution_eligible: false,
            release_permitted: false,
            promotion_evaluated: false,
            counts_toward_direct_5bps_gate: false,
        })
    }

    pub fn lock_submitted(
        &mut self,
        block_number: u64,
        collateral_epoch_id: &str,
    ) -> Result<AntiSelfBidReservation, RethArbiterError> {
        let epoch = validate_nonempty_str(collateral_epoch_id, "collateral_epoch_id")?;
        let key = (block_number, epoch.clone());
        let Some(existing) = self.reservations.get_mut(&key) else {
            return Err(RethArbiterError::InvalidInput(format!(
                "unknown reservation for block={block_number}, collateral_epoch={epoch:?}"
            )));
        };
        if existing.submitted_locked {
            return Err(RethArbiterError::InvalidInput(format!(
                "reservation already submitted_locked for block={block_number}, \
                 collateral_epoch={epoch:?}"
            )));
        }
        existing.submitted_locked = true;
        self.locked_count += 1;
        Ok(existing.clone())
    }

    pub fn release(
        &mut self,
        block_number: u64,
        collateral_epoch_id: &str,
    ) -> Result<AntiSelfBidReservation, RethArbiterError> {
        let epoch = validate_nonempty_str(collateral_epoch_id, "collateral_epoch_id")?;
        let key = (block_number, epoch.clone());
        let Some(existing) = self.reservations.remove(&key) else {
            return Err(RethArbiterError::InvalidInput(format!(
                "unknown reservation for block={block_number}, collateral_epoch={epoch:?}"
            )));
        };
        for pool_id in &existing.pool_ids {
            let lock_key = (block_number, pool_id.clone());
            if self.pool_locks.get(&lock_key).map(String::as_str) == Some(epoch.as_str()) {
                self.pool_locks.remove(&lock_key);
            }
        }
        self.released_count += 1;
        Ok(existing)
    }

    #[must_use]
    pub fn active_reservations(&self) -> Vec<AntiSelfBidReservation> {
        self.reservations.values().cloned().collect()
    }

    #[must_use]
    pub fn summary(&self) -> AntiSelfBidSummary {
        let mut prevented = 0u64;
        for (reason, &count) in &self.rejected_counts {
            if SELF_BID_REJECTION_REASONS.contains(&reason.as_str()) {
                prevented += count;
            }
        }
        AntiSelfBidSummary {
            admitted_count: self.admitted_count,
            replaced_count: self.replaced_count,
            locked_count: self.locked_count,
            released_count: self.released_count,
            active_reservations: self.reservations.len(),
            active_pool_locks: self.pool_locks.len(),
            rejected_counts: self.rejected_counts.clone(),
            self_bid_collisions_prevented: prevented,
            self_bid_collisions_admitted: 0,
            execution_eligible: false,
            release_permitted: false,
            promotion_evaluated: false,
            counts_toward_direct_5bps_gate: false,
        }
    }
}

// --------------------------------------------------------------------------- batch response DTOs

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct BidirectionalScenarioResult {
    pub applicable: bool,
    pub first_admission: Option<AntiSelfBidAdmission>,
    pub challenger_admission: Option<AntiSelfBidAdmission>,
    pub summary: AntiSelfBidSummary,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct BidirectionalAuditResult {
    #[serde(serialize_with = "serialize_u256_fast")]
    pub min_replacement_gain_wei: U256,
    pub fast_route_id: Option<String>,
    pub slow_route_id: Option<String>,
    pub fast_first_unlocked: BidirectionalScenarioResult,
    pub slow_first_unlocked: BidirectionalScenarioResult,
    pub fast_first_locked: BidirectionalScenarioResult,
    pub slow_first_locked: BidirectionalScenarioResult,
    pub all_locked_self_bids_blocked: bool,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
    pub counts_toward_direct_5bps_gate: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct AntiSelfBidReplayStep {
    pub op: &'static str,
    pub admission: Option<AntiSelfBidAdmission>,
    pub reservation: Option<AntiSelfBidReservation>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct AntiSelfBidEventsReplayResult {
    pub steps: Vec<AntiSelfBidReplayStep>,
    pub active_reservations: Vec<AntiSelfBidReservation>,
    pub summary: AntiSelfBidSummary,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
    pub counts_toward_direct_5bps_gate: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct AntiSelfBidAuditResult {
    pub bidirectional: Option<BidirectionalAuditResult>,
    pub events_replay: Option<AntiSelfBidEventsReplayResult>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
    pub counts_toward_direct_5bps_gate: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct RethArbiterResponse {
    pub schema: &'static str,
    pub decision: RethBurnArbitrationDecision,
    pub stress_decisions: Vec<RethBurnArbitrationDecision>,
    pub family_crossovers: BTreeMap<String, CrossoverResult>,
    pub pair_crossovers: Vec<PairCrossoverEntry>,
    pub anti_self_bid_audit: Option<AntiSelfBidAuditResult>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
    pub counts_toward_direct_5bps_gate: bool,
}

// --------------------------------------------------------------------------- unified evaluator

fn best_candidates_by_family(
    candidates: &[RethBurnRouteCandidate],
) -> Result<BTreeMap<&'static str, &RethBurnRouteCandidate>, RethArbiterError> {
    let mut best: BTreeMap<&'static str, (&RethBurnRouteCandidate, U512)> = BTreeMap::new();
    for cand in candidates {
        let total_cost = cand
            .eth_in_wei
            .to_u512()
            .checked_add(cand.extra_cost_wei.to_u512())
            .ok_or(RethArbiterError::Overflow("family_winner_cost"))?;
        let fam_key = cand.route_family.as_str();
        let replace = match best.get(fam_key) {
            None => true,
            Some(&(existing, existing_cost)) => {
                (total_cost, cand.gas_used, cand.route_id.as_str())
                    < (existing_cost, existing.gas_used, existing.route_id.as_str())
            }
        };
        if replace {
            best.insert(fam_key, (cand, total_cost));
        }
    }
    Ok(best.into_iter().map(|(k, (c, _))| (k, c)).collect())
}

fn run_bidirectional_scenario(
    first_dec: Option<&RethBurnArbitrationDecision>,
    challenger_dec: Option<&RethBurnArbitrationDecision>,
    first_locked: bool,
    min_replacement_gain_wei: U256,
) -> Result<BidirectionalScenarioResult, RethArbiterError> {
    let mut ledger = AntiSelfBidLedger::new(min_replacement_gain_wei)?;
    let (Some(d1), Some(d2)) = (first_dec, challenger_dec) else {
        return Ok(BidirectionalScenarioResult {
            applicable: false,
            first_admission: None,
            challenger_admission: None,
            summary: ledger.summary(),
        });
    };
    let adm1 = ledger.try_admit(d1, first_locked, None)?;
    let adm2 = ledger.try_admit(d2, false, None)?;
    Ok(BidirectionalScenarioResult {
        applicable: true,
        first_admission: Some(adm1),
        challenger_admission: Some(adm2),
        summary: ledger.summary(),
    })
}

fn run_anti_self_bid_audit(
    req: &RethArbiterRequest,
    norm_hash: &str,
    clean_epoch: &str,
    validated_candidates: &[RethBurnRouteCandidate],
    primary_decision: &RethBurnArbitrationDecision,
    audit_req: &AntiSelfBidAuditRequest,
) -> Result<AntiSelfBidAuditResult, RethArbiterError> {
    if audit_req.min_replacement_gain_wei.is_zero() {
        return Err(RethArbiterError::InvalidInput(
            "anti_self_bid_audit.min_replacement_gain_wei must be >= 1".to_owned(),
        ));
    }
    if audit_req.events.len() > MAX_LEDGER_EVENTS {
        return Err(RethArbiterError::InvalidInput(format!(
            "anti_self_bid_audit.events exceeds limit ({MAX_LEDGER_EVENTS})"
        )));
    }

    let bidirectional = if audit_req.run_bidirectional_audit {
        let best_fast = primary_decision
            .ranked_eligible
            .iter()
            .find(|ev| ev.path_tier == PathTier::Fast);
        let best_slow = primary_decision
            .ranked_eligible
            .iter()
            .find(|ev| ev.path_tier == PathTier::Slow);

        let fast_dec = match best_fast {
            Some(ev) => Some(arbitrate_reth_burn_routes(
                req.block_number,
                norm_hash,
                clean_epoch,
                req.reth_burn_wei,
                req.exchange_rate_wad,
                req.base_fee_wei,
                std::slice::from_ref(&ev.candidate),
                req.inventory_reth_wei,
                req.min_net_profit_wei,
                req.max_bribe_share_bps,
            )?),
            None => None,
        };
        let slow_dec = match best_slow {
            Some(ev) => Some(arbitrate_reth_burn_routes(
                req.block_number,
                norm_hash,
                clean_epoch,
                req.reth_burn_wei,
                req.exchange_rate_wad,
                req.base_fee_wei,
                std::slice::from_ref(&ev.candidate),
                req.inventory_reth_wei,
                req.min_net_profit_wei,
                req.max_bribe_share_bps,
            )?),
            None => None,
        };

        let fast_first_unlocked = run_bidirectional_scenario(
            fast_dec.as_ref(),
            slow_dec.as_ref(),
            false,
            audit_req.min_replacement_gain_wei,
        )?;
        let slow_first_unlocked = run_bidirectional_scenario(
            slow_dec.as_ref(),
            fast_dec.as_ref(),
            false,
            audit_req.min_replacement_gain_wei,
        )?;
        let fast_first_locked = run_bidirectional_scenario(
            fast_dec.as_ref(),
            slow_dec.as_ref(),
            true,
            audit_req.min_replacement_gain_wei,
        )?;
        let slow_first_locked = run_bidirectional_scenario(
            slow_dec.as_ref(),
            fast_dec.as_ref(),
            true,
            audit_req.min_replacement_gain_wei,
        )?;

        let locked_ok = |s: &BidirectionalScenarioResult| -> bool {
            if !s.applicable {
                return true;
            }
            s.summary.self_bid_collisions_admitted == 0
                && s.challenger_admission
                    .as_ref()
                    .is_some_and(|a| !a.admitted && a.reason == Some("submission_in_flight_locked"))
        };
        let all_locked_self_bids_blocked =
            locked_ok(&fast_first_locked) && locked_ok(&slow_first_locked);

        Some(BidirectionalAuditResult {
            min_replacement_gain_wei: audit_req.min_replacement_gain_wei,
            fast_route_id: best_fast.map(|e| e.route_id.clone()),
            slow_route_id: best_slow.map(|e| e.route_id.clone()),
            fast_first_unlocked,
            slow_first_unlocked,
            fast_first_locked,
            slow_first_locked,
            all_locked_self_bids_blocked,
            execution_eligible: false,
            release_permitted: false,
            promotion_evaluated: false,
            counts_toward_direct_5bps_gate: false,
        })
    } else {
        None
    };

    let events_replay = if audit_req.events.is_empty() {
        None
    } else {
        let by_route_id: HashMap<&str, &RethBurnRouteCandidate> = validated_candidates
            .iter()
            .map(|c| (c.route_id.as_str(), c))
            .collect();
        let mut ledger = AntiSelfBidLedger::new(audit_req.min_replacement_gain_wei)?;
        let mut steps = Vec::with_capacity(audit_req.events.len());

        for (idx, ev) in audit_req.events.iter().enumerate() {
            let blk = ev.block_number.unwrap_or(req.block_number);
            let epoch = match ev.collateral_epoch_id.as_deref() {
                Some(raw) => validate_nonempty_str(
                    raw,
                    &format!("anti_self_bid_audit.events[{idx}].collateral_epoch_id"),
                )?,
                None => clean_epoch.to_owned(),
            };

            match ev.op.as_str() {
                "try_admit" => {
                    let Some(route_ids) = ev.route_ids.as_ref() else {
                        return Err(RethArbiterError::InvalidInput(format!(
                            "anti_self_bid_audit.events[{idx}] op 'try_admit' requires route_ids"
                        )));
                    };
                    let mut subset = Vec::with_capacity(route_ids.len());
                    let mut seen_sub = HashSet::with_capacity(route_ids.len());
                    for rid in route_ids {
                        if !seen_sub.insert(rid.as_str()) {
                            return Err(RethArbiterError::InvalidInput(format!(
                                "anti_self_bid_audit.events[{idx}] duplicate route_id {rid:?}"
                            )));
                        }
                        let Some(&cand) = by_route_id.get(rid.as_str()) else {
                            return Err(RethArbiterError::InvalidInput(format!(
                                "anti_self_bid_audit.events[{idx}] unknown route_id {rid:?}"
                            )));
                        };
                        subset.push(cand.clone());
                    }
                    let bf = ev.base_fee_wei.unwrap_or(req.base_fee_wei);
                    let dec = arbitrate_reth_burn_routes(
                        blk,
                        norm_hash,
                        &epoch,
                        req.reth_burn_wei,
                        req.exchange_rate_wad,
                        bf,
                        &subset,
                        req.inventory_reth_wei,
                        req.min_net_profit_wei,
                        req.max_bribe_share_bps,
                    )?;
                    let admission =
                        ledger.try_admit(&dec, ev.mark_submitted, ev.min_replacement_gain_wei)?;
                    steps.push(AntiSelfBidReplayStep {
                        op: "try_admit",
                        admission: Some(admission),
                        reservation: None,
                    });
                }
                "lock_submitted" => {
                    if ev.route_ids.is_some()
                        || ev.base_fee_wei.is_some()
                        || ev.min_replacement_gain_wei.is_some()
                        || ev.mark_submitted
                    {
                        return Err(RethArbiterError::InvalidInput(format!(
                            "anti_self_bid_audit.events[{idx}] op 'lock_submitted' \
                             does not accept try_admit fields"
                        )));
                    }
                    let reservation = ledger.lock_submitted(blk, &epoch)?;
                    steps.push(AntiSelfBidReplayStep {
                        op: "lock_submitted",
                        admission: None,
                        reservation: Some(reservation),
                    });
                }
                "release" => {
                    if ev.route_ids.is_some()
                        || ev.base_fee_wei.is_some()
                        || ev.min_replacement_gain_wei.is_some()
                        || ev.mark_submitted
                    {
                        return Err(RethArbiterError::InvalidInput(format!(
                            "anti_self_bid_audit.events[{idx}] op 'release' \
                             does not accept try_admit fields"
                        )));
                    }
                    let reservation = ledger.release(blk, &epoch)?;
                    steps.push(AntiSelfBidReplayStep {
                        op: "release",
                        admission: None,
                        reservation: Some(reservation),
                    });
                }
                other => {
                    return Err(RethArbiterError::InvalidInput(format!(
                        "anti_self_bid_audit.events[{idx}].op must be one of \
                         ('try_admit', 'lock_submitted', 'release'), got {other:?}"
                    )));
                }
            }
        }

        Some(AntiSelfBidEventsReplayResult {
            steps,
            active_reservations: ledger.active_reservations(),
            summary: ledger.summary(),
            execution_eligible: false,
            release_permitted: false,
            promotion_evaluated: false,
            counts_toward_direct_5bps_gate: false,
        })
    };

    Ok(AntiSelfBidAuditResult {
        bidirectional,
        events_replay,
        execution_eligible: false,
        release_permitted: false,
        promotion_evaluated: false,
        counts_toward_direct_5bps_gate: false,
    })
}

/// Evaluate a unified single-FFI rETH burn arbitration, stress sweep, crossovers,
/// and optional stateless bidirectional anti-self-bid audit.
pub fn evaluate_reth_arbiter(
    req: &RethArbiterRequest,
) -> Result<RethArbiterResponse, RethArbiterError> {
    let norm_hash = validate_hash32(&req.block_hash, "block_hash")?;
    let clean_epoch = validate_nonempty_str(&req.collateral_epoch_id, "collateral_epoch_id")?;

    if req.reth_burn_wei.is_zero() {
        return Err(RethArbiterError::InvalidInput(
            "reth_burn_wei must be >= 1".to_owned(),
        ));
    }
    if req.exchange_rate_wad.is_zero() {
        return Err(RethArbiterError::InvalidInput(
            "exchange_rate_wad must be >= 1".to_owned(),
        ));
    }
    if req.max_bribe_share_bps > BPS_DENOM {
        return Err(RethArbiterError::InvalidInput(format!(
            "max_bribe_share_bps must be <= {BPS_DENOM}, got {}",
            req.max_bribe_share_bps
        )));
    }
    if req.candidates.len() > MAX_CANDIDATES {
        return Err(RethArbiterError::InvalidInput(format!(
            "candidates count ({}) exceeds limit ({MAX_CANDIDATES})",
            req.candidates.len()
        )));
    }
    if req.stress_base_fees_wei.len() > MAX_STRESS_BASE_FEES {
        return Err(RethArbiterError::InvalidInput(format!(
            "stress_base_fees_wei count ({}) exceeds limit ({MAX_STRESS_BASE_FEES})",
            req.stress_base_fees_wei.len()
        )));
    }
    if req.crossover_pairs.len() > MAX_CROSSOVER_PAIRS {
        return Err(RethArbiterError::InvalidInput(format!(
            "crossover_pairs count ({}) exceeds limit ({MAX_CROSSOVER_PAIRS})",
            req.crossover_pairs.len()
        )));
    }

    let mut validated_candidates = Vec::with_capacity(req.candidates.len());
    let mut seen_ids = HashSet::with_capacity(req.candidates.len());
    for raw_cand in &req.candidates {
        let cand = RethBurnRouteCandidate::from_input(raw_cand)?;
        if !seen_ids.insert(cand.route_id.clone()) {
            return Err(RethArbiterError::InvalidInput(format!(
                "duplicate route_id {:?} in candidates",
                cand.route_id
            )));
        }
        if cand.reth_burn_wei != req.reth_burn_wei {
            return Err(RethArbiterError::InvalidInput(format!(
                "candidate {:?} reth_burn_wei ({}) does not match arbitration reth_burn_wei ({})",
                cand.route_id, cand.reth_burn_wei, req.reth_burn_wei
            )));
        }
        validated_candidates.push(cand);
    }

    let decision = arbitrate_reth_burn_routes(
        req.block_number,
        &norm_hash,
        &clean_epoch,
        req.reth_burn_wei,
        req.exchange_rate_wad,
        req.base_fee_wei,
        &validated_candidates,
        req.inventory_reth_wei,
        req.min_net_profit_wei,
        req.max_bribe_share_bps,
    )?;

    let mut stress_decisions = Vec::with_capacity(req.stress_base_fees_wei.len());
    for stress_bf in &req.stress_base_fees_wei {
        stress_decisions.push(arbitrate_reth_burn_routes(
            req.block_number,
            &norm_hash,
            &clean_epoch,
            req.reth_burn_wei,
            req.exchange_rate_wad,
            stress_bf.0,
            &validated_candidates,
            req.inventory_reth_wei,
            req.min_net_profit_wei,
            req.max_bribe_share_bps,
        )?);
    }

    // Pairwise crossovers across all route-family winners (alphabetically sorted family keys).
    let by_family = best_candidates_by_family(&validated_candidates)?;
    let families: Vec<&'static str> = by_family.keys().copied().collect();
    let mut family_crossovers = BTreeMap::new();
    for i in 0..families.len() {
        for j in (i + 1)..families.len() {
            let fam_a = families[i];
            let fam_b = families[j];
            let pair_key = format!("{fam_a}__vs__{fam_b}");
            let xover = compute_base_fee_crossover_wei(by_family[fam_a], by_family[fam_b])?;
            family_crossovers.insert(pair_key, xover);
        }
    }

    // Optional explicit pairwise crossovers by route_id.
    let mut pair_crossovers = Vec::with_capacity(req.crossover_pairs.len());
    if !req.crossover_pairs.is_empty() {
        let by_id: HashMap<&str, &RethBurnRouteCandidate> = validated_candidates
            .iter()
            .map(|c| (c.route_id.as_str(), c))
            .collect();
        for [id_a, id_b] in &req.crossover_pairs {
            let Some(&cand_a) = by_id.get(id_a.as_str()) else {
                return Err(RethArbiterError::InvalidInput(format!(
                    "crossover_pairs references unknown route_id {id_a:?}"
                )));
            };
            let Some(&cand_b) = by_id.get(id_b.as_str()) else {
                return Err(RethArbiterError::InvalidInput(format!(
                    "crossover_pairs references unknown route_id {id_b:?}"
                )));
            };
            let crossover = compute_base_fee_crossover_wei(cand_a, cand_b)?;
            pair_crossovers.push(PairCrossoverEntry {
                route_id_a: cand_a.route_id.clone(),
                route_id_b: cand_b.route_id.clone(),
                crossover,
            });
        }
    }

    let anti_self_bid_audit = match req.anti_self_bid_audit.as_ref() {
        Some(audit_req) => Some(run_anti_self_bid_audit(
            req,
            &norm_hash,
            &clean_epoch,
            &validated_candidates,
            &decision,
            audit_req,
        )?),
        None => None,
    };

    Ok(RethArbiterResponse {
        schema: RETH_ARBITER_SCHEMA,
        decision,
        stress_decisions,
        family_crossovers,
        pair_crossovers,
        anti_self_bid_audit,
        execution_eligible: false,
        release_permitted: false,
        promotion_evaluated: false,
        counts_toward_direct_5bps_gate: false,
    })
}

// --------------------------------------------------------------------------- compact wire serializer

#[derive(Clone, Copy)]
struct U64AsDecStr(u64);

impl Serialize for U64AsDecStr {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let mut buf = [0u8; 24];
        let len = buf.len();
        let idx = write_u64_unpadded(self.0, &mut buf, len);
        let s = std::str::from_utf8(&buf[idx..]).expect("ASCII digits");
        serializer.serialize_str(s)
    }
}

#[derive(Serialize)]
struct CompactCrossoverTuple<'a>(
    #[serde(serialize_with = "serialize_opt_u512_fast")] Option<U512>,
    Option<SignedU512>,
    Option<U64AsDecStr>,
    &'a str,
    &'a str,
    &'static str,
    #[serde(serialize_with = "serialize_i128_str")] i128,
    SignedU512,
);

impl<'a> CompactCrossoverTuple<'a> {
    fn from_ref(x: &'a CrossoverResult) -> Self {
        let (en, ed) = match x.crossover_exact_wei {
            Some(r) => (Some(r.numerator), Some(U64AsDecStr(r.denominator))),
            None => (None, None),
        };
        Self(
            x.crossover_base_fee_wei,
            en,
            ed,
            &x.lower_gas_route_id,
            &x.higher_gas_route_id,
            x.dominance,
            x.delta_gas,
            x.delta_non_gas_cost_wei,
        )
    }
}

#[derive(Clone, Copy)]
struct CompactEvalMetrics {
    cand_idx: usize,
    gross_spread_wei: SignedU512,
    gas_cost_wei: U512,
    net_before_bribe_wei: SignedU512,
    net_after_bribe_wei: SignedU512,
    raw_max_bid_capacity_wei: U512,
    policy_max_bribe_wei: U512,
    bribe_within_policy_cap: bool,
    revert_gas_cost_wei: U512,
    ev_exact: ExactRational,
    ev_floor_wei: SignedU512,
    inventory_ok: bool,
    eligible: bool,
    rejection_reason: Option<&'static str>,
}

#[derive(Serialize)]
struct CompactEvalTuple(
    usize,
    SignedU512,
    #[serde(serialize_with = "serialize_u512_fast")] U512,
    SignedU512,
    SignedU512,
    #[serde(serialize_with = "serialize_u512_fast")] U512,
    #[serde(serialize_with = "serialize_u512_fast")] U512,
    bool,
    #[serde(serialize_with = "serialize_u512_fast")] U512,
    SignedU512,
    U64AsDecStr,
    SignedU512,
    bool,
    bool,
    Option<&'static str>,
);

impl From<CompactEvalMetrics> for CompactEvalTuple {
    fn from(m: CompactEvalMetrics) -> Self {
        Self(
            m.cand_idx,
            m.gross_spread_wei,
            m.gas_cost_wei,
            m.net_before_bribe_wei,
            m.net_after_bribe_wei,
            m.raw_max_bid_capacity_wei,
            m.policy_max_bribe_wei,
            m.bribe_within_policy_cap,
            m.revert_gas_cost_wei,
            m.ev_exact.numerator,
            U64AsDecStr(m.ev_exact.denominator),
            m.ev_floor_wei,
            m.inventory_ok,
            m.eligible,
            m.rejection_reason,
        )
    }
}

struct CompactDecisionOwned {
    base_fee_wei: U256,
    ranked: Vec<CompactEvalMetrics>,
    rejected: Vec<CompactEvalMetrics>,
    runner_up_crossover: Option<CrossoverResult>,
    decision_sha256: String,
}

#[derive(Serialize)]
struct CompactDecisionTuple<'a>(
    #[serde(serialize_with = "serialize_u256_fast")] U256,
    Vec<CompactEvalTuple>,
    Vec<CompactEvalTuple>,
    Option<CompactCrossoverTuple<'a>>,
    &'a str,
);

impl CompactDecisionOwned {
    fn as_tuple(&self) -> CompactDecisionTuple<'_> {
        CompactDecisionTuple(
            self.base_fee_wei,
            self.ranked
                .iter()
                .copied()
                .map(CompactEvalTuple::from)
                .collect(),
            self.rejected
                .iter()
                .copied()
                .map(CompactEvalTuple::from)
                .collect(),
            self.runner_up_crossover
                .as_ref()
                .map(CompactCrossoverTuple::from_ref),
            &self.decision_sha256,
        )
    }
}

fn evaluate_metrics_fast(
    cand_idx: usize,
    candidate: &RethBurnRouteCandidate,
    eth_redeemed_wei: U256,
    base_fee_wei: U256,
    inventory_reth_wei: U256,
    min_net_profit_wei: U256,
    max_bribe_share_bps: u32,
) -> Result<CompactEvalMetrics, RethArbiterError> {
    let gross_spread_wei = SignedU512::from_u256_diff(eth_redeemed_wei, candidate.eth_in_wei);
    let gas_cost_wei = mul_u256_to_u512(U256::from_u64(candidate.gas_used), base_fee_wei);

    let net_before_bribe_wei = gross_spread_wei
        .checked_sub_u512(gas_cost_wei)
        .and_then(|v| v.checked_sub_u512(candidate.extra_cost_wei.to_u512()))
        .ok_or(RethArbiterError::Overflow("net_before_bribe_wei"))?;
    let net_after_bribe_wei = net_before_bribe_wei
        .checked_sub_u512(candidate.bribe_wei.to_u512())
        .ok_or(RethArbiterError::Overflow("net_after_bribe_wei"))?;

    let min_profit_u512 = min_net_profit_wei.to_u512();
    let raw_max_bid_capacity_wei =
        if !net_before_bribe_wei.is_negative() && net_before_bribe_wei.mag >= min_profit_u512 {
            net_before_bribe_wei
                .mag
                .checked_sub(min_profit_u512)
                .ok_or(RethArbiterError::Overflow("raw_max_bid_capacity_wei"))?
        } else {
            U512::ZERO
        };

    let share_capped_bribe_wei = if !net_before_bribe_wei.is_negative() {
        let scaled = checked_mul_u512_u64(net_before_bribe_wei.mag, u64::from(max_bribe_share_bps))
            .ok_or(RethArbiterError::Overflow("share_capped_bribe_wei"))?;
        let (q, _) = div_rem_u512_by_u64(scaled, BPS_DENOM_U64)
            .ok_or(RethArbiterError::DivisionByZero("BPS_DENOM"))?;
        q
    } else {
        U512::ZERO
    };

    let policy_max_bribe_wei = raw_max_bid_capacity_wei.min(share_capped_bribe_wei);
    let bribe_within_policy_cap = candidate.bribe_wei.to_u512() <= policy_max_bribe_wei;

    let revert_gas_cost_wei = mul_u256_to_u512(
        U256::from_u64(candidate.effective_revert_gas_used),
        base_fee_wei,
    );

    let win_term = net_after_bribe_wei
        .checked_mul_u64(u64::from(candidate.win_prob_bps))
        .ok_or(RethArbiterError::Overflow("ev_win_term"))?;
    let revert_term =
        checked_mul_u512_u64(revert_gas_cost_wei, u64::from(candidate.revert_prob_bps))
            .ok_or(RethArbiterError::Overflow("ev_revert_term"))?;
    let opp_term = checked_mul_u512_u64(candidate.opportunity_cost_wei.to_u512(), BPS_DENOM_U64)
        .ok_or(RethArbiterError::Overflow("ev_opportunity_term"))?;
    let ev_raw_num = win_term
        .checked_sub_u512(revert_term)
        .and_then(|v| v.checked_sub_u512(opp_term))
        .ok_or(RethArbiterError::Overflow("ev_exact_numerator"))?;

    let ev_exact = ExactRational::from_signed_u512_over_u64(ev_raw_num, BPS_DENOM_U64)
        .ok_or(RethArbiterError::DivisionByZero("BPS_DENOM"))?;
    let ev_floor_wei = ev_exact
        .floor_signed_u512()
        .ok_or(RethArbiterError::Overflow("ev_floor_wei"))?;

    let inventory_ok = candidate.requires_inventory_reth_wei <= inventory_reth_wei;
    let min_profit_signed = SignedU512::from_u256(min_net_profit_wei);
    let net_before_ok = net_before_bribe_wei >= min_profit_signed;
    let net_after_ok = net_after_bribe_wei >= min_profit_signed;
    let ev_pos_ok = ev_floor_wei.is_positive();

    let rejection_reason = if !inventory_ok {
        Some("insufficient_reth_inventory")
    } else if !net_before_ok {
        Some("net_before_bribe_below_minimum")
    } else if !net_after_ok {
        Some("net_after_bribe_below_minimum")
    } else if !ev_pos_ok {
        Some("non_positive_ev")
    } else {
        None
    };

    Ok(CompactEvalMetrics {
        cand_idx,
        gross_spread_wei,
        gas_cost_wei,
        net_before_bribe_wei,
        net_after_bribe_wei,
        raw_max_bid_capacity_wei,
        policy_max_bribe_wei,
        bribe_within_policy_cap,
        revert_gas_cost_wei,
        ev_exact,
        ev_floor_wei,
        inventory_ok,
        eligible: inventory_ok && net_before_ok && net_after_ok && ev_pos_ok,
        rejection_reason,
    })
}

fn compare_compact_metrics(
    a: &CompactEvalMetrics,
    b: &CompactEvalMetrics,
    candidates: &[RethBurnRouteCandidate],
) -> Result<Ordering, RethArbiterError> {
    match b.ev_floor_wei.cmp(&a.ev_floor_wei) {
        Ordering::Equal => {}
        ord => return Ok(ord),
    }
    let ev_ord = b
        .ev_exact
        .checked_cmp(a.ev_exact)
        .ok_or(RethArbiterError::Overflow("ev_exact_cmp"))?;
    match ev_ord {
        Ordering::Equal => {}
        ord => return Ok(ord),
    }
    match b.raw_max_bid_capacity_wei.cmp(&a.raw_max_bid_capacity_wei) {
        Ordering::Equal => {}
        ord => return Ok(ord),
    }
    match b.policy_max_bribe_wei.cmp(&a.policy_max_bribe_wei) {
        Ordering::Equal => {}
        ord => return Ok(ord),
    }
    let ca = &candidates[a.cand_idx];
    let cb = &candidates[b.cand_idx];
    match ca.gas_used.cmp(&cb.gas_used) {
        Ordering::Equal => {}
        ord => return Ok(ord),
    }
    match ca.path_tier.rank().cmp(&cb.path_tier.rank()) {
        Ordering::Equal => {}
        ord => return Ok(ord),
    }
    Ok(ca.route_id.cmp(&cb.route_id))
}

fn push_canonical_metrics(
    out: &mut String,
    m: &CompactEvalMetrics,
    c: &RethBurnRouteCandidate,
    cand_json: &str,
    eth_redeemed_wei: U256,
) {
    out.push_str("{\"bribe_within_policy_cap\":");
    push_json_bool(out, m.bribe_within_policy_cap);
    out.push_str(",\"candidate\":");
    out.push_str(cand_json);
    out.push_str(",\"effective_revert_gas_used\":");
    push_json_u64(out, c.effective_revert_gas_used);
    out.push_str(",\"eligible\":");
    push_json_bool(out, m.eligible);
    out.push_str(",\"eth_redeemed_wei\":");
    push_json_u256(out, eth_redeemed_wei);
    out.push_str(",\"ev_exact\":");
    push_canonical_rational(out, m.ev_exact);
    out.push_str(",\"ev_floor_wei\":");
    push_json_signed_u512(out, m.ev_floor_wei);
    out.push_str(",\"gas_cost_wei\":");
    push_json_u512(out, m.gas_cost_wei);
    out.push_str(",\"gross_spread_wei\":");
    push_json_signed_u512(out, m.gross_spread_wei);
    out.push_str(",\"inventory_ok\":");
    push_json_bool(out, m.inventory_ok);
    out.push_str(",\"max_bid_capacity_wei\":");
    push_json_u512(out, m.raw_max_bid_capacity_wei);
    out.push_str(",\"net_after_bribe_wei\":");
    push_json_signed_u512(out, m.net_after_bribe_wei);
    out.push_str(",\"net_before_bribe_wei\":");
    push_json_signed_u512(out, m.net_before_bribe_wei);
    out.push_str(",\"path_tier\":");
    push_json_str(out, c.path_tier.as_str());
    out.push_str(",\"policy_max_bribe_wei\":");
    push_json_u512(out, m.policy_max_bribe_wei);
    out.push_str(",\"pool_ids\":");
    push_json_str_list(out, &c.pool_ids);
    out.push_str(",\"raw_max_bid_capacity_wei\":");
    push_json_u512(out, m.raw_max_bid_capacity_wei);
    out.push_str(",\"rejection_reason\":");
    push_json_opt_str(out, m.rejection_reason);
    out.push_str(",\"revert_gas_cost_wei\":");
    push_json_u512(out, m.revert_gas_cost_wei);
    out.push_str(",\"route_family\":");
    push_json_str(out, c.route_family.as_str());
    out.push_str(",\"route_id\":");
    push_json_str(out, &c.route_id);
    out.push_str(",\"venue\":");
    push_json_str(out, &c.venue);
    out.push('}');
}

#[allow(clippy::too_many_arguments)]
fn arbitrate_compact_fast(
    block_number: u64,
    norm_hash: &str,
    clean_epoch: &str,
    reth_burn_wei: U256,
    exchange_rate_wad: U256,
    eth_redeemed_wei: U256,
    base_fee_wei: U256,
    candidates: &[RethBurnRouteCandidate],
    cand_jsons: &[String],
    inventory_reth_wei: U256,
    min_net_profit_wei: U256,
    max_bribe_share_bps: u32,
    sha_buf: &mut String,
) -> Result<CompactDecisionOwned, RethArbiterError> {
    let mut ranked = Vec::with_capacity(candidates.len());
    let mut rejected = Vec::new();

    for (idx, cand) in candidates.iter().enumerate() {
        let m = evaluate_metrics_fast(
            idx,
            cand,
            eth_redeemed_wei,
            base_fee_wei,
            inventory_reth_wei,
            min_net_profit_wei,
            max_bribe_share_bps,
        )?;
        if m.eligible {
            ranked.push(m);
        } else {
            rejected.push(m);
        }
    }

    for i in 1..ranked.len() {
        let mut j = i;
        while j > 0 {
            let ord = compare_compact_metrics(&ranked[j - 1], &ranked[j], candidates)?;
            if ord == Ordering::Greater {
                ranked.swap(j - 1, j);
                j -= 1;
            } else {
                break;
            }
        }
    }
    rejected.sort_by(|a, b| {
        candidates[a.cand_idx]
            .route_id
            .cmp(&candidates[b.cand_idx].route_id)
    });

    let runner_up_crossover = if ranked.len() >= 2 {
        Some(compute_base_fee_crossover_wei(
            &candidates[ranked[0].cand_idx],
            &candidates[ranked[1].cand_idx],
        )?)
    } else {
        None
    };

    sha_buf.clear();
    let sel = ranked.first();
    sha_buf.push_str("{\"base_fee_wei\":");
    push_json_u256(sha_buf, base_fee_wei);
    sha_buf.push_str(",\"block_hash\":");
    push_json_str(sha_buf, norm_hash);
    sha_buf.push_str(",\"block_number\":");
    push_json_u64(sha_buf, block_number);
    sha_buf.push_str(",\"collateral_epoch_id\":");
    push_json_str(sha_buf, clean_epoch);
    sha_buf.push_str(",\"counts_toward_direct_5bps_gate\":false,\"eth_redeemed_wei\":");
    push_json_u256(sha_buf, eth_redeemed_wei);
    sha_buf.push_str(",\"exchange_rate_wad\":");
    push_json_u256(sha_buf, exchange_rate_wad);
    sha_buf.push_str(",\"execution_eligible\":false,\"has_eligible_route\":");
    push_json_bool(sha_buf, sel.is_some());
    sha_buf.push_str(",\"inventory_reth_wei\":");
    push_json_u256(sha_buf, inventory_reth_wei);
    sha_buf.push_str(",\"max_bribe_share_bps\":");
    push_json_u64(sha_buf, u64::from(max_bribe_share_bps));
    sha_buf.push_str(",\"min_net_profit_wei\":");
    push_json_u256(sha_buf, min_net_profit_wei);
    sha_buf.push_str(",\"promotion_evaluated\":false,\"ranked_eligible\":[");
    for (idx, m) in ranked.iter().enumerate() {
        if idx > 0 {
            sha_buf.push(',');
        }
        push_canonical_metrics(
            sha_buf,
            m,
            &candidates[m.cand_idx],
            &cand_jsons[m.cand_idx],
            eth_redeemed_wei,
        );
    }
    sha_buf.push_str("],\"rejected\":[");
    for (idx, m) in rejected.iter().enumerate() {
        if idx > 0 {
            sha_buf.push(',');
        }
        push_canonical_metrics(
            sha_buf,
            m,
            &candidates[m.cand_idx],
            &cand_jsons[m.cand_idx],
            eth_redeemed_wei,
        );
    }
    sha_buf.push_str("],\"release_permitted\":false,\"reth_burn_wei\":");
    push_json_u256(sha_buf, reth_burn_wei);
    sha_buf.push_str(",\"runner_up_crossover\":");
    match runner_up_crossover.as_ref() {
        Some(x) => push_canonical_crossover(sha_buf, x),
        None => sha_buf.push_str("null"),
    }
    sha_buf.push_str(",\"schema\":");
    push_json_str(sha_buf, RETH_ARBITER_DECISION_SCHEMA);
    sha_buf.push_str(",\"selected\":");
    match sel {
        Some(m) => push_canonical_metrics(
            sha_buf,
            m,
            &candidates[m.cand_idx],
            &cand_jsons[m.cand_idx],
            eth_redeemed_wei,
        ),
        None => sha_buf.push_str("null"),
    }
    sha_buf.push_str(",\"selected_route_family\":");
    push_json_opt_str(
        sha_buf,
        sel.map(|m| candidates[m.cand_idx].route_family.as_str()),
    );
    sha_buf.push_str(",\"selected_route_id\":");
    push_json_opt_str(
        sha_buf,
        sel.map(|m| candidates[m.cand_idx].route_id.as_str()),
    );
    sha_buf.push('}');

    let decision_sha256 = hex::encode(Sha256::digest(sha_buf.as_bytes()));
    Ok(CompactDecisionOwned {
        base_fee_wei,
        ranked,
        rejected,
        runner_up_crossover,
        decision_sha256,
    })
}

#[derive(Serialize)]
struct CompactMetaTuple<'a>(
    u64,
    &'a str,
    &'a str,
    #[serde(serialize_with = "serialize_u256_fast")] U256,
    #[serde(serialize_with = "serialize_u256_fast")] U256,
    #[serde(serialize_with = "serialize_u256_fast")] U256,
    #[serde(serialize_with = "serialize_u256_fast")] U256,
    u32,
    #[serde(serialize_with = "serialize_u256_fast")] U256,
);

#[derive(Serialize)]
struct CompactPairCrossoverTuple<'a>(&'a str, &'a str, CompactCrossoverTuple<'a>);

#[derive(Serialize)]
struct CompactRethArbiterResponse<'a> {
    schema: &'static str,
    meta: CompactMetaTuple<'a>,
    candidates: &'a [RethBurnRouteCandidate],
    decision: CompactDecisionTuple<'a>,
    stress_decisions: Vec<CompactDecisionTuple<'a>>,
    family_crossovers: BTreeMap<&'a str, CompactCrossoverTuple<'a>>,
    pair_crossovers: Vec<CompactPairCrossoverTuple<'a>>,
    anti_self_bid_audit: Option<&'a AntiSelfBidAuditResult>,
    execution_eligible: bool,
    release_permitted: bool,
    promotion_evaluated: bool,
    counts_toward_direct_5bps_gate: bool,
}

/// Evaluate request and serialize directly into `{"ok":true,"result":...}` JSON,
/// emitting the compact positional wire format when `req.compact_wire == true`.
pub fn evaluate_reth_arbiter_wire_json(
    req: &RethArbiterRequest,
) -> Result<String, RethArbiterError> {
    if !req.compact_wire {
        let resp = evaluate_reth_arbiter(req)?;
        #[derive(Serialize)]
        struct OkWrap<T: Serialize> {
            ok: bool,
            result: T,
        }
        return serde_json::to_string(&OkWrap {
            ok: true,
            result: resp,
        })
        .map_err(|_| RethArbiterError::InvalidInput("response serialization failed".to_owned()));
    }

    let norm_hash = validate_hash32(&req.block_hash, "block_hash")?;
    let clean_epoch = validate_nonempty_str(&req.collateral_epoch_id, "collateral_epoch_id")?;
    if req.reth_burn_wei.is_zero() {
        return Err(RethArbiterError::InvalidInput(
            "reth_burn_wei must be >= 1".to_owned(),
        ));
    }
    if req.exchange_rate_wad.is_zero() {
        return Err(RethArbiterError::InvalidInput(
            "exchange_rate_wad must be >= 1".to_owned(),
        ));
    }
    if req.max_bribe_share_bps > BPS_DENOM {
        return Err(RethArbiterError::InvalidInput(format!(
            "max_bribe_share_bps must be <= {BPS_DENOM}, got {}",
            req.max_bribe_share_bps
        )));
    }
    if req.candidates.len() > MAX_CANDIDATES {
        return Err(RethArbiterError::InvalidInput(format!(
            "candidates count ({}) exceeds limit ({MAX_CANDIDATES})",
            req.candidates.len()
        )));
    }
    if req.stress_base_fees_wei.len() > MAX_STRESS_BASE_FEES {
        return Err(RethArbiterError::InvalidInput(format!(
            "stress_base_fees_wei count ({}) exceeds limit ({MAX_STRESS_BASE_FEES})",
            req.stress_base_fees_wei.len()
        )));
    }
    if req.crossover_pairs.len() > MAX_CROSSOVER_PAIRS {
        return Err(RethArbiterError::InvalidInput(format!(
            "crossover_pairs count ({}) exceeds limit ({MAX_CROSSOVER_PAIRS})",
            req.crossover_pairs.len()
        )));
    }

    let mut validated_candidates = Vec::with_capacity(req.candidates.len());
    let mut seen_ids = HashSet::with_capacity(req.candidates.len());
    for raw_cand in &req.candidates {
        let cand = RethBurnRouteCandidate::from_input(raw_cand)?;
        if !seen_ids.insert(cand.route_id.clone()) {
            return Err(RethArbiterError::InvalidInput(format!(
                "duplicate route_id {:?} in candidates",
                cand.route_id
            )));
        }
        if cand.reth_burn_wei != req.reth_burn_wei {
            return Err(RethArbiterError::InvalidInput(format!(
                "candidate {:?} reth_burn_wei ({}) does not match arbitration reth_burn_wei ({})",
                cand.route_id, cand.reth_burn_wei, req.reth_burn_wei
            )));
        }
        validated_candidates.push(cand);
    }

    let eth_redeemed_wei = mul_div_down(req.reth_burn_wei, req.exchange_rate_wad, WAD_U256)
        .ok_or(RethArbiterError::Overflow("eth_redeemed_wei"))?;

    let mut cand_jsons: Vec<String> = Vec::with_capacity(validated_candidates.len());
    let mut idx_by_id: HashMap<&str, usize> = HashMap::with_capacity(validated_candidates.len());
    for (idx, c) in validated_candidates.iter().enumerate() {
        let mut cbuf = String::with_capacity(320);
        push_canonical_candidate(&mut cbuf, c);
        cand_jsons.push(cbuf);
        idx_by_id.insert(c.route_id.as_str(), idx);
    }

    let mut sha_buf = String::with_capacity(4096);
    let decision = arbitrate_compact_fast(
        req.block_number,
        &norm_hash,
        &clean_epoch,
        req.reth_burn_wei,
        req.exchange_rate_wad,
        eth_redeemed_wei,
        req.base_fee_wei,
        &validated_candidates,
        &cand_jsons,
        req.inventory_reth_wei,
        req.min_net_profit_wei,
        req.max_bribe_share_bps,
        &mut sha_buf,
    )?;

    let mut stress_decisions = Vec::with_capacity(req.stress_base_fees_wei.len());
    for stress_bf in &req.stress_base_fees_wei {
        stress_decisions.push(arbitrate_compact_fast(
            req.block_number,
            &norm_hash,
            &clean_epoch,
            req.reth_burn_wei,
            req.exchange_rate_wad,
            eth_redeemed_wei,
            stress_bf.0,
            &validated_candidates,
            &cand_jsons,
            req.inventory_reth_wei,
            req.min_net_profit_wei,
            req.max_bribe_share_bps,
            &mut sha_buf,
        )?);
    }

    let by_family = best_candidates_by_family(&validated_candidates)?;
    let families: Vec<&'static str> = by_family.keys().copied().collect();
    let mut family_crossovers = BTreeMap::new();
    for i in 0..families.len() {
        for j in (i + 1)..families.len() {
            let fam_a = families[i];
            let fam_b = families[j];
            let pair_key = format!("{fam_a}__vs__{fam_b}");
            let xover = compute_base_fee_crossover_wei(by_family[fam_a], by_family[fam_b])?;
            family_crossovers.insert(pair_key, xover);
        }
    }

    let mut pair_crossovers = Vec::with_capacity(req.crossover_pairs.len());
    if !req.crossover_pairs.is_empty() {
        for [id_a, id_b] in &req.crossover_pairs {
            let Some(&idx_a) = idx_by_id.get(id_a.as_str()) else {
                return Err(RethArbiterError::InvalidInput(format!(
                    "crossover_pairs references unknown route_id {id_a:?}"
                )));
            };
            let Some(&idx_b) = idx_by_id.get(id_b.as_str()) else {
                return Err(RethArbiterError::InvalidInput(format!(
                    "crossover_pairs references unknown route_id {id_b:?}"
                )));
            };
            let cand_a = &validated_candidates[idx_a];
            let cand_b = &validated_candidates[idx_b];
            let crossover = compute_base_fee_crossover_wei(cand_a, cand_b)?;
            pair_crossovers.push(PairCrossoverEntry {
                route_id_a: cand_a.route_id.clone(),
                route_id_b: cand_b.route_id.clone(),
                crossover,
            });
        }
    }

    let anti_self_bid_audit = match req.anti_self_bid_audit.as_ref() {
        Some(audit_req) => {
            let primary_full = arbitrate_reth_burn_routes(
                req.block_number,
                &norm_hash,
                &clean_epoch,
                req.reth_burn_wei,
                req.exchange_rate_wad,
                req.base_fee_wei,
                &validated_candidates,
                req.inventory_reth_wei,
                req.min_net_profit_wei,
                req.max_bribe_share_bps,
            )?;
            Some(run_anti_self_bid_audit(
                req,
                &norm_hash,
                &clean_epoch,
                &validated_candidates,
                &primary_full,
                audit_req,
            )?)
        }
        None => None,
    };

    let compact = CompactRethArbiterResponse {
        schema: RETH_ARBITER_COMPACT_SCHEMA,
        meta: CompactMetaTuple(
            req.block_number,
            &norm_hash,
            &clean_epoch,
            req.reth_burn_wei,
            req.exchange_rate_wad,
            req.inventory_reth_wei,
            req.min_net_profit_wei,
            req.max_bribe_share_bps,
            eth_redeemed_wei,
        ),
        candidates: &validated_candidates,
        decision: decision.as_tuple(),
        stress_decisions: stress_decisions
            .iter()
            .map(CompactDecisionOwned::as_tuple)
            .collect(),
        family_crossovers: family_crossovers
            .iter()
            .map(|(k, v)| (k.as_str(), CompactCrossoverTuple::from_ref(v)))
            .collect(),
        pair_crossovers: pair_crossovers
            .iter()
            .map(|p| {
                CompactPairCrossoverTuple(
                    &p.route_id_a,
                    &p.route_id_b,
                    CompactCrossoverTuple::from_ref(&p.crossover),
                )
            })
            .collect(),
        anti_self_bid_audit: anti_self_bid_audit.as_ref(),
        execution_eligible: false,
        release_permitted: false,
        promotion_evaluated: false,
        counts_toward_direct_5bps_gate: false,
    };

    #[derive(Serialize)]
    struct OkWrap<T: Serialize> {
        ok: bool,
        result: T,
    }
    serde_json::to_string(&OkWrap {
        ok: true,
        result: compact,
    })
    .map_err(|_| RethArbiterError::InvalidInput("compact serialization failed".to_owned()))
}

// --------------------------------------------------------------------------- unit tests

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const PROBE_RETH_WEI: u64 = 100_000_000_000_000_000;
    const EXCHANGE_RATE_WAD: u64 = 1_158_000_000_000_000_000;
    const ETH_REDEEMED_WEI: u64 = 115_800_000_000_000_000;
    const EKUBO_POOL: &str = "0x964a18288a782464b13c6e3b3f0e067008c3267f2e7f6556f36f7e0f693e696d";
    const WSTETH_LEG1: &str = "0xb89fdd4fd0d3c76a4fd33d668df345c590e66a33a38d33d1a5fce19b441f31a1";
    const WSTETH_LEG2: &str = "0xf24af07c4397096fc200645ae2f8b2676428fdea5e52bdef7772827b095b4f4d";
    const BLOCK_HASH: &str = "0x0000000000000000000000000000000000000000000000000000000001980b1d";

    #[test]
    fn binary_gcd_and_exact_negative_floor_rounding() {
        assert_eq!(binary_gcd_u64(0, 10_000), 10_000);
        assert_eq!(binary_gcd_u64(10_000, 0), 10_000);
        assert_eq!(binary_gcd_u64(5_000, 10_000), 5_000);
        assert_eq!(binary_gcd_u64(30_000_000_000_000 % 89_655, 89_655), 15);
        assert_eq!(binary_gcd_u64(17, 19), 1);

        // +1/2 -> floor 0
        let pos_half = ExactRational::from_signed_u512_over_u64(
            SignedU512::from_u512(U512::from_u64(5_000)),
            10_000,
        )
        .unwrap();
        assert_eq!(pos_half.numerator.to_dec_string(), "1");
        assert_eq!(pos_half.denominator, 2);
        assert_eq!(pos_half.floor_signed_u512().unwrap().to_dec_string(), "0");

        // -1/2 -> floor -1 (NOT truncated to 0)
        let neg_half = ExactRational::from_signed_u512_over_u64(
            SignedU512::new(true, U512::from_u64(5_000)),
            10_000,
        )
        .unwrap();
        assert_eq!(neg_half.numerator.to_dec_string(), "-1");
        assert_eq!(neg_half.denominator, 2);
        assert_eq!(neg_half.floor_signed_u512().unwrap().to_dec_string(), "-1");

        // -101/2 -> floor -51
        let neg_101_half = ExactRational::from_signed_u512_over_u64(
            SignedU512::new(true, U512::from_u64(505_000)),
            10_000,
        )
        .unwrap();
        assert_eq!(neg_101_half.numerator.to_dec_string(), "-101");
        assert_eq!(neg_101_half.denominator, 2);
        assert_eq!(
            neg_101_half.floor_signed_u512().unwrap().to_dec_string(),
            "-51"
        );

        // -100/2 = -50/1 -> floor -50
        let neg_exact_int = ExactRational::from_signed_u512_over_u64(
            SignedU512::new(true, U512::from_u64(500_000)),
            10_000,
        )
        .unwrap();
        assert_eq!(neg_exact_int.numerator.to_dec_string(), "-50");
        assert_eq!(neg_exact_int.denominator, 1);
        assert_eq!(
            neg_exact_int.floor_signed_u512().unwrap().to_dec_string(),
            "-50"
        );
    }

    #[test]
    fn exact_crossover_and_regime_switching() {
        let req: RethArbiterRequest = serde_json::from_value(json!({
            "block_number": 26_750_000,
            "block_hash": BLOCK_HASH,
            "collateral_epoch_id": "epoch:xover",
            "reth_burn_wei": PROBE_RETH_WEI.to_string(),
            "exchange_rate_wad": EXCHANGE_RATE_WAD.to_string(),
            "base_fee_wei": "50000000",
            "inventory_reth_wei": PROBE_RETH_WEI.to_string(),
            "candidates": [
                {
                    "route_id": "direct_single:ekubo",
                    "route_family": "direct_single",
                    "path_tier": "fast",
                    "venue": "ekubo_eth_reth_964a1828",
                    "pool_ids": [EKUBO_POOL],
                    "reth_burn_wei": PROBE_RETH_WEI.to_string(),
                    "eth_in_wei": (ETH_REDEEMED_WEI - 200_000_000_000_000).to_string(),
                    "gas_used": DEFAULT_DIRECT_EKUBO_GAS
                },
                {
                    "route_id": "wsteth_two_hop:0xf24af07c",
                    "route_family": "wsteth_two_hop",
                    "path_tier": "slow",
                    "venue": "wsteth_two_hop:0xf24af07c",
                    "pool_ids": [WSTETH_LEG1, WSTETH_LEG2],
                    "reth_burn_wei": PROBE_RETH_WEI.to_string(),
                    "eth_in_wei": (ETH_REDEEMED_WEI - 230_000_000_000_000).to_string(),
                    "gas_used": DEFAULT_WSTETH_TWO_HOP_GAS
                }
            ],
            "stress_base_fees_wei": ["50000000", "334616028", "334616029", "600000000"],
            "anti_self_bid_audit": {
                "min_replacement_gain_wei": "1",
                "run_bidirectional_audit": true
            }
        }))
        .unwrap();

        let resp = evaluate_reth_arbiter(&req).unwrap();
        assert_eq!(resp.schema, RETH_ARBITER_SCHEMA);
        assert!(!resp.execution_eligible);
        assert!(!resp.release_permitted);
        assert!(!resp.promotion_evaluated);
        assert!(!resp.counts_toward_direct_5bps_gate);

        // At 0.05 Gwei, wsteth_two_hop wins.
        assert_eq!(
            resp.decision.selected_route_id.as_deref(),
            Some("wsteth_two_hop:0xf24af07c")
        );
        // Crossover = ceil(30e12 / 89655) = 334,616,029 wei (reduced: 2000000000000 / 5977).
        let xover = resp
            .family_crossovers
            .get("direct_single__vs__wsteth_two_hop")
            .unwrap();
        assert_eq!(xover.dominance, "crossover");
        assert_eq!(
            xover.crossover_base_fee_wei,
            Some(U512::from_u64(334_616_029))
        );
        let exact = xover.crossover_exact_wei.unwrap();
        assert_eq!(exact.numerator.to_dec_string(), "2000000000000");
        assert_eq!(exact.denominator, 5_977);
        assert_eq!(xover.lower_gas_route_id, "direct_single:ekubo");
        assert_eq!(xover.higher_gas_route_id, "wsteth_two_hop:0xf24af07c");

        // Stress regime sweep flips at EXACT crossover boundary!
        assert_eq!(
            resp.stress_decisions[0].selected_route_id.as_deref(),
            Some("wsteth_two_hop:0xf24af07c")
        );
        assert_eq!(
            resp.stress_decisions[1].selected_route_id.as_deref(),
            Some("wsteth_two_hop:0xf24af07c")
        );
        assert_eq!(
            resp.stress_decisions[2].selected_route_id.as_deref(),
            Some("direct_single:ekubo")
        );
        assert_eq!(
            resp.stress_decisions[3].selected_route_id.as_deref(),
            Some("direct_single:ekubo")
        );

        // Bidirectional anti-self-bid audit verified:
        let bidir = resp
            .anti_self_bid_audit
            .as_ref()
            .unwrap()
            .bidirectional
            .as_ref()
            .unwrap();
        assert!(bidir.all_locked_self_bids_blocked);
        // Fast arrived first (unlocked) -> superior slow replaces fast!
        assert_eq!(
            bidir
                .fast_first_unlocked
                .challenger_admission
                .as_ref()
                .unwrap()
                .action,
            "replaced"
        );
        // Slow arrived first (unlocked) -> inferior fast rejected!
        assert_eq!(
            bidir
                .slow_first_unlocked
                .challenger_admission
                .as_ref()
                .unwrap()
                .reason,
            Some("lower_or_equal_ev_than_incumbent")
        );
        // Locked fast blocks superior slow, and locked slow blocks fast!
        assert_eq!(
            bidir
                .fast_first_locked
                .challenger_admission
                .as_ref()
                .unwrap()
                .reason,
            Some("submission_in_flight_locked")
        );
        assert_eq!(
            bidir
                .slow_first_locked
                .challenger_admission
                .as_ref()
                .unwrap()
                .reason,
            Some("submission_in_flight_locked")
        );
    }

    #[test]
    fn exact_tiebreak_ordering_and_fail_closed_validation() {
        let req: RethArbiterRequest = serde_json::from_value(json!({
            "block_number": 26_750_000,
            "block_hash": BLOCK_HASH,
            "collateral_epoch_id": "epoch:tie",
            "reth_burn_wei": PROBE_RETH_WEI.to_string(),
            "exchange_rate_wad": EXCHANGE_RATE_WAD.to_string(),
            "base_fee_wei": "0",
            "candidates": [
                {
                    "route_id": "a_slow",
                    "route_family": "direct_single",
                    "path_tier": "slow",
                    "venue": "v",
                    "pool_ids": [EKUBO_POOL],
                    "reth_burn_wei": PROBE_RETH_WEI.to_string(),
                    "eth_in_wei": (ETH_REDEEMED_WEI - 1_000).to_string(),
                    "gas_used": DEFAULT_DIRECT_EKUBO_GAS
                },
                {
                    "route_id": "b_fast",
                    "route_family": "direct_single",
                    "path_tier": "fast",
                    "venue": "v",
                    "pool_ids": [EKUBO_POOL],
                    "reth_burn_wei": PROBE_RETH_WEI.to_string(),
                    "eth_in_wei": (ETH_REDEEMED_WEI - 1_000).to_string(),
                    "gas_used": DEFAULT_DIRECT_EKUBO_GAS
                },
                {
                    "route_id": "a_fast",
                    "route_family": "direct_single",
                    "path_tier": "fast",
                    "venue": "v",
                    "pool_ids": [EKUBO_POOL],
                    "reth_burn_wei": PROBE_RETH_WEI.to_string(),
                    "eth_in_wei": (ETH_REDEEMED_WEI - 1_000).to_string(),
                    "gas_used": DEFAULT_DIRECT_EKUBO_GAS
                }
            ]
        }))
        .unwrap();
        let resp = evaluate_reth_arbiter(&req).unwrap();
        let order: Vec<&str> = resp
            .decision
            .ranked_eligible
            .iter()
            .map(|e| e.route_id.as_str())
            .collect();
        assert_eq!(order, vec!["a_fast", "b_fast", "a_slow"]);

        // Reject unknown field, float, bool, win+revert > 10_000.
        assert!(
            serde_json::from_str::<RethArbiterRequest>(r#"{"block_number":1,"extra":1}"#).is_err()
        );
        assert!(
            serde_json::from_str::<RethArbiterRequest>(
                r#"{"block_number":1,"block_hash":"0x0000000000000000000000000000000000000000000000000000000000000001","collateral_epoch_id":"e","reth_burn_wei":1.5,"exchange_rate_wad":"1","base_fee_wei":"0","candidates":[]}"#
            )
            .is_err()
        );
        assert!(
            serde_json::from_str::<RethArbiterRequest>(
                r#"{"block_number":true,"block_hash":"0x0000000000000000000000000000000000000000000000000000000000000001","collateral_epoch_id":"e","reth_burn_wei":"1","exchange_rate_wad":"1","base_fee_wei":"0","candidates":[]}"#
            )
            .is_err()
        );
        let bad_prob: RethArbiterRequest = serde_json::from_value(json!({
            "block_number": 1,
            "block_hash": BLOCK_HASH,
            "collateral_epoch_id": "e",
            "reth_burn_wei": "100",
            "exchange_rate_wad": "1000000000000000000",
            "base_fee_wei": "0",
            "candidates": [{
                "route_id": "r1",
                "route_family": "direct_single",
                "path_tier": "fast",
                "venue": "v",
                "pool_ids": [EKUBO_POOL],
                "reth_burn_wei": "100",
                "eth_in_wei": "90",
                "gas_used": 1000,
                "win_prob_bps": 6000,
                "revert_prob_bps": 4001
            }]
        }))
        .unwrap();
        assert!(evaluate_reth_arbiter(&bad_prob).is_err());
    }

    #[test]
    fn anti_self_bid_events_replay_shared_pool_and_atomic_rollback() {
        let req: RethArbiterRequest = serde_json::from_value(json!({
            "block_number": 26_750_000,
            "block_hash": BLOCK_HASH,
            "collateral_epoch_id": "epoch:1",
            "reth_burn_wei": PROBE_RETH_WEI.to_string(),
            "exchange_rate_wad": EXCHANGE_RATE_WAD.to_string(),
            "base_fee_wei": "50000000",
            "candidates": [
                {
                    "route_id": "ekubo",
                    "route_family": "direct_single",
                    "path_tier": "fast",
                    "venue": "ekubo",
                    "pool_ids": [EKUBO_POOL],
                    "reth_burn_wei": PROBE_RETH_WEI.to_string(),
                    "eth_in_wei": (ETH_REDEEMED_WEI - 200_000_000_000_000).to_string(),
                    "gas_used": DEFAULT_DIRECT_EKUBO_GAS
                },
                {
                    "route_id": "wsteth",
                    "route_family": "wsteth_two_hop",
                    "path_tier": "slow",
                    "venue": "wsteth",
                    "pool_ids": [WSTETH_LEG1, WSTETH_LEG2],
                    "reth_burn_wei": PROBE_RETH_WEI.to_string(),
                    "eth_in_wei": (ETH_REDEEMED_WEI - 300_000_000_000_000).to_string(),
                    "gas_used": DEFAULT_WSTETH_TWO_HOP_GAS
                },
                {
                    "route_id": "split_conflict",
                    "route_family": "direct_split",
                    "path_tier": "slow",
                    "venue": "split",
                    "pool_ids": [WSTETH_LEG1, EKUBO_POOL],
                    "reth_burn_wei": PROBE_RETH_WEI.to_string(),
                    "eth_in_wei": (ETH_REDEEMED_WEI - 800_000_000_000_000).to_string(),
                    "gas_used": DEFAULT_DIRECT_SPLIT_GAS
                }
            ],
            "anti_self_bid_audit": {
                "min_replacement_gain_wei": "1",
                "run_bidirectional_audit": false,
                "events": [
                    {"op": "try_admit", "collateral_epoch_id": "epoch:1", "route_ids": ["ekubo"], "mark_submitted": true},
                    {"op": "try_admit", "collateral_epoch_id": "epoch:2", "route_ids": ["wsteth"]},
                    {"op": "try_admit", "collateral_epoch_id": "epoch:2", "route_ids": ["split_conflict"]},
                    {"op": "release", "collateral_epoch_id": "epoch:1"},
                    {"op": "try_admit", "collateral_epoch_id": "epoch:2", "route_ids": ["split_conflict"]}
                ]
            }
        }))
        .unwrap();

        let resp = evaluate_reth_arbiter(&req).unwrap();
        let replay = resp
            .anti_self_bid_audit
            .as_ref()
            .unwrap()
            .events_replay
            .as_ref()
            .unwrap();
        assert_eq!(replay.steps.len(), 5);
        assert!(replay.steps[0].admission.as_ref().unwrap().admitted);
        assert!(replay.steps[1].admission.as_ref().unwrap().admitted);
        // Step 2: foreign pool contention leaves epoch:2 incumbent ("wsteth") intact!
        let step2 = replay.steps[2].admission.as_ref().unwrap();
        assert!(!step2.admitted);
        assert_eq!(step2.reason, Some("shared_pool_contention"));
        assert_eq!(step2.conflicting_pool_ids, vec![EKUBO_POOL.to_owned()]);
        // Step 3: release epoch:1 frees EKUBO_POOL.
        assert_eq!(
            replay.steps[3].reservation.as_ref().unwrap().route_id,
            "ekubo"
        );
        // Step 4: now split_conflict atomically replaces wsteth!
        let step4 = replay.steps[4].admission.as_ref().unwrap();
        assert!(step4.admitted);
        assert_eq!(step4.action, "replaced");
        assert_eq!(step4.replaced_route_id.as_deref(), Some("wsteth"));
        assert_eq!(replay.summary.self_bid_collisions_prevented, 1);
        assert_eq!(replay.summary.self_bid_collisions_admitted, 0);
    }

    #[test]
    fn crossover_dominance_modes_and_inventory_rejection_reasons() {
        let base_cand = |id: &str, eth_in: u64, gas: u64| RethBurnRouteCandidate {
            route_id: id.to_owned(),
            route_family: RouteFamily::DirectSingle,
            path_tier: PathTier::Fast,
            venue: "v".to_owned(),
            pool_ids: vec![EKUBO_POOL.to_owned()],
            reth_burn_wei: U256::from_u64(PROBE_RETH_WEI),
            eth_in_wei: U256::from_u64(eth_in),
            gas_used: gas,
            bribe_wei: U256::ZERO,
            extra_cost_wei: U256::ZERO,
            opportunity_cost_wei: U256::ZERO,
            win_prob_bps: BPS_DENOM,
            revert_prob_bps: 0,
            revert_gas_used: 0,
            effective_revert_gas_used: 0,
            requires_inventory_reth_wei: U256::ZERO,
        };

        let a = base_cand("a", ETH_REDEEMED_WEI - 250_000_000_000_000, 170_000);
        let b = base_cand("b", ETH_REDEEMED_WEI - 200_000_000_000_000, 180_000);
        let c = base_cand("c", ETH_REDEEMED_WEI - 100_000_000_000_000, 170_000);

        assert_eq!(
            compute_base_fee_crossover_wei(&a, &b).unwrap().dominance,
            "always_a"
        );
        assert_eq!(
            compute_base_fee_crossover_wei(&b, &a).unwrap().dominance,
            "always_b"
        );
        assert_eq!(
            compute_base_fee_crossover_wei(&a, &c).unwrap().dominance,
            "always_a"
        );
        assert_eq!(
            compute_base_fee_crossover_wei(&c, &a).unwrap().dominance,
            "always_b"
        );
        assert_eq!(
            compute_base_fee_crossover_wei(&a, &a).unwrap().dominance,
            "identical"
        );

        // All 4 rejection reasons in strict priority order:
        let inv_cand = RethBurnRouteCandidate {
            route_id: "inv".to_owned(),
            route_family: RouteFamily::LightInventory,
            path_tier: PathTier::Fast,
            venue: "light_inventory".to_owned(),
            pool_ids: vec![],
            reth_burn_wei: U256::from_u64(PROBE_RETH_WEI),
            eth_in_wei: U256::from_u64(ETH_REDEEMED_WEI - 100_000),
            gas_used: DEFAULT_LIGHT_INVENTORY_GAS,
            bribe_wei: U256::ZERO,
            extra_cost_wei: U256::ZERO,
            opportunity_cost_wei: U256::ZERO,
            win_prob_bps: BPS_DENOM,
            revert_prob_bps: 0,
            revert_gas_used: 0,
            effective_revert_gas_used: 0,
            requires_inventory_reth_wei: U256::from_u64(PROBE_RETH_WEI),
        };
        let ev_no_inv = evaluate_route_candidate(
            &inv_cand,
            U256::from_u64(PROBE_RETH_WEI),
            U256::from_u64(EXCHANGE_RATE_WAD),
            U256::ZERO,
            U256::from_u64(PROBE_RETH_WEI - 1),
            U256::from_u64(1),
            9_500,
        )
        .unwrap();
        assert!(!ev_no_inv.eligible);
        assert_eq!(
            ev_no_inv.rejection_reason,
            Some("insufficient_reth_inventory")
        );

        let half_wei = RethBurnRouteCandidate {
            eth_in_wei: U256::from_u64(ETH_REDEEMED_WEI - 1),
            win_prob_bps: 5_000,
            ..base_cand("half", ETH_REDEEMED_WEI - 1, 1)
        };
        let ev_half = evaluate_route_candidate(
            &half_wei,
            U256::from_u64(PROBE_RETH_WEI),
            U256::from_u64(EXCHANGE_RATE_WAD),
            U256::ZERO,
            U256::ZERO,
            U256::from_u64(1),
            9_500,
        )
        .unwrap();
        assert!(!ev_half.eligible);
        assert_eq!(ev_half.ev_floor_wei.to_dec_string(), "0");
        assert_eq!(ev_half.rejection_reason, Some("non_positive_ev"));
    }

    #[test]
    fn u512_wide_arithmetic_and_u256_inputs_no_overflow() {
        let large_burn = U256::from_dec_str("1000000000000000000000000000000000000000").unwrap();
        let rate = U256::from_u64(EXCHANGE_RATE_WAD);
        let redeemed = mul_div_down(large_burn, rate, WAD_U256).unwrap();
        let eth_in = redeemed.checked_sub(U256::from_u64(1_000_000_000)).unwrap();
        let cand = RethBurnRouteCandidate {
            route_id: "whale".to_owned(),
            route_family: RouteFamily::DirectSingle,
            path_tier: PathTier::Fast,
            venue: "ekubo".to_owned(),
            pool_ids: vec![EKUBO_POOL.to_owned()],
            reth_burn_wei: large_burn,
            eth_in_wei: eth_in,
            gas_used: 200_000,
            bribe_wei: U256::from_u64(100),
            extra_cost_wei: U256::ZERO,
            opportunity_cost_wei: U256::from_u64(5),
            win_prob_bps: 7_500,
            revert_prob_bps: 2_500,
            revert_gas_used: 100_000,
            effective_revert_gas_used: 100_000,
            requires_inventory_reth_wei: U256::ZERO,
        };
        let ev = evaluate_route_candidate(
            &cand,
            large_burn,
            rate,
            U256::from_u64(1_000),
            U256::ZERO,
            U256::from_u64(1),
            9_500,
        )
        .unwrap();
        assert!(ev.eligible);
        assert_eq!(ev.eth_redeemed_wei, redeemed);
        assert_eq!(ev.gross_spread_wei.to_dec_string(), "1000000000");
        assert_eq!(ev.gas_cost_wei, U512::from_u64(200_000_000));
        // net_after = 1_000_000_000 - 200_000_000 - 100 = 799_999_900
        // ev = 0.75 * 799_999_900 - 0.25 * 100_000_000 - 5 = 599_999_925 - 25_000_000 - 5 = 574_999_920
        assert_eq!(ev.ev_exact.numerator.to_dec_string(), "574999920");
        assert_eq!(ev.ev_exact.denominator, 1);
        assert_eq!(ev.ev_floor_wei.to_dec_string(), "574999920");
    }
}
