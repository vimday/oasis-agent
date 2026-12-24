//! Pure-integer, zero-float, checked-arithmetic multi-tick CL bitmap stepper
//! and gas-aware cross-venue split-order optimizer.
//!
//! Maintains 0-wei and 0-bps bit-for-bit parity with:
//! - `src/oasis_agent/fastpath/cl_multitick_router.py`
//!
//! Safety invariants:
//! - Zero floating-point arithmetic (`f32`/`f64` are never used and JSON floats are rejected).
//! - All multiplications, divisions, and liquidity updates use checked `U256` / `U512` /
//!   `u128` / `i128` exact integer math with explicit rounding directions (capacities floored;
//!   ETH inputs, costs, and impacts ceiled; spreads floored toward negative infinity).
//! - Zero signing, key, RPC, or broadcast authority: every quote and split plan carries
//!   `execution_eligible = false` and `release_permitted = false`.

use std::collections::{BTreeMap, HashMap, HashSet};

use serde::{Deserialize, Deserializer, Serialize, Serializer, de};

use crate::cl_depth::{
    BPS_SCALE, ClDepthError, ClDepthPoolInput, EKUBO_ETH_RETH_FEE_U64, EKUBO_MAX_TICK,
    EKUBO_MIN_TICK, FEE_PIPS_DENOMINATOR, Orientation, Protocol, Q64, UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK, WAD, calculate_univ4_swap_fee, decode_ekubo_pool_state_word,
    default_venue_orientation, default_venue_tick_spacing, ekubo_tick_to_fixed_sqrt_ratio_x128,
    ekubo_to_fixed_x128, uniswap_tick_to_sqrt_price_x96,
};
use crate::u256_math::{U256, U512, mul_u256_to_u512};

pub const DEFAULT_MAX_TICK_STEPS: usize = 64;
pub const DEFAULT_INCREMENTAL_LEG_GAS: u64 = 55_000;
pub const DEFAULT_MAX_LEGS: usize = 3;
pub const DEFAULT_GRID_CHUNKS: usize = 20;
pub const MAX_SPLIT_LADDER_PROBE_SIZES: usize = 32;
pub const DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI: [u128; 5] = [
    100_000_000_000_000_000,    // 0.1 rETH
    1_000_000_000_000_000_000,  // 1.0 rETH
    2_000_000_000_000_000_000,  // 2.0 rETH
    5_000_000_000_000_000_000,  // 5.0 rETH
    20_000_000_000_000_000_000, // 20.0 rETH
];

const MAX_EXHAUSTIVE_SUBSETS: usize = 64;
const TERNARY_BRUTE_THRESHOLD: U256 = U256::from_u64(12);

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

fn is_canonical_signed_decimal(s: &str) -> bool {
    if let Some(rest) = s.strip_prefix('-') {
        rest != "0" && is_canonical_unsigned_decimal(rest)
    } else {
        is_canonical_unsigned_decimal(s)
    }
}

fn parse_strict_i32_str(s: &str) -> Result<i32, &'static str> {
    if !is_canonical_signed_decimal(s) {
        return Err("expected canonical signed base-10 integer string");
    }
    s.parse::<i32>().map_err(|_| "i32 overflow")
}

fn parse_strict_i128_str(s: &str) -> Result<i128, &'static str> {
    if !is_canonical_signed_decimal(s) {
        return Err("expected canonical signed base-10 integer string");
    }
    s.parse::<i128>().map_err(|_| "i128 overflow")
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

mod serde_strict_i32 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &i32, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_i32(*val)
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<i32, D::Error> {
        struct Visitor;
        impl de::Visitor<'_> for Visitor {
            type Value = i32;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a signed i32 integer or canonical base-10 decimal string")
            }

            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
                i32::try_from(v).map_err(|_| E::custom("i32 out of range"))
            }

            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> {
                i32::try_from(v).map_err(|_| E::custom("i32 out of range"))
            }

            fn visit_i128<E: de::Error>(self, v: i128) -> Result<Self::Value, E> {
                i32::try_from(v).map_err(|_| E::custom("i32 out of range"))
            }

            fn visit_u128<E: de::Error>(self, v: u128) -> Result<Self::Value, E> {
                i32::try_from(v).map_err(|_| E::custom("i32 out of range"))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_i32_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

mod serde_strict_i128 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &i128, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(&val.to_string())
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<i128, D::Error> {
        struct Visitor;
        impl de::Visitor<'_> for Visitor {
            type Value = i128;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a signed int128 integer or canonical base-10 decimal string")
            }

            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
                Ok(i128::from(v))
            }

            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> {
                Ok(i128::from(v))
            }

            fn visit_i128<E: de::Error>(self, v: i128) -> Result<Self::Value, E> {
                Ok(v)
            }

            fn visit_u128<E: de::Error>(self, v: u128) -> Result<Self::Value, E> {
                i128::try_from(v).map_err(|_| E::custom("i128 out of range"))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_i128_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

mod serde_strict_usize {
    use super::*;

    pub fn serialize<S: Serializer>(val: &usize, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_u64(*val as u64)
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<usize, D::Error> {
        struct Visitor;
        impl de::Visitor<'_> for Visitor {
            type Value = usize;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a non-negative integer or canonical base-10 decimal string")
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
                usize::try_from(v)
                    .map_err(|_| E::custom("negative or out-of-range integer for usize"))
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

    pub fn serialize<S: Serializer>(val: &U256, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(&val.to_dec_string())
    }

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
                let non_neg = u64::try_from(v)
                    .map_err(|_| E::custom("negative integer not allowed for unsigned field"))?;
                Ok(U256::from_u64(non_neg))
            }

            fn visit_i128<E: de::Error>(self, v: i128) -> Result<Self::Value, E> {
                let non_neg = u128::try_from(v)
                    .map_err(|_| E::custom("negative integer not allowed for unsigned field"))?;
                Ok(U256::from_u128(non_neg))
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

    pub fn serialize<S: Serializer>(val: &[U256], serializer: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeSeq as _;
        let mut seq = serializer.serialize_seq(Some(val.len()))?;
        for item in val {
            seq.serialize_element(&item.to_dec_string())?;
        }
        seq.end()
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<Vec<U256>, D::Error> {
        let items = Vec::<StrictU256>::deserialize(deserializer)?;
        Ok(items.into_iter().map(|v| v.0).collect())
    }
}

// --------------------------------------------------------------------------- checked math helpers

#[must_use]
fn u512_checked_mul_u128(a: U512, b: u128) -> Option<U512> {
    let b_lo = b as u64;
    let b_hi = (b >> 64) as u64;
    let mut out = [0u64; 8];
    let mut carry = 0u128;
    for i in 0..8 {
        let prod = u128::from(a.0[i]) * u128::from(b_lo) + carry;
        out[i] = prod as u64;
        carry = prod >> 64;
    }
    if carry != 0 {
        return None;
    }
    if b_hi != 0 {
        if a.0[7] != 0 {
            return None;
        }
        let mut carry_hi = 0u128;
        for i in 0..7 {
            let prod = u128::from(a.0[i]) * u128::from(b_hi) + u128::from(out[i + 1]) + carry_hi;
            out[i + 1] = prod as u64;
            carry_hi = prod >> 64;
        }
        if carry_hi != 0 {
            return None;
        }
    }
    Some(U512(out))
}

/// Exact 512-bit Euclidean division using fast `u128` / `u64` paths and Knuth Algorithm D
/// (base `2^32`, pure checked integer arithmetic). Bit-for-bit identical to `div_rem_u512`.
#[must_use]
fn u512_div_rem_fast(numerator: U512, divisor: U512) -> Option<(U512, U512)> {
    if divisor.is_zero() {
        return None;
    }
    if numerator < divisor {
        return Some((U512::ZERO, numerator));
    }
    // Fast path 1: both fit in u128.
    if numerator.0[2..].iter().all(|&x| x == 0) && divisor.0[2..].iter().all(|&x| x == 0) {
        let n = u128::from(numerator.0[0]) | (u128::from(numerator.0[1]) << 64);
        let d = u128::from(divisor.0[0]) | (u128::from(divisor.0[1]) << 64);
        return Some((U512::from_u128(n / d), U512::from_u128(n % d)));
    }
    // Fast path 2: divisor fits in u64 (single-limb short division over active limbs only).
    if divisor.0[1..].iter().all(|&x| x == 0) {
        let d = u128::from(divisor.0[0]);
        let mut top = 8usize;
        while top > 0 && numerator.0[top - 1] == 0 {
            top -= 1;
        }
        let mut q = [0u64; 8];
        let mut rem: u128 = 0;
        for i in (0..top).rev() {
            let cur = (rem << 64) | u128::from(numerator.0[i]);
            q[i] = (cur / d) as u64;
            rem = cur % d;
        }
        return Some((U512(q), U512::from_u64(rem as u64)));
    }

    // General case: Knuth Algorithm D in base 2^32 (zero 128-bit divisions).
    let mut u_top_64 = 8usize;
    while u_top_64 > 0 && numerator.0[u_top_64 - 1] == 0 {
        u_top_64 -= 1;
    }
    let mut v_top_64 = 8usize;
    while v_top_64 > 0 && divisor.0[v_top_64 - 1] == 0 {
        v_top_64 -= 1;
    }

    let mut u_raw = [0u32; 16];
    for i in 0..u_top_64 {
        u_raw[2 * i] = numerator.0[i] as u32;
        u_raw[2 * i + 1] = (numerator.0[i] >> 32) as u32;
    }
    let mut v_raw = [0u32; 16];
    for i in 0..v_top_64 {
        v_raw[2 * i] = divisor.0[i] as u32;
        v_raw[2 * i + 1] = (divisor.0[i] >> 32) as u32;
    }

    let mut n = v_top_64 * 2;
    while n > 0 && v_raw[n - 1] == 0 {
        n -= 1;
    }
    let mut m_plus_n = u_top_64 * 2;
    while m_plus_n > 0 && u_raw[m_plus_n - 1] == 0 {
        m_plus_n -= 1;
    }
    debug_assert!(n >= 2 && m_plus_n >= n);
    let m = m_plus_n - n;

    // D1: Normalize so v[n - 1] >= 2^31.
    let shift = v_raw[n - 1].leading_zeros();
    let mut v = [0u32; 16];
    let mut u = [0u32; 17];
    if shift == 0 {
        v[..n].copy_from_slice(&v_raw[..n]);
        u[..m_plus_n].copy_from_slice(&u_raw[..m_plus_n]);
    } else {
        let rshift = 32 - shift;
        for i in (1..n).rev() {
            v[i] = (v_raw[i] << shift) | (v_raw[i - 1] >> rshift);
        }
        v[0] = v_raw[0] << shift;

        u[m_plus_n] = u_raw[m_plus_n - 1] >> rshift;
        for i in (1..m_plus_n).rev() {
            u[i] = (u_raw[i] << shift) | (u_raw[i - 1] >> rshift);
        }
        u[0] = u_raw[0] << shift;
    }

    let v_top = u64::from(v[n - 1]);
    let v_next = u64::from(v[n - 2]);
    let mut q_limbs = [0u32; 16];

    // D2..D7: Compute quotient digits from most significant to least significant.
    for j in (0..=m).rev() {
        let u_top = (u64::from(u[j + n]) << 32) | u64::from(u[j + n - 1]);
        let mut qhat = u_top / v_top;
        let mut rhat = u_top % v_top;
        if qhat >= (1u64 << 32) {
            qhat = (1u64 << 32) - 1;
            rhat = u_top - qhat * v_top;
        }
        let u_n2 = u64::from(u[j + n - 2]);
        while rhat < (1u64 << 32) && qhat * v_next > ((rhat << 32) | u_n2) {
            qhat -= 1;
            rhat += v_top;
        }

        // D4: Multiply and subtract u[j..=j+n] -= qhat * v[0..n].
        let mut carry: u64 = 0;
        let mut borrow: u64 = 0;
        for i in 0..n {
            let prod = qhat * u64::from(v[i]) + carry;
            let prod_lo = prod & 0xFFFF_FFFF;
            carry = prod >> 32;
            let sub = prod_lo + borrow;
            let cur = u64::from(u[j + i]);
            if cur >= sub {
                u[j + i] = (cur - sub) as u32;
                borrow = 0;
            } else {
                u[j + i] = ((1u64 << 32) + cur - sub) as u32;
                borrow = 1;
            }
        }
        let final_sub = carry + borrow;
        let cur_top = u64::from(u[j + n]);
        let negative = cur_top < final_sub;
        if negative {
            u[j + n] = ((1u64 << 32) + cur_top - final_sub) as u32;
        } else {
            u[j + n] = (cur_top - final_sub) as u32;
        }

        // D5/D6: Add back if subtraction went negative.
        if negative {
            qhat -= 1;
            let mut add_carry: u64 = 0;
            for i in 0..n {
                let sum = u64::from(u[j + i]) + u64::from(v[i]) + add_carry;
                u[j + i] = (sum & 0xFFFF_FFFF) as u32;
                add_carry = sum >> 32;
            }
            u[j + n] = u[j + n].wrapping_add(add_carry as u32);
        }

        q_limbs[j] = qhat as u32;
    }

    // D8: Unnormalize remainder.
    let mut r_limbs = [0u32; 16];
    if shift == 0 {
        r_limbs[..n].copy_from_slice(&u[..n]);
    } else {
        let lshift = 32 - shift;
        for i in 0..(n - 1) {
            r_limbs[i] = (u[i] >> shift) | (u[i + 1] << lshift);
        }
        r_limbs[n - 1] = u[n - 1] >> shift;
    }

    let mut q_out = [0u64; 8];
    let q_words = (m + 1).div_ceil(2);
    for i in 0..q_words {
        q_out[i] = u64::from(q_limbs[2 * i]) | (u64::from(q_limbs[2 * i + 1]) << 32);
    }
    let mut r_out = [0u64; 8];
    let r_words = n.div_ceil(2);
    for i in 0..r_words {
        r_out[i] = u64::from(r_limbs[2 * i]) | (u64::from(r_limbs[2 * i + 1]) << 32);
    }
    Some((U512(q_out), U512(r_out)))
}

#[must_use]
fn u256_div_rem_fast(numerator: U256, divisor: U256) -> Option<(U256, U256)> {
    let (q, r) = u512_div_rem_fast(numerator.to_u512(), divisor.to_u512())?;
    Some((
        q.to_u256()?,
        r.to_u256()
            .expect("remainder < divisor <= U256::MAX always fits U256"),
    ))
}

#[must_use]
fn u512_ceil_div(num: U512, den: U512) -> Option<U512> {
    let (q, r) = u512_div_rem_fast(num, den)?;
    if r.is_zero() {
        Some(q)
    } else {
        q.checked_add(U512::ONE)
    }
}

#[must_use]
fn u512_floor_div(num: U512, den: U512) -> Option<U512> {
    u512_div_rem_fast(num, den).map(|(q, _)| q)
}

#[must_use]
fn mul_div_down_fast(a: U256, b: U256, denom: U256) -> Option<U256> {
    if denom.is_zero() {
        return None;
    }
    let product = mul_u256_to_u512(a, b);
    let (q, _) = u512_div_rem_fast(product, denom.to_u512())?;
    q.to_u256()
}

#[must_use]
fn mul_div_up_fast(a: U256, b: U256, denom: U256) -> Option<U256> {
    if denom.is_zero() {
        return None;
    }
    let product = mul_u256_to_u512(a, b);
    let (q, r) = u512_div_rem_fast(product, denom.to_u512())?;
    let q_u256 = q.to_u256()?;
    if r.is_zero() {
        Some(q_u256)
    } else {
        q_u256.checked_add(U256::ONE)
    }
}

#[must_use]
fn fee_ceil_div_fast(no_fee: U256, fee_denom: u128, fee_comp: u128) -> Option<U256> {
    if fee_comp == 0 {
        return None;
    }
    if let Some(nf) = no_fee.to_u128()
        && let Some(prod) = nf.checked_mul(fee_denom)
    {
        return Some(U256::from_u128(prod.div_ceil(fee_comp)));
    }
    mul_div_up_fast(
        no_fee,
        U256::from_u128(fee_denom),
        U256::from_u128(fee_comp),
    )
}

#[must_use]
fn u512_ceil_shr(num: U512, shift: u32) -> Option<U256> {
    let q = num.checked_shr(shift)?.to_u256()?;
    let has_rem = match shift {
        96 => num.0[0] != 0 || (num.0[1] & 0xFFFF_FFFF) != 0,
        128 => num.0[0] != 0 || num.0[1] != 0,
        _ => {
            let shifted_back = q.to_u512().checked_shl(shift)?;
            shifted_back != num
        }
    };
    if has_rem {
        q.checked_add(U256::ONE)
    } else {
        Some(q)
    }
}

fn u256_to_neg_i64(mag: U256, ctx: &'static str) -> Result<i64, ClDepthError> {
    let mag_u64 = mag.to_u64().ok_or(ClDepthError::Overflow(ctx))?;
    if mag_u64 == 0 {
        return Ok(0);
    }
    let max_pos = i64::MAX as u64;
    if mag_u64 <= max_pos {
        return Ok(-(mag_u64 as i64));
    }
    if mag_u64 == max_pos + 1 {
        return Ok(i64::MIN);
    }
    Err(ClDepthError::Overflow(ctx))
}

fn compute_spread_bps(exchange_rate_wad: U256, dex_cost_wad: U256) -> Result<i64, ClDepthError> {
    if exchange_rate_wad.is_zero() {
        return Err(ClDepthError::DivisionByZero("spread_bps"));
    }
    if exchange_rate_wad >= dex_cost_wad {
        let diff = exchange_rate_wad
            .checked_sub(dex_cost_wad)
            .ok_or(ClDepthError::Overflow("spread_bps_diff"))?;
        let bps = mul_div_down_fast(diff, U256::from_u64(BPS_SCALE), exchange_rate_wad)
            .ok_or(ClDepthError::Overflow("spread_bps_pos"))?;
        let bps_u64 = bps
            .to_u64()
            .ok_or(ClDepthError::Overflow("spread_bps_pos_u64"))?;
        i64::try_from(bps_u64).map_err(|_| ClDepthError::Overflow("spread_bps_pos_i64"))
    } else {
        let neg_diff = dex_cost_wad
            .checked_sub(exchange_rate_wad)
            .ok_or(ClDepthError::Overflow("spread_bps_neg_diff"))?;
        let mag = mul_div_up_fast(neg_diff, U256::from_u64(BPS_SCALE), exchange_rate_wad)
            .ok_or(ClDepthError::Overflow("spread_bps_neg"))?;
        u256_to_neg_i64(mag, "spread_bps_neg_i64")
    }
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

fn tick_to_sqrt_price(tick: i32, is_ekubo: bool) -> Result<U256, ClDepthError> {
    if is_ekubo {
        ekubo_tick_to_fixed_sqrt_ratio_x128(tick).map_err(ClDepthError::InvalidInput)
    } else {
        uniswap_tick_to_sqrt_price_x96(tick).map_err(ClDepthError::InvalidInput)
    }
}

fn apply_liquidity_net(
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

fn comb_le_limit(n: usize, k: usize, limit: usize) -> bool {
    if k > n {
        return true;
    }
    let k = k.min(n - k);
    let mut acc: u128 = 1;
    let limit_u128 = limit as u128;
    for i in 1..=k {
        let num = (n - k + i) as u128;
        acc = acc.saturating_mul(num) / (i as u128);
        if acc > limit_u128 {
            return false;
        }
    }
    acc <= limit_u128
}

fn generate_combinations(items: &[usize], k: usize) -> Vec<Vec<usize>> {
    let mut out = Vec::new();
    if k == 0 || k > items.len() {
        return out;
    }
    let mut idx: Vec<usize> = (0..k).collect();
    loop {
        out.push(idx.iter().map(|&pos| items[pos]).collect());
        let mut bump = k;
        while bump > 0 {
            bump -= 1;
            if idx[bump] != bump + items.len() - k {
                idx[bump] += 1;
                for j in (bump + 1)..k {
                    idx[j] = idx[j - 1] + 1;
                }
                break;
            }
            if bump == 0 {
                return out;
            }
        }
    }
}

fn borrow_two_mut<T>(slice: &mut [T], a: usize, b: usize) -> (&mut T, &mut T) {
    assert_ne!(a, b, "cannot mutably borrow the same index twice");
    if a < b {
        let (left, right) = slice.split_at_mut(b);
        (&mut left[a], &mut right[0])
    } else {
        let (left, right) = slice.split_at_mut(a);
        (&mut right[0], &mut left[b])
    }
}

// --------------------------------------------------------------------------- public domain types

/// Immutable initialized tick liquidity delta (`liquidity_net` at aligned `tick`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TickLiquidityDelta {
    #[serde(with = "serde_strict_i32")]
    pub tick: i32,
    #[serde(with = "serde_strict_i128")]
    pub liquidity_net: i128,
}

impl TickLiquidityDelta {
    #[must_use]
    pub const fn new(tick: i32, liquidity_net: i128) -> Self {
        Self {
            tick,
            liquidity_net,
        }
    }
}

/// Parameters for `quote_cl_multitick_exact_out`.
#[derive(Clone, Copy, Debug)]
pub struct ClMultiTickQuoteParams<'a> {
    pub venue: &'a str,
    pub orientation: Orientation,
    pub reth_out_wei: U256,
    pub tick: i32,
    pub tick_spacing: i32,
    pub liquidity: u128,
    pub sqrt_price: U256,
    pub fee_num: u128,
    pub fee_denom: u128,
    pub tick_deltas: &'a [TickLiquidityDelta],
    pub max_tick_steps: usize,
    pub is_ekubo: bool,
    pub exchange_rate_wad: Option<U256>,
    pub protocol: Option<Protocol>,
}

/// Immutable pure-integer multi-tick exact-output quote for buying rETH with ETH.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct ClMultiTickQuote {
    pub venue: String,
    pub orientation: Orientation,
    pub protocol: Protocol,
    pub reth_out_wei: U256,
    pub filled_reth_wei: U256,
    pub eth_in_no_fee_wei: U256,
    pub eth_in_wei: U256,
    pub effective_cost_wad: Option<U256>,
    pub marginal_effective_cost_wad: U256,
    pub price_impact_bps: Option<u64>,
    pub spread_bps: Option<i64>,
    pub ticks_crossed: usize,
    pub remaining_unfilled_reth_wei: U256,
    pub fully_filled: bool,
    pub final_tick: i32,
    pub final_sqrt_price: U256,
    pub execution_eligible: bool,
    pub release_permitted: bool,
}

/// One venue leg inside a `MultiVenueSplitPlan`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct VenueSplitLeg {
    pub venue: String,
    pub protocol: Protocol,
    pub reth_out_wei: U256,
    pub eth_in_wei: U256,
    pub effective_cost_wad: U256,
    pub marginal_gas_wei: U256,
    pub ticks_crossed: usize,
}

/// Deterministic gas-aware cross-venue split-order routing plan (shadow-only).
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct MultiVenueSplitPlan {
    pub total_reth_out_wei: U256,
    pub total_eth_in_wei: Option<U256>,
    pub total_extra_gas_wei: U256,
    pub total_all_in_cost_wei: Option<U256>,
    pub effective_cost_wad: Option<U256>,
    pub spread_bps: Option<i64>,
    pub legs: Vec<VenueSplitLeg>,
    pub best_single_venue: Option<String>,
    pub best_single_all_in_cost_wei: Option<U256>,
    pub savings_vs_best_single_wei: U256,
    pub is_split: bool,
    pub feasible: bool,
    pub reasons: Vec<String>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
}

/// Options for `optimize_multivenue_split_exact_out`.
#[derive(Clone, Copy, Debug)]
pub struct ClSplitOptimizeOptions<'a> {
    pub base_fee_wei: U256,
    pub incremental_leg_gas: U256,
    pub max_legs: usize,
    pub tick_deltas_by_venue: Option<&'a BTreeMap<String, Vec<TickLiquidityDelta>>>,
    pub grid_chunks: usize,
    pub max_tick_steps: usize,
}

impl Default for ClSplitOptimizeOptions<'_> {
    fn default() -> Self {
        Self {
            base_fee_wei: U256::ZERO,
            incremental_leg_gas: U256::from_u64(DEFAULT_INCREMENTAL_LEG_GAS),
            max_legs: DEFAULT_MAX_LEGS,
            tick_deltas_by_venue: None,
            grid_chunks: DEFAULT_GRID_CHUNKS,
            max_tick_steps: DEFAULT_MAX_TICK_STEPS,
        }
    }
}

