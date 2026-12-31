//! Pure checked-integer, zero-float single-FFI 3-class heterogeneous (`k = 0..8`)
//! Rocket Pool inflow batch scheduler kernel.
//!
//! Moves the entire Wave 48 3-class heterogeneous `k = 0..8` Pareto-pruned subset optimizer
//! (`schedule_heterogeneous_inflow_batch` + `make_rust_size_sweep_batch_evaluator`) into ONE
//! compiled Rust call (`oasis_schedule_reth_heterogeneous_batch_json`), invoking
//! [`crate::reth_joint_block::evaluate_reth_joint_block_size_sweep`] directly in memory with
//! ZERO intermediate JSON round-trips between subsets and 0-wei / canonical `schedule_sha256`
//! bit-for-bit parity against Python.
//!
//! Design invariants:
//! - Zero floating-point arithmetic (`f32`/`f64` are never used; JSON floats fail closed).
//! - Pure checked integer arithmetic (`u32`/`u64`/`u128`/`U256`/`U512`/`SignedU512`) with zero
//!   panics.
//! - `#[serde(deny_unknown_fields)]` on every request DTO.
//! - Exact 3-class single-payment cold-overhead gas model (`minipool_v3`/`minipool_legacy` share
//!   `first_minipool_cold_overhead_gas`; `megapool` pays `megapool_cold_overhead_gas` once;
//!   `node_distributor` pays `node_distributor_cold_overhead_gas` once) plus `sum(c.gas_cost)`.
//! - Exact Pareto dominance pruning (`A` dominates `B` of same `k` iff
//!   `A.collat >= B.collat && A.extra_gas <= B.extra_gas`) and in-memory `(collat, extra_gas, k)`
//!   evaluation cache.
//! - Zero signing, key, RPC, or broadcast authority: every response permanently locks
//!   `execution_eligible = false`, `release_permitted = false`, `promotion_evaluated = false`,
//!   and `counts_toward_direct_5bps_gate = false`.

use std::cmp::Ordering;
use std::collections::{BTreeMap, HashMap, HashSet};

use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use sha2::{Digest, Sha256};
use thiserror::Error;

use crate::cl_depth::ClDepthPoolInput;
use crate::reth_arbiter::{
    BPS_DENOM, BPS_DENOM_U64, DEFAULT_MAX_BRIBE_SHARE_BPS, DEFAULT_MIN_NET_PROFIT_WEI, RouteFamily,
    SignedU512, StrictU256, WAD_U256, checked_mul_u512_u64, div_rem_u512_by_u64,
};
use crate::reth_joint_block::{
    DEFAULT_INVENTORY_REFILL_COST_BPS, MAX_DIRECT_POOLS, MAX_LIFECYCLE_ADJUSTMENTS,
    PoolLifecycleAdjustment, PreparedJointBlockSizeSweep, RethJointBlockError,
    RethJointBlockSizeSweepRequest, RouteFamilyOpportunityDeltas, WstethTwoHopSweepInput,
    u256_to_sweep_size_u128,
};
use crate::u256_math::{U256, U512, mul_div_down, mul_u256_to_u512};

pub const RETH_HETEROGENEOUS_BATCH_SCHEMA: &str = "oasis.rust-reth-heterogeneous-batch.v1";
pub const HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA: &str =
    "oasis.reth-heterogeneous-inflow-schedule.v1";

pub const MAX_SCHEDULABLE_MINIPOOLS: usize = 8;
pub const MAX_HETEROGENEOUS_EXACT_SEARCH_POOL: usize = 12;
pub const DEFAULT_HETEROGENEOUS_EXACT_SEARCH_POOL: usize = 12;
pub const MAX_BASE_SWEEP_SIZES: usize = 31;
pub const MAX_CANDIDATES_SUBMITTED: usize = 16_384;

pub const MIN_MINIPOOL_GAS_COST: u64 = 1;
pub const MAX_MINIPOOL_GAS_COST: u64 = 500_000;
pub const MAX_PROFILE_BASE_GAS: u64 = 10_000_000;
pub const MAX_PROFILE_OVERHEAD_GAS: u64 = 1_000_000;
pub const MAX_TOTAL_MINIPOOL_BATCH_GAS: u64 =
    (MAX_SCHEDULABLE_MINIPOOLS as u64) * MAX_MINIPOOL_GAS_COST + MAX_PROFILE_OVERHEAD_GAS;

// Wave 44 / Wave 47 / Wave 48 Osaka Mainnet empirical constants matching
// `src/oasis_agent/fastpath/reth_minipool_scheduler.py`.
pub const DEFAULT_ADDITIONAL_MINIPOOL_DISTRIBUTE_GAS: u64 = 44_932;
pub const DEFAULT_INVENTORY_PACKED_TO_STRUCT_OVERHEAD_GAS: u64 = 2_700;
pub const DEFAULT_EKUBO_PACKED_TO_STRUCT_OVERHEAD_GAS: u64 = 2_599;
pub const DEFAULT_WSTETH_PACKED_TO_STRUCT_OVERHEAD_GAS: u64 = 7_775;

pub const WAVE47_INVENTORY_0D_RAW_FALLBACK_GAS: u64 = 147_104;
pub const WAVE47_EKUBO_0D_CANONICAL_GAS: u64 = 192_718;
pub const WAVE47_WSTETH_0D_CANONICAL_GAS: u64 = 264_322;
pub const WAVE47_V3_MINIPOOL_MARGINAL_GAS: u64 = 42_731;
pub const WAVE47_V3_MINIPOOL_COLD_OVERHEAD_GAS: u64 = 6_876;
pub const WAVE48_MEGAPOOL_MARGINAL_GAS: u64 = 99_254;
pub const WAVE48_MEGAPOOL_COLD_OVERHEAD_GAS: u64 = 54_888;
pub const WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS: u64 = 118_817;
pub const WAVE48_NODE_DISTRIBUTOR_COLD_OVERHEAD_GAS: u64 = 51_588;

const ZERO_ADDRESS: &str = "0x0000000000000000000000000000000000000000";

#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum RethHeterogeneousBatchError {
    #[error("invalid input: {0}")]
    InvalidInput(String),
    #[error("joint block sweep error: {0}")]
    JointBlock(#[from] RethJointBlockError),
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

#[inline]
fn push_u64_dec(out: &mut String, val: u64) {
    let mut buf = [0u8; 24];
    let idx = write_u64_unpadded(val, &mut buf, 24);
    if let Ok(s) = std::str::from_utf8(&buf[idx..]) {
        out.push_str(s);
    }
}

#[inline]
fn push_u256_dec(out: &mut String, val: U256) {
    let mut buf = [0u8; 80];
    let idx = format_u256_into(val, &mut buf);
    if let Ok(s) = std::str::from_utf8(&buf[idx..]) {
        out.push_str(s);
    }
}

#[inline]
fn push_u512_dec(out: &mut String, val: U512) {
    let mut buf = [0u8; 160];
    let idx = format_u512_into(val, &mut buf);
    if let Ok(s) = std::str::from_utf8(&buf[idx..]) {
        out.push_str(s);
    }
}

#[inline]
fn push_opt_u256_dec(out: &mut String, val: Option<U256>) {
    match val {
        Some(v) => push_u256_dec(out, v),
        None => out.push_str("null"),
    }
}

#[inline]
fn push_opt_u512_dec(out: &mut String, val: Option<U512>) {
    match val {
        Some(v) => push_u512_dec(out, v),
        None => out.push_str("null"),
    }
}

#[inline]
fn push_opt_u64_dec(out: &mut String, val: Option<u64>) {
    match val {
        Some(v) => push_u64_dec(out, v),
        None => out.push_str("null"),
    }
}

#[inline]
fn push_compact_u256(out: &mut String, val: U256) {
    if let Some(small) = val.to_u64() {
        push_u64_dec(out, small);
    } else {
        out.push('"');
        push_u256_dec(out, val);
        out.push('"');
    }
}

#[inline]
fn push_compact_opt_u256(out: &mut String, val: Option<U256>) {
    match val {
        Some(v) => push_compact_u256(out, v),
        None => out.push_str("null"),
    }
}

#[inline]
fn push_compact_u512(out: &mut String, val: U512) {
    if let Some(small) = val.to_u256().and_then(U256::to_u64) {
        push_u64_dec(out, small);
    } else {
        out.push('"');
        push_u512_dec(out, val);
        out.push('"');
    }
}

#[inline]
fn push_compact_opt_u512(out: &mut String, val: Option<U512>) {
    match val {
        Some(v) => push_compact_u512(out, v),
        None => out.push_str("null"),
    }
}

#[inline]
fn push_json_bool(out: &mut String, val: bool) {
    out.push_str(if val { "true" } else { "false" });
}

#[inline]
fn push_json_ascii_str(out: &mut String, s: &str) {
    out.push('"');
    out.push_str(s);
    out.push('"');
}

#[inline]
fn push_json_opt_ascii_str(out: &mut String, s: Option<&str>) {
    match s {
        Some(v) => push_json_ascii_str(out, v),
        None => out.push_str("null"),
    }
}

fn push_json_str_slice(out: &mut String, items: &[String]) {
    out.push('[');
    for (idx, item) in items.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        push_json_ascii_str(out, item);
    }
    out.push(']');
}

fn push_json_source_kinds_slice(out: &mut String, items: &[InflowSourceKind]) {
    out.push('[');
    for (idx, item) in items.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        push_json_ascii_str(out, item.as_str());
    }
    out.push(']');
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

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_usize_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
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

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                parse_strict_u256_str(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_any(Visitor)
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

const fn default_max_minipools() -> usize {
    MAX_SCHEDULABLE_MINIPOOLS
}

const fn default_max_subset_candidates() -> usize {
    DEFAULT_HETEROGENEOUS_EXACT_SEARCH_POOL
}

const fn default_minipool_gas_cost() -> u64 {
    DEFAULT_ADDITIONAL_MINIPOOL_DISTRIBUTE_GAS
}

const fn default_true() -> bool {
    true
}

const fn default_source_kind() -> InflowSourceKind {
    InflowSourceKind::MinipoolV3
}

// --------------------------------------------------------------------------- domain types & DTOs

/// Rocket Pool inflow source classification for 3-class Osaka gas accounting.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum InflowSourceKind {
    MinipoolV3,
    MinipoolLegacy,
    Megapool,
    NodeDistributor,
}

impl InflowSourceKind {
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::MinipoolV3 => "minipool_v3",
            Self::MinipoolLegacy => "minipool_legacy",
            Self::Megapool => "megapool",
            Self::NodeDistributor => "node_distributor",
        }
    }

    pub fn parse(raw: &str) -> Result<Self, RethHeterogeneousBatchError> {
        match raw {
            "minipool_v3" => Ok(Self::MinipoolV3),
            "minipool_legacy" => Ok(Self::MinipoolLegacy),
            "megapool" => Ok(Self::Megapool),
            "node_distributor" => Ok(Self::NodeDistributor),
            _ => Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "source_kind must be one of ('minipool_v3', 'minipool_legacy', 'megapool', \
                 'node_distributor'), got {raw:?}"
            ))),
        }
    }

    #[must_use]
    pub const fn is_minipool_class(self) -> bool {
        matches!(self, Self::MinipoolV3 | Self::MinipoolLegacy)
    }
}

impl Serialize for InflowSourceKind {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(self.as_str())
    }
}

impl<'de> Deserialize<'de> for InflowSourceKind {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Visitor;
        impl de::Visitor<'_> for Visitor {
            type Value = InflowSourceKind;

            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str(
                    "one of 'minipool_v3', 'minipool_legacy', 'megapool', 'node_distributor'",
                )
            }

            fn visit_str<E: de::Error>(self, v: &str) -> Result<Self::Value, E> {
                InflowSourceKind::parse(v).map_err(E::custom)
            }
        }
        deserializer.deserialize_str(Visitor)
    }
}

/// Fixed-width packed vs struct call style matching `select_call_style_for_route_and_k`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum CallStyle {
    Packed0d,
    Packed1d,
    Packed2d,
    StructMultiD,
}

impl CallStyle {
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Packed0d => "packed_0d",
            Self::Packed1d => "packed_1d",
            Self::Packed2d => "packed_2d",
            Self::StructMultiD => "struct_multi_d",
        }
    }

    #[must_use]
    pub const fn for_route_and_k(route_family: RouteFamily, k: usize) -> Self {
        match route_family {
            RouteFamily::LightInventory => match k {
                0 => Self::Packed0d,
                1 => Self::Packed1d,
                2 => Self::Packed2d,
                _ => Self::StructMultiD,
            },
            RouteFamily::DirectSingle | RouteFamily::WstethTwoHop => match k {
                0 => Self::Packed0d,
                1 => Self::Packed1d,
                _ => Self::StructMultiD,
            },
            RouteFamily::DirectSplit => Self::StructMultiD,
        }
    }
}

/// Exact 4-key inflow source class breakdown.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize)]
pub struct SourceKindCounts {
    pub megapool: usize,
    pub minipool_legacy: usize,
    pub minipool_v3: usize,
    pub node_distributor: usize,
}

impl SourceKindCounts {
    #[must_use]
    pub fn from_kinds(kinds: &[InflowSourceKind]) -> Self {
        let mut counts = Self::default();
        for &kind in kinds {
            match kind {
                InflowSourceKind::MinipoolV3 => counts.minipool_v3 += 1,
                InflowSourceKind::MinipoolLegacy => counts.minipool_legacy += 1,
                InflowSourceKind::Megapool => counts.megapool += 1,
                InflowSourceKind::NodeDistributor => counts.node_distributor += 1,
            }
        }
        counts
    }
}

/// Pure-integer 12-field 3-class inflow & packed-to-struct gas profile matching `BatchGasProfile`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct BatchGasProfileInput {
    #[serde(deserialize_with = "serde_strict_u64::deserialize")]
    pub inventory_0d_gas: u64,
    #[serde(deserialize_with = "serde_strict_u64::deserialize")]
    pub ekubo_0d_gas: u64,
    #[serde(deserialize_with = "serde_strict_u64::deserialize")]
    pub wsteth_0d_gas: u64,
    #[serde(deserialize_with = "serde_strict_u64::deserialize")]
    pub inventory_packed_to_struct_overhead_gas: u64,
    #[serde(deserialize_with = "serde_strict_u64::deserialize")]
    pub ekubo_packed_to_struct_overhead_gas: u64,
    #[serde(deserialize_with = "serde_strict_u64::deserialize")]
    pub wsteth_packed_to_struct_overhead_gas: u64,
    #[serde(deserialize_with = "serde_strict_u64::deserialize")]
    pub first_minipool_cold_overhead_gas: u64,
    #[serde(deserialize_with = "serde_strict_u64::deserialize")]
    pub minipool_marginal_gas: u64,
    #[serde(deserialize_with = "serde_strict_u64::deserialize")]
    pub megapool_marginal_gas: u64,
    #[serde(deserialize_with = "serde_strict_u64::deserialize")]
    pub megapool_cold_overhead_gas: u64,
    #[serde(deserialize_with = "serde_strict_u64::deserialize")]
    pub node_distributor_marginal_gas: u64,
    #[serde(deserialize_with = "serde_strict_u64::deserialize")]
    pub node_distributor_cold_overhead_gas: u64,
}

impl BatchGasProfileInput {
    #[must_use]
    pub const fn wave48_canonical() -> Self {
        Self {
            inventory_0d_gas: WAVE47_INVENTORY_0D_RAW_FALLBACK_GAS,
            ekubo_0d_gas: WAVE47_EKUBO_0D_CANONICAL_GAS,
            wsteth_0d_gas: WAVE47_WSTETH_0D_CANONICAL_GAS,
            inventory_packed_to_struct_overhead_gas:
                DEFAULT_INVENTORY_PACKED_TO_STRUCT_OVERHEAD_GAS,
            ekubo_packed_to_struct_overhead_gas: DEFAULT_EKUBO_PACKED_TO_STRUCT_OVERHEAD_GAS,
            wsteth_packed_to_struct_overhead_gas: DEFAULT_WSTETH_PACKED_TO_STRUCT_OVERHEAD_GAS,
            first_minipool_cold_overhead_gas: WAVE47_V3_MINIPOOL_COLD_OVERHEAD_GAS,
            minipool_marginal_gas: WAVE47_V3_MINIPOOL_MARGINAL_GAS,
            megapool_marginal_gas: WAVE48_MEGAPOOL_MARGINAL_GAS,
            megapool_cold_overhead_gas: WAVE48_MEGAPOOL_COLD_OVERHEAD_GAS,
            node_distributor_marginal_gas: WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS,
            node_distributor_cold_overhead_gas: WAVE48_NODE_DISTRIBUTOR_COLD_OVERHEAD_GAS,
        }
    }

