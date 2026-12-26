import ctypes
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from oasis_agent.errors import OasisError

LIB_ENV_VAR: Final[str] = "OASIS_CORE_LIB_PATH"
_REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[3]


class FastpathUnavailableError(OasisError):
    """Raised when the native oasis-core shared library cannot be found or loaded."""


class FastpathCallError(OasisError):
    """Raised when the native oasis-core FFI boundary returns an error or invalid payload."""


def _default_lib_filename() -> str:
    if sys.platform == "darwin":
        return "liboasis_core.dylib"
    if sys.platform == "win32":
        return "oasis_core.dll"
    return "liboasis_core.so"


def resolve_lib_path(explicit_path: Path | None = None) -> Path:
    """Resolve the oasis-core shared library path from argument, env, or cargo target dirs."""
    if explicit_path is not None:
        if not explicit_path.is_file():
            raise FastpathUnavailableError(f"native library not found at {explicit_path}")
        return explicit_path

    env_override = os.environ.get(LIB_ENV_VAR)
    if env_override:
        candidate = Path(env_override).expanduser()
        if not candidate.is_file():
            raise FastpathUnavailableError(f"{LIB_ENV_VAR} points to missing library: {candidate}")
        return candidate

    lib_name = _default_lib_filename()
    release_path = _REPO_ROOT / "crates" / "target" / "release" / lib_name
    if release_path.is_file():
        return release_path
    debug_path = _REPO_ROOT / "crates" / "target" / "debug" / lib_name
    if debug_path.is_file():
        return debug_path

    raise FastpathUnavailableError(
        f"native oasis-core library not built; expected {release_path} or {debug_path}"
    )


def require_int(value: int, name: str, *, non_negative: bool = False) -> int:
    """Validate that a value is a true Python int (never bool or float)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


_I64_MIN: Final[int] = -(1 << 63)
_U64_MAX: Final[int] = (1 << 64) - 1
_RETH_BURN_BOOL_KEYS: Final[frozenset[str]] = frozenset({"use_lower_bound"})
_RETH_BURN_REGIME_INT_STR_KEYS: Final[tuple[str, ...]] = (
    "recommended_inventory_reth_wei",
    "recommended_atomic_reth_wei",
    "gross_spread_wei",
    "atomic_gas_cost_wei",
    "inventory_gas_cost_wei",
    "gas_advantage_wei",
    "amortized_rebal_cost_wei",
    "net_carry_and_risk_wei",
    "atomic_max_bribe_wei",
    "inventory_max_bribe_wei",
    "bid_advantage_wei",
    "base_fee_flip_wei",
    "recommended_bribe_wei",
    "expected_net_profit_wei",
)
_RETH_BURN_DECISION_INT_STR_KEYS: Final[tuple[str, ...]] = (
    "inventory_ev_wei",
    "atomic_ev_wei",
    "inventory_net_wei",
    "atomic_net_wei",
    "revert_cost_wei",
    "opportunity_cost_wei",
    "recommended_inventory_reth_wei",
    "recommended_atomic_reth_wei",
    "recommended_bribe_wei",
    "expected_net_profit_wei",
)
_RETH_BURN_PPM_KEYS: Final[tuple[str, ...]] = (
    "inventory_win_ppm",
    "inventory_lower_ppm",
    "inventory_upper_ppm",
    "inventory_win_used_ppm",
    "atomic_win_ppm",
    "atomic_lower_ppm",
    "atomic_upper_ppm",
)
_RETH_BURN_STR_KEYS: Final[tuple[str, ...]] = (
    "mode",
    "regime_mode",
    "inventory_win_level",
    "atomic_win_level",
)
_CL_DEPTH_BOOL_KEYS: Final[frozenset[str]] = frozenset({"usable"})
_CL_DEPTH_QUOTE_INT_STR_KEYS: Final[tuple[str, ...]] = (
    "reth_out_wei",
    "liquidity",
    "max_in_tick_reth_wei",
    "marginal_effective_cost_wad",
)
_CL_DEPTH_QUOTE_OPT_INT_STR_KEYS: Final[tuple[str, ...]] = (
    "eth_in_no_fee_wei",
    "eth_in_wei",
    "effective_cost_wad",
    "sqrt_price_next",
)
_CL_DEPTH_QUOTE_INT_KEYS: Final[tuple[str, ...]] = (
    "tick",
    "tick_spacing",
    "active_tick_bound",
    "active_tick_fill_bps",
)
_CL_DEPTH_QUOTE_OPT_INT_KEYS: Final[tuple[str, ...]] = (
    "price_impact_bps",
    "spread_bps",
)
_CL_DEPTH_QUOTE_STR_KEYS: Final[tuple[str, ...]] = (
    "venue",
    "orientation",
    "protocol",
)
_CL_DEPTH_QUOTE_BOOL_KEYS: Final[tuple[str, ...]] = (
    "executable_in_active_tick",
    "crosses_active_tick",
)
_CL_SPLIT_PROTOCOLS: Final[frozenset[str]] = frozenset({"ekubo", "univ4", "univ3"})
_CL_SPLIT_LEG_INT_STR_KEYS: Final[tuple[str, ...]] = (
    "reth_out_wei",
    "eth_in_wei",
    "effective_cost_wad",
    "marginal_gas_wei",
)
_CL_SPLIT_PLAN_INT_STR_KEYS: Final[tuple[str, ...]] = (
    "total_reth_out_wei",
    "total_extra_gas_wei",
    "savings_vs_best_single_wei",
)
_CL_SPLIT_PLAN_OPT_INT_STR_KEYS: Final[tuple[str, ...]] = (
    "total_eth_in_wei",
    "total_all_in_cost_wei",
    "effective_cost_wad",
    "best_single_all_in_cost_wei",
)
_CL_SPLIT_PLAN_BOOL_KEYS: Final[tuple[str, ...]] = (
    "is_split",
    "feasible",
)
_CL_BITMAP_ORIENTATIONS: Final[frozenset[str]] = frozenset({"eth_reth", "reth_weth"})
_RETH_BLOCK_SCHEMA: Final[str] = "oasis.rust-reth-block-eval.v1"
_RETH_BLOCK_BOOL_KEYS: Final[frozenset[str]] = frozenset({"usable", "use_lower_bound"})
_RETH_BLOCK_BRIBE_SOURCES: Final[frozenset[str]] = frozenset({"static_share", "empirical_traces"})


def parse_int_str(value: object, name: str) -> int:
    """Parse an integer encoded strictly as a base-10 string in FFI responses."""
    if not isinstance(value, str):
        raise FastpathCallError(f"expected integer string for {name}, got {type(value).__name__}")
    try:
        return int(value, 10)
    except ValueError as exc:
        raise FastpathCallError(f"invalid integer string for {name}: {value!r}") from exc


def _sanitize_reth_burn_value(value: object, path: str, *, key_name: str | None = None) -> object:
    """Recursively validate strict non-float inputs and encode >u64/<i64 ints as base-10 strings."""
    if isinstance(value, float):
        raise TypeError(f"{path} contains float value; strict integers only")
    if isinstance(value, bool):
        if key_name in _RETH_BURN_BOOL_KEYS:
            return value
        raise TypeError(f"{path} must not be a boolean")
    if isinstance(value, int):
        if value < _I64_MIN or value > _U64_MAX:
            return str(value)
        return value
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        out: dict[str, object] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError(f"{path} keys must be strings")
            out[k] = _sanitize_reth_burn_value(v, f"{path}.{k}", key_name=k)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_reth_burn_value(item, f"{path}[{idx}]") for idx, item in enumerate(value)]
    raise TypeError(f"{path} has unsupported value type {type(value).__name__}")


def _parse_str_list(value: object, name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise FastpathCallError(f"expected list of strings for {name}")
    return list(value)


def _decode_reth_burn_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_evaluate_reth_burn_json` result payload."""
    if raw.get("execution_eligible") is not False or raw.get("release_permitted") is not False:
        raise FastpathCallError(
            "reth_burn FFI response violated fail-closed execution_eligible/release_permitted"
        )

    raw_regime = raw.get("regime")
    if not isinstance(raw_regime, Mapping):
        raise FastpathCallError("reth_burn FFI response missing regime object")
    regime_mode = raw_regime.get("mode")
    if not isinstance(regime_mode, str):
        raise FastpathCallError("reth_burn FFI response regime.mode must be a string")
    regime: dict[str, Any] = {
        "mode": regime_mode,
        "rejection_reasons": _parse_str_list(
            raw_regime.get("rejection_reasons"), "regime.rejection_reasons"
        ),
    }
    for key in _RETH_BURN_REGIME_INT_STR_KEYS:
        regime[key] = parse_int_str(raw_regime.get(key), f"regime.{key}")

    decoded: dict[str, Any] = {
        "regime": regime,
        "reasons": _parse_str_list(raw.get("reasons"), "reasons"),
        "execution_eligible": False,
        "release_permitted": False,
    }
    for key in _RETH_BURN_STR_KEYS:
        val = raw.get(key)
        if not isinstance(val, str):
            raise FastpathCallError(f"reth_burn FFI response {key} must be a string")
        decoded[key] = val
    for key in _RETH_BURN_DECISION_INT_STR_KEYS:
        decoded[key] = parse_int_str(raw.get(key), key)
    for key in _RETH_BURN_PPM_KEYS:
        ppm = raw.get(key)
        if isinstance(ppm, bool) or not isinstance(ppm, int) or ppm < 0:
            raise FastpathCallError(f"reth_burn FFI response {key} must be a non-negative int")
        decoded[key] = ppm

    raw_bribe_override = raw.get("bribe_override_wei")
    decoded["bribe_override_wei"] = (
        None
        if raw_bribe_override is None
        else parse_int_str(raw_bribe_override, "bribe_override_wei")
    )
    return decoded


