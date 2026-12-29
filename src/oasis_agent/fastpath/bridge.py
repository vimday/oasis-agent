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
_WSTETH_TWO_HOP_SCHEMA: Final[str] = "oasis.rust-wsteth-two-hop-eval.v1"
_WSTETH_TWO_HOP_BOOL_KEYS: Final[frozenset[str]] = frozenset({"usable", "initialized"})
_WSTETH_TWO_HOP_ETH_UNIT: Final[str] = "ETH_wei"
_WSTETH_TWO_HOP_WSTETH_UNIT: Final[str] = "wstETH_wei"
_WSTETH_TWO_HOP_RETH_UNIT: Final[str] = "rETH_wei"
_WSTETH_TWO_HOP_ISOLATION_KEYS: Final[tuple[str, ...]] = (
    "counts_toward_direct_5bps_gate",
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
)
_WSTETH_TWO_HOP_FAILED_LEGS: Final[frozenset[str]] = frozenset({"leg1", "leg2"})
_WSTETH_TWO_HOP_LEG1_KEYS: Final[frozenset[str]] = frozenset(
    {
        "pool_id",
        "venue",
        "protocol",
        "input_unit",
        "output_unit",
        "wsteth_out_wei",
        "eth_in_wei",
        "fee_u64",
        "ticks_crossed",
        "segments_used",
        "final_tick",
        "final_sqrt_price",
        "status",
        *_WSTETH_TWO_HOP_ISOLATION_KEYS,
    }
)
_WSTETH_TWO_HOP_LEG2_KEYS: Final[frozenset[str]] = frozenset(
    {
        "pool_id",
        "venue",
        "protocol",
        "input_unit",
        "output_unit",
        "reth_out_wei",
        "wsteth_in_wei",
        "swap_fee_pips",
        "ticks_crossed",
        "segments_used",
        "final_tick",
        "final_sqrt_price",
        "status",
        *_WSTETH_TWO_HOP_ISOLATION_KEYS,
    }
)
_WSTETH_TWO_HOP_POOL_QUOTE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "eth_in_unit",
        "wsteth_intermediate_unit",
        "reth_out_unit",
        "leg1_pool_id",
        "leg1_venue",
        "leg2_pool_id",
        "leg2_venue",
        "reth_out_wei",
        "wsteth_intermediate_wei",
        "eth_in_wei",
        "effective_eth_per_reth_wad",
        "leg1_ticks_crossed",
        "leg2_ticks_crossed",
        "total_ticks_crossed",
        "leg1",
        "leg2",
        "exchange_rate_wad",
        "eth_redeemed_wei",
        "gross_spread_wei",
        "gross_spread_bps",
        "gas_used",
        "base_fee_wei",
        "gas_cost_wei",
        "net_before_bribe_wei",
        "gas_share_of_gross_bps",
        "status",
        "failed_leg",
        *_WSTETH_TWO_HOP_ISOLATION_KEYS,
    }
)
_WSTETH_TWO_HOP_BREAKEVEN_KEYS: Final[frozenset[str]] = frozenset(
    {
        "eth_in_unit",
        "reth_out_unit",
        "reth_out_wei",
        "eth_in_wei",
        "gross_spread_wei",
        "base_fee_wei",
        "atomic_gas_used",
        "competitor_gas_used",
        "atomic_gas_cost_wei",
        "competitor_gas_cost_wei",
        "gas_savings_wei",
        "atomic_net_before_bribe_wei",
        "competitor_net_before_bribe_wei",
        "atomic_breakeven_spread_bps",
        "competitor_breakeven_spread_bps",
        "atomic_profitable",
        "competitor_profitable",
        *_WSTETH_TWO_HOP_ISOLATION_KEYS,
    }
)
_WSTETH_TWO_HOP_SELECTION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "eth_in_unit",
        "wsteth_intermediate_unit",
        "reth_out_unit",
        "reth_out_wei",
        "selected_v4_pool_id",
        "selected_v4_venue",
        "eth_in_wei",
        "wsteth_intermediate_wei",
        "selected_quote",
        "pool_quotes",
        "gas_breakeven",
        "quoted_pool_count",
        "evaluated_pool_count",
        "status",
        *_WSTETH_TWO_HOP_ISOLATION_KEYS,
    }
)
_WSTETH_TWO_HOP_RESPONSE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "eth_in_unit",
        "wsteth_intermediate_unit",
        "reth_out_unit",
        "leg1_pool_id",
        "leg2_pool_ids",
        "max_ticks",
        "results",
        *_WSTETH_TWO_HOP_ISOLATION_KEYS,
    }
)
_EMPTY_BOOL_KEYS: Final[frozenset[str]] = frozenset()
_COMPACT_JSON_ENCODER: Final[json.JSONEncoder] = json.JSONEncoder(
    separators=(",", ":"), allow_nan=False
)
_SANITIZE_FALLBACK: Final[object] = object()


def parse_int_str(value: object, name: str) -> int:
    """Parse an integer encoded strictly as a base-10 string in FFI responses."""
    if type(value) is not str and not isinstance(value, str):
        raise FastpathCallError(f"expected integer string for {name}, got {type(value).__name__}")
    try:
        return int(value, 10)
    except ValueError as exc:
        raise FastpathCallError(f"invalid integer string for {name}: {value!r}") from exc


def _sanitize_value_slow(
    value: object,
    path: str,
    bool_keys: frozenset[str],
    *,
    key_name: str | None = None,
) -> object:
    """Reference path-tracking sanitizer preserving exact fail-closed TypeError diagnostics."""
    if isinstance(value, float):
        raise TypeError(f"{path} contains float value; strict integers only")
    if isinstance(value, bool):
        if key_name in bool_keys:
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
            out[k] = _sanitize_value_slow(v, f"{path}.{k}", bool_keys, key_name=k)
        return out
    if isinstance(value, (list, tuple)):
        return [
            _sanitize_value_slow(item, f"{path}[{idx}]", bool_keys)
            for idx, item in enumerate(value)
        ]
    raise TypeError(f"{path} has unsupported value type {type(value).__name__}")


