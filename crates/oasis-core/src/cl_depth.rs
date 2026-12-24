//! Pure-integer, zero-float, checked-arithmetic Ekubo EVM `PoolState` decoder,
//! Uniswap v3/v4 + Ekubo TickMath, single-active-tick CL depth quoter, and
//! deterministic multi-venue size-ladder selector.
//!
//! Maintains 0-wei and 0-bps bit-for-bit parity with:
//! - `src/oasis_agent/fastpath/ekubo_math.py`
//! - `src/oasis_agent/fastpath/cl_depth_quote.py`
//!
//! Safety invariants:
//! - Zero floating-point arithmetic (`f32`/`f64` are never used and JSON floats are rejected).
//! - All multiplications and divisions use checked `U256` / `U512` exact integer math
//!   with explicit rounding directions (capacities and fill ratios floored; ETH inputs,
//!   costs, and price impacts ceiled; spreads floored toward negative infinity).
//! - Zero signing, key, RPC, or broadcast authority: every quote and venue selection
//!   carries `execution_eligible = false` and `release_permitted = false`.

use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use thiserror::Error;

use crate::u256_math::{U256, U512, div_rem_u512, mul_div_down, mul_div_up, mul_u256_to_u512};

pub const WAD: u128 = 1_000_000_000_000_000_000;
pub const BPS_SCALE: u64 = 10_000;
pub const Q64: u128 = 1u128 << 64;
pub const Q96: U256 = U256::Q96;
pub const Q128: U256 = U256::Q128;
pub const Q192: U256 = U256([0, 0, 0, 1]);
pub const Q256: U512 = U512([0, 0, 0, 0, 1, 0, 0, 0]);
pub const Q384: U512 = U512([0, 0, 0, 0, 0, 0, 1, 0]);
pub const UINT96_MAX: u128 = (1u128 << 96) - 1;
pub const MANTISSA_MASK: u128 = (1u128 << 94) - 1;
pub const FEE_PIPS_DENOMINATOR: u128 = 1_000_000;
/// Canonical `@uniswap/v4-core` `ProtocolFeeLibrary.MAX_PROTOCOL_FEE` (1,000 pips = 0.10% per side).
pub const UNIV4_MAX_PROTOCOL_FEE_PIPS: u32 = 1_000;
/// Maximum packed `uint24` Uniswap v4 `protocolFee` (`(oneForZero << 12) | zeroForOne`).
pub const UNIV4_MAX_PACKED_PROTOCOL_FEE: u32 = 0x00FF_FFFF;

pub const UNISWAP_MIN_TICK: i32 = -887_272;
pub const UNISWAP_MAX_TICK: i32 = 887_272;
pub const EKUBO_MIN_TICK: i32 = -88_722_883;
pub const EKUBO_MAX_TICK: i32 = 88_722_883;

pub const EKUBO_ETH_RETH_VENUE: &str = "ekubo_eth_reth_964a1828";
pub const EKUBO_ETH_RETH_FEE_U64: u64 = 9_223_372_036_854_775;

pub const DEFAULT_LADDER_PROBE_SIZES_RETH_WEI: [u128; 4] = [
    10_000_000_000_000_000,    // 0.01 rETH
    100_000_000_000_000_000,   // 0.10 rETH
    1_000_000_000_000_000_000, // 1.00 rETH
    5_000_000_000_000_000_000, // 5.00 rETH
];

/// Canonical Uniswap v3/v4 TickMath bit-exact Q128 multipliers for `1.0001^(-2^i / 2)`.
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

/// Exact Q192 fixed-point multipliers for Ekubo `1.000001^(-2^i / 2)`, `i = 0..26`.
/// Shifted `>> 64` to Q128 after binary exponentiation (bit-exact match with `cl_depth_quote.py`).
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

#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum ClDepthError {
    #[error("invalid input: {0}")]
    InvalidInput(String),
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

struct StrictI32(i32);

impl<'de> Deserialize<'de> for StrictI32 {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        serde_strict_i32::deserialize(deserializer).map(Self)
    }
}

mod serde_strict_opt_i32 {
    use super::*;