    pub fn validate(&self) -> Result<(), RethHeterogeneousBatchError> {
        let check_base = |v: u64, name: &str| -> Result<(), RethHeterogeneousBatchError> {
            if !(1..=MAX_PROFILE_BASE_GAS).contains(&v) {
                return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                    "gas_profile.{name} must be in 1..={MAX_PROFILE_BASE_GAS}, got {v}"
                )));
            }
            Ok(())
        };
        let check_overhead = |v: u64, name: &str| -> Result<(), RethHeterogeneousBatchError> {
            if v > MAX_PROFILE_OVERHEAD_GAS {
                return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                    "gas_profile.{name} must be in 0..={MAX_PROFILE_OVERHEAD_GAS}, got {v}"
                )));
            }
            Ok(())
        };
        let check_marginal = |v: u64, name: &str| -> Result<(), RethHeterogeneousBatchError> {
            if !(MIN_MINIPOOL_GAS_COST..=MAX_MINIPOOL_GAS_COST).contains(&v) {
                return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                    "gas_profile.{name} must be in {MIN_MINIPOOL_GAS_COST}..={MAX_MINIPOOL_GAS_COST}, got {v}"
                )));
            }
            Ok(())
        };

        check_base(self.inventory_0d_gas, "inventory_0d_gas")?;
        check_base(self.ekubo_0d_gas, "ekubo_0d_gas")?;
        check_base(self.wsteth_0d_gas, "wsteth_0d_gas")?;
        check_overhead(
            self.inventory_packed_to_struct_overhead_gas,
            "inventory_packed_to_struct_overhead_gas",
        )?;
        check_overhead(
            self.ekubo_packed_to_struct_overhead_gas,
            "ekubo_packed_to_struct_overhead_gas",
        )?;
        check_overhead(
            self.wsteth_packed_to_struct_overhead_gas,
            "wsteth_packed_to_struct_overhead_gas",
        )?;
        check_overhead(
            self.first_minipool_cold_overhead_gas,
            "first_minipool_cold_overhead_gas",
        )?;
        check_marginal(self.minipool_marginal_gas, "minipool_marginal_gas")?;
        check_marginal(self.megapool_marginal_gas, "megapool_marginal_gas")?;
        check_overhead(
            self.megapool_cold_overhead_gas,
            "megapool_cold_overhead_gas",
        )?;
        check_marginal(
            self.node_distributor_marginal_gas,
            "node_distributor_marginal_gas",
        )?;
        check_overhead(
            self.node_distributor_cold_overhead_gas,
            "node_distributor_cold_overhead_gas",
        )?;
        Ok(())
    }

    #[must_use]
    pub const fn cold_overhead_for_source_kind(&self, kind: InflowSourceKind) -> u64 {
        match kind {
            InflowSourceKind::MinipoolV3 | InflowSourceKind::MinipoolLegacy => {
                self.first_minipool_cold_overhead_gas
            }
            InflowSourceKind::Megapool => self.megapool_cold_overhead_gas,
            InflowSourceKind::NodeDistributor => self.node_distributor_cold_overhead_gas,
        }
    }

    #[must_use]
    pub const fn packed_to_struct_overhead_for_route(
        &self,
        route_family: RouteFamily,
        k: usize,
    ) -> u64 {
        match route_family {
            RouteFamily::LightInventory => {
                if k >= 3 {
                    self.inventory_packed_to_struct_overhead_gas
                } else {
                    0
                }
            }
            RouteFamily::DirectSingle => {
                if k >= 2 {
                    self.ekubo_packed_to_struct_overhead_gas
                } else {
                    0
                }
            }
            RouteFamily::WstethTwoHop => {
                if k >= 2 {
                    self.wsteth_packed_to_struct_overhead_gas
                } else {
                    0
                }
            }
            RouteFamily::DirectSplit => 0,
        }
    }

    /// Exact pure-integer 3-class inflow gas for a candidate subset (charges each class cold
    /// overhead at most ONCE plus `sum(c.gas_cost)`).
    pub fn heterogeneous_batch_gas(
        &self,
        subset: &[&ValidatedCandidate],
    ) -> Result<u64, RethHeterogeneousBatchError> {
        if subset.len() > MAX_SCHEDULABLE_MINIPOOLS {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "subset length ({}) exceeds MAX_SCHEDULABLE_MINIPOOLS ({MAX_SCHEDULABLE_MINIPOOLS})",
                subset.len()
            )));
        }
        if subset.is_empty() {
            return Ok(0);
        }
        let mut total_marginal: u64 = 0;
        let mut has_minipool = false;
        let mut has_megapool = false;
        let mut has_node_distributor = false;

        for item in subset {
            total_marginal = total_marginal
                .checked_add(item.gas_cost)
                .ok_or(RethHeterogeneousBatchError::Overflow("total_marginal_gas"))?;
            if item.source_kind.is_minipool_class() {
                has_minipool = true;
            } else if item.source_kind == InflowSourceKind::Megapool {
                has_megapool = true;
            } else {
                has_node_distributor = true;
            }
        }

        let mut cold_total: u64 = 0;
        if has_minipool {
            cold_total = cold_total
                .checked_add(self.first_minipool_cold_overhead_gas)
                .ok_or(RethHeterogeneousBatchError::Overflow("cold_total_gas"))?;
        }
        if has_megapool {
            cold_total = cold_total
                .checked_add(self.megapool_cold_overhead_gas)
                .ok_or(RethHeterogeneousBatchError::Overflow("cold_total_gas"))?;
        }
        if has_node_distributor {
            cold_total = cold_total
                .checked_add(self.node_distributor_cold_overhead_gas)
                .ok_or(RethHeterogeneousBatchError::Overflow("cold_total_gas"))?;
        }

        total_marginal
            .checked_add(cold_total)
            .ok_or(RethHeterogeneousBatchError::Overflow(
                "heterogeneous_batch_gas",
            ))
    }

    /// Zero-allocation version of [`Self::heterogeneous_batch_gas`] operating directly on
    /// indices into `ranked` (for stack-allocated subset enumeration).
    fn heterogeneous_batch_gas_for_indices(
        &self,
        ranked: &[ValidatedCandidate],
        indices: &[usize],
    ) -> Result<u64, RethHeterogeneousBatchError> {
        if indices.len() > MAX_SCHEDULABLE_MINIPOOLS {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "subset length ({}) exceeds MAX_SCHEDULABLE_MINIPOOLS ({MAX_SCHEDULABLE_MINIPOOLS})",
                indices.len()
            )));
        }
        if indices.is_empty() {
            return Ok(0);
        }
        let mut total_marginal: u64 = 0;
        let mut has_minipool = false;
        let mut has_megapool = false;
        let mut has_node_distributor = false;

        for &idx in indices {
            let item = &ranked[idx];
            total_marginal = total_marginal
                .checked_add(item.gas_cost)
                .ok_or(RethHeterogeneousBatchError::Overflow("total_marginal_gas"))?;
            if item.source_kind.is_minipool_class() {
                has_minipool = true;
            } else if item.source_kind == InflowSourceKind::Megapool {
                has_megapool = true;
            } else {
                has_node_distributor = true;
            }
        }

        let mut cold_total: u64 = 0;
        if has_minipool {
            cold_total = cold_total
                .checked_add(self.first_minipool_cold_overhead_gas)
                .ok_or(RethHeterogeneousBatchError::Overflow("cold_total_gas"))?;
        }
        if has_megapool {
            cold_total = cold_total
                .checked_add(self.megapool_cold_overhead_gas)
                .ok_or(RethHeterogeneousBatchError::Overflow("cold_total_gas"))?;
        }
        if has_node_distributor {
            cold_total = cold_total
                .checked_add(self.node_distributor_cold_overhead_gas)
                .ok_or(RethHeterogeneousBatchError::Overflow("cold_total_gas"))?;
        }

        total_marginal
            .checked_add(cold_total)
            .ok_or(RethHeterogeneousBatchError::Overflow(
                "heterogeneous_batch_gas",
            ))
    }
}

/// Candidate inflow source input (`minipool_v3`, `minipool_legacy`, `megapool`, `node_distributor`).
#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DistributableMinipoolInput {
    pub address: String,
    #[serde(with = "serde_strict_u256")]
    pub eth_balance_wei: U256,
    #[serde(with = "serde_strict_u256")]
    pub protocol_share_eth_wei: U256,
    #[serde(default = "default_minipool_gas_cost", with = "serde_strict_u64")]
    pub gas_cost: u64,
    #[serde(default = "default_source_kind")]
    pub source_kind: InflowSourceKind,
    #[serde(default = "default_true")]
    pub allowlisted: bool,
}

/// Normalized, validated candidate used internally by the optimizer.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ValidatedCandidate {
    pub address: String,
    pub eth_balance_wei: U256,
    pub protocol_share_eth_wei: U256,
    pub gas_cost: u64,
    pub source_kind: InflowSourceKind,
}

/// Block & pool snapshot inputs matching `RethJointBlockSizeSweepRequest` minus
/// `sweep_sizes_reth_wei` and `max_collateral_eth_wei`.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HeterogeneousBatchBaseRequest {
    #[serde(with = "serde_strict_u64")]
    pub block_number: u64,
    pub block_hash: String,
    pub collateral_epoch_id: String,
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
}

/// Single-FFI 3-class heterogeneous `k = 0..8` inflow batch scheduling request.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RethHeterogeneousBatchRequest {
    pub base_request: HeterogeneousBatchBaseRequest,
    pub base_sweep_sizes_reth_wei: Vec<StrictU256>,
    #[serde(with = "serde_strict_u256")]
    pub existing_collateral_eth_wei: U256,
    pub candidates: Vec<DistributableMinipoolInput>,
    #[serde(default = "BatchGasProfileInput::wave48_canonical")]
    pub gas_profile: BatchGasProfileInput,
    #[serde(default = "default_max_minipools", with = "serde_strict_usize")]
    pub max_minipools: usize,
    #[serde(default = "default_max_subset_candidates", with = "serde_strict_usize")]
    pub max_subset_candidates: usize,
    #[serde(default = "default_min_net_profit_wei", with = "serde_strict_u256")]
    pub min_net_profit_wei: U256,
}

/// Per-`k` heterogeneous evaluation summary matching `HeterogeneousBatchEvaluationPoint`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HeterogeneousBatchEvalPoint {
    pub k: usize,
    pub selected_addresses: Vec<String>,
    pub selected_source_kinds: Vec<InflowSourceKind>,
    pub source_kind_counts: SourceKindCounts,
    pub cumulative_collateral_eth_wei: U256,
    pub max_burnable_reth_wei: U256,
    pub extra_inflow_gas: u64,
    pub subsets_considered: usize,
    pub pareto_subsets_evaluated: usize,
    pub has_optimal: bool,
    pub optimal_burn_size_reth_wei: Option<U256>,
    pub optimal_route_family: Option<RouteFamily>,
    pub selected_call_style: Option<CallStyle>,
    pub expected_net_profit_wei: Option<U512>,
    pub policy_max_bribe_wei: Option<U512>,
    pub decision_sha256: Option<String>,
    pub capacity_exhausted: bool,
    pub unbounded_would_exceed_capacity: bool,
    pub greedy_prefix_addresses: Vec<String>,
    pub greedy_prefix_extra_inflow_gas: u64,
    pub greedy_prefix_expected_net_profit_wei: Option<U512>,
    pub subset_beats_greedy: bool,
}

/// Single-FFI 3-class heterogeneous batch scheduling response
/// (`oasis.rust-reth-heterogeneous-batch.v1`) with bit-exact canonical `schedule_sha256`
/// sealing for `oasis.reth-heterogeneous-inflow-schedule.v1`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RethHeterogeneousBatchResponse {
    pub schema: &'static str,
    pub schedule_schema: &'static str,
    pub schedule_sha256: String,
    pub block_number: u64,
    pub existing_collateral_eth_wei: U256,
    pub exchange_rate_wad: U256,
    pub base_fee_wei: U256,
    pub gas_profile: BatchGasProfileInput,
    pub candidates_submitted: usize,
    pub candidates_eligible: usize,
    pub exact_search_pool_size: usize,
    pub max_k_evaluated: usize,
    pub total_subsets_considered: usize,
    pub total_pareto_subsets_evaluated: usize,
    pub subsets_pruned_by_dominance: usize,
    pub has_optimal: bool,
    pub optimal_k: Option<usize>,
    pub selected_addresses: Vec<String>,
    pub selected_source_kinds: Vec<InflowSourceKind>,
    pub selected_source_kind_counts: SourceKindCounts,
    pub selected_call_style: Option<CallStyle>,
    pub cumulative_collateral_eth_wei: U256,
    pub max_burnable_reth_wei: U256,
    pub extra_inflow_gas: u64,
    pub optimal_burn_size_reth_wei: Option<U256>,
    pub optimal_route_family: Option<RouteFamily>,
    pub expected_net_profit_wei: Option<U512>,
    pub policy_max_bribe_wei: Option<U512>,
    pub decision_sha256: Option<String>,
    pub greedy_optimal_k: Option<usize>,
    pub greedy_expected_net_profit_wei: Option<U512>,
    pub exact_vs_greedy_profit_gain_wei: U512,
    pub skipped_higher_ranked_candidate: bool,
    pub evaluations_by_k: Vec<HeterogeneousBatchEvalPoint>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
    pub promotion_evaluated: bool,
    pub counts_toward_direct_5bps_gate: bool,
}

// --------------------------------------------------------------------------- validation helpers

fn normalize_nonzero_address(
    raw: &str,
    label: &str,
) -> Result<String, RethHeterogeneousBatchError> {
    let hex_part = raw.strip_prefix("0x").ok_or_else(|| {
        RethHeterogeneousBatchError::InvalidInput(format!(
            "{label} must be a 20-byte 0x-prefixed hex address"
        ))
    })?;
    if hex_part.len() != 40 || !hex_part.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(RethHeterogeneousBatchError::InvalidInput(format!(
            "{label} must be a 20-byte 0x-prefixed hex address"
        )));
    }
    let normalized = format!("0x{}", hex_part.to_ascii_lowercase());
    if normalized == ZERO_ADDRESS {
        return Err(RethHeterogeneousBatchError::InvalidInput(format!(
            "{label} must not be the zero address"
        )));
    }
    Ok(normalized)
}

fn normalize_hash32(raw: &str, label: &str) -> Result<String, RethHeterogeneousBatchError> {
    let hex_part = raw.strip_prefix("0x").ok_or_else(|| {
        RethHeterogeneousBatchError::InvalidInput(format!(
            "{label} must be a 32-byte 0x-prefixed hex string"
        ))
    })?;
    if hex_part.len() != 64 || !hex_part.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(RethHeterogeneousBatchError::InvalidInput(format!(
            "{label} must be a 32-byte 0x-prefixed hex string"
        )));
    }
    Ok(format!("0x{}", hex_part.to_ascii_lowercase()))
}

fn validate_nonempty_str(raw: &str, label: &str) -> Result<(), RethHeterogeneousBatchError> {
    if raw.is_empty() || raw.trim() != raw {
        return Err(RethHeterogeneousBatchError::InvalidInput(format!(
            "{label} must be a non-empty string without leading/trailing whitespace"
        )));
    }
    if raw.chars().any(|c| (c as u32) < 32) {
        return Err(RethHeterogeneousBatchError::InvalidInput(format!(
            "{label} must not contain control characters"
        )));
    }
    Ok(())
}