def _sanitize_fast(
    value: object,
    bool_keys: frozenset[str],
    *,
    key_name: str | None = None,
) -> object:
    """Zero-fstring, copy-on-write strict sanitizer using exact pointer type checks.

    Returns `_SANITIZE_FALLBACK` on any non-standard type, float, disallowed bool, or non-str
    dict key so the caller immediately delegates to `_sanitize_value_slow` with full path context.
    """
    t = type(value)
    if t is int:
        int_val: Any = value
        return str(int_val) if (int_val > _U64_MAX or int_val < _I64_MIN) else int_val
    if t is str or value is None:
        return value
    if t is dict:
        dict_val: Any = value
        out_dict: dict[str, object] | None = None
        for k, v in dict_val.items():
            if type(k) is not str:
                return _SANITIZE_FALLBACK
            vt = type(v)
            if vt is int:
                if v > _U64_MAX or v < _I64_MIN:
                    if out_dict is None:
                        out_dict = dict(dict_val)
                    out_dict[k] = str(v)
            elif vt is str or v is None:
                continue
            elif vt is bool:
                if k not in bool_keys:
                    return _SANITIZE_FALLBACK
            elif vt is dict or vt is list or vt is tuple:
                sv = _sanitize_fast(v, bool_keys)
                if sv is _SANITIZE_FALLBACK:
                    return _SANITIZE_FALLBACK
                if sv is not v:
                    if out_dict is None:
                        out_dict = dict(dict_val)
                    out_dict[k] = sv
            else:
                return _SANITIZE_FALLBACK
        return dict_val if out_dict is None else out_dict
    if t is list or t is tuple:
        seq_val: Any = value
        out_list: list[object] | None = None
        for idx, item in enumerate(seq_val):
            it = type(item)
            if it is int:
                if item > _U64_MAX or item < _I64_MIN:
                    if out_list is None:
                        out_list = list(seq_val)
                    out_list[idx] = str(item)
            elif it is str or item is None:
                continue
            elif it is dict or it is list or it is tuple:
                si = _sanitize_fast(item, bool_keys)
                if si is _SANITIZE_FALLBACK:
                    return _SANITIZE_FALLBACK
                if si is not item:
                    if out_list is None:
                        out_list = list(seq_val)
                    out_list[idx] = si
            else:
                return _SANITIZE_FALLBACK
        return seq_val if out_list is None else out_list
    if t is bool:
        return value if key_name in bool_keys else _SANITIZE_FALLBACK
    return _SANITIZE_FALLBACK


def _sanitize_strict(
    value: object,
    path: str,
    bool_keys: frozenset[str],
    *,
    key_name: str | None = None,
) -> object:
    res = _sanitize_fast(value, bool_keys, key_name=key_name)
    if res is _SANITIZE_FALLBACK:
        return _sanitize_value_slow(value, path, bool_keys, key_name=key_name)
    return res


def _sanitize_reth_burn_value(value: object, path: str, *, key_name: str | None = None) -> object:
    """Recursively validate strict non-float inputs and encode >u64/<i64 ints as base-10 strings."""
    return _sanitize_strict(value, path, _RETH_BURN_BOOL_KEYS, key_name=key_name)


def _parse_str_list(value: object, name: str) -> list[str]:
    if type(value) is not list and not isinstance(value, list):
        raise FastpathCallError(f"expected list of strings for {name}")
    for item in value:
        if type(item) is not str and not isinstance(item, str):
            raise FastpathCallError(f"expected list of strings for {name}")
    return list(value)


