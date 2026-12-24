//! Pure-integer, zero-float, checked-arithmetic Uniswap v3/v4 `tickBitmap` exact
//! initialized-tick scanner and cumulative liquidity-cliff verifier.
//!
//! Maintains bit-for-bit parity with `src/oasis_agent/fastpath/cl_tick_bitmap.py` and
//! canonical Solidity `TickBitmap.position(compress(tick, tickSpacing))`:
//! - Exact signed floor division `tick.div_euclid(tick_spacing)` (for `tick_spacing > 0`,
//!   floors toward `-infinity` matching Python `//` and Solidity `TickBitmap`).
//! - Arithmetic right shift `word_pos = i16::try_from(compressed >> 8)` and
//!   `bit_pos = (compressed & 0xFF) as u8`.
//! - Hardware bit-scanning (`u64::leading_zeros` / `u64::trailing_zeros` across the four
//!   `u64` limbs of `U256`) in buy-rETH traversal direction:
//!   - `eth_reth` (downward, `<= compressed`): bits `start_bit..=0` on the first word, then
//!     `255..=0` on `start_word - 1`, `start_word - 2`, ...
//!   - `reth_weth` (upward, `>= compressed + 1`): bits `start_bit..=255` on the first word,
//!     then `0..=255` on `start_word + 1`, `start_word + 2`, ...
//! - Fail-closed bounds checks: every set bit in the scanned window must map to an aligned
//!   tick inside `[UNISWAP_MIN_TICK, UNISWAP_MAX_TICK]`, words must be contiguous in
//!   traversal direction with no unverified gaps, and cumulative liquidity transitions must
//!   stay within `[0, u128::MAX]`.
//! - Zero signing, key, RPC, or broadcast authority: every output carries
//!   `execution_eligible = false` and `release_permitted = false`.

use std::collections::HashSet;

use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use thiserror::Error;

use crate::cl_depth::{
    EKUBO_MAX_TICK, EKUBO_MIN_TICK, Orientation, UNISWAP_MAX_TICK, UNISWAP_MIN_TICK,
};
use crate::cl_multitick::TickLiquidityDelta;
use crate::u256_math::U256;

/// Uniswap v4 `TickMath.MAX_TICK_SPACING = type(int16).max`.
pub const MAX_TICK_SPACING: i32 = i16::MAX as i32;
pub const WORD_BITS: usize = 256;
pub const DEFAULT_MAX_TICKS_PER_VENUE: usize = 8;
pub const MIN_MAX_TICKS_PER_VENUE: usize = 1;
pub const MAX_MAX_TICKS_PER_VENUE: usize = 64;
pub const MAX_SCAN_WORDS_PER_VENUE: usize = 64;
pub const MAX_SCAN_VENUES: usize = 64;

#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum ClBitmapError {
    #[error("invalid input: {0}")]
    InvalidInput(String),
    #[error("bitmap bit ({word_pos}, {bit_pos}) maps to out-of-range tick {tick}")]
    TickOutOfRange {
        word_pos: i16,
        bit_pos: u8,
        tick: i64,
    },
    #[error("inconsistent cumulative liquidity at tick {tick}: {detail}")]
    InconsistentLiquidity { tick: i32, detail: String },
    #[error("arithmetic overflow in {0}")]
    Overflow(&'static str),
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

fn parse_strict_i16_str(s: &str) -> Result<i16, &'static str> {
    if !is_canonical_signed_decimal(s) {
        return Err("expected canonical signed base-10 integer string");
    }
    s.parse::<i16>().map_err(|_| "i16 overflow")
}

fn parse_strict_i32_str(s: &str) -> Result<i32, &'static str> {
    if !is_canonical_signed_decimal(s) {
        return Err("expected canonical signed base-10 integer string");
    }
    s.parse::<i32>().map_err(|_| "i32 overflow")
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

fn parse_strict_bitmap_word_str(s: &str) -> Result<U256, &'static str> {
    if let Some(hex_body) = s.strip_prefix("0x") {
        if hex_body.len() != 64 || !hex_body.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err("bitmap word hex must be exactly 32 bytes (0x + 64 hex chars)");
        }
        let mut bytes = [0u8; 32];
        hex::decode_to_slice(hex_body, &mut bytes).map_err(|_| "invalid hex in bitmap word")?;
        return Ok(U256::from_be_bytes(bytes));
    }
    if !is_canonical_unsigned_decimal(s) {
        return Err("expected canonical unsigned base-10 decimal or 32-byte 0x hex string");
    }
    U256::from_dec_str(s).map_err(|_| "U256 overflow")
}