    pub fn serialize<S: Serializer>(val: &Option<i32>, serializer: S) -> Result<S::Ok, S::Error> {
        match val {
            Some(v) => serializer.serialize_i32(*v),
            None => serializer.serialize_none(),
        }
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Option<i32>, D::Error> {
        Option::<StrictI32>::deserialize(deserializer).map(|opt| opt.map(|v| v.0))
    }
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

// --------------------------------------------------------------------------- checked U512 helpers

/// Checked `a * b` in `U512`; returns `None` if exact product exceeds 512 bits.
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

#[must_use]
fn u512_ceil_div(num: U512, den: U512) -> Option<U512> {
    let (q, r) = div_rem_u512(num, den)?;
    if r.is_zero() {
        Some(q)
    } else {
        q.checked_add(U512::ONE)
    }
}

#[must_use]
fn u512_floor_div(num: U512, den: U512) -> Option<U512> {
    div_rem_u512(num, den).map(|(q, _)| q)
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
        let bps = mul_div_down(diff, U256::from_u64(BPS_SCALE), exchange_rate_wad)
            .ok_or(ClDepthError::Overflow("spread_bps_pos"))?;
        let bps_u64 = bps
            .to_u64()
            .ok_or(ClDepthError::Overflow("spread_bps_pos_u64"))?;
        i64::try_from(bps_u64).map_err(|_| ClDepthError::Overflow("spread_bps_pos_i64"))
    } else {
        let neg_diff = dex_cost_wad
            .checked_sub(exchange_rate_wad)
            .ok_or(ClDepthError::Overflow("spread_bps_neg_diff"))?;
        let mag = mul_div_up(neg_diff, U256::from_u64(BPS_SCALE), exchange_rate_wad)
            .ok_or(ClDepthError::Overflow("spread_bps_neg"))?;
        u256_to_neg_i64(mag, "spread_bps_neg_i64")
    }
}

fn compute_crossing_fill_bps(max_in_tick: U256, out_wei: U256) -> Result<u64, ClDepthError> {
    let num = mul_u256_to_u512(max_in_tick, U256::from_u64(BPS_SCALE));
    let q = u512_floor_div(num, out_wei.to_u512())
        .ok_or(ClDepthError::DivisionByZero("crossing_fill_bps"))?;
    Ok(match q.to_u256().and_then(U256::to_u64) {
        Some(v) => v.min(BPS_SCALE - 1),
        None => BPS_SCALE - 1,
    })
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

// --------------------------------------------------------------------------- Ekubo PoolState math

/// Immutable decoded Ekubo EVM `PoolState` word with exact ETH/rETH WAD pricing.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct EkuboPoolState {
    pub pool_id: String,
    #[serde(with = "serde_strict_u128")]
    pub sqrt_ratio_raw: u128,
    pub fixed_sqrt_ratio_x128: U256,
    pub tick: i32,
    #[serde(with = "serde_strict_u128")]
    pub liquidity: u128,
    #[serde(serialize_with = "serialize_u64_as_str")]
    pub fee_u64: u64,
    pub spot_eth_per_reth_wad: U256,
    pub effective_cost_wad: U256,
}

fn serialize_u64_as_str<S: Serializer>(val: &u64, serializer: S) -> Result<S::Ok, S::Error> {
    serializer.serialize_str(&val.to_string())
}

/// Convert Ekubo 96-bit compact float `SqrtRatio` to 64.128 fixed-point `uint192` (`U256`).
///
/// Bit-exact match with `ekubo_math.ekubo_to_fixed_x128`.
pub fn ekubo_to_fixed_x128(sqrt_ratio_raw: u128) -> Result<U256, ClDepthError> {
    if sqrt_ratio_raw == 0 || sqrt_ratio_raw > UINT96_MAX {
        return Err(ClDepthError::InvalidInput(String::from(
            "sqrt_ratio_raw must be in 1..=(2^96 - 1)",
        )));
    }
    let bits = (sqrt_ratio_raw >> 94) as u32;
    let mantissa = sqrt_ratio_raw & MANTISSA_MASK;
    if mantissa == 0 {
        return Err(ClDepthError::InvalidInput(String::from(
            "sqrt_ratio_raw mantissa must be positive",
        )));
    }
    let shift = 2 + 32 * bits;
    U256::from_u128(mantissa)
        .checked_shl(shift)
        .ok_or(ClDepthError::Overflow("ekubo_to_fixed_x128"))
}

/// Return ceiled spot `ETH` per `rETH` in `WAD` (`10^18`) for an `ETH/rETH` Ekubo pool.
pub fn ekubo_spot_eth_per_reth_wad(sqrt_ratio_raw: u128) -> Result<U256, ClDepthError> {
    let fixed_x128 = ekubo_to_fixed_x128(sqrt_ratio_raw)?;
    ekubo_spot_eth_per_reth_wad_from_fixed(fixed_x128)
}

fn ekubo_spot_eth_per_reth_wad_from_fixed(fixed_x128: U256) -> Result<U256, ClDepthError> {
    let num = U512::from_u128(WAD)
        .checked_shl(256)
        .ok_or(ClDepthError::Overflow("ekubo_spot_num"))?;
    let den = mul_u256_to_u512(fixed_x128, fixed_x128);
    let q = u512_ceil_div(num, den).ok_or(ClDepthError::DivisionByZero("ekubo_spot"))?;
    q.to_u256().ok_or(ClDepthError::Overflow("ekubo_spot_u256"))
}

/// Return ceiled fee-inclusive `ETH` cost per `rETH` in `WAD` (`10^18`) for an `ETH/rETH` Ekubo pool.
pub fn ekubo_effective_cost_wad(sqrt_ratio_raw: u128, fee_u64: u64) -> Result<U256, ClDepthError> {
    let fixed_x128 = ekubo_to_fixed_x128(sqrt_ratio_raw)?;
    ekubo_effective_cost_wad_from_fixed(fixed_x128, fee_u64)
}

fn ekubo_effective_cost_wad_from_fixed(
    fixed_x128: U256,
    fee_u64: u64,
) -> Result<U256, ClDepthError> {
    // Q256 * WAD * Q64 == WAD << 320 (380 bits, fits U512).
    let num = U512::from_u128(WAD)
        .checked_shl(320)
        .ok_or(ClDepthError::Overflow("ekubo_eff_cost_num"))?;
    let fixed_sq = mul_u256_to_u512(fixed_x128, fixed_x128);
    let fee_complement = Q64 - u128::from(fee_u64);
    let den = u512_checked_mul_u128(fixed_sq, fee_complement)
        .ok_or(ClDepthError::Overflow("ekubo_eff_cost_den"))?;
    let q = u512_ceil_div(num, den).ok_or(ClDepthError::DivisionByZero("ekubo_eff_cost"))?;
    q.to_u256()
        .ok_or(ClDepthError::Overflow("ekubo_eff_cost_u256"))
}

/// Return `(spot_eth_per_reth_wad, effective_cost_wad)` for an Ekubo `ETH/rETH` pool.
pub fn price_ekubo_eth_per_reth_wad(
    sqrt_ratio_raw: u128,
    fee_u64: u64,
) -> Result<(U256, U256), ClDepthError> {
    let fixed_x128 = ekubo_to_fixed_x128(sqrt_ratio_raw)?;
    let spot = ekubo_spot_eth_per_reth_wad_from_fixed(fixed_x128)?;
    let eff = ekubo_effective_cost_wad_from_fixed(fixed_x128, fee_u64)?;
    Ok((spot, eff))
}

/// Pack `(sqrt_ratio_raw, tick, liquidity)` into a canonical 32-byte Ekubo `PoolState` word.
pub fn encode_ekubo_pool_state_word(
    sqrt_ratio_raw: u128,
    tick: i32,
    liquidity: u128,
) -> Result<[u8; 32], ClDepthError> {
    if sqrt_ratio_raw > UINT96_MAX {
        return Err(ClDepthError::InvalidInput(String::from(
            "sqrt_ratio_raw must be <= 2^96 - 1",
        )));
    }
    let mut out = [0u8; 32];
    let raw_be = sqrt_ratio_raw.to_be_bytes();
    out[0..12].copy_from_slice(&raw_be[4..16]);
    out[12..16].copy_from_slice(&tick.to_be_bytes());
    out[16..32].copy_from_slice(&liquidity.to_be_bytes());
    Ok(out)
}

/// Strictly decode a 32-byte Ekubo `PoolState` storage word (fail-closed).
///
/// Bit-exact match with `ekubo_math.decode_ekubo_pool_state`.
pub fn decode_ekubo_pool_state_word(
    raw_word_bytes: &[u8],
    pool_id: &str,
    fee_u64: u64,
) -> Result<EkuboPoolState, ClDepthError> {
    if raw_word_bytes.len() != 32 {
        return Err(ClDepthError::InvalidInput(format!(
            "raw_word_bytes must be exactly 32 bytes, got {}",
            raw_word_bytes.len()
        )));
    }
    let (normalized_pool_id, _) = parse_hash32_hex(pool_id, "pool_id")?;

    let mut raw16 = [0u8; 16];
    raw16[4..16].copy_from_slice(&raw_word_bytes[0..12]);
    let sqrt_ratio_raw = u128::from_be_bytes(raw16);
    if sqrt_ratio_raw == 0 {
        return Err(ClDepthError::InvalidInput(String::from(
            "sqrt_ratio_raw is zero (uninitialized Ekubo pool)",
        )));
    }

    let tick = i32::from_be_bytes([
        raw_word_bytes[12],
        raw_word_bytes[13],
        raw_word_bytes[14],
        raw_word_bytes[15],
    ]);
    let mut liq_bytes = [0u8; 16];
    liq_bytes.copy_from_slice(&raw_word_bytes[16..32]);
    let liquidity = u128::from_be_bytes(liq_bytes);

    let fixed_sqrt_ratio_x128 = ekubo_to_fixed_x128(sqrt_ratio_raw)?;
    let spot_eth_per_reth_wad = ekubo_spot_eth_per_reth_wad_from_fixed(fixed_sqrt_ratio_x128)?;
    let effective_cost_wad = ekubo_effective_cost_wad_from_fixed(fixed_sqrt_ratio_x128, fee_u64)?;

    Ok(EkuboPoolState {
        pool_id: normalized_pool_id,
        sqrt_ratio_raw,
        fixed_sqrt_ratio_x128,
        tick,
        liquidity,
        fee_u64,
        spot_eth_per_reth_wad,
        effective_cost_wad,
    })
}

/// Exact pure-integer single-tick quote of ceiled ETH wei in for `reth_out_wei` out.
///
/// Bit-exact match with `ekubo_math.ekubo_single_tick_eth_in_for_reth_out`.
pub fn ekubo_single_tick_eth_in_for_reth_out(
    sqrt_ratio_raw: u128,
    liquidity: u128,
    fee_u64: u64,
    reth_out_wei: U256,
) -> Result<Option<U256>, ClDepthError> {
    let fixed_x128 = ekubo_to_fixed_x128(sqrt_ratio_raw)?;
    if reth_out_wei.is_zero() {
        return Ok(Some(U256::ZERO));
    }
    if liquidity == 0 {
        return Ok(None);
    }

    // delta_sqrt_x128 = ceil((out_wei << 128) / liq)
    let out_shifted = reth_out_wei
        .to_u512()
        .checked_shl(128)
        .ok_or(ClDepthError::Overflow("ekubo_single_tick_out_shift"))?;
    let delta_sqrt_u512 = u512_ceil_div(out_shifted, U512::from_u128(liquidity))
        .ok_or(ClDepthError::DivisionByZero("ekubo_single_tick_delta"))?;
    if delta_sqrt_u512 >= fixed_x128.to_u512() {
        return Ok(None);
    }
    let delta_sqrt_x128 = delta_sqrt_u512
        .to_u256()
        .ok_or(ClDepthError::Overflow("ekubo_single_tick_delta_u256"))?;
    let next_fixed_x128 = fixed_x128
        .checked_sub(delta_sqrt_x128)
        .ok_or(ClDepthError::Overflow("ekubo_single_tick_next_fixed"))?;

    // amount0_net_wei = ceil(((liq << 128) * delta_sqrt_x128) / (fixed_x128 * next_fixed_x128))
    let liq_q128 = U256::from_u128(liquidity)
        .checked_shl(128)
        .ok_or(ClDepthError::Overflow("ekubo_single_tick_liq_shift"))?;
    let num = mul_u256_to_u512(liq_q128, delta_sqrt_x128);
    let den = mul_u256_to_u512(fixed_x128, next_fixed_x128);
    let amount0_net = u512_ceil_div(num, den)
        .ok_or(ClDepthError::DivisionByZero("ekubo_single_tick_net"))?
        .to_u256()
        .ok_or(ClDepthError::Overflow("ekubo_single_tick_net_u256"))?;

    // gross = ceil((amount0_net << 64) / (Q64 - fee_u64))
    let fee_complement = Q64 - u128::from(fee_u64);
    let gross_num = amount0_net
        .to_u512()
        .checked_shl(64)
        .ok_or(ClDepthError::Overflow("ekubo_single_tick_gross_num"))?;
    let gross = u512_ceil_div(gross_num, U512::from_u128(fee_complement))
        .ok_or(ClDepthError::DivisionByZero("ekubo_single_tick_gross"))?
        .to_u256()
        .ok_or(ClDepthError::Overflow("ekubo_single_tick_gross_u256"))?;
    Ok(Some(gross))
}

// --------------------------------------------------------------------------- TickMath

/// Bit-exact Uniswap v3/v4 `TickMath.getSqrtPriceAtTick(tick)` in Q64.96.
///
/// Matches `cl_depth_quote.uniswap_tick_to_sqrt_price_x96` bit-for-bit.
pub fn uniswap_tick_to_sqrt_price_x96(tick: i32) -> Result<U256, String> {
    if !(UNISWAP_MIN_TICK..=UNISWAP_MAX_TICK).contains(&tick) {
        return Err(format!(
            "tick must be in {UNISWAP_MIN_TICK}..={UNISWAP_MAX_TICK}, got {tick}"
        ));
    }
    let abs_tick = tick.unsigned_abs();
    let mut ratio = if (abs_tick & 1) != 0 {
        U256::from_u128(UNISWAP_TICK_RATIOS[0])
    } else {
        Q128
    };
    for (bit, &multiplier) in UNISWAP_TICK_RATIOS.iter().enumerate().skip(1) {
        if (abs_tick & (1u32 << bit)) != 0 {
            let prod = mul_u256_to_u512(ratio, U256::from_u128(multiplier));
            ratio = prod
                .checked_shr(128)
                .and_then(|v| v.to_u256())
                .ok_or_else(|| String::from("uniswap tick ratio overflow"))?;
        }
    }
    if tick > 0 {
        ratio = U256::MAX
            .checked_div(ratio)
            .ok_or_else(|| String::from("uniswap tick ratio division by zero"))?;
    }
    let round_bias = U256::from_u64((1u64 << 32) - 1);
    ratio
        .checked_add(round_bias)
        .and_then(|v| v.checked_shr(32))
        .ok_or_else(|| String::from("uniswap tick shift overflow"))
}

/// Pure-integer Ekubo fixed-point `1.000001^(tick / 2) * 2^128` in Q64.128.
///
/// Matches `cl_depth_quote.ekubo_tick_to_fixed_sqrt_ratio_x128` bit-for-bit.
pub fn ekubo_tick_to_fixed_sqrt_ratio_x128(tick: i32) -> Result<U256, String> {
    if !(EKUBO_MIN_TICK..=EKUBO_MAX_TICK).contains(&tick) {
        return Err(format!(
            "tick must be in {EKUBO_MIN_TICK}..={EKUBO_MAX_TICK}, got {tick}"
        ));
    }
    let abs_tick = tick.unsigned_abs();
    let mut ratio = Q192;
    for (bit, &multiplier) in EKUBO_TICK_RATIOS_Q192.iter().enumerate() {
        if (abs_tick & (1u32 << bit)) != 0 {
            let prod = mul_u256_to_u512(ratio, multiplier);
            ratio = prod
                .checked_shr(192)
                .and_then(|v| v.to_u256())
                .ok_or_else(|| String::from("ekubo tick ratio overflow"))?;
        }
    }
    if tick > 0 {
        let (q, _) = div_rem_u512(Q384, ratio.to_u512())
            .ok_or_else(|| String::from("ekubo tick ratio division by zero"))?;
        q.checked_shr(64)
            .and_then(|v| v.to_u256())
            .ok_or_else(|| String::from("ekubo tick shift overflow"))
    } else {
        ratio
            .checked_shr(64)
            .ok_or_else(|| String::from("ekubo tick shift overflow"))
    }
}

// --------------------------------------------------------------------------- CL depth domain types

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Orientation {
    EthReth,
    RethWeth,
}

impl Orientation {
    fn from_str_strict(s: &str) -> Result<Self, ClDepthError> {
        match s {
            "eth_reth" => Ok(Self::EthReth),
            "reth_weth" => Ok(Self::RethWeth),
            _ => Err(ClDepthError::InvalidInput(format!(
                "orientation must be 'eth_reth' or 'reth_weth', got '{s}'"
            ))),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Protocol {
    Ekubo,
    Univ4,
    Univ3,
}

impl Protocol {
    fn from_str_strict(s: &str) -> Result<Self, ClDepthError> {
        match s {
            "ekubo" => Ok(Self::Ekubo),
            "univ4" => Ok(Self::Univ4),
            "univ3" => Ok(Self::Univ3),
            _ => Err(ClDepthError::InvalidInput(format!(
                "protocol must be 'ekubo', 'univ4', or 'univ3', got '{s}'"
            ))),
        }
    }
}

#[must_use]
pub fn default_venue_tick_spacing(venue: &str) -> Option<i32> {
    match venue {
        "univ3_100" => Some(1),
        "univ3_500" | "univ4_eth_reth_e8cd99d0" => Some(10),
        "univ4_eth_reth_c1acf514" => Some(205),
        EKUBO_ETH_RETH_VENUE => Some(1_000),
        _ => None,
    }
}

#[must_use]
pub fn default_venue_orientation(venue: &str) -> Option<Orientation> {
    match venue {
        "univ3_100" | "univ3_500" => Some(Orientation::RethWeth),
        "univ4_eth_reth_c1acf514" | "univ4_eth_reth_e8cd99d0" | EKUBO_ETH_RETH_VENUE => {
            Some(Orientation::EthReth)
        }
        _ => None,
    }
}

/// Parameters for `quote_cl_exact_out_eth_for_reth`.
#[derive(Clone, Copy, Debug)]
pub struct ClQuoteParams<'a> {
    pub venue: &'a str,
    pub orientation: Orientation,
    pub reth_out_wei: U256,
    pub tick: i32,
    pub tick_spacing: i32,
    pub liquidity: u128,
    pub sqrt_price: U256,
    pub fee_num: u128,
    pub fee_denom: u128,
    pub is_ekubo: bool,
    pub exchange_rate_wad: Option<U256>,
    pub protocol: Option<Protocol>,
}

/// Immutable pure-integer single-active-tick exact-output quote for buying rETH with ETH.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct ClDepthQuote {
    pub venue: String,
    pub orientation: Orientation,
    pub protocol: Protocol,
    pub reth_out_wei: U256,
    pub tick: i32,
    pub tick_spacing: i32,
    pub active_tick_bound: i32,
    #[serde(with = "serde_strict_u128")]
    pub liquidity: u128,
    pub max_in_tick_reth_wei: U256,
    pub executable_in_active_tick: bool,
    pub crosses_active_tick: bool,
    pub active_tick_fill_bps: u64,
    pub marginal_effective_cost_wad: U256,
    pub eth_in_no_fee_wei: Option<U256>,
    pub eth_in_wei: Option<U256>,
    pub effective_cost_wad: Option<U256>,
    pub price_impact_bps: Option<u64>,
    pub spread_bps: Option<i64>,
    pub sqrt_price_next: Option<U256>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
}

/// Deterministic multi-venue selection result at a single target `reth_out_wei` size.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct VenueSelectionForSize {
    pub reth_out_wei: U256,
    pub exchange_rate_wad: U256,
    pub selected_venue: Option<String>,
    pub effective_cost_wad: Option<U256>,
    pub spread_bps: Option<i64>,
    #[serde(with = "serde_strict_u128")]
    pub liquidity: u128,
    pub all_venues_cross_tick: bool,
    pub executable_venues_count: usize,
    pub usable_venues_count: usize,
    pub marginal_best_venue: Option<String>,
    pub marginal_best_effective_cost_wad: Option<U256>,
    pub depth_overrode_marginal: bool,
    pub selected_quote: Option<ClDepthQuote>,
    pub quotes: Vec<ClDepthQuote>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
}

/// Compute canonical Uniswap v4 `ProtocolFeeLibrary.calculateSwapFee` in checked integer math.
///
/// Extracts the directional 12-bit protocol fee from packed `uint24` `protocol_fee`
/// (`zero_for_one` = lower 12 bits, `one_for_zero` = upper 12 bits), enforces
/// `proto_dir <= UNIV4_MAX_PROTOCOL_FEE_PIPS` (`1_000`), and computes:
/// `proto_dir + lp_fee_pips - floor((proto_dir * lp_fee_pips) / 1_000_000)`.
pub fn calculate_univ4_swap_fee(
    lp_fee_pips: u32,
    protocol_fee: u32,
    zero_for_one: bool,
) -> Result<u32, ClDepthError> {
    if u128::from(lp_fee_pips) > FEE_PIPS_DENOMINATOR {
        return Err(ClDepthError::InvalidInput(format!(
            "lp_fee_pips must be <= {FEE_PIPS_DENOMINATOR}, got {lp_fee_pips}"
        )));
    }
    if protocol_fee > UNIV4_MAX_PACKED_PROTOCOL_FEE {
        return Err(ClDepthError::InvalidInput(format!(
            "protocol_fee must be <= 0x{UNIV4_MAX_PACKED_PROTOCOL_FEE:06x}, got {protocol_fee}"
        )));
    }
    let proto_dir = if zero_for_one {
        protocol_fee & 0xFFF
    } else {
        (protocol_fee >> 12) & 0xFFF
    };
    if proto_dir > UNIV4_MAX_PROTOCOL_FEE_PIPS {
        return Err(ClDepthError::InvalidInput(format!(
            "directional protocol_fee {proto_dir} exceeds MAX_PROTOCOL_FEE ({UNIV4_MAX_PROTOCOL_FEE_PIPS})"
        )));
    }
    if proto_dir == 0 {
        return Ok(lp_fee_pips);
    }
    let prod = u64::from(proto_dir) * u64::from(lp_fee_pips);
    let overlap = (prod / (FEE_PIPS_DENOMINATOR as u64)) as u32;
    let swap_fee = proto_dir
        .checked_add(lp_fee_pips)
        .and_then(|v| v.checked_sub(overlap))
        .ok_or(ClDepthError::Overflow("calculate_univ4_swap_fee"))?;
    if u128::from(swap_fee) > FEE_PIPS_DENOMINATOR {
        return Err(ClDepthError::InvalidInput(format!(
            "combined swap_fee {swap_fee} exceeds {FEE_PIPS_DENOMINATOR}"
        )));
    }
    Ok(swap_fee)
}

/// Strict JSON pool snapshot input for `select_best_venue_for_size` / `build_venue_size_ladder`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ClDepthPoolInput {
    pub venue: String,
    #[serde(default)]
    pub usable: bool,
    #[serde(default)]
    pub orientation: Option<String>,
    #[serde(default)]
    pub protocol: Option<String>,
    #[serde(default, with = "serde_strict_opt_i32")]
    pub tick: Option<i32>,
    #[serde(default, with = "serde_strict_opt_i32")]
    pub tick_spacing: Option<i32>,
    #[serde(default, with = "serde_strict_opt_u128")]
    pub liquidity: Option<u128>,
    #[serde(default, with = "serde_strict_opt_u256")]
    pub sqrt_price_x96: Option<U256>,
    #[serde(default, with = "serde_strict_opt_u64")]
    pub fee_pips: Option<u64>,
    #[serde(default, with = "serde_strict_opt_u32")]
    pub protocol_fee: Option<u32>,
    #[serde(default, with = "serde_strict_opt_u256")]
    pub fixed_sqrt_ratio_x128: Option<U256>,
    #[serde(default, with = "serde_strict_opt_u128")]
    pub sqrt_ratio_raw: Option<u128>,
    #[serde(default, with = "serde_strict_opt_u64")]
    pub fee_u64: Option<u64>,
    #[serde(default)]
    pub ekubo_state_word_hex: Option<String>,
    #[serde(default)]
    pub pool_id: Option<String>,
}

