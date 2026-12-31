//! Pure-integer, zero-float, checked-`U256`/`U512` Ethereum Mainnet
//! `ETH -> wstETH -> rETH` two-hop multi-tick exact-output quoter, best-pool selector,
//! and gas break-even evaluator.
//!
//! Maintains 0-wei bit-for-bit parity with `src/oasis_agent/fastpath/reth_wsteth_quoter.py`:
//! - **Leg 1 (Ekubo Core ETH / wstETH)**:
//!   `0x00000000000014aa86c5d3c41765bb24e11bd701`, pool `0xb89fdd4f...31a1`
//!   (`token0 = address(0)` native ETH, `token1 = wstETH`, `fee_u64 = 922_337_203_685_478`,
//!   `tick_spacing = 100`, Q128 fixed-point descending multi-tick stepper).
//! - **Leg 2a (Uniswap v4 primary wstETH / rETH)**:
//!   `0x000000000004444c5dc75cb358380d2e3de08a90`, pool `0xf24af07c...4f4d`
//!   (`currency0 = wstETH`, `currency1 = rETH`, `lp_fee = 100` pips, `tick_spacing = 1`,
//!   `hooks = address(0)`, Q96 fixed-point).
//! - **Leg 2b (Uniswap v4 secondary wstETH / rETH)**:
//!   `0x000000000004444c5dc75cb358380d2e3de08a90`, pool `0x5a28ed79...43cc`
//!   (`currency0 = wstETH`, `currency1 = rETH`, `lp_fee = 2500` pips, `tick_spacing = 25`,
//!   `hooks = address(0)`, Q96 fixed-point).
//!
//! Uniswap v4 stepping reproduces `@uniswap/v4-core` 1.0.2 `Pool.swap`,
//! `SwapMath.computeSwapStep`, `TickBitmap.nextInitializedTickWithinOneWord` (including
//! 256-tick bitmap word-boundary splits), and directional `ProtocolFeeLibrary.calculateSwapFee`
//! to 0 wei exactness.
//!
//! Safety invariants:
//! - Zero floating-point arithmetic (`f32`/`f64` are never used and JSON floats are rejected).
//! - All multiplications, shifts, divisions, and liquidity transitions use checked integer
//!   arithmetic (`u64`/`u128`/`i128`/`U256`/`U512`) with zero panics.
//! - Permanent asset-unit isolation: `"ETH_wei"` (Leg 1 input), `"wstETH_wei"` (Leg 1 output /
//!   Leg 2 input), and `"rETH_wei"` (Leg 2 output) are never conflated.
//! - Fail-closed on malformed JSON, unknown fields, non-canonical decimals/hex, bad pool IDs,
//!   wrong orientation/tokens/config, invalid protocol fees, tick/price mismatches,
//!   non-aligned/out-of-order/non-contiguous ticks, invalid cumulative liquidity transitions
//!   (`L_after < 0` or `>= 2^128`), and verified tick exhaustion (`"multi_tick_boundary"`).
//! - Zero signing, key, RPC, or broadcast authority: every output permanently locks
//!   `counts_toward_direct_5bps_gate = false`, `execution_eligible = false`,
//!   `release_permitted = false`, and `promotion_evaluated = false`.

use std::collections::BTreeMap;

use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use thiserror::Error;

use crate::cl_depth::{
    BPS_SCALE, EKUBO_MAX_TICK, EKUBO_MIN_TICK, FEE_PIPS_DENOMINATOR, MANTISSA_MASK, Q64,
    UINT96_MAX, UNISWAP_MAX_TICK, UNISWAP_MIN_TICK, UNIV4_MAX_PACKED_PROTOCOL_FEE,
    UNIV4_MAX_PROTOCOL_FEE_PIPS, WAD, calculate_univ4_swap_fee, ekubo_to_fixed_x128,
};
use crate::u256_math::{U256, U512, mul_u256_to_u512};

pub const WSTETH_TWO_HOP_SCHEMA: &str = "oasis.rust-wsteth-two-hop-eval.v1";
pub const WSTETH_TWO_HOP_COMPACT_SCHEMA: &str = "oasis.rust-wsteth-two-hop-eval.compact.v1";
pub const ETH_IN_UNIT: &str = "ETH_wei";
pub const WSTETH_INTERMEDIATE_UNIT: &str = "wstETH_wei";
pub const RETH_OUT_UNIT: &str = "rETH_wei";
pub const MULTITICK_BOUNDARY_STATUS: &str = "multi_tick_boundary";

pub const ZERO_ADDRESS: &str = "0x0000000000000000000000000000000000000000";
pub const EKUBO_CORE: &str = "0x00000000000014aa86c5d3c41765bb24e11bd701";
pub const UNIV4_POOL_MANAGER: &str = "0x000000000004444c5dc75cb358380d2e3de08a90";
pub const WSTETH_TOKEN: &str = "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0";
pub const RETH_TOKEN: &str = "0xae78736cd615f374d3085123a210448e74fc6393";

// Leg 1: Ekubo Core Ethereum Mainnet ETH / wstETH (0.50 bps, tick_spacing = 100).
pub const EKUBO_ETH_WSTETH_VENUE: &str = "ekubo_eth_wsteth_b89fdd4f";
pub const EKUBO_ETH_WSTETH_POOL_ID: &str =
    "0xb89fdd4fd0d3c76a4fd33d668df345c590e66a33a38d33d1a5fce19b441f31a1";
pub const EKUBO_ETH_WSTETH_FEE_U64: u64 = 922_337_203_685_478;
pub const EKUBO_ETH_WSTETH_TICK_SPACING: i32 = 100;
pub const EKUBO_ETH_WSTETH_POOL_CONFIG: &str =
    "0x0000000000000000000000000000000000000000000346dc5d63886680000064";

// Leg 2a: Uniswap v4 primary Ethereum Mainnet wstETH / rETH (lp_fee = 100, ts = 1).
pub const UNIV4_WSTETH_RETH_PRIMARY_VENUE: &str = "univ4_wsteth_reth_f24af07c";
pub const UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: &str =
    "0xf24af07c4397096fc200645ae2f8b2676428fdea5e52bdef7772827b095b4f4d";
pub const UNIV4_WSTETH_RETH_PRIMARY_LP_FEE: u32 = 100;
pub const UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING: i32 = 1;

// Leg 2b: Uniswap v4 secondary Ethereum Mainnet wstETH / rETH (lp_fee = 2500, ts = 25).
pub const UNIV4_WSTETH_RETH_SECONDARY_VENUE: &str = "univ4_wsteth_reth_5a28ed79";
pub const UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: &str =
    "0x5a28ed79bed5ce2fd1eb1ba211e7bcba143f0e51df390366a69a60ace80b43cc";
pub const UNIV4_WSTETH_RETH_SECONDARY_LP_FEE: u32 = 2_500;
pub const UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING: i32 = 25;

/// Canonical lexicographically sorted UniV4 `wstETH / rETH` Leg 2 pool IDs.
pub const CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS: [&str; 2] = [
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
];

pub const MIN_TICKS_PER_POOL: usize = 1;
pub const MAX_TICKS_PER_POOL: usize = 64;
pub const DEFAULT_MAX_TICKS_PER_POOL: usize = 8;
pub const MAX_SIZES_PER_BATCH: usize = 32;
pub const MAX_FROZEN_SEGMENTS: usize = 512;
pub const DEFAULT_ATOMIC_TWO_HOP_GAS: u64 = 250_000;
pub const DEFAULT_COMPETITOR_MEDIAN_GAS: u64 = 530_000;

const INT128_BOUND: u128 = 1u128 << 127;
const INT128_BOUND_U256: U256 = U256::from_u128(INT128_BOUND);
const EKUBO_GUARD_SCALE: U256 = U256::from_u128(100_000_000_000_000_000_000); // 10^20

#[derive(Clone, Copy, Debug)]
struct CanonicalV4PoolSpec {
    pool_id: &'static str,
    venue: &'static str,
    lp_fee: u32,
    tick_spacing: i32,
}

const CANONICAL_V4_SPECS: [CanonicalV4PoolSpec; 2] = [
    CanonicalV4PoolSpec {
        pool_id: UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
        venue: UNIV4_WSTETH_RETH_SECONDARY_VENUE,
        lp_fee: UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        tick_spacing: UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
    },
    CanonicalV4PoolSpec {
        pool_id: UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
        venue: UNIV4_WSTETH_RETH_PRIMARY_VENUE,
        lp_fee: UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        tick_spacing: UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
    },
];

fn lookup_canonical_v4_pool(pool_id: &str) -> Option<CanonicalV4PoolSpec> {
    CANONICAL_V4_SPECS
        .iter()
        .copied()
        .find(|spec| spec.pool_id == pool_id)
}

#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum WstethTwoHopError {
    #[error("invalid input: {0}")]
    InvalidInput(String),
    #[error("arithmetic overflow in {0}")]
    Overflow(&'static str),
    #[error("division by zero in {0}")]
    DivisionByZero(&'static str),
}

// --------------------------------------------------------------------------- signed U256

/// Exact arbitrary-sign 256-bit magnitude integer serialized as canonical base-10 decimal string.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SignedU256 {
    pub neg: bool,
    pub mag: U256,
}

impl SignedU256 {
    pub const ZERO: Self = Self {
        neg: false,
        mag: U256::ZERO,
    };

    #[must_use]
    pub fn from_diff(lhs: U256, rhs: U256) -> Self {
        if lhs >= rhs {
            Self {
                neg: false,
                mag: lhs.checked_sub(rhs).unwrap_or(U256::ZERO),
            }
        } else {
            Self {
                neg: true,
                mag: rhs.checked_sub(lhs).unwrap_or(U256::ZERO),
            }
        }
    }

    #[must_use]
    pub fn checked_sub_u256(self, rhs: U256) -> Option<Self> {
        if !self.neg {
            Some(Self::from_diff(self.mag, rhs))
        } else {
            let mag = self.mag.checked_add(rhs)?;
            Some(Self {
                neg: !mag.is_zero(),
                mag,
            })
        }
    }

    #[must_use]
    pub const fn is_positive(self) -> bool {
        !self.neg && !self.mag.is_zero()
    }

    #[must_use]
    pub fn to_dec_string(self) -> String {
        let mut buf = [0u8; 81];
        let idx = format_signed_u256_into(self.neg, self.mag, &mut buf);
        std::str::from_utf8(&buf[idx..])
            .expect("ASCII signed decimal digits")
            .to_owned()
    }
}

impl Serialize for SignedU256 {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let mut buf = [0u8; 81];
        let idx = format_signed_u256_into(self.neg, self.mag, &mut buf);
        let s = std::str::from_utf8(&buf[idx..]).expect("ASCII signed decimal digits");
        serializer.serialize_str(s)
    }
}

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
pub(crate) fn format_u256_into(val: U256, buf: &mut [u8]) -> usize {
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
fn format_signed_u256_into(neg: bool, mag: U256, buf: &mut [u8; 81]) -> usize {
    if mag.is_zero() {
        buf[80] = b'0';
        return 80;
    }
    let mut idx = format_u256_into(mag, buf);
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
fn serialize_opt_u256_fast<S: Serializer>(
    val: &Option<U256>,
    serializer: S,
) -> Result<S::Ok, S::Error> {
    match val {
        Some(v) => serialize_u256_fast(v, serializer),
        None => serializer.serialize_none(),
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

fn parse_strict_usize_str(s: &str) -> Result<usize, &'static str> {
    if !is_canonical_unsigned_decimal(s) {
        return Err("expected canonical unsigned base-10 integer string");
    }
    s.parse::<usize>().map_err(|_| "usize overflow")
}

fn parse_strict_u128_str(s: &str) -> Result<u128, &'static str> {
    if !is_canonical_unsigned_decimal(s) {
        return Err("expected canonical unsigned base-10 integer string");
    }
    s.parse::<u128>().map_err(|_| "u128 overflow")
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

            fn visit_f64<E: de::Error>(self, _v: f64) -> Result<Self::Value, E> {
                Err(E::custom("floating-point number not permitted"))
            }

            fn visit_bool<E: de::Error>(self, _v: bool) -> Result<Self::Value, E> {
                Err(E::custom("boolean not permitted where integer expected"))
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

            fn visit_f64<E: de::Error>(self, _v: f64) -> Result<Self::Value, E> {
                Err(E::custom("floating-point number not permitted"))
            }

            fn visit_bool<E: de::Error>(self, _v: bool) -> Result<Self::Value, E> {
                Err(E::custom("boolean not permitted where integer expected"))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_i128_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

mod serde_strict_u32 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &u32, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_u32(*val)
    }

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

struct StrictU32(u32);

impl<'de> Deserialize<'de> for StrictU32 {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        serde_strict_u32::deserialize(deserializer).map(Self)
    }
}

mod serde_strict_opt_u32 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &Option<u32>, serializer: S) -> Result<S::Ok, S::Error> {
        match val {
            Some(v) => serializer.serialize_u32(*v),
            None => serializer.serialize_none(),
        }
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<u32>, D::Error> {
        Option::<StrictU32>::deserialize(deserializer).map(|opt| opt.map(|v| v.0))
    }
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

mod serde_strict_u128 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &u128, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(&val.to_string())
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
                Err(E::custom("floating-point number not permitted"))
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
            Some(v) => serializer.serialize_str(&v.to_string()),
            None => serializer.serialize_none(),
        }
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<u128>, D::Error> {
        Option::<StrictU128>::deserialize(deserializer).map(|opt| opt.map(|v| v.0))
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

mod serde_strict_opt_u256 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &Option<U256>, serializer: S) -> Result<S::Ok, S::Error> {
        match val {
            Some(v) => serializer.serialize_str(&v.to_dec_string()),
            None => serializer.serialize_none(),
        }
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<U256>, D::Error> {
        Option::<StrictU256>::deserialize(deserializer).map(|opt| opt.map(|v| v.0))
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

fn default_true() -> bool {
    true
}

fn default_max_ticks() -> usize {
    DEFAULT_MAX_TICKS_PER_POOL
}

// --------------------------------------------------------------------------- public DTOs

/// One downward tick liquidity delta entry (`liquidity_net` applied as `L_after = L - net`).
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct WstethTickInput {
    #[serde(with = "serde_strict_i32")]
    pub tick: i32,
    #[serde(with = "serde_strict_i128")]
    pub liquidity_net: i128,
    #[serde(default = "default_true")]
    pub initialized: bool,
    #[serde(default, with = "serde_strict_opt_u128")]
    pub liquidity_gross: Option<u128>,
}

/// Verified Ekubo Core `ETH / wstETH` pool snapshot input (`0xb89fdd4f...31a1`).
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct EkuboWstethPoolInput {
    pub pool_id: String,
    #[serde(default)]
    pub venue: Option<String>,
    #[serde(default)]
    pub protocol: Option<String>,
    #[serde(default)]
    pub address: Option<String>,
    pub orientation: String,
    #[serde(default)]
    pub token0: Option<String>,
    #[serde(default)]
    pub token1: Option<String>,
    #[serde(default)]
    pub pool_config: Option<String>,
    #[serde(with = "serde_strict_i32")]
    pub tick_spacing: i32,
    #[serde(with = "serde_strict_u64")]
    pub fee_u64: u64,
    #[serde(with = "serde_strict_u128")]
    pub sqrt_ratio_raw: u128,
    #[serde(default, with = "serde_strict_opt_u256")]
    pub fixed_sqrt_ratio_x128: Option<U256>,
    #[serde(with = "serde_strict_i32")]
    pub tick: i32,
    #[serde(with = "serde_strict_u128")]
    pub liquidity: u128,
    #[serde(default, with = "serde_strict_opt_u32")]
    pub protocol_fee: Option<u32>,
    pub usable: bool,
    #[serde(default)]
    pub status: Option<String>,
}

/// Verified Uniswap v4 `wstETH / rETH` pool snapshot input (`0xf24af07c` or `0x5a28ed79`).
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct UniV4WstethPoolInput {
    pub pool_id: String,
    #[serde(default)]
    pub venue: Option<String>,
    #[serde(default)]
    pub protocol: Option<String>,
    #[serde(default)]
    pub address: Option<String>,
    pub orientation: String,
    #[serde(default)]
    pub currency0: Option<String>,
    #[serde(default)]
    pub currency1: Option<String>,
    #[serde(default)]
    pub token0: Option<String>,
    #[serde(default)]
    pub token1: Option<String>,
    #[serde(default)]
    pub hooks: Option<String>,
    #[serde(default, with = "serde_strict_opt_u32")]
    pub lp_fee_pips: Option<u32>,
    #[serde(default, with = "serde_strict_opt_u32")]
    pub fee_pips: Option<u32>,
    #[serde(default, with = "serde_strict_opt_u32")]
    pub lp_fee: Option<u32>,
    #[serde(with = "serde_strict_u32")]
    pub protocol_fee: u32,
    #[serde(default, with = "serde_strict_opt_u32")]
    pub swap_fee_pips: Option<u32>,
    #[serde(with = "serde_strict_i32")]
    pub tick_spacing: i32,
    #[serde(with = "serde_strict_u256")]
    pub sqrt_price_x96: U256,
    #[serde(with = "serde_strict_i32")]
    pub tick: i32,
    #[serde(with = "serde_strict_u128")]
    pub liquidity: u128,
    pub usable: bool,
    #[serde(default)]
    pub status: Option<String>,
}

/// Strict single-FFI batched request for `evaluate_wsteth_two_hop`.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct WstethTwoHopRequest {
    pub ekubo_pool: EkuboWstethPoolInput,
    pub v4_pools: Vec<UniV4WstethPoolInput>,
    #[serde(with = "serde_strict_vec_u256")]
    pub reth_out_sizes_wei: Vec<U256>,
    #[serde(default)]
    pub ekubo_ticks: Vec<WstethTickInput>,
    #[serde(default)]
    pub v4_ticks_by_pool: BTreeMap<String, Vec<WstethTickInput>>,
    #[serde(default = "default_max_ticks", with = "serde_strict_usize")]
    pub max_ticks: usize,
    #[serde(default, with = "serde_strict_opt_u256")]
    pub exchange_rate_wad: Option<U256>,
    #[serde(default, with = "serde_strict_opt_u64")]
    pub gas_used: Option<u64>,
    #[serde(default, with = "serde_strict_opt_u128")]
    pub base_fee_wei: Option<u128>,
    #[serde(default, with = "serde_strict_opt_u64")]
    pub atomic_gas_used: Option<u64>,
    #[serde(default, with = "serde_strict_opt_u64")]
    pub competitor_gas_used: Option<u64>,
    #[serde(default)]
    pub compact_wire: bool,
}

/// Leg 1 (`ETH -> wstETH` on Ekubo Core) exact-output quote details.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct Leg1EkuboQuote {
    pub pool_id: &'static str,
    pub venue: &'static str,
    pub protocol: &'static str,
    pub input_unit: &'static str,
    pub output_unit: &'static str,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub wsteth_out_wei: U256,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub eth_in_wei: Option<U256>,
    pub fee_u64: Option<u64>,
    pub ticks_crossed: usize,
    pub segments_used: usize,
    pub final_tick: Option<i32>,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub final_sqrt_price: Option<U256>,
    pub status: &'static str,
    pub counts_toward_direct_5bps_gate: bool,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
}

/// Leg 2 (`wstETH -> rETH` on Uniswap v4) exact-output quote details.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct Leg2UniV4Quote {
    pub pool_id: &'static str,
    pub venue: &'static str,
    pub protocol: &'static str,
    pub input_unit: &'static str,
    pub output_unit: &'static str,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub reth_out_wei: U256,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub wsteth_in_wei: Option<U256>,
    pub swap_fee_pips: Option<u32>,
    pub ticks_crossed: usize,
    pub segments_used: usize,
    pub final_tick: Option<i32>,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub final_sqrt_price: Option<U256>,
    pub status: &'static str,
    pub counts_toward_direct_5bps_gate: bool,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
}

/// Composed two-hop (`ETH -> wstETH -> rETH`) quote for one canonical UniV4 pool at one size.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct WstethTwoHopPoolQuote {
    pub eth_in_unit: &'static str,
    pub wsteth_intermediate_unit: &'static str,
    pub reth_out_unit: &'static str,
    pub leg1_pool_id: &'static str,
    pub leg1_venue: &'static str,
    pub leg2_pool_id: &'static str,
    pub leg2_venue: &'static str,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub reth_out_wei: U256,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub wsteth_intermediate_wei: Option<U256>,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub eth_in_wei: Option<U256>,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub effective_eth_per_reth_wad: Option<U256>,
    pub leg1_ticks_crossed: usize,
    pub leg2_ticks_crossed: usize,
    pub total_ticks_crossed: usize,
    pub leg1: Option<Leg1EkuboQuote>,
    pub leg2: Option<Leg2UniV4Quote>,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub exchange_rate_wad: Option<U256>,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub eth_redeemed_wei: Option<U256>,
    pub gross_spread_wei: Option<SignedU256>,
    pub gross_spread_bps: Option<i64>,
    pub gas_used: Option<u64>,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub base_fee_wei: Option<U256>,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub gas_cost_wei: Option<U256>,
    pub net_before_bribe_wei: Option<SignedU256>,
    pub gas_share_of_gross_bps: Option<u64>,
    pub status: &'static str,
    pub failed_leg: Option<&'static str>,
    pub counts_toward_direct_5bps_gate: bool,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
}

/// Pure-integer gas break-even comparison of an atomic 2-hop executor vs competitor median.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct GasBreakevenComparison {
    pub eth_in_unit: &'static str,
    pub reth_out_unit: &'static str,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub reth_out_wei: U256,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub eth_in_wei: U256,
    pub gross_spread_wei: SignedU256,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub base_fee_wei: U256,
    pub atomic_gas_used: u64,
    pub competitor_gas_used: u64,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub atomic_gas_cost_wei: U256,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub competitor_gas_cost_wei: U256,
    pub gas_savings_wei: SignedU256,
    pub atomic_net_before_bribe_wei: SignedU256,
    pub competitor_net_before_bribe_wei: SignedU256,
    pub atomic_breakeven_spread_bps: u64,
    pub competitor_breakeven_spread_bps: u64,
    pub atomic_profitable: bool,
    pub competitor_profitable: bool,
    pub counts_toward_direct_5bps_gate: bool,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
}

/// Best-pool selection across canonical UniV4 pools for one target `reth_out_wei` size.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct WstethTwoHopSizeSelection {
    pub eth_in_unit: &'static str,
    pub wsteth_intermediate_unit: &'static str,
    pub reth_out_unit: &'static str,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub reth_out_wei: U256,
    pub selected_v4_pool_id: Option<&'static str>,
    pub selected_v4_venue: Option<&'static str>,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub eth_in_wei: Option<U256>,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub wsteth_intermediate_wei: Option<U256>,
    pub selected_quote: Option<WstethTwoHopPoolQuote>,
    pub pool_quotes: BTreeMap<&'static str, WstethTwoHopPoolQuote>,
    pub gas_breakeven: Option<GasBreakevenComparison>,
    pub quoted_pool_count: usize,
    pub evaluated_pool_count: usize,
    pub status: &'static str,
    pub counts_toward_direct_5bps_gate: bool,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
}

