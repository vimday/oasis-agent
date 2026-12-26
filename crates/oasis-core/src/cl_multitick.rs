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

/// Exact `floor((2^128 - 1) / d) - 2^64` for normalized `d` (`d >= 1 << 63`).
///
/// Pure integer Newton-Raphson with 1 hardware 64-bit division and zero floats.
#[inline(always)]
const fn reciprocal_2by1(d: u64) -> u64 {
    debug_assert!(d >= (1u64 << 63));
    let d32 = (d >> 32) + 1;
    let v0 = u64::MAX / d32;
    let d128 = d as u128;
    let x0 = (v0 as u128) << 32;
    let r0 = u128::MAX - x0 * d128;
    let corr1 = ((r0 >> 64) * (v0 as u128)) >> 32;
    let x1 = x0 + corr1;
    let r1 = u128::MAX - x1 * d128;
    let corr2 = ((r1 >> 62) * (v0 as u128)) >> 34;
    let mut x = x1 + corr2;
    let r2 = u128::MAX - x * d128;
    if r2 >= d128 {
        x += 1;
    }
    debug_assert!(u128::MAX - x * d128 < d128);
    (x - (1u128 << 64)) as u64
}

/// Möller-Granlund Algorithm 4: exact `(q, r)` for `((u1 << 64) | u0) / d`
/// where `u1 < d`, `d >= 1 << 63`, and `v = reciprocal_2by1(d)`. Zero divisions.
#[inline(always)]
const fn div2by1(u1: u64, u0: u64, d: u64, v: u64) -> (u64, u64) {
    debug_assert!(d >= (1u64 << 63) && u1 < d);
    let q_wide = (v as u128) * (u1 as u128) + (((u1 as u128) << 64) | (u0 as u128));
    let mut q1 = ((q_wide >> 64) as u64).wrapping_add(1);
    let q0 = q_wide as u64;
    let mut r = u0.wrapping_sub(q1.wrapping_mul(d));
    if r > q0 {
        q1 = q1.wrapping_sub(1);
        r = r.wrapping_add(d);
    }
    if r >= d {
        q1 = q1.wrapping_add(1);
        r = r.wrapping_sub(d);
    }
    (q1, r)
}

/// Möller-Granlund Algorithm 6: exact `floor((2^192 - 1) / ((d1 << 64) | d0)) - 2^64`
/// for normalized `(d1, d0)` (`d1 >= 1 << 63`).
#[inline(always)]
const fn reciprocal_3by2(d1: u64, d0: u64) -> u64 {
    debug_assert!(d1 >= (1u64 << 63));
    let mut v = reciprocal_2by1(d1);
    let (mut p, c1) = d1.wrapping_mul(v).overflowing_add(d0);
    if c1 {
        v = v.wrapping_sub(1);
        if p >= d1 {
            v = v.wrapping_sub(1);
            p = p.wrapping_sub(d1);
        }
        p = p.wrapping_sub(d1);
    }
    let t = (v as u128) * (d0 as u128);
    let (p_sum, c2) = ((p as u128) << 64).overflowing_add(t);
    if c2 {
        v = v.wrapping_sub(1);
        let d_wide = ((d1 as u128) << 64) | (d0 as u128);
        if p_sum >= d_wide {
            v = v.wrapping_sub(1);
        }
    }
    v
}

/// Möller-Granlund Algorithm 5: exact `(q, r1, r0)` for `((u2 << 128) | (u1 << 64) | u0) / ((d1 << 64) | d0)`
/// where `(u2, u1) < (d1, d0)`, `d1 >= 1 << 63`, and `v = reciprocal_3by2(d1, d0)`. Zero divisions.
#[inline(always)]
const fn div3by2(u2: u64, u1: u64, u0: u64, d1: u64, d0: u64, v: u64) -> (u64, u64, u64) {
    debug_assert!(d1 >= (1u64 << 63) && (u2 < d1 || (u2 == d1 && u1 < d0)));
    let q_wide = (v as u128) * (u2 as u128) + (((u2 as u128) << 64) | (u1 as u128));
    let mut q1 = (q_wide >> 64) as u64;
    let q0 = q_wide as u64;
    let mut r1 = u1.wrapping_sub(q1.wrapping_mul(d1));
    let t = (d0 as u128) * (q1 as u128);
    let r_pair = (((r1 as u128) << 64) | (u0 as u128)).wrapping_sub(t);
    let d_pair = ((d1 as u128) << 64) | (d0 as u128);
    let mut r = r_pair.wrapping_sub(d_pair);
    q1 = q1.wrapping_add(1);
    r1 = (r >> 64) as u64;
    if r1 >= q0 {
        q1 = q1.wrapping_sub(1);
        r = r.wrapping_add(d_pair);
    }
    if r >= d_pair {
        q1 = q1.wrapping_add(1);
        r = r.wrapping_sub(d_pair);
    }
    (q1, (r >> 64) as u64, r as u64)
}

/// Exact widening 128x128 -> 256-bit multiplication (4 `u64` multiplies instead of 16).
#[inline(always)]
const fn mul_u128_limbs_to_u256(a0: u64, a1: u64, b0: u64, b1: u64) -> U256 {
    let p00 = (a0 as u128) * (b0 as u128);
    let p01 = (a0 as u128) * (b1 as u128);
    let p10 = (a1 as u128) * (b0 as u128);
    let p11 = (a1 as u128) * (b1 as u128);
    let mid1 = (p00 >> 64) + ((p01 as u64) as u128) + ((p10 as u64) as u128);
    let mid2 = (mid1 >> 64) + (p01 >> 64) + (p10 >> 64) + ((p11 as u64) as u128);
    let hi = (mid2 >> 64) + (p11 >> 64);
    U256([p00 as u64, mid1 as u64, mid2 as u64, hi as u64])
}

/// Exact widening 256x256 -> 512-bit multiplication with 128x128 fast path.
#[inline(always)]
const fn mul_u256_to_u512_fast(a: U256, b: U256) -> U512 {
    if a.0[2] == 0 && a.0[3] == 0 && b.0[2] == 0 && b.0[3] == 0 {
        return mul_u128_limbs_to_u256(a.0[0], a.0[1], b.0[0], b.0[1]).to_u512();
    }
    mul_u256_to_u512(a, b)
}

/// Inlined `U256::checked_add` (avoids cross-module out-of-line calls in hot loops).
#[inline(always)]
const fn u256_checked_add(a: U256, b: U256) -> Option<U256> {
    if (a.0[2] | a.0[3] | b.0[2] | b.0[3]) == 0 {
        let a128 = (a.0[0] as u128) | ((a.0[1] as u128) << 64);
        let b128 = (b.0[0] as u128) | ((b.0[1] as u128) << 64);
        let (sum, carry) = a128.overflowing_add(b128);
        return Some(U256([sum as u64, (sum >> 64) as u64, carry as u64, 0]));
    }
    let (s0, c0) = a.0[0].overflowing_add(b.0[0]);
    let (s1a, c1a) = a.0[1].overflowing_add(b.0[1]);
    let (s1, c1b) = s1a.overflowing_add(c0 as u64);
    let c1 = c1a || c1b;
    let (s2a, c2a) = a.0[2].overflowing_add(b.0[2]);
    let (s2, c2b) = s2a.overflowing_add(c1 as u64);
    let c2 = c2a || c2b;
    let (s3a, c3a) = a.0[3].overflowing_add(b.0[3]);
    let (s3, c3b) = s3a.overflowing_add(c2 as u64);
    if c3a || c3b {
        None
    } else {
        Some(U256([s0, s1, s2, s3]))
    }
}

/// Inlined `U256::checked_sub` (avoids cross-module out-of-line calls in hot loops).
#[inline(always)]
const fn u256_checked_sub(a: U256, b: U256) -> Option<U256> {
    if (a.0[2] | a.0[3] | b.0[2] | b.0[3]) == 0 {
        let a128 = (a.0[0] as u128) | ((a.0[1] as u128) << 64);
        let b128 = (b.0[0] as u128) | ((b.0[1] as u128) << 64);
        let (diff, borrow) = a128.overflowing_sub(b128);
        if borrow {
            return None;
        }
        return Some(U256([diff as u64, (diff >> 64) as u64, 0, 0]));
    }
    let (d0, b0) = a.0[0].overflowing_sub(b.0[0]);
    let (d1a, b1a) = a.0[1].overflowing_sub(b.0[1]);
    let (d1, b1b) = d1a.overflowing_sub(b0 as u64);
    let b1 = b1a || b1b;
    let (d2a, b2a) = a.0[2].overflowing_sub(b.0[2]);
    let (d2, b2b) = d2a.overflowing_sub(b1 as u64);
    let b2 = b2a || b2b;
    let (d3a, b3a) = a.0[3].overflowing_sub(b.0[3]);
    let (d3, b3b) = d3a.overflowing_sub(b2 as u64);
    if b3a || b3b {
        None
    } else {
        Some(U256([d0, d1, d2, d3]))
    }
}

#[inline(always)]
const fn u256_lt(a: U256, b: U256) -> bool {
    if a.0[3] != b.0[3] {
        return a.0[3] < b.0[3];
    }
    if a.0[2] != b.0[2] {
        return a.0[2] < b.0[2];
    }
    if a.0[1] != b.0[1] {
        return a.0[1] < b.0[1];
    }
    a.0[0] < b.0[0]
}

#[inline(always)]
const fn u256_le(a: U256, b: U256) -> bool {
    !u256_lt(b, a)
}

#[inline(always)]
const fn u256_gt(a: U256, b: U256) -> bool {
    u256_lt(b, a)
}

/// Register-only exact `ceil((r0 << 192 | r1 << 256) / [d0, d1, d2])` when `d2 != 0`
/// and quotient fits in `u64` (UniV4 hot path: zero arrays, zero `bzero`, zero bounds checks).
#[inline(always)]
fn ceil_div_shl192_by_3limb(r0: u64, r1: u64, d0: u64, d1: u64, d2: u64) -> Option<U256> {
    debug_assert!(d2 != 0);
    let shift = d2.leading_zeros();
    let (v0, v1, v2, u3, u4, u5) = if shift == 0 {
        (d0, d1, d2, r0, r1, 0u64)
    } else {
        let rshift = 64 - shift;
        (
            d0 << shift,
            (d1 << shift) | (d0 >> rshift),
            (d2 << shift) | (d1 >> rshift),
            r0 << shift,
            (r1 << shift) | (r0 >> rshift),
            r1 >> rshift,
        )
    };
    if u5 == 0 && u4 == 0 && u3 < v2 {
        let v_recip = reciprocal_2by1(v2);
        let (mut qhat, rhat_u64) = div2by1(u3, 0, v2, v_recip);
        let mut rhat = u128::from(rhat_u64);
        while rhat < (1u128 << 64) && u128::from(qhat) * u128::from(v1) > (rhat << 64) {
            qhat -= 1;
            rhat += u128::from(v2);
        }
        let q128 = u128::from(qhat);
        let m0 = q128 * u128::from(v0);
        let m1 = q128 * u128::from(v1) + (m0 >> 64);
        let m2 = q128 * u128::from(v2) + (m1 >> 64);
        let p0 = m0 as u64;
        let p1 = m1 as u64;
        let p2 = m2 as u64;
        let p3 = (m2 >> 64) as u64;
        if p3 > u3 || (p3 == u3 && (p2 | p1 | p0) != 0) {
            let exact = p0 == v0 && p1 == v1 && p2 == v2 && p3 == u3;
            return Some(U256::from_u64(if exact { qhat - 1 } else { qhat }));
        }
        let exact = p3 == u3 && (p2 | p1 | p0) == 0;
        return if exact {
            Some(U256::from_u64(qhat))
        } else {
            u256_checked_add(U256::from_u64(qhat), U256::ONE)
        };
    }
    u512_ceil_div_u256(
        U512([0, 0, 0, r0, r1, 0, 0, 0]),
        U512([d0, d1, d2, 0, 0, 0, 0, 0]),
    )
}

/// Register-only exact `ceil((r0 << 256 | r1 << 320) / [d0, d1, d2, d3])` when `d3 != 0`
/// and quotient fits in `u64` (Ekubo hot path: zero arrays, zero `bzero`, zero bounds checks).
#[inline(always)]
fn ceil_div_shl256_by_4limb(r0: u64, r1: u64, d0: u64, d1: u64, d2: u64, d3: u64) -> Option<U256> {
    debug_assert!(d3 != 0);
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
            u256_checked_add(U256::from_u64(qhat), U256::ONE)
        };
    }
    u512_ceil_div_u256(
        U512([0, 0, 0, 0, r0, r1, 0, 0]),
        U512([d0, d1, d2, d3, 0, 0, 0, 0]),
    )
}

/// Register-only exact `ceil(a[0..5] / d[0..3])` for UniV3 `!is_down` `next_p` (5-limb / 3-limb -> 2-limb quotient).
/// Zero stack arrays, zero `bzero`, zero bounds checks!
#[inline(always)]
fn ceil_div_5limb_by_3limb_u256(a: [u64; 5], d: [u64; 3]) -> Option<U256> {
    debug_assert!(d[2] != 0);
    let shift = d[2].leading_zeros();
    let (v0, v1, v2, mut u0, mut u1, mut u2, mut u3, mut u4, mut u5) = if shift == 0 {
        (d[0], d[1], d[2], a[0], a[1], a[2], a[3], a[4], 0u64)
    } else {
        let rs = 64 - shift;
        (
            d[0] << shift,
            (d[1] << shift) | (d[0] >> rs),
            (d[2] << shift) | (d[1] >> rs),
            a[0] << shift,
            (a[1] << shift) | (a[0] >> rs),
            (a[2] << shift) | (a[1] >> rs),
            (a[3] << shift) | (a[2] >> rs),
            (a[4] << shift) | (a[3] >> rs),
            a[4] >> rs,
        )
    };
    let v_recip = reciprocal_2by1(v2);

    // Helper step for one Knuth D digit over 4 registers (w0, w1, w2, w3) -= qhat * v.
    #[inline(always)]
    fn knuth_step_3(
        w0: &mut u64,
        w1: &mut u64,
        w2: &mut u64,
        w3: &mut u64,
        v: [u64; 3],
        v_recip: u64,
    ) -> u64 {
        let [v0, v1, v2] = v;
        let (mut qhat, mut rhat) = if *w3 >= v2 {
            (u64::MAX, u128::from(*w2) + u128::from(v2))
        } else {
            let (qh, rh) = div2by1(*w3, *w2, v2, v_recip);
            (qh, u128::from(rh))
        };
        let u_n2 = u128::from(*w1);
        while rhat < (1u128 << 64) && u128::from(qhat) * u128::from(v1) > ((rhat << 64) | u_n2) {
            qhat -= 1;
            rhat += u128::from(v2);
        }
        let q128 = u128::from(qhat);
        let p0 = q128 * u128::from(v0);
        let (d0, b0) = w0.overflowing_sub(p0 as u64);
        *w0 = d0;
        let p1 = q128 * u128::from(v1) + (p0 >> 64) + u128::from(b0);
        let (d1, b1) = w1.overflowing_sub(p1 as u64);
        *w1 = d1;
        let p2 = q128 * u128::from(v2) + (p1 >> 64) + u128::from(b1);
        let (d2, b2) = w2.overflowing_sub(p2 as u64);
        *w2 = d2;
        let borrow = ((p2 >> 64) + u128::from(b2)) as u64;
        let (d3, neg) = w3.overflowing_sub(borrow);
        *w3 = d3;
        if neg {
            qhat -= 1;
            let s0 = u128::from(*w0) + u128::from(v0);
            *w0 = s0 as u64;
            let s1 = u128::from(*w1) + u128::from(v1) + (s0 >> 64);
            *w1 = s1 as u64;
            let s2 = u128::from(*w2) + u128::from(v2) + (s1 >> 64);
            *w2 = s2 as u64;
            *w3 = w3.wrapping_add((s2 >> 64) as u64);
        }
        qhat
    }

    let v = [v0, v1, v2];
    let q2 = if u5 != 0 || u4 >= v2 {
        knuth_step_3(&mut u2, &mut u3, &mut u4, &mut u5, v, v_recip)
    } else {
        0
    };
    let q1 = knuth_step_3(&mut u1, &mut u2, &mut u3, &mut u4, v, v_recip);
    let q0 = knuth_step_3(&mut u0, &mut u1, &mut u2, &mut u3, v, v_recip);
    let q_u256 = U256([q0, q1, q2, 0]);
    if (u0 | u1 | u2) == 0 {
        Some(q_u256)
    } else {
        u256_checked_add(q_u256, U256::ONE)
    }
}

/// Exact `floor(x / 3)` for `U256` with fast `u128` path.
#[inline(always)]
const fn div_u256_by_3(x: U256) -> U256 {
    if x.0[2] == 0 && x.0[3] == 0 {
        let v = (x.0[0] as u128) | ((x.0[1] as u128) << 64);
        return U256::from_u128(v / 3);
    }
    let mut q = [0u64; 4];
    let mut rem: u128 = 0;
    let mut i = 4;
    while i > 0 {
        i -= 1;
        let cur = (rem << 64) | (x.0[i] as u128);
        q[i] = (cur / 3) as u64;
        rem = cur % 3;
    }
    U256(q)
}

/// Precomputed reciprocal divisor for a segment's constant `cur_liq: u128` (`> 0`).
#[derive(Clone, Copy, Debug)]
enum PrecompLiqDiv {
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

impl PrecompLiqDiv {
    #[inline]
    const fn new(cur_liq: u128) -> Self {
        debug_assert!(cur_liq > 0);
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

    /// Exact `ceil((rem << q_shift) / cur_liq)` as `Option<U256>` (returns `None` on overflow).
    #[inline(always)]
    fn ceil_div_shl(self, rem: U256, q_shift: u32) -> Option<U256> {
        if rem.is_zero() {
            return Some(U256::ZERO);
        }

        // Zero-array, pure-register fast path for `rem < 2^128` and `q_shift in {96, 128}`
        // (covers 100% of UniV4 Q96 and Ekubo Q128 hot-path calls).
        if (rem.0[2] | rem.0[3]) == 0 && (q_shift == 96 || q_shift == 128) {
            let r0 = rem.0[0];
            let r1 = rem.0[1];
            match self {
                Self::U64 {
                    shift,
                    d_norm,
                    v_recip,
                } => {
                    if q_shift == 96 {
                        let a1 = r0 << 32;
                        let a2 = (r0 >> 32) | (r1 << 32);
                        let a3 = r1 >> 32;
                        let (u4, u3, u2, u1) = if shift == 0 {
                            (0u64, a3, a2, a1)
                        } else {
                            let rs = 64 - shift;
                            (
                                a3 >> rs,
                                (a3 << shift) | (a2 >> rs),
                                (a2 << shift) | (a1 >> rs),
                                a1 << shift,
                            )
                        };
                        // a3 < 2^32 => u4 < 2^31 < 2^63 <= d_norm always.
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
                        let (q1, r) = if r == 0 && u1 < d_norm {
                            (0, u1)
                        } else {
                            div2by1(r, u1, d_norm, v_recip)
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
                            u256_checked_add(q, U256::ONE)
                        };
                    }
                    // q_shift == 128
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
                            u256_checked_add(q, U256::ONE)
                        };
                    }
                }
                Self::U128 {
                    shift,
                    d1,
                    d0,
                    v_recip,
                } => {
                    if q_shift == 96 {
                        let a1 = r0 << 32;
                        let a2 = (r0 >> 32) | (r1 << 32);
                        let a3 = r1 >> 32;
                        let (u4, u3, u2, u1) = if shift == 0 {
                            (0u64, a3, a2, a1)
                        } else {
                            let rs = 64 - shift;
                            (
                                a3 >> rs,
                                (a3 << shift) | (a2 >> rs),
                                (a2 << shift) | (a1 >> rs),
                                a1 << shift,
                            )
                        };
                        // a3 < 2^32 => u4 < 2^31 < 2^63 <= d1 always.
                        let (q2, rem1, rem0) = if u4 == 0 && (u3 < d1 || (u3 == d1 && u2 < d0)) {
                            (0, u3, u2)
                        } else {
                            div3by2(u4, u3, u2, d1, d0, v_recip)
                        };
                        let (q1, rem1, rem0) =
                            if rem1 == 0 && (rem0 < d1 || (rem0 == d1 && u1 < d0)) {
                                (0, rem0, u1)
                            } else {
                                div3by2(rem1, rem0, u1, d1, d0, v_recip)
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
                            u256_checked_add(q, U256::ONE)
                        };
                    }
                    // q_shift == 128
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
                            u256_checked_add(q, U256::ONE)
                        };
                    }
                }
            }
        }

        // Build shifted numerator `rem << q_shift` in up to 6 active u64 limbs (q_shift is 96 or 128).
        let num = if q_shift == 96 && rem.0[2] == 0 && rem.0[3] == 0 {
            let r0 = rem.0[0];
            let r1 = rem.0[1];
            U512([0, r0 << 32, (r0 >> 32) | (r1 << 32), r1 >> 32, 0, 0, 0, 0])
        } else if q_shift == 128 && rem.0[2] == 0 && rem.0[3] == 0 {
            U512([0, 0, rem.0[0], rem.0[1], 0, 0, 0, 0])
        } else {
            rem.to_u512().checked_shl(q_shift)?
        };

        let mut top = 8usize;
        while top > 0 && num.0[top - 1] == 0 {
            top -= 1;
        }
        debug_assert!(top >= 1);

        match self {
            Self::U64 {
                shift,
                d_norm,
                v_recip,
            } => {
                let mut u = [0u64; 9];
                if shift == 0 {
                    u[..top].copy_from_slice(&num.0[..top]);
                } else {
                    let rshift = 64 - shift;
                    u[top] = num.0[top - 1] >> rshift;
                    for i in (1..top).rev() {
                        u[i] = (num.0[i] << shift) | (num.0[i - 1] >> rshift);
                    }
                    u[0] = num.0[0] << shift;
                }
                let mut r = u[top];
                let mut q = [0u64; 8];
                for i in (0..top).rev() {
                    let (qi, ri) = div2by1(r, u[i], d_norm, v_recip);
                    q[i] = qi;
                    r = ri;
                }
                if q[4] != 0 || q[5] != 0 || q[6] != 0 || q[7] != 0 {
                    return None;
                }
                let q_u256 = U256([q[0], q[1], q[2], q[3]]);
                if r == 0 {
                    Some(q_u256)
                } else {
                    q_u256.checked_add(U256::ONE)
                }
            }
            Self::U128 {
                shift,
                d1,
                d0,
                v_recip,
            } => {
                let mut u = [0u64; 9];
                let u_len = if shift == 0 {
                    u[..top].copy_from_slice(&num.0[..top]);
                    top
                } else {
                    let rshift = 64 - shift;
                    let carry = num.0[top - 1] >> rshift;
                    u[top] = carry;
                    for i in (1..top).rev() {
                        u[i] = (num.0[i] << shift) | (num.0[i - 1] >> rshift);
                    }
                    u[0] = num.0[0] << shift;
                    if carry != 0 { top + 1 } else { top }
                };
                if u_len < 2 {
                    return Some(U256::ONE);
                }
                let mut r1: u64 = 0;
                let mut r0: u64 = u[u_len - 1];
                let mut q = [0u64; 8];
                for i in (0..(u_len - 1)).rev() {
                    let (qi, nr1, nr0) = if r1 < d1 || (r1 == d1 && r0 < d0) {
                        div3by2(r1, r0, u[i], d1, d0, v_recip)
                    } else {
                        // Since r0 was < 2^64 and initial r1 == 0, after loop invariants
                        // (r1, r0) < (d1, d0) always holds; keep defensive fallback.
                        let (q_fb, rem_fb) = u512_div_rem_fast(
                            num,
                            U512::from_u128((u128::from(d1) << 64 | u128::from(d0)) >> shift),
                        )?;
                        let q_u = q_fb.to_u256()?;
                        return if rem_fb.is_zero() {
                            Some(q_u)
                        } else {
                            q_u.checked_add(U256::ONE)
                        };
                    };
                    q[i] = qi;
                    r1 = nr1;
                    r0 = nr0;
                }
                if q[4] != 0 || q[5] != 0 || q[6] != 0 || q[7] != 0 {
                    return None;
                }
                let q_u256 = U256([q[0], q[1], q[2], q[3]]);
                if r1 == 0 && r0 == 0 {
                    Some(q_u256)
                } else {
                    q_u256.checked_add(U256::ONE)
                }
            }
        }
    }
}