def _sanitize_cl_depth_value(value: object, path: str, *, key_name: str | None = None) -> object:
    """Recursively validate strict non-float CL depth inputs and encode large ints as strings."""
    if isinstance(value, float):
        raise TypeError(f"{path} contains float value; strict integers only")
    if isinstance(value, bool):
        if key_name in _CL_DEPTH_BOOL_KEYS:
            return value
        raise TypeError(f"{path} must not be a boolean")
    if isinstance(value, int):
        if value < _I64_MIN or value > _U64_MAX:
            return str(value)
        return value
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        out: dict[str, object] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError(f"{path} keys must be strings")
            out[k] = _sanitize_cl_depth_value(v, f"{path}.{k}", key_name=k)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_cl_depth_value(item, f"{path}[{idx}]") for idx, item in enumerate(value)]
    raise TypeError(f"{path} has unsupported value type {type(value).__name__}")


def _require_strict_int_field(
    raw: Mapping[str, Any],
    key: str,
    prefix: str,
    *,
    non_negative: bool = False,
) -> int:
    val = raw.get(key)
    if isinstance(val, bool) or not isinstance(val, int):
        raise FastpathCallError(f"cl_depth FFI response {prefix}.{key} must be an int")
    if non_negative and val < 0:
        raise FastpathCallError(f"cl_depth FFI response {prefix}.{key} must be non-negative")
    return val


def _require_strict_bool_field(raw: Mapping[str, Any], key: str, prefix: str) -> bool:
    val = raw.get(key)
    if not isinstance(val, bool):
        raise FastpathCallError(f"cl_depth FFI response {prefix}.{key} must be a bool")
    return val