/// Top-level batched response returned by `evaluate_wsteth_two_hop` and FFI.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct WstethTwoHopResponse {
    pub schema: &'static str,
    pub eth_in_unit: &'static str,
    pub wsteth_intermediate_unit: &'static str,
    pub reth_out_unit: &'static str,
    pub leg1_pool_id: &'static str,
    pub leg2_pool_ids: [&'static str; 2],
    pub max_ticks: usize,
    pub results: Vec<WstethTwoHopSizeSelection>,
    pub counts_toward_direct_5bps_gate: bool,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
    compact_wire: bool,
}

struct FastU256(U256);

impl Serialize for FastU256 {
    #[inline]
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serialize_u256_fast(&self.0, serializer)
    }
}

struct FastOptU256(Option<U256>);

impl Serialize for FastOptU256 {
    #[inline]
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serialize_opt_u256_fast(&self.0, serializer)
    }
}

struct CompactPoolQuote<'a>(&'a WstethTwoHopPoolQuote);

impl Serialize for CompactPoolQuote<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeSeq as _;
        let q = self.0;
        if q.status == "quoted"
            && q.failed_leg.is_none()
            && let (Some(l1), Some(l2), Some(wst), Some(eth_in), Some(eff)) = (
                &q.leg1,
                &q.leg2,
                q.wsteth_intermediate_wei,
                q.eth_in_wei,
                q.effective_eth_per_reth_wad,
            )
        {
            let mut seq = serializer.serialize_seq(Some(16))?;
            seq.serialize_element(&FastU256(wst))?;
            seq.serialize_element(&FastU256(eth_in))?;
            seq.serialize_element(&FastU256(eff))?;
            seq.serialize_element(&q.gross_spread_wei)?;
            seq.serialize_element(&q.gross_spread_bps)?;
            seq.serialize_element(&q.net_before_bribe_wei)?;
            seq.serialize_element(&q.gas_share_of_gross_bps)?;
            seq.serialize_element(&l1.ticks_crossed)?;
            seq.serialize_element(&l1.segments_used)?;
            seq.serialize_element(&l1.final_tick)?;
            seq.serialize_element(&FastOptU256(l1.final_sqrt_price))?;
            seq.serialize_element(&l2.swap_fee_pips)?;
            seq.serialize_element(&l2.ticks_crossed)?;
            seq.serialize_element(&l2.segments_used)?;
            seq.serialize_element(&l2.final_tick)?;
            seq.serialize_element(&FastOptU256(l2.final_sqrt_price))?;
            return seq.end();
        }
        match (&q.leg1, &q.leg2) {
            (None, None) => {
                let mut seq = serializer.serialize_seq(Some(2))?;
                seq.serialize_element(&q.status)?;
                seq.serialize_element(&q.failed_leg)?;
                seq.end()
            }
            (None, Some(l2)) => {
                let mut seq = serializer.serialize_seq(Some(4))?;
                seq.serialize_element(&q.status)?;
                seq.serialize_element(&q.failed_leg)?;
                seq.serialize_element(&l2.swap_fee_pips)?;
                seq.serialize_element(&l2.status)?;
                seq.end()
            }
            (Some(l1), Some(l2)) => {
                let mut seq = serializer.serialize_seq(Some(11))?;
                seq.serialize_element(&q.status)?;
                seq.serialize_element(&q.failed_leg)?;
                seq.serialize_element(&FastOptU256(q.wsteth_intermediate_wei))?;
                seq.serialize_element(&l2.swap_fee_pips)?;
                seq.serialize_element(&l2.ticks_crossed)?;
                seq.serialize_element(&l2.segments_used)?;
                seq.serialize_element(&l2.final_tick)?;
                seq.serialize_element(&FastOptU256(l2.final_sqrt_price))?;
                seq.serialize_element(&l2.status)?;
                seq.serialize_element(&l1.status)?;
                seq.serialize_element(&l1.fee_u64)?;
                seq.end()
            }
            (Some(_), None) => Err(serde::ser::Error::custom(
                "invalid pool quote state: leg1 present without leg2",
            )),
        }
    }
}

struct CompactBreakeven<'a>(&'a GasBreakevenComparison);

impl Serialize for CompactBreakeven<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeSeq as _;
        let be = self.0;
        let mut seq = serializer.serialize_seq(Some(6))?;
        seq.serialize_element(&be.atomic_net_before_bribe_wei)?;
        seq.serialize_element(&be.competitor_net_before_bribe_wei)?;
        seq.serialize_element(&be.atomic_breakeven_spread_bps)?;
        seq.serialize_element(&be.competitor_breakeven_spread_bps)?;
        seq.serialize_element(&be.atomic_profitable)?;
        seq.serialize_element(&be.competitor_profitable)?;
        seq.end()
    }
}

struct CompactRow<'a>(&'a WstethTwoHopSizeSelection);

impl Serialize for CompactRow<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeSeq as _;
        let row = self.0;
        let p0 = row
            .pool_quotes
            .get(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS[0])
            .ok_or_else(|| serde::ser::Error::custom("missing canonical secondary pool quote"))?;
        let p1 = row
            .pool_quotes
            .get(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS[1])
            .ok_or_else(|| serde::ser::Error::custom("missing canonical primary pool quote"))?;
        let sel_slot = row.selected_v4_pool_id.and_then(|pid| {
            CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS
                .iter()
                .position(|&c| c == pid)
        });
        let eth_redeemed = p0.eth_redeemed_wei.or(p1.eth_redeemed_wei);
        let be = row.gas_breakeven.as_ref().map(CompactBreakeven);

        let mut seq = serializer.serialize_seq(Some(8))?;
        seq.serialize_element(&FastU256(row.reth_out_wei))?;
        seq.serialize_element(&sel_slot)?;
        seq.serialize_element(&row.quoted_pool_count)?;
        seq.serialize_element(&row.status)?;
        seq.serialize_element(&CompactPoolQuote(p0))?;
        seq.serialize_element(&CompactPoolQuote(p1))?;
        seq.serialize_element(&FastOptU256(eth_redeemed))?;
        seq.serialize_element(&be)?;
        seq.end()
    }
}

struct CompactRows<'a>(&'a [WstethTwoHopSizeSelection]);

impl Serialize for CompactRows<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeSeq as _;
        let mut seq = serializer.serialize_seq(Some(self.0.len()))?;
        for row in self.0 {
            seq.serialize_element(&CompactRow(row))?;
        }
        seq.end()
    }
}

struct CompactMeta<'a>(&'a WstethTwoHopResponse);

impl Serialize for CompactMeta<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeSeq as _;
        let resp = self.0;
        let first_pq = resp
            .results
            .first()
            .and_then(|r| r.pool_quotes.get(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS[0]));
        let ex_rate = first_pq.and_then(|q| q.exchange_rate_wad);
        let gas_used = first_pq.and_then(|q| q.gas_used);
        let base_fee = first_pq.and_then(|q| q.base_fee_wei);
        let gas_cost = resp.results.iter().find_map(|r| {
            r.pool_quotes.values().find_map(|q| {
                if q.status == "quoted" {
                    q.gas_cost_wei
                } else {
                    None
                }
            })
        });
        let first_be = resp.results.iter().find_map(|r| r.gas_breakeven.as_ref());

        let mut seq = serializer.serialize_seq(Some(9))?;
        seq.serialize_element(&FastOptU256(ex_rate))?;
        seq.serialize_element(&gas_used)?;
        seq.serialize_element(&FastOptU256(base_fee))?;
        seq.serialize_element(&FastOptU256(gas_cost))?;
        seq.serialize_element(&first_be.map(|b| b.atomic_gas_used))?;
        seq.serialize_element(&first_be.map(|b| b.competitor_gas_used))?;
        seq.serialize_element(&FastOptU256(first_be.map(|b| b.atomic_gas_cost_wei)))?;
        seq.serialize_element(&FastOptU256(first_be.map(|b| b.competitor_gas_cost_wei)))?;
        seq.serialize_element(&first_be.map(|b| b.gas_savings_wei))?;
        seq.end()
    }
}

impl Serialize for WstethTwoHopResponse {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeStruct as _;
        if self.compact_wire {
            let mut st = serializer.serialize_struct("WstethTwoHopResponseCompact", 16)?;
            st.serialize_field("schema", WSTETH_TWO_HOP_COMPACT_SCHEMA)?;
            st.serialize_field("eth_in_unit", self.eth_in_unit)?;
            st.serialize_field("wsteth_intermediate_unit", self.wsteth_intermediate_unit)?;
            st.serialize_field("reth_out_unit", self.reth_out_unit)?;
            st.serialize_field("leg1_pool_id", self.leg1_pool_id)?;
            st.serialize_field("leg1_venue", EKUBO_ETH_WSTETH_VENUE)?;
            st.serialize_field("leg1_fee_u64", &EKUBO_ETH_WSTETH_FEE_U64)?;
            st.serialize_field("leg2_pool_ids", &self.leg2_pool_ids)?;
            st.serialize_field(
                "leg2_venues",
                &[
                    UNIV4_WSTETH_RETH_SECONDARY_VENUE,
                    UNIV4_WSTETH_RETH_PRIMARY_VENUE,
                ],
            )?;
            st.serialize_field("max_ticks", &self.max_ticks)?;
            st.serialize_field("meta", &CompactMeta(self))?;
            st.serialize_field("rows", &CompactRows(&self.results))?;
            st.serialize_field(
                "counts_toward_direct_5bps_gate",
                &self.counts_toward_direct_5bps_gate,
            )?;
            st.serialize_field("execution_eligible", &self.execution_eligible)?;
            st.serialize_field("release_permitted", &self.release_permitted)?;
            st.serialize_field("promotion_evaluated", &self.promotion_evaluated)?;
            return st.end();
        }
        let mut st = serializer.serialize_struct("WstethTwoHopResponse", 12)?;
        st.serialize_field("schema", self.schema)?;
        st.serialize_field("eth_in_unit", self.eth_in_unit)?;
        st.serialize_field("wsteth_intermediate_unit", self.wsteth_intermediate_unit)?;
        st.serialize_field("reth_out_unit", self.reth_out_unit)?;
        st.serialize_field("leg1_pool_id", self.leg1_pool_id)?;
        st.serialize_field("leg2_pool_ids", &self.leg2_pool_ids)?;
        st.serialize_field("max_ticks", &self.max_ticks)?;
        st.serialize_field("results", &self.results)?;
        st.serialize_field(
            "counts_toward_direct_5bps_gate",
            &self.counts_toward_direct_5bps_gate,
        )?;
        st.serialize_field("execution_eligible", &self.execution_eligible)?;
        st.serialize_field("release_permitted", &self.release_permitted)?;
        st.serialize_field("promotion_evaluated", &self.promotion_evaluated)?;
        st.end()
    }
}

// --------------------------------------------------------------------------- internal validated state

#[derive(Clone, Copy, Debug)]
struct ParsedTick {
    tick: i32,
    liquidity_net: i128,
    initialized: bool,
}

#[derive(Clone, Copy, Debug)]
struct TickSegment {
    tick_lower: i32,
    tick_upper: i32,
    sqrt_price_start: U256,
    sqrt_price_end: U256,
    sqrt_price_tick_upper: U256,
    liquidity: u128,
    liq_div: Option<PrecompDivU128>,
    sqrt_start_div: Option<PrecompDivU128>,
    fee_num: u128,
    fee_den: u128,
    fraction_bits: u32,
    crosses_initialized: bool,
    verified_lower_boundary: bool,
    step_cap: U256,
    full_step_cost: Option<U256>,
    prefix_cap_before: U512,
    prefix_cap_after: U512,
    prefix_cost_before: Option<U256>,
    prefix_ticks_before: usize,
}

struct SegmentSpec {
    tick_lower: i32,
    tick_upper: i32,
    sqrt_price_start: U256,
    sqrt_price_end: U256,
    sqrt_price_tick_upper: U256,
    liquidity: u128,
    fee_num: u128,
    fee_den: u128,
    is_ekubo: bool,
    crosses_initialized: bool,
    verified_lower_boundary: bool,
}

fn make_segment(spec: SegmentSpec) -> Result<TickSegment, WstethTwoHopError> {
    let SegmentSpec {
        tick_lower,
        tick_upper,
        sqrt_price_start,
        sqrt_price_end,
        sqrt_price_tick_upper,
        liquidity,
        fee_num,
        fee_den,
        is_ekubo,
        crosses_initialized,
        verified_lower_boundary,
    } = spec;
    let (step_cap, full_step_cost) = if liquidity == 0 {
        (U256::ZERO, None)
    } else {
        let cap = if is_ekubo {
            let diff = sqrt_price_start
                .checked_sub(sqrt_price_end)
                .ok_or(WstethTwoHopError::Overflow("ekubo_step_cap_diff"))?;
            let prod = mul_u256_to_u512_fast(U256::from_u128(liquidity), diff);
            prod.checked_shr(128)
                .and_then(|v| v.to_u256())
                .ok_or(WstethTwoHopError::Overflow("ekubo_step_cap"))?
        } else {
            amount1_delta_down_fast(sqrt_price_end, sqrt_price_start, liquidity)?
        };
        let full_cost = if verified_lower_boundary {
            Some(step_segment_cost(
                is_ekubo,
                sqrt_price_start,
                sqrt_price_end,
                liquidity,
                fee_num,
                fee_den,
            )?)
        } else {
            None
        };
        (cap, full_cost)
    };
    let liq_div = if liquidity > 0 {
        Some(PrecompDivU128::new(liquidity))
    } else {
        None
    };
    let sqrt_start_div = if !is_ekubo {
        sqrt_price_start
            .to_u128()
            .filter(|&v| v > 0)
            .map(PrecompDivU128::new)
    } else {
        None
    };
    Ok(TickSegment {
        tick_lower,
        tick_upper,
        sqrt_price_start,
        sqrt_price_end,
        sqrt_price_tick_upper,
        liquidity,
        liq_div,
        sqrt_start_div,
        fee_num,
        fee_den,
        fraction_bits: if is_ekubo { 128 } else { 96 },
        crosses_initialized,
        verified_lower_boundary,
        step_cap,
        full_step_cost,
        prefix_cap_before: U512::ZERO,
        prefix_cap_after: step_cap.to_u512(),
        prefix_cost_before: Some(U256::ZERO),
        prefix_ticks_before: 0,
    })
}

fn finalize_segment_prefixes(segments: &mut [TickSegment], init_crossed: usize) -> bool {
    let mut cum_cap = U512::ZERO;
    let mut cum_cost: Option<U256> = Some(U256::ZERO);
    let mut cum_ticks = init_crossed;
    for seg in segments.iter_mut() {
        seg.prefix_cap_before = cum_cap;
        seg.prefix_cost_before = cum_cost;
        seg.prefix_ticks_before = cum_ticks;
        cum_cap = cum_cap
            .checked_add(seg.step_cap.to_u512())
            .unwrap_or(U512::MAX);
        seg.prefix_cap_after = cum_cap;
        if seg.liquidity > 0 {
            cum_cost = match (cum_cost, seg.full_step_cost) {
                (Some(c), Some(sc)) => c.checked_add(sc),
                _ => None,
            };
        }
        if seg.crosses_initialized {
            cum_ticks = cum_ticks.saturating_add(1);
        }
    }
    cum_cost.is_none()
}

#[derive(Clone, Debug)]
struct ValidatedEkuboPool {
    tick: i32,
    sqrt_price: U256,
    tick_lower_price: U256,
    liquidity: u128,
    ekubo_guard: U256,
}

#[derive(Clone, Debug)]
struct ValidatedV4Pool {
    spec: CanonicalV4PoolSpec,
    swap_fee: u32,
    tick: i32,
    sqrt_price: U256,
    tick_lower_price: U256,
    liquidity: u128,
}

enum PreparedEkubo {
    Ready {
        segments: Vec<TickSegment>,
        init_crossed: usize,
        total_cost_overflowed: bool,
    },
    Unavailable {
        fee_u64: Option<u64>,
        status: &'static str,
    },
}

enum PreparedV4 {
    Ready {
        spec: CanonicalV4PoolSpec,
        swap_fee: u32,
        segments: Vec<TickSegment>,
        init_crossed: usize,
        total_cost_overflowed: bool,
    },
    Unavailable {
        spec: CanonicalV4PoolSpec,
        swap_fee: Option<u32>,
        status: &'static str,
    },
    Missing(CanonicalV4PoolSpec),
    Duplicate(CanonicalV4PoolSpec),
}

// --------------------------------------------------------------------------- fast checked arithmetic & tick math

const UNISWAP_TICK_RATIOS: [u128; 20] = [
    0xFFFCB933BD6FAD37AA2D162D1A594001,
    0xFFF97272373D413259A46990580E213A,
    0xFFF2E50F5F656932EF12357CF3C7FDCC,
    0xFFE5CACA7E10E4E61C3624EAA0941CD0,
    0xFFCB9843D60F6159C9DB58835C926644,
    0xFF973B41FA98C081472E6896DFB254C0,
    0xFF2EA16466C96A3843EC78B326B52861,
    0xFE5DEE046A99A2A811C461F1969C3053,
    0xFCBE86C7900A88AEDCFFC83B479AA3A4,
    0xF987A7253AC413176F2B074CF7815E54,
    0xF3392B0822B70005940C7A398E4B70F3,
    0xE7159475A2C29B7443B29C7FA6E889D9,
    0xD097F3BDFD2022B8845AD8F792AA5825,
    0xA9F746462D870FDF8A65DC1F90E061E5,
    0x70D869A156D2A1B890BB3DF62BAF32F7,
    0x31BE135F97D08FD981231505542FCFA6,
    0x9AA508B5B7A84E1C677DE54F3E99BC9,
    0x5D6AF8DEDB81196699C329225EE604,
    0x2216E584F5FA1EA926041BEDFE98,
    0x48A170391F7DC42444E8FA2,
];

const EKUBO_Q192: U256 = U256([0, 0, 0, 1]);
const EKUBO_Q384: U512 = U512([0, 0, 0, 0, 0, 0, 1, 0]);
const EKUBO_TICK_RATIOS_Q192: [U256; 27] = [
    U256([
        0x8420_64fb_0a19_eff0,
        0x7cbb_2510_d893_283a,
        0xffff_f79c_8499_329c,
        0,
    ]),
    U256([
        0xab95_eb38_2fa1_5a94,
        0x134b_4ff3_764f_e40f,
        0xffff_ef39_0978_c398,
        0,
    ]),
    U256([
        0x23b5_f4f0_1107_702c,
        0x54bd_3dc8_28e9_76c9,
        0xffff_de72_140b_00a3,
        0,
    ]),
    U256([
        0x4e6d_af7a_fa86_a459,
        0x98ad_6318_193c_0b18,
        0xffff_bce4_2c7b_e6c9,
        0,
    ]),
    U256([
        0xd522_6065_9ea3_bf97,
        0xa32d_9778_ecee_f97b,
        0xffff_79c8_6a8f_6150,
        0,
    ]),
    U256([
        0x2323_f737_0c72_c824,
        0xba1b_3dbb_5f8f_5974,
        0xfffe_f391_1b7c_ff24,
        0,
    ]),
    U256([
        0xbc4a_3f8e_49d1_5f0b,
        0xea8f_eece_3b5f_13c7,
        0xfffd_e723_5072_5cc4,
        0,
    ]),
    U256([
        0xdf55_98c9_f261_613f,
        0x247a_c876_95d5_3c5f,
        0xfffb_ce4b_06c1_96e9,
        0,
    ]),
    U256([
        0x7c7a_b0e7_baff_1ed4,
        0xe855_6cea_23cd_baa5,
        0xfff7_9ca7_a4d1_bf1e,
        0,
    ]),
    U256([
        0xdec9_bc13_0284_80c0,
        0x7530_f207_142a_5763,
        0xffef_3995_a5b6_a626,
        0,
    ]),
    U256([
        0x32a2_2484_3c18_0116,
        0x8125_d100_77ba_83b8,
        0xffde_7444_b281_4550,
        0,
    ]),
    U256([
        0xaf37_c9e7_6f59_c147,
        0x10df_216f_2e53_ec56,
        0xffbc_ecee_b791_747f,
        0,
    ]),
    U256([
        0x7928_ce53_1bc0_d522,
        0x431d_76e6_3531_e929,
        0xff79_eb70_6b9a_64c6,
        0,
    ]),
    U256([
        0x9bd1_ea96_aa1f_ac5a,
        0x0676_bec6_f7f9_4599,
        0xfef4_1d1a_5f2a_e3a2,
        0,
    ]),
    U256([
        0x6088_fd39_e0c4_990e,
        0xa159_c370_7312_2c73,
        0xfde9_5287_d26d_81be,
        0,
    ]),
    U256([
        0x40ec_8e00_1adc_7955,
        0xbb81_efd2_32d1_e4e7,
        0xfbd7_01c7_cbc4_c8a6,
        0,
    ]),
    U256([
        0xeee3_d693_4b6b_00d4,
        0xf372_aeb1_d48f_937d,
        0xf7bf_5211_c72f_5185,
        0,
    ]),
    U256([
        0x5b70_a023_6c54_dcc9,
        0x8125_cf78_ec4f_167f,
        0xefc2_bf59_df33_ecc2,
        0,
    ]),
    U256([
        0x432f_090e_cde1_3371,
        0x73f0_b3a9_81d9_0cfd,
        0xe08d_3570_6200_7962,
        0,
    ]),
    U256([
        0x4be6_a94a_4bf9_451a,
        0x198a_48a5_4348_c4ed,
        0xc4f7_6b68_9474_82dc,
        0,
    ]),
    U256([
        0x2372_277e_0073_0bdf,
        0xe5fa_4498_eee7_c0fa,
        0x978b_cb98_9431_7807,
        0,
    ]),
    U256([
        0xfe15_4561_c060_63b9,
        0x6ec5_4727_371b_a6c9,
        0x59b6_3684_b86e_9f48,
        0,
    ]),
    U256([
        0x2af5_4130_f304_5c15,
        0x3a28_b22d_4a1f_56e3,
        0x1f70_3399_d88f_6aa8,
        0,
    ]),
    U256([
        0xb31c_e0b4_4def_8572,
        0xc867_9758_d1bc_dcfb,
        0x03dc_5dac_7376_e20f,
        0,
    ]),
    U256([
        0x17b5_f707_e9b7_a777,
        0xa5e6_22b8_20f6_81d0,
        0x000e_e7e3_2d61_fdb0,
        0,
    ]),
    U256([
        0xf9e4_2425_4f00_191d,
        0x1afa_7089_aa84_bb65,
        0x0000_00de_2ee4_bc38,
        0,
    ]),
    U256([
        0x5267_b72d_5d6e_5042,
        0x5d4d_7152_c25f_b139,
        0x0000_0000_0000_c0d5,
        0,
    ]),
];

