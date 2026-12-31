//! Unified single-FFI pure-integer, zero-float Rocket Pool rETH joint-block evaluation kernel.
//!
//! Eliminates multi-FFI serialization roundtrips by executing ALL THREE stages inside Rust
//! with zero intermediate JSON encoding and 0-wei + exact `decision_sha256` bit-for-bit parity
//! against the Python reference pipeline (`quote_direct_pools_single_tick` +
//! `build_wsteth_two_hop_ladder` + `build_block_route_candidates` +
//! `apply_lifecycle_to_candidate` + `arbitrate_reth_burn_routes` + stress sweep +
//! pairwise family crossovers):
//!
//! 1. Direct ETH/rETH pools via [`crate::cl_depth::quote_pool_exact_out_eth_for_reth`]
//!    (Ekubo `0x964a1828...` + UniV4 `0xc1acf514...` + UniV4 `0xe8cd99d0...`).
//! 2. Full `ETH -> wstETH -> rETH` two-hop multi-tick ladder via
//!    [`crate::wsteth_two_hop::evaluate_wsteth_two_hop`] (up to 32 sizes, typically 19).
//! 3. Canonical route-candidate assembly, optional empirical `pool_lifecycle_adjustments`,
//!    and unified arbitration / stress sweep / pairwise family crossovers via
//!    [`crate::reth_arbiter::evaluate_reth_arbiter`].
//!
//! Safety invariants:
//! - Zero floating-point arithmetic (`f32`/`f64` are never used and JSON floats are rejected).
//! - All integer arithmetic is checked (`u32`/`u64`/`u128`/`U256`/`U512`) with zero panics.
//! - `#[serde(deny_unknown_fields)]` on every request DTO.
//! - Zero signing, key, RPC, or broadcast authority: every output permanently locks
//!   `execution_eligible = false`, `release_permitted = false`, `promotion_evaluated = false`,
//!   and `counts_toward_direct_5bps_gate = false`.

use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet, HashMap};

use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use sha2::{Digest, Sha256};
use thiserror::Error;

use crate::cl_depth::{
    ClDepthError, ClDepthPoolInput, EKUBO_ETH_RETH_FEE_U64, EKUBO_MAX_TICK, EKUBO_MIN_TICK,
    FEE_PIPS_DENOMINATOR, Orientation, Protocol, Q64, Q96, Q128, UNISWAP_MAX_TICK,
    UNISWAP_MIN_TICK, calculate_univ4_swap_fee, decode_ekubo_pool_state_word,
    default_venue_orientation, default_venue_tick_spacing, ekubo_tick_to_fixed_sqrt_ratio_x128,
    ekubo_to_fixed_x128, quote_pool_exact_out_eth_for_reth, uniswap_tick_to_sqrt_price_x96,
};
use crate::reth_arbiter::{
    BPS_DENOM, BPS_DENOM_U64, CrossoverResult, DEFAULT_DIRECT_EKUBO_GAS, DEFAULT_DIRECT_UNIV4_GAS,
    DEFAULT_LIGHT_INVENTORY_GAS, DEFAULT_MAX_BRIBE_SHARE_BPS, DEFAULT_MIN_NET_PROFIT_WEI,
    DEFAULT_WSTETH_TWO_HOP_GAS, ExactRational, MAX_STRESS_BASE_FEES, PathTier,
    RETH_ARBITER_DECISION_SCHEMA, RethArbiterError, RethBurnArbitrationDecision,
    RethBurnRouteCandidate, RouteFamily, SignedU512, StrictU256, WAD_U256,
    arbitrate_reth_burn_routes, checked_mul_u512_u64, compute_base_fee_crossover_wei,
    div_rem_u512_by_u64,
};
use crate::u256_math::{U256, U512, div_rem_u512, mul_div_down, mul_div_up, mul_u256_to_u512};
use crate::wsteth_two_hop::{
    CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS, DEFAULT_MAX_TICKS_PER_POOL, EKUBO_ETH_WSTETH_FEE_U64,
    EKUBO_ETH_WSTETH_VENUE, EkuboWstethPoolInput, SignedU256, UNIV4_WSTETH_RETH_PRIMARY_VENUE,
    UNIV4_WSTETH_RETH_SECONDARY_VENUE, UniV4WstethPoolInput, WstethTickInput, WstethTwoHopError,
    WstethTwoHopPoolQuote, WstethTwoHopRequest, WstethTwoHopResponse, evaluate_wsteth_two_hop,
};

pub const RETH_JOINT_BLOCK_SCHEMA: &str = "oasis.rust-reth-joint-block.v1";
pub const RETH_JOINT_BLOCK_COMPACT_SCHEMA: &str = "oasis.rust-reth-joint-block.compact.v1";
pub const RETH_JOINT_BLOCK_VERDICT_SCHEMA: &str = "oasis.rust-reth-joint-block-verdict.v1";
pub const RETH_JOINT_BLOCK_SIZE_SWEEP_SCHEMA: &str = "oasis.rust-reth-joint-block-size-sweep.v1";

/// Canonical Ethereum Mainnet chain ID (all Rocket Pool rETH canonical pools live on L1).
pub const ETHEREUM_MAINNET_CHAIN_ID: u64 = 1;

/// Canonical Ethereum Mainnet Ekubo Core ETH/rETH 0.05% pool ID (`0x964a1828...`).
pub const EKUBO_ETH_RETH_POOL_ID: &str =
    "0x964a1828ae0e55c939c302b3647a65d77f93f950f14723c0ddbc9e7479758116";

pub const DEFAULT_INVENTORY_REFILL_COST_BPS: u32 = 5;
pub const MAX_DIRECT_POOLS: usize = 32;
pub const MAX_LIFECYCLE_ADJUSTMENTS: usize = 256;
pub const MAX_SWEEP_SIZES: usize = 32;

const INT128_BOUND_U256: U256 = U256::from_u128(1u128 << 127);

#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum RethJointBlockError {
    #[error("invalid input: {0}")]
    InvalidInput(String),
    #[error("direct cl_depth error: {0}")]
    ClDepth(#[from] ClDepthError),
    #[error("wsteth_two_hop error: {0}")]
    WstethTwoHop(#[from] WstethTwoHopError),
    #[error("reth_arbiter error: {0}")]
    RethArbiter(#[from] RethArbiterError),
    #[error("arithmetic overflow in {0}")]
    Overflow(&'static str),
}

// --------------------------------------------------------------------------- fast decimal formatting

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

fn format_u256_into(v: U256, buf: &mut [u8; 80]) -> usize {
    let mut idx = buf.len();
    if v.0[2] == 0 && v.0[3] == 0 {
        let lo = (v.0[0] as u128) | ((v.0[1] as u128) << 64);
        if lo < E19_U128 {
            return write_u64_unpadded(lo as u64, buf, idx);
        }
        let q = lo / E19_U128;
        let r = (lo % E19_U128) as u64;
        idx = write_u64_padded19(r, buf, idx);
        if q < E19_U128 {
            return write_u64_unpadded(q as u64, buf, idx);
        }
        let q2 = (q / E19_U128) as u64;
        let r2 = (q % E19_U128) as u64;
        idx = write_u64_padded19(r2, buf, idx);
        return write_u64_unpadded(q2, buf, idx);
    }
    let mut limbs = v.0;
    loop {
        let mut rem = 0u128;
        for limb in limbs.iter_mut().rev() {
            let cur = (rem << 64) | (*limb as u128);
            *limb = (cur / E19_U128) as u64;
            rem = cur % E19_U128;
        }
        let zero = (limbs[0] | limbs[1] | limbs[2] | limbs[3]) == 0;
        if zero {
            return write_u64_unpadded(rem as u64, buf, idx);
        }
        idx = write_u64_padded19(rem as u64, buf, idx);
    }
}

fn format_u512_into(v: U512, buf: &mut [u8; 160]) -> usize {
    let mut idx = buf.len();
    if (v.0[2] | v.0[3] | v.0[4] | v.0[5] | v.0[6] | v.0[7]) == 0 {
        let lo = (v.0[0] as u128) | ((v.0[1] as u128) << 64);
        if lo < E19_U128 {
            return write_u64_unpadded(lo as u64, buf, idx);
        }
        let q = lo / E19_U128;
        let r = (lo % E19_U128) as u64;
        idx = write_u64_padded19(r, buf, idx);
        if q < E19_U128 {
            return write_u64_unpadded(q as u64, buf, idx);
        }
        let q2 = (q / E19_U128) as u64;
        let r2 = (q % E19_U128) as u64;
        idx = write_u64_padded19(r2, buf, idx);
        return write_u64_unpadded(q2, buf, idx);
    }
    let mut limbs = v.0;
    loop {
        let mut rem = 0u128;
        for limb in limbs.iter_mut().rev() {
            let cur = (rem << 64) | (*limb as u128);
            *limb = (cur / E19_U128) as u64;
            rem = cur % E19_U128;
        }
        let zero =
            (limbs[0] | limbs[1] | limbs[2] | limbs[3] | limbs[4] | limbs[5] | limbs[6] | limbs[7])
                == 0;
        if zero {
            return write_u64_unpadded(rem as u64, buf, idx);
        }
        idx = write_u64_padded19(rem as u64, buf, idx);
    }
}

fn serialize_u256_fast<S: Serializer>(val: &U256, serializer: S) -> Result<S::Ok, S::Error> {
    let mut buf = [0u8; 80];
    let idx = format_u256_into(*val, &mut buf);
    let s = std::str::from_utf8(&buf[idx..]).expect("ASCII decimal digits");
    serializer.serialize_str(s)
}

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
    U256::from_dec_str(s).map_err(|_| "U256 overflow")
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
                u32::try_from(v).map_err(|_| E::custom("negative or out-of-range u32"))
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
                u64::try_from(v).map_err(|_| E::custom("negative integer not allowed for u64"))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_u64_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

struct StrictU64Wrap(u64);

impl<'de> Deserialize<'de> for StrictU64Wrap {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        serde_strict_u64::deserialize(deserializer).map(Self)
    }
}

mod serde_strict_opt_u64 {
    use super::*;

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<u64>, D::Error> {
        Option::<StrictU64Wrap>::deserialize(deserializer).map(|opt| opt.map(|v| v.0))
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

            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
                u64::try_from(v)
                    .map(U256::from_u64)
                    .map_err(|_| E::custom("negative integer not allowed for U256"))
            }

            fn visit_u128<E: de::Error>(self, v: u128) -> Result<Self::Value, E> {
                Ok(U256::from_u128(v))
            }

            fn visit_i128<E: de::Error>(self, v: i128) -> Result<Self::Value, E> {
                u128::try_from(v)
                    .map(U256::from_u128)
                    .map_err(|_| E::custom("negative integer not allowed for U256"))
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_u256_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
    }
}

struct StrictU256Wrap(U256);

impl<'de> Deserialize<'de> for StrictU256Wrap {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        serde_strict_u256::deserialize(deserializer).map(Self)
    }
}

mod serde_strict_opt_u256 {
    use super::*;

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<U256>, D::Error> {
        Option::<StrictU256Wrap>::deserialize(deserializer).map(|opt| opt.map(|v| v.0))
    }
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

mod serde_strict_u128 {
    use super::*;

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
                u128::try_from(v).map_err(|_| E::custom("negative integer not allowed for u128"))
            }

            fn visit_i128<E: de::Error>(self, v: i128) -> Result<Self::Value, E> {
                u128::try_from(v).map_err(|_| E::custom("negative integer not allowed for u128"))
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

struct StrictU128Wrap(u128);

impl<'de> Deserialize<'de> for StrictU128Wrap {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        serde_strict_u128::deserialize(deserializer).map(Self)
    }
}

mod serde_strict_opt_u128 {
    use super::*;

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<u128>, D::Error> {
        Option::<StrictU128Wrap>::deserialize(deserializer).map(|opt| opt.map(|v| v.0))
    }
}

const fn default_wsteth_max_ticks() -> usize {
    DEFAULT_MAX_TICKS_PER_POOL
}

const fn default_inventory_refill_cost_bps() -> u32 {
    DEFAULT_INVENTORY_REFILL_COST_BPS
}

const fn default_min_net_profit_wei() -> U256 {
    U256::from_u64(DEFAULT_MIN_NET_PROFIT_WEI)
}

const fn default_max_bribe_share_bps() -> u32 {
    DEFAULT_MAX_BRIBE_SHARE_BPS
}

const fn default_true() -> bool {
    true
}

// --------------------------------------------------------------------------- validation helpers

fn validate_nonempty_str(value: &str, name: &str) -> Result<String, RethJointBlockError> {
    let trimmed = value.trim();
    if trimmed.is_empty() {
        return Err(RethJointBlockError::InvalidInput(format!(
            "{name} must be a non-empty string"
        )));
    }
    Ok(trimmed.to_owned())
}

fn validate_hash32(value: &str, name: &str) -> Result<String, RethJointBlockError> {
    let hex_part = value.strip_prefix("0x").ok_or_else(|| {
        RethJointBlockError::InvalidInput(format!("{name} must be a 32-byte 0x hex string"))
    })?;
    if hex_part.len() != 64 || !hex_part.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(RethJointBlockError::InvalidInput(format!(
            "{name} must be a 32-byte 0x hex string"
        )));
    }
    Ok(value.to_ascii_lowercase())
}

fn validate_direct_pool_protocol(
    protocol: Option<&str>,
    idx: usize,
) -> Result<(), RethJointBlockError> {
    if let Some(proto) = protocol
        && !matches!(proto, "ekubo" | "univ4" | "univ3")
    {
        return Err(RethJointBlockError::InvalidInput(format!(
            "direct_pools[{idx}].protocol must be one of ('ekubo', 'univ4', 'univ3'), got {proto:?}"
        )));
    }
    Ok(())
}

fn validate_lifecycle_adjustments(
    adjustments: &BTreeMap<String, PoolLifecycleAdjustment>,
) -> Result<(), RethJointBlockError> {
    if adjustments.len() > MAX_LIFECYCLE_ADJUSTMENTS {
        return Err(RethJointBlockError::InvalidInput(format!(
            "pool_lifecycle_adjustments count ({}) exceeds limit ({MAX_LIFECYCLE_ADJUSTMENTS})",
            adjustments.len()
        )));
    }
    for (key, adj) in adjustments {
        if key.is_empty() || key.trim() != key || key.bytes().any(|b| b.is_ascii_uppercase()) {
            return Err(RethJointBlockError::InvalidInput(format!(
                "pool_lifecycle_adjustments key {key:?} must be non-empty trimmed lowercase"
            )));
        }
        if let Some(hex_part) = key.strip_prefix("0x")
            && (hex_part.len() != 64 || !hex_part.bytes().all(|b| b.is_ascii_hexdigit()))
        {
            return Err(RethJointBlockError::InvalidInput(format!(
                "pool_lifecycle_adjustments hex key {key:?} must be a lowercase 32-byte 0x pool_id"
            )));
        }
        if adj.win_prob_bps > BPS_DENOM {
            return Err(RethJointBlockError::InvalidInput(format!(
                "pool_lifecycle_adjustments[{key:?}].win_prob_bps ({}) must be <= {BPS_DENOM}",
                adj.win_prob_bps
            )));
        }
        if adj.revert_prob_bps > BPS_DENOM {
            return Err(RethJointBlockError::InvalidInput(format!(
                "pool_lifecycle_adjustments[{key:?}].revert_prob_bps ({}) must be <= {BPS_DENOM}",
                adj.revert_prob_bps
            )));
        }
        let prob_sum = adj
            .win_prob_bps
            .checked_add(adj.revert_prob_bps)
            .ok_or(RethJointBlockError::Overflow("lifecycle prob_sum"))?;
        if prob_sum > BPS_DENOM {
            return Err(RethJointBlockError::InvalidInput(format!(
                "pool_lifecycle_adjustments[{key:?}] win_prob_bps ({}) + revert_prob_bps ({}) must be <= {BPS_DENOM}",
                adj.win_prob_bps, adj.revert_prob_bps
            )));
        }
    }
    Ok(())
}

// --------------------------------------------------------------------------- request & response DTOs

/// Empirical lifecycle survival & revert calibration override keyed by lowercase pool key.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PoolLifecycleAdjustment {
    #[serde(with = "serde_strict_u32")]
    pub win_prob_bps: u32,
    #[serde(with = "serde_strict_u32")]
    pub revert_prob_bps: u32,
    #[serde(default, with = "serde_strict_opt_u64")]
    pub revert_gas_used: Option<u64>,
    #[serde(default, with = "serde_strict_opt_u256")]
    pub opportunity_cost_wei: Option<U256>,
}

/// Unified single-FFI request combining direct CL depth, wstETH 2-hop ladder, candidate assembly,
/// optional lifecycle adjustments, and rETH burn arbitration + stress sweep + family crossovers.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RethJointBlockRequest {
    #[serde(with = "serde_strict_u64")]
    pub block_number: u64,
    pub block_hash: String,
    pub collateral_epoch_id: String,
    #[serde(with = "serde_strict_u256")]
    pub probe_size_reth_wei: U256,
    #[serde(with = "serde_strict_u256")]
    pub exchange_rate_wad: U256,
    #[serde(with = "serde_strict_u256")]
    pub base_fee_wei: U256,
    #[serde(default, with = "serde_strict_u256")]
    pub inventory_reth_wei: U256,
    #[serde(
        default = "default_inventory_refill_cost_bps",
        with = "serde_strict_u32"
    )]
    pub inventory_refill_cost_bps: u32,
    #[serde(default = "default_min_net_profit_wei", with = "serde_strict_u256")]
    pub min_net_profit_wei: U256,
    #[serde(default = "default_max_bribe_share_bps", with = "serde_strict_u32")]
    pub max_bribe_share_bps: u32,
    #[serde(default)]
    pub stress_base_fees_wei: Vec<StrictU256>,
    #[serde(default = "default_true")]
    pub include_crossovers: bool,
    pub direct_pools: Vec<ClDepthPoolInput>,
    pub wsteth_two_hop: WstethTwoHopRequest,
    #[serde(default)]
    pub pool_lifecycle_adjustments: Option<BTreeMap<String, PoolLifecycleAdjustment>>,
    #[serde(default)]
    pub compact_wire: Option<bool>,
}

/// Single-tick direct ETH/rETH pool quote normalized to match `quote_direct_pools_single_tick`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct DirectPoolQuote {
    pub pool_id: String,
    pub venue: String,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub reth_out_wei: U256,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub eth_in_wei: Option<U256>,
    pub status: &'static str,
    pub executable_in_active_tick: bool,
    pub crosses_active_tick: bool,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub effective_cost_wad: Option<U256>,
    pub spread_bps: Option<i64>,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub max_in_tick_reth_wei: Option<U256>,
    #[serde(serialize_with = "serialize_opt_u256_fast")]
    pub sqrt_price_next: Option<U256>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
    pub counts_toward_direct_5bps_gate: bool,
}

/// Complete single-FFI joint-block evaluation response (`oasis.rust-reth-joint-block.v1`).
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct RethJointBlockResponse {
    pub schema: &'static str,
    pub block_number: u64,
    pub block_hash: String,
    pub collateral_epoch_id: String,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub probe_size_reth_wei: U256,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub exchange_rate_wad: U256,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub base_fee_wei: U256,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub inventory_reth_wei: U256,
    pub inventory_refill_cost_bps: u32,
    #[serde(serialize_with = "serialize_u256_fast")]
    pub min_net_profit_wei: U256,
    pub max_bribe_share_bps: u32,
    pub direct_quotes: Vec<DirectPoolQuote>,
    pub wsteth_two_hop: WstethTwoHopResponse,
    pub candidates: Vec<RethBurnRouteCandidate>,
    pub decision: RethBurnArbitrationDecision,
    pub stress_regimes: Vec<RethBurnArbitrationDecision>,
    pub family_crossovers: BTreeMap<String, CrossoverResult>,
    pub lifecycle_adjusted_pool_ids: Vec<String>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
    pub counts_toward_direct_5bps_gate: bool,
}

/// Compact primary winning route summary inside [`RethJointBlockVerdict`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RethJointBlockVerdictWinner {
    pub route_family: RouteFamily,
    pub route_id: String,
    pub venue: String,
    pub path_tier: PathTier,
    pub gross_profit_wei: SignedU512,
    pub gas_cost_wei: U512,
    pub expected_net_profit_wei: SignedU512,
    pub max_bid_capacity_wei: U512,
    pub policy_max_bribe_wei: U512,
    pub estimated_gas: u64,
    pub is_eligible: bool,
    pub lifecycle_calibrated: bool,
}

/// Compact direct + wstETH 2-hop probe quote summary inside [`RethJointBlockVerdict`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RethJointBlockWinningQuote {
    pub direct_best_pool_id: Option<String>,
    pub direct_best_eth_in_wei: Option<U256>,
    pub direct_pools_quoted: usize,
    pub two_hop_probe_eth_in_wei: Option<U256>,
    pub two_hop_probe_wsteth_wei: Option<U256>,
    pub two_hop_rungs_quoted: usize,
    pub eth_redeemed_wei: U256,
}

/// Compact per-stress-regime verdict entry inside [`RethJointBlockVerdict`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RethJointBlockStressVerdict {
    pub base_fee_wei: U256,
    pub decision_sha256: String,
    pub winner_route_family: Option<RouteFamily>,
    pub winner_route_id: Option<String>,
    pub winner_expected_net_profit_wei: Option<SignedU512>,
    pub winner_policy_max_bribe_wei: Option<U512>,
}

/// Compact pairwise family base-fee crossover entry inside [`RethJointBlockVerdict`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RethJointBlockCrossoverVerdict {
    pub family_a: &'static str,
    pub family_b: &'static str,
    pub crossover_base_fee_wei: Option<ExactRational>,
}

/// Hot-path slim verdict (`oasis.rust-reth-joint-block-verdict.v1`) emitted after executing
/// the exact same 3-stage pure-integer Rust computation as [`RethJointBlockResponse`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RethJointBlockVerdict {
    pub schema: &'static str,
    pub chain_id: u64,
    pub block_number: u64,
    pub base_fee_wei: U256,
    pub probe_size_reth_wei: U256,
    pub decision_sha256: String,
    pub has_winner: bool,
    pub winner: Option<RethJointBlockVerdictWinner>,
    pub winning_quote: RethJointBlockWinningQuote,
    pub stress_verdicts: Vec<RethJointBlockStressVerdict>,
    pub crossovers: Vec<RethJointBlockCrossoverVerdict>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
    pub counts_toward_direct_5bps_gate: bool,
}

/// Strict `wsteth_two_hop` pool-state input inside [`RethJointBlockSizeSweepRequest`].
///
/// Mirrors [`WstethTwoHopRequest`] except `reth_out_sizes_wei` is optional because the size-sweep
/// kernel always evaluates [`evaluate_wsteth_two_hop`] ONCE on the strictly sorted unique
/// `sweep_sizes_reth_wei`, and internal `compact_wire` is never accepted.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WstethTwoHopSweepInput {
    pub ekubo_pool: EkuboWstethPoolInput,
    pub v4_pools: Vec<UniV4WstethPoolInput>,
    #[serde(default)]
    pub reth_out_sizes_wei: Vec<StrictU256>,
    #[serde(default)]
    pub ekubo_ticks: Vec<WstethTickInput>,
    #[serde(default)]
    pub v4_ticks_by_pool: BTreeMap<String, Vec<WstethTickInput>>,
    #[serde(default = "default_wsteth_max_ticks", with = "serde_strict_usize")]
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

/// Single-FFI multi-size optimal burn-size & route sweep request.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RethJointBlockSizeSweepRequest {
    #[serde(with = "serde_strict_u64")]
    pub block_number: u64,
    pub block_hash: String,
    pub collateral_epoch_id: String,
    pub sweep_sizes_reth_wei: Vec<StrictU256>,
    #[serde(with = "serde_strict_u256")]
    pub exchange_rate_wad: U256,
    #[serde(with = "serde_strict_u256")]
    pub base_fee_wei: U256,
    #[serde(default, with = "serde_strict_u256")]
    pub inventory_reth_wei: U256,
    #[serde(
        default = "default_inventory_refill_cost_bps",
        with = "serde_strict_u32"
    )]
    pub inventory_refill_cost_bps: u32,
    #[serde(default = "default_min_net_profit_wei", with = "serde_strict_u256")]
    pub min_net_profit_wei: U256,
    #[serde(default = "default_max_bribe_share_bps", with = "serde_strict_u32")]
    pub max_bribe_share_bps: u32,
    pub direct_pools: Vec<ClDepthPoolInput>,
    pub wsteth_two_hop: WstethTwoHopSweepInput,
    #[serde(default)]
    pub pool_lifecycle_adjustments: Option<BTreeMap<String, PoolLifecycleAdjustment>>,
    #[serde(default, with = "serde_strict_opt_u256")]
    pub max_collateral_eth_wei: Option<U256>,
}

/// Compact per-size arbitration entry inside [`RethJointBlockSizeSweepResponse`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RethJointBlockSizeSweepEntry {
    pub size_reth_wei: U256,
    pub decision_sha256: String,
    pub has_winner: bool,
    pub winner_route_family: Option<RouteFamily>,
    pub winner_route_id: Option<String>,
    pub winner_venue: Option<String>,
    pub winner_expected_net_profit_wei: Option<SignedU512>,
    pub winner_max_bid_capacity_wei: Option<U512>,
    pub winner_policy_max_bribe_wei: Option<U512>,
    pub winner_estimated_gas: Option<u64>,
    pub direct_best_eth_in_wei: Option<U256>,
    pub two_hop_eth_in_wei: Option<U256>,
    pub eth_redeemed_wei: U256,
    pub capacity_eligible: bool,
}

/// Single-FFI multi-size optimal burn-size & route sweep response
/// (`oasis.rust-reth-joint-block-size-sweep.v1`).
///
/// Results are emitted in strictly ascending `size_reth_wei` order for full input-permutation
/// determinism.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RethJointBlockSizeSweepResponse {
    pub schema: &'static str,
    pub chain_id: u64,
    pub block_number: u64,
    pub base_fee_wei: U256,
    pub sizes_evaluated: usize,
    pub eligible_sizes_count: usize,
    pub has_optimal: bool,
    pub best_size_reth_wei: Option<U256>,
    pub best_decision_sha256: Option<String>,
    pub best_route_family: Option<RouteFamily>,
    pub best_route_id: Option<String>,
    pub best_expected_net_profit_wei: Option<SignedU512>,
    pub best_policy_max_bribe_wei: Option<U512>,
    pub capacity_bounded: bool,
    pub max_collateral_eth_wei: Option<U256>,
    pub max_burnable_reth_wei: Option<U256>,
    pub sizes_filtered_by_capacity: usize,
    pub unbounded_best_size_reth_wei: Option<U256>,
    pub unbounded_best_expected_net_profit_wei: Option<SignedU512>,
    pub unbounded_would_exceed_capacity: bool,
    pub results: Vec<RethJointBlockSizeSweepEntry>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
    pub counts_toward_direct_5bps_gate: bool,
}

// --------------------------------------------------------------------------- core evaluator

fn lifecycle_pool_key_for_candidate(cand: &RethBurnRouteCandidate) -> &str {
    match cand.route_family {
        RouteFamily::DirectSingle if cand.pool_ids.len() == 1 => cand.pool_ids[0].as_str(),
        RouteFamily::WstethTwoHop if !cand.pool_ids.is_empty() => {
            cand.pool_ids.last().map_or("", String::as_str)
        }
        RouteFamily::LightInventory => "light_inventory",
        _ => cand
            .pool_ids
            .last()
            .map_or(cand.route_id.as_str(), String::as_str),
    }
}

struct PreparedJointBlock {
    block_number: u64,
    norm_hash: String,
    clean_epoch: String,
    probe_size_reth_wei: U256,
    exchange_rate_wad: U256,
    base_fee_wei: U256,
    inventory_reth_wei: U256,
    inventory_refill_cost_bps: u32,
    min_net_profit_wei: U256,
    max_bribe_share_bps: u32,
    include_crossovers: bool,
    direct_quotes: Vec<DirectPoolQuote>,
    wsteth_resp: WstethTwoHopResponse,
    candidates: Vec<RethBurnRouteCandidate>,
    candidate_lifecycle_calibrated: Vec<bool>,
    stress_base_fees_wei: Vec<StrictU256>,
    lifecycle_adjusted_pool_ids: Vec<String>,
}

fn prepare_reth_joint_block(
    mut req: RethJointBlockRequest,
    wsteth_compact_wire: bool,
) -> Result<PreparedJointBlock, RethJointBlockError> {
    let norm_hash = validate_hash32(&req.block_hash, "block_hash")?;
    let clean_epoch = validate_nonempty_str(&req.collateral_epoch_id, "collateral_epoch_id")?;
    if clean_epoch.chars().any(|c| (c as u32) < 32) {
        return Err(RethJointBlockError::RethArbiter(
            RethArbiterError::InvalidInput(
                "collateral_epoch_id must not contain control characters".to_owned(),
            ),
        ));
    }

    if req.probe_size_reth_wei.is_zero() || req.probe_size_reth_wei >= INT128_BOUND_U256 {
        return Err(RethJointBlockError::InvalidInput(
            "probe_size_reth_wei must be in 1..2^127".to_owned(),
        ));
    }
    if req.exchange_rate_wad.is_zero() {
        return Err(RethJointBlockError::InvalidInput(
            "exchange_rate_wad must be >= 1".to_owned(),
        ));
    }
    if req.inventory_refill_cost_bps > BPS_DENOM {
        return Err(RethJointBlockError::InvalidInput(format!(
            "inventory_refill_cost_bps must be <= {BPS_DENOM}, got {}",
            req.inventory_refill_cost_bps
        )));
    }
    if req.max_bribe_share_bps > BPS_DENOM {
        return Err(RethJointBlockError::InvalidInput(format!(
            "max_bribe_share_bps must be <= {BPS_DENOM}, got {}",
            req.max_bribe_share_bps
        )));
    }
    if req.stress_base_fees_wei.len() > MAX_STRESS_BASE_FEES {
        return Err(RethJointBlockError::InvalidInput(format!(
            "stress_base_fees_wei count ({}) exceeds limit ({MAX_STRESS_BASE_FEES})",
            req.stress_base_fees_wei.len()
        )));
    }
    if req.direct_pools.len() > MAX_DIRECT_POOLS {
        return Err(RethJointBlockError::InvalidInput(format!(
            "direct_pools count ({}) exceeds limit ({MAX_DIRECT_POOLS})",
            req.direct_pools.len()
        )));
    }
    if let Some(wst_rate) = req.wsteth_two_hop.exchange_rate_wad
        && wst_rate != req.exchange_rate_wad
    {
        return Err(RethJointBlockError::InvalidInput(format!(
            "wsteth_two_hop.exchange_rate_wad ({wst_rate}) disagrees with block exchange_rate_wad ({})",
            req.exchange_rate_wad
        )));
    }
    if let Some(adjustments) = req.pool_lifecycle_adjustments.as_ref() {
        validate_lifecycle_adjustments(adjustments)?;
    }

    // Stage 1: Evaluate all direct ETH/rETH pools via cl_depth::quote_pool_exact_out_eth_for_reth.
    // MAX_DIRECT_POOLS == 32, so linear duplicate checks avoid 2 HashSet heap allocations + clones.
    let mut direct_quotes: Vec<DirectPoolQuote> = Vec::with_capacity(req.direct_pools.len());

    for (idx, pool) in req.direct_pools.iter().enumerate() {
        let venue = validate_nonempty_str(&pool.venue, &format!("direct_pools[{idx}].venue"))?;
        if venue != pool.venue {
            return Err(RethJointBlockError::InvalidInput(format!(
                "direct_pools[{idx}].venue must not have leading/trailing whitespace"
            )));
        }
        if venue.chars().any(|c| (c as u32) < 32) {
            return Err(RethJointBlockError::RethArbiter(
                RethArbiterError::InvalidInput(format!(
                    "direct_pools[{idx}].venue must not contain control characters"
                )),
            ));
        }
        let raw_pid = pool.pool_id.as_deref().ok_or_else(|| {
            RethJointBlockError::InvalidInput(format!(
                "direct_pools[{idx}].pool_id is required for joint block evaluation"
            ))
        })?;
        let pool_id = validate_hash32(raw_pid, &format!("direct_pools[{idx}].pool_id"))?;
        validate_direct_pool_protocol(pool.protocol.as_deref(), idx)?;

        if direct_quotes.iter().any(|q| q.pool_id == pool_id) {
            return Err(RethJointBlockError::InvalidInput(format!(
                "duplicate direct_pools pool_id {pool_id:?}"
            )));
        }
        if direct_quotes.iter().any(|q| q.venue == venue) {
            return Err(RethJointBlockError::InvalidInput(format!(
                "duplicate direct_pools venue {venue:?}"
            )));
        }

        let quoted = quote_pool_exact_out_eth_for_reth(
            pool,
            req.probe_size_reth_wei,
            Some(req.exchange_rate_wad),
        )?;

        let dq = match quoted {
            None => DirectPoolQuote {
                pool_id,
                venue,
                reth_out_wei: req.probe_size_reth_wei,
                eth_in_wei: None,
                status: "pool_unusable",
                executable_in_active_tick: false,
                crosses_active_tick: false,
                effective_cost_wad: None,
                spread_bps: None,
                max_in_tick_reth_wei: None,
                sqrt_price_next: None,
                execution_eligible: false,
                release_permitted: false,
                promotion_evaluated: false,
                counts_toward_direct_5bps_gate: false,
            },
            Some(q) if q.executable_in_active_tick && !q.crosses_active_tick => {
                let eth_in = q.eth_in_wei.ok_or_else(|| {
                    RethJointBlockError::InvalidInput(format!(
                        "direct_pools[{idx}] executable quote missing eth_in_wei"
                    ))
                })?;
                if eth_in.is_zero() {
                    return Err(RethJointBlockError::InvalidInput(format!(
                        "direct_pools[{idx}] executable quote eth_in_wei must be >= 1"
                    )));
                }
                DirectPoolQuote {
                    pool_id,
                    venue,
                    reth_out_wei: req.probe_size_reth_wei,
                    eth_in_wei: Some(eth_in),
                    status: "quoted",
                    executable_in_active_tick: true,
                    crosses_active_tick: false,
                    effective_cost_wad: q.effective_cost_wad,
                    spread_bps: q.spread_bps,
                    max_in_tick_reth_wei: Some(q.max_in_tick_reth_wei),
                    sqrt_price_next: q.sqrt_price_next,
                    execution_eligible: false,
                    release_permitted: false,
                    promotion_evaluated: false,
                    counts_toward_direct_5bps_gate: false,
                }
            }
            Some(q) if !q.executable_in_active_tick && q.crosses_active_tick => {
                if q.eth_in_wei.is_some() {
                    return Err(RethJointBlockError::InvalidInput(format!(
                        "direct_pools[{idx}] crossing quote must have eth_in_wei=None"
                    )));
                }
                DirectPoolQuote {
                    pool_id,
                    venue,
                    reth_out_wei: req.probe_size_reth_wei,
                    eth_in_wei: None,
                    status: "multi_tick_boundary",
                    executable_in_active_tick: false,
                    crosses_active_tick: true,
                    effective_cost_wad: None,
                    spread_bps: None,
                    max_in_tick_reth_wei: Some(q.max_in_tick_reth_wei),
                    sqrt_price_next: None,
                    execution_eligible: false,
                    release_permitted: false,
                    promotion_evaluated: false,
                    counts_toward_direct_5bps_gate: false,
                }
            }
            Some(_) => {
                return Err(RethJointBlockError::InvalidInput(format!(
                    "direct_pools[{idx}] produced inconsistent active-tick quote flags"
                )));
            }
        };
        direct_quotes.push(dq);
    }

    // Stage 2: Evaluate the full wstETH 2-hop multi-tick ladder inside Rust.
    req.wsteth_two_hop.compact_wire = wsteth_compact_wire;
    let wsteth_resp = evaluate_wsteth_two_hop(&req.wsteth_two_hop)?;

    let probe_sel = wsteth_resp
        .results
        .iter()
        .find(|row| row.reth_out_wei == req.probe_size_reth_wei)
        .ok_or_else(|| {
            RethJointBlockError::InvalidInput(format!(
                "wsteth_two_hop.reth_out_sizes_wei missing probe_size_reth_wei {}",
                req.probe_size_reth_wei
            ))
        })?;

    // Stage 3: Assemble validated RethBurnRouteCandidates directly (zero intermediate DTO clones).
    let mut candidates: Vec<RethBurnRouteCandidate> =
        Vec::with_capacity(direct_quotes.len() + probe_sel.pool_quotes.len() + 1);

    for dq in &direct_quotes {
        if dq.status != "quoted" {
            continue;
        }
        let Some(eth_in_wei) = dq.eth_in_wei else {
            continue;
        };
        let gas_used = if dq.pool_id == EKUBO_ETH_RETH_POOL_ID {
            DEFAULT_DIRECT_EKUBO_GAS
        } else {
            DEFAULT_DIRECT_UNIV4_GAS
        };
        let mut route_id = String::with_capacity(14 + dq.venue.len());
        route_id.push_str("direct_single:");
        route_id.push_str(&dq.venue);
        candidates.push(RethBurnRouteCandidate {
            route_id,
            route_family: RouteFamily::DirectSingle,
            path_tier: PathTier::Fast,
            venue: dq.venue.clone(),
            pool_ids: vec![dq.pool_id.clone()],
            reth_burn_wei: req.probe_size_reth_wei,
            eth_in_wei,
            gas_used,
            bribe_wei: U256::ZERO,
            extra_cost_wei: U256::ZERO,
            opportunity_cost_wei: U256::ZERO,
            win_prob_bps: BPS_DENOM,
            revert_prob_bps: 0,
            revert_gas_used: 0,
            effective_revert_gas_used: 0,
            requires_inventory_reth_wei: U256::ZERO,
        });
    }

    for row in probe_sel.pool_quotes.values() {
        if row.status != "quoted" {
            continue;
        }
        let Some(eth_in_wei) = row.eth_in_wei else {
            continue;
        };
        if eth_in_wei.is_zero() {
            return Err(RethJointBlockError::RethArbiter(
                RethArbiterError::InvalidInput("eth_in_wei must be >= 1".to_owned()),
            ));
        }
        let leg1_pid = row.leg1_pool_id.to_owned();
        let leg2_pid = row.leg2_pool_id.to_owned();
        let prefix = leg2_pid.get(..10).ok_or_else(|| {
            RethJointBlockError::InvalidInput("leg2_pool_id shorter than 10 chars".to_owned())
        })?;
        let mut route_id = String::with_capacity(15 + prefix.len());
        route_id.push_str("wsteth_two_hop:");
        route_id.push_str(prefix);
        candidates.push(RethBurnRouteCandidate {
            route_id: route_id.clone(),
            route_family: RouteFamily::WstethTwoHop,
            path_tier: PathTier::Slow,
            venue: route_id,
            pool_ids: vec![leg1_pid, leg2_pid],
            reth_burn_wei: req.probe_size_reth_wei,
            eth_in_wei,
            gas_used: DEFAULT_WSTETH_TWO_HOP_GAS,
            bribe_wei: U256::ZERO,
            extra_cost_wei: U256::ZERO,
            opportunity_cost_wei: U256::ZERO,
            win_prob_bps: BPS_DENOM,
            revert_prob_bps: 0,
            revert_gas_used: 0,
            effective_revert_gas_used: 0,
            requires_inventory_reth_wei: U256::ZERO,
        });
    }

    if req.inventory_reth_wei >= req.probe_size_reth_wei
        && let Some(best_dex_eth_in_wei) = candidates.iter().map(|c| c.eth_in_wei).min()
    {
        let refill_cost_wei = if req.inventory_refill_cost_bps == 0 {
            U256::ZERO
        } else {
            mul_div_up(
                best_dex_eth_in_wei,
                U256::from_u64(u64::from(req.inventory_refill_cost_bps)),
                U256::from_u64(BPS_DENOM_U64),
            )
            .ok_or(RethJointBlockError::Overflow("inventory_refill_cost_wei"))?
        };
        candidates.push(RethBurnRouteCandidate {
            route_id: "light_inventory".to_owned(),
            route_family: RouteFamily::LightInventory,
            path_tier: PathTier::Fast,
            venue: "light_inventory".to_owned(),
            pool_ids: Vec::new(),
            reth_burn_wei: req.probe_size_reth_wei,
            eth_in_wei: best_dex_eth_in_wei,
            gas_used: DEFAULT_LIGHT_INVENTORY_GAS,
            bribe_wei: U256::ZERO,
            extra_cost_wei: refill_cost_wei,
            opportunity_cost_wei: U256::ZERO,
            win_prob_bps: BPS_DENOM,
            revert_prob_bps: 0,
            revert_gas_used: 0,
            effective_revert_gas_used: 0,
            requires_inventory_reth_wei: req.probe_size_reth_wei,
        });
    }

    // Apply optional pool_lifecycle_adjustments identically to `apply_lifecycle_to_candidate`.
    let mut adjusted_keys = BTreeSet::new();
    let mut candidate_lifecycle_calibrated = vec![false; candidates.len()];
    if let Some(adjustments) = req.pool_lifecycle_adjustments.as_ref() {
        for (cand, calibrated_flag) in candidates
            .iter_mut()
            .zip(candidate_lifecycle_calibrated.iter_mut())
        {
            let key = lifecycle_pool_key_for_candidate(cand).to_owned();
            if let Some(adj) = adjustments.get(&key) {
                cand.win_prob_bps = adj.win_prob_bps;
                cand.revert_prob_bps = adj.revert_prob_bps;
                if let Some(rg) = adj.revert_gas_used {
                    cand.revert_gas_used = rg;
                }
                if let Some(oc) = adj.opportunity_cost_wei {
                    cand.opportunity_cost_wei = oc;
                }
                cand.effective_revert_gas_used =
                    if cand.revert_prob_bps > 0 && cand.revert_gas_used == 0 {
                        cand.gas_used
                    } else {
                        cand.revert_gas_used
                    };
                *calibrated_flag = true;
                adjusted_keys.insert(key);
            }
        }
    }

    Ok(PreparedJointBlock {
        block_number: req.block_number,
        norm_hash,
        clean_epoch,
        probe_size_reth_wei: req.probe_size_reth_wei,
        exchange_rate_wad: req.exchange_rate_wad,
        base_fee_wei: req.base_fee_wei,
        inventory_reth_wei: req.inventory_reth_wei,
        inventory_refill_cost_bps: req.inventory_refill_cost_bps,
        min_net_profit_wei: req.min_net_profit_wei,
        max_bribe_share_bps: req.max_bribe_share_bps,
        include_crossovers: req.include_crossovers,
        direct_quotes,
        wsteth_resp,
        candidates,
        candidate_lifecycle_calibrated,
        stress_base_fees_wei: req.stress_base_fees_wei,
        lifecycle_adjusted_pool_ids: adjusted_keys.into_iter().collect(),
    })
}

