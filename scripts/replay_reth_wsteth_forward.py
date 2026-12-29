#!/usr/bin/env python3
"""Offline zero-RPC replay & 3-leg verifier for ETH -> wstETH -> rETH forward shadow captures.

Independently verifies an original ``oasis.reth-wsteth-forward-shadow.v1`` capture directory
using ZERO network calls (``requests_used: 0``):

1. Verifies ``report_sha256``, ``wsteth_two_hop_plan.json`` vs ``--expected-plan-sha256``,
   ALL ``rpc/`` file SHA-256 digests, NO unaccounted files in ``rpc/`` or ``quotes/``,
   original rollback-format SQLite ``RpcBudget`` ledger (``shadow.sqlite3``) chain & count,
   chronological contiguous parent-child block hash linkage, and strict Wave 26 publication
   timing (``stamps[state_id - 1] <= quoted_at_ms <= pub_upper_ms < child_ts * 1000``).
2. Independently rebuilds ALL block pool states, EIP-4895 minipool predictions, 2-hop ladders,
   and parent-predicted 2-hop quotes directly from raw ``rpc/`` bytes — failing closed on ANY
   mismatch with retained JSON projections.
3. Decodes every burn receipt via ``decode_wsteth_two_hop_burn_receipt`` (cleanly separating
   ``inventory_only``, ``direct_eth_reth``, ``other_multi_venue``, and ``unverified_conservation``
   burns from verified ``wsteth_two_hop`` fills).
4. Scores every timely & publication-confirmed ``wsteth_two_hop`` child fill on ALL THREE LEGS
   (Leg 2 ``wstETH``, Leg 1 ``ETH``, end-to-end ``ETH/rETH``) in exact ``Fraction`` bps against:
   - (a) pre-issued ``parent_predicted_quotes``,
   - (b) pre-issued static ladder rungs, and
   - (c) frozen 2-hop curve (``evaluate_frozen_two_hop_curve`` — diagnostic only,
         ``counts_toward_two_hop_threshold: False``),
   plus realized competitive gas edge (``winner_gas_used - our_executor_gas`` and implied wei
   savings at block ``H+1``'s ``base_fee_wei``).
5. Permanently isolates from the 3-pool direct ETH/rETH 5 bps gate:
   ``counts_toward_direct_5bps_gate = False``, ``execution_eligible = False``,
   ``release_permitted = False``, ``promotion_evaluated = False``.
"""

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Final