mod serde_strict_i16 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &i16, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_i16(*val)
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<i16, D::Error> {
        struct Visitor;
        impl de::Visitor<'_> for Visitor {
            type Value = i16;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("a signed i16 integer or canonical base-10 decimal string")
            }

            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
                i16::try_from(v).map_err(|_| E::custom("i16 out of range"))
            }

            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> {
                i16::try_from(v).map_err(|_| E::custom("i16 out of range"))
            }

            fn visit_i128<E: de::Error>(self, v: i128) -> Result<Self::Value, E> {
                i16::try_from(v).map_err(|_| E::custom("i16 out of range"))
            }

            fn visit_u128<E: de::Error>(self, v: u128) -> Result<Self::Value, E> {
                i16::try_from(v).map_err(|_| E::custom("i16 out of range"))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_i16_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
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

struct StrictUsize(usize);

impl<'de> Deserialize<'de> for StrictUsize {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        serde_strict_usize::deserialize(deserializer).map(Self)
    }
}

mod serde_strict_opt_usize {
    use super::*;

    pub fn serialize<S: Serializer>(val: &Option<usize>, serializer: S) -> Result<S::Ok, S::Error> {
        match val {
            Some(v) => serializer.serialize_u64(*v as u64),
            None => serializer.serialize_none(),
        }
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<usize>, D::Error> {
        Option::<StrictUsize>::deserialize(deserializer).map(|opt| opt.map(|v| v.0))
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

mod serde_strict_vec_u128 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &[u128], serializer: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeSeq as _;
        let mut seq = serializer.serialize_seq(Some(val.len()))?;
        for item in val {
            seq.serialize_element(&item.to_string())?;
        }
        seq.end()
    }
}

mod serde_strict_opt_vec_u128 {
    use super::*;

    pub fn serialize<S: Serializer>(
        val: &Option<Vec<u128>>,
        serializer: S,
    ) -> Result<S::Ok, S::Error> {
        match val {
            Some(items) => serde_strict_vec_u128::serialize(items, serializer),
            None => serializer.serialize_none(),
        }
    }
}

mod serde_strict_bitmap_word {
    use super::*;

    pub fn serialize<S: Serializer>(val: &U256, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(&val.to_dec_string())
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<U256, D::Error> {
        struct Visitor;
        impl de::Visitor<'_> for Visitor {
            type Value = U256;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str(
                    "a non-negative uint256 integer, canonical base-10 decimal string, or 32-byte 0x hex string",
                )
            }

            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> {
                Ok(U256::from_u64(v))
            }

            fn visit_u128<E: de::Error>(self, v: u128) -> Result<Self::Value, E> {
                Ok(U256::from_u128(v))
            }

            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
                let non_neg = u64::try_from(v)
                    .map_err(|_| E::custom("negative integer not allowed for bitmap word"))?;
                Ok(U256::from_u64(non_neg))
            }