def _decode_reth_burn_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_evaluate_reth_burn_json` result payload."""
    raw_get = raw.get
    if raw_get("execution_eligible") is not False or raw_get("release_permitted") is not False:
        raise FastpathCallError(
            "reth_burn FFI response violated fail-closed execution_eligible/release_permitted"
        )

    raw_regime = raw_get("regime")
    if type(raw_regime) is not dict and not isinstance(raw_regime, Mapping):
        raise FastpathCallError("reth_burn FFI response missing regime object")
    reg_get = raw_regime.get
    regime_mode = reg_get("mode")
    if type(regime_mode) is not str and not isinstance(regime_mode, str):
        raise FastpathCallError("reth_burn FFI response regime.mode must be a string")
    regime: dict[str, Any] = {
        "mode": regime_mode,
        "rejection_reasons": _parse_str_list(
            reg_get("rejection_reasons"), "regime.rejection_reasons"
        ),
    }
    for key in _RETH_BURN_REGIME_INT_STR_KEYS:
        val = reg_get(key)
        if type(val) is str:
            try:
                regime[key] = int(val, 10)
            except ValueError as exc:
                raise FastpathCallError(
                    f"invalid integer string for regime.{key}: {val!r}"
                ) from exc
        else:
            regime[key] = parse_int_str(val, f"regime.{key}")

    decoded: dict[str, Any] = {
        "regime": regime,
        "reasons": _parse_str_list(raw_get("reasons"), "reasons"),
        "execution_eligible": False,
        "release_permitted": False,
    }
    for key in _RETH_BURN_STR_KEYS:
        val = raw_get(key)
        if type(val) is not str and not isinstance(val, str):
            raise FastpathCallError(f"reth_burn FFI response {key} must be a string")
        decoded[key] = val
    for key in _RETH_BURN_DECISION_INT_STR_KEYS:
        val = raw_get(key)
        if type(val) is str:
            try:
                decoded[key] = int(val, 10)
            except ValueError as exc:
                raise FastpathCallError(f"invalid integer string for {key}: {val!r}") from exc
        else:
            decoded[key] = parse_int_str(val, key)
    for key in _RETH_BURN_PPM_KEYS:
        ppm = raw_get(key)
        if type(ppm) is int:
            if ppm < 0:
                raise FastpathCallError(f"reth_burn FFI response {key} must be a non-negative int")
        elif isinstance(ppm, bool) or not isinstance(ppm, int) or ppm < 0:
            raise FastpathCallError(f"reth_burn FFI response {key} must be a non-negative int")
        decoded[key] = ppm

    raw_bribe_override = raw_get("bribe_override_wei")
    decoded["bribe_override_wei"] = (
        None
        if raw_bribe_override is None
        else parse_int_str(raw_bribe_override, "bribe_override_wei")
    )
    return decoded


def _sanitize_cl_depth_value(value: object, path: str, *, key_name: str | None = None) -> object:
    """Recursively validate strict non-float CL depth inputs and encode large ints as strings."""
    return _sanitize_strict(value, path, _CL_DEPTH_BOOL_KEYS, key_name=key_name)


def _require_strict_int_field(
    raw: Mapping[str, Any],
    key: str,
    prefix: str,
    *,
    non_negative: bool = False,
) -> int:
    val = raw.get(key)
    if type(val) is not int and (isinstance(val, bool) or not isinstance(val, int)):
        raise FastpathCallError(f"cl_depth FFI response {prefix}.{key} must be an int")
    if non_negative and val < 0:
        raise FastpathCallError(f"cl_depth FFI response {prefix}.{key} must be non-negative")
    return val


def _require_strict_bool_field(raw: Mapping[str, Any], key: str, prefix: str) -> bool:
    val = raw.get(key)
    if type(val) is not bool:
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
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"cl_split FFI response {prefix} must be a JSON object")
    raw_get = raw.get

    venue = raw_get("venue")
    if (type(venue) is not str and not isinstance(venue, str)) or not venue:
        raise FastpathCallError(f"cl_split FFI response {prefix}.venue must be a non-empty string")
    protocol = raw_get("protocol")
    if (
        type(protocol) is not str and not isinstance(protocol, str)
    ) or protocol not in _CL_SPLIT_PROTOCOLS:
        raise FastpathCallError(
            f"cl_split FFI response {prefix}.protocol must be ekubo, univ4, or univ3"
        )

    decoded: dict[str, Any] = {
        "venue": venue,
        "protocol": protocol,
        "ticks_crossed": _require_strict_int_field(raw, "ticks_crossed", prefix, non_negative=True),
    }
    for key in _CL_SPLIT_LEG_INT_STR_KEYS:
        val = raw_get(key)
        if type(val) is str:
            try:
                decoded[key] = int(val, 10)
            except ValueError as exc:
                raise FastpathCallError(
                    f"invalid integer string for {prefix}.{key}: {val!r}"
                ) from exc
        else:
            decoded[key] = parse_int_str(val, f"{prefix}.{key}")
    return decoded


def _decode_cl_split_plan(raw: object, idx: int) -> dict[str, Any]:
    """Decode and strictly validate one `MultiVenueSplitPlan` entry from Rust FFI."""
    prefix = f"ladder[{idx}]"
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"cl_split FFI response {prefix} must be a JSON object")
    raw_get = raw.get
    if raw_get("execution_eligible") is not False or raw_get("release_permitted") is not False:
        raise FastpathCallError(f"cl_split FFI response {prefix} violated fail-closed safety flags")

    best_single_venue = raw_get("best_single_venue")
    if best_single_venue is not None and (
        (type(best_single_venue) is not str and not isinstance(best_single_venue, str))
        or not best_single_venue
    ):
        raise FastpathCallError(
            f"cl_split FFI response {prefix}.best_single_venue must be a non-empty string or null"
        )

    raw_legs = raw_get("legs")
    if type(raw_legs) is not list and not isinstance(raw_legs, list):
        raise FastpathCallError(f"cl_split FFI response {prefix}.legs must be a list")

    raw_spread = raw_get("spread_bps")
    decoded: dict[str, Any] = {
        "spread_bps": (
            None if raw_spread is None else _require_strict_int_field(raw, "spread_bps", prefix)
        ),
        "legs": [
            _decode_cl_split_leg(leg, f"{prefix}.legs[{leg_idx}]")
            for leg_idx, leg in enumerate(raw_legs)
        ],
        "best_single_venue": best_single_venue,
        "reasons": _parse_str_list(raw_get("reasons"), f"{prefix}.reasons"),
        "execution_eligible": False,
        "release_permitted": False,
    }
    for key in _CL_SPLIT_PLAN_INT_STR_KEYS:
        val = raw_get(key)
        if type(val) is str:
            try:
                decoded[key] = int(val, 10)
            except ValueError as exc:
                raise FastpathCallError(
                    f"invalid integer string for {prefix}.{key}: {val!r}"
                ) from exc
        else:
            decoded[key] = parse_int_str(val, f"{prefix}.{key}")
    for key in _CL_SPLIT_PLAN_OPT_INT_STR_KEYS:
        opt_val = raw_get(key)
        if opt_val is None:
            decoded[key] = None
        elif type(opt_val) is str:
            try:
                decoded[key] = int(opt_val, 10)
            except ValueError as exc:
                raise FastpathCallError(
                    f"invalid integer string for {prefix}.{key}: {opt_val!r}"
                ) from exc
        else:
            decoded[key] = parse_int_str(opt_val, f"{prefix}.{key}")
    for key in _CL_SPLIT_PLAN_BOOL_KEYS:
        decoded[key] = _require_strict_bool_field(raw, key, prefix)
    return decoded


def _decode_cl_split_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_optimize_cl_split_json` result payload."""
    raw_get = raw.get
    if raw_get("execution_eligible") is not False or raw_get("release_permitted") is not False:
        raise FastpathCallError(
            "cl_split FFI response violated fail-closed execution_eligible/release_permitted"
        )
    raw_ladder = raw_get("ladder")
    if type(raw_ladder) is not list and not isinstance(raw_ladder, list):
        raise FastpathCallError("cl_split FFI response missing ladder list")
    return {
        "exchange_rate_wad": parse_int_str(raw_get("exchange_rate_wad"), "exchange_rate_wad"),
        "base_fee_wei": parse_int_str(raw_get("base_fee_wei"), "base_fee_wei"),
        "ladder": [_decode_cl_split_plan(entry, idx) for idx, entry in enumerate(raw_ladder)],
        "execution_eligible": False,
        "release_permitted": False,
    }


def _sanitize_cl_bitmap_value(value: object, path: str) -> object:
    """Recursively validate strict non-float, non-bool bitmap inputs and stringify large ints."""
    return _sanitize_strict(value, path, _EMPTY_BOOL_KEYS)


def _decode_cl_bitmap_venue_result(raw: object, idx: int) -> dict[str, Any]:
    """Decode and strictly validate one `VenueBitmapScanResult` entry from Rust FFI."""
    prefix = f"results[{idx}]"
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"cl_bitmap FFI response {prefix} must be a JSON object")
    raw_get = raw.get
    if raw_get("execution_eligible") is not False or raw_get("release_permitted") is not False:
        raise FastpathCallError(
            f"cl_bitmap FFI response {prefix} violated fail-closed safety flags"
        )

    venue = raw_get("venue")
    if (type(venue) is not str and not isinstance(venue, str)) or not venue:
        raise FastpathCallError(f"cl_bitmap FFI response {prefix}.venue must be a non-empty string")
    orientation = raw_get("orientation")
    if (
        type(orientation) is not str and not isinstance(orientation, str)
    ) or orientation not in _CL_BITMAP_ORIENTATIONS:
        raise FastpathCallError(
            f"cl_bitmap FFI response {prefix}.orientation must be eth_reth or reth_weth"
        )

    raw_ticks = raw_get("initialized_ticks")
    if type(raw_ticks) is not list and not isinstance(raw_ticks, list):
        raise FastpathCallError(f"cl_bitmap FFI response {prefix}.initialized_ticks must be a list")
    initialized_ticks: list[int] = []
    for tick_idx, tick_val in enumerate(raw_ticks):
        if type(tick_val) is not int and (
            isinstance(tick_val, bool) or not isinstance(tick_val, int)
        ):
            raise FastpathCallError(
                f"cl_bitmap FFI response {prefix}.initialized_ticks[{tick_idx}] must be an int"
            )
        initialized_ticks.append(tick_val)

    raw_end = raw_get("window_end_tick")
    window_end_tick = (
        None if raw_end is None else _require_strict_int_field(raw, "window_end_tick", prefix)
    )

    raw_liq_path = raw_get("liquidity_path")
    liquidity_path: list[int] | None
    if raw_liq_path is None:
        liquidity_path = None
    elif type(raw_liq_path) is list or isinstance(raw_liq_path, list):
        liquidity_path = [
            parse_int_str(item, f"{prefix}.liquidity_path[{liq_idx}]")
            for liq_idx, item in enumerate(raw_liq_path)
        ]
    else:
        raise FastpathCallError(
            f"cl_bitmap FFI response {prefix}.liquidity_path must be a list or null"
        )

    raw_cliff = raw_get("liquidity_cliff_tick")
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
    raw_get = raw.get
    if raw_get("execution_eligible") is not False or raw_get("release_permitted") is not False:
        raise FastpathCallError(
            "cl_bitmap FFI response violated fail-closed execution_eligible/release_permitted"
        )
    raw_results = raw_get("results")
    if type(raw_results) is not list and not isinstance(raw_results, list):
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
    return _sanitize_strict(value, path, _RETH_BLOCK_BOOL_KEYS, key_name=key_name)


def _decode_reth_block_decision(raw: object, prefix: str) -> dict[str, Any]:
    """Decode and strictly validate one `RethBlockBurnDecision` from Rust FFI."""
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_block FFI response {prefix} must be a JSON object")
    decoded = _decode_reth_burn_result(raw)
    raw_get = raw.get
    bribe_source = raw_get("bribe_source")
    if (
        type(bribe_source) is not str and not isinstance(bribe_source, str)
    ) or bribe_source not in _RETH_BLOCK_BRIBE_SOURCES:
        raise FastpathCallError(
            f"reth_block FFI response {prefix}.bribe_source must be "
            "static_share or empirical_traces"
        )
    raw_emp_inv = raw_get("empirical_inventory_bribe_wei")
    raw_emp_atm = raw_get("empirical_atomic_bribe_wei")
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
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"reth_block FFI response {prefix} must be a JSON object")
    raw_get = raw.get

    raw_atomic_gas = raw_get("atomic_gas")
    atomic_gas = (
        None
        if raw_atomic_gas is None
        else _require_strict_int_field(raw, "atomic_gas", prefix, non_negative=True)
    )
    raw_dex_rate = raw_get("dex_rate_wad")
    dex_rate_wad = (
        None if raw_dex_rate is None else parse_int_str(raw_dex_rate, f"{prefix}.dex_rate_wad")
    )
    raw_spread = raw_get("spread_bps")
    spread_bps = (
        None if raw_spread is None else _require_strict_int_field(raw, "spread_bps", prefix)
    )
    raw_decision = raw_get("decision")
    decision = (
        None
        if raw_decision is None
        else _decode_reth_block_decision(raw_decision, f"{prefix}.decision")
    )

    return {
        "reth_out_wei": parse_int_str(raw_get("reth_out_wei"), f"{prefix}.reth_out_wei"),
        "feasible": _require_strict_bool_field(raw, "feasible", prefix),
        "leg_count": _require_strict_int_field(raw, "leg_count", prefix, non_negative=True),
        "atomic_gas": atomic_gas,
        "dex_rate_wad": dex_rate_wad,
        "spread_bps": spread_bps,
        "selected_ev_wei": parse_int_str(raw_get("selected_ev_wei"), f"{prefix}.selected_ev_wei"),
        "decision": decision,
    }


def _decode_reth_block_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_evaluate_reth_block_json` result payload."""
    raw_get = raw.get
    if raw_get("execution_eligible") is not False or raw_get("release_permitted") is not False:
        raise FastpathCallError(
            "reth_block FFI response violated fail-closed execution_eligible/release_permitted"
        )
    if raw_get("schema") != _RETH_BLOCK_SCHEMA:
        raise FastpathCallError(
            f"reth_block FFI response schema must be {_RETH_BLOCK_SCHEMA!r}, "
            f"got {raw_get('schema')!r}"
        )

    raw_bitmap = raw_get("bitmap_scan")
    bitmap_scan: dict[str, Any] | None
    if raw_bitmap is None:
        bitmap_scan = None
    elif type(raw_bitmap) is dict or isinstance(raw_bitmap, Mapping):
        bitmap_scan = _decode_cl_bitmap_result(raw_bitmap)
    else:
        raise FastpathCallError("reth_block FFI response bitmap_scan must be an object or null")

    raw_ladder = raw_get("ladder")
    if type(raw_ladder) is not dict and not isinstance(raw_ladder, Mapping):
        raise FastpathCallError("reth_block FFI response missing ladder object")
    ladder = _decode_cl_split_result(raw_ladder)

    raw_size_decisions = raw_get("size_decisions")
    if type(raw_size_decisions) is not list and not isinstance(raw_size_decisions, list):
        raise FastpathCallError("reth_block FFI response missing size_decisions list")
    size_decisions = [
        _decode_reth_block_size_decision(entry, idx) for idx, entry in enumerate(raw_size_decisions)
    ]

    raw_best_size = raw_get("best_size_reth_wei")
    best_size_reth_wei = (
        None if raw_best_size is None else parse_int_str(raw_best_size, "best_size_reth_wei")
    )
    best_mode = raw_get("best_mode")
    if (type(best_mode) is not str and not isinstance(best_mode, str)) or not best_mode:
        raise FastpathCallError("reth_block FFI response best_mode must be a non-empty string")

    return {
        "schema": _RETH_BLOCK_SCHEMA,
        "block_number": _require_strict_int_field(raw, "block_number", "root", non_negative=True),
        "base_fee_wei": parse_int_str(raw_get("base_fee_wei"), "base_fee_wei"),
        "protocol_rate_wad": parse_int_str(raw_get("protocol_rate_wad"), "protocol_rate_wad"),
        "bitmap_scan": bitmap_scan,
        "ladder": ladder,
        "size_decisions": size_decisions,
        "best_size_reth_wei": best_size_reth_wei,
        "best_mode": best_mode,
        "best_ev_wei": parse_int_str(raw_get("best_ev_wei"), "best_ev_wei"),
        "execution_eligible": False,
        "release_permitted": False,
    }