fn validate_base_lifecycle(
    raw: Option<&BTreeMap<String, PoolLifecycleAdjustment>>,
) -> Result<BTreeMap<String, PoolLifecycleAdjustment>, RethHeterogeneousBatchError> {
    let Some(adjustments) = raw else {
        return Ok(BTreeMap::new());
    };
    if adjustments.len() > MAX_LIFECYCLE_ADJUSTMENTS {
        return Err(RethHeterogeneousBatchError::InvalidInput(format!(
            "pool_lifecycle_adjustments count ({}) exceeds limit ({MAX_LIFECYCLE_ADJUSTMENTS})",
            adjustments.len()
        )));
    }
    let mut out = BTreeMap::new();
    for (key, adj) in adjustments {
        validate_nonempty_str(key, "pool_lifecycle_adjustments key")?;
        if key.bytes().any(|b| b.is_ascii_uppercase()) {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "pool_lifecycle_adjustments key {key:?} must be lowercase"
            )));
        }
        if let Some(hex_part) = key.strip_prefix("0x")
            && (hex_part.len() != 64 || !hex_part.bytes().all(|b| b.is_ascii_hexdigit()))
        {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "pool_lifecycle_adjustments hex key {key:?} must be a lowercase 32-byte 0x pool_id"
            )));
        }
        if adj.win_prob_bps > BPS_DENOM {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "pool_lifecycle_adjustments[{key:?}].win_prob_bps ({}) must be <= {BPS_DENOM}",
                adj.win_prob_bps
            )));
        }
        if adj.revert_prob_bps > BPS_DENOM {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "pool_lifecycle_adjustments[{key:?}].revert_prob_bps ({}) must be <= {BPS_DENOM}",
                adj.revert_prob_bps
            )));
        }
        let prob_sum = adj
            .win_prob_bps
            .checked_add(adj.revert_prob_bps)
            .ok_or(RethHeterogeneousBatchError::Overflow("lifecycle prob_sum"))?;
        if prob_sum > BPS_DENOM {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "pool_lifecycle_adjustments[{key:?}] win_prob_bps ({}) + revert_prob_bps ({}) must be <= {BPS_DENOM}",
                adj.win_prob_bps, adj.revert_prob_bps
            )));
        }
        out.insert(key.clone(), adj.clone());
    }
    Ok(out)
}

fn validate_and_rank_candidates(
    candidates: &[DistributableMinipoolInput],
) -> Result<Vec<ValidatedCandidate>, RethHeterogeneousBatchError> {
    if candidates.len() > MAX_CANDIDATES_SUBMITTED {
        return Err(RethHeterogeneousBatchError::InvalidInput(format!(
            "candidates count ({}) exceeds limit ({MAX_CANDIDATES_SUBMITTED})",
            candidates.len()
        )));
    }
    let mut seen_addresses: HashSet<String> = HashSet::with_capacity(candidates.len());
    let mut eligible: Vec<ValidatedCandidate> = Vec::with_capacity(candidates.len());

    for (idx, item) in candidates.iter().enumerate() {
        let addr = normalize_nonzero_address(&item.address, &format!("candidates[{idx}].address"))?;
        if !seen_addresses.insert(addr.clone()) {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "duplicate minipool address in candidates: {addr}"
            )));
        }
        if item.protocol_share_eth_wei > item.eth_balance_wei {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "candidates[{idx}].protocol_share_eth_wei ({}) exceeds eth_balance_wei ({})",
                item.protocol_share_eth_wei, item.eth_balance_wei
            )));
        }
        if !(MIN_MINIPOOL_GAS_COST..=MAX_MINIPOOL_GAS_COST).contains(&item.gas_cost) {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "candidates[{idx}].gas_cost must be in {MIN_MINIPOOL_GAS_COST}..={MAX_MINIPOOL_GAS_COST}, got {}",
                item.gas_cost
            )));
        }
        if item.allowlisted && !item.protocol_share_eth_wei.is_zero() {
            eligible.push(ValidatedCandidate {
                address: addr,
                eth_balance_wei: item.eth_balance_wei,
                protocol_share_eth_wei: item.protocol_share_eth_wei,
                gas_cost: item.gas_cost,
                source_kind: item.source_kind,
            });
        }
    }

    eligible.sort_by(compare_candidates_greedy);
    Ok(eligible)
}

/// Exact rational ETH-per-gas descending comparator via exact `U512` cross-multiplication:
/// `a.protocol_share_eth_wei * b.gas_cost > b.protocol_share_eth_wei * a.gas_cost`,
/// tie-breaking descending on `protocol_share_eth_wei` and ascending on normalized `address`.
fn compare_candidates_greedy(a: &ValidatedCandidate, b: &ValidatedCandidate) -> Ordering {
    let lhs = mul_u256_to_u512(a.protocol_share_eth_wei, U256::from_u64(b.gas_cost));
    let rhs = mul_u256_to_u512(b.protocol_share_eth_wei, U256::from_u64(a.gas_cost));
    rhs.cmp(&lhs)
        .then_with(|| b.protocol_share_eth_wei.cmp(&a.protocol_share_eth_wei))
        .then_with(|| a.address.cmp(&b.address))
}

/// Exact rational descending comparator by `protocol_share_eth_wei / (gas_cost + class_cold)`.
fn compare_effective_first_call_ratio(
    profile: &BatchGasProfileInput,
    a: &ValidatedCandidate,
    b: &ValidatedCandidate,
) -> Ordering {
    let a_gas = a.gas_cost + profile.cold_overhead_for_source_kind(a.source_kind);
    let b_gas = b.gas_cost + profile.cold_overhead_for_source_kind(b.source_kind);
    let lhs = mul_u256_to_u512(a.protocol_share_eth_wei, U256::from_u64(b_gas));
    let rhs = mul_u256_to_u512(b.protocol_share_eth_wei, U256::from_u64(a_gas));
    rhs.cmp(&lhs)
        .then_with(|| b.protocol_share_eth_wei.cmp(&a.protocol_share_eth_wei))
        .then_with(|| a.address.cmp(&b.address))
}

/// Mirrors Python `_select_heterogeneous_search_pool` identically:
/// returns indices into `ranked` sorted in canonical ascending greedy-rank order.
fn select_heterogeneous_search_pool(
    ranked: &[ValidatedCandidate],
    max_k: usize,
    max_pool: usize,
    gas_profile: &BatchGasProfileInput,
) -> Vec<usize> {
    if max_pool == 0 || ranked.is_empty() {
        return Vec::new();
    }
    if ranked.len() <= max_pool {
        return (0..ranked.len()).collect();
    }
    let greedy_keep = max_k.min(max_pool);
    let mut selected: Vec<usize> = (0..greedy_keep).collect();
    let mut remaining: Vec<usize> = (greedy_keep..ranked.len()).collect();
    remaining.sort_by(|&ia, &ib| {
        compare_effective_first_call_ratio(gas_profile, &ranked[ia], &ranked[ib])
    });
    let needed = max_pool - selected.len();
    selected.extend(remaining.into_iter().take(needed));
    // Preserve canonical greedy-rank order inside the search pool for deterministic subsets.
    selected.sort_unstable();
    selected
}

fn next_combination(indices: &mut [usize], n: usize) -> bool {
    let k = indices.len();
    if k == 0 {
        return false;
    }
    let mut i = k;
    while i > 0 {
        i -= 1;
        if indices[i] != i + n - k {
            indices[i] += 1;
            for j in (i + 1)..k {
                indices[j] = indices[j - 1] + 1;
            }
            return true;
        }
    }
    false
}

fn apply_lifecycle_delta(
    adjustments: &mut BTreeMap<String, PoolLifecycleAdjustment>,
    key: &str,
    delta_wei: U256,
) -> Result<(), RethHeterogeneousBatchError> {
    if delta_wei.is_zero() {
        return Ok(());
    }
    if let Some(existing) = adjustments.get_mut(key) {
        let prev = existing.opportunity_cost_wei.unwrap_or(U256::ZERO);
        let updated = prev.checked_add(delta_wei).ok_or_else(|| {
            RethHeterogeneousBatchError::InvalidInput(format!(
                "adjusted opportunity_cost_wei for {key:?} exceeds uint256"
            ))
        })?;
        existing.opportunity_cost_wei = Some(updated);
    } else {
        adjustments.insert(
            key.to_owned(),
            PoolLifecycleAdjustment {
                win_prob_bps: BPS_DENOM,
                revert_prob_bps: 0,
                revert_gas_used: None,
                opportunity_cost_wei: Some(delta_wei),
            },
        );
    }
    Ok(())
}

fn check_lifecycle_delta_overflow(
    base_lifecycle: &BTreeMap<String, PoolLifecycleAdjustment>,
    key: &str,
    delta_wei: U256,
) -> Result<(), RethHeterogeneousBatchError> {
    if delta_wei.is_zero() {
        return Ok(());
    }
    if let Some(existing) = base_lifecycle.get(key) {
        let prev = existing.opportunity_cost_wei.unwrap_or(U256::ZERO);
        prev.checked_add(delta_wei).ok_or_else(|| {
            RethHeterogeneousBatchError::InvalidInput(format!(
                "adjusted opportunity_cost_wei for {key:?} exceeds uint256"
            ))
        })?;
    }
    Ok(())
}

// --------------------------------------------------------------------------- per-subset evaluation

#[derive(Clone, Copy, Debug)]
struct ParsedSubsetSweep {
    has_optimal: bool,
    optimal_burn_size_reth_wei: Option<U256>,
    optimal_route_family: Option<RouteFamily>,
    selected_call_style: Option<CallStyle>,
    expected_net_profit_wei: Option<U512>,
    policy_max_bribe_wei: Option<U512>,
    capacity_exhausted: bool,
    unbounded_would_exceed_capacity: bool,
}

#[inline]
const fn max_extra_gas_for_k(k: usize) -> u64 {
    if k == 0 {
        0
    } else {
        let raw = (k as u64) * MAX_MINIPOOL_GAS_COST + MAX_PROFILE_OVERHEAD_GAS;
        if raw < MAX_TOTAL_MINIPOOL_BATCH_GAS {
            raw
        } else {
            MAX_TOTAL_MINIPOOL_BATCH_GAS
        }
    }
}

struct InProcessSweepContext {
    prepared: PreparedJointBlockSizeSweep,
    exchange_rate_wad: U256,
    base_fee_wei: U256,
    base_min_profit: U256,
    max_bribe_share_bps: u32,
    sorted_base_sizes_u128: Vec<u128>,
    max_base_size: U256,
    direct_pool_keys: Vec<String>,
    wsteth_pool_keys: Vec<String>,
    base_lifecycle: BTreeMap<String, PoolLifecycleAdjustment>,
    gas_profile: BatchGasProfileInput,
    scheduler_min_net_profit_wei: U256,
    cache: HashMap<(U256, u64, usize), ParsedSubsetSweep>,
    effective_sizes_scratch: Vec<u128>,
}

impl InProcessSweepContext {
    fn route_deltas_for(
        &self,
        extra_gas: u64,
        k: usize,
    ) -> Result<RouteFamilyOpportunityDeltas, RethHeterogeneousBatchError> {
        let inv_gas = extra_gas
            .checked_add(
                self.gas_profile
                    .packed_to_struct_overhead_for_route(RouteFamily::LightInventory, k),
            )
            .ok_or(RethHeterogeneousBatchError::Overflow("inv_extra_gas"))?;
        let dir_gas = extra_gas
            .checked_add(
                self.gas_profile
                    .packed_to_struct_overhead_for_route(RouteFamily::DirectSingle, k),
            )
            .ok_or(RethHeterogeneousBatchError::Overflow("dir_extra_gas"))?;
        let wst_gas = extra_gas
            .checked_add(
                self.gas_profile
                    .packed_to_struct_overhead_for_route(RouteFamily::WstethTwoHop, k),
            )
            .ok_or(RethHeterogeneousBatchError::Overflow("wst_extra_gas"))?;

        let inv_delta_wei = U256::from_u64(inv_gas)
            .checked_mul(self.base_fee_wei)
            .ok_or(RethHeterogeneousBatchError::Overflow("inv_delta_wei"))?;
        let dir_delta_wei = U256::from_u64(dir_gas)
            .checked_mul(self.base_fee_wei)
            .ok_or(RethHeterogeneousBatchError::Overflow("dir_delta_wei"))?;
        let wst_delta_wei = U256::from_u64(wst_gas)
            .checked_mul(self.base_fee_wei)
            .ok_or(RethHeterogeneousBatchError::Overflow("wst_delta_wei"))?;

        Ok(RouteFamilyOpportunityDeltas {
            light_inventory_delta_wei: inv_delta_wei,
            direct_single_delta_wei: dir_delta_wei,
            wsteth_two_hop_delta_wei: wst_delta_wei,
        })
    }