fn evaluate_reth_joint_block_inner(
    req: RethJointBlockRequest,
    wsteth_compact_wire: bool,
) -> Result<RethJointBlockResponse, RethJointBlockError> {
    let prepared = prepare_reth_joint_block(req, wsteth_compact_wire)?;

    let decision = arbitrate_reth_burn_routes(
        prepared.block_number,
        &prepared.norm_hash,
        &prepared.clean_epoch,
        prepared.probe_size_reth_wei,
        prepared.exchange_rate_wad,
        prepared.base_fee_wei,
        &prepared.candidates,
        prepared.inventory_reth_wei,
        prepared.min_net_profit_wei,
        prepared.max_bribe_share_bps,
    )?;

    let mut stress_regimes = Vec::with_capacity(prepared.stress_base_fees_wei.len());
    for stress_bf in &prepared.stress_base_fees_wei {
        stress_regimes.push(arbitrate_reth_burn_routes(
            prepared.block_number,
            &prepared.norm_hash,
            &prepared.clean_epoch,
            prepared.probe_size_reth_wei,
            prepared.exchange_rate_wad,
            stress_bf.0,
            &prepared.candidates,
            prepared.inventory_reth_wei,
            prepared.min_net_profit_wei,
            prepared.max_bribe_share_bps,
        )?);
    }

    let mut family_crossovers = BTreeMap::new();
    if prepared.include_crossovers {
        let by_family = best_joint_candidates_by_family(&prepared.candidates)?;
        let families: Vec<&'static str> = by_family.keys().copied().collect();
        for i in 0..families.len() {
            for j in (i + 1)..families.len() {
                let fam_a = families[i];
                let fam_b = families[j];
                let pair_key = format!("{fam_a}__vs__{fam_b}");
                let xover = compute_base_fee_crossover_wei(by_family[fam_a], by_family[fam_b])?;
                family_crossovers.insert(pair_key, xover);
            }
        }
    }

    Ok(RethJointBlockResponse {
        schema: RETH_JOINT_BLOCK_SCHEMA,
        block_number: prepared.block_number,
        block_hash: prepared.norm_hash,
        collateral_epoch_id: prepared.clean_epoch,
        probe_size_reth_wei: prepared.probe_size_reth_wei,
        exchange_rate_wad: prepared.exchange_rate_wad,
        base_fee_wei: prepared.base_fee_wei,
        inventory_reth_wei: prepared.inventory_reth_wei,
        inventory_refill_cost_bps: prepared.inventory_refill_cost_bps,
        min_net_profit_wei: prepared.min_net_profit_wei,
        max_bribe_share_bps: prepared.max_bribe_share_bps,
        direct_quotes: prepared.direct_quotes,
        wsteth_two_hop: prepared.wsteth_resp,
        candidates: prepared.candidates,
        decision,
        stress_regimes,
        family_crossovers,
        lifecycle_adjusted_pool_ids: prepared.lifecycle_adjusted_pool_ids,
        execution_eligible: false,
        release_permitted: false,
        promotion_evaluated: false,
        counts_toward_direct_5bps_gate: false,
    })
}

/// Evaluate all three rETH joint-block stages in ONE pass inside Rust.
pub fn evaluate_reth_joint_block(
    req: &RethJointBlockRequest,
) -> Result<RethJointBlockResponse, RethJointBlockError> {
    evaluate_reth_joint_block_inner(req.clone(), false)
}

// --------------------------------------------------------------------------- turbo compact wire serializer

struct StrTab<'a> {
    strs: Vec<&'a str>,
    map: Option<HashMap<&'a str, usize>>,
}

impl<'a> StrTab<'a> {
    fn with_capacity(cap: usize) -> Self {
        Self {
            strs: Vec::with_capacity(cap),
            map: None,
        }
    }

    #[inline]
    fn intern(&mut self, s: &'a str) -> usize {
        if let Some(map) = self.map.as_mut() {
            if let Some(&idx) = map.get(s) {
                return idx;
            }
            let idx = self.strs.len();
            self.strs.push(s);
            map.insert(s, idx);
            return idx;
        }
        let slen = s.len();
        for (i, existing) in self.strs.iter().enumerate() {
            if existing.len() == slen && *existing == s {
                return i;
            }
        }
        let idx = self.strs.len();
        self.strs.push(s);
        if idx >= 64 {
            let mut map = HashMap::with_capacity(self.strs.len() * 2);
            for (i, existing) in self.strs.iter().enumerate() {
                map.insert(*existing, i);
            }
            self.map = Some(map);
        }
        idx
    }
}

#[inline]
fn push_u64_dec(out: &mut String, v: u64) {
    let mut buf = [0u8; 24];
    let len = buf.len();
    let idx = write_u64_unpadded(v, &mut buf, len);
    if let Ok(s) = std::str::from_utf8(&buf[idx..]) {
        out.push_str(s);
    }
}

#[inline]
fn push_i64_dec(out: &mut String, v: i64) {
    if v < 0 {
        out.push('-');
    }
    push_u64_dec(out, v.unsigned_abs());
}

#[inline]
fn push_u256_dec(out: &mut String, v: U256) {
    if (v.0[1] | v.0[2] | v.0[3]) == 0 {
        push_u64_dec(out, v.0[0]);
        return;
    }
    let mut buf = [0u8; 80];
    let idx = format_u256_into(v, &mut buf);
    if let Ok(s) = std::str::from_utf8(&buf[idx..]) {
        out.push_str(s);
    }
}

#[inline]
fn push_u512_dec(out: &mut String, v: U512) {
    if (v.0[1] | v.0[2] | v.0[3] | v.0[4] | v.0[5] | v.0[6] | v.0[7]) == 0 {
        push_u64_dec(out, v.0[0]);
        return;
    }
    let mut buf = [0u8; 160];
    let idx = format_u512_into(v, &mut buf);
    if let Ok(s) = std::str::from_utf8(&buf[idx..]) {
        out.push_str(s);
    }
}

#[inline]
fn push_signed_u512_dec(out: &mut String, v: SignedU512) {
    if v.mag.is_zero() {
        out.push('0');
        return;
    }
    if v.neg {
        out.push('-');
    }
    push_u512_dec(out, v.mag);
}

#[inline]
fn push_i128_dec(out: &mut String, v: i128) {
    if v < 0 {
        out.push('-');
    }
    let mut buf = [0u8; 44];
    let mut idx = buf.len();
    let mag = v.unsigned_abs();
    if mag < E19_U128 {
        idx = write_u64_unpadded(mag as u64, &mut buf, idx);
    } else {
        let q = mag / E19_U128;
        let r = (mag % E19_U128) as u64;
        idx = write_u64_padded19(r, &mut buf, idx);
        if q < E19_U128 {
            idx = write_u64_unpadded(q as u64, &mut buf, idx);
        } else {
            let q2 = (q / E19_U128) as u64;
            let r2 = (q % E19_U128) as u64;
            idx = write_u64_padded19(r2, &mut buf, idx);
            idx = write_u64_unpadded(q2, &mut buf, idx);
        }
    }
    if let Ok(s) = std::str::from_utf8(&buf[idx..]) {
        out.push_str(s);
    }
}

/// Emit `v` as a native unquoted JSON integer (exact arbitrary-precision in Python JSON parsers).
#[inline]
fn push_compact_u256(out: &mut String, v: U256) {
    if (v.0[1] | v.0[2] | v.0[3]) == 0 {
        push_u64_dec(out, v.0[0]);
    } else {
        push_u256_dec(out, v);
    }
}

#[inline]
fn push_compact_opt_u256(out: &mut String, v: Option<U256>) {
    match v {
        Some(x) => push_compact_u256(out, x),
        None => out.push_str("null"),
    }
}

#[inline]
fn push_compact_u512(out: &mut String, v: U512) {
    if (v.0[1] | v.0[2] | v.0[3] | v.0[4] | v.0[5] | v.0[6] | v.0[7]) == 0 {
        push_u64_dec(out, v.0[0]);
    } else {
        push_u512_dec(out, v);
    }
}

#[inline]
fn push_compact_opt_u512(out: &mut String, v: Option<U512>) {
    match v {
        Some(x) => push_compact_u512(out, x),
        None => out.push_str("null"),
    }
}

#[inline]
fn push_compact_signed_u256(out: &mut String, v: SignedU256) {
    if v.mag.is_zero() {
        out.push('0');
        return;
    }
    if v.neg {
        out.push('-');
    }
    push_compact_u256(out, v.mag);
}

#[inline]
fn push_compact_opt_signed_u256(out: &mut String, v: Option<SignedU256>) {
    match v {
        Some(x) => push_compact_signed_u256(out, x),
        None => out.push_str("null"),
    }
}

#[inline]
fn push_compact_signed_u512(out: &mut String, v: SignedU512) {
    if v.mag.is_zero() {
        out.push('0');
        return;
    }
    if v.neg {
        out.push('-');
    }
    push_compact_u512(out, v.mag);
}

#[inline]
fn push_compact_opt_signed_u512(out: &mut String, v: Option<SignedU512>) {
    match v {
        Some(x) => push_compact_signed_u512(out, x),
        None => out.push_str("null"),
    }
}

#[inline]
fn push_compact_i128(out: &mut String, v: i128) {
    if v >= 0 && (v as u128) <= u128::from(u64::MAX) {
        push_u64_dec(out, v as u64);
    } else if v < 0 && v >= i128::from(i64::MIN) {
        out.push('-');
        push_u64_dec(out, v.unsigned_abs() as u64);
    } else {
        push_i128_dec(out, v);
    }
}

#[inline]
fn push_json_bool(out: &mut String, v: bool) {
    out.push_str(if v { "true" } else { "false" });
}

#[inline]
fn push_json_opt_u64(out: &mut String, v: Option<u64>) {
    match v {
        Some(x) => push_u64_dec(out, x),
        None => out.push_str("null"),
    }
}

#[inline]
fn push_json_opt_i64(out: &mut String, v: Option<i64>) {
    match v {
        Some(x) => push_i64_dec(out, x),
        None => out.push_str("null"),
    }
}

#[inline]
fn push_json_escaped_str(out: &mut String, s: &str) {
    if s.bytes()
        .all(|b| (0x20..=0x7E).contains(&b) && b != b'"' && b != b'\\')
    {
        out.push('"');
        out.push_str(s);
        out.push('"');
        return;
    }
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\x08' => out.push_str("\\b"),
            '\x0C' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                const HEX: &[u8; 16] = b"0123456789abcdef";
                let code = c as usize;
                out.push_str("\\u00");
                out.push(HEX[(code >> 4) & 0xF] as char);
                out.push(HEX[code & 0xF] as char);
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn push_canonical_candidate_json(out: &mut String, c: &RethBurnRouteCandidate) {
    out.push_str("{\"bribe_wei\":");
    push_u256_dec(out, c.bribe_wei);
    out.push_str(",\"effective_revert_gas_used\":");
    push_u64_dec(out, c.effective_revert_gas_used);
    out.push_str(",\"eth_in_wei\":");
    push_u256_dec(out, c.eth_in_wei);
    out.push_str(",\"extra_cost_wei\":");
    push_u256_dec(out, c.extra_cost_wei);
    out.push_str(",\"gas_used\":");
    push_u64_dec(out, c.gas_used);
    out.push_str(",\"opportunity_cost_wei\":");
    push_u256_dec(out, c.opportunity_cost_wei);
    out.push_str(",\"path_tier\":");
    push_json_escaped_str(out, c.path_tier.as_str());
    out.push_str(",\"pool_ids\":[");
    for (idx, pid) in c.pool_ids.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        push_json_escaped_str(out, pid);
    }
    out.push_str("],\"requires_inventory_reth_wei\":");
    push_u256_dec(out, c.requires_inventory_reth_wei);
    out.push_str(",\"reth_burn_wei\":");
    push_u256_dec(out, c.reth_burn_wei);
    out.push_str(",\"revert_gas_used\":");
    push_u64_dec(out, c.revert_gas_used);
    out.push_str(",\"revert_prob_bps\":");
    push_u64_dec(out, u64::from(c.revert_prob_bps));
    out.push_str(",\"route_family\":");
    push_json_escaped_str(out, c.route_family.as_str());
    out.push_str(",\"route_id\":");
    push_json_escaped_str(out, &c.route_id);
    out.push_str(",\"venue\":");
    push_json_escaped_str(out, &c.venue);
    out.push_str(",\"win_prob_bps\":");
    push_u64_dec(out, u64::from(c.win_prob_bps));
    out.push('}');
}

#[derive(Clone, Copy)]
struct CompactEvalMetrics {
    cand_idx: usize,
    gas_cost_wei: U512,
    net_before_bribe_wei: SignedU512,
    net_after_bribe_wei: SignedU512,
    raw_max_bid_capacity_wei: U512,
    policy_max_bribe_wei: U512,
    bribe_within_policy_cap: bool,
    revert_gas_cost_wei: U512,
    ev_exact: ExactRational,
    ev_floor_wei: SignedU512,
    eligible: bool,
    rejection_reason: Option<&'static str>,
}

struct CandPrecomp {
    gross_spread_wei: SignedU512,
    inventory_ok: bool,
    opp_term: U512,
    cand_mid: String,
    gs_inv: String,
    frag_path: String,
    frag_pids: String,
    frag_tail: String,
    fam_j: String,
    rid_j: String,
}

impl CandPrecomp {
    fn build(
        c: &RethBurnRouteCandidate,
        eth_redeemed_wei: U256,
        inventory_reth_wei: U256,
    ) -> Result<Self, RethArbiterError> {
        let gross_spread_wei = SignedU512::from_u256_diff(eth_redeemed_wei, c.eth_in_wei);
        let inventory_ok = c.requires_inventory_reth_wei <= inventory_reth_wei;
        let opp_term = checked_mul_u512_u64(c.opportunity_cost_wei.to_u512(), BPS_DENOM_U64)
            .ok_or(RethArbiterError::Overflow("ev_opportunity_term"))?;

        let mut cand_mid = String::with_capacity(400);
        cand_mid.push_str(",\"candidate\":");
        push_canonical_candidate_json(&mut cand_mid, c);
        cand_mid.push_str(",\"effective_revert_gas_used\":");
        push_u64_dec(&mut cand_mid, c.effective_revert_gas_used);
        cand_mid.push_str(",\"eligible\":");

        let mut gs_inv = String::with_capacity(80);
        gs_inv.push_str(",\"gross_spread_wei\":");
        push_signed_u512_dec(&mut gs_inv, gross_spread_wei);
        gs_inv.push_str(",\"inventory_ok\":");
        push_json_bool(&mut gs_inv, inventory_ok);
        gs_inv.push_str(",\"max_bid_capacity_wei\":");

        let mut frag_path = String::with_capacity(48);
        frag_path.push_str(",\"path_tier\":");
        push_json_escaped_str(&mut frag_path, c.path_tier.as_str());
        frag_path.push_str(",\"policy_max_bribe_wei\":");

        let mut frag_pids = String::with_capacity(48 + c.pool_ids.len() * 70);
        frag_pids.push_str(",\"pool_ids\":[");
        for (idx, pid) in c.pool_ids.iter().enumerate() {
            if idx > 0 {
                frag_pids.push(',');
            }
            push_json_escaped_str(&mut frag_pids, pid);
        }
        frag_pids.push_str("],\"raw_max_bid_capacity_wei\":");

        let mut fam_j = String::with_capacity(24);
        push_json_escaped_str(&mut fam_j, c.route_family.as_str());
        let mut rid_j = String::with_capacity(c.route_id.len() + 4);
        push_json_escaped_str(&mut rid_j, &c.route_id);

        let mut frag_tail = String::with_capacity(64 + c.route_id.len() + c.venue.len());
        frag_tail.push_str(",\"route_family\":");
        frag_tail.push_str(&fam_j);
        frag_tail.push_str(",\"route_id\":");
        frag_tail.push_str(&rid_j);
        frag_tail.push_str(",\"venue\":");
        push_json_escaped_str(&mut frag_tail, &c.venue);
        frag_tail.push('}');

        Ok(Self {
            gross_spread_wei,
            inventory_ok,
            opp_term,
            cand_mid,
            gs_inv,
            frag_path,
            frag_pids,
            frag_tail,
            fam_j,
            rid_j,
        })
    }

    fn refill(
        &mut self,
        c: &RethBurnRouteCandidate,
        eth_redeemed_wei: U256,
        inventory_reth_wei: U256,
    ) -> Result<(), RethArbiterError> {
        self.gross_spread_wei = SignedU512::from_u256_diff(eth_redeemed_wei, c.eth_in_wei);
        self.inventory_ok = c.requires_inventory_reth_wei <= inventory_reth_wei;
        self.opp_term = checked_mul_u512_u64(c.opportunity_cost_wei.to_u512(), BPS_DENOM_U64)
            .ok_or(RethArbiterError::Overflow("ev_opportunity_term"))?;

        self.cand_mid.clear();
        self.cand_mid.push_str(",\"candidate\":");
        push_canonical_candidate_json(&mut self.cand_mid, c);
        self.cand_mid.push_str(",\"effective_revert_gas_used\":");
        push_u64_dec(&mut self.cand_mid, c.effective_revert_gas_used);
        self.cand_mid.push_str(",\"eligible\":");

        self.gs_inv.clear();
        self.gs_inv.push_str(",\"gross_spread_wei\":");
        push_signed_u512_dec(&mut self.gs_inv, self.gross_spread_wei);
        self.gs_inv.push_str(",\"inventory_ok\":");
        push_json_bool(&mut self.gs_inv, self.inventory_ok);
        self.gs_inv.push_str(",\"max_bid_capacity_wei\":");

        self.frag_path.clear();
        self.frag_path.push_str(",\"path_tier\":");
        push_json_escaped_str(&mut self.frag_path, c.path_tier.as_str());
        self.frag_path.push_str(",\"policy_max_bribe_wei\":");

        self.frag_pids.clear();
        self.frag_pids.push_str(",\"pool_ids\":[");
        for (idx, pid) in c.pool_ids.iter().enumerate() {
            if idx > 0 {
                self.frag_pids.push(',');
            }
            push_json_escaped_str(&mut self.frag_pids, pid);
        }
        self.frag_pids.push_str("],\"raw_max_bid_capacity_wei\":");

        self.fam_j.clear();
        push_json_escaped_str(&mut self.fam_j, c.route_family.as_str());
        self.rid_j.clear();
        push_json_escaped_str(&mut self.rid_j, &c.route_id);

        self.frag_tail.clear();
        self.frag_tail.push_str(",\"route_family\":");
        self.frag_tail.push_str(&self.fam_j);
        self.frag_tail.push_str(",\"route_id\":");
        self.frag_tail.push_str(&self.rid_j);
        self.frag_tail.push_str(",\"venue\":");
        push_json_escaped_str(&mut self.frag_tail, &c.venue);
        self.frag_tail.push('}');
        Ok(())
    }
}

#[inline]
fn evaluate_joint_metrics_zero_alloc(
    cand_idx: usize,
    candidate: &RethBurnRouteCandidate,
    pre: &CandPrecomp,
    base_fee_wei: U256,
    min_net_profit_wei: U256,
    max_bribe_share_bps: u32,
) -> Result<CompactEvalMetrics, RethArbiterError> {
    let gas_cost_wei = mul_u256_to_u512(U256::from_u64(candidate.gas_used), base_fee_wei);

    let net_before_bribe_wei = pre
        .gross_spread_wei
        .checked_sub_u512(gas_cost_wei)
        .and_then(|v| v.checked_sub_u512(candidate.extra_cost_wei.to_u512()))
        .ok_or(RethArbiterError::Overflow("net_before_bribe_wei"))?;
    let net_after_bribe_wei = if candidate.bribe_wei.is_zero() {
        net_before_bribe_wei
    } else {
        net_before_bribe_wei
            .checked_sub_u512(candidate.bribe_wei.to_u512())
            .ok_or(RethArbiterError::Overflow("net_after_bribe_wei"))?
    };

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

    let revert_gas_cost_wei = if candidate.effective_revert_gas_used == 0 {
        U512::ZERO
    } else {
        mul_u256_to_u512(
            U256::from_u64(candidate.effective_revert_gas_used),
            base_fee_wei,
        )
    };

    let (ev_exact, ev_floor_wei) = if candidate.win_prob_bps == BPS_DENOM
        && candidate.revert_prob_bps == 0
        && pre.opp_term.is_zero()
    {
        (
            ExactRational {
                numerator: net_after_bribe_wei,
                denominator: 1,
            },
            net_after_bribe_wei,
        )
    } else {
        let win_term = net_after_bribe_wei
            .checked_mul_u64(u64::from(candidate.win_prob_bps))
            .ok_or(RethArbiterError::Overflow("ev_win_term"))?;
        let revert_term =
            checked_mul_u512_u64(revert_gas_cost_wei, u64::from(candidate.revert_prob_bps))
                .ok_or(RethArbiterError::Overflow("ev_revert_term"))?;
        let ev_raw_num = win_term
            .checked_sub_u512(revert_term)
            .and_then(|v| v.checked_sub_u512(pre.opp_term))
            .ok_or(RethArbiterError::Overflow("ev_exact_numerator"))?;
        let ev_exact = ExactRational::from_signed_u512_over_u64(ev_raw_num, BPS_DENOM_U64)
            .ok_or(RethArbiterError::DivisionByZero("BPS_DENOM"))?;
        let ev_floor_wei = ev_exact
            .floor_signed_u512()
            .ok_or(RethArbiterError::Overflow("ev_floor_wei"))?;
        (ev_exact, ev_floor_wei)
    };

    let min_profit_signed = SignedU512::from_u256(min_net_profit_wei);
    let net_before_ok = net_before_bribe_wei >= min_profit_signed;
    let net_after_ok = net_after_bribe_wei >= min_profit_signed;
    let ev_pos_ok = ev_floor_wei.is_positive();

    let rejection_reason = if !pre.inventory_ok {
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
        gas_cost_wei,
        net_before_bribe_wei,
        net_after_bribe_wei,
        raw_max_bid_capacity_wei,
        policy_max_bribe_wei,
        bribe_within_policy_cap,
        revert_gas_cost_wei,
        ev_exact,
        ev_floor_wei,
        eligible: pre.inventory_ok && net_before_ok && net_after_ok && ev_pos_ok,
        rejection_reason,
    })
}

#[inline]
fn format_signed_u512_slice(v: SignedU512, buf: &mut [u8; 162]) -> &str {
    if v.mag.is_zero() {
        return "0";
    }
    let idx = if (v.mag.0[1]
        | v.mag.0[2]
        | v.mag.0[3]
        | v.mag.0[4]
        | v.mag.0[5]
        | v.mag.0[6]
        | v.mag.0[7])
        == 0
    {
        write_u64_unpadded(v.mag.0[0], buf, 162)
    } else {
        let mut inner = [0u8; 160];
        let inner_idx = format_u512_into(v.mag, &mut inner);
        let len = 160 - inner_idx;
        let s = 162 - len;
        buf[s..162].copy_from_slice(&inner[inner_idx..]);
        s
    };
    let start = if v.neg && idx > 0 {
        buf[idx - 1] = b'-';
        idx - 1
    } else {
        idx
    };
    std::str::from_utf8(&buf[start..]).unwrap_or("0")
}

#[inline]
fn format_u512_slice(v: U512, buf: &mut [u8; 160]) -> &str {
    let idx = if (v.0[1] | v.0[2] | v.0[3] | v.0[4] | v.0[5] | v.0[6] | v.0[7]) == 0 {
        write_u64_unpadded(v.0[0], buf, 160)
    } else {
        format_u512_into(v, buf)
    };
    std::str::from_utf8(&buf[idx..]).unwrap_or("0")
}

#[inline]
fn sha256_hex_stack(bytes: &[u8]) -> [u8; 64] {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let digest = Sha256::digest(bytes);
    let mut out = [0u8; 64];
    for (i, &b) in digest.iter().enumerate() {
        out[i * 2] = HEX[(b >> 4) as usize];
        out[i * 2 + 1] = HEX[(b & 0x0F) as usize];
    }
    out
}

#[inline]
fn push_canonical_metrics_fast(
    out: &mut String,
    m: &CompactEvalMetrics,
    pre: &CandPrecomp,
    eth_tail: &str,
) {
    out.push_str(if m.bribe_within_policy_cap {
        "{\"bribe_within_policy_cap\":true"
    } else {
        "{\"bribe_within_policy_cap\":false"
    });
    out.push_str(&pre.cand_mid);
    out.push_str(if m.eligible { "true" } else { "false" });
    out.push_str(eth_tail);

    let mut rmb_buf = [0u8; 160];
    let rmb_s = format_u512_slice(m.raw_max_bid_capacity_wei, &mut rmb_buf);

    if m.ev_exact.denominator == 1
        && m.revert_gas_cost_wei.is_zero()
        && m.net_before_bribe_wei == m.net_after_bribe_wei
        && m.ev_floor_wei == m.net_after_bribe_wei
        && m.ev_exact.numerator == m.net_after_bribe_wei
    {
        let mut nab_buf = [0u8; 162];
        let nab_s = format_signed_u512_slice(m.net_after_bribe_wei, &mut nab_buf);
        out.push_str("1,\"numerator\":");
        out.push_str(nab_s);
        out.push_str("},\"ev_floor_wei\":");
        out.push_str(nab_s);
        out.push_str(",\"gas_cost_wei\":");
        push_u512_dec(out, m.gas_cost_wei);
        out.push_str(&pre.gs_inv);
        out.push_str(rmb_s);
        out.push_str(",\"net_after_bribe_wei\":");
        out.push_str(nab_s);
        out.push_str(",\"net_before_bribe_wei\":");
        out.push_str(nab_s);
        out.push_str(&pre.frag_path);
        push_u512_dec(out, m.policy_max_bribe_wei);
        out.push_str(&pre.frag_pids);
        out.push_str(rmb_s);
        out.push_str(",\"rejection_reason\":");
        match m.rejection_reason {
            Some(r) => push_json_escaped_str(out, r),
            None => out.push_str("null"),
        }
        out.push_str(",\"revert_gas_cost_wei\":0");
        out.push_str(&pre.frag_tail);
        return;
    }

    push_u64_dec(out, m.ev_exact.denominator);
    out.push_str(",\"numerator\":");
    push_signed_u512_dec(out, m.ev_exact.numerator);
    out.push_str("},\"ev_floor_wei\":");
    push_signed_u512_dec(out, m.ev_floor_wei);
    out.push_str(",\"gas_cost_wei\":");
    push_u512_dec(out, m.gas_cost_wei);
    out.push_str(&pre.gs_inv);
    out.push_str(rmb_s);
    out.push_str(",\"net_after_bribe_wei\":");
    push_signed_u512_dec(out, m.net_after_bribe_wei);
    out.push_str(",\"net_before_bribe_wei\":");
    push_signed_u512_dec(out, m.net_before_bribe_wei);
    out.push_str(&pre.frag_path);
    push_u512_dec(out, m.policy_max_bribe_wei);
    out.push_str(&pre.frag_pids);
    out.push_str(rmb_s);
    out.push_str(",\"rejection_reason\":");
    match m.rejection_reason {
        Some(r) => push_json_escaped_str(out, r),
        None => out.push_str("null"),
    }
    out.push_str(",\"revert_gas_cost_wei\":");
    push_u512_dec(out, m.revert_gas_cost_wei);
    out.push_str(&pre.frag_tail);
}

fn push_canonical_crossover_json(out: &mut String, x: &CrossoverResult) {
    out.push_str("{\"crossover_base_fee_wei\":");
    match x.crossover_base_fee_wei {
        Some(v) => push_u512_dec(out, v),
        None => out.push_str("null"),
    }
    out.push_str(",\"crossover_exact_wei\":");
    match x.crossover_exact_wei {
        Some(r) => {
            out.push_str("{\"denominator\":");
            push_u64_dec(out, r.denominator);
            out.push_str(",\"numerator\":");
            push_signed_u512_dec(out, r.numerator);
            out.push('}');
        }
        None => out.push_str("null"),
    }
    out.push_str(",\"delta_gas\":");
    push_i128_dec(out, x.delta_gas);
    out.push_str(",\"delta_non_gas_cost_wei\":");
    push_signed_u512_dec(out, x.delta_non_gas_cost_wei);
    out.push_str(",\"dominance\":");
    push_json_escaped_str(out, x.dominance);
    out.push_str(",\"higher_gas_route_id\":");
    push_json_escaped_str(out, &x.higher_gas_route_id);
    out.push_str(",\"lower_gas_route_id\":");
    push_json_escaped_str(out, &x.lower_gas_route_id);
    out.push('}');
}