/// Möller-Granlund Algorithm 3: exact `floor((2^128 - 1) / d) - 2^64` for normalized `d >= 2^63`.
#[inline(always)]
pub(crate) const fn reciprocal_2by1(d: u64) -> u64 {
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
    (x - (1u128 << 64)) as u64
}

/// Möller-Granlund Algorithm 4: exact `(q, r)` for `((u1 << 64) | u0) / d` (`u1 < d`, `d >= 2^63`).
#[inline(always)]
pub(crate) const fn div2by1(u1: u64, u0: u64, d: u64, v: u64) -> (u64, u64) {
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
/// for normalized `(d1, d0)` (`d1 >= 2^63`).
#[inline(always)]
pub(crate) const fn reciprocal_3by2(d1: u64, d0: u64) -> u64 {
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

/// Möller-Granlund Algorithm 5: exact `(q, r1, r0)` for `((u2 << 128) | (u1 << 64) | u0) / ((d1 << 64) | d0)`.
#[inline(always)]
pub(crate) const fn div3by2(
    u2: u64,
    u1: u64,
    u0: u64,
    d1: u64,
    d0: u64,
    v: u64,
) -> (u64, u64, u64) {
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

/// Precomputed Möller-Granlund reciprocal divisor for a constant non-zero `u128`.
#[derive(Clone, Copy, Debug)]
enum PrecompDivU128 {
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

impl PrecompDivU128 {
    #[inline]
    const fn new(d: u128) -> Self {
        let hi = (d >> 64) as u64;
        let lo = d as u64;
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

    /// Register-only exact `ceil(([r0, r1] << fraction_bits) / d)` for `fraction_bits in {96, 128}`.
    #[inline(always)]
    fn ceil_div_shl_u128(self, r0: u64, r1: u64, fraction_bits: u32) -> Option<U256> {
        if r0 == 0 && r1 == 0 {
            return Some(U256::ZERO);
        }
        match self {
            Self::U64 {
                shift,
                d_norm,
                v_recip,
            } => {
                if fraction_bits == 96 {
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
                            q.checked_add(U256::ONE)
                        };
                    }
                } else if fraction_bits == 128 {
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
            }
            Self::U128 {
                shift,
                d1,
                d0,
                v_recip,
            } => {
                if fraction_bits == 96 {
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
                    if u4 < d1 {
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
                            q.checked_add(U256::ONE)
                        };
                    }
                } else if fraction_bits == 128 {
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
        None
    }

    /// Exact `ceil(num / d)` returning `Option<U256>` (zero hardware divisions).
    #[inline]
    fn ceil_div_u512(self, num: U512) -> Option<U256> {
        let mut top = 8usize;
        while top > 0 && num.0[top - 1] == 0 {
            top -= 1;
        }
        if top == 0 {
            return Some(U256::ZERO);
        }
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
                if (q[4] | q[5] | q[6] | q[7]) != 0 {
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
                let mut r1 = 0u64;
                let mut r0 = u[u_len - 1];
                let mut q = [0u64; 8];
                for i in (0..(u_len - 1)).rev() {
                    let (qi, nr1, nr0) = if r1 == 0 && (r0 < d1 || (r0 == d1 && u[i] < d0)) {
                        (0, r0, u[i])
                    } else {
                        div3by2(r1, r0, u[i], d1, d0, v_recip)
                    };
                    q[i] = qi;
                    r1 = nr1;
                    r0 = nr0;
                }
                if (q[4] | q[5] | q[6] | q[7]) != 0 {
                    return None;
                }
                let q_u256 = U256([q[0], q[1], q[2], q[3]]);
                if (r1 | r0) == 0 {
                    Some(q_u256)
                } else {
                    q_u256.checked_add(U256::ONE)
                }
            }
        }
    }
}

#[inline(always)]
pub(crate) const fn mul_u128_limbs_to_u256(a0: u64, a1: u64, b0: u64, b1: u64) -> U256 {
    let p00 = (a0 as u128) * (b0 as u128);
    let p01 = (a0 as u128) * (b1 as u128);
    let p10 = (a1 as u128) * (b0 as u128);
    let p11 = (a1 as u128) * (b1 as u128);
    let mid1 = (p00 >> 64) + ((p01 as u64) as u128) + ((p10 as u64) as u128);
    let mid2 = (mid1 >> 64) + (p01 >> 64) + (p10 >> 64) + ((p11 as u64) as u128);
    let hi = (mid2 >> 64) + (p11 >> 64);
    U256([p00 as u64, mid1 as u64, mid2 as u64, hi as u64])
}

#[inline(always)]
const fn mul_u256_by_u128_to_u512(a: U256, b0: u64, b1: u64) -> U512 {
    let mut out = [0u64; 8];
    let mut carry = 0u128;
    let mut i = 0;
    while i < 4 {
        let p = (a.0[i] as u128) * (b0 as u128) + carry;
        out[i] = p as u64;
        carry = p >> 64;
        i += 1;
    }
    out[4] = carry as u64;
    if b1 != 0 {
        let mut carry_hi = 0u128;
        let mut j = 0;
        while j < 4 {
            let p = (a.0[j] as u128) * (b1 as u128) + (out[j + 1] as u128) + carry_hi;
            out[j + 1] = p as u64;
            carry_hi = p >> 64;
            j += 1;
        }
        out[5] = carry_hi as u64;
    }
    U512(out)
}

#[inline(always)]
pub(crate) const fn mul_u256_to_u512_fast(a: U256, b: U256) -> U512 {
    if (a.0[2] | a.0[3] | b.0[2] | b.0[3]) == 0 {
        return mul_u128_limbs_to_u256(a.0[0], a.0[1], b.0[0], b.0[1]).to_u512();
    }
    if (b.0[2] | b.0[3]) == 0 {
        return mul_u256_by_u128_to_u512(a, b.0[0], b.0[1]);
    }
    if (a.0[2] | a.0[3]) == 0 {
        return mul_u256_by_u128_to_u512(b, a.0[0], a.0[1]);
    }
    mul_u256_to_u512(a, b)
}

/// Exact `(a * b) >> 192` when both inputs fit in 192 bits (`limb[3] == 0`).
#[inline(always)]
const fn mul_u192_shr192(a: U256, b: U256) -> U256 {
    let mut out = [0u64; 6];
    let mut i = 0;
    while i < 3 {
        let mut carry = 0u128;
        let mut j = 0;
        while j < 3 {
            let prod = (a.0[i] as u128) * (b.0[j] as u128) + (out[i + j] as u128) + carry;
            out[i + j] = prod as u64;
            carry = prod >> 64;
            j += 1;
        }
        out[i + 3] = carry as u64;
        i += 1;
    }
    U256([out[3], out[4], out[5], 0])
}

/// Core base-`2^64` Knuth Algorithm D with Möller-Granlund `reciprocal_2by1` + `div2by1`.
/// Bit-for-bit identical to `crate::u256_math::div_rem_u512`.
#[inline]
pub(crate) fn u512_div_core(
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

    // Fast path 0: both fit in u128.
    if m_plus_n <= 2 {
        let num128 = u128::from(numerator.0[0]) | (u128::from(numerator.0[1]) << 64);
        let den128 = u128::from(divisor.0[0]) | (u128::from(divisor.0[1]) << 64);
        let q128 = num128 / den128;
        let r128 = num128 % den128;
        return Some((U512::from_u128(q128), U512::from_u128(r128), r128 != 0));
    }

    // Fast path 1: single u64 divisor.
    if n == 1 {
        let d0 = divisor.0[0];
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

#[inline]
#[must_use]
pub(crate) fn u512_ceil_div_u256_fast(num: U512, den: U512) -> Option<U256> {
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
fn u256_div_fast(num: U256, den: U256) -> Option<U256> {
    if den.is_zero() {
        return None;
    }
    if let (Some(n128), Some(d128)) = (num.to_u128(), den.to_u128()) {
        return Some(U256::from_u128(n128 / d128));
    }
    let (q, _, _) = u512_div_core(num.to_u512(), den.to_u512(), false)?;
    q.to_u256()
}

#[inline]
#[must_use]
fn u256_ceil_div_fast(num: U256, den: U256) -> Option<U256> {
    if den.is_zero() {
        return None;
    }
    if let (Some(n128), Some(d128)) = (num.to_u128(), den.to_u128()) {
        return Some(U256::from_u128(n128.div_ceil(d128)));
    }
    if let Some(d128) = den.to_u128() {
        return PrecompDivU128::new(d128).ceil_div_u512(num.to_u512());
    }
    let (q, _, rem_nonzero) = u512_div_core(num.to_u512(), den.to_u512(), false)?;
    let q_u256 = q.to_u256()?;
    if rem_nonzero {
        q_u256.checked_add(U256::ONE)
    } else {
        Some(q_u256)
    }
}

#[inline]
#[must_use]
pub(crate) fn mul_div_down_fast(a: U256, b: U256, denom: U256) -> Option<U256> {
    if denom.is_zero() {
        return None;
    }
    if let (Some(a128), Some(b128), Some(d128)) = (a.to_u128(), b.to_u128(), denom.to_u128())
        && let Some(prod) = a128.checked_mul(b128)
    {
        return Some(U256::from_u128(prod / d128));
    }
    let product = mul_u256_to_u512_fast(a, b);
    if denom == U256::Q96 {
        return product.checked_shr(96).and_then(|q| q.to_u256());
    }
    let (q, _, _) = u512_div_core(product, denom.to_u512(), false)?;
    q.to_u256()
}

#[inline]
#[must_use]
pub(crate) fn mul_div_up_fast(a: U256, b: U256, denom: U256) -> Option<U256> {
    if denom.is_zero() {
        return None;
    }
    if let (Some(a128), Some(b128), Some(d128)) = (a.to_u128(), b.to_u128(), denom.to_u128())
        && let Some(prod) = a128.checked_mul(b128)
    {
        return Some(U256::from_u128(prod.div_ceil(d128)));
    }
    let product = mul_u256_to_u512_fast(a, b);
    if denom == U256::Q96 {
        let q = product.checked_shr(96).and_then(|v| v.to_u256())?;
        let has_rem = product.0[0] != 0 || (product.0[1] & 0xFFFF_FFFF) != 0;
        return if has_rem {
            q.checked_add(U256::ONE)
        } else {
            Some(q)
        };
    }
    u512_ceil_div_u256_fast(product, denom.to_u512())
}

#[inline]
fn amount0_delta_up_fast(
    sqrt_price_a_x96: U256,
    sqrt_price_b_x96: U256,
    liquidity: u128,
) -> Result<U256, WstethTwoHopError> {
    if !sqrt_price_a_x96.fits_bits(160) || !sqrt_price_b_x96.fits_bits(160) {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "amount0_delta: sqrt price does not fit uint160",
        )));
    }
    let (lower, upper) = if sqrt_price_a_x96 <= sqrt_price_b_x96 {
        (sqrt_price_a_x96, sqrt_price_b_x96)
    } else {
        (sqrt_price_b_x96, sqrt_price_a_x96)
    };
    if lower.is_zero() {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "amount0_delta: lower sqrt price cannot be zero",
        )));
    }
    let lo = liquidity as u64;
    let hi = (liquidity >> 64) as u64;
    let numerator1 = U256([0, lo << 32, (lo >> 32) | (hi << 32), hi >> 32]);
    let numerator2 = upper
        .checked_sub(lower)
        .ok_or(WstethTwoHopError::Overflow("amount0_delta_diff"))?;
    let intermediate = mul_div_up_fast(numerator1, numerator2, upper)
        .ok_or(WstethTwoHopError::Overflow("amount0_delta_intermediate"))?;
    u256_ceil_div_fast(intermediate, lower).ok_or(WstethTwoHopError::Overflow("amount0_delta_div"))
}

#[inline]
fn amount1_delta_down_fast(
    sqrt_price_a_x96: U256,
    sqrt_price_b_x96: U256,
    liquidity: u128,
) -> Result<U256, WstethTwoHopError> {
    if !sqrt_price_a_x96.fits_bits(160) || !sqrt_price_b_x96.fits_bits(160) {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "amount1_delta: sqrt price does not fit uint160",
        )));
    }
    let diff = if sqrt_price_a_x96 >= sqrt_price_b_x96 {
        sqrt_price_a_x96
            .checked_sub(sqrt_price_b_x96)
            .ok_or(WstethTwoHopError::Overflow("amount1_delta_diff"))?
    } else {
        sqrt_price_b_x96
            .checked_sub(sqrt_price_a_x96)
            .ok_or(WstethTwoHopError::Overflow("amount1_delta_diff"))?
    };
    let prod = mul_u256_to_u512_fast(U256::from_u128(liquidity), diff);
    prod.checked_shr(96)
        .and_then(|v| v.to_u256())
        .ok_or(WstethTwoHopError::Overflow("amount1_delta_shr96"))
}

/// Bit-exact fast Uniswap v3/v4 `sqrt_price_at_tick` using Knuth division for `tick > 0`.
fn uniswap_tick_to_sqrt_price_x96_fast(tick: i32) -> Result<U256, WstethTwoHopError> {
    if !(UNISWAP_MIN_TICK..=UNISWAP_MAX_TICK).contains(&tick) {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "tick must be in {UNISWAP_MIN_TICK}..={UNISWAP_MAX_TICK}, got {tick}"
        )));
    }
    let abs_tick = tick.unsigned_abs();
    let mut ratio = if (abs_tick & 1) != 0 {
        U256::from_u128(UNISWAP_TICK_RATIOS[0])
    } else {
        U256::Q128
    };
    for (bit, &multiplier) in UNISWAP_TICK_RATIOS.iter().enumerate().skip(1) {
        if (abs_tick & (1u32 << bit)) != 0 {
            let prod = mul_u256_to_u512_fast(ratio, U256::from_u128(multiplier));
            if prod.0[6] != 0 || prod.0[7] != 0 {
                return Err(WstethTwoHopError::Overflow("uniswap_tick_ratio"));
            }
            ratio = U256([prod.0[2], prod.0[3], prod.0[4], prod.0[5]]);
        }
    }
    if tick > 0 {
        ratio = u256_div_fast(U256::MAX, ratio)
            .ok_or(WstethTwoHopError::DivisionByZero("uniswap_tick_ratio"))?;
    }
    let round_bias = U256::from_u64((1u64 << 32) - 1);
    ratio
        .checked_add(round_bias)
        .and_then(|v| v.checked_shr(32))
        .ok_or(WstethTwoHopError::Overflow("uniswap_tick_shift"))
}

/// Bit-exact fast Ekubo `1.000001^(tick / 2) * 2^128` using 3x3-limb mul and Knuth division.
pub(crate) fn ekubo_tick_to_fixed_sqrt_ratio_x128_fast(
    tick: i32,
) -> Result<U256, WstethTwoHopError> {
    if !(EKUBO_MIN_TICK..=EKUBO_MAX_TICK).contains(&tick) {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "tick must be in {EKUBO_MIN_TICK}..={EKUBO_MAX_TICK}, got {tick}"
        )));
    }
    let abs_tick = tick.unsigned_abs();
    let mut ratio = EKUBO_Q192;
    for (bit, &multiplier) in EKUBO_TICK_RATIOS_Q192.iter().enumerate() {
        if (abs_tick & (1u32 << bit)) != 0 {
            if ratio == EKUBO_Q192 {
                ratio = multiplier;
            } else {
                ratio = mul_u192_shr192(ratio, multiplier);
            }
        }
    }
    if tick > 0 {
        let (q, _, _) = u512_div_core(EKUBO_Q384, ratio.to_u512(), false)
            .ok_or(WstethTwoHopError::DivisionByZero("ekubo_tick_ratio"))?;
        q.checked_shr(64)
            .and_then(|v| v.to_u256())
            .ok_or(WstethTwoHopError::Overflow("ekubo_tick_shift"))
    } else {
        Ok(U256([ratio.0[1], ratio.0[2], ratio.0[3], 0]))
    }
}

fn apply_downward_liquidity(cur_liq: u128, liquidity_net: i128) -> Option<u128> {
    if liquidity_net == i128::MIN {
        return None;
    }
    if liquidity_net >= 0 {
        cur_liq.checked_sub(liquidity_net as u128)
    } else {
        cur_liq.checked_add(liquidity_net.unsigned_abs())
    }
}

fn floor_div_signed_u256_bps(spread: SignedU256, denom: U256) -> Result<i64, WstethTwoHopError> {
    if denom.is_zero() {
        return Err(WstethTwoHopError::DivisionByZero("gross_spread_bps"));
    }
    let scale = U256::from_u64(BPS_SCALE);
    if !spread.neg {
        let q = mul_div_down_fast(spread.mag, scale, denom)
            .ok_or(WstethTwoHopError::Overflow("gross_spread_bps_pos"))?;
        let q_u64 = q
            .to_u64()
            .ok_or(WstethTwoHopError::Overflow("gross_spread_bps_pos_u64"))?;
        i64::try_from(q_u64).map_err(|_| WstethTwoHopError::Overflow("gross_spread_bps_pos_i64"))
    } else {
        let mag = mul_div_up_fast(spread.mag, scale, denom)
            .ok_or(WstethTwoHopError::Overflow("gross_spread_bps_neg"))?;
        let mag_u64 = mag
            .to_u64()
            .ok_or(WstethTwoHopError::Overflow("gross_spread_bps_neg_u64"))?;
        if mag_u64 == 0 {
            return Ok(0);
        }
        let max_pos = i64::MAX as u64;
        if mag_u64 <= max_pos {
            Ok(-(mag_u64 as i64))
        } else if mag_u64 == max_pos + 1 {
            Ok(i64::MIN)
        } else {
            Err(WstethTwoHopError::Overflow("gross_spread_bps_neg_i64"))
        }
    }
}

fn validate_lower_hex_fixed(
    text: &str,
    expected_hex_len: usize,
    field: &str,
) -> Result<(), WstethTwoHopError> {
    let Some(body) = text.strip_prefix("0x") else {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "{field} must be 0x-prefixed lowercase hex"
        )));
    };
    if body.len() != expected_hex_len
        || !body
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "{field} must be {expected_hex_len}-char lowercase hex"
        )));
    }
    Ok(())
}

// --------------------------------------------------------------------------- pool & tick validation

fn ekubo_price_and_guard(raw: u128, tick: i32) -> Result<(U256, U256, U256), WstethTwoHopError> {
    if !(EKUBO_MIN_TICK..EKUBO_MAX_TICK).contains(&tick) {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "invalid_pool_state: ekubo tick out of bounds",
        )));
    }
    if raw == 0 || raw > UINT96_MAX || (raw & MANTISSA_MASK) < (1u128 << 62) {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "invalid_pool_state: ekubo sqrt_ratio_raw out of canonical range",
        )));
    }
    let price = ekubo_to_fixed_x128(raw)
        .map_err(|e| WstethTwoHopError::InvalidInput(format!("invalid_pool_state: {e}")))?;
    let lower = ekubo_tick_to_fixed_sqrt_ratio_x128_fast(tick)?;
    let upper = ekubo_tick_to_fixed_sqrt_ratio_x128_fast(tick + 1)?;
    let bits = (raw >> 94) as u32;
    let shift = 2 + 32 * bits;
    let term1 = U256::ONE
        .checked_shl(shift)
        .ok_or(WstethTwoHopError::Overflow("ekubo_guard_shift"))?;
    let term2 = mul_div_up_fast(upper, U256::from_u64(3), EKUBO_GUARD_SCALE)
        .ok_or(WstethTwoHopError::Overflow("ekubo_guard_scale"))?;
    let guard = term1
        .checked_add(term2)
        .ok_or(WstethTwoHopError::Overflow("ekubo_guard_add"))?;

    let min_ok = lower.checked_add(guard).is_some_and(|bound| price > bound);
    let max_ok = upper.checked_sub(guard).is_some_and(|bound| price < bound);
    if !min_ok || !max_ok {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "tick_price_mismatch: ekubo sqrt_ratio_raw inconsistent with tick",
        )));
    }
    Ok((price, lower, guard))
}

fn validate_ekubo_pool(
    pool: &EkuboWstethPoolInput,
) -> Result<Option<ValidatedEkuboPool>, WstethTwoHopError> {
    validate_lower_hex_fixed(&pool.pool_id, 64, "ekubo_pool.pool_id")?;
    if pool.pool_id != EKUBO_ETH_WSTETH_POOL_ID {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "unknown_pool: expected {EKUBO_ETH_WSTETH_POOL_ID}, got {}",
            pool.pool_id
        )));
    }
    if pool.venue.as_deref().unwrap_or(EKUBO_ETH_WSTETH_VENUE) != EKUBO_ETH_WSTETH_VENUE
        || pool.protocol.as_deref().unwrap_or("ekubo") != "ekubo"
        || pool.address.as_deref().unwrap_or(EKUBO_CORE) != EKUBO_CORE
        || pool.orientation != "eth_wsteth"
        || pool.token0.as_deref().unwrap_or(ZERO_ADDRESS) != ZERO_ADDRESS
        || pool.token1.as_deref().unwrap_or(WSTETH_TOKEN) != WSTETH_TOKEN
        || pool
            .pool_config
            .as_deref()
            .unwrap_or(EKUBO_ETH_WSTETH_POOL_CONFIG)
            != EKUBO_ETH_WSTETH_POOL_CONFIG
    {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "pool_identity_mismatch: ekubo ETH/wstETH metadata mismatch",
        )));
    }
    if pool.tick_spacing != EKUBO_ETH_WSTETH_TICK_SPACING {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "invalid_pool_state: ekubo tick_spacing must be {EKUBO_ETH_WSTETH_TICK_SPACING}, got {}",
            pool.tick_spacing
        )));
    }
    if !pool.usable || pool.status.as_deref() != Some("ok") {
        return Ok(None);
    }
    if pool.protocol_fee.is_some() {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "invalid_pool_state: ekubo pool must not carry protocol_fee",
        )));
    }
    if pool.fee_u64 != EKUBO_ETH_WSTETH_FEE_U64 {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "invalid_pool_state: ekubo fee_u64 must be {EKUBO_ETH_WSTETH_FEE_U64}, got {}",
            pool.fee_u64
        )));
    }
    let (price, tick_lower_price, guard) = ekubo_price_and_guard(pool.sqrt_ratio_raw, pool.tick)?;
    if let Some(provided) = pool.fixed_sqrt_ratio_x128
        && provided != price
    {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "invalid_pool_state: fixed_sqrt_ratio_x128 disagrees with sqrt_ratio_raw",
        )));
    }
    Ok(Some(ValidatedEkuboPool {
        tick: pool.tick,
        sqrt_price: price,
        tick_lower_price,
        liquidity: pool.liquidity,
        ekubo_guard: guard,
    }))
}