def _sanitize_wsteth_two_hop_value(
    value: object, path: str, *, key_name: str | None = None
) -> object:
    """Validate strict non-float wstETH 2-hop inputs and stringify large ints."""
    return _sanitize_strict(value, path, _WSTETH_TWO_HOP_BOOL_KEYS, key_name=key_name)


def _parse_canonical_dec_str(value: object, name: str, *, non_negative: bool = False) -> int:
    if type(value) is not str:
        raise FastpathCallError(f"expected integer string for {name}, got {type(value).__name__}")
    if not value:
        raise FastpathCallError(f"empty integer string for {name}")
    first = value[0]
    if first == "-":
        digits = value[1:]
        if non_negative or not digits or digits == "0" or (len(digits) > 1 and digits[0] == "0"):
            raise FastpathCallError(f"invalid integer string for {name}: {value!r}")
        if not digits.isascii() or not digits.isdigit():
            raise FastpathCallError(f"invalid integer string for {name}: {value!r}")
        return int(value, 10)
    if (len(value) > 1 and first == "0") or not value.isascii() or not value.isdigit():
        raise FastpathCallError(f"invalid integer string for {name}: {value!r}")
    return int(value, 10)


def _require_wsteth_exact_keys(
    raw: Mapping[str, Any], expected: frozenset[str], prefix: str
) -> None:
    if len(raw) != len(expected) or not expected.issuperset(raw):
        keys = frozenset(raw.keys())
        extra = sorted(keys - expected)
        missing = sorted(expected - keys)
        raise FastpathCallError(
            f"wsteth_two_hop FFI response {prefix} key mismatch: "
            f"missing={missing!r} extra={extra!r}"
        )


