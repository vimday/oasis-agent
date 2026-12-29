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

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use thiserror::Error;

use crate::cl_depth::{ClDepthError, ClDepthPoolInput, quote_pool_exact_out_eth_for_reth};
use crate::reth_arbiter::{
    AntiSelfBidAuditResult, BPS_DENOM, BPS_DENOM_U64, CrossoverResult, DEFAULT_DIRECT_EKUBO_GAS,
    DEFAULT_DIRECT_UNIV4_GAS, DEFAULT_LIGHT_INVENTORY_GAS, DEFAULT_MAX_BRIBE_SHARE_BPS,
    DEFAULT_MIN_NET_PROFIT_WEI, DEFAULT_WSTETH_TWO_HOP_GAS, EvaluatedRouteCandidate,
    MAX_STRESS_BASE_FEES, PairCrossoverEntry, RETH_ARBITER_COMPACT_SCHEMA,
    RethArbiterCandidateInput, RethArbiterError, RethArbiterRequest, RethBurnArbitrationDecision,
    RethBurnRouteCandidate, SignedU512, StrictU256, evaluate_reth_arbiter,
    evaluate_reth_arbiter_wire_json,
};
use crate::u256_math::{U256, U512, mul_div_up};
use crate::wsteth_two_hop::{
    WstethTwoHopError, WstethTwoHopRequest, WstethTwoHopResponse, evaluate_wsteth_two_hop,
};

pub const RETH_JOINT_BLOCK_SCHEMA: &str = "oasis.rust-reth-joint-block.v1";
pub const RETH_JOINT_BLOCK_COMPACT_SCHEMA: &str = "oasis.rust-reth-joint-block.compact.v1";

/// Canonical Ethereum Mainnet Ekubo Core ETH/rETH 0.05% pool ID (`0x964a1828...`).
pub const EKUBO_ETH_RETH_POOL_ID: &str =
    "0x964a1828ae0e55c939c302b3647a65d77f93f950f14723c0ddbc9e7479758116";

pub const DEFAULT_INVENTORY_REFILL_COST_BPS: u32 = 5;
pub const MAX_DIRECT_POOLS: usize = 32;
pub const MAX_LIFECYCLE_ADJUSTMENTS: usize = 256;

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

fn serialize_u512_fast<S: Serializer>(val: &U512, serializer: S) -> Result<S::Ok, S::Error> {
    let mut buf = [0u8; 160];
    let idx = format_u512_into(*val, &mut buf);
    let s = std::str::from_utf8(&buf[idx..]).expect("ASCII decimal digits");
    serializer.serialize_str(s)
}

fn serialize_opt_u512_fast<S: Serializer>(
    val: &Option<U512>,
    serializer: S,
) -> Result<S::Ok, S::Error> {
    match val {
        Some(v) => serialize_u512_fast(v, serializer),
        None => serializer.serialize_none(),
    }
}

fn serialize_i128_str<S: Serializer>(val: &i128, serializer: S) -> Result<S::Ok, S::Error> {
    let mut buf = [0u8; 44];
    let mut idx = buf.len();
    let mag = val.unsigned_abs();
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
    if *val < 0 {
        idx -= 1;
        buf[idx] = b'-';
    }
    let s = std::str::from_utf8(&buf[idx..]).expect("ASCII decimal digits");
    serializer.serialize_str(s)
}

#[derive(Clone, Copy)]
struct U64AsDecStr(u64);