fn validate_univ4_pool(
    pool: &UniV4WstethPoolInput,
) -> Result<(CanonicalV4PoolSpec, Option<ValidatedV4Pool>), WstethTwoHopError> {
    validate_lower_hex_fixed(&pool.pool_id, 64, "v4_pool.pool_id")?;
    let spec = lookup_canonical_v4_pool(&pool.pool_id).ok_or_else(|| {
        WstethTwoHopError::InvalidInput(format!("unknown_pool: {}", pool.pool_id))
    })?;
    if pool.venue.as_deref().unwrap_or(spec.venue) != spec.venue
        || pool.protocol.as_deref().unwrap_or("univ4") != "univ4"
        || pool.address.as_deref().unwrap_or(UNIV4_POOL_MANAGER) != UNIV4_POOL_MANAGER
        || pool.orientation != "wsteth_reth"
        || pool.currency0.as_deref().unwrap_or(WSTETH_TOKEN) != WSTETH_TOKEN
        || pool.currency1.as_deref().unwrap_or(RETH_TOKEN) != RETH_TOKEN
        || pool.token0.as_deref().unwrap_or(WSTETH_TOKEN) != WSTETH_TOKEN
        || pool.token1.as_deref().unwrap_or(RETH_TOKEN) != RETH_TOKEN
        || pool.hooks.as_deref().unwrap_or(ZERO_ADDRESS) != ZERO_ADDRESS
    {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "pool_identity_mismatch: v4 pool {} metadata mismatch",
            spec.pool_id
        )));
    }
    if pool.tick_spacing != spec.tick_spacing {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "invalid_pool_state: v4 tick_spacing must be {}, got {}",
            spec.tick_spacing, pool.tick_spacing
        )));
    }
    if !pool.usable || pool.status.as_deref() != Some("ok") {
        return Ok((spec, None));
    }

    let mut has_lp = false;
    for val in [pool.lp_fee_pips, pool.fee_pips, pool.lp_fee]
        .into_iter()
        .flatten()
    {
        if val != spec.lp_fee {
            return Err(WstethTwoHopError::InvalidInput(format!(
                "invalid_pool_state: v4 lp_fee must be {}, got {val}",
                spec.lp_fee
            )));
        }
        has_lp = true;
    }
    if !has_lp {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "invalid_pool_state: missing v4 lp_fee_pips / fee_pips / lp_fee",
        )));
    }

    if pool.protocol_fee > UNIV4_MAX_PACKED_PROTOCOL_FEE
        || (pool.protocol_fee & 0xFFF) > UNIV4_MAX_PROTOCOL_FEE_PIPS
        || ((pool.protocol_fee >> 12) & 0xFFF) > UNIV4_MAX_PROTOCOL_FEE_PIPS
    {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "invalid_protocol_fee: {}",
            pool.protocol_fee
        )));
    }
    let swap_fee = calculate_univ4_swap_fee(spec.lp_fee, pool.protocol_fee, true)
        .map_err(|e| WstethTwoHopError::InvalidInput(format!("invalid_protocol_fee: {e}")))?;
    if u128::from(swap_fee) >= FEE_PIPS_DENOMINATOR {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "invalid_protocol_fee: combined swap_fee {swap_fee} >= {FEE_PIPS_DENOMINATOR}"
        )));
    }
    if let Some(provided) = pool.swap_fee_pips
        && provided != swap_fee
    {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "invalid_pool_state: swap_fee_pips {provided} disagrees with computed {swap_fee}"
        )));
    }

    if pool.sqrt_price_x96.is_zero() || !pool.sqrt_price_x96.fits_bits(160) {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "invalid_pool_state: sqrt_price_x96 must fit positive uint160",
        )));
    }
    if !(UNISWAP_MIN_TICK..UNISWAP_MAX_TICK).contains(&pool.tick) {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "invalid_pool_state: v4 tick {} out of bounds",
            pool.tick
        )));
    }
    let lo_p = uniswap_tick_to_sqrt_price_x96_fast(pool.tick)?;
    let hi_p = uniswap_tick_to_sqrt_price_x96_fast(pool.tick + 1)?;
    if !(lo_p <= pool.sqrt_price_x96 && pool.sqrt_price_x96 < hi_p) {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "tick_price_mismatch: v4 sqrt_price_x96 inconsistent with tick",
        )));
    }

    Ok((
        spec,
        Some(ValidatedV4Pool {
            spec,
            swap_fee,
            tick: pool.tick,
            sqrt_price: pool.sqrt_price_x96,
            tick_lower_price: lo_p,
            liquidity: pool.liquidity,
        }),
    ))
}

fn parse_initialized_ticks(
    tick: i32,
    spacing: i32,
    liquidity: u128,
    is_ekubo: bool,
    initialized_ticks: &[WstethTickInput],
    max_ticks: usize,
) -> Result<Vec<ParsedTick>, WstethTwoHopError> {
    if initialized_ticks.len() > max_ticks {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "too_many_ticks: got {}, max {max_ticks}",
            initialized_ticks.len()
        )));
    }
    let (min_tick, max_tick) = if is_ekubo {
        (EKUBO_MIN_TICK, EKUBO_MAX_TICK)
    } else {
        (UNISWAP_MIN_TICK, UNISWAP_MAX_TICK)
    };
    let active_lower = tick.div_euclid(spacing) * spacing;

    let mut parsed = Vec::with_capacity(initialized_ticks.len());
    let mut prev_tick: Option<i32> = None;
    let mut sim_liq = liquidity;

    for (idx, entry) in initialized_ticks.iter().enumerate() {
        let t_val = entry.tick;
        let net_val = entry.liquidity_net;
        let init_flag = entry.initialized;
        let gross_val = entry.liquidity_gross;

        if !(min_tick..=max_tick).contains(&t_val) || t_val % spacing != 0 {
            return Err(WstethTwoHopError::InvalidInput(format!(
                "non_aligned_tick: tick {t_val} not aligned to spacing {spacing}"
            )));
        }
        if net_val == i128::MIN {
            return Err(WstethTwoHopError::InvalidInput(String::from(
                "invalid_tick_data: liquidity_net cannot be -2^127",
            )));
        }
        if !init_flag {
            if !is_ekubo || net_val != 0 || gross_val.is_some_and(|g| g != 0) {
                return Err(WstethTwoHopError::InvalidInput(String::from(
                    "invalid_tick_data: uninitialized tick invalid",
                )));
            }
        } else if let Some(gross) = gross_val
            && (gross == 0 || net_val.unsigned_abs() > gross)
        {
            return Err(WstethTwoHopError::InvalidInput(String::from(
                "invalid_tick_data: liquidity_gross inconsistent with liquidity_net",
            )));
        }

        if t_val > active_lower {
            return Err(WstethTwoHopError::InvalidInput(format!(
                "out_of_order_ticks: tick {t_val} exceeds active_lower {active_lower}"
            )));
        }
        if let Some(prev) = prev_tick
            && t_val >= prev
        {
            return Err(WstethTwoHopError::InvalidInput(format!(
                "out_of_order_ticks: tick {t_val} must be strictly less than {prev}"
            )));
        }

        if is_ekubo {
            let offset = i64::try_from(idx)
                .ok()
                .and_then(|i| i.checked_mul(i64::from(spacing)))
                .ok_or(WstethTwoHopError::Overflow("ekubo_expected_tick"))?;
            let expected = i64::from(active_lower)
                .checked_sub(offset)
                .ok_or(WstethTwoHopError::Overflow("ekubo_expected_tick"))?;
            if i64::from(t_val) != expected {
                return Err(WstethTwoHopError::InvalidInput(format!(
                    "non_contiguous_ticks: expected Ekubo tick {expected}, got {t_val}"
                )));
            }
        }

        sim_liq = apply_downward_liquidity(sim_liq, net_val).ok_or_else(|| {
            WstethTwoHopError::InvalidInput(format!(
                "invalid_liquidity_transition: L_after out of [0, 2^128) at tick {t_val}"
            ))
        })?;
        prev_tick = Some(t_val);
        parsed.push(ParsedTick {
            tick: t_val,
            liquidity_net: net_val,
            initialized: init_flag,
        });
    }

    Ok(parsed)
}

fn validate_orphan_ticks_basic(
    spacing: i32,
    is_ekubo: bool,
    ticks: &[WstethTickInput],
    max_ticks: usize,
) -> Result<(), WstethTwoHopError> {
    if ticks.len() > max_ticks {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "too_many_ticks: got {}, max {max_ticks}",
            ticks.len()
        )));
    }
    let (min_tick, max_tick) = if is_ekubo {
        (EKUBO_MIN_TICK, EKUBO_MAX_TICK)
    } else {
        (UNISWAP_MIN_TICK, UNISWAP_MAX_TICK)
    };
    let mut prev_tick: Option<i32> = None;
    for entry in ticks {
        if !(min_tick..=max_tick).contains(&entry.tick) || entry.tick % spacing != 0 {
            return Err(WstethTwoHopError::InvalidInput(format!(
                "non_aligned_tick: tick {} not aligned to spacing {spacing}",
                entry.tick
            )));
        }
        if entry.liquidity_net == i128::MIN {
            return Err(WstethTwoHopError::InvalidInput(String::from(
                "invalid_tick_data: liquidity_net cannot be -2^127",
            )));
        }
        if !entry.initialized
            && (!is_ekubo
                || entry.liquidity_net != 0
                || entry.liquidity_gross.is_some_and(|g| g != 0))
        {
            return Err(WstethTwoHopError::InvalidInput(String::from(
                "invalid_tick_data: uninitialized tick invalid",
            )));
        }
        if let Some(prev) = prev_tick
            && entry.tick >= prev
        {
            return Err(WstethTwoHopError::InvalidInput(format!(
                "out_of_order_ticks: tick {} must be strictly less than {prev}",
                entry.tick
            )));
        }
        prev_tick = Some(entry.tick);
    }
    Ok(())
}

// --------------------------------------------------------------------------- segment construction

fn build_ekubo_segments(
    pool: &ValidatedEkuboPool,
    ticks: &[ParsedTick],
) -> Result<PreparedEkubo, WstethTwoHopError> {
    let active_lower =
        pool.tick.div_euclid(EKUBO_ETH_WSTETH_TICK_SPACING) * EKUBO_ETH_WSTETH_TICK_SPACING;
    if active_lower < EKUBO_MIN_TICK {
        return Ok(PreparedEkubo::Unavailable {
            fee_u64: Some(EKUBO_ETH_WSTETH_FEE_U64),
            status: MULTITICK_BOUNDARY_STATUS,
        });
    }

    if ticks.is_empty() {
        let base_price = if active_lower == pool.tick {
            pool.tick_lower_price
        } else {
            ekubo_tick_to_fixed_sqrt_ratio_x128_fast(active_lower)?
        };
        let end_price = base_price
            .checked_add(pool.ekubo_guard)
            .ok_or(WstethTwoHopError::Overflow("ekubo_guard_end_price"))?;
        if pool.sqrt_price <= end_price {
            return Ok(PreparedEkubo::Unavailable {
                fee_u64: Some(EKUBO_ETH_WSTETH_FEE_U64),
                status: MULTITICK_BOUNDARY_STATUS,
            });
        }
        return Ok(PreparedEkubo::Ready {
            segments: vec![make_segment(SegmentSpec {
                tick_lower: active_lower,
                tick_upper: pool.tick,
                sqrt_price_start: pool.sqrt_price,
                sqrt_price_end: end_price,
                sqrt_price_tick_upper: pool.tick_lower_price,
                liquidity: pool.liquidity,
                fee_num: u128::from(EKUBO_ETH_WSTETH_FEE_U64),
                fee_den: Q64,
                is_ekubo: true,
                crosses_initialized: false,
                verified_lower_boundary: false,
            })?],
            init_crossed: 0,
            total_cost_overflowed: false,
        });
    }

    let mut segments: Vec<TickSegment> = Vec::with_capacity(ticks.len());
    let mut cur_tick = pool.tick;
    let mut cur_price = pool.sqrt_price;
    let mut cur_liq = pool.liquidity;
    let mut init_crossed = 0usize;

    for entry in ticks {
        let end_price = if entry.tick == pool.tick {
            pool.tick_lower_price
        } else {
            ekubo_tick_to_fixed_sqrt_ratio_x128_fast(entry.tick)?
        };
        if cur_price < end_price {
            return Err(WstethTwoHopError::InvalidInput(String::from(
                "tick_price_mismatch: ekubo segment price inverted",
            )));
        }
        if cur_price == end_price {
            cur_liq = apply_downward_liquidity(cur_liq, entry.liquidity_net)
                .ok_or(WstethTwoHopError::Overflow("ekubo_segment_liq"))?;
            cur_tick = entry.tick - 1;
            if entry.initialized {
                init_crossed += 1;
            }
            continue;
        }
        let (seg_upper, sqrt_price_tick_upper) = match segments.last() {
            Some(prev) => (prev.tick_lower, cur_price),
            None => {
                let price_hi = if cur_tick == pool.tick {
                    pool.tick_lower_price
                } else {
                    ekubo_tick_to_fixed_sqrt_ratio_x128_fast(cur_tick)?
                };
                (cur_tick, price_hi)
            }
        };
        segments.push(make_segment(SegmentSpec {
            tick_lower: entry.tick,
            tick_upper: seg_upper,
            sqrt_price_start: cur_price,
            sqrt_price_end: end_price,
            sqrt_price_tick_upper,
            liquidity: cur_liq,
            fee_num: u128::from(EKUBO_ETH_WSTETH_FEE_U64),
            fee_den: Q64,
            is_ekubo: true,
            crosses_initialized: entry.initialized,
            verified_lower_boundary: true,
        })?);
        cur_price = end_price;
        cur_liq = apply_downward_liquidity(cur_liq, entry.liquidity_net)
            .ok_or(WstethTwoHopError::Overflow("ekubo_segment_liq"))?;
        cur_tick = entry.tick - 1;
    }

    if segments.is_empty() {
        return Ok(PreparedEkubo::Unavailable {
            fee_u64: Some(EKUBO_ETH_WSTETH_FEE_U64),
            status: MULTITICK_BOUNDARY_STATUS,
        });
    }
    let total_cost_overflowed = finalize_segment_prefixes(&mut segments, init_crossed);
    Ok(PreparedEkubo::Ready {
        segments,
        init_crossed,
        total_cost_overflowed,
    })
}

fn build_univ4_segments(
    pool: &ValidatedV4Pool,
    ticks: &[ParsedTick],
) -> Result<PreparedV4, WstethTwoHopError> {
    let spacing = pool.spec.tick_spacing;
    let active_lower = pool.tick.div_euclid(spacing) * spacing;
    if active_lower < UNISWAP_MIN_TICK {
        return Ok(PreparedV4::Unavailable {
            spec: pool.spec,
            swap_fee: Some(pool.swap_fee),
            status: MULTITICK_BOUNDARY_STATUS,
        });
    }

    if ticks.is_empty() {
        let end_price = if active_lower == pool.tick {
            pool.tick_lower_price
        } else {
            uniswap_tick_to_sqrt_price_x96_fast(active_lower)?
        };
        if pool.sqrt_price <= end_price {
            return Ok(PreparedV4::Unavailable {
                spec: pool.spec,
                swap_fee: Some(pool.swap_fee),
                status: MULTITICK_BOUNDARY_STATUS,
            });
        }
        return Ok(PreparedV4::Ready {
            spec: pool.spec,
            swap_fee: pool.swap_fee,
            segments: vec![make_segment(SegmentSpec {
                tick_lower: active_lower,
                tick_upper: pool.tick,
                sqrt_price_start: pool.sqrt_price,
                sqrt_price_end: end_price,
                sqrt_price_tick_upper: pool.tick_lower_price,
                liquidity: pool.liquidity,
                fee_num: u128::from(pool.swap_fee),
                fee_den: FEE_PIPS_DENOMINATOR,
                is_ekubo: false,
                crosses_initialized: false,
                verified_lower_boundary: false,
            })?],
            init_crossed: 0,
            total_cost_overflowed: false,
        });
    }

    let mut segments: Vec<TickSegment> = Vec::with_capacity(ticks.len() + 2);
    let mut cur_tick = pool.tick;
    let mut cur_price = pool.sqrt_price;
    let mut cur_liq = pool.liquidity;
    let mut init_crossed = 0usize;
    let mut idx = 0usize;

    while idx < ticks.len() {
        if segments.len() >= MAX_FROZEN_SEGMENTS {
            return Err(WstethTwoHopError::InvalidInput(String::from(
                "too_many_segments: exceeded 512 bitmap segments",
            )));
        }
        let compressed = cur_tick.div_euclid(spacing);
        let word_pos = compressed >> 8;
        let word_min_tick = ((i64::from(word_pos) << 8) * i64::from(spacing))
            .max(i64::from(UNISWAP_MIN_TICK)) as i32;
        let next_entry = ticks[idx];

        let (step_tick, step_init, step_net) = if next_entry.tick >= word_min_tick {
            idx += 1;
            (next_entry.tick, true, next_entry.liquidity_net)
        } else {
            (word_min_tick, false, 0i128)
        };

        let end_price = if step_tick == pool.tick {
            pool.tick_lower_price
        } else {
            uniswap_tick_to_sqrt_price_x96_fast(step_tick)?
        };
        if cur_price < end_price {
            return Err(WstethTwoHopError::InvalidInput(String::from(
                "tick_price_mismatch: v4 segment price inverted",
            )));
        }
        if cur_price == end_price {
            if step_init {
                cur_liq = apply_downward_liquidity(cur_liq, step_net)
                    .ok_or(WstethTwoHopError::Overflow("v4_segment_liq"))?;
                init_crossed += 1;
            }
            cur_tick = step_tick - 1;
            continue;
        }

        let (seg_upper, sqrt_price_tick_upper) = match segments.last() {
            Some(prev) => (prev.tick_lower, cur_price),
            None => (pool.tick, pool.tick_lower_price),
        };
        segments.push(make_segment(SegmentSpec {
            tick_lower: step_tick,
            tick_upper: seg_upper,
            sqrt_price_start: cur_price,
            sqrt_price_end: end_price,
            sqrt_price_tick_upper,
            liquidity: cur_liq,
            fee_num: u128::from(pool.swap_fee),
            fee_den: FEE_PIPS_DENOMINATOR,
            is_ekubo: false,
            crosses_initialized: step_init,
            verified_lower_boundary: true,
        })?);
        cur_price = end_price;
        if step_init {
            cur_liq = apply_downward_liquidity(cur_liq, step_net)
                .ok_or(WstethTwoHopError::Overflow("v4_segment_liq"))?;
        }
        cur_tick = step_tick - 1;
    }

    if segments.is_empty() {
        return Ok(PreparedV4::Unavailable {
            spec: pool.spec,
            swap_fee: Some(pool.swap_fee),
            status: MULTITICK_BOUNDARY_STATUS,
        });
    }
    let total_cost_overflowed = finalize_segment_prefixes(&mut segments, init_crossed);
    Ok(PreparedV4::Ready {
        spec: pool.spec,
        swap_fee: pool.swap_fee,
        segments,
        init_crossed,
        total_cost_overflowed,
    })
}

// --------------------------------------------------------------------------- exact-output segment walker

fn tick_at_sqrt_price_bounded(
    sqrt_price: U256,
    is_ekubo: bool,
    lo: i32,
    hi: i32,
    price_hi: U256,
) -> Result<i32, WstethTwoHopError> {
    if lo >= hi || sqrt_price >= price_hi {
        return Ok(hi);
    }
    let mut low = lo;
    let mut high = hi - 1;
    while low < high {
        // Exact ceiling midpoint matching Python `(low + high + 1) // 2` without overflow.
        let mid = (i64::from(low) + i64::from(high) + 1).div_euclid(2) as i32;
        let mid_price = if is_ekubo {
            ekubo_tick_to_fixed_sqrt_ratio_x128_fast(mid)?
        } else {
            uniswap_tick_to_sqrt_price_x96_fast(mid)?
        };
        if mid_price <= sqrt_price {
            low = mid;
        } else {
            high = mid - 1;
        }
    }
    Ok(low)
}

fn step_segment_cost_with_div(
    is_ekubo: bool,
    sqrt_start: U256,
    sqrt_next: U256,
    liquidity: u128,
    fee_num: u128,
    fee_den: u128,
    sqrt_start_div: Option<PrecompDivU128>,
) -> Result<U256, WstethTwoHopError> {
    let net = if is_ekubo {
        let diff = sqrt_start
            .checked_sub(sqrt_next)
            .ok_or(WstethTwoHopError::Overflow("ekubo_sqrt_diff"))?;
        let num = if (diff.0[2] | diff.0[3]) == 0 {
            let p = mul_u128_limbs_to_u256(
                liquidity as u64,
                (liquidity >> 64) as u64,
                diff.0[0],
                diff.0[1],
            );
            U512([0, 0, p.0[0], p.0[1], p.0[2], p.0[3], 0, 0])
        } else {
            let liq_q128 = U256([0, 0, liquidity as u64, (liquidity >> 64) as u64]);
            mul_u256_to_u512_fast(liq_q128, diff)
        };
        let den = mul_u256_to_u512_fast(sqrt_start, sqrt_next);
        u512_ceil_div_u256_fast(num, den)
            .ok_or(WstethTwoHopError::DivisionByZero("ekubo_step_cost_net"))?
    } else if let Some(sd) = sqrt_start_div
        && sqrt_next <= sqrt_start
        && !sqrt_next.is_zero()
        && sqrt_start.fits_bits(160)
    {
        let lo = liquidity as u64;
        let hi = (liquidity >> 64) as u64;
        let numerator1 = U256([0, lo << 32, (lo >> 32) | (hi << 32), hi >> 32]);
        let numerator2 = sqrt_start
            .checked_sub(sqrt_next)
            .ok_or(WstethTwoHopError::Overflow("amount0_delta_diff"))?;
        let prod = mul_u256_to_u512_fast(numerator1, numerator2);
        let intermediate = sd
            .ceil_div_u512(prod)
            .ok_or(WstethTwoHopError::Overflow("amount0_delta_intermediate"))?;
        u256_ceil_div_fast(intermediate, sqrt_next)
            .ok_or(WstethTwoHopError::Overflow("amount0_delta_div"))?
    } else {
        amount0_delta_up_fast(sqrt_next, sqrt_start, liquidity)?
    };

    let fee_compl = fee_den
        .checked_sub(fee_num)
        .filter(|&v| v > 0)
        .ok_or(WstethTwoHopError::DivisionByZero("step_fee_complement"))?;
    let fee_amount = mul_div_up_fast(net, U256::from_u128(fee_num), U256::from_u128(fee_compl))
        .ok_or(WstethTwoHopError::Overflow("step_fee_amount"))?;
    net.checked_add(fee_amount)
        .ok_or(WstethTwoHopError::Overflow("step_total_cost"))
}