def _require_wsteth_isolation_flags(raw: Mapping[str, Any], prefix: str) -> None:
    if (
        raw.get("counts_toward_direct_5bps_gate") is False
        and raw.get("execution_eligible") is False
        and raw.get("release_permitted") is False
        and raw.get("promotion_evaluated") is False
    ):
        return
    for flag in _WSTETH_TWO_HOP_ISOLATION_KEYS:
        if raw.get(flag) is not False:
            raise FastpathCallError(
                f"wsteth_two_hop FFI response {prefix} violated fail-closed {flag}"
            )


def _require_wsteth_nonempty_str(raw: Mapping[str, Any], key: str, prefix: str) -> str:
    val = raw.get(key)
    if type(val) is not str or not val:
        raise FastpathCallError(
            f"wsteth_two_hop FFI response {prefix}.{key} must be a non-empty string"
        )
    return val


def _require_wsteth_unit(raw: Mapping[str, Any], key: str, expected: str, prefix: str) -> str:
    val = raw.get(key)
    if val != expected:
        raise FastpathCallError(
            f"wsteth_two_hop FFI response {prefix}.{key} must be {expected!r}, got {val!r}"
        )
    return expected


def _require_wsteth_int(
    raw: Mapping[str, Any],
    key: str,
    prefix: str,
    *,
    non_negative: bool = False,
) -> int:
    val = raw.get(key)
    if type(val) is not int:
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix}.{key} must be a strict int")
    if non_negative and val < 0:
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix}.{key} must be non-negative")
    return val