/// Precomputed exact fee ceiling divider `ceil(no_fee * fee_denom / (fee_denom - fee_num))`.
#[derive(Clone, Copy, Debug)]
enum PrecompFeeDiv {
    ZeroFee,
    /// Ekubo: `fee_denom == 2^64`, `1 <= fee_comp <= u64::MAX`.
    Shift64ByU64 {
        shift: u32,
        d_norm: u64,
        v_recip: u64,
    },
    /// UniV3/UniV4: `fee_denom <= u64::MAX`, `1 <= fee_comp <= u64::MAX`.
    MulU64ByU64 {
        fee_denom: u64,
        shift: u32,
        d_norm: u64,
        v_recip: u64,
    },
    General {
        fee_denom: u128,
        fee_comp: u128,
    },
}

impl PrecompFeeDiv {
    #[inline]
    const fn new(fee_num: u128, fee_denom: u128) -> Self {
        let fee_comp = fee_denom - fee_num;
        if fee_num == 0 {
            return Self::ZeroFee;
        }
        if fee_denom == Q64 && fee_comp <= u64::MAX as u128 {
            let d = fee_comp as u64;
            let shift = d.leading_zeros();
            let d_norm = d << shift;
            return Self::Shift64ByU64 {
                shift,
                d_norm,
                v_recip: reciprocal_2by1(d_norm),
            };
        }
        if fee_denom <= u64::MAX as u128 && fee_comp <= u64::MAX as u128 {
            let d = fee_comp as u64;
            let shift = d.leading_zeros();
            let d_norm = d << shift;
            return Self::MulU64ByU64 {
                fee_denom: fee_denom as u64,
                shift,
                d_norm,
                v_recip: reciprocal_2by1(d_norm),
            };
        }
        Self::General {
            fee_denom,
            fee_comp,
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
                // Numerator is `no_fee << 64`, divided by `d_norm >> shift` (i.e. `(no_fee << (64 + shift)) / d_norm`).
                if no_fee.0[2] == 0 && no_fee.0[3] == 0 {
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
            Self::MulU64ByU64 {
                fee_denom,
                shift,
                d_norm,
                v_recip,
            } => {
                if no_fee.0[2] == 0 && no_fee.0[3] == 0 {
                    let fd = u128::from(fee_denom);
                    let p0 = u128::from(no_fee.0[0]) * fd;
                    let p1 = u128::from(no_fee.0[1]) * fd + (p0 >> 64);
                    let l0 = p0 as u64;
                    let l1 = p1 as u64;
                    let l2 = (p1 >> 64) as u64;
                    if shift == 0 {
                        let (q2, r2) = if l2 == 0 {
                            (0, 0)
                        } else {
                            div2by1(0, l2, d_norm, v_recip)
                        };
                        let (q1, r1) = div2by1(r2, l1, d_norm, v_recip);
                        let (q0, r0) = div2by1(r1, l0, d_norm, v_recip);
                        let res = U256([q0, q1, q2, 0]);
                        return if r0 == 0 {
                            Some(res)
                        } else {
                            res.checked_add(U256::ONE)
                        };
                    }
                    let rshift = 64 - shift;
                    let u3 = l2 >> rshift;
                    let u2 = (l2 << shift) | (l1 >> rshift);
                    let u1 = (l1 << shift) | (l0 >> rshift);
                    let u0 = l0 << shift;
                    let (q2, r2) = if u3 == 0 && u2 < d_norm {
                        (0, u2)
                    } else {
                        div2by1(u3, u2, d_norm, v_recip)
                    };
                    let (q1, r1) = if r2 == 0 && u1 < d_norm {
                        (0, u1)
                    } else {
                        div2by1(r2, u1, d_norm, v_recip)
                    };
                    let (q0, r0) = div2by1(r1, u0, d_norm, v_recip);
                    let res = U256([q0, q1, q2, 0]);
                    return if r0 == 0 {
                        Some(res)
                    } else {
                        u256_checked_add(res, U256::ONE)
                    };
                }
                let fee_comp = u128::from(d_norm >> shift);
                mul_div_up_fast(no_fee, U256::from_u64(fee_denom), U256::from_u128(fee_comp))
            }
            Self::General {
                fee_denom,
                fee_comp,
            } => fee_ceil_div_fast(no_fee, fee_denom, fee_comp),
        }
    }
}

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

/// Core base-`2^64` Knuth Algorithm D with Möller-Granlund `reciprocal_2by1` + `div2by1`.
///
/// Returns `(quotient, remainder_is_nonzero)` without unnormalizing the remainder when
/// `compute_remainder == false`, or full `(quotient, remainder)` when `compute_remainder == true`.
/// Bit-for-bit identical to `crate::u256_math::div_rem_u512`.
#[inline]
fn u512_div_core(
    numerator: U512,
    divisor: U512,
    compute_remainder: bool,
) -> Option<(U512, U512, bool)> {
    let mut n = 8usize;
    while n > 0 && divisor.0[n - 1] == 0 {
        n -= 1;
    }
    if n == 0 {
        return None;
    }
    let mut m_plus_n = 8usize;
    while m_plus_n > 0 && numerator.0[m_plus_n - 1] == 0 {
        m_plus_n -= 1;
    }
    if m_plus_n == 0 {
        return Some((U512::ZERO, U512::ZERO, false));
    }
    if m_plus_n < n || (m_plus_n == n && numerator < divisor) {
        return Some((U512::ZERO, numerator, true));
    }

    // Fast path 1: single u64 divisor (uses reciprocal_2by1 + div2by1, zero inner-loop divisions).
    if n == 1 {
        let d0 = divisor.0[0];
        if m_plus_n == 1 {
            let q0 = numerator.0[0] / d0;
            let r0 = numerator.0[0] % d0;
            return Some((U512::from_u64(q0), U512::from_u64(r0), r0 != 0));
        }
        let shift = d0.leading_zeros();
        let d_norm = d0 << shift;
        let v_recip = reciprocal_2by1(d_norm);
        let mut u = [0u64; 9];
        if shift == 0 {
            u[..m_plus_n].copy_from_slice(&numerator.0[..m_plus_n]);
        } else {
            let rshift = 64 - shift;
            u[m_plus_n] = numerator.0[m_plus_n - 1] >> rshift;
            for i in (1..m_plus_n).rev() {
                u[i] = (numerator.0[i] << shift) | (numerator.0[i - 1] >> rshift);
            }
            u[0] = numerator.0[0] << shift;
        }
        let mut r = u[m_plus_n];
        let mut q = [0u64; 8];
        for i in (0..m_plus_n).rev() {
            let (qi, ri) = div2by1(r, u[i], d_norm, v_recip);
            q[i] = qi;
            r = ri;
        }
        let rem_val = if compute_remainder {
            U512::from_u64(r >> shift)
        } else {
            U512::ZERO
        };
        return Some((U512(q), rem_val, r != 0));
    }

    // General case: base-2^64 Knuth Algorithm D (n >= 2, m = m_plus_n - n).
    let m = m_plus_n - n;
    let shift = divisor.0[n - 1].leading_zeros();
    let mut v = [0u64; 8];
    let mut u = [0u64; 9];
    if shift == 0 {
        v[..n].copy_from_slice(&divisor.0[..n]);
        u[..m_plus_n].copy_from_slice(&numerator.0[..m_plus_n]);
    } else {
        let rshift = 64 - shift;
        for i in (1..n).rev() {
            v[i] = (divisor.0[i] << shift) | (divisor.0[i - 1] >> rshift);
        }
        v[0] = divisor.0[0] << shift;

        u[m_plus_n] = numerator.0[m_plus_n - 1] >> rshift;
        for i in (1..m_plus_n).rev() {
            u[i] = (numerator.0[i] << shift) | (numerator.0[i - 1] >> rshift);
        }
        u[0] = numerator.0[0] << shift;
    }

    let v_top = v[n - 1];
    let v_next = v[n - 2];
    let v_recip = reciprocal_2by1(v_top);
    let mut q = [0u64; 8];

    for j in (0..=m).rev() {
        let u_hi = u[j + n];
        let u_lo = u[j + n - 1];
        let (mut qhat, mut rhat) = if u_hi >= v_top {
            (u64::MAX, u128::from(u_lo) + u128::from(v_top))
        } else {
            let (qh, rh) = div2by1(u_hi, u_lo, v_top, v_recip);
            (qh, u128::from(rh))
        };

        let u_n2 = u128::from(u[j + n - 2]);
        while rhat < (1u128 << 64) && u128::from(qhat) * u128::from(v_next) > ((rhat << 64) | u_n2)
        {
            qhat -= 1;
            rhat += u128::from(v_top);
        }

        // D4: Multiply and subtract u[j..=j+n] -= qhat * v[0..n].
        let qhat_128 = u128::from(qhat);
        let mut borrow: u128 = 0;
        for i in 0..n {
            let prod = qhat_128 * u128::from(v[i]) + borrow;
            let prod_lo = prod as u64;
            let mut next_borrow = prod >> 64;
            let (diff, underflow) = u[j + i].overflowing_sub(prod_lo);
            u[j + i] = diff;
            if underflow {
                next_borrow += 1;
            }
            borrow = next_borrow;
        }
        let (top_diff, negative) = u[j + n].overflowing_sub(borrow as u64);
        u[j + n] = top_diff;

        // D5/D6: Add back if subtraction went negative (probability < 2 / 2^64).
        if negative {
            qhat -= 1;
            let mut carry: u128 = 0;
            for i in 0..n {
                let sum = u128::from(u[j + i]) + u128::from(v[i]) + carry;
                u[j + i] = sum as u64;
                carry = sum >> 64;
            }
            u[j + n] = u[j + n].wrapping_add(carry as u64);
        }

        q[j] = qhat;
    }

    let rem_nonzero = u[..n].iter().any(|&x| x != 0);
    let r_out = if compute_remainder && rem_nonzero {
        let mut r_limbs = [0u64; 8];
        if shift == 0 {
            r_limbs[..n].copy_from_slice(&u[..n]);
        } else {
            let lshift = 64 - shift;
            for i in 0..(n - 1) {
                r_limbs[i] = (u[i] >> shift) | (u[i + 1] << lshift);
            }
            r_limbs[n - 1] = u[n - 1] >> shift;
        }
        U512(r_limbs)
    } else {
        U512::ZERO
    };

    Some((U512(q), r_out, rem_nonzero))
}

/// Exact 512-bit Euclidean division using base-`2^64` Knuth Algorithm D with Möller-Granlund
/// reciprocal division. Bit-for-bit identical to `crate::u256_math::div_rem_u512`.
#[must_use]
fn u512_div_rem_fast(numerator: U512, divisor: U512) -> Option<(U512, U512)> {
    let (q, r, _) = u512_div_core(numerator, divisor, true)?;
    Some((q, r))
}

#[must_use]
fn u256_div_rem_fast(numerator: U256, divisor: U256) -> Option<(U256, U256)> {
    let (q, r, _) = u512_div_core(numerator.to_u512(), divisor.to_u512(), true)?;
    Some((
        q.to_u256()?,
        r.to_u256()
            .expect("remainder < divisor <= U256::MAX always fits U256"),
    ))
}

#[inline]
#[must_use]
fn u512_ceil_div(num: U512, den: U512) -> Option<U512> {
    let (q, _, rem_nonzero) = u512_div_core(num, den, false)?;
    if rem_nonzero {
        q.checked_add(U512::ONE)
    } else {
        Some(q)
    }
}

#[inline]
#[must_use]
fn u512_ceil_div_u256(num: U512, den: U512) -> Option<U256> {
    let (q, _, rem_nonzero) = u512_div_core(num, den, false)?;
    let q_u256 = q.to_u256()?;
    if rem_nonzero {
        q_u256.checked_add(U256::ONE)
    } else {
        Some(q_u256)
    }
}

#[inline]
#[must_use]
fn u512_floor_div(num: U512, den: U512) -> Option<U512> {
    u512_div_core(num, den, false).map(|(q, _, _)| q)
}

#[inline]
#[must_use]
fn mul_div_down_fast(a: U256, b: U256, denom: U256) -> Option<U256> {
    if denom.is_zero() {
        return None;
    }
    if let (Some(a128), Some(b128), Some(d128)) = (a.to_u128(), b.to_u128(), denom.to_u128())
        && let Some(prod) = a128.checked_mul(b128)
    {
        return Some(U256::from_u128(prod / d128));
    }
    let product = mul_u256_to_u512_fast(a, b);
    let (q, _, _) = u512_div_core(product, denom.to_u512(), false)?;
    q.to_u256()
}

#[inline]
#[must_use]
fn mul_div_up_fast(a: U256, b: U256, denom: U256) -> Option<U256> {
    if denom.is_zero() {
        return None;
    }
    if let (Some(a128), Some(b128), Some(d128)) = (a.to_u128(), b.to_u128(), denom.to_u128())
        && let Some(prod) = a128.checked_mul(b128)
    {
        return Some(U256::from_u128(prod.div_ceil(d128)));
    }
    let product = mul_u256_to_u512_fast(a, b);
    u512_ceil_div_u256(product, denom.to_u512())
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

#[inline(always)]
#[must_use]
fn u512_ceil_shr(num: U512, shift: u32) -> Option<U256> {
    if shift == 96 {
        if num.0[5] != 0 || num.0[6] != 0 || num.0[7] != 0 || (num.0[4] >> 32) != 0 {
            return None;
        }
        let q = U256([
            (num.0[1] >> 32) | (num.0[2] << 32),
            (num.0[2] >> 32) | (num.0[3] << 32),
            (num.0[3] >> 32) | (num.0[4] << 32),
            num.0[4] >> 32,
        ]);
        let has_rem = num.0[0] != 0 || (num.0[1] & 0xFFFF_FFFF) != 0;
        return if has_rem {
            q.checked_add(U256::ONE)
        } else {
            Some(q)
        };
    }
    if shift == 128 {
        if num.0[6] != 0 || num.0[7] != 0 {
            return None;
        }
        let q = U256([num.0[2], num.0[3], num.0[4], num.0[5]]);
        let has_rem = num.0[0] != 0 || num.0[1] != 0;
        return if has_rem {
            q.checked_add(U256::ONE)
        } else {
            Some(q)
        };
    }
    let q = num.checked_shr(shift)?.to_u256()?;
    let shifted_back = q.to_u512().checked_shl(shift)?;
    if shifted_back != num {
        q.checked_add(U256::ONE)
    } else {
        Some(q)
    }
}

// A fixed transaction charge divided by a few wei can exceed i64 even with
// an ordinary base fee. Keep the signed ratio exact at the split FFI boundary.
fn compute_spread_bps(exchange_rate_wad: U256, dex_cost_wad: U256) -> Result<i128, ClDepthError> {
    if exchange_rate_wad.is_zero() {
        return Err(ClDepthError::DivisionByZero("spread_bps"));
    }
    if exchange_rate_wad >= dex_cost_wad {
        let diff = exchange_rate_wad
            .checked_sub(dex_cost_wad)
            .ok_or(ClDepthError::Overflow("spread_bps_diff"))?;
        let bps = mul_div_down_fast(diff, U256::from_u64(BPS_SCALE), exchange_rate_wad)
            .ok_or(ClDepthError::Overflow("spread_bps_pos"))?;
        bps.to_u64()
            .map(i128::from)
            .ok_or(ClDepthError::Overflow("spread_bps_pos_u64"))
    } else {
        let neg_diff = dex_cost_wad
            .checked_sub(exchange_rate_wad)
            .ok_or(ClDepthError::Overflow("spread_bps_neg_diff"))?;
        let mag = mul_div_up_fast(neg_diff, U256::from_u64(BPS_SCALE), exchange_rate_wad)
            .ok_or(ClDepthError::Overflow("spread_bps_neg"))?;
        let overflow = || ClDepthError::Overflow("spread_bps_neg_i128");
        let magnitude = mag.to_u128().ok_or_else(overflow)?;
        if magnitude == i128::MIN.unsigned_abs() {
            return Ok(i128::MIN);
        }
        Ok(-i128::try_from(magnitude).map_err(|_| overflow())?)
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
    pub spread_bps: Option<i128>,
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

/// Gas units per complete route. All four totals must use the same baseline
/// (zero for full transaction gas, or a shared cost accounted for elsewhere).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ClRouteGas {
    #[serde(with = "serde_strict_u256")]
    pub single: U256,
    #[serde(with = "serde_strict_u256")]
    pub ekubo_single: U256,
    #[serde(with = "serde_strict_u256")]
    pub dual: U256,
    #[serde(with = "serde_strict_u256")]
    pub tri: U256,
}

// Only omission selects legacy pricing. Reject null and positional arrays, which
// serde would otherwise accept for an Option and a derived struct respectively.
fn deserialize_route_gas<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<ClRouteGas>, D::Error> {
    struct Visitor;
    impl<'de> de::Visitor<'de> for Visitor {
        type Value = ClRouteGas;

        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("a route_gas object")
        }

        fn visit_map<A: de::MapAccess<'de>>(self, map: A) -> Result<Self::Value, A::Error> {
            ClRouteGas::deserialize(de::value::MapAccessDeserializer::new(map))
        }
    }
    deserializer.deserialize_map(Visitor).map(Some)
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
    /// Overrides incremental_leg_gas when present. Supports up to three legs.
    #[serde(
        default,
        deserialize_with = "deserialize_route_gas",
        skip_serializing_if = "Option::is_none"
    )]
    pub route_gas: Option<ClRouteGas>,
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

/// Precompute checked wei costs once per ladder. Legacy pricing charges the
/// same incremental gas for every leg after the first and has no leg cap.
struct RouteGasWei {
    single: U256,
    ekubo_single: U256,
    dual: U256,
    tri: Option<U256>,
}

impl RouteGasWei {
    fn new(
        base_fee_wei: U256,
        incremental_leg_gas: U256,
        route_gas: Option<ClRouteGas>,
        max_legs: usize,
    ) -> Result<Self, ClDepthError> {
        let cost = |units: U256| {
            units
                .checked_mul(base_fee_wei)
                .ok_or(ClDepthError::Overflow("route_gas_wei"))
        };
        let Some(gas) = route_gas else {
            return Ok(Self {
                single: U256::ZERO,
                ekubo_single: U256::ZERO,
                dual: incremental_leg_gas
                    .checked_mul(base_fee_wei)
                    .ok_or(ClDepthError::Overflow("extra_leg_gas_wei"))?,
                tri: None,
            });
        };
        if max_legs > 3 {
            return Err(ClDepthError::InvalidInput(String::from(
                "route_gas requires max_legs <= 3",
            )));
        }
        Ok(Self {
            single: cost(gas.single)?,
            ekubo_single: cost(gas.ekubo_single)?,
            dual: cost(gas.dual)?,
            tri: Some(cost(gas.tri)?),
        })
    }

