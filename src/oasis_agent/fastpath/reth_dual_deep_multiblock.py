"""Pure-integer multi-block cross-regime ``2-tx`` Osaka replay aggregator & verifier.

Aggregates ``1..32`` verified, distinct-block ``oasis.reth-dual-deep-2tx-osaka-drill.v1`` reports
into a sealed ``oasis.reth-dual-deep-multiblock-replay.v1`` summary quantifying cross-block
stability, tail gain/loss behavior, combined 2-tx gas & split-share distributions, and the
EIP-170 ``1-tx`` contract entrypoint architectural verdict.

Hard safety & accounting invariants:
- 100% pure Python ``int`` accounting and verification (ZERO ``float``, ZERO ``assert``).
- Zero network, zero RPC, zero ``.env`` reads, zero private keys, zero signing, zero broadcasts.
- Rejects duplicate ``fork_block_number`` values, mismatched ``surge_deposits_eth_wei`` grids,
  mismatched ``base_fees_wei`` grids, mismatched ``counterfactual_1tx_gas_estimate``, tampered
  ``report_sha256``, unlocked authority flags, failed drill invariants, or floats.
- Deterministic integer median formula on ascending sorted sequence ``s`` of length ``n >= 1``:
  ``s[n // 2]`` when ``n`` is odd, and ``(s[n // 2 - 1] + s[n // 2]) // 2`` when ``n`` is even.
- Deterministic win-rate formula in basis points: ``(wins * 10_000) // total``.
- Locks ``shadow_only: True``, ``real_state_only: False``, ``raw_signed_tx_redacted: True``,
  ``execution_eligible: False``, ``release_permitted: False``, ``promotion_evaluated: False``,
  and ``counts_toward_direct_5bps_gate: False`` sealed with canonical ``report_sha256``.
"""

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final, NoReturn

from oasis_agent.fastpath.pbs_bundle import (
    ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
    ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
    ETHEREUM_MAINNET_CHAIN_ID,
)
from oasis_agent.fastpath.reth_dual_deep_whale import DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS
from oasis_agent.models.common import canonical_json, sha256_hex

MULTIBLOCK_REPLAY_SCHEMA: Final[str] = "oasis.reth-dual-deep-multiblock-replay.v1"
DRILL_SCHEMA: Final[str] = "oasis.reth-dual-deep-2tx-osaka-drill.v1"

MIN_BLOCKS: Final[int] = 1
MAX_BLOCKS: Final[int] = 32
MAX_SURGE_COUNT: Final[int] = 16

WAD: Final[int] = 10**18
GWEI: Final[int] = 10**9
BPS_DENOM: Final[int] = 10_000
MIN_TX_GAS: Final[int] = 21_000
DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE: Final[int] = DEFAULT_ATOMIC_1TX_COUNTERFACTUAL_GAS
DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI: Final[int] = 10**15  # 0.001 ETH

VERDICT_PRESERVE_EIP170_USE_2TX: Final[str] = "preserve_eip170_use_2tx"
VERDICT_REVIEW_1TX_ENTRYPOINT: Final[str] = "review_1tx_entrypoint"
_VALID_VERDICTS: Final[frozenset[str]] = frozenset(
    {VERDICT_PRESERVE_EIP170_USE_2TX, VERDICT_REVIEW_1TX_ENTRYPOINT}
)

STRATEGY_EKUBO_DIRECT_1TX: Final[str] = "ekubo_direct_only_1tx"
STRATEGY_WSTETH_TWO_HOP_1TX: Final[str] = "wsteth_two_hop_only_1tx"
STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: Final[str] = "dual_deep_sequential_2tx"
WINNER_NONE_PROFITABLE: Final[str] = "none_profitable"

SINGLE_STRATEGY_NAMES: Final[tuple[str, ...]] = (
    STRATEGY_EKUBO_DIRECT_1TX,
    STRATEGY_WSTETH_TWO_HOP_1TX,
)
STRATEGY_NAMES: Final[tuple[str, ...]] = (
    STRATEGY_EKUBO_DIRECT_1TX,
    STRATEGY_WSTETH_TWO_HOP_1TX,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX,
)
WINNER_NAMES: Final[tuple[str, ...]] = (
    *STRATEGY_NAMES,
    WINNER_NONE_PROFITABLE,
)
_STRATEGY_SET: Final[frozenset[str]] = frozenset(STRATEGY_NAMES)
_SUPPORTED_HARDFORKS: Final[frozenset[str]] = frozenset({"osaka", "prague", "cancun"})
_SUPPORTED_BACKENDS: Final[frozenset[str]] = frozenset({"local", "docker"})

# Exact tie-break alignment with scripts/run_reth_dual_deep_2tx_osaka_drill.py:
# dual 2-tx must strictly beat single venues on net_profit_wei to win.
_STRATEGY_TIE_RANK: Final[dict[str, int]] = {
    STRATEGY_EKUBO_DIRECT_1TX: 3,
    STRATEGY_WSTETH_TWO_HOP_1TX: 2,
    STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX: 1,
}

MEDIAN_FORMULA: Final[str] = "odd: s[n//2]; even: (s[n//2 - 1] + s[n//2]) // 2"
WIN_RATE_BPS_FORMULA: Final[str] = "(wins * 10000) // total"

_AUTHORITY_FLAG_KEYS: Final[tuple[str, ...]] = (
    "execution_eligible",
    "release_permitted",
    "promotion_evaluated",
    "counts_toward_direct_5bps_gate",
)

DISCLAIMER: Final[str] = (
    "Multi-block cross-regime aggregation of synthetic loopback Osaka Anvil Ethereum "
    "Mainnet-fork 2-tx sequential dual-deep whale execution drills (real_state_only: false, "
    "raw_signed_tx_redacted: true). All counterfactual 1-tx gas savings bounds are explicitly "
    "flagged counterfactual_only: true and are NOT deployed bytecode. Measures cross-block "
    "stability, tail behavior, and EIP-170 contract-margin tradeoffs; makes no claim of edge "
    "and grants zero signing, broadcast, capital, deployment, or release authority."
)

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HASH32_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{64}$")
_ZERO_HASH32: Final[str] = "0x" + "0" * 64
_LOWER_ADDR_RE: Final[re.Pattern[str]] = re.compile(r"^0x[0-9a-f]{40}$")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|[1-9][0-9]*)$")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]*$")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0|-?[1-9][0-9]*)$")

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema",
        "disclaimer",
        "shadow_only",
        "real_state_only",
        "raw_signed_tx_redacted",
        *_AUTHORITY_FLAG_KEYS,
        "provenance",
        "per_block_summaries",
        "per_surge_distributions",
        "summary",
        "report_sha256",
    }
)
_PROVENANCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "chain_id",
        "source_drill_schema",
        "source_drill_count",
        "source_drill_sha256s",
        "source_drill_file_sha256s",
        "source_drills_digest_sha256",
        "surge_deposits_eth_wei",
        "base_fees_wei",
        "counterfactual_1tx_gas_estimate",
        "counterfactual_only",
        "median_formula",
        "win_rate_bps_formula",
    }
)
_BLOCK_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "fork_block_number",
        "fork_block_hash",
        "source_drill_sha256",
        "source_drill_file_sha256",
        "hardfork",
        "anvil_backend",
        "exchange_rate_wad",
        "surges_passed_count",
        "dual_splits_executed_count",
        "dual_2tx_wins_count",
        "ekubo_1tx_wins_count",
        "wsteth_1tx_wins_count",
        "none_profitable_count",
        "total_cells_count",
        "dual_2tx_win_rate_bps",
        "max_dual_2tx_gain_vs_best_single_wei",
        "min_dual_2tx_gain_vs_best_single_wei",
        "max_counterfactual_1tx_gas_savings_wei",
        "combined_gas_min",
        "combined_gas_max",
    }
)
_SURGE_DIST_KEYS: Final[frozenset[str]] = frozenset(
    {
        "surge_id",
        "surge_deposit_eth_wei",
        "blocks_count",
        "dual_splits_executed_count",
        "combined_gas_min",
        "combined_gas_median",
        "combined_gas_max",
        "ekubo_share_bps_min",
        "ekubo_share_bps_median",
        "ekubo_share_bps_max",
        "lowest_base_fee_headline",
        "highest_base_fee_headline",
        "per_base_fee",
    }
)
_SURGE_BF_CELL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "base_fee_wei",
        "base_fee_gwei_display",
        "blocks_count",
        "dual_2tx_wins_count",
        "dual_2tx_win_rate_bps",
        "ekubo_1tx_wins_count",
        "wsteth_1tx_wins_count",
        "none_profitable_count",
        "dual_2tx_gain_min_wei",
        "dual_2tx_gain_median_wei",
        "dual_2tx_gain_max_wei",
        "dual_2tx_net_profit_min_wei",
        "dual_2tx_net_profit_median_wei",
        "dual_2tx_net_profit_max_wei",
        "combined_gas_min",
        "combined_gas_median",
        "combined_gas_max",
        "ekubo_share_bps_min",
        "ekubo_share_bps_median",
        "ekubo_share_bps_max",
        "max_counterfactual_1tx_gas_savings_wei",
        "counterfactual_only",
    }
)
_SUMMARY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "shadow_only",
        "real_state_only",
        "raw_signed_tx_redacted",
        *_AUTHORITY_FLAG_KEYS,
        "blocks_evaluated_count",
        "block_number_min",
        "block_number_max",
        "block_span",
        "surge_count",
        "base_fee_count",
        "total_cells_evaluated",
        "dual_2tx_wins_total",
        "dual_2tx_win_rate_bps",
        "ekubo_1tx_wins_total",
        "wsteth_1tx_wins_total",
        "none_profitable_total",
        "all_blocks_invariants_passed",
        "combined_gas_min",
        "combined_gas_median",
        "combined_gas_max",
        "worst_case_dual_2tx_gain_wei",
        "best_case_dual_2tx_gain_wei",
        "counterfactual_only",
        "counterfactual_1tx_gas_estimate",
        "max_counterfactual_1tx_gas_savings_wei",
        "recommend_1tx_savings_threshold_wei",
        "recommend_new_1tx_contract_entrypoint",
        "architectural_verdict",
        "architectural_verdict_rationale",
    }
)


class StrictJsonError(ValueError):
    """Raised when JSON input contains floats, duplicate keys, or malformed tokens."""


# ---------------------------------------------------------------------------
# Strict JSON, pure-integer math, formatting & security helpers
# ---------------------------------------------------------------------------


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise StrictJsonError(f"duplicate JSON key: {key!r}")
        out[key] = value
    return out


def _reject_float_or_constant(token: str) -> NoReturn:
    raise StrictJsonError(f"floating-point or nonstandard JSON token rejected: {token!r}")


def strict_json_loads(raw: bytes) -> object:
    """Parse UTF-8 JSON while rejecting duplicate keys, floats, NaN, and Infinity."""
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_float=_reject_float_or_constant,
            parse_constant=_reject_float_or_constant,
        )
    except StrictJsonError:
        raise
    except (UnicodeDecodeError, ValueError) as exc:
        raise StrictJsonError(f"invalid JSON: {type(exc).__name__}") from exc


def _locked_flags() -> dict[str, bool]:
    return {
        "shadow_only": True,
        "real_state_only": False,
        "raw_signed_tx_redacted": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }


def _require_strict_int(
    value: object,
    name: str,
    *,
    low: int | None = None,
    high: int | None = None,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a strict int, got {type(value).__name__}")
    if low is not None and value < low:
        raise ValueError(f"{name} must be >= {low}, got {value}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high}, got {value}")
    return value


def _contains_float(value: object) -> bool:
    if type(value) is float:
        return True
    if isinstance(value, Mapping):
        return any(_contains_float(k) or _contains_float(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(_contains_float(item) for item in value)
    return False


def _has_unlocked_nested_authority(obj: object) -> bool:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if k in _AUTHORITY_FLAG_KEYS and v is not False:
                return True
            if _has_unlocked_nested_authority(v):
                return True
        return False
    if isinstance(obj, list | tuple):
        return any(_has_unlocked_nested_authority(item) for item in obj)
    return False


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _is_nonzero_hash32(value: object) -> bool:
    return type(value) is str and _HASH32_RE.fullmatch(value) is not None and value != _ZERO_HASH32


def _is_dec_str(value: object, *, pattern: re.Pattern[str]) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def integer_median(values: Sequence[int]) -> int:
    """Return exact deterministic pure-integer median of a non-empty strict-int sequence.

    Formula on sorted ascending sequence ``s`` of length ``n >= 1``:
    - Odd ``n``: ``s[n // 2]``
    - Even ``n``: ``(s[n // 2 - 1] + s[n // 2]) // 2`` (exact integer floor-average of the two
      middle elements)
    """
    if not values:
        raise ValueError("integer_median requires a non-empty sequence")
    ordered = sorted(_require_strict_int(v, f"values[{i}]") for i, v in enumerate(values))
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) // 2


def compute_win_rate_bps(wins: int, total: int) -> int:
    """Return exact integer floor win rate in basis points: ``(wins * 10_000) // total``."""
    w = _require_strict_int(wins, "wins", low=0)
    t = _require_strict_int(total, "total", low=1)
    if w > t:
        raise ValueError(f"wins ({w}) cannot exceed total ({t})")
    return (w * BPS_DENOM) // t


def format_fixed_decimal(value: int, *, decimals: int, frac_digits: int) -> str:
    """Format an integer scaled by ``10**decimals`` as a decimal string using pure integers."""
    val = _require_strict_int(value, "value")
    dec = _require_strict_int(decimals, "decimals", low=0, high=36)
    frac_n = _require_strict_int(frac_digits, "frac_digits", low=0, high=36)
    neg = val < 0
    mag = -val if neg else val
    scale = 10**dec
    whole = mag // scale
    rem = mag % scale
    sign = "-" if neg else ""
    if frac_n == 0:
        return f"{sign}{whole}"
    frac = rem // (10 ** (dec - frac_n)) if frac_n <= dec else rem * (10 ** (frac_n - dec))
    return f"{sign}{whole}.{frac:0{frac_n}d}"


def format_base_fee_gwei(base_fee_wei: int) -> str:
    """Format base fee in wei as a clean decimal Gwei string without floats."""
    bf = _require_strict_int(base_fee_wei, "base_fee_wei", low=0)
    whole = bf // GWEI
    rem = bf % GWEI
    if rem == 0:
        return f"{whole}.0"
    frac_str = f"{rem:09d}".rstrip("0")
    return f"{whole}.{frac_str}"


def _format_signed_eth(value_wei: int, *, frac_digits: int = 6) -> str:
    prefix = "+" if value_wei > 0 else ""
    return f"{prefix}{format_fixed_decimal(value_wei, decimals=18, frac_digits=frac_digits)}"


def _format_bps_pct(bps: int) -> str:
    return f"{format_fixed_decimal(bps, decimals=2, frac_digits=2)}%"


# ---------------------------------------------------------------------------
# Self-contained verifier for input oasis.reth-dual-deep-2tx-osaka-drill.v1 reports
# (100% aligned with scripts/run_reth_dual_deep_2tx_osaka_drill.py, zero scripts import)
# ---------------------------------------------------------------------------


def _compute_dual_shares_bps(q_ek: int, q_ws: int) -> tuple[int, int]:
    total = q_ek + q_ws
    if total <= 0:
        return 0, 0
    if q_ws == 0:
        return BPS_DENOM, 0
    if q_ek == 0:
        return 0, BPS_DENOM
    ek_bps = (q_ek * BPS_DENOM) // total
    return ek_bps, BPS_DENOM - ek_bps


def _recompute_surge_multi_base_fee_comparison(
    *,
    strategies: Mapping[str, Mapping[str, Any]],
    base_fees_wei: Sequence[int],
    bribe_share_bps: int,
    counterfactual_1tx_gas_estimate: int,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for bf in base_fees_wei:
        strat_cells: dict[str, dict[str, Any]] = {}
        net_by_s: dict[str, int] = {}
        prof_by_s: dict[str, bool] = {}

        for name in STRATEGY_NAMES:
            rec = strategies[name]
            usable = bool(rec.get("executed_on_fork") is True and rec.get("passed") is True)
            if name == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
                gas_u = int(rec["combined_gas_used"]) if usable else 0
            else:
                gas_u = int(rec["gas_used"]) if usable else 0
            gas_cost = gas_u * bf if usable else 0
            gross_p = int(rec["total_gross_profit_wei"], 10) if usable else 0
            net_p = gross_p - gas_cost if usable else 0
            profitable = bool(usable and net_p > 0)
            policy_bribe = (net_p * bribe_share_bps) // BPS_DENOM if profitable else 0

            strat_cells[name] = {
                "executed_on_fork": bool(rec.get("executed_on_fork") is True),
                "gas_used": gas_u,
                "gas_cost_wei": str(gas_cost),
                "gross_profit_wei": str(gross_p),
                "net_profit_wei": str(net_p),
                "profitable": profitable,
                "policy_max_bribe_wei": str(policy_bribe),
            }
            net_by_s[name] = net_p
            prof_by_s[name] = profitable

        prof_singles = [n for n in SINGLE_STRATEGY_NAMES if prof_by_s[n]]
        if prof_singles:
            best_single = max(prof_singles, key=lambda n: (net_by_s[n], _STRATEGY_TIE_RANK[n]))
            best_single_net = net_by_s[best_single]
        else:
            best_single = WINNER_NONE_PROFITABLE
            best_single_net = 0

        prof_all = [n for n in STRATEGY_NAMES if prof_by_s[n]]
        if prof_all:
            winner = max(prof_all, key=lambda n: (net_by_s[n], _STRATEGY_TIE_RANK[n]))
            winner_net = net_by_s[winner]
        else:
            winner = WINNER_NONE_PROFITABLE
            winner_net = 0

        dual_actionable = (
            net_by_s[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
            if prof_by_s[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
            else 0
        )
        dual_gain = dual_actionable - best_single_net

        dual_rec = strategies[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
        dual_exec = bool(dual_rec.get("dual_split_executed") is True)
        gas_saved_bound = (
            int(dual_rec["combined_gas_used"]) - counterfactual_1tx_gas_estimate if dual_exec else 0
        )
        gas_savings_wei = gas_saved_bound * bf

        rows.append(
            {
                "base_fee_wei": str(bf),
                "base_fee_gwei_display": format_base_fee_gwei(bf),
                "winner_strategy": winner,
                "best_single_strategy": best_single,
                "best_single_net_profit_wei": str(best_single_net),
                "winner_net_profit_wei": str(winner_net),
                "dual_2tx_gain_vs_best_single_wei": str(dual_gain),
                "counterfactual_1tx_gas_savings": {
                    "counterfactual_only": True,
                    "gas_saved_bound": gas_saved_bound,
                    "gas_savings_wei": str(gas_savings_wei),
                },
                "strategies": strat_cells,
            }
        )
    return rows


def _recompute_drill_summary(
    *,
    per_surge_results: Sequence[Mapping[str, Any]],
    base_fees_wei: Sequence[int],
    counterfactual_1tx_gas_estimate: int,
) -> dict[str, Any]:
    winner_counts: dict[str, int] = dict.fromkeys(WINNER_NAMES, 0)
    first_crossover: dict[str, str | None] = {str(bf): None for bf in base_fees_wei}

    surges_passed = 0
    dual_executed = 0
    dual_passed = 0
    all_zero_res = True
    all_disjoint = True
    all_same_blk = True
    all_two_burns = True
    dual_wins = 0
    max_dual_gain = 0
    max_cf_savings = 0
    measured_gas_by_surge: list[dict[str, Any]] = []

    for surge in per_surge_results:
        dep_s = str(surge["synthetic_surge_deposit_eth_wei"])
        strats = surge["strategies"]
        ek = strats[STRATEGY_EKUBO_DIRECT_1TX]
        ws = strats[STRATEGY_WSTETH_TWO_HOP_1TX]
        du = strats[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]

        if surge["surge_passed"] is True:
            surges_passed += 1
        if du["dual_split_executed"] is True:
            dual_executed += 1
            if du["passed"] is True:
                dual_passed += 1
            all_zero_res = all_zero_res and (du["zero_wei_residuals"] is True)
            all_disjoint = all_disjoint and (du["pool_disjointness_verified"] is True)
            all_same_blk = all_same_blk and (du["same_block_verified"] is True)
            all_two_burns = all_two_burns and (du["two_tokens_burned_verified"] is True)

        for single in (ek, ws):
            if single["executed_on_fork"] is True:
                all_zero_res = all_zero_res and (single["zero_wei_residuals"] is True)

        measured_gas_by_surge.append(
            {
                "surge_id": str(surge["surge_id"]),
                "synthetic_surge_deposit_eth_wei": dep_s,
                "ekubo_1tx_gas_used": int(ek["gas_used"]),
                "wsteth_1tx_gas_used": int(ws["gas_used"]),
                "dual_2tx_tx1_gas_used": int(du["tx1_gas_used"]),
                "dual_2tx_tx2_gas_used": int(du["tx2_gas_used"]),
                "dual_2tx_combined_gas_used": int(du["combined_gas_used"]),
                "dual_split_executed": bool(du["dual_split_executed"] is True),
            }
        )

        for row in surge["multi_base_fee_comparison"]:
            bf_s = str(row["base_fee_wei"])
            w = str(row["winner_strategy"])
            winner_counts[w] += 1
            gain = int(row["dual_2tx_gain_vs_best_single_wei"], 10)
            if gain > max_dual_gain:
                max_dual_gain = gain
            cf_sav = int(row["counterfactual_1tx_gas_savings"]["gas_savings_wei"], 10)
            if cf_sav > max_cf_savings:
                max_cf_savings = cf_sav
            if w == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
                dual_wins += 1
                if first_crossover[bf_s] is None:
                    first_crossover[bf_s] = dep_s

    surge_count = len(per_surge_results)
    bf_count = len(base_fees_wei)
    all_surges_passed = surges_passed == surge_count and surge_count > 0
    if dual_executed == 0:
        all_same_blk = False
        all_two_burns = False
    all_invariants_passed = bool(
        all_surges_passed and all_zero_res and all_disjoint and all_same_blk and all_two_burns
    )

    return {
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        "all_surges_passed": all_surges_passed,
        "all_invariants_passed": all_invariants_passed,
        "surge_count": surge_count,
        "base_fee_count": bf_count,
        "total_cells": surge_count * bf_count,
        "surges_passed_count": surges_passed,
        "dual_splits_executed_count": dual_executed,
        "dual_splits_passed_count": dual_passed,
        "all_zero_wei_residuals": all_zero_res,
        "all_pool_disjointness_verified": all_disjoint,
        "all_same_block_verified": all_same_blk,
        "all_two_tokens_burned_verified": all_two_burns,
        "dual_2tx_wins_count": dual_wins,
        "winner_counts_by_strategy": winner_counts,
        "first_2tx_crossover_surge_eth_wei_by_base_fee": first_crossover,
        "max_dual_2tx_gain_vs_best_single_wei": str(max_dual_gain),
        "counterfactual_1tx_gas_estimate": counterfactual_1tx_gas_estimate,
        "counterfactual_only": True,
        "max_counterfactual_1tx_gas_savings_wei": str(max_cf_savings),
        "measured_gas_by_surge": measured_gas_by_surge,
    }


def _verify_single_1tx_record(
    rec: object,
    *,
    expected_name: str,
    expected_path: str,
    expected_calldata_bytes: int,
    expected_ekubo_pool_id: str,
    expected_univ4_pool_id: str | None,
    max_burn: int,
) -> bool:
    if not isinstance(rec, Mapping):
        return False
    if (
        rec.get("strategy") != expected_name
        or rec.get("tx_count") != 1
        or rec.get("path") != expected_path
    ):
        return False
    executed = rec.get("executed_on_fork")
    passed = rec.get("passed")
    if type(executed) is not bool or type(passed) is not bool:
        return False
    gas_u = rec.get("gas_used")
    cd_b = rec.get("calldata_bytes")
    al_e = rec.get("access_list_entries")
    if type(gas_u) is not int or type(cd_b) is not int or type(al_e) is not int:
        return False
    if gas_u < 0 or cd_b < 0 or al_e < 0:
        return False
    for nn_k in (
        "total_reth_burned_wei",
        "total_eth_owed_wei",
        "total_eth_redeemed_wei",
        "total_bribe_paid_wei",
        "tx_gas_fee_wei",
    ):
        if not _is_dec_str(rec.get(nn_k), pattern=_NONNEG_DEC_RE):
            return False
    for sg_k in ("total_gross_profit_wei", "net_profit_at_execution_wei"):
        if not _is_dec_str(rec.get(sg_k), pattern=_SIGNED_DEC_RE):
            return False
    if not executed:
        return (
            not passed
            and gas_u == 0
            and cd_b == 0
            and rec.get("tx_hash") is None
            and rec.get("status") is None
            and rec.get("total_reth_burned_wei") == "0"
            and rec.get("total_gross_profit_wei") == "0"
        )
    if (
        not _is_nonzero_hash32(rec.get("tx_hash"))
        or type(rec.get("status")) is not int
        or rec["status"] not in (0, 1)
        or gas_u < MIN_TX_GAS
        or cd_b != expected_calldata_bytes
    ):
        return False
    reth_b = int(rec["total_reth_burned_wei"], 10)
    eth_owed = int(rec["total_eth_owed_wei"], 10)
    eth_red = int(rec["total_eth_redeemed_wei"], 10)
    gross_p = int(rec["total_gross_profit_wei"], 10)
    tx_fee = int(rec["tx_gas_fee_wei"], 10)
    if reth_b > max_burn:
        return False
    if passed:
        res_map = rec.get("residuals_wei")
        if (
            rec["status"] != 1
            or rec.get("zero_wei_residuals") is not True
            or rec.get("single_burn_verified") is not True
            or rec.get("tokens_burned_event_count") != 1
            or rec.get("zero_inventory_start") is not True
            or rec.get("executor_reth_after_wei") != "0"
            or rec.get("executor_weth_after_wei") != "0"
            or rec.get("executor_wsteth_after_wei") != "0"
            or not isinstance(res_map, Mapping)
            or not res_map
            or any(v != "0" for v in res_map.values())
            or rec.get("ekubo_pool_id") != expected_ekubo_pool_id
            or gross_p <= 0
            or gross_p != eth_red - eth_owed
            or int(rec["net_profit_at_execution_wei"], 10) != gross_p - tx_fee
        ):
            return False
        if expected_univ4_pool_id is not None:
            thc = rec.get("two_hop_conservation")
            if (
                rec.get("univ4_pool_id") != expected_univ4_pool_id
                or not isinstance(thc, Mapping)
                or thc.get("wsteth_conservation_verified") is not True
            ):
                return False
    return True


def _verify_dual_2tx_record(
    rec: object,
    *,
    expected_direct_ekubo_pool_id: str,
    expected_twohop_ekubo_pool_id: str,
    expected_twohop_univ4_pool_id: str,
    max_burn: int,
    cf_1tx_gas: int,
) -> bool:
    if not isinstance(rec, Mapping):
        return False
    if (
        rec.get("strategy") != STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX
        or rec.get("tx_count") != 2
        or rec.get("paths")
        != ["executeAtomicBurnEkuboPacked", "executeAtomicBurnWstethTwoHopPacked"]
    ):
        return False
    executed = rec.get("executed_on_fork")
    dual_exec = rec.get("dual_split_executed")
    passed = rec.get("passed")
    if (
        type(executed) is not bool
        or type(dual_exec) is not bool
        or executed is not dual_exec
        or type(passed) is not bool
    ):
        return False

    for int_k in (
        "tx1_gas_used",
        "tx2_gas_used",
        "combined_gas_used",
        "tx1_calldata_bytes",
        "tx2_calldata_bytes",
        "combined_calldata_bytes",
        "ekubo_share_bps",
        "wsteth_share_bps",
        "tokens_burned_event_count",
    ):
        v = rec.get(int_k)
        if type(v) is not int or v < 0:
            return False

    g1 = rec["tx1_gas_used"]
    g2 = rec["tx2_gas_used"]
    comb_g = rec["combined_gas_used"]
    if comb_g != g1 + g2:
        return False
    if rec["combined_calldata_bytes"] != rec["tx1_calldata_bytes"] + rec["tx2_calldata_bytes"]:
        return False

    cf_bound = rec.get("counterfactual_1tx_gas_bound")
    if (
        not isinstance(cf_bound, Mapping)
        or cf_bound.get("counterfactual_only") is not True
        or cf_bound.get("counterfactual_1tx_gas_estimate") != cf_1tx_gas
        or cf_bound.get("combined_2tx_gas_used") != comb_g
        or type(cf_bound.get("gas_savings_vs_2tx")) is not int
    ):
        return False
    exp_saved = comb_g - cf_1tx_gas if executed else 0
    if cf_bound["gas_savings_vs_2tx"] != exp_saved:
        return False

    for nn_k in (
        "tx1_reth_burned_wei",
        "tx2_reth_burned_wei",
        "total_reth_burned_wei",
        "total_eth_owed_wei",
        "total_eth_redeemed_wei",
        "total_bribe_paid_wei",
        "total_tx_gas_fee_wei",
    ):
        if not _is_dec_str(rec.get(nn_k), pattern=_NONNEG_DEC_RE):
            return False
    for sg_k in ("total_gross_profit_wei", "net_profit_at_execution_wei"):
        if not _is_dec_str(rec.get(sg_k), pattern=_SIGNED_DEC_RE):
            return False

    if not executed:
        return (
            not passed
            and type(rec.get("skip_reason")) is str
            and bool(rec["skip_reason"])
            and comb_g == 0
            and rec["combined_calldata_bytes"] == 0
            and rec["total_reth_burned_wei"] == "0"
            and rec["total_gross_profit_wei"] == "0"
            and rec.get("tx1") is None
            and rec.get("tx2") is None
        )

    if rec.get("skip_reason") is not None:
        return False
    if (
        g1 < MIN_TX_GAS
        or g2 < MIN_TX_GAS
        or rec["tx1_calldata_bytes"] != ATOMIC_EKUBO_PACKED_CALLDATA_BYTES
        or rec["tx2_calldata_bytes"] != ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
    ):
        return False

    q1 = int(rec["tx1_reth_burned_wei"], 10)
    q2 = int(rec["tx2_reth_burned_wei"], 10)
    q_tot = int(rec["total_reth_burned_wei"], 10)
    if q_tot != q1 + q2 or q_tot > max_burn:
        return False

    tx1 = rec.get("tx1")
    tx2 = rec.get("tx2")
    if not isinstance(tx1, Mapping) or not isinstance(tx2, Mapping):
        return False
    if (
        not _is_nonzero_hash32(tx1.get("tx_hash"))
        or not _is_nonzero_hash32(tx2.get("tx_hash"))
        or tx1["tx_hash"] == tx2["tx_hash"]
        or tx1.get("gas_used") != g1
        or tx2.get("gas_used") != g2
        or tx1.get("calldata_bytes") != ATOMIC_EKUBO_PACKED_CALLDATA_BYTES
        or tx2.get("calldata_bytes") != ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES
        or tx1.get("reth_burned_wei") != rec["tx1_reth_burned_wei"]
        or tx2.get("reth_burned_wei") != rec["tx2_reth_burned_wei"]
    ):
        return False

    if passed:
        if q1 <= 0 or q2 <= 0:
            return False
        exp_ek_bps, exp_ws_bps = _compute_dual_shares_bps(q1, q2)
        if rec["ekubo_share_bps"] != exp_ek_bps or rec["wsteth_share_bps"] != exp_ws_bps:
            return False
        res_map = rec.get("residuals_wei")
        if (
            tx1.get("status") != 1
            or tx2.get("status") != 1
            or type(tx1.get("block_number")) is not int
            or type(tx2.get("block_number")) is not int
            or tx1["block_number"] != tx2["block_number"]
            or type(tx1.get("transaction_index")) is not int
            or type(tx2.get("transaction_index")) is not int
            or tx1["transaction_index"] >= tx2["transaction_index"]
            or type(tx1.get("nonce")) is not int
            or type(tx2.get("nonce")) is not int
            or tx2["nonce"] != tx1["nonce"] + 1
            or rec.get("same_block_verified") is not True
            or rec.get("consecutive_nonces_verified") is not True
            or rec.get("pool_disjointness_verified") is not True
            or rec.get("tx1_ekubo_pool_id") != expected_direct_ekubo_pool_id
            or rec.get("tx2_ekubo_pool_id") != expected_twohop_ekubo_pool_id
            or rec.get("tx2_univ4_pool_id") != expected_twohop_univ4_pool_id
            or rec["tx1_ekubo_pool_id"] == rec["tx2_ekubo_pool_id"]
            or rec.get("tokens_burned_event_count") != 2
            or rec.get("two_tokens_burned_verified") is not True
            or rec.get("zero_inventory_start") is not True
            or rec.get("zero_wei_residuals") is not True
            or rec.get("executor_reth_after_wei") != "0"
            or rec.get("executor_weth_after_wei") != "0"
            or rec.get("executor_wsteth_after_wei") != "0"
            or not isinstance(res_map, Mapping)
            or not res_map
            or any(v != "0" for v in res_map.values())
        ):
            return False
        thc = tx2.get("two_hop_conservation")
        if not isinstance(thc, Mapping) or thc.get("wsteth_conservation_verified") is not True:
            return False
        tot_owed = int(rec["total_eth_owed_wei"], 10)
        tot_red = int(rec["total_eth_redeemed_wei"], 10)
        tot_gross = int(rec["total_gross_profit_wei"], 10)
        tot_fee = int(rec["total_tx_gas_fee_wei"], 10)
        if (
            tot_gross <= 0
            or tot_gross != tot_red - tot_owed
            or int(rec["net_profit_at_execution_wei"], 10) != tot_gross - tot_fee
        ):
            return False
    return True


def _diagnose_input_drill_report(
    payload: object, *, require_all_invariants_passed: bool = True
) -> str | None:
    """Return ``None`` when ``payload`` is a valid 2-tx Osaka drill report, else an error string."""
    if not isinstance(payload, Mapping):
        return "drill report must be a mapping"
    if _contains_float(payload):
        return "drill report contains floating-point value"
    if _has_unlocked_nested_authority(payload):
        return "drill report has unlocked authority flag"
    if payload.get("schema") != DRILL_SCHEMA:
        return f"unexpected drill schema: {payload.get('schema')!r}"
    if (
        payload.get("shadow_only") is not True
        or payload.get("real_state_only") is not False
        or payload.get("raw_signed_tx_redacted") is not True
    ):
        return "drill report failed shadow_only/real_state_only/redaction locks"
    for flag in _AUTHORITY_FLAG_KEYS:
        if payload.get(flag) is not False:
            return f"drill report unlocked authority flag: {flag}"

    digest = payload.get("report_sha256")
    if not _is_sha256(digest):
        return "drill report missing valid report_sha256"
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != digest:
        return "drill report report_sha256 mismatch (tampered)"

    prov = payload.get("fork_provenance")
    if not isinstance(prov, Mapping):
        return "drill report missing fork_provenance"
    if (
        prov.get("chain_id") != ETHEREUM_MAINNET_CHAIN_ID
        or prov.get("hardfork") not in _SUPPORTED_HARDFORKS
        or prov.get("anvil_backend") not in _SUPPORTED_BACKENDS
        or prov.get("pool_disjointness_verified") is not True
        or prov.get("counterfactual_only") is not True
    ):
        return "drill report fork_provenance failed chain/hardfork/disjoint/counterfactual checks"
    for blk_k in ("fork_block_number", "state_block_number"):
        v = prov.get(blk_k)
        if type(v) is not int or v < 1:
            return f"drill report invalid {blk_k}"
    for h_k in (
        "fork_block_hash",
        "state_block_hash",
        "ekubo_direct_pool_id",
        "wsteth_leg1_pool_id",
        "wsteth_leg2_pool_id",
    ):
        if not _is_nonzero_hash32(prov.get(h_k)):
            return f"drill report invalid {h_k}"
    p_ek_direct = str(prov["ekubo_direct_pool_id"])
    p_ws_leg1 = str(prov["wsteth_leg1_pool_id"])
    p_ws_leg2 = str(prov["wsteth_leg2_pool_id"])
    if len({p_ek_direct, p_ws_leg1, p_ws_leg2}) != 3:
        return "drill report pool IDs are not strictly disjoint"
    for sha_k in (
        "reth_code_sha256",
        "ekubo_code_sha256",
        "univ4_code_sha256",
        "weth_code_sha256",
        "wsteth_code_sha256",
    ):
        if not _is_sha256(prov.get(sha_k)):
            return f"drill report invalid {sha_k}"
    for addr_k in (
        "reth_address",
        "ekubo_core_address",
        "univ4_pool_manager_address",
        "weth_address",
        "wsteth_address",
        "atomic_executor_address",
    ):
        av = prov.get(addr_k)
        if type(av) is not str or _LOWER_ADDR_RE.fullmatch(av) is None:
            return f"drill report invalid {addr_k}"

    if (
        not _is_dec_str(prov.get("reth_eth_balance_before_injection_wei"), pattern=_NONNEG_DEC_RE)
        or not _is_dec_str(prov.get("exchange_rate_wad"), pattern=_POS_DEC_RE)
        or not _is_dec_str(prov.get("execution_base_fee_wei"), pattern=_POS_DEC_RE)
        or not _is_dec_str(prov.get("min_dual_leg_reth_wei"), pattern=_POS_DEC_RE)
        or not _is_dec_str(prov.get("bribe_wei"), pattern=_NONNEG_DEC_RE)
    ):
        return "drill report invalid provenance decimal wei string"
    bal_before = int(prov["reth_eth_balance_before_injection_wei"], 10)
    ex_rate = int(prov["exchange_rate_wad"], 10)

    bribe_share_bps = prov.get("bribe_share_bps")
    cf_1tx_gas = prov.get("counterfactual_1tx_gas_estimate")
    if type(bribe_share_bps) is not int or not (0 <= bribe_share_bps <= BPS_DENOM):
        return "drill report invalid bribe_share_bps"
    if type(cf_1tx_gas) is not int or cf_1tx_gas < MIN_TX_GAS:
        return "drill report invalid counterfactual_1tx_gas_estimate"

    raw_surges = prov.get("surge_deposits_eth_wei")
    raw_bfs = prov.get("base_fees_wei")
    if (
        not isinstance(raw_surges, list)
        or not raw_surges
        or len(raw_surges) > MAX_SURGE_COUNT
        or not all(_is_dec_str(x, pattern=_POS_DEC_RE) for x in raw_surges)
    ):
        return "drill report invalid surge_deposits_eth_wei"
    if (
        not isinstance(raw_bfs, list)
        or not raw_bfs
        or not all(_is_dec_str(x, pattern=_POS_DEC_RE) for x in raw_bfs)
    ):
        return "drill report invalid base_fees_wei"
    surges_ints = [int(x, 10) for x in raw_surges]
    bfs_ints = [int(x, 10) for x in raw_bfs]
    if surges_ints != sorted(set(surges_ints)) or bfs_ints != sorted(set(bfs_ints)):
        return "drill report surge/base_fee grid is not strictly ascending and unique"

    per_surges = payload.get("per_surge_results")
    if not isinstance(per_surges, list) or len(per_surges) != len(surges_ints):
        return "drill report per_surge_results length mismatch"

    for idx, (surge, exp_dep) in enumerate(zip(per_surges, surges_ints, strict=True), 1):
        if not isinstance(surge, Mapping):
            return f"drill report per_surge_results[{idx - 1}] not a mapping"
        if surge.get("surge_id") != f"surge_{idx:02d}":
            return f"drill report unexpected surge_id at index {idx - 1}"
        if (
            not _is_dec_str(surge.get("synthetic_surge_deposit_eth_wei"), pattern=_POS_DEC_RE)
            or int(surge["synthetic_surge_deposit_eth_wei"], 10) != exp_dep
            or not _is_dec_str(
                surge.get("reth_eth_balance_after_injection_wei"), pattern=_POS_DEC_RE
            )
            or not _is_dec_str(surge.get("max_burnable_reth_wei"), pattern=_POS_DEC_RE)
        ):
            return f"drill report invalid surge amounts at surge_{idx:02d}"
        bal_after = int(surge["reth_eth_balance_after_injection_wei"], 10)
        max_burn = int(surge["max_burnable_reth_wei"], 10)
        if bal_after != bal_before + exp_dep or max_burn > (bal_after * WAD) // ex_rate:
            return f"drill report balance/max_burnable invariant violation at surge_{idx:02d}"

        strats = surge.get("strategies")
        if not isinstance(strats, Mapping) or set(strats) != _STRATEGY_SET:
            return f"drill report invalid strategies map at surge_{idx:02d}"

        if not _verify_single_1tx_record(
            strats[STRATEGY_EKUBO_DIRECT_1TX],
            expected_name=STRATEGY_EKUBO_DIRECT_1TX,
            expected_path="executeAtomicBurnEkuboPacked",
            expected_calldata_bytes=ATOMIC_EKUBO_PACKED_CALLDATA_BYTES,
            expected_ekubo_pool_id=p_ek_direct,
            expected_univ4_pool_id=None,
            max_burn=max_burn,
        ):
            return f"drill report failed ekubo_direct_only_1tx check at surge_{idx:02d}"
        if not _verify_single_1tx_record(
            strats[STRATEGY_WSTETH_TWO_HOP_1TX],
            expected_name=STRATEGY_WSTETH_TWO_HOP_1TX,
            expected_path="executeAtomicBurnWstethTwoHopPacked",
            expected_calldata_bytes=ATOMIC_WSTETH_TWO_HOP_PACKED_CALLDATA_BYTES,
            expected_ekubo_pool_id=p_ws_leg1,
            expected_univ4_pool_id=p_ws_leg2,
            max_burn=max_burn,
        ):
            return f"drill report failed wsteth_two_hop_only_1tx check at surge_{idx:02d}"
        if not _verify_dual_2tx_record(
            strats[STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX],
            expected_direct_ekubo_pool_id=p_ek_direct,
            expected_twohop_ekubo_pool_id=p_ws_leg1,
            expected_twohop_univ4_pool_id=p_ws_leg2,
            max_burn=max_burn,
            cf_1tx_gas=cf_1tx_gas,
        ):
            return f"drill report failed dual_deep_sequential_2tx check at surge_{idx:02d}"

        exec_any = any(strats[n]["executed_on_fork"] is True for n in STRATEGY_NAMES)
        all_exec_pass = all(
            strats[n]["passed"] is True
            for n in STRATEGY_NAMES
            if strats[n]["executed_on_fork"] is True
        )
        if surge.get("surge_passed") is not bool(exec_any and all_exec_pass):
            return f"drill report surge_passed mismatch at surge_{idx:02d}"

        table = surge.get("multi_base_fee_comparison")
        if not isinstance(table, list):
            return f"drill report multi_base_fee_comparison missing at surge_{idx:02d}"
        expected_table = _recompute_surge_multi_base_fee_comparison(
            strategies=strats,
            base_fees_wei=bfs_ints,
            bribe_share_bps=bribe_share_bps,
            counterfactual_1tx_gas_estimate=cf_1tx_gas,
        )
        if canonical_json(table) != canonical_json(expected_table):
            return f"drill report multi_base_fee_comparison mismatch at surge_{idx:02d}"

    expected_summary = _recompute_drill_summary(
        per_surge_results=per_surges,
        base_fees_wei=bfs_ints,
        counterfactual_1tx_gas_estimate=cf_1tx_gas,
    )
    if (
        payload.get("all_surges_passed") is not expected_summary["all_surges_passed"]
        or payload.get("all_invariants_passed") is not expected_summary["all_invariants_passed"]
    ):
        return "drill report top-level pass flags disagree with summary"
    if payload.get("summary") != expected_summary:
        return "drill report summary mismatch"

    if require_all_invariants_passed and (
        payload.get("all_surges_passed") is not True
        or payload.get("all_invariants_passed") is not True
        or expected_summary["all_zero_wei_residuals"] is not True
        or expected_summary["all_pool_disjointness_verified"] is not True
        or expected_summary["all_same_block_verified"] is not True
        or expected_summary["all_two_tokens_burned_verified"] is not True
    ):
        return "drill report failed invariants (all_invariants_passed must be True)"
    return None


def verify_input_dual_deep_2tx_drill_report(
    payload: object, *, require_all_invariants_passed: bool = True
) -> bool:
    """Fail-closed verifier for input ``oasis.reth-dual-deep-2tx-osaka-drill.v1`` reports."""
    return (
        _diagnose_input_drill_report(
            payload, require_all_invariants_passed=require_all_invariants_passed
        )
        is None
    )


# ---------------------------------------------------------------------------
# Architectural verdict rationale & sealing
# ---------------------------------------------------------------------------


def _build_architectural_verdict_rationale(
    *,
    blocks_evaluated_count: int,
    total_cells_evaluated: int,
    dual_2tx_wins_total: int,
    dual_2tx_win_rate_bps: int,
    worst_case_dual_2tx_gain_wei: int,
    best_case_dual_2tx_gain_wei: int,
    max_counterfactual_1tx_gas_savings_wei: int,
    recommend_1tx_savings_threshold_wei: int,
    recommend_new_1tx_contract_entrypoint: bool,
) -> str:
    cf_eth = format_fixed_decimal(
        max_counterfactual_1tx_gas_savings_wei, decimals=18, frac_digits=6
    )
    thresh_eth = format_fixed_decimal(
        recommend_1tx_savings_threshold_wei, decimals=18, frac_digits=6
    )
    if recommend_new_1tx_contract_entrypoint:
        return (
            f"Across {blocks_evaluated_count} pinned block(s) ({total_cells_evaluated} cells, "
            f"2-tx wins {dual_2tx_wins_total}/{total_cells_evaluated} = "
            f"{_format_bps_pct(dual_2tx_win_rate_bps)}), counterfactual 1-tx gas savings reach "
            f"{cf_eth} ETH (>= threshold {thresh_eth} ETH, counterfactual_only); review "
            "dedicated 1-tx contract entrypoint economics against EIP-170 bytecode margin before "
            "any Solidity change."
        )
    return (
        f"Across {blocks_evaluated_count} pinned block(s) ({total_cells_evaluated} cells, "
        f"2-tx wins {dual_2tx_wins_total}/{total_cells_evaluated} = "
        f"{_format_bps_pct(dual_2tx_win_rate_bps)}), worst-case 2-tx gain is "
        f"{_format_signed_eth(worst_case_dual_2tx_gain_wei)} ETH and best-case is "
        f"{_format_signed_eth(best_case_dual_2tx_gain_wei)} ETH; counterfactual 1-tx gas savings "
        f"cap at {cf_eth} ETH (< threshold {thresh_eth} ETH, counterfactual_only), so preserve "
        "EIP-170 bytecode headroom and use unmodified 2-tx sequential execution."
    )


def seal_dual_deep_multiblock_replay_report(body: Mapping[str, Any]) -> dict[str, Any]:
    """Attach canonical ``report_sha256`` to a float-free, authority-locked report body."""
    if _contains_float(body):
        raise ValueError("cannot seal multiblock report containing floats")
    if _has_unlocked_nested_authority(body):
        raise ValueError("cannot seal multiblock report with unlocked authority flags")
    clean = {k: v for k, v in body.items() if k != "report_sha256"}
    return {**clean, "report_sha256": sha256_hex(canonical_json(clean))}


# ---------------------------------------------------------------------------
# Multi-block pure-integer aggregator
# ---------------------------------------------------------------------------


def aggregate_dual_deep_2tx_drills(
    drill_reports: Sequence[Mapping[str, Any]],
    *,
    recommend_1tx_savings_threshold_wei: int = DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI,
    source_file_sha256s: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Aggregate ``1..32`` verified distinct-block 2-tx Osaka drills into a sealed report."""
    if isinstance(drill_reports, str | bytes | bytearray | Mapping) or not isinstance(
        drill_reports, Sequence
    ):
        raise TypeError("drill_reports must be a sequence of verified drill report mappings")

    n_reports = len(drill_reports)
    if n_reports < MIN_BLOCKS or n_reports > MAX_BLOCKS:
        raise ValueError(
            f"drill_reports must contain between {MIN_BLOCKS} and {MAX_BLOCKS} reports, "
            f"got {n_reports}"
        )

    threshold_wei = _require_strict_int(
        recommend_1tx_savings_threshold_wei,
        "recommend_1tx_savings_threshold_wei",
        low=1,
    )

    validated_file_shas: list[str | None]
    if source_file_sha256s is None:
        validated_file_shas = [None] * n_reports
    else:
        if isinstance(source_file_sha256s, str | bytes | bytearray) or not isinstance(
            source_file_sha256s, Sequence
        ):
            raise TypeError("source_file_sha256s must be a sequence of SHA-256 hex strings")
        if len(source_file_sha256s) != n_reports:
            raise ValueError(
                f"source_file_sha256s length ({len(source_file_sha256s)}) must match "
                f"drill_reports length ({n_reports})"
            )
        validated_file_shas = []
        for idx, file_sha in enumerate(source_file_sha256s):
            if not _is_sha256(file_sha):
                raise ValueError(f"source_file_sha256s[{idx}] must be a 64-char lowercase SHA-256")
            validated_file_shas.append(file_sha)

    # 1. Fail-closed verification of every input drill + cross-drill consistency checks.
    paired_drills: list[tuple[int, Mapping[str, Any], str | None]] = []
    seen_blocks: set[int] = set()
    ref_surges: list[str] | None = None
    ref_base_fees: list[str] | None = None
    ref_cf_gas: int | None = None

    for idx, (drill, fsha) in enumerate(zip(drill_reports, validated_file_shas, strict=True)):
        err = _diagnose_input_drill_report(drill, require_all_invariants_passed=True)
        if err is not None:
            raise ValueError(f"drill_reports[{idx}] rejected: {err}")

        prov = drill["fork_provenance"]
        blk_num = int(prov["fork_block_number"])
        if blk_num in seen_blocks:
            raise ValueError(f"duplicate fork_block_number detected across drills: {blk_num}")
        seen_blocks.add(blk_num)

        surges = list(prov["surge_deposits_eth_wei"])
        bfs = list(prov["base_fees_wei"])
        cf_gas = int(prov["counterfactual_1tx_gas_estimate"])

        if ref_surges is None:
            ref_surges = surges
            ref_base_fees = bfs
            ref_cf_gas = cf_gas
        else:
            if surges != ref_surges:
                raise ValueError(
                    f"mismatched surge_deposits_eth_wei grid at block {blk_num}: "
                    f"{surges} != {ref_surges}"
                )
            if bfs != ref_base_fees:
                raise ValueError(
                    f"mismatched base_fees_wei grid at block {blk_num}: {bfs} != {ref_base_fees}"
                )
            if cf_gas != ref_cf_gas:
                raise ValueError(
                    f"mismatched counterfactual_1tx_gas_estimate at block {blk_num}: "
                    f"{cf_gas} != {ref_cf_gas}"
                )

        paired_drills.append((blk_num, drill, fsha))

    if ref_surges is None or ref_base_fees is None or ref_cf_gas is None:
        raise RuntimeError("unreachable empty drill reference state")

    # Sort deterministically by fork_block_number ascending.
    paired_drills.sort(key=lambda item: item[0])

    surge_count = len(ref_surges)
    base_fee_count = len(ref_base_fees)
    cells_per_block = surge_count * base_fee_count

    # 2. Compute per-block summaries & accumulate global totals/tails.
    per_block_summaries: list[dict[str, Any]] = []
    source_drill_sha256s: list[str] = []
    sorted_file_shas: list[str] = []

    dual_2tx_wins_total = 0
    ekubo_1tx_wins_total = 0
    wsteth_1tx_wins_total = 0
    none_profitable_total = 0
    all_cell_gains: list[int] = []
    all_executed_combined_gas: list[int] = []
    global_max_cf_savings = 0

    for blk_num, drill, fsha in paired_drills:
        prov = drill["fork_provenance"]
        summary = drill["summary"]
        drill_sha = str(drill["report_sha256"])
        source_drill_sha256s.append(drill_sha)
        if fsha is not None:
            sorted_file_shas.append(fsha)

        block_gains: list[int] = []
        block_exec_gas: list[int] = []
        block_max_cf = 0
        blk_dual_wins = 0
        blk_ekubo_wins = 0
        blk_wsteth_wins = 0
        blk_none_prof = 0

        for surge in drill["per_surge_results"]:
            du = surge["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
            if du["dual_split_executed"] is True:
                g = int(du["combined_gas_used"])
                block_exec_gas.append(g)
                all_executed_combined_gas.append(g)

            for row in surge["multi_base_fee_comparison"]:
                w = str(row["winner_strategy"])
                if w == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
                    blk_dual_wins += 1
                elif w == STRATEGY_EKUBO_DIRECT_1TX:
                    blk_ekubo_wins += 1
                elif w == STRATEGY_WSTETH_TWO_HOP_1TX:
                    blk_wsteth_wins += 1
                elif w == WINNER_NONE_PROFITABLE:
                    blk_none_prof += 1
                else:
                    raise ValueError(f"unexpected winner_strategy at block {blk_num}: {w!r}")

                gain = int(row["dual_2tx_gain_vs_best_single_wei"], 10)
                block_gains.append(gain)
                all_cell_gains.append(gain)

                cf_sav = int(row["counterfactual_1tx_gas_savings"]["gas_savings_wei"], 10)
                if cf_sav > block_max_cf:
                    block_max_cf = cf_sav

        if not block_exec_gas:
            raise ValueError(f"block {blk_num} executed zero dual-deep 2-tx splits")

        if block_max_cf > global_max_cf_savings:
            global_max_cf_savings = block_max_cf

        dual_2tx_wins_total += blk_dual_wins
        ekubo_1tx_wins_total += blk_ekubo_wins
        wsteth_1tx_wins_total += blk_wsteth_wins
        none_profitable_total += blk_none_prof

        per_block_summaries.append(
            {
                "fork_block_number": blk_num,
                "fork_block_hash": str(prov["fork_block_hash"]),
                "source_drill_sha256": drill_sha,
                "source_drill_file_sha256": fsha,
                "hardfork": str(prov["hardfork"]),
                "anvil_backend": str(prov["anvil_backend"]),
                "exchange_rate_wad": str(prov["exchange_rate_wad"]),
                "surges_passed_count": int(summary["surges_passed_count"]),
                "dual_splits_executed_count": len(block_exec_gas),
                "dual_2tx_wins_count": blk_dual_wins,
                "ekubo_1tx_wins_count": blk_ekubo_wins,
                "wsteth_1tx_wins_count": blk_wsteth_wins,
                "none_profitable_count": blk_none_prof,
                "total_cells_count": cells_per_block,
                "dual_2tx_win_rate_bps": compute_win_rate_bps(blk_dual_wins, cells_per_block),
                "max_dual_2tx_gain_vs_best_single_wei": str(max(block_gains)),
                "min_dual_2tx_gain_vs_best_single_wei": str(min(block_gains)),
                "max_counterfactual_1tx_gas_savings_wei": str(block_max_cf),
                "combined_gas_min": min(block_exec_gas),
                "combined_gas_max": max(block_exec_gas),
            }
        )

    # 3. Compute per-surge cross-block distributions across every base fee.
    per_surge_distributions: list[dict[str, Any]] = []
    for surge_idx, dep_str in enumerate(ref_surges):
        surge_id = f"surge_{surge_idx + 1:02d}"
        surge_exec_gas: list[int] = []
        surge_exec_ek_bps: list[int] = []

        for _blk_num, drill, _fsha in paired_drills:
            surge_rec = drill["per_surge_results"][surge_idx]
            du = surge_rec["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]
            if du["dual_split_executed"] is True:
                surge_exec_gas.append(int(du["combined_gas_used"]))
                surge_exec_ek_bps.append(int(du["ekubo_share_bps"]))

        if surge_exec_gas:
            s_gas_min = min(surge_exec_gas)
            s_gas_med = integer_median(surge_exec_gas)
            s_gas_max = max(surge_exec_gas)
            s_ek_min = min(surge_exec_ek_bps)
            s_ek_med = integer_median(surge_exec_ek_bps)
            s_ek_max = max(surge_exec_ek_bps)
        else:
            s_gas_min = 0
            s_gas_med = 0
            s_gas_max = 0
            s_ek_min = 0
            s_ek_med = 0
            s_ek_max = 0

        per_bf_rows: list[dict[str, Any]] = []
        for bf_idx, bf_str in enumerate(ref_base_fees):
            bf_int = int(bf_str, 10)
            cell_dual_wins = 0
            cell_ek_wins = 0
            cell_ws_wins = 0
            cell_none = 0
            gains: list[int] = []
            nets: list[int] = []
            cell_max_cf = 0

            for _blk_num, drill, _fsha in paired_drills:
                row = drill["per_surge_results"][surge_idx]["multi_base_fee_comparison"][bf_idx]
                w = str(row["winner_strategy"])
                if w == STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX:
                    cell_dual_wins += 1
                elif w == STRATEGY_EKUBO_DIRECT_1TX:
                    cell_ek_wins += 1
                elif w == STRATEGY_WSTETH_TWO_HOP_1TX:
                    cell_ws_wins += 1
                else:
                    cell_none += 1

                gains.append(int(row["dual_2tx_gain_vs_best_single_wei"], 10))
                nets.append(
                    int(row["strategies"][STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX]["net_profit_wei"], 10)
                )
                cf_sav = int(row["counterfactual_1tx_gas_savings"]["gas_savings_wei"], 10)
                if cf_sav > cell_max_cf:
                    cell_max_cf = cf_sav

            per_bf_rows.append(
                {
                    "base_fee_wei": bf_str,
                    "base_fee_gwei_display": format_base_fee_gwei(bf_int),
                    "blocks_count": n_reports,
                    "dual_2tx_wins_count": cell_dual_wins,
                    "dual_2tx_win_rate_bps": compute_win_rate_bps(cell_dual_wins, n_reports),
                    "ekubo_1tx_wins_count": cell_ek_wins,
                    "wsteth_1tx_wins_count": cell_ws_wins,
                    "none_profitable_count": cell_none,
                    "dual_2tx_gain_min_wei": str(min(gains)),
                    "dual_2tx_gain_median_wei": str(integer_median(gains)),
                    "dual_2tx_gain_max_wei": str(max(gains)),
                    "dual_2tx_net_profit_min_wei": str(min(nets)),
                    "dual_2tx_net_profit_median_wei": str(integer_median(nets)),
                    "dual_2tx_net_profit_max_wei": str(max(nets)),
                    "combined_gas_min": s_gas_min,
                    "combined_gas_median": s_gas_med,
                    "combined_gas_max": s_gas_max,
                    "ekubo_share_bps_min": s_ek_min,
                    "ekubo_share_bps_median": s_ek_med,
                    "ekubo_share_bps_max": s_ek_max,
                    "max_counterfactual_1tx_gas_savings_wei": str(cell_max_cf),
                    "counterfactual_only": True,
                }
            )

        per_surge_distributions.append(
            {
                "surge_id": surge_id,
                "surge_deposit_eth_wei": dep_str,
                "blocks_count": n_reports,
                "dual_splits_executed_count": len(surge_exec_gas),
                "combined_gas_min": s_gas_min,
                "combined_gas_median": s_gas_med,
                "combined_gas_max": s_gas_max,
                "ekubo_share_bps_min": s_ek_min,
                "ekubo_share_bps_median": s_ek_med,
                "ekubo_share_bps_max": s_ek_max,
                "lowest_base_fee_headline": dict(per_bf_rows[0]),
                "highest_base_fee_headline": dict(per_bf_rows[-1]),
                "per_base_fee": per_bf_rows,
            }
        )

    # 4. Global summary, tail extrema & architectural EIP-170 verdict.
    block_min = paired_drills[0][0]
    block_max = paired_drills[-1][0]
    block_span = block_max - block_min
    total_cells_evaluated = n_reports * cells_per_block
    dual_2tx_win_rate_bps = compute_win_rate_bps(dual_2tx_wins_total, total_cells_evaluated)
    worst_gain = min(all_cell_gains)
    best_gain = max(all_cell_gains)

    recommend_1tx = global_max_cf_savings >= threshold_wei
    verdict = VERDICT_REVIEW_1TX_ENTRYPOINT if recommend_1tx else VERDICT_PRESERVE_EIP170_USE_2TX
    rationale = _build_architectural_verdict_rationale(
        blocks_evaluated_count=n_reports,
        total_cells_evaluated=total_cells_evaluated,
        dual_2tx_wins_total=dual_2tx_wins_total,
        dual_2tx_win_rate_bps=dual_2tx_win_rate_bps,
        worst_case_dual_2tx_gain_wei=worst_gain,
        best_case_dual_2tx_gain_wei=best_gain,
        max_counterfactual_1tx_gas_savings_wei=global_max_cf_savings,
        recommend_1tx_savings_threshold_wei=threshold_wei,
        recommend_new_1tx_contract_entrypoint=recommend_1tx,
    )

    provenance: dict[str, Any] = {
        "chain_id": ETHEREUM_MAINNET_CHAIN_ID,
        "source_drill_schema": DRILL_SCHEMA,
        "source_drill_count": n_reports,
        "source_drill_sha256s": source_drill_sha256s,
        "source_drill_file_sha256s": None if source_file_sha256s is None else sorted_file_shas,
        "source_drills_digest_sha256": sha256_hex(canonical_json(source_drill_sha256s)),
        "surge_deposits_eth_wei": ref_surges,
        "base_fees_wei": ref_base_fees,
        "counterfactual_1tx_gas_estimate": ref_cf_gas,
        "counterfactual_only": True,
        "median_formula": MEDIAN_FORMULA,
        "win_rate_bps_formula": WIN_RATE_BPS_FORMULA,
    }

    summary_doc: dict[str, Any] = {
        **_locked_flags(),
        "blocks_evaluated_count": n_reports,
        "block_number_min": block_min,
        "block_number_max": block_max,
        "block_span": block_span,
        "surge_count": surge_count,
        "base_fee_count": base_fee_count,
        "total_cells_evaluated": total_cells_evaluated,
        "dual_2tx_wins_total": dual_2tx_wins_total,
        "dual_2tx_win_rate_bps": dual_2tx_win_rate_bps,
        "ekubo_1tx_wins_total": ekubo_1tx_wins_total,
        "wsteth_1tx_wins_total": wsteth_1tx_wins_total,
        "none_profitable_total": none_profitable_total,
        "all_blocks_invariants_passed": True,
        "combined_gas_min": min(all_executed_combined_gas),
        "combined_gas_median": integer_median(all_executed_combined_gas),
        "combined_gas_max": max(all_executed_combined_gas),
        "worst_case_dual_2tx_gain_wei": str(worst_gain),
        "best_case_dual_2tx_gain_wei": str(best_gain),
        "counterfactual_only": True,
        "counterfactual_1tx_gas_estimate": ref_cf_gas,
        "max_counterfactual_1tx_gas_savings_wei": str(global_max_cf_savings),
        "recommend_1tx_savings_threshold_wei": str(threshold_wei),
        "recommend_new_1tx_contract_entrypoint": recommend_1tx,
        "architectural_verdict": verdict,
        "architectural_verdict_rationale": rationale,
    }

    report = seal_dual_deep_multiblock_replay_report(
        {
            "schema": MULTIBLOCK_REPLAY_SCHEMA,
            "disclaimer": DISCLAIMER,
            **_locked_flags(),
            "provenance": provenance,
            "per_block_summaries": per_block_summaries,
            "per_surge_distributions": per_surge_distributions,
            "summary": summary_doc,
        }
    )
    if not verify_dual_deep_multiblock_replay_report(report):
        raise RuntimeError(
            "internal self-verification failed for dual-deep multiblock replay report"
        )
    return report


# ---------------------------------------------------------------------------
# Fail-closed verifier for oasis.reth-dual-deep-multiblock-replay.v1
# ---------------------------------------------------------------------------


def _check_ordered_triplet(lo: int, med: int, hi: int, *, n: int) -> bool:
    if not (lo <= med <= hi):
        return False
    if n == 1 and not (lo == med == hi):
        return False
    return not (n == 2 and med != (lo + hi) // 2)


def verify_dual_deep_multiblock_replay_report(payload: object) -> bool:
    """Fail-closed verifier for ``oasis.reth-dual-deep-multiblock-replay.v1`` reports."""
    if not isinstance(payload, Mapping):
        return False
    if set(payload) != _REPORT_KEYS:
        return False
    if _contains_float(payload) or _has_unlocked_nested_authority(payload):
        return False

    if (
        payload.get("schema") != MULTIBLOCK_REPLAY_SCHEMA
        or type(payload.get("disclaimer")) is not str
        or not payload["disclaimer"]
        or payload.get("shadow_only") is not True
        or payload.get("real_state_only") is not False
        or payload.get("raw_signed_tx_redacted") is not True
    ):
        return False
    for flag in _AUTHORITY_FLAG_KEYS:
        if payload.get(flag) is not False:
            return False

    digest = payload.get("report_sha256")
    if not _is_sha256(digest):
        return False
    body = {k: v for k, v in payload.items() if k != "report_sha256"}
    if sha256_hex(canonical_json(body)) != digest:
        return False

    # 1. Verify provenance.
    prov = payload.get("provenance")
    if not isinstance(prov, Mapping) or set(prov) != _PROVENANCE_KEYS:
        return False
    if (
        prov["chain_id"] != ETHEREUM_MAINNET_CHAIN_ID
        or prov["source_drill_schema"] != DRILL_SCHEMA
        or prov["counterfactual_only"] is not True
        or prov["median_formula"] != MEDIAN_FORMULA
        or prov["win_rate_bps_formula"] != WIN_RATE_BPS_FORMULA
    ):
        return False

    n_blocks = prov["source_drill_count"]
    cf_gas = prov["counterfactual_1tx_gas_estimate"]
    if type(n_blocks) is not int or not (MIN_BLOCKS <= n_blocks <= MAX_BLOCKS):
        return False
    if type(cf_gas) is not int or cf_gas < MIN_TX_GAS:
        return False

    drill_shas = prov["source_drill_sha256s"]
    if (
        not isinstance(drill_shas, list)
        or len(drill_shas) != n_blocks
        or not all(_is_sha256(s) for s in drill_shas)
        or len(set(drill_shas)) != n_blocks
    ):
        return False
    if prov["source_drills_digest_sha256"] != sha256_hex(canonical_json(drill_shas)):
        return False

    file_shas = prov["source_drill_file_sha256s"]
    if file_shas is not None and (
        not isinstance(file_shas, list)
        or len(file_shas) != n_blocks
        or not all(_is_sha256(s) for s in file_shas)
    ):
        return False

    raw_surges = prov["surge_deposits_eth_wei"]
    raw_bfs = prov["base_fees_wei"]
    if (
        not isinstance(raw_surges, list)
        or not (1 <= len(raw_surges) <= MAX_SURGE_COUNT)
        or not all(_is_dec_str(s, pattern=_POS_DEC_RE) for s in raw_surges)
    ):
        return False
    if (
        not isinstance(raw_bfs, list)
        or not raw_bfs
        or not all(_is_dec_str(b, pattern=_POS_DEC_RE) for b in raw_bfs)
    ):
        return False
    surge_ints = [int(s, 10) for s in raw_surges]
    bf_ints = [int(b, 10) for b in raw_bfs]
    if surge_ints != sorted(set(surge_ints)) or bf_ints != sorted(set(bf_ints)):
        return False

    surge_count = len(surge_ints)
    bf_count = len(bf_ints)
    cells_per_block = surge_count * bf_count
    total_cells_expected = n_blocks * cells_per_block

    # 2. Verify per_block_summaries (strictly ascending block numbers, consistent counts & bounds).
    blocks = payload.get("per_block_summaries")
    if not isinstance(blocks, list) or len(blocks) != n_blocks:
        return False

    prev_blk: int | None = None
    blk_dual_sum = 0
    blk_ek_sum = 0
    blk_ws_sum = 0
    blk_none_sum = 0
    blk_exec_splits_sum = 0
    blk_gain_mins: list[int] = []
    blk_gain_maxs: list[int] = []
    blk_cf_maxs: list[int] = []
    blk_gas_mins: list[int] = []
    blk_gas_maxs: list[int] = []

    for idx, row in enumerate(blocks):
        if not isinstance(row, Mapping) or set(row) != _BLOCK_SUMMARY_KEYS:
            return False
        blk_num = row["fork_block_number"]
        if type(blk_num) is not int or blk_num < 1:
            return False
        if prev_blk is not None and blk_num <= prev_blk:
            return False
        prev_blk = blk_num

        if not _is_nonzero_hash32(row["fork_block_hash"]):
            return False
        if row["source_drill_sha256"] != drill_shas[idx]:
            return False
        exp_fsha = None if file_shas is None else file_shas[idx]
        if row["source_drill_file_sha256"] != exp_fsha:
            return False
        if (
            row["hardfork"] not in _SUPPORTED_HARDFORKS
            or row["anvil_backend"] not in _SUPPORTED_BACKENDS
            or not _is_dec_str(row["exchange_rate_wad"], pattern=_POS_DEC_RE)
        ):
            return False

        for int_k in (
            "surges_passed_count",
            "dual_splits_executed_count",
            "dual_2tx_wins_count",
            "ekubo_1tx_wins_count",
            "wsteth_1tx_wins_count",
            "none_profitable_count",
            "total_cells_count",
            "dual_2tx_win_rate_bps",
            "combined_gas_min",
            "combined_gas_max",
        ):
            if type(row[int_k]) is not int or row[int_k] < 0:
                return False

        if (
            row["surges_passed_count"] != surge_count
            or not (1 <= row["dual_splits_executed_count"] <= surge_count)
            or row["total_cells_count"] != cells_per_block
        ):
            return False
        win_sum = (
            row["dual_2tx_wins_count"]
            + row["ekubo_1tx_wins_count"]
            + row["wsteth_1tx_wins_count"]
            + row["none_profitable_count"]
        )
        if win_sum != cells_per_block:
            return False
        if row["dual_2tx_win_rate_bps"] != (row["dual_2tx_wins_count"] * BPS_DENOM) // win_sum:
            return False

        if (
            not _is_dec_str(row["max_dual_2tx_gain_vs_best_single_wei"], pattern=_SIGNED_DEC_RE)
            or not _is_dec_str(row["min_dual_2tx_gain_vs_best_single_wei"], pattern=_SIGNED_DEC_RE)
            or not _is_dec_str(
                row["max_counterfactual_1tx_gas_savings_wei"], pattern=_NONNEG_DEC_RE
            )
        ):
            return False
        b_gmin = int(row["min_dual_2tx_gain_vs_best_single_wei"], 10)
        b_gmax = int(row["max_dual_2tx_gain_vs_best_single_wei"], 10)
        b_cf = int(row["max_counterfactual_1tx_gas_savings_wei"], 10)
        if b_gmin > b_gmax:
            return False

        g_lo = row["combined_gas_min"]
        g_hi = row["combined_gas_max"]
        if g_lo < 2 * MIN_TX_GAS or g_lo > g_hi:
            return False
        if row["dual_splits_executed_count"] == 1 and g_lo != g_hi:
            return False
        # Block max counterfactual savings equals max(0, (g_hi - cf_gas) * max(bf_ints))
        exp_blk_cf = max(0, (g_hi - cf_gas) * bf_ints[-1])
        if b_cf != exp_blk_cf:
            return False

        blk_dual_sum += row["dual_2tx_wins_count"]
        blk_ek_sum += row["ekubo_1tx_wins_count"]
        blk_ws_sum += row["wsteth_1tx_wins_count"]
        blk_none_sum += row["none_profitable_count"]
        blk_exec_splits_sum += row["dual_splits_executed_count"]
        blk_gain_mins.append(b_gmin)
        blk_gain_maxs.append(b_gmax)
        blk_cf_maxs.append(b_cf)
        blk_gas_mins.append(g_lo)
        blk_gas_maxs.append(g_hi)

    # 3. Verify per_surge_distributions & 3-way reconciliation with per_block_summaries.
    dists = payload.get("per_surge_distributions")
    if not isinstance(dists, list) or len(dists) != surge_count:
        return False

    dist_dual_sum = 0
    dist_ek_sum = 0
    dist_ws_sum = 0
    dist_none_sum = 0
    dist_exec_splits_sum = 0
    dist_gain_mins: list[int] = []
    dist_gain_maxs: list[int] = []
    dist_cf_maxs: list[int] = []
    dist_gas_mins: list[int] = []
    dist_gas_maxs: list[int] = []

    for s_idx, dist in enumerate(dists):
        if not isinstance(dist, Mapping) or set(dist) != _SURGE_DIST_KEYS:
            return False
        if (
            dist["surge_id"] != f"surge_{s_idx + 1:02d}"
            or dist["surge_deposit_eth_wei"] != raw_surges[s_idx]
            or dist["blocks_count"] != n_blocks
        ):
            return False

        for int_k in (
            "dual_splits_executed_count",
            "combined_gas_min",
            "combined_gas_median",
            "combined_gas_max",
            "ekubo_share_bps_min",
            "ekubo_share_bps_median",
            "ekubo_share_bps_max",
        ):
            if type(dist[int_k]) is not int or dist[int_k] < 0:
                return False

        exec_n = dist["dual_splits_executed_count"]
        if not (0 <= exec_n <= n_blocks):
            return False
        dist_exec_splits_sum += exec_n

        sg_lo = dist["combined_gas_min"]
        sg_med = dist["combined_gas_median"]
        sg_hi = dist["combined_gas_max"]
        ek_lo = dist["ekubo_share_bps_min"]
        ek_med = dist["ekubo_share_bps_median"]
        ek_hi = dist["ekubo_share_bps_max"]

        if exec_n == 0:
            if not (sg_lo == sg_med == sg_hi == 0 and ek_lo == ek_med == ek_hi == 0):
                return False
        else:
            if sg_lo < 2 * MIN_TX_GAS or not _check_ordered_triplet(sg_lo, sg_med, sg_hi, n=exec_n):
                return False
            if ek_hi > BPS_DENOM or not _check_ordered_triplet(ek_lo, ek_med, ek_hi, n=exec_n):
                return False
            dist_gas_mins.append(sg_lo)
            dist_gas_maxs.append(sg_hi)

        per_bf = dist["per_base_fee"]
        if not isinstance(per_bf, list) or len(per_bf) != bf_count:
            return False

        for bf_idx, cell in enumerate(per_bf):
            if not isinstance(cell, Mapping) or set(cell) != _SURGE_BF_CELL_KEYS:
                return False
            bf_int = bf_ints[bf_idx]
            if (
                cell["base_fee_wei"] != raw_bfs[bf_idx]
                or cell["base_fee_gwei_display"] != format_base_fee_gwei(bf_int)
                or cell["blocks_count"] != n_blocks
                or cell["counterfactual_only"] is not True
            ):
                return False

            for int_k in (
                "dual_2tx_wins_count",
                "dual_2tx_win_rate_bps",
                "ekubo_1tx_wins_count",
                "wsteth_1tx_wins_count",
                "none_profitable_count",
                "combined_gas_min",
                "combined_gas_median",
                "combined_gas_max",
                "ekubo_share_bps_min",
                "ekubo_share_bps_median",
                "ekubo_share_bps_max",
            ):
                if type(cell[int_k]) is not int or cell[int_k] < 0:
                    return False

            if (
                cell["dual_2tx_wins_count"]
                + cell["ekubo_1tx_wins_count"]
                + cell["wsteth_1tx_wins_count"]
                + cell["none_profitable_count"]
                != n_blocks
            ):
                return False
            expected_cell_bps = (cell["dual_2tx_wins_count"] * BPS_DENOM) // n_blocks
            if cell["dual_2tx_win_rate_bps"] != expected_cell_bps:
                return False

            if (
                cell["combined_gas_min"] != sg_lo
                or cell["combined_gas_median"] != sg_med
                or cell["combined_gas_max"] != sg_hi
                or cell["ekubo_share_bps_min"] != ek_lo
                or cell["ekubo_share_bps_median"] != ek_med
                or cell["ekubo_share_bps_max"] != ek_hi
            ):
                return False

            for sg_k in (
                "dual_2tx_gain_min_wei",
                "dual_2tx_gain_median_wei",
                "dual_2tx_gain_max_wei",
                "dual_2tx_net_profit_min_wei",
                "dual_2tx_net_profit_median_wei",
                "dual_2tx_net_profit_max_wei",
            ):
                if not _is_dec_str(cell[sg_k], pattern=_SIGNED_DEC_RE):
                    return False
            if not _is_dec_str(
                cell["max_counterfactual_1tx_gas_savings_wei"], pattern=_NONNEG_DEC_RE
            ):
                return False

            cg_lo = int(cell["dual_2tx_gain_min_wei"], 10)
            cg_med = int(cell["dual_2tx_gain_median_wei"], 10)
            cg_hi = int(cell["dual_2tx_gain_max_wei"], 10)
            if not _check_ordered_triplet(cg_lo, cg_med, cg_hi, n=n_blocks):
                return False

            cn_lo = int(cell["dual_2tx_net_profit_min_wei"], 10)
            cn_med = int(cell["dual_2tx_net_profit_median_wei"], 10)
            cn_hi = int(cell["dual_2tx_net_profit_max_wei"], 10)
            if not _check_ordered_triplet(cn_lo, cn_med, cn_hi, n=n_blocks):
                return False

            c_cf = int(cell["max_counterfactual_1tx_gas_savings_wei"], 10)
            exp_c_cf = max(0, (sg_hi - cf_gas) * bf_int) if exec_n >= 1 else 0
            if c_cf != exp_c_cf:
                return False

            dist_dual_sum += cell["dual_2tx_wins_count"]
            dist_ek_sum += cell["ekubo_1tx_wins_count"]
            dist_ws_sum += cell["wsteth_1tx_wins_count"]
            dist_none_sum += cell["none_profitable_count"]
            dist_gain_mins.append(cg_lo)
            dist_gain_maxs.append(cg_hi)
            dist_cf_maxs.append(c_cf)

        if dist["lowest_base_fee_headline"] != per_bf[0]:
            return False
        if dist["highest_base_fee_headline"] != per_bf[-1]:
            return False

    # 4. Cross-reconcile blocks vs distributions.
    if (
        blk_dual_sum != dist_dual_sum
        or blk_ek_sum != dist_ek_sum
        or blk_ws_sum != dist_ws_sum
        or blk_none_sum != dist_none_sum
        or blk_exec_splits_sum != dist_exec_splits_sum
        or blk_exec_splits_sum < n_blocks
        or not dist_gas_mins
        or min(blk_gain_mins) != min(dist_gain_mins)
        or max(blk_gain_maxs) != max(dist_gain_maxs)
        or max(blk_cf_maxs) != max(dist_cf_maxs)
        or min(blk_gas_mins) != min(dist_gas_mins)
        or max(blk_gas_maxs) != max(dist_gas_maxs)
    ):
        return False

    # 5. Verify summary.
    summary = payload.get("summary")
    if not isinstance(summary, Mapping) or set(summary) != _SUMMARY_KEYS:
        return False
    if (
        summary["shadow_only"] is not True
        or summary["real_state_only"] is not False
        or summary["raw_signed_tx_redacted"] is not True
        or summary["all_blocks_invariants_passed"] is not True
        or summary["counterfactual_only"] is not True
    ):
        return False
    for flag in _AUTHORITY_FLAG_KEYS:
        if summary[flag] is not False:
            return False

    blk_min = blocks[0]["fork_block_number"]
    blk_max = blocks[-1]["fork_block_number"]
    exp_worst = min(blk_gain_mins)
    exp_best = max(blk_gain_maxs)
    exp_max_cf = max(blk_cf_maxs)
    exp_gas_min = min(blk_gas_mins)
    exp_gas_max = max(blk_gas_maxs)
    exp_win_bps = (blk_dual_sum * BPS_DENOM) // total_cells_expected

    if (
        summary["blocks_evaluated_count"] != n_blocks
        or summary["block_number_min"] != blk_min
        or summary["block_number_max"] != blk_max
        or summary["block_span"] != blk_max - blk_min
        or summary["surge_count"] != surge_count
        or summary["base_fee_count"] != bf_count
        or summary["total_cells_evaluated"] != total_cells_expected
        or summary["dual_2tx_wins_total"] != blk_dual_sum
        or summary["dual_2tx_win_rate_bps"] != exp_win_bps
        or summary["ekubo_1tx_wins_total"] != blk_ek_sum
        or summary["wsteth_1tx_wins_total"] != blk_ws_sum
        or summary["none_profitable_total"] != blk_none_sum
        or summary["counterfactual_1tx_gas_estimate"] != cf_gas
        or summary["combined_gas_min"] != exp_gas_min
        or summary["combined_gas_max"] != exp_gas_max
        or type(summary["combined_gas_median"]) is not int
        or not _check_ordered_triplet(
            exp_gas_min, summary["combined_gas_median"], exp_gas_max, n=blk_exec_splits_sum
        )
    ):
        return False

    if (
        not _is_dec_str(summary["worst_case_dual_2tx_gain_wei"], pattern=_SIGNED_DEC_RE)
        or not _is_dec_str(summary["best_case_dual_2tx_gain_wei"], pattern=_SIGNED_DEC_RE)
        or not _is_dec_str(
            summary["max_counterfactual_1tx_gas_savings_wei"], pattern=_NONNEG_DEC_RE
        )
        or not _is_dec_str(summary["recommend_1tx_savings_threshold_wei"], pattern=_POS_DEC_RE)
    ):
        return False

    if (
        int(summary["worst_case_dual_2tx_gain_wei"], 10) != exp_worst
        or int(summary["best_case_dual_2tx_gain_wei"], 10) != exp_best
        or int(summary["max_counterfactual_1tx_gas_savings_wei"], 10) != exp_max_cf
    ):
        return False

    thresh = int(summary["recommend_1tx_savings_threshold_wei"], 10)
    exp_rec = exp_max_cf >= thresh
    exp_verdict = VERDICT_REVIEW_1TX_ENTRYPOINT if exp_rec else VERDICT_PRESERVE_EIP170_USE_2TX
    exp_rationale = _build_architectural_verdict_rationale(
        blocks_evaluated_count=n_blocks,
        total_cells_evaluated=total_cells_expected,
        dual_2tx_wins_total=blk_dual_sum,
        dual_2tx_win_rate_bps=exp_win_bps,
        worst_case_dual_2tx_gain_wei=exp_worst,
        best_case_dual_2tx_gain_wei=exp_best,
        max_counterfactual_1tx_gas_savings_wei=exp_max_cf,
        recommend_1tx_savings_threshold_wei=thresh,
        recommend_new_1tx_contract_entrypoint=exp_rec,
    )
    return (
        type(summary["recommend_new_1tx_contract_entrypoint"]) is bool
        and summary["recommend_new_1tx_contract_entrypoint"] is exp_rec
        and summary["architectural_verdict"] in _VALID_VERDICTS
        and summary["architectural_verdict"] == exp_verdict
        and summary["architectural_verdict_rationale"] == exp_rationale
    )


# ---------------------------------------------------------------------------
# Deterministic pure-integer Markdown renderer
# ---------------------------------------------------------------------------


def render_dual_deep_multiblock_replay_markdown(report: Mapping[str, Any]) -> str:
    """Render deterministic pure-integer Markdown for a verified multiblock 2-tx replay report."""
    if not verify_dual_deep_multiblock_replay_report(report):
        raise ValueError("cannot render Markdown for unverified dual-deep multiblock replay report")

    prov = report["provenance"]
    summary = report["summary"]

    def _eth(val: str | int, *, frac: int = 6) -> str:
        iv = val if type(val) is int else int(str(val), 10)
        return format_fixed_decimal(iv, decimals=18, frac_digits=frac)

    def _seth(val: str | int, *, frac: int = 6) -> str:
        iv = val if type(val) is int else int(str(val), 10)
        return _format_signed_eth(iv, frac_digits=frac)

    lines: list[str] = [
        "# Multi-Block Mainnet Osaka 2-tx Sequential Dual-Deep Replay Summary",
        "",
        f"- **Schema**: `{report['schema']}`",
        f"- **Report SHA-256**: `{report['report_sha256']}`",
        (
            f"- **Blocks Evaluated**: `{summary['blocks_evaluated_count']}` "
            f"(min `{summary['block_number_min']}`, max `{summary['block_number_max']}`, "
            f"span `{summary['block_span']}` blocks)"
        ),
        (
            f"- **Grid**: `{summary['surge_count']}` surges x `{summary['base_fee_count']}` "
            f"base fees = `{summary['total_cells_evaluated']}` cells"
        ),
        f"- **Real State Only**: `{report['real_state_only']}` (synthetic collateral sweep)",
        (
            f"- **Authority Locks**: `shadow_only={report['shadow_only']}`, "
            f"`raw_signed_tx_redacted={report['raw_signed_tx_redacted']}`, "
            f"`execution_eligible={report['execution_eligible']}`, "
            f"`release_permitted={report['release_permitted']}`, "
            f"`promotion_evaluated={report['promotion_evaluated']}`, "
            f"`counts_toward_direct_5bps_gate={report['counts_toward_direct_5bps_gate']}`"
        ),
        f"- **Median Formula**: `{prov['median_formula']}`",
        f"- **Win-Rate Formula**: `{prov['win_rate_bps_formula']}`",
        "",
        "## Global Stability, Tail Behavior & EIP-170 Verdict",
        "",
        (
            f"- **Dual 2-tx Wins**: `{summary['dual_2tx_wins_total']}` / "
            f"`{summary['total_cells_evaluated']}` "
            f"(`{summary['dual_2tx_win_rate_bps']} bps` = "
            f"`{_format_bps_pct(summary['dual_2tx_win_rate_bps'])}`)"
        ),
        (
            f"- **Other Winners**: Ekubo 1-tx `{summary['ekubo_1tx_wins_total']}` | "
            f"wstETH 1-tx `{summary['wsteth_1tx_wins_total']}` | "
            f"None Profitable `{summary['none_profitable_total']}`"
        ),
        (
            f"- **Tail Dual 2-tx Gain vs Best Single**: "
            f"worst `{_seth(summary['worst_case_dual_2tx_gain_wei'])} ETH`, "
            f"best `{_seth(summary['best_case_dual_2tx_gain_wei'])} ETH`"
        ),
        (
            f"- **Combined 2-tx Gas (min / median / max)**: "
            f"`{summary['combined_gas_min']:,}` / `{summary['combined_gas_median']:,}` / "
            f"`{summary['combined_gas_max']:,}`"
        ),
        (
            f"- **Counterfactual 1-tx Gas Savings (`counterfactual_only: true`, "
            f"est `{summary['counterfactual_1tx_gas_estimate']:,}` gas)**: "
            f"max `{_eth(summary['max_counterfactual_1tx_gas_savings_wei'])} ETH` "
            f"(threshold `{_eth(summary['recommend_1tx_savings_threshold_wei'])} ETH`)"
        ),
        (
            f"- **Recommend New 1-tx Contract Entrypoint**: "
            f"`{summary['recommend_new_1tx_contract_entrypoint']}` | "
            f"**Architectural Verdict**: `{summary['architectural_verdict']}`"
        ),
        f"- **Rationale**: {summary['architectural_verdict_rationale']}",
        "",
        "## Per-Block Summary (Ascending Fork Block)",
        "",
        (
            "| Block | Block Hash | Drill SHA-256 | rETH Rate | Surges Passed | "
            "2-tx Wins | Min Dual Gain (ETH) | Max Dual Gain (ETH) | "
            "Max CF 1-tx Save (ETH) | Combined Gas (min..max) |"
        ),
        "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    lines.extend(
        f"| `{blk['fork_block_number']}` | "
        f"`{blk['fork_block_hash'][:12]}...` | "
        f"`{blk['source_drill_sha256'][:12]}...` | "
        f"`{_eth(blk['exchange_rate_wad'])}` | "
        f"`{blk['surges_passed_count']}` | "
        f"`{blk['dual_2tx_wins_count']}/{blk['total_cells_count']}` "
        f"(`{_format_bps_pct(blk['dual_2tx_win_rate_bps'])}`) | "
        f"`{_seth(blk['min_dual_2tx_gain_vs_best_single_wei'])}` | "
        f"`{_seth(blk['max_dual_2tx_gain_vs_best_single_wei'])}` | "
        f"`{_eth(blk['max_counterfactual_1tx_gas_savings_wei'])}` | "
        f"`{blk['combined_gas_min']:,}..{blk['combined_gas_max']:,}` |"
        for blk in report["per_block_summaries"]
    )

    lines.extend(
        [
            "",
            "## Per-Surge Headline Summary (Lowest vs Highest Base Fee)",
            "",
            (
                "| Surge (ETH) | Exec / Blocks | Combined Gas (min/med/max) | "
                "Ekubo Share (min/med/max) | Lowest BF Win Rate & Med Gain | "
                "Highest BF Win Rate & Med Gain |"
            ),
            "| ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )

    for dist in report["per_surge_distributions"]:
        lo = dist["lowest_base_fee_headline"]
        hi = dist["highest_base_fee_headline"]
        lines.append(
            f"| `{_eth(dist['surge_deposit_eth_wei'], frac=2)}` | "
            f"`{dist['dual_splits_executed_count']}/{dist['blocks_count']}` | "
            f"`{dist['combined_gas_min']:,}/{dist['combined_gas_median']:,}/"
            f"{dist['combined_gas_max']:,}` | "
            f"`{_format_bps_pct(dist['ekubo_share_bps_min'])}/"
            f"{_format_bps_pct(dist['ekubo_share_bps_median'])}/"
            f"{_format_bps_pct(dist['ekubo_share_bps_max'])}` | "
            f"`@{lo['base_fee_gwei_display']} Gwei: {lo['dual_2tx_wins_count']}/"
            f"{lo['blocks_count']} ({_format_bps_pct(lo['dual_2tx_win_rate_bps'])}), "
            f"{_seth(lo['dual_2tx_gain_median_wei'])} ETH` | "
            f"`@{hi['base_fee_gwei_display']} Gwei: {hi['dual_2tx_wins_count']}/"
            f"{hi['blocks_count']} ({_format_bps_pct(hi['dual_2tx_win_rate_bps'])}), "
            f"{_seth(hi['dual_2tx_gain_median_wei'])} ETH` |"
        )

    lines.extend(
        [
            "",
            "## Per-Surge x Base-Fee Cross-Block Distribution",
            "",
            (
                "| Surge (ETH) | Base Fee (Gwei) | 2-tx Wins | "
                "Gain Min / Med / Max (ETH) | Dual Net Min / Med / Max (ETH) | "
                "Max CF 1-tx Save (ETH, `counterfactual_only`) |"
            ),
            "| ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )

    for dist in report["per_surge_distributions"]:
        dep_txt = _eth(dist["surge_deposit_eth_wei"], frac=2)
        lines.extend(
            f"| `{dep_txt}` | `{cell['base_fee_gwei_display']}` | "
            f"`{cell['dual_2tx_wins_count']}/{cell['blocks_count']}` "
            f"(`{_format_bps_pct(cell['dual_2tx_win_rate_bps'])}`) | "
            f"`{_seth(cell['dual_2tx_gain_min_wei'])}` / "
            f"`{_seth(cell['dual_2tx_gain_median_wei'])}` / "
            f"`{_seth(cell['dual_2tx_gain_max_wei'])}` | "
            f"`{_eth(cell['dual_2tx_net_profit_min_wei'])}` / "
            f"`{_eth(cell['dual_2tx_net_profit_median_wei'])}` / "
            f"`{_eth(cell['dual_2tx_net_profit_max_wei'])}` | "
            f"`{_eth(cell['max_counterfactual_1tx_gas_savings_wei'])}` |"
            for cell in dist["per_base_fee"]
        )

    lines.extend(["", f"> {report['disclaimer']}", ""])
    return "\n".join(lines)


__all__ = [
    "BPS_DENOM",
    "DEFAULT_COUNTERFACTUAL_1TX_GAS_ESTIMATE",
    "DEFAULT_RECOMMEND_1TX_SAVINGS_THRESHOLD_WEI",
    "DISCLAIMER",
    "DRILL_SCHEMA",
    "GWEI",
    "MAX_BLOCKS",
    "MAX_SURGE_COUNT",
    "MEDIAN_FORMULA",
    "MIN_BLOCKS",
    "MIN_TX_GAS",
    "MULTIBLOCK_REPLAY_SCHEMA",
    "SINGLE_STRATEGY_NAMES",
    "STRATEGY_DUAL_DEEP_SEQUENTIAL_2TX",
    "STRATEGY_EKUBO_DIRECT_1TX",
    "STRATEGY_NAMES",
    "STRATEGY_WSTETH_TWO_HOP_1TX",
    "VERDICT_PRESERVE_EIP170_USE_2TX",
    "VERDICT_REVIEW_1TX_ENTRYPOINT",
    "WAD",
    "WINNER_NAMES",
    "WINNER_NONE_PROFITABLE",
    "WIN_RATE_BPS_FORMULA",
    "StrictJsonError",
    "aggregate_dual_deep_2tx_drills",
    "compute_win_rate_bps",
    "format_base_fee_gwei",
    "format_fixed_decimal",
    "integer_median",
    "render_dual_deep_multiblock_replay_markdown",
    "seal_dual_deep_multiblock_replay_report",
    "strict_json_loads",
    "verify_dual_deep_multiblock_replay_report",
    "verify_input_dual_deep_2tx_drill_report",
]