def _decode_cl_depth_quote(raw: object, prefix: str) -> dict[str, Any]:
    """Decode and strictly validate one `ClDepthQuote` payload from Rust FFI."""
    if not isinstance(raw, Mapping):
        raise FastpathCallError(f"cl_depth FFI response {prefix} must be a JSON object")
    if raw.get("execution_eligible") is not False or raw.get("release_permitted") is not False:
        raise FastpathCallError(f"cl_depth FFI response {prefix} violated fail-closed safety flags")

    decoded: dict[str, Any] = {
        "execution_eligible": False,
        "release_permitted": False,
    }
    for key in _CL_DEPTH_QUOTE_STR_KEYS:
        val = raw.get(key)
        if not isinstance(val, str) or not val:
            raise FastpathCallError(
                f"cl_depth FFI response {prefix}.{key} must be a non-empty string"
            )
        decoded[key] = val
    for key in _CL_DEPTH_QUOTE_INT_STR_KEYS:
        decoded[key] = parse_int_str(raw.get(key), f"{prefix}.{key}")
    for key in _CL_DEPTH_QUOTE_OPT_INT_STR_KEYS:
        opt_val = raw.get(key)
        decoded[key] = None if opt_val is None else parse_int_str(opt_val, f"{prefix}.{key}")
    for key in _CL_DEPTH_QUOTE_INT_KEYS:
        decoded[key] = _require_strict_int_field(
            raw, key, prefix, non_negative=(key in {"tick_spacing", "active_tick_fill_bps"})
        )
    for key in _CL_DEPTH_QUOTE_OPT_INT_KEYS:
        opt_int = raw.get(key)
        if opt_int is None:
            decoded[key] = None
        else:
            decoded[key] = _require_strict_int_field(
                raw, key, prefix, non_negative=(key == "price_impact_bps")
            )
    for key in _CL_DEPTH_QUOTE_BOOL_KEYS:
        decoded[key] = _require_strict_bool_field(raw, key, prefix)
    return decoded


def _decode_cl_depth_selection(raw: object, idx: int) -> dict[str, Any]:
    """Decode and strictly validate one `VenueSelectionForSize` entry from Rust FFI."""
    prefix = f"ladder[{idx}]"
    if not isinstance(raw, Mapping):
        raise FastpathCallError(f"cl_depth FFI response {prefix} must be a JSON object")
    if raw.get("execution_eligible") is not False or raw.get("release_permitted") is not False:
        raise FastpathCallError(f"cl_depth FFI response {prefix} violated fail-closed safety flags")

    selected_venue = raw.get("selected_venue")
    if selected_venue is not None and not isinstance(selected_venue, str):
        raise FastpathCallError(
            f"cl_depth FFI response {prefix}.selected_venue must be str or null"
        )
    marginal_best_venue = raw.get("marginal_best_venue")
    if marginal_best_venue is not None and not isinstance(marginal_best_venue, str):
        raise FastpathCallError(
            f"cl_depth FFI response {prefix}.marginal_best_venue must be str or null"
        )

    raw_eff = raw.get("effective_cost_wad")
    raw_marg_eff = raw.get("marginal_best_effective_cost_wad")
    raw_spread = raw.get("spread_bps")
    raw_selected_quote = raw.get("selected_quote")
    raw_quotes = raw.get("quotes")
    if not isinstance(raw_quotes, list):
        raise FastpathCallError(f"cl_depth FFI response {prefix}.quotes must be a list")

    return {
        "reth_out_wei": parse_int_str(raw.get("reth_out_wei"), f"{prefix}.reth_out_wei"),
        "exchange_rate_wad": parse_int_str(
            raw.get("exchange_rate_wad"), f"{prefix}.exchange_rate_wad"
        ),
        "selected_venue": selected_venue,
        "effective_cost_wad": (
            None if raw_eff is None else parse_int_str(raw_eff, f"{prefix}.effective_cost_wad")
        ),
        "spread_bps": (
            None if raw_spread is None else _require_strict_int_field(raw, "spread_bps", prefix)
        ),
        "liquidity": parse_int_str(raw.get("liquidity"), f"{prefix}.liquidity"),
        "all_venues_cross_tick": _require_strict_bool_field(raw, "all_venues_cross_tick", prefix),
        "executable_venues_count": _require_strict_int_field(
            raw, "executable_venues_count", prefix, non_negative=True
        ),
        "usable_venues_count": _require_strict_int_field(
            raw, "usable_venues_count", prefix, non_negative=True
        ),
        "marginal_best_venue": marginal_best_venue,
        "marginal_best_effective_cost_wad": (
            None
            if raw_marg_eff is None
            else parse_int_str(raw_marg_eff, f"{prefix}.marginal_best_effective_cost_wad")
        ),
        "depth_overrode_marginal": _require_strict_bool_field(
            raw, "depth_overrode_marginal", prefix
        ),
        "selected_quote": (
            None
            if raw_selected_quote is None
            else _decode_cl_depth_quote(raw_selected_quote, f"{prefix}.selected_quote")
        ),
        "quotes": [
            _decode_cl_depth_quote(quote, f"{prefix}.quotes[{q_idx}]")
            for q_idx, quote in enumerate(raw_quotes)
        ],
        "execution_eligible": False,
        "release_permitted": False,
    }


