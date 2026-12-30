#!/usr/bin/env python3
"""Offline zero-RPC raw-byte replay verifier for joint Direct + wstETH 2-hop arbiter captures.

Independently verifies an original ``oasis.reth-joint-arbiter-shadow.v1`` capture directory
using ZERO network calls (``requests_used: 0``):

1. Verifies ``report_sha256``, ``plan.json`` vs ``--expected-plan-sha256``, locked non-authority
   flags recursively, zero floats recursively, ALL ``rpc/`` file SHA-256 digests, NO unaccounted
   files or symlinks in ``rpc/``, original rollback-format SQLite ``RpcBudget`` ledger
   (``shadow.sqlite3``) chain & count, and fail-closed rejection of faulted sessions.
2. Replays raw ``eth_chainId``, ``eth_blockNumber``, ``eth_getBlockByNumber``, and
   ``blockHash``-pinned ``Multicall3.aggregate3`` ``eth_call`` responses directly from retained
   ``rpc/`` bytes, enforcing contiguous ``block_number == prev + 1`` and ``parent_hash`` linkage.
3. Independently re-decodes all 6 pools (3 direct + 3 two-hop), rETH state, and EIP-4895
   minipools, recomputes direct single-tick quotes, ``wstETH`` two-hop ladders, minipool
   predictions, ``arbitrate_reth_burn_routes`` decisions (verifying ``verify_decision_seal`` and
   0-wei exact agreement with ``decision_sha256``), bidirectional ``AntiSelfBidLedger`` admission
   & replacement checks, pairwise ``family_crossovers`` (including exact
   ``direct_single__vs__wsteth_two_hop`` median/min/max crossover Gwei), and base-fee stress
   regime sweeps.
4. Validates ``rust_direct_parity``, ``rust_shadow_parity``, ``rust_arbiter_parity``,
   ``rust_joint_block_parity``, ``rust_joint_verdict_shadow``, and ``rust_size_sweep_shadow``
   fail-closed when their respective Rust shadow modes are ``"shadow"`` (and rejects stray parity
   / summary fields when ``"off"``). Optionally runs ``--rust-joint-verdict-mode shadow`` and/or
   ``--rust-size-sweep-mode shadow`` live offline against raw-byte-replayed blocks.
5. Emits canonical sealed JSON (``schema = "oasis.reth-joint-arbiter-replay.v1"``) with
   ``requests_used: 0``, ``overlap_blocks_count == blocks_verified``, and locked zero-authority
   and direct-gate-isolation flags.
"""

import argparse
import json
import re
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any, Final

# Preserve direct script invocation from outside the repository root.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.evidence.sqlite_snapshot import original_rollback_file
from oasis_agent.fastpath.bridge import FastpathBridge, FastpathCallError, FastpathUnavailableError
from oasis_agent.fastpath.burn_competition import RETH_TOKEN, TOKENS_BURNED_TOPIC0, integer_stats
from oasis_agent.fastpath.cl_tick_probe import UNIV4_STATE_VIEW
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE, EKUBO_ETH_RETH_POOL_ID
from oasis_agent.fastpath.multicall_universe import MULTICALL3
from oasis_agent.fastpath.opportunity_lifecycle import DEFAULT_REVERT_SHARE_OF_MISS_BPS
from oasis_agent.fastpath.reth_burn_arbiter import (
    BPS_DENOM,
    DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
    DEFAULT_WSTETH_TWO_HOP_GAS,
    AntiSelfBidLedger,
    arbitrate_reth_burn_routes,
    verify_decision_seal,
)
from oasis_agent.fastpath.reth_minipool_oracle import (
    ROCKET_MINIPOOL_MANAGER,
    predict_parent_block_burn_quantities,
    validate_haircut_bps_candidates,
)
from oasis_agent.fastpath.reth_wsteth_hop import (
    UNIV4_POOL_MANAGER,
    WSTETH_TOKEN,
    WstethTwoHopAttribution,
    decode_wsteth_two_hop_burn_receipt,
    summarize_wsteth_hop_attributions,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS,
    EKUBO_ETH_WSTETH_POOL_ID,
    build_wsteth_two_hop_ladder,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import run_reth_joint_arbiter_shadow as shadow

REPLAY_REPORT_SCHEMA: Final[str] = "oasis.reth-joint-arbiter-replay.v1"
_MAX_DOCUMENT_BYTES: Final[int] = 64 * 1024 * 1024
_HEX64_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"[1-9][0-9]{0,38}")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"0|[1-9][0-9]{0,77}")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"0|-?[1-9][0-9]{0,77}")

_RUST_DIRECT_PARITY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "mode",
        "schema",
        "pools_compared",
        "pools_exact_zero_wei",
        "mismatches_count",
        "max_abs_diff_wei",
        "all_zero_wei_matched",
        "python_direct_us",
        "rust_direct_us",
        "mismatches",
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    }
)
_RUST_DIRECT_MISMATCH_KEYS: Final[frozenset[str]] = frozenset(
    {
        "pool_id",
        "venue",
        "fields",
        "max_abs_diff_wei",
        "python",
        "rust",
    }
)
_RUST_DIRECT_MISMATCH_FIELDS: Final[frozenset[str]] = frozenset({"status", "eth_in_wei"})
_RUST_SHADOW_PARITY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "mode",
        "schema",
        "matched",
        "rungs_compared",
        "mismatched_rungs",
        "max_abs_diff_wei",
        "python_quote_us",
        "rust_quote_us",
        "mismatches",
    }
)
_RUST_SHADOW_MISMATCH_KEYS: Final[frozenset[str]] = frozenset(
    {
        "reth_out_wei",
        "fields",
        "max_abs_diff_wei",
        "python",
        "rust",
    }
)
_RUST_ARBITER_PARITY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "mode",
        "schema",
        "matched",
        "decision_sha256_matched",
        "stress_regimes_compared",
        "stress_regimes_matched",
        "crossovers_compared",
        "crossovers_matched",
        "mismatches",
        "python_arbiter_us",
        "rust_arbiter_us",
    }
)
_RUST_ARBITER_MISMATCH_KEYS: Final[frozenset[str]] = frozenset(
    {
        "scope",
        "target",
        "fields",
        "python",
        "rust",
    }
)
_RUST_ARBITER_MISMATCH_SCOPES: Final[frozenset[str]] = frozenset(
    {"primary", "stress", "crossover", "crossover_extra"}
)
_RUST_JOINT_BLOCK_PARITY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "mode",
        "schema",
        "all_exact_matched",
        "lifecycle_calibrated",
        "direct_pools_compared",
        "direct_pools_exact_zero_wei",
        "direct_max_abs_diff_wei",
        "two_hop_rungs_compared",
        "two_hop_rungs_exact_zero_wei",
        "two_hop_max_abs_diff_wei",
        "decision_sha256_matched",
        "stress_regimes_compared",
        "stress_regimes_matched",
        "crossovers_compared",
        "crossovers_matched",
        "mismatches_count",
        "python_joint_block_us",
        "rust_joint_block_us",
        "mismatches",
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    }
)
_RUST_JOINT_BLOCK_MISMATCH_KEYS: Final[frozenset[str]] = frozenset(
    {
        "stage",
        "target",
        "fields",
        "max_abs_diff_wei",
        "python",
        "rust",
    }
)
_RUST_JOINT_BLOCK_MISMATCH_STAGES: Final[frozenset[str]] = frozenset(
    {
        "direct",
        "two_hop",
        "primary",
        "stress",
        "crossover",
        "crossover_extra",
        "lifecycle",
    }
)
_RUST_JOINT_VERDICT_SHADOW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "mode",
        "schema",
        "all_exact_matched",
        "lifecycle_calibrated",
        "decision_sha256",
        "decision_sha256_matched",
        "has_winner_matched",
        "winner_matched",
        "winning_quote_matched",
        "stress_verdicts_compared",
        "stress_verdicts_matched",
        "crossovers_compared",
        "crossovers_matched",
        "mismatches_count",
        "python_us",
        "rust_us",
        "mismatches",
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    }
)
_RUST_JOINT_VERDICT_MISMATCH_KEYS: Final[frozenset[str]] = frozenset(
    {
        "stage",
        "target",
        "fields",
        "python",
        "rust",
    }
)
_RUST_JOINT_VERDICT_MISMATCH_STAGES: Final[frozenset[str]] = frozenset(
    {
        "primary",
        "winner",
        "winning_quote",
        "stress",
        "crossover",
        "crossover_extra",
    }
)
_RUST_JOINT_VERDICT_PRIMARY_FIELDS: Final[frozenset[str]] = frozenset(
    {"decision_sha256", "has_winner"}
)
_RUST_JOINT_VERDICT_WINNER_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "present",
        "route_family",
        "route_id",
        "venue",
        "path_tier",
        "gross_profit_wei",
        "gas_cost_wei",
        "expected_net_profit_wei",
        "max_bid_capacity_wei",
        "policy_max_bribe_wei",
        "estimated_gas",
        "is_eligible",
        "lifecycle_calibrated",
    }
)
_RUST_JOINT_VERDICT_WINNING_QUOTE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "direct_best_pool_id",
        "direct_best_eth_in_wei",
        "direct_pools_quoted",
        "two_hop_probe_eth_in_wei",
        "two_hop_probe_wsteth_wei",
        "two_hop_rungs_quoted",
        "eth_redeemed_wei",
    }
)
_RUST_JOINT_VERDICT_STRESS_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "base_fee_wei",
        "decision_sha256",
        "winner_route_family",
        "winner_route_id",
        "winner_expected_net_profit_wei",
        "winner_policy_max_bribe_wei",
    }
)
_RUST_JOINT_VERDICT_CROSSOVER_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "present",
        "family_a",
        "family_b",
        "crossover_base_fee_wei",
        "order_index",
    }
)
_RUST_SIZE_SWEEP_SHADOW_KEYS: Final[frozenset[str]] = frozenset(
    {
        "mode",
        "schema",
        "all_exact_matched",
        "lifecycle_calibrated",
        "sweep_sizes_reth_wei",
        "sizes_compared",
        "sizes_exact_matched",
        "optimal_matched",
        "eip4895_predicted_size_injected",
        "eip4895_predicted_size_wei",
        "has_optimal",
        "eligible_sizes_count",
        "best_size_reth_wei",
        "best_decision_sha256",
        "best_route_family",
        "best_route_id",
        "best_expected_net_profit_wei",
        "best_policy_max_bribe_wei",
        "fixed_probe_size_reth_wei",
        "fixed_probe_expected_net_profit_wei",
        "optimal_beats_fixed_probe",
        "optimal_net_gain_over_fixed_wei",
        "mismatches_count",
        "python_us",
        "rust_us",
        "mismatches",
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    }
)
_RUST_SIZE_SWEEP_CAPACITY_EXTRA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "capacity_mode",
        "effective_collateral_eth_wei",
        "max_burnable_reth_wei",
        "capacity_cap_size_injected",
        "capacity_cap_size_reth_wei",
        "sizes_filtered_by_capacity",
        "capacity_exhausted",
        "unbounded_would_exceed_capacity",
        "unbounded_best_size_reth_wei",
        "unbounded_best_expected_net_profit_wei",
    }
)
_RUST_SIZE_SWEEP_SHADOW_BOUNDED_KEYS: Final[frozenset[str]] = (
    _RUST_SIZE_SWEEP_SHADOW_KEYS | _RUST_SIZE_SWEEP_CAPACITY_EXTRA_KEYS
)
_RUST_SIZE_SWEEP_SUMMARY_LEGACY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "mode",
        "blocks_compared",
        "blocks_all_exact",
        "blocks_mismatched",
        "total_sizes_compared",
        "total_mismatches",
        "all_exact_matched",
        "optimal_route_win_counts",
        "optimal_size_beats_fixed_probe_blocks",
        "eip4895_predicted_sizes_injected",
        "median_rust_us",
        "median_python_us",
        "total_rust_us",
        "total_python_us",
        "speedup_ratio",
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    }
)
_RUST_SIZE_SWEEP_SUMMARY_CAPACITY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "capacity_mode",
        "blocks_capacity_exhausted",
        "blocks_unbounded_would_revert",
        "capacity_cap_sizes_injected",
        "total_sizes_filtered_by_capacity",
    }
)
_RUST_SIZE_SWEEP_SUMMARY_BOUNDED_KEYS: Final[frozenset[str]] = (
    _RUST_SIZE_SWEEP_SUMMARY_LEGACY_KEYS | _RUST_SIZE_SWEEP_SUMMARY_CAPACITY_KEYS
)
_RUST_SIZE_SWEEP_MISMATCH_KEYS: Final[frozenset[str]] = frozenset(
    {
        "stage",
        "target",
        "fields",
        "python",
        "rust",
    }
)
_RUST_SIZE_SWEEP_MISMATCH_STAGES: Final[frozenset[str]] = frozenset({"size_entry", "optimal"})
_RUST_SIZE_SWEEP_ENTRY_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "decision_sha256",
        "has_winner",
        "capacity_eligible",
        "winner_route_family",
        "winner_route_id",
        "winner_venue",
        "winner_expected_net_profit_wei",
        "winner_max_bid_capacity_wei",
        "winner_policy_max_bribe_wei",
        "winner_estimated_gas",
        "direct_best_eth_in_wei",
        "two_hop_eth_in_wei",
        "eth_redeemed_wei",
    }
)
_RUST_SIZE_SWEEP_ENTRY_WEI_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "winner_expected_net_profit_wei",
        "winner_max_bid_capacity_wei",
        "winner_policy_max_bribe_wei",
        "direct_best_eth_in_wei",
        "two_hop_eth_in_wei",
        "eth_redeemed_wei",
    }
)
_RUST_SIZE_SWEEP_OPTIMAL_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "has_optimal",
        "eligible_sizes_count",
        "best_size_reth_wei",
        "best_decision_sha256",
        "best_route_family",
        "best_route_id",
        "best_expected_net_profit_wei",
        "best_policy_max_bribe_wei",
        "capacity_bounded",
        "max_collateral_eth_wei",
        "max_burnable_reth_wei",
        "sizes_filtered_by_capacity",
        "unbounded_best_size_reth_wei",
        "unbounded_best_expected_net_profit_wei",
        "unbounded_would_exceed_capacity",
    }
)
_RUST_SIZE_SWEEP_OPTIMAL_WEI_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "best_size_reth_wei",
        "best_expected_net_profit_wei",
        "best_policy_max_bribe_wei",
        "max_collateral_eth_wei",
        "max_burnable_reth_wei",
        "unbounded_best_size_reth_wei",
        "unbounded_best_expected_net_profit_wei",
    }
)


def _strict_int(value: object, label: str, *, low: int = 0, high: int = (1 << 64) - 1) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"invalid {label}")
    return value


def _require_authority_false(record: Mapping[str, Any], label: str) -> None:
    for key in (
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    ):
        if record.get(key) is not False:
            raise ValueError(f"{label} carries unauthorized authority flag {key!r}")


def _require_nested_non_authority(obj: object, label: str) -> None:
    if isinstance(obj, Mapping):
        for flag in (
            "execution_eligible",
            "release_permitted",
            "promotion_evaluated",
            "counts_toward_direct_5bps_gate",
        ):
            if flag in obj and obj[flag] is not False:
                raise ValueError(f"{label} nested {flag} must be false")
        for child in obj.values():
            _require_nested_non_authority(child, label)
    elif isinstance(obj, list):
        for child in obj:
            _require_nested_non_authority(child, label)


def _read_regular_file(path: Path, limit: int) -> bytes:
    shadow.reject_symlink_ancestors(path, path.name)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing or symlinked evidence file: {path.name}")
    info = path.lstat()
    if info.st_size > limit:
        raise ValueError(f"oversized evidence file: {path.name}")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"oversized evidence file: {path.name}")
    return data