impl Serialize for U64AsDecStr {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let mut buf = [0u8; 24];
        let len = buf.len();
        let idx = if self.0 < E19_U64 {
            write_u64_unpadded(self.0, &mut buf, len)
        } else {
            let q = self.0 / E19_U64;
            let r = self.0 % E19_U64;
            let next = write_u64_padded19(r, &mut buf, len);
            write_u64_unpadded(q, &mut buf, next)
        };
        let s = std::str::from_utf8(&buf[idx..]).expect("ASCII digits");
        serializer.serialize_str(s)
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

// --------------------------------------------------------------------------- core evaluator

fn lifecycle_pool_key_for_input(cand: &RethArbiterCandidateInput) -> &str {
    match cand.route_family.as_str() {
        "direct_single" if cand.pool_ids.len() == 1 => cand.pool_ids[0].as_str(),
        "wsteth_two_hop" if !cand.pool_ids.is_empty() => {
            cand.pool_ids.last().map_or("", String::as_str)
        }
        "light_inventory" => "light_inventory",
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
    arbiter_req: RethArbiterRequest,
    lifecycle_adjusted_pool_ids: Vec<String>,
}

fn prepare_reth_joint_block(
    mut req: RethJointBlockRequest,
    wsteth_compact_wire: bool,
    arbiter_compact_wire: bool,
) -> Result<PreparedJointBlock, RethJointBlockError> {
    let norm_hash = validate_hash32(&req.block_hash, "block_hash")?;
    let clean_epoch = validate_nonempty_str(&req.collateral_epoch_id, "collateral_epoch_id")?;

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
    let mut direct_quotes = Vec::with_capacity(req.direct_pools.len());
    let mut seen_pool_ids = HashSet::with_capacity(req.direct_pools.len());
    let mut seen_venues = HashSet::with_capacity(req.direct_pools.len());

    for (idx, pool) in req.direct_pools.iter().enumerate() {
        let venue = validate_nonempty_str(&pool.venue, &format!("direct_pools[{idx}].venue"))?;
        if venue != pool.venue {
            return Err(RethJointBlockError::InvalidInput(format!(
                "direct_pools[{idx}].venue must not have leading/trailing whitespace"
            )));
        }
        let raw_pid = pool.pool_id.as_deref().ok_or_else(|| {
            RethJointBlockError::InvalidInput(format!(
                "direct_pools[{idx}].pool_id is required for joint block evaluation"
            ))
        })?;
        let pool_id = validate_hash32(raw_pid, &format!("direct_pools[{idx}].pool_id"))?;
        validate_direct_pool_protocol(pool.protocol.as_deref(), idx)?;

        if !seen_pool_ids.insert(pool_id.clone()) {
            return Err(RethJointBlockError::InvalidInput(format!(
                "duplicate direct_pools pool_id {pool_id:?}"
            )));
        }
        if !seen_venues.insert(venue.clone()) {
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

    // Stage 3: Assemble canonical RethBurnRouteCandidates identically to
    // `scripts/run_reth_joint_arbiter_shadow.py::build_block_route_candidates`.
    let mut candidate_inputs: Vec<RethArbiterCandidateInput> =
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
        candidate_inputs.push(RethArbiterCandidateInput {
            route_id: format!("direct_single:{}", dq.venue),
            route_family: "direct_single".to_owned(),
            path_tier: "fast".to_owned(),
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
        let leg1_pid = row.leg1_pool_id.to_owned();
        let leg2_pid = row.leg2_pool_id.to_owned();
        let prefix = leg2_pid.get(..10).ok_or_else(|| {
            RethJointBlockError::InvalidInput("leg2_pool_id shorter than 10 chars".to_owned())
        })?;
        let route_id = format!("wsteth_two_hop:{prefix}");
        candidate_inputs.push(RethArbiterCandidateInput {
            route_id: route_id.clone(),
            route_family: "wsteth_two_hop".to_owned(),
            path_tier: "slow".to_owned(),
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
            requires_inventory_reth_wei: U256::ZERO,
        });
    }

    if req.inventory_reth_wei >= req.probe_size_reth_wei
        && let Some(best_dex_eth_in_wei) = candidate_inputs.iter().map(|c| c.eth_in_wei).min()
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
        candidate_inputs.push(RethArbiterCandidateInput {
            route_id: "light_inventory".to_owned(),
            route_family: "light_inventory".to_owned(),
            path_tier: "fast".to_owned(),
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
            requires_inventory_reth_wei: req.probe_size_reth_wei,
        });
    }

    // Apply optional pool_lifecycle_adjustments identically to `apply_lifecycle_to_candidate`.
    let mut adjusted_keys = BTreeSet::new();
    if let Some(adjustments) = req.pool_lifecycle_adjustments.as_ref() {
        for cand in &mut candidate_inputs {
            let key = lifecycle_pool_key_for_input(cand).to_owned();
            if let Some(adj) = adjustments.get(&key) {
                cand.win_prob_bps = adj.win_prob_bps;
                cand.revert_prob_bps = adj.revert_prob_bps;
                if let Some(rg) = adj.revert_gas_used {
                    cand.revert_gas_used = rg;
                }
                if let Some(oc) = adj.opportunity_cost_wei {
                    cand.opportunity_cost_wei = oc;
                }
                adjusted_keys.insert(key);
            }
        }
    }

    // Stage 4 request assembled with zero intermediate JSON serialization.
    let arbiter_req = RethArbiterRequest {
        block_number: req.block_number,
        block_hash: norm_hash.clone(),
        collateral_epoch_id: clean_epoch.clone(),
        reth_burn_wei: req.probe_size_reth_wei,
        exchange_rate_wad: req.exchange_rate_wad,
        base_fee_wei: req.base_fee_wei,
        inventory_reth_wei: req.inventory_reth_wei,
        min_net_profit_wei: req.min_net_profit_wei,
        max_bribe_share_bps: req.max_bribe_share_bps,
        candidates: candidate_inputs,
        stress_base_fees_wei: req.stress_base_fees_wei,
        crossover_pairs: Vec::new(),
        anti_self_bid_audit: None,
        compact_wire: arbiter_compact_wire,
    };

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
        arbiter_req,
        lifecycle_adjusted_pool_ids: adjusted_keys.into_iter().collect(),
    })
}

fn evaluate_reth_joint_block_inner(
    req: RethJointBlockRequest,
    wsteth_compact_wire: bool,
) -> Result<RethJointBlockResponse, RethJointBlockError> {
    let prepared = prepare_reth_joint_block(req, wsteth_compact_wire, false)?;
    let mut validated_candidates = Vec::with_capacity(prepared.arbiter_req.candidates.len());
    for raw_cand in &prepared.arbiter_req.candidates {
        validated_candidates.push(RethBurnRouteCandidate::from_input(raw_cand)?);
    }

    let mut arbiter_resp = evaluate_reth_arbiter(&prepared.arbiter_req)?;
    if !prepared.include_crossovers {
        arbiter_resp.family_crossovers.clear();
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
        candidates: validated_candidates,
        decision: arbiter_resp.decision,
        stress_regimes: arbiter_resp.stress_decisions,
        family_crossovers: arbiter_resp.family_crossovers,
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

// --------------------------------------------------------------------------- compact wire serializer

#[derive(Serialize)]
struct CompactDirectQuoteTuple<'a>(
    &'a str,
    &'a str,
    #[serde(serialize_with = "serialize_opt_u256_fast")] Option<U256>,
    &'static str,
    bool,
    bool,
    #[serde(serialize_with = "serialize_opt_u256_fast")] Option<U256>,
    Option<i64>,
    #[serde(serialize_with = "serialize_opt_u256_fast")] Option<U256>,
    #[serde(serialize_with = "serialize_opt_u256_fast")] Option<U256>,
);

impl<'a> CompactDirectQuoteTuple<'a> {
    fn from_ref(q: &'a DirectPoolQuote) -> Self {
        Self(
            &q.pool_id,
            &q.venue,
            q.eth_in_wei,
            q.status,
            q.executable_in_active_tick,
            q.crosses_active_tick,
            q.effective_cost_wad,
            q.spread_bps,
            q.max_in_tick_reth_wei,
            q.sqrt_price_next,
        )
    }
}

#[derive(Serialize)]
struct CompactJointMetaTuple<'a>(
    u64,
    &'a str,
    &'a str,
    #[serde(serialize_with = "serialize_u256_fast")] U256,
    #[serde(serialize_with = "serialize_u256_fast")] U256,
    #[serde(serialize_with = "serialize_u256_fast")] U256,
    #[serde(serialize_with = "serialize_u256_fast")] U256,
    u32,
    #[serde(serialize_with = "serialize_u256_fast")] U256,
    u32,
);

#[derive(Serialize)]
struct CompactArbiterCrossoverTuple<'a>(
    #[serde(serialize_with = "serialize_opt_u512_fast")] Option<U512>,
    Option<SignedU512>,
    Option<U64AsDecStr>,
    &'a str,
    &'a str,
    &'static str,
    #[serde(serialize_with = "serialize_i128_str")] i128,
    SignedU512,
);

impl<'a> CompactArbiterCrossoverTuple<'a> {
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

#[derive(Serialize)]
struct CompactArbiterEvalTuple(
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

impl CompactArbiterEvalTuple {
    fn from_evaluated(
        ev: &EvaluatedRouteCandidate,
        idx_by_route: &HashMap<&str, usize>,
    ) -> Result<Self, RethJointBlockError> {
        let &cand_idx = idx_by_route.get(ev.route_id.as_str()).ok_or_else(|| {
            RethJointBlockError::InvalidInput(format!(
                "missing candidate index for route_id {:?}",
                ev.route_id
            ))
        })?;
        Ok(Self(
            cand_idx,
            ev.gross_spread_wei,
            ev.gas_cost_wei,
            ev.net_before_bribe_wei,
            ev.net_after_bribe_wei,
            ev.raw_max_bid_capacity_wei,
            ev.policy_max_bribe_wei,
            ev.bribe_within_policy_cap,
            ev.revert_gas_cost_wei,
            ev.ev_exact.numerator,
            U64AsDecStr(ev.ev_exact.denominator),
            ev.ev_floor_wei,
            ev.inventory_ok,
            ev.eligible,
            ev.rejection_reason,
        ))
    }
}

#[derive(Serialize)]
struct CompactArbiterDecisionTuple<'a>(
    #[serde(serialize_with = "serialize_u256_fast")] U256,
    Vec<CompactArbiterEvalTuple>,
    Vec<CompactArbiterEvalTuple>,
    Option<CompactArbiterCrossoverTuple<'a>>,
    &'a str,
);

impl<'a> CompactArbiterDecisionTuple<'a> {
    fn from_decision(
        dec: &'a RethBurnArbitrationDecision,
        idx_by_route: &HashMap<&str, usize>,
    ) -> Result<Self, RethJointBlockError> {
        let mut ranked = Vec::with_capacity(dec.ranked_eligible.len());
        for ev in &dec.ranked_eligible {
            ranked.push(CompactArbiterEvalTuple::from_evaluated(ev, idx_by_route)?);
        }
        let mut rejected = Vec::with_capacity(dec.rejected.len());
        for ev in &dec.rejected {
            rejected.push(CompactArbiterEvalTuple::from_evaluated(ev, idx_by_route)?);
        }
        Ok(Self(
            dec.base_fee_wei,
            ranked,
            rejected,
            dec.runner_up_crossover
                .as_ref()
                .map(CompactArbiterCrossoverTuple::from_ref),
            &dec.decision_sha256,
        ))
    }
}

#[derive(Serialize)]
struct CompactArbiterMetaTuple<'a>(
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
struct CompactArbiterEmbedded<'a> {
    schema: &'static str,
    meta: CompactArbiterMetaTuple<'a>,
    candidates: &'a [RethBurnRouteCandidate],
    decision: CompactArbiterDecisionTuple<'a>,
    stress_decisions: Vec<CompactArbiterDecisionTuple<'a>>,
    family_crossovers: BTreeMap<&'a str, CompactArbiterCrossoverTuple<'a>>,
    pair_crossovers: &'a [PairCrossoverEntry],
    anti_self_bid_audit: Option<&'a AntiSelfBidAuditResult>,
    execution_eligible: bool,
    release_permitted: bool,
    promotion_evaluated: bool,
    counts_toward_direct_5bps_gate: bool,
}

#[derive(Serialize)]
struct CompactJointBlockResponse<'a> {
    schema: &'static str,
    meta: CompactJointMetaTuple<'a>,
    direct_quotes: Vec<CompactDirectQuoteTuple<'a>>,
    wsteth_two_hop: &'a WstethTwoHopResponse,
    arbiter: CompactArbiterEmbedded<'a>,
    lifecycle_adjusted_pool_ids: &'a [String],
    execution_eligible: bool,
    release_permitted: bool,
    promotion_evaluated: bool,
    counts_toward_direct_5bps_gate: bool,
}

