//! Pure-integer, zero-float, checked-arithmetic Rocket Pool rETH burn regime,
//! empirical win-probability EV, and empirical builder bribe decision kernel.
//!
//! Maintains 0-wei bit-for-bit parity with:
//! - `src/oasis_agent/fastpath/inventory_regime.py`
//! - `src/oasis_agent/fastpath/burn_win_model.py`
//!
//! Safety invariants:
//! - Zero floating-point arithmetic (`f32`/`f64` are never used and JSON floats are rejected).
//! - All multiplications/divisions use checked 256->512-bit exact integer math (`u256_math`)
//!   with explicit rounding directions (profits floored, costs ceiled) and checked `u128`/`i128`
//!   conversions.
//! - Zero signing, key, RPC, or broadcast authority: every output carries
//!   `execution_eligible = false` and `release_permitted = false`.

use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use thiserror::Error;

use crate::u256_math::{U256, mul_div_down, mul_div_up};

pub const WAD: u128 = 1_000_000_000_000_000_000;
pub const BPS_SCALE: u128 = 10_000;
pub const BPS_SCALE_U64: u64 = 10_000;
pub const SECONDS_PER_YEAR: u128 = 31_536_000;
pub const WIN_PPM_SCALE: u128 = 1_000_000;
pub const WIN_PPM_SCALE_U64: u64 = 1_000_000;
pub const DEFAULT_REPLENISH_SWAP_GAS: u64 = 130_000;
pub const DEFAULT_DUST_SENTINEL_SAVED_GAS: u64 = 17_100;
pub const MAX_MINIPOOL_COUNT: u64 = 8;

/// Live forensic calibration points: `(atomic_gas, inventory_gas)` per minipool count.
const CALIBRATED_GAS_CURVES: [(u64, u64); 3] = [
    (181_900, 144_500), // 0d
    (228_500, 193_686), // 1d
    (269_000, 236_000), // 2d
];
const ATOMIC_MARGINAL_STEP: u64 = CALIBRATED_GAS_CURVES[2].0 - CALIBRATED_GAS_CURVES[1].0;
const INVENTORY_MARGINAL_STEP: u64 = CALIBRATED_GAS_CURVES[2].1 - CALIBRATED_GAS_CURVES[1].1;

#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum RethBurnError {
    #[error("invalid input: {0}")]
    InvalidInput(&'static str),
    #[error("arithmetic overflow in {0}")]
    Overflow(&'static str),
    #[error("division by zero in {0}")]
    DivisionByZero(&'static str),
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

fn parse_strict_u128_str(s: &str) -> Result<u128, &'static str> {
    if !is_canonical_unsigned_decimal(s) {
        return Err("expected canonical unsigned base-10 integer string");
    }
    s.parse::<u128>().map_err(|_| "u128 overflow")
}

fn parse_strict_u64_str(s: &str) -> Result<u64, &'static str> {
    if !is_canonical_unsigned_decimal(s) {
        return Err("expected canonical unsigned base-10 integer string");
    }
    s.parse::<u64>().map_err(|_| "u64 overflow")
}

fn parse_strict_i128_str(s: &str) -> Result<i128, &'static str> {
    if let Some(rest) = s.strip_prefix('-') {
        if rest == "0" || !is_canonical_unsigned_decimal(rest) {
            return Err("expected canonical signed base-10 integer string");
        }
    } else if !is_canonical_unsigned_decimal(s) {
        return Err("expected canonical signed base-10 integer string");
    }
    s.parse::<i128>().map_err(|_| "i128 overflow")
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
                Err(E::custom(
                    "floating-point or >u64 JSON number not permitted; use integer or decimal string",
                ))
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
                Err(E::custom(
                    "floating-point or >u64 JSON number not permitted; encode large integers as base-10 strings",
                ))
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
                f.write_str("a signed i128 integer or canonical base-10 decimal string")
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
                i128::try_from(v).map_err(|_| E::custom("i128 overflow"))
            }

            fn visit_f64<E: de::Error>(self, _v: f64) -> Result<Self::Value, E> {
                Err(E::custom(
                    "floating-point or >u64 JSON number not permitted; encode large integers as base-10 strings",
                ))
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

// --------------------------------------------------------------------------- checked math helpers

fn mul_div_down_u128(
    a: u128,
    b: u128,
    denom: u128,
    ctx: &'static str,
) -> Result<u128, RethBurnError> {
    if denom == 0 {
        return Err(RethBurnError::DivisionByZero(ctx));
    }
    let out = mul_div_down(
        U256::from_u128(a),
        U256::from_u128(b),
        U256::from_u128(denom),
    )
    .ok_or(RethBurnError::Overflow(ctx))?;
    out.to_u128().ok_or(RethBurnError::Overflow(ctx))
}

fn mul_div_up_u128(
    a: u128,
    b: u128,
    denom: u128,
    ctx: &'static str,
) -> Result<u128, RethBurnError> {
    if denom == 0 {
        return Err(RethBurnError::DivisionByZero(ctx));
    }
    let out = mul_div_up(
        U256::from_u128(a),
        U256::from_u128(b),
        U256::from_u128(denom),
    )
    .ok_or(RethBurnError::Overflow(ctx))?;
    out.to_u128().ok_or(RethBurnError::Overflow(ctx))
}

fn u128_to_i128(value: u128, ctx: &'static str) -> Result<i128, RethBurnError> {
    i128::try_from(value).map_err(|_| RethBurnError::Overflow(ctx))
}

fn negate_u128_to_i128(mag: u128, ctx: &'static str) -> Result<i128, RethBurnError> {
    if mag == 0 {
        return Ok(0);
    }
    let max_pos = i128::MAX as u128;
    if mag <= max_pos {
        return Ok(-(mag as i128));
    }
    if mag == max_pos + 1 {
        return Ok(i128::MIN);
    }
    Err(RethBurnError::Overflow(ctx))
}

/// Exact `floor((a * b) / denom)` matching Python's `(a * b) // denom` for `a >= 0`, `denom > 0`.
fn mul_div_floor_u128_i128(
    a: u128,
    b: i128,
    denom: u128,
    ctx: &'static str,
) -> Result<i128, RethBurnError> {
    if b >= 0 {
        let q = mul_div_down_u128(a, b as u128, denom, ctx)?;
        u128_to_i128(q, ctx)
    } else {
        // For x >= 0, d > 0: floor(-x / d) == -ceil(x / d).
        let q_up = mul_div_up_u128(a, b.unsigned_abs(), denom, ctx)?;
        negate_u128_to_i128(q_up, ctx)
    }
}

fn compute_net_carry_wei(
    notional_eth_wei: u128,
    annual_staking_carry_bps: u64,
    annual_capital_cost_bps: u64,
    expected_hold_seconds: u64,
) -> Result<i128, RethBurnError> {
    if notional_eth_wei == 0 || expected_hold_seconds == 0 {
        return Ok(0);
    }
    let net_carry_bps = i128::from(annual_staking_carry_bps) - i128::from(annual_capital_cost_bps);
    if net_carry_bps == 0 {
        return Ok(0);
    }
    let factor = net_carry_bps
        .unsigned_abs()
        .checked_mul(u128::from(expected_hold_seconds))
        .ok_or(RethBurnError::Overflow("net_carry_factor"))?;
    let denominator = BPS_SCALE * SECONDS_PER_YEAR;
    if net_carry_bps > 0 {
        let gain = mul_div_down_u128(notional_eth_wei, factor, denominator, "net_carry_gain")?;
        u128_to_i128(gain, "net_carry_gain")
    } else {
        let drag = mul_div_up_u128(notional_eth_wei, factor, denominator, "net_carry_drag")?;
        negate_u128_to_i128(drag, "net_carry_drag")
    }
}

fn expected_value_wei(
    win_ppm: u64,
    net_wei: i128,
    revert_cost_wei: u128,
    opportunity_cost_wei: u128,
) -> Result<i128, RethBurnError> {
    if win_ppm > WIN_PPM_SCALE_U64 {
        return Err(RethBurnError::InvalidInput(
            "win_ppm must be in 0..=1_000_000",
        ));
    }
    let gain = mul_div_floor_u128_i128(u128::from(win_ppm), net_wei, WIN_PPM_SCALE, "ev_gain")?;
    let lose_ppm = u128::from(WIN_PPM_SCALE_U64 - win_ppm);
    let loss_u128 = mul_div_up_u128(lose_ppm, revert_cost_wei, WIN_PPM_SCALE, "ev_loss")?;
    let loss = u128_to_i128(loss_u128, "ev_loss")?;
    let opp_cost = u128_to_i128(opportunity_cost_wei, "opportunity_cost_wei")?;
    gain.checked_sub(loss)
        .ok_or(RethBurnError::Overflow("ev_gain_minus_loss"))?
        .checked_sub(opp_cost)
        .ok_or(RethBurnError::Overflow("ev_minus_opportunity_cost"))
}

// --------------------------------------------------------------------------- default value helpers

const fn default_expected_fills_per_rebalance() -> u64 {
    8
}

const fn default_expected_hold_seconds() -> u64 {
    3_600
}

const fn default_competitor_bribe_share_bps() -> u64 {
    8_500
}

const fn default_min_dust_sentinel_wei() -> u128 {
    1
}

const fn default_max_basis_stress_bps() -> u64 {
    50
}

const fn default_max_unrebalanced_fills() -> u64 {
    8
}

const fn default_target_rebal_base_fee_wei() -> u128 {
    100_000_000
}

const fn default_annual_staking_carry_bps() -> u64 {
    300
}

const fn default_annual_capital_cost_bps() -> u64 {
    500
}

const fn default_min_net_profit_wei() -> u128 {
    1
}

const fn default_max_bribe_share_bps() -> u64 {
    9_500
}

const fn default_dust_sentinel_saved_gas() -> u64 {
    DEFAULT_DUST_SENTINEL_SAVED_GAS
}

const fn default_true() -> bool {
    true
}

// --------------------------------------------------------------------------- domain types

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ExecutionMode {
    PureAtomic,
    LightInventory,
    HybridSplit,
    Reject,
}

impl ExecutionMode {
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::PureAtomic => "pure_atomic",
            Self::LightInventory => "light_inventory",
            Self::HybridSplit => "hybrid_split",
            Self::Reject => "reject",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WinLevel {
    Cell,
    SizeBucket,
    Global,
    Prior,
    NotEvaluated,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GasProfile {
    #[serde(with = "serde_strict_u64")]
    pub atomic_gas: u64,
    #[serde(with = "serde_strict_u64")]
    pub inventory_gas: u64,
    #[serde(alias = "rebalance_gas", with = "serde_strict_u64")]
    pub replenish_swap_gas: u64,
    #[serde(default = "default_dust_sentinel_saved_gas", with = "serde_strict_u64")]
    pub dust_sentinel_saved_gas: u64,
}

impl GasProfile {
    pub fn validate(&self) -> Result<(), RethBurnError> {
        if self.atomic_gas == 0 {
            return Err(RethBurnError::InvalidInput("atomic_gas must be positive"));
        }
        if self.inventory_gas == 0 {
            return Err(RethBurnError::InvalidInput(
                "inventory_gas must be positive",
            ));
        }
        if self.atomic_gas < self.inventory_gas {
            return Err(RethBurnError::InvalidInput(
                "atomic_gas must be >= inventory_gas",
            ));
        }
        Ok(())
    }

    #[must_use]
    pub const fn gas_delta(&self) -> u64 {
        self.atomic_gas.saturating_sub(self.inventory_gas)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InventoryRiskPolicy {
    #[serde(with = "serde_strict_u128")]
    pub max_inventory_eth_wei: u128,
    #[serde(default = "default_min_dust_sentinel_wei", with = "serde_strict_u128")]
    pub min_dust_sentinel_wei: u128,
    #[serde(default = "default_max_basis_stress_bps", with = "serde_strict_u64")]
    pub max_basis_stress_bps: u64,
    #[serde(default = "default_max_unrebalanced_fills", with = "serde_strict_u64")]
    pub max_unrebalanced_fills: u64,
    #[serde(
        default = "default_target_rebal_base_fee_wei",
        with = "serde_strict_u128"
    )]
    pub target_rebal_base_fee_wei: u128,
    #[serde(
        default = "default_annual_staking_carry_bps",
        with = "serde_strict_u64"
    )]
    pub annual_staking_carry_bps: u64,
    #[serde(default = "default_annual_capital_cost_bps", with = "serde_strict_u64")]
    pub annual_capital_cost_bps: u64,
    #[serde(default = "default_min_net_profit_wei", with = "serde_strict_u128")]
    pub min_net_profit_wei: u128,
    #[serde(default = "default_max_bribe_share_bps", with = "serde_strict_u64")]
    pub max_bribe_share_bps: u64,
}

impl InventoryRiskPolicy {
    pub fn validate(&self) -> Result<(), RethBurnError> {
        if self.max_inventory_eth_wei == 0 {
            return Err(RethBurnError::InvalidInput(
                "max_inventory_eth_wei must be positive",
            ));
        }
        if self.max_basis_stress_bps > BPS_SCALE_U64 {
            return Err(RethBurnError::InvalidInput(
                "max_basis_stress_bps must be in 0..=10_000",
            ));
        }
        if self.max_unrebalanced_fills == 0 {
            return Err(RethBurnError::InvalidInput(
                "max_unrebalanced_fills must be positive",
            ));
        }
        if self.annual_staking_carry_bps > BPS_SCALE_U64 {
            return Err(RethBurnError::InvalidInput(
                "annual_staking_carry_bps must be in 0..=10_000",
            ));
        }
        if self.annual_capital_cost_bps > BPS_SCALE_U64 {
            return Err(RethBurnError::InvalidInput(
                "annual_capital_cost_bps must be in 0..=10_000",
            ));
        }
        if self.max_bribe_share_bps > BPS_SCALE_U64 {
            return Err(RethBurnError::InvalidInput(
                "max_bribe_share_bps must be in 0..=10_000",
            ));
        }
        let _ = u128_to_i128(self.min_net_profit_wei, "min_net_profit_wei")?;
        Ok(())
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InventoryState {
    #[serde(with = "serde_strict_u128")]
    pub reth_balance_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub eth_balance_wei: u128,
    #[serde(default, with = "serde_strict_u128")]
    pub cumulative_burned_reth_wei: u128,
    #[serde(default, with = "serde_strict_u64")]
    pub unrebalanced_fill_count: u64,
    #[serde(default, with = "serde_strict_u64")]
    pub last_rebal_timestamp_s: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RethBurnOpportunity {
    #[serde(with = "serde_strict_u64")]
    pub chain_id: u64,
    #[serde(with = "serde_strict_u64")]
    pub block_number: u64,
    #[serde(with = "serde_strict_u128")]
    pub base_fee_wei: u128,
    #[serde(with = "serde_strict_u64")]
    pub minipool_count: u64,
    #[serde(with = "serde_strict_i128")]
    pub reth_burn_amount_wei: i128,
    #[serde(with = "serde_strict_i128")]
    pub protocol_exchange_rate_wad: i128,
    #[serde(with = "serde_strict_i128")]
    pub secondary_dex_rate_wad: i128,
    #[serde(with = "serde_strict_u128")]
    pub eth_price_usd_micros: u128,
    #[serde(
        default = "default_expected_fills_per_rebalance",
        with = "serde_strict_u64"
    )]
    pub expected_fills_per_rebalance: u64,
    #[serde(default = "default_expected_hold_seconds", with = "serde_strict_u64")]
    pub expected_hold_seconds: u64,
    #[serde(
        default = "default_competitor_bribe_share_bps",
        with = "serde_strict_u64"
    )]
    pub competitor_bribe_share_bps: u64,
}