fn compare_joint_compact_metrics(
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

fn best_joint_candidates_by_family(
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

struct XoverTab {
    items: Vec<CrossoverResult>,
    jsons: Vec<String>,
    pair_cache: Vec<((usize, usize), usize)>,
}

impl XoverTab {
    fn with_capacity(cap: usize) -> Self {
        Self {
            items: Vec::with_capacity(cap),
            jsons: Vec::with_capacity(cap),
            pair_cache: Vec::with_capacity(cap),
        }
    }

    fn clear(&mut self) {
        self.items.clear();
        self.jsons.clear();
        self.pair_cache.clear();
    }

    fn get_or_compute(
        &mut self,
        idx_a: usize,
        idx_b: usize,
        candidates: &[RethBurnRouteCandidate],
        need_json: bool,
    ) -> Result<usize, RethArbiterError> {
        let key = (idx_a, idx_b);
        for &(k, x_idx) in &self.pair_cache {
            if k == key {
                if need_json && self.jsons[x_idx].is_empty() {
                    let mut buf = String::with_capacity(224);
                    push_canonical_crossover_json(&mut buf, &self.items[x_idx]);
                    self.jsons[x_idx] = buf;
                }
                return Ok(x_idx);
            }
        }
        let xover = compute_base_fee_crossover_wei(&candidates[idx_a], &candidates[idx_b])?;
        let x_json = if need_json {
            let mut buf = String::with_capacity(224);
            push_canonical_crossover_json(&mut buf, &xover);
            buf
        } else {
            String::new()
        };
        let x_idx = self.items.len();
        self.items.push(xover);
        self.jsons.push(x_json);
        self.pair_cache.push((key, x_idx));
        Ok(x_idx)
    }
}

struct CompactDecisionSealed {
    base_fee_wei: U256,
    ranked: Vec<CompactEvalMetrics>,
    rejected: Vec<CompactEvalMetrics>,
    runner_up_xover_idx: Option<usize>,
    decision_sha256: [u8; 64],
}

#[allow(clippy::too_many_arguments)]
fn arbitrate_joint_compact_decision(
    base_fee_wei: U256,
    min_net_profit_wei: U256,
    max_bribe_share_bps: u32,
    candidates: &[RethBurnRouteCandidate],
    precomps: &[CandPrecomp],
    eth_tail: &str,
    meta_prefix: &str,
    meta_mid: &str,
    meta_tail: &str,
    xovers: &mut XoverTab,
    sha_buf: &mut String,
) -> Result<CompactDecisionSealed, RethArbiterError> {
    let mut ranked: Vec<CompactEvalMetrics> = Vec::with_capacity(candidates.len());
    let mut rejected: Vec<CompactEvalMetrics> = Vec::new();

    for (idx, (cand, pre)) in candidates.iter().zip(precomps.iter()).enumerate() {
        let m = evaluate_joint_metrics_zero_alloc(
            idx,
            cand,
            pre,
            base_fee_wei,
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
            let ord = compare_joint_compact_metrics(&ranked[j - 1], &ranked[j], candidates)?;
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

    let runner_up_xover_idx = if ranked.len() >= 2 {
        Some(xovers.get_or_compute(ranked[0].cand_idx, ranked[1].cand_idx, candidates, true)?)
    } else {
        None
    };

    sha_buf.clear();
    sha_buf.push_str("{\"base_fee_wei\":");
    push_u256_dec(sha_buf, base_fee_wei);
    sha_buf.push_str(meta_prefix);
    push_json_bool(sha_buf, !ranked.is_empty());
    sha_buf.push_str(meta_mid);
    let mut first_ranked_range: Option<(usize, usize)> = None;
    for (idx, m) in ranked.iter().enumerate() {
        if idx > 0 {
            sha_buf.push(',');
        }
        let start = sha_buf.len();
        push_canonical_metrics_fast(sha_buf, m, &precomps[m.cand_idx], eth_tail);
        if idx == 0 {
            first_ranked_range = Some((start, sha_buf.len()));
        }
    }
    sha_buf.push_str("],\"rejected\":[");
    for (idx, m) in rejected.iter().enumerate() {
        if idx > 0 {
            sha_buf.push(',');
        }
        push_canonical_metrics_fast(sha_buf, m, &precomps[m.cand_idx], eth_tail);
    }
    sha_buf.push_str(meta_tail);
    match runner_up_xover_idx {
        Some(x_idx) => sha_buf.push_str(&xovers.jsons[x_idx]),
        None => sha_buf.push_str("null"),
    }
    sha_buf.push_str(",\"schema\":\"");
    sha_buf.push_str(RETH_ARBITER_DECISION_SCHEMA);
    sha_buf.push_str("\",\"selected\":");
    match first_ranked_range {
        Some((start, end)) => sha_buf.extend_from_within(start..end),
        None => sha_buf.push_str("null"),
    }
    sha_buf.push_str(",\"selected_route_family\":");
    match ranked.first() {
        Some(sel) => sha_buf.push_str(&precomps[sel.cand_idx].fam_j),
        None => sha_buf.push_str("null"),
    }
    sha_buf.push_str(",\"selected_route_id\":");
    match ranked.first() {
        Some(sel) => sha_buf.push_str(&precomps[sel.cand_idx].rid_j),
        None => sha_buf.push_str("null"),
    }
    sha_buf.push('}');

    let decision_sha256 = sha256_hex_stack(sha_buf.as_bytes());
    Ok(CompactDecisionSealed {
        base_fee_wei,
        ranked,
        rejected,
        runner_up_xover_idx,
        decision_sha256,
    })
}

#[inline]
fn push_comma_if_nonempty(buf: &mut String) {
    if !buf.is_empty() {
        buf.push(',');
    }
}

struct FlatWstethBufs {
    w_rm: String,
    w_u: String,
    w_ou: String,
    w_s: String,
    w_os: String,
    w_fs: String,
}

fn push_flat_wsteth_pool_quote<'a>(
    bufs: &mut FlatWstethBufs,
    q: &'a WstethTwoHopPoolQuote,
    strtab: &mut StrTab<'a>,
) -> Result<u64, RethJointBlockError> {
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
        push_comma_if_nonempty(&mut bufs.w_u);
        push_compact_u256(&mut bufs.w_u, wst);
        bufs.w_u.push(',');
        push_compact_u256(&mut bufs.w_u, eth_in);
        bufs.w_u.push(',');
        push_compact_u256(&mut bufs.w_u, eff);
        bufs.w_u.push(',');
        push_u64_dec(&mut bufs.w_u, l1.ticks_crossed as u64);
        bufs.w_u.push(',');
        push_u64_dec(&mut bufs.w_u, l1.segments_used as u64);
        bufs.w_u.push(',');
        push_u64_dec(&mut bufs.w_u, l2.ticks_crossed as u64);
        bufs.w_u.push(',');
        push_u64_dec(&mut bufs.w_u, l2.segments_used as u64);

        push_comma_if_nonempty(&mut bufs.w_ou);
        push_json_opt_u64(&mut bufs.w_ou, q.gas_share_of_gross_bps);
        bufs.w_ou.push(',');
        push_compact_opt_u256(&mut bufs.w_ou, l1.final_sqrt_price);
        bufs.w_ou.push(',');
        push_json_opt_u64(&mut bufs.w_ou, l2.swap_fee_pips.map(u64::from));
        bufs.w_ou.push(',');
        push_compact_opt_u256(&mut bufs.w_ou, l2.final_sqrt_price);

        push_comma_if_nonempty(&mut bufs.w_os);
        push_compact_opt_signed_u256(&mut bufs.w_os, q.gross_spread_wei);
        bufs.w_os.push(',');
        push_json_opt_i64(&mut bufs.w_os, q.gross_spread_bps);
        bufs.w_os.push(',');
        push_compact_opt_signed_u256(&mut bufs.w_os, q.net_before_bribe_wei);
        bufs.w_os.push(',');
        push_json_opt_i64(&mut bufs.w_os, l1.final_tick.map(i64::from));
        bufs.w_os.push(',');
        push_json_opt_i64(&mut bufs.w_os, l2.final_tick.map(i64::from));
        return Ok(0);
    }
    match (&q.leg1, &q.leg2) {
        (None, Some(l2)) => {
            push_comma_if_nonempty(&mut bufs.w_fs);
            push_u64_dec(&mut bufs.w_fs, strtab.intern(q.status) as u64);
            bufs.w_fs.push(',');
            match q.failed_leg {
                Some(fl) => push_u64_dec(&mut bufs.w_fs, strtab.intern(fl) as u64),
                None => bufs.w_fs.push_str("null"),
            }
            bufs.w_fs.push(',');
            push_u64_dec(&mut bufs.w_fs, strtab.intern(l2.status) as u64);

            push_comma_if_nonempty(&mut bufs.w_ou);
            push_json_opt_u64(&mut bufs.w_ou, l2.swap_fee_pips.map(u64::from));
            Ok(1)
        }
        (None, None) => {
            push_comma_if_nonempty(&mut bufs.w_fs);
            push_u64_dec(&mut bufs.w_fs, strtab.intern(q.status) as u64);
            bufs.w_fs.push(',');
            match q.failed_leg {
                Some(fl) => push_u64_dec(&mut bufs.w_fs, strtab.intern(fl) as u64),
                None => bufs.w_fs.push_str("null"),
            }
            Ok(2)
        }
        (Some(l1), Some(l2)) => {
            push_comma_if_nonempty(&mut bufs.w_fs);
            push_u64_dec(&mut bufs.w_fs, strtab.intern(q.status) as u64);
            bufs.w_fs.push(',');
            match q.failed_leg {
                Some(fl) => push_u64_dec(&mut bufs.w_fs, strtab.intern(fl) as u64),
                None => bufs.w_fs.push_str("null"),
            }
            bufs.w_fs.push(',');
            push_u64_dec(&mut bufs.w_fs, strtab.intern(l2.status) as u64);
            bufs.w_fs.push(',');
            push_u64_dec(&mut bufs.w_fs, strtab.intern(l1.status) as u64);

            push_comma_if_nonempty(&mut bufs.w_u);
            push_u64_dec(&mut bufs.w_u, l2.ticks_crossed as u64);
            bufs.w_u.push(',');
            push_u64_dec(&mut bufs.w_u, l2.segments_used as u64);

            push_comma_if_nonempty(&mut bufs.w_ou);
            push_compact_opt_u256(&mut bufs.w_ou, q.wsteth_intermediate_wei);
            bufs.w_ou.push(',');
            push_json_opt_u64(&mut bufs.w_ou, l2.swap_fee_pips.map(u64::from));
            bufs.w_ou.push(',');
            push_compact_opt_u256(&mut bufs.w_ou, l2.final_sqrt_price);
            bufs.w_ou.push(',');
            push_json_opt_u64(&mut bufs.w_ou, l1.fee_u64);

            push_comma_if_nonempty(&mut bufs.w_os);
            push_json_opt_i64(&mut bufs.w_os, l2.final_tick.map(i64::from));
            Ok(3)
        }
        (Some(_), None) => Err(RethJointBlockError::InvalidInput(
            "invalid pool quote state: leg1 present without leg2".to_owned(),
        )),
    }
}

fn push_compact_crossover_tuple<'a>(
    out: &mut String,
    x: &'a CrossoverResult,
    strtab: &mut StrTab<'a>,
) {
    out.push('[');
    push_compact_opt_u512(out, x.crossover_base_fee_wei);
    out.push(',');
    match x.crossover_exact_wei {
        Some(r) => {
            push_compact_signed_u512(out, r.numerator);
            out.push(',');
            push_u64_dec(out, r.denominator);
        }
        None => out.push_str("null,null"),
    }
    out.push(',');
    push_u64_dec(out, strtab.intern(&x.lower_gas_route_id) as u64);
    out.push(',');
    push_u64_dec(out, strtab.intern(&x.higher_gas_route_id) as u64);
    out.push(',');
    push_u64_dec(out, strtab.intern(x.dominance) as u64);
    out.push(',');
    push_compact_i128(out, x.delta_gas);
    out.push(',');
    push_compact_signed_u512(out, x.delta_non_gas_cost_wei);
    out.push(']');
}

fn push_flat_eval_metric<'a>(
    a_eu: &mut String,
    a_es: &mut String,
    a_ef: &mut String,
    m: &CompactEvalMetrics,
    strtab: &mut StrTab<'a>,
) {
    let fast_eq = m.ev_exact.denominator == 1
        && m.revert_gas_cost_wei.is_zero()
        && m.net_before_bribe_wei == m.net_after_bribe_wei
        && m.ev_floor_wei == m.net_after_bribe_wei
        && m.ev_exact.numerator == m.net_after_bribe_wei;
    let flags = u64::from(m.bribe_within_policy_cap)
        | (u64::from(m.eligible) << 1)
        | (u64::from(fast_eq) << 2);

    push_comma_if_nonempty(a_ef);
    push_u64_dec(a_ef, flags);
    a_ef.push(',');
    match m.rejection_reason {
        Some(r) => push_u64_dec(a_ef, strtab.intern(r) as u64),
        None => a_ef.push_str("-1"),
    }

    push_comma_if_nonempty(a_eu);
    push_u64_dec(a_eu, m.cand_idx as u64);
    a_eu.push(',');
    push_compact_u512(a_eu, m.gas_cost_wei);
    a_eu.push(',');
    push_compact_u512(a_eu, m.raw_max_bid_capacity_wei);
    a_eu.push(',');
    push_compact_u512(a_eu, m.policy_max_bribe_wei);

    push_comma_if_nonempty(a_es);
    if fast_eq {
        push_compact_signed_u512(a_es, m.net_after_bribe_wei);
    } else {
        a_eu.push(',');
        push_compact_u512(a_eu, m.revert_gas_cost_wei);
        a_eu.push(',');
        push_u64_dec(a_eu, m.ev_exact.denominator);

        push_compact_signed_u512(a_es, m.net_before_bribe_wei);
        a_es.push(',');
        push_compact_signed_u512(a_es, m.net_after_bribe_wei);
        a_es.push(',');
        push_compact_signed_u512(a_es, m.ev_exact.numerator);
        a_es.push(',');
        push_compact_signed_u512(a_es, m.ev_floor_wei);
    }
}

fn push_compact_decision_hdr(out: &mut String, dec: &CompactDecisionSealed) {
    out.push('[');
    push_compact_u256(out, dec.base_fee_wei);
    out.push(',');
    push_u64_dec(out, dec.ranked.len() as u64);
    out.push(',');
    push_u64_dec(out, dec.rejected.len() as u64);
    out.push(',');
    match dec.runner_up_xover_idx {
        Some(x_idx) => push_u64_dec(out, x_idx as u64),
        None => out.push_str("null"),
    }
    out.push_str(",\"");
    if let Ok(hex_str) = std::str::from_utf8(&dec.decision_sha256) {
        out.push_str(hex_str);
    }
    out.push_str("\"]");
}

/// Evaluate request and serialize directly into `{"ok":true,"result":...}` JSON,
/// emitting the turbo compact positional + string/crossover-interned wire format when
/// `req.compact_wire == Some(true)`.
/// Shared 3-stage evaluated core consumed by BOTH the full compact-wire serializer and the
/// hot-path slim-verdict kernel so there is zero logic duplication and zero divergence.
struct ComputedJointBlockCore {
    prepared: PreparedJointBlock,
    eth_redeemed_wei: U256,
    precomps: Vec<CandPrecomp>,
    xovers: XoverTab,
    primary_dec: CompactDecisionSealed,
    stress_decs: Vec<CompactDecisionSealed>,
    family_crossovers: Vec<(&'static str, &'static str, usize)>,
}

fn compute_reth_joint_block_core(
    req: RethJointBlockRequest,
) -> Result<ComputedJointBlockCore, RethJointBlockError> {
    let prepared = prepare_reth_joint_block(req, false)?;
    let validated_candidates = &prepared.candidates;

    let eth_redeemed_wei = mul_div_down(
        prepared.probe_size_reth_wei,
        prepared.exchange_rate_wad,
        WAD_U256,
    )
    .ok_or(RethJointBlockError::Overflow("eth_redeemed_wei"))?;

    let mut precomps: Vec<CandPrecomp> = Vec::with_capacity(validated_candidates.len());
    for c in validated_candidates {
        precomps.push(CandPrecomp::build(
            c,
            eth_redeemed_wei,
            prepared.inventory_reth_wei,
        )?);
    }

    let mut eth_tail = String::with_capacity(64);
    eth_tail.push_str(",\"eth_redeemed_wei\":");
    push_u256_dec(&mut eth_tail, eth_redeemed_wei);
    eth_tail.push_str(",\"ev_exact\":{\"denominator\":");

    let mut meta_prefix = String::with_capacity(256);
    meta_prefix.push_str(",\"block_hash\":");
    push_json_escaped_str(&mut meta_prefix, &prepared.norm_hash);
    meta_prefix.push_str(",\"block_number\":");
    push_u64_dec(&mut meta_prefix, prepared.block_number);
    meta_prefix.push_str(",\"collateral_epoch_id\":");
    push_json_escaped_str(&mut meta_prefix, &prepared.clean_epoch);
    meta_prefix.push_str(",\"counts_toward_direct_5bps_gate\":false,\"eth_redeemed_wei\":");
    push_u256_dec(&mut meta_prefix, eth_redeemed_wei);
    meta_prefix.push_str(",\"exchange_rate_wad\":");
    push_u256_dec(&mut meta_prefix, prepared.exchange_rate_wad);
    meta_prefix.push_str(",\"execution_eligible\":false,\"has_eligible_route\":");

    let mut meta_mid = String::with_capacity(160);
    meta_mid.push_str(",\"inventory_reth_wei\":");
    push_u256_dec(&mut meta_mid, prepared.inventory_reth_wei);
    meta_mid.push_str(",\"max_bribe_share_bps\":");
    push_u64_dec(&mut meta_mid, u64::from(prepared.max_bribe_share_bps));
    meta_mid.push_str(",\"min_net_profit_wei\":");
    push_u256_dec(&mut meta_mid, prepared.min_net_profit_wei);
    meta_mid.push_str(",\"promotion_evaluated\":false,\"ranked_eligible\":[");

    let mut meta_tail = String::with_capacity(96);
    meta_tail.push_str("],\"release_permitted\":false,\"reth_burn_wei\":");
    push_u256_dec(&mut meta_tail, prepared.probe_size_reth_wei);
    meta_tail.push_str(",\"runner_up_crossover\":");

    let mut xovers = XoverTab::with_capacity(8);
    let mut sha_buf = String::with_capacity(12_288);
    let primary_dec = arbitrate_joint_compact_decision(
        prepared.base_fee_wei,
        prepared.min_net_profit_wei,
        prepared.max_bribe_share_bps,
        validated_candidates,
        &precomps,
        &eth_tail,
        &meta_prefix,
        &meta_mid,
        &meta_tail,
        &mut xovers,
        &mut sha_buf,
    )?;

    let mut stress_decs = Vec::with_capacity(prepared.stress_base_fees_wei.len());
    for stress_bf in &prepared.stress_base_fees_wei {
        stress_decs.push(arbitrate_joint_compact_decision(
            stress_bf.0,
            prepared.min_net_profit_wei,
            prepared.max_bribe_share_bps,
            validated_candidates,
            &precomps,
            &eth_tail,
            &meta_prefix,
            &meta_mid,
            &meta_tail,
            &mut xovers,
            &mut sha_buf,
        )?);
    }

    let mut family_crossovers: Vec<(&'static str, &'static str, usize)> = Vec::new();
    if prepared.include_crossovers {
        let mut best_idx_by_fam: BTreeMap<&'static str, (usize, U512)> = BTreeMap::new();
        for (idx, cand) in validated_candidates.iter().enumerate() {
            let total_cost = cand
                .eth_in_wei
                .to_u512()
                .checked_add(cand.extra_cost_wei.to_u512())
                .ok_or(RethArbiterError::Overflow("family_winner_cost"))?;
            let fam_key = cand.route_family.as_str();
            let replace = match best_idx_by_fam.get(fam_key) {
                None => true,
                Some(&(ex_idx, ex_cost)) => {
                    let ex = &validated_candidates[ex_idx];
                    (total_cost, cand.gas_used, cand.route_id.as_str())
                        < (ex_cost, ex.gas_used, ex.route_id.as_str())
                }
            };
            if replace {
                best_idx_by_fam.insert(fam_key, (idx, total_cost));
            }
        }
        let families: Vec<(&'static str, usize)> = best_idx_by_fam
            .into_iter()
            .map(|(k, (i, _))| (k, i))
            .collect();
        family_crossovers.reserve(families.len() * families.len() / 2);
        for i in 0..families.len() {
            for j in (i + 1)..families.len() {
                let (fam_a, idx_a) = families[i];
                let (fam_b, idx_b) = families[j];
                let x_idx = xovers.get_or_compute(idx_a, idx_b, validated_candidates, false)?;
                family_crossovers.push((fam_a, fam_b, x_idx));
            }
        }
    }

    Ok(ComputedJointBlockCore {
        prepared,
        eth_redeemed_wei,
        precomps,
        xovers,
        primary_dec,
        stress_decs,
        family_crossovers,
    })
}

struct WinningQuoteSummary<'a> {
    direct_best_pool_id: Option<&'a str>,
    direct_best_eth_in_wei: Option<U256>,
    direct_pools_quoted: usize,
    two_hop_probe_eth_in_wei: Option<U256>,
    two_hop_probe_wsteth_wei: Option<U256>,
    two_hop_rungs_quoted: usize,
    eth_redeemed_wei: U256,
}

fn extract_winning_quote_summary<'a>(
    prepared: &'a PreparedJointBlock,
    eth_redeemed_wei: U256,
) -> Result<WinningQuoteSummary<'a>, RethJointBlockError> {
    let mut direct_pools_quoted: usize = 0;
    let mut best_direct: Option<(&'a str, U256)> = None;
    for dq in &prepared.direct_quotes {
        if dq.status == "quoted"
            && let Some(eth_in) = dq.eth_in_wei
        {
            direct_pools_quoted += 1;
            let replace = match best_direct {
                None => true,
                Some((best_pid, best_eth)) => (eth_in, dq.pool_id.as_str()) < (best_eth, best_pid),
            };
            if replace {
                best_direct = Some((dq.pool_id.as_str(), eth_in));
            }
        }
    }

    let mut two_hop_rungs_quoted: usize = 0;
    let mut probe_eth_in: Option<U256> = None;
    let mut probe_wsteth: Option<U256> = None;
    let mut found_probe = false;
    for row in &prepared.wsteth_resp.results {
        if row.status == "quoted" {
            two_hop_rungs_quoted += 1;
        }
        if !found_probe && row.reth_out_wei == prepared.probe_size_reth_wei {
            found_probe = true;
            probe_eth_in = row.eth_in_wei;
            probe_wsteth = row.wsteth_intermediate_wei;
        }
    }
    if !found_probe {
        return Err(RethJointBlockError::InvalidInput(format!(
            "wsteth_two_hop.reth_out_sizes_wei missing probe_size_reth_wei {}",
            prepared.probe_size_reth_wei
        )));
    }

    Ok(WinningQuoteSummary {
        direct_best_pool_id: best_direct.map(|(pid, _)| pid),
        direct_best_eth_in_wei: best_direct.map(|(_, eth)| eth),
        direct_pools_quoted,
        two_hop_probe_eth_in_wei: probe_eth_in,
        two_hop_probe_wsteth_wei: probe_wsteth,
        two_hop_rungs_quoted,
        eth_redeemed_wei,
    })
}

fn write_verdict_json(
    out: &mut String,
    core: &ComputedJointBlockCore,
) -> Result<(), RethJointBlockError> {
    let prepared = &core.prepared;
    let wq = extract_winning_quote_summary(prepared, core.eth_redeemed_wei)?;
    let primary_winner = core.primary_dec.ranked.first();
    let has_winner = primary_winner.is_some();

    out.push_str("{\"schema\":\"");
    out.push_str(RETH_JOINT_BLOCK_VERDICT_SCHEMA);
    out.push_str("\",\"chain_id\":");
    push_u64_dec(out, ETHEREUM_MAINNET_CHAIN_ID);
    out.push_str(",\"block_number\":");
    push_u64_dec(out, prepared.block_number);
    out.push_str(",\"base_fee_wei\":");
    push_compact_u256(out, prepared.base_fee_wei);
    out.push_str(",\"probe_size_reth_wei\":");
    push_compact_u256(out, prepared.probe_size_reth_wei);
    out.push_str(",\"decision_sha256\":\"");
    if let Ok(hex) = std::str::from_utf8(&core.primary_dec.decision_sha256) {
        out.push_str(hex);
    }
    out.push_str("\",\"has_winner\":");
    push_json_bool(out, has_winner);
    out.push_str(",\"winner\":");
    match primary_winner {
        None => out.push_str("null"),
        Some(sel) => {
            let cand = &prepared.candidates[sel.cand_idx];
            let pre = &core.precomps[sel.cand_idx];
            let cal = prepared.candidate_lifecycle_calibrated[sel.cand_idx];
            out.push_str("{\"route_family\":");
            push_json_escaped_str(out, cand.route_family.as_str());
            out.push_str(",\"route_id\":");
            push_json_escaped_str(out, &cand.route_id);
            out.push_str(",\"venue\":");
            push_json_escaped_str(out, &cand.venue);
            out.push_str(",\"path_tier\":");
            push_json_escaped_str(out, cand.path_tier.as_str());
            out.push_str(",\"gross_profit_wei\":");
            push_compact_signed_u512(out, pre.gross_spread_wei);
            out.push_str(",\"gas_cost_wei\":");
            push_compact_u512(out, sel.gas_cost_wei);
            out.push_str(",\"expected_net_profit_wei\":");
            push_compact_signed_u512(out, sel.ev_floor_wei);
            out.push_str(",\"max_bid_capacity_wei\":");
            push_compact_u512(out, sel.raw_max_bid_capacity_wei);
            out.push_str(",\"policy_max_bribe_wei\":");
            push_compact_u512(out, sel.policy_max_bribe_wei);
            out.push_str(",\"estimated_gas\":");
            push_u64_dec(out, cand.gas_used);
            out.push_str(",\"is_eligible\":");
            push_json_bool(out, sel.eligible);
            out.push_str(",\"lifecycle_calibrated\":");
            push_json_bool(out, cal);
            out.push('}');
        }
    }

    out.push_str(",\"winning_quote\":{\"direct_best_pool_id\":");
    match wq.direct_best_pool_id {
        Some(pid) => push_json_escaped_str(out, pid),
        None => out.push_str("null"),
    }
    out.push_str(",\"direct_best_eth_in_wei\":");
    push_compact_opt_u256(out, wq.direct_best_eth_in_wei);
    out.push_str(",\"direct_pools_quoted\":");
    push_u64_dec(out, wq.direct_pools_quoted as u64);
    out.push_str(",\"two_hop_probe_eth_in_wei\":");
    push_compact_opt_u256(out, wq.two_hop_probe_eth_in_wei);
    out.push_str(",\"two_hop_probe_wsteth_wei\":");
    push_compact_opt_u256(out, wq.two_hop_probe_wsteth_wei);
    out.push_str(",\"two_hop_rungs_quoted\":");
    push_u64_dec(out, wq.two_hop_rungs_quoted as u64);
    out.push_str(",\"eth_redeemed_wei\":");
    push_compact_u256(out, wq.eth_redeemed_wei);
    out.push_str("},\"stress_verdicts\":[");

    for (idx, sd) in core.stress_decs.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        out.push_str("{\"base_fee_wei\":");
        push_compact_u256(out, sd.base_fee_wei);
        out.push_str(",\"decision_sha256\":\"");
        if let Ok(hex) = std::str::from_utf8(&sd.decision_sha256) {
            out.push_str(hex);
        }
        match sd.ranked.first() {
            None => {
                out.push_str(
                    "\",\"winner_route_family\":null,\"winner_route_id\":null,\
                     \"winner_expected_net_profit_wei\":null,\"winner_policy_max_bribe_wei\":null}",
                );
            }
            Some(sel) => {
                let cand = &prepared.candidates[sel.cand_idx];
                out.push_str("\",\"winner_route_family\":");
                push_json_escaped_str(out, cand.route_family.as_str());
                out.push_str(",\"winner_route_id\":");
                push_json_escaped_str(out, &cand.route_id);
                out.push_str(",\"winner_expected_net_profit_wei\":");
                push_compact_signed_u512(out, sel.ev_floor_wei);
                out.push_str(",\"winner_policy_max_bribe_wei\":");
                push_compact_u512(out, sel.policy_max_bribe_wei);
                out.push('}');
            }
        }
    }

    out.push_str("],\"crossovers\":[");
    for (idx, &(fam_a, fam_b, x_idx)) in core.family_crossovers.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        let xover = &core.xovers.items[x_idx];
        out.push_str("{\"family_a\":");
        push_json_escaped_str(out, fam_a);
        out.push_str(",\"family_b\":");
        push_json_escaped_str(out, fam_b);
        out.push_str(",\"crossover_base_fee_wei\":");
        match xover.crossover_exact_wei {
            None => out.push_str("null"),
            Some(r) => {
                out.push_str("{\"numerator\":");
                push_compact_signed_u512(out, r.numerator);
                out.push_str(",\"denominator\":");
                push_u64_dec(out, r.denominator);
                out.push('}');
            }
        }
        out.push('}');
    }
    out.push_str(
        "],\"execution_eligible\":false,\"release_permitted\":false,\
         \"promotion_evaluated\":false,\"counts_toward_direct_5bps_gate\":false}",
    );
    Ok(())
}

/// Evaluate all three rETH joint-block stages and return a typed [`RethJointBlockVerdict`].
pub fn evaluate_reth_joint_block_verdict(
    req: &RethJointBlockRequest,
) -> Result<RethJointBlockVerdict, RethJointBlockError> {
    let core = compute_reth_joint_block_core(req.clone())?;
    let prepared = &core.prepared;
    let wq = extract_winning_quote_summary(prepared, core.eth_redeemed_wei)?;

    let decision_sha256 = std::str::from_utf8(&core.primary_dec.decision_sha256)
        .map_err(|_| RethJointBlockError::InvalidInput("invalid sha256 utf8".to_owned()))?
        .to_owned();

    let winner = core.primary_dec.ranked.first().map(|sel| {
        let cand = &prepared.candidates[sel.cand_idx];
        let pre = &core.precomps[sel.cand_idx];
        RethJointBlockVerdictWinner {
            route_family: cand.route_family,
            route_id: cand.route_id.clone(),
            venue: cand.venue.clone(),
            path_tier: cand.path_tier,
            gross_profit_wei: pre.gross_spread_wei,
            gas_cost_wei: sel.gas_cost_wei,
            expected_net_profit_wei: sel.ev_floor_wei,
            max_bid_capacity_wei: sel.raw_max_bid_capacity_wei,
            policy_max_bribe_wei: sel.policy_max_bribe_wei,
            estimated_gas: cand.gas_used,
            is_eligible: sel.eligible,
            lifecycle_calibrated: prepared.candidate_lifecycle_calibrated[sel.cand_idx],
        }
    });

    let mut stress_verdicts = Vec::with_capacity(core.stress_decs.len());
    for sd in &core.stress_decs {
        let s_sha = std::str::from_utf8(&sd.decision_sha256)
            .map_err(|_| RethJointBlockError::InvalidInput("invalid sha256 utf8".to_owned()))?
            .to_owned();
        let (wf, wr, wnet, wbribe) = match sd.ranked.first() {
            None => (None, None, None, None),
            Some(sel) => {
                let cand = &prepared.candidates[sel.cand_idx];
                (
                    Some(cand.route_family),
                    Some(cand.route_id.clone()),
                    Some(sel.ev_floor_wei),
                    Some(sel.policy_max_bribe_wei),
                )
            }
        };
        stress_verdicts.push(RethJointBlockStressVerdict {
            base_fee_wei: sd.base_fee_wei,
            decision_sha256: s_sha,
            winner_route_family: wf,
            winner_route_id: wr,
            winner_expected_net_profit_wei: wnet,
            winner_policy_max_bribe_wei: wbribe,
        });
    }

    let mut crossovers = Vec::with_capacity(core.family_crossovers.len());
    for &(fam_a, fam_b, x_idx) in &core.family_crossovers {
        crossovers.push(RethJointBlockCrossoverVerdict {
            family_a: fam_a,
            family_b: fam_b,
            crossover_base_fee_wei: core.xovers.items[x_idx].crossover_exact_wei,
        });
    }

    Ok(RethJointBlockVerdict {
        schema: RETH_JOINT_BLOCK_VERDICT_SCHEMA,
        chain_id: ETHEREUM_MAINNET_CHAIN_ID,
        block_number: prepared.block_number,
        base_fee_wei: prepared.base_fee_wei,
        probe_size_reth_wei: prepared.probe_size_reth_wei,
        decision_sha256,
        has_winner: winner.is_some(),
        winner,
        winning_quote: RethJointBlockWinningQuote {
            direct_best_pool_id: wq.direct_best_pool_id.map(str::to_owned),
            direct_best_eth_in_wei: wq.direct_best_eth_in_wei,
            direct_pools_quoted: wq.direct_pools_quoted,
            two_hop_probe_eth_in_wei: wq.two_hop_probe_eth_in_wei,
            two_hop_probe_wsteth_wei: wq.two_hop_probe_wsteth_wei,
            two_hop_rungs_quoted: wq.two_hop_rungs_quoted,
            eth_redeemed_wei: wq.eth_redeemed_wei,
        },
        stress_verdicts,
        crossovers,
        execution_eligible: false,
        release_permitted: false,
        promotion_evaluated: false,
        counts_toward_direct_5bps_gate: false,
    })
}

/// Evaluate all three rETH joint-block stages from raw request JSON and return ONLY the
/// compact zero-float slim verdict JSON (`oasis.rust-reth-joint-block-verdict.v1`).
pub fn evaluate_reth_joint_block_verdict_json(
    request_json: &str,
) -> Result<String, RethJointBlockError> {
    let req: RethJointBlockRequest = serde_json::from_str(request_json)
        .map_err(|err| RethJointBlockError::InvalidInput(err.to_string()))?;
    let core = compute_reth_joint_block_core(req)?;
    let mut out = String::with_capacity(2_560);
    write_verdict_json(&mut out, &core)?;
    Ok(out)
}

/// FFI wire wrapper emitting `{"ok":true,"result":<slim verdict JSON>}` in one pre-sized buffer.
pub fn evaluate_reth_joint_block_verdict_wire_json(
    request_json: &str,
) -> Result<String, RethJointBlockError> {
    let req: RethJointBlockRequest = serde_json::from_str(request_json)
        .map_err(|err| RethJointBlockError::InvalidInput(err.to_string()))?;
    let core = compute_reth_joint_block_core(req)?;
    let mut out = String::with_capacity(2_600);
    out.push_str("{\"ok\":true,\"result\":");
    write_verdict_json(&mut out, &core)?;
    out.push('}');
    Ok(out)
}

// --------------------------------------------------------------------------- multi-size sweep kernel

struct DirectPoolSweepMeta {
    pool_id: String,
    venue: String,
    route_id: String,
    gas_used: u64,
}

struct SweepEntryInternal {
    size_reth_wei: U256,
    decision_sha256: [u8; 64],
    has_winner: bool,
    winner_route_family: Option<RouteFamily>,
    winner_route_id: Option<String>,
    winner_venue: Option<String>,
    winner_expected_net_profit_wei: Option<SignedU512>,
    winner_max_bid_capacity_wei: Option<U512>,
    winner_policy_max_bribe_wei: Option<U512>,
    winner_estimated_gas: Option<u64>,
    direct_best_eth_in_wei: Option<U256>,
    two_hop_eth_in_wei: Option<U256>,
    eth_redeemed_wei: U256,
    capacity_eligible: bool,
}

struct ComputedSizeSweep {
    block_number: u64,
    base_fee_wei: U256,
    eligible_sizes_count: usize,
    best_idx: Option<usize>,
    capacity_bounded: bool,
    max_collateral_eth_wei: Option<U256>,
    max_burnable_reth_wei: Option<U256>,
    sizes_filtered_by_capacity: usize,
    unbounded_best_idx: Option<usize>,
    unbounded_would_exceed_capacity: bool,
    results: Vec<SweepEntryInternal>,
}

/// Deterministic global optimal comparator across eligible sweep entries:
/// 1. Higher `winner_expected_net_profit_wei` (strict `SignedU512`)
/// 2. Higher `winner_max_bid_capacity_wei` (strict `U512`)
/// 3. Smaller `size_reth_wei` (strict `U256`)
/// 4. Lexicographically smaller `winner_route_id`
fn is_better_sweep_winner(cand: &SweepEntryInternal, cur_best: &SweepEntryInternal) -> bool {
    let (Some(c_net), Some(c_cap), Some(c_rid), Some(b_net), Some(b_cap), Some(b_rid)) = (
        cand.winner_expected_net_profit_wei,
        cand.winner_max_bid_capacity_wei,
        cand.winner_route_id.as_deref(),
        cur_best.winner_expected_net_profit_wei,
        cur_best.winner_max_bid_capacity_wei,
        cur_best.winner_route_id.as_deref(),
    ) else {
        return false;
    };
    match c_net.cmp(&b_net) {
        Ordering::Greater => true,
        Ordering::Less => false,
        Ordering::Equal => match c_cap.cmp(&b_cap) {
            Ordering::Greater => true,
            Ordering::Less => false,
            Ordering::Equal => match cand.size_reth_wei.cmp(&cur_best.size_reth_wei) {
                Ordering::Less => true,
                Ordering::Greater => false,
                Ordering::Equal => c_rid < b_rid,
            },
        },
    }
}

#[inline]
fn u256_to_valid_sweep_size_u128(size: U256) -> Option<u128> {
    if size.0[2] != 0 || size.0[3] != 0 {
        return None;
    }
    let val = u128::from(size.0[0]) | (u128::from(size.0[1]) << 64);
    if val == 0 || val >= (1u128 << 127) {
        return None;
    }
    Some(val)
}

#[inline]
const fn is_valid_sweep_size_u128(size: u128) -> bool {
    size > 0 && size < (1u128 << 127)
}

fn validate_direct_pools_sweep_meta(
    direct_pools: &[ClDepthPoolInput],
) -> Result<Vec<DirectPoolSweepMeta>, RethJointBlockError> {
    if direct_pools.len() > MAX_DIRECT_POOLS {
        return Err(RethJointBlockError::InvalidInput(format!(
            "direct_pools count ({}) exceeds limit ({MAX_DIRECT_POOLS})",
            direct_pools.len()
        )));
    }
    let mut direct_meta: Vec<DirectPoolSweepMeta> = Vec::with_capacity(direct_pools.len());
    for (idx, pool) in direct_pools.iter().enumerate() {
        let venue = validate_nonempty_str(&pool.venue, &format!("direct_pools[{idx}].venue"))?;
        if venue != pool.venue {
            return Err(RethJointBlockError::InvalidInput(format!(
                "direct_pools[{idx}].venue must not have leading/trailing whitespace"
            )));
        }
        if venue.chars().any(|c| (c as u32) < 32) {
            return Err(RethJointBlockError::RethArbiter(
                RethArbiterError::InvalidInput(format!(
                    "direct_pools[{idx}].venue must not contain control characters"
                )),
            ));
        }
        let raw_pid = pool.pool_id.as_deref().ok_or_else(|| {
            RethJointBlockError::InvalidInput(format!(
                "direct_pools[{idx}].pool_id is required for joint block evaluation"
            ))
        })?;
        let pool_id = validate_hash32(raw_pid, &format!("direct_pools[{idx}].pool_id"))?;
        validate_direct_pool_protocol(pool.protocol.as_deref(), idx)?;

        if direct_meta.iter().any(|m| m.pool_id == pool_id) {
            return Err(RethJointBlockError::InvalidInput(format!(
                "duplicate direct_pools pool_id {pool_id:?}"
            )));
        }
        if direct_meta.iter().any(|m| m.venue == venue) {
            return Err(RethJointBlockError::InvalidInput(format!(
                "duplicate direct_pools venue {venue:?}"
            )));
        }
        let gas_used = if pool_id == EKUBO_ETH_RETH_POOL_ID {
            DEFAULT_DIRECT_EKUBO_GAS
        } else {
            DEFAULT_DIRECT_UNIV4_GAS
        };
        let mut route_id = String::with_capacity(14 + venue.len());
        route_id.push_str("direct_single:");
        route_id.push_str(&venue);
        direct_meta.push(DirectPoolSweepMeta {
            pool_id,
            venue,
            route_id,
            gas_used,
        });
    }
    Ok(direct_meta)
}

fn format_sweep_decision_meta_fragments(
    norm_hash: &str,
    block_number: u64,
    clean_epoch: &str,
    exchange_rate_wad: U256,
    inventory_reth_wei: U256,
    max_bribe_share_bps: u32,
    min_net_profit_wei: U256,
) -> (String, String, String) {
    let mut meta_block_head = String::with_capacity(192);
    meta_block_head.push_str(",\"block_hash\":");
    push_json_escaped_str(&mut meta_block_head, norm_hash);
    meta_block_head.push_str(",\"block_number\":");
    push_u64_dec(&mut meta_block_head, block_number);
    meta_block_head.push_str(",\"collateral_epoch_id\":");
    push_json_escaped_str(&mut meta_block_head, clean_epoch);
    meta_block_head.push_str(",\"counts_toward_direct_5bps_gate\":false,\"eth_redeemed_wei\":");

    let mut meta_rate_tail = String::with_capacity(96);
    meta_rate_tail.push_str(",\"exchange_rate_wad\":");
    push_u256_dec(&mut meta_rate_tail, exchange_rate_wad);
    meta_rate_tail.push_str(",\"execution_eligible\":false,\"has_eligible_route\":");

    let mut meta_mid = String::with_capacity(160);
    meta_mid.push_str(",\"inventory_reth_wei\":");
    push_u256_dec(&mut meta_mid, inventory_reth_wei);
    meta_mid.push_str(",\"max_bribe_share_bps\":");
    push_u64_dec(&mut meta_mid, u64::from(max_bribe_share_bps));
    meta_mid.push_str(",\"min_net_profit_wei\":");
    push_u256_dec(&mut meta_mid, min_net_profit_wei);
    meta_mid.push_str(",\"promotion_evaluated\":false,\"ranked_eligible\":[");

    (meta_block_head, meta_rate_tail, meta_mid)
}