    fn eval_cached(
        &mut self,
        collat: U256,
        extra_gas: u64,
        k: usize,
    ) -> Result<ParsedSubsetSweep, RethHeterogeneousBatchError> {
        let cache_key = (collat, extra_gas, k);
        if let Some(&cached) = self.cache.get(&cache_key) {
            return Ok(cached);
        }

        let max_extra = max_extra_gas_for_k(k);
        if k == 0 && extra_gas != 0 {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "extra_inflow_gas must be 0 when k == 0, got {extra_gas}"
            )));
        }
        if k > 0 && extra_gas < (k as u64) * MIN_MINIPOOL_GAS_COST {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "extra_inflow_gas ({extra_gas}) below minimum for k={k}"
            )));
        }
        if extra_gas > max_extra {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "extra_inflow_gas ({extra_gas}) exceeds maximum ({max_extra}) for k={k}"
            )));
        }

        let exchange_rate_wad = self.exchange_rate_wad;
        let base_fee_wei = self.base_fee_wei;
        let base_min_profit = self.base_min_profit;
        let max_bribe_share_bps = self.max_bribe_share_bps;

        let max_burn = mul_div_down(collat, WAD_U256, exchange_rate_wad).ok_or(
            RethHeterogeneousBatchError::Overflow("max_burnable_reth_wei"),
        )?;
        let q_cap = max_burn.min(self.max_base_size);

        self.effective_sizes_scratch.clear();
        let q_cap_u128 = u256_to_sweep_size_u128(q_cap)
            .filter(|v| self.sorted_base_sizes_u128.binary_search(v).is_err());
        let mut injected = false;
        for &sz in &self.sorted_base_sizes_u128 {
            if let Some(qc) = q_cap_u128
                && !injected
                && qc < sz
            {
                self.effective_sizes_scratch.push(qc);
                injected = true;
            }
            self.effective_sizes_scratch.push(sz);
        }
        if let Some(qc) = q_cap_u128
            && !injected
        {
            self.effective_sizes_scratch.push(qc);
        }

        let route_deltas = self.route_deltas_for(extra_gas, k)?;
        if !self.base_lifecycle.is_empty() {
            check_lifecycle_delta_overflow(
                &self.base_lifecycle,
                "light_inventory",
                route_deltas.light_inventory_delta_wei,
            )?;
            for pid in &self.direct_pool_keys {
                check_lifecycle_delta_overflow(
                    &self.base_lifecycle,
                    pid,
                    route_deltas.direct_single_delta_wei,
                )?;
            }
            for pid in &self.wsteth_pool_keys {
                check_lifecycle_delta_overflow(
                    &self.base_lifecycle,
                    pid,
                    route_deltas.wsteth_two_hop_delta_wei,
                )?;
            }
        }

        let base_lc_opt = if self.base_lifecycle.is_empty() {
            None
        } else {
            Some(&self.base_lifecycle)
        };
        let sweep = self.prepared.evaluate_for_batch_subset(
            &self.effective_sizes_scratch,
            Some(collat),
            base_lc_opt,
            route_deltas,
        )?;

        let capacity_exhausted =
            max_burn.is_zero() || sweep.sizes_filtered_by_capacity == sweep.sizes_evaluated;
        let unbounded_exceeds = sweep.unbounded_would_exceed_capacity;

        let parsed = if !sweep.has_optimal {
            ParsedSubsetSweep {
                has_optimal: false,
                optimal_burn_size_reth_wei: None,
                optimal_route_family: None,
                selected_call_style: None,
                expected_net_profit_wei: None,
                policy_max_bribe_wei: None,
                capacity_exhausted,
                unbounded_would_exceed_capacity: unbounded_exceeds,
            }
        } else {
            let best_profit = sweep.best_expected_net_profit_wei.ok_or_else(|| {
                RethHeterogeneousBatchError::InvalidInput(
                    "sweep missing best_expected_net_profit_wei".into(),
                )
            })?;
            let mut best_bribe = sweep.best_policy_max_bribe_wei.ok_or_else(|| {
                RethHeterogeneousBatchError::InvalidInput(
                    "sweep missing best_policy_max_bribe_wei".into(),
                )
            })?;
            let best_family = sweep.best_route_family.ok_or_else(|| {
                RethHeterogeneousBatchError::InvalidInput("sweep missing best_route_family".into())
            })?;
            let best_size = sweep.best_size_reth_wei.ok_or_else(|| {
                RethHeterogeneousBatchError::InvalidInput("sweep missing best_size_reth_wei".into())
            })?;

            let winner_gas = extra_gas
                .checked_add(
                    self.gas_profile
                        .packed_to_struct_overhead_for_route(best_family, k),
                )
                .ok_or(RethHeterogeneousBatchError::Overflow("winner_extra_gas"))?;
            let winner_delta_wei = U256::from_u64(winner_gas)
                .checked_mul(base_fee_wei)
                .ok_or(RethHeterogeneousBatchError::Overflow("winner_delta_wei"))?;

            let net_before_adj: Option<SignedU512> =
                if let Some(raw_bid_cap) = sweep.best_winner_max_bid_capacity_wei {
                    let sum = raw_bid_cap
                        .checked_add(base_min_profit.to_u512())
                        .ok_or(RethHeterogeneousBatchError::Overflow("net_before_adj_sum"))?;
                    Some(SignedU512::from_u512_diff(sum, winner_delta_wei.to_u512()))
                } else {
                    None
                };

            let base_floor_signed = SignedU512::from_u256(base_min_profit);
            let sched_floor_signed = SignedU512::from_u256(self.scheduler_min_net_profit_wei);
            let below_net_floor = net_before_adj.is_some_and(|nba| nba < base_floor_signed);

            if best_profit < base_floor_signed
                || best_profit <= SignedU512::ZERO
                || below_net_floor
                || best_profit < sched_floor_signed
            {
                ParsedSubsetSweep {
                    has_optimal: false,
                    optimal_burn_size_reth_wei: None,
                    optimal_route_family: None,
                    selected_call_style: None,
                    expected_net_profit_wei: None,
                    policy_max_bribe_wei: None,
                    capacity_exhausted,
                    unbounded_would_exceed_capacity: unbounded_exceeds,
                }
            } else {
                if !winner_delta_wei.is_zero() {
                    let basis_u512 = match net_before_adj {
                        Some(nba) => nba.mag,
                        None => best_profit.mag,
                    };
                    let raw_cap = basis_u512
                        .checked_sub(base_min_profit.to_u512())
                        .unwrap_or(U512::ZERO);
                    let share_num =
                        checked_mul_u512_u64(basis_u512, u64::from(max_bribe_share_bps))
                            .ok_or(RethHeterogeneousBatchError::Overflow("share_cap_num"))?;
                    let (share_cap, _) = div_rem_u512_by_u64(share_num, BPS_DENOM_U64)
                        .ok_or(RethHeterogeneousBatchError::Overflow("share_cap_div"))?;
                    best_bribe = best_bribe.min(raw_cap).min(share_cap);
                }

                if capacity_exhausted {
                    return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                        "sweep[k={k}] returned has_optimal=true while capacity is exhausted"
                    )));
                }
                if best_size.is_zero() || best_size > max_burn {
                    return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                        "sweep[k={k}] best_size_reth_wei ({best_size}) out of 1..={max_burn}"
                    )));
                }
                let eth_needed = mul_div_down(best_size, exchange_rate_wad, WAD_U256)
                    .ok_or(RethHeterogeneousBatchError::Overflow("eth_needed"))?;
                if eth_needed > collat {
                    return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                        "sweep[k={k}] best_size_reth_wei ({best_size}) redeems {eth_needed} > \
                         cumulative_collateral_eth_wei ({collat})"
                    )));
                }

                ParsedSubsetSweep {
                    has_optimal: true,
                    optimal_burn_size_reth_wei: Some(best_size),
                    optimal_route_family: Some(best_family),
                    selected_call_style: Some(CallStyle::for_route_and_k(best_family, k)),
                    expected_net_profit_wei: Some(best_profit.mag),
                    policy_max_bribe_wei: Some(best_bribe),
                    capacity_exhausted,
                    unbounded_would_exceed_capacity: unbounded_exceeds,
                }
            }
        };

        self.cache.insert(cache_key, parsed);
        Ok(parsed)
    }

    /// Compute the exact canonical `decision_sha256` ONLY for the single winning `(k)` subset.
    fn compute_winner_decision_sha256(
        &mut self,
        best_size_reth_wei: U256,
        extra_gas: u64,
        k: usize,
    ) -> Result<String, RethHeterogeneousBatchError> {
        let size_u128 = u256_to_sweep_size_u128(best_size_reth_wei).ok_or_else(|| {
            RethHeterogeneousBatchError::InvalidInput(format!(
                "best_size_reth_wei ({best_size_reth_wei}) out of 1..2^127"
            ))
        })?;
        let route_deltas = self.route_deltas_for(extra_gas, k)?;
        let mut adjustments = self.base_lifecycle.clone();
        apply_lifecycle_delta(
            &mut adjustments,
            "light_inventory",
            route_deltas.light_inventory_delta_wei,
        )?;
        for pid in &self.direct_pool_keys {
            apply_lifecycle_delta(&mut adjustments, pid, route_deltas.direct_single_delta_wei)?;
        }
        for pid in &self.wsteth_pool_keys {
            apply_lifecycle_delta(&mut adjustments, pid, route_deltas.wsteth_two_hop_delta_wei)?;
        }
        let adj_opt = if adjustments.is_empty() {
            None
        } else {
            Some(&adjustments)
        };
        Ok(self
            .prepared
            .compute_decision_sha256_for_size(size_u128, adj_opt)?)
    }
}

// --------------------------------------------------------------------------- comparison keys

#[inline]
fn compare_stack_subset_addrs(ranked: &[ValidatedCandidate], a: &[u16], b: &[u16]) -> Ordering {
    for (&ia, &ib) in a.iter().zip(b.iter()) {
        let ord = ranked[usize::from(ia)]
            .address
            .cmp(&ranked[usize::from(ib)].address);
        if ord != Ordering::Equal {
            return ord;
        }
    }
    a.len().cmp(&b.len())
}

#[derive(Clone, Copy, Debug)]
struct StackSubsetOptKey {
    profit: U512,
    extra_gas: u64,
    burn_size: U256,
    k: usize,
    ranked_indices: [u16; MAX_SCHEDULABLE_MINIPOOLS],
}

impl StackSubsetOptKey {
    /// Returns `true` iff `self` is strictly better than `other` under exact deterministic order
    /// `(-expected_net_profit_wei, extra_inflow_gas, optimal_burn_size_reth_wei, selected_addresses)`.
    fn is_better_than(&self, other: &Self, ranked: &[ValidatedCandidate]) -> bool {
        other
            .profit
            .cmp(&self.profit)
            .then_with(|| self.extra_gas.cmp(&other.extra_gas))
            .then_with(|| self.burn_size.cmp(&other.burn_size))
            .then_with(|| {
                compare_stack_subset_addrs(
                    ranked,
                    &self.ranked_indices[..self.k],
                    &other.ranked_indices[..other.k],
                )
            })
            == Ordering::Less
    }
}

fn is_better_global_point(
    cand: &HeterogeneousBatchEvalPoint,
    best: &HeterogeneousBatchEvalPoint,
) -> bool {
    let (Some(cp), Some(cb), Some(bp), Some(bb)) = (
        cand.expected_net_profit_wei,
        cand.optimal_burn_size_reth_wei,
        best.expected_net_profit_wei,
        best.optimal_burn_size_reth_wei,
    ) else {
        return false;
    };
    bp.cmp(&cp)
        .then_with(|| cand.k.cmp(&best.k))
        .then_with(|| cand.extra_inflow_gas.cmp(&best.extra_inflow_gas))
        .then_with(|| cb.cmp(&bb))
        .then_with(|| cand.selected_addresses.cmp(&best.selected_addresses))
        == Ordering::Less
}

// --------------------------------------------------------------------------- canonical schedule_sha256

fn push_canonical_source_kind_counts(out: &mut String, counts: &SourceKindCounts) {
    out.push_str("{\"megapool\":");
    push_u64_dec(out, counts.megapool as u64);
    out.push_str(",\"minipool_legacy\":");
    push_u64_dec(out, counts.minipool_legacy as u64);
    out.push_str(",\"minipool_v3\":");
    push_u64_dec(out, counts.minipool_v3 as u64);
    out.push_str(",\"node_distributor\":");
    push_u64_dec(out, counts.node_distributor as u64);
    out.push('}');
}

fn push_canonical_gas_profile(out: &mut String, p: &BatchGasProfileInput) {
    out.push_str("{\"ekubo_0d_gas\":");
    push_u64_dec(out, p.ekubo_0d_gas);
    out.push_str(",\"ekubo_packed_to_struct_overhead_gas\":");
    push_u64_dec(out, p.ekubo_packed_to_struct_overhead_gas);
    out.push_str(",\"first_minipool_cold_overhead_gas\":");
    push_u64_dec(out, p.first_minipool_cold_overhead_gas);
    out.push_str(",\"inventory_0d_gas\":");
    push_u64_dec(out, p.inventory_0d_gas);
    out.push_str(",\"inventory_packed_to_struct_overhead_gas\":");
    push_u64_dec(out, p.inventory_packed_to_struct_overhead_gas);
    out.push_str(",\"megapool_cold_overhead_gas\":");
    push_u64_dec(out, p.megapool_cold_overhead_gas);
    out.push_str(",\"megapool_marginal_gas\":");
    push_u64_dec(out, p.megapool_marginal_gas);
    out.push_str(",\"minipool_marginal_gas\":");
    push_u64_dec(out, p.minipool_marginal_gas);
    out.push_str(",\"node_distributor_cold_overhead_gas\":");
    push_u64_dec(out, p.node_distributor_cold_overhead_gas);
    out.push_str(",\"node_distributor_marginal_gas\":");
    push_u64_dec(out, p.node_distributor_marginal_gas);
    out.push_str(",\"wsteth_0d_gas\":");
    push_u64_dec(out, p.wsteth_0d_gas);
    out.push_str(",\"wsteth_packed_to_struct_overhead_gas\":");
    push_u64_dec(out, p.wsteth_packed_to_struct_overhead_gas);
    out.push('}');
}

fn push_canonical_eval_point(out: &mut String, pt: &HeterogeneousBatchEvalPoint) {
    out.push_str("{\"capacity_exhausted\":");
    push_json_bool(out, pt.capacity_exhausted);
    out.push_str(",\"cumulative_collateral_eth_wei\":");
    push_u256_dec(out, pt.cumulative_collateral_eth_wei);
    out.push_str(",\"decision_sha256\":");
    push_json_opt_ascii_str(out, pt.decision_sha256.as_deref());
    out.push_str(",\"expected_net_profit_wei\":");
    push_opt_u512_dec(out, pt.expected_net_profit_wei);
    out.push_str(",\"extra_inflow_gas\":");
    push_u64_dec(out, pt.extra_inflow_gas);
    out.push_str(",\"greedy_prefix_addresses\":");
    push_json_str_slice(out, &pt.greedy_prefix_addresses);
    out.push_str(",\"greedy_prefix_expected_net_profit_wei\":");
    push_opt_u512_dec(out, pt.greedy_prefix_expected_net_profit_wei);
    out.push_str(",\"greedy_prefix_extra_inflow_gas\":");
    push_u64_dec(out, pt.greedy_prefix_extra_inflow_gas);
    out.push_str(",\"has_optimal\":");
    push_json_bool(out, pt.has_optimal);
    out.push_str(",\"k\":");
    push_u64_dec(out, pt.k as u64);
    out.push_str(",\"max_burnable_reth_wei\":");
    push_u256_dec(out, pt.max_burnable_reth_wei);
    out.push_str(",\"optimal_burn_size_reth_wei\":");
    push_opt_u256_dec(out, pt.optimal_burn_size_reth_wei);
    out.push_str(",\"optimal_route_family\":");
    push_json_opt_ascii_str(out, pt.optimal_route_family.map(RouteFamily::as_str));
    out.push_str(",\"pareto_subsets_evaluated\":");
    push_u64_dec(out, pt.pareto_subsets_evaluated as u64);
    out.push_str(",\"policy_max_bribe_wei\":");
    push_opt_u512_dec(out, pt.policy_max_bribe_wei);
    out.push_str(",\"selected_addresses\":");
    push_json_str_slice(out, &pt.selected_addresses);
    out.push_str(",\"selected_call_style\":");
    push_json_opt_ascii_str(out, pt.selected_call_style.map(CallStyle::as_str));
    out.push_str(",\"selected_source_kinds\":");
    push_json_source_kinds_slice(out, &pt.selected_source_kinds);
    out.push_str(",\"source_kind_counts\":");
    push_canonical_source_kind_counts(out, &pt.source_kind_counts);
    out.push_str(",\"subset_beats_greedy\":");
    push_json_bool(out, pt.subset_beats_greedy);
    out.push_str(",\"subsets_considered\":");
    push_u64_dec(out, pt.subsets_considered as u64);
    out.push_str(",\"unbounded_would_exceed_capacity\":");
    push_json_bool(out, pt.unbounded_would_exceed_capacity);
    out.push('}');
}

/// Computes the exact SHA-256 hex digest of Python's `canonical_json(unsigned_body)` for
/// `oasis.reth-heterogeneous-inflow-schedule.v1`.
fn compute_canonical_schedule_sha256(resp: &RethHeterogeneousBatchResponse) -> String {
    let mut buf = String::with_capacity(2048 + resp.evaluations_by_k.len() * 1024);
    buf.push_str("{\"base_fee_wei\":");
    push_u256_dec(&mut buf, resp.base_fee_wei);
    buf.push_str(",\"block_number\":");
    push_u64_dec(&mut buf, resp.block_number);
    buf.push_str(",\"candidates_eligible\":");
    push_u64_dec(&mut buf, resp.candidates_eligible as u64);
    buf.push_str(",\"candidates_submitted\":");
    push_u64_dec(&mut buf, resp.candidates_submitted as u64);
    buf.push_str(",\"counts_toward_direct_5bps_gate\":false,\"cumulative_collateral_eth_wei\":");
    push_u256_dec(&mut buf, resp.cumulative_collateral_eth_wei);
    buf.push_str(",\"decision_sha256\":");
    push_json_opt_ascii_str(&mut buf, resp.decision_sha256.as_deref());
    buf.push_str(",\"evaluations_by_k\":[");
    for (idx, pt) in resp.evaluations_by_k.iter().enumerate() {
        if idx > 0 {
            buf.push(',');
        }
        push_canonical_eval_point(&mut buf, pt);
    }
    buf.push_str("],\"exact_search_pool_size\":");
    push_u64_dec(&mut buf, resp.exact_search_pool_size as u64);
    buf.push_str(",\"exact_vs_greedy_profit_gain_wei\":");
    push_u512_dec(&mut buf, resp.exact_vs_greedy_profit_gain_wei);
    buf.push_str(",\"exchange_rate_wad\":");
    push_u256_dec(&mut buf, resp.exchange_rate_wad);
    buf.push_str(",\"execution_eligible\":false,\"existing_collateral_eth_wei\":");
    push_u256_dec(&mut buf, resp.existing_collateral_eth_wei);
    buf.push_str(",\"expected_net_profit_wei\":");
    push_opt_u512_dec(&mut buf, resp.expected_net_profit_wei);
    buf.push_str(",\"extra_inflow_gas\":");
    push_u64_dec(&mut buf, resp.extra_inflow_gas);
    buf.push_str(",\"gas_profile\":");
    push_canonical_gas_profile(&mut buf, &resp.gas_profile);
    buf.push_str(",\"greedy_expected_net_profit_wei\":");
    push_opt_u512_dec(&mut buf, resp.greedy_expected_net_profit_wei);
    buf.push_str(",\"greedy_optimal_k\":");
    push_opt_u64_dec(&mut buf, resp.greedy_optimal_k.map(|k| k as u64));
    buf.push_str(",\"has_optimal\":");
    push_json_bool(&mut buf, resp.has_optimal);
    buf.push_str(",\"max_burnable_reth_wei\":");
    push_u256_dec(&mut buf, resp.max_burnable_reth_wei);
    buf.push_str(",\"max_k_evaluated\":");
    push_u64_dec(&mut buf, resp.max_k_evaluated as u64);
    buf.push_str(",\"optimal_burn_size_reth_wei\":");
    push_opt_u256_dec(&mut buf, resp.optimal_burn_size_reth_wei);
    buf.push_str(",\"optimal_k\":");
    push_opt_u64_dec(&mut buf, resp.optimal_k.map(|k| k as u64));
    buf.push_str(",\"optimal_route_family\":");
    push_json_opt_ascii_str(&mut buf, resp.optimal_route_family.map(RouteFamily::as_str));
    buf.push_str(",\"policy_max_bribe_wei\":");
    push_opt_u512_dec(&mut buf, resp.policy_max_bribe_wei);
    buf.push_str(",\"promotion_evaluated\":false,\"release_permitted\":false,\"schema\":\"");
    buf.push_str(HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA);
    buf.push_str("\",\"selected_addresses\":");
    push_json_str_slice(&mut buf, &resp.selected_addresses);
    buf.push_str(",\"selected_call_style\":");
    push_json_opt_ascii_str(&mut buf, resp.selected_call_style.map(CallStyle::as_str));
    buf.push_str(",\"selected_source_kind_counts\":");
    push_canonical_source_kind_counts(&mut buf, &resp.selected_source_kind_counts);
    buf.push_str(",\"selected_source_kinds\":");
    push_json_source_kinds_slice(&mut buf, &resp.selected_source_kinds);
    buf.push_str(",\"skipped_higher_ranked_candidate\":");
    push_json_bool(&mut buf, resp.skipped_higher_ranked_candidate);
    buf.push_str(",\"total_pareto_subsets_evaluated\":");
    push_u64_dec(&mut buf, resp.total_pareto_subsets_evaluated as u64);
    buf.push_str(",\"total_subsets_considered\":");
    push_u64_dec(&mut buf, resp.total_subsets_considered as u64);
    buf.push('}');

    hex::encode(Sha256::digest(buf.as_bytes()))
}