fn step_segment_cost(
    is_ekubo: bool,
    sqrt_start: U256,
    sqrt_next: U256,
    liquidity: u128,
    fee_num: u128,
    fee_den: u128,
) -> Result<U256, WstethTwoHopError> {
    step_segment_cost_with_div(
        is_ekubo, sqrt_start, sqrt_next, liquidity, fee_num, fee_den, None,
    )
}

struct WalkOutcome {
    amount_in_wei: U256,
    ticks_crossed: usize,
    final_tick: i32,
    final_sqrt_price: U256,
    segments_used: usize,
}

enum WalkResult {
    Quoted(WalkOutcome),
    Unavailable(&'static str),
}

#[inline(always)]
fn walk_segments_exact_out_core(
    segments: &[TickSegment],
    amount_out_wei: U256,
    is_ekubo: bool,
    initial_ticks_crossed: usize,
    total_cost_overflowed: bool,
    compute_final_tick: bool,
) -> Result<WalkResult, WstethTwoHopError> {
    if segments.is_empty() {
        return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
    }
    if amount_out_wei.is_zero() {
        return Ok(WalkResult::Unavailable("amount_out_of_range"));
    }

    // Fast path for single unverified active-tick segment (ticks.is_empty()).
    if !segments[0].verified_lower_boundary {
        let seg = &segments[0];
        let liq = seg.liquidity;
        if liq == 0 || amount_out_wei >= seg.step_cap {
            return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
        }
        let delta = if (amount_out_wei.0[2] | amount_out_wei.0[3]) == 0
            && let Some(ld) = seg.liq_div
            && let Some(d) =
                ld.ceil_div_shl_u128(amount_out_wei.0[0], amount_out_wei.0[1], seg.fraction_bits)
        {
            d
        } else {
            let shifted = amount_out_wei
                .checked_shl(seg.fraction_bits)
                .ok_or(WstethTwoHopError::Overflow("unverified_delta_shl"))?;
            u256_ceil_div_fast(shifted, U256::from_u128(liq))
                .ok_or(WstethTwoHopError::DivisionByZero("unverified_delta_div"))?
        };
        let Some(p_next) = seg.sqrt_price_start.checked_sub(delta) else {
            return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
        };
        if p_next <= seg.sqrt_price_end {
            return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
        }
        let total_in = step_segment_cost_with_div(
            is_ekubo,
            seg.sqrt_price_start,
            p_next,
            liq,
            seg.fee_num,
            seg.fee_den,
            seg.sqrt_start_div,
        )?;
        if total_in.is_zero() || total_in >= INT128_BOUND_U256 {
            return Ok(WalkResult::Unavailable("amount_out_of_range"));
        }
        let final_tick = if compute_final_tick {
            tick_at_sqrt_price_bounded(
                p_next,
                is_ekubo,
                seg.tick_lower,
                seg.tick_upper,
                seg.sqrt_price_tick_upper,
            )?
        } else {
            0
        };
        return Ok(WalkResult::Quoted(WalkOutcome {
            amount_in_wei: total_in,
            ticks_crossed: initial_ticks_crossed,
            final_tick,
            final_sqrt_price: p_next,
            segments_used: 1,
        }));
    }

    // Verified multi-tick prefix table lookup: O(1) for active segment & boundary exhaustion,
    // O(log N) binary search for deep multi-tick crossings.
    let target_u512 = amount_out_wei.to_u512();
    if target_u512 > segments[segments.len() - 1].prefix_cap_after {
        if total_cost_overflowed {
            return Err(WstethTwoHopError::Overflow("total_in_add"));
        }
        return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
    }

    let idx = if target_u512 <= segments[0].prefix_cap_after {
        0
    } else if segments.len() <= 8 {
        let mut i = 1;
        while i < segments.len() && segments[i].prefix_cap_after < target_u512 {
            i += 1;
        }
        i
    } else {
        segments.partition_point(|s| s.prefix_cap_after < target_u512)
    };

    let seg = &segments[idx];
    let total_in_before = seg
        .prefix_cost_before
        .ok_or(WstethTwoHopError::Overflow("total_in_add"))?;
    let cap_before = seg
        .prefix_cap_before
        .to_u256()
        .ok_or(WstethTwoHopError::Overflow("remaining_sub"))?;
    let remaining = amount_out_wei
        .checked_sub(cap_before)
        .ok_or(WstethTwoHopError::Overflow("remaining_sub"))?;
    let mut ticks_crossed = seg.prefix_ticks_before;
    let segments_used = idx + 1;

    let (p_next, step_cost) = if remaining == seg.step_cap {
        let cost = match seg.full_step_cost {
            Some(c) => c,
            None => step_segment_cost(
                is_ekubo,
                seg.sqrt_price_start,
                seg.sqrt_price_end,
                seg.liquidity,
                seg.fee_num,
                seg.fee_den,
            )?,
        };
        (seg.sqrt_price_end, cost)
    } else {
        let delta = if (remaining.0[2] | remaining.0[3]) == 0
            && let Some(ld) = seg.liq_div
            && let Some(d) = ld.ceil_div_shl_u128(remaining.0[0], remaining.0[1], seg.fraction_bits)
        {
            d
        } else {
            let shifted = remaining
                .checked_shl(seg.fraction_bits)
                .ok_or(WstethTwoHopError::Overflow("verified_delta_shl"))?;
            u256_ceil_div_fast(shifted, U256::from_u128(seg.liquidity))
                .ok_or(WstethTwoHopError::DivisionByZero("verified_delta_div"))?
        };
        let Some(next) = seg.sqrt_price_start.checked_sub(delta) else {
            return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
        };
        if next < seg.sqrt_price_end || next.is_zero() {
            return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
        }
        let cost = if next == seg.sqrt_price_end
            && let Some(c) = seg.full_step_cost
        {
            c
        } else {
            step_segment_cost_with_div(
                is_ekubo,
                seg.sqrt_price_start,
                next,
                seg.liquidity,
                seg.fee_num,
                seg.fee_den,
                seg.sqrt_start_div,
            )?
        };
        (next, cost)
    };

    let total_in = total_in_before
        .checked_add(step_cost)
        .ok_or(WstethTwoHopError::Overflow("total_in_add"))?;
    if total_in.is_zero() || total_in >= INT128_BOUND_U256 {
        return Ok(WalkResult::Unavailable("amount_out_of_range"));
    }

    if p_next == seg.sqrt_price_end && seg.crosses_initialized {
        ticks_crossed += 1;
    }

    let final_tick = if !compute_final_tick {
        0
    } else if p_next == seg.sqrt_price_end {
        seg.tick_lower - 1
    } else {
        tick_at_sqrt_price_bounded(
            p_next,
            is_ekubo,
            seg.tick_lower,
            seg.tick_upper,
            seg.sqrt_price_tick_upper,
        )?
    };

    Ok(WalkResult::Quoted(WalkOutcome {
        amount_in_wei: total_in,
        ticks_crossed,
        final_tick,
        final_sqrt_price: p_next,
        segments_used,
    }))
}

fn walk_segments_exact_out(
    segments: &[TickSegment],
    amount_out_wei: U256,
    is_ekubo: bool,
    initial_ticks_crossed: usize,
    total_cost_overflowed: bool,
) -> Result<WalkResult, WstethTwoHopError> {
    walk_segments_exact_out_core(
        segments,
        amount_out_wei,
        is_ekubo,
        initial_ticks_crossed,
        total_cost_overflowed,
        true,
    )
}

// --------------------------------------------------------------------------- prepared reusable pool schedule

/// Compact copy-value two-hop quote returned by [`PreparedWstethTwoHopPools::quote_best_exact_out`].
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PreparedWstethQuote {
    pub eth_in_wei: U256,
    pub wsteth_intermediate_wei: U256,
    pub selected_v4_venue_idx: usize,
    pub leg1_ticks_crossed: usize,
    pub leg2_ticks_crossed: usize,
    pub total_ticks_crossed: usize,
}

/// Pre-validated and pre-segmented Ekubo (`ETH/wstETH`) + canonical Uniswap v4 (`wstETH/rETH`)
/// pool schedules for zero-allocation repeated exact-output quoting.
///
/// Constructed ONCE per snapshot (validating all pool invariants, tick ordering/alignment,
/// tick-boundary sqrt prices, combined swap fees, and prefix segment tables). Both
/// [`Self::quote_best_exact_out`] and [`evaluate_wsteth_two_hop`] share this exact representation
/// and the same checked integer segment stepper (`walk_segments_exact_out_core`) for guaranteed
/// 0-wei bit-exact parity.
pub struct PreparedWstethTwoHopPools {
    ekubo: PreparedEkubo,
    v4_pools: [PreparedV4; 2],
}

impl PreparedWstethTwoHopPools {
    /// Validate and pre-build Leg 1 (Ekubo `ETH/wstETH`) and Leg 2 (canonical UniV4 `wstETH/rETH`)
    /// tick-segment schedules ONCE.
    pub fn new(
        ekubo_pool: &EkuboWstethPoolInput,
        ekubo_ticks: &[WstethTickInput],
        v4_pools: &[UniV4WstethPoolInput],
        v4_ticks_by_pool: &BTreeMap<String, Vec<WstethTickInput>>,
        max_ticks_per_pool: usize,
    ) -> Result<Self, WstethTwoHopError> {
        if !(MIN_TICKS_PER_POOL..=MAX_TICKS_PER_POOL).contains(&max_ticks_per_pool) {
            return Err(WstethTwoHopError::InvalidInput(format!(
                "max_ticks must be in {MIN_TICKS_PER_POOL}..={MAX_TICKS_PER_POOL}, got {max_ticks_per_pool}"
            )));
        }

        for pid in v4_ticks_by_pool.keys() {
            validate_lower_hex_fixed(pid, 64, "v4_ticks_by_pool key")?;
            if lookup_canonical_v4_pool(pid).is_none() {
                return Err(WstethTwoHopError::InvalidInput(format!(
                    "unknown v4 pool_id in v4_ticks_by_pool: {pid}"
                )));
            }
        }

        // 1. Pre-validate Ekubo Leg 1 pool and ticks ONCE.
        let ekubo = match validate_ekubo_pool(ekubo_pool)? {
            Some(valid_ekubo) => {
                let parsed_ekubo_ticks = parse_initialized_ticks(
                    valid_ekubo.tick,
                    EKUBO_ETH_WSTETH_TICK_SPACING,
                    valid_ekubo.liquidity,
                    true,
                    ekubo_ticks,
                    max_ticks_per_pool,
                )?;
                build_ekubo_segments(&valid_ekubo, &parsed_ekubo_ticks)?
            }
            None => {
                validate_orphan_ticks_basic(
                    EKUBO_ETH_WSTETH_TICK_SPACING,
                    true,
                    ekubo_ticks,
                    max_ticks_per_pool,
                )?;
                PreparedEkubo::Unavailable {
                    fee_u64: None,
                    status: "pool_unusable",
                }
            }
        };

        // 2. Group and pre-validate all canonical UniV4 Leg 2 pools ONCE (zero-alloc slot tracking).
        let mut slot_counts = [0usize; 2];
        let mut slot_first: [Option<&UniV4WstethPoolInput>; 2] = [None, None];
        for pool in v4_pools {
            validate_lower_hex_fixed(&pool.pool_id, 64, "v4_pool.pool_id")?;
            let Some(slot_idx) = CANONICAL_V4_SPECS
                .iter()
                .position(|spec| spec.pool_id == pool.pool_id)
            else {
                return Err(WstethTwoHopError::InvalidInput(format!(
                    "unknown_pool: {}",
                    pool.pool_id
                )));
            };
            if slot_counts[slot_idx] == 0 {
                slot_first[slot_idx] = Some(pool);
            }
            slot_counts[slot_idx] += 1;
        }

        let mut prepared_v4 = [
            PreparedV4::Missing(CANONICAL_V4_SPECS[0]),
            PreparedV4::Missing(CANONICAL_V4_SPECS[1]),
        ];
        for (slot_idx, &spec) in CANONICAL_V4_SPECS.iter().enumerate() {
            let ticks_for_pool = v4_ticks_by_pool
                .get(spec.pool_id)
                .map(Vec::as_slice)
                .unwrap_or(&[]);
            prepared_v4[slot_idx] = match (slot_counts[slot_idx], slot_first[slot_idx]) {
                (0, _) => {
                    validate_orphan_ticks_basic(
                        spec.tick_spacing,
                        false,
                        ticks_for_pool,
                        max_ticks_per_pool,
                    )?;
                    PreparedV4::Missing(spec)
                }
                (1, Some(single)) => {
                    let (_, validated_opt) = validate_univ4_pool(single)?;
                    match validated_opt {
                        Some(valid_v4) => {
                            let parsed_ticks = parse_initialized_ticks(
                                valid_v4.tick,
                                spec.tick_spacing,
                                valid_v4.liquidity,
                                false,
                                ticks_for_pool,
                                max_ticks_per_pool,
                            )?;
                            build_univ4_segments(&valid_v4, &parsed_ticks)?
                        }
                        None => {
                            validate_orphan_ticks_basic(
                                spec.tick_spacing,
                                false,
                                ticks_for_pool,
                                max_ticks_per_pool,
                            )?;
                            PreparedV4::Unavailable {
                                spec,
                                swap_fee: None,
                                status: "pool_unusable",
                            }
                        }
                    }
                }
                _ => {
                    validate_orphan_ticks_basic(
                        spec.tick_spacing,
                        false,
                        ticks_for_pool,
                        max_ticks_per_pool,
                    )?;
                    PreparedV4::Duplicate(spec)
                }
            };
        }

        Ok(Self {
            ekubo,
            v4_pools: prepared_v4,
        })
    }

    /// Resolve a canonical Leg 2 venue name from its `selected_v4_venue_idx` without allocation.
    #[inline]
    #[must_use]
    pub fn venue_name(&self, idx: usize) -> &'static str {
        CANONICAL_V4_SPECS.get(idx).map_or("", |spec| spec.venue)
    }

    /// Zero-allocation exact-output best two-hop quote across canonical UniV4 Leg 2 pools +
    /// Ekubo Leg 1, matching [`evaluate_wsteth_two_hop`] to 0 wei and preserving deterministic
    /// tie-breaking (strictly smaller `eth_in_wei` wins; ties keep canonical slot 0 before 1).
    #[inline]
    pub fn quote_best_exact_out(
        &self,
        reth_out_wei: U256,
    ) -> Result<Option<PreparedWstethQuote>, WstethTwoHopError> {
        if reth_out_wei.is_zero() || reth_out_wei >= INT128_BOUND_U256 {
            return Ok(None);
        }

        let mut best: Option<PreparedWstethQuote> = None;
        for (slot_idx, prep) in self.v4_pools.iter().enumerate() {
            let PreparedV4::Ready {
                segments: v4_segments,
                init_crossed: v4_init_crossed,
                total_cost_overflowed: v4_overflowed,
                ..
            } = prep
            else {
                continue;
            };
            let WalkResult::Quoted(leg2) = walk_segments_exact_out_core(
                v4_segments,
                reth_out_wei,
                false,
                *v4_init_crossed,
                *v4_overflowed,
                false,
            )?
            else {
                continue;
            };
            let wsteth_intermediate = leg2.amount_in_wei;
            let PreparedEkubo::Ready {
                segments: ek_segments,
                init_crossed: ek_init_crossed,
                total_cost_overflowed: ek_overflowed,
            } = &self.ekubo
            else {
                continue;
            };
            let WalkResult::Quoted(leg1) = walk_segments_exact_out_core(
                ek_segments,
                wsteth_intermediate,
                true,
                *ek_init_crossed,
                *ek_overflowed,
                false,
            )?
            else {
                continue;
            };
            let eth_in = leg1.amount_in_wei;
            let total_ticks_crossed = leg1
                .ticks_crossed
                .checked_add(leg2.ticks_crossed)
                .ok_or(WstethTwoHopError::Overflow("total_ticks_crossed"))?;
            if best.is_none_or(|cur| eth_in < cur.eth_in_wei) {
                best = Some(PreparedWstethQuote {
                    eth_in_wei: eth_in,
                    wsteth_intermediate_wei: wsteth_intermediate,
                    selected_v4_venue_idx: slot_idx,
                    leg1_ticks_crossed: leg1.ticks_crossed,
                    leg2_ticks_crossed: leg2.ticks_crossed,
                    total_ticks_crossed,
                });
            }
        }
        Ok(best)
    }
}

// --------------------------------------------------------------------------- gas break-even evaluator

/// Compute pure-integer gas break-even comparison of an atomic 2-hop executor vs competitor median.
pub fn compare_two_hop_gas_breakeven(
    reth_out_wei: U256,
    eth_in_wei: U256,
    gross_spread_wei: SignedU256,
    base_fee_wei: u128,
    atomic_gas_used: u64,
    competitor_gas_used: u64,
) -> Result<GasBreakevenComparison, WstethTwoHopError> {
    if reth_out_wei.is_zero() || reth_out_wei >= INT128_BOUND_U256 {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "reth_out_wei must be in 1..2^127",
        )));
    }
    if eth_in_wei.is_zero() || eth_in_wei >= INT128_BOUND_U256 {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "eth_in_wei must be in 1..2^127",
        )));
    }
    if atomic_gas_used == 0 || competitor_gas_used == 0 {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "atomic_gas_used and competitor_gas_used must be >= 1",
        )));
    }

    let fee_u256 = U256::from_u128(base_fee_wei);
    let atomic_cost = U256::from_u64(atomic_gas_used)
        .checked_mul(fee_u256)
        .ok_or(WstethTwoHopError::Overflow("atomic_gas_cost_wei"))?;
    let comp_cost = U256::from_u64(competitor_gas_used)
        .checked_mul(fee_u256)
        .ok_or(WstethTwoHopError::Overflow("competitor_gas_cost_wei"))?;
    let savings = SignedU256::from_diff(comp_cost, atomic_cost);
    let atomic_net = gross_spread_wei
        .checked_sub_u256(atomic_cost)
        .ok_or(WstethTwoHopError::Overflow("atomic_net_before_bribe_wei"))?;
    let comp_net =
        gross_spread_wei
            .checked_sub_u256(comp_cost)
            .ok_or(WstethTwoHopError::Overflow(
                "competitor_net_before_bribe_wei",
            ))?;

    let scale = U256::from_u64(BPS_SCALE);
    let atomic_be_bps = if atomic_cost.is_zero() {
        0
    } else {
        mul_div_up_fast(atomic_cost, scale, eth_in_wei)
            .and_then(U256::to_u64)
            .ok_or(WstethTwoHopError::Overflow("atomic_breakeven_spread_bps"))?
    };
    let comp_be_bps = if comp_cost.is_zero() {
        0
    } else {
        mul_div_up_fast(comp_cost, scale, eth_in_wei)
            .and_then(U256::to_u64)
            .ok_or(WstethTwoHopError::Overflow(
                "competitor_breakeven_spread_bps",
            ))?
    };

    Ok(GasBreakevenComparison {
        eth_in_unit: ETH_IN_UNIT,
        reth_out_unit: RETH_OUT_UNIT,
        reth_out_wei,
        eth_in_wei,
        gross_spread_wei,
        base_fee_wei: fee_u256,
        atomic_gas_used,
        competitor_gas_used,
        atomic_gas_cost_wei: atomic_cost,
        competitor_gas_cost_wei: comp_cost,
        gas_savings_wei: savings,
        atomic_net_before_bribe_wei: atomic_net,
        competitor_net_before_bribe_wei: comp_net,
        atomic_breakeven_spread_bps: atomic_be_bps,
        competitor_breakeven_spread_bps: comp_be_bps,
        atomic_profitable: atomic_net.is_positive(),
        competitor_profitable: comp_net.is_positive(),
        counts_toward_direct_5bps_gate: false,
        execution_eligible: false,
        release_permitted: false,
        promotion_evaluated: false,
    })
}

// --------------------------------------------------------------------------- batched two-hop evaluator

fn placeholder_pool_quote(
    spec: CanonicalV4PoolSpec,
    reth_out_wei: U256,
    status: &'static str,
    exchange_rate_wad: Option<U256>,
    gas_used: Option<u64>,
    base_fee_wei: Option<U256>,
) -> WstethTwoHopPoolQuote {
    WstethTwoHopPoolQuote {
        eth_in_unit: ETH_IN_UNIT,
        wsteth_intermediate_unit: WSTETH_INTERMEDIATE_UNIT,
        reth_out_unit: RETH_OUT_UNIT,
        leg1_pool_id: EKUBO_ETH_WSTETH_POOL_ID,
        leg1_venue: EKUBO_ETH_WSTETH_VENUE,
        leg2_pool_id: spec.pool_id,
        leg2_venue: spec.venue,
        reth_out_wei,
        wsteth_intermediate_wei: None,
        eth_in_wei: None,
        effective_eth_per_reth_wad: None,
        leg1_ticks_crossed: 0,
        leg2_ticks_crossed: 0,
        total_ticks_crossed: 0,
        leg1: None,
        leg2: None,
        exchange_rate_wad,
        eth_redeemed_wei: None,
        gross_spread_wei: None,
        gross_spread_bps: None,
        gas_used,
        base_fee_wei,
        gas_cost_wei: None,
        net_before_bribe_wei: None,
        gas_share_of_gross_bps: None,
        status,
        failed_leg: Some("leg2"),
        counts_toward_direct_5bps_gate: false,
        execution_eligible: false,
        release_permitted: false,
        promotion_evaluated: false,
    }
}