            fn visit_i128<E: de::Error>(self, v: i128) -> Result<Self::Value, E> {
                let non_neg = u128::try_from(v)
                    .map_err(|_| E::custom("negative integer not allowed for bitmap word"))?;
                Ok(U256::from_u128(non_neg))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_bitmap_word_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

// --------------------------------------------------------------------------- core bitmap math

/// Return Uniswap `TickBitmap.position(compress(tick, tickSpacing))` as `(word_pos, bit_pos)`.
///
/// Uses exact signed floor division `tick.div_euclid(tick_spacing)` (toward `-infinity` for
/// positive `tick_spacing`), arithmetic right shift `compressed >> 8` checked into `i16`, and
/// `bit_pos = (compressed & 0xFF) as u8`.
pub fn compute_tick_word_and_bit(tick: i32, tick_spacing: i32) -> Result<(i16, u8), ClBitmapError> {
    if !(1..=MAX_TICK_SPACING).contains(&tick_spacing) {
        return Err(ClBitmapError::InvalidInput(format!(
            "tick_spacing must be in 1..={MAX_TICK_SPACING}, got {tick_spacing}"
        )));
    }
    if !(UNISWAP_MIN_TICK..=UNISWAP_MAX_TICK).contains(&tick) {
        return Err(ClBitmapError::InvalidInput(format!(
            "tick must be in {UNISWAP_MIN_TICK}..={UNISWAP_MAX_TICK}, got {tick}"
        )));
    }
    let compressed = tick.div_euclid(tick_spacing);
    let word_pos =
        i16::try_from(compressed >> 8).map_err(|_| ClBitmapError::Overflow("word_pos"))?;
    let bit_pos = (compressed & 0xFF) as u8;
    Ok((word_pos, bit_pos))
}

/// Convert a set bitmap bit `(word_pos, bit_pos)` back to its exact aligned tick.
///
/// Fails closed with `ClBitmapError::TickOutOfRange` if the reconstructed tick lies outside
/// `[UNISWAP_MIN_TICK, UNISWAP_MAX_TICK]`.
pub fn tick_from_word_and_bit(
    word_pos: i16,
    bit_pos: u8,
    tick_spacing: i32,
) -> Result<i32, ClBitmapError> {
    if !(1..=MAX_TICK_SPACING).contains(&tick_spacing) {
        return Err(ClBitmapError::InvalidInput(format!(
            "tick_spacing must be in 1..={MAX_TICK_SPACING}, got {tick_spacing}"
        )));
    }
    let compressed = (i64::from(word_pos) << 8) | i64::from(bit_pos);
    let tick_i64 = compressed
        .checked_mul(i64::from(tick_spacing))
        .ok_or(ClBitmapError::Overflow("tick_from_word_and_bit"))?;
    if tick_i64 < i64::from(UNISWAP_MIN_TICK) || tick_i64 > i64::from(UNISWAP_MAX_TICK) {
        return Err(ClBitmapError::TickOutOfRange {
            word_pos,
            bit_pos,
            tick: tick_i64,
        });
    }
    Ok(tick_i64 as i32)
}

/// Mask the starting bitmap word so bits strictly behind `start_bit` in trade direction are zeroed.
///
/// - `is_down == true` (`eth_reth`): keeps bits `0..=start_bit`.
/// - `is_down == false` (`reth_weth`): keeps bits `start_bit..=255`.
#[must_use]
fn mask_first_word(word: U256, start_bit: u8, is_down: bool) -> U256 {
    let limb_idx = usize::from(start_bit / 64);
    let bit_in_limb = u32::from(start_bit % 64);
    let mut out = [0u64; 4];
    if is_down {
        out[..limb_idx].copy_from_slice(&word.0[..limb_idx]);
        out[limb_idx] = word.0[limb_idx] & (u64::MAX >> (63 - bit_in_limb));
    } else {
        out[limb_idx] = word.0[limb_idx] & (u64::MAX << bit_in_limb);
        out[(limb_idx + 1)..4].copy_from_slice(&word.0[(limb_idx + 1)..4]);
    }
    U256(out)
}

/// Scan every set bit in `word` in hardware speed using `leading_zeros` / `trailing_zeros`.
fn scan_word_set_bits(
    word: U256,
    is_down: bool,
    mut visit: impl FnMut(u8) -> Result<(), ClBitmapError>,
) -> Result<(), ClBitmapError> {
    if is_down {
        for limb_idx in (0..4).rev() {
            let mut limb = word.0[limb_idx];
            while limb != 0 {
                let bit_in_limb = 63 - limb.leading_zeros();
                let bit_pos = ((limb_idx as u32) * 64 + bit_in_limb) as u8;
                limb ^= 1u64 << bit_in_limb;
                visit(bit_pos)?;
            }
        }
    } else {
        for (limb_idx, &raw_limb) in word.0.iter().enumerate() {
            let mut limb = raw_limb;
            while limb != 0 {
                let bit_in_limb = limb.trailing_zeros();
                let bit_pos = ((limb_idx as u32) * 64 + bit_in_limb) as u8;
                limb &= limb - 1;
                visit(bit_pos)?;
            }
        }
    }
    Ok(())
}

// --------------------------------------------------------------------------- liquidity-cliff verifier

/// Cumulative liquidity path verification result along trade traversal direction.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct LiquidityPathVerification {
    pub orientation: Orientation,
    #[serde(with = "serde_strict_u128")]
    pub initial_liquidity: u128,
    #[serde(with = "serde_strict_vec_u128")]
    pub liquidity_path: Vec<u128>,
    pub liquidity_cliff_tick: Option<i32>,
    /// Strictly ascending router-ready `TickLiquidityDelta` list.
    pub ascending_tick_deltas: Vec<TickLiquidityDelta>,
}

/// Verify cumulative liquidity `0 <= L_next <= u128::MAX` across traversal-ordered tick deltas
/// and identify the first exact liquidity-cliff tick where `L_next == 0` from `L > 0`.
pub fn verify_liquidity_path(
    initial_liquidity: u128,
    orientation: Orientation,
    tick_spacing: i32,
    traversal_deltas: &[TickLiquidityDelta],
) -> Result<LiquidityPathVerification, ClBitmapError> {
    if tick_spacing < 1 {
        return Err(ClBitmapError::InvalidInput(format!(
            "tick_spacing must be >= 1, got {tick_spacing}"
        )));
    }
    let is_down = orientation == Orientation::EthReth;
    let spacing_i128 = i128::from(tick_spacing);
    let mut cur_liq = initial_liquidity;
    let mut prev_tick: Option<i32> = None;
    let mut liquidity_path = Vec::with_capacity(traversal_deltas.len());
    let mut cliff: Option<i32> = None;

    for (idx, entry) in traversal_deltas.iter().enumerate() {
        if !(EKUBO_MIN_TICK..=EKUBO_MAX_TICK).contains(&entry.tick) {
            return Err(ClBitmapError::InvalidInput(format!(
                "traversal_deltas[{idx}].tick {} outside global tick bounds [{EKUBO_MIN_TICK}, {EKUBO_MAX_TICK}]",
                entry.tick
            )));
        }
        if i128::from(entry.tick).rem_euclid(spacing_i128) != 0 {
            return Err(ClBitmapError::InvalidInput(format!(
                "traversal_deltas[{idx}].tick {} violates tick_spacing {tick_spacing}",
                entry.tick
            )));
        }
        if let Some(prev) = prev_tick {
            let valid_order = if is_down {
                entry.tick < prev
            } else {
                entry.tick > prev
            };
            if !valid_order {
                return Err(ClBitmapError::InvalidInput(format!(
                    "traversal_deltas must be strictly monotone in traversal direction ({prev} -> {})",
                    entry.tick
                )));
            }
        }
        prev_tick = Some(entry.tick);

        let next_liq = if is_down {
            if entry.liquidity_net >= 0 {
                cur_liq.checked_sub(entry.liquidity_net as u128)
            } else {
                cur_liq.checked_add(entry.liquidity_net.unsigned_abs())
            }
        } else if entry.liquidity_net >= 0 {
            cur_liq.checked_add(entry.liquidity_net as u128)
        } else {
            cur_liq.checked_sub(entry.liquidity_net.unsigned_abs())
        }
        .ok_or_else(|| ClBitmapError::InconsistentLiquidity {
            tick: entry.tick,
            detail: format!(
                "cumulative liquidity outside [0, u128::MAX] (cur={cur_liq}, net={}, orientation={orientation:?})",
                entry.liquidity_net
            ),
        })?;

        if next_liq == 0 && cur_liq > 0 && cliff.is_none() {
            cliff = Some(entry.tick);
        }
        cur_liq = next_liq;
        liquidity_path.push(next_liq);
    }

    let ascending_tick_deltas = if is_down {
        traversal_deltas.iter().rev().copied().collect()
    } else {
        traversal_deltas.to_vec()
    };

    Ok(LiquidityPathVerification {
        orientation,
        initial_liquidity,
        liquidity_path,
        liquidity_cliff_tick: cliff,
        ascending_tick_deltas,
    })
}

// --------------------------------------------------------------------------- request / response types

fn default_max_ticks_per_venue() -> usize {
    DEFAULT_MAX_TICKS_PER_VENUE
}

/// One decoded 256-bit `tickBitmap` word at signed `int16` position `word_pos`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BitmapWordInput {
    #[serde(with = "serde_strict_i16")]
    pub word_pos: i16,
    #[serde(with = "serde_strict_bitmap_word")]
    pub word: U256,
}

/// Per-venue bitmap scan input with contiguous `(word_pos, word)` pairs in traversal order.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct VenueBitmapScanInput {
    pub venue: String,
    pub orientation: Orientation,
    #[serde(with = "serde_strict_i32")]
    pub tick: i32,
    #[serde(with = "serde_strict_i32")]
    pub tick_spacing: i32,
    pub words: Vec<BitmapWordInput>,
    #[serde(default, with = "serde_strict_opt_usize")]
    pub max_ticks_per_venue: Option<usize>,
    #[serde(default, with = "serde_strict_opt_u128")]
    pub initial_liquidity: Option<u128>,
    #[serde(default)]
    pub tick_liquidity_deltas: Option<Vec<TickLiquidityDelta>>,
}