// --------------------------------------------------------------------------- compact wire JSON

fn write_wire_eval_point(out: &mut String, pt: &HeterogeneousBatchEvalPoint) {
    out.push_str("{\"k\":");
    push_u64_dec(out, pt.k as u64);
    out.push_str(",\"selected_addresses\":");
    push_json_str_slice(out, &pt.selected_addresses);
    out.push_str(",\"selected_source_kinds\":");
    push_json_source_kinds_slice(out, &pt.selected_source_kinds);
    out.push_str(",\"source_kind_counts\":");
    push_canonical_source_kind_counts(out, &pt.source_kind_counts);
    out.push_str(",\"cumulative_collateral_eth_wei\":");
    push_compact_u256(out, pt.cumulative_collateral_eth_wei);
    out.push_str(",\"max_burnable_reth_wei\":");
    push_compact_u256(out, pt.max_burnable_reth_wei);
    out.push_str(",\"extra_inflow_gas\":");
    push_u64_dec(out, pt.extra_inflow_gas);
    out.push_str(",\"subsets_considered\":");
    push_u64_dec(out, pt.subsets_considered as u64);
    out.push_str(",\"pareto_subsets_evaluated\":");
    push_u64_dec(out, pt.pareto_subsets_evaluated as u64);
    out.push_str(",\"has_optimal\":");
    push_json_bool(out, pt.has_optimal);
    out.push_str(",\"optimal_burn_size_reth_wei\":");
    push_compact_opt_u256(out, pt.optimal_burn_size_reth_wei);
    out.push_str(",\"optimal_route_family\":");
    push_json_opt_ascii_str(out, pt.optimal_route_family.map(RouteFamily::as_str));
    out.push_str(",\"selected_call_style\":");
    push_json_opt_ascii_str(out, pt.selected_call_style.map(CallStyle::as_str));
    out.push_str(",\"expected_net_profit_wei\":");
    push_compact_opt_u512(out, pt.expected_net_profit_wei);
    out.push_str(",\"policy_max_bribe_wei\":");
    push_compact_opt_u512(out, pt.policy_max_bribe_wei);
    out.push_str(",\"decision_sha256\":");
    push_json_opt_ascii_str(out, pt.decision_sha256.as_deref());
    out.push_str(",\"capacity_exhausted\":");
    push_json_bool(out, pt.capacity_exhausted);
    out.push_str(",\"unbounded_would_exceed_capacity\":");
    push_json_bool(out, pt.unbounded_would_exceed_capacity);
    out.push_str(",\"greedy_prefix_addresses\":");
    push_json_str_slice(out, &pt.greedy_prefix_addresses);
    out.push_str(",\"greedy_prefix_extra_inflow_gas\":");
    push_u64_dec(out, pt.greedy_prefix_extra_inflow_gas);
    out.push_str(",\"greedy_prefix_expected_net_profit_wei\":");
    push_compact_opt_u512(out, pt.greedy_prefix_expected_net_profit_wei);
    out.push_str(",\"subset_beats_greedy\":");
    push_json_bool(out, pt.subset_beats_greedy);
    out.push('}');
}

fn write_heterogeneous_batch_json(out: &mut String, resp: &RethHeterogeneousBatchResponse) {
    out.push_str("{\"schema\":\"");
    out.push_str(resp.schema);
    out.push_str("\",\"schedule_schema\":\"");
    out.push_str(resp.schedule_schema);
    out.push_str("\",\"schedule_sha256\":\"");
    out.push_str(&resp.schedule_sha256);
    out.push_str("\",\"block_number\":");
    push_u64_dec(out, resp.block_number);
    out.push_str(",\"existing_collateral_eth_wei\":");
    push_compact_u256(out, resp.existing_collateral_eth_wei);
    out.push_str(",\"exchange_rate_wad\":");
    push_compact_u256(out, resp.exchange_rate_wad);
    out.push_str(",\"base_fee_wei\":");
    push_compact_u256(out, resp.base_fee_wei);
    out.push_str(",\"gas_profile\":");
    push_canonical_gas_profile(out, &resp.gas_profile);
    out.push_str(",\"candidates_submitted\":");
    push_u64_dec(out, resp.candidates_submitted as u64);
    out.push_str(",\"candidates_eligible\":");
    push_u64_dec(out, resp.candidates_eligible as u64);
    out.push_str(",\"exact_search_pool_size\":");
    push_u64_dec(out, resp.exact_search_pool_size as u64);
    out.push_str(",\"max_k_evaluated\":");
    push_u64_dec(out, resp.max_k_evaluated as u64);
    out.push_str(",\"total_subsets_considered\":");
    push_u64_dec(out, resp.total_subsets_considered as u64);
    out.push_str(",\"total_pareto_subsets_evaluated\":");
    push_u64_dec(out, resp.total_pareto_subsets_evaluated as u64);
    out.push_str(",\"subsets_pruned_by_dominance\":");
    push_u64_dec(out, resp.subsets_pruned_by_dominance as u64);
    out.push_str(",\"has_optimal\":");
    push_json_bool(out, resp.has_optimal);
    out.push_str(",\"optimal_k\":");
    push_opt_u64_dec(out, resp.optimal_k.map(|k| k as u64));
    out.push_str(",\"selected_addresses\":");
    push_json_str_slice(out, &resp.selected_addresses);
    out.push_str(",\"selected_source_kinds\":");
    push_json_source_kinds_slice(out, &resp.selected_source_kinds);
    out.push_str(",\"selected_source_kind_counts\":");
    push_canonical_source_kind_counts(out, &resp.selected_source_kind_counts);
    out.push_str(",\"selected_call_style\":");
    push_json_opt_ascii_str(out, resp.selected_call_style.map(CallStyle::as_str));
    out.push_str(",\"cumulative_collateral_eth_wei\":");
    push_compact_u256(out, resp.cumulative_collateral_eth_wei);
    out.push_str(",\"max_burnable_reth_wei\":");
    push_compact_u256(out, resp.max_burnable_reth_wei);
    out.push_str(",\"extra_inflow_gas\":");
    push_u64_dec(out, resp.extra_inflow_gas);
    out.push_str(",\"optimal_burn_size_reth_wei\":");
    push_compact_opt_u256(out, resp.optimal_burn_size_reth_wei);
    out.push_str(",\"optimal_route_family\":");
    push_json_opt_ascii_str(out, resp.optimal_route_family.map(RouteFamily::as_str));
    out.push_str(",\"expected_net_profit_wei\":");
    push_compact_opt_u512(out, resp.expected_net_profit_wei);
    out.push_str(",\"policy_max_bribe_wei\":");
    push_compact_opt_u512(out, resp.policy_max_bribe_wei);
    out.push_str(",\"decision_sha256\":");
    push_json_opt_ascii_str(out, resp.decision_sha256.as_deref());
    out.push_str(",\"greedy_optimal_k\":");
    push_opt_u64_dec(out, resp.greedy_optimal_k.map(|k| k as u64));
    out.push_str(",\"greedy_expected_net_profit_wei\":");
    push_compact_opt_u512(out, resp.greedy_expected_net_profit_wei);
    out.push_str(",\"exact_vs_greedy_profit_gain_wei\":");
    push_compact_u512(out, resp.exact_vs_greedy_profit_gain_wei);
    out.push_str(",\"skipped_higher_ranked_candidate\":");
    push_json_bool(out, resp.skipped_higher_ranked_candidate);
    out.push_str(",\"evaluations_by_k\":[");
    for (idx, pt) in resp.evaluations_by_k.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        write_wire_eval_point(out, pt);
    }
    out.push_str(
        "],\"execution_eligible\":false,\"release_permitted\":false,\
         \"promotion_evaluated\":false,\"counts_toward_direct_5bps_gate\":false}",
    );
}

// --------------------------------------------------------------------------- core optimizer

/// Execute the full 3-class heterogeneous `k = 0..8` Pareto-pruned inflow batch scheduler
/// completely in-process with ZERO JSON round-trips between subset sweeps.
pub fn schedule_reth_heterogeneous_batch(
    req: &RethHeterogeneousBatchRequest,
) -> Result<RethHeterogeneousBatchResponse, RethHeterogeneousBatchError> {
    schedule_reth_heterogeneous_batch_owned(req.clone())
}