#[allow(clippy::too_many_arguments)]
fn compute_reth_joint_block_size_sweep_parts(
    block_number: u64,
    block_hash: &str,
    collateral_epoch_id: &str,
    sweep_sizes_reth_wei: &[StrictU256],
    exchange_rate_wad: U256,
    base_fee_wei: U256,
    inventory_reth_wei: U256,
    inventory_refill_cost_bps: u32,
    min_net_profit_wei: U256,
    max_bribe_share_bps: u32,
    direct_pools: &[ClDepthPoolInput],
    wsteth_two_hop: WstethTwoHopSweepInput,
    pool_lifecycle_adjustments: Option<&BTreeMap<String, PoolLifecycleAdjustment>>,
    max_collateral_eth_wei: Option<U256>,
) -> Result<ComputedSizeSweep, RethJointBlockError> {
    let norm_hash = validate_hash32(block_hash, "block_hash")?;
    let clean_epoch = validate_nonempty_str(collateral_epoch_id, "collateral_epoch_id")?;
    if clean_epoch.chars().any(|c| (c as u32) < 32) {
        return Err(RethJointBlockError::RethArbiter(
            RethArbiterError::InvalidInput(
                "collateral_epoch_id must not contain control characters".to_owned(),
            ),
        ));
    }

    if sweep_sizes_reth_wei.is_empty() || sweep_sizes_reth_wei.len() > MAX_SWEEP_SIZES {
        return Err(RethJointBlockError::InvalidInput(format!(
            "sweep_sizes_reth_wei must contain 1..={MAX_SWEEP_SIZES} sizes, got {}",
            sweep_sizes_reth_wei.len()
        )));
    }
    let mut sorted_sizes: Vec<U256> = Vec::with_capacity(sweep_sizes_reth_wei.len());
    for (idx, item) in sweep_sizes_reth_wei.iter().enumerate() {
        let size = item.0;
        if size.is_zero() || size >= INT128_BOUND_U256 {
            return Err(RethJointBlockError::InvalidInput(format!(
                "sweep_sizes_reth_wei[{idx}] must be in 1..2^127"
            )));
        }
        sorted_sizes.push(size);
    }
    sorted_sizes.sort();
    for pair in sorted_sizes.windows(2) {
        if pair[0] == pair[1] {
            return Err(RethJointBlockError::InvalidInput(format!(
                "duplicate size in sweep_sizes_reth_wei: {}",
                pair[0]
            )));
        }
    }

    if wsteth_two_hop.reth_out_sizes_wei.len() > MAX_SWEEP_SIZES {
        return Err(RethJointBlockError::InvalidInput(format!(
            "wsteth_two_hop.reth_out_sizes_wei count ({}) exceeds limit ({MAX_SWEEP_SIZES})",
            wsteth_two_hop.reth_out_sizes_wei.len()
        )));
    }
    for (idx, item) in wsteth_two_hop.reth_out_sizes_wei.iter().enumerate() {
        if item.0.is_zero() || item.0 >= INT128_BOUND_U256 {
            return Err(RethJointBlockError::InvalidInput(format!(
                "wsteth_two_hop.reth_out_sizes_wei[{idx}] must be in 1..2^127"
            )));
        }
    }

    if exchange_rate_wad.is_zero() {
        return Err(RethJointBlockError::InvalidInput(
            "exchange_rate_wad must be >= 1".to_owned(),
        ));
    }
    let capacity_bounded = max_collateral_eth_wei.is_some();
    let max_burnable_reth_wei = match max_collateral_eth_wei {
        None => None,
        Some(cap_eth) => Some(
            mul_div_down(cap_eth, WAD_U256, exchange_rate_wad)
                .ok_or(RethJointBlockError::Overflow("max_burnable_reth_wei"))?,
        ),
    };
    if inventory_refill_cost_bps > BPS_DENOM {
        return Err(RethJointBlockError::InvalidInput(format!(
            "inventory_refill_cost_bps must be <= {BPS_DENOM}, got {inventory_refill_cost_bps}"
        )));
    }
    if max_bribe_share_bps > BPS_DENOM {
        return Err(RethJointBlockError::InvalidInput(format!(
            "max_bribe_share_bps must be <= {BPS_DENOM}, got {max_bribe_share_bps}"
        )));
    }
    if direct_pools.len() > MAX_DIRECT_POOLS {
        return Err(RethJointBlockError::InvalidInput(format!(
            "direct_pools count ({}) exceeds limit ({MAX_DIRECT_POOLS})",
            direct_pools.len()
        )));
    }
    if let Some(wst_rate) = wsteth_two_hop.exchange_rate_wad
        && wst_rate != exchange_rate_wad
    {
        return Err(RethJointBlockError::InvalidInput(format!(
            "wsteth_two_hop.exchange_rate_wad ({wst_rate}) disagrees with block exchange_rate_wad ({exchange_rate_wad})"
        )));
    }
    if let Some(adjustments) = pool_lifecycle_adjustments {
        validate_lifecycle_adjustments(adjustments)?;
    }

    // Pre-validate direct pool metadata ONCE across all sweep sizes.
    let direct_meta = validate_direct_pools_sweep_meta(direct_pools)?;

    // Stage 2 (ONCE): Evaluate the full multi-tick wstETH 2-hop ladder on sorted sweep sizes.
    let wsteth_req = WstethTwoHopRequest {
        ekubo_pool: wsteth_two_hop.ekubo_pool,
        v4_pools: wsteth_two_hop.v4_pools,
        reth_out_sizes_wei: sorted_sizes.clone(),
        ekubo_ticks: wsteth_two_hop.ekubo_ticks,
        v4_ticks_by_pool: wsteth_two_hop.v4_ticks_by_pool,
        max_ticks: wsteth_two_hop.max_ticks,
        exchange_rate_wad: wsteth_two_hop.exchange_rate_wad,
        gas_used: wsteth_two_hop.gas_used,
        base_fee_wei: wsteth_two_hop.base_fee_wei,
        atomic_gas_used: wsteth_two_hop.atomic_gas_used,
        competitor_gas_used: wsteth_two_hop.competitor_gas_used,
        compact_wire: false,
    };
    let wsteth_resp = evaluate_wsteth_two_hop(&wsteth_req)?;
    if wsteth_resp.results.len() != sorted_sizes.len() {
        return Err(RethJointBlockError::InvalidInput(format!(
            "wsteth_two_hop returned {} rows for {} sweep sizes",
            wsteth_resp.results.len(),
            sorted_sizes.len()
        )));
    }

    // Pre-format block-invariant canonical decision_sha256 fragments ONCE.
    let (meta_block_head, meta_rate_tail, meta_mid) = format_sweep_decision_meta_fragments(
        &norm_hash,
        block_number,
        &clean_epoch,
        exchange_rate_wad,
        inventory_reth_wei,
        max_bribe_share_bps,
        min_net_profit_wei,
    );

    let max_cands = direct_meta.len() + 3;
    let mut candidates: Vec<RethBurnRouteCandidate> = Vec::with_capacity(max_cands);
    let mut precomps_pool: Vec<CandPrecomp> = Vec::with_capacity(max_cands);
    let mut xovers = XoverTab::with_capacity(1);
    let mut eth_tail = String::with_capacity(64);
    let mut meta_prefix = String::with_capacity(meta_block_head.len() + meta_rate_tail.len() + 48);
    let mut meta_tail = String::with_capacity(96);
    let mut sha_buf = String::with_capacity(12_288);

    let mut results: Vec<SweepEntryInternal> = Vec::with_capacity(sorted_sizes.len());
    let mut eligible_sizes_count: usize = 0;
    let mut sizes_filtered_by_capacity: usize = 0;
    let mut best_idx: Option<usize> = None;
    let mut unbounded_best_idx: Option<usize> = None;

    for (&size_q, wst_row) in sorted_sizes.iter().zip(wsteth_resp.results.iter()) {
        if wst_row.reth_out_wei != size_q {
            return Err(RethJointBlockError::InvalidInput(format!(
                "wsteth_two_hop row size {} disagrees with sweep size {size_q}",
                wst_row.reth_out_wei
            )));
        }

        candidates.clear();

        // Stage 1 per size: quote every direct ETH/rETH pool at size_q.
        let mut direct_best_eth_in_wei: Option<U256> = None;
        for (idx, (pool, meta)) in direct_pools.iter().zip(direct_meta.iter()).enumerate() {
            let quoted = quote_pool_exact_out_eth_for_reth(pool, size_q, Some(exchange_rate_wad))?;
            match quoted {
                None => {}
                Some(q) if q.executable_in_active_tick && !q.crosses_active_tick => {
                    let eth_in = q.eth_in_wei.ok_or_else(|| {
                        RethJointBlockError::InvalidInput(format!(
                            "direct_pools[{idx}] executable quote missing eth_in_wei"
                        ))
                    })?;
                    if eth_in.is_zero() {
                        return Err(RethJointBlockError::InvalidInput(format!(
                            "direct_pools[{idx}] executable quote eth_in_wei must be >= 1"
                        )));
                    }
                    if direct_best_eth_in_wei.is_none_or(|cur| eth_in < cur) {
                        direct_best_eth_in_wei = Some(eth_in);
                    }
                    candidates.push(RethBurnRouteCandidate {
                        route_id: meta.route_id.clone(),
                        route_family: RouteFamily::DirectSingle,
                        path_tier: PathTier::Fast,
                        venue: meta.venue.clone(),
                        pool_ids: vec![meta.pool_id.clone()],
                        reth_burn_wei: size_q,
                        eth_in_wei: eth_in,
                        gas_used: meta.gas_used,
                        bribe_wei: U256::ZERO,
                        extra_cost_wei: U256::ZERO,
                        opportunity_cost_wei: U256::ZERO,
                        win_prob_bps: BPS_DENOM,
                        revert_prob_bps: 0,
                        revert_gas_used: 0,
                        effective_revert_gas_used: 0,
                        requires_inventory_reth_wei: U256::ZERO,
                    });
                }
                Some(q) if !q.executable_in_active_tick && q.crosses_active_tick => {
                    if q.eth_in_wei.is_some() {
                        return Err(RethJointBlockError::InvalidInput(format!(
                            "direct_pools[{idx}] crossing quote must have eth_in_wei=None"
                        )));
                    }
                }
                Some(_) => {
                    return Err(RethJointBlockError::InvalidInput(format!(
                        "direct_pools[{idx}] produced inconsistent active-tick quote flags"
                    )));
                }
            }
        }

        // Stage 2 per size: attach canonical wstETH 2-hop candidates from the single batched eval.
        let two_hop_eth_in_wei = wst_row.eth_in_wei;
        for row in wst_row.pool_quotes.values() {
            if row.status != "quoted" {
                continue;
            }
            let Some(eth_in_wei) = row.eth_in_wei else {
                continue;
            };
            if eth_in_wei.is_zero() {
                return Err(RethJointBlockError::RethArbiter(
                    RethArbiterError::InvalidInput("eth_in_wei must be >= 1".to_owned()),
                ));
            }
            let leg1_pid = row.leg1_pool_id.to_owned();
            let leg2_pid = row.leg2_pool_id.to_owned();
            let prefix = leg2_pid.get(..10).ok_or_else(|| {
                RethJointBlockError::InvalidInput("leg2_pool_id shorter than 10 chars".to_owned())
            })?;
            let mut route_id = String::with_capacity(15 + prefix.len());
            route_id.push_str("wsteth_two_hop:");
            route_id.push_str(prefix);
            candidates.push(RethBurnRouteCandidate {
                route_id: route_id.clone(),
                route_family: RouteFamily::WstethTwoHop,
                path_tier: PathTier::Slow,
                venue: route_id,
                pool_ids: vec![leg1_pid, leg2_pid],
                reth_burn_wei: size_q,
                eth_in_wei,
                gas_used: DEFAULT_WSTETH_TWO_HOP_GAS,
                bribe_wei: U256::ZERO,
                extra_cost_wei: U256::ZERO,
                opportunity_cost_wei: U256::ZERO,
                win_prob_bps: BPS_DENOM,
                revert_prob_bps: 0,
                revert_gas_used: 0,
                effective_revert_gas_used: 0,
                requires_inventory_reth_wei: U256::ZERO,
            });
        }

        // Stage 3a per size: attach light_inventory candidate when inventory_reth_wei >= size_q.
        if inventory_reth_wei >= size_q
            && let Some(best_dex_eth_in_wei) = candidates.iter().map(|c| c.eth_in_wei).min()
        {
            let refill_cost_wei = if inventory_refill_cost_bps == 0 {
                U256::ZERO
            } else {
                mul_div_up(
                    best_dex_eth_in_wei,
                    U256::from_u64(u64::from(inventory_refill_cost_bps)),
                    U256::from_u64(BPS_DENOM_U64),
                )
                .ok_or(RethJointBlockError::Overflow("inventory_refill_cost_wei"))?
            };
            candidates.push(RethBurnRouteCandidate {
                route_id: "light_inventory".to_owned(),
                route_family: RouteFamily::LightInventory,
                path_tier: PathTier::Fast,
                venue: "light_inventory".to_owned(),
                pool_ids: Vec::new(),
                reth_burn_wei: size_q,
                eth_in_wei: best_dex_eth_in_wei,
                gas_used: DEFAULT_LIGHT_INVENTORY_GAS,
                bribe_wei: U256::ZERO,
                extra_cost_wei: refill_cost_wei,
                opportunity_cost_wei: U256::ZERO,
                win_prob_bps: BPS_DENOM,
                revert_prob_bps: 0,
                revert_gas_used: 0,
                effective_revert_gas_used: 0,
                requires_inventory_reth_wei: size_q,
            });
        }

        // Stage 3b per size: apply optional pool_lifecycle_adjustments identically to core.
        if let Some(adjustments) = pool_lifecycle_adjustments {
            for cand in &mut candidates {
                let key = lifecycle_pool_key_for_candidate(cand);
                if let Some(adj) = adjustments.get(key) {
                    cand.win_prob_bps = adj.win_prob_bps;
                    cand.revert_prob_bps = adj.revert_prob_bps;
                    if let Some(rg) = adj.revert_gas_used {
                        cand.revert_gas_used = rg;
                    }
                    if let Some(oc) = adj.opportunity_cost_wei {
                        cand.opportunity_cost_wei = oc;
                    }
                    cand.effective_revert_gas_used =
                        if cand.revert_prob_bps > 0 && cand.revert_gas_used == 0 {
                            cand.gas_used
                        } else {
                            cand.revert_gas_used
                        };
                }
            }
        }

        // Stage 3c per size: canonical arbitration + exact decision_sha256 seal.
        let eth_redeemed_wei = mul_div_down(size_q, exchange_rate_wad, WAD_U256)
            .ok_or(RethJointBlockError::Overflow("eth_redeemed_wei"))?;
        let capacity_eligible =
            max_collateral_eth_wei.is_none_or(|cap_eth| eth_redeemed_wei <= cap_eth);
        for (idx, c) in candidates.iter().enumerate() {
            if let Some(slot) = precomps_pool.get_mut(idx) {
                slot.refill(c, eth_redeemed_wei, inventory_reth_wei)?;
            } else {
                precomps_pool.push(CandPrecomp::build(c, eth_redeemed_wei, inventory_reth_wei)?);
            }
        }
        let precomps = &precomps_pool[..candidates.len()];

        eth_tail.clear();
        eth_tail.push_str(",\"eth_redeemed_wei\":");
        push_u256_dec(&mut eth_tail, eth_redeemed_wei);
        eth_tail.push_str(",\"ev_exact\":{\"denominator\":");

        meta_prefix.clear();
        meta_prefix.push_str(&meta_block_head);
        push_u256_dec(&mut meta_prefix, eth_redeemed_wei);
        meta_prefix.push_str(&meta_rate_tail);

        meta_tail.clear();
        meta_tail.push_str("],\"release_permitted\":false,\"reth_burn_wei\":");
        push_u256_dec(&mut meta_tail, size_q);
        meta_tail.push_str(",\"runner_up_crossover\":");

        xovers.clear();
        let dec = arbitrate_joint_compact_decision(
            base_fee_wei,
            min_net_profit_wei,
            max_bribe_share_bps,
            &candidates,
            precomps,
            &eth_tail,
            &meta_prefix,
            &meta_mid,
            &meta_tail,
            &mut xovers,
            &mut sha_buf,
        )?;

        let entry = match dec.ranked.first() {
            None => SweepEntryInternal {
                size_reth_wei: size_q,
                decision_sha256: dec.decision_sha256,
                has_winner: false,
                winner_route_family: None,
                winner_route_id: None,
                winner_venue: None,
                winner_expected_net_profit_wei: None,
                winner_max_bid_capacity_wei: None,
                winner_policy_max_bribe_wei: None,
                winner_estimated_gas: None,
                direct_best_eth_in_wei,
                two_hop_eth_in_wei,
                eth_redeemed_wei,
                capacity_eligible,
            },
            Some(sel) => {
                let cand = &candidates[sel.cand_idx];
                SweepEntryInternal {
                    size_reth_wei: size_q,
                    decision_sha256: dec.decision_sha256,
                    has_winner: true,
                    winner_route_family: Some(cand.route_family),
                    winner_route_id: Some(cand.route_id.clone()),
                    winner_venue: Some(cand.venue.clone()),
                    winner_expected_net_profit_wei: Some(sel.ev_floor_wei),
                    winner_max_bid_capacity_wei: Some(sel.raw_max_bid_capacity_wei),
                    winner_policy_max_bribe_wei: Some(sel.policy_max_bribe_wei),
                    winner_estimated_gas: Some(cand.gas_used),
                    direct_best_eth_in_wei,
                    two_hop_eth_in_wei,
                    eth_redeemed_wei,
                    capacity_eligible,
                }
            }
        };

        let cur_idx = results.len();
        if !entry.capacity_eligible {
            sizes_filtered_by_capacity += 1;
        }
        if entry.has_winner {
            let replace_unbounded = match unbounded_best_idx {
                None => true,
                Some(ub_idx) => is_better_sweep_winner(&entry, &results[ub_idx]),
            };
            if replace_unbounded {
                unbounded_best_idx = Some(cur_idx);
            }
            if entry.capacity_eligible {
                eligible_sizes_count += 1;
                let replace = match best_idx {
                    None => true,
                    Some(b_idx) => is_better_sweep_winner(&entry, &results[b_idx]),
                };
                if replace {
                    best_idx = Some(cur_idx);
                }
            }
        }
        results.push(entry);
    }

    let unbounded_would_exceed_capacity = match (max_collateral_eth_wei, unbounded_best_idx) {
        (Some(cap_eth), Some(ub_idx)) => results[ub_idx].eth_redeemed_wei > cap_eth,
        _ => false,
    };

    Ok(ComputedSizeSweep {
        block_number,
        base_fee_wei,
        eligible_sizes_count,
        best_idx,
        capacity_bounded,
        max_collateral_eth_wei,
        max_burnable_reth_wei,
        sizes_filtered_by_capacity,
        unbounded_best_idx,
        unbounded_would_exceed_capacity,
        results,
    })
}

fn compute_reth_joint_block_size_sweep(
    req: RethJointBlockSizeSweepRequest,
) -> Result<ComputedSizeSweep, RethJointBlockError> {
    compute_reth_joint_block_size_sweep_parts(
        req.block_number,
        &req.block_hash,
        &req.collateral_epoch_id,
        &req.sweep_sizes_reth_wei,
        req.exchange_rate_wad,
        req.base_fee_wei,
        req.inventory_reth_wei,
        req.inventory_refill_cost_bps,
        req.min_net_profit_wei,
        req.max_bribe_share_bps,
        &req.direct_pools,
        req.wsteth_two_hop,
        req.pool_lifecycle_adjustments.as_ref(),
        req.max_collateral_eth_wei,
    )
}

fn sweep_internal_to_response(
    sweep: ComputedSizeSweep,
) -> Result<RethJointBlockSizeSweepResponse, RethJointBlockError> {
    let mut results = Vec::with_capacity(sweep.results.len());
    for row in sweep.results {
        let decision_sha256 = std::str::from_utf8(&row.decision_sha256)
            .map_err(|_| RethJointBlockError::InvalidInput("invalid sha256 utf8".to_owned()))?
            .to_owned();
        results.push(RethJointBlockSizeSweepEntry {
            size_reth_wei: row.size_reth_wei,
            decision_sha256,
            has_winner: row.has_winner,
            winner_route_family: row.winner_route_family,
            winner_route_id: row.winner_route_id,
            winner_venue: row.winner_venue,
            winner_expected_net_profit_wei: row.winner_expected_net_profit_wei,
            winner_max_bid_capacity_wei: row.winner_max_bid_capacity_wei,
            winner_policy_max_bribe_wei: row.winner_policy_max_bribe_wei,
            winner_estimated_gas: row.winner_estimated_gas,
            direct_best_eth_in_wei: row.direct_best_eth_in_wei,
            two_hop_eth_in_wei: row.two_hop_eth_in_wei,
            eth_redeemed_wei: row.eth_redeemed_wei,
            capacity_eligible: row.capacity_eligible,
        });
    }
    let best = sweep.best_idx.map(|i| &results[i]);
    let unbounded_best = sweep.unbounded_best_idx.map(|i| &results[i]);
    let sizes_evaluated = results.len();
    Ok(RethJointBlockSizeSweepResponse {
        schema: RETH_JOINT_BLOCK_SIZE_SWEEP_SCHEMA,
        chain_id: ETHEREUM_MAINNET_CHAIN_ID,
        block_number: sweep.block_number,
        base_fee_wei: sweep.base_fee_wei,
        sizes_evaluated,
        eligible_sizes_count: sweep.eligible_sizes_count,
        has_optimal: best.is_some(),
        best_size_reth_wei: best.map(|b| b.size_reth_wei),
        best_decision_sha256: best.map(|b| b.decision_sha256.clone()),
        best_route_family: best.and_then(|b| b.winner_route_family),
        best_route_id: best.and_then(|b| b.winner_route_id.clone()),
        best_expected_net_profit_wei: best.and_then(|b| b.winner_expected_net_profit_wei),
        best_policy_max_bribe_wei: best.and_then(|b| b.winner_policy_max_bribe_wei),
        capacity_bounded: sweep.capacity_bounded,
        max_collateral_eth_wei: sweep.max_collateral_eth_wei,
        max_burnable_reth_wei: sweep.max_burnable_reth_wei,
        sizes_filtered_by_capacity: sweep.sizes_filtered_by_capacity,
        unbounded_best_size_reth_wei: unbounded_best.map(|b| b.size_reth_wei),
        unbounded_best_expected_net_profit_wei: unbounded_best
            .and_then(|b| b.winner_expected_net_profit_wei),
        unbounded_would_exceed_capacity: sweep.unbounded_would_exceed_capacity,
        results,
        execution_eligible: false,
        release_permitted: false,
        promotion_evaluated: false,
        counts_toward_direct_5bps_gate: false,
    })
}

// --------------------------------------------------------------------------- pre-parsed size-cached sweep

#[inline]
fn u512_ceil_div_exact(num: U512, den: U512) -> Option<U512> {
    let (q, r) = div_rem_u512(num, den)?;
    if r.is_zero() {
        Some(q)
    } else {
        q.checked_add(U512::ONE)
    }
}

fn parse_direct_hash32_bytes(raw: &str, label: &str) -> Result<[u8; 32], ClDepthError> {
    let hex_part = raw.strip_prefix("0x").ok_or_else(|| {
        ClDepthError::InvalidInput(format!("{label} must be a 32-byte 0x hex string"))
    })?;
    if hex_part.len() != 64 || !hex_part.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(ClDepthError::InvalidInput(format!(
            "{label} must be a 32-byte 0x hex string"
        )));
    }
    let mut bytes = [0u8; 32];
    hex::decode_to_slice(hex_part, &mut bytes).map_err(|_| {
        ClDepthError::InvalidInput(format!("{label} must be a 32-byte 0x hex string"))
    })?;
    Ok(bytes)
}

#[derive(Clone, Copy)]
struct PreparedDirectPool {
    orientation: Orientation,
    liquidity: u128,
    sqrt_price: U256,
    q_scale: U256,
    q_sq_shift: u32,
    fee_denom: u128,
    fee_complement: u128,
    max_in_tick: U256,
    /// Precomputed for `Orientation::RethWeth` (`liq << q_shift` and `liq_q * sqrt_price`).
    reth_weth_liq_q: U256,
    reth_weth_next_num: U512,
}

impl PreparedDirectPool {
    /// Pre-validate and precompute all size-invariant pool constants (`max_in_tick`, decoded
    /// Ekubo state word, tick boundary sqrt price, Uniswap v4 effective swap fee) ONCE per block,
    /// returning `Ok(None)` for unusable or zero-liquidity pools and preserving 100% bit-exact
    /// 0-wei parity with [`quote_pool_exact_out_eth_for_reth`].
    fn prepare(
        pool: &ClDepthPoolInput,
        pool_id_norm: &str,
    ) -> Result<Option<Self>, RethJointBlockError> {
        let decoded_ekubo_word = match pool.ekubo_state_word_hex.as_deref() {
            Some(word_hex) => {
                let word_bytes = parse_direct_hash32_bytes(word_hex, "pool.ekubo_state_word_hex")?;
                let fee = pool.fee_u64.unwrap_or(EKUBO_ETH_RETH_FEE_U64);
                Some(decode_ekubo_pool_state_word(
                    &word_bytes,
                    pool_id_norm,
                    fee,
                )?)
            }
            None => None,
        };

        if !pool.usable {
            return Ok(None);
        }
        if pool.venue.is_empty() {
            return Err(ClDepthError::InvalidInput(String::from(
                "pool.venue must be a non-empty string",
            ))
            .into());
        }

        let liq = match (pool.liquidity, decoded_ekubo_word.as_ref()) {
            (Some(explicit), Some(decoded)) => {
                if explicit != decoded.liquidity {
                    return Err(ClDepthError::InvalidInput(String::from(
                        "pool.liquidity disagrees with ekubo_state_word_hex",
                    ))
                    .into());
                }
                explicit
            }
            (Some(explicit), None) => explicit,
            (None, Some(decoded)) => decoded.liquidity,
            (None, None) => {
                return Err(ClDepthError::InvalidInput(format!(
                    "{}.liquidity is required for usable pool",
                    pool.venue
                ))
                .into());
            }
        };
        if liq == 0 {
            return Ok(None);
        }

        let tick_spacing = match pool
            .tick_spacing
            .or_else(|| default_venue_tick_spacing(&pool.venue))
        {
            Some(ts) if ts >= 1 => ts,
            Some(_) => {
                return Err(ClDepthError::InvalidInput(format!(
                    "{}.tick_spacing must be >= 1",
                    pool.venue
                ))
                .into());
            }
            None => {
                return Err(ClDepthError::InvalidInput(format!(
                    "unknown tick_spacing for venue '{}'",
                    pool.venue
                ))
                .into());
            }
        };

        let orientation = match pool.orientation.as_deref() {
            Some("eth_reth") => Orientation::EthReth,
            Some("reth_weth") => Orientation::RethWeth,
            Some(other) => {
                return Err(ClDepthError::InvalidInput(format!(
                    "invalid orientation '{other}': expected 'eth_reth' or 'reth_weth'"
                ))
                .into());
            }
            None => default_venue_orientation(&pool.venue).ok_or_else(|| {
                ClDepthError::InvalidInput(format!(
                    "invalid orientation for venue '{}'",
                    pool.venue
                ))
            })?,
        };

        let explicit_protocol = match pool.protocol.as_deref() {
            Some("ekubo") => Some(Protocol::Ekubo),
            Some("univ3") => Some(Protocol::Univ3),
            Some("univ4") => Some(Protocol::Univ4),
            Some(other) => {
                return Err(ClDepthError::InvalidInput(format!(
                    "invalid protocol '{other}': expected 'ekubo', 'univ3', or 'univ4'"
                ))
                .into());
            }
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
                    ))
                    .into());
                }
                explicit
            }
            (Some(explicit), None) => explicit,
            (None, Some(decoded)) => decoded.tick,
            (None, None) => {
                return Err(ClDepthError::InvalidInput(format!(
                    "{}.tick is required for usable pool",
                    pool.venue
                ))
                .into());
            }
        };

        let (sqrt_price, fee_num, fee_denom) = if is_ekubo {
            if pool.sqrt_price_x96.is_some() || pool.fee_pips.is_some() {
                return Err(ClDepthError::InvalidInput(format!(
                    "{} cannot mix Ekubo and Uniswap price/fee fields",
                    pool.venue
                ))
                .into());
            }
            if matches!(explicit_protocol, Some(Protocol::Univ3 | Protocol::Univ4)) {
                return Err(ClDepthError::InvalidInput(format!(
                    "{} protocol mismatch for Ekubo pool",
                    pool.venue
                ))
                .into());
            }
            let mut resolved_fixed = decoded_ekubo_word.as_ref().map(|d| d.fixed_sqrt_ratio_x128);
            if let Some(raw_sqrt) = pool.sqrt_ratio_raw {
                let from_raw = ekubo_to_fixed_x128(raw_sqrt)?;
                if let Some(word_fixed) = resolved_fixed
                    && word_fixed != from_raw
                {
                    return Err(ClDepthError::InvalidInput(String::from(
                        "pool.sqrt_ratio_raw disagrees with ekubo_state_word_hex",
                    ))
                    .into());
                }
                resolved_fixed = Some(from_raw);
            }
            let fixed_x128 = match (pool.fixed_sqrt_ratio_x128, resolved_fixed) {
                (Some(explicit), Some(derived)) => {
                    if explicit != derived {
                        return Err(ClDepthError::InvalidInput(String::from(
                            "pool.fixed_sqrt_ratio_x128 disagrees with sqrt_ratio_raw / state word",
                        ))
                        .into());
                    }
                    explicit
                }
                (Some(explicit), None) => explicit,
                (None, Some(derived)) => derived,
                (None, None) => {
                    return Err(ClDepthError::InvalidInput(format!(
                        "{}.fixed_sqrt_ratio_x128 is required",
                        pool.venue
                    ))
                    .into());
                }
            };
            let fee_u64 = pool.fee_u64.ok_or_else(|| {
                ClDepthError::InvalidInput(format!("{}.fee_u64 is required", pool.venue))
            })?;
            (fixed_x128, u128::from(fee_u64), Q64)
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
                ))
                .into());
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
                    ))
                    .into());
                }
                u64::from(swap_fee)
            } else {
                fee_pips
            };
            (sqrt_p, u128::from(effective_fee_pips), FEE_PIPS_DENOMINATOR)
        };

        if fee_num >= fee_denom {
            return Err(
                ClDepthError::InvalidInput(String::from("fee_num must be < fee_denom")).into(),
            );
        }

        let (q_scale, q_shift, q_sq_shift, min_tick, max_tick, max_sqrt_bits) = if is_ekubo {
            (Q128, 128u32, 256u32, EKUBO_MIN_TICK, EKUBO_MAX_TICK, 192u32)
        } else {
            (
                Q96,
                96u32,
                192u32,
                UNISWAP_MIN_TICK,
                UNISWAP_MAX_TICK,
                160u32,
            )
        };

        if !(min_tick..=max_tick).contains(&tick) {
            return Err(ClDepthError::InvalidInput(format!(
                "tick must be in {min_tick}..={max_tick}, got {tick}"
            ))
            .into());
        }
        if sqrt_price.is_zero() || !sqrt_price.fits_bits(max_sqrt_bits) {
            return Err(ClDepthError::InvalidInput(format!(
                "sqrt_price must be in 1..=(2^{max_sqrt_bits} - 1)"
            ))
            .into());
        }

        let fee_complement = fee_denom - fee_num;
        let spacing_i128 = i128::from(tick_spacing);
        let tick_i128 = i128::from(tick);

        let (max_in_tick, reth_weth_liq_q, reth_weth_next_num) = match orientation {
            Orientation::EthReth => {
                let floored = tick_i128.div_euclid(spacing_i128) * spacing_i128;
                let tick_lower = floored.max(i128::from(min_tick)) as i32;
                let sqrt_lower = if is_ekubo {
                    ekubo_tick_to_fixed_sqrt_ratio_x128(tick_lower)
                        .map_err(ClDepthError::InvalidInput)?
                } else {
                    uniswap_tick_to_sqrt_price_x96(tick_lower)
                        .map_err(ClDepthError::InvalidInput)?
                };
                let cap = if sqrt_price <= sqrt_lower {
                    U256::ZERO
                } else {
                    let delta = sqrt_price
                        .checked_sub(sqrt_lower)
                        .ok_or(ClDepthError::Overflow("eth_reth_cap_delta"))?;
                    mul_u256_to_u512(U256::from_u128(liq), delta)
                        .checked_shr(q_shift)
                        .and_then(|v| v.to_u256())
                        .ok_or(ClDepthError::Overflow("eth_reth_cap"))?
                };
                (cap, U256::ZERO, U512::ZERO)
            }
            Orientation::RethWeth => {
                let upper = (tick_i128.div_euclid(spacing_i128) + 1) * spacing_i128;
                let tick_upper = upper.min(i128::from(max_tick)) as i32;
                let sqrt_upper = if is_ekubo {
                    ekubo_tick_to_fixed_sqrt_ratio_x128(tick_upper)
                        .map_err(ClDepthError::InvalidInput)?
                } else {
                    uniswap_tick_to_sqrt_price_x96(tick_upper)
                        .map_err(ClDepthError::InvalidInput)?
                };
                let liq_q = U256::from_u128(liq)
                    .checked_shl(q_shift)
                    .ok_or(ClDepthError::Overflow("reth_weth_cap_liq_q"))?;
                let cap = if sqrt_upper <= sqrt_price {
                    U256::ZERO
                } else {
                    let delta = sqrt_upper
                        .checked_sub(sqrt_price)
                        .ok_or(ClDepthError::Overflow("reth_weth_cap_delta"))?;
                    let cap_num = mul_u256_to_u512(liq_q, delta);
                    let cap_den = mul_u256_to_u512(sqrt_price, sqrt_upper);
                    div_rem_u512(cap_num, cap_den)
                        .map(|(q, _)| q)
                        .ok_or(ClDepthError::DivisionByZero("reth_weth_cap"))?
                        .to_u256()
                        .ok_or(ClDepthError::Overflow("reth_weth_cap_u256"))?
                };
                let next_num = mul_u256_to_u512(liq_q, sqrt_price);
                (cap, liq_q, next_num)
            }
        };

        Ok(Some(Self {
            orientation,
            liquidity: liq,
            sqrt_price,
            q_scale,
            q_sq_shift,
            fee_denom,
            fee_complement,
            max_in_tick,
            reth_weth_liq_q,
            reth_weth_next_num,
        }))
    }

    /// Quote exact-out ETH input in wei for `out_wei` rETH using precomputed active-tick bounds
    /// (returns `Ok(None)` when crossing active tick). Bit-exact with
    /// [`quote_pool_exact_out_eth_for_reth`].
    #[inline]
    fn quote_exact_out_eth_in(&self, out_wei: U256) -> Result<Option<U256>, RethJointBlockError> {
        let p = self;
        if out_wei > p.max_in_tick {
            return Ok(None);
        }

        let eth_in_no_fee = match p.orientation {
            Orientation::EthReth => {
                let delta_num = mul_u256_to_u512(out_wei, p.q_scale);
                let delta_u512 = u512_ceil_div_exact(delta_num, U512::from_u128(p.liquidity))
                    .ok_or(ClDepthError::DivisionByZero("eth_reth_delta_sqrt"))?;
                if delta_u512 >= p.sqrt_price.to_u512() {
                    return Ok(None);
                }
                let delta_sqrt = delta_u512
                    .to_u256()
                    .ok_or(ClDepthError::Overflow("eth_reth_delta_sqrt_u256"))?;
                let next_p = p
                    .sqrt_price
                    .checked_sub(delta_sqrt)
                    .ok_or(ClDepthError::Overflow("eth_reth_sqrt_next"))?;
                let no_fee_num = out_wei
                    .to_u512()
                    .checked_shl(p.q_sq_shift)
                    .ok_or(ClDepthError::Overflow("eth_reth_no_fee_num"))?;
                let no_fee_den = mul_u256_to_u512(p.sqrt_price, next_p);
                u512_ceil_div_exact(no_fee_num, no_fee_den)
                    .ok_or(ClDepthError::DivisionByZero("eth_reth_no_fee"))?
                    .to_u256()
                    .ok_or(ClDepthError::Overflow("eth_reth_no_fee_u256"))?
            }
            Orientation::RethWeth => {
                let out_sqrt = mul_u256_to_u512(out_wei, p.sqrt_price);
                if out_sqrt >= p.reth_weth_liq_q.to_u512() {
                    return Ok(None);
                }
                let denom = p
                    .reth_weth_liq_q
                    .to_u512()
                    .checked_sub(out_sqrt)
                    .ok_or(ClDepthError::Overflow("reth_weth_denom"))?;
                let mut next_p = u512_ceil_div_exact(p.reth_weth_next_num, denom)
                    .ok_or(ClDepthError::DivisionByZero("reth_weth_sqrt_next"))?
                    .to_u256()
                    .ok_or(ClDepthError::Overflow("reth_weth_sqrt_next_u256"))?;
                if next_p <= p.sqrt_price {
                    next_p = p
                        .sqrt_price
                        .checked_add(U256::ONE)
                        .ok_or(ClDepthError::Overflow("reth_weth_sqrt_next_inc"))?;
                }
                let delta_p = next_p
                    .checked_sub(p.sqrt_price)
                    .ok_or(ClDepthError::Overflow("reth_weth_delta_p"))?;
                let no_fee_num = mul_u256_to_u512(U256::from_u128(p.liquidity), delta_p);
                u512_ceil_div_exact(no_fee_num, p.q_scale.to_u512())
                    .ok_or(ClDepthError::DivisionByZero("reth_weth_no_fee"))?
                    .to_u256()
                    .ok_or(ClDepthError::Overflow("reth_weth_no_fee_u256"))?
            }
        };

        let eth_in_wei = mul_div_up(
            eth_in_no_fee,
            U256::from_u128(p.fee_denom),
            U256::from_u128(p.fee_complement),
        )
        .ok_or(ClDepthError::Overflow("eth_in_wei"))?;
        if eth_in_no_fee.is_zero() || eth_in_wei.is_zero() {
            return Err(ClDepthError::InvalidInput(String::from(
                "executable quote must produce positive ETH input and cost",
            ))
            .into());
        }
        Ok(Some(eth_in_wei))
    }
}

/// Static pre-arbitration candidate data for one cached burn size.
///
/// Everything stored here depends ONLY on the block state (`direct_pools`, `wsteth_two_hop`,
/// `exchange_rate_wad`, `base_fee_wei`, `inventory_reth_wei`, `inventory_refill_cost_bps`,
/// `min_net_profit_wei`, `max_bribe_share_bps`) and `size_reth_wei` — NEVER on
/// `max_collateral_eth_wei` or `pool_lifecycle_adjustments`.
struct CachedBaseCandidate {
    candidate: RethBurnRouteCandidate,
    inventory_ok: bool,
    net_after_bribe_wei: SignedU512,
    raw_max_bid_capacity_wei: U512,
    policy_max_bribe_wei: U512,
    net_before_ok: bool,
    net_after_ok: bool,
}