/// Strict JSON request accepted by `oasis_scan_tick_bitmaps_json` and `scan_tick_bitmaps`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TickBitmapScanRequest {
    pub venues: Vec<VenueBitmapScanInput>,
    #[serde(default = "default_max_ticks_per_venue", with = "serde_strict_usize")]
    pub max_ticks_per_venue: usize,
}

/// Exact initialized ticks scanned for one venue in trade-traversal order (shadow-only).
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct VenueBitmapScanResult {
    pub venue: String,
    pub orientation: Orientation,
    pub tick: i32,
    pub tick_spacing: i32,
    pub start_word_pos: i16,
    pub start_bit_pos: u8,
    pub words_scanned: usize,
    pub total_initialized_ticks_in_window: usize,
    pub initialized_ticks: Vec<i32>,
    pub window_start_tick: i32,
    pub window_end_tick: Option<i32>,
    #[serde(with = "serde_strict_opt_vec_u128")]
    pub liquidity_path: Option<Vec<u128>>,
    pub liquidity_cliff_tick: Option<i32>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
}

/// Strict JSON response returned by `oasis_scan_tick_bitmaps_json` and `scan_tick_bitmaps`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct TickBitmapScanResponse {
    pub results: Vec<VenueBitmapScanResult>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
}

// --------------------------------------------------------------------------- scanning engine