    fn single_cost(&self, protocol: Protocol) -> U256 {
        if protocol == Protocol::Ekubo {
            self.ekubo_single
        } else {
            self.single
        }
    }

    fn split_cost(&self, legs: usize) -> Result<U256, ClDepthError> {
        debug_assert!(legs >= 2);
        if let Some(tri) = self.tri {
            return match legs {
                2 => Ok(self.dual),
                3 => Ok(tri),
                _ => Err(ClDepthError::InvalidInput(String::from(
                    "unsupported route_gas leg count",
                ))),
            };
        }
        self.dual
            .checked_mul(U256::from_u64((legs - 1) as u64))
            .ok_or(ClDepthError::Overflow("subset_extra_gas"))
    }

    // Refinement can drop a venue, and a three-leg route can be cheaper than
    // a two-leg one. This bound must hold for either final active count.
    fn split_floor(&self) -> U256 {
        self.tri.map_or(self.dual, |tri| tri.min(self.dual))
    }

    fn marginal(&self, legs: usize, idx: usize, protocol: Protocol) -> Result<U256, ClDepthError> {
        if legs == 1 {
            return Ok(self.single_cost(protocol));
        }
        if idx == 0 {
            return Ok(U256::ZERO);
        }
        if legs == 3
            && let Some(tri) = self.tri
        {
            let second = self.split_floor();
            return if idx == 1 {
                Ok(second)
            } else {
                tri.checked_sub(second)
                    .ok_or(ClDepthError::Overflow("tri_marginal_gas"))
            };
        }
        Ok(self.dual)
    }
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

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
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

/// Precomputed exact prefix segment for O(1) / O(log T) multi-tick quoting.
///
/// Only fillable segments (`liquidity > 0 && step_cap > 0`) are stored, so `cum_reth_after`
/// is strictly increasing across the table.
#[derive(Clone, Copy, Debug)]
struct TickSegmentPrefix {
    sqrt_start: U256,
    #[allow(dead_code)]
    sqrt_end: U256,
    liquidity: u128,
    liq_div: PrecompLiqDiv,
    liq_q: U256,
    liq_q_times_sqrt: U512,
    cum_reth_before: U256,
    cum_reth_after: U256,
    cum_no_fee_before: U256,
    cum_eth_in_before: U256,
    ticks_crossed: usize,
    final_tick_lo: i32,
    final_tick_hi: i32,
    /// Cached exact `(total_no_fee, total_eth_in, final_sqrt_price)` when
    /// `reth_out_wei == cum_reth_after` (matches the `remaining <= step_cap` branch bit-for-bit!).
    exact_cap: Option<(U256, U256, U256)>,
    /// Exact pure-integer AM-GM Lagrangian dual bounds (precomputed ONCE per segment).
    spot_start_floor_wad: Option<U256>,
    spot_end_ceil_wad: Option<U256>,
    full_cont_eth_floor: Option<U256>,
    amgm_const_ceil: Option<U256>,
    four_liq_sq_u256: Option<U256>,
    liq_times_sqrt_u512: U512,
}

/// Per-venue precomputed tick-segment prefix table (built ONCE per `ParsedPool`!).
#[derive(Clone, Debug)]
struct TickPrefixTable {
    is_down: bool,
    q_shift: u32,
    q_sq_shift: u32,
    fee_num: u128,
    fee_denom: u128,
    fee_div: PrecompFeeDiv,
    segments: Vec<TickSegmentPrefix>,
    total_max_reth_out: U256,
    exhausted_no_fee: U256,
    exhausted_eth_in: U256,
    exhausted_ticks_crossed: usize,
    exhausted_sqrt_price: U256,
    exhausted_final_tick_lo: i32,
    exhausted_final_tick_hi: i32,
    exhausted_ended_on_tick: Option<i32>,
    terminal_error: Option<ClDepthError>,
    init_tick: i32,
    init_sqrt_price: U256,
}

#[derive(Clone, Debug)]
struct ParsedPool {
    venue: String,
    orientation: Orientation,
    protocol: Protocol,
    tick: i32,
    tick_spacing: i32,
    #[cfg(test)]
    active_bound: i32,
    #[cfg(test)]
    active_bound_sqrt: U256,
    liquidity: u128,
    sqrt_price: U256,
    fee_num: u128,
    fee_denom: u128,
    is_ekubo: bool,
    #[cfg(test)]
    directional_deltas: Vec<DirectionalDelta>,
    #[cfg(test)]
    tail_target: Option<(i32, U256)>,
    #[cfg(test)]
    first_seg_cap: U256,
    prefix: TickPrefixTable,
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
            mul_u256_to_u512_fast(U256::from_u128(cur_liq), delta_p)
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
        let cap_num = mul_u256_to_u512_fast(liq_q, delta_p);
        let cap_den = mul_u256_to_u512_fast(sqrt_curr, sqrt_target);
        u512_floor_div(cap_num, cap_den)
            .ok_or(ClDepthError::DivisionByZero("multitick_reth_weth_cap"))?
            .to_u256()
            .ok_or(ClDepthError::Overflow("multitick_reth_weth_cap_u256"))
    }
}

#[inline(always)]
fn eval_partial_segment(
    is_down: bool,
    q_shift: u32,
    q_sq_shift: u32,
    seg: &TickSegmentPrefix,
    residual: U256,
) -> Result<Option<(U256, U256)>, ClDepthError> {
    let sqrt_curr = seg.sqrt_start;
    if is_down {
        let Some(delta_sqrt) = seg.liq_div.ceil_div_shl(residual, q_shift) else {
            return Ok(None);
        };
        if !u256_lt(delta_sqrt, sqrt_curr) {
            return Ok(None);
        }
        let next_p = u256_checked_sub(sqrt_curr, delta_sqrt)
            .ok_or(ClDepthError::Overflow("multitick_eth_reth_sqrt_next"))?;
        let no_fee = if (sqrt_curr.0[2] | sqrt_curr.0[3] | next_p.0[2] | next_p.0[3]) == 0
            && (residual.0[2] | residual.0[3]) == 0
        {
            let den =
                mul_u128_limbs_to_u256(sqrt_curr.0[0], sqrt_curr.0[1], next_p.0[0], next_p.0[1]);
            if q_sq_shift == 192 && den.0[3] == 0 && den.0[2] != 0 {
                ceil_div_shl192_by_3limb(residual.0[0], residual.0[1], den.0[0], den.0[1], den.0[2])
            } else if q_sq_shift == 256 && den.0[3] != 0 {
                ceil_div_shl256_by_4limb(
                    residual.0[0],
                    residual.0[1],
                    den.0[0],
                    den.0[1],
                    den.0[2],
                    den.0[3],
                )
            } else {
                let no_fee_num = if q_sq_shift == 192 {
                    U512([0, 0, 0, residual.0[0], residual.0[1], 0, 0, 0])
                } else {
                    U512([0, 0, 0, 0, residual.0[0], residual.0[1], 0, 0])
                };
                u512_ceil_div_u256(no_fee_num, den.to_u512())
            }
        } else {
            let no_fee_num = residual
                .to_u512()
                .checked_shl(q_sq_shift)
                .ok_or(ClDepthError::Overflow("multitick_eth_reth_no_fee_num"))?;
            let no_fee_den = mul_u256_to_u512_fast(sqrt_curr, next_p);
            u512_ceil_div_u256(no_fee_num, no_fee_den)
        }
        .ok_or(ClDepthError::Overflow("multitick_eth_reth_no_fee_u256"))?;
        Ok(Some((next_p, no_fee)))
    } else {
        let mut next_p =
            if (residual.0[2] | residual.0[3] | sqrt_curr.0[2] | sqrt_curr.0[3]) == 0 {
                let rem_sqrt = mul_u128_limbs_to_u256(
                    residual.0[0],
                    residual.0[1],
                    sqrt_curr.0[0],
                    sqrt_curr.0[1],
                );
                if !u256_lt(rem_sqrt, seg.liq_q) {
                    return Ok(None);
                }
                let denom = u256_checked_sub(seg.liq_q, rem_sqrt)
                    .ok_or(ClDepthError::Overflow("multitick_reth_weth_denom"))?;
                if (seg.liq_q_times_sqrt.0[5]
                    | seg.liq_q_times_sqrt.0[6]
                    | seg.liq_q_times_sqrt.0[7]
                    | denom.0[3])
                    == 0
                    && denom.0[2] != 0
                {
                    ceil_div_5limb_by_3limb_u256(
                        [
                            seg.liq_q_times_sqrt.0[0],
                            seg.liq_q_times_sqrt.0[1],
                            seg.liq_q_times_sqrt.0[2],
                            seg.liq_q_times_sqrt.0[3],
                            seg.liq_q_times_sqrt.0[4],
                        ],
                        [denom.0[0], denom.0[1], denom.0[2]],
                    )
                } else {
                    u512_ceil_div_u256(seg.liq_q_times_sqrt, denom.to_u512())
                }
            } else {
                let rem_sqrt = mul_u256_to_u512_fast(residual, sqrt_curr);
                let liq_q_u512 = seg.liq_q.to_u512();
                if rem_sqrt >= liq_q_u512 {
                    return Ok(None);
                }
                let denom = liq_q_u512
                    .checked_sub(rem_sqrt)
                    .ok_or(ClDepthError::Overflow("multitick_reth_weth_denom"))?;
                u512_ceil_div_u256(seg.liq_q_times_sqrt, denom)
            }
            .ok_or(ClDepthError::Overflow("multitick_reth_weth_sqrt_next_u256"))?;
        if u256_le(next_p, sqrt_curr) {
            next_p = u256_checked_add(sqrt_curr, U256::ONE)
                .ok_or(ClDepthError::Overflow("multitick_reth_weth_sqrt_next_inc"))?;
        }
        let delta_p = u256_checked_sub(next_p, sqrt_curr)
            .ok_or(ClDepthError::Overflow("multitick_reth_weth_delta_p"))?;
        let no_fee = if (delta_p.0[2] | delta_p.0[3]) == 0 && q_shift == 96 {
            let p = mul_u128_limbs_to_u256(
                seg.liquidity as u64,
                (seg.liquidity >> 64) as u64,
                delta_p.0[0],
                delta_p.0[1],
            );
            let q = U256([
                (p.0[1] >> 32) | (p.0[2] << 32),
                (p.0[2] >> 32) | (p.0[3] << 32),
                p.0[3] >> 32,
                0,
            ]);
            if p.0[0] != 0 || (p.0[1] & 0xFFFF_FFFF) != 0 {
                u256_checked_add(q, U256::ONE)
            } else {
                Some(q)
            }
        } else {
            let no_fee_num = mul_u256_to_u512_fast(U256::from_u128(seg.liquidity), delta_p);
            u512_ceil_shr(no_fee_num, q_shift)
        }
        .ok_or(ClDepthError::Overflow("multitick_reth_weth_no_fee"))?;
        Ok(Some((next_p, no_fee)))
    }
}

/// Exact spot price in `WAD` at `sqrt_price`, returning `(floor_wad, ceil_wad)`.
#[inline]
fn spot_price_wad_bounds(
    is_down: bool,
    q_sq_shift: u32,
    sqrt_price: U256,
    fee_denom: u128,
    fee_comp: u128,
) -> Option<(U256, U256)> {
    if sqrt_price.is_zero() || fee_comp == 0 {
        return None;
    }
    let sqrt_sq = mul_u256_to_u512_fast(sqrt_price, sqrt_price);
    let (num, den) = if is_down {
        let wad_fd = mul_u256_to_u512_fast(U256::from_u128(WAD), U256::from_u128(fee_denom));
        let num = wad_fd.checked_shl(q_sq_shift)?;
        let den = u512_checked_mul_u128(sqrt_sq, fee_comp)?;
        (num, den)
    } else {
        let num_wad = u512_checked_mul_u128(sqrt_sq, WAD)?;
        let num = u512_checked_mul_u128(num_wad, fee_denom)?;
        let den = U512::from_u128(fee_comp).checked_shl(q_sq_shift)?;
        (num, den)
    };
    let (q, _, rem_nonzero) = u512_div_core(num, den, false)?;
    let floor_wad = q.to_u256()?;
    let ceil_wad = if rem_nonzero {
        u256_checked_add(floor_wad, U256::ONE)?
    } else {
        floor_wad
    };
    Some((floor_wad, ceil_wad))
}