fn schedule_reth_heterogeneous_batch_owned(
    req: RethHeterogeneousBatchRequest,
) -> Result<RethHeterogeneousBatchResponse, RethHeterogeneousBatchError> {
    let base = req.base_request;

    // 1. Validate top-level bounds & gas profile.
    req.gas_profile.validate()?;
    if req.max_minipools > MAX_SCHEDULABLE_MINIPOOLS {
        return Err(RethHeterogeneousBatchError::InvalidInput(format!(
            "max_minipools must be in 0..={MAX_SCHEDULABLE_MINIPOOLS}, got {}",
            req.max_minipools
        )));
    }
    if req.max_subset_candidates > MAX_HETEROGENEOUS_EXACT_SEARCH_POOL {
        return Err(RethHeterogeneousBatchError::InvalidInput(format!(
            "max_subset_candidates must be in 0..={MAX_HETEROGENEOUS_EXACT_SEARCH_POOL}, got {}",
            req.max_subset_candidates
        )));
    }

    let norm_block_hash = normalize_hash32(&base.block_hash, "base_request.block_hash")?;
    validate_nonempty_str(
        &base.collateral_epoch_id,
        "base_request.collateral_epoch_id",
    )?;
    if base.exchange_rate_wad.is_zero() {
        return Err(RethHeterogeneousBatchError::InvalidInput(
            "base_request.exchange_rate_wad must be >= 1".into(),
        ));
    }
    if base.inventory_refill_cost_bps > BPS_DENOM {
        return Err(RethHeterogeneousBatchError::InvalidInput(format!(
            "base_request.inventory_refill_cost_bps must be <= {BPS_DENOM}, got {}",
            base.inventory_refill_cost_bps
        )));
    }
    if base.max_bribe_share_bps > BPS_DENOM {
        return Err(RethHeterogeneousBatchError::InvalidInput(format!(
            "base_request.max_bribe_share_bps must be <= {BPS_DENOM}, got {}",
            base.max_bribe_share_bps
        )));
    }
    if base.direct_pools.len() > MAX_DIRECT_POOLS {
        return Err(RethHeterogeneousBatchError::InvalidInput(format!(
            "base_request.direct_pools count ({}) exceeds limit ({MAX_DIRECT_POOLS})",
            base.direct_pools.len()
        )));
    }

    // 2. Validate & sort base sweep sizes (1..=31 unique sizes in 1..2^127).
    if req.base_sweep_sizes_reth_wei.is_empty()
        || req.base_sweep_sizes_reth_wei.len() > MAX_BASE_SWEEP_SIZES
    {
        return Err(RethHeterogeneousBatchError::InvalidInput(format!(
            "base_sweep_sizes_reth_wei must contain 1..={MAX_BASE_SWEEP_SIZES} sizes \
             (reserving 1 slot for q_cap injection), got {}",
            req.base_sweep_sizes_reth_wei.len()
        )));
    }
    let mut sorted_base_sizes_u128: Vec<u128> =
        Vec::with_capacity(req.base_sweep_sizes_reth_wei.len());
    for (idx, item) in req.base_sweep_sizes_reth_wei.iter().enumerate() {
        let size_u128 = u256_to_sweep_size_u128(item.0).ok_or_else(|| {
            RethHeterogeneousBatchError::InvalidInput(format!(
                "base_sweep_sizes_reth_wei[{idx}] must be in 1..2^127"
            ))
        })?;
        sorted_base_sizes_u128.push(size_u128);
    }
    sorted_base_sizes_u128.sort_unstable();
    for pair in sorted_base_sizes_u128.windows(2) {
        if pair[0] == pair[1] {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "duplicate size in base_sweep_sizes_reth_wei: {}",
                pair[0]
            )));
        }
    }
    let max_base_size = U256::from_u128(
        *sorted_base_sizes_u128
            .last()
            .ok_or_else(|| RethHeterogeneousBatchError::InvalidInput("empty base sweep".into()))?,
    );

    // 3. Validate direct & wstETH pool IDs (no duplicates, no cross-family overlap).
    let mut direct_pool_keys: Vec<String> = Vec::with_capacity(base.direct_pools.len());
    let mut direct_set: HashSet<String> = HashSet::with_capacity(base.direct_pools.len());
    for (idx, pool) in base.direct_pools.iter().enumerate() {
        let raw_pid = pool.pool_id.as_deref().ok_or_else(|| {
            RethHeterogeneousBatchError::InvalidInput(format!(
                "base_request.direct_pools[{idx}].pool_id is required"
            ))
        })?;
        let pid = normalize_hash32(
            raw_pid,
            &format!("base_request.direct_pools[{idx}].pool_id"),
        )?;
        if !direct_set.insert(pid.clone()) {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "duplicate pool_id in base_request.direct_pools: {pid}"
            )));
        }
        direct_pool_keys.push(pid);
    }

    let mut wsteth_pool_keys: Vec<String> = Vec::with_capacity(base.wsteth_two_hop.v4_pools.len());
    let mut wsteth_set: HashSet<String> =
        HashSet::with_capacity(base.wsteth_two_hop.v4_pools.len());
    for (idx, pool) in base.wsteth_two_hop.v4_pools.iter().enumerate() {
        let pid = normalize_hash32(
            &pool.pool_id,
            &format!("base_request.wsteth_two_hop.v4_pools[{idx}].pool_id"),
        )?;
        if !wsteth_set.insert(pid.clone()) {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "duplicate pool_id in base_request.wsteth_two_hop.v4_pools: {pid}"
            )));
        }
        if direct_set.contains(&pid) {
            return Err(RethHeterogeneousBatchError::InvalidInput(format!(
                "direct_pools and wsteth_two_hop.v4_pools share pool_id: {pid}"
            )));
        }
        wsteth_pool_keys.push(pid);
    }

    let base_lifecycle = validate_base_lifecycle(base.pool_lifecycle_adjustments.as_ref())?;

    // 4. Validate, filter, and greedily rank candidates; select exact search pool.
    let candidates_submitted = req.candidates.len();
    let ranked = validate_and_rank_candidates(&req.candidates)?;
    let candidates_eligible = ranked.len();
    let max_k = req.max_minipools.min(candidates_eligible);
    let search_pool_indices = select_heterogeneous_search_pool(
        &ranked,
        max_k,
        req.max_subset_candidates,
        &req.gas_profile,
    );

    // 5. Construct pre-parsed, block-level size-cached sweep engine ONCE (moving owned pools).
    let block_number = base.block_number;
    let exchange_rate_wad = base.exchange_rate_wad;
    let base_fee_wei = base.base_fee_wei;
    let base_min_profit = base.min_net_profit_wei;
    let max_bribe_share_bps = base.max_bribe_share_bps;

    let mut wsteth_template = base.wsteth_two_hop;
    wsteth_template.reth_out_sizes_wei.clear();
    let sweep_template = RethJointBlockSizeSweepRequest {
        block_number,
        block_hash: norm_block_hash,
        collateral_epoch_id: base.collateral_epoch_id,
        sweep_sizes_reth_wei: Vec::new(),
        exchange_rate_wad,
        base_fee_wei,
        inventory_reth_wei: base.inventory_reth_wei,
        inventory_refill_cost_bps: base.inventory_refill_cost_bps,
        min_net_profit_wei: base_min_profit,
        max_bribe_share_bps,
        direct_pools: base.direct_pools,
        wsteth_two_hop: wsteth_template,
        pool_lifecycle_adjustments: None,
        max_collateral_eth_wei: None,
    };
    let prepared = PreparedJointBlockSizeSweep::from_owned(sweep_template)?;

    let effective_cap = sorted_base_sizes_u128.len() + 1;
    let mut ctx = InProcessSweepContext {
        prepared,
        exchange_rate_wad,
        base_fee_wei,
        base_min_profit,
        max_bribe_share_bps,
        sorted_base_sizes_u128,
        max_base_size,
        direct_pool_keys,
        wsteth_pool_keys,
        base_lifecycle,
        gas_profile: req.gas_profile,
        scheduler_min_net_profit_wei: req.min_net_profit_wei,
        cache: HashMap::with_capacity(96),
        effective_sizes_scratch: Vec::with_capacity(effective_cap),
    };

    let existing_collat = req.existing_collateral_eth_wei;
    let rate_wad = exchange_rate_wad;

    // 6a. Pre-compute compact stack-allocated Pareto frontiers for k = 0..=max_k (zero Vec/String
    //     allocs per combination) and collect all unique burn sizes for batched wsteth_two_hop warming.
    #[derive(Clone, Copy)]
    struct StackSubsetRow {
        collat: U256,
        extra_gas: u64,
        ranked_indices: [u16; MAX_SCHEDULABLE_MINIPOOLS],
    }

    struct PreparedKLevel {
        k: usize,
        greedy_collat: U256,
        greedy_gas: u64,
        subsets_considered: usize,
        pareto_frontier: Vec<StackSubsetRow>,
    }

    let mut levels: Vec<PreparedKLevel> = Vec::with_capacity(max_k + 1);
    let mut warm_sizes: Vec<u128> = Vec::with_capacity(ctx.sorted_base_sizes_u128.len() + 96);
    warm_sizes.extend_from_slice(&ctx.sorted_base_sizes_u128);

    let push_q_cap = |collat: U256, warm: &mut Vec<u128>| {
        if let Some(mb) = mul_div_down(collat, WAD_U256, rate_wad) {
            let qc = mb.min(max_base_size);
            if let Some(qc_u128) = u256_to_sweep_size_u128(qc) {
                warm.push(qc_u128);
            }
        }
    };

    let gas_profile = req.gas_profile;
    let mut raw_subsets: Vec<StackSubsetRow> = Vec::new();
    for k in 0..=max_k {
        let mut greedy_idxs = [0usize; MAX_SCHEDULABLE_MINIPOOLS];
        let mut greedy_collat = existing_collat;
        for (slot, cand) in ranked[..k].iter().enumerate() {
            greedy_idxs[slot] = slot;
            greedy_collat = greedy_collat
                .checked_add(cand.protocol_share_eth_wei)
                .ok_or_else(|| {
                    RethHeterogeneousBatchError::InvalidInput(
                        "cumulative_collateral_eth_wei exceeds uint256".into(),
                    )
                })?;
        }
        let greedy_gas =
            gas_profile.heterogeneous_batch_gas_for_indices(&ranked, &greedy_idxs[..k])?;
        push_q_cap(greedy_collat, &mut warm_sizes);

        let (subsets_considered, pareto_frontier) = if k == 0 || k > search_pool_indices.len() {
            (1usize, Vec::new())
        } else {
            let pool_n = search_pool_indices.len();
            let mut combo_pos: [usize; MAX_SCHEDULABLE_MINIPOOLS] = [0; MAX_SCHEDULABLE_MINIPOOLS];
            for (slot, item) in combo_pos.iter_mut().enumerate().take(k) {
                *item = slot;
            }
            raw_subsets.clear();

            loop {
                let mut sub_collat = existing_collat;
                let mut ranked_idxs = [0u16; MAX_SCHEDULABLE_MINIPOOLS];
                let mut total_marginal: u64 = 0;
                let mut has_minipool = false;
                let mut has_megapool = false;
                let mut has_node_distributor = false;
                for slot in 0..k {
                    let r_idx = search_pool_indices[combo_pos[slot]];
                    let cand = &ranked[r_idx];
                    sub_collat = sub_collat
                        .checked_add(cand.protocol_share_eth_wei)
                        .ok_or_else(|| {
                            RethHeterogeneousBatchError::InvalidInput(
                                "cumulative_collateral_eth_wei exceeds uint256".into(),
                            )
                        })?;
                    total_marginal = total_marginal
                        .checked_add(cand.gas_cost)
                        .ok_or(RethHeterogeneousBatchError::Overflow("total_marginal_gas"))?;
                    if cand.source_kind.is_minipool_class() {
                        has_minipool = true;
                    } else if cand.source_kind == InflowSourceKind::Megapool {
                        has_megapool = true;
                    } else {
                        has_node_distributor = true;
                    }
                    ranked_idxs[slot] = r_idx as u16;
                }
                let mut cold_total: u64 = 0;
                if has_minipool {
                    cold_total = cold_total
                        .checked_add(gas_profile.first_minipool_cold_overhead_gas)
                        .ok_or(RethHeterogeneousBatchError::Overflow("cold_total_gas"))?;
                }
                if has_megapool {
                    cold_total = cold_total
                        .checked_add(gas_profile.megapool_cold_overhead_gas)
                        .ok_or(RethHeterogeneousBatchError::Overflow("cold_total_gas"))?;
                }
                if has_node_distributor {
                    cold_total = cold_total
                        .checked_add(gas_profile.node_distributor_cold_overhead_gas)
                        .ok_or(RethHeterogeneousBatchError::Overflow("cold_total_gas"))?;
                }
                let sub_gas = total_marginal.checked_add(cold_total).ok_or(
                    RethHeterogeneousBatchError::Overflow("heterogeneous_batch_gas"),
                )?;
                raw_subsets.push(StackSubsetRow {
                    collat: sub_collat,
                    extra_gas: sub_gas,
                    ranked_indices: ranked_idxs,
                });
                if !next_combination(&mut combo_pos[..k], pool_n) {
                    break;
                }
            }

            let considered = raw_subsets.len();
            // Exact Pareto frontier over (collateral DESC, extra_gas ASC, canonical addresses ASC).
            raw_subsets.sort_by(|a, b| {
                b.collat
                    .cmp(&a.collat)
                    .then_with(|| a.extra_gas.cmp(&b.extra_gas))
                    .then_with(|| {
                        compare_stack_subset_addrs(
                            &ranked,
                            &a.ranked_indices[..k],
                            &b.ranked_indices[..k],
                        )
                    })
            });
            let mut frontier: Vec<StackSubsetRow> = Vec::with_capacity(16);
            let mut min_gas_seen: Option<u64> = None;
            for &row in &raw_subsets {
                if min_gas_seen.is_none_or(|min_g| row.extra_gas < min_g) {
                    min_gas_seen = Some(row.extra_gas);
                    push_q_cap(row.collat, &mut warm_sizes);
                    frontier.push(row);
                }
            }
            (considered, frontier)
        };

        levels.push(PreparedKLevel {
            k,
            greedy_collat,
            greedy_gas,
            subsets_considered,
            pareto_frontier,
        });
    }

    // 6b. Batch-warm ALL unique burn sizes (base grid + all distinct q_caps across k=0..=max_k)
    //     in ceil(N / 32) calls to `evaluate_wsteth_two_hop` + pre-parsed direct quotes.
    ctx.prepared.warm_sizes(&warm_sizes)?;

    // 6c. Evaluate k = 0..=max_k from the pre-warmed cache with deferred winner-only SHA-256.
    let mut evaluations: Vec<HeterogeneousBatchEvalPoint> = Vec::with_capacity(max_k + 1);
    let mut total_considered: usize = 0;
    let mut total_pareto: usize = 0;

    for level in levels {
        let k = level.k;
        let greedy_collat = level.greedy_collat;
        let greedy_gas = level.greedy_gas;
        let greedy_addrs: Vec<String> = ranked[..k].iter().map(|c| c.address.clone()).collect();
        let greedy_parsed = ctx.eval_cached(greedy_collat, greedy_gas, k)?;
        let greedy_profit = if greedy_parsed.has_optimal {
            greedy_parsed.expected_net_profit_wei
        } else {
            None
        };

        let mut greedy_idxs = [0u16; MAX_SCHEDULABLE_MINIPOOLS];
        for (slot, item) in greedy_idxs.iter_mut().enumerate().take(k) {
            *item = slot as u16;
        }

        let (subsets_considered, pareto_evaluated, best_idxs, best_collat, best_gas, best_parsed) =
            if k == 0 || k > search_pool_indices.len() {
                (
                    1usize,
                    1usize,
                    greedy_idxs,
                    greedy_collat,
                    greedy_gas,
                    greedy_parsed,
                )
            } else {
                let considered = level.subsets_considered;
                let pareto_count = level.pareto_frontier.len();

                // Seed with greedy prefix so exact search is guaranteed >= greedy at every k.
                let mut best_idxs = greedy_idxs;
                let mut best_collat = greedy_collat;
                let mut best_gas = greedy_gas;
                let mut best_parsed = greedy_parsed;
                let mut best_key: Option<StackSubsetOptKey> = if best_parsed.has_optimal {
                    match (
                        best_parsed.expected_net_profit_wei,
                        best_parsed.optimal_burn_size_reth_wei,
                    ) {
                        (Some(profit), Some(burn_size)) => Some(StackSubsetOptKey {
                            profit,
                            extra_gas: greedy_gas,
                            burn_size,
                            k,
                            ranked_indices: greedy_idxs,
                        }),
                        _ => None,
                    }
                } else {
                    None
                };

                for row in level.pareto_frontier {
                    let parsed = ctx.eval_cached(row.collat, row.extra_gas, k)?;
                    if parsed.has_optimal
                        && let (Some(profit), Some(burn_size)) = (
                            parsed.expected_net_profit_wei,
                            parsed.optimal_burn_size_reth_wei,
                        )
                    {
                        let cand_key = StackSubsetOptKey {
                            profit,
                            extra_gas: row.extra_gas,
                            burn_size,
                            k,
                            ranked_indices: row.ranked_indices,
                        };
                        if best_key
                            .as_ref()
                            .is_none_or(|bk| cand_key.is_better_than(bk, &ranked))
                        {
                            best_key = Some(cand_key);
                            best_idxs = row.ranked_indices;
                            best_collat = row.collat;
                            best_gas = row.extra_gas;
                            best_parsed = parsed;
                        }
                    }
                }

                (
                    considered,
                    pareto_count,
                    best_idxs,
                    best_collat,
                    best_gas,
                    best_parsed,
                )
            };

        total_considered = total_considered
            .checked_add(subsets_considered)
            .ok_or(RethHeterogeneousBatchError::Overflow("total_considered"))?;
        total_pareto = total_pareto
            .checked_add(pareto_evaluated)
            .ok_or(RethHeterogeneousBatchError::Overflow("total_pareto"))?;

        let decision_sha256 = if best_parsed.has_optimal {
            let best_size = best_parsed.optimal_burn_size_reth_wei.ok_or_else(|| {
                RethHeterogeneousBatchError::InvalidInput(
                    "optimal subset missing optimal_burn_size_reth_wei".into(),
                )
            })?;
            Some(ctx.compute_winner_decision_sha256(best_size, best_gas, k)?)
        } else {
            None
        };

        let selected_addresses: Vec<String> = best_idxs[..k]
            .iter()
            .map(|&idx| ranked[usize::from(idx)].address.clone())
            .collect();
        let selected_source_kinds: Vec<InflowSourceKind> = best_idxs[..k]
            .iter()
            .map(|&idx| ranked[usize::from(idx)].source_kind)
            .collect();
        let source_kind_counts = SourceKindCounts::from_kinds(&selected_source_kinds);
        let max_burn = mul_div_down(best_collat, WAD_U256, rate_wad).ok_or(
            RethHeterogeneousBatchError::Overflow("max_burnable_reth_wei"),
        )?;
        let best_profit = if best_parsed.has_optimal {
            best_parsed.expected_net_profit_wei
        } else {
            None
        };
        let beats_greedy = best_profit.unwrap_or(U512::ZERO) > greedy_profit.unwrap_or(U512::ZERO);

        evaluations.push(HeterogeneousBatchEvalPoint {
            k,
            selected_addresses,
            selected_source_kinds,
            source_kind_counts,
            cumulative_collateral_eth_wei: best_collat,
            max_burnable_reth_wei: max_burn,
            extra_inflow_gas: best_gas,
            subsets_considered,
            pareto_subsets_evaluated: pareto_evaluated,
            has_optimal: best_parsed.has_optimal,
            optimal_burn_size_reth_wei: best_parsed.optimal_burn_size_reth_wei,
            optimal_route_family: best_parsed.optimal_route_family,
            selected_call_style: best_parsed.selected_call_style,
            expected_net_profit_wei: best_profit,
            policy_max_bribe_wei: best_parsed.policy_max_bribe_wei,
            decision_sha256,
            capacity_exhausted: best_parsed.capacity_exhausted,
            unbounded_would_exceed_capacity: best_parsed.unbounded_would_exceed_capacity,
            greedy_prefix_addresses: greedy_addrs,
            greedy_prefix_extra_inflow_gas: greedy_gas,
            greedy_prefix_expected_net_profit_wei: greedy_profit,
            subset_beats_greedy: beats_greedy,
        });
    }

    // 7. Select global optimum and greedy baseline summary across k = 0..=max_k.
    let mut optimal_idx: Option<usize> = None;
    let mut greedy_opt_k: Option<usize> = None;
    let mut greedy_opt_profit: Option<U512> = None;

    for (idx, pt) in evaluations.iter().enumerate() {
        if let Some(gp) = pt.greedy_prefix_expected_net_profit_wei
            && greedy_opt_profit.is_none_or(|cur| gp > cur)
        {
            greedy_opt_profit = Some(gp);
            greedy_opt_k = Some(pt.k);
        }
        if !pt.has_optimal
            || pt.expected_net_profit_wei.is_none()
            || pt.optimal_burn_size_reth_wei.is_none()
        {
            continue;
        }
        if optimal_idx.is_none_or(|best_i| is_better_global_point(pt, &evaluations[best_i])) {
            optimal_idx = Some(idx);
        }
    }

    let existing_max_burn = mul_div_down(existing_collat, WAD_U256, rate_wad)
        .ok_or(RethHeterogeneousBatchError::Overflow("existing_max_burn"))?;

    let subsets_pruned_by_dominance = total_considered.saturating_sub(total_pareto);

    let mut resp = match optimal_idx {
        Some(opt_i) => {
            let opt = &evaluations[opt_i];
            let selected_profit = opt.expected_net_profit_wei.unwrap_or(U512::ZERO);
            let greedy_profit = greedy_opt_profit.unwrap_or(U512::ZERO);
            let exact_gain = selected_profit.checked_sub(greedy_profit).ok_or(
                RethHeterogeneousBatchError::Overflow("exact_gain_underflow"),
            )?;
            let sel_set: HashSet<&str> =
                opt.selected_addresses.iter().map(String::as_str).collect();
            let greedy_set: HashSet<&str> = opt
                .greedy_prefix_addresses
                .iter()
                .map(String::as_str)
                .collect();
            let skipped_higher = sel_set != greedy_set;

            RethHeterogeneousBatchResponse {
                schema: RETH_HETEROGENEOUS_BATCH_SCHEMA,
                schedule_schema: HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA,
                schedule_sha256: String::new(),
                block_number,
                existing_collateral_eth_wei: existing_collat,
                exchange_rate_wad: rate_wad,
                base_fee_wei,
                gas_profile: req.gas_profile,
                candidates_submitted,
                candidates_eligible,
                exact_search_pool_size: search_pool_indices.len(),
                max_k_evaluated: max_k,
                total_subsets_considered: total_considered,
                total_pareto_subsets_evaluated: total_pareto,
                subsets_pruned_by_dominance,
                has_optimal: true,
                optimal_k: Some(opt.k),
                selected_addresses: opt.selected_addresses.clone(),
                selected_source_kinds: opt.selected_source_kinds.clone(),
                selected_source_kind_counts: opt.source_kind_counts,
                selected_call_style: opt.selected_call_style,
                cumulative_collateral_eth_wei: opt.cumulative_collateral_eth_wei,
                max_burnable_reth_wei: opt.max_burnable_reth_wei,
                extra_inflow_gas: opt.extra_inflow_gas,
                optimal_burn_size_reth_wei: opt.optimal_burn_size_reth_wei,
                optimal_route_family: opt.optimal_route_family,
                expected_net_profit_wei: opt.expected_net_profit_wei,
                policy_max_bribe_wei: opt.policy_max_bribe_wei,
                decision_sha256: opt.decision_sha256.clone(),
                greedy_optimal_k: greedy_opt_k,
                greedy_expected_net_profit_wei: greedy_opt_profit,
                exact_vs_greedy_profit_gain_wei: exact_gain,
                skipped_higher_ranked_candidate: skipped_higher,
                evaluations_by_k: evaluations,
                execution_eligible: false,
                release_permitted: false,
                promotion_evaluated: false,
                counts_toward_direct_5bps_gate: false,
            }
        }
        None => RethHeterogeneousBatchResponse {
            schema: RETH_HETEROGENEOUS_BATCH_SCHEMA,
            schedule_schema: HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA,
            schedule_sha256: String::new(),
            block_number,
            existing_collateral_eth_wei: existing_collat,
            exchange_rate_wad: rate_wad,
            base_fee_wei,
            gas_profile: req.gas_profile,
            candidates_submitted,
            candidates_eligible,
            exact_search_pool_size: search_pool_indices.len(),
            max_k_evaluated: max_k,
            total_subsets_considered: total_considered,
            total_pareto_subsets_evaluated: total_pareto,
            subsets_pruned_by_dominance,
            has_optimal: false,
            optimal_k: None,
            selected_addresses: Vec::new(),
            selected_source_kinds: Vec::new(),
            selected_source_kind_counts: SourceKindCounts::default(),
            selected_call_style: None,
            cumulative_collateral_eth_wei: existing_collat,
            max_burnable_reth_wei: existing_max_burn,
            extra_inflow_gas: 0,
            optimal_burn_size_reth_wei: None,
            optimal_route_family: None,
            expected_net_profit_wei: None,
            policy_max_bribe_wei: None,
            decision_sha256: None,
            greedy_optimal_k: greedy_opt_k,
            greedy_expected_net_profit_wei: greedy_opt_profit,
            exact_vs_greedy_profit_gain_wei: U512::ZERO,
            skipped_higher_ranked_candidate: false,
            evaluations_by_k: evaluations,
            execution_eligible: false,
            release_permitted: false,
            promotion_evaluated: false,
            counts_toward_direct_5bps_gate: false,
        },
    };

    resp.schedule_sha256 = compute_canonical_schedule_sha256(&resp);
    Ok(resp)
}