fn default_probe_sizes() -> Vec<U256> {
    DEFAULT_LADDER_PROBE_SIZES_RETH_WEI
        .iter()
        .map(|&v| U256::from_u128(v))
        .collect()
}

/// Strict JSON request accepted by `oasis_evaluate_cl_depth_json` and `build_venue_size_ladder`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ClDepthRequest {
    #[serde(with = "serde_strict_u256")]
    pub exchange_rate_wad: U256,
    pub pools: Vec<ClDepthPoolInput>,
    #[serde(default = "default_probe_sizes", with = "serde_strict_vec_u256")]
    pub probe_sizes_reth_wei: Vec<U256>,
}

/// Strict JSON response returned by `oasis_evaluate_cl_depth_json` and `build_venue_size_ladder`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct ClDepthLadderResponse {
    pub exchange_rate_wad: U256,
    pub ladder: Vec<VenueSelectionForSize>,
    pub execution_eligible: bool,
    pub release_permitted: bool,
}

// --------------------------------------------------------------------------- CL depth quoting

/// Compute an exact pure-integer single-active-tick ETH-in quote for `reth_out_wei` out.
///
/// Bit-exact match with `cl_depth_quote.quote_cl_exact_out_eth_for_reth`.
pub fn quote_cl_exact_out_eth_for_reth(
    params: ClQuoteParams<'_>,
) -> Result<ClDepthQuote, ClDepthError> {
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

    let (q_scale, q_shift, q_sq_shift, min_tick, max_tick, max_sqrt_bits, resolved_protocol) =
        if params.is_ekubo {
            (
                Q128,
                128u32,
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
            (
                Q96,
                96u32,
                192u32,
                UNISWAP_MIN_TICK,
                UNISWAP_MAX_TICK,
                160u32,
                proto,
            )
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

    let sqrt_p = params.sqrt_price;
    let liq = params.liquidity;
    let out_wei = params.reth_out_wei;
    let f_denom = params.fee_denom;
    let fee_complement = params.fee_denom - params.fee_num;
    let spacing_i128 = i128::from(params.tick_spacing);
    let tick_i128 = i128::from(params.tick);

    let (marginal_cost, active_bound, max_in_tick) = match params.orientation {
        Orientation::EthReth => {
            let wad_f_denom = mul_u256_to_u512(U256::from_u128(WAD), U256::from_u128(f_denom));
            let mc_num = wad_f_denom
                .checked_shl(q_sq_shift)
                .ok_or(ClDepthError::Overflow("eth_reth_marginal_num"))?;
            let sqrt_sq = mul_u256_to_u512(sqrt_p, sqrt_p);
            let mc_den = u512_checked_mul_u128(sqrt_sq, fee_complement)
                .ok_or(ClDepthError::Overflow("eth_reth_marginal_den"))?;
            let marginal = u512_ceil_div(mc_num, mc_den)
                .ok_or(ClDepthError::DivisionByZero("eth_reth_marginal"))?
                .to_u256()
                .ok_or(ClDepthError::Overflow("eth_reth_marginal_u256"))?;

            let floored = tick_i128.div_euclid(spacing_i128) * spacing_i128;
            let tick_lower = floored.max(i128::from(min_tick)) as i32;
            let sqrt_lower = if params.is_ekubo {
                ekubo_tick_to_fixed_sqrt_ratio_x128(tick_lower)
                    .map_err(ClDepthError::InvalidInput)?
            } else {
                uniswap_tick_to_sqrt_price_x96(tick_lower).map_err(ClDepthError::InvalidInput)?
            };
            let cap = if liq == 0 || sqrt_p <= sqrt_lower {
                U256::ZERO
            } else {
                let delta = sqrt_p
                    .checked_sub(sqrt_lower)
                    .ok_or(ClDepthError::Overflow("eth_reth_cap_delta"))?;
                mul_u256_to_u512(U256::from_u128(liq), delta)
                    .checked_shr(q_shift)
                    .and_then(|v| v.to_u256())
                    .ok_or(ClDepthError::Overflow("eth_reth_cap"))?
            };
            (marginal, tick_lower, cap)
        }
        Orientation::RethWeth => {
            let sqrt_sq = mul_u256_to_u512(sqrt_p, sqrt_p);
            let mc_num_wad = u512_checked_mul_u128(sqrt_sq, WAD)
                .ok_or(ClDepthError::Overflow("reth_weth_marginal_num_wad"))?;
            let mc_num = u512_checked_mul_u128(mc_num_wad, f_denom)
                .ok_or(ClDepthError::Overflow("reth_weth_marginal_num"))?;
            let mc_den = U512::from_u128(fee_complement)
                .checked_shl(q_sq_shift)
                .ok_or(ClDepthError::Overflow("reth_weth_marginal_den"))?;
            let marginal = u512_ceil_div(mc_num, mc_den)
                .ok_or(ClDepthError::DivisionByZero("reth_weth_marginal"))?
                .to_u256()
                .ok_or(ClDepthError::Overflow("reth_weth_marginal_u256"))?;

            let upper = (tick_i128.div_euclid(spacing_i128) + 1) * spacing_i128;
            let tick_upper = upper.min(i128::from(max_tick)) as i32;
            let sqrt_upper = if params.is_ekubo {
                ekubo_tick_to_fixed_sqrt_ratio_x128(tick_upper)
                    .map_err(ClDepthError::InvalidInput)?
            } else {
                uniswap_tick_to_sqrt_price_x96(tick_upper).map_err(ClDepthError::InvalidInput)?
            };
            let cap = if liq == 0 || sqrt_upper <= sqrt_p {
                U256::ZERO
            } else {
                let delta = sqrt_upper
                    .checked_sub(sqrt_p)
                    .ok_or(ClDepthError::Overflow("reth_weth_cap_delta"))?;
                let liq_q = U256::from_u128(liq)
                    .checked_shl(q_shift)
                    .ok_or(ClDepthError::Overflow("reth_weth_cap_liq_q"))?;
                let cap_num = mul_u256_to_u512(liq_q, delta);
                let cap_den = mul_u256_to_u512(sqrt_p, sqrt_upper);
                u512_floor_div(cap_num, cap_den)
                    .ok_or(ClDepthError::DivisionByZero("reth_weth_cap"))?
                    .to_u256()
                    .ok_or(ClDepthError::Overflow("reth_weth_cap_u256"))?
            };
            (marginal, tick_upper, cap)
        }
    };

    if marginal_cost.is_zero() {
        return Err(ClDepthError::InvalidInput(String::from(
            "marginal_effective_cost_wad must be positive",
        )));
    }

    let make_crossing_quote = |fill_bps: u64| ClDepthQuote {
        venue: params.venue.to_string(),
        orientation: params.orientation,
        protocol: resolved_protocol,
        reth_out_wei: out_wei,
        tick: params.tick,
        tick_spacing: params.tick_spacing,
        active_tick_bound: active_bound,
        liquidity: liq,
        max_in_tick_reth_wei: max_in_tick,
        executable_in_active_tick: false,
        crosses_active_tick: true,
        active_tick_fill_bps: fill_bps,
        marginal_effective_cost_wad: marginal_cost,
        eth_in_no_fee_wei: None,
        eth_in_wei: None,
        effective_cost_wad: None,
        price_impact_bps: None,
        spread_bps: None,
        sqrt_price_next: None,
        execution_eligible: false,
        release_permitted: false,
    };

    if liq == 0 || out_wei > max_in_tick {
        let fill_bps = compute_crossing_fill_bps(max_in_tick, out_wei)?;
        return Ok(make_crossing_quote(fill_bps));
    }

    let (sqrt_next, eth_in_no_fee) = match params.orientation {
        Orientation::EthReth => {
            let delta_num = mul_u256_to_u512(out_wei, q_scale);
            let delta_u512 = u512_ceil_div(delta_num, U512::from_u128(liq))
                .ok_or(ClDepthError::DivisionByZero("eth_reth_delta_sqrt"))?;
            if delta_u512 >= sqrt_p.to_u512() {
                let fill_bps = compute_crossing_fill_bps(max_in_tick, out_wei)?;
                return Ok(make_crossing_quote(fill_bps));
            }
            let delta_sqrt = delta_u512
                .to_u256()
                .ok_or(ClDepthError::Overflow("eth_reth_delta_sqrt_u256"))?;
            let next_p = sqrt_p
                .checked_sub(delta_sqrt)
                .ok_or(ClDepthError::Overflow("eth_reth_sqrt_next"))?;
            let no_fee_num = out_wei
                .to_u512()
                .checked_shl(q_sq_shift)
                .ok_or(ClDepthError::Overflow("eth_reth_no_fee_num"))?;
            let no_fee_den = mul_u256_to_u512(sqrt_p, next_p);
            let no_fee = u512_ceil_div(no_fee_num, no_fee_den)
                .ok_or(ClDepthError::DivisionByZero("eth_reth_no_fee"))?
                .to_u256()
                .ok_or(ClDepthError::Overflow("eth_reth_no_fee_u256"))?;
            (next_p, no_fee)
        }
        Orientation::RethWeth => {
            let liq_q = U256::from_u128(liq)
                .checked_shl(q_shift)
                .ok_or(ClDepthError::Overflow("reth_weth_liq_q"))?;
            let out_sqrt = mul_u256_to_u512(out_wei, sqrt_p);
            if out_sqrt >= liq_q.to_u512() {
                let fill_bps = compute_crossing_fill_bps(max_in_tick, out_wei)?;
                return Ok(make_crossing_quote(fill_bps));
            }
            let denom = liq_q
                .to_u512()
                .checked_sub(out_sqrt)
                .ok_or(ClDepthError::Overflow("reth_weth_denom"))?;
            let next_num = mul_u256_to_u512(liq_q, sqrt_p);
            let mut next_p = u512_ceil_div(next_num, denom)
                .ok_or(ClDepthError::DivisionByZero("reth_weth_sqrt_next"))?
                .to_u256()
                .ok_or(ClDepthError::Overflow("reth_weth_sqrt_next_u256"))?;
            if next_p <= sqrt_p {
                next_p = sqrt_p
                    .checked_add(U256::ONE)
                    .ok_or(ClDepthError::Overflow("reth_weth_sqrt_next_inc"))?;
            }
            let delta_p = next_p
                .checked_sub(sqrt_p)
                .ok_or(ClDepthError::Overflow("reth_weth_delta_p"))?;
            let no_fee_num = mul_u256_to_u512(U256::from_u128(liq), delta_p);
            let no_fee = u512_ceil_div(no_fee_num, q_scale.to_u512())
                .ok_or(ClDepthError::DivisionByZero("reth_weth_no_fee"))?
                .to_u256()
                .ok_or(ClDepthError::Overflow("reth_weth_no_fee_u256"))?;
            (next_p, no_fee)
        }
    };

    let eth_in_wei = mul_div_up(
        eth_in_no_fee,
        U256::from_u128(f_denom),
        U256::from_u128(fee_complement),
    )
    .ok_or(ClDepthError::Overflow("eth_in_wei"))?;
    let eff_cost_wad = mul_div_up(eth_in_wei, U256::from_u128(WAD), out_wei)
        .ok_or(ClDepthError::Overflow("effective_cost_wad"))?;
    if eth_in_no_fee.is_zero() || eth_in_wei.is_zero() || eff_cost_wad.is_zero() {
        return Err(ClDepthError::InvalidInput(String::from(
            "executable quote must produce positive ETH input and cost",
        )));
    }

    let impact_bps = if eff_cost_wad > marginal_cost {
        let diff = eff_cost_wad
            .checked_sub(marginal_cost)
            .ok_or(ClDepthError::Overflow("price_impact_diff"))?;
        mul_div_up(diff, U256::from_u64(BPS_SCALE), marginal_cost)
            .and_then(U256::to_u64)
            .ok_or(ClDepthError::Overflow("price_impact_bps"))?
    } else {
        0
    };

    let spread_bps = match params.exchange_rate_wad {
        Some(rate_wad) => Some(compute_spread_bps(rate_wad, eff_cost_wad)?),
        None => None,
    };

    Ok(ClDepthQuote {
        venue: params.venue.to_string(),
        orientation: params.orientation,
        protocol: resolved_protocol,
        reth_out_wei: out_wei,
        tick: params.tick,
        tick_spacing: params.tick_spacing,
        active_tick_bound: active_bound,
        liquidity: liq,
        max_in_tick_reth_wei: max_in_tick,
        executable_in_active_tick: true,
        crosses_active_tick: false,
        active_tick_fill_bps: BPS_SCALE,
        marginal_effective_cost_wad: marginal_cost,
        eth_in_no_fee_wei: Some(eth_in_no_fee),
        eth_in_wei: Some(eth_in_wei),
        effective_cost_wad: Some(eff_cost_wad),
        price_impact_bps: Some(impact_bps),
        spread_bps,
        sqrt_price_next: Some(sqrt_next),
        execution_eligible: false,
        release_permitted: false,
    })
}

/// Quote a decoded live/shadow pool input at `reth_out_wei`.
///
/// Returns `Ok(None)` for unusable or zero-liquidity pools; returns `Err` fail-closed on
/// malformed fields, malformed hex, out-of-range ticks, or inconsistent Ekubo state words.
pub fn quote_pool_exact_out_eth_for_reth(
    pool: &ClDepthPoolInput,
    reth_out_wei: U256,
    exchange_rate_wad: Option<U256>,
) -> Result<Option<ClDepthQuote>, ClDepthError> {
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
        Some(raw) => Orientation::from_str_strict(raw)?,
        None => default_venue_orientation(&pool.venue).ok_or_else(|| {
            ClDepthError::InvalidInput(format!("invalid orientation for venue '{}'", pool.venue))
        })?,
    };

    let explicit_protocol = match pool.protocol.as_deref() {
        Some(raw) => Some(Protocol::from_str_strict(raw)?),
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

    let (sqrt_price, fee_num, fee_denom, protocol) = if is_ekubo {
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
        (fixed_x128, u128::from(fee_u64), Q64, Protocol::Ekubo)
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
            sqrt_p,
            u128::from(effective_fee_pips),
            FEE_PIPS_DENOMINATOR,
            proto,
        )
    };

    let quote = quote_cl_exact_out_eth_for_reth(ClQuoteParams {
        venue: &pool.venue,
        orientation,
        reth_out_wei,
        tick,
        tick_spacing,
        liquidity: liq,
        sqrt_price,
        fee_num,
        fee_denom,
        is_ekubo,
        exchange_rate_wad,
        protocol: Some(protocol),
    })?;
    Ok(Some(quote))
}

/// Select the best venue for buying `reth_out_wei` rETH across usable concentrated pools.
///
/// Bit-exact match with `cl_depth_quote.select_best_venue_for_size`.
pub fn select_best_venue_for_size(
    pools: &[ClDepthPoolInput],
    reth_out_wei: U256,
    exchange_rate_wad: U256,
) -> Result<VenueSelectionForSize, ClDepthError> {
    if reth_out_wei.is_zero() {
        return Err(ClDepthError::InvalidInput(String::from(
            "reth_out_wei must be >= 1",
        )));
    }
    if exchange_rate_wad.is_zero() {
        return Err(ClDepthError::InvalidInput(String::from(
            "exchange_rate_wad must be >= 1",
        )));
    }

    let mut quotes = Vec::with_capacity(pools.len());
    for pool in pools {
        if let Some(quoted) =
            quote_pool_exact_out_eth_for_reth(pool, reth_out_wei, Some(exchange_rate_wad))?
        {
            quotes.push(quoted);
        }
    }

    if quotes.is_empty() {
        return Ok(VenueSelectionForSize {
            reth_out_wei,
            exchange_rate_wad,
            selected_venue: None,
            effective_cost_wad: None,
            spread_bps: None,
            liquidity: 0,
            all_venues_cross_tick: false,
            executable_venues_count: 0,
            usable_venues_count: 0,
            marginal_best_venue: None,
            marginal_best_effective_cost_wad: None,
            depth_overrode_marginal: false,
            selected_quote: None,
            quotes: Vec::new(),
            execution_eligible: false,
            release_permitted: false,
        });
    }

    let marginal_best = quotes
        .iter()
        .min_by(|a, b| {
            a.marginal_effective_cost_wad
                .cmp(&b.marginal_effective_cost_wad)
                .then_with(|| a.venue.cmp(&b.venue))
        })
        .expect("quotes is non-empty");
    let marginal_best_venue = marginal_best.venue.clone();
    let marginal_best_cost = marginal_best.marginal_effective_cost_wad;

    let executable_indices: Vec<usize> = quotes
        .iter()
        .enumerate()
        .filter_map(|(idx, q)| q.executable_in_active_tick.then_some(idx))
        .collect();

    if !executable_indices.is_empty() {
        let best_idx = executable_indices
            .iter()
            .copied()
            .min_by(|&ia, &ib| {
                let a = &quotes[ia];
                let b = &quotes[ib];
                a.effective_cost_wad
                    .unwrap_or(U256::MAX)
                    .cmp(&b.effective_cost_wad.unwrap_or(U256::MAX))
                    .then_with(|| b.max_in_tick_reth_wei.cmp(&a.max_in_tick_reth_wei))
                    .then_with(|| a.venue.cmp(&b.venue))
            })
            .expect("executable_indices is non-empty");
        let best = quotes[best_idx].clone();
        let depth_overrode = best.venue != marginal_best_venue;
        return Ok(VenueSelectionForSize {
            reth_out_wei,
            exchange_rate_wad,
            selected_venue: Some(best.venue.clone()),
            effective_cost_wad: best.effective_cost_wad,
            spread_bps: best.spread_bps,
            liquidity: best.liquidity,
            all_venues_cross_tick: false,
            executable_venues_count: executable_indices.len(),
            usable_venues_count: quotes.len(),
            marginal_best_venue: Some(marginal_best_venue),
            marginal_best_effective_cost_wad: Some(marginal_best_cost),
            depth_overrode_marginal: depth_overrode,
            selected_quote: Some(best),
            quotes,
            execution_eligible: false,
            release_permitted: false,
        });
    }

    let deepest_idx = (0..quotes.len())
        .min_by(|&ia, &ib| {
            let a = &quotes[ia];
            let b = &quotes[ib];
            b.max_in_tick_reth_wei
                .cmp(&a.max_in_tick_reth_wei)
                .then_with(|| {
                    a.marginal_effective_cost_wad
                        .cmp(&b.marginal_effective_cost_wad)
                })
                .then_with(|| a.venue.cmp(&b.venue))
        })
        .expect("quotes is non-empty");
    let deepest = quotes[deepest_idx].clone();
    let depth_overrode = deepest.venue != marginal_best_venue;
    Ok(VenueSelectionForSize {
        reth_out_wei,
        exchange_rate_wad,
        selected_venue: Some(deepest.venue.clone()),
        effective_cost_wad: None,
        spread_bps: None,
        liquidity: deepest.liquidity,
        all_venues_cross_tick: true,
        executable_venues_count: 0,
        usable_venues_count: quotes.len(),
        marginal_best_venue: Some(marginal_best_venue),
        marginal_best_effective_cost_wad: Some(marginal_best_cost),
        depth_overrode_marginal: depth_overrode,
        selected_quote: Some(deepest),
        quotes,
        execution_eligible: false,
        release_permitted: false,
    })
}

/// Evaluate multi-venue depth-aware selection across an ordered ladder of rETH burn sizes.
///
/// Bit-exact match with `cl_depth_quote.build_venue_size_ladder`.
pub fn build_venue_size_ladder(
    request: &ClDepthRequest,
) -> Result<ClDepthLadderResponse, ClDepthError> {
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
    for (idx, &size) in request.probe_sizes_reth_wei.iter().enumerate() {
        if size.is_zero() {
            return Err(ClDepthError::InvalidInput(format!(
                "probe_sizes_reth_wei[{idx}] must be >= 1"
            )));
        }
    }

    let mut ladder = Vec::with_capacity(request.probe_sizes_reth_wei.len());
    for &size in &request.probe_sizes_reth_wei {
        ladder.push(select_best_venue_for_size(
            &request.pools,
            size,
            request.exchange_rate_wad,
        )?);
    }

    Ok(ClDepthLadderResponse {
        exchange_rate_wad: request.exchange_rate_wad,
        ladder,
        execution_eligible: false,
        release_permitted: false,
    })
}

// --------------------------------------------------------------------------- unit tests

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pool_math::{MAX_SQRT_PRICE, MIN_SQRT_PRICE, sqrt_price_at_tick};

    // Mainnet tx 0x582d7584... Ekubo anchor state.
    const ANCHOR_SQRT_RATIO_RAW: u128 = 38_196_471_971_014_548_047_673_516_972;
    const ANCHOR_TICK: i32 = -148_523;
    const ANCHOR_LIQUIDITY: u128 = 3_149_251_304_998_771_085_901;
    const ANCHOR_SPOT_WAD: u128 = 1_160_119_122_352_928_298;
    const ANCHOR_EFFECTIVE_COST_WAD: u128 = 1_160_699_472_088_972_784;

    // Mainnet block 26,694,373 snapshot.
    const BLOCK_26694373_EXCHANGE_RATE_WAD: u128 = 1_178_355_175_113_986_108;
    const BLOCK_26694373_EKUBO_SQRT_RAW: u128 = 38_151_038_918_317_983_575_705_441_693;
    const BLOCK_26694373_EKUBO_FIXED_DEC: &str = "315147490929457355681905441370911277056";

    fn ekubo_pool_id() -> String {
        format!(
            "0x{:016x}{:016x}{:016x}{:016x}",
            10_829_494_816_963_712_457u64,
            4_162_173_450_128_614_871u64,
            9_192_965_390_433_985_472u64,
            15_977_819_801_094_816_022u64,
        )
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
    fn ekubo_tick_ratio_constants_match_python_decimal_strings() {
        let expected = [
            "6277098596838166981684584934684516510310519183699540045808",
            "6277095458291222472613316809890856525245830198633835879060",
            "6277089181202041270572046237844618680627149571484264394796",
            "6277076627042510108924785878163937566873851886213618115673",
            "6277051518798772579613462436589901315422621428013328482199",
            "6277001302612595290865470507933573253775350121433157257252",
            "6276900871445420544487396247816031797228221516070893215499",
            "6276700013931700390506996132530969941735618893969658831167",
            "6276298318186057573678202580729604610558388141068820356820",
            "6275495003816203338301735444776278412989618383043143434432",
            "6273888683516157458485474646581867686384221520644709810454",
            "6270677276306300472151371639340297699998166197824028000583",
            "6264259392501615140706514477975307008478047331865388438818",
            "6251443323807685824834872648122777132006503146363765632090",
            "6225889794085399640573037919519122545416421230756231420174",
            "6175095667094353573991590724025823973345657063716889065813",
            "6074747248846122401512836905870168796401939744580398940372",
            "5878916049636125455634129285272311813182284690696338463945",
            "5505989129319116670301636694251021700533202576287362790257",
            "4829604102364093589587520551490674774138905144692156482842",
            "3715898956054631404669488639813454652341857994892100439007",
            "2199726184740147069451696629088161426533774819524148749241",
            "770864563267009903859287262263949012654270399979226160149",
            "94666647116916951381014169150403381364525321922454455666",
            "1427692979044383630881993226356747073361848484771637111",
            "324721078029025037444549899452287196925266959014173",
            "16798163063361062503542977854492043211853890",
        ];
        for (i, dec) in expected.iter().enumerate() {
            assert_eq!(
                EKUBO_TICK_RATIOS_Q192[i],
                U256::from_dec_str(dec).unwrap(),
                "mismatch at Ekubo tick ratio index {i}"
            );
        }
    }

    #[test]
    fn mainnet_tx_582d7584_and_block_26694373_ekubo_decode_and_pricing() {
        let word =
            encode_ekubo_pool_state_word(ANCHOR_SQRT_RATIO_RAW, ANCHOR_TICK, ANCHOR_LIQUIDITY)
                .unwrap();
        let pid = ekubo_pool_id();
        let state = decode_ekubo_pool_state_word(&word, &pid, EKUBO_ETH_RETH_FEE_U64).unwrap();
        assert_eq!(state.pool_id, pid);
        assert_eq!(state.sqrt_ratio_raw, ANCHOR_SQRT_RATIO_RAW);
        assert_eq!(state.tick, ANCHOR_TICK);
        assert_eq!(state.liquidity, ANCHOR_LIQUIDITY);
        assert_eq!(
            state.spot_eth_per_reth_wad,
            U256::from_u128(ANCHOR_SPOT_WAD)
        );
        assert_eq!(
            state.effective_cost_wad,
            U256::from_u128(ANCHOR_EFFECTIVE_COST_WAD)
        );
        let (spot, eff) =
            price_ekubo_eth_per_reth_wad(ANCHOR_SQRT_RATIO_RAW, EKUBO_ETH_RETH_FEE_U64).unwrap();
        assert_eq!(spot, state.spot_eth_per_reth_wad);
        assert_eq!(eff, state.effective_cost_wad);

        let block_fixed = ekubo_to_fixed_x128(BLOCK_26694373_EKUBO_SQRT_RAW).unwrap();
        assert_eq!(block_fixed.to_dec_string(), BLOCK_26694373_EKUBO_FIXED_DEC);
        let (b_spot, b_eff) =
            price_ekubo_eth_per_reth_wad(BLOCK_26694373_EKUBO_SQRT_RAW, EKUBO_ETH_RETH_FEE_U64)
                .unwrap();
        assert_eq!(b_spot, U256::from_u128(1_165_872_832_499_545_939));
        assert_eq!(b_eff, U256::from_u128(1_166_456_060_529_810_845));

        // Single-tick quote matches ekubo_math boundary behavior.
        assert_eq!(
            ekubo_single_tick_eth_in_for_reth_out(
                ANCHOR_SQRT_RATIO_RAW,
                ANCHOR_LIQUIDITY,
                EKUBO_ETH_RETH_FEE_U64,
                U256::ZERO
            )
            .unwrap(),
            Some(U256::ZERO)
        );
        assert_eq!(
            ekubo_single_tick_eth_in_for_reth_out(
                ANCHOR_SQRT_RATIO_RAW,
                0,
                EKUBO_ETH_RETH_FEE_U64,
                U256::ONE
            )
            .unwrap(),
            None
        );
    }

    #[test]
    fn tick_math_parity_uniswap_and_ekubo() {
        assert_eq!(uniswap_tick_to_sqrt_price_x96(0).unwrap(), Q96);
        assert_eq!(
            uniswap_tick_to_sqrt_price_x96(UNISWAP_MIN_TICK).unwrap(),
            MIN_SQRT_PRICE
        );
        assert_eq!(
            uniswap_tick_to_sqrt_price_x96(UNISWAP_MAX_TICK).unwrap(),
            MAX_SQRT_PRICE
        );
        for tick in [
            UNISWAP_MIN_TICK,
            -200_000,
            -1_530,
            -1_521,
            -1_435,
            -1_321,
            -1,
            0,
            1,
            1_530,
            1_540,
            1_556,
            1_557,
            200_000,
            UNISWAP_MAX_TICK,
        ] {
            assert_eq!(
                uniswap_tick_to_sqrt_price_x96(tick).unwrap(),
                sqrt_price_at_tick(tick).unwrap()
            );
        }
        assert!(uniswap_tick_to_sqrt_price_x96(UNISWAP_MIN_TICK - 1).is_err());
        assert!(uniswap_tick_to_sqrt_price_x96(UNISWAP_MAX_TICK + 1).is_err());

        assert_eq!(ekubo_tick_to_fixed_sqrt_ratio_x128(0).unwrap(), Q128);
        let lo_block = ekubo_tick_to_fixed_sqrt_ratio_x128(-153_471).unwrap();
        let hi_block = ekubo_tick_to_fixed_sqrt_ratio_x128(-153_470).unwrap();
        let block_fixed = U256::from_dec_str(BLOCK_26694373_EKUBO_FIXED_DEC).unwrap();
        assert!(lo_block <= block_fixed && block_fixed <= hi_block);

        let lo_tx = ekubo_tick_to_fixed_sqrt_ratio_x128(ANCHOR_TICK).unwrap();
        let hi_tx = ekubo_tick_to_fixed_sqrt_ratio_x128(ANCHOR_TICK + 1).unwrap();
        let tx_fixed = ekubo_to_fixed_x128(ANCHOR_SQRT_RATIO_RAW).unwrap();
        assert!(lo_tx <= tx_fixed && tx_fixed <= hi_tx);

        assert!(ekubo_tick_to_fixed_sqrt_ratio_x128(EKUBO_MIN_TICK).is_ok());
        assert!(ekubo_tick_to_fixed_sqrt_ratio_x128(EKUBO_MAX_TICK).is_ok());
        assert!(ekubo_tick_to_fixed_sqrt_ratio_x128(EKUBO_MIN_TICK - 1).is_err());
        assert!(ekubo_tick_to_fixed_sqrt_ratio_x128(EKUBO_MAX_TICK + 1).is_err());
    }

    #[test]
    fn block_26694373_ladder_exact_boundary_and_fail_closed() {
        let req = ClDepthRequest {
            exchange_rate_wad: U256::from_u128(BLOCK_26694373_EXCHANGE_RATE_WAD),
            pools: block_26694373_pools(),
            probe_sizes_reth_wei: vec![
                U256::from_u128(10_000_000_000_000_000),
                U256::from_u128(13_056_920_320_108_662),
                U256::from_u128(13_056_920_320_108_663),
                U256::from_u128(100_000_000_000_000_000),
                U256::from_u128(1_000_000_000_000_000_000),
                U256::from_u128(5_000_000_000_000_000_000),
                U256::from_u128(20_000_000_000_000_000_000),
            ],
        };
        let resp = build_venue_size_ladder(&req).unwrap();
        assert!(!resp.execution_eligible);
        assert!(!resp.release_permitted);
        assert_eq!(resp.ladder.len(), 7);

        // Exact single-tick boundary of univ4_eth_reth_e8cd99d0: 13056920320108662 fits, +1 crosses.
        let at_bound = &resp.ladder[1];
        let q_e8_fit = at_bound
            .quotes
            .iter()
            .find(|q| q.venue == "univ4_eth_reth_e8cd99d0")
            .unwrap();
        assert_eq!(
            q_e8_fit.max_in_tick_reth_wei,
            U256::from_u128(13_056_920_320_108_662)
        );
        assert!(q_e8_fit.executable_in_active_tick);
        assert!(!q_e8_fit.crosses_active_tick);
        assert_eq!(q_e8_fit.active_tick_fill_bps, 10_000);

        let over_bound = &resp.ladder[2];
        let q_e8_over = over_bound
            .quotes
            .iter()
            .find(|q| q.venue == "univ4_eth_reth_e8cd99d0")
            .unwrap();
        assert!(!q_e8_over.executable_in_active_tick);
        assert!(q_e8_over.crosses_active_tick);
        assert_eq!(q_e8_over.eth_in_wei, None);
        assert_eq!(q_e8_over.effective_cost_wad, None);

        // At 0.1, 1.0, 5.0 rETH: executable counts are 3, 2, 1 respectively.
        assert_eq!(resp.ladder[3].executable_venues_count, 3);
        assert_eq!(resp.ladder[4].executable_venues_count, 2);
        assert_eq!(resp.ladder[5].executable_venues_count, 1);

        // At 20 rETH: all 5 venues cross -> deterministic fallback to deepest c1acf514.
        let mega = &resp.ladder[6];
        assert!(mega.all_venues_cross_tick);
        assert_eq!(mega.executable_venues_count, 0);
        assert_eq!(
            mega.selected_venue.as_deref(),
            Some("univ4_eth_reth_c1acf514")
        );
        assert_eq!(mega.effective_cost_wad, None);
        assert_eq!(mega.spread_bps, None);
    }

    #[test]
    fn serde_rejects_floats_negatives_unknown_fields_and_malformed_hex() {
        let float_json = r#"{"exchange_rate_wad":1.5,"pools":[],"probe_sizes_reth_wei":["1"]}"#;
        assert!(serde_json::from_str::<ClDepthRequest>(float_json).is_err());

        let neg_json = r#"{"exchange_rate_wad":-1,"pools":[],"probe_sizes_reth_wei":["1"]}"#;
        assert!(serde_json::from_str::<ClDepthRequest>(neg_json).is_err());

        let unknown_json =
            r#"{"exchange_rate_wad":"1","pools":[],"probe_sizes_reth_wei":["1"],"extra":true}"#;
        assert!(serde_json::from_str::<ClDepthRequest>(unknown_json).is_err());

        let leading_zero = r#"{"exchange_rate_wad":"01","pools":[],"probe_sizes_reth_wei":["1"]}"#;
        assert!(serde_json::from_str::<ClDepthRequest>(leading_zero).is_err());

        let bad_hex_req: ClDepthRequest = serde_json::from_str(
            r#"{"exchange_rate_wad":"1000000000000000000","pools":[{"venue":"ekubo_eth_reth_964a1828","usable":true,"ekubo_state_word_hex":"0x1234","fee_u64":"9223372036854775"}],"probe_sizes_reth_wei":["10000000000000000"]}"#,
        )
        .unwrap();
        assert!(build_venue_size_ladder(&bad_hex_req).is_err());

        // Strict serde on optional protocol_fee rejects floats, negatives, and leading zeros.
        let pf_float = r#"{"exchange_rate_wad":"1","pools":[{"venue":"univ4_eth_reth_c1acf514","usable":false,"protocol_fee":1.5}],"probe_sizes_reth_wei":["1"]}"#;
        assert!(serde_json::from_str::<ClDepthRequest>(pf_float).is_err());
        let pf_neg = r#"{"exchange_rate_wad":"1","pools":[{"venue":"univ4_eth_reth_c1acf514","usable":false,"protocol_fee":-1}],"probe_sizes_reth_wei":["1"]}"#;
        assert!(serde_json::from_str::<ClDepthRequest>(pf_neg).is_err());
        let pf_lz = r#"{"exchange_rate_wad":"1","pools":[{"venue":"univ4_eth_reth_c1acf514","usable":false,"protocol_fee":"04097000"}],"probe_sizes_reth_wei":["1"]}"#;
        assert!(serde_json::from_str::<ClDepthRequest>(pf_lz).is_err());
    }

    #[test]
    fn univ4_protocol_fee_block_26701700_exact_zero_wei_evm_match_and_fail_closed() {
        // Real Ethereum Mainnet block 26,701,700 UniV4 c1acf514:
        // slot0.lpFee = 20,500, slot0.protocolFee = 4,097,000 = (1000 << 12) | 1000.
        assert_eq!(
            calculate_univ4_swap_fee(20_500, 4_097_000, true),
            Ok(21_480)
        );
        // Real Ethereum Mainnet block 26,701,700 UniV4 e8cd99d0:
        // slot0.lpFee = 500, slot0.protocolFee = 512,125 = (125 << 12) | 125.
        assert_eq!(calculate_univ4_swap_fee(500, 512_125, true), Ok(625));
        // Asymmetric packed protocol fee: zeroForOne = lower 12 bits, oneForZero = upper 12 bits.
        let asym = (750u32 << 12) | 250u32;
        assert_eq!(calculate_univ4_swap_fee(10_000, asym, true), Ok(10_248));
        assert_eq!(calculate_univ4_swap_fee(10_000, asym, false), Ok(10_743));
        // Zero protocol fee is a 100% backward-compatible no-op.
        assert_eq!(calculate_univ4_swap_fee(20_500, 0, true), Ok(20_500));
        assert_eq!(calculate_univ4_swap_fee(0, 0, false), Ok(0));
        assert_eq!(
            calculate_univ4_swap_fee(1_000_000, 4_097_000, true),
            Ok(1_000_000)
        );

        // Fail-closed bounds: directional proto fee > 1,000, > uint24, or lp_fee > 1,000,000.
        assert!(calculate_univ4_swap_fee(20_500, 1_001, true).is_err());
        assert!(calculate_univ4_swap_fee(20_500, 1_001 << 12, false).is_err());
        assert!(calculate_univ4_swap_fee(20_500, 0x0100_0000, true).is_err());
        assert!(calculate_univ4_swap_fee(1_000_001, 0, true).is_err());

        // Exact 0-wei match against real Ethereum Mainnet UniV4 EVM at block 26,701,700!
        let c1_pool = ClDepthPoolInput {
            venue: String::from("univ4_eth_reth_c1acf514"),
            usable: true,
            orientation: Some(String::from("eth_reth")),
            protocol: Some(String::from("univ4")),
            tick: Some(-1_369),
            tick_spacing: Some(205),
            liquidity: Some(3_644_117_579_514_972_831_030),
            sqrt_price_x96: Some(U256::from_u128(73_988_455_748_230_334_615_423_663_893)),
            fee_pips: Some(20_500),
            protocol_fee: Some(4_097_000),
            fixed_sqrt_ratio_x128: None,
            sqrt_ratio_raw: None,
            fee_u64: None,
            ekubo_state_word_hex: None,
            pool_id: None,
        };
        let quote = quote_pool_exact_out_eth_for_reth(
            &c1_pool,
            U256::from_u128(5_084_749_900_694_520_684),
            Some(U256::from_u128(1_178_421_092_960_049_621)),
        )
        .unwrap()
        .unwrap();
        assert!(quote.executable_in_active_tick);
        assert_eq!(
            quote.eth_in_wei,
            Some(U256::from_u128(5_967_336_322_398_841_549))
        );

        // Equivalent to passing pre-combined fee_pips=21480 with protocol_fee=None/Some(0).
        let precombined = ClDepthPoolInput {
            fee_pips: Some(21_480),
            protocol_fee: None,
            ..c1_pool.clone()
        };
        let q_pre = quote_pool_exact_out_eth_for_reth(
            &precombined,
            U256::from_u128(5_084_749_900_694_520_684),
            Some(U256::from_u128(1_178_421_092_960_049_621)),
        )
        .unwrap()
        .unwrap();
        assert_eq!(quote, q_pre);

        // Fail-closed on invalid directional protocol_fee > 1,000 in pool quote.
        let bad_proto = ClDepthPoolInput {
            protocol_fee: Some(1_001),
            ..c1_pool.clone()
        };
        assert!(
            quote_pool_exact_out_eth_for_reth(&bad_proto, U256::from_u64(1_000), None).is_err()
        );

        // Fail-closed if combined swap_fee reaches 1,000,000 (100% fee).
        let full_fee = ClDepthPoolInput {
            fee_pips: Some(999_999),
            protocol_fee: Some(4_097_000),
            ..c1_pool.clone()
        };
        assert!(quote_pool_exact_out_eth_for_reth(&full_fee, U256::from_u64(1_000), None).is_err());

        // UniV3 is unaffected by protocol_fee (v4 protocol fee formula only applies to Protocol::Univ4).
        let v3_no_pf = block_26694373_pools()[0].clone();
        let v3_with_pf = ClDepthPoolInput {
            protocol_fee: Some(4_097_000),
            ..v3_no_pf.clone()
        };
        assert_eq!(
            quote_pool_exact_out_eth_for_reth(&v3_no_pf, U256::from_u128(10u128.pow(16)), None)
                .unwrap(),
            quote_pool_exact_out_eth_for_reth(&v3_with_pf, U256::from_u128(10u128.pow(16)), None)
                .unwrap(),
        );
    }
}