def _decode_wsteth_leg1(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix} must be a JSON object")
    _require_wsteth_exact_keys(raw, _WSTETH_TWO_HOP_LEG1_KEYS, prefix)
    _require_wsteth_isolation_flags(raw, prefix)
    if raw.get("protocol") != "ekubo":
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix}.protocol must be 'ekubo'")
    raw_eth_in = raw.get("eth_in_wei")
    raw_final_tick = raw.get("final_tick")
    raw_final_sqrt = raw.get("final_sqrt_price")
    return {
        "pool_id": _require_wsteth_nonempty_str(raw, "pool_id", prefix),
        "venue": _require_wsteth_nonempty_str(raw, "venue", prefix),
        "protocol": "ekubo",
        "input_unit": _require_wsteth_unit(raw, "input_unit", _WSTETH_TWO_HOP_ETH_UNIT, prefix),
        "output_unit": _require_wsteth_unit(
            raw, "output_unit", _WSTETH_TWO_HOP_WSTETH_UNIT, prefix
        ),
        "wsteth_out_wei": _parse_canonical_dec_str(
            raw.get("wsteth_out_wei"), f"{prefix}.wsteth_out_wei", non_negative=True
        ),
        "eth_in_wei": (
            None
            if raw_eth_in is None
            else _parse_canonical_dec_str(raw_eth_in, f"{prefix}.eth_in_wei", non_negative=True)
        ),
        "fee_u64": _require_wsteth_int(raw, "fee_u64", prefix, non_negative=True),
        "ticks_crossed": _require_wsteth_int(raw, "ticks_crossed", prefix, non_negative=True),
        "segments_used": _require_wsteth_int(raw, "segments_used", prefix, non_negative=True),
        "final_tick": (
            None if raw_final_tick is None else _require_wsteth_int(raw, "final_tick", prefix)
        ),
        "final_sqrt_price": (
            None
            if raw_final_sqrt is None
            else _parse_canonical_dec_str(
                raw_final_sqrt, f"{prefix}.final_sqrt_price", non_negative=True
            )
        ),
        "status": _require_wsteth_nonempty_str(raw, "status", prefix),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _decode_wsteth_leg2(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix} must be a JSON object")
    _require_wsteth_exact_keys(raw, _WSTETH_TWO_HOP_LEG2_KEYS, prefix)
    _require_wsteth_isolation_flags(raw, prefix)
    if raw.get("protocol") != "univ4":
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix}.protocol must be 'univ4'")
    raw_wsteth_in = raw.get("wsteth_in_wei")
    raw_swap_fee = raw.get("swap_fee_pips")
    raw_final_tick = raw.get("final_tick")
    raw_final_sqrt = raw.get("final_sqrt_price")
    return {
        "pool_id": _require_wsteth_nonempty_str(raw, "pool_id", prefix),
        "venue": _require_wsteth_nonempty_str(raw, "venue", prefix),
        "protocol": "univ4",
        "input_unit": _require_wsteth_unit(raw, "input_unit", _WSTETH_TWO_HOP_WSTETH_UNIT, prefix),
        "output_unit": _require_wsteth_unit(raw, "output_unit", _WSTETH_TWO_HOP_RETH_UNIT, prefix),
        "reth_out_wei": _parse_canonical_dec_str(
            raw.get("reth_out_wei"), f"{prefix}.reth_out_wei", non_negative=True
        ),
        "wsteth_in_wei": (
            None
            if raw_wsteth_in is None
            else _parse_canonical_dec_str(
                raw_wsteth_in, f"{prefix}.wsteth_in_wei", non_negative=True
            )
        ),
        "swap_fee_pips": (
            None
            if raw_swap_fee is None
            else _require_wsteth_int(raw, "swap_fee_pips", prefix, non_negative=True)
        ),
        "ticks_crossed": _require_wsteth_int(raw, "ticks_crossed", prefix, non_negative=True),
        "segments_used": _require_wsteth_int(raw, "segments_used", prefix, non_negative=True),
        "final_tick": (
            None if raw_final_tick is None else _require_wsteth_int(raw, "final_tick", prefix)
        ),
        "final_sqrt_price": (
            None
            if raw_final_sqrt is None
            else _parse_canonical_dec_str(
                raw_final_sqrt, f"{prefix}.final_sqrt_price", non_negative=True
            )
        ),
        "status": _require_wsteth_nonempty_str(raw, "status", prefix),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _decode_wsteth_pool_quote(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix} must be a JSON object")
    _require_wsteth_exact_keys(raw, _WSTETH_TWO_HOP_POOL_QUOTE_KEYS, prefix)
    _require_wsteth_isolation_flags(raw, prefix)

    raw_leg1 = raw.get("leg1")
    raw_leg2 = raw.get("leg2")
    raw_failed_leg = raw.get("failed_leg")
    if raw_failed_leg is not None and (
        type(raw_failed_leg) is not str or raw_failed_leg not in _WSTETH_TWO_HOP_FAILED_LEGS
    ):
        raise FastpathCallError(
            f"wsteth_two_hop FFI response {prefix}.failed_leg must be 'leg1', 'leg2', or null"
        )

    def _opt_uint(key: str) -> int | None:
        val = raw.get(key)
        return (
            None
            if val is None
            else _parse_canonical_dec_str(val, f"{prefix}.{key}", non_negative=True)
        )

    def _opt_signed(key: str) -> int | None:
        val = raw.get(key)
        return None if val is None else _parse_canonical_dec_str(val, f"{prefix}.{key}")

    raw_gross_bps = raw.get("gross_spread_bps")
    raw_gas_used = raw.get("gas_used")
    raw_gas_share = raw.get("gas_share_of_gross_bps")

    return {
        "eth_in_unit": _require_wsteth_unit(raw, "eth_in_unit", _WSTETH_TWO_HOP_ETH_UNIT, prefix),
        "wsteth_intermediate_unit": _require_wsteth_unit(
            raw, "wsteth_intermediate_unit", _WSTETH_TWO_HOP_WSTETH_UNIT, prefix
        ),
        "reth_out_unit": _require_wsteth_unit(
            raw, "reth_out_unit", _WSTETH_TWO_HOP_RETH_UNIT, prefix
        ),
        "leg1_pool_id": _require_wsteth_nonempty_str(raw, "leg1_pool_id", prefix),
        "leg1_venue": _require_wsteth_nonempty_str(raw, "leg1_venue", prefix),
        "leg2_pool_id": _require_wsteth_nonempty_str(raw, "leg2_pool_id", prefix),
        "leg2_venue": _require_wsteth_nonempty_str(raw, "leg2_venue", prefix),
        "reth_out_wei": _parse_canonical_dec_str(
            raw.get("reth_out_wei"), f"{prefix}.reth_out_wei", non_negative=True
        ),
        "wsteth_intermediate_wei": _opt_uint("wsteth_intermediate_wei"),
        "eth_in_wei": _opt_uint("eth_in_wei"),
        "effective_eth_per_reth_wad": _opt_uint("effective_eth_per_reth_wad"),
        "leg1_ticks_crossed": _require_wsteth_int(
            raw, "leg1_ticks_crossed", prefix, non_negative=True
        ),
        "leg2_ticks_crossed": _require_wsteth_int(
            raw, "leg2_ticks_crossed", prefix, non_negative=True
        ),
        "total_ticks_crossed": _require_wsteth_int(
            raw, "total_ticks_crossed", prefix, non_negative=True
        ),
        "leg1": None if raw_leg1 is None else _decode_wsteth_leg1(raw_leg1, f"{prefix}.leg1"),
        "leg2": None if raw_leg2 is None else _decode_wsteth_leg2(raw_leg2, f"{prefix}.leg2"),
        "exchange_rate_wad": _opt_uint("exchange_rate_wad"),
        "eth_redeemed_wei": _opt_uint("eth_redeemed_wei"),
        "gross_spread_wei": _opt_signed("gross_spread_wei"),
        "gross_spread_bps": (
            None if raw_gross_bps is None else _require_wsteth_int(raw, "gross_spread_bps", prefix)
        ),
        "gas_used": (
            None
            if raw_gas_used is None
            else _require_wsteth_int(raw, "gas_used", prefix, non_negative=True)
        ),
        "base_fee_wei": _opt_uint("base_fee_wei"),
        "gas_cost_wei": _opt_uint("gas_cost_wei"),
        "net_before_bribe_wei": _opt_signed("net_before_bribe_wei"),
        "gas_share_of_gross_bps": (
            None
            if raw_gas_share is None
            else _require_wsteth_int(raw, "gas_share_of_gross_bps", prefix, non_negative=True)
        ),
        "status": _require_wsteth_nonempty_str(raw, "status", prefix),
        "failed_leg": raw_failed_leg,
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _decode_wsteth_gas_breakeven(raw: object, prefix: str) -> dict[str, Any]:
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix} must be a JSON object")
    _require_wsteth_exact_keys(raw, _WSTETH_TWO_HOP_BREAKEVEN_KEYS, prefix)
    _require_wsteth_isolation_flags(raw, prefix)
    return {
        "eth_in_unit": _require_wsteth_unit(raw, "eth_in_unit", _WSTETH_TWO_HOP_ETH_UNIT, prefix),
        "reth_out_unit": _require_wsteth_unit(
            raw, "reth_out_unit", _WSTETH_TWO_HOP_RETH_UNIT, prefix
        ),
        "reth_out_wei": _parse_canonical_dec_str(
            raw.get("reth_out_wei"), f"{prefix}.reth_out_wei", non_negative=True
        ),
        "eth_in_wei": _parse_canonical_dec_str(
            raw.get("eth_in_wei"), f"{prefix}.eth_in_wei", non_negative=True
        ),
        "gross_spread_wei": _parse_canonical_dec_str(
            raw.get("gross_spread_wei"), f"{prefix}.gross_spread_wei"
        ),
        "base_fee_wei": _parse_canonical_dec_str(
            raw.get("base_fee_wei"), f"{prefix}.base_fee_wei", non_negative=True
        ),
        "atomic_gas_used": _require_wsteth_int(raw, "atomic_gas_used", prefix, non_negative=True),
        "competitor_gas_used": _require_wsteth_int(
            raw, "competitor_gas_used", prefix, non_negative=True
        ),
        "atomic_gas_cost_wei": _parse_canonical_dec_str(
            raw.get("atomic_gas_cost_wei"), f"{prefix}.atomic_gas_cost_wei", non_negative=True
        ),
        "competitor_gas_cost_wei": _parse_canonical_dec_str(
            raw.get("competitor_gas_cost_wei"),
            f"{prefix}.competitor_gas_cost_wei",
            non_negative=True,
        ),
        "gas_savings_wei": _parse_canonical_dec_str(
            raw.get("gas_savings_wei"), f"{prefix}.gas_savings_wei"
        ),
        "atomic_net_before_bribe_wei": _parse_canonical_dec_str(
            raw.get("atomic_net_before_bribe_wei"), f"{prefix}.atomic_net_before_bribe_wei"
        ),
        "competitor_net_before_bribe_wei": _parse_canonical_dec_str(
            raw.get("competitor_net_before_bribe_wei"),
            f"{prefix}.competitor_net_before_bribe_wei",
        ),
        "atomic_breakeven_spread_bps": _require_wsteth_int(
            raw, "atomic_breakeven_spread_bps", prefix, non_negative=True
        ),
        "competitor_breakeven_spread_bps": _require_wsteth_int(
            raw, "competitor_breakeven_spread_bps", prefix, non_negative=True
        ),
        "atomic_profitable": _require_strict_bool_field(raw, "atomic_profitable", prefix),
        "competitor_profitable": _require_strict_bool_field(raw, "competitor_profitable", prefix),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _decode_wsteth_size_selection(raw: object, idx: int) -> dict[str, Any]:
    prefix = f"results[{idx}]"
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError(f"wsteth_two_hop FFI response {prefix} must be a JSON object")
    _require_wsteth_exact_keys(raw, _WSTETH_TWO_HOP_SELECTION_KEYS, prefix)
    _require_wsteth_isolation_flags(raw, prefix)

    selected_pid = raw.get("selected_v4_pool_id")
    if selected_pid is not None and (type(selected_pid) is not str or not selected_pid):
        raise FastpathCallError(
            f"wsteth_two_hop FFI response {prefix}.selected_v4_pool_id must be str or null"
        )
    selected_venue = raw.get("selected_v4_venue")
    if selected_venue is not None and (type(selected_venue) is not str or not selected_venue):
        raise FastpathCallError(
            f"wsteth_two_hop FFI response {prefix}.selected_v4_venue must be str or null"
        )

    raw_eth_in = raw.get("eth_in_wei")
    raw_wsteth_in = raw.get("wsteth_intermediate_wei")
    raw_selected = raw.get("selected_quote")
    raw_breakeven = raw.get("gas_breakeven")
    raw_pool_quotes = raw.get("pool_quotes")
    if type(raw_pool_quotes) is not dict and not isinstance(raw_pool_quotes, Mapping):
        raise FastpathCallError(
            f"wsteth_two_hop FFI response {prefix}.pool_quotes must be a JSON object"
        )
    pool_quotes: dict[str, dict[str, Any]] = {}
    for pid, q_val in raw_pool_quotes.items():
        if type(pid) is not str or not pid:
            raise FastpathCallError(
                f"wsteth_two_hop FFI response {prefix}.pool_quotes keys must be non-empty strings"
            )
        pool_quotes[pid] = _decode_wsteth_pool_quote(q_val, f"{prefix}.pool_quotes[{pid}]")

    if raw_selected is None:
        selected_quote: dict[str, Any] | None = None
    elif (
        selected_pid is not None
        and selected_pid in raw_pool_quotes
        and raw_selected == raw_pool_quotes[selected_pid]
    ):
        selected_quote = pool_quotes[selected_pid]
    else:
        selected_quote = _decode_wsteth_pool_quote(raw_selected, f"{prefix}.selected_quote")

    return {
        "eth_in_unit": _require_wsteth_unit(raw, "eth_in_unit", _WSTETH_TWO_HOP_ETH_UNIT, prefix),
        "wsteth_intermediate_unit": _require_wsteth_unit(
            raw, "wsteth_intermediate_unit", _WSTETH_TWO_HOP_WSTETH_UNIT, prefix
        ),
        "reth_out_unit": _require_wsteth_unit(
            raw, "reth_out_unit", _WSTETH_TWO_HOP_RETH_UNIT, prefix
        ),
        "reth_out_wei": _parse_canonical_dec_str(
            raw.get("reth_out_wei"), f"{prefix}.reth_out_wei", non_negative=True
        ),
        "selected_v4_pool_id": selected_pid,
        "selected_v4_venue": selected_venue,
        "eth_in_wei": (
            None
            if raw_eth_in is None
            else _parse_canonical_dec_str(raw_eth_in, f"{prefix}.eth_in_wei", non_negative=True)
        ),
        "wsteth_intermediate_wei": (
            None
            if raw_wsteth_in is None
            else _parse_canonical_dec_str(
                raw_wsteth_in, f"{prefix}.wsteth_intermediate_wei", non_negative=True
            )
        ),
        "selected_quote": selected_quote,
        "pool_quotes": pool_quotes,
        "gas_breakeven": (
            None
            if raw_breakeven is None
            else _decode_wsteth_gas_breakeven(raw_breakeven, f"{prefix}.gas_breakeven")
        ),
        "quoted_pool_count": _require_wsteth_int(
            raw, "quoted_pool_count", prefix, non_negative=True
        ),
        "evaluated_pool_count": _require_wsteth_int(
            raw, "evaluated_pool_count", prefix, non_negative=True
        ),
        "status": _require_wsteth_nonempty_str(raw, "status", prefix),
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _decode_wsteth_two_hop_result(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Decode and strictly validate an `oasis_evaluate_wsteth_two_hop_json` result payload."""
    if type(raw) is not dict and not isinstance(raw, Mapping):
        raise FastpathCallError("wsteth_two_hop FFI response must be a JSON object")
    _require_wsteth_exact_keys(raw, _WSTETH_TWO_HOP_RESPONSE_KEYS, "root")
    _require_wsteth_isolation_flags(raw, "root")
    if raw.get("schema") != _WSTETH_TWO_HOP_SCHEMA:
        raise FastpathCallError(
            f"wsteth_two_hop FFI response schema must be {_WSTETH_TWO_HOP_SCHEMA!r}, "
            f"got {raw.get('schema')!r}"
        )
    raw_results = raw.get("results")
    if type(raw_results) is not list:
        raise FastpathCallError("wsteth_two_hop FFI response results must be a list")
    return {
        "schema": _WSTETH_TWO_HOP_SCHEMA,
        "eth_in_unit": _require_wsteth_unit(raw, "eth_in_unit", _WSTETH_TWO_HOP_ETH_UNIT, "root"),
        "wsteth_intermediate_unit": _require_wsteth_unit(
            raw, "wsteth_intermediate_unit", _WSTETH_TWO_HOP_WSTETH_UNIT, "root"
        ),
        "reth_out_unit": _require_wsteth_unit(
            raw, "reth_out_unit", _WSTETH_TWO_HOP_RETH_UNIT, "root"
        ),
        "leg1_pool_id": _require_wsteth_nonempty_str(raw, "leg1_pool_id", "root"),
        "leg2_pool_ids": _parse_str_list(raw.get("leg2_pool_ids"), "leg2_pool_ids"),
        "max_ticks": _require_wsteth_int(raw, "max_ticks", "root", non_negative=True),
        "results": [
            _decode_wsteth_size_selection(entry, idx) for idx, entry in enumerate(raw_results)
        ],
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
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

        eval_wsteth_two_hop_fn = getattr(cdll, "oasis_evaluate_wsteth_two_hop_json", None)
        if eval_wsteth_two_hop_fn is not None:
            eval_wsteth_two_hop_fn.argtypes = [ctypes.c_char_p]
            eval_wsteth_two_hop_fn.restype = ctypes.c_void_p

        self._cdll = cdll
        self._eval_fn = eval_fn
        self._free_fn = free_fn
        self._eval_reth_burn_fn = eval_reth_burn_fn
        self._eval_cl_depth_fn = eval_cl_depth_fn
        self._optimize_cl_split_fn = optimize_cl_split_fn
        self._optimize_cl_split_ladder_fn = optimize_cl_split_ladder_fn
        self._scan_tick_bitmaps_fn = scan_tick_bitmaps_fn
        self._eval_reth_block_fn = eval_reth_block_fn
        self._eval_wsteth_two_hop_fn = eval_wsteth_two_hop_fn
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
            decoded: object = json.loads(raw_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FastpathCallError(f"invalid JSON from {symbol}: {exc}") from exc

        if type(decoded) is not dict:
            raise FastpathCallError(f"{symbol} response must be a JSON object")
        if decoded.get("ok") is not True:
            raise FastpathCallError(str(decoded.get("error", f"unknown {symbol} error")))

        result = decoded.get("result")
        if type(result) is not dict:
            raise FastpathCallError(f"{symbol} response result must be a JSON object")
        return result

    def optimize_cl_split_ladder(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Solve a batched multi-size CL split ladder in ONE C-ABI call via Rust."""
        symbol = "oasis_optimize_cl_split_ladder_json"
        if self._optimize_cl_split_ladder_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_cl_depth_value(request, "request")
        try:
            encoded = _COMPACT_JSON_ENCODER.encode(sanitized).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid CL split ladder FFI request payload: {exc}") from exc

        result = self._call_json_c_abi(self._optimize_cl_split_ladder_fn, symbol, encoded)
        return _decode_cl_split_result(result)

    def scan_tick_bitmaps(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Scan Uniswap v3/v4 tickBitmap words into exact aligned ticks via Rust."""
        symbol = "oasis_scan_tick_bitmaps_json"
        if self._scan_tick_bitmaps_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_cl_bitmap_value(request, "request")
        try:
            encoded = _COMPACT_JSON_ENCODER.encode(sanitized).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid tick bitmap FFI request payload: {exc}") from exc

        result = self._call_json_c_abi(self._scan_tick_bitmaps_fn, symbol, encoded)
        return _decode_cl_bitmap_result(result)

    def evaluate_reth_block(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate full-block bitmap scan + split ladder + per-size EV in ONE C-ABI call."""
        symbol = "oasis_evaluate_reth_block_json"
        if self._eval_reth_block_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_reth_block_value(request, "request")
        try:
            encoded = _COMPACT_JSON_ENCODER.encode(sanitized).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid rETH block FFI request payload: {exc}") from exc

        result = self._call_json_c_abi(self._eval_reth_block_fn, symbol, encoded)
        return _decode_reth_block_result(result)

    def evaluate_wsteth_two_hop(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Evaluate batched ETH -> wstETH -> rETH 2-hop multi-tick quotes in ONE C-ABI call."""
        symbol = "oasis_evaluate_wsteth_two_hop_json"
        if self._eval_wsteth_two_hop_fn is None:
            raise FastpathCallError(f"native library {self._lib_path} lacks {symbol} export")
        if type(request) is not dict and not isinstance(request, Mapping):
            raise TypeError("request must be a mapping")

        sanitized = _sanitize_wsteth_two_hop_value(request, "request")
        try:
            encoded = _COMPACT_JSON_ENCODER.encode(sanitized).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise FastpathCallError(f"invalid wstETH two-hop FFI request payload: {exc}") from exc

        result = self._call_json_c_abi(self._eval_wsteth_two_hop_fn, symbol, encoded)
        return _decode_wsteth_two_hop_result(result)