def _floor_median_int(values: Sequence[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    count = len(ordered)
    return (ordered[(count - 1) // 2] + ordered[count // 2]) // 2


# ---------------------------------------------------------------------------
# Fail-closed Rust shadow parity validator
# ---------------------------------------------------------------------------


def _validate_rust_direct_parity(
    raw: object,
    *,
    block_number: int,
    rebuilt_direct_quotes: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    prefix = f"block {block_number} rust_direct_parity"
    if not isinstance(raw, dict):
        raise ValueError(f"{prefix} must be a JSON object")
    if frozenset(raw.keys()) != _RUST_DIRECT_PARITY_KEYS:
        raise ValueError(f"{prefix} carries missing or unexpected keys")
    shadow.reject_floats(raw, prefix)
    _require_authority_false(raw, prefix)

    if raw.get("mode") != "shadow":
        raise ValueError(f"{prefix}.mode must be 'shadow'")
    if raw.get("schema") != shadow.RUST_CL_DEPTH_SCHEMA:
        raise ValueError(f"{prefix}.schema must be {shadow.RUST_CL_DEPTH_SCHEMA!r}")

    expected_pools = len(shadow.CANONICAL_DIRECT_POOL_IDS)
    if len(rebuilt_direct_quotes) != expected_pools:
        raise ValueError(
            f"{prefix} rebuilt_direct_quotes count ({len(rebuilt_direct_quotes)}) "
            f"!= {expected_pools}"
        )
    rebuilt_by_pid = {str(q["pool_id"]).lower(): q for q in rebuilt_direct_quotes}

    pools_compared = _strict_int(
        raw.get("pools_compared"), f"{prefix}.pools_compared", low=1, high=expected_pools
    )
    if pools_compared != expected_pools:
        raise ValueError(
            f"{prefix}.pools_compared ({pools_compared}) disagrees with direct pools "
            f"({expected_pools})"
        )
    pools_exact_zero_wei = _strict_int(
        raw.get("pools_exact_zero_wei"),
        f"{prefix}.pools_exact_zero_wei",
        low=0,
        high=expected_pools,
    )
    mismatches_count = _strict_int(
        raw.get("mismatches_count"),
        f"{prefix}.mismatches_count",
        low=0,
        high=expected_pools,
    )
    if pools_exact_zero_wei + mismatches_count != pools_compared:
        raise ValueError(
            f"{prefix}.pools_exact_zero_wei ({pools_exact_zero_wei}) + mismatches_count "
            f"({mismatches_count}) != pools_compared ({pools_compared})"
        )

    max_diff_str = raw.get("max_abs_diff_wei")
    if type(max_diff_str) is not str or _NONNEG_DEC_RE.fullmatch(max_diff_str) is None:
        raise ValueError(f"{prefix}.max_abs_diff_wei must be a canonical non-negative decimal str")
    max_abs_diff = int(max_diff_str, 10)

    all_zero_wei_matched = raw.get("all_zero_wei_matched")
    if type(all_zero_wei_matched) is not bool:
        raise ValueError(f"{prefix}.all_zero_wei_matched must be a strict bool")

    python_direct_us = _strict_int(
        raw.get("python_direct_us"), f"{prefix}.python_direct_us", low=0, high=(1 << 63) - 1
    )
    rust_direct_us = _strict_int(
        raw.get("rust_direct_us"), f"{prefix}.rust_direct_us", low=0, high=(1 << 63) - 1
    )

    mismatches = raw.get("mismatches")
    if type(mismatches) is not list:
        raise ValueError(f"{prefix}.mismatches must be a list")
    if len(mismatches) != mismatches_count:
        raise ValueError(
            f"{prefix}.mismatches length ({len(mismatches)}) disagrees with "
            f"mismatches_count ({mismatches_count})"
        )

    seen_pool_ids: set[str] = set()
    computed_max_diff = 0
    for idx, entry in enumerate(mismatches):
        m_prefix = f"{prefix}.mismatches[{idx}]"
        if not isinstance(entry, dict) or frozenset(entry.keys()) != _RUST_DIRECT_MISMATCH_KEYS:
            raise ValueError(f"{m_prefix} must be a canonical mismatch object")
        pid = entry.get("pool_id")
        if type(pid) is not str or pid not in shadow.CANONICAL_DIRECT_VENUE_BY_POOL_ID:
            raise ValueError(f"{m_prefix}.pool_id is not a canonical direct pool_id")
        if pid in seen_pool_ids:
            raise ValueError(f"{m_prefix} duplicates pool_id {pid}")
        seen_pool_ids.add(pid)
        expected_venue = shadow.CANONICAL_DIRECT_VENUE_BY_POOL_ID[pid]
        if entry.get("venue") != expected_venue:
            raise ValueError(f"{m_prefix}.venue disagrees with canonical venue {expected_venue!r}")

        fields = entry.get("fields")
        if (
            type(fields) is not list
            or not fields
            or not all(type(f) is str and f in _RUST_DIRECT_MISMATCH_FIELDS for f in fields)
            or len(set(fields)) != len(fields)
        ):
            raise ValueError(
                f"{m_prefix}.fields must be a non-empty list of unique direct diff fields"
            )

        entry_diff_str = entry.get("max_abs_diff_wei")
        if type(entry_diff_str) is not str or _NONNEG_DEC_RE.fullmatch(entry_diff_str) is None:
            raise ValueError(f"{m_prefix}.max_abs_diff_wei must be canonical non-negative decimal")

        py_map = entry.get("python")
        rust_map = entry.get("rust")
        field_set = set(fields)
        if (
            not isinstance(py_map, dict)
            or not isinstance(rust_map, dict)
            or set(py_map.keys()) != field_set
            or set(rust_map.keys()) != field_set
        ):
            raise ValueError(f"{m_prefix}.python/rust keys must match fields")

        rebuilt_q = rebuilt_by_pid[pid]
        expected_py_status = str(rebuilt_q["status"])
        expected_py_eth_str = (
            None if rebuilt_q["eth_in_wei"] is None else str(rebuilt_q["eth_in_wei"])
        )

        entry_expected_diff = 0
        for field_name in fields:
            py_v = py_map[field_name]
            rust_v = rust_map[field_name]
            if py_v == rust_v and type(py_v) is type(rust_v):
                raise ValueError(f"{m_prefix} logged identical values for {field_name!r}")
            if field_name == "status":
                if type(py_v) is not str or not py_v or type(rust_v) is not str or not rust_v:
                    raise ValueError(f"{m_prefix}.status values must be non-empty strings")
                if py_v != expected_py_status:
                    raise ValueError(
                        f"{m_prefix}.python.status ({py_v!r}) disagrees with raw-byte "
                        f"recomputed status ({expected_py_status!r})"
                    )
                if (py_v == "quoted") != (rust_v == "quoted") and "eth_in_wei" not in field_set:
                    raise ValueError(
                        f"{m_prefix} logged quoted/non-quoted status mismatch without eth_in_wei"
                    )
            else:
                for side_name, side_v in (("python", py_v), ("rust", rust_v)):
                    if side_v is not None and (
                        type(side_v) is not str or _NONNEG_DEC_RE.fullmatch(side_v) is None
                    ):
                        raise ValueError(
                            f"{m_prefix}.{side_name}.eth_in_wei must be None or canonical "
                            "non-negative decimal str"
                        )
                if py_v != expected_py_eth_str:
                    raise ValueError(
                        f"{m_prefix}.python.eth_in_wei ({py_v!r}) disagrees with raw-byte "
                        f"recomputed eth_in_wei ({expected_py_eth_str!r})"
                    )
                if type(py_v) is str and type(rust_v) is str:
                    entry_expected_diff = abs(int(py_v, 10) - int(rust_v, 10))
                elif "status" not in field_set:
                    raise ValueError(
                        f"{m_prefix} logged eth_in_wei null mismatch without status mismatch"
                    )

        if int(entry_diff_str, 10) != entry_expected_diff:
            raise ValueError(
                f"{m_prefix}.max_abs_diff_wei ({entry_diff_str}) disagrees with logged diffs "
                f"({entry_expected_diff})"
            )
        computed_max_diff = max(computed_max_diff, entry_expected_diff)

    if max_abs_diff != computed_max_diff:
        raise ValueError(
            f"{prefix}.max_abs_diff_wei ({max_abs_diff}) disagrees with mismatches "
            f"max ({computed_max_diff})"
        )

    expected_all_matched = (
        pools_compared > 0
        and mismatches_count == 0
        and pools_exact_zero_wei == pools_compared
        and len(mismatches) == 0
        and max_abs_diff == 0
    )
    if all_zero_wei_matched is not expected_all_matched:
        raise ValueError(
            f"{prefix}.all_zero_wei_matched ({all_zero_wei_matched}) inconsistent with "
            f"pools_exact_zero_wei={pools_exact_zero_wei}/{pools_compared}, "
            f"mismatches_count={mismatches_count}, max_abs_diff_wei={max_abs_diff}"
        )

    return {
        "all_zero_wei_matched": all_zero_wei_matched,
        "pools_compared": pools_compared,
        "pools_exact_zero_wei": pools_exact_zero_wei,
        "mismatches_count": mismatches_count,
        "max_abs_diff_wei": max_abs_diff,
        "python_direct_us": python_direct_us,
        "rust_direct_us": rust_direct_us,
    }


def _summarize_verified_rust_direct_shadow(entries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    blocks_compared = len(entries)
    blocks_exact = sum(1 for item in entries if item["all_zero_wei_matched"] is True)
    blocks_mismatched = blocks_compared - blocks_exact
    total_pools_compared = sum(int(item["pools_compared"]) for item in entries)
    total_mismatches = sum(int(item["mismatches_count"]) for item in entries)
    max_abs_diff = max((int(item["max_abs_diff_wei"]) for item in entries), default=0)
    py_latencies = [int(item["python_direct_us"]) for item in entries]
    rust_latencies = [int(item["rust_direct_us"]) for item in entries]
    total_python_us = sum(py_latencies)
    total_rust_us = sum(rust_latencies)
    speedup_ratio: dict[str, int] | None = None
    if total_rust_us > 0:
        ratio = Fraction(total_python_us, total_rust_us)
        speedup_ratio = {"numerator": ratio.numerator, "denominator": ratio.denominator}
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_exact_zero_wei": blocks_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_pools_compared": total_pools_compared,
        "total_mismatches": total_mismatches,
        "max_abs_diff_wei": str(max_abs_diff),
        "all_zero_wei_matched": (
            blocks_compared > 0
            and blocks_mismatched == 0
            and total_mismatches == 0
            and max_abs_diff == 0
        ),
        "median_python_us": _floor_median_int(py_latencies),
        "median_rust_us": _floor_median_int(rust_latencies),
        "total_python_us": total_python_us,
        "total_rust_us": total_rust_us,
        "speedup_ratio": speedup_ratio,
        **shadow.authority_flags(),
    }


def _validate_rust_shadow_parity(
    raw: object,
    *,
    block_number: int,
    ladder_size_strs: frozenset[str],
    expected_rungs: int,
) -> dict[str, Any]:
    prefix = f"block {block_number} rust_shadow_parity"
    if not isinstance(raw, dict):
        raise ValueError(f"{prefix} must be a JSON object")
    if frozenset(raw.keys()) != _RUST_SHADOW_PARITY_KEYS:
        raise ValueError(f"{prefix} carries missing or unexpected keys")
    shadow.reject_floats(raw, prefix)

    if raw.get("mode") != "shadow":
        raise ValueError(f"{prefix}.mode must be 'shadow'")
    if raw.get("schema") != shadow.RUST_WSTETH_TWO_HOP_SCHEMA:
        raise ValueError(f"{prefix}.schema must be {shadow.RUST_WSTETH_TWO_HOP_SCHEMA!r}")

    matched = raw.get("matched")
    if type(matched) is not bool:
        raise ValueError(f"{prefix}.matched must be a strict bool")

    rungs_compared = _strict_int(
        raw.get("rungs_compared"), f"{prefix}.rungs_compared", low=2, high=32
    )
    if rungs_compared != expected_rungs:
        raise ValueError(
            f"{prefix}.rungs_compared ({rungs_compared}) disagrees with ladder ({expected_rungs})"
        )
    mismatched_rungs = _strict_int(
        raw.get("mismatched_rungs"),
        f"{prefix}.mismatched_rungs",
        low=0,
        high=expected_rungs,
    )

    max_diff_str = raw.get("max_abs_diff_wei")
    if type(max_diff_str) is not str or _NONNEG_DEC_RE.fullmatch(max_diff_str) is None:
        raise ValueError(f"{prefix}.max_abs_diff_wei must be a canonical non-negative decimal str")
    max_abs_diff = int(max_diff_str, 10)

    python_quote_us = _strict_int(
        raw.get("python_quote_us"), f"{prefix}.python_quote_us", low=0, high=(1 << 63) - 1
    )
    rust_quote_us = _strict_int(
        raw.get("rust_quote_us"), f"{prefix}.rust_quote_us", low=0, high=(1 << 63) - 1
    )

    mismatches = raw.get("mismatches")
    if type(mismatches) is not list:
        raise ValueError(f"{prefix}.mismatches must be a list")
    if len(mismatches) != mismatched_rungs:
        raise ValueError(
            f"{prefix}.mismatches length ({len(mismatches)}) disagrees with "
            f"mismatched_rungs ({mismatched_rungs})"
        )

    seen_sizes: set[str] = set()
    computed_max_diff = 0
    for idx, entry in enumerate(mismatches):
        m_prefix = f"{prefix}.mismatches[{idx}]"
        if not isinstance(entry, dict) or frozenset(entry.keys()) != _RUST_SHADOW_MISMATCH_KEYS:
            raise ValueError(f"{m_prefix} must be a canonical mismatch object")
        size_str = entry.get("reth_out_wei")
        if type(size_str) is not str or size_str not in ladder_size_strs:
            raise ValueError(f"{m_prefix}.reth_out_wei is not a ladder rung size")
        if size_str in seen_sizes:
            raise ValueError(f"{m_prefix} duplicates rung size {size_str}")
        seen_sizes.add(size_str)

        fields = entry.get("fields")
        if (
            type(fields) is not list
            or not fields
            or not all(type(f) is str and bool(f) for f in fields)
            or len(set(fields)) != len(fields)
        ):
            raise ValueError(f"{m_prefix}.fields must be a non-empty list of unique strings")

        entry_diff_str = entry.get("max_abs_diff_wei")
        if type(entry_diff_str) is not str or _NONNEG_DEC_RE.fullmatch(entry_diff_str) is None:
            raise ValueError(f"{m_prefix}.max_abs_diff_wei must be canonical non-negative decimal")
        computed_max_diff = max(computed_max_diff, int(entry_diff_str, 10))

        py_map = entry.get("python")
        rust_map = entry.get("rust")
        field_set = set(fields)
        if (
            not isinstance(py_map, dict)
            or not isinstance(rust_map, dict)
            or set(py_map.keys()) != field_set
            or set(rust_map.keys()) != field_set
        ):
            raise ValueError(f"{m_prefix}.python/rust keys must match fields")
        entry_expected_diff = 0
        for field_name in fields:
            py_v = py_map[field_name]
            rust_v = rust_map[field_name]
            if py_v == rust_v and type(py_v) is type(rust_v):
                raise ValueError(f"{m_prefix} logged identical values for {field_name!r}")
            if (
                field_name.endswith("_wei")
                and type(py_v) is str
                and type(rust_v) is str
                and _SIGNED_DEC_RE.fullmatch(py_v) is not None
                and _SIGNED_DEC_RE.fullmatch(rust_v) is not None
            ):
                entry_expected_diff = max(entry_expected_diff, abs(int(py_v, 10) - int(rust_v, 10)))
        if int(entry_diff_str, 10) != entry_expected_diff:
            raise ValueError(
                f"{m_prefix}.max_abs_diff_wei ({entry_diff_str}) disagrees with logged diffs "
                f"({entry_expected_diff})"
            )

    if max_abs_diff != computed_max_diff:
        raise ValueError(
            f"{prefix}.max_abs_diff_wei ({max_abs_diff}) disagrees with mismatches "
            f"max ({computed_max_diff})"
        )

    expected_matched = mismatched_rungs == 0 and len(mismatches) == 0 and max_abs_diff == 0
    if matched is not expected_matched:
        raise ValueError(
            f"{prefix}.matched ({matched}) inconsistent with mismatched_rungs={mismatched_rungs}, "
            f"mismatches={len(mismatches)}, max_abs_diff_wei={max_abs_diff}"
        )

    return {
        "matched": matched,
        "rungs_compared": rungs_compared,
        "mismatched_rungs": mismatched_rungs,
        "max_abs_diff_wei": max_abs_diff,
        "python_quote_us": python_quote_us,
        "rust_quote_us": rust_quote_us,
    }


def _summarize_verified_rust_shadow(entries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    blocks_compared = len(entries)
    blocks_exact = sum(1 for item in entries if item["matched"] is True)
    blocks_mismatched = blocks_compared - blocks_exact
    total_rungs_compared = sum(int(item["rungs_compared"]) for item in entries)
    total_mismatches = sum(int(item["mismatched_rungs"]) for item in entries)
    max_abs_diff = max((int(item["max_abs_diff_wei"]) for item in entries), default=0)
    py_latencies = [int(item["python_quote_us"]) for item in entries]
    rust_latencies = [int(item["rust_quote_us"]) for item in entries]
    total_python_us = sum(py_latencies)
    total_rust_us = sum(rust_latencies)
    speedup_ratio: dict[str, int] | None = None
    if total_rust_us > 0:
        ratio = Fraction(total_python_us, total_rust_us)
        speedup_ratio = {"numerator": ratio.numerator, "denominator": ratio.denominator}
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_exact_zero_wei": blocks_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_rungs_compared": total_rungs_compared,
        "total_mismatches": total_mismatches,
        "max_abs_diff_wei": str(max_abs_diff),
        "median_python_us": _floor_median_int(py_latencies),
        "median_rust_us": _floor_median_int(rust_latencies),
        "total_python_us": total_python_us,
        "total_rust_us": total_rust_us,
        "speedup_ratio": speedup_ratio,
        "all_zero_wei_matched": (
            blocks_compared > 0
            and blocks_mismatched == 0
            and total_mismatches == 0
            and max_abs_diff == 0
        ),
        **shadow.authority_flags(),
    }


def _validate_rust_arbiter_parity(
    raw: object,
    *,
    block_number: int,
    stress_wei_strs: frozenset[str],
    expected_stress_regimes: int,
    crossover_pair_keys: frozenset[str],
    expected_crossovers: int,
) -> dict[str, Any]:
    prefix = f"block {block_number} rust_arbiter_parity"
    if not isinstance(raw, dict):
        raise ValueError(f"{prefix} must be a JSON object")
    if frozenset(raw.keys()) != _RUST_ARBITER_PARITY_KEYS:
        raise ValueError(f"{prefix} carries missing or unexpected keys")
    shadow.reject_floats(raw, prefix)

    if raw.get("mode") != "shadow":
        raise ValueError(f"{prefix}.mode must be 'shadow'")
    if raw.get("schema") != shadow.RUST_RETH_ARBITER_SCHEMA:
        raise ValueError(f"{prefix}.schema must be {shadow.RUST_RETH_ARBITER_SCHEMA!r}")

    matched = raw.get("matched")
    if type(matched) is not bool:
        raise ValueError(f"{prefix}.matched must be a strict bool")
    decision_sha256_matched = raw.get("decision_sha256_matched")
    if type(decision_sha256_matched) is not bool:
        raise ValueError(f"{prefix}.decision_sha256_matched must be a strict bool")

    stress_regimes_compared = _strict_int(
        raw.get("stress_regimes_compared"),
        f"{prefix}.stress_regimes_compared",
        low=1,
        high=shadow.MAX_STRESS_POINTS,
    )
    if stress_regimes_compared != expected_stress_regimes:
        raise ValueError(
            f"{prefix}.stress_regimes_compared ({stress_regimes_compared}) disagrees with "
            f"stress config ({expected_stress_regimes})"
        )
    stress_regimes_matched = _strict_int(
        raw.get("stress_regimes_matched"),
        f"{prefix}.stress_regimes_matched",
        low=0,
        high=expected_stress_regimes,
    )

    crossovers_compared = _strict_int(
        raw.get("crossovers_compared"),
        f"{prefix}.crossovers_compared",
        low=0,
        high=64,
    )
    if crossovers_compared != expected_crossovers:
        raise ValueError(
            f"{prefix}.crossovers_compared ({crossovers_compared}) disagrees with "
            f"recomputed crossovers ({expected_crossovers})"
        )
    crossovers_matched = _strict_int(
        raw.get("crossovers_matched"),
        f"{prefix}.crossovers_matched",
        low=0,
        high=expected_crossovers,
    )

    python_arbiter_us = _strict_int(
        raw.get("python_arbiter_us"), f"{prefix}.python_arbiter_us", low=0, high=(1 << 63) - 1
    )
    rust_arbiter_us = _strict_int(
        raw.get("rust_arbiter_us"), f"{prefix}.rust_arbiter_us", low=0, high=(1 << 63) - 1
    )

    mismatches = raw.get("mismatches")
    if type(mismatches) is not list:
        raise ValueError(f"{prefix}.mismatches must be a list")

    seen_targets: set[tuple[str, str]] = set()
    primary_mismatches = 0
    stress_mismatches = 0
    crossover_mismatches = 0

    for idx, entry in enumerate(mismatches):
        m_prefix = f"{prefix}.mismatches[{idx}]"
        if not isinstance(entry, dict) or frozenset(entry.keys()) != _RUST_ARBITER_MISMATCH_KEYS:
            raise ValueError(f"{m_prefix} must be a canonical mismatch object")
        scope = entry.get("scope")
        if type(scope) is not str or scope not in _RUST_ARBITER_MISMATCH_SCOPES:
            raise ValueError(f"{m_prefix}.scope invalid")
        target = entry.get("target")
        if type(target) is not str or not target:
            raise ValueError(f"{m_prefix}.target must be a non-empty str")
        key = (scope, target)
        if key in seen_targets:
            raise ValueError(f"{m_prefix} duplicates mismatch target {key!r}")
        seen_targets.add(key)

        if scope == "primary":
            if target != "primary":
                raise ValueError(f"{m_prefix}.target must be 'primary' for primary scope")
            primary_mismatches += 1
        elif scope == "stress":
            if target not in stress_wei_strs:
                raise ValueError(f"{m_prefix}.target {target!r} is not a configured stress wei")
            stress_mismatches += 1
        elif scope == "crossover":
            if target not in crossover_pair_keys:
                raise ValueError(f"{m_prefix}.target {target!r} is not a block crossover pair")
            crossover_mismatches += 1
        elif target in crossover_pair_keys:
            raise ValueError(
                f"{m_prefix}.target {target!r} cannot be an expected pair for crossover_extra"
            )

        fields = entry.get("fields")
        if (
            type(fields) is not list
            or not fields
            or not all(type(f) is str and bool(f) for f in fields)
            or len(set(fields)) != len(fields)
        ):
            raise ValueError(f"{m_prefix}.fields must be a non-empty list of unique strings")

        py_map = entry.get("python")
        rust_map = entry.get("rust")
        field_set = set(fields)
        if (
            not isinstance(py_map, dict)
            or not isinstance(rust_map, dict)
            or set(py_map.keys()) != field_set
            or set(rust_map.keys()) != field_set
        ):
            raise ValueError(f"{m_prefix}.python/rust keys must match fields")
        for field_name in fields:
            py_v = py_map[field_name]
            rust_v = rust_map[field_name]
            for side_name, side_v in (("python", py_v), ("rust", rust_v)):
                if side_v is not None and type(side_v) not in (bool, int, str):
                    raise ValueError(
                        f"{m_prefix}.{side_name}[{field_name!r}] has unsupported type "
                        f"{type(side_v).__name__}"
                    )
            if py_v == rust_v and type(py_v) is type(rust_v):
                raise ValueError(f"{m_prefix} logged identical values for {field_name!r}")

    expected_primary_mismatches = 0 if decision_sha256_matched else 1
    if primary_mismatches != expected_primary_mismatches:
        raise ValueError(
            f"{prefix} primary mismatch count ({primary_mismatches}) inconsistent with "
            f"decision_sha256_matched={decision_sha256_matched}"
        )
    if stress_mismatches != stress_regimes_compared - stress_regimes_matched:
        raise ValueError(
            f"{prefix} stress mismatch count ({stress_mismatches}) inconsistent with "
            f"stress_regimes_matched={stress_regimes_matched}/{stress_regimes_compared}"
        )
    if crossover_mismatches != crossovers_compared - crossovers_matched:
        raise ValueError(
            f"{prefix} crossover mismatch count ({crossover_mismatches}) inconsistent with "
            f"crossovers_matched={crossovers_matched}/{crossovers_compared}"
        )

    expected_matched = (
        decision_sha256_matched
        and stress_regimes_matched == stress_regimes_compared
        and crossovers_matched == crossovers_compared
        and len(mismatches) == 0
    )
    if matched is not expected_matched:
        raise ValueError(
            f"{prefix}.matched ({matched}) inconsistent with "
            f"decision_sha256_matched={decision_sha256_matched}, "
            f"stress={stress_regimes_matched}/{stress_regimes_compared}, "
            f"crossovers={crossovers_matched}/{crossovers_compared}, "
            f"mismatches={len(mismatches)}"
        )

    return {
        "matched": matched,
        "decision_sha256_matched": decision_sha256_matched,
        "stress_regimes_compared": stress_regimes_compared,
        "stress_regimes_matched": stress_regimes_matched,
        "crossovers_compared": crossovers_compared,
        "crossovers_matched": crossovers_matched,
        "mismatch_count": len(mismatches),
        "python_arbiter_us": python_arbiter_us,
        "rust_arbiter_us": rust_arbiter_us,
    }


def _summarize_verified_rust_arbiter_shadow(entries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    blocks_compared = len(entries)
    blocks_exact_sha256_matched = sum(
        1 for item in entries if item["matched"] is True and item["decision_sha256_matched"] is True
    )
    blocks_mismatched = blocks_compared - blocks_exact_sha256_matched
    total_stress_regimes_compared = sum(int(item["stress_regimes_compared"]) for item in entries)
    total_crossovers_compared = sum(int(item["crossovers_compared"]) for item in entries)
    total_mismatches = sum(int(item["mismatch_count"]) for item in entries)
    py_latencies = [int(item["python_arbiter_us"]) for item in entries]
    rust_latencies = [int(item["rust_arbiter_us"]) for item in entries]
    total_python_us = sum(py_latencies)
    total_rust_us = sum(rust_latencies)
    speedup_ratio: dict[str, int] | None = None
    if total_rust_us > 0:
        ratio = Fraction(total_python_us, total_rust_us)
        speedup_ratio = {"numerator": ratio.numerator, "denominator": ratio.denominator}
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_exact_sha256_matched": blocks_exact_sha256_matched,
        "blocks_mismatched": blocks_mismatched,
        "total_stress_regimes_compared": total_stress_regimes_compared,
        "total_crossovers_compared": total_crossovers_compared,
        "total_mismatches": total_mismatches,
        "all_exact_sha256_matched": (
            blocks_compared > 0
            and blocks_mismatched == 0
            and total_mismatches == 0
            and all(
                item["matched"] is True and item["decision_sha256_matched"] is True
                for item in entries
            )
        ),
        "median_python_us": _floor_median_int(py_latencies),
        "median_rust_us": _floor_median_int(rust_latencies),
        "total_python_us": total_python_us,
        "total_rust_us": total_rust_us,
        "speedup_ratio": speedup_ratio,
        **shadow.authority_flags(),
    }


def _validate_rust_joint_block_parity(
    raw: object,
    *,
    block_number: int,
    rebuilt_direct_quotes: Sequence[Mapping[str, Any]],
    ladder_size_strs: frozenset[str],
    expected_rungs: int,
    stress_wei_strs: frozenset[str],
    expected_stress_regimes: int,
    crossover_pair_keys: frozenset[str],
    expected_crossovers: int,
    expected_lifecycle_calibrated: bool,
) -> dict[str, Any]:
    prefix = f"block {block_number} rust_joint_block_parity"
    if not isinstance(raw, dict):
        raise ValueError(f"{prefix} must be a JSON object")
    if frozenset(raw.keys()) != _RUST_JOINT_BLOCK_PARITY_KEYS:
        raise ValueError(f"{prefix} carries missing or unexpected keys")
    shadow.reject_floats(raw, prefix)
    _require_authority_false(raw, prefix)

    if raw.get("mode") != "shadow":
        raise ValueError(f"{prefix}.mode must be 'shadow'")
    if raw.get("schema") != shadow.RUST_JOINT_BLOCK_SCHEMA:
        raise ValueError(f"{prefix}.schema must be {shadow.RUST_JOINT_BLOCK_SCHEMA!r}")

    all_exact_matched = raw.get("all_exact_matched")
    if type(all_exact_matched) is not bool:
        raise ValueError(f"{prefix}.all_exact_matched must be a strict bool")
    lifecycle_calibrated = raw.get("lifecycle_calibrated")
    if type(lifecycle_calibrated) is not bool:
        raise ValueError(f"{prefix}.lifecycle_calibrated must be a strict bool")
    if lifecycle_calibrated is not expected_lifecycle_calibrated:
        raise ValueError(
            f"{prefix}.lifecycle_calibrated ({lifecycle_calibrated}) disagrees with capture "
            f"lifecycle mode ({expected_lifecycle_calibrated})"
        )
    decision_sha256_matched = raw.get("decision_sha256_matched")
    if type(decision_sha256_matched) is not bool:
        raise ValueError(f"{prefix}.decision_sha256_matched must be a strict bool")

    expected_pools = len(shadow.CANONICAL_DIRECT_POOL_IDS)
    if len(rebuilt_direct_quotes) != expected_pools:
        raise ValueError(
            f"{prefix} rebuilt_direct_quotes count ({len(rebuilt_direct_quotes)}) "
            f"!= {expected_pools}"
        )
    rebuilt_direct_by_pid = {str(q["pool_id"]).lower(): q for q in rebuilt_direct_quotes}

    direct_pools_compared = _strict_int(
        raw.get("direct_pools_compared"),
        f"{prefix}.direct_pools_compared",
        low=1,
        high=expected_pools,
    )
    if direct_pools_compared != expected_pools:
        raise ValueError(
            f"{prefix}.direct_pools_compared ({direct_pools_compared}) disagrees with "
            f"direct pools ({expected_pools})"
        )
    direct_pools_exact_zero_wei = _strict_int(
        raw.get("direct_pools_exact_zero_wei"),
        f"{prefix}.direct_pools_exact_zero_wei",
        low=0,
        high=expected_pools,
    )
    direct_max_diff_str = raw.get("direct_max_abs_diff_wei")
    if (
        type(direct_max_diff_str) is not str
        or _NONNEG_DEC_RE.fullmatch(direct_max_diff_str) is None
    ):
        raise ValueError(
            f"{prefix}.direct_max_abs_diff_wei must be a canonical non-negative decimal str"
        )
    direct_max_abs_diff = int(direct_max_diff_str, 10)

    two_hop_rungs_compared = _strict_int(
        raw.get("two_hop_rungs_compared"),
        f"{prefix}.two_hop_rungs_compared",
        low=2,
        high=32,
    )
    if two_hop_rungs_compared != expected_rungs:
        raise ValueError(
            f"{prefix}.two_hop_rungs_compared ({two_hop_rungs_compared}) disagrees with "
            f"ladder ({expected_rungs})"
        )
    two_hop_rungs_exact_zero_wei = _strict_int(
        raw.get("two_hop_rungs_exact_zero_wei"),
        f"{prefix}.two_hop_rungs_exact_zero_wei",
        low=0,
        high=expected_rungs,
    )
    two_hop_max_diff_str = raw.get("two_hop_max_abs_diff_wei")
    if (
        type(two_hop_max_diff_str) is not str
        or _NONNEG_DEC_RE.fullmatch(two_hop_max_diff_str) is None
    ):
        raise ValueError(
            f"{prefix}.two_hop_max_abs_diff_wei must be a canonical non-negative decimal str"
        )
    two_hop_max_abs_diff = int(two_hop_max_diff_str, 10)

    stress_regimes_compared = _strict_int(
        raw.get("stress_regimes_compared"),
        f"{prefix}.stress_regimes_compared",
        low=1,
        high=shadow.MAX_STRESS_POINTS,
    )
    if stress_regimes_compared != expected_stress_regimes:
        raise ValueError(
            f"{prefix}.stress_regimes_compared ({stress_regimes_compared}) disagrees with "
            f"stress config ({expected_stress_regimes})"
        )
    stress_regimes_matched = _strict_int(
        raw.get("stress_regimes_matched"),
        f"{prefix}.stress_regimes_matched",
        low=0,
        high=expected_stress_regimes,
    )

    crossovers_compared = _strict_int(
        raw.get("crossovers_compared"),
        f"{prefix}.crossovers_compared",
        low=0,
        high=64,
    )
    if crossovers_compared != expected_crossovers:
        raise ValueError(
            f"{prefix}.crossovers_compared ({crossovers_compared}) disagrees with "
            f"recomputed crossovers ({expected_crossovers})"
        )
    crossovers_matched = _strict_int(
        raw.get("crossovers_matched"),
        f"{prefix}.crossovers_matched",
        low=0,
        high=expected_crossovers,
    )

    mismatches_count = _strict_int(
        raw.get("mismatches_count"),
        f"{prefix}.mismatches_count",
        low=0,
        high=256,
    )
    python_joint_block_us = _strict_int(
        raw.get("python_joint_block_us"),
        f"{prefix}.python_joint_block_us",
        low=0,
        high=(1 << 63) - 1,
    )
    rust_joint_block_us = _strict_int(
        raw.get("rust_joint_block_us"),
        f"{prefix}.rust_joint_block_us",
        low=0,
        high=(1 << 63) - 1,
    )

    mismatches = raw.get("mismatches")
    if type(mismatches) is not list:
        raise ValueError(f"{prefix}.mismatches must be a list")
    if len(mismatches) != mismatches_count:
        raise ValueError(
            f"{prefix}.mismatches length ({len(mismatches)}) disagrees with "
            f"mismatches_count ({mismatches_count})"
        )

    seen_targets: set[tuple[str, str]] = set()
    direct_mismatches = 0
    computed_direct_max_diff = 0
    two_hop_mismatches = 0
    computed_two_hop_max_diff = 0
    primary_mismatches = 0
    stress_mismatches = 0
    crossover_mismatches = 0

    for idx, entry in enumerate(mismatches):
        m_prefix = f"{prefix}.mismatches[{idx}]"
        if (
            not isinstance(entry, dict)
            or frozenset(entry.keys()) != _RUST_JOINT_BLOCK_MISMATCH_KEYS
        ):
            raise ValueError(f"{m_prefix} must be a canonical mismatch object")
        stage = entry.get("stage")
        if type(stage) is not str or stage not in _RUST_JOINT_BLOCK_MISMATCH_STAGES:
            raise ValueError(f"{m_prefix}.stage invalid")
        target = entry.get("target")
        if type(target) is not str or not target:
            raise ValueError(f"{m_prefix}.target must be a non-empty str")
        key = (stage, target)
        if key in seen_targets:
            raise ValueError(f"{m_prefix} duplicates mismatch target {key!r}")
        seen_targets.add(key)

        fields = entry.get("fields")
        if (
            type(fields) is not list
            or not fields
            or not all(type(f) is str and bool(f) for f in fields)
            or len(set(fields)) != len(fields)
        ):
            raise ValueError(f"{m_prefix}.fields must be a non-empty list of unique strings")

        entry_diff_str = entry.get("max_abs_diff_wei")
        if type(entry_diff_str) is not str or _NONNEG_DEC_RE.fullmatch(entry_diff_str) is None:
            raise ValueError(f"{m_prefix}.max_abs_diff_wei must be canonical non-negative decimal")
        entry_diff_int = int(entry_diff_str, 10)

        py_map = entry.get("python")
        rust_map = entry.get("rust")
        field_set = set(fields)
        if (
            not isinstance(py_map, dict)
            or not isinstance(rust_map, dict)
            or set(py_map.keys()) != field_set
            or set(rust_map.keys()) != field_set
        ):
            raise ValueError(f"{m_prefix}.python/rust keys must match fields")

        for field_name in fields:
            py_v = py_map[field_name]
            rust_v = rust_map[field_name]
            for side_name, side_v in (("python", py_v), ("rust", rust_v)):
                if side_v is not None and type(side_v) not in (bool, int, str):
                    raise ValueError(
                        f"{m_prefix}.{side_name}[{field_name!r}] has unsupported type "
                        f"{type(side_v).__name__}"
                    )
            if py_v == rust_v and type(py_v) is type(rust_v):
                raise ValueError(f"{m_prefix} logged identical values for {field_name!r}")

        if stage == "direct":
            if target not in shadow.CANONICAL_DIRECT_VENUE_BY_POOL_ID:
                raise ValueError(f"{m_prefix}.target is not a canonical direct pool_id")
            if not field_set.issubset(_RUST_DIRECT_MISMATCH_FIELDS):
                raise ValueError(f"{m_prefix}.fields invalid for direct stage")
            rebuilt_q = rebuilt_direct_by_pid[target]
            expected_py_status = str(rebuilt_q["status"])
            expected_py_eth_str = (
                None if rebuilt_q["eth_in_wei"] is None else str(rebuilt_q["eth_in_wei"])
            )
            entry_expected_diff = 0
            for field_name in fields:
                py_v = py_map[field_name]
                rust_v = rust_map[field_name]
                if field_name == "status":
                    if type(py_v) is not str or not py_v or type(rust_v) is not str or not rust_v:
                        raise ValueError(f"{m_prefix}.status values must be non-empty strings")
                    if py_v != expected_py_status:
                        raise ValueError(
                            f"{m_prefix}.python.status ({py_v!r}) disagrees with raw-byte "
                            f"recomputed status ({expected_py_status!r})"
                        )
                    if (py_v == "quoted") != (rust_v == "quoted") and "eth_in_wei" not in field_set:
                        raise ValueError(
                            f"{m_prefix} logged quoted/non-quoted status mismatch without "
                            "eth_in_wei"
                        )
                else:
                    for side_name, side_v in (("python", py_v), ("rust", rust_v)):
                        if side_v is not None and (
                            type(side_v) is not str or _NONNEG_DEC_RE.fullmatch(side_v) is None
                        ):
                            raise ValueError(
                                f"{m_prefix}.{side_name}.eth_in_wei must be None or canonical "
                                "non-negative decimal str"
                            )
                    if py_v != expected_py_eth_str:
                        raise ValueError(
                            f"{m_prefix}.python.eth_in_wei ({py_v!r}) disagrees with raw-byte "
                            f"recomputed eth_in_wei ({expected_py_eth_str!r})"
                        )
                    if type(py_v) is str and type(rust_v) is str:
                        entry_expected_diff = abs(int(py_v, 10) - int(rust_v, 10))
                    elif "status" not in field_set:
                        raise ValueError(
                            f"{m_prefix} logged eth_in_wei null mismatch without status mismatch"
                        )
            if entry_diff_int != entry_expected_diff:
                raise ValueError(
                    f"{m_prefix}.max_abs_diff_wei ({entry_diff_str}) disagrees with logged diffs "
                    f"({entry_expected_diff})"
                )
            direct_mismatches += 1
            computed_direct_max_diff = max(computed_direct_max_diff, entry_expected_diff)
        elif stage == "two_hop":
            if target not in ladder_size_strs:
                raise ValueError(f"{m_prefix}.target {target!r} is not a ladder rung size")
            entry_expected_diff = 0
            for field_name in fields:
                py_v = py_map[field_name]
                rust_v = rust_map[field_name]
                if (
                    field_name.endswith("_wei")
                    and type(py_v) is str
                    and type(rust_v) is str
                    and _SIGNED_DEC_RE.fullmatch(py_v) is not None
                    and _SIGNED_DEC_RE.fullmatch(rust_v) is not None
                ):
                    entry_expected_diff = max(
                        entry_expected_diff, abs(int(py_v, 10) - int(rust_v, 10))
                    )
            if entry_diff_int != entry_expected_diff:
                raise ValueError(
                    f"{m_prefix}.max_abs_diff_wei ({entry_diff_str}) disagrees with logged diffs "
                    f"({entry_expected_diff})"
                )
            two_hop_mismatches += 1
            computed_two_hop_max_diff = max(computed_two_hop_max_diff, entry_expected_diff)
        elif stage == "primary":
            if target != "primary":
                raise ValueError(f"{m_prefix}.target must be 'primary' for primary stage")
            if entry_diff_int != 0:
                raise ValueError(f"{m_prefix}.max_abs_diff_wei must be '0' for primary stage")
            primary_mismatches += 1
        elif stage == "stress":
            if target not in stress_wei_strs:
                raise ValueError(f"{m_prefix}.target {target!r} is not a configured stress wei")
            if entry_diff_int != 0:
                raise ValueError(f"{m_prefix}.max_abs_diff_wei must be '0' for stress stage")
            stress_mismatches += 1
        elif stage == "crossover":
            if target not in crossover_pair_keys:
                raise ValueError(f"{m_prefix}.target {target!r} is not a block crossover pair")
            if entry_diff_int != 0:
                raise ValueError(f"{m_prefix}.max_abs_diff_wei must be '0' for crossover stage")
            crossover_mismatches += 1
        elif stage == "crossover_extra":
            if target in crossover_pair_keys:
                raise ValueError(
                    f"{m_prefix}.target {target!r} cannot be an expected pair for crossover_extra"
                )
            if entry_diff_int != 0:
                raise ValueError(
                    f"{m_prefix}.max_abs_diff_wei must be '0' for crossover_extra stage"
                )
        else:
            if target != "lifecycle_adjusted_pool_ids":
                raise ValueError(
                    f"{m_prefix}.target must be 'lifecycle_adjusted_pool_ids' for lifecycle stage"
                )
            if entry_diff_int != 0:
                raise ValueError(f"{m_prefix}.max_abs_diff_wei must be '0' for lifecycle stage")

    if direct_mismatches != direct_pools_compared - direct_pools_exact_zero_wei:
        raise ValueError(
            f"{prefix} direct mismatch count ({direct_mismatches}) inconsistent with "
            f"direct_pools_exact_zero_wei={direct_pools_exact_zero_wei}/{direct_pools_compared}"
        )
    if direct_max_abs_diff != computed_direct_max_diff:
        raise ValueError(
            f"{prefix}.direct_max_abs_diff_wei ({direct_max_abs_diff}) disagrees with "
            f"direct mismatches max ({computed_direct_max_diff})"
        )
    if two_hop_mismatches != two_hop_rungs_compared - two_hop_rungs_exact_zero_wei:
        raise ValueError(
            f"{prefix} two_hop mismatch count ({two_hop_mismatches}) inconsistent with "
            f"two_hop_rungs_exact_zero_wei={two_hop_rungs_exact_zero_wei}/"
            f"{two_hop_rungs_compared}"
        )
    if two_hop_max_abs_diff != computed_two_hop_max_diff:
        raise ValueError(
            f"{prefix}.two_hop_max_abs_diff_wei ({two_hop_max_abs_diff}) disagrees with "
            f"two_hop mismatches max ({computed_two_hop_max_diff})"
        )
    expected_primary_mismatches = 0 if decision_sha256_matched else 1
    if primary_mismatches != expected_primary_mismatches:
        raise ValueError(
            f"{prefix} primary mismatch count ({primary_mismatches}) inconsistent with "
            f"decision_sha256_matched={decision_sha256_matched}"
        )
    if stress_mismatches != stress_regimes_compared - stress_regimes_matched:
        raise ValueError(
            f"{prefix} stress mismatch count ({stress_mismatches}) inconsistent with "
            f"stress_regimes_matched={stress_regimes_matched}/{stress_regimes_compared}"
        )
    if crossover_mismatches != crossovers_compared - crossovers_matched:
        raise ValueError(
            f"{prefix} crossover mismatch count ({crossover_mismatches}) inconsistent with "
            f"crossovers_matched={crossovers_matched}/{crossovers_compared}"
        )

    expected_all_exact = (
        direct_pools_compared > 0
        and direct_pools_exact_zero_wei == direct_pools_compared
        and direct_max_abs_diff == 0
        and two_hop_rungs_compared > 0
        and two_hop_rungs_exact_zero_wei == two_hop_rungs_compared
        and two_hop_max_abs_diff == 0
        and decision_sha256_matched
        and stress_regimes_matched == stress_regimes_compared
        and crossovers_matched == crossovers_compared
        and mismatches_count == 0
        and len(mismatches) == 0
    )
    if all_exact_matched is not expected_all_exact:
        raise ValueError(
            f"{prefix}.all_exact_matched ({all_exact_matched}) inconsistent with "
            f"direct={direct_pools_exact_zero_wei}/{direct_pools_compared}, "
            f"two_hop={two_hop_rungs_exact_zero_wei}/{two_hop_rungs_compared}, "
            f"decision_sha256_matched={decision_sha256_matched}, "
            f"stress={stress_regimes_matched}/{stress_regimes_compared}, "
            f"crossovers={crossovers_matched}/{crossovers_compared}, "
            f"mismatches_count={mismatches_count}"
        )

    return {
        "all_exact_matched": all_exact_matched,
        "direct_pools_compared": direct_pools_compared,
        "two_hop_rungs_compared": two_hop_rungs_compared,
        "stress_regimes_compared": stress_regimes_compared,
        "crossovers_compared": crossovers_compared,
        "mismatches_count": mismatches_count,
        "python_joint_block_us": python_joint_block_us,
        "rust_joint_block_us": rust_joint_block_us,
    }


def _summarize_verified_rust_joint_block_shadow(
    entries: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    blocks_compared = len(entries)
    blocks_all_exact = sum(1 for item in entries if item["all_exact_matched"] is True)
    blocks_mismatched = blocks_compared - blocks_all_exact
    total_direct_pools_compared = sum(int(item["direct_pools_compared"]) for item in entries)
    total_two_hop_rungs_compared = sum(int(item["two_hop_rungs_compared"]) for item in entries)
    total_stress_regimes_compared = sum(int(item["stress_regimes_compared"]) for item in entries)
    total_crossovers_compared = sum(int(item["crossovers_compared"]) for item in entries)
    total_mismatches = sum(int(item["mismatches_count"]) for item in entries)
    py_latencies = [int(item["python_joint_block_us"]) for item in entries]
    rust_latencies = [int(item["rust_joint_block_us"]) for item in entries]
    total_python_us = sum(py_latencies)
    total_rust_us = sum(rust_latencies)
    speedup_ratio: dict[str, int] | None = None
    if total_rust_us > 0:
        ratio = Fraction(total_python_us, total_rust_us)
        speedup_ratio = {"numerator": ratio.numerator, "denominator": ratio.denominator}
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_all_exact": blocks_all_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_direct_pools_compared": total_direct_pools_compared,
        "total_two_hop_rungs_compared": total_two_hop_rungs_compared,
        "total_stress_regimes_compared": total_stress_regimes_compared,
        "total_crossovers_compared": total_crossovers_compared,
        "total_mismatches": total_mismatches,
        "all_exact_matched": (
            blocks_compared > 0
            and blocks_mismatched == 0
            and total_mismatches == 0
            and all(item["all_exact_matched"] is True for item in entries)
        ),
        "median_python_us": _floor_median_int(py_latencies),
        "median_rust_us": _floor_median_int(rust_latencies),
        "total_python_us": total_python_us,
        "total_rust_us": total_rust_us,
        "speedup_ratio": speedup_ratio,
        **shadow.authority_flags(),
    }


def _validate_rust_joint_verdict_shadow(
    raw: object,
    *,
    block_number: int,
    expected_decision_sha256: str,
    expected_has_winner: bool,
    stress_wei_strs: frozenset[str],
    expected_stress_verdicts: int,
    crossover_pair_keys: frozenset[str],
    expected_crossovers: int,
    expected_lifecycle_calibrated: bool,
) -> dict[str, Any]:
    prefix = f"block {block_number} rust_joint_verdict_shadow"
    if not isinstance(raw, dict):
        raise ValueError(f"{prefix} must be a JSON object")
    if frozenset(raw.keys()) != _RUST_JOINT_VERDICT_SHADOW_KEYS:
        raise ValueError(f"{prefix} carries missing or unexpected keys")
    shadow.reject_floats(raw, prefix)
    _require_authority_false(raw, prefix)

    if raw.get("mode") != "shadow":
        raise ValueError(f"{prefix}.mode must be 'shadow'")
    if raw.get("schema") != shadow.RUST_JOINT_VERDICT_SCHEMA:
        raise ValueError(f"{prefix}.schema must be {shadow.RUST_JOINT_VERDICT_SCHEMA!r}")

    all_exact_matched = raw.get("all_exact_matched")
    if type(all_exact_matched) is not bool:
        raise ValueError(f"{prefix}.all_exact_matched must be a strict bool")
    lifecycle_calibrated = raw.get("lifecycle_calibrated")
    if type(lifecycle_calibrated) is not bool:
        raise ValueError(f"{prefix}.lifecycle_calibrated must be a strict bool")
    if lifecycle_calibrated is not expected_lifecycle_calibrated:
        raise ValueError(
            f"{prefix}.lifecycle_calibrated ({lifecycle_calibrated}) disagrees with capture "
            f"lifecycle mode ({expected_lifecycle_calibrated})"
        )
    decision_sha256_matched = raw.get("decision_sha256_matched")
    if type(decision_sha256_matched) is not bool:
        raise ValueError(f"{prefix}.decision_sha256_matched must be a strict bool")
    has_winner_matched = raw.get("has_winner_matched")
    if type(has_winner_matched) is not bool:
        raise ValueError(f"{prefix}.has_winner_matched must be a strict bool")
    winner_matched = raw.get("winner_matched")
    if type(winner_matched) is not bool:
        raise ValueError(f"{prefix}.winner_matched must be a strict bool")
    winning_quote_matched = raw.get("winning_quote_matched")
    if type(winning_quote_matched) is not bool:
        raise ValueError(f"{prefix}.winning_quote_matched must be a strict bool")

    recorded_sha = raw.get("decision_sha256")
    if type(recorded_sha) is not str or _HEX64_RE.fullmatch(recorded_sha) is None:
        raise ValueError(f"{prefix}.decision_sha256 must be a 64-character lowercase hex SHA-256")
    if decision_sha256_matched and recorded_sha != expected_decision_sha256:
        raise ValueError(
            f"{prefix}.decision_sha256 ({recorded_sha}) disagrees with raw-byte recomputed "
            f"decision_sha256 ({expected_decision_sha256}) while decision_sha256_matched=True"
        )
    if not decision_sha256_matched and recorded_sha == expected_decision_sha256:
        raise ValueError(
            f"{prefix}.decision_sha256 matches raw-byte recomputation while "
            "decision_sha256_matched=False"
        )

    stress_verdicts_compared = _strict_int(
        raw.get("stress_verdicts_compared"),
        f"{prefix}.stress_verdicts_compared",
        low=1,
        high=shadow.MAX_STRESS_POINTS,
    )
    if stress_verdicts_compared != expected_stress_verdicts:
        raise ValueError(
            f"{prefix}.stress_verdicts_compared ({stress_verdicts_compared}) disagrees with "
            f"stress config ({expected_stress_verdicts})"
        )
    stress_verdicts_matched = _strict_int(
        raw.get("stress_verdicts_matched"),
        f"{prefix}.stress_verdicts_matched",
        low=0,
        high=expected_stress_verdicts,
    )

    crossovers_compared = _strict_int(
        raw.get("crossovers_compared"),
        f"{prefix}.crossovers_compared",
        low=0,
        high=64,
    )
    if crossovers_compared != expected_crossovers:
        raise ValueError(
            f"{prefix}.crossovers_compared ({crossovers_compared}) disagrees with "
            f"recomputed crossovers ({expected_crossovers})"
        )
    crossovers_matched = _strict_int(
        raw.get("crossovers_matched"),
        f"{prefix}.crossovers_matched",
        low=0,
        high=expected_crossovers,
    )

    mismatches_count = _strict_int(
        raw.get("mismatches_count"),
        f"{prefix}.mismatches_count",
        low=0,
        high=256,
    )
    python_us = _strict_int(
        raw.get("python_us"),
        f"{prefix}.python_us",
        low=0,
        high=(1 << 63) - 1,
    )
    rust_us = _strict_int(
        raw.get("rust_us"),
        f"{prefix}.rust_us",
        low=0,
        high=(1 << 63) - 1,
    )

    mismatches = raw.get("mismatches")
    if type(mismatches) is not list:
        raise ValueError(f"{prefix}.mismatches must be a list")
    if len(mismatches) != mismatches_count:
        raise ValueError(
            f"{prefix}.mismatches length ({len(mismatches)}) disagrees with "
            f"mismatches_count ({mismatches_count})"
        )

    seen_targets: set[tuple[str, str]] = set()
    primary_mismatches = 0
    winner_mismatches = 0
    winning_quote_mismatches = 0
    stress_mismatches = 0
    crossover_mismatches = 0

    for idx, entry in enumerate(mismatches):
        m_prefix = f"{prefix}.mismatches[{idx}]"
        if (
            not isinstance(entry, dict)
            or frozenset(entry.keys()) != _RUST_JOINT_VERDICT_MISMATCH_KEYS
        ):
            raise ValueError(f"{m_prefix} must be a canonical mismatch object")
        stage = entry.get("stage")
        if type(stage) is not str or stage not in _RUST_JOINT_VERDICT_MISMATCH_STAGES:
            raise ValueError(f"{m_prefix}.stage invalid")
        target = entry.get("target")
        if type(target) is not str or not target:
            raise ValueError(f"{m_prefix}.target must be a non-empty str")
        key = (stage, target)
        if key in seen_targets:
            raise ValueError(f"{m_prefix} duplicates mismatch target {key!r}")
        seen_targets.add(key)

        fields = entry.get("fields")
        if (
            type(fields) is not list
            or not fields
            or not all(type(f) is str and bool(f) for f in fields)
            or len(set(fields)) != len(fields)
        ):
            raise ValueError(f"{m_prefix}.fields must be a non-empty list of unique strings")

        py_map = entry.get("python")
        rust_map = entry.get("rust")
        field_set = set(fields)
        if (
            not isinstance(py_map, dict)
            or not isinstance(rust_map, dict)
            or set(py_map.keys()) != field_set
            or set(rust_map.keys()) != field_set
        ):
            raise ValueError(f"{m_prefix}.python/rust keys must match fields")

        for field_name in fields:
            py_v = py_map[field_name]
            rust_v = rust_map[field_name]
            for side_name, side_v in (("python", py_v), ("rust", rust_v)):
                if side_v is not None and type(side_v) not in (bool, int, str):
                    raise ValueError(
                        f"{m_prefix}.{side_name}[{field_name!r}] has unsupported type "
                        f"{type(side_v).__name__}"
                    )
            if py_v == rust_v and type(py_v) is type(rust_v):
                raise ValueError(f"{m_prefix} logged identical values for {field_name!r}")

        if stage == "primary":
            if target != "primary":
                raise ValueError(f"{m_prefix}.target must be 'primary' for primary stage")
            if not field_set.issubset(_RUST_JOINT_VERDICT_PRIMARY_FIELDS):
                raise ValueError(f"{m_prefix}.fields invalid for primary stage")
            if ("decision_sha256" in field_set) is decision_sha256_matched:
                raise ValueError(
                    f"{m_prefix} decision_sha256 field conflicts with decision_sha256_matched"
                )
            if ("has_winner" in field_set) is has_winner_matched:
                raise ValueError(f"{m_prefix} has_winner field conflicts with has_winner_matched")
            if "decision_sha256" in field_set:
                if py_map["decision_sha256"] != expected_decision_sha256:
                    raise ValueError(
                        f"{m_prefix}.python.decision_sha256 disagrees with raw-byte recomputation"
                    )
                if rust_map["decision_sha256"] != recorded_sha:
                    raise ValueError(
                        f"{m_prefix}.rust.decision_sha256 disagrees with recorded decision_sha256"
                    )
            if "has_winner" in field_set:
                if py_map["has_winner"] is not expected_has_winner:
                    raise ValueError(
                        f"{m_prefix}.python.has_winner disagrees with raw-byte recomputation"
                    )
                if type(rust_map["has_winner"]) is not bool:
                    raise ValueError(f"{m_prefix}.rust.has_winner must be a strict bool")
            primary_mismatches += 1
        elif stage == "winner":
            if target != "winner":
                raise ValueError(f"{m_prefix}.target must be 'winner' for winner stage")
            if not field_set.issubset(_RUST_JOINT_VERDICT_WINNER_FIELDS):
                raise ValueError(f"{m_prefix}.fields invalid for winner stage")
            if "present" in field_set and field_set != {"present"}:
                raise ValueError(f"{m_prefix} present mismatch cannot combine with other fields")
            winner_mismatches += 1
        elif stage == "winning_quote":
            if target != "winning_quote":
                raise ValueError(
                    f"{m_prefix}.target must be 'winning_quote' for winning_quote stage"
                )
            if not field_set.issubset(_RUST_JOINT_VERDICT_WINNING_QUOTE_FIELDS):
                raise ValueError(f"{m_prefix}.fields invalid for winning_quote stage")
            winning_quote_mismatches += 1
        elif stage == "stress":
            if target not in stress_wei_strs:
                raise ValueError(f"{m_prefix}.target {target!r} is not a configured stress wei")
            if not field_set.issubset(_RUST_JOINT_VERDICT_STRESS_FIELDS):
                raise ValueError(f"{m_prefix}.fields invalid for stress stage")
            stress_mismatches += 1
        elif stage == "crossover":
            if target not in crossover_pair_keys:
                raise ValueError(f"{m_prefix}.target {target!r} is not a block crossover pair")
            if not field_set.issubset(_RUST_JOINT_VERDICT_CROSSOVER_FIELDS):
                raise ValueError(f"{m_prefix}.fields invalid for crossover stage")
            if "present" in field_set and field_set != {"present"}:
                raise ValueError(f"{m_prefix} present mismatch cannot combine with other fields")
            crossover_mismatches += 1
        else:
            if target in crossover_pair_keys:
                raise ValueError(
                    f"{m_prefix}.target {target!r} cannot be an expected pair for crossover_extra"
                )
            if field_set != {"present"}:
                raise ValueError(f"{m_prefix}.fields must be ['present'] for crossover_extra")

    expected_primary_mismatches = 0 if (decision_sha256_matched and has_winner_matched) else 1
    if primary_mismatches != expected_primary_mismatches:
        raise ValueError(
            f"{prefix} primary mismatch count ({primary_mismatches}) inconsistent with "
            f"decision_sha256_matched={decision_sha256_matched}, "
            f"has_winner_matched={has_winner_matched}"
        )
    expected_winner_mismatches = 0 if winner_matched else 1
    if winner_mismatches != expected_winner_mismatches:
        raise ValueError(
            f"{prefix} winner mismatch count ({winner_mismatches}) inconsistent with "
            f"winner_matched={winner_matched}"
        )
    expected_wq_mismatches = 0 if winning_quote_matched else 1
    if winning_quote_mismatches != expected_wq_mismatches:
        raise ValueError(
            f"{prefix} winning_quote mismatch count ({winning_quote_mismatches}) inconsistent "
            f"with winning_quote_matched={winning_quote_matched}"
        )
    if stress_mismatches != stress_verdicts_compared - stress_verdicts_matched:
        raise ValueError(
            f"{prefix} stress mismatch count ({stress_mismatches}) inconsistent with "
            f"stress_verdicts_matched={stress_verdicts_matched}/{stress_verdicts_compared}"
        )
    if crossover_mismatches != crossovers_compared - crossovers_matched:
        raise ValueError(
            f"{prefix} crossover mismatch count ({crossover_mismatches}) inconsistent with "
            f"crossovers_matched={crossovers_matched}/{crossovers_compared}"
        )

    expected_all_exact = (
        decision_sha256_matched
        and has_winner_matched
        and winner_matched
        and winning_quote_matched
        and stress_verdicts_matched == stress_verdicts_compared
        and crossovers_matched == crossovers_compared
        and mismatches_count == 0
        and len(mismatches) == 0
    )
    if all_exact_matched is not expected_all_exact:
        raise ValueError(
            f"{prefix}.all_exact_matched ({all_exact_matched}) inconsistent with "
            f"decision_sha256_matched={decision_sha256_matched}, "
            f"has_winner_matched={has_winner_matched}, "
            f"winner_matched={winner_matched}, "
            f"winning_quote_matched={winning_quote_matched}, "
            f"stress={stress_verdicts_matched}/{stress_verdicts_compared}, "
            f"crossovers={crossovers_matched}/{crossovers_compared}, "
            f"mismatches_count={mismatches_count}"
        )

    return {
        "all_exact_matched": all_exact_matched,
        "stress_verdicts_compared": stress_verdicts_compared,
        "crossovers_compared": crossovers_compared,
        "mismatches_count": mismatches_count,
        "python_us": python_us,
        "rust_us": rust_us,
    }


def _summarize_verified_rust_joint_verdict_shadow(
    entries: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    blocks_compared = len(entries)
    blocks_all_exact = sum(1 for item in entries if item["all_exact_matched"] is True)
    blocks_mismatched = blocks_compared - blocks_all_exact
    total_mismatches = sum(int(item["mismatches_count"]) for item in entries)
    total_stress_verdicts_compared = sum(int(item["stress_verdicts_compared"]) for item in entries)
    total_crossovers_compared = sum(int(item["crossovers_compared"]) for item in entries)
    py_latencies = [int(item["python_us"]) for item in entries]
    rust_latencies = [int(item["rust_us"]) for item in entries]
    total_python_us = sum(py_latencies)
    total_rust_us = sum(rust_latencies)
    speedup_ratio: dict[str, int] | None = None
    if total_rust_us > 0:
        ratio = Fraction(total_python_us, total_rust_us)
        speedup_ratio = {"numerator": ratio.numerator, "denominator": ratio.denominator}
    return {
        "mode": "shadow",
        "blocks_compared": blocks_compared,
        "blocks_all_exact": blocks_all_exact,
        "blocks_mismatched": blocks_mismatched,
        "total_mismatches": total_mismatches,
        "all_exact_matched": (
            blocks_compared > 0
            and blocks_mismatched == 0
            and total_mismatches == 0
            and all(item["all_exact_matched"] is True for item in entries)
        ),
        "total_stress_verdicts_compared": total_stress_verdicts_compared,
        "total_crossovers_compared": total_crossovers_compared,
        "median_rust_us": _floor_median_int(rust_latencies),
        "median_python_us": _floor_median_int(py_latencies),
        "total_rust_us": total_rust_us,
        "total_python_us": total_python_us,
        "speedup_ratio": speedup_ratio,
        **shadow.authority_flags(),
    }


def _validate_rust_size_sweep_shadow(
    raw: object,
    *,
    block_number: int,
    expected_sweep_sizes_wei: Sequence[int],
    expected_eip4895_injected: bool,
    expected_eip4895_wei: int | None,
    expected_probe_size_reth_wei: int,
    expected_lifecycle_calibrated: bool,
    py_ref: Mapping[str, Any],
    expected_capacity_mode: str = shadow.DEFAULT_SIZE_SWEEP_CAPACITY_MODE,
    expected_effective_collateral_eth_wei: int | None = None,
    expected_max_burnable_reth_wei: int | None = None,
    expected_capacity_cap_size_injected: bool = False,
    expected_capacity_cap_size_reth_wei: int | None = None,
) -> dict[str, Any]:
    prefix = f"block {block_number} rust_size_sweep_shadow"
    checked_capacity_mode = shadow.validate_size_sweep_capacity_mode(expected_capacity_mode)
    expected_keys = (
        _RUST_SIZE_SWEEP_SHADOW_KEYS
        if checked_capacity_mode == shadow.DEFAULT_SIZE_SWEEP_CAPACITY_MODE
        else _RUST_SIZE_SWEEP_SHADOW_BOUNDED_KEYS
    )
    if not isinstance(raw, dict):
        raise ValueError(f"{prefix} must be a JSON object")
    if frozenset(raw.keys()) != expected_keys:
        raise ValueError(f"{prefix} carries missing or unexpected keys")
    shadow.reject_floats(raw, prefix)
    _require_authority_false(raw, prefix)

    if raw.get("mode") != "shadow":
        raise ValueError(f"{prefix}.mode must be 'shadow'")
    if raw.get("schema") != shadow.RUST_SIZE_SWEEP_SCHEMA:
        raise ValueError(f"{prefix}.schema must be {shadow.RUST_SIZE_SWEEP_SCHEMA!r}")

    all_exact_matched = raw.get("all_exact_matched")
    if type(all_exact_matched) is not bool:
        raise ValueError(f"{prefix}.all_exact_matched must be a strict bool")
    lifecycle_calibrated = raw.get("lifecycle_calibrated")
    if type(lifecycle_calibrated) is not bool:
        raise ValueError(f"{prefix}.lifecycle_calibrated must be a strict bool")
    if lifecycle_calibrated is not expected_lifecycle_calibrated:
        raise ValueError(
            f"{prefix}.lifecycle_calibrated ({lifecycle_calibrated}) disagrees with capture "
            f"lifecycle mode ({expected_lifecycle_calibrated})"
        )

    expected_size_strs = [str(s) for s in expected_sweep_sizes_wei]
    if raw.get("sweep_sizes_reth_wei") != expected_size_strs:
        raise ValueError(
            f"{prefix}.sweep_sizes_reth_wei disagrees with deterministic raw-byte block sweep grid"
        )
    sizes_compared = _strict_int(
        raw.get("sizes_compared"),
        f"{prefix}.sizes_compared",
        low=1,
        high=shadow.MAX_TOTAL_SWEEP_SIZES,
    )
    if sizes_compared != len(expected_sweep_sizes_wei):
        raise ValueError(
            f"{prefix}.sizes_compared ({sizes_compared}) disagrees with sweep grid "
            f"({len(expected_sweep_sizes_wei)})"
        )
    sizes_exact_matched = _strict_int(
        raw.get("sizes_exact_matched"),
        f"{prefix}.sizes_exact_matched",
        low=0,
        high=sizes_compared,
    )
    optimal_matched = raw.get("optimal_matched")
    if type(optimal_matched) is not bool:
        raise ValueError(f"{prefix}.optimal_matched must be a strict bool")

    eip4895_injected = raw.get("eip4895_predicted_size_injected")
    if type(eip4895_injected) is not bool or eip4895_injected is not expected_eip4895_injected:
        raise ValueError(
            f"{prefix}.eip4895_predicted_size_injected disagrees with raw-byte minipool prediction"
        )
    expected_eip4895_str = None if expected_eip4895_wei is None else str(expected_eip4895_wei)
    if raw.get("eip4895_predicted_size_wei") != expected_eip4895_str:
        raise ValueError(
            f"{prefix}.eip4895_predicted_size_wei disagrees with raw-byte minipool prediction"
        )

    expected_canonical_fields: dict[str, object] = {
        "has_optimal": py_ref["has_optimal"],
        "eligible_sizes_count": py_ref["eligible_sizes_count"],
        "best_size_reth_wei": (
            None if py_ref["best_size_reth_wei"] is None else str(py_ref["best_size_reth_wei"])
        ),
        "best_decision_sha256": py_ref["best_decision_sha256"],
        "best_route_family": py_ref["best_route_family"],
        "best_route_id": py_ref["best_route_id"],
        "best_expected_net_profit_wei": py_ref["best_expected_net_profit_wei"],
        "best_policy_max_bribe_wei": py_ref["best_policy_max_bribe_wei"],
        "fixed_probe_size_reth_wei": str(expected_probe_size_reth_wei),
        "fixed_probe_expected_net_profit_wei": py_ref["fixed_probe_expected_net_profit_wei"],
        "optimal_beats_fixed_probe": py_ref["optimal_beats_fixed_probe"],
        "optimal_net_gain_over_fixed_wei": py_ref["optimal_net_gain_over_fixed_wei"],
    }
    expected_capacity_exhausted = False
    if checked_capacity_mode != shadow.DEFAULT_SIZE_SWEEP_CAPACITY_MODE:
        if expected_effective_collateral_eth_wei is None or expected_max_burnable_reth_wei is None:
            raise ValueError(f"{prefix} bounded validation requires effective collateral")
        expected_capacity_exhausted = (not py_ref["has_optimal"]) and bool(
            py_ref["unbounded_would_exceed_capacity"]
        )
        expected_canonical_fields.update(
            {
                "capacity_mode": checked_capacity_mode,
                "effective_collateral_eth_wei": str(expected_effective_collateral_eth_wei),
                "max_burnable_reth_wei": str(expected_max_burnable_reth_wei),
                "capacity_cap_size_injected": expected_capacity_cap_size_injected,
                "capacity_cap_size_reth_wei": (
                    None
                    if expected_capacity_cap_size_reth_wei is None
                    else str(expected_capacity_cap_size_reth_wei)
                ),
                "sizes_filtered_by_capacity": int(py_ref["sizes_filtered_by_capacity"]),
                "capacity_exhausted": expected_capacity_exhausted,
                "unbounded_would_exceed_capacity": bool(py_ref["unbounded_would_exceed_capacity"]),
                "unbounded_best_size_reth_wei": (
                    None
                    if py_ref["unbounded_best_size_reth_wei"] is None
                    else str(py_ref["unbounded_best_size_reth_wei"])
                ),
                "unbounded_best_expected_net_profit_wei": py_ref[
                    "unbounded_best_expected_net_profit_wei"
                ],
            }
        )
    for field_name, expected_val in expected_canonical_fields.items():
        actual_val = raw.get(field_name)
        if type(actual_val) is not type(expected_val) or actual_val != expected_val:
            raise ValueError(
                f"{prefix}.{field_name} ({actual_val!r}) disagrees with raw-byte Python "
                f"sweep recomputation ({expected_val!r})"
            )

    mismatches_count = _strict_int(
        raw.get("mismatches_count"),
        f"{prefix}.mismatches_count",
        low=0,
        high=sizes_compared + 1,
    )
    python_us = _strict_int(
        raw.get("python_us"),
        f"{prefix}.python_us",
        low=0,
        high=(1 << 63) - 1,
    )
    rust_us = _strict_int(
        raw.get("rust_us"),
        f"{prefix}.rust_us",
        low=0,
        high=(1 << 63) - 1,
    )

    mismatches = raw.get("mismatches")
    if type(mismatches) is not list:
        raise ValueError(f"{prefix}.mismatches must be a list")
    if len(mismatches) != mismatches_count:
        raise ValueError(
            f"{prefix}.mismatches length ({len(mismatches)}) disagrees with "
            f"mismatches_count ({mismatches_count})"
        )

    py_entry_by_size_str: dict[str, Mapping[str, Any]] = {
        str(entry["size_reth_wei"]): entry for entry in py_ref["results"]
    }
    seen_targets: set[tuple[str, str]] = set()
    size_entry_mismatches = 0
    optimal_mismatches = 0

    for idx, entry in enumerate(mismatches):
        m_prefix = f"{prefix}.mismatches[{idx}]"
        if not isinstance(entry, dict) or frozenset(entry.keys()) != _RUST_SIZE_SWEEP_MISMATCH_KEYS:
            raise ValueError(f"{m_prefix} must be a canonical mismatch object")
        stage = entry.get("stage")
        if type(stage) is not str or stage not in _RUST_SIZE_SWEEP_MISMATCH_STAGES:
            raise ValueError(f"{m_prefix}.stage invalid")
        target = entry.get("target")
        if type(target) is not str or not target:
            raise ValueError(f"{m_prefix}.target must be a non-empty str")
        key = (stage, target)
        if key in seen_targets:
            raise ValueError(f"{m_prefix} duplicates mismatch target {key!r}")
        seen_targets.add(key)

        fields = entry.get("fields")
        if (
            type(fields) is not list
            or not fields
            or not all(type(f) is str and bool(f) for f in fields)
            or len(set(fields)) != len(fields)
        ):
            raise ValueError(f"{m_prefix}.fields must be a non-empty list of unique strings")

        py_map = entry.get("python")
        rust_map = entry.get("rust")
        field_set = set(fields)
        if (
            not isinstance(py_map, dict)
            or not isinstance(rust_map, dict)
            or set(py_map.keys()) != field_set
            or set(rust_map.keys()) != field_set
        ):
            raise ValueError(f"{m_prefix}.python/rust keys must match fields")

        for field_name in fields:
            py_v = py_map[field_name]
            rust_v = rust_map[field_name]
            for side_name, side_v in (("python", py_v), ("rust", rust_v)):
                if side_v is not None and type(side_v) not in (bool, int, str):
                    raise ValueError(
                        f"{m_prefix}.{side_name}[{field_name!r}] has unsupported type "
                        f"{type(side_v).__name__}"
                    )
            if py_v == rust_v and type(py_v) is type(rust_v):
                raise ValueError(f"{m_prefix} logged identical values for {field_name!r}")

        if stage == "size_entry":
            py_entry_ref = py_entry_by_size_str.get(target)
            if py_entry_ref is None:
                raise ValueError(f"{m_prefix}.target {target!r} is not in block sweep sizes")
            if not field_set.issubset(_RUST_SIZE_SWEEP_ENTRY_FIELDS):
                raise ValueError(f"{m_prefix}.fields invalid for size_entry stage")
            for field_name in fields:
                raw_expected = py_entry_ref[field_name]
                expected_fmt = (
                    str(raw_expected)
                    if (
                        field_name in _RUST_SIZE_SWEEP_ENTRY_WEI_FIELDS
                        and type(raw_expected) is int
                    )
                    else raw_expected
                )
                if type(py_map[field_name]) is not type(expected_fmt) or (
                    py_map[field_name] != expected_fmt
                ):
                    raise ValueError(
                        f"{m_prefix}.python.{field_name} disagrees with raw-byte recomputation"
                    )
            size_entry_mismatches += 1
        else:
            if target != "optimal":
                raise ValueError(f"{m_prefix}.target must be 'optimal' for optimal stage")
            if not field_set.issubset(_RUST_SIZE_SWEEP_OPTIMAL_FIELDS):
                raise ValueError(f"{m_prefix}.fields invalid for optimal stage")
            for field_name in fields:
                raw_expected = py_ref[field_name]
                expected_fmt = (
                    str(raw_expected)
                    if (
                        field_name in _RUST_SIZE_SWEEP_OPTIMAL_WEI_FIELDS
                        and type(raw_expected) is int
                    )
                    else raw_expected
                )
                if type(py_map[field_name]) is not type(expected_fmt) or (
                    py_map[field_name] != expected_fmt
                ):
                    raise ValueError(
                        f"{m_prefix}.python.{field_name} disagrees with raw-byte recomputation"
                    )
            optimal_mismatches += 1

    if size_entry_mismatches != sizes_compared - sizes_exact_matched:
        raise ValueError(
            f"{prefix} size_entry mismatch count ({size_entry_mismatches}) inconsistent with "
            f"sizes_exact_matched={sizes_exact_matched}/{sizes_compared}"
        )
    expected_optimal_mismatches = 0 if optimal_matched else 1
    if optimal_mismatches != expected_optimal_mismatches:
        raise ValueError(
            f"{prefix} optimal mismatch count ({optimal_mismatches}) inconsistent with "
            f"optimal_matched={optimal_matched}"
        )

    expected_all_exact = (
        sizes_compared > 0
        and sizes_exact_matched == sizes_compared
        and optimal_matched
        and mismatches_count == 0
        and len(mismatches) == 0
    )
    if all_exact_matched is not expected_all_exact:
        raise ValueError(
            f"{prefix}.all_exact_matched ({all_exact_matched}) inconsistent with "
            f"sizes={sizes_exact_matched}/{sizes_compared}, "
            f"optimal_matched={optimal_matched}, mismatches_count={mismatches_count}"
        )

    verified_entry: dict[str, Any] = {
        "all_exact_matched": all_exact_matched,
        "sizes_compared": sizes_compared,
        "mismatches_count": mismatches_count,
        "best_route_family": py_ref["best_route_family"],
        "optimal_beats_fixed_probe": py_ref["optimal_beats_fixed_probe"],
        "eip4895_predicted_size_injected": eip4895_injected,
        "python_us": python_us,
        "rust_us": rust_us,
    }
    if checked_capacity_mode != shadow.DEFAULT_SIZE_SWEEP_CAPACITY_MODE:
        verified_entry["capacity_mode"] = checked_capacity_mode
        verified_entry["capacity_exhausted"] = expected_capacity_exhausted
        verified_entry["unbounded_would_exceed_capacity"] = bool(
            py_ref["unbounded_would_exceed_capacity"]
        )
        verified_entry["capacity_cap_size_injected"] = expected_capacity_cap_size_injected
        verified_entry["sizes_filtered_by_capacity"] = int(py_ref["sizes_filtered_by_capacity"])
    return verified_entry


def _validate_rust_size_sweep_summary(
    raw: object,
    *,
    expected_capacity_mode: str,
    blocks_evaluated: int,
    label: str = "summary.rust_size_sweep_shadow",
) -> None:
    """Fail-closed validation of Wave 41 legacy OR Wave 42 capacity-bounded sweep summary."""
    checked_mode = shadow.validate_size_sweep_capacity_mode(expected_capacity_mode)
    expected_keys = (
        _RUST_SIZE_SWEEP_SUMMARY_LEGACY_KEYS
        if checked_mode == shadow.DEFAULT_SIZE_SWEEP_CAPACITY_MODE
        else _RUST_SIZE_SWEEP_SUMMARY_BOUNDED_KEYS
    )
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object")
    if frozenset(raw.keys()) != expected_keys:
        raise ValueError(f"{label} carries missing or unexpected keys")
    shadow.reject_floats(raw, label)
    _require_authority_false(raw, label)
    if raw.get("mode") != "shadow":
        raise ValueError(f"{label}.mode must be 'shadow'")

    blocks_compared = _strict_int(
        raw.get("blocks_compared"), f"{label}.blocks_compared", low=0, high=blocks_evaluated
    )
    blocks_all_exact = _strict_int(
        raw.get("blocks_all_exact"), f"{label}.blocks_all_exact", low=0, high=blocks_compared
    )
    blocks_mismatched = _strict_int(
        raw.get("blocks_mismatched"), f"{label}.blocks_mismatched", low=0, high=blocks_compared
    )
    if blocks_mismatched != blocks_compared - blocks_all_exact:
        raise ValueError(f"{label}.blocks_mismatched disagrees with blocks_compared")
    total_sizes_compared = _strict_int(
        raw.get("total_sizes_compared"), f"{label}.total_sizes_compared", low=0
    )
    total_mismatches = _strict_int(raw.get("total_mismatches"), f"{label}.total_mismatches", low=0)
    if (blocks_mismatched > 0) != (total_mismatches > 0) or total_mismatches < blocks_mismatched:
        raise ValueError(f"{label}.total_mismatches conflicts with blocks_mismatched")

    if checked_mode != shadow.DEFAULT_SIZE_SWEEP_CAPACITY_MODE:
        cap_mode = raw.get("capacity_mode")
        if (
            type(cap_mode) is not str
            or cap_mode not in shadow.BOUNDED_SIZE_SWEEP_CAPACITY_MODES
            or cap_mode != checked_mode
        ):
            raise ValueError(f"{label}.capacity_mode must be {checked_mode!r}, got {cap_mode!r}")
        blocks_cap_exhausted = _strict_int(
            raw.get("blocks_capacity_exhausted"),
            f"{label}.blocks_capacity_exhausted",
            low=0,
            high=blocks_compared,
        )
        blocks_unbounded_revert = _strict_int(
            raw.get("blocks_unbounded_would_revert"),
            f"{label}.blocks_unbounded_would_revert",
            low=0,
            high=blocks_compared,
        )
        if blocks_cap_exhausted > blocks_unbounded_revert:
            raise ValueError(
                f"{label}.blocks_capacity_exhausted ({blocks_cap_exhausted}) exceeds "
                f"blocks_unbounded_would_revert ({blocks_unbounded_revert})"
            )
        _strict_int(
            raw.get("capacity_cap_sizes_injected"),
            f"{label}.capacity_cap_sizes_injected",
            low=0,
            high=blocks_compared,
        )
        total_filtered = _strict_int(
            raw.get("total_sizes_filtered_by_capacity"),
            f"{label}.total_sizes_filtered_by_capacity",
            low=0,
            high=total_sizes_compared,
        )
        if total_filtered < blocks_unbounded_revert:
            raise ValueError(
                f"{label}.total_sizes_filtered_by_capacity ({total_filtered}) is below "
                f"blocks_unbounded_would_revert ({blocks_unbounded_revert})"
            )


# ---------------------------------------------------------------------------
# Raw RPC stream cursor & SQLite ledger verification
# ---------------------------------------------------------------------------


class _RpcEvidenceCursor:
    """Strictly replays raw ``rpc/`` files sequentially against recorded SHA-256 digests."""

    def __init__(self, root: Path, entries: list[dict[str, Any]]) -> None:
        self.root = root
        self.entries = entries
        self.index = 0

    def peek_method(self) -> str | None:
        if self.index >= len(self.entries):
            return None
        entry = self.entries[self.index]
        if not isinstance(entry, dict):
            return None
        method = entry.get("method")
        return method if type(method) is str else None

    def take_result(self, method: str, params: list[object]) -> object:
        if self.index >= len(self.entries):
            raise ValueError("truncated RPC evidence stream")
        entry = self.entries[self.index]
        self.index += 1
        call_id = self.index
        if (
            not isinstance(entry, dict)
            or _strict_int(entry.get("id"), "evidence.id", low=1) != call_id
            or entry.get("method") != method
            or _strict_int(entry.get("status_code"), "evidence.status_code", low=0, high=999) != 200
        ):
            raise ValueError(f"unexpected evidence entry at id={call_id} for {method}")
        raw_pair: list[bytes] = []
        for kind in ("request", "response"):
            rel = f"rpc/{call_id:03d}-{method}.{kind}"
            if entry.get(f"{kind}_path") != rel:
                raise ValueError(f"evidence path mismatch at id={call_id}")
            data = _read_regular_file(self.root / rel, shadow.MAX_RESPONSE_BYTES)
            if sha256_hex(data) != entry.get(f"{kind}_sha256"):
                raise ValueError(f"evidence digest mismatch at {rel}")
            raw_pair.append(data)
        expected_req = canonical_json(
            {"jsonrpc": "2.0", "id": call_id, "method": method, "params": params}
        )
        if raw_pair[0] != expected_req:
            raise ValueError(f"retained {method} request bytes differ from expected call")
        envelope = shadow.strict_json_loads(raw_pair[1])
        if (
            not isinstance(envelope, dict)
            or envelope.get("jsonrpc") != "2.0"
            or _strict_int(envelope.get("id"), "response.id", low=1) != call_id
            or "error" in envelope
            or "result" not in envelope
        ):
            raise ValueError(f"malformed JSON-RPC response at id={call_id}")
        return envelope["result"]


def _verify_and_read_ledger(
    root: Path,
    *,
    source_alias: str,
    request_cap: int,
    min_interval_ms: int,
    expected_count: int,
    started_at_ms: int,
    retrieved_at_ms: int,
) -> tuple[list[int], str]:
    ledger_path = root / shadow.LEDGER_NAME
    shadow.reject_symlink_ancestors(ledger_path, shadow.LEDGER_NAME)
    policy = BudgetPolicy(source_alias, request_cap, min_interval_ms)
    with (
        original_rollback_file(ledger_path),
        RpcBudget(ledger_path, (policy,), read_only=True) as budget,
    ):
        counts = budget.counts()
        if counts.get(source_alias) != expected_count:
            raise ValueError("RpcBudget ledger count disagrees with shadow evidence count")
        stamps: list[int] = []
        for (raw,) in budget.db.execute("SELECT payload FROM rpc_usage ORDER BY seq"):
            stamps.append(_strict_int(json.loads(raw)["at_ms"], "ledger.at_ms"))
        tail_row = budget.db.execute(
            "SELECT digest FROM rpc_usage ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if tail_row is None or type(tail_row[0]) is not str:
            raise ValueError("empty RpcBudget ledger")
        tail_digest = tail_row[0]
    if len(stamps) != expected_count or not stamps:
        raise ValueError("ledger reservation stamp count mismatch")
    if stamps[0] < started_at_ms or stamps[-1] > retrieved_at_ms:
        raise ValueError("ledger reservation timestamps outside shadow session clock window")
    return stamps, tail_digest


def _parse_stress_config(raw: object) -> tuple[tuple[str, int], ...]:
    if not isinstance(raw, list) or not raw or len(raw) > shadow.MAX_STRESS_POINTS:
        raise ValueError("config.stress_base_fees must be a non-empty bounded list")
    labels: list[str] = []
    recorded_wei: list[int] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise ValueError(f"config.stress_base_fees[{idx}] must be an object")
        label = entry.get("base_fee_gwei")
        wei = entry.get("base_fee_wei")
        if type(label) is not str or type(wei) is not int or wei < 0:
            raise ValueError(f"config.stress_base_fees[{idx}] invalid label or wei")
        labels.append(label)
        recorded_wei.append(wei)
    reparsed = shadow.parse_stress_base_fees_gwei(",".join(labels))
    if tuple(w for _, w in reparsed) != tuple(recorded_wei):
        raise ValueError("config.stress_base_fees wei disagrees with exact Decimal/Fraction parse")
    return reparsed


def _verify_plan(
    root: Path,
    config: Mapping[str, Any],
    expected_plan_sha256: str,
    *,
    expected_lifecycle_model_json: Path | None = None,
) -> dict[str, Any]:
    raw_plan = config.get("plan")
    if not isinstance(raw_plan, Mapping) or raw_plan.get("schema") != shadow.PLAN_SCHEMA:
        raise ValueError("missing or invalid plan in shadow config")
    _require_authority_false(raw_plan, "config.plan")

    confirmations = shadow.validate_confirmations(config.get("confirmations"))
    probe_text = config.get("probe_size_reth_wei")
    if type(probe_text) is not str or _POS_DEC_RE.fullmatch(probe_text) is None:
        raise ValueError("invalid config.probe_size_reth_wei")
    probe_wei = _strict_int(
        int(probe_text, 10), "probe_size_reth_wei", low=1, high=shadow.INT128_BOUND - 1
    )

    inv_text = config.get("inventory_reth_wei")
    if type(inv_text) is not str or _NONNEG_DEC_RE.fullmatch(inv_text) is None:
        raise ValueError("invalid config.inventory_reth_wei")
    inventory_wei = int(inv_text, 10)
    if inventory_wei >= shadow.UINT256_BOUND:
        raise ValueError("config.inventory_reth_wei exceeds uint256")

    refill_bps = _strict_int(
        config.get("inventory_refill_cost_bps"),
        "config.inventory_refill_cost_bps",
        low=0,
        high=BPS_DENOM,
    )
    min_net_profit_wei = _strict_int(
        config.get("min_net_profit_wei"),
        "config.min_net_profit_wei",
        low=0,
        high=(1 << 127) - 1,
    )
    max_bribe_share_bps = _strict_int(
        config.get("max_bribe_share_bps"),
        "config.max_bribe_share_bps",
        low=0,
        high=BPS_DENOM,
    )
    max_ticks = _strict_int(
        config.get("max_ticks_per_pool"),
        "config.max_ticks_per_pool",
        low=1,
        high=64,
    )
    raw_haircuts = config.get("haircut_bps_candidates")
    if type(raw_haircuts) is not list:
        raise ValueError("config.haircut_bps_candidates must be a list")
    haircuts = validate_haircut_bps_candidates(raw_haircuts)
    stress_base_fees = _parse_stress_config(config.get("stress_base_fees"))

    rust_mode = config.get("rust_two_hop_mode")
    if type(rust_mode) is not str or rust_mode not in shadow.RUST_TWO_HOP_MODES:
        raise ValueError("invalid config.rust_two_hop_mode")

    lifecycle_cfg_keys = (
        "lifecycle_model_sha256",
        "lifecycle_model",
        "fast_inclusion_lag_blocks",
        "slow_inclusion_lag_blocks",
        "lifecycle_revert_share_of_miss_bps",
    )
    lifecycle_plan_keys = (
        "lifecycle_model_sha256",
        "fast_inclusion_lag_blocks",
        "slow_inclusion_lag_blocks",
        "lifecycle_revert_share_of_miss_bps",
    )
    has_lifecycle = any(k in config for k in lifecycle_cfg_keys) or any(
        k in raw_plan for k in lifecycle_plan_keys
    )
    lifecycle_model: dict[str, Any] | None = None
    lifecycle_model_sha256: str | None = None
    fast_lag_blocks = shadow.DEFAULT_FAST_INCLUSION_LAG_BLOCKS
    slow_lag_blocks = shadow.DEFAULT_SLOW_INCLUSION_LAG_BLOCKS
    if has_lifecycle:
        fast_lag_blocks = shadow.validate_inclusion_lag_blocks(
            config.get("fast_inclusion_lag_blocks"), "config.fast_inclusion_lag_blocks"
        )
        slow_lag_blocks = shadow.validate_inclusion_lag_blocks(
            config.get("slow_inclusion_lag_blocks"), "config.slow_inclusion_lag_blocks"
        )
        revert_share_bps = _strict_int(
            config.get("lifecycle_revert_share_of_miss_bps"),
            "config.lifecycle_revert_share_of_miss_bps",
            low=0,
            high=BPS_DENOM,
        )
        if revert_share_bps != DEFAULT_REVERT_SHARE_OF_MISS_BPS:
            raise ValueError("unsupported config.lifecycle_revert_share_of_miss_bps")
        lifecycle_model = shadow.verify_lifecycle_model_payload(
            config.get("lifecycle_model"),
            fast_lag_blocks=fast_lag_blocks,
            slow_lag_blocks=slow_lag_blocks,
            label="config.lifecycle_model",
        )
        cfg_model_sha = config.get("lifecycle_model_sha256")
        if type(cfg_model_sha) is not str or _HEX64_RE.fullmatch(cfg_model_sha) is None:
            raise ValueError("invalid config.lifecycle_model_sha256")
        if cfg_model_sha != lifecycle_model["model_sha256"]:
            raise ValueError(
                "config.lifecycle_model_sha256 disagrees with verified lifecycle_model.model_sha256"
            )
        lifecycle_model_sha256 = cfg_model_sha
        if expected_lifecycle_model_json is not None:
            ext_model = shadow.load_and_verify_lifecycle_model(
                expected_lifecycle_model_json,
                fast_lag_blocks=fast_lag_blocks,
                slow_lag_blocks=slow_lag_blocks,
            )
            if ext_model["model_sha256"] != lifecycle_model_sha256 or canonical_json(
                ext_model
            ) != canonical_json(lifecycle_model):
                raise ValueError(
                    "expected_lifecycle_model_json disagrees with capture lifecycle_model"
                )
    elif expected_lifecycle_model_json is not None:
        raise ValueError(
            "--expected-lifecycle-model-json supplied for capture without lifecycle calibration"
        )

    has_burn_cfg = (
        "capture_burn_receipts" in config
        or "tokens_burned_topic0" in config
        or "capture_burn_receipts" in raw_plan
    )
    capture_burn_receipts = False
    if has_burn_cfg:
        if config.get("capture_burn_receipts") is not True:
            raise ValueError("invalid config.capture_burn_receipts")
        if config.get("tokens_burned_topic0") != TOKENS_BURNED_TOPIC0:
            raise ValueError("shadow config constant mismatch for tokens_burned_topic0")
        capture_burn_receipts = True

    has_rust_direct_cfg = "rust_direct_mode" in config or "rust_direct_mode" in raw_plan
    rust_direct_mode = "off"
    if has_rust_direct_cfg:
        if config.get("rust_direct_mode") != "shadow":
            raise ValueError("invalid config.rust_direct_mode")
        rust_direct_mode = "shadow"

    has_rust_arbiter_cfg = "rust_arbiter_mode" in config or "rust_arbiter_mode" in raw_plan
    rust_arbiter_mode = "off"
    if has_rust_arbiter_cfg:
        if config.get("rust_arbiter_mode") != "shadow":
            raise ValueError("invalid config.rust_arbiter_mode")
        rust_arbiter_mode = "shadow"

    has_rust_joint_block_cfg = (
        "rust_joint_block_mode" in config or "rust_joint_block_mode" in raw_plan
    )
    rust_joint_block_mode = "off"
    if has_rust_joint_block_cfg:
        if config.get("rust_joint_block_mode") != "shadow":
            raise ValueError("invalid config.rust_joint_block_mode")
        rust_joint_block_mode = "shadow"

    has_rust_joint_verdict_cfg = (
        "rust_joint_verdict_mode" in config or "rust_joint_verdict_mode" in raw_plan
    )
    rust_joint_verdict_mode = "off"
    if has_rust_joint_verdict_cfg:
        if config.get("rust_joint_verdict_mode") != "shadow":
            raise ValueError("invalid config.rust_joint_verdict_mode")
        rust_joint_verdict_mode = "shadow"

    has_rust_size_sweep_cfg = any(
        k in config
        for k in ("rust_size_sweep_mode", "sweep_sizes_reth_wei", "size_sweep_capacity_mode")
    ) or any(
        k in raw_plan
        for k in ("rust_size_sweep_mode", "sweep_sizes_reth_wei", "size_sweep_capacity_mode")
    )
    rust_size_sweep_mode = "off"
    capture_sweep_sizes_wei: tuple[int, ...] | None = None
    capture_size_sweep_capacity_mode = shadow.DEFAULT_SIZE_SWEEP_CAPACITY_MODE
    if has_rust_size_sweep_cfg:
        if config.get("rust_size_sweep_mode") != "shadow":
            raise ValueError("invalid config.rust_size_sweep_mode")
        raw_sweep_list = config.get("sweep_sizes_reth_wei")
        if (
            type(raw_sweep_list) is not list
            or not 1 <= len(raw_sweep_list) <= shadow.MAX_CONFIGURED_SWEEP_SIZES
        ):
            raise ValueError("invalid config.sweep_sizes_reth_wei")
        parsed_sweep_ints: list[int] = []
        for idx, item in enumerate(raw_sweep_list):
            if type(item) is not str or _POS_DEC_RE.fullmatch(item) is None:
                raise ValueError(f"invalid config.sweep_sizes_reth_wei[{idx}]")
            parsed_sweep_ints.append(int(item, 10))
        capture_sweep_sizes_wei = shadow.validate_sweep_sizes_reth_wei(parsed_sweep_ints)
        if [str(s) for s in capture_sweep_sizes_wei] != raw_sweep_list:
            raise ValueError("config.sweep_sizes_reth_wei must be strictly ascending canonical")
        if "size_sweep_capacity_mode" in config or "size_sweep_capacity_mode" in raw_plan:
            raw_cap_mode = config.get("size_sweep_capacity_mode")
            if (
                type(raw_cap_mode) is not str
                or raw_cap_mode not in shadow.BOUNDED_SIZE_SWEEP_CAPACITY_MODES
            ):
                raise ValueError("invalid config.size_sweep_capacity_mode")
            capture_size_sweep_capacity_mode = raw_cap_mode
        rust_size_sweep_mode = "shadow"

    rebuilt_plan = shadow.build_joint_arbiter_plan(
        probe_size_reth_wei=probe_wei,
        inventory_reth_wei=inventory_wei,
        inventory_refill_cost_bps=refill_bps,
        haircut_bps_candidates=haircuts,
        stress_base_fees=stress_base_fees,
        confirmations=confirmations,
        max_ticks_per_pool=max_ticks,
        min_net_profit_wei=min_net_profit_wei,
        max_bribe_share_bps=max_bribe_share_bps,
        rust_direct_mode=rust_direct_mode,
        rust_two_hop_mode=rust_mode,
        rust_arbiter_mode=rust_arbiter_mode,
        rust_joint_block_mode=rust_joint_block_mode,
        rust_joint_verdict_mode=rust_joint_verdict_mode,
        rust_size_sweep_mode=rust_size_sweep_mode,
        sweep_sizes_reth_wei=capture_sweep_sizes_wei,
        size_sweep_capacity_mode=capture_size_sweep_capacity_mode,
        lifecycle_model_sha256=lifecycle_model_sha256,
        fast_inclusion_lag_blocks=fast_lag_blocks,
        slow_inclusion_lag_blocks=slow_lag_blocks,
        capture_burn_receipts=capture_burn_receipts,
    )
    if canonical_json(rebuilt_plan) != canonical_json(raw_plan):
        raise ValueError("config.plan disagrees with independently rebuilt plan")
    plan_file = root / shadow.PLAN_NAME
    if _read_regular_file(plan_file, 65_536) != canonical_json(rebuilt_plan):
        raise ValueError("plan.json file disagrees with config plan")
    if rebuilt_plan["plan_sha256"] != expected_plan_sha256:
        raise ValueError(
            f"plan_sha256 mismatch: expected {expected_plan_sha256}, "
            f"got {rebuilt_plan['plan_sha256']}"
        )

    return {
        "plan": rebuilt_plan,
        "confirmations": confirmations,
        "probe_size_reth_wei": probe_wei,
        "inventory_reth_wei": inventory_wei,
        "inventory_refill_cost_bps": refill_bps,
        "haircut_bps_candidates": haircuts,
        "stress_base_fees": stress_base_fees,
        "min_net_profit_wei": min_net_profit_wei,
        "max_bribe_share_bps": max_bribe_share_bps,
        "max_ticks_per_pool": max_ticks,
        "rust_direct_mode": rust_direct_mode,
        "rust_two_hop_mode": rust_mode,
        "rust_arbiter_mode": rust_arbiter_mode,
        "rust_joint_block_mode": rust_joint_block_mode,
        "rust_joint_verdict_mode": rust_joint_verdict_mode,
        "rust_size_sweep_mode": rust_size_sweep_mode,
        "sweep_sizes_reth_wei": capture_sweep_sizes_wei,
        "size_sweep_capacity_mode": capture_size_sweep_capacity_mode,
        "lifecycle_model": lifecycle_model,
        "lifecycle_model_sha256": lifecycle_model_sha256,
        "fast_inclusion_lag_blocks": fast_lag_blocks,
        "slow_inclusion_lag_blocks": slow_lag_blocks,
        "capture_burn_receipts": capture_burn_receipts,
    }


# ---------------------------------------------------------------------------
# Main Offline Zero-RPC Raw-Byte Replay Verifier
# ---------------------------------------------------------------------------


def replay_joint_arbiter(
    shadow_report_path: Path,
    expected_plan_sha256: str,
    *,
    expected_lifecycle_model_json: Path | None = None,
    rust_joint_verdict_mode: str = "off",
    rust_joint_verdict_bridge: shadow.RethJointBlockVerdictBridge | None = None,
    rust_size_sweep_mode: str = "off",
    sweep_sizes_reth: str | Sequence[int] | None = None,
    size_sweep_capacity_mode: str | None = None,
    rust_size_sweep_bridge: shadow.RethJointBlockSizeSweepBridge | None = None,
    rust_bridge: shadow.AnyRustShadowBridge | None = None,
) -> dict[str, Any]:
    """Verify one joint Direct + wstETH 2-hop arbiter capture completely offline (0 RPC)."""
    if type(expected_plan_sha256) is not str or _HEX64_RE.fullmatch(expected_plan_sha256) is None:
        raise ValueError("expected_plan_sha256 must be a 64-character lowercase hex SHA-256")
    if (
        type(rust_joint_verdict_mode) is not str
        or rust_joint_verdict_mode not in shadow.RUST_JOINT_VERDICT_MODES
    ):
        raise ValueError("rust_joint_verdict_mode must be 'off' or 'shadow'")
    if (
        type(rust_size_sweep_mode) is not str
        or rust_size_sweep_mode not in shadow.RUST_SIZE_SWEEP_MODES
    ):
        raise ValueError("rust_size_sweep_mode must be 'off' or 'shadow'")
    override_capacity_mode: str | None = None
    if size_sweep_capacity_mode is not None:
        override_capacity_mode = shadow.validate_size_sweep_capacity_mode(size_sweep_capacity_mode)
        if rust_size_sweep_mode != "shadow":
            raise ValueError(
                "size_sweep_capacity_mode override requires rust_size_sweep_mode='shadow'"
            )

    override_sweep_sizes_wei: tuple[int, ...] | None = None
    if sweep_sizes_reth is not None:
        if isinstance(sweep_sizes_reth, str):
            override_sweep_sizes_wei = shadow.parse_sweep_sizes_reth(sweep_sizes_reth)
        else:
            override_sweep_sizes_wei = shadow.validate_sweep_sizes_reth_wei(sweep_sizes_reth)

    shared_default_bridge: FastpathBridge | None = None

    def _get_default_bridge() -> FastpathBridge:
        nonlocal shared_default_bridge
        if shared_default_bridge is None:
            shared_default_bridge = shadow._load_default_fastpath_bridge()
        return shared_default_bridge

    active_replay_verdict_bridge: shadow.RethJointBlockVerdictBridge | None = (
        shadow.resolve_rust_joint_verdict_bridge(
            rust_joint_verdict_bridge,
            rust_bridge,
            default_factory=_get_default_bridge,
        )
        if rust_joint_verdict_mode == "shadow"
        else None
    )
    active_replay_size_sweep_bridge: shadow.RethJointBlockSizeSweepBridge | None = (
        shadow.resolve_rust_size_sweep_bridge(
            rust_size_sweep_bridge,
            rust_bridge,
            default_factory=_get_default_bridge,
        )
        if rust_size_sweep_mode == "shadow"
        else None
    )
    shadow.reject_symlink_ancestors(shadow_report_path, "--shadow")
    if shadow_report_path.is_symlink() or shadow_report_path.parent.is_symlink():
        raise ValueError("refusing symlinked shadow report or parent directory")

    root = shadow_report_path.parent
    rpc_dir = root / "rpc"
    if rpc_dir.is_symlink() or not rpc_dir.is_dir():
        raise ValueError("missing or symlinked rpc/ directory")

    raw_report = _read_regular_file(shadow_report_path, _MAX_DOCUMENT_BYTES)
    report = shadow.strict_json_loads(raw_report)
    if not isinstance(report, dict):
        raise ValueError("shadow report must be a JSON object")
    shadow.reject_floats(report, "shadow_report")
    if report.get("schema") != shadow.SHADOW_REPORT_SCHEMA:
        raise ValueError("unexpected shadow report schema")
    _require_authority_false(report, "shadow_report")
    _require_nested_non_authority(report, "shadow_report")
    if _strict_int(report.get("chain_id"), "chain_id", low=1) != shadow.CHAIN_ID:
        raise ValueError("unsupported chain_id")
    if report.get("rpc_cost_usd") not in (0, "0"):
        raise ValueError("shadow report rpc_cost_usd must be 0 or '0'")
    if shadow.seal_report(report) != report:
        raise ValueError("shadow_report report_sha256 verification failed")
    if report.get("fault", True) is not None or report.get("stop_reason") != "max_blocks_reached":
        raise ValueError("shadow session did not complete cleanly without fault")

    source_url = shadow.validate_rpc_url(str(report.get("source", "")))
    source_alias = report.get("source_alias")
    if type(source_alias) is not str or source_alias != shadow.SOURCE_ALIAS:
        raise ValueError("unexpected shadow source_alias")

    config = report.get("config")
    evidence = report.get("evidence")
    blocks_json = report.get("blocks")
    if (
        not isinstance(config, dict)
        or not isinstance(evidence, list)
        or not isinstance(blocks_json, list)
        or len(blocks_json) < 2
    ):
        raise ValueError("shadow report missing config, evidence, or >= 2 blocks")

    max_blocks = _strict_int(config.get("max_blocks"), "config.max_blocks", low=2, high=10_000)
    if len(blocks_json) != max_blocks:
        raise ValueError("shadow blocks count disagrees with config.max_blocks")
    request_cap = _strict_int(
        report.get("request_cap"), "report.request_cap", low=10, high=1_000_000
    )
    if _strict_int(config.get("max_requests"), "config.max_requests", low=10) != request_cap:
        raise ValueError("config.max_requests disagrees with report.request_cap")
    requests_used = _strict_int(report.get("requests_used"), "report.requests_used", low=1)
    if requests_used != len(evidence) or requests_used > request_cap:
        raise ValueError("requests_used disagrees with evidence count or exceeds cap")
    min_interval_ms = _strict_int(
        config.get("min_interval_ms"), "config.min_interval_ms", low=0, high=60_000
    )
    started_at_ms = _strict_int(report.get("started_at_ms"), "started_at_ms", low=0)
    retrieved_at_ms = _strict_int(report.get("retrieved_at_ms"), "retrieved_at_ms", low=0)
    if retrieved_at_ms < started_at_ms:
        raise ValueError("retrieved_at_ms precedes started_at_ms")

    verified_cfg = _verify_plan(
        root,
        config,
        expected_plan_sha256,
        expected_lifecycle_model_json=expected_lifecycle_model_json,
    )
    confirmations: int = verified_cfg["confirmations"]
    probe_size_reth_wei: int = verified_cfg["probe_size_reth_wei"]
    inventory_reth_wei: int = verified_cfg["inventory_reth_wei"]
    inventory_refill_cost_bps: int = verified_cfg["inventory_refill_cost_bps"]
    haircut_candidates: tuple[int, ...] = verified_cfg["haircut_bps_candidates"]
    stress_base_fees: tuple[tuple[str, int], ...] = verified_cfg["stress_base_fees"]
    min_net_profit_wei: int = verified_cfg["min_net_profit_wei"]
    max_bribe_share_bps: int = verified_cfg["max_bribe_share_bps"]
    max_ticks_per_pool: int = verified_cfg["max_ticks_per_pool"]
    rust_direct_mode: str = verified_cfg["rust_direct_mode"]
    rust_two_hop_mode: str = verified_cfg["rust_two_hop_mode"]
    rust_arbiter_mode: str = verified_cfg["rust_arbiter_mode"]
    rust_joint_block_mode: str = verified_cfg["rust_joint_block_mode"]
    capture_rust_joint_verdict_mode: str = verified_cfg["rust_joint_verdict_mode"]
    capture_rust_size_sweep_mode: str = verified_cfg["rust_size_sweep_mode"]
    capture_sweep_sizes_wei: tuple[int, ...] | None = verified_cfg["sweep_sizes_reth_wei"]
    capture_size_sweep_capacity_mode: str = verified_cfg["size_sweep_capacity_mode"]
    replay_size_sweep_capacity_mode: str = (
        override_capacity_mode
        if override_capacity_mode is not None
        else capture_size_sweep_capacity_mode
    )
    replay_sweep_sizes_wei: tuple[int, ...] = (
        override_sweep_sizes_wei
        if override_sweep_sizes_wei is not None
        else (
            capture_sweep_sizes_wei
            if capture_sweep_sizes_wei is not None
            else shadow.DEFAULT_SWEEP_SIZES_RETH_WEI
        )
    )
    wsteth_two_hop_plan: dict[str, Any] = verified_cfg["plan"]["wsteth_two_hop_plan"]
    lifecycle_model: dict[str, Any] | None = verified_cfg["lifecycle_model"]
    lifecycle_model_sha256: str | None = verified_cfg["lifecycle_model_sha256"]
    fast_lag_blocks: int = verified_cfg["fast_inclusion_lag_blocks"]
    slow_lag_blocks: int = verified_cfg["slow_inclusion_lag_blocks"]
    capture_burn_receipts: bool = verified_cfg["capture_burn_receipts"]

    expected_constants: dict[str, Any] = {
        "multicall3": MULTICALL3,
        "reth": RETH_TOKEN,
        "wsteth": WSTETH_TOKEN,
        "ekubo_core": EKUBO_CORE,
        "ekubo_eth_reth_pool_id": EKUBO_ETH_RETH_POOL_ID,
        "ekubo_eth_wsteth_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
        "univ4_pool_manager": UNIV4_POOL_MANAGER,
        "univ4_state_view": UNIV4_STATE_VIEW,
        "direct_pool_ids": list(shadow.CANONICAL_DIRECT_POOL_IDS),
        "univ4_wsteth_reth_pool_ids": list(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS),
        "rocket_minipool_manager": ROCKET_MINIPOOL_MANAGER,
    }
    for const_key, const_val in expected_constants.items():
        if config.get(const_key) != const_val:
            raise ValueError(f"shadow config constant mismatch for {const_key}")

    # Verify exact 1-to-1 file accounting in rpc/ (no missing/extra files, no symlinks).
    expected_rpc_files: set[str] = set()
    for entry in evidence:
        if not isinstance(entry, dict):
            raise ValueError("evidence entry must be a dict")
        for key in ("request_path", "response_path"):
            val = entry.get(key)
            if type(val) is not str:
                raise ValueError(f"evidence missing {key}")
            expected_rpc_files.add(val)
    actual_rpc_files: set[str] = set()
    for child in rpc_dir.iterdir():
        if child.is_symlink() or not child.is_file():
            raise ValueError(f"unexpected symlink or non-file in rpc/: {child.name}")
        actual_rpc_files.add(f"rpc/{child.name}")
    if actual_rpc_files != expected_rpc_files:
        raise ValueError("unaccounted or missing files in rpc/ directory")

    stamps, ledger_tail_sha256 = _verify_and_read_ledger(
        root,
        source_alias=source_alias,
        request_cap=request_cap,
        min_interval_ms=min_interval_ms,
        expected_count=len(evidence),
        started_at_ms=started_at_ms,
        retrieved_at_ms=retrieved_at_ms,
    )

    cursor = _RpcEvidenceCursor(root, evidence)
    if shadow.parse_qty(cursor.take_result("eth_chainId", []), "eth_chainId") != shadow.CHAIN_ID:
        raise ValueError("retained eth_chainId is not Ethereum Mainnet (0x1)")

    polls_made = 0
    last_head_number: int | None = None
    known_target_block: int | None = None
    prior_header: dict[str, Any] | None = None
    prior_quoted_at_ms: int | None = None
    seen_hashes: set[str] = set()
    seen_txs: set[str] = set()

    block_contexts: list[shadow.BlockArbitrationContext] = []
    block_ledger_events: list[dict[str, Any]] = []
    verified_rust_direct_parities: list[dict[str, Any]] = []
    verified_rust_parities: list[dict[str, Any]] = []
    verified_rust_arbiter_parities: list[dict[str, Any]] = []
    verified_rust_joint_block_parities: list[dict[str, Any]] = []
    verified_rust_joint_verdict_parities: list[dict[str, Any]] = []
    replay_rust_joint_verdict_parities: list[dict[str, Any]] = []
    verified_rust_size_sweep_parities: list[dict[str, Any]] = []
    replay_rust_size_sweep_parities: list[dict[str, Any]] = []
    stress_wei_strs = frozenset(str(wei) for _, wei in stress_base_fees)
    route_win_counts = shadow.empty_win_counts()
    calibrated_route_win_counts = shadow.empty_win_counts()
    lifecycle_flip_counts = shadow.empty_lifecycle_flip_counts()
    lifecycle_uncalibrated_occurrences: Counter[str] = Counter()
    burn_route_class_counts = shadow.empty_burn_route_class_counts()
    all_burn_attributions: list[WstethTwoHopAttribution] = []
    verified_burn_receipts: list[dict[str, Any]] = []
    blocks_with_burns = 0
    total_burn_logs = 0
    observed_max_bid_caps: list[int] = []
    observed_policy_bribes: list[int] = []
    direct_vs_two_hop_comparable_blocks = 0
    minipool_parent_blocks_observed = 0
    total_verified_minipools = 0
    total_withdrawals_checked = 0
    fast_first_ledger = AntiSelfBidLedger()
    slow_first_ledger = AntiSelfBidLedger()

    for block_record in blocks_json:
        if not isinstance(block_record, dict):
            raise ValueError("block record must be a dict")
        _require_authority_false(block_record, "block_record")

        # Consume any eth_blockNumber polls preceding this block fetch.
        while cursor.peek_method() == "eth_blockNumber":
            raw_head = cursor.take_result("eth_blockNumber", [])
            polls_made += 1
            head_num = shadow.parse_qty(raw_head, "eth_blockNumber")
            if last_head_number is not None and head_num < last_head_number:
                raise ValueError("head block number regressed in retained RPC evidence")
            if head_num < confirmations:
                raise ValueError("retained eth_blockNumber below confirmations")
            last_head_number = head_num
            known_target_block = head_num - confirmations
            if prior_header is not None:
                if known_target_block < prior_header["block_number"]:
                    raise ValueError("target block regressed below prior observed block")
                if known_target_block - prior_header["block_number"] > shadow.MAX_CATCHUP_BLOCKS:
                    raise ValueError("target block gap exceeded catch-up bound")

        if known_target_block is None:
            raise ValueError("missing eth_blockNumber poll before block capture")

        expected_block_num = (
            known_target_block if prior_header is None else prior_header["block_number"] + 1
        )
        if expected_block_num > known_target_block:
            raise ValueError(
                f"block {expected_block_num} fetched ahead of confirmed target {known_target_block}"
            )

        raw_header = cursor.take_result("eth_getBlockByNumber", [hex(expected_block_num), False])
        header_id = cursor.index
        if _strict_int(block_record.get("header_evidence_id"), "header_evidence_id", low=1) != (
            header_id
        ):
            raise ValueError("block header_evidence_id disagrees with RPC evidence stream")

        header = shadow.decode_block_header(raw_header)
        block_number: int = header["block_number"]
        block_hash: str = header["block_hash"]
        parent_hash: str = header["parent_hash"]
        timestamp: int = header["timestamp"]
        base_fee_wei: int = header["base_fee_wei"]
        txs: tuple[str, ...] = header["transactions"]
        withdrawals_wei: tuple[tuple[str, int], ...] = header["withdrawals_wei"]

        if block_number != expected_block_num:
            raise ValueError(f"header block_number {block_number} != expected {expected_block_num}")
        if prior_header is not None:
            if block_number != prior_header["block_number"] + 1:
                raise ValueError("non-contiguous block height jump in shadow capture")
            if parent_hash != prior_header["block_hash"]:
                raise ValueError("broken parent-child block hash linkage (reorg detected)")
            if timestamp <= prior_header["timestamp"]:
                raise ValueError("non-increasing block timestamp")
        else:
            seen_hashes.add(parent_hash)

        if block_hash in seen_hashes or not seen_txs.isdisjoint(txs):
            raise ValueError("duplicate block hash or transaction hash across blocks")
        seen_hashes.add(block_hash)
        seen_txs.update(txs)

        subcalls = shadow.build_joint_block_subcalls(withdrawals_wei)
        raw_call = cursor.take_result(
            "eth_call",
            [
                {"to": MULTICALL3, "data": shadow.encode_aggregate3(subcalls)},
                {"blockHash": block_hash, "requireCanonical": True},
            ],
        )
        state_id = cursor.index
        if _strict_int(block_record.get("state_evidence_id"), "state_evidence_id", low=1) != (
            state_id
        ):
            raise ValueError("block state_evidence_id disagrees with RPC evidence stream")

        quoted_at_ms = _strict_int(block_record.get("quoted_at_ms"), "block.quoted_at_ms", low=0)
        state_reservation_ms = stamps[state_id - 1]
        if not (state_reservation_ms <= quoted_at_ms <= retrieved_at_ms):
            raise ValueError(
                f"block {block_number} quoted_at_ms ({quoted_at_ms}) outside "
                f"[state_reservation_ms={state_reservation_ms}, retrieved_at_ms={retrieved_at_ms}]"
            )
        if quoted_at_ms < timestamp * 1_000:
            raise ValueError(f"block {block_number} quoted_at_ms precedes block timestamp")
        if prior_quoted_at_ms is not None and quoted_at_ms < prior_quoted_at_ms:
            raise ValueError(f"block {block_number} quoted_at_ms regressed")

        decoded_subcalls = shadow.decode_aggregate3_raw(raw_call, len(subcalls))
        try:
            state = shadow.parse_joint_multicall_state(
                block_number, decoded_subcalls, withdrawals_wei
            )
        except shadow.JointShadowFault as exc:
            raise ValueError(str(exc)) from exc

        direct_pools = state["direct_pools"]
        wsteth_ekubo = state["wsteth_ekubo_state"]
        wsteth_v4 = state["wsteth_v4_states"]
        exchange_rate_wad: int = state["exchange_rate_wad"]
        collateral_wei: int = state["reth_total_collateral_wei"]
        minipool_decoded: dict[str, Any] = state["minipool_decoded"]

        t_py_dir_start = time.perf_counter_ns()
        rebuilt_direct_quotes = shadow.quote_direct_pools_single_tick(
            direct_pools, probe_size_reth_wei
        )
        rebuilt_python_direct_us = max(0, (time.perf_counter_ns() - t_py_dir_start) // 1_000)

        t_py_quote_start = time.perf_counter_ns()
        rebuilt_wsteth_ladder = build_wsteth_two_hop_ladder(
            wsteth_ekubo,
            wsteth_v4,
            wsteth_two_hop_plan,
            exchange_rate_wad=exchange_rate_wad,
            gas_used=DEFAULT_WSTETH_TWO_HOP_GAS,
            base_fee_wei=base_fee_wei,
        )
        rebuilt_python_quote_us = max(0, (time.perf_counter_ns() - t_py_quote_start) // 1_000)
        raw_pred = predict_parent_block_burn_quantities(
            parent_collateral_wei=collateral_wei,
            parent_exchange_rate_wad=exchange_rate_wad,
            minipool_user_shares_wei=[m["user_share_wei"] for m in minipool_decoded["minipools"]],
            haircut_bps_candidates=haircut_candidates,
        )
        rebuilt_minipool_prediction = {
            **raw_pred,
            "candidate_sizes_wei": list(raw_pred["candidate_sizes_wei"]),
        }

        candidates = shadow.build_block_route_candidates(
            direct_quotes=rebuilt_direct_quotes,
            wsteth_ladder=rebuilt_wsteth_ladder,
            probe_size_reth_wei=probe_size_reth_wei,
            inventory_reth_wei=inventory_reth_wei,
            inventory_refill_cost_bps=inventory_refill_cost_bps,
        )
        epoch_id = f"block:{block_number}:probe:{probe_size_reth_wei}"
        t_py_arb_start = time.perf_counter_ns()
        rebuilt_decision = arbitrate_reth_burn_routes(
            block_number=block_number,
            block_hash=block_hash,
            collateral_epoch_id=epoch_id,
            reth_burn_wei=probe_size_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            base_fee_wei=base_fee_wei,
            candidates=candidates,
            inventory_reth_wei=inventory_reth_wei,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
        )
        rebuilt_pair_crossovers = shadow.compute_block_family_crossovers(candidates)
        rebuilt_stress_decisions = shadow.evaluate_block_stress_regimes(
            block_number=block_number,
            block_hash=block_hash,
            probe_size_reth_wei=probe_size_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            candidates=candidates,
            stress_base_fees=stress_base_fees,
            inventory_reth_wei=inventory_reth_wei,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
        )
        rebuilt_python_arbiter_us = max(0, (time.perf_counter_ns() - t_py_arb_start) // 1_000)
        rebuilt_ledger_event = shadow.evaluate_block_bidirectional_ledger(
            fast_first_ledger=fast_first_ledger,
            slow_first_ledger=slow_first_ledger,
            block_number=block_number,
            block_hash=block_hash,
            epoch_id=epoch_id,
            probe_size_reth_wei=probe_size_reth_wei,
            exchange_rate_wad=exchange_rate_wad,
            base_fee_wei=base_fee_wei,
            candidates=candidates,
            unified_decision=rebuilt_decision,
            inventory_reth_wei=inventory_reth_wei,
            min_net_profit_wei=min_net_profit_wei,
            max_bribe_share_bps=max_bribe_share_bps,
        )

        # Verify recorded arbitration decision seal and 0-wei canonical equality!
        recorded_arbitration = block_record.get("arbitration")
        if not isinstance(recorded_arbitration, Mapping) or not verify_decision_seal(
            recorded_arbitration
        ):
            raise ValueError(f"block {block_number} arbitration decision seal verification failed")
        if block_record.get("decision_sha256") != rebuilt_decision.decision_sha256:
            raise ValueError(
                f"block {block_number} decision_sha256 disagrees with raw-byte recomputation"
            )

        expected_block_body: dict[str, Any] = {
            "block_number": block_number,
            "block_hash": block_hash,
            "parent_hash": parent_hash,
            "timestamp": timestamp,
            "base_fee_wei": str(base_fee_wei),
            "header_evidence_id": header_id,
            "state_evidence_id": state_id,
            "quoted_at_ms": quoted_at_ms,
            "exchange_rate_wad": str(exchange_rate_wad),
            "reth_total_collateral_wei": str(collateral_wei),
            "withdrawals_count": len(withdrawals_wei),
            "minipools": minipool_decoded,
            "minipool_prediction": rebuilt_minipool_prediction,
            "direct_pools": [shadow.serialize_pool_state(p) for p in direct_pools],
            "wsteth_ekubo_pool": shadow.serialize_pool_state(wsteth_ekubo),
            "wsteth_v4_pools": [shadow.serialize_pool_state(p) for p in wsteth_v4],
            "direct_quotes": [shadow.serialize_direct_quote(q) for q in rebuilt_direct_quotes],
            "wsteth_ladder": rebuilt_wsteth_ladder,
            "arbitration": rebuilt_decision.to_dict(),
            "decision_sha256": rebuilt_decision.decision_sha256,
            "ledger_admission": rebuilt_ledger_event,
            "pair_crossovers": rebuilt_pair_crossovers,
            "stress_regime_decisions": rebuilt_stress_decisions,
            **shadow.authority_flags(),
        }

        if rust_direct_mode == "shadow":
            verified_rust_direct_parities.append(
                _validate_rust_direct_parity(
                    block_record.get("rust_direct_parity"),
                    block_number=block_number,
                    rebuilt_direct_quotes=rebuilt_direct_quotes,
                )
            )
            expected_block_body["rust_direct_parity"] = block_record["rust_direct_parity"]
        elif "rust_direct_parity" in block_record:
            raise ValueError(
                f"block {block_number} carries rust_direct_parity while rust_direct_mode=off"
            )

        if rust_two_hop_mode == "shadow":
            ladder_size_strs = frozenset(
                str(level["reth_out_wei"]) for level in rebuilt_wsteth_ladder["levels"]
            )
            verified_rust_parities.append(
                _validate_rust_shadow_parity(
                    block_record.get("rust_shadow_parity"),
                    block_number=block_number,
                    ladder_size_strs=ladder_size_strs,
                    expected_rungs=len(rebuilt_wsteth_ladder["levels"]),
                )
            )
            expected_block_body["rust_shadow_parity"] = block_record["rust_shadow_parity"]
        elif "rust_shadow_parity" in block_record:
            raise ValueError(
                f"block {block_number} carries rust_shadow_parity while rust_two_hop_mode=off"
            )

        if rust_arbiter_mode == "shadow":
            verified_rust_arbiter_parities.append(
                _validate_rust_arbiter_parity(
                    block_record.get("rust_arbiter_parity"),
                    block_number=block_number,
                    stress_wei_strs=stress_wei_strs,
                    expected_stress_regimes=len(stress_base_fees),
                    crossover_pair_keys=frozenset(rebuilt_pair_crossovers.keys()),
                    expected_crossovers=len(rebuilt_pair_crossovers),
                )
            )
            expected_block_body["rust_arbiter_parity"] = block_record["rust_arbiter_parity"]
        elif "rust_arbiter_parity" in block_record:
            raise ValueError(
                f"block {block_number} carries rust_arbiter_parity while rust_arbiter_mode=off"
            )

        if rust_joint_block_mode == "shadow":
            ladder_size_strs = frozenset(
                str(level["reth_out_wei"]) for level in rebuilt_wsteth_ladder["levels"]
            )
            verified_rust_joint_block_parities.append(
                _validate_rust_joint_block_parity(
                    block_record.get("rust_joint_block_parity"),
                    block_number=block_number,
                    rebuilt_direct_quotes=rebuilt_direct_quotes,
                    ladder_size_strs=ladder_size_strs,
                    expected_rungs=len(rebuilt_wsteth_ladder["levels"]),
                    stress_wei_strs=stress_wei_strs,
                    expected_stress_regimes=len(stress_base_fees),
                    crossover_pair_keys=frozenset(rebuilt_pair_crossovers.keys()),
                    expected_crossovers=len(rebuilt_pair_crossovers),
                    expected_lifecycle_calibrated=lifecycle_model is not None,
                )
            )
            expected_block_body["rust_joint_block_parity"] = block_record["rust_joint_block_parity"]
        elif "rust_joint_block_parity" in block_record:
            raise ValueError(
                f"block {block_number} carries rust_joint_block_parity while "
                "rust_joint_block_mode=off"
            )

        rebuilt_cal_candidates = None
        rebuilt_cal_decision = None
        if lifecycle_model is not None:
            (
                rebuilt_cal_candidates,
                rebuilt_cal_decision,
                rebuilt_flip_kind,
                rebuilt_uncal_pools,
            ) = shadow.evaluate_block_lifecycle_calibration_with_candidates(
                block_number=block_number,
                block_hash=block_hash,
                epoch_id=epoch_id,
                probe_size_reth_wei=probe_size_reth_wei,
                exchange_rate_wad=exchange_rate_wad,
                base_fee_wei=base_fee_wei,
                candidates=candidates,
                raw_decision=rebuilt_decision,
                lifecycle_model=lifecycle_model,
                fast_lag_blocks=fast_lag_blocks,
                slow_lag_blocks=slow_lag_blocks,
                inventory_reth_wei=inventory_reth_wei,
                min_net_profit_wei=min_net_profit_wei,
                max_bribe_share_bps=max_bribe_share_bps,
            )
            recorded_cal = block_record.get("lifecycle_calibrated_decision")
            if not isinstance(recorded_cal, Mapping) or not verify_decision_seal(recorded_cal):
                raise ValueError(
                    f"block {block_number} lifecycle_calibrated_decision seal verification failed"
                )
            if (
                block_record.get("lifecycle_calibrated_decision_sha256")
                != rebuilt_cal_decision.decision_sha256
            ):
                raise ValueError(
                    f"block {block_number} lifecycle_calibrated_decision_sha256 disagrees "
                    "with raw-byte recomputation"
                )
            expected_block_body["lifecycle_calibrated_decision"] = rebuilt_cal_decision.to_dict()
            expected_block_body["lifecycle_calibrated_decision_sha256"] = (
                rebuilt_cal_decision.decision_sha256
            )
            expected_block_body["lifecycle_flip_kind"] = rebuilt_flip_kind
            expected_block_body["lifecycle_uncalibrated_pools"] = rebuilt_uncal_pools

            if rebuilt_cal_decision.selected is not None:
                calibrated_route_win_counts[
                    rebuilt_cal_decision.selected.candidate.route_family
                ] += 1
            else:
                calibrated_route_win_counts["none"] += 1
            lifecycle_flip_counts[rebuilt_flip_kind] += 1
            for pool_key in rebuilt_uncal_pools:
                lifecycle_uncalibrated_occurrences[pool_key] += 1
        elif any(
            k in block_record
            for k in (
                "lifecycle_calibrated_decision",
                "lifecycle_calibrated_decision_sha256",
                "lifecycle_flip_kind",
                "lifecycle_uncalibrated_pools",
            )
        ):
            raise ValueError(
                f"block {block_number} carries lifecycle calibration fields without lifecycle_model"
            )

        verdict_target_decision = (
            rebuilt_cal_decision if rebuilt_cal_decision is not None else rebuilt_decision
        )
        if capture_rust_joint_verdict_mode == "shadow":
            verified_rust_joint_verdict_parities.append(
                _validate_rust_joint_verdict_shadow(
                    block_record.get("rust_joint_verdict_shadow"),
                    block_number=block_number,
                    expected_decision_sha256=verdict_target_decision.decision_sha256,
                    expected_has_winner=verdict_target_decision.has_eligible_route,
                    stress_wei_strs=stress_wei_strs,
                    expected_stress_verdicts=len(stress_base_fees),
                    crossover_pair_keys=frozenset(rebuilt_pair_crossovers.keys()),
                    expected_crossovers=len(rebuilt_pair_crossovers),
                    expected_lifecycle_calibrated=lifecycle_model is not None,
                )
            )
            expected_block_body["rust_joint_verdict_shadow"] = block_record[
                "rust_joint_verdict_shadow"
            ]
        elif "rust_joint_verdict_shadow" in block_record:
            raise ValueError(
                f"block {block_number} carries rust_joint_verdict_shadow while "
                "rust_joint_verdict_mode=off"
            )

        if active_replay_verdict_bridge is not None:
            if rebuilt_cal_candidates is not None and rebuilt_cal_decision is not None:
                rv_target_epoch_id = f"{epoch_id}:lifecycle"
                rv_target_candidates = rebuilt_cal_candidates
                rv_target_decision = rebuilt_cal_decision
                rv_lifecycle_adjustments: dict[str, dict[str, int]] | None = (
                    shadow.build_pool_lifecycle_adjustments(rebuilt_cal_candidates)
                )
            else:
                rv_target_epoch_id = epoch_id
                rv_target_candidates = candidates
                rv_target_decision = rebuilt_decision
                rv_lifecycle_adjustments = None
            replay_rust_joint_verdict_parities.append(
                shadow.evaluate_rust_joint_verdict_shadow_parity(
                    active_replay_verdict_bridge,
                    block_number=block_number,
                    block_hash=block_hash,
                    target_epoch_id=rv_target_epoch_id,
                    probe_size_reth_wei=probe_size_reth_wei,
                    exchange_rate_wad=exchange_rate_wad,
                    base_fee_wei=base_fee_wei,
                    inventory_reth_wei=inventory_reth_wei,
                    inventory_refill_cost_bps=inventory_refill_cost_bps,
                    min_net_profit_wei=min_net_profit_wei,
                    max_bribe_share_bps=max_bribe_share_bps,
                    direct_pools=direct_pools,
                    direct_quotes=rebuilt_direct_quotes,
                    wsteth_ekubo=wsteth_ekubo,
                    wsteth_v4=wsteth_v4,
                    wsteth_ladder=rebuilt_wsteth_ladder,
                    our_executor_gas=DEFAULT_WSTETH_TWO_HOP_GAS,
                    competitor_gas=DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
                    max_ticks_per_pool=max_ticks_per_pool,
                    target_candidates=rv_target_candidates,
                    target_decision=rv_target_decision,
                    block_pair_crossovers=rebuilt_pair_crossovers,
                    stress_base_fees=stress_base_fees,
                    stress_decisions=rebuilt_stress_decisions,
                    pool_lifecycle_adjustments=rv_lifecycle_adjustments,
                    python_us=(
                        rebuilt_python_direct_us
                        + rebuilt_python_quote_us
                        + rebuilt_python_arbiter_us
                    ),
                )
            )

        sweep_target_epoch_id = f"{epoch_id}:lifecycle" if lifecycle_model is not None else epoch_id
        sweep_lifecycle_adjustments: dict[str, dict[str, int]] | None = (
            shadow.build_sweep_pool_lifecycle_adjustments(
                lifecycle_model=lifecycle_model,
                fast_lag_blocks=fast_lag_blocks,
                slow_lag_blocks=slow_lag_blocks,
            )
            if (
                lifecycle_model is not None
                and (
                    capture_rust_size_sweep_mode == "shadow"
                    or active_replay_size_sweep_bridge is not None
                )
            )
            else None
        )
        if capture_rust_size_sweep_mode == "shadow":
            if capture_sweep_sizes_wei is None:
                raise ValueError("capture sweep_sizes_reth_wei missing while mode=shadow")
            expected_sweep_sizes, expected_eip4895_wei, expected_eip4895_injected = (
                shadow.build_block_sweep_sizes_reth_wei(
                    capture_sweep_sizes_wei,
                    probe_size_reth_wei=probe_size_reth_wei,
                    minipool_prediction=rebuilt_minipool_prediction,
                )
            )
            capture_effective_collateral_eth_wei: int | None = None
            capture_max_burnable_reth_wei: int | None = None
            capture_cap_size_reth_wei: int | None = None
            capture_cap_size_injected = False
            if capture_size_sweep_capacity_mode != shadow.DEFAULT_SIZE_SWEEP_CAPACITY_MODE:
                capture_effective_collateral_eth_wei = shadow.resolve_effective_collateral_eth_wei(
                    capture_size_sweep_capacity_mode,
                    reth_total_collateral_wei=collateral_wei,
                    minipool_prediction=rebuilt_minipool_prediction,
                )
                if capture_effective_collateral_eth_wei is None:
                    raise ValueError("bounded capture effective_collateral_eth_wei is None")
                capture_max_burnable_reth_wei = shadow.compute_max_burnable_reth_wei(
                    capture_effective_collateral_eth_wei, exchange_rate_wad
                )
                (
                    expected_sweep_sizes,
                    expected_eip4895_wei,
                    expected_eip4895_injected,
                    capture_cap_size_reth_wei,
                    capture_cap_size_injected,
                ) = shadow.apply_capacity_cap_size_injection(
                    expected_sweep_sizes,
                    probe_size_reth_wei=probe_size_reth_wei,
                    max_burnable_reth_wei=capture_max_burnable_reth_wei,
                    eip4895_injected_wei=expected_eip4895_wei,
                    eip4895_injected=expected_eip4895_injected,
                )
            rebuilt_py_sweep_ref = shadow.evaluate_python_size_sweep_reference(
                block_number=block_number,
                block_hash=block_hash,
                target_epoch_id=sweep_target_epoch_id,
                sweep_sizes_reth_wei=expected_sweep_sizes,
                probe_size_reth_wei=probe_size_reth_wei,
                exchange_rate_wad=exchange_rate_wad,
                base_fee_wei=base_fee_wei,
                inventory_reth_wei=inventory_reth_wei,
                inventory_refill_cost_bps=inventory_refill_cost_bps,
                min_net_profit_wei=min_net_profit_wei,
                max_bribe_share_bps=max_bribe_share_bps,
                direct_pools=direct_pools,
                wsteth_ekubo=wsteth_ekubo,
                wsteth_v4=wsteth_v4,
                our_executor_gas=DEFAULT_WSTETH_TWO_HOP_GAS,
                max_ticks_per_pool=max_ticks_per_pool,
                pool_lifecycle_adjustments=sweep_lifecycle_adjustments,
                max_collateral_eth_wei=capture_effective_collateral_eth_wei,
            )
            verified_rust_size_sweep_parities.append(
                _validate_rust_size_sweep_shadow(
                    block_record.get("rust_size_sweep_shadow"),
                    block_number=block_number,
                    expected_sweep_sizes_wei=expected_sweep_sizes,
                    expected_eip4895_injected=expected_eip4895_injected,
                    expected_eip4895_wei=expected_eip4895_wei,
                    expected_probe_size_reth_wei=probe_size_reth_wei,
                    expected_lifecycle_calibrated=lifecycle_model is not None,
                    py_ref=rebuilt_py_sweep_ref,
                    expected_capacity_mode=capture_size_sweep_capacity_mode,
                    expected_effective_collateral_eth_wei=capture_effective_collateral_eth_wei,
                    expected_max_burnable_reth_wei=capture_max_burnable_reth_wei,
                    expected_capacity_cap_size_injected=capture_cap_size_injected,
                    expected_capacity_cap_size_reth_wei=capture_cap_size_reth_wei,
                )
            )
            expected_block_body["rust_size_sweep_shadow"] = block_record["rust_size_sweep_shadow"]
        elif "rust_size_sweep_shadow" in block_record:
            raise ValueError(
                f"block {block_number} carries rust_size_sweep_shadow while "
                "rust_size_sweep_mode=off"
            )

        if active_replay_size_sweep_bridge is not None:
            replay_rust_size_sweep_parities.append(
                shadow.evaluate_rust_size_sweep_shadow_parity(
                    active_replay_size_sweep_bridge,
                    block_number=block_number,
                    block_hash=block_hash,
                    target_epoch_id=sweep_target_epoch_id,
                    configured_sweep_sizes_wei=replay_sweep_sizes_wei,
                    probe_size_reth_wei=probe_size_reth_wei,
                    minipool_prediction=rebuilt_minipool_prediction,
                    exchange_rate_wad=exchange_rate_wad,
                    base_fee_wei=base_fee_wei,
                    inventory_reth_wei=inventory_reth_wei,
                    inventory_refill_cost_bps=inventory_refill_cost_bps,
                    min_net_profit_wei=min_net_profit_wei,
                    max_bribe_share_bps=max_bribe_share_bps,
                    direct_pools=direct_pools,
                    wsteth_ekubo=wsteth_ekubo,
                    wsteth_v4=wsteth_v4,
                    our_executor_gas=DEFAULT_WSTETH_TWO_HOP_GAS,
                    competitor_gas=DEFAULT_COMPETITOR_WSTETH_MEDIAN_GAS,
                    max_ticks_per_pool=max_ticks_per_pool,
                    pool_lifecycle_adjustments=sweep_lifecycle_adjustments,
                    size_sweep_capacity_mode=replay_size_sweep_capacity_mode,
                    reth_total_collateral_wei=collateral_wei,
                )
            )

        if capture_burn_receipts:
            raw_logs = cursor.take_result(
                "eth_getLogs",
                [
                    {
                        "blockHash": block_hash,
                        "address": RETH_TOKEN,
                        "topics": [TOKENS_BURNED_TOPIC0],
                    }
                ],
            )
            logs_id = cursor.index
            if (
                _strict_int(block_record.get("logs_evidence_id"), "logs_evidence_id", low=1)
                != logs_id
            ):
                raise ValueError(
                    f"block {block_number} logs_evidence_id disagrees with RPC evidence stream"
                )
            logs_reservation_ms = stamps[logs_id - 1]
            if quoted_at_ms > logs_reservation_ms:
                raise ValueError(
                    f"block {block_number} quoted_at_ms ({quoted_at_ms}) exceeds "
                    f"logs_reservation_ms ({logs_reservation_ms})"
                )
            try:
                decoded_burns = shadow.decode_tokens_burned_logs(
                    raw_logs,
                    expected_block_number=block_number,
                    expected_block_hash=block_hash,
                    expected_timestamp=timestamp,
                    header_transactions=txs,
                )
            except shadow.JointShadowFault as exc:
                raise ValueError(str(exc)) from exc

            burns_by_tx: dict[str, list[dict[str, Any]]] = {}
            for burn in decoded_burns:
                burns_by_tx.setdefault(burn["tx_hash"], []).append(burn)

            receipt_evidence_ids: dict[str, int] = {}
            receipt_route_classes: dict[str, str] = {}
            for tx_hash, tx_burns in burns_by_tx.items():
                raw_receipt = cursor.take_result("eth_getTransactionReceipt", [tx_hash])
                receipt_ev_id = cursor.index
                try:
                    checked_receipt = shadow.validate_burn_receipt_against_logs(
                        raw_receipt,
                        tx_hash=tx_hash,
                        expected_block_number=block_number,
                        expected_block_hash=block_hash,
                        expected_timestamp=timestamp,
                        header_transactions=txs,
                        expected_burns=tx_burns,
                    )
                except shadow.JointShadowFault as exc:
                    raise ValueError(str(exc)) from exc
                attribution = decode_wsteth_two_hop_burn_receipt(checked_receipt)
                receipt_evidence_ids[tx_hash] = receipt_ev_id
                receipt_route_classes[tx_hash] = attribution.route_class
                burn_route_class_counts[attribution.route_class] += 1
                all_burn_attributions.append(attribution)
                verified_burn_receipts.append(
                    {
                        "block_number": block_number,
                        "block_hash": block_hash,
                        "tx_hash": tx_hash,
                        "receipt_evidence_id": receipt_ev_id,
                        "route_class": attribution.route_class,
                        "conservation_verified": attribution.conservation_verified,
                        "reth_burned_wei": (
                            None
                            if attribution.reth_burned_wei is None
                            else str(attribution.reth_burned_wei)
                        ),
                        "eth_redeemed_wei": (
                            None
                            if attribution.eth_redeemed_wei is None
                            else str(attribution.eth_redeemed_wei)
                        ),
                        **shadow.authority_flags(),
                    }
                )

            if decoded_burns:
                blocks_with_burns += 1
            total_burn_logs += len(decoded_burns)

            expected_block_body["logs_evidence_id"] = logs_id
            expected_block_body["observed_burns"] = decoded_burns
            expected_block_body["receipt_evidence_ids"] = receipt_evidence_ids
            expected_block_body["receipt_route_classes"] = receipt_route_classes
        elif any(
            k in block_record
            for k in (
                "logs_evidence_id",
                "observed_burns",
                "receipt_evidence_ids",
                "receipt_route_classes",
            )
        ):
            raise ValueError(
                f"block {block_number} carries burn receipt fields while "
                "capture_burn_receipts=False"
            )

        if canonical_json(block_record) != canonical_json(expected_block_body):
            raise ValueError(
                f"block {block_number} recorded payload disagrees with raw-byte replay"
            )

        families_present = {c.route_family for c in candidates}
        if "direct_single" in families_present and "wsteth_two_hop" in families_present:
            direct_vs_two_hop_comparable_blocks += 1

        total_withdrawals_checked += int(minipool_decoded["withdrawals_checked"])
        if minipool_decoded["minipool_count"] > 0:
            minipool_parent_blocks_observed += 1
            total_verified_minipools += int(minipool_decoded["minipool_count"])

        if rebuilt_decision.selected is not None:
            route_win_counts[rebuilt_decision.selected.candidate.route_family] += 1
            observed_max_bid_caps.append(rebuilt_decision.selected.max_bid_capacity_wei)
            observed_policy_bribes.append(rebuilt_decision.selected.policy_max_bribe_wei)
        else:
            route_win_counts["none"] += 1

        block_ledger_events.append(rebuilt_ledger_event)
        block_contexts.append(
            shadow.BlockArbitrationContext(
                block_number=block_number,
                block_hash=block_hash,
                base_fee_wei=base_fee_wei,
                exchange_rate_wad=exchange_rate_wad,
                candidates=candidates,
                observed_decision=rebuilt_decision,
            )
        )
        prior_header = header
        prior_quoted_at_ms = quoted_at_ms

    if cursor.index != len(evidence):
        raise ValueError("unaccounted trailing RPC evidence entries")
    if _strict_int(report.get("polls_made"), "polls_made", low=1) != polls_made:
        raise ValueError("polls_made disagrees with verified eth_blockNumber polls")

    family_crossovers = shadow.summarize_family_crossovers(block_contexts)
    base_fee_regime_sweep = shadow.summarize_base_fee_regime_sweep(
        block_contexts,
        probe_size_reth_wei=probe_size_reth_wei,
        stress_base_fees=stress_base_fees,
        inventory_reth_wei=inventory_reth_wei,
        min_net_profit_wei=min_net_profit_wei,
        max_bribe_share_bps=max_bribe_share_bps,
    )
    anti_self_bid_ledger = shadow.summarize_anti_self_bid_ledgers(
        fast_first_ledger=fast_first_ledger,
        slow_first_ledger=slow_first_ledger,
        block_ledger_events=block_ledger_events,
    )
    if (
        anti_self_bid_ledger["self_bid_collisions_admitted"] != 0
        or anti_self_bid_ledger["bidirectional_replacement_audit"]["slow_first_ledger_summary"][
            "self_bid_collisions_admitted"
        ]
        != 0
    ):
        raise ValueError("anti_self_bid_ledger admitted a self-bid collision")

    observed_bid_stats = integer_stats(observed_max_bid_caps)
    observed_policy_stats = integer_stats(observed_policy_bribes)
    blocks_verified = len(block_contexts)

    expected_summary: dict[str, Any] = {
        "blocks_observed": blocks_verified,
        "overlap_blocks_count": blocks_verified,
        "direct_vs_two_hop_comparable_blocks": direct_vs_two_hop_comparable_blocks,
        "eligible_blocks": len(observed_max_bid_caps),
        "route_win_counts": route_win_counts,
        "median_max_bid_capacity_wei": observed_bid_stats["median"],
        "max_bid_capacity_wei_stats": observed_bid_stats,
        "median_policy_max_bribe_wei": observed_policy_stats["median"],
        "policy_max_bribe_wei_stats": observed_policy_stats,
        "minipool_parent_blocks_observed": minipool_parent_blocks_observed,
        "total_verified_minipools": total_verified_minipools,
        "total_withdrawals_checked": total_withdrawals_checked,
    }
    verified_rust_direct_summary: dict[str, Any] | None = None
    if rust_direct_mode == "shadow":
        verified_rust_direct_summary = _summarize_verified_rust_direct_shadow(
            verified_rust_direct_parities
        )
        expected_summary["rust_direct_shadow"] = verified_rust_direct_summary
    elif isinstance(report.get("summary"), Mapping) and "rust_direct_shadow" in report["summary"]:
        raise ValueError(
            "shadow_report summary carries rust_direct_shadow while rust_direct_mode=off"
        )

    verified_rust_shadow_summary: dict[str, Any] | None = None
    if rust_two_hop_mode == "shadow":
        verified_rust_shadow_summary = _summarize_verified_rust_shadow(verified_rust_parities)
        expected_summary["rust_two_hop_shadow"] = verified_rust_shadow_summary

    verified_rust_arbiter_summary: dict[str, Any] | None = None
    if rust_arbiter_mode == "shadow":
        verified_rust_arbiter_summary = _summarize_verified_rust_arbiter_shadow(
            verified_rust_arbiter_parities
        )
        expected_summary["rust_arbiter_shadow"] = verified_rust_arbiter_summary

    verified_rust_joint_block_summary: dict[str, Any] | None = None
    if rust_joint_block_mode == "shadow":
        verified_rust_joint_block_summary = _summarize_verified_rust_joint_block_shadow(
            verified_rust_joint_block_parities
        )
        expected_summary["rust_joint_block_shadow"] = verified_rust_joint_block_summary
    elif (
        isinstance(report.get("summary"), Mapping)
        and "rust_joint_block_shadow" in report["summary"]
    ):
        raise ValueError(
            "shadow_report summary carries rust_joint_block_shadow while rust_joint_block_mode=off"
        )

    verified_rust_joint_verdict_summary: dict[str, Any] | None = None
    if capture_rust_joint_verdict_mode == "shadow":
        verified_rust_joint_verdict_summary = _summarize_verified_rust_joint_verdict_shadow(
            verified_rust_joint_verdict_parities
        )
        expected_summary["rust_joint_verdict_shadow"] = verified_rust_joint_verdict_summary
    elif (
        isinstance(report.get("summary"), Mapping)
        and "rust_joint_verdict_shadow" in report["summary"]
    ):
        raise ValueError(
            "shadow_report summary carries rust_joint_verdict_shadow while "
            "rust_joint_verdict_mode=off"
        )

    output_rust_joint_verdict_summary: dict[str, Any] | None = (
        shadow.summarize_rust_joint_verdict_shadow(replay_rust_joint_verdict_parities)
        if active_replay_verdict_bridge is not None
        else verified_rust_joint_verdict_summary
    )

    verified_rust_size_sweep_summary: dict[str, Any] | None = None
    if capture_rust_size_sweep_mode == "shadow":
        raw_summary_ss = (
            report["summary"].get("rust_size_sweep_shadow")
            if isinstance(report.get("summary"), Mapping)
            else None
        )
        _validate_rust_size_sweep_summary(
            raw_summary_ss,
            expected_capacity_mode=capture_size_sweep_capacity_mode,
            blocks_evaluated=blocks_verified,
            label="shadow_report.summary.rust_size_sweep_shadow",
        )
        verified_rust_size_sweep_summary = shadow.summarize_rust_size_sweep_shadow(
            verified_rust_size_sweep_parities,
            capacity_mode=capture_size_sweep_capacity_mode,
        )
        expected_summary["rust_size_sweep_shadow"] = verified_rust_size_sweep_summary
    elif (
        isinstance(report.get("summary"), Mapping) and "rust_size_sweep_shadow" in report["summary"]
    ):
        raise ValueError(
            "shadow_report summary carries rust_size_sweep_shadow while rust_size_sweep_mode=off"
        )

    output_rust_size_sweep_summary: dict[str, Any] | None = None
    if active_replay_size_sweep_bridge is not None:
        output_rust_size_sweep_summary = shadow.summarize_rust_size_sweep_shadow(
            replay_rust_size_sweep_parities,
            capacity_mode=replay_size_sweep_capacity_mode,
        )
        _validate_rust_size_sweep_summary(
            output_rust_size_sweep_summary,
            expected_capacity_mode=replay_size_sweep_capacity_mode,
            blocks_evaluated=blocks_verified,
            label="replay.rust_size_sweep_shadow",
        )
    else:
        output_rust_size_sweep_summary = verified_rust_size_sweep_summary

    verified_lifecycle_summary: dict[str, Any] | None = None
    if lifecycle_model is not None and lifecycle_model_sha256 is not None:
        verified_lifecycle_summary = shadow.summarize_lifecycle_calibration(
            model_sha256=lifecycle_model_sha256,
            fast_lag_blocks=fast_lag_blocks,
            slow_lag_blocks=slow_lag_blocks,
            blocks_evaluated=blocks_verified,
            raw_route_win_counts=route_win_counts,
            calibrated_route_win_counts=calibrated_route_win_counts,
            flip_counts=lifecycle_flip_counts,
            uncalibrated_pool_occurrences=lifecycle_uncalibrated_occurrences,
        )
        expected_summary["lifecycle_calibration"] = verified_lifecycle_summary

    verified_burn_receipt_summary: dict[str, Any] | None = None
    if capture_burn_receipts:
        expected_summary["burn_logs_observed"] = total_burn_logs
        expected_summary["burn_receipts_captured"] = len(all_burn_attributions)
        expected_summary["burn_route_class_counts"] = burn_route_class_counts
        verified_burn_receipt_summary = {
            "blocks_with_burns": blocks_with_burns,
            "burn_logs_observed": total_burn_logs,
            "burn_receipts_captured": len(all_burn_attributions),
            "burn_route_class_counts": burn_route_class_counts,
            "attributions_summary": summarize_wsteth_hop_attributions(all_burn_attributions),
            "verified_receipts": verified_burn_receipts,
            **shadow.authority_flags(),
        }

    if canonical_json(report.get("summary")) != canonical_json(expected_summary):
        raise ValueError("shadow_report summary disagrees with independently rebuilt RPC frames")
    if canonical_json(report.get("base_fee_regime_sweep")) != canonical_json(base_fee_regime_sweep):
        raise ValueError("shadow_report base_fee_regime_sweep disagrees with raw-byte replay")
    if canonical_json(report.get("family_crossovers")) != canonical_json(family_crossovers):
        raise ValueError("shadow_report family_crossovers disagrees with raw-byte replay")
    if canonical_json(report.get("anti_self_bid_ledger")) != canonical_json(anti_self_bid_ledger):
        raise ValueError("shadow_report anti_self_bid_ledger disagrees with raw-byte replay")

    output_body: dict[str, Any] = {
        "schema": REPLAY_REPORT_SCHEMA,
        "chain_id": shadow.CHAIN_ID,
        "requests_used": 0,
        "confirmations": confirmations,
        "expected_plan_sha256": expected_plan_sha256,
        "plan_pin_matched": True,
        "shadow_report_sha256": report["report_sha256"],
        "shadow_file_sha256": sha256_hex(raw_report),
        "shadow_source_sha256": sha256_hex(source_url.encode()),
        "ledger_tail_sha256": ledger_tail_sha256,
        "first_reservation_ms": stamps[0],
        "last_reservation_ms": stamps[-1],
        "capture_requests": len(evidence),
        "from_block": block_contexts[0].block_number,
        "to_block": block_contexts[-1].block_number,
        "blocks_verified": blocks_verified,
        "overlap_blocks_count": blocks_verified,
        "direct_vs_two_hop_comparable_blocks": direct_vs_two_hop_comparable_blocks,
        "eligible_blocks": len(observed_max_bid_caps),
        "route_win_counts": route_win_counts,
        "median_max_bid_capacity_wei": observed_bid_stats["median"],
        "max_bid_capacity_wei_stats": observed_bid_stats,
        "median_policy_max_bribe_wei": observed_policy_stats["median"],
        "policy_max_bribe_wei_stats": observed_policy_stats,
        "base_fee_regime_sweep": base_fee_regime_sweep,
        "family_crossovers": family_crossovers,
        "anti_self_bid_ledger": anti_self_bid_ledger,
        "minipool_parent_blocks_observed": minipool_parent_blocks_observed,
        "total_verified_minipools": total_verified_minipools,
        "total_withdrawals_checked": total_withdrawals_checked,
        "zero_wei_replay_verified": True,
        "blocks_zero_wei_matched": blocks_verified,
        **shadow.authority_flags(),
    }
    if verified_rust_direct_summary is not None:
        output_body["rust_direct_shadow"] = verified_rust_direct_summary
    if verified_rust_shadow_summary is not None:
        output_body["rust_two_hop_shadow"] = verified_rust_shadow_summary
    if verified_rust_arbiter_summary is not None:
        output_body["rust_arbiter_shadow"] = verified_rust_arbiter_summary
    if verified_rust_joint_block_summary is not None:
        output_body["rust_joint_block_shadow"] = verified_rust_joint_block_summary
    if output_rust_joint_verdict_summary is not None:
        output_body["rust_joint_verdict_shadow"] = output_rust_joint_verdict_summary
    if output_rust_size_sweep_summary is not None:
        output_body["rust_size_sweep_shadow"] = output_rust_size_sweep_summary
    if verified_lifecycle_summary is not None:
        output_body["lifecycle_calibration"] = verified_lifecycle_summary
    if verified_burn_receipt_summary is not None:
        output_body["burn_receipt_summary"] = verified_burn_receipt_summary
    return shadow.seal_report(output_body)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline zero-RPC raw-byte replay verifier for joint Direct + wstETH 2-hop arbiter "
            "shadow captures."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--shadow",
        type=Path,
        required=True,
        help="Path to retained shadow_report.json",
    )
    parser.add_argument(
        "--expected-plan-sha256",
        required=True,
        help="Externally pinned 64-hex SHA-256 of plan.json",
    )
    parser.add_argument(
        "--expected-lifecycle-model-json",
        type=Path,
        default=None,
        help=(
            "Optional external sealed lifecycle model/report JSON to cross-verify against "
            "the capture's embedded lifecycle_model and plan.lifecycle_model_sha256"
        ),
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="New output JSON path (refuses symlinks and existing files)",
    )
    parser.add_argument(
        "--rust-joint-verdict-mode",
        choices=("off", "shadow"),
        default="off",
        help=(
            "Opt-in offline sub-100us Rust FastpathBridge.evaluate_reth_joint_block_verdict "
            "shadow verification over raw-byte-replayed blocks (default: off)"
        ),
    )
    parser.add_argument(
        "--rust-size-sweep-mode",
        choices=("off", "shadow"),
        default="off",
        help=(
            "Opt-in offline single-FFI multi-size Rust "
            "FastpathBridge.evaluate_reth_joint_block_size_sweep shadow verification over "
            "raw-byte-replayed blocks (default: off)"
        ),
    )
    parser.add_argument(
        "--sweep-sizes-reth",
        default=None,
        help=(
            "Optional comma-separated decimal rETH sizes (1..31 unique positive values) for "
            "offline --rust-size-sweep-mode shadow (defaults to capture sweep sizes or "
            f"{shadow.DEFAULT_SWEEP_SIZES_RETH!r})"
        ),
    )
    parser.add_argument(
        "--size-sweep-capacity-mode",
        choices=("unbounded", "collateral", "collateral_plus_eip4895"),
        default=None,
        help=(
            "Optional capacity-bounding mode override for offline --rust-size-sweep-mode shadow "
            "(defaults to capture size_sweep_capacity_mode or 'unbounded')"
        ),
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    rust_joint_verdict_bridge: shadow.RethJointBlockVerdictBridge | None = None,
    rust_size_sweep_bridge: shadow.RethJointBlockSizeSweepBridge | None = None,
    rust_bridge: shadow.AnyRustShadowBridge | None = None,
) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        result = replay_joint_arbiter(
            args.shadow,
            args.expected_plan_sha256,
            expected_lifecycle_model_json=args.expected_lifecycle_model_json,
            rust_joint_verdict_mode=args.rust_joint_verdict_mode,
            rust_joint_verdict_bridge=rust_joint_verdict_bridge,
            rust_size_sweep_mode=args.rust_size_sweep_mode,
            sweep_sizes_reth=args.sweep_sizes_reth,
            size_sweep_capacity_mode=args.size_sweep_capacity_mode,
            rust_size_sweep_bridge=rust_size_sweep_bridge,
            rust_bridge=rust_bridge,
        )
        shadow.write_json_exclusive(args.out, result)
    except (
        FastpathCallError,
        FastpathUnavailableError,
        sqlite3.Error,
        FileExistsError,
        FileNotFoundError,
        OSError,
        TypeError,
        ValueError,
    ) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    stdout_summary: dict[str, Any] = {
        "schema": result["schema"],
        "report_sha256": result["report_sha256"],
        "requests_used": 0,
        "blocks_verified": result["blocks_verified"],
        "overlap_blocks_count": result["overlap_blocks_count"],
        "direct_vs_two_hop_comparable_blocks": result["direct_vs_two_hop_comparable_blocks"],
        "route_win_counts": result["route_win_counts"],
        "self_bid_collisions_admitted": result["anti_self_bid_ledger"][
            "self_bid_collisions_admitted"
        ],
        "minipool_parent_blocks_observed": result["minipool_parent_blocks_observed"],
        "zero_wei_replay_verified": result["zero_wei_replay_verified"],
        **shadow.authority_flags(),
    }
    if "rust_direct_shadow" in result:
        rd = result["rust_direct_shadow"]
        stdout_summary["rust_direct_blocks_exact_zero_wei"] = rd["blocks_exact_zero_wei"]
        stdout_summary["rust_direct_total_mismatches"] = rd["total_mismatches"]
        stdout_summary["rust_direct_all_zero_wei_matched"] = rd["all_zero_wei_matched"]
    if "rust_two_hop_shadow" in result:
        rsh = result["rust_two_hop_shadow"]
        stdout_summary["rust_blocks_exact_zero_wei"] = rsh["blocks_exact_zero_wei"]
        stdout_summary["rust_total_mismatches"] = rsh["total_mismatches"]
        stdout_summary["rust_all_zero_wei_matched"] = rsh["all_zero_wei_matched"]
    if "rust_arbiter_shadow" in result:
        ra = result["rust_arbiter_shadow"]
        stdout_summary["rust_arbiter_blocks_exact_sha256"] = ra["blocks_exact_sha256_matched"]
        stdout_summary["rust_arbiter_total_mismatches"] = ra["total_mismatches"]
        stdout_summary["rust_arbiter_all_exact_sha256_matched"] = ra["all_exact_sha256_matched"]
    if "rust_joint_block_shadow" in result:
        rjb = result["rust_joint_block_shadow"]
        stdout_summary["rust_joint_block_blocks_all_exact"] = rjb["blocks_all_exact"]
        stdout_summary["rust_joint_block_total_mismatches"] = rjb["total_mismatches"]
        stdout_summary["rust_joint_block_all_exact_matched"] = rjb["all_exact_matched"]
    if "rust_joint_verdict_shadow" in result:
        rjv = result["rust_joint_verdict_shadow"]
        stdout_summary["rust_joint_verdict_blocks_all_exact"] = rjv["blocks_all_exact"]
        stdout_summary["rust_joint_verdict_total_mismatches"] = rjv["total_mismatches"]
        stdout_summary["rust_joint_verdict_all_exact_matched"] = rjv["all_exact_matched"]
    if "rust_size_sweep_shadow" in result:
        rss = result["rust_size_sweep_shadow"]
        stdout_summary["rust_size_sweep_blocks_all_exact"] = rss["blocks_all_exact"]
        stdout_summary["rust_size_sweep_total_sizes_compared"] = rss["total_sizes_compared"]
        stdout_summary["rust_size_sweep_total_mismatches"] = rss["total_mismatches"]
        stdout_summary["rust_size_sweep_all_exact_matched"] = rss["all_exact_matched"]
        if "capacity_mode" in rss:
            stdout_summary["rust_size_sweep_capacity_mode"] = rss["capacity_mode"]
            stdout_summary["rust_size_sweep_blocks_capacity_exhausted"] = rss[
                "blocks_capacity_exhausted"
            ]
            stdout_summary["rust_size_sweep_blocks_unbounded_would_revert"] = rss[
                "blocks_unbounded_would_revert"
            ]
            stdout_summary["rust_size_sweep_capacity_cap_sizes_injected"] = rss[
                "capacity_cap_sizes_injected"
            ]
            stdout_summary["rust_size_sweep_total_sizes_filtered_by_capacity"] = rss[
                "total_sizes_filtered_by_capacity"
            ]
    if "lifecycle_calibration" in result:
        lc = result["lifecycle_calibration"]
        stdout_summary["lifecycle_model_sha256"] = lc["model_sha256"]
        stdout_summary["slow_to_fast_flips"] = lc["slow_to_fast_flips"]
        stdout_summary["fast_to_slow_flips"] = lc["fast_to_slow_flips"]
    if "burn_receipt_summary" in result:
        brs = result["burn_receipt_summary"]
        stdout_summary["burn_receipts_captured"] = brs["burn_receipts_captured"]
        stdout_summary["burn_route_class_counts"] = brs["burn_route_class_counts"]
    print(json.dumps(stdout_summary, sort_keys=True, separators=(",", ":")))

    rust_ok = (
        (
            "rust_direct_shadow" not in result
            or result["rust_direct_shadow"]["all_zero_wei_matched"] is True
        )
        and (
            "rust_two_hop_shadow" not in result
            or result["rust_two_hop_shadow"]["all_zero_wei_matched"] is True
        )
        and (
            "rust_arbiter_shadow" not in result
            or result["rust_arbiter_shadow"]["all_exact_sha256_matched"] is True
        )
        and (
            "rust_joint_block_shadow" not in result
            or result["rust_joint_block_shadow"]["all_exact_matched"] is True
        )
        and (
            "rust_joint_verdict_shadow" not in result
            or result["rust_joint_verdict_shadow"]["all_exact_matched"] is True
        )
        and (
            "rust_size_sweep_shadow" not in result
            or result["rust_size_sweep_shadow"]["all_exact_matched"] is True
        )
    )
    return 0 if rust_ok else 3


if __name__ == "__main__":
    raise SystemExit(main())