/// Scan one venue's ordered contiguous `tickBitmap` words into exact aligned initialized ticks.
pub fn scan_venue_tick_bitmap(
    input: &VenueBitmapScanInput,
    default_max_ticks: usize,
) -> Result<VenueBitmapScanResult, ClBitmapError> {
    if input.venue.is_empty() {
        return Err(ClBitmapError::InvalidInput(String::from(
            "venue must be a non-empty string",
        )));
    }
    if !(1..=MAX_TICK_SPACING).contains(&input.tick_spacing) {
        return Err(ClBitmapError::InvalidInput(format!(
            "{}.tick_spacing must be in 1..={MAX_TICK_SPACING}, got {}",
            input.venue, input.tick_spacing
        )));
    }
    if !(UNISWAP_MIN_TICK..=UNISWAP_MAX_TICK).contains(&input.tick) {
        return Err(ClBitmapError::InvalidInput(format!(
            "{}.tick must be in {UNISWAP_MIN_TICK}..={UNISWAP_MAX_TICK}, got {}",
            input.venue, input.tick
        )));
    }
    let max_ticks = input.max_ticks_per_venue.unwrap_or(default_max_ticks);
    if !(MIN_MAX_TICKS_PER_VENUE..=MAX_MAX_TICKS_PER_VENUE).contains(&max_ticks) {
        return Err(ClBitmapError::InvalidInput(format!(
            "{}.max_ticks_per_venue must be in {MIN_MAX_TICKS_PER_VENUE}..={MAX_MAX_TICKS_PER_VENUE}, got {max_ticks}",
            input.venue
        )));
    }
    if input.words.len() > MAX_SCAN_WORDS_PER_VENUE {
        return Err(ClBitmapError::InvalidInput(format!(
            "{}.words length {} exceeds maximum {MAX_SCAN_WORDS_PER_VENUE}",
            input.venue,
            input.words.len()
        )));
    }

    let is_down = input.orientation == Orientation::EthReth;
    let compressed = input.tick.div_euclid(input.tick_spacing);
    let start_compressed = if is_down {
        compressed
    } else {
        compressed
            .checked_add(1)
            .ok_or(ClBitmapError::Overflow("start_compressed"))?
    };
    let start_word_pos =
        i16::try_from(start_compressed >> 8).map_err(|_| ClBitmapError::Overflow("start_word"))?;
    let start_bit_pos = (start_compressed & 0xFF) as u8;
    let window_start_tick = (i64::from(start_compressed) * i64::from(input.tick_spacing))
        .clamp(i64::from(UNISWAP_MIN_TICK), i64::from(UNISWAP_MAX_TICK))
        as i32;

    let step: i32 = if is_down { -1 } else { 1 };
    let mut initialized_ticks = Vec::with_capacity(max_ticks);
    let mut total_initialized_ticks_in_window: usize = 0;

    for (idx, word_entry) in input.words.iter().enumerate() {
        let expected_word = i32::from(start_word_pos)
            .checked_add((idx as i32) * step)
            .ok_or(ClBitmapError::Overflow("expected_word_pos"))?;
        if i32::from(word_entry.word_pos) != expected_word {
            return Err(ClBitmapError::InvalidInput(format!(
                "{}.words[{idx}].word_pos {} != expected contiguous word {expected_word}",
                input.venue, word_entry.word_pos
            )));
        }
        let masked = if idx == 0 {
            mask_first_word(word_entry.word, start_bit_pos, is_down)
        } else {
            word_entry.word
        };
        scan_word_set_bits(masked, is_down, |bit_pos| {
            let tick = tick_from_word_and_bit(word_entry.word_pos, bit_pos, input.tick_spacing)?;
            total_initialized_ticks_in_window += 1;
            if initialized_ticks.len() < max_ticks {
                initialized_ticks.push(tick);
            }
            Ok(())
        })?;
    }

    let window_end_tick = input.words.last().map(|last| {
        let edge_compressed = if is_down {
            i64::from(last.word_pos) << 8
        } else {
            (i64::from(last.word_pos) << 8) | 0xFF
        };
        (edge_compressed * i64::from(input.tick_spacing))
            .clamp(i64::from(UNISWAP_MIN_TICK), i64::from(UNISWAP_MAX_TICK)) as i32
    });

    let (liquidity_path, liquidity_cliff_tick) = if let Some(deltas) =
        input.tick_liquidity_deltas.as_deref()
    {
        let init_liq = input.initial_liquidity.ok_or_else(|| {
            ClBitmapError::InvalidInput(format!(
                "{}.initial_liquidity is required when tick_liquidity_deltas is provided",
                input.venue
            ))
        })?;
        for (idx, delta) in deltas.iter().enumerate() {
            if !(UNISWAP_MIN_TICK..=UNISWAP_MAX_TICK).contains(&delta.tick) {
                return Err(ClBitmapError::InvalidInput(format!(
                    "{}.tick_liquidity_deltas[{idx}].tick {} outside Uniswap bounds [{UNISWAP_MIN_TICK}, {UNISWAP_MAX_TICK}]",
                    input.venue, delta.tick
                )));
            }
        }
        let verified =
            verify_liquidity_path(init_liq, input.orientation, input.tick_spacing, deltas)?;
        (Some(verified.liquidity_path), verified.liquidity_cliff_tick)
    } else {
        (None, None)
    };

    Ok(VenueBitmapScanResult {
        venue: input.venue.clone(),
        orientation: input.orientation,
        tick: input.tick,
        tick_spacing: input.tick_spacing,
        start_word_pos,
        start_bit_pos,
        words_scanned: input.words.len(),
        total_initialized_ticks_in_window,
        initialized_ticks,
        window_start_tick,
        window_end_tick,
        liquidity_path,
        liquidity_cliff_tick,
        execution_eligible: false,
        release_permitted: false,
    })
}