/// Evaluate request and serialize directly into `{"ok":true,"result":...}` JSON,
/// emitting the compact positional wire format when `req.compact_wire == Some(true)`.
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

    // Ultra-fast compact hot path when `include_crossovers == true`: delegates Stage 4 directly
    // to `evaluate_reth_arbiter_wire_json` (zero EvaluatedRouteCandidate heap clones).
    if req.include_crossovers {
        let prepared = prepare_reth_joint_block(req, true, true)?;
        let arbiter_wrapped = evaluate_reth_arbiter_wire_json(&prepared.arbiter_req)?;
        let arbiter_body = arbiter_wrapped
            .strip_prefix("{\"ok\":true,\"result\":")
            .and_then(|s| s.strip_suffix('}'))
            .ok_or_else(|| {
                RethJointBlockError::InvalidInput(
                    "unexpected arbiter compact wire envelope".to_owned(),
                )
            })?;

        let meta = CompactJointMetaTuple(
            prepared.block_number,
            &prepared.norm_hash,
            &prepared.clean_epoch,
            prepared.probe_size_reth_wei,
            prepared.exchange_rate_wad,
            prepared.base_fee_wei,
            prepared.inventory_reth_wei,
            prepared.inventory_refill_cost_bps,
            prepared.min_net_profit_wei,
            prepared.max_bribe_share_bps,
        );
        let compact_direct: Vec<CompactDirectQuoteTuple<'_>> = prepared
            .direct_quotes
            .iter()
            .map(CompactDirectQuoteTuple::from_ref)
            .collect();

        let ser_err = |_| {
            RethJointBlockError::InvalidInput("compact response serialization failed".to_owned())
        };
        let meta_json = serde_json::to_string(&meta).map_err(ser_err)?;
        let direct_json = serde_json::to_string(&compact_direct).map_err(ser_err)?;
        let wsteth_json = serde_json::to_string(&prepared.wsteth_resp).map_err(ser_err)?;
        let adj_json =
            serde_json::to_string(&prepared.lifecycle_adjusted_pool_ids).map_err(ser_err)?;

        let mut out = String::with_capacity(
            256 + meta_json.len()
                + direct_json.len()
                + wsteth_json.len()
                + arbiter_body.len()
                + adj_json.len(),
        );
        out.push_str("{\"ok\":true,\"result\":{\"schema\":\"");
        out.push_str(RETH_JOINT_BLOCK_COMPACT_SCHEMA);
        out.push_str("\",\"meta\":");
        out.push_str(&meta_json);
        out.push_str(",\"direct_quotes\":");
        out.push_str(&direct_json);
        out.push_str(",\"wsteth_two_hop\":");
        out.push_str(&wsteth_json);
        out.push_str(",\"arbiter\":");
        out.push_str(arbiter_body);
        out.push_str(",\"lifecycle_adjusted_pool_ids\":");
        out.push_str(&adj_json);
        out.push_str(
            ",\"execution_eligible\":false,\"release_permitted\":false,\
             \"promotion_evaluated\":false,\"counts_toward_direct_5bps_gate\":false}}",
        );
        return Ok(out);
    }

    let resp = evaluate_reth_joint_block_inner(req, true)?;

    let idx_by_route: HashMap<&str, usize> = resp
        .candidates
        .iter()
        .enumerate()
        .map(|(i, c)| (c.route_id.as_str(), i))
        .collect();

    let compact_direct: Vec<CompactDirectQuoteTuple<'_>> = resp
        .direct_quotes
        .iter()
        .map(CompactDirectQuoteTuple::from_ref)
        .collect();
    let compact_decision =
        CompactArbiterDecisionTuple::from_decision(&resp.decision, &idx_by_route)?;
    let mut compact_stress = Vec::with_capacity(resp.stress_regimes.len());
    for sd in &resp.stress_regimes {
        compact_stress.push(CompactArbiterDecisionTuple::from_decision(
            sd,
            &idx_by_route,
        )?);
    }
    let compact_xovers: BTreeMap<&str, CompactArbiterCrossoverTuple<'_>> = resp
        .family_crossovers
        .iter()
        .map(|(k, v)| (k.as_str(), CompactArbiterCrossoverTuple::from_ref(v)))
        .collect();

    let compact_arbiter = CompactArbiterEmbedded {
        schema: RETH_ARBITER_COMPACT_SCHEMA,
        meta: CompactArbiterMetaTuple(
            resp.block_number,
            &resp.block_hash,
            &resp.collateral_epoch_id,
            resp.probe_size_reth_wei,
            resp.exchange_rate_wad,
            resp.inventory_reth_wei,
            resp.min_net_profit_wei,
            resp.max_bribe_share_bps,
            resp.decision.eth_redeemed_wei,
        ),
        candidates: &resp.candidates,
        decision: compact_decision,
        stress_decisions: compact_stress,
        family_crossovers: compact_xovers,
        pair_crossovers: &[],
        anti_self_bid_audit: None,
        execution_eligible: false,
        release_permitted: false,
        promotion_evaluated: false,
        counts_toward_direct_5bps_gate: false,
    };

    let compact = CompactJointBlockResponse {
        schema: RETH_JOINT_BLOCK_COMPACT_SCHEMA,
        meta: CompactJointMetaTuple(
            resp.block_number,
            &resp.block_hash,
            &resp.collateral_epoch_id,
            resp.probe_size_reth_wei,
            resp.exchange_rate_wad,
            resp.base_fee_wei,
            resp.inventory_reth_wei,
            resp.inventory_refill_cost_bps,
            resp.min_net_profit_wei,
            resp.max_bribe_share_bps,
        ),
        direct_quotes: compact_direct,
        wsteth_two_hop: &resp.wsteth_two_hop,
        arbiter: compact_arbiter,
        lifecycle_adjusted_pool_ids: &resp.lifecycle_adjusted_pool_ids,
        execution_eligible: false,
        release_permitted: false,
        promotion_evaluated: false,
        counts_toward_direct_5bps_gate: false,
    };

    serde_json::to_string(&OkWrap {
        ok: true,
        result: compact,
    })
    .map_err(|_| {
        RethJointBlockError::InvalidInput("compact response serialization failed".to_owned())
    })
}

