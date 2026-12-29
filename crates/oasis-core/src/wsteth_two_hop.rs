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
    UNIV4_MAX_PROTOCOL_FEE_PIPS, WAD, calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128, ekubo_to_fixed_x128, uniswap_tick_to_sqrt_price_x96,
};
use crate::pool_math::{amount0_delta, amount1_delta};
use crate::u256_math::{U256, U512, div_rem_u512, mul_div_down, mul_div_up, mul_u256_to_u512};

pub const WSTETH_TWO_HOP_SCHEMA: &str = "oasis.rust-wsteth-two-hop-eval.v1";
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
        if self.mag.is_zero() {
            return String::from("0");
        }
        if self.neg {
            format!("-{}", self.mag.to_dec_string())
        } else {
            self.mag.to_dec_string()
        }
    }
}

impl Serialize for SignedU256 {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        if let Some(mag_u128) = self.mag.to_u128() {
            return serialize_signed_u128_dec(self.neg, mag_u128, serializer);
        }
        serializer.serialize_str(&self.to_dec_string())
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
fn serialize_signed_u128_dec<S: Serializer>(
    neg: bool,
    mag: u128,
    serializer: S,
) -> Result<S::Ok, S::Error> {
    if mag == 0 {
        return serializer.serialize_str("0");
    }
    let mut buf = [0u8; 41];
    let mut n = mag;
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

#[inline]
fn serialize_u256_fast<S: Serializer>(val: &U256, serializer: S) -> Result<S::Ok, S::Error> {
    if let Some(v) = val.to_u128() {
        return serialize_u128_dec(v, serializer);
    }
    serializer.serialize_str(&val.to_dec_string())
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
    pub fee_u64: u64,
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
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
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
    liquidity: u128,
    fee_num: u128,
    fee_den: u128,
    fraction_bits: u32,
    crosses_initialized: bool,
    verified_lower_boundary: bool,
    step_cap: U256,
    full_step_cost: Option<U256>,
}

struct SegmentSpec {
    tick_lower: i32,
    tick_upper: i32,
    sqrt_price_start: U256,
    sqrt_price_end: U256,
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
            let prod = mul_u256_to_u512(U256::from_u128(liquidity), diff);
            prod.checked_shr(128)
                .and_then(|v| v.to_u256())
                .ok_or(WstethTwoHopError::Overflow("ekubo_step_cap"))?
        } else {
            amount1_delta(sqrt_price_end, sqrt_price_start, liquidity, false)
                .map_err(|e| WstethTwoHopError::InvalidInput(format!("amount1_delta: {e}")))?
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
    Ok(TickSegment {
        tick_lower,
        tick_upper,
        sqrt_price_start,
        sqrt_price_end,
        liquidity,
        fee_num,
        fee_den,
        fraction_bits: if is_ekubo { 128 } else { 96 },
        crosses_initialized,
        verified_lower_boundary,
        step_cap,
        full_step_cost,
    })
}

#[derive(Clone, Debug)]
struct ValidatedEkuboPool {
    tick: i32,
    sqrt_price: U256,
    liquidity: u128,
    ekubo_guard: U256,
}

#[derive(Clone, Debug)]
struct ValidatedV4Pool {
    spec: CanonicalV4PoolSpec,
    swap_fee: u32,
    tick: i32,
    sqrt_price: U256,
    liquidity: u128,
}

enum PreparedEkubo {
    Ready {
        segments: Vec<TickSegment>,
        init_crossed: usize,
    },
    Unavailable(&'static str),
}

enum PreparedV4 {
    Ready {
        spec: CanonicalV4PoolSpec,
        swap_fee: u32,
        segments: Vec<TickSegment>,
        init_crossed: usize,
    },
    Unavailable {
        spec: CanonicalV4PoolSpec,
        swap_fee: Option<u32>,
        status: &'static str,
    },
    Missing(CanonicalV4PoolSpec),
    Duplicate(CanonicalV4PoolSpec),
}

// --------------------------------------------------------------------------- checked arithmetic helpers

#[must_use]
fn u512_ceil_div(num: U512, den: U512) -> Option<U512> {
    let (q, r) = div_rem_u512(num, den)?;
    if r.is_zero() {
        Some(q)
    } else {
        q.checked_add(U512::ONE)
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
        let q = mul_div_down(spread.mag, scale, denom)
            .ok_or(WstethTwoHopError::Overflow("gross_spread_bps_pos"))?;
        let q_u64 = q
            .to_u64()
            .ok_or(WstethTwoHopError::Overflow("gross_spread_bps_pos_u64"))?;
        i64::try_from(q_u64).map_err(|_| WstethTwoHopError::Overflow("gross_spread_bps_pos_i64"))
    } else {
        let mag = mul_div_up(spread.mag, scale, denom)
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

fn ekubo_price_and_guard(raw: u128, tick: i32) -> Result<(U256, U256), WstethTwoHopError> {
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
    let lower = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
        .map_err(|e| WstethTwoHopError::InvalidInput(format!("invalid_pool_state: {e}")))?;
    let upper = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
        .map_err(|e| WstethTwoHopError::InvalidInput(format!("invalid_pool_state: {e}")))?;
    let bits = (raw >> 94) as u32;
    let shift = 2 + 32 * bits;
    let term1 = U256::ONE
        .checked_shl(shift)
        .ok_or(WstethTwoHopError::Overflow("ekubo_guard_shift"))?;
    let term2 = mul_div_up(upper, U256::from_u64(3), EKUBO_GUARD_SCALE)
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
    Ok((price, guard))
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
    let (price, guard) = ekubo_price_and_guard(pool.sqrt_ratio_raw, pool.tick)?;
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
    let lo_p = uniswap_tick_to_sqrt_price_x96(pool.tick)
        .map_err(|e| WstethTwoHopError::InvalidInput(format!("invalid_pool_state: {e}")))?;
    let hi_p = uniswap_tick_to_sqrt_price_x96(pool.tick + 1)
        .map_err(|e| WstethTwoHopError::InvalidInput(format!("invalid_pool_state: {e}")))?;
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
        return Ok(PreparedEkubo::Unavailable(MULTITICK_BOUNDARY_STATUS));
    }

    if ticks.is_empty() {
        let base_price = ekubo_tick_to_fixed_sqrt_ratio_x128(active_lower)
            .map_err(|e| WstethTwoHopError::InvalidInput(format!("invalid_pool_state: {e}")))?;
        let end_price = base_price
            .checked_add(pool.ekubo_guard)
            .ok_or(WstethTwoHopError::Overflow("ekubo_guard_end_price"))?;
        if pool.sqrt_price <= end_price {
            return Ok(PreparedEkubo::Unavailable(MULTITICK_BOUNDARY_STATUS));
        }
        return Ok(PreparedEkubo::Ready {
            segments: vec![make_segment(SegmentSpec {
                tick_lower: active_lower,
                tick_upper: pool.tick,
                sqrt_price_start: pool.sqrt_price,
                sqrt_price_end: end_price,
                liquidity: pool.liquidity,
                fee_num: u128::from(EKUBO_ETH_WSTETH_FEE_U64),
                fee_den: Q64,
                is_ekubo: true,
                crosses_initialized: false,
                verified_lower_boundary: false,
            })?],
            init_crossed: 0,
        });
    }

    let mut segments = Vec::with_capacity(ticks.len());
    let mut cur_tick = pool.tick;
    let mut cur_price = pool.sqrt_price;
    let mut cur_liq = pool.liquidity;
    let mut init_crossed = 0usize;

    for entry in ticks {
        let end_price = ekubo_tick_to_fixed_sqrt_ratio_x128(entry.tick)
            .map_err(|e| WstethTwoHopError::InvalidInput(format!("invalid_pool_state: {e}")))?;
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
        let seg_upper = segments
            .last()
            .map_or(cur_tick, |prev: &TickSegment| prev.tick_lower);
        segments.push(make_segment(SegmentSpec {
            tick_lower: entry.tick,
            tick_upper: seg_upper,
            sqrt_price_start: cur_price,
            sqrt_price_end: end_price,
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
        return Ok(PreparedEkubo::Unavailable(MULTITICK_BOUNDARY_STATUS));
    }
    Ok(PreparedEkubo::Ready {
        segments,
        init_crossed,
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
        let end_price = uniswap_tick_to_sqrt_price_x96(active_lower)
            .map_err(|e| WstethTwoHopError::InvalidInput(format!("invalid_pool_state: {e}")))?;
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
                liquidity: pool.liquidity,
                fee_num: u128::from(pool.swap_fee),
                fee_den: FEE_PIPS_DENOMINATOR,
                is_ekubo: false,
                crosses_initialized: false,
                verified_lower_boundary: false,
            })?],
            init_crossed: 0,
        });
    }

    let mut segments = Vec::with_capacity(ticks.len() + 2);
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

        let end_price = uniswap_tick_to_sqrt_price_x96(step_tick)
            .map_err(|e| WstethTwoHopError::InvalidInput(format!("invalid_pool_state: {e}")))?;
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

        let seg_upper = segments
            .last()
            .map_or(pool.tick, |prev: &TickSegment| prev.tick_lower);
        segments.push(make_segment(SegmentSpec {
            tick_lower: step_tick,
            tick_upper: seg_upper,
            sqrt_price_start: cur_price,
            sqrt_price_end: end_price,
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
    Ok(PreparedV4::Ready {
        spec: pool.spec,
        swap_fee: pool.swap_fee,
        segments,
        init_crossed,
    })
}

// --------------------------------------------------------------------------- exact-output segment walker

fn tick_at_sqrt_price_bounded(
    sqrt_price: U256,
    is_ekubo: bool,
    lo: i32,
    hi: i32,
) -> Result<i32, WstethTwoHopError> {
    let mut low = lo;
    let mut high = hi;
    while low < high {
        // Exact ceiling midpoint matching Python `(low + high + 1) // 2` without overflow.
        let mid = (i64::from(low) + i64::from(high) + 1).div_euclid(2) as i32;
        let mid_price = if is_ekubo {
            ekubo_tick_to_fixed_sqrt_ratio_x128(mid)
        } else {
            uniswap_tick_to_sqrt_price_x96(mid)
        }
        .map_err(|e| WstethTwoHopError::InvalidInput(format!("tick_math: {e}")))?;
        if mid_price <= sqrt_price {
            low = mid;
        } else {
            high = mid - 1;
        }
    }
    Ok(low)
}

fn step_segment_cost(
    is_ekubo: bool,
    sqrt_start: U256,
    sqrt_next: U256,
    liquidity: u128,
    fee_num: u128,
    fee_den: u128,
) -> Result<U256, WstethTwoHopError> {
    let net = if is_ekubo {
        let diff = sqrt_start
            .checked_sub(sqrt_next)
            .ok_or(WstethTwoHopError::Overflow("ekubo_sqrt_diff"))?;
        let liq_q128 = U256::from_u128(liquidity)
            .checked_shl(128)
            .ok_or(WstethTwoHopError::Overflow("ekubo_liq_shl128"))?;
        let num = mul_u256_to_u512(liq_q128, diff);
        let den = mul_u256_to_u512(sqrt_start, sqrt_next);
        u512_ceil_div(num, den)
            .ok_or(WstethTwoHopError::DivisionByZero("ekubo_step_cost_net"))?
            .to_u256()
            .ok_or(WstethTwoHopError::Overflow("ekubo_step_cost_net_u256"))?
    } else {
        amount0_delta(sqrt_next, sqrt_start, liquidity, true)
            .map_err(|e| WstethTwoHopError::InvalidInput(format!("amount0_delta: {e}")))?
    };

    let fee_compl = fee_den
        .checked_sub(fee_num)
        .filter(|&v| v > 0)
        .ok_or(WstethTwoHopError::DivisionByZero("step_fee_complement"))?;
    let fee_amount = mul_div_up(net, U256::from_u128(fee_num), U256::from_u128(fee_compl))
        .ok_or(WstethTwoHopError::Overflow("step_fee_amount"))?;
    net.checked_add(fee_amount)
        .ok_or(WstethTwoHopError::Overflow("step_total_cost"))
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

fn walk_segments_exact_out(
    segments: &[TickSegment],
    amount_out_wei: U256,
    is_ekubo: bool,
    initial_ticks_crossed: usize,
) -> Result<WalkResult, WstethTwoHopError> {
    if segments.is_empty() {
        return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
    }
    let mut remaining = amount_out_wei;
    let mut total_in = U256::ZERO;
    let mut ticks_crossed = initial_ticks_crossed;
    let mut segments_used = 0usize;
    let mut final_tick = segments[0].tick_upper;
    let mut final_sqrt_price = segments[0].sqrt_price_start;

    for seg in segments {
        if remaining.is_zero() {
            break;
        }
        segments_used += 1;
        let liq = seg.liquidity;
        let p_start = seg.sqrt_price_start;
        let p_end = seg.sqrt_price_end;

        if liq == 0 {
            if !seg.verified_lower_boundary {
                return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
            }
            final_sqrt_price = p_end;
            if seg.crosses_initialized {
                ticks_crossed += 1;
            }
            final_tick = seg.tick_lower - 1;
            continue;
        }

        let step_cap = seg.step_cap;

        if !seg.verified_lower_boundary {
            if remaining >= step_cap {
                return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
            }
            let shifted = remaining
                .checked_shl(seg.fraction_bits)
                .ok_or(WstethTwoHopError::Overflow("unverified_delta_shl"))?;
            let delta = shifted
                .ceil_div(U256::from_u128(liq))
                .ok_or(WstethTwoHopError::DivisionByZero("unverified_delta_div"))?;
            let Some(p_next) = p_start.checked_sub(delta) else {
                return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
            };
            if p_next <= p_end {
                return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
            }
            let step_cost =
                step_segment_cost(is_ekubo, p_start, p_next, liq, seg.fee_num, seg.fee_den)?;
            total_in = total_in
                .checked_add(step_cost)
                .ok_or(WstethTwoHopError::Overflow("total_in_add"))?;
            remaining = U256::ZERO;
            final_sqrt_price = p_next;
            final_tick =
                tick_at_sqrt_price_bounded(p_next, is_ekubo, seg.tick_lower, seg.tick_upper)?;
            break;
        }

        let (p_next, step_cost) = if remaining >= step_cap {
            remaining = remaining
                .checked_sub(step_cap)
                .ok_or(WstethTwoHopError::Overflow("remaining_sub"))?;
            let cost = match seg.full_step_cost {
                Some(c) => c,
                None => step_segment_cost(is_ekubo, p_start, p_end, liq, seg.fee_num, seg.fee_den)?,
            };
            (p_end, cost)
        } else {
            let shifted = remaining
                .checked_shl(seg.fraction_bits)
                .ok_or(WstethTwoHopError::Overflow("verified_delta_shl"))?;
            let delta = shifted
                .ceil_div(U256::from_u128(liq))
                .ok_or(WstethTwoHopError::DivisionByZero("verified_delta_div"))?;
            let Some(next) = p_start.checked_sub(delta) else {
                return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
            };
            if next < p_end || next.is_zero() {
                return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
            }
            remaining = U256::ZERO;
            let cost = if next == p_end
                && let Some(c) = seg.full_step_cost
            {
                c
            } else {
                step_segment_cost(is_ekubo, p_start, next, liq, seg.fee_num, seg.fee_den)?
            };
            (next, cost)
        };

        total_in = total_in
            .checked_add(step_cost)
            .ok_or(WstethTwoHopError::Overflow("total_in_add"))?;
        final_sqrt_price = p_next;
        if p_next == p_end {
            if seg.crosses_initialized {
                ticks_crossed += 1;
            }
            final_tick = seg.tick_lower - 1;
        } else {
            final_tick =
                tick_at_sqrt_price_bounded(p_next, is_ekubo, seg.tick_lower, seg.tick_upper)?;
        }
    }

    if !remaining.is_zero() {
        return Ok(WalkResult::Unavailable(MULTITICK_BOUNDARY_STATUS));
    }
    if total_in.is_zero() || total_in >= INT128_BOUND_U256 {
        return Ok(WalkResult::Unavailable("amount_out_of_range"));
    }
    Ok(WalkResult::Quoted(WalkOutcome {
        amount_in_wei: total_in,
        ticks_crossed,
        final_tick,
        final_sqrt_price,
        segments_used,
    }))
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
        mul_div_up(atomic_cost, scale, eth_in_wei)
            .and_then(U256::to_u64)
            .ok_or(WstethTwoHopError::Overflow("atomic_breakeven_spread_bps"))?
    };
    let comp_be_bps = if comp_cost.is_zero() {
        0
    } else {
        mul_div_up(comp_cost, scale, eth_in_wei)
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

fn evaluate_pair_for_size(
    ekubo: &PreparedEkubo,
    v4: &PreparedV4,
    reth_out_wei: U256,
    exchange_rate_wad: Option<U256>,
    gas_used: Option<u64>,
    base_fee_wei: Option<u128>,
) -> Result<WstethTwoHopPoolQuote, WstethTwoHopError> {
    let base_fee_u256 = base_fee_wei.map(U256::from_u128);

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
        } => match walk_segments_exact_out(segments, reth_out_wei, false, *init_crossed)? {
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
            (MULTITICK_BOUNDARY_STATUS, PreparedEkubo::Unavailable(ek_status))
                if *ek_status != MULTITICK_BOUNDARY_STATUS =>
            {
                (*ek_status, Some("leg1"))
            }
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
        PreparedEkubo::Unavailable(status) => {
            let leg1 = Leg1EkuboQuote {
                pool_id: EKUBO_ETH_WSTETH_POOL_ID,
                venue: EKUBO_ETH_WSTETH_VENUE,
                protocol: "ekubo",
                input_unit: ETH_IN_UNIT,
                output_unit: WSTETH_INTERMEDIATE_UNIT,
                wsteth_out_wei: wsteth_intermediate,
                eth_in_wei: None,
                fee_u64: EKUBO_ETH_WSTETH_FEE_U64,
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
        } => match walk_segments_exact_out(segments, wsteth_intermediate, true, *init_crossed)? {
            WalkResult::Quoted(outcome) => {
                let leg1 = Leg1EkuboQuote {
                    pool_id: EKUBO_ETH_WSTETH_POOL_ID,
                    venue: EKUBO_ETH_WSTETH_VENUE,
                    protocol: "ekubo",
                    input_unit: ETH_IN_UNIT,
                    output_unit: WSTETH_INTERMEDIATE_UNIT,
                    wsteth_out_wei: wsteth_intermediate,
                    eth_in_wei: Some(outcome.amount_in_wei),
                    fee_u64: EKUBO_ETH_WSTETH_FEE_U64,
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
                    fee_u64: EKUBO_ETH_WSTETH_FEE_U64,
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
    let eff_wad = mul_div_up(eth_in, wad_u256, reth_out_wei)
        .ok_or(WstethTwoHopError::Overflow("effective_eth_per_reth_wad"))?;

    let (eth_redeemed, gross_spread, gross_bps) = if let Some(rate_wad) = exchange_rate_wad {
        let redeemed = mul_div_down(reth_out_wei, rate_wad, wad_u256)
            .ok_or(WstethTwoHopError::Overflow("eth_redeemed_wei"))?;
        let spread = SignedU256::from_diff(redeemed, eth_in);
        let bps = floor_div_signed_u256_bps(spread, eth_in)?;
        (Some(redeemed), Some(spread), Some(bps))
    } else {
        (None, None, None)
    };

    let (gas_cost, net_before_bribe, gas_share_bps) = match (gas_used, base_fee_u256) {
        (Some(gu), Some(bf)) => {
            let gc = U256::from_u64(gu)
                .checked_mul(bf)
                .ok_or(WstethTwoHopError::Overflow("gas_cost_wei"))?;
            if let Some(spread) = gross_spread {
                let net = spread
                    .checked_sub_u256(gc)
                    .ok_or(WstethTwoHopError::Overflow("net_before_bribe_wei"))?;
                let share = if spread.is_positive() {
                    Some(
                        mul_div_down(gc, U256::from_u64(BPS_SCALE), spread.mag)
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
        _ => (None, None, None),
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

    for pid in req.v4_ticks_by_pool.keys() {
        validate_lower_hex_fixed(pid, 64, "v4_ticks_by_pool key")?;
        if lookup_canonical_v4_pool(pid).is_none() {
            return Err(WstethTwoHopError::InvalidInput(format!(
                "unknown v4 pool_id in v4_ticks_by_pool: {pid}"
            )));
        }
    }

    // 1. Pre-validate Ekubo Leg 1 pool and ticks ONCE.
    let prepared_ekubo = match validate_ekubo_pool(&req.ekubo_pool)? {
        Some(valid_ekubo) => {
            let parsed_ekubo_ticks = parse_initialized_ticks(
                valid_ekubo.tick,
                EKUBO_ETH_WSTETH_TICK_SPACING,
                valid_ekubo.liquidity,
                true,
                &req.ekubo_ticks,
                req.max_ticks,
            )?;
            build_ekubo_segments(&valid_ekubo, &parsed_ekubo_ticks)?
        }
        None => {
            validate_orphan_ticks_basic(
                EKUBO_ETH_WSTETH_TICK_SPACING,
                true,
                &req.ekubo_ticks,
                req.max_ticks,
            )?;
            PreparedEkubo::Unavailable("pool_unusable")
        }
    };

    // 2. Group and pre-validate all canonical UniV4 Leg 2 pools ONCE.
    let mut matches: [Vec<&UniV4WstethPoolInput>; 2] = [Vec::new(), Vec::new()];
    for pool in &req.v4_pools {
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
        matches[slot_idx].push(pool);
    }

    let mut prepared_v4: Vec<PreparedV4> = Vec::with_capacity(CANONICAL_V4_SPECS.len());
    for (slot_idx, &spec) in CANONICAL_V4_SPECS.iter().enumerate() {
        let ticks_for_pool = req
            .v4_ticks_by_pool
            .get(spec.pool_id)
            .map(Vec::as_slice)
            .unwrap_or(&[]);
        match matches[slot_idx].as_slice() {
            [] => {
                validate_orphan_ticks_basic(
                    spec.tick_spacing,
                    false,
                    ticks_for_pool,
                    req.max_ticks,
                )?;
                prepared_v4.push(PreparedV4::Missing(spec));
            }
            [single] => {
                let (_, validated_opt) = validate_univ4_pool(single)?;
                match validated_opt {
                    Some(valid_v4) => {
                        let parsed_ticks = parse_initialized_ticks(
                            valid_v4.tick,
                            spec.tick_spacing,
                            valid_v4.liquidity,
                            false,
                            ticks_for_pool,
                            req.max_ticks,
                        )?;
                        prepared_v4.push(build_univ4_segments(&valid_v4, &parsed_ticks)?);
                    }
                    None => {
                        validate_orphan_ticks_basic(
                            spec.tick_spacing,
                            false,
                            ticks_for_pool,
                            req.max_ticks,
                        )?;
                        prepared_v4.push(PreparedV4::Unavailable {
                            spec,
                            swap_fee: None,
                            status: "pool_unusable",
                        });
                    }
                }
            }
            _ => {
                validate_orphan_ticks_basic(
                    spec.tick_spacing,
                    false,
                    ticks_for_pool,
                    req.max_ticks,
                )?;
                prepared_v4.push(PreparedV4::Duplicate(spec));
            }
        }
    }

    // 3. Evaluate all sizes in one pass over the prebuilt segment schedules.
    let atomic_gas = req.atomic_gas_used.unwrap_or(DEFAULT_ATOMIC_TWO_HOP_GAS);
    let comp_gas = req
        .competitor_gas_used
        .unwrap_or(DEFAULT_COMPETITOR_MEDIAN_GAS);

    let mut results = Vec::with_capacity(req.reth_out_sizes_wei.len());
    for &size_wei in &req.reth_out_sizes_wei {
        let mut pool_quotes: BTreeMap<&'static str, WstethTwoHopPoolQuote> = BTreeMap::new();
        let mut best_pool_id: Option<&'static str> = None;
        let mut best_eth_in: Option<U256> = None;
        let mut quoted_count = 0usize;
        let mut saw_boundary = false;

        for (slot_idx, prep) in prepared_v4.iter().enumerate() {
            let pid = CANONICAL_V4_SPECS[slot_idx].pool_id;
            let quote = evaluate_pair_for_size(
                &prepared_ekubo,
                prep,
                size_wei,
                req.exchange_rate_wad,
                req.gas_used,
                req.base_fee_wei,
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
    })
}

// --------------------------------------------------------------------------- unit tests

#[cfg(test)]
mod tests {
    use super::*;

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
    }
}