/// Cached pre-arbitration venue quote outputs for a single exact `size_reth_wei`.
struct CachedSizeVenueQuotes {
    size_reth_wei: U256,
    eth_redeemed_wei: U256,
    direct_best_eth_in_wei: Option<U256>,
    two_hop_eth_in_wei: Option<U256>,
    base_candidates: Vec<CachedBaseCandidate>,
}

/// Per-route-family opportunity-cost deltas applied by `reth_minipool_batch` on top of
/// optional static `base_lifecycle` adjustments (zero `BTreeMap` cloning on hot subset loops).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) struct RouteFamilyOpportunityDeltas {
    pub light_inventory_delta_wei: U256,
    pub direct_single_delta_wei: U256,
    pub wsteth_two_hop_delta_wei: U256,
}

impl RouteFamilyOpportunityDeltas {
    #[inline]
    const fn delta_for_family(self, family: RouteFamily) -> U256 {
        match family {
            RouteFamily::LightInventory => self.light_inventory_delta_wei,
            RouteFamily::DirectSingle => self.direct_single_delta_wei,
            RouteFamily::WstethTwoHop => self.wsteth_two_hop_delta_wei,
            RouteFamily::DirectSplit => U256::ZERO,
        }
    }
}

/// Compact per-subset sweep result returned to `reth_minipool_batch` without allocating
/// per-size `decision_sha256` digests on non-winning sizes or non-winning subsets.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct BatchSubsetSweepSummary {
    pub sizes_evaluated: usize,
    pub sizes_filtered_by_capacity: usize,
    pub unbounded_would_exceed_capacity: bool,
    pub has_optimal: bool,
    pub best_size_reth_wei: Option<U256>,
    pub best_route_family: Option<RouteFamily>,
    pub best_expected_net_profit_wei: Option<SignedU512>,
    pub best_policy_max_bribe_wei: Option<U512>,
    pub best_winner_max_bid_capacity_wei: Option<U512>,
}

#[derive(Clone, Copy)]
struct FastCandWinner<'a> {
    ev_floor_wei: SignedU512,
    ev_exact: ExactRational,
    raw_max_bid_capacity_wei: U512,
    policy_max_bribe_wei: U512,
    gas_used: u64,
    path_tier_rank: u8,
    route_id: &'a str,
    route_family: RouteFamily,
}

#[inline]
fn is_better_fast_cand(
    cand: &FastCandWinner<'_>,
    cur_best: &FastCandWinner<'_>,
) -> Result<bool, RethArbiterError> {
    match cur_best.ev_floor_wei.cmp(&cand.ev_floor_wei) {
        Ordering::Less => return Ok(true),
        Ordering::Greater => return Ok(false),
        Ordering::Equal => {}
    }
    match cur_best
        .ev_exact
        .checked_cmp(cand.ev_exact)
        .ok_or(RethArbiterError::Overflow("ev_exact_cmp"))?
    {
        Ordering::Less => return Ok(true),
        Ordering::Greater => return Ok(false),
        Ordering::Equal => {}
    }
    match cur_best
        .raw_max_bid_capacity_wei
        .cmp(&cand.raw_max_bid_capacity_wei)
    {
        Ordering::Less => return Ok(true),
        Ordering::Greater => return Ok(false),
        Ordering::Equal => {}
    }
    match cur_best
        .policy_max_bribe_wei
        .cmp(&cand.policy_max_bribe_wei)
    {
        Ordering::Less => return Ok(true),
        Ordering::Greater => return Ok(false),
        Ordering::Equal => {}
    }
    match cand.gas_used.cmp(&cur_best.gas_used) {
        Ordering::Less => return Ok(true),
        Ordering::Greater => return Ok(false),
        Ordering::Equal => {}
    }
    match cand.path_tier_rank.cmp(&cur_best.path_tier_rank) {
        Ordering::Less => return Ok(true),
        Ordering::Greater => return Ok(false),
        Ordering::Equal => {}
    }
    Ok(cand.route_id < cur_best.route_id)
}

#[inline]
fn is_better_fast_sweep_winner(
    cand_size: U256,
    cand: &FastCandWinner<'_>,
    best_size: U256,
    best: &FastCandWinner<'_>,
) -> bool {
    match cand.ev_floor_wei.cmp(&best.ev_floor_wei) {
        Ordering::Greater => true,
        Ordering::Less => false,
        Ordering::Equal => match cand
            .raw_max_bid_capacity_wei
            .cmp(&best.raw_max_bid_capacity_wei)
        {
            Ordering::Greater => true,
            Ordering::Less => false,
            Ordering::Equal => match cand_size.cmp(&best_size) {
                Ordering::Less => true,
                Ordering::Greater => false,
                Ordering::Equal => cand.route_id < best.route_id,
            },
        },
    }
}

/// Pre-parsed, block-level cached rETH joint-block size-sweep engine.
///
/// Constructed ONCE per block snapshot; caches exact pre-arbitration direct-pool (`cl_depth`),
/// `wsteth_two_hop`, and `light_inventory` quotes by exact `size_reth_wei: u128` across all
/// subsequent subset sweeps with different `max_collateral_eth_wei`, `q_cap` injections, and
/// `pool_lifecycle_adjustments` — guaranteeing 100% bit-exact 0-wei & `decision_sha256` parity
/// against [`evaluate_reth_joint_block_size_sweep`].
pub(crate) struct PreparedJointBlockSizeSweep {
    #[allow(dead_code)]
    block_number: u64,
    exchange_rate_wad: U256,
    base_fee_wei: U256,
    inventory_reth_wei: U256,
    inventory_refill_cost_bps: u32,
    min_net_profit_wei: U256,
    max_bribe_share_bps: u32,
    active_direct_pools: Vec<(PreparedDirectPool, DirectPoolSweepMeta)>,
    wsteth_two_hop: WstethTwoHopSweepInput,
    meta_block_head: String,
    meta_rate_tail: String,
    meta_mid: String,
    size_cache: HashMap<u128, CachedSizeVenueQuotes>,
    work_candidates: Vec<RethBurnRouteCandidate>,
    work_precomps: Vec<CandPrecomp>,
    work_xovers: XoverTab,
    work_eth_tail: String,
    work_meta_prefix: String,
    work_meta_tail: String,
    work_sha_buf: String,
}

impl PreparedJointBlockSizeSweep {
    /// Construct and pre-validate all static block-level state ONCE from a template request.
    #[allow(dead_code)]
    pub(crate) fn new(
        template_req: &RethJointBlockSizeSweepRequest,
    ) -> Result<Self, RethJointBlockError> {
        Self::from_owned(template_req.clone())
    }

    /// Construct from an owned template request without re-cloning `direct_pools` or `wsteth_two_hop`.
    pub(crate) fn from_owned(
        template_req: RethJointBlockSizeSweepRequest,
    ) -> Result<Self, RethJointBlockError> {
        let norm_hash = validate_hash32(&template_req.block_hash, "block_hash")?;
        let clean_epoch =
            validate_nonempty_str(&template_req.collateral_epoch_id, "collateral_epoch_id")?;
        if clean_epoch.chars().any(|c| (c as u32) < 32) {
            return Err(RethJointBlockError::RethArbiter(
                RethArbiterError::InvalidInput(
                    "collateral_epoch_id must not contain control characters".to_owned(),
                ),
            ));
        }

        if template_req.wsteth_two_hop.reth_out_sizes_wei.len() > MAX_SWEEP_SIZES {
            return Err(RethJointBlockError::InvalidInput(format!(
                "wsteth_two_hop.reth_out_sizes_wei count ({}) exceeds limit ({MAX_SWEEP_SIZES})",
                template_req.wsteth_two_hop.reth_out_sizes_wei.len()
            )));
        }
        for (idx, item) in template_req
            .wsteth_two_hop
            .reth_out_sizes_wei
            .iter()
            .enumerate()
        {
            if item.0.is_zero() || item.0 >= INT128_BOUND_U256 {
                return Err(RethJointBlockError::InvalidInput(format!(
                    "wsteth_two_hop.reth_out_sizes_wei[{idx}] must be in 1..2^127"
                )));
            }
        }

        if template_req.exchange_rate_wad.is_zero() {
            return Err(RethJointBlockError::InvalidInput(
                "exchange_rate_wad must be >= 1".to_owned(),
            ));
        }
        if template_req.inventory_refill_cost_bps > BPS_DENOM {
            return Err(RethJointBlockError::InvalidInput(format!(
                "inventory_refill_cost_bps must be <= {BPS_DENOM}, got {}",
                template_req.inventory_refill_cost_bps
            )));
        }
        if template_req.max_bribe_share_bps > BPS_DENOM {
            return Err(RethJointBlockError::InvalidInput(format!(
                "max_bribe_share_bps must be <= {BPS_DENOM}, got {}",
                template_req.max_bribe_share_bps
            )));
        }
        if let Some(wst_rate) = template_req.wsteth_two_hop.exchange_rate_wad
            && wst_rate != template_req.exchange_rate_wad
        {
            return Err(RethJointBlockError::InvalidInput(format!(
                "wsteth_two_hop.exchange_rate_wad ({wst_rate}) disagrees with block exchange_rate_wad ({})",
                template_req.exchange_rate_wad
            )));
        }
        if let Some(adjustments) = template_req.pool_lifecycle_adjustments.as_ref() {
            validate_lifecycle_adjustments(adjustments)?;
        }

        let direct_meta = validate_direct_pools_sweep_meta(&template_req.direct_pools)?;
        let mut active_direct_pools = Vec::with_capacity(direct_meta.len());
        for (pool, meta) in template_req.direct_pools.iter().zip(direct_meta) {
            if let Some(prepared_pool) = PreparedDirectPool::prepare(pool, &meta.pool_id)? {
                active_direct_pools.push((prepared_pool, meta));
            }
        }

        let (meta_block_head, meta_rate_tail, meta_mid) = format_sweep_decision_meta_fragments(
            &norm_hash,
            template_req.block_number,
            &clean_epoch,
            template_req.exchange_rate_wad,
            template_req.inventory_reth_wei,
            template_req.max_bribe_share_bps,
            template_req.min_net_profit_wei,
        );

        let max_cands = active_direct_pools.len() + 3;
        let meta_prefix_cap = meta_block_head.len() + meta_rate_tail.len() + 48;
        Ok(Self {
            block_number: template_req.block_number,
            exchange_rate_wad: template_req.exchange_rate_wad,
            base_fee_wei: template_req.base_fee_wei,
            inventory_reth_wei: template_req.inventory_reth_wei,
            inventory_refill_cost_bps: template_req.inventory_refill_cost_bps,
            min_net_profit_wei: template_req.min_net_profit_wei,
            max_bribe_share_bps: template_req.max_bribe_share_bps,
            active_direct_pools,
            wsteth_two_hop: template_req.wsteth_two_hop,
            meta_block_head,
            meta_rate_tail,
            meta_mid,
            size_cache: HashMap::with_capacity(96),
            work_candidates: Vec::with_capacity(max_cands),
            work_precomps: Vec::with_capacity(max_cands),
            work_xovers: XoverTab::with_capacity(1),
            work_eth_tail: String::with_capacity(64),
            work_meta_prefix: String::with_capacity(meta_prefix_cap),
            work_meta_tail: String::with_capacity(96),
            work_sha_buf: String::with_capacity(12_288),
        })
    }

    #[cfg(test)]
    pub(crate) fn cached_size_count(&self) -> usize {
        self.size_cache.len()
    }

    /// Batch-populate the per-size venue quote cache for every uncached size in `sizes_reth_wei`,
    /// chunking into batches of up to `MAX_SWEEP_SIZES` (32) so `evaluate_wsteth_two_hop` only
    /// builds Ekubo + UniV4 multi-tick segment schedules once per 32 distinct sizes.
    pub(crate) fn warm_sizes(
        &mut self,
        sizes_reth_wei: &[u128],
    ) -> Result<(), RethJointBlockError> {
        let mut missing: Vec<u128> = Vec::new();
        for (idx, &size) in sizes_reth_wei.iter().enumerate() {
            if !is_valid_sweep_size_u128(size) {
                return Err(RethJointBlockError::InvalidInput(format!(
                    "sweep_sizes_reth_wei[{idx}] must be in 1..2^127"
                )));
            }
            if !self.size_cache.contains_key(&size) {
                missing.push(size);
            }
        }
        if missing.is_empty() {
            return Ok(());
        }
        missing.sort_unstable();
        missing.dedup();

        let min_profit_u512 = self.min_net_profit_wei.to_u512();
        let min_profit_signed = SignedU512::from_u256(self.min_net_profit_wei);

        for chunk in missing.chunks(MAX_SWEEP_SIZES) {
            let chunk_u256: Vec<U256> = chunk.iter().map(|&s| U256::from_u128(s)).collect();
            let wsteth_req = WstethTwoHopRequest {
                ekubo_pool: self.wsteth_two_hop.ekubo_pool.clone(),
                v4_pools: self.wsteth_two_hop.v4_pools.clone(),
                reth_out_sizes_wei: chunk_u256.clone(),
                ekubo_ticks: self.wsteth_two_hop.ekubo_ticks.clone(),
                v4_ticks_by_pool: self.wsteth_two_hop.v4_ticks_by_pool.clone(),
                max_ticks: self.wsteth_two_hop.max_ticks,
                exchange_rate_wad: self.wsteth_two_hop.exchange_rate_wad,
                gas_used: self.wsteth_two_hop.gas_used,
                base_fee_wei: self.wsteth_two_hop.base_fee_wei,
                atomic_gas_used: self.wsteth_two_hop.atomic_gas_used,
                competitor_gas_used: self.wsteth_two_hop.competitor_gas_used,
                compact_wire: false,
            };
            let wsteth_resp = evaluate_wsteth_two_hop(&wsteth_req)?;
            if wsteth_resp.results.len() != chunk.len() {
                return Err(RethJointBlockError::InvalidInput(format!(
                    "wsteth_two_hop returned {} rows for {} sweep sizes",
                    wsteth_resp.results.len(),
                    chunk.len()
                )));
            }

            for ((&size_u128, &size_q), wst_row) in chunk
                .iter()
                .zip(chunk_u256.iter())
                .zip(wsteth_resp.results.iter())
            {
                if wst_row.reth_out_wei != size_q {
                    return Err(RethJointBlockError::InvalidInput(format!(
                        "wsteth_two_hop row size {} disagrees with sweep size {size_q}",
                        wst_row.reth_out_wei
                    )));
                }

                let mut raw_candidates: Vec<RethBurnRouteCandidate> =
                    Vec::with_capacity(self.active_direct_pools.len() + 3);

                // Stage 1: pre-parsed direct ETH/rETH pools at size_q (zero tick-math / hex re-parse).
                let mut direct_best_eth_in_wei: Option<U256> = None;
                for (pool, meta) in &self.active_direct_pools {
                    if let Some(eth_in) = pool.quote_exact_out_eth_in(size_q)? {
                        if direct_best_eth_in_wei.is_none_or(|cur| eth_in < cur) {
                            direct_best_eth_in_wei = Some(eth_in);
                        }
                        raw_candidates.push(RethBurnRouteCandidate {
                            route_id: meta.route_id.clone(),
                            route_family: RouteFamily::DirectSingle,
                            path_tier: PathTier::Fast,
                            venue: meta.venue.clone(),
                            pool_ids: vec![meta.pool_id.clone()],
                            reth_burn_wei: size_q,
                            eth_in_wei: eth_in,
                            gas_used: meta.gas_used,
                            bribe_wei: U256::ZERO,
                            extra_cost_wei: U256::ZERO,
                            opportunity_cost_wei: U256::ZERO,
                            win_prob_bps: BPS_DENOM,
                            revert_prob_bps: 0,
                            revert_gas_used: 0,
                            effective_revert_gas_used: 0,
                            requires_inventory_reth_wei: U256::ZERO,
                        });
                    }
                }

                // Stage 2: canonical wstETH 2-hop candidates.
                let two_hop_eth_in_wei = wst_row.eth_in_wei;
                for row in wst_row.pool_quotes.values() {
                    if row.status != "quoted" {
                        continue;
                    }
                    let Some(eth_in_wei) = row.eth_in_wei else {
                        continue;
                    };
                    if eth_in_wei.is_zero() {
                        return Err(RethJointBlockError::RethArbiter(
                            RethArbiterError::InvalidInput("eth_in_wei must be >= 1".to_owned()),
                        ));
                    }
                    let leg1_pid = row.leg1_pool_id.to_owned();
                    let leg2_pid = row.leg2_pool_id.to_owned();
                    let prefix = leg2_pid.get(..10).ok_or_else(|| {
                        RethJointBlockError::InvalidInput(
                            "leg2_pool_id shorter than 10 chars".to_owned(),
                        )
                    })?;
                    let mut route_id = String::with_capacity(15 + prefix.len());
                    route_id.push_str("wsteth_two_hop:");
                    route_id.push_str(prefix);
                    raw_candidates.push(RethBurnRouteCandidate {
                        route_id: route_id.clone(),
                        route_family: RouteFamily::WstethTwoHop,
                        path_tier: PathTier::Slow,
                        venue: route_id,
                        pool_ids: vec![leg1_pid, leg2_pid],
                        reth_burn_wei: size_q,
                        eth_in_wei,
                        gas_used: DEFAULT_WSTETH_TWO_HOP_GAS,
                        bribe_wei: U256::ZERO,
                        extra_cost_wei: U256::ZERO,
                        opportunity_cost_wei: U256::ZERO,
                        win_prob_bps: BPS_DENOM,
                        revert_prob_bps: 0,
                        revert_gas_used: 0,
                        effective_revert_gas_used: 0,
                        requires_inventory_reth_wei: U256::ZERO,
                    });
                }

                // Stage 3a: light_inventory candidate when inventory_reth_wei >= size_q.
                if self.inventory_reth_wei >= size_q
                    && let Some(best_dex_eth_in_wei) =
                        raw_candidates.iter().map(|c| c.eth_in_wei).min()
                {
                    let refill_cost_wei = if self.inventory_refill_cost_bps == 0 {
                        U256::ZERO
                    } else {
                        mul_div_up(
                            best_dex_eth_in_wei,
                            U256::from_u64(u64::from(self.inventory_refill_cost_bps)),
                            U256::from_u64(BPS_DENOM_U64),
                        )
                        .ok_or(RethJointBlockError::Overflow("inventory_refill_cost_wei"))?
                    };
                    raw_candidates.push(RethBurnRouteCandidate {
                        route_id: "light_inventory".to_owned(),
                        route_family: RouteFamily::LightInventory,
                        path_tier: PathTier::Fast,
                        venue: "light_inventory".to_owned(),
                        pool_ids: Vec::new(),
                        reth_burn_wei: size_q,
                        eth_in_wei: best_dex_eth_in_wei,
                        gas_used: DEFAULT_LIGHT_INVENTORY_GAS,
                        bribe_wei: U256::ZERO,
                        extra_cost_wei: refill_cost_wei,
                        opportunity_cost_wei: U256::ZERO,
                        win_prob_bps: BPS_DENOM,
                        revert_prob_bps: 0,
                        revert_gas_used: 0,
                        effective_revert_gas_used: 0,
                        requires_inventory_reth_wei: size_q,
                    });
                }

                // Precompute static per-candidate arbitration terms ONCE per size.
                let eth_redeemed_wei = mul_div_down(size_q, self.exchange_rate_wad, WAD_U256)
                    .ok_or(RethJointBlockError::Overflow("eth_redeemed_wei"))?;
                let mut base_candidates = Vec::with_capacity(raw_candidates.len());
                for c in raw_candidates {
                    let gross_spread_wei =
                        SignedU512::from_u256_diff(eth_redeemed_wei, c.eth_in_wei);
                    let inventory_ok = c.requires_inventory_reth_wei <= self.inventory_reth_wei;
                    let gas_cost_wei =
                        mul_u256_to_u512(U256::from_u64(c.gas_used), self.base_fee_wei);
                    let net_before_bribe_wei = gross_spread_wei
                        .checked_sub_u512(gas_cost_wei)
                        .and_then(|v| v.checked_sub_u512(c.extra_cost_wei.to_u512()))
                        .ok_or(RethArbiterError::Overflow("net_before_bribe_wei"))?;
                    // Size-sweep candidates always have bribe_wei == 0.
                    let net_after_bribe_wei = net_before_bribe_wei;
                    let raw_max_bid_capacity_wei = if !net_before_bribe_wei.is_negative()
                        && net_before_bribe_wei.mag >= min_profit_u512
                    {
                        net_before_bribe_wei
                            .mag
                            .checked_sub(min_profit_u512)
                            .ok_or(RethArbiterError::Overflow("raw_max_bid_capacity_wei"))?
                    } else {
                        U512::ZERO
                    };
                    let share_capped_bribe_wei = if !net_before_bribe_wei.is_negative() {
                        let scaled = checked_mul_u512_u64(
                            net_before_bribe_wei.mag,
                            u64::from(self.max_bribe_share_bps),
                        )
                        .ok_or(RethArbiterError::Overflow("share_capped_bribe_wei"))?;
                        let (q, _) = div_rem_u512_by_u64(scaled, BPS_DENOM_U64)
                            .ok_or(RethArbiterError::DivisionByZero("BPS_DENOM"))?;
                        q
                    } else {
                        U512::ZERO
                    };
                    let policy_max_bribe_wei = raw_max_bid_capacity_wei.min(share_capped_bribe_wei);
                    let net_before_ok = net_before_bribe_wei >= min_profit_signed;
                    let net_after_ok = net_after_bribe_wei >= min_profit_signed;

                    base_candidates.push(CachedBaseCandidate {
                        candidate: c,
                        inventory_ok,
                        net_after_bribe_wei,
                        raw_max_bid_capacity_wei,
                        policy_max_bribe_wei,
                        net_before_ok,
                        net_after_ok,
                    });
                }

                self.size_cache.insert(
                    size_u128,
                    CachedSizeVenueQuotes {
                        size_reth_wei: size_q,
                        eth_redeemed_wei,
                        direct_best_eth_in_wei,
                        two_hop_eth_in_wei,
                        base_candidates,
                    },
                );
            }
        }
        Ok(())
    }

    /// Arbitrate a single cached size with full canonical `decision_sha256` sealing using
    /// pre-allocated scratch buffers.
    fn arbitrate_cached_size_sealed(
        &mut self,
        size_u128: u128,
        max_collateral_eth_wei: Option<U256>,
        pool_lifecycle_adjustments: Option<&BTreeMap<String, PoolLifecycleAdjustment>>,
    ) -> Result<SweepEntryInternal, RethJointBlockError> {
        let cached = self.size_cache.get(&size_u128).ok_or_else(|| {
            RethJointBlockError::InvalidInput(format!("size {size_u128} missing from size cache"))
        })?;
        let size_q = cached.size_reth_wei;
        let eth_redeemed_wei = cached.eth_redeemed_wei;
        let direct_best_eth_in_wei = cached.direct_best_eth_in_wei;
        let two_hop_eth_in_wei = cached.two_hop_eth_in_wei;
        let capacity_eligible =
            max_collateral_eth_wei.is_none_or(|cap_eth| eth_redeemed_wei <= cap_eth);

        self.work_candidates.clear();
        for bc in &cached.base_candidates {
            let mut cand = bc.candidate.clone();
            if let Some(adjustments) = pool_lifecycle_adjustments
                && let Some(adj) = adjustments.get(lifecycle_pool_key_for_candidate(&cand))
            {
                cand.win_prob_bps = adj.win_prob_bps;
                cand.revert_prob_bps = adj.revert_prob_bps;
                if let Some(rg) = adj.revert_gas_used {
                    cand.revert_gas_used = rg;
                }
                if let Some(oc) = adj.opportunity_cost_wei {
                    cand.opportunity_cost_wei = oc;
                }
                cand.effective_revert_gas_used =
                    if cand.revert_prob_bps > 0 && cand.revert_gas_used == 0 {
                        cand.gas_used
                    } else {
                        cand.revert_gas_used
                    };
            }
            self.work_candidates.push(cand);
        }

        for (idx, c) in self.work_candidates.iter().enumerate() {
            if let Some(slot) = self.work_precomps.get_mut(idx) {
                slot.refill(c, eth_redeemed_wei, self.inventory_reth_wei)?;
            } else {
                self.work_precomps.push(CandPrecomp::build(
                    c,
                    eth_redeemed_wei,
                    self.inventory_reth_wei,
                )?);
            }
        }
        let precomps = &self.work_precomps[..self.work_candidates.len()];

        self.work_eth_tail.clear();
        self.work_eth_tail.push_str(",\"eth_redeemed_wei\":");
        push_u256_dec(&mut self.work_eth_tail, eth_redeemed_wei);
        self.work_eth_tail
            .push_str(",\"ev_exact\":{\"denominator\":");

        self.work_meta_prefix.clear();
        self.work_meta_prefix.push_str(&self.meta_block_head);
        push_u256_dec(&mut self.work_meta_prefix, eth_redeemed_wei);
        self.work_meta_prefix.push_str(&self.meta_rate_tail);

        self.work_meta_tail.clear();
        self.work_meta_tail
            .push_str("],\"release_permitted\":false,\"reth_burn_wei\":");
        push_u256_dec(&mut self.work_meta_tail, size_q);
        self.work_meta_tail.push_str(",\"runner_up_crossover\":");

        self.work_xovers.clear();
        let dec = arbitrate_joint_compact_decision(
            self.base_fee_wei,
            self.min_net_profit_wei,
            self.max_bribe_share_bps,
            &self.work_candidates,
            precomps,
            &self.work_eth_tail,
            &self.work_meta_prefix,
            &self.meta_mid,
            &self.work_meta_tail,
            &mut self.work_xovers,
            &mut self.work_sha_buf,
        )?;

        Ok(match dec.ranked.first() {
            None => SweepEntryInternal {
                size_reth_wei: size_q,
                decision_sha256: dec.decision_sha256,
                has_winner: false,
                winner_route_family: None,
                winner_route_id: None,
                winner_venue: None,
                winner_expected_net_profit_wei: None,
                winner_max_bid_capacity_wei: None,
                winner_policy_max_bribe_wei: None,
                winner_estimated_gas: None,
                direct_best_eth_in_wei,
                two_hop_eth_in_wei,
                eth_redeemed_wei,
                capacity_eligible,
            },
            Some(sel) => {
                let cand = &self.work_candidates[sel.cand_idx];
                SweepEntryInternal {
                    size_reth_wei: size_q,
                    decision_sha256: dec.decision_sha256,
                    has_winner: true,
                    winner_route_family: Some(cand.route_family),
                    winner_route_id: Some(cand.route_id.clone()),
                    winner_venue: Some(cand.venue.clone()),
                    winner_expected_net_profit_wei: Some(sel.ev_floor_wei),
                    winner_max_bid_capacity_wei: Some(sel.raw_max_bid_capacity_wei),
                    winner_policy_max_bribe_wei: Some(sel.policy_max_bribe_wei),
                    winner_estimated_gas: Some(cand.gas_used),
                    direct_best_eth_in_wei,
                    two_hop_eth_in_wei,
                    eth_redeemed_wei,
                    capacity_eligible,
                }
            }
        })
    }

    /// Evaluate a full multi-size sweep returning a bit-exact [`RethJointBlockSizeSweepResponse`],
    /// reusing cached direct-pool & `wsteth_two_hop` quotes for every previously seen size.
    #[allow(dead_code)]
    pub(crate) fn evaluate(
        &mut self,
        sweep_sizes_reth_wei: &[u128],
        max_collateral_eth_wei: Option<U256>,
        pool_lifecycle_adjustments: Option<&BTreeMap<String, PoolLifecycleAdjustment>>,
    ) -> Result<RethJointBlockSizeSweepResponse, RethJointBlockError> {
        if sweep_sizes_reth_wei.is_empty() || sweep_sizes_reth_wei.len() > MAX_SWEEP_SIZES {
            return Err(RethJointBlockError::InvalidInput(format!(
                "sweep_sizes_reth_wei must contain 1..={MAX_SWEEP_SIZES} sizes, got {}",
                sweep_sizes_reth_wei.len()
            )));
        }
        let mut sorted_sizes: Vec<u128> = Vec::with_capacity(sweep_sizes_reth_wei.len());
        for (idx, &size) in sweep_sizes_reth_wei.iter().enumerate() {
            if !is_valid_sweep_size_u128(size) {
                return Err(RethJointBlockError::InvalidInput(format!(
                    "sweep_sizes_reth_wei[{idx}] must be in 1..2^127"
                )));
            }
            sorted_sizes.push(size);
        }
        sorted_sizes.sort_unstable();
        for pair in sorted_sizes.windows(2) {
            if pair[0] == pair[1] {
                return Err(RethJointBlockError::InvalidInput(format!(
                    "duplicate size in sweep_sizes_reth_wei: {}",
                    pair[0]
                )));
            }
        }

        let capacity_bounded = max_collateral_eth_wei.is_some();
        let max_burnable_reth_wei = match max_collateral_eth_wei {
            None => None,
            Some(cap_eth) => Some(
                mul_div_down(cap_eth, WAD_U256, self.exchange_rate_wad)
                    .ok_or(RethJointBlockError::Overflow("max_burnable_reth_wei"))?,
            ),
        };
        if let Some(adjustments) = pool_lifecycle_adjustments {
            validate_lifecycle_adjustments(adjustments)?;
        }

        self.warm_sizes(&sorted_sizes)?;

        let mut results: Vec<SweepEntryInternal> = Vec::with_capacity(sorted_sizes.len());
        let mut eligible_sizes_count: usize = 0;
        let mut sizes_filtered_by_capacity: usize = 0;
        let mut best_idx: Option<usize> = None;
        let mut unbounded_best_idx: Option<usize> = None;

        for &size_u128 in &sorted_sizes {
            let entry = self.arbitrate_cached_size_sealed(
                size_u128,
                max_collateral_eth_wei,
                pool_lifecycle_adjustments,
            )?;
            let cur_idx = results.len();
            if !entry.capacity_eligible {
                sizes_filtered_by_capacity += 1;
            }
            if entry.has_winner {
                let replace_unbounded = match unbounded_best_idx {
                    None => true,
                    Some(ub_idx) => is_better_sweep_winner(&entry, &results[ub_idx]),
                };
                if replace_unbounded {
                    unbounded_best_idx = Some(cur_idx);
                }
                if entry.capacity_eligible {
                    eligible_sizes_count += 1;
                    let replace = match best_idx {
                        None => true,
                        Some(b_idx) => is_better_sweep_winner(&entry, &results[b_idx]),
                    };
                    if replace {
                        best_idx = Some(cur_idx);
                    }
                }
            }
            results.push(entry);
        }

        let unbounded_would_exceed_capacity = match (max_collateral_eth_wei, unbounded_best_idx) {
            (Some(cap_eth), Some(ub_idx)) => results[ub_idx].eth_redeemed_wei > cap_eth,
            _ => false,
        };

        sweep_internal_to_response(ComputedSizeSweep {
            block_number: self.block_number,
            base_fee_wei: self.base_fee_wei,
            eligible_sizes_count,
            best_idx,
            capacity_bounded,
            max_collateral_eth_wei,
            max_burnable_reth_wei,
            sizes_filtered_by_capacity,
            unbounded_best_idx,
            unbounded_would_exceed_capacity,
            results,
        })
    }