fn default_split_probe_sizes() -> Vec<U256> {
    DEFAULT_SPLIT_LADDER_PROBE_SIZES_RETH_WEI
        .iter()
        .map(|&v| U256::from_u128(v))
        .collect()
}

fn default_incremental_leg_gas() -> U256 {
    U256::from_u64(DEFAULT_INCREMENTAL_LEG_GAS)
}

fn default_max_legs() -> usize {
    DEFAULT_MAX_LEGS
}

fn default_grid_chunks() -> usize {
    DEFAULT_GRID_CHUNKS
}

fn default_max_tick_steps() -> usize {
    DEFAULT_MAX_TICK_STEPS
}

/// Strict JSON request accepted by `oasis_optimize_cl_split_json` and `build_multivenue_split_ladder`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ClSplitLadderRequest {
    #[serde(with = "serde_strict_u256")]
    pub exchange_rate_wad: U256,
    #[serde(with = "serde_strict_u256")]
    pub base_fee_wei: U256,
    pub pools: Vec<ClDepthPoolInput>,
    #[serde(default = "default_split_probe_sizes", with = "serde_strict_vec_u256")]
    pub probe_sizes_reth_wei: Vec<U256>,
    #[serde(default = "default_incremental_leg_gas", with = "serde_strict_u256")]
    pub incremental_leg_gas: U256,
    #[serde(default = "default_max_legs", with = "serde_strict_usize")]
    pub max_legs: usize,
    #[serde(default = "default_grid_chunks", with = "serde_strict_usize")]
    pub grid_chunks: usize,
    #[serde(default = "default_max_tick_steps", with = "serde_strict_usize")]
    pub max_tick_steps: usize,
    #[serde(default)]
    pub tick_deltas_by_venue: Option<BTreeMap<String, Vec<TickLiquidityDelta>>>,
}

/// Strict JSON response returned by `oasis_optimize_cl_split_json` and `build_multivenue_split_ladder`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct ClSplitLadderResponse {
    pub exchange_rate_wad: U256,
    pub base_fee_wei: U256,
    pub ladder: Vec<MultiVenueSplitPlan>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
}

// --------------------------------------------------------------------------- multi-tick stepper