def _decode_cl_depth_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_evaluate_cl_depth_json` result payload."""
    if raw.get("execution_eligible") is not False or raw.get("release_permitted") is not False:
        raise FastpathCallError(
            "cl_depth FFI response violated fail-closed execution_eligible/release_permitted"
        )
    raw_ladder = raw.get("ladder")
    if not isinstance(raw_ladder, list):
        raise FastpathCallError("cl_depth FFI response missing ladder list")
    return {
        "exchange_rate_wad": parse_int_str(raw.get("exchange_rate_wad"), "exchange_rate_wad"),
        "ladder": [_decode_cl_depth_selection(entry, idx) for idx, entry in enumerate(raw_ladder)],
        "execution_eligible": False,
        "release_permitted": False,
    }


def _decode_cl_split_leg(raw: object, prefix: str) -> dict[str, Any]:
    """Decode and strictly validate one `VenueSplitLeg` payload from Rust FFI."""
    if not isinstance(raw, Mapping):
        raise FastpathCallError(f"cl_split FFI response {prefix} must be a JSON object")

    venue = raw.get("venue")
    if not isinstance(venue, str) or not venue:
        raise FastpathCallError(f"cl_split FFI response {prefix}.venue must be a non-empty string")
    protocol = raw.get("protocol")
    if not isinstance(protocol, str) or protocol not in _CL_SPLIT_PROTOCOLS:
        raise FastpathCallError(
            f"cl_split FFI response {prefix}.protocol must be ekubo, univ4, or univ3"
        )

    decoded: dict[str, Any] = {
        "venue": venue,
        "protocol": protocol,
        "ticks_crossed": _require_strict_int_field(raw, "ticks_crossed", prefix, non_negative=True),
    }
    for key in _CL_SPLIT_LEG_INT_STR_KEYS:
        decoded[key] = parse_int_str(raw.get(key), f"{prefix}.{key}")
    return decoded


def _decode_cl_split_plan(raw: object, idx: int) -> dict[str, Any]:
    """Decode and strictly validate one `MultiVenueSplitPlan` entry from Rust FFI."""
    prefix = f"ladder[{idx}]"
    if not isinstance(raw, Mapping):
        raise FastpathCallError(f"cl_split FFI response {prefix} must be a JSON object")
    if raw.get("execution_eligible") is not False or raw.get("release_permitted") is not False:
        raise FastpathCallError(f"cl_split FFI response {prefix} violated fail-closed safety flags")

    best_single_venue = raw.get("best_single_venue")
    if best_single_venue is not None and (
        not isinstance(best_single_venue, str) or not best_single_venue
    ):
        raise FastpathCallError(
            f"cl_split FFI response {prefix}.best_single_venue must be a non-empty string or null"
        )

    raw_legs = raw.get("legs")
    if not isinstance(raw_legs, list):
        raise FastpathCallError(f"cl_split FFI response {prefix}.legs must be a list")

    raw_spread = raw.get("spread_bps")
    decoded: dict[str, Any] = {
        "spread_bps": (
            None if raw_spread is None else _require_strict_int_field(raw, "spread_bps", prefix)
        ),
        "legs": [
            _decode_cl_split_leg(leg, f"{prefix}.legs[{leg_idx}]")
            for leg_idx, leg in enumerate(raw_legs)
        ],
        "best_single_venue": best_single_venue,
        "reasons": _parse_str_list(raw.get("reasons"), f"{prefix}.reasons"),
        "execution_eligible": False,
        "release_permitted": False,
    }
    for key in _CL_SPLIT_PLAN_INT_STR_KEYS:
        decoded[key] = parse_int_str(raw.get(key), f"{prefix}.{key}")
    for key in _CL_SPLIT_PLAN_OPT_INT_STR_KEYS:
        opt_val = raw.get(key)
        decoded[key] = None if opt_val is None else parse_int_str(opt_val, f"{prefix}.{key}")
    for key in _CL_SPLIT_PLAN_BOOL_KEYS:
        decoded[key] = _require_strict_bool_field(raw, key, prefix)
    return decoded


def _decode_cl_split_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_optimize_cl_split_json` result payload."""
    if raw.get("execution_eligible") is not False or raw.get("release_permitted") is not False:
        raise FastpathCallError(
            "cl_split FFI response violated fail-closed execution_eligible/release_permitted"
        )
    raw_ladder = raw.get("ladder")
    if not isinstance(raw_ladder, list):
        raise FastpathCallError("cl_split FFI response missing ladder list")
    return {
        "exchange_rate_wad": parse_int_str(raw.get("exchange_rate_wad"), "exchange_rate_wad"),
        "base_fee_wei": parse_int_str(raw.get("base_fee_wei"), "base_fee_wei"),
        "ladder": [_decode_cl_split_plan(entry, idx) for idx, entry in enumerate(raw_ladder)],
        "execution_eligible": False,
        "release_permitted": False,
    }


def _sanitize_cl_bitmap_value(value: object, path: str) -> object:
    """Recursively validate strict non-float, non-bool bitmap inputs and stringify large ints."""
    if isinstance(value, float):
        raise TypeError(f"{path} contains float value; strict integers only")
    if isinstance(value, bool):
        raise TypeError(f"{path} must not be a boolean")
    if isinstance(value, int):
        if value < _I64_MIN or value > _U64_MAX:
            return str(value)
        return value
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        out: dict[str, object] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError(f"{path} keys must be strings")
            out[k] = _sanitize_cl_bitmap_value(v, f"{path}.{k}")
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_cl_bitmap_value(item, f"{path}[{idx}]") for idx, item in enumerate(value)]
    raise TypeError(f"{path} has unsupported value type {type(value).__name__}")


def _decode_cl_bitmap_venue_result(raw: object, idx: int) -> dict[str, Any]:
    """Decode and strictly validate one `VenueBitmapScanResult` entry from Rust FFI."""
    prefix = f"results[{idx}]"
    if not isinstance(raw, Mapping):
        raise FastpathCallError(f"cl_bitmap FFI response {prefix} must be a JSON object")
    if raw.get("execution_eligible") is not False or raw.get("release_permitted") is not False:
        raise FastpathCallError(
            f"cl_bitmap FFI response {prefix} violated fail-closed safety flags"
        )

    venue = raw.get("venue")
    if not isinstance(venue, str) or not venue:
        raise FastpathCallError(f"cl_bitmap FFI response {prefix}.venue must be a non-empty string")
    orientation = raw.get("orientation")
    if not isinstance(orientation, str) or orientation not in _CL_BITMAP_ORIENTATIONS:
        raise FastpathCallError(
            f"cl_bitmap FFI response {prefix}.orientation must be eth_reth or reth_weth"
        )

    raw_ticks = raw.get("initialized_ticks")
    if not isinstance(raw_ticks, list):
        raise FastpathCallError(f"cl_bitmap FFI response {prefix}.initialized_ticks must be a list")
    initialized_ticks: list[int] = []
    for tick_idx, tick_val in enumerate(raw_ticks):
        if isinstance(tick_val, bool) or not isinstance(tick_val, int):
            raise FastpathCallError(
                f"cl_bitmap FFI response {prefix}.initialized_ticks[{tick_idx}] must be an int"
            )
        initialized_ticks.append(tick_val)

    raw_end = raw.get("window_end_tick")
    window_end_tick = (
        None if raw_end is None else _require_strict_int_field(raw, "window_end_tick", prefix)
    )

    raw_liq_path = raw.get("liquidity_path")
    liquidity_path: list[int] | None
    if raw_liq_path is None:
        liquidity_path = None
    elif isinstance(raw_liq_path, list):
        liquidity_path = [
            parse_int_str(item, f"{prefix}.liquidity_path[{liq_idx}]")
            for liq_idx, item in enumerate(raw_liq_path)
        ]
    else:
        raise FastpathCallError(
            f"cl_bitmap FFI response {prefix}.liquidity_path must be a list or null"
        )

    raw_cliff = raw.get("liquidity_cliff_tick")
    liquidity_cliff_tick = (
        None
        if raw_cliff is None
        else _require_strict_int_field(raw, "liquidity_cliff_tick", prefix)
    )

    return {
        "venue": venue,
        "orientation": orientation,
        "tick": _require_strict_int_field(raw, "tick", prefix),
        "tick_spacing": _require_strict_int_field(raw, "tick_spacing", prefix, non_negative=True),
        "start_word_pos": _require_strict_int_field(raw, "start_word_pos", prefix),
        "start_bit_pos": _require_strict_int_field(raw, "start_bit_pos", prefix, non_negative=True),
        "words_scanned": _require_strict_int_field(raw, "words_scanned", prefix, non_negative=True),
        "total_initialized_ticks_in_window": _require_strict_int_field(
            raw, "total_initialized_ticks_in_window", prefix, non_negative=True
        ),
        "initialized_ticks": initialized_ticks,
        "window_start_tick": _require_strict_int_field(raw, "window_start_tick", prefix),
        "window_end_tick": window_end_tick,
        "liquidity_path": liquidity_path,
        "liquidity_cliff_tick": liquidity_cliff_tick,
        "execution_eligible": False,
        "release_permitted": False,
    }


def _decode_cl_bitmap_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_scan_tick_bitmaps_json` result payload."""
    if raw.get("execution_eligible") is not False or raw.get("release_permitted") is not False:
        raise FastpathCallError(
            "cl_bitmap FFI response violated fail-closed execution_eligible/release_permitted"
        )
    raw_results = raw.get("results")
    if not isinstance(raw_results, list):
        raise FastpathCallError("cl_bitmap FFI response missing results list")
    return {
        "results": [
            _decode_cl_bitmap_venue_result(entry, idx) for idx, entry in enumerate(raw_results)
        ],
        "execution_eligible": False,
        "release_permitted": False,
    }