    /// Zero-allocation fast-path subset sweep for `reth_minipool_batch`.
    ///
    /// Executes exact pre-cached integer arbitration across all sizes in
    /// `sorted_unique_sizes_reth_wei` without computing `decision_sha256` digests on losing sizes
    /// or non-winning subsets. Call [`Self::compute_decision_sha256_for_size`] afterwards for the
    /// single winning size of each winning `k`-subset to obtain the 100% bit-exact canonical seal.
    pub(crate) fn evaluate_for_batch_subset(
        &mut self,
        sorted_unique_sizes_reth_wei: &[u128],
        max_collateral_eth_wei: Option<U256>,
        base_lifecycle: Option<&BTreeMap<String, PoolLifecycleAdjustment>>,
        route_deltas: RouteFamilyOpportunityDeltas,
    ) -> Result<BatchSubsetSweepSummary, RethJointBlockError> {
        if sorted_unique_sizes_reth_wei.is_empty()
            || sorted_unique_sizes_reth_wei.len() > MAX_SWEEP_SIZES
        {
            return Err(RethJointBlockError::InvalidInput(format!(
                "sweep_sizes_reth_wei must contain 1..={MAX_SWEEP_SIZES} sizes, got {}",
                sorted_unique_sizes_reth_wei.len()
            )));
        }
        let mut prev: Option<u128> = None;
        for (idx, &size) in sorted_unique_sizes_reth_wei.iter().enumerate() {
            if !is_valid_sweep_size_u128(size) {
                return Err(RethJointBlockError::InvalidInput(format!(
                    "sweep_sizes_reth_wei[{idx}] must be in 1..2^127"
                )));
            }
            if let Some(p) = prev {
                if size == p {
                    return Err(RethJointBlockError::InvalidInput(format!(
                        "duplicate size in sweep_sizes_reth_wei: {size}"
                    )));
                }
                if size < p {
                    return Err(RethJointBlockError::InvalidInput(
                        "sorted_unique_sizes_reth_wei must be strictly ascending".to_owned(),
                    ));
                }
            }
            prev = Some(size);
        }
        if let Some(cap_eth) = max_collateral_eth_wei {
            let _ = mul_div_down(cap_eth, WAD_U256, self.exchange_rate_wad)
                .ok_or(RethJointBlockError::Overflow("max_burnable_reth_wei"))?;
        }
        if let Some(adjustments) = base_lifecycle {
            validate_lifecycle_adjustments(adjustments)?;
        }

        // Fast check before allocating a missing vec in warm_sizes.
        if sorted_unique_sizes_reth_wei
            .iter()
            .any(|s| !self.size_cache.contains_key(s))
        {
            self.warm_sizes(sorted_unique_sizes_reth_wei)?;
        }

        let base_lc_nonempty = base_lifecycle.filter(|m| !m.is_empty());
        let mut sizes_filtered_by_capacity: usize = 0;
        let mut best: Option<(U256, FastCandWinner<'_>)> = None;
        let mut unbounded_best: Option<(U256, U256, FastCandWinner<'_>)> = None;

        for &size_u128 in sorted_unique_sizes_reth_wei {
            let cached = self.size_cache.get(&size_u128).ok_or_else(|| {
                RethJointBlockError::InvalidInput(format!(
                    "size {size_u128} missing from size cache"
                ))
            })?;
            let capacity_eligible =
                max_collateral_eth_wei.is_none_or(|cap_eth| cached.eth_redeemed_wei <= cap_eth);
            if !capacity_eligible {
                sizes_filtered_by_capacity += 1;
            }

            let mut size_best: Option<FastCandWinner<'_>> = None;
            for bc in &cached.base_candidates {
                let delta_wei = route_deltas.delta_for_family(bc.candidate.route_family);
                let (
                    win_prob_bps,
                    revert_prob_bps,
                    effective_revert_gas_used,
                    opportunity_cost_wei,
                ) = match base_lc_nonempty
                    .and_then(|m| m.get(lifecycle_pool_key_for_candidate(&bc.candidate)))
                {
                    Some(adj) => {
                        let rg = adj.revert_gas_used.unwrap_or(0);
                        let eff_rg = if adj.revert_prob_bps > 0 && rg == 0 {
                            bc.candidate.gas_used
                        } else {
                            rg
                        };
                        let base_oc = adj.opportunity_cost_wei.unwrap_or(U256::ZERO);
                        let total_oc = base_oc.checked_add(delta_wei).ok_or_else(|| {
                            RethJointBlockError::InvalidInput(format!(
                                "adjusted opportunity_cost_wei for {:?} exceeds uint256",
                                lifecycle_pool_key_for_candidate(&bc.candidate)
                            ))
                        })?;
                        (adj.win_prob_bps, adj.revert_prob_bps, eff_rg, total_oc)
                    }
                    None => (BPS_DENOM, 0, 0, delta_wei),
                };

                // Exact zero-division fast path when win_prob_bps == 10_000 and revert_prob_bps == 0
                // and |net_after_bribe_wei| < 2^448 (so scaling by BPS_DENOM cannot overflow U512):
                // (net * 10000 - opp * 10000) / 10000 == net - opp identically with denominator 1.
                let (ev_exact, ev_floor_wei) = if win_prob_bps == BPS_DENOM
                    && revert_prob_bps == 0
                    && bc.net_after_bribe_wei.mag.0[7] == 0
                {
                    let ev = if opportunity_cost_wei.is_zero() {
                        bc.net_after_bribe_wei
                    } else {
                        bc.net_after_bribe_wei
                            .checked_sub_u512(opportunity_cost_wei.to_u512())
                            .ok_or(RethArbiterError::Overflow("ev_exact_numerator"))?
                    };
                    (
                        ExactRational {
                            numerator: ev,
                            denominator: 1,
                        },
                        ev,
                    )
                } else {
                    let opp_term =
                        checked_mul_u512_u64(opportunity_cost_wei.to_u512(), BPS_DENOM_U64)
                            .ok_or(RethArbiterError::Overflow("ev_opportunity_term"))?;
                    let revert_gas_cost_wei = if effective_revert_gas_used == 0 {
                        U512::ZERO
                    } else {
                        mul_u256_to_u512(
                            U256::from_u64(effective_revert_gas_used),
                            self.base_fee_wei,
                        )
                    };
                    let win_term = bc
                        .net_after_bribe_wei
                        .checked_mul_u64(u64::from(win_prob_bps))
                        .ok_or(RethArbiterError::Overflow("ev_win_term"))?;
                    let revert_term =
                        checked_mul_u512_u64(revert_gas_cost_wei, u64::from(revert_prob_bps))
                            .ok_or(RethArbiterError::Overflow("ev_revert_term"))?;
                    let ev_raw_num = win_term
                        .checked_sub_u512(revert_term)
                        .and_then(|v| v.checked_sub_u512(opp_term))
                        .ok_or(RethArbiterError::Overflow("ev_exact_numerator"))?;
                    let ev_exact =
                        ExactRational::from_signed_u512_over_u64(ev_raw_num, BPS_DENOM_U64)
                            .ok_or(RethArbiterError::DivisionByZero("BPS_DENOM"))?;
                    let ev_floor_wei = ev_exact
                        .floor_signed_u512()
                        .ok_or(RethArbiterError::Overflow("ev_floor_wei"))?;
                    (ev_exact, ev_floor_wei)
                };

                if !(bc.inventory_ok
                    && bc.net_before_ok
                    && bc.net_after_ok
                    && ev_floor_wei.is_positive())
                {
                    continue;
                }

                let cand_win = FastCandWinner {
                    ev_floor_wei,
                    ev_exact,
                    raw_max_bid_capacity_wei: bc.raw_max_bid_capacity_wei,
                    policy_max_bribe_wei: bc.policy_max_bribe_wei,
                    gas_used: bc.candidate.gas_used,
                    path_tier_rank: bc.candidate.path_tier.rank(),
                    route_id: bc.candidate.route_id.as_str(),
                    route_family: bc.candidate.route_family,
                };
                let replace = match size_best.as_ref() {
                    None => true,
                    Some(cur) => is_better_fast_cand(&cand_win, cur)?,
                };
                if replace {
                    size_best = Some(cand_win);
                }
            }

            if let Some(win) = size_best {
                let replace_unbounded = match unbounded_best.as_ref() {
                    None => true,
                    Some(&(ub_size, _, ref ub_win)) => {
                        is_better_fast_sweep_winner(cached.size_reth_wei, &win, ub_size, ub_win)
                    }
                };
                if replace_unbounded {
                    unbounded_best = Some((cached.size_reth_wei, cached.eth_redeemed_wei, win));
                }
                if capacity_eligible {
                    let replace = match best.as_ref() {
                        None => true,
                        Some(&(b_size, ref b_win)) => {
                            is_better_fast_sweep_winner(cached.size_reth_wei, &win, b_size, b_win)
                        }
                    };
                    if replace {
                        best = Some((cached.size_reth_wei, win));
                    }
                }
            }
        }

        let unbounded_would_exceed_capacity = match (max_collateral_eth_wei, unbounded_best) {
            (Some(cap_eth), Some((_, ub_eth_redeemed, _))) => ub_eth_redeemed > cap_eth,
            _ => false,
        };

        Ok(match best {
            None => BatchSubsetSweepSummary {
                sizes_evaluated: sorted_unique_sizes_reth_wei.len(),
                sizes_filtered_by_capacity,
                unbounded_would_exceed_capacity,
                has_optimal: false,
                best_size_reth_wei: None,
                best_route_family: None,
                best_expected_net_profit_wei: None,
                best_policy_max_bribe_wei: None,
                best_winner_max_bid_capacity_wei: None,
            },
            Some((best_size, win)) => BatchSubsetSweepSummary {
                sizes_evaluated: sorted_unique_sizes_reth_wei.len(),
                sizes_filtered_by_capacity,
                unbounded_would_exceed_capacity,
                has_optimal: true,
                best_size_reth_wei: Some(best_size),
                best_route_family: Some(win.route_family),
                best_expected_net_profit_wei: Some(win.ev_floor_wei),
                best_policy_max_bribe_wei: Some(win.policy_max_bribe_wei),
                best_winner_max_bid_capacity_wei: Some(win.raw_max_bid_capacity_wei),
            },
        })
    }

    /// Compute the exact canonical `decision_sha256` hex digest for a single cached burn size
    /// under `pool_lifecycle_adjustments` (bit-exact with [`evaluate_reth_joint_block_size_sweep`]).
    pub(crate) fn compute_decision_sha256_for_size(
        &mut self,
        size_reth_wei: u128,
        pool_lifecycle_adjustments: Option<&BTreeMap<String, PoolLifecycleAdjustment>>,
    ) -> Result<String, RethJointBlockError> {
        if !is_valid_sweep_size_u128(size_reth_wei) {
            return Err(RethJointBlockError::InvalidInput(
                "size_reth_wei must be in 1..2^127".to_owned(),
            ));
        }
        if let Some(adjustments) = pool_lifecycle_adjustments {
            validate_lifecycle_adjustments(adjustments)?;
        }
        if !self.size_cache.contains_key(&size_reth_wei) {
            self.warm_sizes(&[size_reth_wei])?;
        }
        let entry =
            self.arbitrate_cached_size_sealed(size_reth_wei, None, pool_lifecycle_adjustments)?;
        let hex = std::str::from_utf8(&entry.decision_sha256)
            .map_err(|_| RethJointBlockError::InvalidInput("invalid sha256 utf8".to_owned()))?
            .to_owned();
        Ok(hex)
    }
}

pub(crate) fn u256_to_sweep_size_u128(size: U256) -> Option<u128> {
    u256_to_valid_sweep_size_u128(size)
}

fn write_size_sweep_json(out: &mut String, sweep: &ComputedSizeSweep) {
    let sizes_evaluated = sweep.results.len();
    let best = sweep.best_idx.map(|i| &sweep.results[i]);
    let unbounded_best = sweep.unbounded_best_idx.map(|i| &sweep.results[i]);
    let has_optimal = best.is_some();

    out.push_str("{\"schema\":\"");
    out.push_str(RETH_JOINT_BLOCK_SIZE_SWEEP_SCHEMA);
    out.push_str("\",\"chain_id\":");
    push_u64_dec(out, ETHEREUM_MAINNET_CHAIN_ID);
    out.push_str(",\"block_number\":");
    push_u64_dec(out, sweep.block_number);
    out.push_str(",\"base_fee_wei\":");
    push_compact_u256(out, sweep.base_fee_wei);
    out.push_str(",\"sizes_evaluated\":");
    push_u64_dec(out, sizes_evaluated as u64);
    out.push_str(",\"eligible_sizes_count\":");
    push_u64_dec(out, sweep.eligible_sizes_count as u64);
    out.push_str(",\"has_optimal\":");
    push_json_bool(out, has_optimal);

    match best {
        None => {
            out.push_str(
                ",\"best_size_reth_wei\":null,\"best_decision_sha256\":null,\
                 \"best_route_family\":null,\"best_route_id\":null,\
                 \"best_expected_net_profit_wei\":null,\"best_policy_max_bribe_wei\":null",
            );
        }
        Some(b) => {
            out.push_str(",\"best_size_reth_wei\":");
            push_compact_u256(out, b.size_reth_wei);
            out.push_str(",\"best_decision_sha256\":\"");
            if let Ok(hex) = std::str::from_utf8(&b.decision_sha256) {
                out.push_str(hex);
            }
            out.push_str("\",\"best_route_family\":");
            match b.winner_route_family {
                Some(fam) => push_json_escaped_str(out, fam.as_str()),
                None => out.push_str("null"),
            }
            out.push_str(",\"best_route_id\":");
            match b.winner_route_id.as_deref() {
                Some(rid) => push_json_escaped_str(out, rid),
                None => out.push_str("null"),
            }
            out.push_str(",\"best_expected_net_profit_wei\":");
            push_compact_opt_signed_u512(out, b.winner_expected_net_profit_wei);
            out.push_str(",\"best_policy_max_bribe_wei\":");
            push_compact_opt_u512(out, b.winner_policy_max_bribe_wei);
        }
    }

    out.push_str(",\"capacity_bounded\":");
    push_json_bool(out, sweep.capacity_bounded);
    out.push_str(",\"max_collateral_eth_wei\":");
    push_compact_opt_u256(out, sweep.max_collateral_eth_wei);
    out.push_str(",\"max_burnable_reth_wei\":");
    push_compact_opt_u256(out, sweep.max_burnable_reth_wei);
    out.push_str(",\"sizes_filtered_by_capacity\":");
    push_u64_dec(out, sweep.sizes_filtered_by_capacity as u64);
    out.push_str(",\"unbounded_best_size_reth_wei\":");
    push_compact_opt_u256(out, unbounded_best.map(|b| b.size_reth_wei));
    out.push_str(",\"unbounded_best_expected_net_profit_wei\":");
    push_compact_opt_signed_u512(
        out,
        unbounded_best.and_then(|b| b.winner_expected_net_profit_wei),
    );
    out.push_str(",\"unbounded_would_exceed_capacity\":");
    push_json_bool(out, sweep.unbounded_would_exceed_capacity);

    out.push_str(",\"results\":[");
    for (idx, row) in sweep.results.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        out.push_str("{\"size_reth_wei\":");
        push_compact_u256(out, row.size_reth_wei);
        out.push_str(",\"decision_sha256\":\"");
        if let Ok(hex) = std::str::from_utf8(&row.decision_sha256) {
            out.push_str(hex);
        }
        out.push_str("\",\"has_winner\":");
        push_json_bool(out, row.has_winner);
        if !row.has_winner {
            out.push_str(
                ",\"winner_route_family\":null,\"winner_route_id\":null,\"winner_venue\":null,\
                 \"winner_expected_net_profit_wei\":null,\"winner_max_bid_capacity_wei\":null,\
                 \"winner_policy_max_bribe_wei\":null,\"winner_estimated_gas\":null",
            );
        } else {
            out.push_str(",\"winner_route_family\":");
            match row.winner_route_family {
                Some(fam) => push_json_escaped_str(out, fam.as_str()),
                None => out.push_str("null"),
            }
            out.push_str(",\"winner_route_id\":");
            match row.winner_route_id.as_deref() {
                Some(rid) => push_json_escaped_str(out, rid),
                None => out.push_str("null"),
            }
            out.push_str(",\"winner_venue\":");
            match row.winner_venue.as_deref() {
                Some(v) => push_json_escaped_str(out, v),
                None => out.push_str("null"),
            }
            out.push_str(",\"winner_expected_net_profit_wei\":");
            push_compact_opt_signed_u512(out, row.winner_expected_net_profit_wei);
            out.push_str(",\"winner_max_bid_capacity_wei\":");
            push_compact_opt_u512(out, row.winner_max_bid_capacity_wei);
            out.push_str(",\"winner_policy_max_bribe_wei\":");
            push_compact_opt_u512(out, row.winner_policy_max_bribe_wei);
            out.push_str(",\"winner_estimated_gas\":");
            push_json_opt_u64(out, row.winner_estimated_gas);
        }
        out.push_str(",\"direct_best_eth_in_wei\":");
        push_compact_opt_u256(out, row.direct_best_eth_in_wei);
        out.push_str(",\"two_hop_eth_in_wei\":");
        push_compact_opt_u256(out, row.two_hop_eth_in_wei);
        out.push_str(",\"eth_redeemed_wei\":");
        push_compact_u256(out, row.eth_redeemed_wei);
        out.push_str(",\"capacity_eligible\":");
        push_json_bool(out, row.capacity_eligible);
        out.push('}');
    }

    out.push_str(
        "],\"execution_eligible\":false,\"release_permitted\":false,\
         \"promotion_evaluated\":false,\"counts_toward_direct_5bps_gate\":false}",
    );
}

/// Evaluate a multi-size rETH burn sweep in ONE pass and return a typed
/// [`RethJointBlockSizeSweepResponse`].
pub fn evaluate_reth_joint_block_size_sweep(
    req: &RethJointBlockSizeSweepRequest,
) -> Result<RethJointBlockSizeSweepResponse, RethJointBlockError> {
    let sweep = compute_reth_joint_block_size_sweep_parts(
        req.block_number,
        &req.block_hash,
        &req.collateral_epoch_id,
        &req.sweep_sizes_reth_wei,
        req.exchange_rate_wad,
        req.base_fee_wei,
        req.inventory_reth_wei,
        req.inventory_refill_cost_bps,
        req.min_net_profit_wei,
        req.max_bribe_share_bps,
        &req.direct_pools,
        req.wsteth_two_hop.clone(),
        req.pool_lifecycle_adjustments.as_ref(),
        req.max_collateral_eth_wei,
    )?;
    sweep_internal_to_response(sweep)
}

/// Evaluate a multi-size rETH burn sweep from raw request JSON and return ONLY the compact
/// zero-float sweep JSON (`oasis.rust-reth-joint-block-size-sweep.v1`).
pub fn evaluate_reth_joint_block_size_sweep_json(
    request_json: &str,
) -> Result<String, RethJointBlockError> {
    let req: RethJointBlockSizeSweepRequest = serde_json::from_str(request_json)
        .map_err(|err| RethJointBlockError::InvalidInput(err.to_string()))?;
    let sweep = compute_reth_joint_block_size_sweep(req)?;
    let mut out = String::with_capacity(800 + sweep.results.len() * 480);
    write_size_sweep_json(&mut out, &sweep);
    Ok(out)
}

/// FFI wire wrapper emitting `{"ok":true,"result":<size sweep JSON>}` in one pre-sized buffer.
pub fn evaluate_reth_joint_block_size_sweep_wire_json(
    request_json: &str,
) -> Result<String, RethJointBlockError> {
    let req: RethJointBlockSizeSweepRequest = serde_json::from_str(request_json)
        .map_err(|err| RethJointBlockError::InvalidInput(err.to_string()))?;
    let sweep = compute_reth_joint_block_size_sweep(req)?;
    let mut out = String::with_capacity(832 + sweep.results.len() * 480);
    out.push_str("{\"ok\":true,\"result\":");
    write_size_sweep_json(&mut out, &sweep);
    out.push('}');
    Ok(out)
}

pub fn evaluate_reth_joint_block_wire_json(
    req: RethJointBlockRequest,
) -> Result<String, RethJointBlockError> {
    #[derive(Serialize)]
    struct OkWrap<T: Serialize> {
        ok: bool,
        result: T,
    }

    let use_compact = req.compact_wire.unwrap_or(false);
    if !use_compact {
        let resp = evaluate_reth_joint_block_inner(req, false)?;
        return serde_json::to_string(&OkWrap {
            ok: true,
            result: &resp,
        })
        .map_err(|_| {
            RethJointBlockError::InvalidInput("response serialization failed".to_owned())
        });
    }

    // Turbo single-pass compact wire path: zero intermediate JSON serialization,
    // interned string & crossover tables, native arbitrary-precision JSON integers,
    // zero-allocation Copy arbiter metrics, and single pre-sized SHA-256 buffer.
    let core = compute_reth_joint_block_core(req)?;
    let prepared = &core.prepared;
    let validated_candidates = &prepared.candidates;
    let eth_redeemed_wei = core.eth_redeemed_wei;
    let precomps = &core.precomps;
    let xovers = &core.xovers;
    let primary_dec = &core.primary_dec;
    let stress_decs = &core.stress_decs;
    let family_crossovers: Vec<(String, usize)> = core
        .family_crossovers
        .iter()
        .map(|&(fam_a, fam_b, x_idx)| (format!("{fam_a}__vs__{fam_b}"), x_idx))
        .collect();

    let mut strtab = StrTab::with_capacity(32);
    let mut out = String::with_capacity(13_312);

    out.push_str("{\"ok\":true,\"result\":{\"schema\":\"");
    out.push_str(RETH_JOINT_BLOCK_COMPACT_SCHEMA);

    // 1. meta (11 elements)
    out.push_str("\",\"meta\":[");
    push_u64_dec(&mut out, prepared.block_number);
    out.push(',');
    push_u64_dec(&mut out, strtab.intern(&prepared.norm_hash) as u64);
    out.push(',');
    push_u64_dec(&mut out, strtab.intern(&prepared.clean_epoch) as u64);
    out.push(',');
    push_compact_u256(&mut out, prepared.probe_size_reth_wei);
    out.push(',');
    push_compact_u256(&mut out, prepared.exchange_rate_wad);
    out.push(',');
    push_compact_u256(&mut out, prepared.base_fee_wei);
    out.push(',');
    push_compact_u256(&mut out, prepared.inventory_reth_wei);
    out.push(',');
    push_u64_dec(&mut out, u64::from(prepared.inventory_refill_cost_bps));
    out.push(',');
    push_compact_u256(&mut out, prepared.min_net_profit_wei);
    out.push(',');
    push_u64_dec(&mut out, u64::from(prepared.max_bribe_share_bps));
    out.push(',');
    push_compact_u256(&mut out, eth_redeemed_wei);

    // 2. direct_quotes (list of 10-element tuples)
    out.push_str("],\"direct_quotes\":[");
    for (idx, q) in prepared.direct_quotes.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        out.push('[');
        push_u64_dec(&mut out, strtab.intern(&q.pool_id) as u64);
        out.push(',');
        push_u64_dec(&mut out, strtab.intern(&q.venue) as u64);
        out.push(',');
        push_compact_opt_u256(&mut out, q.eth_in_wei);
        out.push(',');
        push_u64_dec(&mut out, strtab.intern(q.status) as u64);
        out.push(',');
        push_json_bool(&mut out, q.executable_in_active_tick);
        out.push(',');
        push_json_bool(&mut out, q.crosses_active_tick);
        out.push(',');
        push_compact_opt_u256(&mut out, q.effective_cost_wad);
        out.push(',');
        push_json_opt_i64(&mut out, q.spread_bps);
        out.push(',');
        push_compact_opt_u256(&mut out, q.max_in_tick_reth_wei);
        out.push(',');
        push_compact_opt_u256(&mut out, q.sqrt_price_next);
        out.push(']');
    }

    // 3. wsteth_two_hop (18-element flat tuple: 11 hdr + w_meta + w_rm, w_u, w_ou, w_s, w_os, w_fs)
    let wst = &prepared.wsteth_resp;
    out.push_str("],\"wsteth_two_hop\":[");
    push_u64_dec(&mut out, strtab.intern(wst.eth_in_unit) as u64);
    out.push(',');
    push_u64_dec(&mut out, strtab.intern(wst.wsteth_intermediate_unit) as u64);
    out.push(',');
    push_u64_dec(&mut out, strtab.intern(wst.reth_out_unit) as u64);
    out.push(',');
    push_u64_dec(&mut out, strtab.intern(wst.leg1_pool_id) as u64);
    out.push(',');
    push_u64_dec(&mut out, strtab.intern(EKUBO_ETH_WSTETH_VENUE) as u64);
    out.push(',');
    push_u64_dec(&mut out, EKUBO_ETH_WSTETH_FEE_U64);
    out.push(',');
    push_u64_dec(&mut out, strtab.intern(wst.leg2_pool_ids[0]) as u64);
    out.push(',');
    push_u64_dec(&mut out, strtab.intern(wst.leg2_pool_ids[1]) as u64);
    out.push(',');
    push_u64_dec(
        &mut out,
        strtab.intern(UNIV4_WSTETH_RETH_SECONDARY_VENUE) as u64,
    );
    out.push(',');
    push_u64_dec(
        &mut out,
        strtab.intern(UNIV4_WSTETH_RETH_PRIMARY_VENUE) as u64,
    );
    out.push(',');
    push_u64_dec(&mut out, wst.max_ticks as u64);
    out.push_str(",[");

    // wsteth meta (9 elements)
    let first_pq = wst
        .results
        .first()
        .and_then(|r| r.pool_quotes.get(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS[0]));
    let ex_rate = first_pq.and_then(|q| q.exchange_rate_wad);
    let gas_used = first_pq.and_then(|q| q.gas_used);
    let base_fee = first_pq.and_then(|q| q.base_fee_wei);
    let gas_cost = wst.results.iter().find_map(|r| {
        r.pool_quotes.values().find_map(|q| {
            if q.status == "quoted" {
                q.gas_cost_wei
            } else {
                None
            }
        })
    });
    let first_be = wst.results.iter().find_map(|r| r.gas_breakeven.as_ref());

    push_compact_opt_u256(&mut out, ex_rate);
    out.push(',');
    push_json_opt_u64(&mut out, gas_used);
    out.push(',');
    push_compact_opt_u256(&mut out, base_fee);
    out.push(',');
    push_compact_opt_u256(&mut out, gas_cost);
    out.push(',');
    push_json_opt_u64(&mut out, first_be.map(|b| b.atomic_gas_used));
    out.push(',');
    push_json_opt_u64(&mut out, first_be.map(|b| b.competitor_gas_used));
    out.push(',');
    push_compact_opt_u256(&mut out, first_be.map(|b| b.atomic_gas_cost_wei));
    out.push(',');
    push_compact_opt_u256(&mut out, first_be.map(|b| b.competitor_gas_cost_wei));
    out.push(',');
    push_compact_opt_signed_u256(&mut out, first_be.map(|b| b.gas_savings_wei));

    let n_wrows = wst.results.len();
    let mut wbufs = FlatWstethBufs {
        w_rm: String::with_capacity(n_wrows * 16),
        w_u: String::with_capacity(n_wrows * 176),
        w_ou: String::with_capacity(n_wrows * 128),
        w_s: String::with_capacity(n_wrows * 36),
        w_os: String::with_capacity(n_wrows * 80),
        w_fs: String::with_capacity(n_wrows * 8),
    };
    for row in &wst.results {
        let p0 = row
            .pool_quotes
            .get(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS[0])
            .ok_or_else(|| {
                RethJointBlockError::InvalidInput(
                    "missing canonical secondary pool quote".to_owned(),
                )
            })?;
        let p1 = row
            .pool_quotes
            .get(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS[1])
            .ok_or_else(|| {
                RethJointBlockError::InvalidInput("missing canonical primary pool quote".to_owned())
            })?;
        let sel_slot = row.selected_v4_pool_id.and_then(|pid| {
            CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS
                .iter()
                .position(|&c| c == pid)
        });
        let row_eth_red = p0.eth_redeemed_wei.or(p1.eth_redeemed_wei);

        push_comma_if_nonempty(&mut wbufs.w_u);
        push_compact_u256(&mut wbufs.w_u, row.reth_out_wei);
        push_comma_if_nonempty(&mut wbufs.w_ou);
        push_compact_opt_u256(&mut wbufs.w_ou, row_eth_red);

        let m0 = push_flat_wsteth_pool_quote(&mut wbufs, p0, &mut strtab)?;
        let m1 = push_flat_wsteth_pool_quote(&mut wbufs, p1, &mut strtab)?;

        let be_fl: i64 = match row.gas_breakeven.as_ref() {
            Some(be) => {
                push_comma_if_nonempty(&mut wbufs.w_s);
                push_compact_signed_u256(&mut wbufs.w_s, be.atomic_net_before_bribe_wei);
                wbufs.w_s.push(',');
                push_compact_signed_u256(&mut wbufs.w_s, be.competitor_net_before_bribe_wei);

                push_comma_if_nonempty(&mut wbufs.w_u);
                push_u64_dec(&mut wbufs.w_u, be.atomic_breakeven_spread_bps);
                wbufs.w_u.push(',');
                push_u64_dec(&mut wbufs.w_u, be.competitor_breakeven_spread_bps);

                i64::from(be.atomic_profitable) | (i64::from(be.competitor_profitable) << 1)
            }
            None => -1,
        };

        push_comma_if_nonempty(&mut wbufs.w_rm);
        match sel_slot {
            Some(s) => push_u64_dec(&mut wbufs.w_rm, s as u64),
            None => wbufs.w_rm.push_str("-1"),
        }
        wbufs.w_rm.push(',');
        push_u64_dec(&mut wbufs.w_rm, row.quoted_pool_count as u64);
        wbufs.w_rm.push(',');
        push_u64_dec(&mut wbufs.w_rm, strtab.intern(row.status) as u64);
        wbufs.w_rm.push(',');
        push_u64_dec(&mut wbufs.w_rm, m0);
        wbufs.w_rm.push(',');
        push_u64_dec(&mut wbufs.w_rm, m1);
        wbufs.w_rm.push(',');
        push_i64_dec(&mut wbufs.w_rm, be_fl);
    }

    out.push_str("],[");
    out.push_str(&wbufs.w_rm);
    out.push_str("],[");
    out.push_str(&wbufs.w_u);
    out.push_str("],[");
    out.push_str(&wbufs.w_ou);
    out.push_str("],[");
    out.push_str(&wbufs.w_s);
    out.push_str("],[");
    out.push_str(&wbufs.w_os);
    out.push_str("],[");
    out.push_str(&wbufs.w_fs);
    out.push_str("]],\"arbiter\":[[");

    // 4a. arbiter candidates (list of 17-element tuples; appends gross_spread_wei & inventory_ok ONCE)
    for (idx, (c, pre)) in validated_candidates.iter().zip(precomps.iter()).enumerate() {
        if idx > 0 {
            out.push(',');
        }
        out.push('[');
        push_u64_dec(&mut out, strtab.intern(&c.route_id) as u64);
        out.push(',');
        push_u64_dec(&mut out, strtab.intern(c.route_family.as_str()) as u64);
        out.push(',');
        push_u64_dec(&mut out, strtab.intern(c.path_tier.as_str()) as u64);
        out.push(',');
        push_u64_dec(&mut out, strtab.intern(&c.venue) as u64);
        out.push_str(",[");
        for (pidx, pid) in c.pool_ids.iter().enumerate() {
            if pidx > 0 {
                out.push(',');
            }
            push_u64_dec(&mut out, strtab.intern(pid) as u64);
        }
        out.push_str("],");
        push_compact_u256(&mut out, c.eth_in_wei);
        out.push(',');
        push_u64_dec(&mut out, c.gas_used);
        out.push(',');
        push_compact_u256(&mut out, c.bribe_wei);
        out.push(',');
        push_compact_u256(&mut out, c.extra_cost_wei);
        out.push(',');
        push_compact_u256(&mut out, c.opportunity_cost_wei);
        out.push(',');
        push_u64_dec(&mut out, u64::from(c.win_prob_bps));
        out.push(',');
        push_u64_dec(&mut out, u64::from(c.revert_prob_bps));
        out.push(',');
        push_u64_dec(&mut out, c.revert_gas_used);
        out.push(',');
        push_u64_dec(&mut out, c.effective_revert_gas_used);
        out.push(',');
        push_compact_u256(&mut out, c.requires_inventory_reth_wei);
        out.push(',');
        push_compact_signed_u512(&mut out, pre.gross_spread_wei);
        out.push(',');
        push_json_bool(&mut out, pre.inventory_ok);
        out.push(']');
    }

    // 4b. interned crossovers table (each unique crossover serialized ONCE)
    out.push_str("],[");
    for (idx, xv) in xovers.items.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        push_compact_crossover_tuple(&mut out, xv, &mut strtab);
    }

    // 4c. decision headers (primary at [0], stress at [1..]) + flat eval buffers (a_eu, a_es, a_ef)
    let total_evals: usize = (1 + stress_decs.len()) * validated_candidates.len();
    let mut a_eu = String::with_capacity(total_evals * 64);
    let mut a_es = String::with_capacity(total_evals * 24);
    let mut a_ef = String::with_capacity(total_evals * 6);

    out.push_str("],[");
    push_compact_decision_hdr(&mut out, primary_dec);
    for m in primary_dec.ranked.iter().chain(primary_dec.rejected.iter()) {
        push_flat_eval_metric(&mut a_eu, &mut a_es, &mut a_ef, m, &mut strtab);
    }
    for sd in stress_decs {
        out.push(',');
        push_compact_decision_hdr(&mut out, sd);
        for m in sd.ranked.iter().chain(sd.rejected.iter()) {
            push_flat_eval_metric(&mut a_eu, &mut a_es, &mut a_ef, m, &mut strtab);
        }
    }
    out.push_str("],[");
    out.push_str(&a_eu);
    out.push_str("],[");
    out.push_str(&a_es);
    out.push_str("],[");
    out.push_str(&a_ef);

    // 4d. family_crossovers (list of [pair_key_si, xover_idx])
    out.push_str("],[");
    for (idx, (pk, x_idx)) in family_crossovers.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        out.push('[');
        push_u64_dec(&mut out, strtab.intern(pk) as u64);
        out.push(',');
        push_u64_dec(&mut out, *x_idx as u64);
        out.push(']');
    }
    out.push_str("]],\"lifecycle_adjusted_pool_ids\":[");

    // 5. lifecycle_adjusted_pool_ids
    for (idx, pid) in prepared.lifecycle_adjusted_pool_ids.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        push_u64_dec(&mut out, strtab.intern(pid) as u64);
    }
    out.push_str(
        "],\"execution_eligible\":false,\"release_permitted\":false,\
         \"promotion_evaluated\":false,\"counts_toward_direct_5bps_gate\":false,\"strs\":[",
    );
    for (idx, s) in strtab.strs.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        push_json_escaped_str(&mut out, s);
    }
    out.push_str("]}}");
    Ok(out)
}