/// Scan a batch of venues' decoded `tickBitmap` words in one deterministic pass.
pub fn scan_tick_bitmaps(
    request: &TickBitmapScanRequest,
) -> Result<TickBitmapScanResponse, ClBitmapError> {
    if !(MIN_MAX_TICKS_PER_VENUE..=MAX_MAX_TICKS_PER_VENUE).contains(&request.max_ticks_per_venue) {
        return Err(ClBitmapError::InvalidInput(format!(
            "max_ticks_per_venue must be in {MIN_MAX_TICKS_PER_VENUE}..={MAX_MAX_TICKS_PER_VENUE}, got {}",
            request.max_ticks_per_venue
        )));
    }
    if request.venues.len() > MAX_SCAN_VENUES {
        return Err(ClBitmapError::InvalidInput(format!(
            "venues length {} exceeds maximum {MAX_SCAN_VENUES}",
            request.venues.len()
        )));
    }

    let mut seen_venues = HashSet::with_capacity(request.venues.len());
    let mut results = Vec::with_capacity(request.venues.len());
    for venue_in in &request.venues {
        if !seen_venues.insert(venue_in.venue.as_str()) {
            return Err(ClBitmapError::InvalidInput(format!(
                "duplicate venue '{}' in tick bitmap scan request",
                venue_in.venue
            )));
        }
        results.push(scan_venue_tick_bitmap(
            venue_in,
            request.max_ticks_per_venue,
        )?);
    }

    Ok(TickBitmapScanResponse {
        results,
        execution_eligible: false,
        release_permitted: false,
    })
}

// --------------------------------------------------------------------------- unit tests

#[cfg(test)]
mod tests {
    use super::*;

    fn word_from_bits(bits: &[u8]) -> U256 {
        let mut limbs = [0u64; 4];
        for &b in bits {
            limbs[usize::from(b / 64)] |= 1u64 << u32::from(b % 64);
        }
        U256(limbs)
    }

    fn solidity_compress(tick: i32, spacing: i32) -> i32 {
        let mut compressed = tick / spacing;
        if tick < 0 && tick % spacing != 0 {
            compressed -= 1;
        }
        compressed
    }

    #[test]
    fn compute_tick_word_and_bit_signed_floor_edges_and_solidity_parity() {
        let cases: &[(i32, i32, (i16, u8))] = &[
            (-1, 1, (-1, 255)),
            (-1, 10, (-1, 255)),
            (-10, 10, (-1, 255)),
            (-11, 10, (-1, 254)),
            (-205, 205, (-1, 255)),
            (-206, 205, (-1, 254)),
            (-1_354, 205, (-1, 249)),
            (-1_321, 205, (-1, 249)),
            (-1_369, 205, (-1, 249)),
            (-1_435, 205, (-1, 249)),
            (-1_543, 10, (-1, 101)),
            (-1_521, 10, (-1, 103)),
            (0, 1, (0, 0)),
            (0, 205, (0, 0)),
            (1_556, 1, (6, 20)),
            (1_566, 1, (6, 30)),
            (1_566, 10, (0, 156)),
            (2_559, 10, (0, 255)),
            (2_560, 10, (1, 0)),
            (-2_560, 10, (-1, 0)),
            (-2_561, 10, (-2, 255)),
            (UNISWAP_MAX_TICK, 1, (3_465, 232)),
            (UNISWAP_MIN_TICK, 1, (-3_466, 24)),
        ];
        for &(tick, spacing, expected) in cases {
            assert_eq!(
                compute_tick_word_and_bit(tick, spacing).unwrap(),
                expected,
                "tick={tick}, spacing={spacing}"
            );
            let sol = solidity_compress(tick, spacing);
            assert_eq!(expected, ((sol >> 8) as i16, (sol & 0xFF) as u8));
        }

        // Exhaustive sweep matching Solidity TickBitmap across common spacings.
        for spacing in [1, 10, 60, 205, 1_000] {
            let mut tick = -6_000;
            while tick <= 6_000 {
                let (word, bit) = compute_tick_word_and_bit(tick, spacing).unwrap();
                let sol = solidity_compress(tick, spacing);
                assert_eq!((word, bit), ((sol >> 8) as i16, (sol & 0xFF) as u8));
                assert_eq!((i32::from(word) << 8) | i32::from(bit), sol);
                let aligned = sol * spacing;
                if aligned >= UNISWAP_MIN_TICK {
                    assert_eq!(tick_from_word_and_bit(word, bit, spacing).unwrap(), aligned);
                }
                tick += 7;
            }
        }

        // Fail-closed bounds.
        assert!(compute_tick_word_and_bit(0, 0).is_err());
        assert!(compute_tick_word_and_bit(0, -10).is_err());
        assert!(compute_tick_word_and_bit(0, MAX_TICK_SPACING + 1).is_err());
        assert!(compute_tick_word_and_bit(UNISWAP_MIN_TICK - 1, 1).is_err());
        assert!(compute_tick_word_and_bit(UNISWAP_MAX_TICK + 1, 1).is_err());
    }