def _sanitize_reth_block_value(value: object, path: str, *, key_name: str | None = None) -> object:
    """Recursively validate strict non-float unified block inputs and stringify large ints."""
    if isinstance(value, float):
        raise TypeError(f"{path} contains float value; strict integers only")
    if isinstance(value, bool):
        if key_name in _RETH_BLOCK_BOOL_KEYS:
            return value
        raise TypeError(f"{path} must not be a boolean")
    if isinstance(value, int):
        if value < _I64_MIN or value > _U64_MAX:
            return str(value)
        return value
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        out: dict[str, object] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError(f"{path} keys must be strings")
            out[k] = _sanitize_reth_block_value(v, f"{path}.{k}", key_name=k)
        return out
    if isinstance(value, (list, tuple)):
        return [
            _sanitize_reth_block_value(item, f"{path}[{idx}]") for idx, item in enumerate(value)
        ]
    raise TypeError(f"{path} has unsupported value type {type(value).__name__}")


def _decode_reth_block_decision(raw: object, prefix: str) -> dict[str, Any]:
    """Decode and strictly validate one `RethBlockBurnDecision` from Rust FFI."""
    if not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_block FFI response {prefix} must be a JSON object")
    decoded = _decode_reth_burn_result(raw)
    bribe_source = raw.get("bribe_source")
    if not isinstance(bribe_source, str) or bribe_source not in _RETH_BLOCK_BRIBE_SOURCES:
        raise FastpathCallError(
            f"reth_block FFI response {prefix}.bribe_source must be "
            "static_share or empirical_traces"
        )
    raw_emp_inv = raw.get("empirical_inventory_bribe_wei")
    raw_emp_atm = raw.get("empirical_atomic_bribe_wei")
    decoded["bribe_source"] = bribe_source
    decoded["empirical_inventory_bribe_wei"] = (
        None
        if raw_emp_inv is None
        else parse_int_str(raw_emp_inv, f"{prefix}.empirical_inventory_bribe_wei")
    )
    decoded["empirical_atomic_bribe_wei"] = (
        None
        if raw_emp_atm is None
        else parse_int_str(raw_emp_atm, f"{prefix}.empirical_atomic_bribe_wei")
    )
    return decoded


def _decode_reth_block_size_decision(raw: object, idx: int) -> dict[str, Any]:
    """Decode and strictly validate one `RethBlockSizeDecision` entry from Rust FFI."""
    prefix = f"size_decisions[{idx}]"
    if not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_block FFI response {prefix} must be a JSON object")

    raw_atomic_gas = raw.get("atomic_gas")
    atomic_gas = (
        None
        if raw_atomic_gas is None
        else _require_strict_int_field(raw, "atomic_gas", prefix, non_negative=True)
    )
    raw_dex_rate = raw.get("dex_rate_wad")
    dex_rate_wad = (
        None if raw_dex_rate is None else parse_int_str(raw_dex_rate, f"{prefix}.dex_rate_wad")
    )
    raw_spread = raw.get("spread_bps")
    spread_bps = (
        None if raw_spread is None else _require_strict_int_field(raw, "spread_bps", prefix)
    )
    raw_decision = raw.get("decision")
    decision = (
        None
        if raw_decision is None
        else _decode_reth_block_decision(raw_decision, f"{prefix}.decision")
    )

    return {
        "reth_out_wei": parse_int_str(raw.get("reth_out_wei"), f"{prefix}.reth_out_wei"),
        "feasible": _require_strict_bool_field(raw, "feasible", prefix),
        "leg_count": _require_strict_int_field(raw, "leg_count", prefix, non_negative=True),
        "atomic_gas": atomic_gas,
        "dex_rate_wad": dex_rate_wad,
        "spread_bps": spread_bps,
        "selected_ev_wei": parse_int_str(raw.get("selected_ev_wei"), f"{prefix}.selected_ev_wei"),
        "decision": decision,
    }