fn validate_tick_deltas(
    tick_deltas: &[TickLiquidityDelta],
    tick_spacing: i32,
    min_tick: i32,
    max_tick: i32,
) -> Result<(), ClDepthError> {
    let spacing_i128 = i128::from(tick_spacing);
    let mut prev_tick: Option<i32> = None;
    for (idx, entry) in tick_deltas.iter().enumerate() {
        if entry.tick < min_tick || entry.tick > max_tick {
            return Err(ClDepthError::InvalidInput(format!(
                "tick_deltas[{idx}].tick {} outside protocol bounds [{min_tick}, {max_tick}]",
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
    Ok(())
}

fn active_tick_bound(
    tick: i32,
    tick_spacing: i32,
    orientation: Orientation,
    min_tick: i32,
    max_tick: i32,
) -> i32 {
    let tick_i128 = i128::from(tick);
    let spacing_i128 = i128::from(tick_spacing);
    match orientation {
        Orientation::EthReth => {
            let floored = tick_i128.div_euclid(spacing_i128) * spacing_i128;
            floored.max(i128::from(min_tick)) as i32
        }
        Orientation::RethWeth => {
            let upper = (tick_i128.div_euclid(spacing_i128) + 1) * spacing_i128;
            upper.min(i128::from(max_tick)) as i32
        }
    }
}

fn tick_at_sqrt_price(
    sqrt_price: U256,
    is_ekubo: bool,
    lo: i32,
    hi: i32,
) -> Result<i32, ClDepthError> {
    let (min_tick, max_tick) = if is_ekubo {
        (EKUBO_MIN_TICK, EKUBO_MAX_TICK)
    } else {
        (UNISWAP_MIN_TICK, UNISWAP_MAX_TICK)
    };
    let mut low = lo.min(hi).max(min_tick);
    let mut high = lo.max(hi).min(max_tick);
    if sqrt_price < tick_to_sqrt_price(low, is_ekubo)? {
        low = min_tick;
    }
    if sqrt_price >= tick_to_sqrt_price(high, is_ekubo)? {
        if high < max_tick && sqrt_price >= tick_to_sqrt_price(high + 1, is_ekubo)? {
            high = max_tick;
        } else {
            return Ok(high);
        }
    }
    while low < high {
        let span = (i64::from(high) - i64::from(low)) + 1;
        let mid = (i64::from(low) + span / 2) as i32;
        if tick_to_sqrt_price(mid, is_ekubo)? <= sqrt_price {
            low = mid;
        } else {
            high = mid - 1;
        }
    }
    Ok(low)
}

#[derive(Clone, Copy, Debug)]
struct DirectionalDelta {
    delta: TickLiquidityDelta,
    sqrt_price: U256,
}

#[derive(Clone, Copy, Debug)]
struct WalkResult {
    filled_reth_wei: U256,
    remaining_reth_wei: U256,
    eth_in_no_fee_wei: U256,
    eth_in_wei: U256,
    ticks_crossed: usize,
    final_sqrt_price: U256,
    final_tick_lo: i32,
    final_tick_hi: i32,
    ended_on_tick: Option<i32>,
}

#[derive(Clone, Debug)]
struct ParsedPool {
    venue: String,
    orientation: Orientation,
    protocol: Protocol,
    tick: i32,
    tick_spacing: i32,
    active_bound: i32,
    active_bound_sqrt: U256,
    liquidity: u128,
    sqrt_price: U256,
    fee_num: u128,
    fee_denom: u128,
    is_ekubo: bool,
    directional_deltas: Vec<DirectionalDelta>,
    tail_target: Option<(i32, U256)>,
    first_seg_cap: U256,
}

fn compute_segment_cap(
    is_down: bool,
    cur_liq: u128,
    sqrt_curr: U256,
    sqrt_target: U256,
    q_shift: u32,
) -> Result<U256, ClDepthError> {
    if is_down {
        if cur_liq == 0 || sqrt_curr <= sqrt_target {
            Ok(U256::ZERO)
        } else {
            let delta_p = sqrt_curr
                .checked_sub(sqrt_target)
                .ok_or(ClDepthError::Overflow("multitick_eth_reth_cap_delta"))?;
            mul_u256_to_u512(U256::from_u128(cur_liq), delta_p)
                .checked_shr(q_shift)
                .and_then(|v| v.to_u256())
                .ok_or(ClDepthError::Overflow("multitick_eth_reth_cap"))
        }
    } else if cur_liq == 0 || sqrt_target <= sqrt_curr {
        Ok(U256::ZERO)
    } else {
        let delta_p = sqrt_target
            .checked_sub(sqrt_curr)
            .ok_or(ClDepthError::Overflow("multitick_reth_weth_cap_delta"))?;
        let liq_q = U256::from_u128(cur_liq)
            .checked_shl(q_shift)
            .ok_or(ClDepthError::Overflow("multitick_reth_weth_cap_liq_q"))?;
        let cap_num = mul_u256_to_u512(liq_q, delta_p);
        let cap_den = mul_u256_to_u512(sqrt_curr, sqrt_target);
        u512_floor_div(cap_num, cap_den)
            .ok_or(ClDepthError::DivisionByZero("multitick_reth_weth_cap"))?
            .to_u256()
            .ok_or(ClDepthError::Overflow("multitick_reth_weth_cap_u256"))
    }
}

type DirectionalBook = (Vec<DirectionalDelta>, Option<(i32, U256)>);
type SubsetAllocation = (Vec<(usize, U256)>, U256);

fn build_directional_deltas(
    tick_deltas: &[TickLiquidityDelta],
    orientation: Orientation,
    active_bound: i32,
    tick_spacing: i32,
    is_ekubo: bool,
    min_tick: i32,
    max_tick: i32,
) -> Result<DirectionalBook, ClDepthError> {
    let mut directional = Vec::new();
    match orientation {
        Orientation::EthReth => {
            for &delta in tick_deltas.iter().rev() {
                if delta.tick <= active_bound {
                    let sqrt_price = tick_to_sqrt_price(delta.tick, is_ekubo)?;
                    directional.push(DirectionalDelta { delta, sqrt_price });
                }
            }
        }
        Orientation::RethWeth => {
            for &delta in tick_deltas {
                if delta.tick >= active_bound {
                    let sqrt_price = tick_to_sqrt_price(delta.tick, is_ekubo)?;
                    directional.push(DirectionalDelta { delta, sqrt_price });
                }
            }
        }
    }

    let tail_target = if let Some(last) = directional.last() {
        let last_tick = last.delta.tick;
        let next_tick =
            match orientation {
                Orientation::EthReth => (i128::from(last_tick) - i128::from(tick_spacing))
                    .max(i128::from(min_tick)) as i32,
                Orientation::RethWeth => (i128::from(last_tick) + i128::from(tick_spacing))
                    .min(i128::from(max_tick)) as i32,
            };
        if next_tick == last_tick {
            None
        } else {
            Some((next_tick, tick_to_sqrt_price(next_tick, is_ekubo)?))
        }
    } else {
        None
    };

    Ok((directional, tail_target))
}

fn walk_cl_ticks_exact_out(
    pool: &ParsedPool,
    reth_out_wei: U256,
    max_tick_steps: usize,
) -> Result<WalkResult, ClDepthError> {
    let (q_shift, q_sq_shift, min_tick) = if pool.is_ekubo {
        (128u32, 256u32, EKUBO_MIN_TICK)
    } else {
        (96u32, 192u32, UNISWAP_MIN_TICK)
    };
    let is_down = pool.orientation == Orientation::EthReth;
    let fee_comp = pool.fee_denom - pool.fee_num;

    let mut remaining = reth_out_wei;
    let mut cur_liq = pool.liquidity;
    let mut sqrt_curr = pool.sqrt_price;
    let mut cur_tick_hint = pool.tick;
    let mut total_no_fee = U256::ZERO;
    let mut total_eth_in = U256::ZERO;
    let mut ticks_crossed: usize = 0;
    let mut delta_idx: usize = 0;
    let num_deltas = pool.directional_deltas.len();
    let mut final_lo = if is_down {
        pool.active_bound
    } else {
        pool.tick
    };
    let mut final_hi = if is_down {
        pool.tick
    } else {
        pool.active_bound
    };
    let mut ended_on_tick: Option<i32> = None;

    while !remaining.is_zero() {
        let (next_delta, target_tick, sqrt_target, has_boundary_delta) = if delta_idx < num_deltas {
            let entry = pool.directional_deltas[delta_idx];
            (Some(entry.delta), entry.delta.tick, entry.sqrt_price, true)
        } else if ticks_crossed == 0 {
            (None, pool.active_bound, pool.active_bound_sqrt, false)
        } else {
            if cur_liq == 0 {
                break;
            }
            let Some((tail_tick, tail_sqrt)) = pool.tail_target else {
                break;
            };
            (None, tail_tick, tail_sqrt, false)
        };

        let step_cap = if delta_idx == 0 && ticks_crossed == 0 {
            pool.first_seg_cap
        } else {
            compute_segment_cap(is_down, cur_liq, sqrt_curr, sqrt_target, q_shift)?
        };

        if cur_liq > 0 && remaining <= step_cap {
            let (sqrt_next, step_no_fee) = if is_down {
                let delta_num = remaining
                    .to_u512()
                    .checked_shl(q_shift)
                    .ok_or(ClDepthError::Overflow("multitick_eth_reth_delta_num"))?;
                let delta_u512 = u512_ceil_div(delta_num, U512::from_u128(cur_liq)).ok_or(
                    ClDepthError::DivisionByZero("multitick_eth_reth_delta_sqrt"),
                )?;
                if delta_u512 >= sqrt_curr.to_u512() {
                    break;
                }
                let delta_sqrt = delta_u512
                    .to_u256()
                    .ok_or(ClDepthError::Overflow("multitick_eth_reth_delta_sqrt_u256"))?;
                let next_p = sqrt_curr
                    .checked_sub(delta_sqrt)
                    .ok_or(ClDepthError::Overflow("multitick_eth_reth_sqrt_next"))?;
                let no_fee_num = remaining
                    .to_u512()
                    .checked_shl(q_sq_shift)
                    .ok_or(ClDepthError::Overflow("multitick_eth_reth_no_fee_num"))?;
                let no_fee_den = mul_u256_to_u512(sqrt_curr, next_p);
                let no_fee = u512_ceil_div(no_fee_num, no_fee_den)
                    .ok_or(ClDepthError::DivisionByZero("multitick_eth_reth_no_fee"))?
                    .to_u256()
                    .ok_or(ClDepthError::Overflow("multitick_eth_reth_no_fee_u256"))?;
                final_lo = target_tick;
                final_hi = cur_tick_hint;
                (next_p, no_fee)
            } else {
                let liq_q = U256::from_u128(cur_liq)
                    .checked_shl(q_shift)
                    .ok_or(ClDepthError::Overflow("multitick_reth_weth_liq_q"))?;
                let rem_sqrt = mul_u256_to_u512(remaining, sqrt_curr);
                if rem_sqrt >= liq_q.to_u512() {
                    break;
                }
                let denom = liq_q
                    .to_u512()
                    .checked_sub(rem_sqrt)
                    .ok_or(ClDepthError::Overflow("multitick_reth_weth_denom"))?;
                let next_num = mul_u256_to_u512(liq_q, sqrt_curr);
                let mut next_p = u512_ceil_div(next_num, denom)
                    .ok_or(ClDepthError::DivisionByZero(
                        "multitick_reth_weth_sqrt_next",
                    ))?
                    .to_u256()
                    .ok_or(ClDepthError::Overflow("multitick_reth_weth_sqrt_next_u256"))?;
                if next_p <= sqrt_curr {
                    next_p = sqrt_curr
                        .checked_add(U256::ONE)
                        .ok_or(ClDepthError::Overflow("multitick_reth_weth_sqrt_next_inc"))?;
                }
                let delta_p = next_p
                    .checked_sub(sqrt_curr)
                    .ok_or(ClDepthError::Overflow("multitick_reth_weth_delta_p"))?;
                let no_fee_num = mul_u256_to_u512(U256::from_u128(cur_liq), delta_p);
                let no_fee = u512_ceil_shr(no_fee_num, q_shift)
                    .ok_or(ClDepthError::Overflow("multitick_reth_weth_no_fee"))?;
                final_lo = cur_tick_hint;
                final_hi = target_tick;
                (next_p, no_fee)
            };

            let step_eth_in = fee_ceil_div_fast(step_no_fee, pool.fee_denom, fee_comp)
                .ok_or(ClDepthError::Overflow("multitick_step_eth_in"))?;
            total_no_fee = total_no_fee
                .checked_add(step_no_fee)
                .ok_or(ClDepthError::Overflow("multitick_total_no_fee"))?;
            total_eth_in = total_eth_in
                .checked_add(step_eth_in)
                .ok_or(ClDepthError::Overflow("multitick_total_eth_in"))?;
            sqrt_curr = sqrt_next;
            remaining = U256::ZERO;
            ended_on_tick = None;
            break;
        }

        // Exhaust the current segment up to target_tick.
        let can_cross =
            has_boundary_delta && next_delta.is_some() && ticks_crossed < max_tick_steps;
        if step_cap.is_zero() && !can_cross {
            break;
        }
        if cur_liq > 0 {
            if is_down && sqrt_curr > sqrt_target {
                let liq_q = U256::from_u128(cur_liq)
                    .checked_shl(q_shift)
                    .ok_or(ClDepthError::Overflow("multitick_seg_eth_reth_liq_q"))?;
                let delta_p = sqrt_curr
                    .checked_sub(sqrt_target)
                    .ok_or(ClDepthError::Overflow("multitick_seg_eth_reth_delta_p"))?;
                let num = mul_u256_to_u512(liq_q, delta_p);
                let den = mul_u256_to_u512(sqrt_curr, sqrt_target);
                let step_no_fee = u512_ceil_div(num, den)
                    .ok_or(ClDepthError::DivisionByZero("multitick_seg_eth_reth"))?
                    .to_u256()
                    .ok_or(ClDepthError::Overflow("multitick_seg_eth_reth_u256"))?;
                let step_eth_in = fee_ceil_div_fast(step_no_fee, pool.fee_denom, fee_comp)
                    .ok_or(ClDepthError::Overflow("multitick_seg_eth_in"))?;
                total_no_fee = total_no_fee
                    .checked_add(step_no_fee)
                    .ok_or(ClDepthError::Overflow("multitick_total_no_fee"))?;
                total_eth_in = total_eth_in
                    .checked_add(step_eth_in)
                    .ok_or(ClDepthError::Overflow("multitick_total_eth_in"))?;
                remaining = remaining
                    .checked_sub(step_cap)
                    .ok_or(ClDepthError::Overflow("multitick_remaining_sub"))?;
                sqrt_curr = sqrt_target;
                ended_on_tick = Some(target_tick);
            } else if !is_down && sqrt_target > sqrt_curr {
                let delta_p = sqrt_target
                    .checked_sub(sqrt_curr)
                    .ok_or(ClDepthError::Overflow("multitick_seg_reth_weth_delta_p"))?;
                let num = mul_u256_to_u512(U256::from_u128(cur_liq), delta_p);
                let step_no_fee = u512_ceil_shr(num, q_shift)
                    .ok_or(ClDepthError::Overflow("multitick_seg_reth_weth"))?;
                let step_eth_in = fee_ceil_div_fast(step_no_fee, pool.fee_denom, fee_comp)
                    .ok_or(ClDepthError::Overflow("multitick_seg_eth_in"))?;
                total_no_fee = total_no_fee
                    .checked_add(step_no_fee)
                    .ok_or(ClDepthError::Overflow("multitick_total_no_fee"))?;
                total_eth_in = total_eth_in
                    .checked_add(step_eth_in)
                    .ok_or(ClDepthError::Overflow("multitick_total_eth_in"))?;
                remaining = remaining
                    .checked_sub(step_cap)
                    .ok_or(ClDepthError::Overflow("multitick_remaining_sub"))?;
                sqrt_curr = sqrt_target;
                ended_on_tick = Some(target_tick);
            } else if sqrt_curr == sqrt_target {
                ended_on_tick = Some(target_tick);
            }
        } else if can_cross
            && ((is_down && sqrt_curr > sqrt_target) || (!is_down && sqrt_target > sqrt_curr))
        {
            sqrt_curr = sqrt_target;
            ended_on_tick = Some(target_tick);
        }

        let Some(delta_entry) = next_delta else {
            break;
        };
        if !can_cross {
            break;
        }

        cur_liq = apply_liquidity_net(
            cur_liq,
            delta_entry.liquidity_net,
            is_down,
            target_tick,
            pool.orientation,
        )?;
        ticks_crossed += 1;
        delta_idx += 1;
        cur_tick_hint = if is_down {
            target_tick.saturating_sub(1).max(min_tick)
        } else {
            target_tick
        };
        ended_on_tick = Some(cur_tick_hint);
    }

    let filled = reth_out_wei
        .checked_sub(remaining)
        .ok_or(ClDepthError::Overflow("multitick_filled"))?;
    if filled.is_zero() {
        total_no_fee = U256::ZERO;
        total_eth_in = U256::ZERO;
        sqrt_curr = pool.sqrt_price;
        ended_on_tick = Some(pool.tick);
    }

    Ok(WalkResult {
        filled_reth_wei: filled,
        remaining_reth_wei: remaining,
        eth_in_no_fee_wei: total_no_fee,
        eth_in_wei: total_eth_in,
        ticks_crossed,
        final_sqrt_price: sqrt_curr,
        final_tick_lo: final_lo,
        final_tick_hi: final_hi,
        ended_on_tick,
    })
}

/// Compute an exact pure-integer multi-tick ETH-in quote for `reth_out_wei` rETH out.
///
/// Bit-exact match with `cl_multitick_router.quote_cl_multitick_exact_out`.
pub fn quote_cl_multitick_exact_out(
    params: ClMultiTickQuoteParams<'_>,
) -> Result<ClMultiTickQuote, ClDepthError> {
    if params.venue.is_empty() {
        return Err(ClDepthError::InvalidInput(String::from(
            "venue must be a non-empty string",
        )));
    }
    if params.reth_out_wei.is_zero() {
        return Err(ClDepthError::InvalidInput(String::from(
            "reth_out_wei must be >= 1",
        )));
    }
    if params.tick_spacing < 1 {
        return Err(ClDepthError::InvalidInput(String::from(
            "tick_spacing must be >= 1",
        )));
    }
    if params.fee_denom == 0 {
        return Err(ClDepthError::InvalidInput(String::from(
            "fee_denom must be >= 1",
        )));
    }
    if params.fee_num >= params.fee_denom {
        return Err(ClDepthError::InvalidInput(String::from(
            "fee_num must be < fee_denom",
        )));
    }
    if let Some(rate) = params.exchange_rate_wad
        && rate.is_zero()
    {
        return Err(ClDepthError::InvalidInput(String::from(
            "exchange_rate_wad must be >= 1",
        )));
    }

    let (q_sq_shift, min_tick, max_tick, max_sqrt_bits, resolved_protocol) = if params.is_ekubo {
        (
            256u32,
            EKUBO_MIN_TICK,
            EKUBO_MAX_TICK,
            192u32,
            params.protocol.unwrap_or(Protocol::Ekubo),
        )
    } else {
        let proto = params.protocol.unwrap_or_else(|| {
            if params.venue.starts_with("univ3") {
                Protocol::Univ3
            } else {
                Protocol::Univ4
            }
        });
        (192u32, UNISWAP_MIN_TICK, UNISWAP_MAX_TICK, 160u32, proto)
    };

    if !(min_tick..=max_tick).contains(&params.tick) {
        return Err(ClDepthError::InvalidInput(format!(
            "tick must be in {min_tick}..={max_tick}, got {}",
            params.tick
        )));
    }
    if params.sqrt_price.is_zero() || !params.sqrt_price.fits_bits(max_sqrt_bits) {
        return Err(ClDepthError::InvalidInput(format!(
            "sqrt_price must be in 1..=(2^{max_sqrt_bits} - 1)"
        )));
    }

    validate_tick_deltas(params.tick_deltas, params.tick_spacing, min_tick, max_tick)?;

    let fee_complement = params.fee_denom - params.fee_num;
    let marginal_cost = match params.orientation {
        Orientation::EthReth => {
            let wad_f_denom =
                mul_u256_to_u512(U256::from_u128(WAD), U256::from_u128(params.fee_denom));
            let mc_num = wad_f_denom
                .checked_shl(q_sq_shift)
                .ok_or(ClDepthError::Overflow("multitick_eth_reth_marginal_num"))?;
            let sqrt_sq = mul_u256_to_u512(params.sqrt_price, params.sqrt_price);
            let mc_den = u512_checked_mul_u128(sqrt_sq, fee_complement)
                .ok_or(ClDepthError::Overflow("multitick_eth_reth_marginal_den"))?;
            u512_ceil_div(mc_num, mc_den)
                .ok_or(ClDepthError::DivisionByZero("multitick_eth_reth_marginal"))?
                .to_u256()
                .ok_or(ClDepthError::Overflow("multitick_eth_reth_marginal_u256"))?
        }
        Orientation::RethWeth => {
            let sqrt_sq = mul_u256_to_u512(params.sqrt_price, params.sqrt_price);
            let mc_num_wad = u512_checked_mul_u128(sqrt_sq, WAD)
                .ok_or(ClDepthError::Overflow("multitick_reth_weth_marginal_wad"))?;
            let mc_num = u512_checked_mul_u128(mc_num_wad, params.fee_denom)
                .ok_or(ClDepthError::Overflow("multitick_reth_weth_marginal_num"))?;
            let mc_den = U512::from_u128(fee_complement)
                .checked_shl(q_sq_shift)
                .ok_or(ClDepthError::Overflow("multitick_reth_weth_marginal_den"))?;
            u512_ceil_div(mc_num, mc_den)
                .ok_or(ClDepthError::DivisionByZero("multitick_reth_weth_marginal"))?
                .to_u256()
                .ok_or(ClDepthError::Overflow("multitick_reth_weth_marginal_u256"))?
        }
    };
    if marginal_cost.is_zero() {
        return Err(ClDepthError::InvalidInput(String::from(
            "marginal_effective_cost_wad must be positive",
        )));
    }

    let bound = active_tick_bound(
        params.tick,
        params.tick_spacing,
        params.orientation,
        min_tick,
        max_tick,
    );
    let active_bound_sqrt = tick_to_sqrt_price(bound, params.is_ekubo)?;
    let (directional_deltas, tail_target) = build_directional_deltas(
        params.tick_deltas,
        params.orientation,
        bound,
        params.tick_spacing,
        params.is_ekubo,
        min_tick,
        max_tick,
    )?;

    let first_target_sqrt = directional_deltas
        .first()
        .map_or(active_bound_sqrt, |d| d.sqrt_price);
    let first_seg_cap = compute_segment_cap(
        params.orientation == Orientation::EthReth,
        params.liquidity,
        params.sqrt_price,
        first_target_sqrt,
        if params.is_ekubo { 128 } else { 96 },
    )?;

    let parsed = ParsedPool {
        venue: params.venue.to_string(),
        orientation: params.orientation,
        protocol: resolved_protocol,
        tick: params.tick,
        tick_spacing: params.tick_spacing,
        active_bound: bound,
        active_bound_sqrt,
        liquidity: params.liquidity,
        sqrt_price: params.sqrt_price,
        fee_num: params.fee_num,
        fee_denom: params.fee_denom,
        is_ekubo: params.is_ekubo,
        directional_deltas,
        tail_target,
        first_seg_cap,
    };

    let walk = walk_cl_ticks_exact_out(&parsed, params.reth_out_wei, params.max_tick_steps)?;
    let fully_filled = walk.remaining_reth_wei.is_zero();
    let final_tick = if let Some(ended) = walk.ended_on_tick {
        ended
    } else if walk.filled_reth_wei.is_zero() {
        params.tick
    } else {
        tick_at_sqrt_price(
            walk.final_sqrt_price,
            params.is_ekubo,
            walk.final_tick_lo,
            walk.final_tick_hi,
        )?
    };

    let (eff_cost_wad, impact_bps, spread_bps) = if fully_filled {
        let eff_cost = mul_div_up_fast(walk.eth_in_wei, U256::from_u128(WAD), params.reth_out_wei)
            .ok_or(ClDepthError::Overflow("multitick_effective_cost_wad"))?;
        let impact = if eff_cost > marginal_cost {
            let diff = eff_cost
                .checked_sub(marginal_cost)
                .ok_or(ClDepthError::Overflow("multitick_impact_diff"))?;
            mul_div_up_fast(diff, U256::from_u64(BPS_SCALE), marginal_cost)
                .and_then(U256::to_u64)
                .ok_or(ClDepthError::Overflow("multitick_impact_bps"))?
        } else {
            0
        };
        let spread = match params.exchange_rate_wad {
            Some(rate) => Some(compute_spread_bps(rate, eff_cost)?),
            None => None,
        };
        (Some(eff_cost), Some(impact), spread)
    } else {
        (None, None, None)
    };

    Ok(ClMultiTickQuote {
        venue: parsed.venue,
        orientation: params.orientation,
        protocol: resolved_protocol,
        reth_out_wei: params.reth_out_wei,
        filled_reth_wei: walk.filled_reth_wei,
        eth_in_no_fee_wei: walk.eth_in_no_fee_wei,
        eth_in_wei: walk.eth_in_wei,
        effective_cost_wad: eff_cost_wad,
        marginal_effective_cost_wad: marginal_cost,
        price_impact_bps: impact_bps,
        spread_bps,
        ticks_crossed: walk.ticks_crossed,
        remaining_unfilled_reth_wei: walk.remaining_reth_wei,
        fully_filled,
        final_tick,
        final_sqrt_price: walk.final_sqrt_price,
        execution_eligible: false,
        release_permitted: false,
    })
}

fn parse_usable_pool(
    pool: &ClDepthPoolInput,
    tick_deltas: &[TickLiquidityDelta],
) -> Result<Option<ParsedPool>, ClDepthError> {
    // Always validate optional hex fields first so malformed hex fails closed even if unusable.
    let validated_pool_id = match pool.pool_id.as_deref() {
        Some(pid) => Some(parse_hash32_hex(pid, "pool.pool_id")?.0),
        None => None,
    };
    let decoded_ekubo_word = match pool.ekubo_state_word_hex.as_deref() {
        Some(word_hex) => {
            let (_, word_bytes) = parse_hash32_hex(word_hex, "pool.ekubo_state_word_hex")?;
            let pid = validated_pool_id
                .as_deref()
                .unwrap_or("0x0000000000000000000000000000000000000000000000000000000000000000");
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
            ClDepthError::InvalidInput(format!("invalid orientation for venue '{}'", pool.venue))
        })?,
    };

    let explicit_protocol = match pool.protocol.as_deref() {
        Some(raw) => Some(parse_protocol_strict(raw)?),
        None => None,
    };

    let is_ekubo = pool.fixed_sqrt_ratio_x128.is_some()
        || pool.sqrt_ratio_raw.is_some()
        || decoded_ekubo_word.is_some()
        || pool.fee_u64.is_some()
        || pool.venue.starts_with("ekubo")
        || matches!(explicit_protocol, Some(Protocol::Ekubo));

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

    let (min_tick, max_tick, max_sqrt_bits, sqrt_price, fee_num, fee_denom, protocol) = if is_ekubo
    {
        if pool.sqrt_price_x96.is_some() || pool.fee_pips.is_some() {
            return Err(ClDepthError::InvalidInput(format!(
                "{} cannot mix Ekubo and Uniswap price/fee fields",
                pool.venue
            )));
        }
        if matches!(explicit_protocol, Some(Protocol::Univ3 | Protocol::Univ4)) {
            return Err(ClDepthError::InvalidInput(format!(
                "{} protocol mismatch for Ekubo pool",
                pool.venue
            )));
        }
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
        let fixed_x128 = match (pool.fixed_sqrt_ratio_x128, resolved_fixed) {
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
        (
            EKUBO_MIN_TICK,
            EKUBO_MAX_TICK,
            192u32,
            fixed_x128,
            u128::from(fee_u64),
            Q64,
            Protocol::Ekubo,
        )
    } else {
        let sqrt_p = pool.sqrt_price_x96.ok_or_else(|| {
            ClDepthError::InvalidInput(format!("{}.sqrt_price_x96 is required", pool.venue))
        })?;
        let fee_pips = pool.fee_pips.ok_or_else(|| {
            ClDepthError::InvalidInput(format!("{}.fee_pips is required", pool.venue))
        })?;
        if u128::from(fee_pips) >= FEE_PIPS_DENOMINATOR {
            return Err(ClDepthError::InvalidInput(format!(
                "{}.fee_pips must be < {FEE_PIPS_DENOMINATOR}",
                pool.venue
            )));
        }
        let proto = explicit_protocol.unwrap_or_else(|| {
            if pool.venue.starts_with("univ3") {
                Protocol::Univ3
            } else {
                Protocol::Univ4
            }
        });
        let effective_fee_pips = if proto == Protocol::Univ4
            && let Some(pf) = pool.protocol_fee
            && pf > 0
        {
            let lp_fee_u32 = u32::try_from(fee_pips).map_err(|_| {
                ClDepthError::InvalidInput(format!(
                    "{}.fee_pips must be < {FEE_PIPS_DENOMINATOR}",
                    pool.venue
                ))
            })?;
            let swap_fee =
                calculate_univ4_swap_fee(lp_fee_u32, pf, orientation == Orientation::EthReth)?;
            if u128::from(swap_fee) >= FEE_PIPS_DENOMINATOR {
                return Err(ClDepthError::InvalidInput(format!(
                    "{} effective swap_fee {swap_fee} must be < {FEE_PIPS_DENOMINATOR}",
                    pool.venue
                )));
            }
            u64::from(swap_fee)
        } else {
            fee_pips
        };
        (
            UNISWAP_MIN_TICK,
            UNISWAP_MAX_TICK,
            160u32,
            sqrt_p,
            u128::from(effective_fee_pips),
            FEE_PIPS_DENOMINATOR,
            proto,
        )
    };

    if !(min_tick..=max_tick).contains(&tick) {
        return Err(ClDepthError::InvalidInput(format!(
            "{}.tick must be in {min_tick}..={max_tick}, got {tick}",
            pool.venue
        )));
    }
    if sqrt_price.is_zero() || !sqrt_price.fits_bits(max_sqrt_bits) {
        return Err(ClDepthError::InvalidInput(format!(
            "{} sqrt_price must be in 1..=(2^{max_sqrt_bits} - 1)",
            pool.venue
        )));
    }

    validate_tick_deltas(tick_deltas, tick_spacing, min_tick, max_tick)?;

    let bound = active_tick_bound(tick, tick_spacing, orientation, min_tick, max_tick);
    let active_bound_sqrt = tick_to_sqrt_price(bound, is_ekubo)?;
    let (directional_deltas, tail_target) = build_directional_deltas(
        tick_deltas,
        orientation,
        bound,
        tick_spacing,
        is_ekubo,
        min_tick,
        max_tick,
    )?;

    if liq == 0 && directional_deltas.is_empty() {
        return Ok(None);
    }

    let first_target_sqrt = directional_deltas
        .first()
        .map_or(active_bound_sqrt, |d| d.sqrt_price);
    let first_seg_cap = compute_segment_cap(
        orientation == Orientation::EthReth,
        liq,
        sqrt_price,
        first_target_sqrt,
        if is_ekubo { 128 } else { 96 },
    )?;

    Ok(Some(ParsedPool {
        venue: pool.venue.clone(),
        orientation,
        protocol,
        tick,
        tick_spacing,
        active_bound: bound,
        active_bound_sqrt,
        liquidity: liq,
        sqrt_price,
        fee_num,
        fee_denom,
        is_ekubo,
        directional_deltas,
        tail_target,
        first_seg_cap,
    }))
}

/// Quote a decoded live/shadow pool input across initialized adjacent ticks.
pub fn quote_pool_multitick_exact_out(
    pool: &ClDepthPoolInput,
    reth_out_wei: U256,
    tick_deltas: &[TickLiquidityDelta],
    max_tick_steps: usize,
    exchange_rate_wad: Option<U256>,
) -> Result<Option<ClMultiTickQuote>, ClDepthError> {
    let Some(parsed) = parse_usable_pool(pool, tick_deltas)? else {
        return Ok(None);
    };
    let quote = quote_cl_multitick_exact_out(ClMultiTickQuoteParams {
        venue: &parsed.venue,
        orientation: parsed.orientation,
        reth_out_wei,
        tick: parsed.tick,
        tick_spacing: parsed.tick_spacing,
        liquidity: parsed.liquidity,
        sqrt_price: parsed.sqrt_price,
        fee_num: parsed.fee_num,
        fee_denom: parsed.fee_denom,
        tick_deltas,
        max_tick_steps,
        is_ekubo: parsed.is_ekubo,
        exchange_rate_wad,
        protocol: Some(parsed.protocol),
    })?;
    Ok(Some(quote))
}

// --------------------------------------------------------------------------- split optimizer

struct VenueCostOracle<'a> {
    pool: &'a ParsedPool,
    max_tick_steps: usize,
    can_fill_total: bool,
    full_eth_in_wei: U256,
    cap_reth_wei: U256,
    cache: &'a mut HashMap<U256, (U256, usize)>,
}

impl<'a> VenueCostOracle<'a> {
    fn new(
        pool: &'a ParsedPool,
        total_reth_out_wei: U256,
        max_tick_steps: usize,
        cache: &'a mut HashMap<U256, (U256, usize)>,
    ) -> Result<Self, ClDepthError> {
        if !pool.directional_deltas.is_empty()
            && let Some(&(eth_in_wei, _ticks)) = cache.get(&total_reth_out_wei)
        {
            return Ok(Self {
                pool,
                max_tick_steps,
                can_fill_total: true,
                full_eth_in_wei: eth_in_wei,
                cap_reth_wei: total_reth_out_wei,
                cache,
            });
        }
        let full_walk = walk_cl_ticks_exact_out(pool, total_reth_out_wei, max_tick_steps)?;
        let cap_reth_wei = full_walk.filled_reth_wei;
        let can_fill_total = full_walk.remaining_reth_wei.is_zero();
        let full_eth_in_wei = full_walk.eth_in_wei;
        if can_fill_total && !pool.directional_deltas.is_empty() {
            cache.insert(
                total_reth_out_wei,
                (full_walk.eth_in_wei, full_walk.ticks_crossed),
            );
        }
        Ok(Self {
            pool,
            max_tick_steps,
            can_fill_total,
            full_eth_in_wei,
            cap_reth_wei,
            cache,
        })
    }

    fn quote_cost_and_ticks(&mut self, reth_out_wei: U256) -> Result<(U256, usize), ClDepthError> {
        if reth_out_wei.is_zero() {
            return Ok((U256::ZERO, 0));
        }
        // Single-tick pools evaluate directly in O(1) without HashMap SipHash/rehash overhead.
        if self.pool.directional_deltas.is_empty() {
            let walk = walk_cl_ticks_exact_out(self.pool, reth_out_wei, self.max_tick_steps)?;
            if !walk.remaining_reth_wei.is_zero() {
                return Err(ClDepthError::InvalidInput(format!(
                    "venue '{}' could not fill {} wei (cap={})",
                    self.pool.venue, reth_out_wei, self.cap_reth_wei
                )));
            }
            return Ok((walk.eth_in_wei, walk.ticks_crossed));
        }
        if let Some(&cached) = self.cache.get(&reth_out_wei) {
            return Ok(cached);
        }
        let walk = walk_cl_ticks_exact_out(self.pool, reth_out_wei, self.max_tick_steps)?;
        if !walk.remaining_reth_wei.is_zero() {
            return Err(ClDepthError::InvalidInput(format!(
                "venue '{}' could not fill {} wei (cap={})",
                self.pool.venue, reth_out_wei, self.cap_reth_wei
            )));
        }
        let pair = (walk.eth_in_wei, walk.ticks_crossed);
        self.cache.insert(reth_out_wei, pair);
        Ok(pair)
    }

    fn cost_wei(&mut self, reth_out_wei: U256) -> Result<U256, ClDepthError> {
        Ok(self.quote_cost_and_ticks(reth_out_wei)?.0)
    }
}

fn optimize_pair_exact_integer(
    oracle_a: &mut VenueCostOracle<'_>,
    oracle_b: &mut VenueCostOracle<'_>,
    pair_total_wei: U256,
    lo: U256,
    hi: U256,
    grid_chunks: usize,
) -> Result<(U256, U256), ClDepthError> {
    let mut best_x = lo;
    let lo_b = pair_total_wei
        .checked_sub(lo)
        .ok_or(ClDepthError::Overflow("pair_lo_sub"))?;
    let lo_cost = oracle_a
        .cost_wei(lo)?
        .checked_add(oracle_b.cost_wei(lo_b)?)
        .ok_or(ClDepthError::Overflow("pair_lo_cost"))?;
    let mut best_cost = lo_cost;
    if lo == hi {
        return Ok((best_x, best_cost));
    }

    let eval_pt = |oa: &mut VenueCostOracle<'_>,
                   ob: &mut VenueCostOracle<'_>,
                   x: U256,
                   best_x: &mut U256,
                   best_cost: &mut U256|
     -> Result<U256, ClDepthError> {
        let other = pair_total_wei
            .checked_sub(x)
            .ok_or(ClDepthError::Overflow("pair_eval_sub"))?;
        let val = oa
            .cost_wei(x)?
            .checked_add(ob.cost_wei(other)?)
            .ok_or(ClDepthError::Overflow("pair_eval_cost"))?;
        if val < *best_cost || (val == *best_cost && x > *best_x) {
            *best_cost = val;
            *best_x = x;
        }
        Ok(val)
    };

    let span = hi
        .checked_sub(lo)
        .ok_or(ClDepthError::Overflow("pair_span"))?;
    if span <= TERNARY_BRUTE_THRESHOLD {
        let mut x = lo
            .checked_add(U256::ONE)
            .ok_or(ClDepthError::Overflow("pair_brute_start"))?;
        loop {
            eval_pt(oracle_a, oracle_b, x, &mut best_x, &mut best_cost)?;
            if x == hi {
                break;
            }
            x = x
                .checked_add(U256::ONE)
                .ok_or(ClDepthError::Overflow("pair_brute_step"))?;
        }
        return Ok((best_x, best_cost));
    }

    // 1. Coarse grid scan across [lo, hi] (including both endpoints).
    let chunks_u256 = U256::from_u64(grid_chunks as u64);
    let steps_u64 = if chunks_u256 <= span {
        grid_chunks as u64
    } else {
        span.to_u64()
            .ok_or(ClDepthError::Overflow("pair_grid_steps"))?
    };
    let steps_u256 = U256::from_u64(steps_u64);
    let mut grid_pts = Vec::with_capacity((steps_u64 as usize) + 1);
    grid_pts.push(lo);
    for idx in 1..steps_u64 {
        let offset = mul_div_down_fast(span, U256::from_u64(idx), steps_u256)
            .ok_or(ClDepthError::Overflow("pair_grid_offset"))?;
        let pt = lo
            .checked_add(offset)
            .ok_or(ClDepthError::Overflow("pair_grid_pt"))?;
        if pt > *grid_pts.last().expect("grid_pts is non-empty") {
            grid_pts.push(pt);
        }
    }
    if hi > *grid_pts.last().expect("grid_pts is non-empty") {
        grid_pts.push(hi);
    }

    let mut grid_vals = Vec::with_capacity(grid_pts.len());
    let mut min_val = U256::MAX;
    for &pt in &grid_pts {
        let val = if pt == lo {
            lo_cost
        } else {
            eval_pt(oracle_a, oracle_b, pt, &mut best_x, &mut best_cost)?
        };
        if val < min_val {
            min_val = val;
        }
        grid_vals.push(val);
    }

    let first_best = grid_vals
        .iter()
        .position(|&v| v == min_val)
        .expect("grid_vals is non-empty");
    let last_best = grid_vals
        .iter()
        .rposition(|&v| v == min_val)
        .expect("grid_vals is non-empty");
    let mut left = grid_pts[first_best.saturating_sub(1)];
    let mut right = grid_pts[(last_best + 1).min(grid_pts.len() - 1)];

    // 2. Convex integer ternary search narrowing to <= TERNARY_BRUTE_THRESHOLD.
    let three = U256::from_u64(3);
    while right
        .checked_sub(left)
        .is_some_and(|d| d > TERNARY_BRUTE_THRESHOLD)
    {
        let diff = right
            .checked_sub(left)
            .ok_or(ClDepthError::Overflow("ternary_diff"))?;
        let (third, _) =
            u256_div_rem_fast(diff, three).ok_or(ClDepthError::DivisionByZero("ternary_third"))?;
        let m1 = left
            .checked_add(third)
            .ok_or(ClDepthError::Overflow("ternary_m1"))?;
        let m2 = right
            .checked_sub(third)
            .ok_or(ClDepthError::Overflow("ternary_m2"))?;
        let v1 = eval_pt(oracle_a, oracle_b, m1, &mut best_x, &mut best_cost)?;
        let v2 = eval_pt(oracle_a, oracle_b, m2, &mut best_x, &mut best_cost)?;
        if v1 < v2 {
            right = m2;
        } else if v1 > v2 {
            left = m1;
        } else {
            left = m1;
            right = m2;
        }
    }

    // 3. Exact brute-force finish over the final narrow integer interval.
    let mut x = left;
    loop {
        eval_pt(oracle_a, oracle_b, x, &mut best_x, &mut best_cost)?;
        if x == right {
            break;
        }
        x = x
            .checked_add(U256::ONE)
            .ok_or(ClDepthError::Overflow("ternary_brute_step"))?;
    }

    Ok((best_x, best_cost))
}

fn sum_caps_u512(oracles: &[VenueCostOracle<'_>], indices: &[usize]) -> Result<U512, ClDepthError> {
    let mut total = U512::ZERO;
    for &idx in indices {
        total = total
            .checked_add(oracles[idx].cap_reth_wei.to_u512())
            .ok_or(ClDepthError::Overflow("subset_cap_sum"))?;
    }
    Ok(total)
}

fn optimize_subset_greedy_and_refine(
    oracles: &mut [VenueCostOracle<'_>],
    subset: &[usize],
    total_reth_out_wei: U256,
    grid_chunks: usize,
    extra_leg_gas_wei: U256,
) -> Result<Option<SubsetAllocation>, ClDepthError> {
    let k = subset.len();
    if k < 2 || total_reth_out_wei < U256::from_u64(k as u64) {
        return Ok(None);
    }
    if sum_caps_u512(oracles, subset)? < total_reth_out_wei.to_u512() {
        return Ok(None);
    }

    // Phase 1: discrete marginal-cost chunk allocation.
    let mut num_chunks = grid_chunks.max(k * 4);
    let num_chunks_u256 = U256::from_u64(num_chunks as u64);
    if num_chunks_u256 > total_reth_out_wei {
        num_chunks = total_reth_out_wei
            .to_u64()
            .ok_or(ClDepthError::Overflow("num_chunks_u64"))? as usize;
    }
    let (base_chunk, rem_u256) =
        u256_div_rem_fast(total_reth_out_wei, U256::from_u64(num_chunks as u64))
            .ok_or(ClDepthError::DivisionByZero("chunk_split"))?;
    let rem = rem_u256
        .to_u64()
        .ok_or(ClDepthError::Overflow("chunk_rem"))? as usize;

    let mut alloc = vec![U256::ZERO; k];
    let mut cur_costs = vec![U256::ZERO; k];
    let wad_u256 = U256::from_u128(WAD);

    for chunk_idx in 0..num_chunks {
        let mut chunk_rem = if chunk_idx < rem {
            base_chunk
                .checked_add(U256::ONE)
                .ok_or(ClDepthError::Overflow("chunk_rem_inc"))?
        } else {
            base_chunk
        };
        while !chunk_rem.is_zero() {
            let mut best_i: Option<usize> = None;
            let mut best_marginal_wad = U256::MAX;
            let mut best_step = U256::ZERO;
            let mut best_new_cost = U256::ZERO;

            for (pos, &o_idx) in subset.iter().enumerate() {
                let headroom = oracles[o_idx]
                    .cap_reth_wei
                    .checked_sub(alloc[pos])
                    .unwrap_or(U256::ZERO);
                if headroom.is_zero() {
                    continue;
                }
                let step = chunk_rem.min(headroom);
                let next_alloc = alloc[pos]
                    .checked_add(step)
                    .ok_or(ClDepthError::Overflow("greedy_next_alloc"))?;
                let new_cost = oracles[o_idx].cost_wei(next_alloc)?;
                let delta_cost = new_cost
                    .checked_sub(cur_costs[pos])
                    .ok_or(ClDepthError::Overflow("greedy_delta_cost"))?;
                let marginal_wad = mul_div_up_fast(delta_cost, wad_u256, step)
                    .ok_or(ClDepthError::Overflow("greedy_marginal_wad"))?;

                let is_better = marginal_wad < best_marginal_wad
                    || (marginal_wad == best_marginal_wad
                        && best_i.is_some_and(|bi| {
                            oracles[o_idx].pool.venue < oracles[subset[bi]].pool.venue
                        }));
                if is_better {
                    best_marginal_wad = marginal_wad;
                    best_i = Some(pos);
                    best_step = step;
                    best_new_cost = new_cost;
                }
            }

            let Some(chosen) = best_i else {
                return Ok(None);
            };
            alloc[chosen] = alloc[chosen]
                .checked_add(best_step)
                .ok_or(ClDepthError::Overflow("greedy_alloc_add"))?;
            cur_costs[chosen] = best_new_cost;
            chunk_rem = chunk_rem
                .checked_sub(best_step)
                .ok_or(ClDepthError::Overflow("greedy_chunk_sub"))?;
        }
    }

    // Phase 2: pairwise exact integer coordinate-descent refinement (strictly convex polish).
    for _ in 0..3 {
        let mut improved = false;
        for i in 0..k {
            for j in (i + 1)..k {
                let pair_total = alloc[i]
                    .checked_add(alloc[j])
                    .ok_or(ClDepthError::Overflow("refine_pair_total"))?;
                if pair_total.is_zero() {
                    continue;
                }
                let idx_i = subset[i];
                let idx_j = subset[j];
                let cap_i = oracles[idx_i].cap_reth_wei;
                let cap_j = oracles[idx_j].cap_reth_wei;
                let lo = pair_total.checked_sub(cap_j).unwrap_or(U256::ZERO);
                let hi = cap_i.min(pair_total);
                if lo >= hi {
                    continue;
                }
                let old_pair_cost = cur_costs[i]
                    .checked_add(cur_costs[j])
                    .ok_or(ClDepthError::Overflow("refine_old_cost"))?;
                let (oracle_i, oracle_j) = borrow_two_mut(oracles, idx_i, idx_j);
                let (new_x, new_pair_cost) = optimize_pair_exact_integer(
                    oracle_i,
                    oracle_j,
                    pair_total,
                    lo,
                    hi,
                    grid_chunks,
                )?;
                if new_pair_cost < old_pair_cost {
                    alloc[i] = new_x;
                    alloc[j] = pair_total
                        .checked_sub(new_x)
                        .ok_or(ClDepthError::Overflow("refine_new_j"))?;
                    cur_costs[i] = oracle_i.cost_wei(alloc[i])?;
                    cur_costs[j] = oracle_j.cost_wei(alloc[j])?;
                    improved = true;
                }
            }
        }
        if !improved {
            break;
        }
    }

    let mut active = Vec::with_capacity(k);
    let mut swap_cost = U256::ZERO;
    for (pos, &o_idx) in subset.iter().enumerate() {
        if !alloc[pos].is_zero() {
            active.push((o_idx, alloc[pos]));
            swap_cost = swap_cost
                .checked_add(cur_costs[pos])
                .ok_or(ClDepthError::Overflow("subset_swap_cost"))?;
        }
    }
    if active.len() < 2 {
        return Ok(None);
    }
    let extra_legs = U256::from_u64((active.len() - 1) as u64);
    let gas_cost = extra_legs
        .checked_mul(extra_leg_gas_wei)
        .ok_or(ClDepthError::Overflow("subset_extra_gas"))?;
    let all_in_cost = swap_cost
        .checked_add(gas_cost)
        .ok_or(ClDepthError::Overflow("subset_all_in_cost"))?;
    Ok(Some((active, all_in_cost)))
}

fn build_legs_from_allocations(
    oracles: &mut [VenueCostOracle<'_>],
    allocations: &[(usize, U256)],
    extra_leg_gas_wei: U256,
) -> Result<Vec<VenueSplitLeg>, ClDepthError> {
    let mut ordered = allocations.to_vec();
    ordered.sort_by(|a, b| {
        b.1.cmp(&a.1)
            .then_with(|| oracles[a.0].pool.venue.cmp(&oracles[b.0].pool.venue))
    });
    let wad_u256 = U256::from_u128(WAD);
    let mut legs = Vec::with_capacity(ordered.len());
    for (idx, &(o_idx, reth_out)) in ordered.iter().enumerate() {
        let (eth_in, ticks_crossed) = oracles[o_idx].quote_cost_and_ticks(reth_out)?;
        let eff_cost = mul_div_up_fast(eth_in, wad_u256, reth_out)
            .ok_or(ClDepthError::Overflow("leg_effective_cost_wad"))?;
        legs.push(VenueSplitLeg {
            venue: oracles[o_idx].pool.venue.clone(),
            protocol: oracles[o_idx].pool.protocol,
            reth_out_wei: reth_out,
            eth_in_wei: eth_in,
            effective_cost_wad: eff_cost,
            marginal_gas_wei: if idx == 0 {
                U256::ZERO
            } else {
                extra_leg_gas_wei
            },
            ticks_crossed,
        });
    }
    Ok(legs)
}

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
struct SplitCandidateKey {
    all_in_cost: U256,
    num_legs: usize,
    venues: Vec<String>,
}

fn prepare_parsed_pools(
    pools: &[ClDepthPoolInput],
    tick_deltas_by_venue: Option<&BTreeMap<String, Vec<TickLiquidityDelta>>>,
) -> Result<Vec<ParsedPool>, ClDepthError> {
    // Validate global tick bounds on all entries in tick_deltas_by_venue (matching Python's
    // TickLiquidityDelta.__post_init__ even for venues not present or not usable in pools).
    if let Some(deltas_map) = tick_deltas_by_venue {
        for (venue, entries) in deltas_map {
            for (idx, entry) in entries.iter().enumerate() {
                if !(EKUBO_MIN_TICK..=EKUBO_MAX_TICK).contains(&entry.tick) {
                    return Err(ClDepthError::InvalidInput(format!(
                        "tick_deltas_by_venue['{venue}'][{idx}].tick {} outside global bounds [{EKUBO_MIN_TICK}, {EKUBO_MAX_TICK}]",
                        entry.tick
                    )));
                }
            }
        }
    }

    let mut parsed_pools = Vec::with_capacity(pools.len());
    let mut seen_venues = HashSet::with_capacity(pools.len());
    for pool in pools {
        let deltas: &[TickLiquidityDelta] = tick_deltas_by_venue
            .and_then(|map| map.get(&pool.venue))
            .map(Vec::as_slice)
            .unwrap_or(&[]);
        let Some(parsed) = parse_usable_pool(pool, deltas)? else {
            continue;
        };
        if !seen_venues.insert(parsed.venue.clone()) {
            return Err(ClDepthError::InvalidInput(format!(
                "duplicate usable venue '{}' in pools",
                parsed.venue
            )));
        }
        parsed_pools.push(parsed);
    }

    parsed_pools.sort_by(|a, b| a.venue.cmp(&b.venue));
    Ok(parsed_pools)
}

#[allow(clippy::too_many_arguments)]
fn optimize_multivenue_split_from_parsed(
    parsed_pools: &[ParsedPool],
    shared_caches: &mut [HashMap<U256, (U256, usize)>],
    total_reth_out_wei: U256,
    exchange_rate_wad: U256,
    extra_leg_gas_wei: U256,
    max_legs: usize,
    grid_chunks: usize,
    max_tick_steps: usize,
) -> Result<MultiVenueSplitPlan, ClDepthError> {
    let mut oracles = Vec::with_capacity(parsed_pools.len());
    for (parsed, cache) in parsed_pools.iter().zip(shared_caches.iter_mut()) {
        let oracle = VenueCostOracle::new(parsed, total_reth_out_wei, max_tick_steps, cache)?;
        if !oracle.cap_reth_wei.is_zero() {
            oracles.push(oracle);
        }
    }

    if oracles.is_empty() {
        return Ok(MultiVenueSplitPlan {
            total_reth_out_wei,
            total_eth_in_wei: None,
            total_extra_gas_wei: U256::ZERO,
            total_all_in_cost_wei: None,
            effective_cost_wad: None,
            spread_bps: None,
            legs: Vec::new(),
            best_single_venue: None,
            best_single_all_in_cost_wei: None,
            savings_vs_best_single_wei: U256::ZERO,
            is_split: false,
            feasible: false,
            reasons: vec![String::from("no_liquid_dex_pool")],
            execution_eligible: false,
            release_permitted: false,
        });
    }

    // 1. Every feasible single-venue candidate.
    let best_single_idx = (0..oracles.len())
        .filter(|&i| oracles[i].can_fill_total)
        .min_by(|&ia, &ib| {
            let a = &oracles[ia];
            let b = &oracles[ib];
            a.full_eth_in_wei
                .cmp(&b.full_eth_in_wei)
                .then_with(|| b.cap_reth_wei.cmp(&a.cap_reth_wei))
                .then_with(|| a.pool.venue.cmp(&b.pool.venue))
        });
    let best_single_cost = best_single_idx.map(|idx| oracles[idx].full_eth_in_wei);

    // Track best multi-leg split candidate: (all_in_cost, num_legs, venue_names, allocations).
    let mut best_split_key: Option<SplitCandidateKey> = None;
    let mut best_split_allocs: Option<Vec<(usize, U256)>> = None;

    let mut consider_split =
        |oracles_ref: &[VenueCostOracle<'_>], allocs: Vec<(usize, U256)>, all_in_cost: U256| {
            let mut ordered = allocs;
            ordered.sort_by(|a, b| {
                b.1.cmp(&a.1).then_with(|| {
                    oracles_ref[a.0]
                        .pool
                        .venue
                        .cmp(&oracles_ref[b.0].pool.venue)
                })
            });
            let key = SplitCandidateKey {
                all_in_cost,
                num_legs: ordered.len(),
                venues: ordered
                    .iter()
                    .map(|&(idx, _)| oracles_ref[idx].pool.venue.clone())
                    .collect(),
            };
            if best_split_key
                .as_ref()
                .is_none_or(|existing| key < *existing)
            {
                best_split_key = Some(key);
                best_split_allocs = Some(ordered);
            }
        };

    // 2. Every feasible 2-venue split via exact convex integer search.
    let two = U256::from_u64(2);
    if max_legs >= 2 && oracles.len() >= 2 && total_reth_out_wei >= two {
        let out_minus_one = total_reth_out_wei
            .checked_sub(U256::ONE)
            .ok_or(ClDepthError::Overflow("pair_out_minus_one"))?;
        let n = oracles.len();
        for i in 0..n {
            for j in (i + 1)..n {
                let cap_a = oracles[i].cap_reth_wei;
                let cap_b = oracles[j].cap_reth_wei;
                let combined = cap_a
                    .to_u512()
                    .checked_add(cap_b.to_u512())
                    .ok_or(ClDepthError::Overflow("pair_combined_cap"))?;
                if combined < total_reth_out_wei.to_u512() {
                    continue;
                }
                let lo = total_reth_out_wei
                    .checked_sub(cap_b)
                    .unwrap_or(U256::ZERO)
                    .max(U256::ONE);
                let hi = cap_a.min(out_minus_one);
                if lo > hi {
                    continue;
                }
                let (oracle_a, oracle_b) = borrow_two_mut(&mut oracles, i, j);
                let (best_x, swap_cost) = optimize_pair_exact_integer(
                    oracle_a,
                    oracle_b,
                    total_reth_out_wei,
                    lo,
                    hi,
                    grid_chunks,
                )?;
                let other_x = total_reth_out_wei
                    .checked_sub(best_x)
                    .ok_or(ClDepthError::Overflow("pair_other_x"))?;
                let all_in_cost = swap_cost
                    .checked_add(extra_leg_gas_wei)
                    .ok_or(ClDepthError::Overflow("pair_all_in_cost"))?;
                consider_split(&oracles, vec![(i, best_x), (j, other_x)], all_in_cost);
            }
        }
    }

    // 3. Up to max_legs >= 3 via discrete marginal-cost allocation + pairwise refinement.
    if max_legs >= 3 && oracles.len() >= 3 {
        let n = oracles.len();
        let mut cap_sorted: Vec<usize> = (0..n).collect();
        cap_sorted.sort_by(|&ia, &ib| {
            oracles[ib]
                .cap_reth_wei
                .cmp(&oracles[ia].cap_reth_wei)
                .then_with(|| oracles[ia].pool.venue.cmp(&oracles[ib].pool.venue))
        });

        let max_k = max_legs.min(n);
        let mut marginal_sorted_cache: Option<Vec<usize>> = None;
        for k in 3..=max_k {
            if total_reth_out_wei < U256::from_u64(k as u64) {
                break;
            }
            if sum_caps_u512(&oracles, &cap_sorted[..k])? < total_reth_out_wei.to_u512() {
                continue;
            }
            let subsets = if comb_le_limit(n, k, MAX_EXHAUSTIVE_SUBSETS) {
                let all_indices: Vec<usize> = (0..n).collect();
                generate_combinations(&all_indices, k)
            } else {
                let by_marginal = match marginal_sorted_cache.as_ref() {
                    Some(cached) => cached.clone(),
                    None => {
                        let mut costs_one = Vec::with_capacity(n);
                        for oracle in &mut oracles {
                            costs_one.push(oracle.cost_wei(U256::ONE)?);
                        }
                        let mut sorted: Vec<usize> = (0..n).collect();
                        sorted.sort_by(|&ia, &ib| {
                            costs_one[ia]
                                .cmp(&costs_one[ib])
                                .then_with(|| {
                                    oracles[ib].cap_reth_wei.cmp(&oracles[ia].cap_reth_wei)
                                })
                                .then_with(|| oracles[ia].pool.venue.cmp(&oracles[ib].pool.venue))
                        });
                        marginal_sorted_cache = Some(sorted.clone());
                        sorted
                    }
                };
                let take = (k + 2).min(n);
                let mut shortlist: Vec<usize> = Vec::with_capacity(take * 2);
                for &idx in cap_sorted.iter().take(take) {
                    shortlist.push(idx);
                }
                for &idx in by_marginal.iter().take(take) {
                    shortlist.push(idx);
                }
                // `oracles` is already sorted by venue ascending, so index order == venue order.
                shortlist.sort_unstable();
                shortlist.dedup();
                generate_combinations(&shortlist, k)
            };

            for subset in subsets {
                if sum_caps_u512(&oracles, &subset)? < total_reth_out_wei.to_u512() {
                    continue;
                }
                if let Some((active, all_in)) = optimize_subset_greedy_and_refine(
                    &mut oracles,
                    &subset,
                    total_reth_out_wei,
                    grid_chunks,
                    extra_leg_gas_wei,
                )? {
                    consider_split(&oracles, active, all_in);
                }
            }
        }
    }

    // 4. Enforce hard economic invariant: split ONLY if strictly cheaper after extra gas,
    //    OR if no single venue can fill total_reth_out_wei while a split CAN fill 100%.
    let wad_u256 = U256::from_u128(WAD);
    if let (Some(single_idx), Some(single_cost)) = (best_single_idx, best_single_cost) {
        let single_venue = oracles[single_idx].pool.venue.clone();
        if let (Some(split_key), Some(split_allocs)) = (best_split_key, best_split_allocs)
            && split_key.all_in_cost < single_cost
        {
            let legs = build_legs_from_allocations(&mut oracles, &split_allocs, extra_leg_gas_wei)?;
            let mut total_eth_in = U256::ZERO;
            let mut total_extra_gas = U256::ZERO;
            for leg in &legs {
                total_eth_in = total_eth_in
                    .checked_add(leg.eth_in_wei)
                    .ok_or(ClDepthError::Overflow("plan_total_eth_in"))?;
                total_extra_gas = total_extra_gas
                    .checked_add(leg.marginal_gas_wei)
                    .ok_or(ClDepthError::Overflow("plan_total_extra_gas"))?;
            }
            let total_all_in = total_eth_in
                .checked_add(total_extra_gas)
                .ok_or(ClDepthError::Overflow("plan_total_all_in"))?;
            let eff_cost = mul_div_up_fast(total_all_in, wad_u256, total_reth_out_wei)
                .ok_or(ClDepthError::Overflow("plan_effective_cost_wad"))?;
            let savings = single_cost
                .checked_sub(total_all_in)
                .ok_or(ClDepthError::Overflow("plan_savings"))?;
            let spread_bps = compute_spread_bps(exchange_rate_wad, eff_cost)?;
            return Ok(MultiVenueSplitPlan {
                total_reth_out_wei,
                total_eth_in_wei: Some(total_eth_in),
                total_extra_gas_wei: total_extra_gas,
                total_all_in_cost_wei: Some(total_all_in),
                effective_cost_wad: Some(eff_cost),
                spread_bps: Some(spread_bps),
                legs,
                best_single_venue: Some(single_venue),
                best_single_all_in_cost_wei: Some(single_cost),
                savings_vs_best_single_wei: savings,
                is_split: true,
                feasible: true,
                reasons: vec![String::from("split_beats_single_after_gas")],
                execution_eligible: false,
                release_permitted: false,
            });
        }

        let legs = build_legs_from_allocations(
            &mut oracles,
            &[(single_idx, total_reth_out_wei)],
            extra_leg_gas_wei,
        )?;
        let eff_cost = mul_div_up_fast(single_cost, wad_u256, total_reth_out_wei)
            .ok_or(ClDepthError::Overflow("single_effective_cost_wad"))?;
        let spread_bps = compute_spread_bps(exchange_rate_wad, eff_cost)?;
        return Ok(MultiVenueSplitPlan {
            total_reth_out_wei,
            total_eth_in_wei: Some(single_cost),
            total_extra_gas_wei: U256::ZERO,
            total_all_in_cost_wei: Some(single_cost),
            effective_cost_wad: Some(eff_cost),
            spread_bps: Some(spread_bps),
            legs,
            best_single_venue: Some(single_venue),
            best_single_all_in_cost_wei: Some(single_cost),
            savings_vs_best_single_wei: U256::ZERO,
            is_split: false,
            feasible: true,
            reasons: vec![String::from("single_venue_optimal")],
            execution_eligible: false,
            release_permitted: false,
        });
    }

    if let Some(split_allocs) = best_split_allocs {
        let legs = build_legs_from_allocations(&mut oracles, &split_allocs, extra_leg_gas_wei)?;
        let mut total_eth_in = U256::ZERO;
        let mut total_extra_gas = U256::ZERO;
        for leg in &legs {
            total_eth_in = total_eth_in
                .checked_add(leg.eth_in_wei)
                .ok_or(ClDepthError::Overflow("rescue_total_eth_in"))?;
            total_extra_gas = total_extra_gas
                .checked_add(leg.marginal_gas_wei)
                .ok_or(ClDepthError::Overflow("rescue_total_extra_gas"))?;
        }
        let total_all_in = total_eth_in
            .checked_add(total_extra_gas)
            .ok_or(ClDepthError::Overflow("rescue_total_all_in"))?;
        let eff_cost = mul_div_up_fast(total_all_in, wad_u256, total_reth_out_wei)
            .ok_or(ClDepthError::Overflow("rescue_effective_cost_wad"))?;
        let spread_bps = compute_spread_bps(exchange_rate_wad, eff_cost)?;
        return Ok(MultiVenueSplitPlan {
            total_reth_out_wei,
            total_eth_in_wei: Some(total_eth_in),
            total_extra_gas_wei: total_extra_gas,
            total_all_in_cost_wei: Some(total_all_in),
            effective_cost_wad: Some(eff_cost),
            spread_bps: Some(spread_bps),
            legs,
            best_single_venue: None,
            best_single_all_in_cost_wei: None,
            savings_vs_best_single_wei: U256::ZERO,
            is_split: true,
            feasible: true,
            reasons: vec![String::from("split_rescued_unfillable_single_venue")],
            execution_eligible: false,
            release_permitted: false,
        });
    }

    Ok(MultiVenueSplitPlan {
        total_reth_out_wei,
        total_eth_in_wei: None,
        total_extra_gas_wei: U256::ZERO,
        total_all_in_cost_wei: None,
        effective_cost_wad: None,
        spread_bps: None,
        legs: Vec::new(),
        best_single_venue: None,
        best_single_all_in_cost_wei: None,
        savings_vs_best_single_wei: U256::ZERO,
        is_split: false,
        feasible: false,
        reasons: vec![String::from("insufficient_multivenue_capacity")],
        execution_eligible: false,
        release_permitted: false,
    })
}

/// Find the gas-aware optimal single- or multi-venue exact-output route for rETH.
///
/// Bit-exact match with `cl_multitick_router.optimize_multivenue_split_exact_out`.
pub fn optimize_multivenue_split_exact_out(
    pools: &[ClDepthPoolInput],
    total_reth_out_wei: U256,
    exchange_rate_wad: U256,
    options: &ClSplitOptimizeOptions<'_>,
) -> Result<MultiVenueSplitPlan, ClDepthError> {
    if total_reth_out_wei.is_zero() {
        return Err(ClDepthError::InvalidInput(String::from(
            "total_reth_out_wei must be >= 1",
        )));
    }
    if exchange_rate_wad.is_zero() {
        return Err(ClDepthError::InvalidInput(String::from(
            "exchange_rate_wad must be >= 1",
        )));
    }
    if options.max_legs < 1 {
        return Err(ClDepthError::InvalidInput(String::from(
            "max_legs must be >= 1",
        )));
    }
    if options.grid_chunks < 2 {
        return Err(ClDepthError::InvalidInput(String::from(
            "grid_chunks must be >= 2",
        )));
    }

    let extra_leg_gas_wei = options
        .incremental_leg_gas
        .checked_mul(options.base_fee_wei)
        .ok_or(ClDepthError::Overflow("extra_leg_gas_wei"))?;
    let parsed_pools = prepare_parsed_pools(pools, options.tick_deltas_by_venue)?;
    let mut caches = vec![HashMap::new(); parsed_pools.len()];

    optimize_multivenue_split_from_parsed(
        &parsed_pools,
        &mut caches,
        total_reth_out_wei,
        exchange_rate_wad,
        extra_leg_gas_wei,
        options.max_legs,
        options.grid_chunks,
        options.max_tick_steps,
    )
}

/// Single-parse batched multi-size split ladder optimizer.
///
/// Pre-parses and validates all pools and multi-tick schedules ONCE, shares pure per-venue
/// exact-out walk caches across sizes, and solves up to `MAX_SPLIT_LADDER_PROBE_SIZES` (`32`)
/// probe sizes with 0-wei / 0-bps bit-for-bit parity against `optimize_multivenue_split_exact_out`
/// and Python `cl_multitick_router.build_multivenue_split_ladder`.
pub fn optimize_cl_split_ladder(
    request: &ClSplitLadderRequest,
) -> Result<ClSplitLadderResponse, ClDepthError> {
    if request.exchange_rate_wad.is_zero() {
        return Err(ClDepthError::InvalidInput(String::from(
            "exchange_rate_wad must be >= 1",
        )));
    }
    if request.probe_sizes_reth_wei.is_empty() {
        return Err(ClDepthError::InvalidInput(String::from(
            "probe_sizes_reth_wei must be non-empty",
        )));
    }
    if request.probe_sizes_reth_wei.len() > MAX_SPLIT_LADDER_PROBE_SIZES {
        return Err(ClDepthError::InvalidInput(format!(
            "probe_sizes_reth_wei length {} exceeds maximum {MAX_SPLIT_LADDER_PROBE_SIZES}",
            request.probe_sizes_reth_wei.len()
        )));
    }
    for (idx, &size) in request.probe_sizes_reth_wei.iter().enumerate() {
        if size.is_zero() {
            return Err(ClDepthError::InvalidInput(format!(
                "probe_sizes_reth_wei[{idx}] must be >= 1"
            )));
        }
    }
    if request.max_legs < 1 {
        return Err(ClDepthError::InvalidInput(String::from(
            "max_legs must be >= 1",
        )));
    }
    if request.grid_chunks < 2 {
        return Err(ClDepthError::InvalidInput(String::from(
            "grid_chunks must be >= 2",
        )));
    }

    let extra_leg_gas_wei = request
        .incremental_leg_gas
        .checked_mul(request.base_fee_wei)
        .ok_or(ClDepthError::Overflow("extra_leg_gas_wei"))?;
    let parsed_pools = prepare_parsed_pools(&request.pools, request.tick_deltas_by_venue.as_ref())?;
    let mut shared_caches = vec![HashMap::new(); parsed_pools.len()];

    let mut ladder = Vec::with_capacity(request.probe_sizes_reth_wei.len());
    for &size in &request.probe_sizes_reth_wei {
        ladder.push(optimize_multivenue_split_from_parsed(
            &parsed_pools,
            &mut shared_caches,
            size,
            request.exchange_rate_wad,
            extra_leg_gas_wei,
            request.max_legs,
            request.grid_chunks,
            request.max_tick_steps,
        )?);
    }

    Ok(ClSplitLadderResponse {
        exchange_rate_wad: request.exchange_rate_wad,
        base_fee_wei: request.base_fee_wei,
        ladder,
        execution_eligible: false,
        release_permitted: false,
    })
}

/// Evaluate gas-aware cross-venue split routing across an ordered ladder of rETH burn sizes.
///
/// Bit-exact match with `cl_multitick_router.build_multivenue_split_ladder`.
pub fn build_multivenue_split_ladder(
    request: &ClSplitLadderRequest,
) -> Result<ClSplitLadderResponse, ClDepthError> {
    optimize_cl_split_ladder(request)
}

// --------------------------------------------------------------------------- unit tests

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cl_depth::{EKUBO_ETH_RETH_VENUE, quote_pool_exact_out_eth_for_reth};

    const BLOCK_26698188_EXCHANGE_RATE_WAD: u128 = 1_178_355_175_113_986_108;
    const BLOCK_26698188_BASE_FEE_WEI: u64 = 77_582_936;
    const BLOCK_26698188_EKUBO_SQRT_RAW: u128 = 38_151_067_440_037_256_166_171_754_664;
    const BLOCK_26698188_EKUBO_FIXED_DEC: &str = "315147980928863361557753503771493662720";

    const BLOCK_26694373_EXCHANGE_RATE_WAD: u128 = 1_178_355_175_113_986_108;
    const BLOCK_26694373_EKUBO_SQRT_RAW: u128 = 38_151_038_918_317_983_575_705_441_693;
    const BLOCK_26694373_EKUBO_FIXED_DEC: &str = "315147490929457355681905441370911277056";

    fn block_26698188_pools() -> Vec<ClDepthPoolInput> {
        vec![
            ClDepthPoolInput {
                venue: String::from("univ3_100"),
                usable: true,
                orientation: Some(String::from("reth_weth")),
                protocol: None,
                tick: Some(1_556),
                tick_spacing: Some(1),
                liquidity: Some(32_424_063_113_306_559_001_106),
                sqrt_price_x96: Some(U256::from_u128(85_637_899_232_427_994_812_340_728_318)),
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
                protocol: None,
                tick: Some(1_531),
                tick_spacing: Some(10),
                liquidity: Some(37_547_080_933_288_728_225),
                sqrt_price_x96: Some(U256::from_u128(85_531_887_928_628_282_335_259_110_219)),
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
                protocol: None,
                tick: Some(-1_323),
                tick_spacing: Some(205),
                liquidity: Some(3_644_117_579_514_972_831_030),
                sqrt_price_x96: Some(U256::from_u128(74_158_673_277_967_533_755_567_048_507)),
                fee_pips: Some(20_500),
                protocol_fee: None,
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
                protocol: None,
                tick: Some(-1_533),
                tick_spacing: Some(10),
                liquidity: Some(31_192_864_407_995_508_831),
                sqrt_price_x96: Some(U256::from_u128(73_384_767_977_960_210_892_943_286_471)),
                fee_pips: Some(500),
                protocol_fee: None,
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
                protocol: None,
                tick: Some(-153_467),
                tick_spacing: Some(1_000),
                liquidity: Some(3_312_280_389_726_018_400_965),
                sqrt_price_x96: None,
                fee_pips: None,
                protocol_fee: None,
                fixed_sqrt_ratio_x128: Some(
                    U256::from_dec_str(BLOCK_26698188_EKUBO_FIXED_DEC).unwrap(),
                ),
                sqrt_ratio_raw: Some(BLOCK_26698188_EKUBO_SQRT_RAW),
                fee_u64: Some(EKUBO_ETH_RETH_FEE_U64),
                ekubo_state_word_hex: None,
                pool_id: None,
            },
        ]
    }

    fn block_26694373_pools() -> Vec<ClDepthPoolInput> {
        vec![
            ClDepthPoolInput {
                venue: String::from("univ3_100"),
                usable: true,
                orientation: Some(String::from("reth_weth")),
                protocol: None,
                tick: Some(1_556),
                tick_spacing: Some(1),
                liquidity: Some(32_424_063_113_306_559_001_106),
                sqrt_price_x96: Some(U256::from_u128(85_637_899_232_427_994_812_340_728_318)),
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
                protocol: None,
                tick: Some(1_530),
                tick_spacing: Some(10),
                liquidity: Some(37_547_080_933_288_728_225),
                sqrt_price_x96: Some(U256::from_u128(85_529_003_553_096_462_658_773_784_012)),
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
                protocol: None,
                tick: Some(-1_321),
                tick_spacing: Some(205),
                liquidity: Some(3_644_117_579_514_972_831_030),
                sqrt_price_x96: Some(U256::from_u128(74_167_827_843_546_299_488_755_410_891)),
                fee_pips: Some(20_500),
                protocol_fee: None,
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
                protocol: None,
                tick: Some(-1_521),
                tick_spacing: Some(10),
                liquidity: Some(31_192_864_407_995_508_831),
                sqrt_price_x96: Some(U256::from_u128(73_426_683_810_339_818_845_197_973_707)),
                fee_pips: Some(500),
                protocol_fee: None,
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
                protocol: None,
                tick: Some(-153_471),
                tick_spacing: Some(1_000),
                liquidity: Some(3_366_815_367_523_331_029_232),
                sqrt_price_x96: None,
                fee_pips: None,
                protocol_fee: None,
                fixed_sqrt_ratio_x128: Some(
                    U256::from_dec_str(BLOCK_26694373_EKUBO_FIXED_DEC).unwrap(),
                ),
                sqrt_ratio_raw: Some(BLOCK_26694373_EKUBO_SQRT_RAW),
                fee_u64: Some(EKUBO_ETH_RETH_FEE_U64),
                ekubo_state_word_hex: None,
                pool_id: None,
            },
        ]
    }

    #[test]
    fn block_26698188_exact_5_size_split_ladder_bit_for_bit() {
        let req = ClSplitLadderRequest {
            exchange_rate_wad: U256::from_u128(BLOCK_26698188_EXCHANGE_RATE_WAD),
            base_fee_wei: U256::from_u64(BLOCK_26698188_BASE_FEE_WEI),
            pools: block_26698188_pools(),
            probe_sizes_reth_wei: default_split_probe_sizes(),
            incremental_leg_gas: default_incremental_leg_gas(),
            max_legs: DEFAULT_MAX_LEGS,
            grid_chunks: DEFAULT_GRID_CHUNKS,
            max_tick_steps: DEFAULT_MAX_TICK_STEPS,
            tick_deltas_by_venue: None,
        };
        let resp = build_multivenue_split_ladder(&req).unwrap();
        assert!(!resp.execution_eligible);
        assert!(!resp.release_permitted);
        assert_eq!(resp.ladder.len(), 5);

        // 0.1 rETH & 1.0 rETH: single venue optimal.
        assert!(!resp.ladder[0].is_split);
        assert_eq!(
            resp.ladder[0].total_all_in_cost_wei,
            Some(U256::from_u128(116_531_559_000_344_038))
        );
        assert_eq!(resp.ladder[0].spread_bps, Some(110));

        assert!(!resp.ladder[1].is_split);
        assert_eq!(
            resp.ladder[1].total_all_in_cost_wei,
            Some(U256::from_u128(1_165_623_156_240_628_776))
        );
        assert_eq!(resp.ladder[1].spread_bps, Some(108));

        // 2.0 rETH: exact 2-leg split saving +9,123,289,213,506 wei.
        let p2 = &resp.ladder[2];
        assert!(p2.is_split);
        assert_eq!(p2.legs.len(), 2);
        assert_eq!(
            p2.savings_vs_best_single_wei,
            U256::from_u128(9_123_289_213_506)
        );
        assert_eq!(
            p2.total_all_in_cost_wei,
            Some(U256::from_u128(2_331_921_050_661_885_698))
        );
        assert_eq!(p2.spread_bps, Some(105));

        // 5.0 rETH: exact 3-leg split saving +1,373,810,844,820,164 wei.
        let p5 = &resp.ladder[3];
        assert!(p5.is_split);
        assert_eq!(p5.legs.len(), 3);
        assert_eq!(
            p5.savings_vs_best_single_wei,
            U256::from_u128(1_373_810_844_820_164)
        );
        assert_eq!(
            p5.total_all_in_cost_wei,
            Some(U256::from_u128(5_833_586_608_595_746_628))
        );
        assert_eq!(p5.spread_bps, Some(98));

        // 20.0 rETH: 3-leg rescue (best_single = None).
        let p20 = &resp.ladder[4];
        assert!(p20.feasible);
        assert!(p20.is_split);
        assert_eq!(p20.best_single_venue, None);
        assert_eq!(p20.legs.len(), 3);
        assert_eq!(
            p20.total_all_in_cost_wei,
            Some(U256::from_u128(23_419_091_140_032_830_466))
        );
        assert_eq!(p20.spread_bps, Some(62));
    }

    #[test]
    fn multitick_matches_single_tick_zero_wei_on_all_five_venues() {
        let pools = block_26694373_pools();
        let rate = U256::from_u128(BLOCK_26694373_EXCHANGE_RATE_WAD);
        for pool in &pools {
            let single = quote_pool_exact_out_eth_for_reth(
                pool,
                U256::from_u128(1_000_000_000_000_000),
                Some(rate),
            )
            .unwrap()
            .unwrap();
            let cap = single.max_in_tick_reth_wei;
            let half = cap.checked_div(U256::from_u64(2)).unwrap();
            for size in [U256::ONE, U256::from_u128(1_000_000_000_000_000), half, cap] {
                let s = quote_pool_exact_out_eth_for_reth(pool, size, Some(rate))
                    .unwrap()
                    .unwrap();
                let m = quote_pool_multitick_exact_out(
                    pool,
                    size,
                    &[],
                    DEFAULT_MAX_TICK_STEPS,
                    Some(rate),
                )
                .unwrap()
                .unwrap();
                assert!(m.fully_filled);
                assert_eq!(m.ticks_crossed, 0);
                assert_eq!(Some(m.eth_in_no_fee_wei), s.eth_in_no_fee_wei);
                assert_eq!(Some(m.eth_in_wei), s.eth_in_wei);
                assert_eq!(m.effective_cost_wad, s.effective_cost_wad);
                assert_eq!(m.marginal_effective_cost_wad, s.marginal_effective_cost_wad);
                assert_eq!(m.price_impact_bps, s.price_impact_bps);
                assert_eq!(m.spread_bps, s.spread_bps);
                assert_eq!(Some(m.final_sqrt_price), s.sqrt_price_next);
            }
        }
    }

    #[test]
    fn block_26694373_high_gas_collapses_split_and_multitick_unlocks_25_reth() {
        let pools = block_26694373_pools();
        let rate = U256::from_u128(BLOCK_26694373_EXCHANGE_RATE_WAD);

        // Low gas (0.1 Gwei): 5 rETH splits with positive savings.
        let low_opts = ClSplitOptimizeOptions {
            base_fee_wei: U256::from_u64(100_000_000),
            ..ClSplitOptimizeOptions::default()
        };
        let low_5 = optimize_multivenue_split_exact_out(
            &pools,
            U256::from_u128(5_000_000_000_000_000_000),
            rate,
            &low_opts,
        )
        .unwrap();
        assert!(low_5.is_split);
        assert!(low_5.savings_vs_best_single_wei > U256::ZERO);

        // High gas (50 Gwei): 5 rETH collapses back to single venue (incremental leg gas > swap savings).
        let high_opts = ClSplitOptimizeOptions {
            base_fee_wei: U256::from_u64(50_000_000_000),
            ..ClSplitOptimizeOptions::default()
        };
        let high_5 = optimize_multivenue_split_exact_out(
            &pools,
            U256::from_u128(5_000_000_000_000_000_000),
            rate,
            &high_opts,
        )
        .unwrap();
        assert!(high_5.feasible);
        assert!(!high_5.is_split);
        assert_eq!(high_5.legs.len(), 1);
        assert_eq!(high_5.reasons, vec![String::from("single_venue_optimal")]);

        // 25 rETH infeasible without tick deltas, unlocked with tick deltas!
        let infeasible = optimize_multivenue_split_exact_out(
            &pools,
            U256::from_u128(25_000_000_000_000_000_000),
            rate,
            &low_opts,
        )
        .unwrap();
        assert!(!infeasible.feasible);

        let ekubo_liq = pools[4].liquidity.unwrap() as i128;
        let v3_liq = pools[0].liquidity.unwrap() as i128;
        let mut deltas = BTreeMap::new();
        deltas.insert(
            String::from(EKUBO_ETH_RETH_VENUE),
            vec![
                TickLiquidityDelta::new(-156_000, ekubo_liq),
                TickLiquidityDelta::new(-155_000, 0),
                TickLiquidityDelta::new(-154_000, 0),
            ],
        );
        deltas.insert(
            String::from("univ3_100"),
            vec![
                TickLiquidityDelta::new(1_557, 0),
                TickLiquidityDelta::new(1_558, 0),
                TickLiquidityDelta::new(1_559, -v3_liq),
            ],
        );
        let unlock_opts = ClSplitOptimizeOptions {
            base_fee_wei: U256::from_u64(100_000_000),
            tick_deltas_by_venue: Some(&deltas),
            ..ClSplitOptimizeOptions::default()
        };
        let unlocked = optimize_multivenue_split_exact_out(
            &pools,
            U256::from_u128(25_000_000_000_000_000_000),
            rate,
            &unlock_opts,
        )
        .unwrap();
        assert!(unlocked.feasible);
        assert!(unlocked.is_split);
        assert!(unlocked.legs.iter().any(|l| l.ticks_crossed > 0));
    }

    #[test]
    fn hostile_inputs_and_serde_fail_closed() {
        let float_json = r#"{"exchange_rate_wad":1.5,"base_fee_wei":"1","pools":[]}"#;
        assert!(serde_json::from_str::<ClSplitLadderRequest>(float_json).is_err());

        let unknown_json = r#"{"exchange_rate_wad":"1","base_fee_wei":"1","pools":[],"extra":1}"#;
        assert!(serde_json::from_str::<ClSplitLadderRequest>(unknown_json).is_err());

        let bad_delta_unknown = r#"{"tick":10,"liquidity_net":"0","extra":1}"#;
        assert!(serde_json::from_str::<TickLiquidityDelta>(bad_delta_unknown).is_err());

        let pools = block_26694373_pools();
        let ekubo = &pools[4];
        let ekubo_liq = ekubo.liquidity.unwrap() as i128;

        // Negative liquidity after crossing fails closed.
        let err = quote_pool_multitick_exact_out(
            ekubo,
            U256::from_u128(2_000_000_000_000_000_000),
            &[TickLiquidityDelta::new(-154_000, ekubo_liq + 1)],
            DEFAULT_MAX_TICK_STEPS,
            None,
        );
        assert!(err.is_err());

        // Unsorted ticks fail closed.
        let err_unsorted = quote_pool_multitick_exact_out(
            ekubo,
            U256::from_u128(100_000_000_000_000_000),
            &[
                TickLiquidityDelta::new(-154_000, 0),
                TickLiquidityDelta::new(-155_000, 0),
            ],
            DEFAULT_MAX_TICK_STEPS,
            None,
        );
        assert!(err_unsorted.is_err());

        // Duplicate ticks fail closed.
        let err_dup = quote_pool_multitick_exact_out(
            &pools[0],
            U256::from_u128(100_000_000_000_000_000),
            &[
                TickLiquidityDelta::new(1_557, 0),
                TickLiquidityDelta::new(1_557, 0),
            ],
            DEFAULT_MAX_TICK_STEPS,
            None,
        );
        assert!(err_dup.is_err());

        // Bad tick spacing fails closed.
        let err_spacing = quote_pool_multitick_exact_out(
            &pools[3],
            U256::from_u128(10_000_000_000_000_000),
            &[TickLiquidityDelta::new(-1_525, 0)],
            DEFAULT_MAX_TICK_STEPS,
            None,
        );
        assert!(err_spacing.is_err());
    }

    #[test]
    fn knuth_u512_div_rem_fast_matches_reference_bitwise_division() {
        use crate::u256_math::div_rem_u512;

        // Deterministic PRNG (SplitMix64) covering single-limb, multi-limb, shift=0, shift>0,
        // qhat-overestimate, and add-back edge cases.
        let mut seed: u64 = 0x9e37_79b9_7f4a_7c15;
        let mut next_u64 = || -> u64 {
            seed = seed.wrapping_add(0x9e37_79b9_7f4a_7c15);
            let mut z = seed;
            z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
            z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
            z ^ (z >> 31)
        };

        let explicit_pairs = [
            (U512::ZERO, U512::ONE),
            (U512::ONE, U512::ZERO),
            (U512::MAX, U512::MAX),
            (U512::MAX, U512::ONE),
            (U512::MAX, U512::from_u64(u64::MAX)),
            (U512::MAX, U512::from_u128(u128::MAX)),
            // Knuth D6 add-back trigger pattern in base 2^32:
            (
                U512([
                    0,
                    0xFFFF_FFFE_FFFF_FFFF,
                    0x7FFF_FFFF_FFFF_FFFF,
                    0,
                    0,
                    0,
                    0,
                    0,
                ]),
                U512([
                    0xFFFF_FFFF_FFFF_FFFF,
                    0x8000_0000_0000_0000,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                ]),
            ),
            (
                U512([
                    0x0000_0000_0000_0000,
                    0xFFFF_FFFF_FFFF_FFFE,
                    0x7FFF_FFFF_FFFF_FFFF,
                    0x7FFF_FFFF_FFFF_FFFF,
                    0,
                    0,
                    0,
                    0,
                ]),
                U512([
                    0xFFFF_FFFF_FFFF_FFFF,
                    0xFFFF_FFFF_FFFF_FFFF,
                    0x8000_0000_0000_0000,
                    0,
                    0,
                    0,
                    0,
                    0,
                ]),
            ),
        ];
        for (a, b) in explicit_pairs {
            assert_eq!(u512_div_rem_fast(a, b), div_rem_u512(a, b));
        }

        for _ in 0..500 {
            let n_limbs = (next_u64() as usize % 8) + 1;
            let d_limbs = (next_u64() as usize % n_limbs) + 1;
            let mut a = [0u64; 8];
            let mut b = [0u64; 8];
            for item in a.iter_mut().take(n_limbs) {
                *item = next_u64();
            }
            for item in b.iter_mut().take(d_limbs) {
                *item = next_u64();
            }
            if b.iter().all(|&x| x == 0) {
                b[0] = 1;
            }
            let num = U512(a);
            let den = U512(b);
            assert_eq!(u512_div_rem_fast(num, den), div_rem_u512(num, den));
        }
    }

    fn block_26701700_pools(with_protocol_fee: bool) -> Vec<ClDepthPoolInput> {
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
                protocol_fee: if with_protocol_fee {
                    Some(4_097_000)
                } else {
                    None
                },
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
                protocol_fee: if with_protocol_fee {
                    Some(512_125)
                } else {
                    None
                },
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
                    U256::from_dec_str("314407131969620132676481290300135833600").unwrap(),
                ),
                sqrt_ratio_raw: Some(38_107_944_355_029_531_064_202_071_734),
                fee_u64: Some(EKUBO_ETH_RETH_FEE_U64),
                ekubo_state_word_hex: None,
                pool_id: None,
            },
        ]
    }

    fn block_26701700_tick_deltas() -> BTreeMap<String, Vec<TickLiquidityDelta>> {
        let mut map = BTreeMap::new();
        map.insert(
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
        );
        map.insert(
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
        );
        map.insert(
            String::from("univ3_500"),
            vec![
                TickLiquidityDelta::new(1_590, 145_184_812_197_075_760_684),
                TickLiquidityDelta::new(1_690, -145_184_812_197_075_760_684),
                TickLiquidityDelta::new(1_930, -30_746_583_760_054_322_625),
                TickLiquidityDelta::new(2_870, -6_787_419_675_110_510_402),
            ],
        );
        map.insert(
            String::from("univ4_eth_reth_c1acf514"),
            vec![TickLiquidityDelta::new(
                -1_435,
                3_644_117_579_514_972_831_030,
            )],
        );
        map.insert(
            String::from("univ4_eth_reth_e8cd99d0"),
            vec![
                TickLiquidityDelta::new(-3_570, 12_090_889_806_664_868_265),
                TickLiquidityDelta::new(-1_830, 410_327_087_092_509_836),
                TickLiquidityDelta::new(-1_660, 163_592_797_958_517_122),
            ],
        );
        map
    }

    #[test]
    fn block_26701700_protocol_fee_multitick_and_batched_ladder_exact_parity() {
        let rate = U256::from_u128(1_178_421_092_960_049_621);
        let base_fee = U256::from_u64(180_903_106);
        let pools_pf = block_26701700_pools(true);
        let deltas = block_26701700_tick_deltas();

        // Exact 0-wei EVM match on UniV4 c1acf514 with lp_fee=20500, protocol_fee=4097000 -> 21480.
        let c1_quote = quote_pool_multitick_exact_out(
            &pools_pf[2],
            U256::from_u128(5_084_749_900_694_520_684),
            &deltas["univ4_eth_reth_c1acf514"],
            DEFAULT_MAX_TICK_STEPS,
            Some(rate),
        )
        .unwrap()
        .unwrap();
        assert!(c1_quote.fully_filled);
        assert_eq!(c1_quote.ticks_crossed, 0);
        assert_eq!(
            c1_quote.eth_in_wei,
            U256::from_u128(5_967_336_322_398_841_549)
        );

        // 7-size batched ladder matches per-size optimize_multivenue_split_exact_out bit-for-bit!
        let probe_sizes = vec![
            U256::from_u128(100_000_000_000_000_000),
            U256::from_u128(1_000_000_000_000_000_000),
            U256::from_u128(2_000_000_000_000_000_000),
            U256::from_u128(5_000_000_000_000_000_000),
            U256::from_u128(10_000_000_000_000_000_000),
            U256::from_u128(20_000_000_000_000_000_000),
            U256::from_u128(50_000_000_000_000_000_000),
        ];
        for with_pf in [false, true] {
            let pools = block_26701700_pools(with_pf);
            let req = ClSplitLadderRequest {
                exchange_rate_wad: rate,
                base_fee_wei: base_fee,
                pools: pools.clone(),
                probe_sizes_reth_wei: probe_sizes.clone(),
                incremental_leg_gas: U256::from_u64(48_500),
                max_legs: DEFAULT_MAX_LEGS,
                grid_chunks: DEFAULT_GRID_CHUNKS,
                max_tick_steps: DEFAULT_MAX_TICK_STEPS,
                tick_deltas_by_venue: Some(deltas.clone()),
            };
            let batched = optimize_cl_split_ladder(&req).unwrap();
            assert!(!batched.execution_eligible);
            assert!(!batched.release_permitted);
            assert_eq!(batched.ladder.len(), 7);

            let opts = ClSplitOptimizeOptions {
                base_fee_wei: base_fee,
                incremental_leg_gas: U256::from_u64(48_500),
                max_legs: DEFAULT_MAX_LEGS,
                tick_deltas_by_venue: Some(&deltas),
                grid_chunks: DEFAULT_GRID_CHUNKS,
                max_tick_steps: DEFAULT_MAX_TICK_STEPS,
            };
            for (idx, &size) in probe_sizes.iter().enumerate() {
                let single =
                    optimize_multivenue_split_exact_out(&pools, size, rate, &opts).unwrap();
                assert_eq!(batched.ladder[idx], single, "mismatch at size index {idx}");
            }
            // 20 rETH and 50 rETH are rescued via 3-leg splits across the 24-tick orderbook!
            assert!(batched.ladder[5].feasible && batched.ladder[5].is_split);
            assert_eq!(batched.ladder[5].legs.len(), 3);
            assert!(batched.ladder[6].feasible && batched.ladder[6].is_split);
            assert_eq!(batched.ladder[6].legs.len(), 3);
        }

        // Fail-closed: > 32 probe sizes rejected.
        let too_many_req = ClSplitLadderRequest {
            exchange_rate_wad: rate,
            base_fee_wei: base_fee,
            pools: pools_pf.clone(),
            probe_sizes_reth_wei: vec![U256::from_u64(1_000); MAX_SPLIT_LADDER_PROBE_SIZES + 1],
            incremental_leg_gas: default_incremental_leg_gas(),
            max_legs: DEFAULT_MAX_LEGS,
            grid_chunks: DEFAULT_GRID_CHUNKS,
            max_tick_steps: DEFAULT_MAX_TICK_STEPS,
            tick_deltas_by_venue: None,
        };
        assert!(optimize_cl_split_ladder(&too_many_req).is_err());

        // Fail-closed: directional protocol_fee > 1000 rejected in multi-tick ladder.
        let mut bad_pf_pools = pools_pf;
        bad_pf_pools[2].protocol_fee = Some(1_001);
        let bad_pf_req = ClSplitLadderRequest {
            exchange_rate_wad: rate,
            base_fee_wei: base_fee,
            pools: bad_pf_pools,
            probe_sizes_reth_wei: vec![U256::from_u128(100_000_000_000_000_000)],
            incremental_leg_gas: default_incremental_leg_gas(),
            max_legs: DEFAULT_MAX_LEGS,
            grid_chunks: DEFAULT_GRID_CHUNKS,
            max_tick_steps: DEFAULT_MAX_TICK_STEPS,
            tick_deltas_by_venue: None,
        };
        assert!(optimize_cl_split_ladder(&bad_pf_req).is_err());
    }
}