impl RethBurnOpportunity {
    pub fn validate(&self) -> Result<(), RethBurnError> {
        if self.chain_id == 0 {
            return Err(RethBurnError::InvalidInput("chain_id must be positive"));
        }
        if self.minipool_count > MAX_MINIPOOL_COUNT {
            return Err(RethBurnError::InvalidInput(
                "minipool_count must be in 0..=8",
            ));
        }
        if self.eth_price_usd_micros == 0 {
            return Err(RethBurnError::InvalidInput(
                "eth_price_usd_micros must be positive",
            ));
        }
        if self.expected_fills_per_rebalance == 0 {
            return Err(RethBurnError::InvalidInput(
                "expected_fills_per_rebalance must be positive",
            ));
        }
        if self.competitor_bribe_share_bps > BPS_SCALE_U64 {
            return Err(RethBurnError::InvalidInput(
                "competitor_bribe_share_bps must be in 0..=10_000",
            ));
        }
        Ok(())
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WinOverride {
    #[serde(with = "serde_strict_u64")]
    pub inventory_win_ppm: u64,
    #[serde(with = "serde_strict_u64")]
    pub inventory_lower_ppm: u64,
    #[serde(default, with = "serde_strict_opt_u64")]
    pub inventory_upper_ppm: Option<u64>,
    #[serde(default)]
    pub inventory_win_level: Option<WinLevel>,
    #[serde(with = "serde_strict_u64")]
    pub atomic_win_ppm: u64,
    #[serde(default, with = "serde_strict_opt_u64")]
    pub atomic_lower_ppm: Option<u64>,
    #[serde(default, with = "serde_strict_opt_u64")]
    pub atomic_upper_ppm: Option<u64>,
    #[serde(default)]
    pub atomic_win_level: Option<WinLevel>,
    #[serde(default = "default_true")]
    pub use_lower_bound: bool,
}

impl WinOverride {
    pub fn validate(&self) -> Result<(), RethBurnError> {
        if self.inventory_win_ppm > WIN_PPM_SCALE_U64 {
            return Err(RethBurnError::InvalidInput(
                "inventory_win_ppm must be in 0..=1_000_000",
            ));
        }
        if self.inventory_lower_ppm > WIN_PPM_SCALE_U64 {
            return Err(RethBurnError::InvalidInput(
                "inventory_lower_ppm must be in 0..=1_000_000",
            ));
        }
        if self.inventory_lower_ppm > self.inventory_win_ppm {
            return Err(RethBurnError::InvalidInput(
                "inventory_lower_ppm must be <= inventory_win_ppm",
            ));
        }
        if let Some(upper) = self.inventory_upper_ppm
            && (upper > WIN_PPM_SCALE_U64 || upper < self.inventory_win_ppm)
        {
            return Err(RethBurnError::InvalidInput(
                "inventory_upper_ppm must be in inventory_win_ppm..=1_000_000",
            ));
        }
        if self.atomic_win_ppm > WIN_PPM_SCALE_U64 {
            return Err(RethBurnError::InvalidInput(
                "atomic_win_ppm must be in 0..=1_000_000",
            ));
        }
        if let Some(lower) = self.atomic_lower_ppm
            && lower > self.atomic_win_ppm
        {
            return Err(RethBurnError::InvalidInput(
                "atomic_lower_ppm must be <= atomic_win_ppm",
            ));
        }
        if let Some(upper) = self.atomic_upper_ppm
            && (upper > WIN_PPM_SCALE_U64 || upper < self.atomic_win_ppm)
        {
            return Err(RethBurnError::InvalidInput(
                "atomic_upper_ppm must be in atomic_win_ppm..=1_000_000",
            ));
        }
        if matches!(self.inventory_win_level, Some(WinLevel::NotEvaluated))
            || matches!(self.atomic_win_level, Some(WinLevel::NotEvaluated))
        {
            return Err(RethBurnError::InvalidInput(
                "win_override level cannot be not_evaluated",
            ));
        }
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RethBurnRequest {
    pub opportunity: RethBurnOpportunity,
    pub state: InventoryState,
    pub policy: InventoryRiskPolicy,
    #[serde(default)]
    pub gas_profile: Option<GasProfile>,
    #[serde(default)]
    pub win_override: Option<WinOverride>,
    #[serde(default, with = "serde_strict_opt_u128")]
    pub bribe_override_wei: Option<u128>,
    #[serde(default, with = "serde_strict_u128")]
    pub revert_cost_wei: u128,
    #[serde(default, with = "serde_strict_u128")]
    pub opportunity_cost_wei: u128,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct RegimeDecision {
    pub mode: ExecutionMode,
    #[serde(with = "serde_strict_u128")]
    pub recommended_inventory_reth_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub recommended_atomic_reth_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub gross_spread_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub atomic_gas_cost_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub inventory_gas_cost_wei: u128,
    #[serde(with = "serde_strict_i128")]
    pub gas_advantage_wei: i128,
    #[serde(with = "serde_strict_u128")]
    pub amortized_rebal_cost_wei: u128,
    #[serde(with = "serde_strict_i128")]
    pub net_carry_and_risk_wei: i128,
    #[serde(with = "serde_strict_u128")]
    pub atomic_max_bribe_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub inventory_max_bribe_wei: u128,
    #[serde(with = "serde_strict_i128")]
    pub bid_advantage_wei: i128,
    #[serde(with = "serde_strict_u128")]
    pub base_fee_flip_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub recommended_bribe_wei: u128,
    #[serde(with = "serde_strict_i128")]
    pub expected_net_profit_wei: i128,
    pub rejection_reasons: Vec<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct RethBurnDecision {
    pub mode: ExecutionMode,
    pub regime_mode: ExecutionMode,
    #[serde(with = "serde_strict_i128")]
    pub inventory_ev_wei: i128,
    #[serde(with = "serde_strict_i128")]
    pub atomic_ev_wei: i128,
    #[serde(with = "serde_strict_i128")]
    pub inventory_net_wei: i128,
    #[serde(with = "serde_strict_i128")]
    pub atomic_net_wei: i128,
    pub inventory_win_ppm: u64,
    pub inventory_lower_ppm: u64,
    pub inventory_upper_ppm: u64,
    pub inventory_win_used_ppm: u64,
    pub inventory_win_level: WinLevel,
    pub atomic_win_ppm: u64,
    pub atomic_lower_ppm: u64,
    pub atomic_upper_ppm: u64,
    pub atomic_win_level: WinLevel,
    #[serde(with = "serde_strict_u128")]
    pub revert_cost_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub opportunity_cost_wei: u128,
    #[serde(with = "serde_strict_opt_u128")]
    pub bribe_override_wei: Option<u128>,
    #[serde(with = "serde_strict_u128")]
    pub recommended_inventory_reth_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub recommended_atomic_reth_wei: u128,
    #[serde(with = "serde_strict_u128")]
    pub recommended_bribe_wei: u128,
    #[serde(with = "serde_strict_i128")]
    pub expected_net_profit_wei: i128,
    pub reasons: Vec<String>,
    pub regime: RegimeDecision,
    pub execution_eligible: bool,
    pub release_permitted: bool,
}

// --------------------------------------------------------------------------- core engine

/// Forensic-calibrated `GasProfile` for `minipool_count` in `0..=8`.
pub fn calibrated_reth_gas_profile(minipool_count: u64) -> Result<GasProfile, RethBurnError> {
    if minipool_count > MAX_MINIPOOL_COUNT {
        return Err(RethBurnError::InvalidInput(
            "minipool_count must be in 0..=8",
        ));
    }
    let (atomic_gas, inventory_gas) = if (minipool_count as usize) < CALIBRATED_GAS_CURVES.len() {
        CALIBRATED_GAS_CURVES[minipool_count as usize]
    } else {
        let extra = minipool_count - 2;
        let (base_atomic, base_inventory) = CALIBRATED_GAS_CURVES[2];
        let atomic = extra
            .checked_mul(ATOMIC_MARGINAL_STEP)
            .and_then(|d| base_atomic.checked_add(d))
            .ok_or(RethBurnError::Overflow("calibrated_atomic_gas"))?;
        let inventory = extra
            .checked_mul(INVENTORY_MARGINAL_STEP)
            .and_then(|d| base_inventory.checked_add(d))
            .ok_or(RethBurnError::Overflow("calibrated_inventory_gas"))?;
        (atomic, inventory)
    };
    let profile = GasProfile {
        atomic_gas,
        inventory_gas,
        replenish_swap_gas: DEFAULT_REPLENISH_SWAP_GAS,
        dust_sentinel_saved_gas: DEFAULT_DUST_SENTINEL_SAVED_GAS,
    };
    profile.validate()?;
    Ok(profile)
}

/// Exact ceiling `baseFee` (wei) where bribe share of gas delta covers fixed cost.
pub fn compute_base_fee_flip_wei(
    gas_profile: &GasProfile,
    amortized_fixed_cost_wei: u128,
    bribe_share_bps: u64,
) -> Result<u128, RethBurnError> {
    gas_profile.validate()?;
    if bribe_share_bps > BPS_SCALE_U64 {
        return Err(RethBurnError::InvalidInput(
            "bribe_share_bps must be in 0..=10_000",
        ));
    }
    if amortized_fixed_cost_wei == 0 {
        return Ok(0);
    }
    let denominator = u128::from(bribe_share_bps)
        .checked_mul(u128::from(gas_profile.gas_delta()))
        .ok_or(RethBurnError::Overflow("base_fee_flip_denominator"))?;
    if denominator == 0 {
        return Err(RethBurnError::InvalidInput(
            "cannot compute finite base_fee flip when gas_delta or bribe_share_bps is 0",
        ));
    }
    mul_div_up_u128(
        amortized_fixed_cost_wei,
        BPS_SCALE,
        denominator,
        "base_fee_flip_wei",
    )
}

#[allow(clippy::too_many_arguments)]
fn reject_regime_decision(
    reasons: Vec<String>,
    gross_spread_wei: u128,
    atomic_gas_cost_wei: u128,
    inventory_gas_cost_wei: u128,
    gas_advantage_wei: i128,
    amortized_rebal_cost_wei: u128,
    net_carry_and_risk_wei: i128,
    atomic_max_bribe_wei: u128,
    inventory_max_bribe_wei: u128,
    bid_advantage_wei: i128,
    base_fee_flip_wei: u128,
    expected_net_profit_wei: i128,
) -> RegimeDecision {
    RegimeDecision {
        mode: ExecutionMode::Reject,
        recommended_inventory_reth_wei: 0,
        recommended_atomic_reth_wei: 0,
        gross_spread_wei,
        atomic_gas_cost_wei,
        inventory_gas_cost_wei,
        gas_advantage_wei,
        amortized_rebal_cost_wei,
        net_carry_and_risk_wei,
        atomic_max_bribe_wei,
        inventory_max_bribe_wei,
        bid_advantage_wei,
        base_fee_flip_wei,
        recommended_bribe_wei: 0,
        expected_net_profit_wei,
        rejection_reasons: reasons,
    }
}

/// Exact 0-wei Rust equivalent of `inventory_regime.evaluate_inventory_vs_atomic_regime`.
pub fn evaluate_inventory_vs_atomic_regime(
    opp: &RethBurnOpportunity,
    state: &InventoryState,
    policy: &InventoryRiskPolicy,
    gas_profile: Option<&GasProfile>,
) -> Result<RegimeDecision, RethBurnError> {
    opp.validate()?;
    policy.validate()?;

    let gp = match gas_profile {
        Some(custom) => {
            custom.validate()?;
            *custom
        }
        None => calibrated_reth_gas_profile(opp.minipool_count)?,
    };

    let mut input_reasons = Vec::new();
    if opp.protocol_exchange_rate_wad <= 0 {
        input_reasons.push(String::from("non_positive_protocol_rate"));
    }
    if opp.secondary_dex_rate_wad <= 0 {
        input_reasons.push(String::from("non_positive_dex_rate"));
    }
    if opp.reth_burn_amount_wei <= 0 {
        input_reasons.push(String::from("non_positive_burn_amount"));
    }
    if !input_reasons.is_empty() {
        return Ok(reject_regime_decision(
            input_reasons,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
        ));
    }

    if opp.protocol_exchange_rate_wad <= opp.secondary_dex_rate_wad {
        return Ok(reject_regime_decision(
            vec![String::from("non_positive_spread")],
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
        ));
    }

    let proto_u128 = opp.protocol_exchange_rate_wad as u128;
    let dex_u128 = opp.secondary_dex_rate_wad as u128;
    let rate_spread_wad = proto_u128 - dex_u128;
    let burn_amount_u128 = opp.reth_burn_amount_wei as u128;

    let gross_spread_wei =
        mul_div_down_u128(burn_amount_u128, rate_spread_wad, WAD, "gross_spread_wei")?;
    let atomic_gas_cost_wei = opp
        .base_fee_wei
        .checked_mul(u128::from(gp.atomic_gas))
        .ok_or(RethBurnError::Overflow("atomic_gas_cost_wei"))?;
    let inventory_gas_cost_wei = opp
        .base_fee_wei
        .checked_mul(u128::from(gp.inventory_gas))
        .ok_or(RethBurnError::Overflow("inventory_gas_cost_wei"))?;

    let atomic_gas_i128 = u128_to_i128(atomic_gas_cost_wei, "atomic_gas_cost_wei")?;
    let inventory_gas_i128 = u128_to_i128(inventory_gas_cost_wei, "inventory_gas_cost_wei")?;
    let gas_advantage_wei = atomic_gas_i128
        .checked_sub(inventory_gas_i128)
        .ok_or(RethBurnError::Overflow("gas_advantage_wei"))?;

    let fills_per_rebal = u128::from(opp.expected_fills_per_rebalance.max(1));
    let rebal_base_fee_wei = opp.base_fee_wei.min(policy.target_rebal_base_fee_wei);
    let amortized_rebal_cost_wei = mul_div_up_u128(
        u128::from(gp.replenish_swap_gas),
        rebal_base_fee_wei,
        fills_per_rebal,
        "amortized_rebal_cost_wei",
    )?;
    let target_amortized_rebal_cost_wei = mul_div_up_u128(
        u128::from(gp.replenish_swap_gas),
        policy.target_rebal_base_fee_wei,
        fills_per_rebal,
        "target_amortized_rebal_cost_wei",
    )?;

    let usable_reth = state
        .reth_balance_wei
        .saturating_sub(policy.min_dust_sentinel_wei);
    let held_eth_value_wei = mul_div_down_u128(usable_reth, proto_u128, WAD, "held_eth_value_wei")?;
    let carry_notional_eth_wei = held_eth_value_wei.min(policy.max_inventory_eth_wei);
    let net_carry_and_risk_wei = compute_net_carry_wei(
        carry_notional_eth_wei,
        policy.annual_staking_carry_bps,
        policy.annual_capital_cost_bps,
        opp.expected_hold_seconds,
    )?;

    let carry_drag_wei = if net_carry_and_risk_wei < 0 {
        net_carry_and_risk_wei.unsigned_abs()
    } else {
        0
    };
    let flip_fixed_cost_wei = target_amortized_rebal_cost_wei
        .checked_add(carry_drag_wei)
        .ok_or(RethBurnError::Overflow("flip_fixed_cost_wei"))?;
    let base_fee_flip_wei = if gp.gas_delta() > 0 && opp.competitor_bribe_share_bps > 0 {
        compute_base_fee_flip_wei(&gp, flip_fixed_cost_wei, opp.competitor_bribe_share_bps)?
    } else {
        0
    };

    let gross_i128 = u128_to_i128(gross_spread_wei, "gross_spread_wei")?;
    let rebal_i128 = u128_to_i128(amortized_rebal_cost_wei, "amortized_rebal_cost_wei")?;
    let atomic_surplus_wei = gross_i128
        .checked_sub(atomic_gas_i128)
        .ok_or(RethBurnError::Overflow("atomic_surplus_wei"))?;
    let inventory_surplus_wei = gross_i128
        .checked_sub(inventory_gas_i128)
        .ok_or(RethBurnError::Overflow("inventory_surplus_wei"))?
        .checked_sub(rebal_i128)
        .ok_or(RethBurnError::Overflow("inventory_surplus_wei"))?
        .checked_add(net_carry_and_risk_wei)
        .ok_or(RethBurnError::Overflow("inventory_surplus_wei"))?;

    let atomic_max_bribe_wei = if atomic_surplus_wei > 0 {
        mul_div_down_u128(
            atomic_surplus_wei as u128,
            u128::from(policy.max_bribe_share_bps),
            BPS_SCALE,
            "atomic_max_bribe_wei",
        )?
    } else {
        0
    };
    let inventory_max_bribe_wei = if inventory_surplus_wei > 0 {
        mul_div_down_u128(
            inventory_surplus_wei as u128,
            u128::from(policy.max_bribe_share_bps),
            BPS_SCALE,
            "inventory_max_bribe_wei",
        )?
    } else {
        0
    };
    let bid_advantage_wei = u128_to_i128(inventory_max_bribe_wei, "inventory_max_bribe_wei")?
        .checked_sub(u128_to_i128(atomic_max_bribe_wei, "atomic_max_bribe_wei")?)
        .ok_or(RethBurnError::Overflow("bid_advantage_wei"))?;

    let effective_bribe_share_bps = opp
        .competitor_bribe_share_bps
        .min(policy.max_bribe_share_bps);
    let atomic_bribe_wei = if atomic_surplus_wei > 0 {
        mul_div_down_u128(
            atomic_surplus_wei as u128,
            u128::from(effective_bribe_share_bps),
            BPS_SCALE,
            "atomic_bribe_wei",
        )?
    } else {
        0
    };
    let atomic_net_profit_wei = atomic_surplus_wei
        .checked_sub(u128_to_i128(atomic_bribe_wei, "atomic_bribe_wei")?)
        .ok_or(RethBurnError::Overflow("atomic_net_profit_wei"))?;

    let inventory_bribe_wei = if inventory_surplus_wei > 0 {
        mul_div_down_u128(
            inventory_surplus_wei as u128,
            u128::from(effective_bribe_share_bps),
            BPS_SCALE,
            "inventory_bribe_wei",
        )?
    } else {
        0
    };
    let inventory_net_profit_wei = inventory_surplus_wei
        .checked_sub(u128_to_i128(inventory_bribe_wei, "inventory_bribe_wei")?)
        .ok_or(RethBurnError::Overflow("inventory_net_profit_wei"))?;

    let spread_bps = mul_div_down_u128(rate_spread_wad, BPS_SCALE, proto_u128, "spread_bps")?;
    let basis_stress_breached = spread_bps > u128::from(policy.max_basis_stress_bps);
    let min_net_profit_i128 = u128_to_i128(policy.min_net_profit_wei, "min_net_profit_wei")?;
    let inventory_economical = !basis_stress_breached
        && inventory_max_bribe_wei > atomic_max_bribe_wei
        && inventory_net_profit_wei >= min_net_profit_i128;

    let mut reasons = Vec::new();
    if basis_stress_breached {
        reasons.push(String::from("basis_stress_limit_exceeded"));
    }

    if usable_reth == 0 {
        if atomic_max_bribe_wei > 0 && atomic_net_profit_wei >= min_net_profit_i128 {
            return Ok(RegimeDecision {
                mode: ExecutionMode::PureAtomic,
                recommended_inventory_reth_wei: 0,
                recommended_atomic_reth_wei: burn_amount_u128,
                gross_spread_wei,
                atomic_gas_cost_wei,
                inventory_gas_cost_wei,
                gas_advantage_wei,
                amortized_rebal_cost_wei,
                net_carry_and_risk_wei,
                atomic_max_bribe_wei,
                inventory_max_bribe_wei,
                bid_advantage_wei,
                base_fee_flip_wei,
                recommended_bribe_wei: atomic_bribe_wei,
                expected_net_profit_wei: atomic_net_profit_wei,
                rejection_reasons: Vec::new(),
            });
        }
        reasons.push(String::from("no_usable_inventory"));
        if atomic_max_bribe_wei == 0 {
            reasons.push(String::from("atomic_unprofitable_after_gas"));
        } else if atomic_net_profit_wei < min_net_profit_i128 {
            reasons.push(String::from("below_min_net_profit"));
        }
        return Ok(reject_regime_decision(
            reasons,
            gross_spread_wei,
            atomic_gas_cost_wei,
            inventory_gas_cost_wei,
            gas_advantage_wei,
            amortized_rebal_cost_wei,
            net_carry_and_risk_wei,
            atomic_max_bribe_wei,
            inventory_max_bribe_wei,
            bid_advantage_wei,
            base_fee_flip_wei,
            atomic_net_profit_wei,
        ));
    }

    if burn_amount_u128 > usable_reth {
        if inventory_economical {
            let overflow_atomic = burn_amount_u128
                .checked_sub(usable_reth)
                .ok_or(RethBurnError::Overflow("hybrid_atomic_overflow"))?;
            return Ok(RegimeDecision {
                mode: ExecutionMode::HybridSplit,
                recommended_inventory_reth_wei: usable_reth,
                recommended_atomic_reth_wei: overflow_atomic,
                gross_spread_wei,
                atomic_gas_cost_wei,
                inventory_gas_cost_wei,
                gas_advantage_wei,
                amortized_rebal_cost_wei,
                net_carry_and_risk_wei,
                atomic_max_bribe_wei,
                inventory_max_bribe_wei,
                bid_advantage_wei,
                base_fee_flip_wei,
                recommended_bribe_wei: inventory_bribe_wei,
                expected_net_profit_wei: inventory_net_profit_wei,
                rejection_reasons: Vec::new(),
            });
        }
        if atomic_surplus_wei > 0 && atomic_net_profit_wei >= min_net_profit_i128 {
            return Ok(RegimeDecision {
                mode: ExecutionMode::PureAtomic,
                recommended_inventory_reth_wei: 0,
                recommended_atomic_reth_wei: burn_amount_u128,
                gross_spread_wei,
                atomic_gas_cost_wei,
                inventory_gas_cost_wei,
                gas_advantage_wei,
                amortized_rebal_cost_wei,
                net_carry_and_risk_wei,
                atomic_max_bribe_wei,
                inventory_max_bribe_wei,
                bid_advantage_wei,
                base_fee_flip_wei,
                recommended_bribe_wei: atomic_bribe_wei,
                expected_net_profit_wei: atomic_net_profit_wei,
                rejection_reasons: Vec::new(),
            });
        }
        reasons.push(String::from("below_min_net_profit"));
        return Ok(reject_regime_decision(
            reasons,
            gross_spread_wei,
            atomic_gas_cost_wei,
            inventory_gas_cost_wei,
            gas_advantage_wei,
            amortized_rebal_cost_wei,
            net_carry_and_risk_wei,
            atomic_max_bribe_wei,
            inventory_max_bribe_wei,
            bid_advantage_wei,
            base_fee_flip_wei,
            inventory_net_profit_wei.max(atomic_net_profit_wei),
        ));
    }

    if inventory_economical {
        return Ok(RegimeDecision {
            mode: ExecutionMode::LightInventory,
            recommended_inventory_reth_wei: burn_amount_u128,
            recommended_atomic_reth_wei: 0,
            gross_spread_wei,
            atomic_gas_cost_wei,
            inventory_gas_cost_wei,
            gas_advantage_wei,
            amortized_rebal_cost_wei,
            net_carry_and_risk_wei,
            atomic_max_bribe_wei,
            inventory_max_bribe_wei,
            bid_advantage_wei,
            base_fee_flip_wei,
            recommended_bribe_wei: inventory_bribe_wei,
            expected_net_profit_wei: inventory_net_profit_wei,
            rejection_reasons: Vec::new(),
        });
    }

    if atomic_surplus_wei > 0 && atomic_net_profit_wei >= min_net_profit_i128 {
        return Ok(RegimeDecision {
            mode: ExecutionMode::PureAtomic,
            recommended_inventory_reth_wei: 0,
            recommended_atomic_reth_wei: burn_amount_u128,
            gross_spread_wei,
            atomic_gas_cost_wei,
            inventory_gas_cost_wei,
            gas_advantage_wei,
            amortized_rebal_cost_wei,
            net_carry_and_risk_wei,
            atomic_max_bribe_wei,
            inventory_max_bribe_wei,
            bid_advantage_wei,
            base_fee_flip_wei,
            recommended_bribe_wei: atomic_bribe_wei,
            expected_net_profit_wei: atomic_net_profit_wei,
            rejection_reasons: Vec::new(),
        });
    }

    reasons.push(String::from("below_min_net_profit"));
    Ok(reject_regime_decision(
        reasons,
        gross_spread_wei,
        atomic_gas_cost_wei,
        inventory_gas_cost_wei,
        gas_advantage_wei,
        amortized_rebal_cost_wei,
        net_carry_and_risk_wei,
        atomic_max_bribe_wei,
        inventory_max_bribe_wei,
        bid_advantage_wei,
        base_fee_flip_wei,
        inventory_net_profit_wei.max(atomic_net_profit_wei),
    ))
}

struct RegimeNets {
    atomic_surplus: i128,
    atomic_net: i128,
    atomic_bribe: u128,
    inventory_surplus: i128,
    inventory_net: i128,
    inventory_bribe: u128,
}

fn derive_regime_nets(
    regime: &RegimeDecision,
    opp: &RethBurnOpportunity,
    policy: &InventoryRiskPolicy,
) -> Result<RegimeNets, RethBurnError> {
    let share_bps = u128::from(
        opp.competitor_bribe_share_bps
            .min(policy.max_bribe_share_bps),
    );
    let gross = u128_to_i128(regime.gross_spread_wei, "gross_spread_wei")?;
    let atomic_gas = u128_to_i128(regime.atomic_gas_cost_wei, "atomic_gas_cost_wei")?;
    let inv_gas = u128_to_i128(regime.inventory_gas_cost_wei, "inventory_gas_cost_wei")?;
    let rebal = u128_to_i128(regime.amortized_rebal_cost_wei, "amortized_rebal_cost_wei")?;

    let atomic_surplus = gross
        .checked_sub(atomic_gas)
        .ok_or(RethBurnError::Overflow("atomic_surplus"))?;
    let inventory_surplus = gross
        .checked_sub(inv_gas)
        .ok_or(RethBurnError::Overflow("inventory_surplus"))?
        .checked_sub(rebal)
        .ok_or(RethBurnError::Overflow("inventory_surplus"))?
        .checked_add(regime.net_carry_and_risk_wei)
        .ok_or(RethBurnError::Overflow("inventory_surplus"))?;

    let atomic_bribe = if atomic_surplus > 0 {
        mul_div_down_u128(atomic_surplus as u128, share_bps, BPS_SCALE, "atomic_bribe")?
    } else {
        0
    };
    let inventory_bribe = if inventory_surplus > 0 {
        mul_div_down_u128(
            inventory_surplus as u128,
            share_bps,
            BPS_SCALE,
            "inventory_bribe",
        )?
    } else {
        0
    };
    let atomic_net = atomic_surplus
        .checked_sub(u128_to_i128(atomic_bribe, "atomic_bribe")?)
        .ok_or(RethBurnError::Overflow("atomic_net"))?;
    let inventory_net = inventory_surplus
        .checked_sub(u128_to_i128(inventory_bribe, "inventory_bribe")?)
        .ok_or(RethBurnError::Overflow("inventory_net"))?;

    Ok(RegimeNets {
        atomic_surplus,
        atomic_net,
        atomic_bribe,
        inventory_surplus,
        inventory_net,
        inventory_bribe,
    })
}

fn apply_bribe_floor(
    surplus: i128,
    model_bribe: u128,
    model_net: i128,
    max_bribe: u128,
    bribe_override_wei: Option<u128>,
    ctx: &'static str,
) -> Result<(u128, i128, bool), RethBurnError> {
    match bribe_override_wei {
        None => Ok((model_bribe, model_net, false)),
        Some(floor) => {
            if surplus > 0 {
                let effective_bribe = model_bribe.max(floor);
                let bribe_i128 = u128_to_i128(effective_bribe, ctx)?;
                let net = surplus
                    .checked_sub(bribe_i128)
                    .ok_or(RethBurnError::Overflow(ctx))?;
                Ok((effective_bribe, net, effective_bribe > max_bribe))
            } else {
                Ok((0, surplus, floor > 0))
            }
        }
    }
}

/// Evaluate regime + empirical win-probability EV + optional empirical builder bribe floor.
///
/// Always sets `execution_eligible = false` and `release_permitted = false`.
pub fn evaluate_reth_burn_ev(req: &RethBurnRequest) -> Result<RethBurnDecision, RethBurnError> {
    if let Some(win) = req.win_override.as_ref() {
        win.validate()?;
    }
    let _ = u128_to_i128(req.revert_cost_wei, "revert_cost_wei")?;
    let opp_cost_i128 = u128_to_i128(req.opportunity_cost_wei, "opportunity_cost_wei")?;
    if let Some(floor) = req.bribe_override_wei {
        let _ = u128_to_i128(floor, "bribe_override_wei")?;
    }

    let regime = evaluate_inventory_vs_atomic_regime(
        &req.opportunity,
        &req.state,
        &req.policy,
        req.gas_profile.as_ref(),
    )?;

    if regime.mode == ExecutionMode::Reject {
        let (reasons, expected_net) = if req.win_override.is_some() {
            let mut r = regime.rejection_reasons.clone();
            r.push(String::from("regime_reject"));
            (r, 0)
        } else {
            (
                regime.rejection_reasons.clone(),
                regime.expected_net_profit_wei,
            )
        };
        return Ok(RethBurnDecision {
            mode: ExecutionMode::Reject,
            regime_mode: regime.mode,
            inventory_ev_wei: 0,
            atomic_ev_wei: 0,
            inventory_net_wei: 0,
            atomic_net_wei: 0,
            inventory_win_ppm: 0,
            inventory_lower_ppm: 0,
            inventory_upper_ppm: 0,
            inventory_win_used_ppm: 0,
            inventory_win_level: WinLevel::NotEvaluated,
            atomic_win_ppm: 0,
            atomic_lower_ppm: 0,
            atomic_upper_ppm: 0,
            atomic_win_level: WinLevel::NotEvaluated,
            revert_cost_wei: req.revert_cost_wei,
            opportunity_cost_wei: req.opportunity_cost_wei,
            bribe_override_wei: req.bribe_override_wei,
            recommended_inventory_reth_wei: 0,
            recommended_atomic_reth_wei: 0,
            recommended_bribe_wei: 0,
            expected_net_profit_wei: expected_net,
            reasons,
            regime,
            execution_eligible: false,
            release_permitted: false,
        });
    }

    let raw_nets = derive_regime_nets(&regime, &req.opportunity, &req.policy)?;
    let expected_regime_net = if regime.mode == ExecutionMode::PureAtomic {
        raw_nets.atomic_net
    } else {
        raw_nets.inventory_net
    };
    if regime.expected_net_profit_wei != expected_regime_net {
        return Ok(RethBurnDecision {
            mode: ExecutionMode::Reject,
            regime_mode: regime.mode,
            inventory_ev_wei: 0,
            atomic_ev_wei: 0,
            inventory_net_wei: 0,
            atomic_net_wei: 0,
            inventory_win_ppm: 0,
            inventory_lower_ppm: 0,
            inventory_upper_ppm: 0,
            inventory_win_used_ppm: 0,
            inventory_win_level: WinLevel::NotEvaluated,
            atomic_win_ppm: 0,
            atomic_lower_ppm: 0,
            atomic_upper_ppm: 0,
            atomic_win_level: WinLevel::NotEvaluated,
            revert_cost_wei: req.revert_cost_wei,
            opportunity_cost_wei: req.opportunity_cost_wei,
            bribe_override_wei: req.bribe_override_wei,
            recommended_inventory_reth_wei: 0,
            recommended_atomic_reth_wei: 0,
            recommended_bribe_wei: 0,
            expected_net_profit_wei: 0,
            reasons: vec![String::from("regime_net_mismatch")],
            regime,
            execution_eligible: false,
            release_permitted: false,
        });
    }

    let (atomic_bribe, atomic_net, atomic_bribe_exceeds_cap) = apply_bribe_floor(
        raw_nets.atomic_surplus,
        raw_nets.atomic_bribe,
        raw_nets.atomic_net,
        regime.atomic_max_bribe_wei,
        req.bribe_override_wei,
        "atomic_bribe_floor",
    )?;
    let (inventory_bribe, inventory_net, inventory_bribe_exceeds_cap) = apply_bribe_floor(
        raw_nets.inventory_surplus,
        raw_nets.inventory_bribe,
        raw_nets.inventory_net,
        regime.inventory_max_bribe_wei,
        req.bribe_override_wei,
        "inventory_bribe_floor",
    )?;

    let amount = req.opportunity.reth_burn_amount_wei as u128;
    let usable = req
        .state
        .reth_balance_wei
        .saturating_sub(req.policy.min_dust_sentinel_wei);
    let proto_u128 = req.opportunity.protocol_exchange_rate_wad as u128;
    let dex_u128 = req.opportunity.secondary_dex_rate_wad as u128;
    let spread_wad = proto_u128 - dex_u128;
    let spread_bps = mul_div_down_u128(spread_wad, BPS_SCALE, proto_u128, "spread_bps")?;
    let min_net_profit_i128 = u128_to_i128(req.policy.min_net_profit_wei, "min_net_profit_wei")?;

    let Some(win) = req.win_override else {
        let inventory_ev = inventory_net
            .checked_sub(opp_cost_i128)
            .ok_or(RethBurnError::Overflow("inventory_ev_wei"))?;
        let atomic_ev = atomic_net
            .checked_sub(opp_cost_i128)
            .ok_or(RethBurnError::Overflow("atomic_ev_wei"))?;

        if req.bribe_override_wei.is_none() && req.opportunity_cost_wei == 0 {
            return Ok(RethBurnDecision {
                mode: regime.mode,
                regime_mode: regime.mode,
                inventory_ev_wei: inventory_ev,
                atomic_ev_wei: atomic_ev,
                inventory_net_wei: inventory_net,
                atomic_net_wei: atomic_net,
                inventory_win_ppm: WIN_PPM_SCALE_U64,
                inventory_lower_ppm: WIN_PPM_SCALE_U64,
                inventory_upper_ppm: WIN_PPM_SCALE_U64,
                inventory_win_used_ppm: WIN_PPM_SCALE_U64,
                inventory_win_level: WinLevel::NotEvaluated,
                atomic_win_ppm: WIN_PPM_SCALE_U64,
                atomic_lower_ppm: WIN_PPM_SCALE_U64,
                atomic_upper_ppm: WIN_PPM_SCALE_U64,
                atomic_win_level: WinLevel::NotEvaluated,
                revert_cost_wei: req.revert_cost_wei,
                opportunity_cost_wei: req.opportunity_cost_wei,
                bribe_override_wei: req.bribe_override_wei,
                recommended_inventory_reth_wei: regime.recommended_inventory_reth_wei,
                recommended_atomic_reth_wei: regime.recommended_atomic_reth_wei,
                recommended_bribe_wei: regime.recommended_bribe_wei,
                expected_net_profit_wei: regime.expected_net_profit_wei,
                reasons: Vec::new(),
                regime,
                execution_eligible: false,
                release_permitted: false,
            });
        }

        let mut reasons = Vec::new();
        if usable == 0 {
            reasons.push(String::from("inventory_unavailable"));
        }
        if spread_bps > u128::from(req.policy.max_basis_stress_bps) {
            reasons.push(String::from("inventory_basis_stress"));
        }
        if inventory_net < min_net_profit_i128 {
            reasons.push(String::from("inventory_below_min_net_profit"));
        }
        if inventory_bribe_exceeds_cap {
            reasons.push(String::from("inventory_bribe_floor_exceeds_max_bribe"));
        }
        let inventory_feasible = reasons.is_empty();

        let mut atomic_reasons = Vec::new();
        if raw_nets.atomic_surplus <= 0 || atomic_net < min_net_profit_i128 {
            atomic_reasons.push(String::from("atomic_below_min_net_profit"));
        }
        if atomic_bribe_exceeds_cap {
            atomic_reasons.push(String::from("atomic_bribe_floor_exceeds_max_bribe"));
        }
        let atomic_feasible = atomic_reasons.is_empty();
        reasons.extend(atomic_reasons);

        let inventory_ok = inventory_feasible && inventory_ev > 0;
        let atomic_ok = atomic_feasible && atomic_ev > 0;
        if inventory_feasible && !inventory_ok {
            reasons.push(String::from("inventory_ev_non_positive"));
        }
        if atomic_feasible && !atomic_ok {
            reasons.push(String::from("atomic_ev_non_positive"));
        }

        let selected = match regime.mode {
            ExecutionMode::LightInventory | ExecutionMode::HybridSplit => {
                if inventory_ok {
                    Some(regime.mode)
                } else if atomic_ok {
                    reasons.push(format!("regime_{}_overridden", regime.mode.as_str()));
                    Some(ExecutionMode::PureAtomic)
                } else {
                    None
                }
            }
            ExecutionMode::PureAtomic => {
                if atomic_ok {
                    Some(ExecutionMode::PureAtomic)
                } else {
                    None
                }
            }
            ExecutionMode::Reject => None,
        };

        let Some(mode) = selected else {
            return Ok(RethBurnDecision {
                mode: ExecutionMode::Reject,
                regime_mode: regime.mode,
                inventory_ev_wei: inventory_ev,
                atomic_ev_wei: atomic_ev,
                inventory_net_wei: inventory_net,
                atomic_net_wei: atomic_net,
                inventory_win_ppm: WIN_PPM_SCALE_U64,
                inventory_lower_ppm: WIN_PPM_SCALE_U64,
                inventory_upper_ppm: WIN_PPM_SCALE_U64,
                inventory_win_used_ppm: WIN_PPM_SCALE_U64,
                inventory_win_level: WinLevel::NotEvaluated,
                atomic_win_ppm: WIN_PPM_SCALE_U64,
                atomic_lower_ppm: WIN_PPM_SCALE_U64,
                atomic_upper_ppm: WIN_PPM_SCALE_U64,
                atomic_win_level: WinLevel::NotEvaluated,
                revert_cost_wei: req.revert_cost_wei,
                opportunity_cost_wei: req.opportunity_cost_wei,
                bribe_override_wei: req.bribe_override_wei,
                recommended_inventory_reth_wei: 0,
                recommended_atomic_reth_wei: 0,
                recommended_bribe_wei: 0,
                expected_net_profit_wei: 0,
                reasons,
                regime,
                execution_eligible: false,
                release_permitted: false,
            });
        };

        let (inv_size, atm_size, bribe, net) = match mode {
            ExecutionMode::PureAtomic => (0, amount, atomic_bribe, atomic_net),
            ExecutionMode::LightInventory => (amount, 0, inventory_bribe, inventory_net),
            ExecutionMode::HybridSplit => (
                usable,
                amount
                    .checked_sub(usable)
                    .ok_or(RethBurnError::Overflow("hybrid_atomic_overflow"))?,
                inventory_bribe,
                inventory_net,
            ),
            ExecutionMode::Reject => (0, 0, 0, 0),
        };

        return Ok(RethBurnDecision {
            mode,
            regime_mode: regime.mode,
            inventory_ev_wei: inventory_ev,
            atomic_ev_wei: atomic_ev,
            inventory_net_wei: inventory_net,
            atomic_net_wei: atomic_net,
            inventory_win_ppm: WIN_PPM_SCALE_U64,
            inventory_lower_ppm: WIN_PPM_SCALE_U64,
            inventory_upper_ppm: WIN_PPM_SCALE_U64,
            inventory_win_used_ppm: WIN_PPM_SCALE_U64,
            inventory_win_level: WinLevel::NotEvaluated,
            atomic_win_ppm: WIN_PPM_SCALE_U64,
            atomic_lower_ppm: WIN_PPM_SCALE_U64,
            atomic_upper_ppm: WIN_PPM_SCALE_U64,
            atomic_win_level: WinLevel::NotEvaluated,
            revert_cost_wei: req.revert_cost_wei,
            opportunity_cost_wei: req.opportunity_cost_wei,
            bribe_override_wei: req.bribe_override_wei,
            recommended_inventory_reth_wei: inv_size,
            recommended_atomic_reth_wei: atm_size,
            recommended_bribe_wei: bribe,
            expected_net_profit_wei: net,
            reasons,
            regime,
            execution_eligible: false,
            release_permitted: false,
        });
    };

    // Win-probability EV decision path — mirrors burn_win_model.decide_with_win_model exactly.
    let inv_p = win.inventory_win_ppm;
    let inv_lo = win.inventory_lower_ppm;
    let inv_hi = win.inventory_upper_ppm.unwrap_or(inv_p);
    let inv_used = if win.use_lower_bound { inv_lo } else { inv_p };
    let inv_level = win.inventory_win_level.unwrap_or(WinLevel::Cell);

    let atm_p = win.atomic_win_ppm;
    let atm_lo = win.atomic_lower_ppm.unwrap_or(atm_p);
    let atm_hi = win.atomic_upper_ppm.unwrap_or(atm_p);
    let atm_level = win.atomic_win_level.unwrap_or(WinLevel::Cell);

    let inventory_ev = expected_value_wei(
        inv_used,
        inventory_net,
        req.revert_cost_wei,
        req.opportunity_cost_wei,
    )?;
    let atomic_ev = expected_value_wei(
        atm_p,
        atomic_net,
        req.revert_cost_wei,
        req.opportunity_cost_wei,
    )?;

    let mut reasons = Vec::new();
    if usable == 0 {
        reasons.push(String::from("inventory_unavailable"));
    }
    if spread_bps > u128::from(req.policy.max_basis_stress_bps) {
        reasons.push(String::from("inventory_basis_stress"));
    }
    if inventory_net < min_net_profit_i128 {
        reasons.push(String::from("inventory_below_min_net_profit"));
    }
    if inventory_bribe_exceeds_cap {
        reasons.push(String::from("inventory_bribe_floor_exceeds_max_bribe"));
    }
    if inv_level == WinLevel::Prior {
        reasons.push(String::from("inventory_win_prior_only"));
    }
    let inventory_feasible = reasons.is_empty();

    let mut atomic_reasons = Vec::new();
    if raw_nets.atomic_surplus <= 0 || atomic_net < min_net_profit_i128 {
        atomic_reasons.push(String::from("atomic_below_min_net_profit"));
    }
    if atomic_bribe_exceeds_cap {
        atomic_reasons.push(String::from("atomic_bribe_floor_exceeds_max_bribe"));
    }
    if atm_level == WinLevel::Prior {
        atomic_reasons.push(String::from("atomic_win_prior_only"));
    }
    let atomic_feasible = atomic_reasons.is_empty();
    reasons.extend(atomic_reasons);

    let inventory_mode = if amount <= usable {
        ExecutionMode::LightInventory
    } else {
        ExecutionMode::HybridSplit
    };
    let inventory_ok = inventory_feasible && inventory_ev > 0;
    let atomic_ok = atomic_feasible && atomic_ev > 0;
    if inventory_feasible && !inventory_ok {
        reasons.push(String::from("inventory_ev_non_positive"));
    }
    if atomic_feasible && !atomic_ok {
        reasons.push(String::from("atomic_ev_non_positive"));
    }

    let mode = if regime.mode == ExecutionMode::HybridSplit && inventory_ok {
        reasons.push(String::from("regime_hybrid_preserved"));
        ExecutionMode::HybridSplit
    } else if inventory_ok && (!atomic_ok || inventory_ev > atomic_ev) {
        reasons.push(String::from("inventory_ev_selected"));
        inventory_mode
    } else if atomic_ok {
        reasons.push(String::from("atomic_ev_selected"));
        ExecutionMode::PureAtomic
    } else {
        return Ok(RethBurnDecision {
            mode: ExecutionMode::Reject,
            regime_mode: regime.mode,
            inventory_ev_wei: inventory_ev,
            atomic_ev_wei: atomic_ev,
            inventory_net_wei: inventory_net,
            atomic_net_wei: atomic_net,
            inventory_win_ppm: inv_p,
            inventory_lower_ppm: inv_lo,
            inventory_upper_ppm: inv_hi,
            inventory_win_used_ppm: inv_used,
            inventory_win_level: inv_level,
            atomic_win_ppm: atm_p,
            atomic_lower_ppm: atm_lo,
            atomic_upper_ppm: atm_hi,
            atomic_win_level: atm_level,
            revert_cost_wei: req.revert_cost_wei,
            opportunity_cost_wei: req.opportunity_cost_wei,
            bribe_override_wei: req.bribe_override_wei,
            recommended_inventory_reth_wei: 0,
            recommended_atomic_reth_wei: 0,
            recommended_bribe_wei: 0,
            expected_net_profit_wei: 0,
            reasons,
            regime,
            execution_eligible: false,
            release_permitted: false,
        });
    };

    if mode != regime.mode {
        reasons.push(format!("regime_{}_overridden", regime.mode.as_str()));
    }

    let (inv_size, atm_size, bribe, net) = match mode {
        ExecutionMode::PureAtomic => (0, amount, atomic_bribe, atomic_net),
        ExecutionMode::LightInventory => (amount, 0, inventory_bribe, inventory_net),
        ExecutionMode::HybridSplit => (
            usable,
            amount
                .checked_sub(usable)
                .ok_or(RethBurnError::Overflow("hybrid_atomic_overflow"))?,
            inventory_bribe,
            inventory_net,
        ),
        ExecutionMode::Reject => (0, 0, 0, 0),
    };

    Ok(RethBurnDecision {
        mode,
        regime_mode: regime.mode,
        inventory_ev_wei: inventory_ev,
        atomic_ev_wei: atomic_ev,
        inventory_net_wei: inventory_net,
        atomic_net_wei: atomic_net,
        inventory_win_ppm: inv_p,
        inventory_lower_ppm: inv_lo,
        inventory_upper_ppm: inv_hi,
        inventory_win_used_ppm: inv_used,
        inventory_win_level: inv_level,
        atomic_win_ppm: atm_p,
        atomic_lower_ppm: atm_lo,
        atomic_upper_ppm: atm_hi,
        atomic_win_level: atm_level,
        revert_cost_wei: req.revert_cost_wei,
        opportunity_cost_wei: req.opportunity_cost_wei,
        bribe_override_wei: req.bribe_override_wei,
        recommended_inventory_reth_wei: inv_size,
        recommended_atomic_reth_wei: atm_size,
        recommended_bribe_wei: bribe,
        expected_net_profit_wei: net,
        reasons,
        regime,
        execution_eligible: false,
        release_permitted: false,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const PROTOCOL_RATE: i128 = 1_130_000_000_000_000_000;
    const DEX_RATE_20BPS: i128 = 1_127_740_000_000_000_000;

    fn sample_policy() -> InventoryRiskPolicy {
        InventoryRiskPolicy {
            max_inventory_eth_wei: 5 * WAD,
            min_dust_sentinel_wei: 1,
            max_basis_stress_bps: 50,
            max_unrebalanced_fills: 8,
            target_rebal_base_fee_wei: 100_000_000,
            annual_staking_carry_bps: 300,
            annual_capital_cost_bps: 500,
            min_net_profit_wei: 1,
            max_bribe_share_bps: 9_500,
        }
    }

    fn sample_state() -> InventoryState {
        InventoryState {
            reth_balance_wei: WAD + 1,
            eth_balance_wei: 2 * WAD,
            cumulative_burned_reth_wei: 0,
            unrebalanced_fill_count: 0,
            last_rebal_timestamp_s: 0,
        }
    }

    fn sample_opp(
        minipool_count: u64,
        base_fee_wei: u128,
        amount_wei: i128,
    ) -> RethBurnOpportunity {
        RethBurnOpportunity {
            chain_id: 1,
            block_number: 21_500_000,
            base_fee_wei,
            minipool_count,
            reth_burn_amount_wei: amount_wei,
            protocol_exchange_rate_wad: PROTOCOL_RATE,
            secondary_dex_rate_wad: DEX_RATE_20BPS,
            eth_price_usd_micros: 3_200_000_000,
            expected_fills_per_rebalance: 8,
            expected_hold_seconds: 3_600,
            competitor_bribe_share_bps: 8_500,
        }
    }

    #[test]
    fn calibrated_gas_profiles_0d_1d_2d_and_extrapolation() {
        let gp0 = calibrated_reth_gas_profile(0).unwrap();
        let gp1 = calibrated_reth_gas_profile(1).unwrap();
        let gp2 = calibrated_reth_gas_profile(2).unwrap();

        assert_eq!(
            (gp0.atomic_gas, gp0.inventory_gas, gp0.gas_delta()),
            (181_900, 144_500, 37_400)
        );
        assert_eq!(
            (gp1.atomic_gas, gp1.inventory_gas, gp1.gas_delta()),
            (228_500, 193_686, 34_814)
        );
        assert_eq!(
            (gp2.atomic_gas, gp2.inventory_gas, gp2.gas_delta()),
            (269_000, 236_000, 33_000)
        );
        assert_eq!(gp0.replenish_swap_gas, 130_000);
        assert_eq!(gp0.dust_sentinel_saved_gas, 17_100);

        let mut prev = gp2;
        for mp in 3..=8 {
            let gp = calibrated_reth_gas_profile(mp).unwrap();
            assert_eq!(gp.atomic_gas - prev.atomic_gas, 40_500);
            assert_eq!(gp.inventory_gas - prev.inventory_gas, 42_314);
            assert!(gp.atomic_gas >= gp.inventory_gas);
            prev = gp;
        }
        assert!(calibrated_reth_gas_profile(9).is_err());
    }

    #[test]
    fn regime_evaluation_for_0d_1d_2d_and_base_fee_flip() {
        let policy = sample_policy();
        let state = sample_state();
        for mp in 0..=2 {
            let low = evaluate_inventory_vs_atomic_regime(
                &sample_opp(mp, 50_000_000, 500_000_000_000_000_000),
                &state,
                &policy,
                None,
            )
            .unwrap();
            let high = evaluate_inventory_vs_atomic_regime(
                &sample_opp(mp, 600_000_000, 500_000_000_000_000_000),
                &state,
                &policy,
                None,
            )
            .unwrap();
            assert_eq!(low.mode, ExecutionMode::PureAtomic);
            assert!(low.bid_advantage_wei < 0);
            assert_eq!(high.mode, ExecutionMode::LightInventory);
            assert!(high.bid_advantage_wei > 0);
            assert!(high.base_fee_flip_wei > 100_000_000 && high.base_fee_flip_wei < 300_000_000);
        }

        // At 0.05268 rETH, 20 bps, 0.6 Gwei: 0d is profitable (LightInventory),
        // while 2d (236k gas -> 141.6e12 wei > 119.06e12 wei spread) rejects cleanly.
        let small_0d = evaluate_inventory_vs_atomic_regime(
            &sample_opp(0, 600_000_000, 52_680_000_000_000_000),
            &state,
            &policy,
            None,
        )
        .unwrap();
        let small_2d = evaluate_inventory_vs_atomic_regime(
            &sample_opp(2, 600_000_000, 52_680_000_000_000_000),
            &state,
            &policy,
            None,
        )
        .unwrap();
        assert_eq!(small_0d.mode, ExecutionMode::LightInventory);
        assert_eq!(small_2d.mode, ExecutionMode::Reject);
    }

    #[test]
    fn dust_sentinel_preservation_forces_atomic_and_caps_hybrid_split() {
        let policy = sample_policy();
        let dust_only = InventoryState {
            reth_balance_wei: 1,
            eth_balance_wei: WAD,
            cumulative_burned_reth_wei: 0,
            unrebalanced_fill_count: 0,
            last_rebal_timestamp_s: 0,
        };
        let dec = evaluate_inventory_vs_atomic_regime(
            &sample_opp(0, 600_000_000, 52_680_000_000_000_000),
            &dust_only,
            &policy,
            None,
        )
        .unwrap();
        assert_eq!(dec.mode, ExecutionMode::PureAtomic);
        assert_eq!(dec.recommended_inventory_reth_wei, 0);
        assert_eq!(dec.recommended_atomic_reth_wei, 52_680_000_000_000_000);

        // 20.37 rETH overflow with 2 rETH + 1 wei resting -> HYBRID_SPLIT leaving 1 wei dust.
        let burn_20_37: i128 = 20_370_000_000_000_000_000;
        let state_2 = InventoryState {
            reth_balance_wei: 2 * WAD + 1,
            eth_balance_wei: WAD,
            cumulative_burned_reth_wei: 0,
            unrebalanced_fill_count: 0,
            last_rebal_timestamp_s: 0,
        };
        let hybrid = evaluate_inventory_vs_atomic_regime(
            &sample_opp(1, 600_000_000, burn_20_37),
            &state_2,
            &policy,
            None,
        )
        .unwrap();
        assert_eq!(hybrid.mode, ExecutionMode::HybridSplit);
        assert_eq!(hybrid.recommended_inventory_reth_wei, 2 * WAD);
        assert_eq!(
            hybrid.recommended_atomic_reth_wei,
            (burn_20_37 as u128) - 2 * WAD
        );
        assert_eq!(
            state_2.reth_balance_wei - hybrid.recommended_inventory_reth_wei,
            1
        );

        // EV path preserves HYBRID_SPLIT whenever EV_inventory > 0.
        let req = RethBurnRequest {
            opportunity: sample_opp(1, 600_000_000, burn_20_37),
            state: state_2,
            policy,
            gas_profile: None,
            win_override: Some(WinOverride {
                inventory_win_ppm: 250_000,
                inventory_lower_ppm: 120_000,
                inventory_upper_ppm: Some(400_000),
                inventory_win_level: Some(WinLevel::Cell),
                atomic_win_ppm: 750_000,
                atomic_lower_ppm: Some(600_000),
                atomic_upper_ppm: Some(880_000),
                atomic_win_level: Some(WinLevel::Cell),
                use_lower_bound: true,
            }),
            bribe_override_wei: None,
            revert_cost_wei: 0,
            opportunity_cost_wei: 0,
        };
        let ev = evaluate_reth_burn_ev(&req).unwrap();
        assert_eq!(ev.mode, ExecutionMode::HybridSplit);
        assert!(ev.atomic_ev_wei > ev.inventory_ev_wei && ev.inventory_ev_wei > 0);
        assert_eq!(ev.recommended_inventory_reth_wei, 2 * WAD);
        assert_eq!(
            ev.recommended_atomic_reth_wei,
            (burn_20_37 as u128) - 2 * WAD
        );
        assert!(
            ev.reasons
                .contains(&String::from("regime_hybrid_preserved"))
        );
        assert!(!ev.execution_eligible);
        assert!(!ev.release_permitted);
    }

    #[test]
    fn empirical_bribe_floor_prices_out_atomic_then_rejects_above_policy_cap() {
        let policy = sample_policy();
        let state = sample_state();
        let opp = sample_opp(0, 600_000_000, 52_680_000_000_000_000);
        let base_regime = evaluate_inventory_vs_atomic_regime(&opp, &state, &policy, None).unwrap();
        assert_eq!(base_regime.mode, ExecutionMode::LightInventory);
        assert!(base_regime.inventory_max_bribe_wei > base_regime.atomic_max_bribe_wei);

        // Bribe floor above atomic_max_bribe_wei but below inventory_max_bribe_wei:
        // atomic is priced out even with a higher win rate; inventory survives with raised bribe.
        let mid_floor = base_regime.inventory_max_bribe_wei - 10;
        assert!(mid_floor > base_regime.atomic_max_bribe_wei);
        assert!(mid_floor > base_regime.recommended_bribe_wei);
        let req_mid = RethBurnRequest {
            opportunity: opp,
            state,
            policy,
            gas_profile: None,
            win_override: Some(WinOverride {
                inventory_win_ppm: 300_000,
                inventory_lower_ppm: 200_000,
                inventory_upper_ppm: None,
                inventory_win_level: Some(WinLevel::Cell),
                atomic_win_ppm: 900_000,
                atomic_lower_ppm: None,
                atomic_upper_ppm: None,
                atomic_win_level: Some(WinLevel::Cell),
                use_lower_bound: true,
            }),
            bribe_override_wei: Some(mid_floor),
            revert_cost_wei: 0,
            opportunity_cost_wei: 0,
        };
        let dec_mid = evaluate_reth_burn_ev(&req_mid).unwrap();
        assert_eq!(dec_mid.mode, ExecutionMode::LightInventory);
        assert_eq!(dec_mid.recommended_bribe_wei, mid_floor);
        assert!(
            dec_mid
                .reasons
                .contains(&String::from("atomic_bribe_floor_exceeds_max_bribe"))
        );
        assert!(dec_mid.expected_net_profit_wei < base_regime.expected_net_profit_wei);
        assert!(!dec_mid.execution_eligible);
        assert!(!dec_mid.release_permitted);

        // Bribe floor above inventory_max_bribe_wei rejects both paths fail-closed.
        let too_high = base_regime.inventory_max_bribe_wei + 1;
        let mut req_high = req_mid;
        req_high.bribe_override_wei = Some(too_high);
        let dec_high = evaluate_reth_burn_ev(&req_high).unwrap();
        assert_eq!(dec_high.mode, ExecutionMode::Reject);
        assert_eq!(dec_high.recommended_bribe_wei, 0);
        assert!(
            dec_high
                .reasons
                .contains(&String::from("inventory_bribe_floor_exceeds_max_bribe"))
        );
        assert!(
            dec_high
                .reasons
                .contains(&String::from("atomic_bribe_floor_exceeds_max_bribe"))
        );
        assert!(!dec_high.execution_eligible);
        assert!(!dec_high.release_permitted);
    }

    #[test]
    fn rejects_malformed_float_negative_and_overflow_inputs() {
        // Float in base_fee_wei fails deserialization.
        let float_json = json!({
            "opportunity": {
                "chain_id": 1,
                "block_number": 21_500_000,
                "base_fee_wei": 300_000_000.5,
                "minipool_count": 0,
                "reth_burn_amount_wei": "1000000000000000000",
                "protocol_exchange_rate_wad": "1130000000000000000",
                "secondary_dex_rate_wad": "1127740000000000000",
                "eth_price_usd_micros": "3200000000"
            },
            "state": {
                "reth_balance_wei": "1000000000000000001",
                "eth_balance_wei": "2000000000000000000"
            },
            "policy": {
                "max_inventory_eth_wei": "5000000000000000000"
            }
        });
        assert!(serde_json::from_value::<RethBurnRequest>(float_json).is_err());

        // Negative unsigned field fails deserialization.
        let neg_json = json!({
            "opportunity": {
                "chain_id": 1,
                "block_number": 21_500_000,
                "base_fee_wei": -1,
                "minipool_count": 0,
                "reth_burn_amount_wei": "1000000000000000000",
                "protocol_exchange_rate_wad": "1130000000000000000",
                "secondary_dex_rate_wad": "1127740000000000000",
                "eth_price_usd_micros": "3200000000"
            },
            "state": {
                "reth_balance_wei": "1000000000000000001",
                "eth_balance_wei": "2000000000000000000"
            },
            "policy": {
                "max_inventory_eth_wei": "5000000000000000000"
            }
        });
        assert!(serde_json::from_value::<RethBurnRequest>(neg_json).is_err());

        // Unknown field fails deserialization (deny_unknown_fields).
        let unknown_json = json!({
            "opportunity": {
                "chain_id": 1,
                "block_number": 21_500_000,
                "base_fee_wei": 100_000_000,
                "minipool_count": 0,
                "reth_burn_amount_wei": "1000000000000000000",
                "protocol_exchange_rate_wad": "1130000000000000000",
                "secondary_dex_rate_wad": "1127740000000000000",
                "eth_price_usd_micros": "3200000000",
                "unexpected": 1
            },
            "state": {
                "reth_balance_wei": "1000000000000000001",
                "eth_balance_wei": "2000000000000000000"
            },
            "policy": {
                "max_inventory_eth_wei": "5000000000000000000"
            }
        });
        assert!(serde_json::from_value::<RethBurnRequest>(unknown_json).is_err());

        // u128 overflow in base_fee_wei * atomic_gas fails closed with Overflow error.
        let overflow_req = RethBurnRequest {
            opportunity: sample_opp(0, u128::MAX / 2, WAD as i128),
            state: sample_state(),
            policy: sample_policy(),
            gas_profile: None,
            win_override: None,
            bribe_override_wei: None,
            revert_cost_wei: 0,
            opportunity_cost_wei: 0,
        };
        assert!(matches!(
            evaluate_reth_burn_ev(&overflow_req),
            Err(RethBurnError::Overflow(_))
        ));

        // Rebalance gas alias works on gas_profile.
        let alias_json = json!({
            "opportunity": {
                "chain_id": 1,
                "block_number": 21_500_000,
                "base_fee_wei": "300000000",
                "minipool_count": 0,
                "reth_burn_amount_wei": "52680000000000000",
                "protocol_exchange_rate_wad": "1130000000000000000",
                "secondary_dex_rate_wad": "1127740000000000000",
                "eth_price_usd_micros": "3200000000"
            },
            "state": {
                "reth_balance_wei": "1000000000000000001",
                "eth_balance_wei": "2000000000000000000"
            },
            "policy": {
                "max_inventory_eth_wei": "5000000000000000000"
            },
            "gas_profile": {
                "inventory_gas": 144500,
                "atomic_gas": 181900,
                "rebalance_gas": 130000
            }
        });
        let parsed: RethBurnRequest = serde_json::from_value(alias_json).unwrap();
        let res = evaluate_reth_burn_ev(&parsed).unwrap();
        assert_eq!(res.mode, ExecutionMode::LightInventory);
        assert!(!res.execution_eligible);
        assert!(!res.release_permitted);
    }

    #[test]
    fn negative_ev_gain_uses_python_floor_semantics() {
        // (-1 * 500_000) // 1_000_000 == -1 (floor toward -inf, never truncated to 0).
        let ev = expected_value_wei(500_000, -1, 0, 0).unwrap();
        assert_eq!(ev, -1);
        // Ceil on revert cost: (1 - 0.5) * 1 wei -> 1 wei loss.
        let ev_rev = expected_value_wei(500_000, 100, 1, 0).unwrap();
        assert_eq!(ev_rev, 49);
    }
}