#[allow(clippy::too_many_arguments)]
fn evaluate_pair_for_size(
    ekubo: &PreparedEkubo,
    v4: &PreparedV4,
    reth_out_wei: U256,
    exchange_rate_wad: Option<U256>,
    cached_eth_redeemed: &mut Option<U256>,
    gas_used: Option<u64>,
    base_fee_u256: Option<U256>,
    precomputed_gas_cost: Option<U256>,
) -> Result<WstethTwoHopPoolQuote, WstethTwoHopError> {
    let (spec, leg2_quote, wsteth_intermediate_opt) = match v4 {
        PreparedV4::Missing(spec) => {
            return Ok(placeholder_pool_quote(
                *spec,
                reth_out_wei,
                "missing_pool",
                exchange_rate_wad,
                gas_used,
                base_fee_u256,
            ));
        }
        PreparedV4::Duplicate(spec) => {
            return Ok(placeholder_pool_quote(
                *spec,
                reth_out_wei,
                "duplicate_pool",
                exchange_rate_wad,
                gas_used,
                base_fee_u256,
            ));
        }
        PreparedV4::Unavailable {
            spec,
            swap_fee,
            status,
        } => {
            let leg2 = Leg2UniV4Quote {
                pool_id: spec.pool_id,
                venue: spec.venue,
                protocol: "univ4",
                input_unit: WSTETH_INTERMEDIATE_UNIT,
                output_unit: RETH_OUT_UNIT,
                reth_out_wei,
                wsteth_in_wei: None,
                swap_fee_pips: *swap_fee,
                ticks_crossed: 0,
                segments_used: 0,
                final_tick: None,
                final_sqrt_price: None,
                status,
                counts_toward_direct_5bps_gate: false,
                execution_eligible: false,
                release_permitted: false,
                promotion_evaluated: false,
            };
            (*spec, leg2, None)
        }
        PreparedV4::Ready {
            spec,
            swap_fee,
            segments,
            init_crossed,
            total_cost_overflowed,
        } => match walk_segments_exact_out(
            segments,
            reth_out_wei,
            false,
            *init_crossed,
            *total_cost_overflowed,
        )? {
            WalkResult::Quoted(outcome) => {
                let leg2 = Leg2UniV4Quote {
                    pool_id: spec.pool_id,
                    venue: spec.venue,
                    protocol: "univ4",
                    input_unit: WSTETH_INTERMEDIATE_UNIT,
                    output_unit: RETH_OUT_UNIT,
                    reth_out_wei,
                    wsteth_in_wei: Some(outcome.amount_in_wei),
                    swap_fee_pips: Some(*swap_fee),
                    ticks_crossed: outcome.ticks_crossed,
                    segments_used: outcome.segments_used,
                    final_tick: Some(outcome.final_tick),
                    final_sqrt_price: Some(outcome.final_sqrt_price),
                    status: "quoted",
                    counts_toward_direct_5bps_gate: false,
                    execution_eligible: false,
                    release_permitted: false,
                    promotion_evaluated: false,
                };
                (*spec, leg2, Some(outcome.amount_in_wei))
            }
            WalkResult::Unavailable(status) => {
                let leg2 = Leg2UniV4Quote {
                    pool_id: spec.pool_id,
                    venue: spec.venue,
                    protocol: "univ4",
                    input_unit: WSTETH_INTERMEDIATE_UNIT,
                    output_unit: RETH_OUT_UNIT,
                    reth_out_wei,
                    wsteth_in_wei: None,
                    swap_fee_pips: Some(*swap_fee),
                    ticks_crossed: 0,
                    segments_used: 0,
                    final_tick: None,
                    final_sqrt_price: None,
                    status,
                    counts_toward_direct_5bps_gate: false,
                    execution_eligible: false,
                    release_permitted: false,
                    promotion_evaluated: false,
                };
                (*spec, leg2, None)
            }
        },
    };

    let Some(wsteth_intermediate) = wsteth_intermediate_opt else {
        // Mirror Python's rule: never mask an unavailable Ekubo leg behind a Leg 2 boundary.
        let (final_status, failed_leg) = match (leg2_quote.status, ekubo) {
            (
                MULTITICK_BOUNDARY_STATUS,
                PreparedEkubo::Unavailable {
                    status: ek_status, ..
                },
            ) if *ek_status != MULTITICK_BOUNDARY_STATUS => (*ek_status, Some("leg1")),
            (other, _) => (other, Some("leg2")),
        };
        return Ok(WstethTwoHopPoolQuote {
            eth_in_unit: ETH_IN_UNIT,
            wsteth_intermediate_unit: WSTETH_INTERMEDIATE_UNIT,
            reth_out_unit: RETH_OUT_UNIT,
            leg1_pool_id: EKUBO_ETH_WSTETH_POOL_ID,
            leg1_venue: EKUBO_ETH_WSTETH_VENUE,
            leg2_pool_id: spec.pool_id,
            leg2_venue: spec.venue,
            reth_out_wei,
            wsteth_intermediate_wei: None,
            eth_in_wei: None,
            effective_eth_per_reth_wad: None,
            leg1_ticks_crossed: 0,
            leg2_ticks_crossed: leg2_quote.ticks_crossed,
            total_ticks_crossed: 0,
            leg1: None,
            leg2: Some(leg2_quote),
            exchange_rate_wad,
            eth_redeemed_wei: None,
            gross_spread_wei: None,
            gross_spread_bps: None,
            gas_used,
            base_fee_wei: base_fee_u256,
            gas_cost_wei: None,
            net_before_bribe_wei: None,
            gas_share_of_gross_bps: None,
            status: final_status,
            failed_leg,
            counts_toward_direct_5bps_gate: false,
            execution_eligible: false,
            release_permitted: false,
            promotion_evaluated: false,
        });
    };

    let (leg1_quote, eth_in_opt) = match ekubo {
        PreparedEkubo::Unavailable { fee_u64, status } => {
            let leg1 = Leg1EkuboQuote {
                pool_id: EKUBO_ETH_WSTETH_POOL_ID,
                venue: EKUBO_ETH_WSTETH_VENUE,
                protocol: "ekubo",
                input_unit: ETH_IN_UNIT,
                output_unit: WSTETH_INTERMEDIATE_UNIT,
                wsteth_out_wei: wsteth_intermediate,
                eth_in_wei: None,
                fee_u64: *fee_u64,
                ticks_crossed: 0,
                segments_used: 0,
                final_tick: None,
                final_sqrt_price: None,
                status,
                counts_toward_direct_5bps_gate: false,
                execution_eligible: false,
                release_permitted: false,
                promotion_evaluated: false,
            };
            (leg1, None)
        }
        PreparedEkubo::Ready {
            segments,
            init_crossed,
            total_cost_overflowed,
        } => match walk_segments_exact_out(
            segments,
            wsteth_intermediate,
            true,
            *init_crossed,
            *total_cost_overflowed,
        )? {
            WalkResult::Quoted(outcome) => {
                let leg1 = Leg1EkuboQuote {
                    pool_id: EKUBO_ETH_WSTETH_POOL_ID,
                    venue: EKUBO_ETH_WSTETH_VENUE,
                    protocol: "ekubo",
                    input_unit: ETH_IN_UNIT,
                    output_unit: WSTETH_INTERMEDIATE_UNIT,
                    wsteth_out_wei: wsteth_intermediate,
                    eth_in_wei: Some(outcome.amount_in_wei),
                    fee_u64: Some(EKUBO_ETH_WSTETH_FEE_U64),
                    ticks_crossed: outcome.ticks_crossed,
                    segments_used: outcome.segments_used,
                    final_tick: Some(outcome.final_tick),
                    final_sqrt_price: Some(outcome.final_sqrt_price),
                    status: "quoted",
                    counts_toward_direct_5bps_gate: false,
                    execution_eligible: false,
                    release_permitted: false,
                    promotion_evaluated: false,
                };
                (leg1, Some(outcome.amount_in_wei))
            }
            WalkResult::Unavailable(status) => {
                let leg1 = Leg1EkuboQuote {
                    pool_id: EKUBO_ETH_WSTETH_POOL_ID,
                    venue: EKUBO_ETH_WSTETH_VENUE,
                    protocol: "ekubo",
                    input_unit: ETH_IN_UNIT,
                    output_unit: WSTETH_INTERMEDIATE_UNIT,
                    wsteth_out_wei: wsteth_intermediate,
                    eth_in_wei: None,
                    fee_u64: Some(EKUBO_ETH_WSTETH_FEE_U64),
                    ticks_crossed: 0,
                    segments_used: 0,
                    final_tick: None,
                    final_sqrt_price: None,
                    status,
                    counts_toward_direct_5bps_gate: false,
                    execution_eligible: false,
                    release_permitted: false,
                    promotion_evaluated: false,
                };
                (leg1, None)
            }
        },
    };

    let Some(eth_in) = eth_in_opt else {
        let leg1_status = leg1_quote.status;
        let leg1_crossed = leg1_quote.ticks_crossed;
        let leg2_crossed = leg2_quote.ticks_crossed;
        return Ok(WstethTwoHopPoolQuote {
            eth_in_unit: ETH_IN_UNIT,
            wsteth_intermediate_unit: WSTETH_INTERMEDIATE_UNIT,
            reth_out_unit: RETH_OUT_UNIT,
            leg1_pool_id: EKUBO_ETH_WSTETH_POOL_ID,
            leg1_venue: EKUBO_ETH_WSTETH_VENUE,
            leg2_pool_id: spec.pool_id,
            leg2_venue: spec.venue,
            reth_out_wei,
            wsteth_intermediate_wei: Some(wsteth_intermediate),
            eth_in_wei: None,
            effective_eth_per_reth_wad: None,
            leg1_ticks_crossed: leg1_crossed,
            leg2_ticks_crossed: leg2_crossed,
            total_ticks_crossed: 0,
            leg1: Some(leg1_quote),
            leg2: Some(leg2_quote),
            exchange_rate_wad,
            eth_redeemed_wei: None,
            gross_spread_wei: None,
            gross_spread_bps: None,
            gas_used,
            base_fee_wei: base_fee_u256,
            gas_cost_wei: None,
            net_before_bribe_wei: None,
            gas_share_of_gross_bps: None,
            status: leg1_status,
            failed_leg: Some("leg1"),
            counts_toward_direct_5bps_gate: false,
            execution_eligible: false,
            release_permitted: false,
            promotion_evaluated: false,
        });
    };

    let wad_u256 = U256::from_u128(WAD);
    let eff_wad = mul_div_up_fast(eth_in, wad_u256, reth_out_wei)
        .ok_or(WstethTwoHopError::Overflow("effective_eth_per_reth_wad"))?;

    let (eth_redeemed, gross_spread, gross_bps) = if let Some(rate_wad) = exchange_rate_wad {
        let redeemed = match *cached_eth_redeemed {
            Some(r) => r,
            None => {
                let r = mul_div_down_fast(reth_out_wei, rate_wad, wad_u256)
                    .ok_or(WstethTwoHopError::Overflow("eth_redeemed_wei"))?;
                *cached_eth_redeemed = Some(r);
                r
            }
        };
        let spread = SignedU256::from_diff(redeemed, eth_in);
        let bps = floor_div_signed_u256_bps(spread, eth_in)?;
        (Some(redeemed), Some(spread), Some(bps))
    } else {
        (None, None, None)
    };

    let (gas_cost, net_before_bribe, gas_share_bps) = match precomputed_gas_cost {
        Some(gc) => {
            if let Some(spread) = gross_spread {
                let net = spread
                    .checked_sub_u256(gc)
                    .ok_or(WstethTwoHopError::Overflow("net_before_bribe_wei"))?;
                let share = if spread.is_positive() {
                    Some(
                        mul_div_down_fast(gc, U256::from_u64(BPS_SCALE), spread.mag)
                            .and_then(U256::to_u64)
                            .ok_or(WstethTwoHopError::Overflow("gas_share_of_gross_bps"))?,
                    )
                } else {
                    None
                };
                (Some(gc), Some(net), share)
            } else {
                (Some(gc), None, None)
            }
        }
        None => (None, None, None),
    };

    let leg1_crossed = leg1_quote.ticks_crossed;
    let leg2_crossed = leg2_quote.ticks_crossed;
    let total_crossed = leg1_crossed
        .checked_add(leg2_crossed)
        .ok_or(WstethTwoHopError::Overflow("total_ticks_crossed"))?;

    Ok(WstethTwoHopPoolQuote {
        eth_in_unit: ETH_IN_UNIT,
        wsteth_intermediate_unit: WSTETH_INTERMEDIATE_UNIT,
        reth_out_unit: RETH_OUT_UNIT,
        leg1_pool_id: EKUBO_ETH_WSTETH_POOL_ID,
        leg1_venue: EKUBO_ETH_WSTETH_VENUE,
        leg2_pool_id: spec.pool_id,
        leg2_venue: spec.venue,
        reth_out_wei,
        wsteth_intermediate_wei: Some(wsteth_intermediate),
        eth_in_wei: Some(eth_in),
        effective_eth_per_reth_wad: Some(eff_wad),
        leg1_ticks_crossed: leg1_crossed,
        leg2_ticks_crossed: leg2_crossed,
        total_ticks_crossed: total_crossed,
        leg1: Some(leg1_quote),
        leg2: Some(leg2_quote),
        exchange_rate_wad,
        eth_redeemed_wei: eth_redeemed,
        gross_spread_wei: gross_spread,
        gross_spread_bps: gross_bps,
        gas_used,
        base_fee_wei: base_fee_u256,
        gas_cost_wei: gas_cost,
        net_before_bribe_wei: net_before_bribe,
        gas_share_of_gross_bps: gas_share_bps,
        status: "quoted",
        failed_leg: None,
        counts_toward_direct_5bps_gate: false,
        execution_eligible: false,
        release_permitted: false,
        promotion_evaluated: false,
    })
}

/// Evaluate a batch of 1..=32 `rETH` exact-output sizes across Ekubo `0xb89fdd4f` +
/// Uniswap v4 (`0x5a28ed79`, `0xf24af07c`) in ONE call, pre-validating pools and
/// building tick segments once.
pub fn evaluate_wsteth_two_hop(
    req: &WstethTwoHopRequest,
) -> Result<WstethTwoHopResponse, WstethTwoHopError> {
    if req.reth_out_sizes_wei.is_empty() || req.reth_out_sizes_wei.len() > MAX_SIZES_PER_BATCH {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "reth_out_sizes_wei must contain 1..={MAX_SIZES_PER_BATCH} sizes, got {}",
            req.reth_out_sizes_wei.len()
        )));
    }
    for (idx, &size) in req.reth_out_sizes_wei.iter().enumerate() {
        if size.is_zero() || size >= INT128_BOUND_U256 {
            return Err(WstethTwoHopError::InvalidInput(format!(
                "reth_out_sizes_wei[{idx}] must be in 1..2^127"
            )));
        }
    }
    if !(MIN_TICKS_PER_POOL..=MAX_TICKS_PER_POOL).contains(&req.max_ticks) {
        return Err(WstethTwoHopError::InvalidInput(format!(
            "max_ticks must be in {MIN_TICKS_PER_POOL}..={MAX_TICKS_PER_POOL}, got {}",
            req.max_ticks
        )));
    }
    if let Some(rate) = req.exchange_rate_wad
        && rate.is_zero()
    {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "exchange_rate_wad must be positive",
        )));
    }
    if let Some(0) = req.atomic_gas_used {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "atomic_gas_used must be >= 1",
        )));
    }
    if let Some(0) = req.competitor_gas_used {
        return Err(WstethTwoHopError::InvalidInput(String::from(
            "competitor_gas_used must be >= 1",
        )));
    }

    // 1-2. Pre-validate Ekubo Leg 1 + canonical UniV4 Leg 2 pools & ticks ONCE via PreparedWstethTwoHopPools.
    let prepared = PreparedWstethTwoHopPools::new(
        &req.ekubo_pool,
        &req.ekubo_ticks,
        &req.v4_pools,
        &req.v4_ticks_by_pool,
        req.max_ticks,
    )?;

    // 3. Evaluate all sizes in one pass over the prebuilt segment schedules.
    let atomic_gas = req.atomic_gas_used.unwrap_or(DEFAULT_ATOMIC_TWO_HOP_GAS);
    let comp_gas = req
        .competitor_gas_used
        .unwrap_or(DEFAULT_COMPETITOR_MEDIAN_GAS);
    let base_fee_u256 = req.base_fee_wei.map(U256::from_u128);
    let precomputed_gas_cost = match (req.gas_used, base_fee_u256) {
        (Some(gu), Some(bf)) => Some(
            U256::from_u64(gu)
                .checked_mul(bf)
                .ok_or(WstethTwoHopError::Overflow("gas_cost_wei"))?,
        ),
        _ => None,
    };
    let mut results = Vec::with_capacity(req.reth_out_sizes_wei.len());
    for &size_wei in &req.reth_out_sizes_wei {
        let mut cached_eth_redeemed: Option<U256> = None;
        let mut pool_quotes: BTreeMap<&'static str, WstethTwoHopPoolQuote> = BTreeMap::new();
        let mut best_pool_id: Option<&'static str> = None;
        let mut best_eth_in: Option<U256> = None;
        let mut quoted_count = 0usize;
        let mut saw_boundary = false;

        for (slot_idx, prep) in prepared.v4_pools.iter().enumerate() {
            let pid = CANONICAL_V4_SPECS[slot_idx].pool_id;
            let quote = evaluate_pair_for_size(
                &prepared.ekubo,
                prep,
                size_wei,
                req.exchange_rate_wad,
                &mut cached_eth_redeemed,
                req.gas_used,
                base_fee_u256,
                precomputed_gas_cost,
            )?;
            if quote.status == "quoted"
                && let Some(eth_in) = quote.eth_in_wei
            {
                quoted_count += 1;
                // Deterministic tie-break: strictly smaller eth_in_wei wins; ties keep the
                // lexicographically smaller canonical pool_id (secondary 0x5a... before primary 0xf2...).
                if best_eth_in.is_none_or(|cur_best| eth_in < cur_best) {
                    best_eth_in = Some(eth_in);
                    best_pool_id = Some(pid);
                }
            } else if quote.status == MULTITICK_BOUNDARY_STATUS {
                saw_boundary = true;
            }
            pool_quotes.insert(pid, quote);
        }

        let selected_quote = best_pool_id.and_then(|pid| pool_quotes.get(pid).cloned());
        let overall_status = if selected_quote.is_some() {
            "quoted"
        } else if saw_boundary {
            MULTITICK_BOUNDARY_STATUS
        } else {
            "no_quotable_pool"
        };

        let gas_breakeven = match (&selected_quote, req.base_fee_wei) {
            (Some(sel), Some(bf)) => match (sel.eth_in_wei, sel.gross_spread_wei) {
                (Some(eth_in), Some(gross)) => Some(compare_two_hop_gas_breakeven(
                    size_wei, eth_in, gross, bf, atomic_gas, comp_gas,
                )?),
                _ => None,
            },
            _ => None,
        };

        let selected_v4_pool_id = selected_quote.as_ref().map(|q| q.leg2_pool_id);
        let selected_v4_venue = selected_quote.as_ref().map(|q| q.leg2_venue);
        let eth_in_wei = selected_quote.as_ref().and_then(|q| q.eth_in_wei);
        let wsteth_intermediate_wei = selected_quote
            .as_ref()
            .and_then(|q| q.wsteth_intermediate_wei);

        results.push(WstethTwoHopSizeSelection {
            eth_in_unit: ETH_IN_UNIT,
            wsteth_intermediate_unit: WSTETH_INTERMEDIATE_UNIT,
            reth_out_unit: RETH_OUT_UNIT,
            reth_out_wei: size_wei,
            selected_v4_pool_id,
            selected_v4_venue,
            eth_in_wei,
            wsteth_intermediate_wei,
            selected_quote,
            pool_quotes,
            gas_breakeven,
            quoted_pool_count: quoted_count,
            evaluated_pool_count: CANONICAL_V4_SPECS.len(),
            status: overall_status,
            counts_toward_direct_5bps_gate: false,
            execution_eligible: false,
            release_permitted: false,
            promotion_evaluated: false,
        });
    }

    Ok(WstethTwoHopResponse {
        schema: WSTETH_TWO_HOP_SCHEMA,
        eth_in_unit: ETH_IN_UNIT,
        wsteth_intermediate_unit: WSTETH_INTERMEDIATE_UNIT,
        reth_out_unit: RETH_OUT_UNIT,
        leg1_pool_id: EKUBO_ETH_WSTETH_POOL_ID,
        leg2_pool_ids: CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS,
        max_ticks: req.max_ticks,
        results,
        counts_toward_direct_5bps_gate: false,
        execution_eligible: false,
        release_permitted: false,
        promotion_evaluated: false,
        compact_wire: req.compact_wire,
    })
}