    #[test]
    fn multiword_downward_and_upward_scans_with_limb_boundaries_and_wave14_fixtures() {
        // Wave 14 block 26,701,700 fixtures:
        // - c1acf514 (tick=-1369, ts=205, down): single bit at -1435 (word -1 bit 249); bit 250 (-1230) behind.
        // - univ3_100 (tick=1571, ts=1, up): 15 initialized bits across words 6 and 7, capped at 8!
        let v3_100_ticks_15: [i32; 15] = [
            1_572, 1_604, 1_609, 1_612, 1_616, 1_618, 1_619, 1_620, 1_650, 1_700, 1_750, 1_792,
            1_800, 1_850, 1_900,
        ];
        let mut w6_bits = vec![20u8, 35u8]; // ticks 1556, 1571 (<= 1571 -> must be masked out!)
        let mut w7_bits = Vec::new();
        for &t in &v3_100_ticks_15 {
            let (w, b) = compute_tick_word_and_bit(t, 1).unwrap();
            if w == 6 {
                w6_bits.push(b);
            } else {
                assert_eq!(w, 7);
                w7_bits.push(b);
            }
        }

        let req = TickBitmapScanRequest {
            max_ticks_per_venue: 8,
            venues: vec![
                VenueBitmapScanInput {
                    venue: String::from("univ3_100"),
                    orientation: Orientation::RethWeth,
                    tick: 1_571,
                    tick_spacing: 1,
                    words: vec![
                        BitmapWordInput {
                            word_pos: 6,
                            word: word_from_bits(&w6_bits),
                        },
                        BitmapWordInput {
                            word_pos: 7,
                            word: word_from_bits(&w7_bits),
                        },
                    ],
                    max_ticks_per_venue: None,
                    initial_liquidity: None,
                    tick_liquidity_deltas: None,
                },
                VenueBitmapScanInput {
                    venue: String::from("univ4_eth_reth_c1acf514"),
                    orientation: Orientation::EthReth,
                    tick: -1_369,
                    tick_spacing: 205,
                    words: vec![
                        BitmapWordInput {
                            word_pos: -1,
                            word: word_from_bits(&[249, 250]),
                        },
                        BitmapWordInput {
                            word_pos: -2,
                            word: U256::ZERO,
                        },
                    ],
                    max_ticks_per_venue: None,
                    initial_liquidity: Some(3_644_117_579_514_972_831_030),
                    tick_liquidity_deltas: Some(vec![TickLiquidityDelta::new(
                        -1_435,
                        3_644_117_579_514_972_831_030,
                    )]),
                },
            ],
        };

        let resp = scan_tick_bitmaps(&req).unwrap();
        assert!(!resp.execution_eligible);
        assert!(!resp.release_permitted);
        assert_eq!(resp.results.len(), 2);

        let r100 = &resp.results[0];
        assert_eq!(r100.start_word_pos, 6);
        assert_eq!(r100.start_bit_pos, 36);
        assert_eq!(r100.total_initialized_ticks_in_window, 15);
        assert_eq!(r100.initialized_ticks, v3_100_ticks_15[..8].to_vec());
        assert_eq!(r100.window_start_tick, 1_572);
        assert_eq!(r100.window_end_tick, Some(2_047));

        let rc1 = &resp.results[1];
        assert_eq!(rc1.start_word_pos, -1);
        assert_eq!(rc1.start_bit_pos, 249);
        assert_eq!(rc1.total_initialized_ticks_in_window, 1);
        assert_eq!(rc1.initialized_ticks, vec![-1_435]);
        assert_eq!(rc1.window_start_tick, -1_435);
        assert_eq!(rc1.window_end_tick, Some(-104_960));
        assert_eq!(rc1.liquidity_path, Some(vec![0]));
        assert_eq!(rc1.liquidity_cliff_tick, Some(-1_435));

        // Exhaustive limb-boundary masking check across start_bit in {0, 63, 64, 127, 128, 191, 192, 255}.
        let all_ones = U256::MAX;
        for start_bit in [0u8, 1, 63, 64, 127, 128, 191, 192, 254, 255] {
            let down_tick = i32::from(start_bit);
            let down_res = scan_venue_tick_bitmap(
                &VenueBitmapScanInput {
                    venue: String::from("v_down"),
                    orientation: Orientation::EthReth,
                    tick: down_tick,
                    tick_spacing: 1,
                    words: vec![BitmapWordInput {
                        word_pos: 0,
                        word: all_ones,
                    }],
                    max_ticks_per_venue: Some(64),
                    initial_liquidity: None,
                    tick_liquidity_deltas: None,
                },
                8,
            )
            .unwrap();
            assert_eq!(
                down_res.total_initialized_ticks_in_window,
                usize::from(start_bit) + 1
            );
            assert_eq!(down_res.initialized_ticks[0], down_tick);

            let up_tick = i32::from(start_bit) - 1;
            let up_res = scan_venue_tick_bitmap(
                &VenueBitmapScanInput {
                    venue: String::from("v_up"),
                    orientation: Orientation::RethWeth,
                    tick: up_tick,
                    tick_spacing: 1,
                    words: vec![BitmapWordInput {
                        word_pos: 0,
                        word: all_ones,
                    }],
                    max_ticks_per_venue: Some(64),
                    initial_liquidity: None,
                    tick_liquidity_deltas: None,
                },
                8,
            )
            .unwrap();
            assert_eq!(
                up_res.total_initialized_ticks_in_window,
                256 - usize::from(start_bit)
            );
            assert_eq!(up_res.initialized_ticks[0], i32::from(start_bit));
        }
    }