/// Evaluate from raw JSON string and emit ONLY the compact zero-float result JSON.
pub fn schedule_reth_heterogeneous_batch_json(
    request_json: &str,
) -> Result<String, RethHeterogeneousBatchError> {
    let req: RethHeterogeneousBatchRequest = serde_json::from_str(request_json)
        .map_err(|err| RethHeterogeneousBatchError::InvalidInput(err.to_string()))?;
    let resp = schedule_reth_heterogeneous_batch_owned(req)?;
    let mut out = String::with_capacity(2048 + resp.evaluations_by_k.len() * 1024);
    write_heterogeneous_batch_json(&mut out, &resp);
    Ok(out)
}

/// FFI wire wrapper emitting `{"ok":true,"result":<batch JSON>}` in one pre-sized buffer.
pub fn schedule_reth_heterogeneous_batch_wire_json(
    request_json: &str,
) -> Result<String, RethHeterogeneousBatchError> {
    let req: RethHeterogeneousBatchRequest = serde_json::from_str(request_json)
        .map_err(|err| RethHeterogeneousBatchError::InvalidInput(err.to_string()))?;
    let resp = schedule_reth_heterogeneous_batch_owned(req)?;
    let mut out = String::with_capacity(2080 + resp.evaluations_by_k.len() * 1024);
    out.push_str("{\"ok\":true,\"result\":");
    write_heterogeneous_batch_json(&mut out, &resp);
    out.push('}');
    Ok(out)
}