#[allow(clippy::too_many_arguments)]
fn build_tick_prefix_table(
    orientation: Orientation,
    tick: i32,
    active_bound: i32,
    active_bound_sqrt: U256,
    liquidity: u128,
    sqrt_price: U256,
    fee_num: u128,
    fee_denom: u128,
    is_ekubo: bool,
    directional_deltas: &[DirectionalDelta],
    tail_target: Option<(i32, U256)>,
    first_seg_cap: U256,
    max_tick_steps: usize,
) -> TickPrefixTable {
    let (q_shift, q_sq_shift, min_tick) = if is_ekubo {
        (128u32, 256u32, EKUBO_MIN_TICK)
    } else {
        (96u32, 192u32, UNISWAP_MIN_TICK)
    };
    let is_down = orientation == Orientation::EthReth;
    let fee_div = PrecompFeeDiv::new(fee_num, fee_denom);

    let init_lo = if is_down { active_bound } else { tick };
    let init_hi = if is_down { tick } else { active_bound };

    let mut cur_liq = liquidity;
    let mut sqrt_curr = sqrt_price;
    let mut cur_tick_hint = tick;
    let mut cum_reth = U256::ZERO;
    let mut total_no_fee = U256::ZERO;
    let mut total_eth_in = U256::ZERO;
    let mut ticks_crossed: usize = 0;
    let mut delta_idx: usize = 0;
    let num_deltas = directional_deltas.len();
    let mut ended_on_tick: Option<i32> = None;
    let mut segments = Vec::with_capacity(num_deltas.min(max_tick_steps) + 2);
    let mut terminal_error: Option<ClDepthError> = None;

    loop {
        let (next_delta, target_tick, sqrt_target, has_boundary_delta) = if delta_idx < num_deltas {
            let entry = directional_deltas[delta_idx];
            (Some(entry.delta), entry.delta.tick, entry.sqrt_price, true)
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

        let step_cap = if delta_idx == 0 && ticks_crossed == 0 {
            first_seg_cap
        } else {
            match compute_segment_cap(is_down, cur_liq, sqrt_curr, sqrt_target, q_shift) {
                Ok(cap) => cap,
                Err(err) => {
                    terminal_error = Some(err);
                    break;
                }
            }
        };

        if cur_liq > 0 && !step_cap.is_zero() {
            let Some(cum_reth_after) = cum_reth.checked_add(step_cap) else {
                terminal_error = Some(ClDepthError::Overflow("multitick_prefix_cum_reth"));
                break;
            };
            let (seg_lo, seg_hi) = if is_down {
                (target_tick, cur_tick_hint)
            } else {
                (cur_tick_hint, target_tick)
            };
            let liq_div = PrecompLiqDiv::new(cur_liq);
            let liq_q = U256::from_u128(cur_liq)
                .checked_shl(q_shift)
                .expect("u128 << q_shift always fits U256");
            let liq_q_times_sqrt = if is_down {
                U512::ZERO
            } else {
                mul_u256_to_u512_fast(liq_q, sqrt_curr)
            };
            let fee_comp = fee_denom - fee_num;
            let spot_start_floor_wad =
                spot_price_wad_bounds(is_down, q_sq_shift, sqrt_curr, fee_denom, fee_comp)
                    .map(|(fl, _)| fl);
            let spot_end_ceil_wad =
                spot_price_wad_bounds(is_down, q_sq_shift, sqrt_target, fee_denom, fee_comp)
                    .map(|(_, ce)| ce);
            let full_cont_eth_floor = if is_down && sqrt_curr > sqrt_target {
                sqrt_curr.checked_sub(sqrt_target).and_then(|delta_p| {
                    let nf_floor = u512_floor_div(
                        mul_u256_to_u512_fast(liq_q, delta_p),
                        mul_u256_to_u512_fast(sqrt_curr, sqrt_target),
                    )?
                    .to_u256()?;
                    mul_div_down_fast(
                        nf_floor,
                        U256::from_u128(fee_denom),
                        U256::from_u128(fee_comp),
                    )
                })
            } else if !is_down && sqrt_target > sqrt_curr {
                sqrt_target.checked_sub(sqrt_curr).and_then(|delta_p| {
                    let nf_floor = mul_u256_to_u512_fast(U256::from_u128(cur_liq), delta_p)
                        .checked_shr(q_shift)?
                        .to_u256()?;
                    mul_div_down_fast(
                        nf_floor,
                        U256::from_u128(fee_denom),
                        U256::from_u128(fee_comp),
                    )
                })
            } else {
                None
            };
            let liq_times_sqrt_u512 = mul_u256_to_u512_fast(U256::from_u128(cur_liq), sqrt_curr);
            let amgm_const_ceil = if is_down {
                // ceil((L * 2^q * F_d) / (P_0 * F_c))
                let num = mul_u256_to_u512_fast(liq_q, U256::from_u128(fee_denom));
                let den = mul_u256_to_u512_fast(sqrt_curr, U256::from_u128(fee_comp));
                u512_ceil_div_u256(num, den)
            } else {
                // ceil((L * P_0 * F_d) / (2^q * F_c))
                u512_checked_mul_u128(liq_times_sqrt_u512, fee_denom).and_then(|num| {
                    let den = U512::from_u128(fee_comp).checked_shl(q_shift)?;
                    u512_ceil_div_u256(num, den)
                })
            };
            let four_liq_sq_u256 =
                mul_u256_to_u512_fast(U256::from_u128(cur_liq), U256::from_u128(cur_liq))
                    .checked_shl(2)
                    .and_then(|v| v.to_u256());

            let mut seg = TickSegmentPrefix {
                sqrt_start: sqrt_curr,
                sqrt_end: sqrt_target,
                liquidity: cur_liq,
                liq_div,
                liq_q,
                liq_q_times_sqrt,
                cum_reth_before: cum_reth,
                cum_reth_after,
                cum_no_fee_before: total_no_fee,
                cum_eth_in_before: total_eth_in,
                ticks_crossed,
                final_tick_lo: seg_lo,
                final_tick_hi: seg_hi,
                exact_cap: None,
                spot_start_floor_wad,
                spot_end_ceil_wad,
                full_cont_eth_floor,
                amgm_const_ceil,
                four_liq_sq_u256,
                liq_times_sqrt_u512,
            };
            // Precompute exact boundary result for `reth_out_wei == cum_reth_after` (matches
            // the `remaining <= step_cap` completing branch bit-for-bit, O(1) zero-division lookup!).
            if let Ok(Some((cap_next_p, cap_step_no_fee))) =
                eval_partial_segment(is_down, q_shift, q_sq_shift, &seg, step_cap)
                && let Some(cap_step_eth_in) = fee_div.ceil_div(cap_step_no_fee)
                && let Some(cap_total_no_fee) = total_no_fee.checked_add(cap_step_no_fee)
                && let Some(cap_total_eth_in) = total_eth_in.checked_add(cap_step_eth_in)
            {
                seg.exact_cap = Some((cap_total_no_fee, cap_total_eth_in, cap_next_p));
            }
            segments.push(seg);
        }

        // Now simulate full-segment exhaustion + crossing to prepare cumulative state for next segment.
        let can_cross =
            has_boundary_delta && next_delta.is_some() && ticks_crossed < max_tick_steps;
        if step_cap.is_zero() && !can_cross {
            break;
        }
        if cur_liq > 0 {
            if is_down && sqrt_curr > sqrt_target {
                let exhaust_res = (|| -> Result<(), ClDepthError> {
                    let liq_q = U256::from_u128(cur_liq)
                        .checked_shl(q_shift)
                        .ok_or(ClDepthError::Overflow("multitick_seg_eth_reth_liq_q"))?;
                    let delta_p = sqrt_curr
                        .checked_sub(sqrt_target)
                        .ok_or(ClDepthError::Overflow("multitick_seg_eth_reth_delta_p"))?;
                    let num = mul_u256_to_u512_fast(liq_q, delta_p);
                    let den = mul_u256_to_u512_fast(sqrt_curr, sqrt_target);
                    let step_no_fee = u512_ceil_div_u256(num, den)
                        .ok_or(ClDepthError::Overflow("multitick_seg_eth_reth_u256"))?;
                    let step_eth_in = fee_div
                        .ceil_div(step_no_fee)
                        .ok_or(ClDepthError::Overflow("multitick_seg_eth_in"))?;
                    total_no_fee = total_no_fee
                        .checked_add(step_no_fee)
                        .ok_or(ClDepthError::Overflow("multitick_total_no_fee"))?;
                    total_eth_in = total_eth_in
                        .checked_add(step_eth_in)
                        .ok_or(ClDepthError::Overflow("multitick_total_eth_in"))?;
                    cum_reth = cum_reth
                        .checked_add(step_cap)
                        .ok_or(ClDepthError::Overflow("multitick_prefix_cum_reth"))?;
                    sqrt_curr = sqrt_target;
                    ended_on_tick = Some(target_tick);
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
                    let step_no_fee = u512_ceil_shr(num, q_shift)
                        .ok_or(ClDepthError::Overflow("multitick_seg_reth_weth"))?;
                    let step_eth_in = fee_div
                        .ceil_div(step_no_fee)
                        .ok_or(ClDepthError::Overflow("multitick_seg_eth_in"))?;
                    total_no_fee = total_no_fee
                        .checked_add(step_no_fee)
                        .ok_or(ClDepthError::Overflow("multitick_total_no_fee"))?;
                    total_eth_in = total_eth_in
                        .checked_add(step_eth_in)
                        .ok_or(ClDepthError::Overflow("multitick_total_eth_in"))?;
                    cum_reth = cum_reth
                        .checked_add(step_cap)
                        .ok_or(ClDepthError::Overflow("multitick_prefix_cum_reth"))?;
                    sqrt_curr = sqrt_target;
                    ended_on_tick = Some(target_tick);
                    Ok(())
                })();
                if let Err(err) = exhaust_res {
                    terminal_error = Some(err);
                    break;
                }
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

        match apply_liquidity_net(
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
        cur_tick_hint = if is_down {
            target_tick.saturating_sub(1).max(min_tick)
        } else {
            target_tick
        };
        ended_on_tick = Some(cur_tick_hint);
    }

    let total_max_reth_out = segments.last().map_or(U256::ZERO, |s| s.cum_reth_after);
    if total_max_reth_out.is_zero() {
        total_no_fee = U256::ZERO;
        total_eth_in = U256::ZERO;
        sqrt_curr = sqrt_price;
        ended_on_tick = Some(tick);
    }

    TickPrefixTable {
        is_down,
        q_shift,
        q_sq_shift,
        fee_num,
        fee_denom,
        fee_div,
        segments,
        total_max_reth_out,
        exhausted_no_fee: total_no_fee,
        exhausted_eth_in: total_eth_in,
        exhausted_ticks_crossed: ticks_crossed,
        exhausted_sqrt_price: sqrt_curr,
        exhausted_final_tick_lo: init_lo,
        exhausted_final_tick_hi: init_hi,
        exhausted_ended_on_tick: ended_on_tick,
        terminal_error,
        init_tick: tick,
        init_sqrt_price: sqrt_price,
    }
}

impl TickPrefixTable {
    #[inline(always)]
    fn locate_segment(&self, reth_out_wei: U256) -> &TickSegmentPrefix {
        debug_assert!(!self.segments.is_empty() && u256_le(reth_out_wei, self.total_max_reth_out));
        if self.segments.len() == 1 || u256_le(reth_out_wei, self.segments[0].cum_reth_after) {
            &self.segments[0]
        } else {
            let idx = self
                .segments
                .partition_point(|s| u256_lt(s.cum_reth_after, reth_out_wei));
            &self.segments[idx]
        }
    }

    /// Hot-path O(1) / O(log T) exact ETH cost + ticks_crossed query.
    /// Returns `Ok(None)` in O(1) if `reth_out_wei > total_max_reth_out` (unfillable).
    #[inline(always)]
    fn quote_cost_and_ticks(
        &self,
        reth_out_wei: U256,
    ) -> Result<Option<(U256, usize)>, ClDepthError> {
        if reth_out_wei.is_zero() {
            return Ok(Some((U256::ZERO, 0)));
        }
        if u256_gt(reth_out_wei, self.total_max_reth_out) {
            if let Some(ref err) = self.terminal_error {
                return Err(err.clone());
            }
            return Ok(None);
        }
        let seg = self.locate_segment(reth_out_wei);
        if reth_out_wei == seg.cum_reth_after
            && let Some((_, exact_eth_in, _)) = seg.exact_cap
        {
            return Ok(Some((exact_eth_in, seg.ticks_crossed)));
        }
        let residual = u256_checked_sub(reth_out_wei, seg.cum_reth_before)
            .ok_or(ClDepthError::Overflow("multitick_prefix_residual"))?;
        let Some((_, step_no_fee)) =
            eval_partial_segment(self.is_down, self.q_shift, self.q_sq_shift, seg, residual)?
        else {
            return Ok(None);
        };
        let step_eth_in = self
            .fee_div
            .ceil_div(step_no_fee)
            .ok_or(ClDepthError::Overflow("multitick_step_eth_in"))?;
        let total_eth_in = u256_checked_add(seg.cum_eth_in_before, step_eth_in)
            .ok_or(ClDepthError::Overflow("multitick_total_eth_in"))?;
        Ok(Some((total_eth_in, seg.ticks_crossed)))
    }

    /// Instantaneous post-swap spot price (floored to `WAD`) after filling `reth_out_wei`.
    /// Used ONLY to choose a sharp Lagrange multiplier `lam_wad` for provable dual bounds.
    fn spot_price_at_reth_wad(&self, reth_out_wei: U256) -> Option<U256> {
        let fee_comp = self.fee_denom - self.fee_num;
        let sqrt_p = if reth_out_wei.is_zero() {
            self.init_sqrt_price
        } else if u256_gt(reth_out_wei, self.total_max_reth_out) {
            self.exhausted_sqrt_price
        } else {
            let seg = self.locate_segment(reth_out_wei);
            if reth_out_wei == seg.cum_reth_after
                && let Some((_, _, cap_sqrt)) = seg.exact_cap
            {
                cap_sqrt
            } else {
                let residual = u256_checked_sub(reth_out_wei, seg.cum_reth_before)?;
                let (next_p, _) = eval_partial_segment(
                    self.is_down,
                    self.q_shift,
                    self.q_sq_shift,
                    seg,
                    residual,
                )
                .ok()??;
                next_p
            }
        };
        spot_price_wad_bounds(
            self.is_down,
            self.q_sq_shift,
            sqrt_p,
            self.fee_denom,
            fee_comp,
        )
        .map(|(fl, _)| fl)
    }

    /// Exact pure-integer AM-GM Lagrangian dual deficit `D_p(lam_wad) >= 0` provably satisfying:
    ///
    /// `C_p(y) - (lam_wad * y) / WAD >= -D_p(lam_wad)` for EVERY `y in [0, cap_limit]`.
    ///
    /// Uses zero floats and zero heuristic tolerances: every positive term is ceiled and every
    /// subtracted term is floored. Returns `None` on intermediate overflow (fail-safe: never prunes).
    fn dual_deficit_exact(&self, cap_limit: U256, lam_wad: U256) -> Option<U256> {
        if lam_wad.is_zero() || cap_limit.is_zero() {
            return Some(U256::ZERO);
        }
        let wad_u256 = U256::from_u128(WAD);
        let fee_comp = self.fee_denom - self.fee_num;
        let fd_lam = mul_u256_to_u512_fast(U256::from_u128(self.fee_denom), lam_wad).to_u256()?;
        let fc_wad = mul_u256_to_u512_fast(U256::from_u128(fee_comp), wad_u256);
        let wad_shl_q = U512::from_u128(WAD).checked_shl(self.q_shift)?;
        let lam_u128 = lam_wad.to_u128();

        let mut max_deficit = U256::ZERO;
        for seg in &self.segments {
            if !u256_lt(seg.cum_reth_before, cap_limit) {
                break;
            }
            let eff_end = if u256_lt(seg.cum_reth_after, cap_limit) {
                seg.cum_reth_after
            } else {
                cap_limit
            };
            let u_max = u256_checked_sub(eff_end, seg.cum_reth_before)?;
            let step_cap = u256_checked_sub(seg.cum_reth_after, seg.cum_reth_before)?;

            let lam_c0_ceil = if seg.cum_reth_before.is_zero() {
                U256::ZERO
            } else {
                mul_div_up_fast(lam_wad, seg.cum_reth_before, wad_u256)?
            };

            let (seg_pos_ceil, seg_neg_floor) = if let Some(s_start) = seg.spot_start_floor_wad
                && u256_le(lam_wad, s_start)
            {
                // Entire segment has spot_price >= lam -> max(lam*u - C_s(u)) <= 0.
                (U256::ZERO, U256::ZERO)
            } else if u_max == step_cap
                && let Some(s_end) = seg.spot_end_ceil_wad
                && u256_le(s_end, lam_wad)
                && let Some(f_end_floor) = seg.full_cont_eth_floor
            {
                // Entire segment has spot_price <= lam -> max occurs at dy_max < u_max + 1.
                let u_plus_1 = u256_checked_add(u_max, U256::ONE)?;
                let pos = mul_div_up_fast(lam_wad, u_plus_1, wad_u256)?;
                (pos, f_end_floor)
            } else {
                // Exact AM-GM upper bound on `lam*u - C_s^cont(u)` (valid for ALL u >= 0 in segment!).
                let neg1_ceil = seg.amgm_const_ceil?;
                let neg2_ceil = if self.is_down {
                    // ceil((L * P_0 * lam_wad) / (WAD * 2^q))
                    let l128 = lam_u128?;
                    let num = u512_checked_mul_u128(seg.liq_times_sqrt_u512, l128)?;
                    u512_ceil_div_u256(num, wad_shl_q)?
                } else {
                    // ceil((L * 2^q * lam_wad) / (WAD * P_0))
                    let num = mul_u256_to_u512_fast(seg.liq_q, lam_wad);
                    let den = mul_u256_to_u512_fast(wad_u256, seg.sqrt_start);
                    u512_ceil_div_u256(num, den)?
                };
                let four_l_sq = seg.four_liq_sq_u256?;
                let rad_num = mul_u256_to_u512_fast(four_l_sq, fd_lam);
                let rad = u512_floor_div(rad_num, fc_wad)?.to_u256()?;
                let pos_floor = rad.isqrt();
                (u256_checked_add(neg1_ceil, neg2_ceil)?, pos_floor)
            };

            let total_add = u256_checked_add(lam_c0_ceil, seg_pos_ceil)?;
            let total_sub = u256_checked_add(seg.cum_eth_in_before, seg_neg_floor)?;
            if let Some(deficit) = u256_checked_sub(total_add, total_sub)
                && u256_gt(deficit, max_deficit)
            {
                max_deficit = deficit;
            }
        }
        Some(max_deficit)
    }

    /// Full `WalkResult` query via the precomputed prefix table (bit-for-bit identical to
    /// `walk_cl_ticks_exact_out_reference` across fillable, exact-cap, and partial/unfilled inputs).
    fn walk_exact_out(&self, reth_out_wei: U256) -> Result<WalkResult, ClDepthError> {
        if reth_out_wei.is_zero() {
            return Ok(WalkResult {
                filled_reth_wei: U256::ZERO,
                remaining_reth_wei: U256::ZERO,
                eth_in_no_fee_wei: U256::ZERO,
                eth_in_wei: U256::ZERO,
                ticks_crossed: 0,
                final_sqrt_price: self.init_sqrt_price,
                final_tick_lo: self.exhausted_final_tick_lo,
                final_tick_hi: self.exhausted_final_tick_hi,
                ended_on_tick: Some(self.init_tick),
            });
        }
        if reth_out_wei > self.total_max_reth_out {
            if let Some(ref err) = self.terminal_error {
                return Err(err.clone());
            }
            let remaining = reth_out_wei
                .checked_sub(self.total_max_reth_out)
                .ok_or(ClDepthError::Overflow("multitick_remaining"))?;
            return Ok(WalkResult {
                filled_reth_wei: self.total_max_reth_out,
                remaining_reth_wei: remaining,
                eth_in_no_fee_wei: self.exhausted_no_fee,
                eth_in_wei: self.exhausted_eth_in,
                ticks_crossed: self.exhausted_ticks_crossed,
                final_sqrt_price: self.exhausted_sqrt_price,
                final_tick_lo: self.exhausted_final_tick_lo,
                final_tick_hi: self.exhausted_final_tick_hi,
                ended_on_tick: self.exhausted_ended_on_tick,
            });
        }
        let seg = self.locate_segment(reth_out_wei);
        if reth_out_wei == seg.cum_reth_after
            && let Some((total_no_fee, total_eth_in, next_p)) = seg.exact_cap
        {
            return Ok(WalkResult {
                filled_reth_wei: reth_out_wei,
                remaining_reth_wei: U256::ZERO,
                eth_in_no_fee_wei: total_no_fee,
                eth_in_wei: total_eth_in,
                ticks_crossed: seg.ticks_crossed,
                final_sqrt_price: next_p,
                final_tick_lo: seg.final_tick_lo,
                final_tick_hi: seg.final_tick_hi,
                ended_on_tick: None,
            });
        }
        let residual = reth_out_wei
            .checked_sub(seg.cum_reth_before)
            .ok_or(ClDepthError::Overflow("multitick_prefix_residual"))?;
        let Some((next_p, step_no_fee)) =
            eval_partial_segment(self.is_down, self.q_shift, self.q_sq_shift, seg, residual)?
        else {
            let filled = seg.cum_reth_before;
            let remaining = reth_out_wei
                .checked_sub(filled)
                .ok_or(ClDepthError::Overflow("multitick_remaining"))?;
            return Ok(WalkResult {
                filled_reth_wei: filled,
                remaining_reth_wei: remaining,
                eth_in_no_fee_wei: if filled.is_zero() {
                    U256::ZERO
                } else {
                    seg.cum_no_fee_before
                },
                eth_in_wei: if filled.is_zero() {
                    U256::ZERO
                } else {
                    seg.cum_eth_in_before
                },
                ticks_crossed: seg.ticks_crossed,
                final_sqrt_price: if filled.is_zero() {
                    self.init_sqrt_price
                } else {
                    seg.sqrt_start
                },
                final_tick_lo: self.exhausted_final_tick_lo,
                final_tick_hi: self.exhausted_final_tick_hi,
                ended_on_tick: Some(self.init_tick),
            });
        };
        let step_eth_in = self
            .fee_div
            .ceil_div(step_no_fee)
            .ok_or(ClDepthError::Overflow("multitick_step_eth_in"))?;
        let total_no_fee = seg
            .cum_no_fee_before
            .checked_add(step_no_fee)
            .ok_or(ClDepthError::Overflow("multitick_total_no_fee"))?;
        let total_eth_in = seg
            .cum_eth_in_before
            .checked_add(step_eth_in)
            .ok_or(ClDepthError::Overflow("multitick_total_eth_in"))?;
        Ok(WalkResult {
            filled_reth_wei: reth_out_wei,
            remaining_reth_wei: U256::ZERO,
            eth_in_no_fee_wei: total_no_fee,
            eth_in_wei: total_eth_in,
            ticks_crossed: seg.ticks_crossed,
            final_sqrt_price: next_p,
            final_tick_lo: seg.final_tick_lo,
            final_tick_hi: seg.final_tick_hi,
            ended_on_tick: None,
        })
    }
}

type DirectionalBook = (Vec<DirectionalDelta>, Option<(i32, U256)>);
type SubsetAllocation = (Vec<(usize, U256)>, U256);
type PairMemoKey = (usize, usize, U256, U256, U256);
type PairMemo = HashMap<PairMemoKey, (U256, U256)>;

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

/// Unmodified step-by-step reference walker retained for exhaustive differential tests
/// proving 0-wei / exact `ticks_crossed` / exact `final_sqrt_price` parity of `TickPrefixTable`.
#[cfg(test)]
fn walk_cl_ticks_exact_out_reference(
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

    let prefix = build_tick_prefix_table(
        params.orientation,
        params.tick,
        bound,
        active_bound_sqrt,
        params.liquidity,
        params.sqrt_price,
        params.fee_num,
        params.fee_denom,
        params.is_ekubo,
        &directional_deltas,
        tail_target,
        first_seg_cap,
        params.max_tick_steps,
    );
    let walk = prefix.walk_exact_out(params.reth_out_wei)?;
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
            Some(rate) => Some(
                i64::try_from(compute_spread_bps(rate, eff_cost)?)
                    .map_err(|_| ClDepthError::Overflow("spread_bps_neg_i64"))?,
            ),
            None => None,
        };
        (Some(eff_cost), Some(impact), spread)
    } else {
        (None, None, None)
    };

    Ok(ClMultiTickQuote {
        venue: params.venue.to_string(),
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
    max_tick_steps: usize,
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
    let prefix = build_tick_prefix_table(
        orientation,
        tick,
        bound,
        active_bound_sqrt,
        liq,
        sqrt_price,
        fee_num,
        fee_denom,
        is_ekubo,
        &directional_deltas,
        tail_target,
        first_seg_cap,
        max_tick_steps,
    );

    Ok(Some(ParsedPool {
        venue: pool.venue.clone(),
        orientation,
        protocol,
        tick,
        tick_spacing,
        #[cfg(test)]
        active_bound: bound,
        #[cfg(test)]
        active_bound_sqrt,
        liquidity: liq,
        sqrt_price,
        fee_num,
        fee_denom,
        is_ekubo,
        #[cfg(test)]
        directional_deltas,
        #[cfg(test)]
        tail_target,
        #[cfg(test)]
        first_seg_cap,
        prefix,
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
    let Some(parsed) = parse_usable_pool(pool, tick_deltas, max_tick_steps)? else {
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
    pool_idx: usize,
    pool: &'a ParsedPool,
    can_fill_total: bool,
    full_eth_in_wei: U256,
    cap_reth_wei: U256,
}

impl<'a> VenueCostOracle<'a> {
    fn new(
        pool_idx: usize,
        pool: &'a ParsedPool,
        total_reth_out_wei: U256,
    ) -> Result<Self, ClDepthError> {
        if let Some((full_eth_in_wei, _)) = pool.prefix.quote_cost_and_ticks(total_reth_out_wei)? {
            return Ok(Self {
                pool_idx,
                pool,
                can_fill_total: true,
                full_eth_in_wei,
                cap_reth_wei: total_reth_out_wei,
            });
        }
        Ok(Self {
            pool_idx,
            pool,
            can_fill_total: false,
            full_eth_in_wei: pool.prefix.exhausted_eth_in,
            cap_reth_wei: pool.prefix.total_max_reth_out,
        })
    }

    #[inline(always)]
    fn quote_cost_and_ticks(&self, reth_out_wei: U256) -> Result<(U256, usize), ClDepthError> {
        match self.pool.prefix.quote_cost_and_ticks(reth_out_wei)? {
            Some(pair) => Ok(pair),
            None => Err(ClDepthError::InvalidInput(format!(
                "venue '{}' could not fill {} wei (cap={})",
                self.pool.venue, reth_out_wei, self.cap_reth_wei
            ))),
        }
    }

    #[inline(always)]
    fn cost_wei(&self, reth_out_wei: U256) -> Result<U256, ClDepthError> {
        Ok(self.quote_cost_and_ticks(reth_out_wei)?.0)
    }
}

#[inline(always)]
fn eval_pair_point(
    oracle_a: &VenueCostOracle<'_>,
    oracle_b: &VenueCostOracle<'_>,
    pair_total_wei: U256,
    x: U256,
    best_x: &mut U256,
    best_cost: &mut U256,
) -> Result<U256, ClDepthError> {
    let other =
        u256_checked_sub(pair_total_wei, x).ok_or(ClDepthError::Overflow("pair_eval_sub"))?;
    let val = u256_checked_add(oracle_a.cost_wei(x)?, oracle_b.cost_wei(other)?)
        .ok_or(ClDepthError::Overflow("pair_eval_cost"))?;
    if u256_lt(val, *best_cost) || (val == *best_cost && u256_gt(x, *best_x)) {
        *best_cost = val;
        *best_x = x;
    }
    Ok(val)
}

fn optimize_pair_exact_integer(
    oracle_a: &VenueCostOracle<'_>,
    oracle_b: &VenueCostOracle<'_>,
    pair_total_wei: U256,
    lo: U256,
    hi: U256,
    grid_chunks: usize,
    pair_memo: &mut PairMemo,
) -> Result<(U256, U256), ClDepthError> {
    let span = u256_checked_sub(hi, lo).ok_or(ClDepthError::Overflow("pair_span"))?;
    let memo_key = (oracle_a.pool_idx, oracle_b.pool_idx, pair_total_wei, lo, hi);
    if u256_gt(span, TERNARY_BRUTE_THRESHOLD)
        && let Some(&cached) = pair_memo.get(&memo_key)
    {
        return Ok(cached);
    }

    let mut best_x = lo;
    let lo_b = u256_checked_sub(pair_total_wei, lo).ok_or(ClDepthError::Overflow("pair_lo_sub"))?;
    let lo_cost = u256_checked_add(oracle_a.cost_wei(lo)?, oracle_b.cost_wei(lo_b)?)
        .ok_or(ClDepthError::Overflow("pair_lo_cost"))?;
    let mut best_cost = lo_cost;
    if lo == hi {
        return Ok((best_x, best_cost));
    }

    if u256_le(span, TERNARY_BRUTE_THRESHOLD) {
        let mut x =
            u256_checked_add(lo, U256::ONE).ok_or(ClDepthError::Overflow("pair_brute_start"))?;
        loop {
            eval_pair_point(
                oracle_a,
                oracle_b,
                pair_total_wei,
                x,
                &mut best_x,
                &mut best_cost,
            )?;
            if x == hi {
                break;
            }
            x = u256_checked_add(x, U256::ONE).ok_or(ClDepthError::Overflow("pair_brute_step"))?;
        }
        return Ok((best_x, best_cost));
    }

    // 1. Coarse grid scan across [lo, hi] in a single zero-allocation streaming pass.
    //    Tracks `left = grid_pts[first_best.saturating_sub(1)]` and
    //    `right = grid_pts[(last_best + 1).min(last_idx)]` bit-for-bit identically to Vec scan.
    let chunks_u256 = U256::from_u64(grid_chunks as u64);
    let steps_u64 = if u256_le(chunks_u256, span) {
        grid_chunks as u64
    } else {
        span.to_u64()
            .ok_or(ClDepthError::Overflow("pair_grid_steps"))?
    };
    let steps_u256 = U256::from_u64(steps_u64);
    let span_u128 = span.to_u128();
    let steps_shift = steps_u64.leading_zeros();
    let steps_d_norm = steps_u64 << steps_shift;
    let steps_v_recip = reciprocal_2by1(steps_d_norm);

    let mut prev_pt = lo;
    let mut min_val = lo_cost;
    let mut left = lo;
    let mut right = lo;
    let mut need_right = true;

    for idx in 1..=steps_u64 {
        let pt = if idx == steps_u64 {
            hi
        } else {
            let offset = if let Some(s) = span_u128
                && let Some(prod) = s.checked_mul(u128::from(idx))
            {
                let p_lo = prod as u64;
                let p_hi = (prod >> 64) as u64;
                if steps_shift == 0 {
                    let (q1, r1) = if p_hi < steps_d_norm {
                        (0, p_hi)
                    } else {
                        div2by1(0, p_hi, steps_d_norm, steps_v_recip)
                    };
                    let (q0, _) = div2by1(r1, p_lo, steps_d_norm, steps_v_recip);
                    U256([q0, q1, 0, 0])
                } else {
                    let rs = 64 - steps_shift;
                    let u2 = p_hi >> rs;
                    let u1 = (p_hi << steps_shift) | (p_lo >> rs);
                    let u0 = p_lo << steps_shift;
                    let (q1, r1) = if u2 == 0 && u1 < steps_d_norm {
                        (0, u1)
                    } else {
                        div2by1(u2, u1, steps_d_norm, steps_v_recip)
                    };
                    let (q0, _) = div2by1(r1, u0, steps_d_norm, steps_v_recip);
                    U256([q0, q1, 0, 0])
                }
            } else {
                mul_div_down_fast(span, U256::from_u64(idx), steps_u256)
                    .ok_or(ClDepthError::Overflow("pair_grid_offset"))?
            };
            u256_checked_add(lo, offset).ok_or(ClDepthError::Overflow("pair_grid_pt"))?
        };
        if u256_le(pt, prev_pt) {
            continue;
        }
        let val = eval_pair_point(
            oracle_a,
            oracle_b,
            pair_total_wei,
            pt,
            &mut best_x,
            &mut best_cost,
        )?;
        if u256_lt(val, min_val) {
            min_val = val;
            left = prev_pt;
            right = pt;
            need_right = true;
        } else if val == min_val {
            right = pt;
            need_right = true;
        } else if need_right {
            right = pt;
            need_right = false;
        }
        prev_pt = pt;
    }

    // 2. Convex integer ternary search narrowing to <= TERNARY_BRUTE_THRESHOLD.
    //    Whenever [left, right] and its complement [pair_total - right, pair_total - left] both
    //    fit in u128 and lie strictly inside a single precomputed tick segment per pool, finish
    //    all remaining ternary iterations + exact brute-force sweep in a zero-lookup inner loop.
    let mut single_seg_done = false;
    if let (Some(pt128), Some(mut l128), Some(mut r128)) =
        (pair_total_wei.to_u128(), left.to_u128(), right.to_u128())
    {
        let pref_a = &oracle_a.pool.prefix;
        let pref_b = &oracle_b.pool.prefix;
        while r128 - l128 > 12 {
            if l128 > 0
                && r128 < pt128
                && u256_le(U256::from_u128(r128), pref_a.total_max_reth_out)
                && u256_le(U256::from_u128(pt128 - l128), pref_b.total_max_reth_out)
            {
                let b_lo = pt128 - r128;
                let b_hi = pt128 - l128;
                let seg_a = pref_a.locate_segment(U256::from_u128(l128));
                let seg_b = pref_b.locate_segment(U256::from_u128(b_lo));
                if let (Some(a_bef), Some(a_aft), Some(b_bef), Some(b_aft)) = (
                    seg_a.cum_reth_before.to_u128(),
                    seg_a.cum_reth_after.to_u128(),
                    seg_b.cum_reth_before.to_u128(),
                    seg_b.cum_reth_after.to_u128(),
                ) && l128 > a_bef
                    && r128 < a_aft
                    && b_lo > b_bef
                    && b_hi < b_aft
                {
                    let mut eval_in_seg = |x128: u128| -> Result<U256, ClDepthError> {
                        let res_a = U256::from_u128(x128 - a_bef);
                        let Some((_, nf_a)) = eval_partial_segment(
                            pref_a.is_down,
                            pref_a.q_shift,
                            pref_a.q_sq_shift,
                            seg_a,
                            res_a,
                        )?
                        else {
                            return Err(ClDepthError::InvalidInput(String::from(
                                "single_seg_a_unfillable",
                            )));
                        };
                        let step_a = pref_a
                            .fee_div
                            .ceil_div(nf_a)
                            .ok_or(ClDepthError::Overflow("multitick_step_eth_in"))?;
                        let cost_a = u256_checked_add(seg_a.cum_eth_in_before, step_a)
                            .ok_or(ClDepthError::Overflow("multitick_total_eth_in"))?;

                        let res_b = U256::from_u128((pt128 - x128) - b_bef);
                        let Some((_, nf_b)) = eval_partial_segment(
                            pref_b.is_down,
                            pref_b.q_shift,
                            pref_b.q_sq_shift,
                            seg_b,
                            res_b,
                        )?
                        else {
                            return Err(ClDepthError::InvalidInput(String::from(
                                "single_seg_b_unfillable",
                            )));
                        };
                        let step_b = pref_b
                            .fee_div
                            .ceil_div(nf_b)
                            .ok_or(ClDepthError::Overflow("multitick_step_eth_in"))?;
                        let cost_b = u256_checked_add(seg_b.cum_eth_in_before, step_b)
                            .ok_or(ClDepthError::Overflow("multitick_total_eth_in"))?;

                        let val = u256_checked_add(cost_a, cost_b)
                            .ok_or(ClDepthError::Overflow("pair_eval_cost"))?;
                        let x_u256 = U256::from_u128(x128);
                        if u256_lt(val, best_cost) || (val == best_cost && u256_gt(x_u256, best_x))
                        {
                            best_cost = val;
                            best_x = x_u256;
                        }
                        Ok(val)
                    };

                    while r128 - l128 > 12 {
                        let third = (r128 - l128) / 3;
                        let m1 = l128 + third;
                        let m2 = r128 - third;
                        let v1 = eval_in_seg(m1)?;
                        let v2 = eval_in_seg(m2)?;
                        if u256_lt(v1, v2) {
                            r128 = m2;
                        } else if u256_gt(v1, v2) {
                            l128 = m1;
                        } else {
                            l128 = m1;
                            r128 = m2;
                        }
                    }
                    for x128 in l128..=r128 {
                        eval_in_seg(x128)?;
                    }
                    single_seg_done = true;
                    break;
                }
            }

            let third = (r128 - l128) / 3;
            let m1 = U256::from_u128(l128 + third);
            let m2 = U256::from_u128(r128 - third);
            let v1 = eval_pair_point(
                oracle_a,
                oracle_b,
                pair_total_wei,
                m1,
                &mut best_x,
                &mut best_cost,
            )?;
            let v2 = eval_pair_point(
                oracle_a,
                oracle_b,
                pair_total_wei,
                m2,
                &mut best_x,
                &mut best_cost,
            )?;
            if u256_lt(v1, v2) {
                r128 -= third;
            } else if u256_gt(v1, v2) {
                l128 += third;
            } else {
                l128 += third;
                r128 -= third;
            }
        }
        if !single_seg_done {
            for x128 in l128..=r128 {
                eval_pair_point(
                    oracle_a,
                    oracle_b,
                    pair_total_wei,
                    U256::from_u128(x128),
                    &mut best_x,
                    &mut best_cost,
                )?;
            }
            single_seg_done = true;
        }
    }

    if !single_seg_done {
        while let Some(diff) = u256_checked_sub(right, left)
            && u256_gt(diff, TERNARY_BRUTE_THRESHOLD)
        {
            let third = div_u256_by_3(diff);
            let m1 = u256_checked_add(left, third).ok_or(ClDepthError::Overflow("ternary_m1"))?;
            let m2 = u256_checked_sub(right, third).ok_or(ClDepthError::Overflow("ternary_m2"))?;
            let v1 = eval_pair_point(
                oracle_a,
                oracle_b,
                pair_total_wei,
                m1,
                &mut best_x,
                &mut best_cost,
            )?;
            let v2 = eval_pair_point(
                oracle_a,
                oracle_b,
                pair_total_wei,
                m2,
                &mut best_x,
                &mut best_cost,
            )?;
            if u256_lt(v1, v2) {
                right = m2;
            } else if u256_gt(v1, v2) {
                left = m1;
            } else {
                left = m1;
                right = m2;
            }
        }

        // 3. Exact brute-force finish over the final narrow integer interval.
        let mut x = left;
        loop {
            eval_pair_point(
                oracle_a,
                oracle_b,
                pair_total_wei,
                x,
                &mut best_x,
                &mut best_cost,
            )?;
            if x == right {
                break;
            }
            x = u256_checked_add(x, U256::ONE)
                .ok_or(ClDepthError::Overflow("ternary_brute_step"))?;
        }
    }

    let result = (best_x, best_cost);
    pair_memo.insert(memo_key, result);
    Ok(result)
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

/// Exact provable lower bound on `swap_cost + gas_floor_wei` for ANY multi-leg split (>= 2 legs)
/// on `subset`, using precomputed `lam_total_floor = floor(lam_wad * total / WAD)` and per-oracle
/// `deficits[i] = dual_deficit_exact(oracles[i], lam_wad)`.
#[inline]
fn dual_subset_all_in_lb(
    lam_total_floor: U256,
    deficits: &[Option<U256>],
    subset: &[usize],
    gas_floor_wei: U256,
) -> Option<U256> {
    let mut sum_def = U256::ZERO;
    for &idx in subset {
        let d = deficits[idx]?;
        sum_def = u256_checked_add(sum_def, d)?;
    }
    let swap_lb = u256_checked_sub(lam_total_floor, sum_def).unwrap_or(U256::ZERO);
    u256_checked_add(swap_lb, gas_floor_wei)
}

fn dual_subset_all_in_lb_at_lam(
    oracles: &[VenueCostOracle<'_>],
    subset: &[usize],
    total_reth_out_wei: U256,
    lam_wad: U256,
    gas_floor_wei: U256,
) -> Option<U256> {
    if lam_wad.is_zero() {
        return None;
    }
    let lam_total_floor = mul_div_down_fast(lam_wad, total_reth_out_wei, U256::from_u128(WAD))?;
    let mut sum_def = U256::ZERO;
    for &idx in subset {
        let d = oracles[idx]
            .pool
            .prefix
            .dual_deficit_exact(oracles[idx].cap_reth_wei, lam_wad)?;
        sum_def = u256_checked_add(sum_def, d)?;
    }
    let swap_lb = u256_checked_sub(lam_total_floor, sum_def).unwrap_or(U256::ZERO);
    u256_checked_add(swap_lb, gas_floor_wei)
}

struct GreedySubsetState {
    subset: Vec<usize>,
    min_per_leg: U256,
    alloc: Vec<U256>,
    cur_costs: Vec<U256>,
    greedy_all_in: U256,
}

fn greedy_subset_phase1(
    oracles: &[VenueCostOracle<'_>],
    subset: Vec<usize>,
    total_reth_out_wei: U256,
    grid_chunks: usize,
    gas: &RouteGasWei,
    gas_k: U256,
) -> Result<Option<GreedySubsetState>, ClDepthError> {
    let k = subset.len();
    if k < 2 || u256_lt(total_reth_out_wei, U256::from_u64(k as u64)) {
        return Ok(None);
    }
    if sum_caps_u512(oracles, &subset)? < total_reth_out_wei.to_u512() {
        return Ok(None);
    }

    // A discounted triple loses the discount if swap-only refinement drops
    // even one venue. Pairs and singles are already searched separately.
    let discounted = k == 3 && gas.tri.is_some_and(|tri| tri < gas.dual);
    let min_per_leg = if discounted { U256::ONE } else { U256::ZERO };
    let mut alloc = vec![min_per_leg; k];
    let mut cur_costs = vec![U256::ZERO; k];
    let remaining = if discounted {
        for (pos, &idx) in subset.iter().enumerate() {
            cur_costs[pos] = oracles[idx].cost_wei(min_per_leg)?;
        }
        total_reth_out_wei
            .checked_sub(U256::from_u64(k as u64))
            .ok_or(ClDepthError::Overflow("seed_discounted_legs"))?
    } else {
        total_reth_out_wei
    };

    // Phase 1: discrete marginal-cost chunk allocation (bit-for-bit identical to Python).
    let mut num_chunks = grid_chunks.max(k * 4);
    let num_chunks_u256 = U256::from_u64(num_chunks as u64);
    if u256_gt(num_chunks_u256, remaining) {
        num_chunks = remaining
            .to_u64()
            .ok_or(ClDepthError::Overflow("num_chunks_u64"))? as usize;
    }
    let (base_chunk, rem) = if num_chunks == 0 {
        (U256::ZERO, 0)
    } else if let Some(tot128) = remaining.to_u128() {
        let nc = num_chunks as u128;
        (U256::from_u128(tot128 / nc), (tot128 % nc) as usize)
    } else {
        let (bc, rem_u256) = u256_div_rem_fast(remaining, U256::from_u64(num_chunks as u64))
            .ok_or(ClDepthError::DivisionByZero("chunk_split"))?;
        let r = rem_u256
            .to_u64()
            .ok_or(ClDepthError::Overflow("chunk_rem"))? as usize;
        (bc, r)
    };

    let mut cached_step_stack = [(U256::ZERO, U256::ZERO, U256::ZERO, U256::ZERO); 8];
    let mut cached_step_heap: Vec<(U256, U256, U256, U256)>;
    let cached_step: &mut [(U256, U256, U256, U256)] = if k <= 8 {
        &mut cached_step_stack[..k]
    } else {
        cached_step_heap = vec![(U256::ZERO, U256::ZERO, U256::ZERO, U256::ZERO); k];
        cached_step_heap.as_mut_slice()
    };

    let wad_u256 = U256::from_u128(WAD);

    for chunk_idx in 0..num_chunks {
        let mut chunk_rem = if chunk_idx < rem {
            u256_checked_add(base_chunk, U256::ONE)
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
                let headroom =
                    u256_checked_sub(oracles[o_idx].cap_reth_wei, alloc[pos]).unwrap_or(U256::ZERO);
                if headroom.is_zero() {
                    continue;
                }
                let step = if u256_lt(chunk_rem, headroom) {
                    chunk_rem
                } else {
                    headroom
                };
                let (new_cost, marginal_wad) = if cached_step[pos].0 == alloc[pos]
                    && cached_step[pos].1 == step
                    && !cached_step[pos].1.is_zero()
                {
                    (cached_step[pos].2, cached_step[pos].3)
                } else {
                    let next_alloc = u256_checked_add(alloc[pos], step)
                        .ok_or(ClDepthError::Overflow("greedy_next_alloc"))?;
                    let nc = oracles[o_idx].cost_wei(next_alloc)?;
                    let delta_cost = u256_checked_sub(nc, cur_costs[pos])
                        .ok_or(ClDepthError::Overflow("greedy_delta_cost"))?;
                    let mw = mul_div_up_fast(delta_cost, wad_u256, step)
                        .ok_or(ClDepthError::Overflow("greedy_marginal_wad"))?;
                    cached_step[pos] = (alloc[pos], step, nc, mw);
                    (nc, mw)
                };

                // `oracles` is strictly sorted ascending by venue name, so index order == venue order.
                let is_better = u256_lt(marginal_wad, best_marginal_wad)
                    || (marginal_wad == best_marginal_wad
                        && best_i.is_some_and(|bi| o_idx < subset[bi]));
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
            alloc[chosen] = u256_checked_add(alloc[chosen], best_step)
                .ok_or(ClDepthError::Overflow("greedy_alloc_add"))?;
            cur_costs[chosen] = best_new_cost;
            cached_step[chosen].1 = U256::ZERO;
            chunk_rem = u256_checked_sub(chunk_rem, best_step)
                .ok_or(ClDepthError::Overflow("greedy_chunk_sub"))?;
        }
    }

    let mut swap_cost = U256::ZERO;
    for pos in 0..k {
        if !alloc[pos].is_zero() {
            swap_cost = u256_checked_add(swap_cost, cur_costs[pos])
                .ok_or(ClDepthError::Overflow("greedy_swap_cost"))?;
        }
    }
    let greedy_all_in =
        u256_checked_add(swap_cost, gas_k).ok_or(ClDepthError::Overflow("greedy_all_in"))?;

    Ok(Some(GreedySubsetState {
        subset,
        min_per_leg,
        alloc,
        cur_costs,
        greedy_all_in,
    }))
}

#[allow(clippy::too_many_arguments)]
fn refine_subset_phase2(
    oracles: &[VenueCostOracle<'_>],
    mut state: GreedySubsetState,
    total_reth_out_wei: U256,
    grid_chunks: usize,
    gas: &RouteGasWei,
    gas_k: U256,
    cutoff: Option<U256>,
    pair_memo: &mut PairMemo,
) -> Result<Option<SubsetAllocation>, ClDepthError> {
    let k = state.subset.len();
    // Phase 2: pairwise exact integer coordinate-descent refinement (strictly convex polish).
    for round in 0..3 {
        let mut improved = false;
        for i in 0..k {
            for j in (i + 1)..k {
                let pair_total = u256_checked_add(state.alloc[i], state.alloc[j])
                    .ok_or(ClDepthError::Overflow("refine_pair_total"))?;
                if pair_total.is_zero() {
                    continue;
                }
                let idx_i = state.subset[i];
                let idx_j = state.subset[j];
                let cap_i = oracles[idx_i].cap_reth_wei;
                let cap_j = oracles[idx_j].cap_reth_wei;
                let lo = u256_checked_sub(pair_total, cap_j)
                    .unwrap_or(U256::ZERO)
                    .max(state.min_per_leg);
                let hi = pair_total
                    .checked_sub(state.min_per_leg)
                    .ok_or(ClDepthError::Overflow("refine_leg_minimum"))?
                    .min(cap_i);
                if !u256_lt(lo, hi) {
                    continue;
                }
                let old_pair_cost = u256_checked_add(state.cur_costs[i], state.cur_costs[j])
                    .ok_or(ClDepthError::Overflow("refine_old_cost"))?;
                let oracle_i = &oracles[idx_i];
                let oracle_j = &oracles[idx_j];
                let (new_x, new_pair_cost) = optimize_pair_exact_integer(
                    oracle_i,
                    oracle_j,
                    pair_total,
                    lo,
                    hi,
                    grid_chunks,
                    pair_memo,
                )?;
                if u256_lt(new_pair_cost, old_pair_cost) {
                    state.alloc[i] = new_x;
                    state.alloc[j] = u256_checked_sub(pair_total, new_x)
                        .ok_or(ClDepthError::Overflow("refine_new_j"))?;
                    state.cur_costs[i] = oracle_i.cost_wei(state.alloc[i])?;
                    state.cur_costs[j] = oracle_j.cost_wei(state.alloc[j])?;
                    improved = true;
                }
            }
        }
        if !improved {
            break;
        }
        // Sound post-round dual early-exit: after a refinement sweep the interior legs sit right
        // on the subset's true KKT multiplier, so dominated subsets can be proved infeasible vs
        // `cutoff` immediately without spending rounds 1 and 2.
        if round < 2
            && let Some(cut) = cutoff
        {
            let mut int_sum = U512::ZERO;
            let mut int_cnt: u64 = 0;
            for (pos, &o_idx) in state.subset.iter().enumerate() {
                let amt = state.alloc[pos];
                if u256_gt(amt, state.min_per_leg)
                    && u256_lt(amt, oracles[o_idx].cap_reth_wei)
                    && let Some(sp) = oracles[o_idx].pool.prefix.spot_price_at_reth_wad(amt)
                    && let Some(next_sum) = int_sum.checked_add(sp.to_u512())
                {
                    int_sum = next_sum;
                    int_cnt += 1;
                }
            }
            if int_cnt > 0
                && let Some(lam_post) =
                    u512_floor_div(int_sum, U512::from_u64(int_cnt)).and_then(|v| v.to_u256())
                && let Some(lb) = dual_subset_all_in_lb_at_lam(
                    oracles,
                    &state.subset,
                    total_reth_out_wei,
                    lam_post,
                    gas_k,
                )
                && u256_gt(lb, cut)
            {
                return Ok(None);
            }
        }
    }

    let mut active = Vec::with_capacity(k);
    let mut swap_cost = U256::ZERO;
    for (pos, &o_idx) in state.subset.iter().enumerate() {
        if !state.alloc[pos].is_zero() {
            active.push((o_idx, state.alloc[pos]));
            swap_cost = u256_checked_add(swap_cost, state.cur_costs[pos])
                .ok_or(ClDepthError::Overflow("subset_swap_cost"))?;
        }
    }
    if active.len() < 2 {
        return Ok(None);
    }
    let gas_cost = gas.split_cost(active.len())?;
    let all_in_cost = u256_checked_add(swap_cost, gas_cost)
        .ok_or(ClDepthError::Overflow("subset_all_in_cost"))?;
    Ok(Some((active, all_in_cost)))
}

fn build_legs_from_allocations(
    oracles: &[VenueCostOracle<'_>],
    ordered: &[(usize, U256)],
    gas: &RouteGasWei,
) -> Result<Vec<VenueSplitLeg>, ClDepthError> {
    // consider_split has already sorted the legs by output, then venue.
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
            marginal_gas_wei: gas.marginal(ordered.len(), idx, oracles[o_idx].pool.protocol)?,
            ticks_crossed,
        });
    }
    Ok(legs)
}

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
struct SplitCandidateKey {
    all_in_cost: U256,
    num_legs: usize,
    /// Oracle indices in sorted-leg order (strictly isomorphic to lexicographic venue names).
    venue_indices: Vec<usize>,
}

fn prepare_parsed_pools(
    pools: &[ClDepthPoolInput],
    tick_deltas_by_venue: Option<&BTreeMap<String, Vec<TickLiquidityDelta>>>,
    max_tick_steps: usize,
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
        let Some(parsed) = parse_usable_pool(pool, deltas, max_tick_steps)? else {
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
    pair_memo: &mut PairMemo,
    total_reth_out_wei: U256,
    exchange_rate_wad: U256,
    gas: &RouteGasWei,
    max_legs: usize,
    grid_chunks: usize,
) -> Result<MultiVenueSplitPlan, ClDepthError> {
    let mut oracles = Vec::with_capacity(parsed_pools.len());
    for (pool_idx, parsed) in parsed_pools.iter().enumerate() {
        let oracle = VenueCostOracle::new(pool_idx, parsed, total_reth_out_wei)?;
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
    // `oracles` is strictly sorted ascending by venue name, so index order == venue order.
    let mut best_single = None;
    for (idx, oracle) in oracles.iter().enumerate().filter(|(_, o)| o.can_fill_total) {
        let all_in = oracle
            .full_eth_in_wei
            .checked_add(gas.single_cost(oracle.pool.protocol))
            .ok_or(ClDepthError::Overflow("single_all_in_cost"))?;
        let key = (all_in, std::cmp::Reverse(oracle.cap_reth_wei), idx);
        if best_single.is_none_or(|best| key < best) {
            best_single = Some(key);
        }
    }
    let best_single_idx = best_single.map(|(_, _, idx)| idx);
    let best_single_cost = best_single.map(|(cost, _, _)| cost);

    // Track best multi-leg split candidate with zero String clones inside inner loops.
    let mut best_split_key: Option<SplitCandidateKey> = None;
    let mut best_split_allocs: Option<Vec<(usize, U256)>> = None;

    // Exact sound cutoff: any multi-leg candidate with provable `all_in_lb > cutoff` cannot win.
    let compute_cutoff = |split_key: &Option<SplitCandidateKey>| -> Option<U256> {
        let single_max_win = best_single_cost.and_then(|sc| u256_checked_sub(sc, U256::ONE));
        match (single_max_win, split_key.as_ref().map(|k| k.all_in_cost)) {
            (Some(s), Some(sp)) => Some(if u256_lt(s, sp) { s } else { sp }),
            (Some(s), None) => Some(s),
            (None, Some(sp)) => Some(sp),
            (None, None) => None,
        }
    };

    let consider_split = |best_split_key: &mut Option<SplitCandidateKey>,
                          best_split_allocs: &mut Option<Vec<(usize, U256)>>,
                          allocs: &[(usize, U256)],
                          all_in_cost: U256| {
        if let Some(existing) = best_split_key.as_ref()
            && (u256_gt(all_in_cost, existing.all_in_cost)
                || (all_in_cost == existing.all_in_cost && allocs.len() > existing.num_legs))
        {
            return;
        }
        let mut ordered = allocs.to_vec();
        ordered.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
        let key = SplitCandidateKey {
            all_in_cost,
            num_legs: ordered.len(),
            venue_indices: ordered.iter().map(|&(idx, _)| idx).collect(),
        };
        if best_split_key
            .as_ref()
            .is_none_or(|existing| key < *existing)
        {
            *best_split_key = Some(key);
            *best_split_allocs = Some(ordered);
        }
    };

    let wad_u256 = U256::from_u128(WAD);
    let build_dual_precomp = |lam: U256| -> Option<(U256, Vec<Option<U256>>)> {
        let lam_total_floor = mul_div_down_fast(lam, total_reth_out_wei, wad_u256)?;
        let defs = oracles
            .iter()
            .map(|o| o.pool.prefix.dual_deficit_exact(o.cap_reth_wei, lam))
            .collect();
        Some((lam_total_floor, defs))
    };

    let pick_interior_spot_lam = |allocs: &[(usize, U256)], min_leg: U256| -> Option<U256> {
        let mut int_sum = U512::ZERO;
        let mut int_cnt: u64 = 0;
        let mut all_sum = U512::ZERO;
        let mut all_cnt: u64 = 0;
        for &(o_idx, amt) in allocs {
            if amt.is_zero() {
                continue;
            }
            let Some(sp) = oracles[o_idx].pool.prefix.spot_price_at_reth_wad(amt) else {
                continue;
            };
            if let Some(next_all) = all_sum.checked_add(sp.to_u512()) {
                all_sum = next_all;
                all_cnt += 1;
            }
            if u256_gt(amt, min_leg)
                && u256_lt(amt, oracles[o_idx].cap_reth_wei)
                && let Some(next_int) = int_sum.checked_add(sp.to_u512())
            {
                int_sum = next_int;
                int_cnt += 1;
            }
        }
        if int_cnt > 0 {
            u512_floor_div(int_sum, U512::from_u64(int_cnt)).and_then(|v| v.to_u256())
        } else if all_cnt > 0 {
            u512_floor_div(all_sum, U512::from_u64(all_cnt)).and_then(|v| v.to_u256())
        } else {
            None
        }
    };

    let single_ref_lam: Option<U256> = best_single_idx.and_then(|idx| {
        oracles[idx]
            .pool
            .prefix
            .spot_price_at_reth_wad(total_reth_out_wei)
    });

    // Keep BOTH the best-single dual precomp AND the best-split dual precomp: every `lam > 0`
    // yields an independently sound lower bound, so `max(lb_single, lb_split)` strictly dominates.
    let single_dual_precomp: Option<(U256, Vec<Option<U256>>)> =
        single_ref_lam.and_then(build_dual_precomp);
    let mut best_split_ref_lam: Option<U256> = None;
    let mut split_dual_precomp: Option<(U256, Vec<Option<U256>>)> = None;

    let precomp_subset_lb = |single_pc: &Option<(U256, Vec<Option<U256>>)>,
                             split_pc: &Option<(U256, Vec<Option<U256>>)>,
                             subset: &[usize],
                             gas_wei: U256|
     -> Option<U256> {
        let lb_s = single_pc
            .as_ref()
            .and_then(|(lt, defs)| dual_subset_all_in_lb(*lt, defs, subset, gas_wei));
        let lb_p = split_pc
            .as_ref()
            .and_then(|(lt, defs)| dual_subset_all_in_lb(*lt, defs, subset, gas_wei));
        match (lb_s, lb_p) {
            (Some(a), Some(b)) => Some(if u256_gt(a, b) { a } else { b }),
            (Some(a), None) => Some(a),
            (None, Some(b)) => Some(b),
            (None, None) => None,
        }
    };

    // 2. Every feasible 2-venue split via exact convex integer search (with exact AM-GM pruning).
    let two = U256::from_u64(2);
    if max_legs >= 2 && oracles.len() >= 2 && total_reth_out_wei >= two {
        let out_minus_one = total_reth_out_wei
            .checked_sub(U256::ONE)
            .ok_or(ClDepthError::Overflow("pair_out_minus_one"))?;
        let n = oracles.len();
        let mut best_2leg_cost: Option<U256> = None;

        // Order pairs with the tightest precomputed dual lower bound first so the winning 2-leg
        // split tightens `cutoff` immediately. `consider_split` is a total order independent of order.
        let mut pair_order: Vec<(U256, usize, usize)> = Vec::with_capacity(n * (n - 1) / 2);
        for i in 0..n {
            for j in (i + 1)..n {
                let lb =
                    precomp_subset_lb(&single_dual_precomp, &split_dual_precomp, &[i, j], gas.dual)
                        .unwrap_or(U256::ZERO);
                pair_order.push((lb, i, j));
            }
        }
        pair_order.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| (a.1, a.2).cmp(&(b.1, b.2))));

        for (_, i, j) in pair_order {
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
            if let Some(cut) = compute_cutoff(&best_split_key)
                && let Some(lb) =
                    precomp_subset_lb(&single_dual_precomp, &split_dual_precomp, &[i, j], gas.dual)
                && u256_gt(lb, cut)
            {
                continue;
            }
            let (best_x, swap_cost) = optimize_pair_exact_integer(
                &oracles[i],
                &oracles[j],
                total_reth_out_wei,
                lo,
                hi,
                grid_chunks,
                pair_memo,
            )?;
            let other_x = total_reth_out_wei
                .checked_sub(best_x)
                .ok_or(ClDepthError::Overflow("pair_other_x"))?;
            let all_in_cost = swap_cost
                .checked_add(gas.dual)
                .ok_or(ClDepthError::Overflow("pair_all_in_cost"))?;
            let pair_allocs = [(i, best_x), (j, other_x)];
            if best_2leg_cost.is_none_or(|c| u256_lt(all_in_cost, c)) {
                best_2leg_cost = Some(all_in_cost);
                if let Some(lam) = pick_interior_spot_lam(&pair_allocs, U256::ONE)
                    && best_split_ref_lam != Some(lam)
                    && single_ref_lam != Some(lam)
                {
                    best_split_ref_lam = Some(lam);
                    split_dual_precomp = build_dual_precomp(lam);
                }
            }
            consider_split(
                &mut best_split_key,
                &mut best_split_allocs,
                &pair_allocs,
                all_in_cost,
            );
        }
    }

    // 3. Up to max_legs >= 3 via discrete marginal-cost allocation + pairwise refinement
    //    with 100% mathematically sound AM-GM Lagrangian dual pruning.
    //    Soundness of `gas_k = gas.split_cost(k)` for pruning:
    //    - Step 1 already evaluated every 1-leg venue, and Step 2 already globally optimized
    //      every feasible 2-leg pair (`optimize_pair_exact_integer` over all C(n, 2) pairs).
    //    - Therefore, a 3-pool subset in Step 3 (`k == 3`) can ONLY strictly beat
    //      `best_split_key` via a 3-non-zero-leg allocation, whose exact gas cost is ALWAYS
    //      `gas.split_cost(3)` (`gas.tri` when `route_gas` is set — including discounted
    //      `tri < dual` — and `2 * incremental_leg_gas * base_fee` in legacy mode).
    //    - For `k > 3`, `route_gas` is guaranteed `None` (`max_legs <= 3` enforced) so linear
    //      extra-leg gas is monotone non-decreasing and `gas.split_cost(k)` is exact for
    //      every `k`-leg allocation.
    if max_legs >= 3 && oracles.len() >= 3 {
        let n = oracles.len();
        let mut cap_sorted: Vec<usize> = (0..n).collect();
        cap_sorted.sort_by(|&ia, &ib| {
            oracles[ib]
                .cap_reth_wei
                .cmp(&oracles[ia].cap_reth_wei)
                .then_with(|| ia.cmp(&ib))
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
            let gas_k = gas.split_cost(k)?;
            let subsets = if comb_le_limit(n, k, MAX_EXHAUSTIVE_SUBSETS) {
                let all_indices: Vec<usize> = (0..n).collect();
                generate_combinations(&all_indices, k)
            } else {
                let by_marginal = match marginal_sorted_cache.as_ref() {
                    Some(cached) => cached.clone(),
                    None => {
                        let mut costs_one = Vec::with_capacity(n);
                        for oracle in &oracles {
                            costs_one.push(oracle.cost_wei(U256::ONE)?);
                        }
                        let mut sorted: Vec<usize> = (0..n).collect();
                        sorted.sort_by(|&ia, &ib| {
                            costs_one[ia]
                                .cmp(&costs_one[ib])
                                .then_with(|| {
                                    oracles[ib].cap_reth_wei.cmp(&oracles[ia].cap_reth_wei)
                                })
                                .then_with(|| ia.cmp(&ib))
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

            let mut survivors: Vec<(U256, GreedySubsetState)> = Vec::with_capacity(subsets.len());
            for subset in subsets {
                if sum_caps_u512(&oracles, &subset)? < total_reth_out_wei.to_u512() {
                    continue;
                }
                // O(1) pre-greedy sound dual pruning using exact k-leg gas!
                let lb0 =
                    precomp_subset_lb(&single_dual_precomp, &split_dual_precomp, &subset, gas_k);
                if let (Some(cut), Some(lb)) = (compute_cutoff(&best_split_key), lb0)
                    && u256_gt(lb, cut)
                {
                    continue;
                }
                if let Some(greedy_state) = greedy_subset_phase1(
                    &oracles,
                    subset,
                    total_reth_out_wei,
                    grid_chunks,
                    gas,
                    gas_k,
                )? {
                    let sort_lb = lb0.unwrap_or(greedy_state.greedy_all_in);
                    survivors.push((sort_lb, greedy_state));
                }
            }

            // Evaluate lowest-dual-bound (most promising) subsets FIRST so `best_split_key`
            // tightens `cutoff` immediately — even when coarse greedy chunks miss a small 3rd leg!
            // Tie-breaking in `consider_split` is a total order independent of evaluation order.
            survivors.sort_by(|a, b| {
                a.0.cmp(&b.0)
                    .then_with(|| a.1.greedy_all_in.cmp(&b.1.greedy_all_in))
            });

            for (_, state) in survivors {
                // Re-check O(1) dual lower bounds against updated cutoff & updated best-split lambda.
                if let Some(cut) = compute_cutoff(&best_split_key)
                    && let Some(lb0) = precomp_subset_lb(
                        &single_dual_precomp,
                        &split_dual_precomp,
                        &state.subset,
                        gas_k,
                    )
                    && u256_gt(lb0, cut)
                {
                    continue;
                }
                // Check subset's own interior-leg greedy dual bound (plus [lam_lo, lam_hi] bracket
                // probe) before running expensive Phase 2!
                if let Some(cut) = compute_cutoff(&best_split_key) {
                    let mut int_sum = U512::ZERO;
                    let mut int_cnt: u64 = 0;
                    let mut int_min = U256::MAX;
                    let mut int_max = U256::ZERO;
                    let mut all_sum = U512::ZERO;
                    let mut all_cnt: u64 = 0;
                    for (pos, &o_idx) in state.subset.iter().enumerate() {
                        let amt = state.alloc[pos];
                        if amt.is_zero() {
                            continue;
                        }
                        if let Some(sp) = oracles[o_idx].pool.prefix.spot_price_at_reth_wad(amt) {
                            if let Some(next_all) = all_sum.checked_add(sp.to_u512()) {
                                all_sum = next_all;
                                all_cnt += 1;
                            }
                            if u256_gt(amt, state.min_per_leg)
                                && u256_lt(amt, oracles[o_idx].cap_reth_wei)
                            {
                                if u256_lt(sp, int_min) {
                                    int_min = sp;
                                }
                                if u256_gt(sp, int_max) {
                                    int_max = sp;
                                }
                                if let Some(next_int) = int_sum.checked_add(sp.to_u512()) {
                                    int_sum = next_int;
                                    int_cnt += 1;
                                }
                            }
                        }
                    }
                    let lam_sub = if int_cnt > 0 {
                        u512_floor_div(int_sum, U512::from_u64(int_cnt)).and_then(|v| v.to_u256())
                    } else if all_cnt > 0 {
                        u512_floor_div(all_sum, U512::from_u64(all_cnt)).and_then(|v| v.to_u256())
                    } else {
                        None
                    };
                    if let Some(lam_sub) = lam_sub {
                        if let Some(lb1) = dual_subset_all_in_lb_at_lam(
                            &oracles,
                            &state.subset,
                            total_reth_out_wei,
                            lam_sub,
                            gas_k,
                        ) && u256_gt(lb1, cut)
                        {
                            continue;
                        }
                        // If interior spot prices diverge across greedy's coarse chunks, probe the
                        // tighter endpoint of [int_min, int_max] in O(k) to close coarse-greedy gap.
                        if int_cnt >= 2 && u256_lt(int_min, int_max) {
                            let half_lo = u512_floor_div(
                                int_min
                                    .to_u512()
                                    .checked_add(lam_sub.to_u512())
                                    .unwrap_or(U512::ZERO),
                                U512::from_u64(2),
                            )
                            .and_then(|v| v.to_u256());
                            let half_hi = u512_floor_div(
                                lam_sub
                                    .to_u512()
                                    .checked_add(int_max.to_u512())
                                    .unwrap_or(U512::ZERO),
                                U512::from_u64(2),
                            )
                            .and_then(|v| v.to_u256());
                            let mut pruned_by_bracket = false;
                            for probe_lam in [half_lo, half_hi].into_iter().flatten() {
                                if probe_lam != lam_sub
                                    && let Some(lb_p) = dual_subset_all_in_lb_at_lam(
                                        &oracles,
                                        &state.subset,
                                        total_reth_out_wei,
                                        probe_lam,
                                        gas_k,
                                    )
                                    && u256_gt(lb_p, cut)
                                {
                                    pruned_by_bracket = true;
                                    break;
                                }
                            }
                            if pruned_by_bracket {
                                continue;
                            }
                        }
                    }
                }
                let prev_best_cost = best_split_key.as_ref().map(|bk| bk.all_in_cost);
                let min_leg = state.min_per_leg;
                let cut_now = compute_cutoff(&best_split_key);
                if let Some((active, all_in)) = refine_subset_phase2(
                    &oracles,
                    state,
                    total_reth_out_wei,
                    grid_chunks,
                    gas,
                    gas_k,
                    cut_now,
                    pair_memo,
                )? {
                    consider_split(&mut best_split_key, &mut best_split_allocs, &active, all_in);
                    if prev_best_cost.is_none_or(|prev| u256_lt(all_in, prev))
                        && let Some(lam_new) = pick_interior_spot_lam(&active, min_leg)
                        && best_split_ref_lam != Some(lam_new)
                        && single_ref_lam != Some(lam_new)
                    {
                        best_split_ref_lam = Some(lam_new);
                        split_dual_precomp = build_dual_precomp(lam_new);
                    }
                }
            }
        }
    }

    // 4. Prefer the single venue on ties. Reconcile every winner, including
    // a rescue without a single-venue benchmark, to the same ranked cost.
    let (legs, ranked_cost, reason) = if let (Some(key), Some(allocs)) =
        (best_split_key, best_split_allocs)
        && best_single_cost.is_none_or(|single| key.all_in_cost < single)
    {
        let reason = if best_single_cost.is_some() {
            "split_beats_single_after_gas"
        } else {
            "split_rescued_unfillable_single_venue"
        };
        (
            build_legs_from_allocations(&oracles, &allocs, gas)?,
            key.all_in_cost,
            reason,
        )
    } else if let Some((cost, _, idx)) = best_single {
        (
            build_legs_from_allocations(&oracles, &[(idx, total_reth_out_wei)], gas)?,
            cost,
            "single_venue_optimal",
        )
    } else {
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
            reasons: vec![String::from("insufficient_multivenue_capacity")],
            execution_eligible: false,
            release_permitted: false,
        });
    };

    let mut total_eth_in = U256::ZERO;
    let mut total_extra_gas = U256::ZERO;
    let mut filled = U256::ZERO;
    for leg in &legs {
        total_eth_in = total_eth_in
            .checked_add(leg.eth_in_wei)
            .ok_or(ClDepthError::Overflow("plan_total_eth_in"))?;
        total_extra_gas = total_extra_gas
            .checked_add(leg.marginal_gas_wei)
            .ok_or(ClDepthError::Overflow("plan_total_extra_gas"))?;
        filled = filled
            .checked_add(leg.reth_out_wei)
            .ok_or(ClDepthError::Overflow("plan_total_reth_out"))?;
    }
    let all_in = total_eth_in
        .checked_add(total_extra_gas)
        .ok_or(ClDepthError::Overflow("plan_total_all_in"))?;
    if all_in != ranked_cost || filled != total_reth_out_wei {
        return Err(ClDepthError::InvalidInput(String::from(
            "ranked route does not reconcile to quoted legs and gas",
        )));
    }
    let eff_cost = mul_div_up_fast(all_in, wad_u256, total_reth_out_wei)
        .ok_or(ClDepthError::Overflow("plan_effective_cost_wad"))?;
    let savings = best_single_cost
        .unwrap_or(all_in)
        .checked_sub(all_in)
        .ok_or(ClDepthError::Overflow("plan_savings"))?;
    Ok(MultiVenueSplitPlan {
        total_reth_out_wei,
        total_eth_in_wei: Some(total_eth_in),
        total_extra_gas_wei: total_extra_gas,
        total_all_in_cost_wei: Some(all_in),
        effective_cost_wad: Some(eff_cost),
        spread_bps: Some(compute_spread_bps(exchange_rate_wad, eff_cost)?),
        is_split: legs.len() > 1,
        legs,
        best_single_venue: best_single_idx.map(|idx| oracles[idx].pool.venue.clone()),
        best_single_all_in_cost_wei: best_single_cost,
        savings_vs_best_single_wei: savings,
        feasible: true,
        reasons: vec![String::from(reason)],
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

    let gas = RouteGasWei::new(
        options.base_fee_wei,
        options.incremental_leg_gas,
        None,
        options.max_legs,
    )?;
    let parsed_pools =
        prepare_parsed_pools(pools, options.tick_deltas_by_venue, options.max_tick_steps)?;
    let mut pair_memo = PairMemo::with_capacity(64);

    optimize_multivenue_split_from_parsed(
        &parsed_pools,
        &mut pair_memo,
        total_reth_out_wei,
        exchange_rate_wad,
        &gas,
        options.max_legs,
        options.grid_chunks,
    )
}

/// Single-parse batched multi-size split ladder optimizer.
///
/// Pre-parses and validates all pools and multi-tick schedules ONCE, builds per-venue
/// `TickPrefixTable` schedules ONCE for O(1)/O(log T) exact-out lookups across all probe sizes,
/// and solves up to `MAX_SPLIT_LADDER_PROBE_SIZES` (`32`) probe sizes with 0-wei / 0-bps
/// bit-for-bit parity against `optimize_multivenue_split_exact_out` and Python
/// `cl_multitick_router.build_multivenue_split_ladder`.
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

    let gas = RouteGasWei::new(
        request.base_fee_wei,
        request.incremental_leg_gas,
        request.route_gas,
        request.max_legs,
    )?;
    let parsed_pools = prepare_parsed_pools(
        &request.pools,
        request.tick_deltas_by_venue.as_ref(),
        request.max_tick_steps,
    )?;
    let mut pair_memo = PairMemo::with_capacity(256);

    let mut ladder = Vec::with_capacity(request.probe_sizes_reth_wei.len());
    for &size in &request.probe_sizes_reth_wei {
        ladder.push(optimize_multivenue_split_from_parsed(
            &parsed_pools,
            &mut pair_memo,
            size,
            request.exchange_rate_wad,
            &gas,
            request.max_legs,
            request.grid_chunks,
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
            route_gas: None,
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

    fn route_gas_request(route_gas: &str) -> Result<ClSplitLadderRequest, serde_json::Error> {
        let mut request = serde_json::from_str::<ClSplitLadderRequest>(&format!(
            r#"{{"pools":[], "exchange_rate_wad":"{BLOCK_26698188_EXCHANGE_RATE_WAD}",
                "base_fee_wei":1000000000, "route_gas":{route_gas}}}"#
        ))?;
        request.pools = block_26698188_pools();
        Ok(request)
    }

    #[test]
    fn route_gas_reprices_single_and_keeps_swap_input_separate() {
        let mut req = route_gas_request(
            r#"{"single":500000,"ekubo_single":"100000","dual":550000,"tri":650000}"#,
        )
        .unwrap();
        req.probe_sizes_reth_wei.truncate(1);
        req.max_legs = 1;
        // The legacy swap-only winner at 0.1 rETH is UniV4. Ekubo wins after gas.
        req.incremental_leg_gas = U256::MAX;
        let plan = optimize_cl_split_ladder(&req).unwrap().ladder.remove(0);
        assert_eq!(
            plan.best_single_venue.as_deref(),
            Some(EKUBO_ETH_RETH_VENUE)
        );
        let gas = U256::from_u64(100_000_000_000_000);
        assert_eq!(plan.total_extra_gas_wei, gas);
        assert_eq!(plan.legs[0].marginal_gas_wei, gas);
        assert_eq!(plan.total_eth_in_wei, Some(plan.legs[0].eth_in_wei));
        let total = plan.legs[0].eth_in_wei.checked_add(gas).unwrap();
        assert_eq!(plan.total_all_in_cost_wei, Some(total));
        assert_eq!(plan.best_single_all_in_cost_wei, Some(total));
        let cost_wad = total.checked_mul(U256::from_u64(10)).unwrap();
        assert_eq!(plan.effective_cost_wad, Some(cost_wad));
        assert_eq!(
            plan.spread_bps,
            Some(compute_spread_bps(req.exchange_rate_wad, cost_wad).unwrap())
        );
        assert!(!plan.execution_eligible && !plan.release_permitted);
    }

    #[test]
    fn route_gas_strict_object_and_checked_totals() {
        for invalid in [
            "null",
            "[1,2,3,4]",
            r#"{"single":1,"ekubo_single":2,"dual":3}"#,
            r#"{"single":1,"ekubo_single":2,"dual":3,"tri":4,"other":5}"#,
            r#"{"single":1,"ekubo_single":2,"dual":3,"tri":4,"tri":5}"#,
            r#"{"single":-1,"ekubo_single":2,"dual":3,"tri":4}"#,
            r#"{"single":1,"ekubo_single":true,"dual":3,"tri":4}"#,
            r#"{"single":1,"ekubo_single":2,"dual":3.0,"tri":4}"#,
            r#"{"single":1,"ekubo_single":2,"dual":3,"tri":"04"}"#,
        ] {
            assert!(route_gas_request(invalid).is_err(), "{invalid}");
        }
        let mut req =
            route_gas_request(r#"{"single":1,"ekubo_single":0,"dual":2,"tri":3}"#).unwrap();
        req.max_legs = 4;
        assert!(optimize_cl_split_ladder(&req).is_err());
        req.max_legs = 3;
        req.base_fee_wei = U256::MAX;
        assert!(matches!(
            optimize_cl_split_ladder(&req),
            Err(ClDepthError::Overflow(_))
        ));

        // A valid gas product can still overflow when adding the swap input.
        let mut req =
            route_gas_request(r#"{"single":1,"ekubo_single":0,"dual":0,"tri":0}"#).unwrap();
        req.base_fee_wei = U256::MAX;
        assert!(matches!(
            optimize_cl_split_ladder(&req),
            Err(ClDepthError::Overflow("single_all_in_cost"))
        ));
    }

    #[test]
    fn route_gas_requires_a_strict_one_wei_split_advantage() {
        // Block 26,698,188: the 2 rETH split saves 13,390,350,693,506 wei before gas.
        let mut req =
            route_gas_request(r#"{"single":1,"ekubo_single":1,"dual":"13390350693507","tri":0}"#)
                .unwrap();
        req.base_fee_wei = U256::ONE;
        req.max_legs = 2;
        req.probe_sizes_reth_wei = vec![U256::from_u128(2 * WAD)];
        let tie = optimize_cl_split_ladder(&req).unwrap().ladder.remove(0);
        assert!(!tie.is_split);
        assert_eq!(tie.total_extra_gas_wei, U256::ONE);
        req.route_gas.as_mut().unwrap().dual = U256::from_u64(13_390_350_693_506);
        let cheaper = optimize_cl_split_ladder(&req).unwrap().ladder.remove(0);
        assert!(cheaper.is_split);
        assert_eq!(cheaper.savings_vs_best_single_wei, U256::ONE);
    }

    #[test]
    fn route_gas_dust_does_not_abort_the_ladder() {
        let mut req = route_gas_request(
            r#"{"single":215320,"ekubo_single":326836,"dual":263820,"tri":406678}"#,
        )
        .unwrap();
        req.base_fee_wei = U256::from_u64(27_000_000_000);
        req.probe_sizes_reth_wei =
            vec![U256::from_u64(3), U256::from_u64(1_000_000_000_000_000_000)];
        let plans = optimize_cl_split_ladder(&req).unwrap().ladder;
        assert_eq!(plans.len(), 2);
        let spread = plans[0].spread_bps.unwrap();
        assert!(spread < i128::from(i64::MIN));
        assert!(plans[1].feasible);
        let rate = U256::from_u64(BPS_SCALE);
        let limit = U256::from_u128(i128::MIN.unsigned_abs())
            .checked_add(rate)
            .unwrap();
        assert_eq!(compute_spread_bps(rate, limit).unwrap(), i128::MIN);
        assert!(compute_spread_bps(rate, limit.checked_add(U256::ONE).unwrap()).is_err());
    }

    #[test]
    fn route_gas_preserves_discounted_three_leg_candidates() {
        let mut req = route_gas_request(
            r#"{"single":215320,"ekubo_single":215320,"dual":263820,"tri":190000}"#,
        )
        .unwrap();
        req.pools.truncate(3);
        req.probe_sizes_reth_wei = vec![U256::from_u64(3), U256::from_u64(4), U256::from_u64(37)];
        for plan in optimize_cl_split_ladder(&req).unwrap().ladder {
            assert_eq!(plan.legs.len(), 3);
            assert!(plan.legs.iter().all(|leg| leg.reth_out_wei >= U256::ONE));
            assert_eq!(
                plan.total_extra_gas_wei,
                U256::from_u64(190_000_000_000_000)
            );
            assert!(plan.savings_vs_best_single_wei > U256::ZERO);
        }
        // At zero gas price there is no discount. The legacy allocation must survive.
        req.base_fee_wei = U256::ZERO;
        let free = optimize_cl_split_ladder(&req).unwrap();
        req.route_gas = None;
        assert_eq!(free, optimize_cl_split_ladder(&req).unwrap());
    }

    #[test]
    fn route_gas_uses_actual_leg_count_and_safe_pruning_floor() {
        // With the old 2-leg gas floor this cheaper three-leg route would be pruned.
        let mut req =
            route_gas_request(r#"{"single":1,"ekubo_single":2,"dual":10000000,"tri":10000}"#)
                .unwrap();
        req.probe_sizes_reth_wei = vec![U256::from_u128(5 * WAD), U256::from_u128(20 * WAD)];
        for plan in optimize_cl_split_ladder(&req).unwrap().ladder {
            let gas = U256::from_u64(10_000_000_000_000);
            assert_eq!(plan.legs.len(), 3);
            assert_eq!(plan.legs[0].marginal_gas_wei, U256::ZERO);
            assert_eq!(plan.legs[1].marginal_gas_wei, gas);
            assert_eq!(plan.legs[2].marginal_gas_wei, U256::ZERO);
            assert_eq!(plan.total_extra_gas_wei, gas);
            assert_eq!(
                plan.total_all_in_cost_wei,
                plan.total_eth_in_wei.unwrap().checked_add(gas)
            );
        }
        let mut req =
            route_gas_request(r#"{"single":1000,"ekubo_single":1000,"dual":2000,"tri":10000000}"#)
                .unwrap();
        req.probe_sizes_reth_wei = vec![U256::from_u128(2 * WAD)];
        let plan = optimize_cl_split_ladder(&req).unwrap().ladder.remove(0);
        assert_eq!(plan.legs.len(), 2);
        assert_eq!(plan.legs[0].marginal_gas_wei, U256::ZERO);
        assert_eq!(
            plan.legs[1].marginal_gas_wei,
            U256::from_u64(2_000_000_000_000)
        );
        assert_eq!(
            plan.savings_vs_best_single_wei,
            U256::from_u64(12_390_350_693_506)
        );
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
                route_gas: None,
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
            route_gas: None,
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
            route_gas: None,
            max_legs: DEFAULT_MAX_LEGS,
            grid_chunks: DEFAULT_GRID_CHUNKS,
            max_tick_steps: DEFAULT_MAX_TICK_STEPS,
            tick_deltas_by_venue: None,
        };
        assert!(optimize_cl_split_ladder(&bad_pf_req).is_err());
    }

    #[test]
    fn moller_granlund_reciprocals_and_specialized_dividers_exact_parity() {
        use crate::u256_math::div_rem_u512;

        let mut seed: u64 = 0x517c_c1b7_2722_0a95;
        let mut next_u64 = || -> u64 {
            seed = seed.wrapping_add(0x9e37_79b9_7f4a_7c15);
            let mut z = seed;
            z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
            z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
            z ^ (z >> 31)
        };

        // 1. reciprocal_2by1 & div2by1 across boundary + random divisors.
        let mut d_cases = vec![
            1u64 << 63,
            (1u64 << 63) + 1,
            (1u64 << 63) + 2,
            0x8000_0000_FFFF_FFFF,
            0x8000_0001_0000_0000,
            0xC000_0000_0000_0000,
            0xFFFF_FFFF_0000_0000,
            u64::MAX - 1,
            u64::MAX,
        ];
        for _ in 0..1_000 {
            d_cases.push(next_u64() | (1u64 << 63));
        }
        for &d in &d_cases {
            let v = reciprocal_2by1(d);
            let expected_v = (u128::MAX / u128::from(d) - (1u128 << 64)) as u64;
            assert_eq!(v, expected_v, "reciprocal_2by1 mismatch for d={d:#x}");

            for (u1, u0) in [
                (0u64, 0u64),
                (0, u64::MAX),
                (d - 1, 0),
                (d - 1, u64::MAX),
                (next_u64() % d, next_u64()),
            ] {
                let (q, r) = div2by1(u1, u0, d, v);
                let num = (u128::from(u1) << 64) | u128::from(u0);
                assert_eq!(u128::from(q), num / u128::from(d));
                assert_eq!(u128::from(r), num % u128::from(d));
            }
        }

        // 2. reciprocal_3by2 & div3by2 across extremes + random 128-bit normalized divisors.
        let two_192_minus_1 = U512([u64::MAX, u64::MAX, u64::MAX, 0, 0, 0, 0, 0]);
        let mut d128_cases = vec![
            (1u64 << 63, 0u64),
            (1u64 << 63, 1u64),
            (1u64 << 63, 1u64 << 63),
            (1u64 << 63, (1u64 << 63) + 1),
            (1u64 << 63, u64::MAX),
            (u64::MAX, 0),
            (u64::MAX, u64::MAX),
        ];
        for _ in 0..500 {
            d128_cases.push((next_u64() | (1u64 << 63), next_u64()));
        }
        for &(d1, d0) in &d128_cases {
            let v = reciprocal_3by2(d1, d0);
            let (q_ref, _) =
                div_rem_u512(two_192_minus_1, U512([d0, d1, 0, 0, 0, 0, 0, 0])).unwrap();
            assert_eq!(
                v, q_ref.0[0],
                "reciprocal_3by2 mismatch for ({d1:#x}, {d0:#x})"
            );

            let pairs = [
                (0u64, 0u64, 0u64),
                (d1 - 1, u64::MAX, u64::MAX),
                (d1, d0.saturating_sub(1), u64::MAX),
                (next_u64() % d1, next_u64(), next_u64()),
            ];
            for (u2, u1, u0) in pairs {
                if u2 > d1 || (u2 == d1 && u1 >= d0) {
                    continue;
                }
                let (q, r1, r0) = div3by2(u2, u1, u0, d1, d0, v);
                let (qr, rr) = div_rem_u512(
                    U512([u0, u1, u2, 0, 0, 0, 0, 0]),
                    U512([d0, d1, 0, 0, 0, 0, 0, 0]),
                )
                .unwrap();
                assert_eq!(qr, U512::from_u64(q));
                assert_eq!(rr, U512([r0, r1, 0, 0, 0, 0, 0, 0]));
            }
        }

        // 3. PrecompLiqDiv, PrecompFeeDiv, register-specialized dividers, and inline U256 ops.
        for _ in 0..500 {
            let rem = U256([next_u64(), next_u64() & 0xFFFF, 0, 0]);
            let liq_small = (next_u64() | 1) as u128;
            let liq_big = ((u128::from(next_u64() | 1)) << 64) | u128::from(next_u64());
            for (liq, q_shift) in [
                (liq_small, 96u32),
                (liq_small, 128u32),
                (liq_big, 96u32),
                (liq_big, 128u32),
            ] {
                let fast = PrecompLiqDiv::new(liq).ceil_div_shl(rem, q_shift);
                let num = rem.to_u512().checked_shl(q_shift).unwrap();
                let (q_ref, r_ref) = div_rem_u512(num, U512::from_u128(liq)).unwrap();
                let expected = q_ref.to_u256().and_then(|q| {
                    if r_ref.is_zero() {
                        Some(q)
                    } else {
                        q.checked_add(U256::ONE)
                    }
                });
                assert_eq!(fast, expected);
            }

            // PrecompFeeDiv: zero fee, UniV3/UniV4 pips, Ekubo Q64 (small & large fee_u64), >u128 no_fee.
            let nf = U256([next_u64(), next_u64(), 0, 0]);
            for (f_num, f_denom) in [
                (0u128, FEE_PIPS_DENOMINATOR),
                (100, FEE_PIPS_DENOMINATOR),
                (21_480, FEE_PIPS_DENOMINATOR),
                (999_999, FEE_PIPS_DENOMINATOR),
                (u128::from(EKUBO_ETH_RETH_FEE_U64), Q64),
                (Q64 - 1, Q64),
            ] {
                let fast = PrecompFeeDiv::new(f_num, f_denom).ceil_div(nf);
                let (q_ref, r_ref) = div_rem_u512(
                    mul_u256_to_u512(nf, U256::from_u128(f_denom)),
                    U512::from_u128(f_denom - f_num),
                )
                .unwrap();
                let expected = q_ref.to_u256().and_then(|q| {
                    if r_ref.is_zero() {
                        Some(q)
                    } else {
                        q.checked_add(U256::ONE)
                    }
                });
                assert_eq!(fast, expected);
            }

            // Register-specialized dividers vs div_rem_u512.
            let r0 = next_u64();
            let r1 = next_u64() & 0x3;
            let d0 = next_u64();
            let d1 = next_u64();
            let d2 = next_u64() | 1;
            let d3 = next_u64() | 1;

            let fast192 = ceil_div_shl192_by_3limb(r0, r1, d0, d1, d2);
            let (q192, rem192) = div_rem_u512(
                U512([0, 0, 0, r0, r1, 0, 0, 0]),
                U512([d0, d1, d2, 0, 0, 0, 0, 0]),
            )
            .unwrap();
            let exp192 = q192.to_u256().and_then(|q| {
                if rem192.is_zero() {
                    Some(q)
                } else {
                    q.checked_add(U256::ONE)
                }
            });
            assert_eq!(fast192, exp192);

            let fast256 = ceil_div_shl256_by_4limb(r0, r1, d0, d1, d2, d3);
            let (q256, rem256) = div_rem_u512(
                U512([0, 0, 0, 0, r0, r1, 0, 0]),
                U512([d0, d1, d2, d3, 0, 0, 0, 0]),
            )
            .unwrap();
            let exp256 = q256.to_u256().and_then(|q| {
                if rem256.is_zero() {
                    Some(q)
                } else {
                    q.checked_add(U256::ONE)
                }
            });
            assert_eq!(fast256, exp256);

            let a5 = [next_u64(), next_u64(), next_u64(), next_u64(), next_u64()];
            let fast5by3 = ceil_div_5limb_by_3limb_u256(a5, [d0, d1, d2]);
            let (q53, rem53) = div_rem_u512(
                U512([a5[0], a5[1], a5[2], a5[3], a5[4], 0, 0, 0]),
                U512([d0, d1, d2, 0, 0, 0, 0, 0]),
            )
            .unwrap();
            let exp53 = q53.to_u256().and_then(|q| {
                if rem53.is_zero() {
                    Some(q)
                } else {
                    q.checked_add(U256::ONE)
                }
            });
            assert_eq!(fast5by3, exp53);

            let x = U256([next_u64(), next_u64(), next_u64(), next_u64()]);
            let y = U256([next_u64(), next_u64(), next_u64(), next_u64()]);
            assert_eq!(u256_checked_add(x, y), x.checked_add(y));
            assert_eq!(u256_checked_sub(x, y), x.checked_sub(y));
            assert_eq!(u256_lt(x, y), x < y);
            assert_eq!(u256_le(x, y), x <= y);
            assert_eq!(u256_gt(x, y), x > y);
            assert_eq!(
                div_u256_by_3(x),
                div_rem_u512(x.to_u512(), U512::from_u64(3))
                    .unwrap()
                    .0
                    .to_u256()
                    .unwrap()
            );
        }
    }

    #[test]
    fn tick_prefix_table_exhaustive_differential_proof_vs_reference() {
        let mut seed: u64 = 0x243f_6a88_85a3_08d3;
        let mut next_u64 = || -> u64 {
            seed = seed.wrapping_add(0x9e37_79b9_7f4a_7c15);
            let mut z = seed;
            z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
            z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
            z ^ (z >> 31)
        };

        let assert_pool_matches_reference =
            |pool_in: &ClDepthPoolInput,
             deltas: &[TickLiquidityDelta],
             max_steps: usize,
             extra_sizes: &[U256],
             prng_samples: usize,
             next_u64: &mut dyn FnMut() -> u64| {
                let parsed = parse_usable_pool(pool_in, deltas, max_steps)
                    .unwrap()
                    .expect("usable pool");
                let mut probe_sizes: Vec<U256> =
                    vec![U256::ZERO, U256::ONE, U256::from_u64(2), U256::from_u64(17)];
                probe_sizes.extend_from_slice(extra_sizes);

                // Exact boundary sweep around every tick segment (`before + 1`, `mid`, `after - 1`, `after`, `after + 1`).
                for seg in &parsed.prefix.segments {
                    if let Some(p) = seg.cum_reth_before.checked_add(U256::ONE) {
                        probe_sizes.push(p);
                    }
                    if let Some(span) = seg.cum_reth_after.checked_sub(seg.cum_reth_before)
                        && let Some(half) = span.checked_shr(1)
                        && let Some(mid) = seg.cum_reth_before.checked_add(half)
                    {
                        probe_sizes.push(mid);
                    }
                    if let Some(m1) = seg.cum_reth_after.checked_sub(U256::ONE) {
                        probe_sizes.push(m1);
                    }
                    probe_sizes.push(seg.cum_reth_after);
                    if let Some(p1) = seg.cum_reth_after.checked_add(U256::ONE) {
                        probe_sizes.push(p1);
                    }
                }
                let max_cap = parsed.prefix.total_max_reth_out;
                if let Some(over) = max_cap.checked_add(U256::from_u128(1_000_000_000_000_000_000))
                {
                    probe_sizes.push(over);
                }

                // Deterministic PRNG sweep across [1, max_cap + 10%].
                if let Some(cap128) = max_cap.to_u128()
                    && cap128 > 0
                {
                    let upper = cap128.saturating_add(cap128 / 10).max(2);
                    for _ in 0..prng_samples {
                        let r = ((u128::from(next_u64()) << 64) | u128::from(next_u64())) % upper;
                        probe_sizes.push(U256::from_u128(r.max(1)));
                    }
                }

                for &size in &probe_sizes {
                    let prefix_res = parsed.prefix.walk_exact_out(size);
                    let ref_res = walk_cl_ticks_exact_out_reference(&parsed, size, max_steps);
                    assert_eq!(
                        prefix_res, ref_res,
                        "prefix vs reference mismatch on venue={} max_steps={} size={}",
                        parsed.venue, max_steps, size
                    );
                    if let Ok(walk) = prefix_res {
                        let fast_pair = parsed.prefix.quote_cost_and_ticks(size).unwrap();
                        if walk.remaining_reth_wei.is_zero() {
                            assert_eq!(fast_pair, Some((walk.eth_in_wei, walk.ticks_crossed)));
                        } else {
                            assert_eq!(fast_pair, None);
                        }
                    } else {
                        assert!(parsed.prefix.quote_cost_and_ticks(size).is_err());
                    }
                }
            };

        // 1. All 5 mainnet block 26,701,700 venues WITH protocol_fee & full 24-tick orderbook
        //    (including UniV4 c1acf514 protocol_fee=4,097,000 cliff at -1435 & e8cd99d0 protocol_fee=512,125 cliff at -3570).
        let pools_pf = block_26701700_pools(true);
        let deltas_26701700 = block_26701700_tick_deltas();
        for max_steps in [0usize, 1, 2, DEFAULT_MAX_TICK_STEPS] {
            for pool in &pools_pf {
                let venue_deltas = deltas_26701700
                    .get(&pool.venue)
                    .map(Vec::as_slice)
                    .unwrap_or(&[]);
                assert_pool_matches_reference(
                    pool,
                    venue_deltas,
                    max_steps,
                    &[],
                    150,
                    &mut next_u64,
                );
            }
        }

        // 2. Zero-liquidity mid-walk gap (L -> 0 -> L) and zero-start (0 -> L -> 0) on both orientations!
        let ekubo = &pools_pf[4];
        let ekubo_liq = ekubo.liquidity.unwrap() as i128;
        let gap_deltas = [
            TickLiquidityDelta::new(-161_000, ekubo_liq),
            TickLiquidityDelta::new(-160_000, -ekubo_liq),
            TickLiquidityDelta::new(-159_000, ekubo_liq),
        ];
        assert_pool_matches_reference(
            ekubo,
            &gap_deltas,
            DEFAULT_MAX_TICK_STEPS,
            &[],
            100,
            &mut next_u64,
        );

        let mut zero_start_ekubo = ekubo.clone();
        zero_start_ekubo.liquidity = Some(0);
        let zstart_deltas = [
            TickLiquidityDelta::new(-160_000, ekubo_liq),
            TickLiquidityDelta::new(-159_000, -ekubo_liq),
        ];
        assert_pool_matches_reference(
            &zero_start_ekubo,
            &zstart_deltas,
            DEFAULT_MAX_TICK_STEPS,
            &[],
            100,
            &mut next_u64,
        );

        let v3_100 = &pools_pf[0];
        let v3_liq = v3_100.liquidity.unwrap() as i128;
        let v3_gap = [
            TickLiquidityDelta::new(1_572, -v3_liq),
            TickLiquidityDelta::new(1_575, v3_liq),
            TickLiquidityDelta::new(1_578, -v3_liq),
        ];
        assert_pool_matches_reference(
            v3_100,
            &v3_gap,
            DEFAULT_MAX_TICK_STEPS,
            &[],
            100,
            &mut next_u64,
        );

        // 3. Tiny positive-liquidity segment with step_cap == 0 followed by positive-cap segment!
        let mut tiny_v3 = v3_100.clone();
        tiny_v3.liquidity = Some(10);
        let tiny_deltas = [
            TickLiquidityDelta::new(1_572, 100_000_000_000_000_000_000),
            TickLiquidityDelta::new(1_573, -100_000_000_000_000_000_010),
        ];
        assert_pool_matches_reference(
            &tiny_v3,
            &tiny_deltas,
            DEFAULT_MAX_TICK_STEPS,
            &[],
            50,
            &mut next_u64,
        );

        // 4. Deferred terminal_error: invalid liquidity_net at tick #1 fails ONLY when size > seg0 cap!
        let bad_second_tick = [
            TickLiquidityDelta::new(-160_000, ekubo_liq + 1),
            TickLiquidityDelta::new(-159_000, 0),
        ];
        assert_pool_matches_reference(
            ekubo,
            &bad_second_tick,
            DEFAULT_MAX_TICK_STEPS,
            &[U256::from_u128(100_000_000_000_000_000)],
            40,
            &mut next_u64,
        );
    }

    #[test]
    fn amgm_dual_lower_bound_soundness_proof() {
        let pools_pf = block_26701700_pools(true);
        let deltas = block_26701700_tick_deltas();
        let wad_u512 = U512::from_u128(WAD);

        for pool in &pools_pf {
            let venue_deltas = deltas.get(&pool.venue).map(Vec::as_slice).unwrap_or(&[]);
            let parsed = parse_usable_pool(pool, venue_deltas, DEFAULT_MAX_TICK_STEPS)
                .unwrap()
                .unwrap();
            let cap = parsed.prefix.total_max_reth_out;
            let spot0 = parsed.prefix.spot_price_at_reth_wad(U256::ZERO).unwrap();
            let spot_end = parsed.prefix.spot_price_at_reth_wad(cap).unwrap();
            let spot_mid = parsed
                .prefix
                .spot_price_at_reth_wad(cap.checked_shr(1).unwrap())
                .unwrap();

            // Test lambdas below spot0, at spot0, across interior, at spot_end, and above spot_end!
            let test_lams = [
                U256::ONE,
                spot0
                    .checked_sub(U256::from_u128(10_000_000_000_000_000))
                    .unwrap_or(U256::ONE),
                spot0,
                spot_mid,
                spot_end,
                spot_end
                    .checked_add(U256::from_u128(50_000_000_000_000_000))
                    .unwrap(),
            ];

            // Collect test y points across every segment + boundaries.
            let mut ys = vec![U256::ZERO, U256::ONE, cap];
            for seg in &parsed.prefix.segments {
                if let Some(p1) = seg.cum_reth_before.checked_add(U256::ONE) {
                    ys.push(p1);
                }
                if let Some(m1) = seg.cum_reth_after.checked_sub(U256::ONE) {
                    ys.push(m1);
                }
                ys.push(seg.cum_reth_after);
                if let Some(span) = seg.cum_reth_after.checked_sub(seg.cum_reth_before)
                    && let Some(mid) = seg
                        .cum_reth_before
                        .checked_add(span.checked_shr(1).unwrap())
                {
                    ys.push(mid);
                }
            }

            for &lam in &test_lams {
                let deficit = parsed
                    .prefix
                    .dual_deficit_exact(cap, lam)
                    .expect("dual_deficit_exact must succeed on mainnet pools");
                for &y in &ys {
                    let (cost, _) = parsed.prefix.quote_cost_and_ticks(y).unwrap().unwrap();
                    // Exact soundness inequality with ZERO slack:
                    //   C_p(y) + D_p(lam) >= lam * y / WAD
                    //   <=> (C_p(y) + D_p(lam)) * WAD >= lam * y
                    let lhs =
                        mul_u256_to_u512(cost.checked_add(deficit).unwrap(), U256::from_u128(WAD));
                    let rhs = mul_u256_to_u512(lam, y);
                    assert!(
                        lhs >= rhs,
                        "AM-GM dual soundness violation on venue={} lam={} y={}: lhs < rhs (wad={:?})",
                        parsed.venue,
                        lam,
                        y,
                        wad_u512
                    );
                }
            }
        }
    }

    /// Completely unpruned brute-force reference optimizer (evaluates EVERY 1-leg venue,
    /// EVERY feasible 2-leg pair, and EVERY feasible k-leg subset through full Phase 1 +
    /// 3-round Phase 2 with ZERO dual pruning) used to prove 0-wei exact parity of
    /// `gas.split_cost(k)` AM-GM pruning across normal, equal, discounted, and legacy schedules.
    fn optimize_multivenue_split_unpruned_reference(
        parsed_pools: &[ParsedPool],
        total_reth_out_wei: U256,
        exchange_rate_wad: U256,
        gas: &RouteGasWei,
        max_legs: usize,
        grid_chunks: usize,
    ) -> Result<MultiVenueSplitPlan, ClDepthError> {
        let mut oracles = Vec::with_capacity(parsed_pools.len());
        for (pool_idx, parsed) in parsed_pools.iter().enumerate() {
            let oracle = VenueCostOracle::new(pool_idx, parsed, total_reth_out_wei)?;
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

        let mut best_single = None;
        for (idx, oracle) in oracles.iter().enumerate().filter(|(_, o)| o.can_fill_total) {
            let all_in = oracle
                .full_eth_in_wei
                .checked_add(gas.single_cost(oracle.pool.protocol))
                .ok_or(ClDepthError::Overflow("single_all_in_cost"))?;
            let key = (all_in, std::cmp::Reverse(oracle.cap_reth_wei), idx);
            if best_single.is_none_or(|best| key < best) {
                best_single = Some(key);
            }
        }
        let best_single_idx = best_single.map(|(_, _, idx)| idx);
        let best_single_cost = best_single.map(|(cost, _, _)| cost);

        let mut best_split_key: Option<SplitCandidateKey> = None;
        let mut best_split_allocs: Option<Vec<(usize, U256)>> = None;
        let mut pair_memo = PairMemo::with_capacity(128);

        let consider_split = |best_split_key: &mut Option<SplitCandidateKey>,
                              best_split_allocs: &mut Option<Vec<(usize, U256)>>,
                              allocs: &[(usize, U256)],
                              all_in_cost: U256| {
            let mut ordered = allocs.to_vec();
            ordered.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
            let key = SplitCandidateKey {
                all_in_cost,
                num_legs: ordered.len(),
                venue_indices: ordered.iter().map(|&(idx, _)| idx).collect(),
            };
            if best_split_key
                .as_ref()
                .is_none_or(|existing| key < *existing)
            {
                *best_split_key = Some(key);
                *best_split_allocs = Some(ordered);
            }
        };

        let n = oracles.len();
        if max_legs >= 2 && n >= 2 && total_reth_out_wei >= U256::from_u64(2) {
            let out_minus_one = total_reth_out_wei.checked_sub(U256::ONE).unwrap();
            for i in 0..n {
                for j in (i + 1)..n {
                    let cap_a = oracles[i].cap_reth_wei;
                    let cap_b = oracles[j].cap_reth_wei;
                    if cap_a.to_u512().checked_add(cap_b.to_u512()).unwrap()
                        < total_reth_out_wei.to_u512()
                    {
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
                    let (best_x, swap_cost) = optimize_pair_exact_integer(
                        &oracles[i],
                        &oracles[j],
                        total_reth_out_wei,
                        lo,
                        hi,
                        grid_chunks,
                        &mut pair_memo,
                    )?;
                    let other_x = total_reth_out_wei.checked_sub(best_x).unwrap();
                    let all_in_cost = swap_cost.checked_add(gas.dual).unwrap();
                    consider_split(
                        &mut best_split_key,
                        &mut best_split_allocs,
                        &[(i, best_x), (j, other_x)],
                        all_in_cost,
                    );
                }
            }
        }

        if max_legs >= 3 && n >= 3 {
            let max_k = max_legs.min(n);
            let all_indices: Vec<usize> = (0..n).collect();
            for k in 3..=max_k {
                if total_reth_out_wei < U256::from_u64(k as u64) {
                    break;
                }
                let gas_k = gas.split_cost(k)?;
                for subset in generate_combinations(&all_indices, k) {
                    if sum_caps_u512(&oracles, &subset)? < total_reth_out_wei.to_u512() {
                        continue;
                    }
                    if let Some(greedy_state) = greedy_subset_phase1(
                        &oracles,
                        subset,
                        total_reth_out_wei,
                        grid_chunks,
                        gas,
                        gas_k,
                    )? && let Some((active, all_in)) = refine_subset_phase2(
                        &oracles,
                        greedy_state,
                        total_reth_out_wei,
                        grid_chunks,
                        gas,
                        gas_k,
                        None,
                        &mut pair_memo,
                    )? {
                        consider_split(
                            &mut best_split_key,
                            &mut best_split_allocs,
                            &active,
                            all_in,
                        );
                    }
                }
            }
        }

        let (legs, ranked_cost, reason) = if let (Some(key), Some(allocs)) =
            (best_split_key, best_split_allocs)
            && best_single_cost.is_none_or(|single| key.all_in_cost < single)
        {
            let reason = if best_single_cost.is_some() {
                "split_beats_single_after_gas"
            } else {
                "split_rescued_unfillable_single_venue"
            };
            (
                build_legs_from_allocations(&oracles, &allocs, gas)?,
                key.all_in_cost,
                reason,
            )
        } else if let Some((cost, _, idx)) = best_single {
            (
                build_legs_from_allocations(&oracles, &[(idx, total_reth_out_wei)], gas)?,
                cost,
                "single_venue_optimal",
            )
        } else {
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
                reasons: vec![String::from("insufficient_multivenue_capacity")],
                execution_eligible: false,
                release_permitted: false,
            });
        };

        let mut total_eth_in = U256::ZERO;
        let mut total_extra_gas = U256::ZERO;
        for leg in &legs {
            total_eth_in = total_eth_in.checked_add(leg.eth_in_wei).unwrap();
            total_extra_gas = total_extra_gas.checked_add(leg.marginal_gas_wei).unwrap();
        }
        let all_in = total_eth_in.checked_add(total_extra_gas).unwrap();
        assert_eq!(all_in, ranked_cost);
        let eff_cost = mul_div_up_fast(all_in, U256::from_u128(WAD), total_reth_out_wei).unwrap();
        let savings = best_single_cost
            .unwrap_or(all_in)
            .checked_sub(all_in)
            .unwrap();
        Ok(MultiVenueSplitPlan {
            total_reth_out_wei,
            total_eth_in_wei: Some(total_eth_in),
            total_extra_gas_wei: total_extra_gas,
            total_all_in_cost_wei: Some(all_in),
            effective_cost_wad: Some(eff_cost),
            spread_bps: Some(compute_spread_bps(exchange_rate_wad, eff_cost)?),
            is_split: legs.len() > 1,
            legs,
            best_single_venue: best_single_idx.map(|idx| oracles[idx].pool.venue.clone()),
            best_single_all_in_cost_wei: best_single_cost,
            savings_vs_best_single_wei: savings,
            feasible: true,
            reasons: vec![String::from(reason)],
            execution_eligible: false,
            release_permitted: false,
        })
    }

    #[test]
    fn route_gas_k_leg_pruning_matches_unpruned_brute_force_zero_wei() {
        let rate_26701700 = U256::from_u128(1_178_421_092_960_049_621);
        let pools_26701700 = block_26701700_pools(true);
        let deltas_26701700 = block_26701700_tick_deltas();
        let parsed_26701700 = prepare_parsed_pools(
            &pools_26701700,
            Some(&deltas_26701700),
            DEFAULT_MAX_TICK_STEPS,
        )
        .unwrap();

        let rate_26698188 = U256::from_u128(BLOCK_26698188_EXCHANGE_RATE_WAD);
        let pools_26698188 = block_26698188_pools();
        let parsed_26698188 =
            prepare_parsed_pools(&pools_26698188, None, DEFAULT_MAX_TICK_STEPS).unwrap();

        let schedules: [(&str, Option<ClRouteGas>, usize); 9] = [
            // Normal (tri > dual): Wave 18 Osaka mainnet calibration & steep tri variants.
            (
                "normal_wave18",
                Some(ClRouteGas {
                    single: U256::from_u64(215_320),
                    ekubo_single: U256::from_u64(326_836),
                    dual: U256::from_u64(263_820),
                    tri: U256::from_u64(406_678),
                }),
                3,
            ),
            (
                "normal_steep_tri",
                Some(ClRouteGas {
                    single: U256::from_u64(200_000),
                    ekubo_single: U256::from_u64(350_000),
                    dual: U256::from_u64(250_000),
                    tri: U256::from_u64(900_000),
                }),
                3,
            ),
            // Equal (tri == dual): flat split gas & uniform gas across all leg counts.
            (
                "equal_dual_tri",
                Some(ClRouteGas {
                    single: U256::from_u64(215_320),
                    ekubo_single: U256::from_u64(326_836),
                    dual: U256::from_u64(300_000),
                    tri: U256::from_u64(300_000),
                }),
                3,
            ),
            (
                "equal_all",
                Some(ClRouteGas {
                    single: U256::from_u64(250_000),
                    ekubo_single: U256::from_u64(250_000),
                    dual: U256::from_u64(250_000),
                    tri: U256::from_u64(250_000),
                }),
                3,
            ),
            // Discounted (tri < dual): mild, moderate, and extreme 3-leg discounts.
            (
                "discounted_mild",
                Some(ClRouteGas {
                    single: U256::from_u64(215_320),
                    ekubo_single: U256::from_u64(326_836),
                    dual: U256::from_u64(400_000),
                    tri: U256::from_u64(350_000),
                }),
                3,
            ),
            (
                "discounted_below_single",
                Some(ClRouteGas {
                    single: U256::from_u64(215_320),
                    ekubo_single: U256::from_u64(215_320),
                    dual: U256::from_u64(263_820),
                    tri: U256::from_u64(190_000),
                }),
                3,
            ),
            (
                "discounted_extreme",
                Some(ClRouteGas {
                    single: U256::from_u64(1),
                    ekubo_single: U256::from_u64(2),
                    dual: U256::from_u64(10_000_000),
                    tri: U256::from_u64(10_000),
                }),
                3,
            ),
            // Legacy linear incremental gas (route_gas = None) for k = 3 and k = 4.
            ("legacy_k3", None, 3),
            ("legacy_k4", None, 4),
        ];

        let base_fees = [
            U256::ZERO,
            U256::ONE,
            U256::from_u64(50_000_000),
            U256::from_u64(180_903_106),
            U256::from_u64(1_000_000_000),
            U256::from_u64(20_000_000_000),
        ];

        let sizes_26701700 = [
            U256::from_u64(3),
            U256::from_u64(37),
            U256::from_u128(100_000_000_000_000_000),
            U256::from_u128(1_000_000_000_000_000_000),
            U256::from_u128(2_000_000_000_000_000_000),
            U256::from_u128(5_000_000_000_000_000_000),
            U256::from_u128(20_000_000_000_000_000_000),
            U256::from_u128(50_000_000_000_000_000_000),
        ];

        let sizes_26698188 = [
            U256::from_u128(100_000_000_000_000_000),
            U256::from_u128(1_000_000_000_000_000_000),
            U256::from_u128(2_000_000_000_000_000_000),
            U256::from_u128(5_000_000_000_000_000_000),
            U256::from_u128(20_000_000_000_000_000_000),
        ];

        let inc_gas = U256::from_u64(48_500);
        for (label, route_gas, max_legs) in schedules {
            for &base_fee in &base_fees {
                let gas = RouteGasWei::new(base_fee, inc_gas, route_gas, max_legs).unwrap();
                let mut pair_memo = PairMemo::with_capacity(256);

                for &size in &sizes_26701700 {
                    let pruned = optimize_multivenue_split_from_parsed(
                        &parsed_26701700,
                        &mut pair_memo,
                        size,
                        rate_26701700,
                        &gas,
                        max_legs,
                        DEFAULT_GRID_CHUNKS,
                    )
                    .unwrap();
                    let unpruned = optimize_multivenue_split_unpruned_reference(
                        &parsed_26701700,
                        size,
                        rate_26701700,
                        &gas,
                        max_legs,
                        DEFAULT_GRID_CHUNKS,
                    )
                    .unwrap();
                    assert_eq!(
                        pruned, unpruned,
                        "0-wei parity mismatch on block 26701700 schedule={label} base_fee={base_fee} size={size}"
                    );
                }

                for &size in &sizes_26698188 {
                    let pruned = optimize_multivenue_split_from_parsed(
                        &parsed_26698188,
                        &mut pair_memo,
                        size,
                        rate_26698188,
                        &gas,
                        max_legs,
                        DEFAULT_GRID_CHUNKS,
                    )
                    .unwrap();
                    let unpruned = optimize_multivenue_split_unpruned_reference(
                        &parsed_26698188,
                        size,
                        rate_26698188,
                        &gas,
                        max_legs,
                        DEFAULT_GRID_CHUNKS,
                    )
                    .unwrap();
                    assert_eq!(
                        pruned, unpruned,
                        "0-wei parity mismatch on block 26698188 schedule={label} base_fee={base_fee} size={size}"
                    );
                }
            }
        }
    }
}