// --------------------------------------------------------------------------- unit tests

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cl_depth::{
        EKUBO_ETH_RETH_FEE_U64, EKUBO_ETH_RETH_VENUE, ekubo_tick_to_fixed_sqrt_ratio_x128,
        ekubo_to_fixed_x128, uniswap_tick_to_sqrt_price_x96,
    };
    use crate::reth_arbiter::RouteFamily;
    use crate::wsteth_two_hop::{
        EKUBO_CORE, EKUBO_ETH_WSTETH_FEE_U64, EKUBO_ETH_WSTETH_POOL_CONFIG,
        EKUBO_ETH_WSTETH_POOL_ID, EKUBO_ETH_WSTETH_TICK_SPACING, EKUBO_ETH_WSTETH_VENUE,
        RETH_TOKEN, UNIV4_POOL_MANAGER, UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
        UNIV4_WSTETH_RETH_PRIMARY_POOL_ID, UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        UNIV4_WSTETH_RETH_PRIMARY_VENUE, UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
        UNIV4_WSTETH_RETH_SECONDARY_POOL_ID, UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        UNIV4_WSTETH_RETH_SECONDARY_VENUE, WSTETH_TOKEN, WSTETH_TWO_HOP_COMPACT_SCHEMA,
        WSTETH_TWO_HOP_SCHEMA, ZERO_ADDRESS,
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
        assert_eq!(
            compact_val["result"]["wsteth_two_hop"]["schema"],
            WSTETH_TWO_HOP_COMPACT_SCHEMA
        );
        assert_eq!(
            compact_val["result"]["arbiter"]["schema"],
            RETH_ARBITER_COMPACT_SCHEMA
        );
        assert_eq!(
            compact_val["result"]["arbiter"]["decision"][4],
            verbose_val["result"]["decision"]["decision_sha256"]
        );
        assert_eq!(compact_val["result"]["execution_eligible"], false);
        assert_eq!(compact_val["result"]["release_permitted"], false);
        assert_eq!(compact_val["result"]["promotion_evaluated"], false);
        assert_eq!(
            compact_val["result"]["counts_toward_direct_5bps_gate"],
            false
        );
        assert!(compact_str.len() < verbose_str.len());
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
}