// --------------------------------------------------------------------------- unit tests

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{Value, json};
    use std::time::Instant;

    const GWEI: u128 = 1_000_000_000;
    const WAD: u128 = 1_000_000_000_000_000_000;
    const BLK_NUMBER: u64 = 26_734_269;
    const RATE_WAD: &str = "1178627113708307255";

    fn mp_addr(idx: u64) -> String {
        format!("0x{idx:040x}")
    }

    fn base_request_json(base_fee_wei: u128, inventory_reth_wei: u128) -> Value {
        json!({
            "block_number": BLK_NUMBER,
            "block_hash": format!("0x{BLK_NUMBER:064x}"),
            "collateral_epoch_id": format!("block:{BLK_NUMBER}:rust-hetero-unit"),
            "exchange_rate_wad": RATE_WAD,
            "base_fee_wei": base_fee_wei.to_string(),
            "inventory_reth_wei": inventory_reth_wei.to_string(),
            "inventory_refill_cost_bps": 2,
            "min_net_profit_wei": "1",
            "max_bribe_share_bps": 9500,
            "direct_pools": [
                {
                    "venue": "ekubo_eth_reth_964a1828",
                    "usable": true,
                    "orientation": "eth_reth",
                    "protocol": "ekubo",
                    "tick": -151_500,
                    "tick_spacing": 1000,
                    "liquidity": "50000000000000000000000",
                    "fixed_sqrt_ratio_x128": "315457219129457355681905441370911277056",
                    "fee_u64": "9223372036854775",
                    "pool_id": crate::reth_joint_block::EKUBO_ETH_RETH_POOL_ID
                }
            ],
            "wsteth_two_hop": {
                "ekubo_pool": {
                    "pool_id": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_POOL_ID,
                    "venue": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_VENUE,
                    "protocol": "ekubo",
                    "address": crate::wsteth_two_hop::EKUBO_CORE,
                    "orientation": "eth_wsteth",
                    "token0": crate::wsteth_two_hop::ZERO_ADDRESS,
                    "token1": crate::wsteth_two_hop::WSTETH_TOKEN,
                    "pool_config": crate::wsteth_two_hop::EKUBO_ETH_WSTETH_POOL_CONFIG,
                    "tick_spacing": 100,
                    "fee_u64": "922337203685478",
                    "sqrt_ratio_raw": "37507896968367369079062658470",
                    "fixed_sqrt_ratio_x128": "304098396362563123369168418422101377024",
                    "tick": -224_849,
                    "liquidity": "1280718491661846044347444",
                    "usable": true,
                    "status": "ok"
                },
                "v4_pools": [
                    {
                        "pool_id": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                        "venue": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_PRIMARY_VENUE,
                        "protocol": "univ4",
                        "address": crate::wsteth_two_hop::UNIV4_POOL_MANAGER,
                        "orientation": "wsteth_reth",
                        "currency0": crate::wsteth_two_hop::WSTETH_TOKEN,
                        "currency1": crate::wsteth_two_hop::RETH_TOKEN,
                        "hooks": crate::wsteth_two_hop::ZERO_ADDRESS,
                        "lp_fee_pips": 100,
                        "protocol_fee": 102_425,
                        "swap_fee_pips": 125,
                        "tick_spacing": 1,
                        "sqrt_price_x96": "82344928861601755522932526453",
                        "tick": 771,
                        "liquidity": "22736421999769337835184",
                        "usable": true,
                        "status": "ok"
                    },
                    {
                        "pool_id": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
                        "venue": crate::wsteth_two_hop::UNIV4_WSTETH_RETH_SECONDARY_VENUE,
                        "protocol": "univ4",
                        "address": crate::wsteth_two_hop::UNIV4_POOL_MANAGER,
                        "orientation": "wsteth_reth",
                        "currency0": crate::wsteth_two_hop::WSTETH_TOKEN,
                        "currency1": crate::wsteth_two_hop::RETH_TOKEN,
                        "hooks": crate::wsteth_two_hop::ZERO_ADDRESS,
                        "lp_fee_pips": 2500,
                        "protocol_fee": 1_638_800,
                        "swap_fee_pips": 2899,
                        "tick_spacing": 25,
                        "sqrt_price_x96": "82381538302586703777898095756",
                        "tick": 780,
                        "liquidity": "6439470205406877788495",
                        "usable": true,
                        "status": "ok"
                    }
                ],
                "max_ticks": 4,
                "exchange_rate_wad": RATE_WAD,
                "gas_used": 271_555,
                "base_fee_wei": base_fee_wei.to_string(),
                "atomic_gas_used": 271_555,
                "competitor_gas_used": 419_655
            }
        })
    }

    fn base_sweep_grid() -> Value {
        json!([
            "50000000000000000",
            "100000000000000000",
            "250000000000000000",
            "500000000000000000",
            "1000000000000000000",
            "2000000000000000000",
            "4000000000000000000"
        ])
    }

    fn wave48_profile_json() -> Value {
        serde_json::to_value(BatchGasProfileInput::wave48_canonical()).unwrap()
    }

    #[test]
    fn heterogeneous_subset_beats_greedy_skipping_megapool_and_node_distributor() {
        // Megapool (250 mETH / 99,254 marginal) and NodeDistributor (295 mETH / 118,817 marginal)
        // both outrank V3 Minipool (105 mETH / 42,731 marginal) on marginal ETH/gas, yet at
        // 30 Gwei their +54.9k / +51.6k cold overhead makes V3 Minipool strictly more profitable.
        let req_val = json!({
            "base_request": base_request_json(30 * GWEI, 2 * WAD),
            "base_sweep_sizes_reth_wei": base_sweep_grid(),
            "existing_collateral_eth_wei": "600000000000000000",
            "candidates": [
                {
                    "address": mp_addr(881),
                    "eth_balance_wei": WAD.to_string(),
                    "protocol_share_eth_wei": "250000000000000000",
                    "gas_cost": WAVE48_MEGAPOOL_MARGINAL_GAS,
                    "source_kind": "megapool",
                    "allowlisted": true
                },
                {
                    "address": mp_addr(883),
                    "eth_balance_wei": WAD.to_string(),
                    "protocol_share_eth_wei": "295000000000000000",
                    "gas_cost": WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS,
                    "source_kind": "node_distributor",
                    "allowlisted": true
                },
                {
                    "address": mp_addr(882),
                    "eth_balance_wei": WAD.to_string(),
                    "protocol_share_eth_wei": "105000000000000000",
                    "gas_cost": WAVE47_V3_MINIPOOL_MARGINAL_GAS,
                    "source_kind": "minipool_v3",
                    "allowlisted": true
                }
            ],
            "gas_profile": wave48_profile_json(),
            "max_minipools": 8,
            "max_subset_candidates": 12,
            "min_net_profit_wei": "1"
        });
        let raw = serde_json::to_string(&req_val).unwrap();
        let req: RethHeterogeneousBatchRequest = serde_json::from_str(&raw).unwrap();
        let resp = schedule_reth_heterogeneous_batch(&req).unwrap();

        assert_eq!(resp.schema, RETH_HETEROGENEOUS_BATCH_SCHEMA);
        assert_eq!(resp.schedule_schema, HETEROGENEOUS_INFLOW_SCHEDULE_SCHEMA);
        assert_eq!(resp.schedule_sha256.len(), 64);
        assert!(resp.has_optimal);
        assert_eq!(resp.optimal_k, Some(1));
        assert_eq!(resp.selected_addresses, vec![mp_addr(882)]);
        assert_eq!(
            resp.selected_source_kinds,
            vec![InflowSourceKind::MinipoolV3]
        );
        assert_eq!(resp.selected_source_kind_counts.minipool_v3, 1);
        assert_eq!(resp.selected_source_kind_counts.megapool, 0);
        assert_eq!(resp.selected_source_kind_counts.node_distributor, 0);
        assert_eq!(resp.extra_inflow_gas, 49_607);
        assert!(resp.skipped_higher_ranked_candidate);
        assert!(resp.exact_vs_greedy_profit_gain_wei > U512::ZERO);
        assert!(resp.evaluations_by_k[1].subset_beats_greedy);
        assert!(!resp.execution_eligible);
        assert!(!resp.release_permitted);
        assert!(!resp.promotion_evaluated);
        assert!(!resp.counts_toward_direct_5bps_gate);

        // Permuting candidate input order produces bit-identical schedule_sha256.
        let mut req_rev = req.clone();
        req_rev.candidates.reverse();
        let resp_rev = schedule_reth_heterogeneous_batch(&req_rev).unwrap();
        assert_eq!(resp_rev, resp);
    }

    #[test]
    fn three_class_batch_charges_each_class_cold_overhead_once() {
        let profile = BatchGasProfileInput::wave48_canonical();
        let v3_a = ValidatedCandidate {
            address: mp_addr(1),
            eth_balance_wei: U256::from_u128(WAD),
            protocol_share_eth_wei: U256::from_u128(WAD / 2),
            gas_cost: WAVE47_V3_MINIPOOL_MARGINAL_GAS,
            source_kind: InflowSourceKind::MinipoolV3,
        };
        let leg_b = ValidatedCandidate {
            address: mp_addr(2),
            eth_balance_wei: U256::from_u128(WAD),
            protocol_share_eth_wei: U256::from_u128(WAD / 2),
            gas_cost: WAVE47_V3_MINIPOOL_MARGINAL_GAS,
            source_kind: InflowSourceKind::MinipoolLegacy,
        };
        let mega_a = ValidatedCandidate {
            address: mp_addr(3),
            eth_balance_wei: U256::from_u128(WAD),
            protocol_share_eth_wei: U256::from_u128(WAD / 2),
            gas_cost: WAVE48_MEGAPOOL_MARGINAL_GAS,
            source_kind: InflowSourceKind::Megapool,
        };
        let mega_b = ValidatedCandidate {
            address: mp_addr(4),
            eth_balance_wei: U256::from_u128(WAD),
            protocol_share_eth_wei: U256::from_u128(WAD / 2),
            gas_cost: WAVE48_MEGAPOOL_MARGINAL_GAS,
            source_kind: InflowSourceKind::Megapool,
        };
        let nd_a = ValidatedCandidate {
            address: mp_addr(5),
            eth_balance_wei: U256::from_u128(WAD),
            protocol_share_eth_wei: U256::from_u128(WAD / 2),
            gas_cost: WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS,
            source_kind: InflowSourceKind::NodeDistributor,
        };
        let nd_b = ValidatedCandidate {
            address: mp_addr(6),
            eth_balance_wei: U256::from_u128(WAD),
            protocol_share_eth_wei: U256::from_u128(WAD / 2),
            gas_cost: WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS,
            source_kind: InflowSourceKind::NodeDistributor,
        };

        assert_eq!(profile.heterogeneous_batch_gas(&[]).unwrap(), 0);
        assert_eq!(profile.heterogeneous_batch_gas(&[&v3_a]).unwrap(), 49_607);
        assert_eq!(
            profile.heterogeneous_batch_gas(&[&v3_a, &leg_b]).unwrap(),
            92_338
        );
        assert_eq!(
            profile.heterogeneous_batch_gas(&[&mega_a]).unwrap(),
            154_142
        );
        assert_eq!(
            profile
                .heterogeneous_batch_gas(&[&mega_a, &mega_b])
                .unwrap(),
            253_396
        );
        assert_eq!(profile.heterogeneous_batch_gas(&[&nd_a]).unwrap(), 170_405);
        assert_eq!(
            profile.heterogeneous_batch_gas(&[&nd_a, &nd_b]).unwrap(),
            289_222
        );
        assert_eq!(
            profile
                .heterogeneous_batch_gas(&[&v3_a, &leg_b, &mega_a, &mega_b, &nd_a, &nd_b])
                .unwrap(),
            92_338 + 253_396 + 289_222
        );
    }

    #[test]
    fn capacity_exhausted_with_zero_collateral_and_no_eligible_candidates() {
        let req_val = json!({
            "base_request": base_request_json(1_671_000, 2 * WAD),
            "base_sweep_sizes_reth_wei": base_sweep_grid(),
            "existing_collateral_eth_wei": "0",
            "candidates": [
                {
                    "address": mp_addr(10),
                    "eth_balance_wei": WAD.to_string(),
                    "protocol_share_eth_wei": "0",
                    "gas_cost": WAVE47_V3_MINIPOOL_MARGINAL_GAS,
                    "source_kind": "minipool_v3",
                    "allowlisted": true
                },
                {
                    "address": mp_addr(11),
                    "eth_balance_wei": WAD.to_string(),
                    "protocol_share_eth_wei": WAD.to_string(),
                    "gas_cost": WAVE47_V3_MINIPOOL_MARGINAL_GAS,
                    "source_kind": "minipool_v3",
                    "allowlisted": false
                }
            ],
            "gas_profile": wave48_profile_json(),
            "max_minipools": 8,
            "max_subset_candidates": 12,
            "min_net_profit_wei": "1"
        });
        let raw = serde_json::to_string(&req_val).unwrap();
        let resp = schedule_reth_heterogeneous_batch(&serde_json::from_str(&raw).unwrap()).unwrap();

        assert_eq!(resp.candidates_submitted, 2);
        assert_eq!(resp.candidates_eligible, 0);
        assert_eq!(resp.max_k_evaluated, 0);
        assert_eq!(resp.exact_search_pool_size, 0);
        assert!(!resp.has_optimal);
        assert!(resp.optimal_k.is_none());
        assert!(resp.evaluations_by_k[0].capacity_exhausted);
        assert_eq!(resp.total_subsets_considered, 1);
        assert_eq!(resp.total_pareto_subsets_evaluated, 1);
        assert_eq!(resp.subsets_pruned_by_dominance, 0);
    }

    #[test]
    fn fail_closed_on_duplicates_zero_addr_overflow_floats_and_malformed() {
        let base_ok = json!({
            "base_request": base_request_json(1_671_000, WAD),
            "base_sweep_sizes_reth_wei": base_sweep_grid(),
            "existing_collateral_eth_wei": "0",
            "candidates": [],
            "gas_profile": wave48_profile_json(),
            "max_minipools": 8,
            "max_subset_candidates": 12,
            "min_net_profit_wei": "1"
        });

        // Duplicate address (case-insensitive, even when one is not allowlisted)
        let mut dup = base_ok.clone();
        dup["candidates"] = json!([
            {
                "address": "0x00000000000000000000000000000000000000Aa",
                "eth_balance_wei": "100",
                "protocol_share_eth_wei": "50",
                "gas_cost": 42_731,
                "source_kind": "minipool_v3",
                "allowlisted": true
            },
            {
                "address": "0x00000000000000000000000000000000000000aa",
                "eth_balance_wei": "100",
                "protocol_share_eth_wei": "0",
                "gas_cost": 42_731,
                "source_kind": "minipool_v3",
                "allowlisted": false
            }
        ]);
        let err = schedule_reth_heterogeneous_batch_json(&dup.to_string()).unwrap_err();
        assert!(err.to_string().contains("duplicate"), "{err}");

        // Zero address
        let mut zero_addr = base_ok.clone();
        zero_addr["candidates"] = json!([{
            "address": ZERO_ADDRESS,
            "eth_balance_wei": "100",
            "protocol_share_eth_wei": "50",
            "gas_cost": 42_731,
            "source_kind": "minipool_v3",
            "allowlisted": true
        }]);
        assert!(
            schedule_reth_heterogeneous_batch_json(&zero_addr.to_string())
                .unwrap_err()
                .to_string()
                .contains("zero address")
        );

        // protocol_share_eth_wei > eth_balance_wei
        let mut bad_share = base_ok.clone();
        bad_share["candidates"] = json!([{
            "address": mp_addr(1),
            "eth_balance_wei": "100",
            "protocol_share_eth_wei": "101",
            "gas_cost": 42_731,
            "source_kind": "minipool_v3",
            "allowlisted": true
        }]);
        assert!(
            schedule_reth_heterogeneous_batch_json(&bad_share.to_string())
                .unwrap_err()
                .to_string()
                .contains("exceeds eth_balance_wei")
        );

        // Invalid source_kind
        let mut bad_kind = base_ok.clone();
        bad_kind["candidates"] = json!([{
            "address": mp_addr(1),
            "eth_balance_wei": "100",
            "protocol_share_eth_wei": "50",
            "gas_cost": 42_731,
            "source_kind": "smoothing_pool",
            "allowlisted": true
        }]);
        assert!(schedule_reth_heterogeneous_batch_json(&bad_kind.to_string()).is_err());

        // Unknown field rejected by deny_unknown_fields
        let mut rogue = base_ok.clone();
        rogue["rogue_field"] = json!(123);
        assert!(
            schedule_reth_heterogeneous_batch_json(&rogue.to_string())
                .unwrap_err()
                .to_string()
                .contains("unknown field")
        );

        // Float rejected
        let mut flt = base_ok.clone();
        flt["max_minipools"] = json!(1.5);
        assert!(schedule_reth_heterogeneous_batch_json(&flt.to_string()).is_err());

        // max_minipools > 8 rejected
        let mut over_k = base_ok.clone();
        over_k["max_minipools"] = json!(9);
        assert!(schedule_reth_heterogeneous_batch_json(&over_k.to_string()).is_err());

        // max_subset_candidates > 12 rejected
        let mut over_m = base_ok.clone();
        over_m["max_subset_candidates"] = json!(13);
        assert!(schedule_reth_heterogeneous_batch_json(&over_m.to_string()).is_err());

        // Collateral U256 overflow rejected
        let mut overflow = base_ok.clone();
        overflow["existing_collateral_eth_wei"] = json!(U256::MAX.to_dec_string());
        overflow["candidates"] = json!([{
            "address": mp_addr(1),
            "eth_balance_wei": "10",
            "protocol_share_eth_wei": "1",
            "gas_cost": 42_731,
            "source_kind": "minipool_v3",
            "allowlisted": true
        }]);
        assert!(
            schedule_reth_heterogeneous_batch_json(&overflow.to_string())
                .unwrap_err()
                .to_string()
                .contains("uint256")
        );
    }

    #[test]
    fn twelve_candidate_three_class_pareto_pruning_determinism_and_latency() {
        let mut cands = Vec::new();
        for i in 0u64..12 {
            let (kind, gas, share_milli) = match i % 3 {
                0 => ("minipool_v3", WAVE47_V3_MINIPOOL_MARGINAL_GAS, 120 + i * 15),
                1 => ("megapool", WAVE48_MEGAPOOL_MARGINAL_GAS, 280 + i * 20),
                _ => (
                    "node_distributor",
                    WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS,
                    320 + i * 18,
                ),
            };
            cands.push(json!({
                "address": mp_addr(900 + i),
                "eth_balance_wei": (2 * WAD).to_string(),
                "protocol_share_eth_wei": (u128::from(share_milli) * (WAD / 1000)).to_string(),
                "gas_cost": gas,
                "source_kind": kind,
                "allowlisted": true
            }));
        }
        let req_val = json!({
            "base_request": base_request_json(10 * GWEI, 4 * WAD),
            "base_sweep_sizes_reth_wei": base_sweep_grid(),
            "existing_collateral_eth_wei": "200000000000000000",
            "candidates": cands,
            "gas_profile": wave48_profile_json(),
            "max_minipools": 8,
            "max_subset_candidates": 12,
            "min_net_profit_wei": "1"
        });
        let raw = serde_json::to_string(&req_val).unwrap();
        let req: RethHeterogeneousBatchRequest = serde_json::from_str(&raw).unwrap();

        let t0 = Instant::now();
        let resp1 = schedule_reth_heterogeneous_batch(&req).unwrap();
        let elapsed_ms = t0.elapsed().as_millis();
        let resp2 = schedule_reth_heterogeneous_batch(&req).unwrap();

        assert_eq!(resp1, resp2);
        assert_eq!(resp1.candidates_submitted, 12);
        assert_eq!(resp1.candidates_eligible, 12);
        assert_eq!(resp1.exact_search_pool_size, 12);
        assert_eq!(resp1.max_k_evaluated, 8);
        assert_eq!(resp1.evaluations_by_k.len(), 9);
        // Sum_{k=0..8} C(12, k) = 1 + 12 + 66 + 220 + 495 + 792 + 924 + 792 + 495 = 3797
        assert_eq!(resp1.total_subsets_considered, 3797);
        assert!(resp1.total_pareto_subsets_evaluated < resp1.total_subsets_considered);
        assert_eq!(
            resp1.subsets_pruned_by_dominance,
            resp1.total_subsets_considered - resp1.total_pareto_subsets_evaluated
        );
        assert!(resp1.subsets_pruned_by_dominance > 3000);
        // Even in debug mode this should complete well under 2 seconds (sub-15ms in release).
        assert!(
            elapsed_ms < 2_000,
            "12-candidate k=0..8 batch exceeded latency budget: {elapsed_ms} ms"
        );

        // Wire JSON parses cleanly with zero floats and locked authority flags.
        let wire = schedule_reth_heterogeneous_batch_wire_json(&raw).unwrap();
        let parsed: Value = serde_json::from_str(&wire).unwrap();
        assert_eq!(parsed["ok"], true);
        assert_eq!(parsed["result"]["schedule_sha256"], resp1.schedule_sha256);
        assert_eq!(parsed["result"]["execution_eligible"], false);
        assert_eq!(parsed["result"]["release_permitted"], false);
        assert_eq!(parsed["result"]["promotion_evaluated"], false);
        assert_eq!(parsed["result"]["counts_toward_direct_5bps_gate"], false);
    }

    #[test]
    fn over_twelve_candidates_selects_pool_by_effective_first_call_ratio() {
        let mut cands = Vec::new();
        for i in 0u64..15 {
            let (kind, gas, share_milli) = match i % 3 {
                0 => ("megapool", WAVE48_MEGAPOOL_MARGINAL_GAS, 310 + i * 10),
                1 => (
                    "node_distributor",
                    WAVE48_NODE_DISTRIBUTOR_MARGINAL_GAS,
                    360 + i * 10,
                ),
                _ => ("minipool_v3", WAVE47_V3_MINIPOOL_MARGINAL_GAS, 115 + i * 5),
            };
            cands.push(json!({
                "address": mp_addr(1200 + i),
                "eth_balance_wei": (2 * WAD).to_string(),
                "protocol_share_eth_wei": (u128::from(share_milli) * (WAD / 1000)).to_string(),
                "gas_cost": gas,
                "source_kind": kind,
                "allowlisted": true
            }));
        }
        let req_val = json!({
            "base_request": base_request_json(15 * GWEI, 4 * WAD),
            "base_sweep_sizes_reth_wei": base_sweep_grid(),
            "existing_collateral_eth_wei": "100000000000000000",
            "candidates": cands,
            "gas_profile": wave48_profile_json(),
            "max_minipools": 4,
            "max_subset_candidates": 12,
            "min_net_profit_wei": "1"
        });
        let resp =
            schedule_reth_heterogeneous_batch(&serde_json::from_str(&req_val.to_string()).unwrap())
                .unwrap();
        assert_eq!(resp.candidates_submitted, 15);
        assert_eq!(resp.candidates_eligible, 15);
        assert_eq!(resp.exact_search_pool_size, 12);
        assert_eq!(resp.max_k_evaluated, 4);
        assert_eq!(resp.evaluations_by_k.len(), 5);
        // C(12,0)+C(12,1)+C(12,2)+C(12,3)+C(12,4) = 1 + 12 + 66 + 220 + 495 = 794
        assert_eq!(resp.total_subsets_considered, 794);
        assert!(resp.subsets_pruned_by_dominance > 0);
    }

    #[test]
    fn max_minipools_zero_and_max_subset_candidates_zero_edge_cases() {
        let candidates = json!([
            {
                "address": mp_addr(1301),
                "eth_balance_wei": WAD.to_string(),
                "protocol_share_eth_wei": "250000000000000000",
                "gas_cost": WAVE48_MEGAPOOL_MARGINAL_GAS,
                "source_kind": "megapool",
                "allowlisted": true
            },
            {
                "address": mp_addr(1302),
                "eth_balance_wei": WAD.to_string(),
                "protocol_share_eth_wei": "105000000000000000",
                "gas_cost": WAVE47_V3_MINIPOOL_MARGINAL_GAS,
                "source_kind": "minipool_v3",
                "allowlisted": true
            }
        ]);

        // max_minipools = 0 evaluates only k = 0.
        let req_k0 = json!({
            "base_request": base_request_json(1_671_000, 2 * WAD),
            "base_sweep_sizes_reth_wei": base_sweep_grid(),
            "existing_collateral_eth_wei": "600000000000000000",
            "candidates": candidates,
            "gas_profile": wave48_profile_json(),
            "max_minipools": 0,
            "max_subset_candidates": 12,
            "min_net_profit_wei": "1"
        });
        let resp_k0 =
            schedule_reth_heterogeneous_batch(&serde_json::from_str(&req_k0.to_string()).unwrap())
                .unwrap();
        assert_eq!(resp_k0.max_k_evaluated, 0);
        assert_eq!(resp_k0.exact_search_pool_size, 2);
        assert_eq!(resp_k0.evaluations_by_k.len(), 1);
        assert_eq!(resp_k0.total_subsets_considered, 1);

        // max_subset_candidates = 0 falls back to greedy prefix at every k.
        let req_m0 = json!({
            "base_request": base_request_json(30 * GWEI, 2 * WAD),
            "base_sweep_sizes_reth_wei": base_sweep_grid(),
            "existing_collateral_eth_wei": "600000000000000000",
            "candidates": candidates,
            "gas_profile": wave48_profile_json(),
            "max_minipools": 2,
            "max_subset_candidates": 0,
            "min_net_profit_wei": "1"
        });
        let resp_m0 =
            schedule_reth_heterogeneous_batch(&serde_json::from_str(&req_m0.to_string()).unwrap())
                .unwrap();
        assert_eq!(resp_m0.exact_search_pool_size, 0);
        assert_eq!(resp_m0.max_k_evaluated, 2);
        assert_eq!(resp_m0.total_subsets_considered, 3);
        assert_eq!(resp_m0.total_pareto_subsets_evaluated, 3);
        assert_eq!(resp_m0.subsets_pruned_by_dominance, 0);
        assert_eq!(resp_m0.exact_vs_greedy_profit_gain_wei, U512::ZERO);
        assert!(!resp_m0.skipped_higher_ranked_candidate);
    }

    #[test]
    fn q_cap_injection_lifecycle_adjustments_and_min_profit_floor() {
        let mut base = base_request_json(1_671_000, 2 * WAD);
        base["pool_lifecycle_adjustments"] = json!({
            "light_inventory": {
                "win_prob_bps": 9500,
                "revert_prob_bps": 100,
                "revert_gas_used": 60_000,
                "opportunity_cost_wei": "1000000000000"
            }
        });
        // Collateral 350 mETH -> max_burnable ~= 296.95 mETH (strictly between 0.25 and 0.50 rETH).
        let req_val = json!({
            "base_request": base,
            "base_sweep_sizes_reth_wei": base_sweep_grid(),
            "existing_collateral_eth_wei": "350000000000000000",
            "candidates": [],
            "gas_profile": wave48_profile_json(),
            "max_minipools": 8,
            "max_subset_candidates": 12,
            "min_net_profit_wei": "1"
        });
        let resp =
            schedule_reth_heterogeneous_batch(&serde_json::from_str(&req_val.to_string()).unwrap())
                .unwrap();
        assert!(resp.has_optimal);
        // Verify q_cap auto-injection landed strictly above 0.25 rETH and == max_burnable_reth_wei.
        let burn = resp.optimal_burn_size_reth_wei.unwrap();
        assert!(burn > U256::from_u128(250_000_000_000_000_000));
        assert!(burn <= resp.max_burnable_reth_wei);

        // Huge min_net_profit_wei floor rejects all routes fail-closed.
        let mut high_floor = req_val.clone();
        high_floor["min_net_profit_wei"] = json!((10 * WAD).to_string());
        let resp_no_opt = schedule_reth_heterogeneous_batch(
            &serde_json::from_str(&high_floor.to_string()).unwrap(),
        )
        .unwrap();
        assert!(!resp_no_opt.has_optimal);
        assert!(resp_no_opt.optimal_k.is_none());
        assert!(resp_no_opt.expected_net_profit_wei.is_none());
    }
}