    #[test]
    fn out_of_range_bits_non_contiguous_words_and_liquidity_cliff_errors_fail_closed() {
        // Out-of-range set bit (3465 << 8 | 255 = 887295 > 887272) fails closed even if beyond max_ticks!
        let oob_err = scan_venue_tick_bitmap(
            &VenueBitmapScanInput {
                venue: String::from("univ3_100"),
                orientation: Orientation::RethWeth,
                tick: 887_270,
                tick_spacing: 1,
                words: vec![BitmapWordInput {
                    word_pos: 3_465,
                    word: word_from_bits(&[231, 232, 255]),
                }],
                max_ticks_per_venue: Some(1),
                initial_liquidity: None,
                tick_liquidity_deltas: None,
            },
            8,
        );
        assert!(matches!(oob_err, Err(ClBitmapError::TickOutOfRange { .. })));

        // Non-contiguous word positions fail closed.
        let gap_err = scan_venue_tick_bitmap(
            &VenueBitmapScanInput {
                venue: String::from("univ4_eth_reth_c1acf514"),
                orientation: Orientation::EthReth,
                tick: -1_369,
                tick_spacing: 205,
                words: vec![
                    BitmapWordInput {
                        word_pos: -1,
                        word: U256::ZERO,
                    },
                    BitmapWordInput {
                        word_pos: -3,
                        word: U256::ZERO,
                    },
                ],
                max_ticks_per_venue: None,
                initial_liquidity: None,
                tick_liquidity_deltas: None,
            },
            8,
        );
        assert!(gap_err.is_err());

        // Liquidity path verification: exact cliff detection & underflow/overflow rejection.
        let lc1 = 3_644_117_579_514_972_831_030u128;
        let ok_path = verify_liquidity_path(
            lc1,
            Orientation::EthReth,
            205,
            &[
                TickLiquidityDelta::new(-1_435, lc1 as i128),
                TickLiquidityDelta::new(-4_100, -((lc1 / 3) as i128)),
            ],
        )
        .unwrap();
        assert_eq!(ok_path.liquidity_cliff_tick, Some(-1_435));
        assert_eq!(ok_path.liquidity_path, vec![0, lc1 / 3]);
        assert_eq!(
            ok_path.ascending_tick_deltas,
            vec![
                TickLiquidityDelta::new(-4_100, -((lc1 / 3) as i128)),
                TickLiquidityDelta::new(-1_435, lc1 as i128),
            ]
        );

        // Underflow (< 0) fails closed.
        let underflow = verify_liquidity_path(
            100,
            Orientation::EthReth,
            10,
            &[TickLiquidityDelta::new(-10, 101)],
        );
        assert!(matches!(
            underflow,
            Err(ClBitmapError::InconsistentLiquidity { tick: -10, .. })
        ));

        // Overflow (> u128::MAX) fails closed.
        let overflow = verify_liquidity_path(
            u128::MAX - 5,
            Orientation::RethWeth,
            1,
            &[TickLiquidityDelta::new(10, 6)],
        );
        assert!(matches!(
            overflow,
            Err(ClBitmapError::InconsistentLiquidity { tick: 10, .. })
        ));

        // Non-monotone deltas fail closed.
        assert!(
            verify_liquidity_path(
                100,
                Orientation::EthReth,
                10,
                &[
                    TickLiquidityDelta::new(-20, 10),
                    TickLiquidityDelta::new(-10, 10),
                ],
            )
            .is_err()
        );

        // Serde rejects floats, unknown fields, and short hex strings.
        assert!(
            serde_json::from_str::<TickBitmapScanRequest>(
                r#"{"venues":[],"max_ticks_per_venue":1.5}"#
            )
            .is_err()
        );
        assert!(
            serde_json::from_str::<TickBitmapScanRequest>(r#"{"venues":[],"extra":1}"#).is_err()
        );
        assert!(
            serde_json::from_str::<BitmapWordInput>(r#"{"word_pos":0,"word":"0x1234"}"#).is_err()
        );
        let hex_ok: BitmapWordInput = serde_json::from_str(
            r#"{"word_pos":-1,"word":"0x0200000000000000000000000000000000000000000000000000000000000000"}"#,
        )
        .unwrap();
        assert_eq!(hex_ok.word, word_from_bits(&[249]));
    }
}