def _decode_reth_block_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_evaluate_reth_block_json` result payload."""
    if raw.get("execution_eligible") is not False or raw.get("release_permitted") is not False:
        raise FastpathCallError(
            "reth_block FFI response violated fail-closed execution_eligible/release_permitted"
        )
    if raw.get("schema") != _RETH_BLOCK_SCHEMA:
        raise FastpathCallError(
            f"reth_block FFI response schema must be {_RETH_BLOCK_SCHEMA!r}, "
            f"got {raw.get('schema')!r}"
        )

    raw_bitmap = raw.get("bitmap_scan")
    bitmap_scan: dict[str, Any] | None
    if raw_bitmap is None:
        bitmap_scan = None
    elif isinstance(raw_bitmap, Mapping):
        bitmap_scan = _decode_cl_bitmap_result(raw_bitmap)
    else:
        raise FastpathCallError("reth_block FFI response bitmap_scan must be an object or null")

    raw_ladder = raw.get("ladder")
    if not isinstance(raw_ladder, Mapping):
        raise FastpathCallError("reth_block FFI response missing ladder object")
    ladder = _decode_cl_split_result(raw_ladder)

    raw_size_decisions = raw.get("size_decisions")
    if not isinstance(raw_size_decisions, list):
        raise FastpathCallError("reth_block FFI response missing size_decisions list")
    size_decisions = [
        _decode_reth_block_size_decision(entry, idx) for idx, entry in enumerate(raw_size_decisions)
    ]

    raw_best_size = raw.get("best_size_reth_wei")
    best_size_reth_wei = (
        None if raw_best_size is None else parse_int_str(raw_best_size, "best_size_reth_wei")
    )
    best_mode = raw.get("best_mode")
    if not isinstance(best_mode, str) or not best_mode:
        raise FastpathCallError("reth_block FFI response best_mode must be a non-empty string")

    return {
        "schema": _RETH_BLOCK_SCHEMA,
        "block_number": _require_strict_int_field(raw, "block_number", "root", non_negative=True),
        "base_fee_wei": parse_int_str(raw.get("base_fee_wei"), "base_fee_wei"),
        "protocol_rate_wad": parse_int_str(raw.get("protocol_rate_wad"), "protocol_rate_wad"),
        "bitmap_scan": bitmap_scan,
        "ladder": ladder,
        "size_decisions": size_decisions,
        "best_size_reth_wei": best_size_reth_wei,
        "best_mode": best_mode,
        "best_ev_wei": parse_int_str(raw.get("best_ev_wei"), "best_ev_wei"),
        "execution_eligible": False,
        "release_permitted": False,
    }


class FastpathBridge:
    """Thread-safe ctypes JSON FFI bridge to the Rust `oasis_core` shared library."""

    def __init__(self, lib_path: Path | None = None) -> None:
        self._lib_path = resolve_lib_path(lib_path)
        try:
            cdll = ctypes.CDLL(str(self._lib_path))
        except OSError as exc:
            raise FastpathUnavailableError(
                f"failed to load native library {self._lib_path}: {exc}"
            ) from exc

        try:
            eval_fn = cdll.oasis_core_eval_json
            free_fn = cdll.oasis_core_free_str
        except AttributeError as exc:
            raise FastpathUnavailableError(
                f"native library {self._lib_path} is missing expected FFI exports: {exc}"
            ) from exc

        eval_fn.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
        eval_fn.restype = ctypes.c_void_p
        free_fn.argtypes = [ctypes.c_void_p]
        free_fn.restype = None

        eval_reth_burn_fn = getattr(cdll, "oasis_evaluate_reth_burn_json", None)
        if eval_reth_burn_fn is not None:
            eval_reth_burn_fn.argtypes = [ctypes.c_char_p]
            eval_reth_burn_fn.restype = ctypes.c_void_p

        eval_cl_depth_fn = getattr(cdll, "oasis_evaluate_cl_depth_json", None)
        if eval_cl_depth_fn is not None:
            eval_cl_depth_fn.argtypes = [ctypes.c_char_p]
            eval_cl_depth_fn.restype = ctypes.c_void_p

        optimize_cl_split_fn = getattr(cdll, "oasis_optimize_cl_split_json", None)
        if optimize_cl_split_fn is not None:
            optimize_cl_split_fn.argtypes = [ctypes.c_char_p]
            optimize_cl_split_fn.restype = ctypes.c_void_p

        optimize_cl_split_ladder_fn = getattr(cdll, "oasis_optimize_cl_split_ladder_json", None)
        if optimize_cl_split_ladder_fn is not None:
            optimize_cl_split_ladder_fn.argtypes = [ctypes.c_char_p]
            optimize_cl_split_ladder_fn.restype = ctypes.c_void_p

        scan_tick_bitmaps_fn = getattr(cdll, "oasis_scan_tick_bitmaps_json", None)
        if scan_tick_bitmaps_fn is not None:
            scan_tick_bitmaps_fn.argtypes = [ctypes.c_char_p]
            scan_tick_bitmaps_fn.restype = ctypes.c_void_p

        eval_reth_block_fn = getattr(cdll, "oasis_evaluate_reth_block_json", None)
        if eval_reth_block_fn is not None:
            eval_reth_block_fn.argtypes = [ctypes.c_char_p]
            eval_reth_block_fn.restype = ctypes.c_void_p

        self._cdll = cdll
        self._eval_fn = eval_fn
        self._free_fn = free_fn
        self._eval_reth_burn_fn = eval_reth_burn_fn
        self._eval_cl_depth_fn = eval_cl_depth_fn
        self._optimize_cl_split_fn = optimize_cl_split_fn
        self._optimize_cl_split_ladder_fn = optimize_cl_split_ladder_fn
        self._scan_tick_bitmaps_fn = scan_tick_bitmaps_fn
        self._eval_reth_block_fn = eval_reth_block_fn
        self._v4_bitmap_steps_confirmed = False
        self._legacy_bitmap_steps_confirmed = False

    @property
    def lib_path(self) -> Path:
        return self._lib_path

    def require_v4_bitmap_steps(self) -> None:
        if not self._v4_bitmap_steps_confirmed:
            caps = self.eval_json({"cmd": "graph_session_capabilities"}).get("capabilities")
            if not isinstance(caps, list) or "v4_bitmap_steps" not in caps:
                raise FastpathCallError("native graph lacks V4 bitmap-step support")
            self._v4_bitmap_steps_confirmed = True

    def require_legacy_bitmap_steps(self) -> None:
        if not self._legacy_bitmap_steps_confirmed:
            caps = self.eval_json({"cmd": "graph_session_capabilities"}).get("capabilities")
            if not isinstance(caps, list) or "legacy_bitmap_steps" not in caps:
                raise FastpathCallError("native graph lacks legacy bitmap-step support")
            self._legacy_bitmap_steps_confirmed = True

    def eval_json(self, command: Mapping[str, object]) -> dict[str, Any]:
        """Send one JSON command to `oasis_core_eval_json` and unwrap the response."""
        try:
            payload = json.dumps(command, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid FFI request payload: {exc}") from exc

        ptr: int | None = self._eval_fn(payload, len(payload))
        if not ptr:
            raise FastpathCallError("oasis_core_eval_json returned null pointer")

        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError("oasis_core_eval_json returned empty C string")

        try:
            decoded: object = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FastpathCallError(f"invalid JSON from oasis_core_eval_json: {exc}") from exc

        if not isinstance(decoded, dict):
            raise FastpathCallError("FFI response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", "unknown fastpath error")))

        result = decoded.get("result")
        if not isinstance(result, dict):
            raise FastpathCallError("FFI response result must be a JSON object")
        return result

    def ping(self) -> dict[str, str]:
        result = self.eval_json({"cmd": "ping"})
        return {str(k): str(v) for k, v in result.items()}

    def sqrt_price_at_tick(self, tick: int) -> int:
        checked_tick = require_int(tick, "tick")
        result = self.eval_json({"cmd": "sqrt_price_at_tick", "tick": checked_tick})
        return parse_int_str(result.get("sqrt_price_x96"), "sqrt_price_x96")

    def amount_deltas(
        self,
        sqrt_price_a_x96: int,
        sqrt_price_b_x96: int,
        liquidity: int,
        *,
        round_up: bool,
    ) -> tuple[int, int]:
        a = require_int(sqrt_price_a_x96, "sqrt_price_a_x96", non_negative=True)
        b = require_int(sqrt_price_b_x96, "sqrt_price_b_x96", non_negative=True)
        liq = require_int(liquidity, "liquidity", non_negative=True)
        if not isinstance(round_up, bool):
            raise TypeError("round_up must be a boolean")
        result = self.eval_json(
            {
                "cmd": "amount_deltas",
                "sqrt_price_a_x96": str(a),
                "sqrt_price_b_x96": str(b),
                "liquidity": str(liq),
                "round_up": round_up,
            }
        )
        return (
            parse_int_str(result.get("amount0"), "amount0"),
            parse_int_str(result.get("amount1"), "amount1"),
        )

    def amount0_delta(
        self,
        sqrt_price_a_x96: int,
        sqrt_price_b_x96: int,
        liquidity: int,
        *,
        round_up: bool,
    ) -> int:
        amount0, _ = self.amount_deltas(
            sqrt_price_a_x96,
            sqrt_price_b_x96,
            liquidity,
            round_up=round_up,
        )
        return amount0

    def amount1_delta(
        self,
        sqrt_price_a_x96: int,
        sqrt_price_b_x96: int,
        liquidity: int,
        *,
        round_up: bool,
    ) -> int:
        _, amount1 = self.amount_deltas(
            sqrt_price_a_x96,
            sqrt_price_b_x96,
            liquidity,
            round_up=round_up,
        )
        return amount1

    def amounts_for_liquidity(
        self,
        sqrt_price_x96: int,
        sqrt_price_lower_x96: int,
        sqrt_price_upper_x96: int,
        liquidity: int,
        *,
        round_up: bool = False,
    ) -> tuple[int, int]:
        p = require_int(sqrt_price_x96, "sqrt_price_x96", non_negative=True)
        lo = require_int(sqrt_price_lower_x96, "sqrt_price_lower_x96", non_negative=True)
        hi = require_int(sqrt_price_upper_x96, "sqrt_price_upper_x96", non_negative=True)
        liq = require_int(liquidity, "liquidity", non_negative=True)
        if not isinstance(round_up, bool):
            raise TypeError("round_up must be a boolean")
        result = self.eval_json(
            {
                "cmd": "amounts_for_liquidity",
                "sqrt_price_x96": str(p),
                "sqrt_price_lower_x96": str(lo),
                "sqrt_price_upper_x96": str(hi),
                "liquidity": str(liq),
                "round_up": round_up,
            }
        )
        return (
            parse_int_str(result.get("amount0"), "amount0"),
            parse_int_str(result.get("amount1"), "amount1"),
        )

    def read_aleph_bbo(
        self,
        path: Path,
        num_symbols: int,
        symbol_id: int,
        exchange_id: int,
    ) -> dict[str, Any]:
        return self.eval_json(
            {
                "cmd": "read_aleph_bbo",
                "path": str(path),
                "num_symbols": require_int(num_symbols, "num_symbols", non_negative=True),
                "symbol_id": require_int(symbol_id, "symbol_id", non_negative=True),
                "exchange_id": require_int(exchange_id, "exchange_id", non_negative=True),
            }
        )

    def write_synthetic_aleph_shm(
        self,
        path: Path,
        num_symbols: int,
        updates: Sequence[Mapping[str, object]],
    ) -> int:
        result = self.eval_json(
            {
                "cmd": "write_synthetic_aleph_shm",
                "path": str(path),
                "num_symbols": require_int(num_symbols, "num_symbols", non_negative=True),
                "updates": list(updates),
            }
        )
        written = result.get("written")
        if isinstance(written, bool) or not isinstance(written, int):
            raise FastpathCallError("invalid written count from write_synthetic_aleph_shm")
        return written

    def audit_ring_init(self, path: Path) -> dict[str, Any]:
        return self.eval_json({"cmd": "audit_ring_init", "path": str(path)})

    def evaluate_reth_burn(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate an rETH burn regime + EV request via `oasis_evaluate_reth_burn_json`."""
        if self._eval_reth_burn_fn is None:
            raise FastpathCallError(
                f"native library {self._lib_path} lacks oasis_evaluate_reth_burn_json export"
            )
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping")

        sanitized = _sanitize_reth_burn_value(payload, "payload")
        try:
            encoded = json.dumps(sanitized, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid rETH burn FFI request payload: {exc}") from exc
        if b"\x00" in encoded:
            raise FastpathCallError("rETH burn FFI request payload contains interior NUL byte")

        ptr: int | None = self._eval_reth_burn_fn(encoded)
        if not ptr:
            raise FastpathCallError("oasis_evaluate_reth_burn_json returned null pointer")

        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError("oasis_evaluate_reth_burn_json returned empty C string")

        try:
            decoded: object = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FastpathCallError(
                f"invalid JSON from oasis_evaluate_reth_burn_json: {exc}"
            ) from exc

        if not isinstance(decoded, dict):
            raise FastpathCallError("rETH burn FFI response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", "unknown rETH burn fastpath error")))

        result = decoded.get("result")
        if not isinstance(result, dict):
            raise FastpathCallError("rETH burn FFI response result must be a JSON object")
        return _decode_reth_burn_result(result)

    def evaluate_cl_depth(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate a CL depth & venue size-ladder request via `oasis_evaluate_cl_depth_json`."""
        if self._eval_cl_depth_fn is None:
            raise FastpathCallError(
                f"native library {self._lib_path} lacks oasis_evaluate_cl_depth_json export"
            )
        if not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_cl_depth_value(request, "request")
        try:
            encoded = json.dumps(sanitized, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid CL depth FFI request payload: {exc}") from exc
        if b"\x00" in encoded:
            raise FastpathCallError("CL depth FFI request payload contains interior NUL byte")

        ptr: int | None = self._eval_cl_depth_fn(encoded)
        if not ptr:
            raise FastpathCallError("oasis_evaluate_cl_depth_json returned null pointer")

        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError("oasis_evaluate_cl_depth_json returned empty C string")

        try:
            decoded: object = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FastpathCallError(
                f"invalid JSON from oasis_evaluate_cl_depth_json: {exc}"
            ) from exc

        if not isinstance(decoded, dict):
            raise FastpathCallError("CL depth FFI response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", "unknown CL depth fastpath error")))

        result = decoded.get("result")
        if not isinstance(result, dict):
            raise FastpathCallError("CL depth FFI response result must be a JSON object")
        return _decode_cl_depth_result(result)

    def optimize_cl_split(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate a multi-tick CL gas-aware split ladder via `oasis_optimize_cl_split_json`."""
        if self._optimize_cl_split_fn is None:
            raise FastpathCallError(
                f"native library {self._lib_path} lacks oasis_optimize_cl_split_json export"
            )
        if not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_cl_depth_value(request, "request")
        try:
            encoded = json.dumps(sanitized, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid CL split FFI request payload: {exc}") from exc
        if b"\x00" in encoded:
            raise FastpathCallError("CL split FFI request payload contains interior NUL byte")

        ptr: int | None = self._optimize_cl_split_fn(encoded)
        if not ptr:
            raise FastpathCallError("oasis_optimize_cl_split_json returned null pointer")

        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError("oasis_optimize_cl_split_json returned empty C string")

        try:
            decoded: object = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FastpathCallError(
                f"invalid JSON from oasis_optimize_cl_split_json: {exc}"
            ) from exc

        if not isinstance(decoded, dict):
            raise FastpathCallError("CL split FFI response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", "unknown CL split fastpath error")))

        result = decoded.get("result")
        if not isinstance(result, dict):
            raise FastpathCallError("CL split FFI response result must be a JSON object")
        return _decode_cl_split_result(result)

    def _call_json_c_abi(self, fn: Any, symbol: str, encoded: bytes) -> dict[str, Any]:
        """Invoke a single-arg C-string JSON FFI export, freeing the returned pointer safely."""
        if b"\x00" in encoded:
            raise FastpathCallError(f"{symbol} request payload contains interior NUL byte")

        ptr: int | None = fn(encoded)
        if not ptr:
            raise FastpathCallError(f"{symbol} returned null pointer")

        try:
            raw_bytes = ctypes.cast(ptr, ctypes.c_char_p).value
        finally:
            self._free_fn(ptr)

        if raw_bytes is None:
            raise FastpathCallError(f"{symbol} returned empty C string")

        try:
            decoded: object = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FastpathCallError(f"invalid JSON from {symbol}: {exc}") from exc

        if not isinstance(decoded, dict):
            raise FastpathCallError(f"{symbol} response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", f"unknown {symbol} error")))

        result = decoded.get("result")
        if not isinstance(result, dict):
            raise FastpathCallError(f"{symbol} response result must be a JSON object")
        return result

    def optimize_cl_split_ladder(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Solve a batched multi-size CL split ladder in ONE C-ABI call via Rust."""
        symbol = "oasis_optimize_cl_split_ladder_json"
        if self._optimize_cl_split_ladder_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_cl_depth_value(request, "request")
        try:
            encoded = json.dumps(sanitized, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid CL split ladder FFI request payload: {exc}") from exc

        result = self._call_json_c_abi(self._optimize_cl_split_ladder_fn, symbol, encoded)
        return _decode_cl_split_result(result)

    def scan_tick_bitmaps(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Scan Uniswap v3/v4 tickBitmap words into exact aligned ticks via Rust."""
        symbol = "oasis_scan_tick_bitmaps_json"
        if self._scan_tick_bitmaps_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_cl_bitmap_value(request, "request")
        try:
            encoded = json.dumps(sanitized, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid tick bitmap FFI request payload: {exc}") from exc

        result = self._call_json_c_abi(self._scan_tick_bitmaps_fn, symbol, encoded)
        return _decode_cl_bitmap_result(result)

    def evaluate_reth_block(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate full-block bitmap scan + split ladder + per-size EV in ONE C-ABI call."""
        symbol = "oasis_evaluate_reth_block_json"
        if self._eval_reth_block_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_reth_block_value(request, "request")
        try:
            encoded = json.dumps(sanitized, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid rETH block FFI request payload: {exc}") from exc

        result = self._call_json_c_abi(self._eval_reth_block_fn, symbol, encoded)
        return _decode_reth_block_result(result)