// --------------------------------------------------------------------------- unit tests

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cl_depth::{
        EKUBO_ETH_RETH_FEE_U64, EKUBO_ETH_RETH_VENUE, ekubo_tick_to_fixed_sqrt_ratio_x128,
        ekubo_to_fixed_x128, uniswap_tick_to_sqrt_price_x96,
    };
    use crate::reth_arbiter::{
        RethArbiterCandidateInput, RethArbiterRequest, evaluate_reth_arbiter,
    };
    use crate::wsteth_two_hop::{
        EKUBO_CORE, EKUBO_ETH_WSTETH_FEE_U64, EKUBO_ETH_WSTETH_POOL_CONFIG,
        EKUBO_ETH_WSTETH_POOL_ID, EKUBO_ETH_WSTETH_TICK_SPACING, EKUBO_ETH_WSTETH_VENUE,
        RETH_TOKEN, UNIV4_POOL_MANAGER, UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        UNIV4_WSTETH_RETH_PRIMARY_POOL_ID, UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        UNIV4_WSTETH_RETH_PRIMARY_VENUE, UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        UNIV4_WSTETH_RETH_SECONDARY_POOL_ID, UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        UNIV4_WSTETH_RETH_SECONDARY_VENUE, WSTETH_TOKEN, WSTETH_TWO_HOP_SCHEMA, ZERO_ADDRESS,
    };
    use serde_json::{Value, json};

    const BLK_NUM: u64 = 26_734_269;
    const BLK_HASH: &str = "0x000000000000000000000000000000000000000000000000000000000197e8ad";
    const RATE_WAD: u128 = 1_178_627_113_708_307_255;
    const PROBE_0_1_RETH: u128 = 100_000_000_000_000_000;

    fn c1_pool_id() -> String {
        format!(
            "0x{:016x}{:016x}{:016x}{:016x}",
            13_955_798_814_311_220_176u64,
            16_885_409_497_168_899_512u64,
            12_173_714_113_445_280_548u64,
            13_971_025_024_010_188_609u64,
        )
    }

    fn e8_pool_id() -> String {
        format!(
            "0x{:016x}{:016x}{:016x}{:016x}",
            16_775_233_306_721_124_123u64,
            1_491_390_875_389_027_926u64,
            10_651_814_453_316_357_695u64,
            10_462_746_070_625_553_699u64,
        )
    }

    fn encode_ekubo_raw_mid(tick: i32) -> (u128, U256) {
        let lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick).unwrap();
        let hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1).unwrap();
        let sum = lo.checked_add(hi).unwrap();
        let mid = sum.checked_shr(1).unwrap();
        let bits = 1u128;
        let shift = 2u32 + 32u32 * (bits as u32);
        let mantissa = mid.checked_shr(shift).unwrap().to_u128().unwrap();
        let raw = (bits << 94) | mantissa;
        let fixed = ekubo_to_fixed_x128(raw).unwrap();
        (raw, fixed)
    }

    fn sample_direct_pools_json(e8_liq: u128, e8_usable: bool) -> Value {
        let (ek_raw, ek_fixed) = encode_ekubo_raw_mid(-151_500);
        let c1_lo = uniswap_tick_to_sqrt_price_x96(-1_525).unwrap();
        let c1_hi = uniswap_tick_to_sqrt_price_x96(-1_524).unwrap();
        let c1_mid = c1_lo.checked_add(c1_hi).unwrap().checked_shr(1).unwrap();
        let e8_lo = uniswap_tick_to_sqrt_price_x96(-1_520).unwrap();
        let e8_hi = uniswap_tick_to_sqrt_price_x96(-1_519).unwrap();
        let e8_mid = e8_lo.checked_add(e8_hi).unwrap().checked_shr(1).unwrap();

        let e8_entry = if e8_usable {
            json!({
                "venue": "univ4_eth_reth_e8cd99d0",
                "usable": true,
                "orientation": "eth_reth",
                "protocol": "univ4",
                "tick": -1_520,
                "tick_spacing": 10,
                "liquidity": e8_liq.to_string(),
                "sqrt_price_x96": e8_mid.to_dec_string(),
                "fee_pips": 500,
                "protocol_fee": 102_425,
                "pool_id": e8_pool_id()
            })
        } else {
            json!({
                "venue": "univ4_eth_reth_e8cd99d0",
                "usable": false,
                "orientation": "eth_reth",
                "protocol": "univ4",
                "tick_spacing": 10,
                "pool_id": e8_pool_id()
            })
        };

        json!([
            {
                "venue": EKUBO_ETH_RETH_VENUE,
                "usable": true,
                "orientation": "eth_reth",
                "protocol": "ekubo",
                "tick": -151_500,
                "tick_spacing": 1000,
                "liquidity": "50000000000000000000000",
                "fixed_sqrt_ratio_x128": ek_fixed.to_dec_string(),
                "sqrt_ratio_raw": ek_raw.to_string(),
                "fee_u64": EKUBO_ETH_RETH_FEE_U64.to_string(),
                "pool_id": EKUBO_ETH_RETH_POOL_ID
            },
            {
                "venue": "univ4_eth_reth_c1acf514",
                "usable": true,
                "orientation": "eth_reth",
                "protocol": "univ4",
                "tick": -1_525,
                "tick_spacing": 205,
                "liquidity": "25000000000000000000000",
                "sqrt_price_x96": c1_mid.to_dec_string(),
                "fee_pips": 20_500,
                "protocol_fee": 4_097_000,
                "pool_id": c1_pool_id()
            },
            e8_entry
        ])
    }

    fn sample_wsteth_req_json(sizes: &[u128], usable: bool) -> Value {
        let size_strs: Vec<String> = sizes.iter().map(ToString::to_string).collect();
        json!({
            "ekubo_pool": {
                "pool_id": EKUBO_ETH_WSTETH_POOL_ID,
                "venue": EKUBO_ETH_WSTETH_VENUE,
                "protocol": "ekubo",
                "address": EKUBO_CORE,
                "orientation": "eth_wsteth",
                "token0": ZERO_ADDRESS,
                "token1": WSTETH_TOKEN,
                "pool_config": EKUBO_ETH_WSTETH_POOL_CONFIG,
                "tick_spacing": EKUBO_ETH_WSTETH_TICK_SPACING,
                "fee_u64": EKUBO_ETH_WSTETH_FEE_U64.to_string(),
                "sqrt_ratio_raw": "37507896968367369079062658470",
                "fixed_sqrt_ratio_x128": "304098396362563123369168418422101377024",
                "tick": -224_849,
                "liquidity": "1280718491661846044347444",
                "usable": usable,
                "status": if usable { "ok" } else { "pool_unusable" }
            },
            "v4_pools": [
                {
                    "pool_id": UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                    "venue": UNIV4_WSTETH_RETH_PRIMARY_VENUE,
                    "protocol": "univ4",
                    "address": UNIV4_POOL_MANAGER,
                    "orientation": "wsteth_reth",
                    "currency0": WSTETH_TOKEN,
                    "currency1": RETH_TOKEN,
                    "hooks": ZERO_ADDRESS,
                    "lp_fee_pips": UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
                    "protocol_fee": 102_425,
                    "swap_fee_pips": 125,
                    "tick_spacing": UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
                    "sqrt_price_x96": "82344928861601755522932526453",
                    "tick": 771,
                    "liquidity": "22736421999769337835184",
                    "usable": usable,
                    "status": if usable { "ok" } else { "pool_unusable" }
                },
                {
                    "pool_id": UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
                    "venue": UNIV4_WSTETH_RETH_SECONDARY_VENUE,
                    "protocol": "univ4",
                    "address": UNIV4_POOL_MANAGER,
                    "orientation": "wsteth_reth",
                    "currency0": WSTETH_TOKEN,
                    "currency1": RETH_TOKEN,
                    "hooks": ZERO_ADDRESS,
                    "lp_fee_pips": UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
                    "protocol_fee": 1_638_800,
                    "swap_fee_pips": 2_899,
                    "tick_spacing": UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
                    "sqrt_price_x96": "82381538302586703777898095756",
                    "tick": 780,
                    "liquidity": "6439470205406877788495",
                    "usable": usable,
                    "status": if usable { "ok" } else { "pool_unusable" }
                }
            ],
            "reth_out_sizes_wei": size_strs,
            "exchange_rate_wad": RATE_WAD.to_string(),
            "gas_used": DEFAULT_WSTETH_TWO_HOP_GAS,
            "base_fee_wei": "1671000"
        })
    }

    fn sample_request_json() -> Value {
        json!({
            "block_number": BLK_NUM,
            "block_hash": BLK_HASH,
            "collateral_epoch_id": "block:26734269:probe:100000000000000000",
            "probe_size_reth_wei": PROBE_0_1_RETH.to_string(),
            "exchange_rate_wad": RATE_WAD.to_string(),
            "base_fee_wei": "1671000",
            "inventory_reth_wei": "0",
            "inventory_refill_cost_bps": 5,
            "min_net_profit_wei": "1",
            "max_bribe_share_bps": 9_500,
            "stress_base_fees_wei": ["50000000", "300000000", "600000000", "2000000000"],
            "include_crossovers": true,
            "direct_pools": sample_direct_pools_json(60_000_000_000_000_000_000_000u128, true),
            "wsteth_two_hop": sample_wsteth_req_json(
                &[10_000_000_000_000_000u128, PROBE_0_1_RETH, 1_000_000_000_000_000_000u128],
                true
            )
        })
    }

    #[test]
    fn joint_block_all_three_stages_quoted_and_low_base_fee_selects_wsteth() {
        let req: RethJointBlockRequest = serde_json::from_value(sample_request_json()).unwrap();
        let resp = evaluate_reth_joint_block(&req).unwrap();

        assert_eq!(resp.schema, RETH_JOINT_BLOCK_SCHEMA);
        assert!(!resp.execution_eligible);
        assert!(!resp.release_permitted);
        assert!(!resp.promotion_evaluated);
        assert!(!resp.counts_toward_direct_5bps_gate);

        assert_eq!(resp.direct_quotes.len(), 3);
        assert!(resp.direct_quotes.iter().all(|q| q.status == "quoted"));
        assert!(resp.direct_quotes.iter().all(|q| q.eth_in_wei.is_some()));
        assert_eq!(resp.wsteth_two_hop.schema, WSTETH_TWO_HOP_SCHEMA);
        assert_eq!(resp.wsteth_two_hop.results.len(), 3);

        // 3 direct + 2 wsteth_two_hop candidates (no inventory).
        assert_eq!(resp.candidates.len(), 5);
        assert_eq!(
            resp.decision.selected_route_id.as_deref(),
            Some("wsteth_two_hop:0xf24af07c")
        );
        assert_eq!(
            resp.decision.selected_route_family,
            Some(RouteFamily::WstethTwoHop)
        );
        assert_eq!(resp.decision.decision_sha256.len(), 64);
        assert_eq!(resp.stress_regimes.len(), 4);
        assert!(
            resp.family_crossovers
                .contains_key("direct_single__vs__wsteth_two_hop")
        );
        assert!(resp.lifecycle_adjusted_pool_ids.is_empty());
    }

    #[test]
    fn joint_block_shallow_e8cd99d0_multi_tick_boundary_and_unusable_pool() {
        // Shallow e8cd99d0 -> multi_tick_boundary (active tick cannot satisfy 0.1 rETH).
        let mut req_val = sample_request_json();
        req_val["direct_pools"] = sample_direct_pools_json(1_000_000_000_000u128, true);
        let req: RethJointBlockRequest = serde_json::from_value(req_val).unwrap();
        let resp = evaluate_reth_joint_block(&req).unwrap();

        assert_eq!(resp.direct_quotes[0].status, "quoted");
        assert_eq!(resp.direct_quotes[1].status, "quoted");
        assert_eq!(resp.direct_quotes[2].status, "multi_tick_boundary");
        assert!(resp.direct_quotes[2].eth_in_wei.is_none());
        assert!(!resp.direct_quotes[2].executable_in_active_tick);
        assert!(resp.direct_quotes[2].crosses_active_tick);
        assert_eq!(resp.candidates.len(), 4);

        // Unusable e8cd99d0 -> pool_unusable.
        let mut req_unusable = sample_request_json();
        req_unusable["direct_pools"] = sample_direct_pools_json(0, false);
        let req2: RethJointBlockRequest = serde_json::from_value(req_unusable).unwrap();
        let resp2 = evaluate_reth_joint_block(&req2).unwrap();
        assert_eq!(resp2.direct_quotes[2].status, "pool_unusable");
        assert!(resp2.direct_quotes[2].eth_in_wei.is_none());
        assert!(!resp2.direct_quotes[2].executable_in_active_tick);
        assert!(!resp2.direct_quotes[2].crosses_active_tick);
        assert!(resp2.direct_quotes[2].max_in_tick_reth_wei.is_none());
        assert_eq!(resp2.candidates.len(), 4);
    }

    #[test]
    fn joint_block_light_inventory_added_with_exact_refill_cost_and_wins_high_base_fee() {
        let mut req_val = sample_request_json();
        req_val["inventory_reth_wei"] = json!(PROBE_0_1_RETH.to_string());
        req_val["inventory_refill_cost_bps"] = json!(5);
        req_val["base_fee_wei"] = json!("5000000000"); // 5 Gwei -> light_inventory gas advantage wins
        let req: RethJointBlockRequest = serde_json::from_value(req_val).unwrap();
        let resp = evaluate_reth_joint_block(&req).unwrap();

        assert_eq!(resp.candidates.len(), 6);
        let light = resp
            .candidates
            .iter()
            .find(|c| c.route_id == "light_inventory")
            .unwrap();
        let best_dex_eth_in = resp
            .candidates
            .iter()
            .filter(|c| c.route_id != "light_inventory")
            .map(|c| c.eth_in_wei)
            .min()
            .unwrap();
        let expected_refill = mul_div_up(
            best_dex_eth_in,
            U256::from_u64(5),
            U256::from_u64(BPS_DENOM_U64),
        )
        .unwrap();
        assert_eq!(light.eth_in_wei, best_dex_eth_in);
        assert_eq!(light.extra_cost_wei, expected_refill);
        assert_eq!(light.gas_used, DEFAULT_LIGHT_INVENTORY_GAS);
        assert_eq!(light.requires_inventory_reth_wei, req.probe_size_reth_wei);
        assert_eq!(
            resp.decision.selected_route_id.as_deref(),
            Some("light_inventory")
        );
        assert_eq!(resp.family_crossovers.len(), 3);

        // Zero refill bps -> extra_cost_wei == 0.
        let mut req_zero = sample_request_json();
        req_zero["inventory_reth_wei"] = json!(PROBE_0_1_RETH.to_string());
        req_zero["inventory_refill_cost_bps"] = json!(0);
        let resp_zero =
            evaluate_reth_joint_block(&serde_json::from_value(req_zero).unwrap()).unwrap();
        let light_zero = resp_zero
            .candidates
            .iter()
            .find(|c| c.route_id == "light_inventory")
            .unwrap();
        assert_eq!(light_zero.extra_cost_wei, U256::ZERO);

        // Inventory strictly below probe_size_reth_wei -> light_inventory omitted.
        let mut req_short = sample_request_json();
        req_short["inventory_reth_wei"] = json!((PROBE_0_1_RETH - 1).to_string());
        let resp_short =
            evaluate_reth_joint_block(&serde_json::from_value(req_short).unwrap()).unwrap();
        assert!(
            resp_short
                .candidates
                .iter()
                .all(|c| c.route_id != "light_inventory")
        );
    }

    #[test]
    fn joint_block_pool_lifecycle_adjustments_flip_winner_to_direct_fast_path() {
        let mut req_val = sample_request_json();
        req_val["pool_lifecycle_adjustments"] = json!({
            EKUBO_ETH_RETH_POOL_ID: {
                "win_prob_bps": 9_000,
                "revert_prob_bps": 250,
                "revert_gas_used": 95_000,
                "opportunity_cost_wei": "1000"
            },
            c1_pool_id(): {
                "win_prob_bps": 3_000,
                "revert_prob_bps": 1_750
            },
            e8_pool_id(): {
                "win_prob_bps": 4_000,
                "revert_prob_bps": 1_500
            },
            UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: {
                "win_prob_bps": 2_000,
                "revert_prob_bps": 2_000
            },
            UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: {
                "win_prob_bps": 1_500,
                "revert_prob_bps": 2_125
            }
        });
        let req: RethJointBlockRequest = serde_json::from_value(req_val).unwrap();
        let resp = evaluate_reth_joint_block(&req).unwrap();

        assert_eq!(
            resp.decision.selected_route_id.as_deref(),
            Some("direct_single:ekubo_eth_reth_964a1828")
        );
        let ek = resp
            .candidates
            .iter()
            .find(|c| c.route_id == "direct_single:ekubo_eth_reth_964a1828")
            .unwrap();
        assert_eq!(ek.win_prob_bps, 9_000);
        assert_eq!(ek.revert_prob_bps, 250);
        assert_eq!(ek.revert_gas_used, 95_000);
        assert_eq!(ek.effective_revert_gas_used, 95_000);
        assert_eq!(ek.opportunity_cost_wei, U256::from_u64(1_000));

        let prim = resp
            .candidates
            .iter()
            .find(|c| c.route_id == "wsteth_two_hop:0xf24af07c")
            .unwrap();
        assert_eq!(prim.win_prob_bps, 2_000);
        assert_eq!(prim.revert_prob_bps, 2_000);
        // When revert_gas_used omitted, effective_revert_gas_used falls back to gas_used.
        assert_eq!(prim.revert_gas_used, 0);
        assert_eq!(prim.effective_revert_gas_used, DEFAULT_WSTETH_TWO_HOP_GAS);

        let mut expected_adj = vec![
            UNIV4_WSTETH_RETH_SECONDARY_POOL_ID.to_owned(),
            EKUBO_ETH_RETH_POOL_ID.to_owned(),
            c1_pool_id(),
            e8_pool_id(),
            UNIV4_WSTETH_RETH_PRIMARY_POOL_ID.to_owned(),
        ];
        expected_adj.sort();
        assert_eq!(resp.lifecycle_adjusted_pool_ids, expected_adj);
    }

    #[test]
    fn joint_block_include_crossovers_false_clears_family_crossovers() {
        let mut req_val = sample_request_json();
        req_val["include_crossovers"] = json!(false);
        let req: RethJointBlockRequest = serde_json::from_value(req_val).unwrap();
        let resp = evaluate_reth_joint_block(&req).unwrap();
        assert!(resp.family_crossovers.is_empty());
        assert_eq!(resp.stress_regimes.len(), 4);
    }

    #[test]
    fn joint_block_zero_candidates_when_all_pools_unusable() {
        let mut req_val = sample_request_json();
        req_val["inventory_reth_wei"] = json!(PROBE_0_1_RETH.to_string());
        req_val["direct_pools"] = json!([
            {
                "venue": EKUBO_ETH_RETH_VENUE,
                "usable": false,
                "orientation": "eth_reth",
                "protocol": "ekubo",
                "tick_spacing": 1000,
                "pool_id": EKUBO_ETH_RETH_POOL_ID
            }
        ]);
        req_val["wsteth_two_hop"] = sample_wsteth_req_json(&[PROBE_0_1_RETH], false);
        let req: RethJointBlockRequest = serde_json::from_value(req_val).unwrap();
        let resp = evaluate_reth_joint_block(&req).unwrap();

        assert_eq!(resp.direct_quotes[0].status, "pool_unusable");
        assert!(resp.candidates.is_empty());
        assert!(!resp.decision.has_eligible_route);
        assert!(resp.decision.selected.is_none());
        assert!(resp.family_crossovers.is_empty());
        assert_eq!(resp.decision.decision_sha256.len(), 64);
    }

    #[test]
    fn joint_block_assigns_exact_canonical_gas_constants_per_pool_type() {
        let mut req_val = sample_request_json();
        req_val["inventory_reth_wei"] = json!(PROBE_0_1_RETH.to_string());
        let req: RethJointBlockRequest = serde_json::from_value(req_val).unwrap();
        let resp = evaluate_reth_joint_block(&req).unwrap();

        let by_id: HashMap<&str, &RethBurnRouteCandidate> = resp
            .candidates
            .iter()
            .map(|c| (c.route_id.as_str(), c))
            .collect();
        assert_eq!(
            by_id["direct_single:ekubo_eth_reth_964a1828"].gas_used,
            DEFAULT_DIRECT_EKUBO_GAS
        );
        assert_eq!(
            by_id["direct_single:univ4_eth_reth_c1acf514"].gas_used,
            DEFAULT_DIRECT_UNIV4_GAS
        );
        assert_eq!(
            by_id["direct_single:univ4_eth_reth_e8cd99d0"].gas_used,
            DEFAULT_DIRECT_UNIV4_GAS
        );
        assert_eq!(
            by_id["wsteth_two_hop:0xf24af07c"].gas_used,
            DEFAULT_WSTETH_TWO_HOP_GAS
        );
        assert_eq!(
            by_id["wsteth_two_hop:0x5a28ed79"].gas_used,
            DEFAULT_WSTETH_TWO_HOP_GAS
        );
        assert_eq!(
            by_id["light_inventory"].gas_used,
            DEFAULT_LIGHT_INVENTORY_GAS
        );
    }

    #[test]
    fn joint_block_compact_wire_and_verbose_wire_match_sha256_and_schemas() {
        let verbose_req: RethJointBlockRequest =
            serde_json::from_value(sample_request_json()).unwrap();
        let verbose_str = evaluate_reth_joint_block_wire_json(verbose_req).unwrap();
        let verbose_val: Value = serde_json::from_str(&verbose_str).unwrap();
        assert_eq!(verbose_val["ok"], true);
        assert_eq!(verbose_val["result"]["schema"], RETH_JOINT_BLOCK_SCHEMA);
        assert_eq!(
            verbose_val["result"]["wsteth_two_hop"]["schema"],
            WSTETH_TWO_HOP_SCHEMA
        );

        let mut compact_json = sample_request_json();
        compact_json["compact_wire"] = json!(true);
        let compact_req: RethJointBlockRequest = serde_json::from_value(compact_json).unwrap();
        let compact_str = evaluate_reth_joint_block_wire_json(compact_req).unwrap();
        let compact_val: Value = serde_json::from_str(&compact_str).unwrap();
        assert_eq!(compact_val["ok"], true);
        assert_eq!(
            compact_val["result"]["schema"],
            RETH_JOINT_BLOCK_COMPACT_SCHEMA
        );
        assert!(compact_val["result"]["strs"].is_array());
        assert!(compact_val["result"]["wsteth_two_hop"].is_array());
        assert_eq!(
            compact_val["result"]["wsteth_two_hop"]
                .as_array()
                .unwrap()
                .len(),
            18
        );
        assert!(compact_val["result"]["arbiter"].is_array());
        assert_eq!(
            compact_val["result"]["arbiter"].as_array().unwrap().len(),
            7
        );
        assert_eq!(
            compact_val["result"]["arbiter"][2][0][4],
            verbose_val["result"]["decision"]["decision_sha256"]
        );
        assert_eq!(compact_val["result"]["execution_eligible"], false);
        assert_eq!(compact_val["result"]["release_permitted"], false);
        assert_eq!(compact_val["result"]["promotion_evaluated"], false);
        assert_eq!(
            compact_val["result"]["counts_toward_direct_5bps_gate"],
            false
        );
        assert!(compact_str.len() * 10 < verbose_str.len());
    }

    #[test]
    fn joint_block_decision_sha256_matches_direct_reth_arbiter_call() {
        let req: RethJointBlockRequest = serde_json::from_value(sample_request_json()).unwrap();
        let resp = evaluate_reth_joint_block(&req).unwrap();

        let arbiter_inputs: Vec<RethArbiterCandidateInput> = resp
            .candidates
            .iter()
            .map(|c| RethArbiterCandidateInput {
                route_id: c.route_id.clone(),
                route_family: c.route_family.as_str().to_owned(),
                path_tier: c.path_tier.as_str().to_owned(),
                venue: c.venue.clone(),
                pool_ids: c.pool_ids.clone(),
                reth_burn_wei: c.reth_burn_wei,
                eth_in_wei: c.eth_in_wei,
                gas_used: c.gas_used,
                bribe_wei: c.bribe_wei,
                extra_cost_wei: c.extra_cost_wei,
                opportunity_cost_wei: c.opportunity_cost_wei,
                win_prob_bps: c.win_prob_bps,
                revert_prob_bps: c.revert_prob_bps,
                revert_gas_used: c.revert_gas_used,
                requires_inventory_reth_wei: c.requires_inventory_reth_wei,
            })
            .collect();
        let direct_arb = evaluate_reth_arbiter(&RethArbiterRequest {
            block_number: req.block_number,
            block_hash: req.block_hash.clone(),
            collateral_epoch_id: req.collateral_epoch_id.clone(),
            reth_burn_wei: req.probe_size_reth_wei,
            exchange_rate_wad: req.exchange_rate_wad,
            base_fee_wei: req.base_fee_wei,
            inventory_reth_wei: req.inventory_reth_wei,
            min_net_profit_wei: req.min_net_profit_wei,
            max_bribe_share_bps: req.max_bribe_share_bps,
            candidates: arbiter_inputs,
            stress_base_fees_wei: req.stress_base_fees_wei.clone(),
            crossover_pairs: Vec::new(),
            anti_self_bid_audit: None,
            compact_wire: false,
        })
        .unwrap();

        assert_eq!(resp.decision, direct_arb.decision);
        assert_eq!(resp.stress_regimes, direct_arb.stress_decisions);
        assert_eq!(resp.family_crossovers, direct_arb.family_crossovers);
    }

    #[test]
    fn joint_block_rejects_missing_probe_size_in_wsteth_ladder() {
        let mut req_val = sample_request_json();
        req_val["wsteth_two_hop"] = sample_wsteth_req_json(&[10_000_000_000_000_000u128], true);
        let req: RethJointBlockRequest = serde_json::from_value(req_val).unwrap();
        let err = evaluate_reth_joint_block(&req).unwrap_err();
        assert!(err.to_string().contains("probe_size_reth_wei"));
    }

    #[test]
    fn joint_block_rejects_mismatched_wsteth_exchange_rate_wad() {
        let mut req_val = sample_request_json();
        req_val["wsteth_two_hop"]["exchange_rate_wad"] = json!("1170000000000000000");
        let req: RethJointBlockRequest = serde_json::from_value(req_val).unwrap();
        let err = evaluate_reth_joint_block(&req).unwrap_err();
        assert!(err.to_string().contains("exchange_rate_wad"));
    }

    #[test]
    fn joint_block_rejects_missing_or_duplicate_direct_pool_id_and_venue() {
        // Missing pool_id
        let mut missing_pid = sample_request_json();
        missing_pid["direct_pools"][0]
            .as_object_mut()
            .unwrap()
            .remove("pool_id");
        let req1: RethJointBlockRequest = serde_json::from_value(missing_pid).unwrap();
        assert!(
            evaluate_reth_joint_block(&req1)
                .unwrap_err()
                .to_string()
                .contains("pool_id")
        );

        // Duplicate pool_id
        let mut dup_pid = sample_request_json();
        dup_pid["direct_pools"][1]["pool_id"] = json!(EKUBO_ETH_RETH_POOL_ID);
        let req2: RethJointBlockRequest = serde_json::from_value(dup_pid).unwrap();
        assert!(
            evaluate_reth_joint_block(&req2)
                .unwrap_err()
                .to_string()
                .contains("duplicate")
        );

        // Duplicate venue
        let mut dup_venue = sample_request_json();
        dup_venue["direct_pools"][1]["venue"] = json!(EKUBO_ETH_RETH_VENUE);
        let req3: RethJointBlockRequest = serde_json::from_value(dup_venue).unwrap();
        assert!(
            evaluate_reth_joint_block(&req3)
                .unwrap_err()
                .to_string()
                .contains("duplicate")
        );
    }

    #[test]
    fn joint_block_rejects_invalid_lifecycle_adjustments() {
        // win + revert > 10_000
        let mut bad_sum = sample_request_json();
        bad_sum["pool_lifecycle_adjustments"] = json!({
            EKUBO_ETH_RETH_POOL_ID: {
                "win_prob_bps": 7_000,
                "revert_prob_bps": 3_001
            }
        });
        let req1: RethJointBlockRequest = serde_json::from_value(bad_sum).unwrap();
        assert!(
            evaluate_reth_joint_block(&req1)
                .unwrap_err()
                .to_string()
                .contains("10000")
        );

        // Uppercase key rejected fail-closed
        let mut upper_key = sample_request_json();
        upper_key["pool_lifecycle_adjustments"] = json!({
            EKUBO_ETH_RETH_POOL_ID.to_ascii_uppercase(): {
                "win_prob_bps": 5_000,
                "revert_prob_bps": 1_000
            }
        });
        let req2: RethJointBlockRequest = serde_json::from_value(upper_key).unwrap();
        assert!(
            evaluate_reth_joint_block(&req2)
                .unwrap_err()
                .to_string()
                .contains("lowercase")
        );
    }

    #[test]
    fn joint_block_rejects_floats_unknown_fields_and_invalid_bounds() {
        let mut with_float = sample_request_json();
        with_float["probe_size_reth_wei"] = json!(1.5);
        assert!(serde_json::from_value::<RethJointBlockRequest>(with_float).is_err());

        let mut with_unknown = sample_request_json();
        with_unknown["rogue_field"] = json!(123);
        let err = serde_json::from_value::<RethJointBlockRequest>(with_unknown).unwrap_err();
        assert!(err.to_string().contains("unknown field"));

        let mut bad_refill = sample_request_json();
        bad_refill["inventory_refill_cost_bps"] = json!(10_001);
        let req_bad_refill: RethJointBlockRequest = serde_json::from_value(bad_refill).unwrap();
        assert!(
            evaluate_reth_joint_block(&req_bad_refill)
                .unwrap_err()
                .to_string()
                .contains("inventory_refill_cost_bps")
        );

        let mut bad_hash = sample_request_json();
        bad_hash["block_hash"] = json!("0x1234");
        let req_bad_hash: RethJointBlockRequest = serde_json::from_value(bad_hash).unwrap();
        assert!(
            evaluate_reth_joint_block(&req_bad_hash)
                .unwrap_err()
                .to_string()
                .contains("block_hash")
        );
    }

    #[test]
    fn joint_block_verdict_matches_full_response_and_json_bit_for_bit() {
        let req_val = sample_request_json();
        let req_str = serde_json::to_string(&req_val).unwrap();
        let req: RethJointBlockRequest = serde_json::from_str(&req_str).unwrap();

        let full = evaluate_reth_joint_block(&req).unwrap();
        let verdict = evaluate_reth_joint_block_verdict(&req).unwrap();
        let verdict_json = evaluate_reth_joint_block_verdict_json(&req_str).unwrap();
        let wire_json = evaluate_reth_joint_block_verdict_wire_json(&req_str).unwrap();
        assert_eq!(
            wire_json,
            format!("{{\"ok\":true,\"result\":{verdict_json}}}")
        );

        // Lock schema, chain_id, and authority flags.
        assert_eq!(verdict.schema, RETH_JOINT_BLOCK_VERDICT_SCHEMA);
        assert_eq!(verdict.chain_id, ETHEREUM_MAINNET_CHAIN_ID);
        assert_eq!(verdict.block_number, full.block_number);
        assert_eq!(verdict.base_fee_wei, full.base_fee_wei);
        assert_eq!(verdict.probe_size_reth_wei, full.probe_size_reth_wei);
        assert_eq!(verdict.decision_sha256, full.decision.decision_sha256);
        assert!(!verdict.execution_eligible);
        assert!(!verdict.release_permitted);
        assert!(!verdict.promotion_evaluated);
        assert!(!verdict.counts_toward_direct_5bps_gate);

        // Winner matches full decision.selected bit-for-bit.
        let full_sel = full.decision.selected.as_ref().unwrap();
        let w = verdict.winner.as_ref().unwrap();
        assert!(verdict.has_winner);
        assert_eq!(w.route_family, full_sel.route_family);
        assert_eq!(w.route_id, full_sel.route_id);
        assert_eq!(w.venue, full_sel.venue);
        assert_eq!(w.path_tier, full_sel.path_tier);
        assert_eq!(w.gross_profit_wei, full_sel.gross_spread_wei);
        assert_eq!(w.gas_cost_wei, full_sel.gas_cost_wei);
        assert_eq!(w.expected_net_profit_wei, full_sel.ev_floor_wei);
        assert_eq!(w.max_bid_capacity_wei, full_sel.max_bid_capacity_wei);
        assert_eq!(w.policy_max_bribe_wei, full_sel.policy_max_bribe_wei);
        assert_eq!(w.estimated_gas, full_sel.candidate.gas_used);
        assert_eq!(w.is_eligible, full_sel.eligible);
        assert!(!w.lifecycle_calibrated);

        // Winning quote matches direct + 2-hop probe quotes.
        let expected_best_direct = full
            .direct_quotes
            .iter()
            .filter(|dq| dq.status == "quoted" && dq.eth_in_wei.is_some())
            .min_by(|a, b| {
                (a.eth_in_wei.unwrap(), a.pool_id.as_str())
                    .cmp(&(b.eth_in_wei.unwrap(), b.pool_id.as_str()))
            })
            .unwrap();
        assert_eq!(
            verdict.winning_quote.direct_best_pool_id.as_deref(),
            Some(expected_best_direct.pool_id.as_str())
        );
        assert_eq!(
            verdict.winning_quote.direct_best_eth_in_wei,
            expected_best_direct.eth_in_wei
        );
        assert_eq!(
            verdict.winning_quote.direct_pools_quoted,
            full.direct_quotes
                .iter()
                .filter(|dq| dq.status == "quoted")
                .count()
        );
        let probe_row = full
            .wsteth_two_hop
            .results
            .iter()
            .find(|r| r.reth_out_wei == full.probe_size_reth_wei)
            .unwrap();
        assert_eq!(
            verdict.winning_quote.two_hop_probe_eth_in_wei,
            probe_row.eth_in_wei
        );
        assert_eq!(
            verdict.winning_quote.two_hop_probe_wsteth_wei,
            probe_row.wsteth_intermediate_wei
        );
        assert_eq!(
            verdict.winning_quote.two_hop_rungs_quoted,
            full.wsteth_two_hop
                .results
                .iter()
                .filter(|r| r.status == "quoted")
                .count()
        );
        assert_eq!(
            verdict.winning_quote.eth_redeemed_wei,
            full.decision.eth_redeemed_wei
        );

        // Stress verdicts match full.stress_regimes in exact order.
        assert_eq!(verdict.stress_verdicts.len(), full.stress_regimes.len());
        for (sv, sr) in verdict
            .stress_verdicts
            .iter()
            .zip(full.stress_regimes.iter())
        {
            assert_eq!(sv.base_fee_wei, sr.base_fee_wei);
            assert_eq!(sv.decision_sha256, sr.decision_sha256);
            assert_eq!(sv.winner_route_family, sr.selected_route_family);
            assert_eq!(sv.winner_route_id, sr.selected_route_id);
            assert_eq!(
                sv.winner_expected_net_profit_wei,
                sr.selected.as_ref().map(|s| s.ev_floor_wei)
            );
            assert_eq!(
                sv.winner_policy_max_bribe_wei,
                sr.selected.as_ref().map(|s| s.policy_max_bribe_wei)
            );
        }

        // Crossovers match full.family_crossovers bit-for-bit.
        assert_eq!(verdict.crossovers.len(), full.family_crossovers.len());
        for xv in &verdict.crossovers {
            let pair_key = format!("{}__vs__{}", xv.family_a, xv.family_b);
            let full_x = full.family_crossovers.get(&pair_key).unwrap();
            assert_eq!(xv.crossover_base_fee_wei, full_x.crossover_exact_wei);
        }

        // JSON parses cleanly with exact schema, zero float literals, and matching fields.
        assert!(
            !verdict_json.contains(".0") && !verdict_json.contains("e+"),
            "verdict JSON must not contain float literals: {verdict_json}"
        );
        let parsed: Value = serde_json::from_str(&verdict_json).unwrap();
        assert_eq!(parsed["schema"], RETH_JOINT_BLOCK_VERDICT_SCHEMA);
        assert_eq!(parsed["chain_id"], 1);
        assert_eq!(parsed["block_number"], BLK_NUM);
        assert_eq!(parsed["decision_sha256"], full.decision.decision_sha256);
        assert_eq!(parsed["has_winner"], true);
        assert_eq!(parsed["winner"]["route_id"], full_sel.route_id);
        assert_eq!(parsed["winner"]["lifecycle_calibrated"], false);
        assert_eq!(parsed["execution_eligible"], false);
        assert_eq!(parsed["release_permitted"], false);
        assert_eq!(parsed["promotion_evaluated"], false);
        assert_eq!(parsed["counts_toward_direct_5bps_gate"], false);
        assert_eq!(
            parsed["stress_verdicts"].as_array().unwrap().len(),
            full.stress_regimes.len()
        );
        assert_eq!(
            parsed["crossovers"].as_array().unwrap().len(),
            full.family_crossovers.len()
        );
    }

    #[test]
    fn joint_block_verdict_lifecycle_winner_flip_and_no_winner_edge_cases() {
        // 1. Lifecycle adjustments flip winner & set lifecycle_calibrated = true.
        let mut cal_val = sample_request_json();
        cal_val["pool_lifecycle_adjustments"] = json!({
            EKUBO_ETH_RETH_POOL_ID: {
                "win_prob_bps": 9_500,
                "revert_prob_bps": 100,
                "revert_gas_used": 95_000,
                "opportunity_cost_wei": "12345"
            },
            c1_pool_id(): { "win_prob_bps": 1_000, "revert_prob_bps": 500 },
            e8_pool_id(): { "win_prob_bps": 1_000, "revert_prob_bps": 500 },
            UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: { "win_prob_bps": 1_000, "revert_prob_bps": 500 },
            UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: { "win_prob_bps": 1_000, "revert_prob_bps": 500 },
            "light_inventory": { "win_prob_bps": 1_000, "revert_prob_bps": 500 }
        });
        let cal_req_str = serde_json::to_string(&cal_val).unwrap();
        let cal_req: RethJointBlockRequest = serde_json::from_str(&cal_req_str).unwrap();
        let full_cal = evaluate_reth_joint_block(&cal_req).unwrap();
        let verdict_cal = evaluate_reth_joint_block_verdict(&cal_req).unwrap();
        assert_eq!(
            verdict_cal.decision_sha256,
            full_cal.decision.decision_sha256
        );
        let w = verdict_cal.winner.as_ref().unwrap();
        assert!(w.lifecycle_calibrated);
        assert_eq!(
            w.expected_net_profit_wei,
            full_cal.decision.selected.as_ref().unwrap().ev_floor_wei
        );
        let cal_json = evaluate_reth_joint_block_verdict_json(&cal_req_str).unwrap();
        let parsed_cal: Value = serde_json::from_str(&cal_json).unwrap();
        assert_eq!(parsed_cal["winner"]["lifecycle_calibrated"], true);
        assert_eq!(
            parsed_cal["decision_sha256"],
            full_cal.decision.decision_sha256
        );

        // 2. Zero-winner block (astronomical min_net_profit_wei) + include_crossovers=false.
        let mut no_win_val = sample_request_json();
        no_win_val["min_net_profit_wei"] = json!("999999999999999999999999");
        no_win_val["include_crossovers"] = json!(false);
        let no_win_str = serde_json::to_string(&no_win_val).unwrap();
        let no_win_req: RethJointBlockRequest = serde_json::from_str(&no_win_str).unwrap();
        let full_nw = evaluate_reth_joint_block(&no_win_req).unwrap();
        let verdict_nw = evaluate_reth_joint_block_verdict(&no_win_req).unwrap();
        assert!(!verdict_nw.has_winner);
        assert!(verdict_nw.winner.is_none());
        assert!(verdict_nw.crossovers.is_empty());
        assert_eq!(verdict_nw.decision_sha256, full_nw.decision.decision_sha256);
        for sv in &verdict_nw.stress_verdicts {
            assert!(sv.winner_route_family.is_none());
            assert!(sv.winner_route_id.is_none());
            assert!(sv.winner_expected_net_profit_wei.is_none());
            assert!(sv.winner_policy_max_bribe_wei.is_none());
        }
        let nw_json: Value =
            serde_json::from_str(&evaluate_reth_joint_block_verdict_json(&no_win_str).unwrap())
                .unwrap();
        assert_eq!(nw_json["has_winner"], false);
        assert!(nw_json["winner"].is_null());
        assert!(nw_json["crossovers"].as_array().unwrap().is_empty());

        // 3. Fail-closed on malformed JSON, float, and unknown fields.
        assert!(evaluate_reth_joint_block_verdict_json("not-json").is_err());
        let mut bad_float = sample_request_json();
        bad_float["probe_size_reth_wei"] = json!(1.5);
        assert!(
            evaluate_reth_joint_block_verdict_json(&serde_json::to_string(&bad_float).unwrap())
                .is_err()
        );
        let mut bad_unknown = sample_request_json();
        bad_unknown["rogue"] = json!(1);
        assert!(
            evaluate_reth_joint_block_verdict_json(&serde_json::to_string(&bad_unknown).unwrap())
                .unwrap_err()
                .to_string()
                .contains("unknown field")
        );
    }

    fn sample_size_sweep_json(sizes: &[&str]) -> Value {
        let mut base = sample_request_json();
        let obj = base.as_object_mut().unwrap();
        obj.remove("probe_size_reth_wei");
        obj.remove("stress_base_fees_wei");
        obj.remove("include_crossovers");
        obj.insert("sweep_sizes_reth_wei".to_owned(), json!(sizes));
        obj["wsteth_two_hop"]
            .as_object_mut()
            .unwrap()
            .remove("reth_out_sizes_wei");
        base
    }

    #[test]
    fn joint_block_size_sweep_matches_single_size_verdict_bit_for_bit_and_permutation_invariant() {
        let sizes_unsorted = [
            "500000000000000000", // 0.50 rETH (> inventory)
            "137421900000000000", // custom EIP-4895 predicted size (> inventory)
            "50000000000000000",  // 0.05 rETH (< inventory)
            "100000000000000000", // 0.10 rETH (== inventory)
            "1000000000000000000",
        ];
        let mut sweep_val = sample_size_sweep_json(&sizes_unsorted);
        sweep_val["inventory_reth_wei"] = json!("100000000000000000"); // 0.10 rETH
        let sweep_json_str = serde_json::to_string(&sweep_val).unwrap();
        let sweep_req: RethJointBlockSizeSweepRequest =
            serde_json::from_str(&sweep_json_str).unwrap();

        let sweep = evaluate_reth_joint_block_size_sweep(&sweep_req).unwrap();
        let wire_json = evaluate_reth_joint_block_size_sweep_json(&sweep_json_str).unwrap();
        assert!(
            !wire_json.contains(".0") && !wire_json.contains("e+"),
            "size sweep JSON must not contain float literals: {wire_json}"
        );

        assert_eq!(sweep.schema, RETH_JOINT_BLOCK_SIZE_SWEEP_SCHEMA);
        assert_eq!(sweep.chain_id, ETHEREUM_MAINNET_CHAIN_ID);
        assert_eq!(sweep.block_number, BLK_NUM);
        assert_eq!(sweep.sizes_evaluated, 5);
        assert!(sweep.has_optimal);
        assert!(!sweep.capacity_bounded);
        assert!(sweep.max_collateral_eth_wei.is_none());
        assert!(sweep.max_burnable_reth_wei.is_none());
        assert_eq!(sweep.sizes_filtered_by_capacity, 0);
        assert!(!sweep.unbounded_would_exceed_capacity);
        assert_eq!(sweep.unbounded_best_size_reth_wei, sweep.best_size_reth_wei);
        assert_eq!(
            sweep.unbounded_best_expected_net_profit_wei,
            sweep.best_expected_net_profit_wei
        );
        assert!(sweep.results.iter().all(|e| e.capacity_eligible));
        assert!(!sweep.execution_eligible);
        assert!(!sweep.release_permitted);
        assert!(!sweep.promotion_evaluated);
        assert!(!sweep.counts_toward_direct_5bps_gate);

        // Verify strictly ascending order and exact permutation invariance.
        let mut sizes_sorted = sizes_unsorted;
        sizes_sorted.sort_by_key(|s| U256::from_dec_str(s).unwrap());
        let mut sorted_val = sample_size_sweep_json(&sizes_sorted);
        sorted_val["inventory_reth_wei"] = json!("100000000000000000");
        let sorted_wire_json =
            evaluate_reth_joint_block_size_sweep_json(&serde_json::to_string(&sorted_val).unwrap())
                .unwrap();
        assert_eq!(wire_json, sorted_wire_json);

        // Also identical when wsteth_two_hop.reth_out_sizes_wei is explicitly provided.
        let mut with_wst_sizes = sorted_val.clone();
        with_wst_sizes["wsteth_two_hop"]["reth_out_sizes_wei"] = json!(sizes_sorted);
        assert_eq!(
            wire_json,
            evaluate_reth_joint_block_size_sweep_json(
                &serde_json::to_string(&with_wst_sizes).unwrap()
            )
            .unwrap()
        );

        // Every size matches single-size evaluate_reth_joint_block_verdict BIT-FOR-BIT!
        for (entry, &size_str) in sweep.results.iter().zip(sizes_sorted.iter()) {
            let q = U256::from_dec_str(size_str).unwrap();
            assert_eq!(entry.size_reth_wei, q);

            let mut single_val = sample_request_json();
            single_val["probe_size_reth_wei"] = json!(size_str);
            single_val["inventory_reth_wei"] = json!("100000000000000000");
            single_val["wsteth_two_hop"]["reth_out_sizes_wei"] = json!([size_str]);
            let single_req: RethJointBlockRequest =
                serde_json::from_str(&serde_json::to_string(&single_val).unwrap()).unwrap();
            let verdict = evaluate_reth_joint_block_verdict(&single_req).unwrap();

            assert_eq!(entry.decision_sha256, verdict.decision_sha256);
            assert_eq!(entry.has_winner, verdict.has_winner);
            assert_eq!(
                entry.direct_best_eth_in_wei,
                verdict.winning_quote.direct_best_eth_in_wei
            );
            assert_eq!(
                entry.two_hop_eth_in_wei,
                verdict.winning_quote.two_hop_probe_eth_in_wei
            );
            assert_eq!(
                entry.eth_redeemed_wei,
                verdict.winning_quote.eth_redeemed_wei
            );
            match verdict.winner {
                None => {
                    assert!(entry.winner_route_family.is_none());
                    assert!(entry.winner_route_id.is_none());
                    assert!(entry.winner_venue.is_none());
                    assert!(entry.winner_expected_net_profit_wei.is_none());
                    assert!(entry.winner_max_bid_capacity_wei.is_none());
                    assert!(entry.winner_policy_max_bribe_wei.is_none());
                    assert!(entry.winner_estimated_gas.is_none());
                }
                Some(w) => {
                    assert_eq!(entry.winner_route_family, Some(w.route_family));
                    assert_eq!(entry.winner_route_id.as_deref(), Some(w.route_id.as_str()));
                    assert_eq!(entry.winner_venue.as_deref(), Some(w.venue.as_str()));
                    assert_eq!(
                        entry.winner_expected_net_profit_wei,
                        Some(w.expected_net_profit_wei)
                    );
                    assert_eq!(
                        entry.winner_max_bid_capacity_wei,
                        Some(w.max_bid_capacity_wei)
                    );
                    assert_eq!(
                        entry.winner_policy_max_bribe_wei,
                        Some(w.policy_max_bribe_wei)
                    );
                    assert_eq!(entry.winner_estimated_gas, Some(w.estimated_gas));
                }
            }
        }

        // Verify global best matches deterministic argmax over eligible entries.
        let best_entry = sweep
            .results
            .iter()
            .filter(|e| e.has_winner)
            .max_by(|a, b| {
                a.winner_expected_net_profit_wei
                    .unwrap()
                    .cmp(&b.winner_expected_net_profit_wei.unwrap())
                    .then_with(|| {
                        a.winner_max_bid_capacity_wei
                            .unwrap()
                            .cmp(&b.winner_max_bid_capacity_wei.unwrap())
                    })
                    .then_with(|| b.size_reth_wei.cmp(&a.size_reth_wei))
                    .then_with(|| b.winner_route_id.cmp(&a.winner_route_id))
            })
            .unwrap();
        assert_eq!(sweep.best_size_reth_wei, Some(best_entry.size_reth_wei));
        assert_eq!(
            sweep.best_decision_sha256.as_deref(),
            Some(best_entry.decision_sha256.as_str())
        );
        assert_eq!(sweep.best_route_family, best_entry.winner_route_family);
        assert_eq!(sweep.best_route_id, best_entry.winner_route_id);
        assert_eq!(
            sweep.best_expected_net_profit_wei,
            best_entry.winner_expected_net_profit_wei
        );
        assert_eq!(
            sweep.best_policy_max_bribe_wei,
            best_entry.winner_policy_max_bribe_wei
        );

        // Verify zero-optimal case (astronomical min_net_profit_wei).
        let mut no_opt_val = sample_size_sweep_json(&["50000000000000000", "100000000000000000"]);
        no_opt_val["min_net_profit_wei"] = json!("999999999999999999999999");
        let no_opt_str = serde_json::to_string(&no_opt_val).unwrap();
        let no_opt_req: RethJointBlockSizeSweepRequest = serde_json::from_str(&no_opt_str).unwrap();
        let no_opt = evaluate_reth_joint_block_size_sweep(&no_opt_req).unwrap();
        assert_eq!(no_opt.sizes_evaluated, 2);
        assert_eq!(no_opt.eligible_sizes_count, 0);
        assert!(!no_opt.has_optimal);
        assert!(no_opt.best_size_reth_wei.is_none());
        assert!(no_opt.best_decision_sha256.is_none());
        assert!(no_opt.best_route_family.is_none());
        assert!(no_opt.best_route_id.is_none());
        assert!(no_opt.best_expected_net_profit_wei.is_none());
        assert!(no_opt.best_policy_max_bribe_wei.is_none());
        assert!(!no_opt.capacity_bounded);
        assert!(no_opt.max_collateral_eth_wei.is_none());
        assert!(no_opt.max_burnable_reth_wei.is_none());
        assert_eq!(no_opt.sizes_filtered_by_capacity, 0);
        assert!(no_opt.unbounded_best_size_reth_wei.is_none());
        assert!(no_opt.unbounded_best_expected_net_profit_wei.is_none());
        assert!(!no_opt.unbounded_would_exceed_capacity);
        assert!(no_opt.results.iter().all(|e| e.capacity_eligible));
        let no_opt_parsed: Value =
            serde_json::from_str(&evaluate_reth_joint_block_size_sweep_json(&no_opt_str).unwrap())
                .unwrap();
        assert_eq!(no_opt_parsed["has_optimal"], false);
        assert!(no_opt_parsed["best_size_reth_wei"].is_null());
        assert!(no_opt_parsed["best_decision_sha256"].is_null());
        assert_eq!(no_opt_parsed["capacity_bounded"], false);
        assert!(no_opt_parsed["max_collateral_eth_wei"].is_null());
        assert!(no_opt_parsed["max_burnable_reth_wei"].is_null());
        assert_eq!(no_opt_parsed["sizes_filtered_by_capacity"], 0);
        assert!(no_opt_parsed["unbounded_best_size_reth_wei"].is_null());
        assert!(no_opt_parsed["unbounded_best_expected_net_profit_wei"].is_null());
        assert_eq!(no_opt_parsed["unbounded_would_exceed_capacity"], false);
    }

    #[test]
    fn joint_block_size_sweep_capacity_bounded_dust_qcap_u512_and_fail_closed() {
        let base_7_sizes = [
            "100000000000000000",  // 0.10 rETH
            "250000000000000000",  // 0.25 rETH
            "500000000000000000",  // 0.50 rETH
            "1000000000000000000", // 1.00 rETH
            "2000000000000000000", // 2.00 rETH
            "3000000000000000000", // 3.00 rETH
            "5000000000000000000", // 5.00 rETH
        ];
        let er = U256::from_dec_str("1178627113708307255").unwrap();

        // 1. Omitted vs explicit null max_collateral_eth_wei -> identical unbounded Wave 40 behavior.
        let unbounded_val = sample_size_sweep_json(&base_7_sizes);
        let unbounded_str = serde_json::to_string(&unbounded_val).unwrap();
        let unbounded_req: RethJointBlockSizeSweepRequest =
            serde_json::from_str(&unbounded_str).unwrap();
        let unbounded = evaluate_reth_joint_block_size_sweep(&unbounded_req).unwrap();
        let unbounded_wire = evaluate_reth_joint_block_size_sweep_json(&unbounded_str).unwrap();

        let mut null_cap_val = unbounded_val.clone();
        null_cap_val["max_collateral_eth_wei"] = Value::Null;
        let null_cap_wire = evaluate_reth_joint_block_size_sweep_json(
            &serde_json::to_string(&null_cap_val).unwrap(),
        )
        .unwrap();
        assert_eq!(unbounded_wire, null_cap_wire);
        assert!(!unbounded.capacity_bounded);
        assert!(unbounded.max_collateral_eth_wei.is_none());
        assert!(unbounded.max_burnable_reth_wei.is_none());
        assert_eq!(unbounded.sizes_filtered_by_capacity, 0);
        assert!(!unbounded.unbounded_would_exceed_capacity);
        assert!(unbounded.has_optimal);
        assert_eq!(
            unbounded.unbounded_best_size_reth_wei,
            unbounded.best_size_reth_wei
        );
        assert_eq!(
            unbounded.unbounded_best_expected_net_profit_wei,
            unbounded.best_expected_net_profit_wei
        );
        assert!(unbounded.results.iter().all(|e| e.capacity_eligible));
        let unbounded_best_size = unbounded.best_size_reth_wei.unwrap();
        assert!(
            unbounded_best_size >= U256::from_dec_str("2000000000000000000").unwrap(),
            "expected unbounded optimal >= 2.0 rETH on 7-size grid, got {unbounded_best_size}"
        );

        // 2. Real Mainnet 1-wei dust block (and 0-wei block): all 7 filtered, 0 optimal,
        //    unbounded_would_exceed_capacity=true, max_burnable_reth_wei=0.
        for cap_str in ["0", "1"] {
            let cap_u256 = U256::from_dec_str(cap_str).unwrap();
            let mut dust_val = unbounded_val.clone();
            dust_val["max_collateral_eth_wei"] = json!(cap_str);
            let dust_str = serde_json::to_string(&dust_val).unwrap();
            let dust_req: RethJointBlockSizeSweepRequest = serde_json::from_str(&dust_str).unwrap();
            let dust = evaluate_reth_joint_block_size_sweep(&dust_req).unwrap();
            let dust_wire = evaluate_reth_joint_block_size_sweep_json(&dust_str).unwrap();
            assert!(!dust_wire.contains(".0") && !dust_wire.contains("e+"));
            assert_eq!(dust.sizes_evaluated, 7);
            assert_eq!(dust.results.len(), 7);
            assert!(dust.capacity_bounded);
            assert_eq!(dust.max_collateral_eth_wei, Some(cap_u256));
            assert_eq!(dust.max_burnable_reth_wei, Some(U256::ZERO));
            assert_eq!(dust.sizes_filtered_by_capacity, 7);
            assert_eq!(dust.eligible_sizes_count, 0);
            assert!(!dust.has_optimal);
            assert!(dust.best_size_reth_wei.is_none());
            assert!(dust.best_decision_sha256.is_none());
            assert!(dust.best_route_family.is_none());
            assert!(dust.best_route_id.is_none());
            assert!(dust.best_expected_net_profit_wei.is_none());
            assert!(dust.best_policy_max_bribe_wei.is_none());
            assert_eq!(
                dust.unbounded_best_size_reth_wei,
                unbounded.best_size_reth_wei
            );
            assert_eq!(
                dust.unbounded_best_expected_net_profit_wei,
                unbounded.best_expected_net_profit_wei
            );
            assert!(dust.unbounded_would_exceed_capacity);
            assert!(!dust.execution_eligible);
            assert!(!dust.release_permitted);
            assert!(!dust.promotion_evaluated);
            assert!(!dust.counts_toward_direct_5bps_gate);
            for (d_row, u_row) in dust.results.iter().zip(unbounded.results.iter()) {
                assert!(!d_row.capacity_eligible);
                assert_eq!(d_row.size_reth_wei, u_row.size_reth_wei);
                assert_eq!(d_row.decision_sha256, u_row.decision_sha256);
                assert_eq!(d_row.has_winner, u_row.has_winner);
                assert_eq!(d_row.eth_redeemed_wei, u_row.eth_redeemed_wei);
            }
            let dust_json: Value = serde_json::from_str(&dust_wire).unwrap();
            assert_eq!(dust_json["capacity_bounded"], true);
            assert_eq!(dust_json["max_burnable_reth_wei"], 0);
            assert_eq!(dust_json["sizes_filtered_by_capacity"], 7);
            assert_eq!(dust_json["eligible_sizes_count"], 0);
            assert_eq!(dust_json["has_optimal"], false);
            assert_eq!(dust_json["unbounded_would_exceed_capacity"], true);
        }

        // 3. 1.5 ETH collateral cap with exact injected q_cap = floor(cap * 10^18 / er):
        //    filters 2.0/3.0/5.0 rETH, selects non-reverting q* <= q_cap, seals exact sha256.
        let cap_1_5_eth = U256::from_dec_str("1500000000000000000").unwrap();
        let q_cap = mul_div_down(cap_1_5_eth, WAD_U256, er).unwrap();
        let q_cap_eth = mul_div_down(q_cap, er, WAD_U256).unwrap();
        assert!(q_cap_eth <= cap_1_5_eth);
        let q_cap_str = q_cap.to_string();
        let cap_grid = [
            "100000000000000000",
            "250000000000000000",
            "500000000000000000",
            "1000000000000000000",
            q_cap_str.as_str(),
            "2000000000000000000",
            "3000000000000000000",
            "5000000000000000000",
        ];
        let mut mid_val = sample_size_sweep_json(&cap_grid);
        mid_val["max_collateral_eth_wei"] = json!("1500000000000000000");
        let mid_str = serde_json::to_string(&mid_val).unwrap();
        let mid_req: RethJointBlockSizeSweepRequest = serde_json::from_str(&mid_str).unwrap();
        let mid = evaluate_reth_joint_block_size_sweep(&mid_req).unwrap();
        assert_eq!(mid.sizes_evaluated, 8);
        assert_eq!(mid.results.len(), 8);
        assert!(mid.capacity_bounded);
        assert_eq!(mid.max_collateral_eth_wei, Some(cap_1_5_eth));
        assert_eq!(mid.max_burnable_reth_wei, Some(q_cap));
        assert_eq!(mid.sizes_filtered_by_capacity, 3);
        assert!(mid.has_optimal);
        assert!(mid.unbounded_would_exceed_capacity);
        let best_q = mid.best_size_reth_wei.unwrap();
        assert!(best_q <= q_cap);
        let best_entry = mid
            .results
            .iter()
            .find(|e| e.size_reth_wei == best_q)
            .unwrap();
        assert!(best_entry.capacity_eligible);
        assert!(best_entry.eth_redeemed_wei <= cap_1_5_eth);
        assert_eq!(
            mid.best_decision_sha256.as_deref(),
            Some(best_entry.decision_sha256.as_str())
        );
        // Verify exact single-size decision_sha256 parity for q_cap.
        let mut single_qcap = sample_request_json();
        single_qcap["probe_size_reth_wei"] = json!(q_cap_str.as_str());
        single_qcap["wsteth_two_hop"]["reth_out_sizes_wei"] = json!([q_cap_str.as_str()]);
        let single_req: RethJointBlockRequest =
            serde_json::from_str(&serde_json::to_string(&single_qcap).unwrap()).unwrap();
        let single_verdict = evaluate_reth_joint_block_verdict(&single_req).unwrap();
        let q_cap_entry = mid
            .results
            .iter()
            .find(|e| e.size_reth_wei == q_cap)
            .unwrap();
        assert!(q_cap_entry.capacity_eligible);
        assert_eq!(q_cap_entry.decision_sha256, single_verdict.decision_sha256);

        // Exact 1-wei boundary around cap_1_5_eth:
        // find smallest q whose eth_redeemed_wei > cap_1_5_eth and verify q-1 is eligible while q is not.
        let mut q_over = q_cap.checked_add(U256::ONE).unwrap();
        while mul_div_down(q_over, er, WAD_U256).unwrap() <= cap_1_5_eth {
            q_over = q_over.checked_add(U256::ONE).unwrap();
        }
        let q_exact_max = q_over.checked_sub(U256::ONE).unwrap();
        let q_exact_max_s = q_exact_max.to_string();
        let q_over_s = q_over.to_string();
        let mut boundary_val = sample_size_sweep_json(&[q_exact_max_s.as_str(), q_over_s.as_str()]);
        boundary_val["max_collateral_eth_wei"] = json!("1500000000000000000");
        let boundary_req: RethJointBlockSizeSweepRequest =
            serde_json::from_str(&serde_json::to_string(&boundary_val).unwrap()).unwrap();
        let boundary = evaluate_reth_joint_block_size_sweep(&boundary_req).unwrap();
        assert!(boundary.results[0].capacity_eligible);
        assert!(boundary.results[0].eth_redeemed_wei <= cap_1_5_eth);
        assert!(!boundary.results[1].capacity_eligible);
        assert!(boundary.results[1].eth_redeemed_wei > cap_1_5_eth);
        assert_eq!(boundary.sizes_filtered_by_capacity, 1);

        // 4. 100 ETH collateral cap (> u64::MAX): matches unbounded winner bit-for-bit.
        let cap_100_eth = U256::from_dec_str("100000000000000000000").unwrap();
        let mut high_val = unbounded_val.clone();
        high_val["max_collateral_eth_wei"] = json!("100000000000000000000");
        let high_req: RethJointBlockSizeSweepRequest =
            serde_json::from_str(&serde_json::to_string(&high_val).unwrap()).unwrap();
        let high = evaluate_reth_joint_block_size_sweep(&high_req).unwrap();
        assert!(high.capacity_bounded);
        assert_eq!(high.max_collateral_eth_wei, Some(cap_100_eth));
        assert_eq!(
            high.max_burnable_reth_wei,
            mul_div_down(cap_100_eth, WAD_U256, er)
        );
        assert_eq!(high.sizes_filtered_by_capacity, 0);
        assert!(!high.unbounded_would_exceed_capacity);
        assert_eq!(high.eligible_sizes_count, unbounded.eligible_sizes_count);
        assert_eq!(high.best_size_reth_wei, unbounded.best_size_reth_wei);
        assert_eq!(high.best_decision_sha256, unbounded.best_decision_sha256);
        assert_eq!(high.best_route_family, unbounded.best_route_family);
        assert_eq!(high.best_route_id, unbounded.best_route_id);
        assert_eq!(
            high.best_expected_net_profit_wei,
            unbounded.best_expected_net_profit_wei
        );
        assert_eq!(
            high.best_policy_max_bribe_wei,
            unbounded.best_policy_max_bribe_wei
        );
        assert!(high.results.iter().all(|e| e.capacity_eligible));

        // 5. U256::MAX with er > 10^18 succeeds with zero U512 overflow; er < 10^18 fails closed.
        let mut u256_max_val = sample_size_sweep_json(&["100000000000000000"]);
        u256_max_val["max_collateral_eth_wei"] = json!(U256::MAX.to_string());
        let u256_max_req: RethJointBlockSizeSweepRequest =
            serde_json::from_str(&serde_json::to_string(&u256_max_val).unwrap()).unwrap();
        let u256_max_res = evaluate_reth_joint_block_size_sweep(&u256_max_req).unwrap();
        assert_eq!(
            u256_max_res.max_burnable_reth_wei,
            mul_div_down(U256::MAX, WAD_U256, er)
        );
        assert_eq!(u256_max_res.sizes_filtered_by_capacity, 0);
        assert!(!u256_max_res.unbounded_would_exceed_capacity);

        let mut overflow_val = sample_size_sweep_json(&["100000000000000000"]);
        overflow_val["exchange_rate_wad"] = json!("1");
        overflow_val["wsteth_two_hop"]["exchange_rate_wad"] = json!("1");
        overflow_val["max_collateral_eth_wei"] = json!(U256::MAX.to_string());
        let overflow_err = evaluate_reth_joint_block_size_sweep_json(
            &serde_json::to_string(&overflow_val).unwrap(),
        )
        .unwrap_err();
        assert!(
            overflow_err.to_string().contains("max_burnable_reth_wei"),
            "unexpected error: {overflow_err}"
        );

        // 6. Zero-optimal block + 1-wei cap -> unbounded_would_exceed_capacity=false.
        let mut no_opt_cap = sample_size_sweep_json(&["50000000000000000", "100000000000000000"]);
        no_opt_cap["min_net_profit_wei"] = json!("999999999999999999999999");
        no_opt_cap["max_collateral_eth_wei"] = json!(1);
        let no_opt_cap_req: RethJointBlockSizeSweepRequest =
            serde_json::from_str(&serde_json::to_string(&no_opt_cap).unwrap()).unwrap();
        let no_opt_cap_res = evaluate_reth_joint_block_size_sweep(&no_opt_cap_req).unwrap();
        assert!(no_opt_cap_res.capacity_bounded);
        assert_eq!(no_opt_cap_res.sizes_filtered_by_capacity, 2);
        assert_eq!(no_opt_cap_res.eligible_sizes_count, 0);
        assert!(!no_opt_cap_res.has_optimal);
        assert!(no_opt_cap_res.unbounded_best_size_reth_wei.is_none());
        assert!(!no_opt_cap_res.unbounded_would_exceed_capacity);

        // 7. Fail-closed serde_strict_opt_u256 rejections: negative, float, bool, string garbage.
        for bad_cap in [
            json!(-1),
            json!("-1"),
            json!(1.5),
            json!(1.0),
            json!(true),
            json!(false),
            json!("abc"),
            json!("01"),
            json!(" 100"),
            json!("1.5"),
            json!("0x10"),
            json!(""),
            json!("115792089237316195423570985008687907853269984665640564039457584007913129639936"),
        ] {
            let mut bad = sample_size_sweep_json(&["100000000000000000"]);
            bad["max_collateral_eth_wei"] = bad_cap.clone();
            assert!(
                evaluate_reth_joint_block_size_sweep_wire_json(
                    &serde_json::to_string(&bad).unwrap()
                )
                .is_err(),
                "expected fail-closed rejection for max_collateral_eth_wei={bad_cap}"
            );
        }
    }

    #[test]
    fn joint_block_size_sweep_tiebreak_and_fail_closed_validation() {
        let mk_entry = |size: u64, net: u64, cap: u64, rid: &str| SweepEntryInternal {
            size_reth_wei: U256::from_u64(size),
            decision_sha256: [b'0'; 64],
            has_winner: true,
            winner_route_family: Some(RouteFamily::DirectSingle),
            winner_route_id: Some(rid.to_owned()),
            winner_venue: Some("v".to_owned()),
            winner_expected_net_profit_wei: Some(SignedU512::from_u256(U256::from_u64(net))),
            winner_max_bid_capacity_wei: Some(U512::from_u64(cap)),
            winner_policy_max_bribe_wei: Some(U512::from_u64(cap)),
            winner_estimated_gas: Some(150_000),
            direct_best_eth_in_wei: Some(U256::from_u64(1000)),
            two_hop_eth_in_wei: None,
            eth_redeemed_wei: U256::from_u64(2000),
            capacity_eligible: true,
        };
        // 1. Higher net profit wins.
        assert!(is_better_sweep_winner(
            &mk_entry(200, 101, 50, "z"),
            &mk_entry(100, 100, 999, "a")
        ));
        // 2. Tied net profit -> higher max_bid_capacity_wei wins.
        assert!(is_better_sweep_winner(
            &mk_entry(200, 100, 60, "z"),
            &mk_entry(100, 100, 50, "a")
        ));
        // 3. Tied net & capacity -> smaller size_reth_wei wins.
        assert!(is_better_sweep_winner(
            &mk_entry(100, 100, 50, "z"),
            &mk_entry(200, 100, 50, "a")
        ));
        assert!(!is_better_sweep_winner(
            &mk_entry(200, 100, 50, "a"),
            &mk_entry(100, 100, 50, "z")
        ));
        // 4. Tied net, capacity, size -> lexicographically smaller route_id wins.
        assert!(is_better_sweep_winner(
            &mk_entry(100, 100, 50, "direct_single:a"),
            &mk_entry(100, 100, 50, "direct_single:b")
        ));

        // Fail-closed validation: empty, duplicate, >32, zero, >= 2^127, float, unknown field.
        let empty = sample_size_sweep_json(&[]);
        assert!(
            evaluate_reth_joint_block_size_sweep_json(&serde_json::to_string(&empty).unwrap())
                .unwrap_err()
                .to_string()
                .contains("1..=32")
        );

        let dup = sample_size_sweep_json(&["100000000000000000", "100000000000000000"]);
        assert!(
            evaluate_reth_joint_block_size_sweep_json(&serde_json::to_string(&dup).unwrap())
                .unwrap_err()
                .to_string()
                .contains("duplicate")
        );

        let too_many_owned: Vec<String> = (1..=33u64)
            .map(|i| (u128::from(i) * 10_000_000_000_000_000u128).to_string())
            .collect();
        let too_many_refs: Vec<&str> = too_many_owned.iter().map(String::as_str).collect();
        let too_many = sample_size_sweep_json(&too_many_refs);
        assert!(
            evaluate_reth_joint_block_size_sweep_json(&serde_json::to_string(&too_many).unwrap())
                .unwrap_err()
                .to_string()
                .contains("1..=32")
        );

        let zero_sz = sample_size_sweep_json(&["0"]);
        assert!(
            evaluate_reth_joint_block_size_sweep_json(&serde_json::to_string(&zero_sz).unwrap())
                .unwrap_err()
                .to_string()
                .contains("1..2^127")
        );

        let mut bad_float = sample_size_sweep_json(&["100000000000000000"]);
        bad_float["sweep_sizes_reth_wei"] = json!([1.5]);
        assert!(
            evaluate_reth_joint_block_size_sweep_json(&serde_json::to_string(&bad_float).unwrap())
                .is_err()
        );

        let mut bad_unknown = sample_size_sweep_json(&["100000000000000000"]);
        bad_unknown["rogue"] = json!(1);
        assert!(
            evaluate_reth_joint_block_size_sweep_json(
                &serde_json::to_string(&bad_unknown).unwrap()
            )
            .unwrap_err()
            .to_string()
            .contains("unknown field")
        );

        let mut bad_compact = sample_size_sweep_json(&["100000000000000000"]);
        bad_compact["wsteth_two_hop"]["compact_wire"] = json!(true);
        assert!(
            evaluate_reth_joint_block_size_sweep_json(
                &serde_json::to_string(&bad_compact).unwrap()
            )
            .unwrap_err()
            .to_string()
            .contains("unknown field")
        );
    }

    #[test]
    fn prepared_joint_block_size_sweep_bit_exact_parity_across_caps_qcap_and_lifecycle() {
        let base_grid_u128: [u128; 7] = [
            100_000_000_000_000_000,
            250_000_000_000_000_000,
            500_000_000_000_000_000,
            1_000_000_000_000_000_000,
            2_000_000_000_000_000_000,
            3_000_000_000_000_000_000,
            5_000_000_000_000_000_000,
        ];
        let base_grid_strs: Vec<String> = base_grid_u128.iter().map(ToString::to_string).collect();
        let base_grid_refs: Vec<&str> = base_grid_strs.iter().map(String::as_str).collect();
        let template_val = sample_size_sweep_json(&base_grid_refs);
        let template_req: RethJointBlockSizeSweepRequest =
            serde_json::from_str(&serde_json::to_string(&template_val).unwrap()).unwrap();

        let mut prepared = PreparedJointBlockSizeSweep::new(&template_req).unwrap();
        assert_eq!(prepared.cached_size_count(), 0);

        let er = U256::from_u128(RATE_WAD);

        // Scenario 1: Unbounded 7-size base grid -> bit-exact equality & 7 sizes cached.
        let uncached_1 = evaluate_reth_joint_block_size_sweep(&template_req).unwrap();
        let cached_1 = prepared.evaluate(&base_grid_u128, None, None).unwrap();
        assert_eq!(cached_1, uncached_1);
        assert_eq!(prepared.cached_size_count(), 7);

        // Scenario 2: 1.5 ETH collateral cap + injected q_cap -> only 1 new size computed.
        let cap_1_5_eth = U256::from_u128(1_500_000_000_000_000_000);
        let q_cap_1 = mul_div_down(cap_1_5_eth, WAD_U256, er)
            .unwrap()
            .to_u128()
            .unwrap();
        let mut grid_2 = base_grid_u128.to_vec();
        grid_2.push(q_cap_1);
        let grid_2_strs: Vec<String> = grid_2.iter().map(ToString::to_string).collect();
        let grid_2_refs: Vec<&str> = grid_2_strs.iter().map(String::as_str).collect();
        let mut req_2_val = sample_size_sweep_json(&grid_2_refs);
        req_2_val["max_collateral_eth_wei"] = json!("1500000000000000000");
        let req_2: RethJointBlockSizeSweepRequest =
            serde_json::from_str(&serde_json::to_string(&req_2_val).unwrap()).unwrap();
        let uncached_2 = evaluate_reth_joint_block_size_sweep(&req_2).unwrap();
        // Pass unsorted order to verify deterministic sorting parity.
        let mut grid_2_rev = grid_2.clone();
        grid_2_rev.reverse();
        let cached_2 = prepared
            .evaluate(&grid_2_rev, Some(cap_1_5_eth), None)
            .unwrap();
        assert_eq!(cached_2, uncached_2);
        assert_eq!(prepared.cached_size_count(), 8);

        // Scenario 3: Zero and 1-wei collateral caps (zero new cache entries).
        for cap_val in [U256::ZERO, U256::ONE] {
            let mut req_dust = template_req.clone();
            req_dust.max_collateral_eth_wei = Some(cap_val);
            let uncached_dust = evaluate_reth_joint_block_size_sweep(&req_dust).unwrap();
            let cached_dust = prepared
                .evaluate(&base_grid_u128, Some(cap_val), None)
                .unwrap();
            assert_eq!(cached_dust, uncached_dust);
        }
        assert_eq!(prepared.cached_size_count(), 8);

        // Scenario 4: Non-trivial pool_lifecycle_adjustments (win_prob < 10000, revert_prob > 0,
        // both explicit and None revert_gas_used, and opportunity_cost_wei > 0) + 2nd q_cap.
        let cap_2_7_eth = U256::from_u128(2_700_000_000_000_000_000);
        let q_cap_2 = mul_div_down(cap_2_7_eth, WAD_U256, er)
            .unwrap()
            .to_u128()
            .unwrap();
        let mut grid_4 = base_grid_u128.to_vec();
        grid_4.push(q_cap_2);
        grid_4.sort_unstable();

        let mut base_lc: BTreeMap<String, PoolLifecycleAdjustment> = BTreeMap::new();
        base_lc.insert(
            "light_inventory".to_owned(),
            PoolLifecycleAdjustment {
                win_prob_bps: 9_200,
                revert_prob_bps: 250,
                revert_gas_used: Some(72_000),
                opportunity_cost_wei: Some(U256::from_u128(300_000_000_000)),
            },
        );
        base_lc.insert(
            EKUBO_ETH_RETH_POOL_ID.to_owned(),
            PoolLifecycleAdjustment {
                win_prob_bps: 9_600,
                revert_prob_bps: 100,
                revert_gas_used: None,
                opportunity_cost_wei: Some(U256::from_u128(150_000_000_000)),
            },
        );
        base_lc.insert(
            UNIV4_WSTETH_RETH_PRIMARY_POOL_ID.to_owned(),
            PoolLifecycleAdjustment {
                win_prob_bps: 8_800,
                revert_prob_bps: 400,
                revert_gas_used: Some(110_000),
                opportunity_cost_wei: Some(U256::from_u128(500_000_000_000)),
            },
        );

        let mut req_4 = template_req.clone();
        req_4.sweep_sizes_reth_wei = grid_4
            .iter()
            .map(|&s| StrictU256(U256::from_u128(s)))
            .collect();
        req_4.max_collateral_eth_wei = Some(cap_2_7_eth);
        req_4.pool_lifecycle_adjustments = Some(base_lc.clone());
        let uncached_4 = evaluate_reth_joint_block_size_sweep(&req_4).unwrap();
        let cached_4 = prepared
            .evaluate(&grid_4, Some(cap_2_7_eth), Some(&base_lc))
            .unwrap();
        assert_eq!(cached_4, uncached_4);
        assert_eq!(prepared.cached_size_count(), 9);

        // Scenario 5: Fast batch-subset path with non-empty base_lifecycle + RouteFamilyOpportunityDeltas
        // AND deferred compute_decision_sha256_for_size matches uncached sweep bit-for-bit.
        let deltas = RouteFamilyOpportunityDeltas {
            light_inventory_delta_wei: U256::from_u128(1_200_000_000_000),
            direct_single_delta_wei: U256::from_u128(1_450_000_000_000),
            wsteth_two_hop_delta_wei: U256::from_u128(2_100_000_000_000),
        };
        let mut merged_lc = base_lc.clone();
        for (key, delta) in [
            ("light_inventory", deltas.light_inventory_delta_wei),
            (EKUBO_ETH_RETH_POOL_ID, deltas.direct_single_delta_wei),
            (c1_pool_id().as_str(), deltas.direct_single_delta_wei),
            (e8_pool_id().as_str(), deltas.direct_single_delta_wei),
            (
                UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                deltas.wsteth_two_hop_delta_wei,
            ),
            (
                UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
                deltas.wsteth_two_hop_delta_wei,
            ),
        ] {
            if let Some(existing) = merged_lc.get_mut(key) {
                existing.opportunity_cost_wei = Some(
                    existing
                        .opportunity_cost_wei
                        .unwrap_or(U256::ZERO)
                        .checked_add(delta)
                        .unwrap(),
                );
            } else {
                merged_lc.insert(
                    key.to_owned(),
                    PoolLifecycleAdjustment {
                        win_prob_bps: BPS_DENOM,
                        revert_prob_bps: 0,
                        revert_gas_used: None,
                        opportunity_cost_wei: Some(delta),
                    },
                );
            }
        }
        let mut req_5 = req_4.clone();
        req_5.pool_lifecycle_adjustments = Some(merged_lc.clone());
        let uncached_5 = evaluate_reth_joint_block_size_sweep(&req_5).unwrap();
        let fast_5 = prepared
            .evaluate_for_batch_subset(&grid_4, Some(cap_2_7_eth), Some(&base_lc), deltas)
            .unwrap();
        assert_eq!(fast_5.sizes_evaluated, uncached_5.sizes_evaluated);
        assert_eq!(
            fast_5.sizes_filtered_by_capacity,
            uncached_5.sizes_filtered_by_capacity
        );
        assert_eq!(
            fast_5.unbounded_would_exceed_capacity,
            uncached_5.unbounded_would_exceed_capacity
        );
        assert_eq!(fast_5.has_optimal, uncached_5.has_optimal);
        assert_eq!(fast_5.best_size_reth_wei, uncached_5.best_size_reth_wei);
        assert_eq!(fast_5.best_route_family, uncached_5.best_route_family);
        assert_eq!(
            fast_5.best_expected_net_profit_wei,
            uncached_5.best_expected_net_profit_wei
        );
        assert_eq!(
            fast_5.best_policy_max_bribe_wei,
            uncached_5.best_policy_max_bribe_wei
        );
        let best_sz_5 = fast_5.best_size_reth_wei.unwrap();
        let expected_bid_cap_5 = uncached_5
            .results
            .iter()
            .find(|r| r.size_reth_wei == best_sz_5)
            .unwrap()
            .winner_max_bid_capacity_wei;
        assert_eq!(fast_5.best_winner_max_bid_capacity_wei, expected_bid_cap_5);
        let sha_5 = prepared
            .compute_decision_sha256_for_size(best_sz_5.to_u128().unwrap(), Some(&merged_lc))
            .unwrap();
        assert_eq!(Some(sha_5), uncached_5.best_decision_sha256);

        // Scenario 6: Zero-division fast path (base_lifecycle = None, route_deltas > 0).
        let mut pure_delta_lc: BTreeMap<String, PoolLifecycleAdjustment> = BTreeMap::new();
        for (key, delta) in [
            ("light_inventory", deltas.light_inventory_delta_wei),
            (EKUBO_ETH_RETH_POOL_ID, deltas.direct_single_delta_wei),
            (c1_pool_id().as_str(), deltas.direct_single_delta_wei),
            (e8_pool_id().as_str(), deltas.direct_single_delta_wei),
            (
                UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                deltas.wsteth_two_hop_delta_wei,
            ),
            (
                UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
                deltas.wsteth_two_hop_delta_wei,
            ),
        ] {
            pure_delta_lc.insert(
                key.to_owned(),
                PoolLifecycleAdjustment {
                    win_prob_bps: BPS_DENOM,
                    revert_prob_bps: 0,
                    revert_gas_used: None,
                    opportunity_cost_wei: Some(delta),
                },
            );
        }
        let mut req_6 = req_4.clone();
        req_6.pool_lifecycle_adjustments = Some(pure_delta_lc.clone());
        let uncached_6 = evaluate_reth_joint_block_size_sweep(&req_6).unwrap();
        let fast_6 = prepared
            .evaluate_for_batch_subset(&grid_4, Some(cap_2_7_eth), None, deltas)
            .unwrap();
        assert_eq!(fast_6.has_optimal, uncached_6.has_optimal);
        assert_eq!(fast_6.best_size_reth_wei, uncached_6.best_size_reth_wei);
        assert_eq!(fast_6.best_route_family, uncached_6.best_route_family);
        assert_eq!(
            fast_6.best_expected_net_profit_wei,
            uncached_6.best_expected_net_profit_wei
        );
        assert_eq!(
            fast_6.best_policy_max_bribe_wei,
            uncached_6.best_policy_max_bribe_wei
        );
        let best_sz_6 = fast_6.best_size_reth_wei.unwrap();
        let sha_6 = prepared
            .compute_decision_sha256_for_size(best_sz_6.to_u128().unwrap(), Some(&pure_delta_lc))
            .unwrap();
        assert_eq!(Some(sha_6), uncached_6.best_decision_sha256);

        // Scenario 7: Direct pool pre-parsing 0-wei parity across EthReth, RethWeth, unusable, and crossing.
        let rw_lo = uniswap_tick_to_sqrt_price_x96(1_520).unwrap();
        let rw_hi = uniswap_tick_to_sqrt_price_x96(1_521).unwrap();
        let rw_mid = rw_lo.checked_add(rw_hi).unwrap().checked_shr(1).unwrap();
        let rw_pool: ClDepthPoolInput = serde_json::from_value(json!({
            "venue": "univ3_reth_weth_synthetic",
            "usable": true,
            "orientation": "reth_weth",
            "protocol": "univ3",
            "tick": 1_520,
            "tick_spacing": 10,
            "liquidity": "800000000000000000000",
            "sqrt_price_x96": rw_mid.to_dec_string(),
            "fee_pips": 500,
            "pool_id": e8_pool_id()
        }))
        .unwrap();
        let prep_rw = PreparedDirectPool::prepare(&rw_pool, &e8_pool_id())
            .unwrap()
            .unwrap();
        for sz in [
            10_000_000_000_000_000u128,
            100_000_000_000_000_000,
            1_000_000_000_000_000_000,
            50_000_000_000_000_000_000,
        ] {
            let sz_u256 = U256::from_u128(sz);
            let ref_q = quote_pool_exact_out_eth_for_reth(&rw_pool, sz_u256, Some(er)).unwrap();
            let ref_eth_in = ref_q.and_then(|q| {
                if q.executable_in_active_tick && !q.crosses_active_tick {
                    q.eth_in_wei
                } else {
                    None
                }
            });
            let fast_eth_in = prep_rw.quote_exact_out_eth_in(sz_u256).unwrap();
            assert_eq!(fast_eth_in, ref_eth_in, "mismatch at RethWeth size {sz}");
        }
    }

    #[test]
    fn prepared_joint_block_size_sweep_fail_closed_validation() {
        let base_val = sample_size_sweep_json(&["100000000000000000"]);
        let base_req: RethJointBlockSizeSweepRequest =
            serde_json::from_str(&serde_json::to_string(&base_val).unwrap()).unwrap();
        let mut prepared = PreparedJointBlockSizeSweep::new(&base_req).unwrap();

        assert!(prepared.evaluate(&[], None, None).is_err());
        assert!(prepared.evaluate(&[0], None, None).is_err());
        assert!(prepared.evaluate(&[1u128 << 127], None, None).is_err());
        assert!(prepared.evaluate(&[100, 100], None, None).is_err());
        let too_many: Vec<u128> = (1..=33u128).map(|i| i * 1_000_000_000_000_000).collect();
        assert!(prepared.evaluate(&too_many, None, None).is_err());

        // evaluate_for_batch_subset rejects unsorted slices fail-closed.
        assert!(
            prepared
                .evaluate_for_batch_subset(
                    &[200_000_000_000_000_000, 100_000_000_000_000_000],
                    None,
                    None,
                    RouteFamilyOpportunityDeltas::default(),
                )
                .is_err()
        );

        // Invalid lifecycle adjustment rejected fail-closed.
        let mut bad_lc: BTreeMap<String, PoolLifecycleAdjustment> = BTreeMap::new();
        bad_lc.insert(
            "light_inventory".to_owned(),
            PoolLifecycleAdjustment {
                win_prob_bps: 7_000,
                revert_prob_bps: 4_000,
                revert_gas_used: None,
                opportunity_cost_wei: None,
            },
        );
        assert!(
            prepared
                .evaluate(&[100_000_000_000_000_000], None, Some(&bad_lc))
                .is_err()
        );
        assert!(
            prepared
                .compute_decision_sha256_for_size(100_000_000_000_000_000, Some(&bad_lc))
                .is_err()
        );

        // Malformed ekubo_state_word_hex on an unusable pool still fails closed in new().
        let mut bad_pool_req = base_req.clone();
        bad_pool_req.direct_pools[0].usable = false;
        bad_pool_req.direct_pools[0].ekubo_state_word_hex = Some("0x1234".to_owned());
        assert!(PreparedJointBlockSizeSweep::new(&bad_pool_req).is_err());
    }
}