// --------------------------------------------------------------------------- unit tests

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cl_depth::{ekubo_tick_to_fixed_sqrt_ratio_x128, uniswap_tick_to_sqrt_price_x96};
    use crate::pool_math::{amount0_delta, amount1_delta};
    use crate::u256_math::{div_rem_u512, mul_div_down, mul_div_up};

    // Real live Ethereum Mainnet block 26,725,708 snapshot (Wave 27 Aleph capture).
    const BLK_26725708_RATE_WAD: u128 = 1_178_627_113_708_307_255;
    const BLK_26725708_BASE_FEE: u128 = 53_413_247;
    const BLK_26725708_EKUBO_RAW: u128 = 37_507_896_968_367_369_079_062_658_470;
    const BLK_26725708_EKUBO_FIXED: &str = "304098396362563123369168418422101377024";
    const BLK_26725708_EKUBO_TICK: i32 = -224_849;
    const BLK_26725708_EKUBO_LIQ: u128 = 1_280_718_491_661_846_044_347_444;
    const BLK_26725708_PRIM_SQRT: &str = "82344928861601755522932526453";
    const BLK_26725708_PRIM_TICK: i32 = 771;
    const BLK_26725708_PRIM_LIQ: u128 = 22_736_421_999_769_337_835_184;
    const BLK_26725708_SEC_SQRT: &str = "82381538302586703777898095756";
    const BLK_26725708_SEC_TICK: i32 = 780;
    const BLK_26725708_SEC_LIQ: u128 = 6_439_470_205_406_877_788_495;

    // Observed Wave 23 mainnet slot0 snapshots (matching test_reth_wsteth_quoter.py).
    const W23_PRIM_SQRT: &str = "81864668802076715727670314381";
    const W23_PRIM_TICK: i32 = 654;
    const W23_PRIM_PROTO: u32 = 102_425;
    const W23_PRIM_LIQ: u128 = 100_665_186_451_912_562_370_620;

    const W23_SEC_SQRT: &str = "81878401383083203901138180977";
    const W23_SEC_TICK: i32 = 658;
    const W23_SEC_PROTO: u32 = 1_638_800;
    const W23_SEC_LIQ: u128 = 6_439_470_205_406_877_788_495;

    fn blk_26725708_ekubo() -> EkuboWstethPoolInput {
        EkuboWstethPoolInput {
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
            sqrt_ratio_raw: BLK_26725708_EKUBO_RAW,
            fixed_sqrt_ratio_x128: Some(U256::from_dec_str(BLK_26725708_EKUBO_FIXED).unwrap()),
            tick: BLK_26725708_EKUBO_TICK,
            liquidity: BLK_26725708_EKUBO_LIQ,
            protocol_fee: None,
            usable: true,
            status: Some(String::from("ok")),
        }
    }

    fn blk_26725708_primary() -> UniV4WstethPoolInput {
        UniV4WstethPoolInput {
            pool_id: String::from(UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
            venue: Some(String::from(UNIV4_WSTETH_RETH_PRIMARY_VENUE)),
            protocol: Some(String::from("univ4")),
            address: Some(String::from(UNIV4_POOL_MANAGER)),
            orientation: String::from("wsteth_reth"),
            currency0: Some(String::from(WSTETH_TOKEN)),
            currency1: Some(String::from(RETH_TOKEN)),
            token0: Some(String::from(WSTETH_TOKEN)),
            token1: Some(String::from(RETH_TOKEN)),
            hooks: Some(String::from(ZERO_ADDRESS)),
            lp_fee_pips: Some(UNIV4_WSTETH_RETH_PRIMARY_LP_FEE),
            fee_pips: Some(UNIV4_WSTETH_RETH_PRIMARY_LP_FEE),
            lp_fee: None,
            protocol_fee: W23_PRIM_PROTO,
            swap_fee_pips: Some(125),
            tick_spacing: UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
            sqrt_price_x96: U256::from_dec_str(BLK_26725708_PRIM_SQRT).unwrap(),
            tick: BLK_26725708_PRIM_TICK,
            liquidity: BLK_26725708_PRIM_LIQ,
            usable: true,
            status: Some(String::from("ok")),
        }
    }

    fn blk_26725708_secondary() -> UniV4WstethPoolInput {
        UniV4WstethPoolInput {
            pool_id: String::from(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID),
            venue: Some(String::from(UNIV4_WSTETH_RETH_SECONDARY_VENUE)),
            protocol: Some(String::from("univ4")),
            address: Some(String::from(UNIV4_POOL_MANAGER)),
            orientation: String::from("wsteth_reth"),
            currency0: Some(String::from(WSTETH_TOKEN)),
            currency1: Some(String::from(RETH_TOKEN)),
            token0: Some(String::from(WSTETH_TOKEN)),
            token1: Some(String::from(RETH_TOKEN)),
            hooks: Some(String::from(ZERO_ADDRESS)),
            lp_fee_pips: Some(UNIV4_WSTETH_RETH_SECONDARY_LP_FEE),
            fee_pips: Some(UNIV4_WSTETH_RETH_SECONDARY_LP_FEE),
            lp_fee: None,
            protocol_fee: W23_SEC_PROTO,
            swap_fee_pips: Some(2_899),
            tick_spacing: UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
            sqrt_price_x96: U256::from_dec_str(BLK_26725708_SEC_SQRT).unwrap(),
            tick: BLK_26725708_SEC_TICK,
            liquidity: BLK_26725708_SEC_LIQ,
            usable: true,
            status: Some(String::from("ok")),
        }
    }

    fn w23_primary() -> UniV4WstethPoolInput {
        let mut p = blk_26725708_primary();
        p.sqrt_price_x96 = U256::from_dec_str(W23_PRIM_SQRT).unwrap();
        p.tick = W23_PRIM_TICK;
        p.liquidity = W23_PRIM_LIQ;
        p
    }

    fn w23_secondary() -> UniV4WstethPoolInput {
        let mut s = blk_26725708_secondary();
        s.sqrt_price_x96 = U256::from_dec_str(W23_SEC_SQRT).unwrap();
        s.tick = W23_SEC_TICK;
        s.liquidity = W23_SEC_LIQ;
        s
    }

    #[test]
    fn mainnet_block_26725708_exact_zero_wei_and_depth_fallback() {
        let req = WstethTwoHopRequest {
            ekubo_pool: blk_26725708_ekubo(),
            v4_pools: vec![blk_26725708_primary(), blk_26725708_secondary()],
            reth_out_sizes_wei: vec![
                U256::from_u128(1_000_000_000_000_000),     // 0.001 rETH
                U256::from_u128(100_000_000_000_000_000),   // 0.100 rETH
                U256::from_u128(1_000_000_000_000_000_000), // 1.000 rETH (primary boundary -> secondary wins!)
                U256::from_u128(5_000_000_000_000_000_000), // 5.000 rETH (both boundary)
            ],
            ekubo_ticks: vec![],
            v4_ticks_by_pool: BTreeMap::new(),
            max_ticks: DEFAULT_MAX_TICKS_PER_POOL,
            exchange_rate_wad: Some(U256::from_u128(BLK_26725708_RATE_WAD)),
            gas_used: Some(271_555),
            base_fee_wei: Some(BLK_26725708_BASE_FEE),
            atomic_gas_used: Some(271_555),
            competitor_gas_used: Some(530_916),
            compact_wire: false,
        };
        let resp = evaluate_wsteth_two_hop(&req).expect("block 26725708 must succeed");
        assert_eq!(resp.schema, WSTETH_TWO_HOP_SCHEMA);
        assert!(!resp.counts_toward_direct_5bps_gate);
        assert!(!resp.execution_eligible);
        assert!(!resp.release_permitted);
        assert!(!resp.promotion_evaluated);
        assert_eq!(resp.results.len(), 4);

        // 0.001 rETH: primary wins, exact 0-wei match with Python reth_wsteth_quoter.py
        let r0 = &resp.results[0];
        assert_eq!(r0.status, "quoted");
        assert_eq!(
            r0.selected_v4_pool_id,
            Some(UNIV4_WSTETH_RETH_PRIMARY_POOL_ID)
        );
        assert_eq!(
            r0.wsteth_intermediate_wei,
            Some(U256::from_u128(925_848_140_544_989))
        );
        assert_eq!(r0.eth_in_wei, Some(U256::from_u128(1_159_343_427_844_957)));

        // 0.100 rETH: primary wins, exact 0-wei match with Python reth_wsteth_quoter.py
        let r1 = &resp.results[1];
        assert_eq!(r1.status, "quoted");
        assert_eq!(
            r1.selected_v4_pool_id,
            Some(UNIV4_WSTETH_RETH_PRIMARY_POOL_ID)
        );
        assert_eq!(
            r1.wsteth_intermediate_wei,
            Some(U256::from_u128(92_585_201_934_505_763))
        );
        assert_eq!(
            r1.eth_in_wei,
            Some(U256::from_u128(115_934_837_770_908_812))
        );
        let sel1 = r1.selected_quote.as_ref().unwrap();
        assert_eq!(
            sel1.eth_redeemed_wei,
            Some(U256::from_u128(117_862_711_370_830_725))
        );
        let be1 = r1.gas_breakeven.as_ref().unwrap();
        assert!(be1.atomic_profitable);
        assert!(be1.gas_savings_wei.is_positive());
        assert!(!be1.execution_eligible);

        // 1.000 rETH: primary hits multi_tick_boundary -> secondary wins deterministically!
        let r2 = &resp.results[2];
        assert_eq!(r2.status, "quoted");
        assert_eq!(r2.quoted_pool_count, 1);
        assert_eq!(
            r2.selected_v4_pool_id,
            Some(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID)
        );
        assert_eq!(
            r2.pool_quotes[UNIV4_WSTETH_RETH_PRIMARY_POOL_ID].status,
            MULTITICK_BOUNDARY_STATUS
        );
        assert_eq!(
            r2.wsteth_intermediate_wei,
            Some(U256::from_u128(927_737_447_756_713_192))
        );
        assert_eq!(
            r2.eth_in_wei,
            Some(U256::from_u128(1_161_710_151_682_273_311))
        );

        // 5.000 rETH: both single-tick pools hit multi_tick_boundary.
        let r3 = &resp.results[3];
        assert_eq!(r3.status, MULTITICK_BOUNDARY_STATUS);
        assert_eq!(r3.selected_v4_pool_id, None);
        assert_eq!(r3.quoted_pool_count, 0);
    }

    #[test]
    fn wave23_mainnet_primary_0_1_reth_and_redemption_exact() {
        let req = WstethTwoHopRequest {
            ekubo_pool: blk_26725708_ekubo(),
            v4_pools: vec![w23_primary()],
            reth_out_sizes_wei: vec![U256::from_u128(100_000_000_000_000_000)],
            ekubo_ticks: vec![],
            v4_ticks_by_pool: BTreeMap::new(),
            max_ticks: DEFAULT_MAX_TICKS_PER_POOL,
            exchange_rate_wad: Some(U256::from_u128(1_178_558_141_180_771_321)),
            gas_used: Some(271_555),
            base_fee_wei: Some(85_388_374),
            atomic_gas_used: None,
            competitor_gas_used: None,
            compact_wire: false,
        };
        let resp = evaluate_wsteth_two_hop(&req).unwrap();
        let r0 = &resp.results[0];
        assert_eq!(r0.status, "quoted");
        assert_eq!(
            r0.wsteth_intermediate_wei,
            Some(U256::from_u128(93_674_386_384_379_430))
        );
        let sel = r0.selected_quote.as_ref().unwrap();
        assert_eq!(
            sel.eth_redeemed_wei,
            Some(U256::from_u128(117_855_814_118_077_132))
        );
        assert_eq!(
            r0.pool_quotes[UNIV4_WSTETH_RETH_SECONDARY_POOL_ID].status,
            "missing_pool"
        );
    }

    #[test]
    fn univ4_word_boundary_tick_512_and_zero_liquidity_gap_on_secondary() {
        // 1. Primary 0xf24af07c crossing 256-tick word boundary at tick 512 (word 2 -> word 1).
        let wb_tick = 514;
        let lo = uniswap_tick_to_sqrt_price_x96(wb_tick).unwrap();
        let hi = uniswap_tick_to_sqrt_price_x96(wb_tick + 1).unwrap();
        let wb_sqrt = lo.checked_add(hi).unwrap().checked_shr(1).unwrap();
        let wb_l0: u128 = 40_000_000_000_000_000_000_000;
        let wb_l1: u128 = 90_000_000_000_000_000_000_000;

        let mut wb_primary = w23_primary();
        wb_primary.tick = wb_tick;
        wb_primary.sqrt_price_x96 = wb_sqrt;
        wb_primary.liquidity = wb_l0;

        let cap_wb_word = amount1_delta(
            uniswap_tick_to_sqrt_price_x96(512).unwrap(),
            wb_sqrt,
            wb_l0,
            false,
        )
        .unwrap();
        let cap_wb_to_505 = cap_wb_word
            .checked_add(
                amount1_delta(
                    uniswap_tick_to_sqrt_price_x96(505).unwrap(),
                    uniswap_tick_to_sqrt_price_x96(512).unwrap(),
                    wb_l0,
                    false,
                )
                .unwrap(),
            )
            .unwrap();

        let mut v4_ticks = BTreeMap::new();
        v4_ticks.insert(
            String::from(UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
            vec![
                WstethTickInput {
                    tick: 505,
                    liquidity_net: (wb_l0 as i128) - (wb_l1 as i128),
                    initialized: true,
                    liquidity_gross: None,
                },
                WstethTickInput {
                    tick: 500,
                    liquidity_net: wb_l1 as i128,
                    initialized: true,
                    liquidity_gross: None,
                },
            ],
        );

        let ekubo = blk_26725708_ekubo();
        let ekubo_lower = (ekubo.tick.div_euclid(100)) * 100;
        let ekubo_ticks = vec![
            WstethTickInput {
                tick: ekubo_lower,
                liquidity_net: 0,
                initialized: false,
                liquidity_gross: None,
            },
            WstethTickInput {
                tick: ekubo_lower - 100,
                liquidity_net: 0,
                initialized: false,
                liquidity_gross: None,
            },
            WstethTickInput {
                tick: ekubo_lower - 200,
                liquidity_net: 0,
                initialized: false,
                liquidity_gross: None,
            },
        ];

        let req_wb = WstethTwoHopRequest {
            ekubo_pool: ekubo.clone(),
            v4_pools: vec![wb_primary],
            reth_out_sizes_wei: vec![
                cap_wb_word.checked_add(U256::ONE).unwrap(),
                cap_wb_to_505.checked_add(U256::ONE).unwrap(),
            ],
            ekubo_ticks: ekubo_ticks.clone(),
            v4_ticks_by_pool: v4_ticks,
            max_ticks: 8,
            exchange_rate_wad: None,
            gas_used: None,
            base_fee_wei: None,
            atomic_gas_used: None,
            competitor_gas_used: None,
            compact_wire: false,
        };
        let resp_wb = evaluate_wsteth_two_hop(&req_wb).unwrap();
        let leg2_after_word = resp_wb.results[0]
            .selected_quote
            .as_ref()
            .unwrap()
            .leg2
            .as_ref()
            .unwrap();
        // Crossed uninitialized word boundary 512 -> 2 segments used, 0 initialized ticks crossed!
        assert_eq!(leg2_after_word.status, "quoted");
        assert_eq!(leg2_after_word.ticks_crossed, 0);
        assert_eq!(leg2_after_word.segments_used, 2);

        let leg2_after_505 = resp_wb.results[1]
            .selected_quote
            .as_ref()
            .unwrap()
            .leg2
            .as_ref()
            .unwrap();
        // Crossed initialized tick 505 -> 3 segments used, 1 initialized tick crossed!
        assert_eq!(leg2_after_505.status, "quoted");
        assert_eq!(leg2_after_505.ticks_crossed, 1);
        assert_eq!(leg2_after_505.segments_used, 3);

        // 2. Secondary 0x5a28ed79 zero-liquidity gap [625, 650).
        let sec = w23_secondary();
        let s2_l1: u128 = 12_000_000_000_000_000_000_000;
        let s2_l2: u128 = 8_000_000_000_000_000_000_000;
        let cap_s2_0 = amount1_delta(
            uniswap_tick_to_sqrt_price_x96(650).unwrap(),
            sec.sqrt_price_x96,
            W23_SEC_LIQ,
            false,
        )
        .unwrap();
        let mut sec_ticks = BTreeMap::new();
        sec_ticks.insert(
            String::from(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID),
            vec![
                WstethTickInput {
                    tick: 650,
                    liquidity_net: W23_SEC_LIQ as i128,
                    initialized: true,
                    liquidity_gross: None,
                },
                WstethTickInput {
                    tick: 625,
                    liquidity_net: -(s2_l1 as i128),
                    initialized: true,
                    liquidity_gross: None,
                },
                WstethTickInput {
                    tick: 600,
                    liquidity_net: (s2_l1 as i128) - (s2_l2 as i128),
                    initialized: true,
                    liquidity_gross: None,
                },
                WstethTickInput {
                    tick: 550,
                    liquidity_net: s2_l2 as i128,
                    initialized: true,
                    liquidity_gross: None,
                },
            ],
        );
        let req_gap = WstethTwoHopRequest {
            ekubo_pool: ekubo,
            v4_pools: vec![sec],
            reth_out_sizes_wei: vec![cap_s2_0.checked_add(U256::ONE).unwrap()],
            ekubo_ticks,
            v4_ticks_by_pool: sec_ticks,
            max_ticks: 8,
            exchange_rate_wad: None,
            gas_used: None,
            base_fee_wei: None,
            atomic_gas_used: None,
            competitor_gas_used: None,
            compact_wire: false,
        };
        let resp_gap = evaluate_wsteth_two_hop(&req_gap).unwrap();
        let leg2_gap = resp_gap.results[0]
            .selected_quote
            .as_ref()
            .unwrap()
            .leg2
            .as_ref()
            .unwrap();
        assert_eq!(leg2_gap.status, "quoted");
        // Crossed 650, jumped zero-liquidity gap [625, 650), crossed 625 -> 2 ticks crossed!
        assert_eq!(leg2_gap.ticks_crossed, 2);
        assert_eq!(leg2_gap.segments_used, 3);
    }

    #[test]
    fn hostile_fail_closed_inputs_rejected() {
        let base_req = WstethTwoHopRequest {
            ekubo_pool: blk_26725708_ekubo(),
            v4_pools: vec![blk_26725708_primary(), blk_26725708_secondary()],
            reth_out_sizes_wei: vec![U256::from_u128(100_000_000_000_000_000)],
            ekubo_ticks: vec![],
            v4_ticks_by_pool: BTreeMap::new(),
            max_ticks: 8,
            exchange_rate_wad: Some(U256::from_u128(BLK_26725708_RATE_WAD)),
            gas_used: Some(250_000),
            base_fee_wei: Some(BLK_26725708_BASE_FEE),
            atomic_gas_used: None,
            competitor_gas_used: None,
            compact_wire: false,
        };

        // 1. Unknown JSON field rejected by serde(deny_unknown_fields).
        let mut json_val = serde_json::to_value(&base_req).unwrap();
        json_val["rogue_field"] = serde_json::json!(1);
        assert!(serde_json::from_value::<WstethTwoHopRequest>(json_val).is_err());

        // 2. Floating-point JSON rejected.
        let mut float_val = serde_json::to_value(&base_req).unwrap();
        float_val["base_fee_wei"] = serde_json::json!(1.5);
        assert!(serde_json::from_value::<WstethTwoHopRequest>(float_val).is_err());

        // 3. Boolean in numeric field rejected.
        let mut bool_val = serde_json::to_value(&base_req).unwrap();
        bool_val["gas_used"] = serde_json::json!(true);
        assert!(serde_json::from_value::<WstethTwoHopRequest>(bool_val).is_err());

        // 4. Negative size rejected.
        let mut neg_val = serde_json::to_value(&base_req).unwrap();
        neg_val["reth_out_sizes_wei"] = serde_json::json!(["-1"]);
        assert!(serde_json::from_value::<WstethTwoHopRequest>(neg_val).is_err());

        // 5. Overflow size (>= 2^127) rejected.
        let mut over = base_req.clone();
        over.reth_out_sizes_wei = vec![INT128_BOUND_U256];
        assert!(evaluate_wsteth_two_hop(&over).is_err());

        // 6. Bad Ekubo pool ID rejected.
        let mut bad_ek = base_req.clone();
        bad_ek.ekubo_pool.pool_id = format!("0x{}", "22".repeat(32));
        assert!(evaluate_wsteth_two_hop(&bad_ek).is_err());

        // 7. Bad UniV4 pool ID rejected.
        let mut bad_v4 = base_req.clone();
        bad_v4.v4_pools[0].pool_id = format!("0x{}", "11".repeat(32));
        assert!(evaluate_wsteth_two_hop(&bad_v4).is_err());

        // 8. Non-aligned secondary tick (spacing = 25) rejected.
        let mut bad_align = base_req.clone();
        bad_align.v4_ticks_by_pool.insert(
            String::from(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID),
            vec![WstethTickInput {
                tick: 751,
                liquidity_net: 0,
                initialized: true,
                liquidity_gross: None,
            }],
        );
        assert!(evaluate_wsteth_two_hop(&bad_align).is_err());

        // 9. Out-of-order ticks rejected.
        let mut bad_order = base_req.clone();
        bad_order.v4_ticks_by_pool.insert(
            String::from(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID),
            vec![
                WstethTickInput {
                    tick: 725,
                    liquidity_net: 0,
                    initialized: true,
                    liquidity_gross: None,
                },
                WstethTickInput {
                    tick: 750,
                    liquidity_net: 0,
                    initialized: true,
                    liquidity_gross: None,
                },
            ],
        );
        assert!(evaluate_wsteth_two_hop(&bad_order).is_err());

        // 10. Non-contiguous Ekubo ticks rejected.
        let mut bad_contig = base_req.clone();
        let active_lower = (BLK_26725708_EKUBO_TICK.div_euclid(100)) * 100;
        bad_contig.ekubo_ticks = vec![
            WstethTickInput {
                tick: active_lower,
                liquidity_net: 0,
                initialized: true,
                liquidity_gross: None,
            },
            WstethTickInput {
                tick: active_lower - 200,
                liquidity_net: 0,
                initialized: true,
                liquidity_gross: None,
            },
        ];
        assert!(evaluate_wsteth_two_hop(&bad_contig).is_err());

        // 11. Invalid liquidity transition (L_after < 0) rejected.
        let mut bad_liq_neg = base_req.clone();
        bad_liq_neg.v4_ticks_by_pool.insert(
            String::from(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID),
            vec![WstethTickInput {
                tick: 775,
                liquidity_net: (BLK_26725708_SEC_LIQ + 1) as i128,
                initialized: true,
                liquidity_gross: None,
            }],
        );
        assert!(evaluate_wsteth_two_hop(&bad_liq_neg).is_err());

        // 12. Invalid liquidity transition (L_after >= 2^128) rejected.
        let mut bad_liq_ovf = base_req.clone();
        bad_liq_ovf.v4_pools[1].liquidity = u128::MAX - 5;
        bad_liq_ovf.v4_ticks_by_pool.insert(
            String::from(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID),
            vec![WstethTickInput {
                tick: 775,
                liquidity_net: -10,
                initialized: true,
                liquidity_gross: None,
            }],
        );
        assert!(evaluate_wsteth_two_hop(&bad_liq_ovf).is_err());

        // 13. Upper-12-bit protocol_fee > 1000 rejected.
        let mut bad_proto = base_req;
        bad_proto.v4_pools[0].protocol_fee = 1_001 << 12;
        assert!(evaluate_wsteth_two_hop(&bad_proto).is_err());
    }

    #[test]
    fn edge_cases_tick_boundary_start_zero_active_liq_ekubo_cliff_neg_spread_and_tiebreak() {
        let ekubo = blk_26725708_ekubo();
        let active_lower = ekubo.tick.div_euclid(100) * 100;

        // 1. Starting exactly on tick boundary 654 on primary -> immediate 0-delta crossing (ticks_crossed == 1).
        let mut eq_primary = w23_primary();
        eq_primary.tick = 654;
        eq_primary.sqrt_price_x96 = uniswap_tick_to_sqrt_price_x96(654).unwrap();
        eq_primary.liquidity = 50_000_000_000_000_000_000_000;
        let l1: u128 = 90_000_000_000_000_000_000_000;
        let mut eq_ticks = BTreeMap::new();
        eq_ticks.insert(
            String::from(UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
            vec![
                WstethTickInput {
                    tick: 654,
                    liquidity_net: (eq_primary.liquidity as i128) - (l1 as i128),
                    initialized: true,
                    liquidity_gross: None,
                },
                WstethTickInput {
                    tick: 653,
                    liquidity_net: l1 as i128,
                    initialized: true,
                    liquidity_gross: None,
                },
            ],
        );
        let req_eq = WstethTwoHopRequest {
            ekubo_pool: ekubo.clone(),
            v4_pools: vec![eq_primary],
            reth_out_sizes_wei: vec![U256::ONE],
            ekubo_ticks: vec![],
            v4_ticks_by_pool: eq_ticks,
            max_ticks: 8,
            exchange_rate_wad: None,
            gas_used: None,
            base_fee_wei: None,
            atomic_gas_used: None,
            competitor_gas_used: None,
            compact_wire: false,
        };
        let resp_eq = evaluate_wsteth_two_hop(&req_eq).unwrap();
        let leg2_eq = resp_eq.results[0]
            .selected_quote
            .as_ref()
            .unwrap()
            .leg2
            .as_ref()
            .unwrap();
        assert_eq!(leg2_eq.status, "quoted");
        assert_eq!(leg2_eq.ticks_crossed, 1);

        // 2. Zero active liquidity (L = 0) on secondary backed by deeper range [600, 625).
        let mut z_sec = w23_secondary();
        z_sec.liquidity = 0;
        let z_l1: u128 = 10_000_000_000_000_000_000_000;
        let mut z_ticks = BTreeMap::new();
        z_ticks.insert(
            String::from(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID),
            vec![
                WstethTickInput {
                    tick: 625,
                    liquidity_net: -(z_l1 as i128),
                    initialized: true,
                    liquidity_gross: None,
                },
                WstethTickInput {
                    tick: 600,
                    liquidity_net: z_l1 as i128,
                    initialized: true,
                    liquidity_gross: None,
                },
            ],
        );
        let req_z = WstethTwoHopRequest {
            ekubo_pool: ekubo.clone(),
            v4_pools: vec![z_sec],
            reth_out_sizes_wei: vec![U256::from_u128(100_000_000_000_000_000)],
            ekubo_ticks: vec![],
            v4_ticks_by_pool: z_ticks,
            max_ticks: 8,
            exchange_rate_wad: None,
            gas_used: None,
            base_fee_wei: None,
            atomic_gas_used: None,
            competitor_gas_used: None,
            compact_wire: false,
        };
        let resp_z = evaluate_wsteth_two_hop(&req_z).unwrap();
        let leg2_z = resp_z.results[0]
            .selected_quote
            .as_ref()
            .unwrap()
            .leg2
            .as_ref()
            .unwrap();
        assert_eq!(leg2_z.status, "quoted");
        assert_eq!(leg2_z.ticks_crossed, 1);

        // 3. Ekubo liquidity cliff at active_lower (drops to L=0) + negative spread floor bps!
        let mut low_ek = ekubo.clone();
        low_ek.liquidity = 100_000_000_000_000_000_000; // ~2.2e15 wstETH cap: 0.001 rETH fits, 1.0 rETH hits cliff!
        let ek_cliff = vec![
            WstethTickInput {
                tick: active_lower,
                liquidity_net: low_ek.liquidity as i128,
                initialized: true,
                liquidity_gross: None,
            },
            WstethTickInput {
                tick: active_lower - 100,
                liquidity_net: 0,
                initialized: false,
                liquidity_gross: None,
            },
        ];
        let req_cliff = WstethTwoHopRequest {
            ekubo_pool: low_ek,
            v4_pools: vec![w23_primary()],
            reth_out_sizes_wei: vec![
                U256::from_u128(1_000_000_000_000_000), // 0.001 rETH -> fits before cliff
                U256::from_u128(1_000_000_000_000_000_000), // 1.0 rETH -> hits Leg 1 Ekubo cliff!
            ],
            ekubo_ticks: ek_cliff,
            v4_ticks_by_pool: BTreeMap::new(),
            max_ticks: 8,
            // Intentionally low exchange rate (1.0 ETH/rETH < ~1.16 ETH/rETH) -> negative spread!
            exchange_rate_wad: Some(U256::from_u128(WAD)),
            gas_used: Some(250_000),
            base_fee_wei: Some(1_000_000_000),
            atomic_gas_used: None,
            competitor_gas_used: None,
            compact_wire: false,
        };
        let resp_cliff = evaluate_wsteth_two_hop(&req_cliff).unwrap();
        let sel0 = resp_cliff.results[0].selected_quote.as_ref().unwrap();
        assert_eq!(sel0.status, "quoted");
        assert!(sel0.gross_spread_wei.unwrap().neg);
        assert!(sel0.gross_spread_bps.unwrap() < 0);
        assert_eq!(sel0.gas_share_of_gross_bps, None);
        assert!(
            !resp_cliff.results[0]
                .gas_breakeven
                .as_ref()
                .unwrap()
                .atomic_profitable
        );

        let q1_prim = &resp_cliff.results[1].pool_quotes[UNIV4_WSTETH_RETH_PRIMARY_POOL_ID];
        assert_eq!(q1_prim.status, MULTITICK_BOUNDARY_STATUS);
        assert_eq!(q1_prim.failed_leg, Some("leg1"));

        // 4. Unusable Ekubo is NOT masked behind a Leg 2 multi_tick_boundary.
        let mut unusable_ek = ekubo.clone();
        unusable_ek.usable = false;
        let req_unusable = WstethTwoHopRequest {
            ekubo_pool: unusable_ek,
            v4_pools: vec![blk_26725708_primary()],
            reth_out_sizes_wei: vec![U256::from_u128(5_000_000_000_000_000_000)],
            ekubo_ticks: vec![],
            v4_ticks_by_pool: BTreeMap::new(),
            max_ticks: 8,
            exchange_rate_wad: None,
            gas_used: None,
            base_fee_wei: None,
            atomic_gas_used: None,
            competitor_gas_used: None,
            compact_wire: false,
        };
        let resp_unusable = evaluate_wsteth_two_hop(&req_unusable).unwrap();
        let q_unusable = &resp_unusable.results[0].pool_quotes[UNIV4_WSTETH_RETH_PRIMARY_POOL_ID];
        assert_eq!(q_unusable.status, "pool_unusable");
        assert_eq!(q_unusable.failed_leg, Some("leg1"));

        // 5. Duplicate primary pool fails closed on primary while secondary quotes + 1 wei tie-break!
        let req_dup = WstethTwoHopRequest {
            ekubo_pool: ekubo.clone(),
            v4_pools: vec![
                blk_26725708_primary(),
                blk_26725708_primary(),
                blk_26725708_secondary(),
            ],
            reth_out_sizes_wei: vec![U256::from_u128(100_000_000_000_000_000)],
            ekubo_ticks: vec![],
            v4_ticks_by_pool: BTreeMap::new(),
            max_ticks: 8,
            exchange_rate_wad: None,
            gas_used: None,
            base_fee_wei: None,
            atomic_gas_used: None,
            competitor_gas_used: None,
            compact_wire: false,
        };
        let resp_dup = evaluate_wsteth_two_hop(&req_dup).unwrap();
        assert_eq!(
            resp_dup.results[0].pool_quotes[UNIV4_WSTETH_RETH_PRIMARY_POOL_ID].status,
            "duplicate_pool"
        );
        assert_eq!(
            resp_dup.results[0].selected_v4_pool_id,
            Some(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID)
        );

        let req_tie = WstethTwoHopRequest {
            ekubo_pool: ekubo,
            v4_pools: vec![blk_26725708_primary(), blk_26725708_secondary()],
            reth_out_sizes_wei: vec![U256::ONE],
            ekubo_ticks: vec![],
            v4_ticks_by_pool: BTreeMap::new(),
            max_ticks: 8,
            exchange_rate_wad: None,
            gas_used: None,
            base_fee_wei: None,
            atomic_gas_used: None,
            competitor_gas_used: None,
            compact_wire: false,
        };
        let resp_tie = evaluate_wsteth_two_hop(&req_tie).unwrap();
        assert_eq!(
            resp_tie.results[0].pool_quotes[UNIV4_WSTETH_RETH_PRIMARY_POOL_ID].eth_in_wei,
            resp_tie.results[0].pool_quotes[UNIV4_WSTETH_RETH_SECONDARY_POOL_ID].eth_in_wei
        );
        // Lexicographical tie-break: 0x5a28ed79... < 0xf24af07c...
        assert_eq!(
            resp_tie.results[0].selected_v4_pool_id,
            Some(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID)
        );

        // Verify compact_wire serialization emits exact compact schema and shrinks wire size.
        let mut req_compact = req_tie.clone();
        req_compact.compact_wire = true;
        let resp_compact = evaluate_wsteth_two_hop(&req_compact).unwrap();
        let verbose_json = serde_json::to_string(&resp_tie).unwrap();
        let compact_json = serde_json::to_string(&resp_compact).unwrap();
        assert!(compact_json.len() * 3 < verbose_json.len());
        let cv: serde_json::Value = serde_json::from_str(&compact_json).unwrap();
        assert_eq!(cv["schema"], WSTETH_TWO_HOP_COMPACT_SCHEMA);
        assert_eq!(cv["counts_toward_direct_5bps_gate"], false);
        assert_eq!(cv["execution_eligible"], false);
        assert_eq!(cv["release_permitted"], false);
        assert_eq!(cv["promotion_evaluated"], false);
    }

    #[test]
    fn fast_math_tick_math_and_decimal_formatters_match_reference_bit_for_bit() {
        // 1. Uniswap tick math parity across boundaries, negative, zero, and positive ticks.
        let uni_ticks = [
            UNISWAP_MIN_TICK,
            UNISWAP_MIN_TICK + 1,
            -100_000,
            -512,
            -1,
            0,
            1,
            2,
            25,
            500,
            512,
            654,
            770,
            771,
            775,
            780,
            1_024,
            100_000,
            UNISWAP_MAX_TICK - 1,
            UNISWAP_MAX_TICK,
        ];
        for t in uni_ticks {
            assert_eq!(
                uniswap_tick_to_sqrt_price_x96_fast(t).unwrap(),
                uniswap_tick_to_sqrt_price_x96(t).unwrap(),
                "uniswap tick {t}"
            );
        }
        for t in 700..=820 {
            assert_eq!(
                uniswap_tick_to_sqrt_price_x96_fast(t).unwrap(),
                uniswap_tick_to_sqrt_price_x96(t).unwrap(),
                "uniswap tick {t}"
            );
        }

        // 2. Ekubo tick math parity across boundaries, negative, zero, and positive ticks.
        let ek_ticks = [
            EKUBO_MIN_TICK,
            EKUBO_MIN_TICK + 1,
            -1_000_000,
            -225_200,
            -224_900,
            -224_849,
            -224_848,
            -100,
            -1,
            0,
            1,
            100,
            224_849,
            1_000_000,
            EKUBO_MAX_TICK - 1,
            EKUBO_MAX_TICK,
        ];
        for t in ek_ticks {
            assert_eq!(
                ekubo_tick_to_fixed_sqrt_ratio_x128_fast(t).unwrap(),
                ekubo_tick_to_fixed_sqrt_ratio_x128(t).unwrap(),
                "ekubo tick {t}"
            );
        }

        // 3. Knuth U512 division, mul_div_down/up, and amount0/amount1 parity.
        let test_vals = [
            U256::ONE,
            U256::from_u64(3),
            U256::from_u64(u64::MAX),
            U256::from_u128(1_178_627_113_708_307_255),
            U256::from_u128(u128::MAX),
            U256::Q96,
            U256::Q128,
            U256::from_dec_str("304098396362563123369168418422101377024").unwrap(),
            U256::from_dec_str("82344928861601755522932526453").unwrap(),
            U256::MAX,
        ];
        for &a in &test_vals {
            for &b in &test_vals {
                for &d in &test_vals {
                    assert_eq!(
                        mul_div_down_fast(a, b, d),
                        mul_div_down(a, b, d),
                        "mul_div_down({a}, {b}, {d})"
                    );
                    assert_eq!(
                        mul_div_up_fast(a, b, d),
                        mul_div_up(a, b, d),
                        "mul_div_up({a}, {b}, {d})"
                    );
                }
                let prod = mul_u256_to_u512_fast(a, b);
                assert_eq!(prod, mul_u256_to_u512(a, b));
                let (q_ref, r_ref) = div_rem_u512(prod, a.to_u512()).unwrap();
                let (q_fast, r_fast, rem_nz) = u512_div_core(prod, a.to_u512(), true).unwrap();
                assert_eq!(q_fast, q_ref);
                assert_eq!(r_fast, r_ref);
                assert_eq!(rem_nz, !r_ref.is_zero());
            }
        }

        let p_lo = uniswap_tick_to_sqrt_price_x96(770).unwrap();
        let p_hi = uniswap_tick_to_sqrt_price_x96(771).unwrap();
        for liq in [
            1u128,
            10_000,
            22_736_421_999_769_337_835_184,
            (1u128 << 98) + 777,
        ] {
            assert_eq!(
                amount0_delta_up_fast(p_lo, p_hi, liq).unwrap(),
                amount0_delta(p_lo, p_hi, liq, true).unwrap()
            );
            assert_eq!(
                amount1_delta_down_fast(p_lo, p_hi, liq).unwrap(),
                amount1_delta(p_lo, p_hi, liq, false).unwrap()
            );
        }

        // 4. Fast decimal formatter & parser roundtrip against U256::to_dec_string.
        let dec_cases = [
            U256::ZERO,
            U256::ONE,
            U256::from_u64(9),
            U256::from_u64(10),
            U256::from_u64(99),
            U256::from_u64(100),
            U256::from_u64(u64::MAX),
            U256::from_u128(E19_U128 - 1),
            U256::from_u128(E19_U128),
            U256::from_u128(E19_U128 + 1),
            U256::from_u128(u128::MAX),
            U256::from_dec_str("304098396362563123369168418422101377024").unwrap(),
            U256::from_dec_str("1000000000000000000000000000000000000000").unwrap(),
            U256::MAX,
        ];
        for val in dec_cases {
            let expected = val.to_dec_string();
            let mut buf = [0u8; 80];
            let idx = format_u256_into(val, &mut buf);
            let actual = std::str::from_utf8(&buf[idx..]).unwrap();
            assert_eq!(actual, expected, "format_u256_into({val})");
            assert_eq!(parse_strict_u256_str(actual).unwrap(), val);
            let neg_s = SignedU256 {
                neg: !val.is_zero(),
                mag: val,
            };
            let expected_neg = if val.is_zero() {
                String::from("0")
            } else {
                format!("-{expected}")
            };
            assert_eq!(neg_s.to_dec_string(), expected_neg);
        }
        // 5. PrecompDivU128 exact bit-for-bit parity against div_rem_u512 across u64 & u128 divisors.
        let divs: [u128; 10] = [
            1,
            3,
            (1u128 << 63) - 1,
            1u128 << 63,
            u64::MAX as u128,
            (u64::MAX as u128) + 1,
            22_736_421_999_769_337_835_184,
            81_864_668_802_076_715_727_670_314_381,
            (1u128 << 127) + 123_456_789,
            u128::MAX,
        ];
        let rems: [u128; 7] = [
            0,
            1,
            999_999_999_999_999_999,
            72 * WAD,
            120 * WAD,
            u64::MAX as u128,
            (1u128 << 127) - 1,
        ];
        for &d in &divs {
            let pd = PrecompDivU128::new(d);
            let d_u512 = U512::from_u128(d);
            for &r in &rems {
                let r_u256 = U256::from_u128(r);
                for bits in [96u32, 128u32] {
                    if let Some(got) = pd.ceil_div_shl_u128(r_u256.0[0], r_u256.0[1], bits) {
                        let num = r_u256.to_u512().checked_shl(bits).unwrap();
                        let (q_ref, rem_ref) = div_rem_u512(num, d_u512).unwrap();
                        let expected = if rem_ref.is_zero() {
                            q_ref.to_u256().unwrap()
                        } else {
                            q_ref.to_u256().unwrap().checked_add(U256::ONE).unwrap()
                        };
                        assert_eq!(
                            got, expected,
                            "ceil_div_shl_u128(r={r}, bits={bits}, d={d})"
                        );
                    }
                }
                for mult in [U256::ONE, U256::from_u128(WAD), U256::Q96, U256::Q128] {
                    let prod = mul_u256_to_u512(r_u256, mult);
                    let got = pd.ceil_div_u512(prod);
                    let (q_ref, rem_ref) = div_rem_u512(prod, d_u512).unwrap();
                    let expected = q_ref.to_u256().and_then(|q| {
                        if rem_ref.is_zero() {
                            Some(q)
                        } else {
                            q.checked_add(U256::ONE)
                        }
                    });
                    assert_eq!(got, expected, "ceil_div_u512(r={r}, mult={mult}, d={d})");
                }
            }
        }
    }

    #[test]
    fn prepared_wsteth_two_hop_pools_matches_evaluate_wsteth_two_hop_zero_wei() {
        // 1. Single-tick mainnet block 26,725,708 (including primary boundary -> secondary fallback & tie-break).
        let ekubo = blk_26725708_ekubo();
        let v4_pools = vec![blk_26725708_primary(), blk_26725708_secondary()];
        let empty_v4_ticks: BTreeMap<String, Vec<WstethTickInput>> = BTreeMap::new();
        let prepared = PreparedWstethTwoHopPools::new(
            &ekubo,
            &[],
            &v4_pools,
            &empty_v4_ticks,
            DEFAULT_MAX_TICKS_PER_POOL,
        )
        .unwrap();

        let sizes = vec![
            U256::ONE,                                  // 1 wei tie -> secondary slot 0 wins
            U256::from_u128(1_000_000_000_000_000),     // 0.001 rETH -> primary wins
            U256::from_u128(100_000_000_000_000_000),   // 0.100 rETH -> primary wins
            U256::from_u128(1_000_000_000_000_000_000), // 1.000 rETH -> primary boundary, secondary wins
            U256::from_u128(5_000_000_000_000_000_000), // 5.000 rETH -> both boundary -> None
        ];
        let req = WstethTwoHopRequest {
            ekubo_pool: ekubo.clone(),
            v4_pools: v4_pools.clone(),
            reth_out_sizes_wei: sizes.clone(),
            ekubo_ticks: vec![],
            v4_ticks_by_pool: empty_v4_ticks.clone(),
            max_ticks: DEFAULT_MAX_TICKS_PER_POOL,
            exchange_rate_wad: None,
            gas_used: None,
            base_fee_wei: None,
            atomic_gas_used: None,
            competitor_gas_used: None,
            compact_wire: false,
        };
        let batch = evaluate_wsteth_two_hop(&req).unwrap();
        for (&size, sel) in sizes.iter().zip(batch.results.iter()) {
            let q = prepared.quote_best_exact_out(size).unwrap();
            if sel.status == "quoted" {
                let pq = q.expect("expected Some quote");
                assert_eq!(Some(pq.eth_in_wei), sel.eth_in_wei);
                assert_eq!(
                    Some(pq.wsteth_intermediate_wei),
                    sel.wsteth_intermediate_wei
                );
                assert_eq!(
                    Some(prepared.venue_name(pq.selected_v4_venue_idx)),
                    sel.selected_v4_venue
                );
                let sel_pid = sel.selected_v4_pool_id.expect("selected pool id");
                let sel_q = sel.pool_quotes.get(sel_pid).expect("selected pool quote");
                assert_eq!(pq.leg1_ticks_crossed, sel_q.leg1_ticks_crossed);
                assert_eq!(pq.leg2_ticks_crossed, sel_q.leg2_ticks_crossed);
                assert_eq!(pq.total_ticks_crossed, sel_q.total_ticks_crossed);
            } else {
                assert_eq!(q, None);
            }
        }
        assert_eq!(prepared.quote_best_exact_out(U256::ZERO).unwrap(), None);
        assert_eq!(
            prepared.quote_best_exact_out(INT128_BOUND_U256).unwrap(),
            None
        );
        assert_eq!(prepared.venue_name(99), "");

        // 2. Multi-tick (16 Ekubo ticks + 30 UniV4 primary ticks + 3 secondary ticks) exact parity!
        let ek_lower = ekubo.tick.div_euclid(100) * 100;
        let ek_ticks: Vec<WstethTickInput> = (0..16)
            .map(|i| WstethTickInput {
                tick: ek_lower - i * 100,
                liquidity_net: if i == 15 { ekubo.liquidity as i128 } else { 0 },
                initialized: true,
                liquidity_gross: None,
            })
            .collect();
        let prim = w23_primary();
        let mut v4_prim_ticks = Vec::with_capacity(30);
        let step_drop = prim.liquidity / 30;
        let mut rem_liq = prim.liquidity;
        for i in 0..30 {
            let drop = if i == 29 { rem_liq } else { step_drop };
            rem_liq -= drop;
            v4_prim_ticks.push(WstethTickInput {
                tick: prim.tick - i * 2,
                liquidity_net: drop as i128,
                initialized: true,
                liquidity_gross: None,
            });
        }
        let sec = w23_secondary();
        let v4_sec_ticks = vec![
            WstethTickInput {
                tick: 650,
                liquidity_net: (sec.liquidity / 2) as i128,
                initialized: true,
                liquidity_gross: None,
            },
            WstethTickInput {
                tick: 625,
                liquidity_net: (sec.liquidity - sec.liquidity / 2) as i128,
                initialized: true,
                liquidity_gross: None,
            },
        ];
        let mut v4_ticks_map = BTreeMap::new();
        v4_ticks_map.insert(
            String::from(UNIV4_WSTETH_RETH_PRIMARY_POOL_ID),
            v4_prim_ticks,
        );
        v4_ticks_map.insert(
            String::from(UNIV4_WSTETH_RETH_SECONDARY_POOL_ID),
            v4_sec_ticks,
        );
        let mt_v4_pools = vec![prim, sec];
        let prepared_mt = PreparedWstethTwoHopPools::new(
            &ekubo,
            &ek_ticks,
            &mt_v4_pools,
            &v4_ticks_map,
            MAX_TICKS_PER_POOL,
        )
        .unwrap();
        let mt_sizes: Vec<U256> = (1u128..=20).map(|k| U256::from_u128(k * 5 * WAD)).collect();
        let mt_req = WstethTwoHopRequest {
            ekubo_pool: ekubo.clone(),
            v4_pools: mt_v4_pools.clone(),
            reth_out_sizes_wei: mt_sizes.clone(),
            ekubo_ticks: ek_ticks.clone(),
            v4_ticks_by_pool: v4_ticks_map.clone(),
            max_ticks: MAX_TICKS_PER_POOL,
            exchange_rate_wad: None,
            gas_used: None,
            base_fee_wei: None,
            atomic_gas_used: None,
            competitor_gas_used: None,
            compact_wire: false,
        };
        let mt_batch = evaluate_wsteth_two_hop(&mt_req).unwrap();
        for (&size, sel) in mt_sizes.iter().zip(mt_batch.results.iter()) {
            let q = prepared_mt.quote_best_exact_out(size).unwrap();
            if sel.status == "quoted" {
                let pq = q.expect("expected Some multi-tick quote");
                assert_eq!(Some(pq.eth_in_wei), sel.eth_in_wei);
                assert_eq!(
                    Some(pq.wsteth_intermediate_wei),
                    sel.wsteth_intermediate_wei
                );
                assert_eq!(
                    Some(prepared_mt.venue_name(pq.selected_v4_venue_idx)),
                    sel.selected_v4_venue
                );
                let sel_pid = sel.selected_v4_pool_id.expect("selected pool id");
                let sel_q = sel.pool_quotes.get(sel_pid).expect("selected pool quote");
                assert_eq!(pq.leg1_ticks_crossed, sel_q.leg1_ticks_crossed);
                assert_eq!(pq.leg2_ticks_crossed, sel_q.leg2_ticks_crossed);
                assert_eq!(pq.total_ticks_crossed, sel_q.total_ticks_crossed);
            } else {
                assert_eq!(q, None);
            }
        }

        // 3. Unusable Ekubo returns Ok(None), invalid max_ticks fails closed.
        let mut unusable_ek = ekubo;
        unusable_ek.usable = false;
        let prep_unusable = PreparedWstethTwoHopPools::new(
            &unusable_ek,
            &[],
            &mt_v4_pools,
            &v4_ticks_map,
            MAX_TICKS_PER_POOL,
        )
        .unwrap();
        assert_eq!(
            prep_unusable
                .quote_best_exact_out(U256::from_u128(WAD))
                .unwrap(),
            None
        );
        assert!(
            PreparedWstethTwoHopPools::new(&unusable_ek, &[], &mt_v4_pools, &v4_ticks_map, 0,)
                .is_err()
        );
    }
}