# Preserve direct script invocation from outside the repository root.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oasis_agent.evidence.sqlite_snapshot import original_rollback_file
from oasis_agent.fastpath.burn_competition import (
    BPS_SCALE,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    integer_stats,
)
from oasis_agent.fastpath.cl_tick_probe import UNIV4_STATE_VIEW
from oasis_agent.fastpath.ekubo_math import EKUBO_CORE
from oasis_agent.fastpath.reth_quote_ladder import parse_ladder_sizes
from oasis_agent.fastpath.reth_wsteth_hop import (
    ROUTE_CLASS_WSTETH_TWO_HOP,
    UNIV4_POOL_MANAGER,
    UNIV4_SWAP_TOPIC0,
    WSTETH_TOKEN,
    WstethTwoHopAttribution,
    decode_wsteth_two_hop_burn_receipt,
    summarize_wsteth_hop_attributions,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS,
    EKUBO_ETH_WSTETH_POOL_ID,
    MAX_TICKS_PER_POOL,
    MIN_TICKS_PER_POOL,
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_VENUE,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_VENUE,
    WSTETH_TWO_HOP_PLAN_SCHEMA,
    build_wsteth_two_hop_ladder,
    compare_wsteth_two_hop_quote_to_fill,
    evaluate_frozen_two_hop_curve,
    quote_univ4_wsteth_reth_exact_out,
    wsteth_two_hop_ladder_plan,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import run_reth_wsteth_forward_shadow as shadow

REPLAY_REPORT_SCHEMA: Final[str] = "oasis.reth-wsteth-forward-replay.v1"
THRESHOLD_BPS: Final[int] = 5
_MAX_DOCUMENT_BYTES: Final[int] = 64 * 1024 * 1024
_HEX64_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_POS_DEC_RE: Final[re.Pattern[str]] = re.compile(r"[1-9][0-9]{0,38}")
_NONNEG_DEC_RE: Final[re.Pattern[str]] = re.compile(r"0|[1-9][0-9]{0,77}")
_SIGNED_DEC_RE: Final[re.Pattern[str]] = re.compile(r"0|-?[1-9][0-9]{0,77}")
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


_V4_VENUE_BY_POOL_ID: Final[dict[str, str]] = {
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID: UNIV4_WSTETH_RETH_PRIMARY_VENUE,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID: UNIV4_WSTETH_RETH_SECONDARY_VENUE,
}


def _authority_flags() -> dict[str, bool]:
    return {
        "counts_toward_direct_5bps_gate": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _natural_v4_flags() -> dict[str, bool]:
    return {
        "counts_toward_direct_5bps_gate": False,
        "counts_toward_two_hop_threshold": False,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
    }


def _require_authority_false(record: Mapping[str, Any], label: str) -> None:
    for key in (
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    ):
        if record.get(key) is not False:
            raise ValueError(f"{label} carries unauthorized authority flag {key!r}")


def _strict_int(value: object, label: str, *, low: int = 0, high: int = (1 << 64) - 1) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"invalid {label}")
    return value


def _reject_floats(value: object, label: str) -> None:
    if type(value) is float:
        raise ValueError(f"float leaked into {label}")
    if isinstance(value, Mapping):
        for key, item in value.items():
            _reject_floats(item, f"{label}.{key}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _reject_floats(item, f"{label}[{idx}]")


def _floor_median_int(values: Sequence[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    count = len(ordered)
    return (ordered[(count - 1) // 2] + ordered[count // 2]) // 2


def _validate_rust_shadow_parity(
    raw: object,
    *,
    block_number: int,
    ladder_size_strs: frozenset[str],
    expected_rungs: int,
) -> dict[str, Any]:
    """Fail-closed validation of one block's ``rust_shadow_parity`` record."""
    prefix = f"block {block_number} rust_shadow_parity"
    if not isinstance(raw, dict):
        raise ValueError(f"{prefix} must be a JSON object")
    if frozenset(raw.keys()) != _RUST_SHADOW_PARITY_KEYS:
        raise ValueError(f"{prefix} carries missing or unexpected keys")
    _reject_floats(raw, prefix)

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
    """Independently recompute run-level Rust shadow parity & latency aggregates."""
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
        **_authority_flags(),
    }


def _read_regular_file(path: Path, limit: int) -> bytes:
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


def _ratio_to_fraction(raw: object, label: str) -> Fraction:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{label} must be a rational mapping")
    num_s = raw.get("numerator")
    den_s = raw.get("denominator")
    if type(num_s) is not str or type(den_s) is not str:
        raise ValueError(f"{label} numerator/denominator must be decimal strings")
    if re.fullmatch(r"0|[1-9][0-9]*", num_s) is None or _POS_DEC_RE.fullmatch(den_s) is None:
        raise ValueError(f"{label} carries malformed rational integer strings")
    return Fraction(int(num_s, 10), int(den_s, 10))


def _ratio_dict(value: Fraction) -> dict[str, str]:
    return {"numerator": str(value.numerator), "denominator": str(value.denominator)}


def summarize_error_bps(errors: Sequence[Fraction]) -> dict[str, Any]:
    """Summarize exact rational bps errors; ceiling integer is for display only."""
    ordered = sorted(errors)
    count = len(ordered)
    if count == 0:
        return {
            "count": 0,
            "median_exact_bps": None,
            "median_ceiling_bps": None,
            "max_exact_bps": None,
            "within_threshold": None,
        }
    median = (ordered[(count - 1) // 2] + ordered[count // 2]) / 2
    maximum = ordered[-1]
    return {
        "count": count,
        "median_exact_bps": _ratio_dict(median),
        "median_ceiling_bps": -(-median.numerator // median.denominator),
        "max_exact_bps": _ratio_dict(maximum),
        "within_threshold": median <= THRESHOLD_BPS,
    }


def _publication_status(
    quoted_at_ms: int,
    publication_upper_bound_ms: int,
    child_timestamp: int,
) -> str | None:
    """Enforce ``quoted_at_ms <= publication_upper_bound_ms < child_timestamp * 1000``."""
    if publication_upper_bound_ms < quoted_at_ms:
        raise ValueError("publication_upper_bound_ms precedes quoted_at_ms")
    deadline_ms = child_timestamp * 1_000
    if quoted_at_ms >= deadline_ms:
        return "late_quote"
    if publication_upper_bound_ms >= deadline_ms:
        return "publication_unconfirmed"
    return None


@dataclass(frozen=True, slots=True)
class VerifiedBlockFrame:
    """Raw-RPC-verified state, quotes, timing, and burn receipts for one block."""

    block_number: int
    block_hash: str
    parent_hash: str
    timestamp: int
    base_fee_wei: int
    header_evidence_id: int
    state_evidence_id: int
    logs_evidence_id: int
    state_reservation_ms: int
    quoted_at_ms: int
    publication_upper_bound_ms: int
    exchange_rate_wad: int
    collateral_wei: int
    withdrawals_wei: tuple[tuple[str, int], ...]
    verified_minipools: tuple[dict[str, str], ...]
    total_minipool_user_share_wei: int
    ladder: dict[str, Any]
    parent_predicted_quotes: dict[str, Any]
    parent_predicted_by_size: dict[int, dict[str, Any]]
    v4_states_by_pool: dict[str, dict[str, Any]]
    burn_logs: tuple[dict[str, Any], ...]
    receipts: dict[str, dict[str, Any]]
    receipt_evidence_ids: dict[str, int]
    attributions: dict[str, WstethTwoHopAttribution]
    v4_swaps_evidence_id: int | None = None
    v4_swaps: tuple[dict[str, Any], ...] = ()


class _RpcEvidenceCursor:
    """Strictly replays raw ``rpc/`` files sequentially against recorded SHA-256 digests."""

    def __init__(self, root: Path, entries: list[dict[str, Any]]) -> None:
        self.root = root
        self.entries = entries
        self.index = 0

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

    def digest_pair(self, evidence_id: int) -> dict[str, str]:
        entry = self.entries[evidence_id - 1]
        return {
            "request_sha256": str(entry["request_sha256"]),
            "response_sha256": str(entry["response_sha256"]),
        }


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


def _verify_plan(
    root: Path,
    config: Mapping[str, Any],
    expected_plan_sha256: str,
) -> tuple[dict[str, Any], int, int]:
    raw_plan = config.get("wsteth_two_hop_plan")
    if not isinstance(raw_plan, Mapping) or raw_plan.get("schema") != WSTETH_TWO_HOP_PLAN_SCHEMA:
        raise ValueError("missing or invalid wsteth_two_hop_plan in shadow config")
    _require_authority_false(raw_plan, "wsteth_two_hop_plan")
    raw_sizes = raw_plan.get("sizes_wei")
    if (
        not isinstance(raw_sizes, list)
        or not 2 <= len(raw_sizes) <= 32
        or not all(isinstance(s, str) and len(s) <= 39 for s in raw_sizes)
    ):
        raise ValueError("invalid wsteth_two_hop_plan sizes_wei")
    sizes = parse_ladder_sizes(",".join(raw_sizes))
    probe_text = config.get("probe_size_reth_wei")
    if type(probe_text) is not str or _POS_DEC_RE.fullmatch(probe_text) is None:
        raise ValueError("invalid config probe_size_reth_wei")
    probe = _strict_int(int(probe_text, 10), "probe_size_reth_wei", low=1, high=(1 << 127) - 1)
    max_ticks = _strict_int(
        config.get("max_ticks_per_pool"),
        "max_ticks_per_pool",
        low=MIN_TICKS_PER_POOL,
        high=MAX_TICKS_PER_POOL,
    )
    rebuilt_plan = wsteth_two_hop_ladder_plan(probe, sizes, max_ticks_per_pool=max_ticks)
    if canonical_json(rebuilt_plan) != canonical_json(raw_plan):
        raise ValueError("config wsteth_two_hop_plan disagrees with rebuilt plan")
    plan_file = root / shadow.PLAN_NAME
    if _read_regular_file(plan_file, 65_536) != canonical_json(rebuilt_plan):
        raise ValueError("wsteth_two_hop_plan.json file disagrees with config plan")
    if rebuilt_plan["plan_sha256"] != expected_plan_sha256:
        raise ValueError(
            f"plan_sha256 mismatch: expected {expected_plan_sha256}, "
            f"got {rebuilt_plan['plan_sha256']}"
        )
    return rebuilt_plan, probe, max_ticks


def _summarize_tier(
    rows: Sequence[Mapping[str, Any]],
    *,
    counts_toward_two_hop_threshold: bool,
) -> dict[str, Any]:
    leg2_errs: list[Fraction] = []
    leg1_errs: list[Fraction] = []
    e2e_errs: list[Fraction] = []
    tx_hashes: list[str] = []
    for row in rows:
        leg2_errs.append(_ratio_to_fraction(row["leg2_wsteth_in_error_bps"], "leg2"))
        leg1_errs.append(_ratio_to_fraction(row["leg1_eth_in_error_bps"], "leg1"))
        e2e_errs.append(_ratio_to_fraction(row["end_to_end_eth_per_reth_error_bps"], "e2e"))
        tx_hashes.append(str(row["tx_hash"]))
    leg2_summary = summarize_error_bps(leg2_errs)
    leg1_summary = summarize_error_bps(leg1_errs)
    e2e_summary = summarize_error_bps(e2e_errs)
    checks = (
        leg2_summary["within_threshold"],
        leg1_summary["within_threshold"],
        e2e_summary["within_threshold"],
    )
    if any(c is False for c in checks):
        within: bool | None = False
    elif all(c is True for c in checks):
        within = True
    else:
        within = None
    return {
        "count": len(rows),
        "threshold_bps": THRESHOLD_BPS,
        "within_threshold": within,
        "leg2_wsteth_in_error_bps": leg2_summary,
        "leg1_eth_in_error_bps": leg1_summary,
        "end_to_end_eth_per_reth_error_bps": e2e_summary,
        "tx_hashes": tx_hashes,
        "counts_toward_two_hop_threshold": counts_toward_two_hop_threshold,
        **_authority_flags(),
    }


def _evaluate_two_hop_fill(
    *,
    attribution: WstethTwoHopAttribution,
    child_frame: VerifiedBlockFrame,
    parent_frame: VerifiedBlockFrame | None,
    expected_plan_sha256: str,
    our_executor_gas: int,
    receipt_digests: Mapping[str, str],
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Compare one verified ``wsteth_two_hop`` child fill against its parent block quotes.

    Returns ``(comparison_row, parent_pred_hit, static_ladder_hit, curve_diag_pair)``.
    """
    winner_gas = attribution.gas_used
    gas_saved = winner_gas - our_executor_gas
    implied_savings_base = gas_saved * child_frame.base_fee_wei
    implied_savings_eff = gas_saved * attribution.effective_gas_price_wei
    gas_reduction_bps = (gas_saved * BPS_SCALE) // winner_gas if winner_gas > 0 else None

    gas_edge: dict[str, Any] = {
        "winner_gas_used": winner_gas,
        "our_executor_gas": our_executor_gas,
        "gas_saved_vs_winner": gas_saved,
        "gas_reduction_bps": gas_reduction_bps,
        "child_base_fee_wei": str(child_frame.base_fee_wei),
        "winner_effective_gas_price_wei": str(attribution.effective_gas_price_wei),
        "our_gas_cost_at_base_fee_wei": str(our_executor_gas * child_frame.base_fee_wei),
        "winner_gas_cost_at_base_fee_wei": str(winner_gas * child_frame.base_fee_wei),
        "implied_gas_savings_wei_at_base_fee": str(implied_savings_base),
        "implied_gas_savings_wei_at_effective_gas_price": str(implied_savings_eff),
    }

    base_row: dict[str, Any] = {
        "tx_hash": attribution.tx_hash,
        "block_number": child_frame.block_number,
        "block_hash": child_frame.block_hash,
        "parent_hash": child_frame.parent_hash,
        "child_timestamp": child_frame.timestamp,
        "receipt_evidence_id": child_frame.receipt_evidence_ids[attribution.tx_hash],
        "receipt_request_sha256": receipt_digests["request_sha256"],
        "receipt_response_sha256": receipt_digests["response_sha256"],
        "route_class": attribution.route_class,
        "leg1_pool_id": attribution.leg1_pool_id,
        "leg2_pool_id": attribution.leg2_pool_id,
        "reth_out_wei": str(attribution.reth_burned_wei),
        "realized_leg2_wsteth_in_wei": str(attribution.leg2_wsteth_in_wei),
        "realized_leg1_eth_in_wei": str(attribution.leg1_eth_in_wei),
        "eth_redeemed_wei": str(attribution.eth_redeemed_wei),
        "competitive_gas_edge": gas_edge,
        "parent_predicted_match": None,
        "static_ladder_match": None,
        "curve_diagnostic_match": None,
        **_authority_flags(),
    }

    if parent_frame is None or parent_frame.block_number + 1 != child_frame.block_number:
        return (
            {
                **base_row,
                "status": "missing_parent_capture",
                "primary_match_tier": None,
                "counts_toward_two_hop_threshold": False,
            },
            None,
            None,
            None,
        )

    base_row.update(
        parent_block_number=parent_frame.block_number,
        parent_state_evidence_id=parent_frame.state_evidence_id,
        parent_logs_evidence_id=parent_frame.logs_evidence_id,
        parent_state_reservation_ms=parent_frame.state_reservation_ms,
        quoted_at_ms=parent_frame.quoted_at_ms,
        publication_upper_bound_ms=parent_frame.publication_upper_bound_ms,
    )

    pub_issue = _publication_status(
        parent_frame.quoted_at_ms,
        parent_frame.publication_upper_bound_ms,
        child_frame.timestamp,
    )
    if pub_issue is not None:
        return (
            {
                **base_row,
                "status": pub_issue,
                "primary_match_tier": None,
                "counts_toward_two_hop_threshold": False,
            },
            None,
            None,
            None,
        )

    if (
        attribution.leg1_pool_id != EKUBO_ETH_WSTETH_POOL_ID
        or attribution.leg2_pool_id not in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS
    ):
        return (
            {
                **base_row,
                "status": "foreign_two_hop_pool",
                "primary_match_tier": None,
                "counts_toward_two_hop_threshold": False,
            },
            None,
            None,
            None,
        )

    reth_out_wei = attribution.reth_burned_wei
    if type(reth_out_wei) is not int or not 0 < reth_out_wei < (1 << 127):
        return (
            {
                **base_row,
                "status": "unsupported_amount",
                "primary_match_tier": None,
                "counts_toward_two_hop_threshold": False,
            },
            None,
            None,
            None,
        )

    # (a) Exact 0-wei match against pre-issued parent_predicted_quotes.
    parent_pred_hit: dict[str, Any] | None = None
    pred_entry = parent_frame.parent_predicted_by_size.get(reth_out_wei)
    if pred_entry is not None:
        pred_comp = compare_wsteth_two_hop_quote_to_fill(pred_entry["selection"], attribution)
        base_row["parent_predicted_match"] = {
            **pred_comp,
            "prediction_roles": list(pred_entry["roles"]),
            "prediction_sha256": parent_frame.parent_predicted_quotes["prediction_sha256"],
            "counts_toward_two_hop_threshold": pred_comp["status"] == "matched",
        }
        if pred_comp["status"] == "matched":
            parent_pred_hit = pred_comp
    else:
        base_row["parent_predicted_match"] = {
            "status": "amount_not_predicted",
            "counts_toward_two_hop_threshold": False,
            **_authority_flags(),
        }

    # (b) Exact 0-wei match against static ladder rungs AND (c) diagnostic frozen 2-hop curve.
    ladder_comp = compare_wsteth_two_hop_quote_to_fill(
        parent_frame.ladder,
        attribution,
        expected_plan_sha256=expected_plan_sha256,
    )
    static_hit: dict[str, Any] | None = None
    curve_pair: dict[str, Any] | None = None

    if ladder_comp["quote_source"] == "preissued_ladder_level":
        base_row["static_ladder_match"] = {
            **ladder_comp,
            "counts_toward_two_hop_threshold": ladder_comp["status"] == "matched",
        }
        base_row["curve_diagnostic_match"] = {
            "status": "on_static_rung",
            "counts_toward_two_hop_threshold": False,
            **_authority_flags(),
        }
        if ladder_comp["status"] == "matched":
            static_hit = ladder_comp
    else:
        base_row["static_ladder_match"] = {
            "status": "amount_not_on_static_rung",
            "counts_toward_two_hop_threshold": False,
            **_authority_flags(),
        }
        if ladder_comp["status"] == "curve_paired":
            # Cross-verify directly through evaluate_frozen_two_hop_curve (0-wei exact).
            leg2_pid = str(attribution.leg2_pool_id)
            curve_w, curve_e = evaluate_frozen_two_hop_curve(
                leg2_pid,
                parent_frame.ladder["leg1_curve"],
                parent_frame.ladder["leg2_curves"][leg2_pid],
                reth_out_wei,
            )
            if (
                str(curve_w) != ladder_comp["quoted_leg2_wsteth_in_wei"]
                or str(curve_e) != ladder_comp["quoted_leg1_eth_in_wei"]
            ):
                raise ValueError("evaluate_frozen_two_hop_curve disagrees with ladder comparator")
            base_row["curve_diagnostic_match"] = {
                **ladder_comp,
                "counts_toward_two_hop_threshold": False,
            }
            curve_pair = ladder_comp
        else:
            base_row["curve_diagnostic_match"] = {
                **ladder_comp,
                "counts_toward_two_hop_threshold": False,
            }

    if parent_pred_hit is not None:
        primary_tier = "parent_predicted_exact"
        primary = parent_pred_hit
        overall_status = "matched_parent_predicted"
        counts_toward_threshold = True
    elif static_hit is not None:
        primary_tier = "static_ladder_exact"
        primary = static_hit
        overall_status = "matched_static_ladder"
        counts_toward_threshold = True
    elif curve_pair is not None:
        primary_tier = "frozen_curve_diagnostic"
        primary = curve_pair
        overall_status = "curve_diagnostic_only"
        counts_toward_threshold = False
    else:
        primary_tier = None
        primary = None
        overall_status = "unpriced"
        counts_toward_threshold = False

    if primary is not None:
        base_row.update(
            quoted_leg2_wsteth_in_wei=primary["quoted_leg2_wsteth_in_wei"],
            leg2_wsteth_in_diff_wei=primary["leg2_wsteth_in_diff_wei"],
            leg2_wsteth_in_error_bps=primary["leg2_wsteth_in_error_bps"],
            quoted_leg1_eth_in_wei=primary["quoted_leg1_eth_in_wei"],
            leg1_eth_in_diff_wei=primary["leg1_eth_in_diff_wei"],
            leg1_eth_in_error_bps=primary["leg1_eth_in_error_bps"],
            leg1_eth_per_wsteth_error_bps=primary["leg1_eth_per_wsteth_error_bps"],
            end_to_end_eth_per_reth_error_bps=primary["end_to_end_eth_per_reth_error_bps"],
        )

    base_row.update(
        status=overall_status,
        primary_match_tier=primary_tier,
        counts_toward_two_hop_threshold=counts_toward_threshold,
    )
    return base_row, parent_pred_hit, static_hit, curve_pair


def _evaluate_natural_v4_swaps(
    *,
    verified_frames: Sequence[VerifiedBlockFrame],
    cursor: _RpcEvidenceCursor,
    max_ticks_per_pool: int,
) -> dict[str, Any]:
    """Verify natural UniV4 wstETH -> rETH buys against parent block H's raw-RPC state.

    Strictly isolated from both the 2-hop burn gate (``counts_toward_two_hop_threshold: False``)
    and the direct ETH/rETH 5 bps gate (``counts_toward_direct_5bps_gate: False``).
    """
    total_v4_swaps = 0
    reverse_v4_swaps = 0
    total_natural_buys = 0
    timely_natural_buys = 0
    parent_pred_hits = 0
    static_ladder_hits = 0
    reeval_only_paired = 0
    unpriced_timely_buys = 0

    all_paired_errors: list[Fraction] = []
    comparisons: list[dict[str, Any]] = []

    pool_total_swaps: Counter[str] = Counter()
    pool_total_buys: Counter[str] = Counter()
    pool_timely_buys: Counter[str] = Counter()
    pool_parent_pred_hits: Counter[str] = Counter()
    pool_static_ladder_hits: Counter[str] = Counter()
    pool_reeval_only: Counter[str] = Counter()
    pool_unpriced_timely: Counter[str] = Counter()
    pool_errors: dict[str, list[Fraction]] = {
        pid: [] for pid in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS
    }

    for idx, child_frame in enumerate(verified_frames):
        parent_frame = verified_frames[idx - 1] if idx > 0 else None
        v4_ev_id = child_frame.v4_swaps_evidence_id
        v4_digests = cursor.digest_pair(v4_ev_id) if v4_ev_id is not None else None
        prior_same_pool_swaps: Counter[str] = Counter()

        for swap in child_frame.v4_swaps:
            pool_id = str(swap["pool_id"])
            direction = str(swap["direction"])
            total_v4_swaps += 1
            pool_total_swaps[pool_id] += 1
            prior_count = prior_same_pool_swaps[pool_id]
            prior_same_pool_swaps[pool_id] += 1

            if direction == "reth_to_wsteth":
                reverse_v4_swaps += 1
                continue
            if direction != "wsteth_to_reth":
                continue

            total_natural_buys += 1
            pool_total_buys[pool_id] += 1

            raw_wsteth_in = swap.get("wsteth_in_wei")
            raw_reth_out = swap.get("reth_out_wei")
            if (
                type(raw_wsteth_in) is not str
                or _POS_DEC_RE.fullmatch(raw_wsteth_in) is None
                or type(raw_reth_out) is not str
                or _POS_DEC_RE.fullmatch(raw_reth_out) is None
            ):
                raise ValueError("natural wsteth_to_reth swap missing positive integer amounts")
            realized_wsteth_in = int(raw_wsteth_in, 10)
            reth_out_wei = int(raw_reth_out, 10)
            tx_hash = str(swap["tx_hash"])

            row: dict[str, Any] = {
                "tx_hash": tx_hash,
                "block_number": child_frame.block_number,
                "block_hash": child_frame.block_hash,
                "parent_hash": child_frame.parent_hash,
                "child_timestamp": child_frame.timestamp,
                "tx_index": swap["tx_index"],
                "log_index": swap["log_index"],
                "pool_id": pool_id,
                "venue": _V4_VENUE_BY_POOL_ID[pool_id],
                "sender": swap["sender"],
                "burn_tx_in_block": tx_hash in child_frame.receipts,
                "prior_same_pool_swaps_in_block": prior_count,
                "v4_swaps_evidence_id": v4_ev_id,
                "v4_swaps_request_sha256": (
                    None if v4_digests is None else v4_digests["request_sha256"]
                ),
                "v4_swaps_response_sha256": (
                    None if v4_digests is None else v4_digests["response_sha256"]
                ),
                "reth_out_wei": str(reth_out_wei),
                "realized_leg2_wsteth_in_wei": str(realized_wsteth_in),
                "parent_predicted_leg2_match": None,
                "static_ladder_leg2_match": None,
                "parent_state_leg2_reeval": None,
                **_natural_v4_flags(),
            }

            if parent_frame is None or parent_frame.block_number + 1 != child_frame.block_number:
                row.update(
                    status="missing_parent_capture",
                    primary_match_tier=None,
                )
                comparisons.append(row)
                continue

            row.update(
                parent_block_number=parent_frame.block_number,
                parent_state_evidence_id=parent_frame.state_evidence_id,
                parent_logs_evidence_id=parent_frame.logs_evidence_id,
                parent_state_reservation_ms=parent_frame.state_reservation_ms,
                quoted_at_ms=parent_frame.quoted_at_ms,
                publication_upper_bound_ms=parent_frame.publication_upper_bound_ms,
            )

            pub_issue = _publication_status(
                parent_frame.quoted_at_ms,
                parent_frame.publication_upper_bound_ms,
                child_frame.timestamp,
            )
            if pub_issue is not None:
                row.update(status=pub_issue, primary_match_tier=None)
                comparisons.append(row)
                continue

            timely_natural_buys += 1
            pool_timely_buys[pool_id] += 1

            if not 0 < reth_out_wei < (1 << 127):
                unpriced_timely_buys += 1
                pool_unpriced_timely[pool_id] += 1
                row.update(status="unsupported_amount", primary_match_tier=None)
                comparisons.append(row)
                continue

            # (c) Re-verify Leg-2 quote directly from parent block H's raw-RPC UniV4 state.
            parent_v4_state = parent_frame.v4_states_by_pool[pool_id]
            reeval_quote = quote_univ4_wsteth_reth_exact_out(
                parent_v4_state,
                (),
                reth_out_wei,
                max_ticks=max_ticks_per_pool,
            )
            reeval_wsteth: int | None = None
            reeval_err_bps: Fraction | None = None
            if reeval_quote["status"] == "quoted" and type(reeval_quote["wsteth_in_wei"]) is int:
                reeval_wsteth = reeval_quote["wsteth_in_wei"]
                reeval_diff = reeval_wsteth - realized_wsteth_in
                reeval_err_bps = Fraction(abs(reeval_diff) * BPS_SCALE, realized_wsteth_in)
                row["parent_state_leg2_reeval"] = {
                    "status": "quoted",
                    "quoted_leg2_wsteth_in_wei": str(reeval_wsteth),
                    "leg2_wsteth_in_diff_wei": str(reeval_diff),
                    "leg2_wsteth_in_error_bps": _ratio_dict(reeval_err_bps),
                    "swap_fee_pips": reeval_quote["swap_fee_pips"],
                    "ticks_crossed": reeval_quote["ticks_crossed"],
                    **_natural_v4_flags(),
                }
            else:
                row["parent_state_leg2_reeval"] = {
                    "status": "unpriced",
                    "depth_status": str(reeval_quote["status"]),
                    "quoted_leg2_wsteth_in_wei": None,
                    "leg2_wsteth_in_diff_wei": None,
                    "leg2_wsteth_in_error_bps": None,
                    **_natural_v4_flags(),
                }

            # (a) Check pre-issued parent_predicted_quotes exact Leg-2 hit.
            pred_matched = False
            pred_entry = parent_frame.parent_predicted_by_size.get(reth_out_wei)
            if pred_entry is not None:
                pred_pool_q = pred_entry["selection"]["pool_quotes"][pool_id]
                raw_pred_w = pred_pool_q.get("wsteth_intermediate_wei")
                if pred_pool_q.get("status") == "quoted" and type(raw_pred_w) is str:
                    pred_w = int(raw_pred_w, 10)
                    if reeval_wsteth is None or pred_w != reeval_wsteth:
                        raise ValueError(
                            "pre-issued parent_predicted Leg-2 quote disagrees with raw RPC state"
                        )
                    pred_diff = pred_w - realized_wsteth_in
                    pred_err = Fraction(abs(pred_diff) * BPS_SCALE, realized_wsteth_in)
                    row["parent_predicted_leg2_match"] = {
                        "status": "matched",
                        "quoted_leg2_wsteth_in_wei": str(pred_w),
                        "leg2_wsteth_in_diff_wei": str(pred_diff),
                        "leg2_wsteth_in_error_bps": _ratio_dict(pred_err),
                        "prediction_roles": list(pred_entry["roles"]),
                        "prediction_sha256": parent_frame.parent_predicted_quotes[
                            "prediction_sha256"
                        ],
                        **_natural_v4_flags(),
                    }
                    pred_matched = True
                else:
                    row["parent_predicted_leg2_match"] = {
                        "status": "unpriced",
                        "depth_status": str(pred_pool_q.get("status")),
                        **_natural_v4_flags(),
                    }
            else:
                row["parent_predicted_leg2_match"] = {
                    "status": "amount_not_predicted",
                    **_natural_v4_flags(),
                }

            # (b) Check pre-issued static ladder rung exact Leg-2 hit.
            static_matched = False
            pool_idx = CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS.index(pool_id)
            size_str = str(reth_out_wei)
            matching_level = next(
                (lvl for lvl in parent_frame.ladder["levels"] if lvl["reth_out_wei"] == size_str),
                None,
            )
            if matching_level is not None:
                lvl_quote = matching_level["quotes"][pool_idx]
                raw_lvl_w = lvl_quote.get("wsteth_intermediate_wei")
                if lvl_quote.get("status") == "quoted" and type(raw_lvl_w) is str:
                    lvl_w = int(raw_lvl_w, 10)
                    if reeval_wsteth is None or lvl_w != reeval_wsteth:
                        raise ValueError(
                            "pre-issued static ladder Leg-2 quote disagrees with raw RPC state"
                        )
                    lvl_diff = lvl_w - realized_wsteth_in
                    lvl_err = Fraction(abs(lvl_diff) * BPS_SCALE, realized_wsteth_in)
                    row["static_ladder_leg2_match"] = {
                        "status": "matched",
                        "quoted_leg2_wsteth_in_wei": str(lvl_w),
                        "leg2_wsteth_in_diff_wei": str(lvl_diff),
                        "leg2_wsteth_in_error_bps": _ratio_dict(lvl_err),
                        "ladder_sha256": parent_frame.ladder["ladder_sha256"],
                        **_natural_v4_flags(),
                    }
                    static_matched = True
                else:
                    row["static_ladder_leg2_match"] = {
                        "status": "unpriced",
                        "depth_status": str(lvl_quote.get("status")),
                        **_natural_v4_flags(),
                    }
            else:
                row["static_ladder_leg2_match"] = {
                    "status": "amount_not_on_static_rung",
                    **_natural_v4_flags(),
                }

            if pred_matched:
                parent_pred_hits += 1
                pool_parent_pred_hits[pool_id] += 1
            if static_matched:
                static_ladder_hits += 1
                pool_static_ladder_hits[pool_id] += 1

            if reeval_wsteth is not None and reeval_err_bps is not None:
                all_paired_errors.append(reeval_err_bps)
                pool_errors[pool_id].append(reeval_err_bps)
                if pred_matched:
                    tier = "parent_predicted_exact"
                    row_status = "matched_parent_predicted"
                elif static_matched:
                    tier = "static_ladder_exact"
                    row_status = "matched_static_ladder"
                else:
                    tier = "parent_state_reeval_diagnostic"
                    row_status = "reeval_paired"
                    reeval_only_paired += 1
                    pool_reeval_only[pool_id] += 1
                row.update(
                    status=row_status,
                    primary_match_tier=tier,
                    quoted_leg2_wsteth_in_wei=str(reeval_wsteth),
                    leg2_wsteth_in_diff_wei=str(reeval_wsteth - realized_wsteth_in),
                    leg2_wsteth_in_error_bps=_ratio_dict(reeval_err_bps),
                )
            else:
                unpriced_timely_buys += 1
                pool_unpriced_timely[pool_id] += 1
                row.update(
                    status="unpriced",
                    primary_match_tier=None,
                    depth_status=str(reeval_quote["status"]),
                )
            comparisons.append(row)

    overall_err_summary = summarize_error_bps(all_paired_errors)
    by_pool: dict[str, Any] = {}
    for pid in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS:
        p_summary = summarize_error_bps(pool_errors[pid])
        by_pool[pid] = {
            "pool_id": pid,
            "venue": _V4_VENUE_BY_POOL_ID[pid],
            "total_v4_swaps": pool_total_swaps[pid],
            "total_natural_buys": pool_total_buys[pid],
            "timely_natural_buys": pool_timely_buys[pid],
            "timely_paired_buys": p_summary["count"],
            "parent_predicted_exact_hits": pool_parent_pred_hits[pid],
            "static_ladder_exact_hits": pool_static_ladder_hits[pid],
            "parent_state_reeval_paired": pool_reeval_only[pid],
            "unpriced_timely_buys": pool_unpriced_timely[pid],
            "median_leg2_error_bps": p_summary["median_exact_bps"],
            "median_leg2_error_ceiling_bps": p_summary["median_ceiling_bps"],
            "max_leg2_error_bps": p_summary["max_exact_bps"],
            "within_threshold": p_summary["within_threshold"],
            **_natural_v4_flags(),
        }

    return {
        "threshold_bps": THRESHOLD_BPS,
        "total_v4_swaps": total_v4_swaps,
        "reverse_v4_swaps": reverse_v4_swaps,
        "total_natural_buys": total_natural_buys,
        "timely_natural_buys": timely_natural_buys,
        "timely_paired_buys": overall_err_summary["count"],
        "parent_predicted_exact_hits": parent_pred_hits,
        "static_ladder_exact_hits": static_ladder_hits,
        "parent_state_reeval_paired": reeval_only_paired,
        "unpriced_timely_buys": unpriced_timely_buys,
        "median_leg2_error_bps": overall_err_summary["median_exact_bps"],
        "median_leg2_error_ceiling_bps": overall_err_summary["median_ceiling_bps"],
        "max_leg2_error_bps": overall_err_summary["max_exact_bps"],
        "within_threshold": overall_err_summary["within_threshold"],
        "leg2_error_summary": overall_err_summary,
        "by_pool": by_pool,
        "comparisons": comparisons,
        **_natural_v4_flags(),
    }


def replay_wsteth_forward(
    shadow_report_path: Path,
    expected_plan_sha256: str,
) -> dict[str, Any]:
    """Verify one ETH -> wstETH -> rETH forward shadow capture completely offline."""
    if type(expected_plan_sha256) is not str or _HEX64_RE.fullmatch(expected_plan_sha256) is None:
        raise ValueError("expected_plan_sha256 must be a 64-character lowercase hex SHA-256")
    if shadow_report_path.is_symlink() or shadow_report_path.parent.is_symlink():
        raise ValueError("refusing symlinked shadow report or parent directory")
    root = shadow_report_path.parent
    rpc_dir = root / "rpc"
    quotes_dir = root / shadow.QUOTES_DIR
    if rpc_dir.is_symlink() or not rpc_dir.is_dir():
        raise ValueError("missing or symlinked rpc/ directory")
    if quotes_dir.is_symlink() or not quotes_dir.is_dir():
        raise ValueError("missing or symlinked quotes/ directory")

    raw_report = _read_regular_file(shadow_report_path, _MAX_DOCUMENT_BYTES)
    report = shadow.strict_json_loads(raw_report)
    if not isinstance(report, dict):
        raise ValueError("shadow report must be a JSON object")
    if report.get("schema") != shadow.SHADOW_REPORT_SCHEMA:
        raise ValueError("unexpected shadow report schema")
    _require_authority_false(report, "shadow_report")
    if _strict_int(report.get("chain_id"), "chain_id", low=1) != shadow.CHAIN_ID:
        raise ValueError("unsupported chain_id")
    if shadow.seal_wsteth_shadow_report(report) != report:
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
        or not blocks_json
    ):
        raise ValueError("shadow report missing config, evidence, or blocks")

    max_blocks = _strict_int(config.get("max_blocks"), "config.max_blocks", low=1, high=10_000)
    if len(blocks_json) != max_blocks:
        raise ValueError("shadow blocks count disagrees with config.max_blocks")
    request_cap = _strict_int(
        report.get("request_cap"), "report.request_cap", low=1, high=1_000_000
    )
    if _strict_int(config.get("max_requests"), "config.max_requests", low=1) != request_cap:
        raise ValueError("config.max_requests disagrees with report.request_cap")
    requests_used = _strict_int(report.get("requests_used"), "report.requests_used", low=1)
    if requests_used != len(evidence) or requests_used > request_cap:
        raise ValueError("requests_used disagrees with evidence count or exceeds cap")
    min_interval_ms = _strict_int(
        config.get("min_interval_ms"), "config.min_interval_ms", low=0, high=60_000
    )
    our_executor_gas = _strict_int(config.get("our_executor_gas"), "config.our_executor_gas", low=1)
    competitor_gas = _strict_int(config.get("competitor_gas"), "config.competitor_gas", low=1)
    started_at_ms = _strict_int(report.get("started_at_ms"), "started_at_ms", low=0)
    retrieved_at_ms = _strict_int(report.get("retrieved_at_ms"), "retrieved_at_ms", low=0)
    if retrieved_at_ms < started_at_ms:
        raise ValueError("retrieved_at_ms precedes started_at_ms")

    plan, _, max_ticks_per_pool = _verify_plan(root, config, expected_plan_sha256)
    expected_constants: dict[str, Any] = {
        "multicall3": shadow.MULTICALL3,
        "reth": RETH_TOKEN,
        "wsteth": WSTETH_TOKEN,
        "ekubo_core": EKUBO_CORE,
        "ekubo_eth_wsteth_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
        "univ4_pool_manager": UNIV4_POOL_MANAGER,
        "univ4_state_view": UNIV4_STATE_VIEW,
        "univ4_wsteth_reth_pool_ids": list(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS),
        "rocket_minipool_manager": shadow.ROCKET_MINIPOOL_MANAGER,
        "tokens_burned_topic0": TOKENS_BURNED_TOPIC0,
    }
    for const_key, const_val in expected_constants.items():
        if config.get(const_key) != const_val:
            raise ValueError(f"shadow config constant mismatch for {const_key}")

    raw_capture_v4 = config.get("capture_natural_v4_swaps")
    if raw_capture_v4 is None:
        capture_natural_v4_swaps = False
    elif type(raw_capture_v4) is bool:
        capture_natural_v4_swaps = raw_capture_v4
    else:
        raise ValueError("invalid config.capture_natural_v4_swaps")
    if capture_natural_v4_swaps:
        if config.get("univ4_swap_topic0") != UNIV4_SWAP_TOPIC0:
            raise ValueError("shadow config constant mismatch for univ4_swap_topic0")
        if config.get("natural_v4_swap_pool_ids") != list(shadow.NATURAL_V4_SWAP_POOL_IDS):
            raise ValueError("shadow config constant mismatch for natural_v4_swap_pool_ids")

    if "rust_two_hop_mode" not in config:
        rust_two_hop_mode = "off"
    else:
        raw_rust_mode = config.get("rust_two_hop_mode")
        if type(raw_rust_mode) is not str or raw_rust_mode not in shadow.RUST_TWO_HOP_MODES:
            raise ValueError("invalid config.rust_two_hop_mode")
        rust_two_hop_mode = raw_rust_mode
    confirmations = _strict_int(
        config.get("confirmations", 0), "config.confirmations", low=0, high=1
    )

    # Check exact 1-to-1 file accounting in rpc/ (NO unaccounted files, NO symlinks).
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

    # Verify SQLite RpcBudget ledger chain, policy, and count match.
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
    if cursor.take_result("eth_chainId", []) != "0x1":
        raise ValueError("retained eth_chainId is not Ethereum Mainnet (0x1)")

    verified_frames: list[VerifiedBlockFrame] = []
    verified_rust_parities: list[dict[str, Any]] = []
    expected_quote_files: set[str] = set()
    polls_made = 0
    confirmed_head: int | None = None
    prior_header: dict[str, Any] | None = None
    prior_frame: VerifiedBlockFrame | None = None
    seen_hashes: set[str] = set()
    seen_txs: set[str] = set()

    for block_record in blocks_json:
        if not isinstance(block_record, dict):
            raise ValueError("block record must be a dict")
        _require_authority_false(block_record, "block_record")

        if confirmations == 0:
            # Replay latest-head polls until head advances to H == prev + 1.
            while True:
                raw_header = cursor.take_result("eth_getBlockByNumber", ["latest", False])
                polls_made += 1
                header = shadow.decode_block_header(raw_header)
                if prior_header is None or header["block_number"] > prior_header["block_number"]:
                    break
                if header != prior_header:
                    raise ValueError("conflicting or regressed repeated head poll")
        else:
            # Replay eth_blockNumber polls and contiguous target fetches at head - confirmations.
            while confirmed_head is None or (
                prior_header is not None and confirmed_head <= prior_header["block_number"]
            ):
                raw_head = cursor.take_result("eth_blockNumber", [])
                polls_made += 1
                head_num = shadow.parse_qty(raw_head, "eth_blockNumber")
                if head_num < confirmations:
                    raise ValueError("eth_blockNumber below confirmations")
                target_num = head_num - confirmations
                if prior_header is not None and target_num < prior_header["block_number"]:
                    raise ValueError("regressed eth_blockNumber poll")
                if confirmed_head is not None and target_num < confirmed_head:
                    raise ValueError("regressed confirmed head poll")
                confirmed_head = target_num
            expected_num = (
                confirmed_head if prior_header is None else prior_header["block_number"] + 1
            )
            raw_header = cursor.take_result("eth_getBlockByNumber", [hex(expected_num), False])
            header = shadow.decode_block_header(raw_header)
            if header["block_number"] != expected_num:
                raise ValueError(
                    "eth_getBlockByNumber block_number disagrees with confirmed target"
                )

        header_id = cursor.index
        block_number: int = header["block_number"]
        block_hash: str = header["block_hash"]
        parent_hash: str = header["parent_hash"]
        timestamp: int = header["timestamp"]
        base_fee_wei: int = header["base_fee_wei"]
        txs: tuple[str, ...] = header["transactions"]
        withdrawals_wei: tuple[tuple[str, int], ...] = header["withdrawals_wei"]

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

        # Replay single block-hash-pinned Multicall3.aggregate3 eth_call.
        subcalls = shadow.build_wsteth_block_subcalls(withdrawals_wei)
        raw_call = cursor.take_result(
            "eth_call",
            [
                {"to": shadow.MULTICALL3, "data": shadow.encode_aggregate3(subcalls)},
                {"blockHash": block_hash, "requireCanonical": True},
            ],
        )
        state_id = cursor.index
        decoded_subcalls = shadow.decode_aggregate3_raw(raw_call, len(subcalls))
        rebuilt_state = shadow.parse_wsteth_multicall_state(
            block_number, decoded_subcalls, withdrawals_wei
        )

        ekubo_state = rebuilt_state["ekubo_state"]
        v4_states = rebuilt_state["v4_states"]
        exchange_rate_wad: int = rebuilt_state["exchange_rate_wad"]
        collateral_wei: int = rebuilt_state["reth_total_collateral_wei"]
        verified_minipools: list[dict[str, str]] = rebuilt_state["verified_minipools"]
        total_user_share_wei: int = rebuilt_state["total_minipool_user_share_wei"]

        rebuilt_ladder = build_wsteth_two_hop_ladder(
            ekubo_state,
            v4_states,
            plan,
            exchange_rate_wad=exchange_rate_wad,
            gas_used=our_executor_gas,
            base_fee_wei=base_fee_wei,
        )
        rebuilt_predicted = shadow.build_parent_predicted_quotes(
            ekubo_state=ekubo_state,
            v4_states=v4_states,
            exchange_rate_wad=exchange_rate_wad,
            collateral_wei=collateral_wei,
            withdrawals_count=len(withdrawals_wei),
            verified_minipools=verified_minipools,
            total_minipool_user_share_wei=total_user_share_wei,
            base_fee_wei=base_fee_wei,
            our_executor_gas=our_executor_gas,
            competitor_gas=competitor_gas,
            max_ticks_per_pool=max_ticks_per_pool,
        )

        quoted_at_ms = _strict_int(block_record.get("quoted_at_ms"), "block.quoted_at_ms")
        expected_quote_commit: dict[str, Any] = {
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
            "verified_minipools": verified_minipools,
            "total_minipool_user_share_wei": str(total_user_share_wei),
            "ekubo_pool": shadow.serialize_pool_state(ekubo_state),
            "v4_pools": [shadow.serialize_pool_state(p) for p in v4_states],
            "ladder": rebuilt_ladder,
            "parent_predicted_quotes": rebuilt_predicted,
            **_authority_flags(),
        }

        quote_file_name = f"{state_id:03d}.json"
        expected_quote_files.add(quote_file_name)
        if _read_regular_file(quotes_dir / quote_file_name, 2 * 1024 * 1024) != canonical_json(
            expected_quote_commit
        ):
            raise ValueError(f"pre-logs quote file {quote_file_name} disagrees with raw RPC bytes")

        projected_commit = {
            k: block_record.get(k) for k in expected_quote_commit if k in block_record
        }
        if canonical_json(projected_commit) != canonical_json(expected_quote_commit):
            raise ValueError(f"block {block_number} report projection disagrees with raw RPC bytes")

        if rust_two_hop_mode == "shadow":
            ladder_size_strs = frozenset(
                str(level["reth_out_wei"]) for level in rebuilt_ladder["levels"]
            )
            verified_rust_parities.append(
                _validate_rust_shadow_parity(
                    block_record.get("rust_shadow_parity"),
                    block_number=block_number,
                    ladder_size_strs=ladder_size_strs,
                    expected_rungs=len(rebuilt_ladder["levels"]),
                )
            )
        elif "rust_shadow_parity" in block_record:
            raise ValueError(
                f"block {block_number} carries rust_shadow_parity while rust_two_hop_mode=off"
            )

        # Replay eth_getLogs pinned to blockHash and verify Wave 26 publication timing interval.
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
        if _strict_int(block_record.get("logs_evidence_id"), "logs_evidence_id", low=1) != logs_id:
            raise ValueError("block logs_evidence_id disagrees with RPC evidence stream")

        state_reservation_ms = stamps[state_id - 1]
        publication_upper_bound_ms = stamps[logs_id - 1]
        if not (state_reservation_ms <= quoted_at_ms <= publication_upper_bound_ms):
            raise ValueError(
                f"block {block_number} quoted_at_ms ({quoted_at_ms}) outside "
                f"[state_reservation_ms={state_reservation_ms}, "
                f"publication_upper_bound_ms={publication_upper_bound_ms}]"
            )
        if quoted_at_ms < timestamp * 1_000:
            raise ValueError(f"block {block_number} quoted_at_ms precedes block timestamp")
        if prior_frame is not None and quoted_at_ms <= prior_frame.quoted_at_ms:
            raise ValueError(f"block {block_number} quoted_at_ms did not advance")

        if not isinstance(raw_logs, list) or not all(isinstance(item, dict) for item in raw_logs):
            raise ValueError("malformed eth_getLogs response")
        ordered_logs = sorted(
            raw_logs, key=lambda item: shadow.parse_qty(item.get("logIndex"), "log.logIndex")
        )
        decoded_burns: list[dict[str, Any]] = []
        seen_log_indices: set[int] = set()
        for entry in ordered_logs:
            burn = shadow.decode_tokens_burned_log(
                entry,
                expected_block_number=block_number,
                expected_block_hash=block_hash,
                expected_timestamp=timestamp,
                header_transactions=txs,
            )
            if burn["log_index"] in seen_log_indices:
                raise ValueError("duplicate TokensBurned logIndex")
            seen_log_indices.add(burn["log_index"])
            decoded_burns.append(burn)

        if canonical_json(block_record.get("observed_burns")) != canonical_json(decoded_burns):
            raise ValueError(f"block {block_number} observed_burns disagrees with raw eth_getLogs")

        v4_swaps_id: int | None = None
        decoded_v4_swaps: list[dict[str, Any]] = []
        if capture_natural_v4_swaps:
            raw_v4_logs = cursor.take_result(
                "eth_getLogs",
                [
                    {
                        "blockHash": block_hash,
                        "address": UNIV4_POOL_MANAGER,
                        "topics": [
                            UNIV4_SWAP_TOPIC0,
                            list(shadow.NATURAL_V4_SWAP_POOL_IDS),
                        ],
                    }
                ],
            )
            v4_swaps_id = cursor.index
            if (
                _strict_int(block_record.get("v4_swaps_evidence_id"), "v4_swaps_evidence_id", low=1)
                != v4_swaps_id
            ):
                raise ValueError("block v4_swaps_evidence_id disagrees with RPC evidence stream")
            if not isinstance(raw_v4_logs, list) or not all(
                isinstance(item, dict) for item in raw_v4_logs
            ):
                raise ValueError("malformed v4_swaps eth_getLogs response")
            ordered_v4 = sorted(
                raw_v4_logs,
                key=lambda item: shadow.parse_qty(item.get("logIndex"), "v4_swap.logIndex"),
            )
            seen_v4_indices: set[int] = set()
            natural_buys_in_block = 0
            for entry in ordered_v4:
                try:
                    swap_row = shadow.decode_natural_v4_swap_log(
                        entry,
                        expected_block_number=block_number,
                        expected_block_hash=block_hash,
                        header_transactions=txs,
                    )
                except shadow.WstethShadowFault as exc:
                    raise ValueError(str(exc)) from exc
                if swap_row["log_index"] in seen_v4_indices:
                    raise ValueError("duplicate UniV4 Swap logIndex")
                seen_v4_indices.add(swap_row["log_index"])
                decoded_v4_swaps.append(swap_row)
                if swap_row["direction"] == "wsteth_to_reth":
                    natural_buys_in_block += 1
            if canonical_json(block_record.get("observed_v4_swaps")) != canonical_json(
                decoded_v4_swaps
            ):
                raise ValueError(
                    f"block {block_number} observed_v4_swaps disagrees with raw eth_getLogs"
                )
            if (
                _strict_int(block_record.get("natural_v4_buys_count"), "natural_v4_buys_count")
                != natural_buys_in_block
            ):
                raise ValueError(
                    f"block {block_number} natural_v4_buys_count disagrees with raw eth_getLogs"
                )
        elif (
            "v4_swaps_evidence_id" in block_record
            or "observed_v4_swaps" in block_record
            or "natural_v4_buys_count" in block_record
        ):
            raise ValueError(
                f"block {block_number} carries v4_swaps fields while capture_natural_v4_swaps=False"
            )

        burns_by_tx: dict[str, list[dict[str, Any]]] = {}
        for burn in decoded_burns:
            burns_by_tx.setdefault(burn["tx_hash"], []).append(burn)

        receipts: dict[str, dict[str, Any]] = {}
        receipt_evidence_ids: dict[str, int] = {}
        attributions: dict[str, WstethTwoHopAttribution] = {}
        for tx_hash, tx_burns in burns_by_tx.items():
            raw_receipt = cursor.take_result("eth_getTransactionReceipt", [tx_hash])
            receipt_ev_id = cursor.index
            checked_receipt = shadow.validate_burn_receipt_against_logs(
                raw_receipt,
                tx_hash=tx_hash,
                expected_block_number=block_number,
                expected_block_hash=block_hash,
                expected_timestamp=timestamp,
                header_transactions=txs,
                expected_burns=tx_burns,
            )
            receipts[tx_hash] = checked_receipt
            receipt_evidence_ids[tx_hash] = receipt_ev_id
            attributions[tx_hash] = decode_wsteth_two_hop_burn_receipt(checked_receipt)

        if canonical_json(block_record.get("receipt_evidence_ids")) != canonical_json(
            receipt_evidence_ids
        ):
            raise ValueError(f"block {block_number} receipt_evidence_ids mismatch")
        expected_route_classes = {tx: attr.route_class for tx, attr in attributions.items()}
        if canonical_json(block_record.get("receipt_route_classes")) != canonical_json(
            expected_route_classes
        ):
            raise ValueError(f"block {block_number} receipt_route_classes mismatch")

        predicted_by_size = {
            int(item["reth_out_wei"], 10): item for item in rebuilt_predicted["quotes"]
        }
        v4_states_by_pool = {str(pool["pool_id"]): dict(pool) for pool in v4_states}
        frame = VerifiedBlockFrame(
            block_number=block_number,
            block_hash=block_hash,
            parent_hash=parent_hash,
            timestamp=timestamp,
            base_fee_wei=base_fee_wei,
            header_evidence_id=header_id,
            state_evidence_id=state_id,
            logs_evidence_id=logs_id,
            state_reservation_ms=state_reservation_ms,
            quoted_at_ms=quoted_at_ms,
            publication_upper_bound_ms=publication_upper_bound_ms,
            exchange_rate_wad=exchange_rate_wad,
            collateral_wei=collateral_wei,
            withdrawals_wei=withdrawals_wei,
            verified_minipools=tuple(verified_minipools),
            total_minipool_user_share_wei=total_user_share_wei,
            ladder=rebuilt_ladder,
            parent_predicted_quotes=rebuilt_predicted,
            parent_predicted_by_size=predicted_by_size,
            v4_states_by_pool=v4_states_by_pool,
            burn_logs=tuple(decoded_burns),
            receipts=receipts,
            receipt_evidence_ids=receipt_evidence_ids,
            attributions=attributions,
            v4_swaps_evidence_id=v4_swaps_id,
            v4_swaps=tuple(decoded_v4_swaps),
        )
        verified_frames.append(frame)
        prior_header = header
        prior_frame = frame

    # Verify zero unaccounted files in quotes/ and zero unconsumed RPC entries.
    actual_quote_files: set[str] = set()
    for child in quotes_dir.iterdir():
        if child.is_symlink() or not child.is_file():
            raise ValueError(f"unexpected symlink or non-file in quotes/: {child.name}")
        actual_quote_files.add(child.name)
    if actual_quote_files != expected_quote_files:
        raise ValueError("unaccounted or missing files in quotes/ directory")
    if cursor.index != len(evidence):
        raise ValueError("unaccounted trailing RPC evidence entries")
    if _strict_int(report.get("polls_made"), "polls_made", low=1) != polls_made:
        raise ValueError("polls_made disagrees with verified head polls")
    expected_route_counts: Counter[str] = Counter()
    for frame in verified_frames:
        for attr in frame.attributions.values():
            expected_route_counts[attr.route_class] += 1
    expected_summary: dict[str, Any] = {
        "blocks_observed": len(verified_frames),
        "burns_observed": sum(len(f.burn_logs) for f in verified_frames),
        "receipts_captured": sum(len(f.receipts) for f in verified_frames),
        "blocks_with_verified_minipools": sum(1 for f in verified_frames if f.verified_minipools),
        "total_verified_minipools": sum(len(f.verified_minipools) for f in verified_frames),
        "total_parent_predicted_quotes_issued": sum(
            len(f.parent_predicted_quotes["quotes"]) for f in verified_frames
        ),
        "route_class_counts": dict(sorted(expected_route_counts.items())),
    }
    if capture_natural_v4_swaps:
        expected_v4_buys_by_pool: Counter[str] = Counter()
        for frame in verified_frames:
            for swap in frame.v4_swaps:
                if swap["direction"] == "wsteth_to_reth":
                    expected_v4_buys_by_pool[str(swap["pool_id"])] += 1
        expected_summary["v4_swaps_observed"] = sum(len(f.v4_swaps) for f in verified_frames)
        expected_summary["natural_v4_buys_observed"] = sum(expected_v4_buys_by_pool.values())
        expected_summary["natural_v4_buys_by_pool"] = {
            pid: expected_v4_buys_by_pool[pid] for pid in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS
        }
    verified_rust_shadow_summary: dict[str, Any] | None = None
    if rust_two_hop_mode == "shadow":
        verified_rust_shadow_summary = _summarize_verified_rust_shadow(verified_rust_parities)
        expected_summary["rust_two_hop_shadow"] = verified_rust_shadow_summary
    if canonical_json(report.get("summary")) != canonical_json(expected_summary):
        raise ValueError("shadow_report summary disagrees with independently rebuilt RPC frames")

    # Compute parent-child publication timing census + child fill evaluation.
    timely_pairs = 0
    late_pairs = 0
    unconfirmed_pairs = 0
    for idx in range(1, len(verified_frames)):
        parent_f = verified_frames[idx - 1]
        child_f = verified_frames[idx]
        pub = _publication_status(
            parent_f.quoted_at_ms,
            parent_f.publication_upper_bound_ms,
            child_f.timestamp,
        )
        if pub is None:
            timely_pairs += 1
        elif pub == "late_quote":
            late_pairs += 1
        else:
            unconfirmed_pairs += 1

    all_attributions: list[WstethTwoHopAttribution] = []
    two_hop_comparisons: list[dict[str, Any]] = []
    non_two_hop_burns: list[dict[str, Any]] = []
    parent_pred_hits: list[dict[str, Any]] = []
    static_ladder_hits: list[dict[str, Any]] = []
    curve_diag_pairs: list[dict[str, Any]] = []
    combined_preissued_hits: list[dict[str, Any]] = []
    two_hop_blockers: Counter[str] = Counter()

    winner_gas_vals: list[int] = []
    gas_saved_vals: list[int] = []
    total_savings_base_wei = 0
    total_savings_eff_wei = 0

    for idx, frame in enumerate(verified_frames):
        parent_opt = verified_frames[idx - 1] if idx > 0 else None
        for tx_hash, attr in frame.attributions.items():
            all_attributions.append(attr)
            if attr.route_class != ROUTE_CLASS_WSTETH_TWO_HOP:
                non_two_hop_burns.append(
                    {
                        "tx_hash": tx_hash,
                        "block_number": frame.block_number,
                        "block_hash": frame.block_hash,
                        "receipt_evidence_id": frame.receipt_evidence_ids[tx_hash],
                        "route_class": attr.route_class,
                        "route_detail": attr.route_detail,
                        "conservation_verified": attr.conservation_verified,
                        "conservation_error": attr.conservation_error,
                        "reth_burned_wei": (
                            None if attr.reth_burned_wei is None else str(attr.reth_burned_wei)
                        ),
                        "counts_toward_two_hop_threshold": False,
                        **_authority_flags(),
                    }
                )
                continue

            row, pred_hit, static_hit, curve_pair = _evaluate_two_hop_fill(
                attribution=attr,
                child_frame=frame,
                parent_frame=parent_opt,
                expected_plan_sha256=expected_plan_sha256,
                our_executor_gas=our_executor_gas,
                receipt_digests=cursor.digest_pair(frame.receipt_evidence_ids[tx_hash]),
            )
            two_hop_comparisons.append(row)

            edge = row["competitive_gas_edge"]
            winner_gas_vals.append(int(edge["winner_gas_used"]))
            gas_saved_vals.append(int(edge["gas_saved_vs_winner"]))
            total_savings_base_wei += int(edge["implied_gas_savings_wei_at_base_fee"], 10)
            total_savings_eff_wei += int(edge["implied_gas_savings_wei_at_effective_gas_price"], 10)

            if pred_hit is not None:
                parent_pred_hits.append(pred_hit)
            if static_hit is not None:
                static_ladder_hits.append(static_hit)
            if curve_pair is not None:
                curve_diag_pairs.append(curve_pair)

            if pred_hit is not None:
                combined_preissued_hits.append(pred_hit)
            elif static_hit is not None:
                combined_preissued_hits.append(static_hit)
            else:
                two_hop_blockers[str(row["status"])] += 1

    parent_pred_summary = _summarize_tier(parent_pred_hits, counts_toward_two_hop_threshold=True)
    static_ladder_summary = _summarize_tier(
        static_ladder_hits, counts_toward_two_hop_threshold=True
    )
    curve_diag_summary = _summarize_tier(curve_diag_pairs, counts_toward_two_hop_threshold=False)
    combined_tier = _summarize_tier(combined_preissued_hits, counts_toward_two_hop_threshold=True)

    if combined_tier["within_threshold"] is False:
        combined_status = "outside_threshold"
        combined_within: bool | None = False
    elif combined_tier["count"] == 0 or bool(two_hop_blockers):
        combined_status = "insufficient_evidence"
        combined_within = None
    else:
        combined_status = "within_threshold"
        combined_within = True

    timely_two_hop_count = sum(
        1
        for row in two_hop_comparisons
        if row["status"] not in ("missing_parent_capture", "late_quote", "publication_unconfirmed")
    )

    two_hop_validation: dict[str, Any] = {
        "threshold_bps": THRESHOLD_BPS,
        "total_two_hop_fills": len(two_hop_comparisons),
        "timely_two_hop_fills": timely_two_hop_count,
        "parent_predicted_exact_hits": parent_pred_summary,
        "static_ladder_exact_hits": static_ladder_summary,
        "curve_diagnostic_pairs": curve_diag_summary,
        "combined_preissued_exact_hits": {
            **combined_tier,
            "status": combined_status,
            "within_threshold": combined_within,
            "blockers": dict(sorted(two_hop_blockers.items())),
        },
        "competitive_gas_edge": {
            "our_executor_gas": our_executor_gas,
            "competitor_benchmark_gas": competitor_gas,
            "two_hop_fills_evaluated": len(winner_gas_vals),
            "fills_beating_winner_gas": sum(1 for saved in gas_saved_vals if saved > 0),
            "winner_gas_used": integer_stats(winner_gas_vals),
            "gas_saved_vs_winner": integer_stats(gas_saved_vals),
            "total_implied_gas_savings_wei_at_base_fee": str(total_savings_base_wei),
            "total_implied_gas_savings_wei_at_effective_gas_price": str(total_savings_eff_wei),
        },
        "comparisons": two_hop_comparisons,
        **_authority_flags(),
    }

    route_summary = summarize_wsteth_hop_attributions(all_attributions)
    output_body: dict[str, Any] = {
        "schema": REPLAY_REPORT_SCHEMA,
        "chain_id": shadow.CHAIN_ID,
        "requests_used": 0,
        "expected_plan_sha256": expected_plan_sha256,
        "plan_pin_matched": True,
        "shadow_report_sha256": report["report_sha256"],
        "shadow_file_sha256": sha256_hex(raw_report),
        "shadow_source_sha256": sha256_hex(source_url.encode()),
        "ledger_tail_sha256": ledger_tail_sha256,
        "first_reservation_ms": stamps[0],
        "last_reservation_ms": stamps[-1],
        "capture_requests": len(evidence),
        "from_block": verified_frames[0].block_number,
        "to_block": verified_frames[-1].block_number,
        "blocks_verified": len(verified_frames),
        "parent_child_pairs": max(0, len(verified_frames) - 1),
        "timely_publication_confirmed_pairs": timely_pairs,
        "late_quote_pairs": late_pairs,
        "publication_unconfirmed_pairs": unconfirmed_pairs,
        "two_hop_validation": two_hop_validation,
        "non_two_hop_burns": non_two_hop_burns,
        "route_attribution_summary": route_summary,
        **_authority_flags(),
    }
    if capture_natural_v4_swaps:
        output_body["natural_v4_swap_validation"] = _evaluate_natural_v4_swaps(
            verified_frames=verified_frames,
            cursor=cursor,
            max_ticks_per_pool=max_ticks_per_pool,
        )
    if verified_rust_shadow_summary is not None:
        output_body["rust_two_hop_shadow"] = verified_rust_shadow_summary
    if confirmations > 0:
        output_body["confirmations"] = confirmations
    return {**output_body, "report_sha256": sha256_hex(canonical_json(output_body))}


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline zero-RPC replay & 3-leg verifier for ETH -> wstETH -> rETH forward captures."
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
        help="Externally pinned 64-hex SHA-256 of wsteth_two_hop_plan.json",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="New output JSON path (refuses symlinks and existing files)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        result = replay_wsteth_forward(args.shadow, args.expected_plan_sha256)
        shadow.write_json_exclusive(args.out, result)
    except (
        sqlite3.Error,
        FileExistsError,
        FileNotFoundError,
        OSError,
        TypeError,
        ValueError,
    ) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    val = result["two_hop_validation"]
    combined = val["combined_preissued_exact_hits"]
    stdout_summary: dict[str, Any] = {
        "report_sha256": result["report_sha256"],
        "requests_used": 0,
        "blocks_verified": result["blocks_verified"],
        "timely_publication_confirmed_pairs": result["timely_publication_confirmed_pairs"],
        "total_two_hop_fills": val["total_two_hop_fills"],
        "parent_predicted_exact_hits": val["parent_predicted_exact_hits"]["count"],
        "static_ladder_exact_hits": val["static_ladder_exact_hits"]["count"],
        "curve_diagnostic_pairs": val["curve_diagnostic_pairs"]["count"],
        "status": combined["status"],
        "within_threshold": combined["within_threshold"],
        **_authority_flags(),
    }
    if "natural_v4_swap_validation" in result:
        nat = result["natural_v4_swap_validation"]
        stdout_summary["natural_v4_buys"] = nat["total_natural_buys"]
        stdout_summary["natural_v4_timely_paired_buys"] = nat["timely_paired_buys"]
    if "rust_two_hop_shadow" in result:
        rsh = result["rust_two_hop_shadow"]
        stdout_summary["rust_all_zero_wei_matched"] = rsh["all_zero_wei_matched"]
        stdout_summary["rust_total_mismatches"] = rsh["total_mismatches"]
    if "confirmations" in result:
        stdout_summary["confirmations"] = result["confirmations"]
    print(json.dumps(stdout_summary, sort_keys=True, separators=(",", ":")))
    rust_ok = (
        "rust_two_hop_shadow" not in result
        or result["rust_two_hop_shadow"]["all_zero_wei_matched"] is True
    )
    return 0 if (combined["within_threshold"] is True and rust_ok) else 3


if __name__ == "__main__":
    raise SystemExit(main())
