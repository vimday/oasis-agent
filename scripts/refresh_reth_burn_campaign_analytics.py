#!/usr/bin/env python3
"""Offline 7-day rETH burn campaign analytics refresher and Phase 1 Go/No-Go gate tracker.

Strictly offline (zero RPC, zero network, zero private keys, zero signing):
1. Merges an optional retained base ``oasis.reth-burn-panel.v1`` panel with every completed
   (``ok``) run of a forward campaign directory via ``scripts.merge_reth_burn_panels.run_merge``,
   preserving 100% raw evidence SHA-256 verification and fail-closed zero-gap checks.
2. Runs full integer competition analytics (``oasis.reth-burn-competition.v1``).
3. Fits the empirical win-probability model (and optional ``debug_traceTransaction`` bribe model)
   and evaluates two EV decision grids:
   - ``40 bps`` tight-peg stress test (static bribe share, calibrated/override gas),
   - ``136 bps`` empirical realized Ekubo spread (empirical bribe traces when supplied, calibrated
     or mainnet-fork exact ``201,968`` vs Ekubo fastest 1d ``227,000`` gas).
4. Computes a run-over-run Per-Slice Drift Table in ascending block order across every input slice.
5. Replays the forward TokensBurned log ranges and verifies retained trace bytes. Only
   matched forward event times count toward the seven-day lower bound. The hash-sealed
   dashboard evaluates collection progress only and never promotes a strategy.

Output always carries ``execution_eligible: false`` and ``release_permitted: false``.
"""

import argparse
import contextlib
import json
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any, Final

from oasis_agent.fastpath.burn_bribe_model import (
    MAX_TRACES_BYTES,
    BribeModel,
    BribeQuantile,
    BribeTraceDataset,
    fit_bribe_model,
    load_bribe_traces,
)
from oasis_agent.fastpath.burn_competition import (
    BASE_FEE_BAND_LABELS,
    BPS_SCALE,
    MAX_PANEL_BYTES,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    BurnerClass,
    BurnPanel,
    calibrate_gas_profile_from_panel,
    classify_receipt,
    integer_stats,
    load_burn_panel,
)
from oasis_agent.fastpath.burn_win_model import (
    BRIBE_SOURCE_EMPIRICAL,
    BRIBE_SOURCE_STATIC,
    BurnWinModel,
    decide_with_win_model,
    ev_decision_to_dict,
    fit_win_model,
    win_model_table,
)
from oasis_agent.fastpath.inventory_regime import (
    ExecutionMode,
    GasProfile,
    InventoryRiskPolicy,
    InventoryState,
    RethBurnOpportunity,
    calibrated_reth_gas_profile,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.analyze_reth_burn_panel import build_competition_output
from scripts.apply_reth_burn_win_model import (
    COMPETITOR_ETH_WEI,
    COMPETITOR_RETH_WEI,
    DEFAULT_BASE_FEES_GWEI,
    DEFAULT_MAX_INVENTORY_ETH_WEI,
    DEFAULT_PROTOCOL_RATE_WAD,
    DEFAULT_SIZES_RETH,
    WIN_MODEL_SCHEMA,
    parse_decimal_units,
)
from scripts.collect_reth_burn_bribe_traces import (
    TRACE_CONFIG,
    CollectorFault,
    build_trace_row,
    parse_block_header,
    parse_fetched_receipt,
    select_trace_receipts,
    walk_call_tree,
)
from scripts.collect_reth_burn_panel import MAX_RESPONSE_BYTES, decode_tokens_burned_log
from scripts.merge_reth_burn_panels import (
    CAMPAIGN_STATE_NAME,
    CAMPAIGN_STATE_SCHEMA,
    MANIFEST_NAME,
    MergeRefused,
    run_merge,
)

DASHBOARD_SCHEMA: Final[str] = "oasis.reth-burn-campaign-dashboard.v1"
DASHBOARD_NAME: Final[str] = "dashboard.json"
MERGED_PANEL_NAME: Final[str] = "panel.json"
COMPETITION_NAME: Final[str] = "competition.json"
WIN_MODEL_40BPS_NAME: Final[str] = "win_model_40bps.json"
WIN_MODEL_136BPS_NAME: Final[str] = "win_model_136bps.json"

DEFAULT_INVENTORY_GAS: Final[int] = 201_968
DEFAULT_ATOMIC_GAS: Final[int] = 227_000
DEFAULT_MINIPOOL_COUNT: Final[int] = 1
DEFAULT_ETH_PRICE_USD: Final[str] = "3000"
DEFAULT_BRIBE_QUANTILE: Final[str] = "p50"

TIGHT_PEG_SPREAD_BPS: Final[int] = 40
TIGHT_PEG_MAX_BASIS_STRESS_BPS: Final[int] = 50
EMPIRICAL_EKUBO_SPREAD_BPS: Final[int] = 136
EMPIRICAL_EKUBO_MAX_BASIS_STRESS_BPS: Final[int] = 200

HIGH_BASE_FEE_THRESHOLD_WEI: Final[int] = 200_000_000  # 0.2 Gwei
TARGET_BURNS: Final[int] = 1_500
TARGET_HIGH_BASE_FEE_TRACES: Final[int] = 30
TARGET_HIGH_BASE_FEE_INVENTORY_TRACES: Final[int] = 10
DEFAULT_CAMPAIGN_MAX_RUNS: Final[int] = 84
TARGET_FORWARD_SECONDS: Final[int] = 7 * 24 * 60 * 60

_MAX_RUNS_DETAIL_RE: Final[re.Pattern[str]] = re.compile(r"^max runs ([1-9][0-9]*) reached$")
_OUTPUT_FILENAMES: Final[tuple[str, ...]] = (
    MERGED_PANEL_NAME,
    MANIFEST_NAME,
    COMPETITION_NAME,
    WIN_MODEL_40BPS_NAME,
    WIN_MODEL_136BPS_NAME,
    DASHBOARD_NAME,
)


class RefreshRefused(ValueError):
    """Fail-closed refusal before or during offline campaign analytics refresh."""


# --------------------------------------------------------------------------- strict JSON & I/O


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise RefreshRefused(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_non_integer_number(token: str) -> object:
    raise RefreshRefused(f"non-integer JSON number or constant {token!r}; integers only")


def _strict_load_json(raw: bytes, label: str) -> Any:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RefreshRefused(f"{label}: invalid UTF-8: {exc}") from exc
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_integer_number,
            parse_float=_reject_non_integer_number,
        )
    except json.JSONDecodeError as exc:
        raise RefreshRefused(f"{label}: malformed JSON: {exc}") from exc


def _assert_no_floats(value: object, path: str = "root") -> None:
    if isinstance(value, float):
        raise RefreshRefused(f"{path} contains float value; pure integer outputs only")
    if isinstance(value, Mapping):
        for key, item in value.items():
            _assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{index}]")


def _require_strict_int(
    value: object, name: str, *, min_value: int = 0, positive: bool = False
) -> int:
    if type(value) is not int:
        raise RefreshRefused(f"{name} must be a strict integer, got {type(value).__name__}")
    floor = max(1, min_value) if positive else min_value
    if value < floor:
        raise RefreshRefused(f"{name} must be >= {floor}, got {value}")
    return value


def _progress_bps(current: int, target: int) -> int:
    _require_strict_int(current, "current")
    _require_strict_int(target, "target", positive=True)
    return min(BPS_SCALE, (current * BPS_SCALE) // target)


def compute_dashboard_sha256(raw: Mapping[str, Any]) -> str:
    """Return sha256 over canonical JSON of every dashboard key except ``dashboard_sha256``."""
    body = {key: value for key, value in raw.items() if key != "dashboard_sha256"}
    return sha256_hex(canonical_json(body))


def _write_atomic_new(path: Path, payload: bytes) -> None:
    """Atomically write and fsync a new file; fail closed if destination already exists."""
    if path.is_symlink() or path.exists():
        raise FileExistsError(f"refusing to overwrite existing output: {path}")
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(tmp_path, path)
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink()


def _validate_out_dir(out_dir: Path) -> None:
    if out_dir.is_symlink():
        raise RefreshRefused(f"refusing symlink output directory: {out_dir}")
    if out_dir.exists() and not out_dir.is_dir():
        raise RefreshRefused(f"output path exists and is not a directory: {out_dir}")
    for filename in _OUTPUT_FILENAMES:
        target = out_dir / filename
        if target.is_symlink() or target.exists():
            raise FileExistsError(f"refusing to overwrite existing output: {target}")


# --------------------------------------------------------------------------- campaign state


def _load_campaign_state(campaign_dir: Path) -> dict[str, Any]:
    if campaign_dir.is_symlink():
        raise RefreshRefused(f"refusing symlink campaign directory: {campaign_dir}")
    if not campaign_dir.is_dir():
        raise RefreshRefused(f"campaign directory not found: {campaign_dir}")
    state_path = campaign_dir / CAMPAIGN_STATE_NAME
    if state_path.is_symlink():
        raise RefreshRefused(f"refusing symlink campaign state: {state_path}")
    if not state_path.is_file():
        raise RefreshRefused(f"campaign state not found: {state_path}")
    raw = state_path.read_bytes()
    if len(raw) > MAX_PANEL_BYTES:
        raise RefreshRefused("campaign state exceeds bounded byte limit")
    parsed = _strict_load_json(raw, str(state_path))
    if not isinstance(parsed, dict):
        raise RefreshRefused("campaign state root must be an object")
    if parsed.get("schema") != CAMPAIGN_STATE_SCHEMA:
        raise RefreshRefused(
            f"campaign state schema mismatch: expected {CAMPAIGN_STATE_SCHEMA!r}, "
            f"got {parsed.get('schema')!r}"
        )
    if parsed.get("execution_eligible") is not False:
        raise RefreshRefused("campaign state execution_eligible must be false")
    if parsed.get("release_permitted") is not False:
        raise RefreshRefused("campaign state release_permitted must be false")
    runs = parsed.get("runs")
    if not isinstance(runs, list):
        raise RefreshRefused("campaign state runs must be a list")
    for idx, entry in enumerate(runs):
        if not isinstance(entry, dict):
            raise RefreshRefused(f"campaign state runs[{idx}] must be an object")
        if entry.get("status") == "ok":
            rel = entry.get("dir")
            digest = entry.get("panel_sha256")
            if not isinstance(rel, str) or not rel or not isinstance(digest, str):
                raise RefreshRefused(f"campaign state runs[{idx}] missing dir or panel_sha256")
            rel_path = Path(rel)
            run_dir = campaign_dir / rel_path
            if (
                rel_path.is_absolute()
                or ".." in rel_path.parts
                or run_dir.is_symlink()
                or not run_dir.resolve().is_relative_to(campaign_dir.resolve())
            ):
                raise RefreshRefused(f"campaign run dir escapes campaign directory: {rel!r}")
    _require_strict_int(parsed.get("cumulative_requests"), "campaign_state.cumulative_requests")
    _require_strict_int(
        parsed.get("campaign_max_requests"),
        "campaign_state.campaign_max_requests",
        positive=True,
    )
    if "runs_done" in parsed and parsed["runs_done"] is not None:
        _require_strict_int(parsed["runs_done"], "campaign_state.runs_done")
    if "campaign_reserved" in parsed and parsed["campaign_reserved"] is not None:
        _require_strict_int(parsed["campaign_reserved"], "campaign_state.campaign_reserved")
    if "max_runs" in parsed and parsed["max_runs"] is not None:
        _require_strict_int(parsed["max_runs"], "campaign_state.max_runs", positive=True)
    status = parsed.get("status")
    if not isinstance(status, str) or not status:
        raise RefreshRefused("campaign_state.status must be a non-empty string")
    return parsed


def _resolve_max_runs(
    state: Mapping[str, Any], *, max_runs_override: int | None
) -> tuple[int, str]:
    raw_state_max = state.get("max_runs")
    if raw_state_max is not None:
        return (
            _require_strict_int(raw_state_max, "campaign_state.max_runs", positive=True),
            "campaign_state",
        )
    detail = state.get("detail")
    if state.get("status") == "completed" and isinstance(detail, str):
        match = _MAX_RUNS_DETAIL_RE.fullmatch(detail.strip())
        if match is not None:
            return int(match.group(1)), "campaign_state_detail"
    if max_runs_override is not None:
        return _require_strict_int(max_runs_override, "max_runs", positive=True), "cli_override"
    return DEFAULT_CAMPAIGN_MAX_RUNS, "default_7d_84"


def _collect_slice_sources(
    campaign_dir: Path,
    state: Mapping[str, Any],
    base_panel: Path | None,
) -> list[tuple[str, str, Path, str | None]]:
    """Return ``(slice_label, slice_kind, panel_path, expected_panel_sha256)`` for all inputs."""
    slices: list[tuple[str, str, Path, str | None]] = []
    if base_panel is not None:
        if base_panel.is_symlink():
            raise RefreshRefused(f"refusing symlink base panel: {base_panel}")
        if not base_panel.is_file():
            raise RefreshRefused(f"base panel not found: {base_panel}")
        slices.append(("base_panel", "base_panel", base_panel, None))
    for run in state["runs"]:
        if run.get("status") != "ok":
            continue
        rel_dir = Path(run["dir"])
        label = rel_dir.name or str(run["dir"])
        slices.append(
            (label, "campaign_run", campaign_dir / rel_dir / "panel.json", run["panel_sha256"])
        )
    if not any(kind == "campaign_run" for _, kind, _, _ in slices):
        raise RefreshRefused("campaign has no completed ok runs")
    return slices


# --------------------------------------------------------------------------- win-model grids


def _parse_decimal_list(text: str, decimals: int, name: str) -> list[int]:
    items = [item for item in text.split(",") if item.strip()]
    if not items:
        raise RefreshRefused(f"{name} must list at least one value")
    return [parse_decimal_units(item, decimals, name) for item in items]


def _resolve_gas_profile(
    panel: BurnPanel,
    *,
    minipool_count: int,
    inventory_gas: int,
    atomic_gas: int,
) -> tuple[GasProfile, str, str]:
    calibrated = calibrate_gas_profile_from_panel(panel, minipool_count)
    base_profile = calibrated or calibrated_reth_gas_profile(minipool_count)
    base_source = "panel_receipts" if calibrated else "forensic_default"
    gas_profile = GasProfile(
        atomic_gas=atomic_gas,
        inventory_gas=inventory_gas,
        replenish_swap_gas=base_profile.replenish_swap_gas,
        dust_sentinel_saved_gas=base_profile.dust_sentinel_saved_gas,
    )
    return gas_profile, f"{base_source}+override", base_source


def _build_win_model_grid(
    panel: BurnPanel,
    win_model: BurnWinModel,
    *,
    spread_bps: int,
    max_basis_stress_bps: int,
    gas_profile: GasProfile,
    gas_profile_source: str,
    gas_profile_base_source: str,
    bribe_model: BribeModel | None,
    bribe_quantile: BribeQuantile,
    minipool_count: int = DEFAULT_MINIPOOL_COUNT,
    protocol_rate_wad: int = DEFAULT_PROTOCOL_RATE_WAD,
    eth_price_usd: str = DEFAULT_ETH_PRICE_USD,
    base_fees_gwei: str = DEFAULT_BASE_FEES_GWEI,
    sizes_reth: str = DEFAULT_SIZES_RETH,
) -> dict[str, Any]:
    """Evaluate a complete ``oasis.reth-burn-win-model.v1`` grid using existing fastpath models."""
    base_fees = _parse_decimal_list(base_fees_gwei, 9, "base_fees_gwei")
    sizes = _parse_decimal_list(sizes_reth, 18, "sizes_reth")
    eth_price_micros = parse_decimal_units(eth_price_usd, 6, "eth_price_usd")
    dex_rate = protocol_rate_wad * (BPS_SCALE - spread_bps) // BPS_SCALE
    policy = InventoryRiskPolicy(
        max_inventory_eth_wei=DEFAULT_MAX_INVENTORY_ETH_WEI,
        max_basis_stress_bps=max_basis_stress_bps,
    )
    state = InventoryState(reth_balance_wei=COMPETITOR_RETH_WEI, eth_balance_wei=COMPETITOR_ETH_WEI)

    decisions: list[dict[str, Any]] = []
    for size_wei in sizes:
        for base_fee_wei in base_fees:
            opp = RethBurnOpportunity(
                chain_id=panel.chain_id,
                block_number=panel.to_block,
                base_fee_wei=base_fee_wei,
                minipool_count=minipool_count,
                reth_burn_amount_wei=size_wei,
                protocol_exchange_rate_wad=protocol_rate_wad,
                secondary_dex_rate_wad=dex_rate,
                eth_price_usd_micros=eth_price_micros,
            )
            decision = decide_with_win_model(
                opp,
                state,
                policy,
                win_model,
                gas_profile=gas_profile,
                revert_cost_wei=0,
                bribe_model=bribe_model,
                bribe_quantile=bribe_quantile,
            )
            decisions.append(
                {"size_reth_wei": str(size_wei), "base_fee_wei": str(base_fee_wei)}
                | ev_decision_to_dict(decision)
            )

    inputs: dict[str, Any] = {
        "protocol_rate_wad": str(protocol_rate_wad),
        "dex_rate_wad": str(dex_rate),
        "spread_bps": spread_bps,
        "max_basis_stress_bps": max_basis_stress_bps,
        "minipool_count": minipool_count,
        "gas_profile_source": gas_profile_source,
        "gas_profile_base_source": gas_profile_base_source,
        "atomic_gas": gas_profile.atomic_gas,
        "inventory_gas": gas_profile.inventory_gas,
        "inventory_gas_override": gas_profile.inventory_gas,
        "atomic_gas_override": gas_profile.atomic_gas,
        "eth_price_usd_micros": eth_price_micros,
        "revert_cost_wei": "0",
        "max_inventory_eth_wei": str(policy.max_inventory_eth_wei),
        "inventory_reth_wei": str(state.reth_balance_wei),
        "inventory_eth_wei": str(state.eth_balance_wei),
        "use_lower_bound": True,
        "bribe_source": BRIBE_SOURCE_EMPIRICAL if bribe_model is not None else BRIBE_SOURCE_STATIC,
    }
    if bribe_model is not None:
        inputs["bribe_trace_sha256"] = bribe_model.trace_sha256
        inputs["bribe_quantile"] = bribe_quantile.value
        inputs["bribe_traces_used"] = bribe_model.traces_used

    body: dict[str, Any] = {
        "schema": WIN_MODEL_SCHEMA,
        "panel_sha256": panel.panel_sha256,
        "model": {
            "prior_wins_ppm": win_model.prior_wins_ppm,
            "prior_strength": win_model.prior_strength,
            "min_trials": win_model.min_trials,
            "burns_used": win_model.burns_used,
            "burns_missing_base_fee": win_model.burns_missing_base_fee,
            "bounds_method": "wilson_95_outward_rounded",
        },
        "inputs": inputs,
        "table": win_model_table(win_model),
        "decisions": decisions,
        "execution_eligible": False,
        "release_permitted": False,
    }
    body["report_sha256"] = sha256_hex(canonical_json(body))
    return body


def _summarize_win_grid(filename: str, doc: Mapping[str, Any]) -> dict[str, Any]:
    decisions: list[dict[str, Any]] = doc["decisions"]
    inputs: Mapping[str, Any] = doc["inputs"]
    mode_counter: Counter[str] = Counter(row["mode"] for row in decisions)
    mode_counts = {mode.value: mode_counter[mode.value] for mode in ExecutionMode}

    admitted = [row for row in decisions if row["mode"] != ExecutionMode.REJECT.value]
    high_fee_inv = sum(
        1
        for row in decisions
        if int(row["base_fee_wei"]) >= HIGH_BASE_FEE_THRESHOLD_WEI
        and row["mode"] == ExecutionMode.LIGHT_INVENTORY.value
    )
    inv_evs = [int(row["inventory_ev_wei"]) for row in decisions]
    atm_evs = [int(row["atomic_ev_wei"]) for row in decisions]

    best_cell: dict[str, Any] | None = None
    if admitted:
        best = max(
            admitted,
            key=lambda row: (
                int(row["inventory_ev_wei"])
                if row["mode"] != ExecutionMode.PURE_ATOMIC.value
                else int(row["atomic_ev_wei"]),
                int(row["expected_net_profit_wei"]),
            ),
        )
        best_cell = {
            "size_reth_wei": best["size_reth_wei"],
            "base_fee_wei": best["base_fee_wei"],
            "mode": best["mode"],
            "inventory_ev_wei": best["inventory_ev_wei"],
            "atomic_ev_wei": best["atomic_ev_wei"],
            "expected_net_profit_wei": best["expected_net_profit_wei"],
            "recommended_bribe_wei": best["recommended_bribe_wei"],
        }

    return {
        "artifact": filename,
        "report_sha256": doc["report_sha256"],
        "spread_bps": inputs["spread_bps"],
        "max_basis_stress_bps": inputs["max_basis_stress_bps"],
        "bribe_source": inputs["bribe_source"],
        "bribe_quantile": inputs.get("bribe_quantile"),
        "gas_profile_source": inputs["gas_profile_source"],
        "inventory_gas": inputs["inventory_gas"],
        "atomic_gas": inputs["atomic_gas"],
        "gas_delta": inputs["atomic_gas"] - inputs["inventory_gas"],
        "total_grid_cells": len(decisions),
        "admitted_cells": len(admitted),
        "rejected_cells": mode_counts[ExecutionMode.REJECT.value],
        "high_base_fee_light_inventory_cells": high_fee_inv,
        "mode_counts": mode_counts,
        "best_inventory_ev_wei": str(max(inv_evs)) if inv_evs else None,
        "best_atomic_ev_wei": str(max(atm_evs)) if atm_evs else None,
        "best_admitted_cell": best_cell,
    }


# --------------------------------------------------------------------------- per-slice drift


def _slice_metrics(panel: BurnPanel) -> dict[str, Any]:
    burns = len(panel.burns)
    tracked_wins = sum(1 for burn in panel.burns if burn.burner == panel.tracked_burner)
    tracked_share_bps = (tracked_wins * BPS_SCALE) // burns if burns > 0 else None

    known_fees = [burn.base_fee_wei for burn in panel.burns if burn.base_fee_wei is not None]
    high_burns_list = [
        burn
        for burn in panel.burns
        if burn.base_fee_wei is not None and burn.base_fee_wei >= HIGH_BASE_FEE_THRESHOLD_WEI
    ]
    high_burns = len(high_burns_list)
    high_tracked_wins = sum(1 for burn in high_burns_list if burn.burner == panel.tracked_burner)
    high_tracked_share_bps = (
        (high_tracked_wins * BPS_SCALE) // high_burns if high_burns > 0 else None
    )
    fee_stats = integer_stats(known_fees, as_decimal_str=True)
    return {
        "burns": burns,
        "burns_missing_base_fee": burns - len(known_fees),
        "receipts": len(panel.receipts),
        "tracked_burner_wins": tracked_wins,
        "tracked_burner_share_bps": tracked_share_bps,
        "high_base_fee_burns": high_burns,
        "high_base_fee_tracked_wins": high_tracked_wins,
        "high_base_fee_tracked_share_bps": high_tracked_share_bps,
        "median_base_fee_wei": fee_stats["median"],
    }


def _build_per_slice_drift(
    loaded_slices: Sequence[tuple[str, str, BurnPanel]],
    merged_panel: BurnPanel,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    ordered = sorted(loaded_slices, key=lambda item: (item[2].from_block, item[2].to_block))
    rows: list[dict[str, Any]] = []
    prev_share: int | None = None
    prev_high_share: int | None = None
    prev_median_fee: int | None = None

    for label, kind, panel in ordered:
        metrics = _slice_metrics(panel)
        cur_share: int | None = metrics["tracked_burner_share_bps"]
        cur_high_share: int | None = metrics["high_base_fee_tracked_share_bps"]
        cur_median_str: str | None = metrics["median_base_fee_wei"]
        cur_median_int = None if cur_median_str is None else int(cur_median_str)

        delta_share = (
            cur_share - prev_share if cur_share is not None and prev_share is not None else None
        )
        delta_high_share = (
            cur_high_share - prev_high_share
            if cur_high_share is not None and prev_high_share is not None
            else None
        )
        delta_median_wei = (
            str(cur_median_int - prev_median_fee)
            if cur_median_int is not None and prev_median_fee is not None
            else None
        )

        rows.append(
            {
                "slice_label": label,
                "slice_kind": kind,
                "panel_sha256": panel.panel_sha256,
                "from_block": panel.from_block,
                "to_block": panel.to_block,
                "block_span": panel.to_block - panel.from_block + 1,
                "burns": metrics["burns"],
                "burns_missing_base_fee": metrics["burns_missing_base_fee"],
                "receipts": metrics["receipts"],
                "tracked_burner_wins": metrics["tracked_burner_wins"],
                "tracked_burner_share_bps": cur_share,
                "delta_tracked_burner_share_bps": delta_share,
                "high_base_fee_burns": metrics["high_base_fee_burns"],
                "high_base_fee_tracked_wins": metrics["high_base_fee_tracked_wins"],
                "high_base_fee_tracked_share_bps": cur_high_share,
                "delta_high_base_fee_tracked_share_bps": delta_high_share,
                "median_base_fee_wei": cur_median_str,
                "delta_median_base_fee_wei": delta_median_wei,
            }
        )
        prev_share = cur_share
        prev_high_share = cur_high_share
        prev_median_fee = cur_median_int

    merged_metrics = _slice_metrics(merged_panel)
    shares = [
        row["tracked_burner_share_bps"]
        for row in rows
        if row["tracked_burner_share_bps"] is not None
    ]
    high_shares = [
        row["high_base_fee_tracked_share_bps"]
        for row in rows
        if row["high_base_fee_tracked_share_bps"] is not None
    ]
    medians = [
        int(row["median_base_fee_wei"]) for row in rows if row["median_base_fee_wei"] is not None
    ]

    first, last = rows[0], rows[-1]
    first_share, last_share = first["tracked_burner_share_bps"], last["tracked_burner_share_bps"]
    first_high = first["high_base_fee_tracked_share_bps"]
    last_high = last["high_base_fee_tracked_share_bps"]
    first_med = None if first["median_base_fee_wei"] is None else int(first["median_base_fee_wei"])
    last_med = None if last["median_base_fee_wei"] is None else int(last["median_base_fee_wei"])

    summary = {
        "slices": len(rows),
        "baseline_slice_label": first["slice_label"],
        "latest_slice_label": last["slice_label"],
        "tracked_burner_share_bps_min": min(shares) if shares else None,
        "tracked_burner_share_bps_max": max(shares) if shares else None,
        "tracked_burner_share_bps_latest_minus_baseline": (
            last_share - first_share if first_share is not None and last_share is not None else None
        ),
        "high_base_fee_tracked_share_bps_min": min(high_shares) if high_shares else None,
        "high_base_fee_tracked_share_bps_max": max(high_shares) if high_shares else None,
        "high_base_fee_tracked_share_bps_latest_minus_baseline": (
            last_high - first_high if first_high is not None and last_high is not None else None
        ),
        "median_base_fee_wei_min": str(min(medians)) if medians else None,
        "median_base_fee_wei_max": str(max(medians)) if medians else None,
        "median_base_fee_wei_latest_minus_baseline": (
            str(last_med - first_med) if first_med is not None and last_med is not None else None
        ),
        "merged_tracked_burner_share_bps": merged_metrics["tracked_burner_share_bps"],
        "merged_high_base_fee_burns": merged_metrics["high_base_fee_burns"],
        "merged_high_base_fee_tracked_wins": merged_metrics["high_base_fee_tracked_wins"],
        "merged_high_base_fee_tracked_share_bps": merged_metrics["high_base_fee_tracked_share_bps"],
        "merged_median_base_fee_wei": merged_metrics["median_base_fee_wei"],
    }
    return rows, summary


# --------------------------------------------------------------------------- Phase 1 gates


def _read_document(path: Path, limit: int) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise RefreshRefused("invalid, symlinked or oversized campaign input")
    doc = _strict_load_json(path.read_bytes(), path.name)
    if not isinstance(doc, dict):
        raise RefreshRefused("campaign input root must be an object")
    return doc


def _evidence_bytes(
    root: Path, entry: Mapping[str, Any], kind: str, *, merged: bool = False
) -> bytes:
    # A merged trace manifest refers back to sibling input directories via ../.
    relative = Path(entry[f"{kind}_path"])
    path = root / relative
    boundary = root.parent if merged else root
    if (
        relative.is_absolute()
        or any(part.startswith(".") and part != ".." for part in relative.parts)
        or (
            ".." in relative.parts
            and (relative.parent.name != "rpc" or relative.suffix != f".{kind}")
        )
        or not path.resolve().is_relative_to(boundary.resolve())
        or path.is_symlink()
        or not path.is_file()
        or path.stat().st_size > MAX_RESPONSE_BYTES
    ):
        raise RefreshRefused(f"unsafe or missing evidence {entry['id']} {kind}")
    raw = path.read_bytes()
    if sha256_hex(raw) != entry[f"{kind}_sha256"]:
        raise RefreshRefused(f"evidence {entry['id']} {kind} bytes do not verify")
    return raw


def _rpc_pair(request: bytes, response: bytes, method: str) -> tuple[list[Any], Any]:
    req = _strict_load_json(request, "retained request")
    res = _strict_load_json(response, "retained response")
    if (
        not isinstance(req, dict)
        or not isinstance(res, dict)
        or req.get("jsonrpc") != "2.0"
        or res.get("jsonrpc") != "2.0"
        or type(req.get("id")) is not int
        or type(res.get("id")) is not int
        or req["id"] != res["id"]
        or req.get("method") != method
        or not isinstance(req.get("params"), list)
        or "error" in res
        or "result" not in res
    ):
        raise RefreshRefused("invalid retained JSON-RPC pair")
    return req["params"], res["result"]


def _trace_calls(root: Path, evidence: Sequence[Mapping[str, Any]]) -> dict[tuple[str, bytes], Any]:
    """Read only retained bytes. A merge can contain repeated, identical calls."""
    calls: dict[tuple[str, bytes], Any] = {}
    for entry in evidence:
        request = _evidence_bytes(root, entry, "request", merged=True)
        response = _evidence_bytes(root, entry, "response", merged=True)
        if entry["status_code"] != 200:
            continue
        method = entry["method"]
        params, result = _rpc_pair(request, response, method)
        key = (method, canonical_json(params))
        if key in calls and canonical_json(calls[key]) != canonical_json(result):
            raise RefreshRefused("conflicting retained trace call results")
        calls[key] = result
    return calls


def _trace_evidence_complete(
    calls: Mapping[tuple[str, bytes], Any],
    doc: Mapping[str, Any],
    dataset: BribeTraceDataset,
    panel: BurnPanel,
    event_hashes: Mapping[int, str],
) -> bool:
    """Bind every selected row to panel burns, retained headers, receipts and call trees."""
    if (
        dataset.fault is not None
        or not dataset.traces
        or dataset.fetched_traces != dataset.selected_traces
        or dataset.fetched_blocks != dataset.selected_blocks
        or dataset.requests_used != dataset.evidence_count
        or calls.get(("eth_chainId", b"[]")) != "0x1"
        or doc["tracer_config"] != TRACE_CONFIG
    ):
        return False
    selected = {
        item.tx_hash: item
        for item in select_trace_receipts(panel, len(panel.burns), include_panel_burns=True)
    }
    for row in doc["traces"]:
        tx = row["tx_hash"]
        item = selected.get(tx)
        if item is None or item.base_fee_wei is None:
            return False
        block = item.block_number
        raw = calls.get(("eth_getBlockByNumber", canonical_json([hex(block), False])))
        frame = calls.get(("debug_traceTransaction", canonical_json([tx, TRACE_CONFIG])))
        if (
            not isinstance(raw, dict)
            or not isinstance(raw.get("transactions"), list)
            or item.tx_index >= len(raw["transactions"])
            or raw["transactions"][item.tx_index] != tx
            or raw.get("baseFeePerGas") is None
            or not isinstance(frame, dict)
            or frame.get("error")
            or frame.get("revertReason")
        ):
            return False
        try:
            header = parse_block_header(
                raw,
                block,
                panel=panel,
                expected_tx_hashes=[tx],
                expected_base_fee=item.base_fee_wei,
            )
            if header["block_hash"] != event_hashes.get(block):
                return False
            if item.receipt is None:
                receipt = parse_fetched_receipt(
                    calls.get(("eth_getTransactionReceipt", canonical_json([tx]))),
                    expected_tx_hash=tx,
                    expected_block=block,
                    expected_block_hash=header["block_hash"],
                    block_base_fee=item.base_fee_wei,
                )
                item = replace(item, receipt=receipt, receipt_class=classify_receipt(receipt))
            if item.receipt is None or item.receipt.status != 1:
                return False
            tree = walk_call_tree(frame, header["miner"])
            if build_trace_row(item, header, tree) != row:
                return False
        except CollectorFault, ValueError:
            return False
    return True


def _replay_burn_times(
    root: Path,
    evidence: Sequence[Mapping[str, Any]],
    panel: BurnPanel,
    event_hashes: dict[int, str],
    *,
    merged: bool,
) -> list[int] | None:
    """Check the provider's whole log range and every event before using its clock."""
    if panel.fault is not None or not evidence or len(evidence) != panel.requests_used:
        return None
    expected = {(b.tx_hash, b.log_index): b for b in panel.burns}
    blocks: dict[int, tuple[str, int]] = {}
    cursor = panel.from_block
    for entry in evidence:
        if entry["method"] != "eth_getLogs" or entry["status_code"] != 200:
            continue
        request = _evidence_bytes(root, entry, "request", merged=merged)
        response = _evidence_bytes(root, entry, "response", merged=merged)
        try:
            params, logs = _rpc_pair(request, response, "eth_getLogs")
            if len(params) != 1 or not isinstance(params[0], dict) or not isinstance(logs, list):
                return None
            query = params[0]
            end = query.get("toBlock")
            if not isinstance(end, str) or not re.fullmatch(r"0x[0-9a-f]{1,64}", end):
                return None
            hi = int(end, 16)
            if not cursor <= hi <= panel.to_block or query != {
                "address": RETH_TOKEN,
                "topics": [TOKENS_BURNED_TOPIC0],
                "fromBlock": hex(cursor),
                "toBlock": hex(hi),
            }:
                return None
            for raw in logs:
                item = decode_tokens_burned_log(raw)
                number, timestamp = item["block_number"], item["time"]
                identity = (item["block_hash"], timestamp)
                row = expected.pop((item["tx_hash"], item["log_index"]), None)
                if (
                    row is None
                    or not cursor <= number <= hi
                    or not 0 < timestamp < 2**64
                    or blocks.setdefault(number, identity) != identity
                    or number != row.block_number
                    or item["tx_index"] != row.tx_index
                    or item["burner"] != row.burner
                    or item["reth_wei"] != row.reth_wei
                    or item["eth_wei"] != row.eth_wei
                ):
                    return None
        except ValueError:
            return None
        cursor = hi + 1
    if cursor != panel.to_block + 1 or expected:
        return None
    event_hashes.update({number: identity[0] for number, identity in blocks.items()})
    return [blocks[number][1] for number in sorted(blocks)]


def _run_records_match(state: Mapping[str, Any], panels: Sequence[BurnPanel]) -> bool:
    """Compare each completed journal entry in original order, before merge sorting."""
    ok = [run for run in state["runs"] if run.get("status") == "ok"]
    if not panels or len(ok) != len(panels):
        return False
    if (
        type(state.get("chain_id")) is not int
        or state["chain_id"] != panels[0].chain_id
        or state.get("rpc_url") != panels[0].source
        or type(state.get("last_to_block")) is not int
        or state["last_to_block"] != panels[-1].to_block
        or any(a.to_block + 1 != b.from_block for a, b in pairwise(panels))
    ):
        return False
    for i, run in enumerate(state["runs"], start=1):
        if type(run.get("index")) is not int or run["index"] != i:
            return False
    for run, panel in zip(ok, panels, strict=True):
        for key in ("from_block", "to_block", "head_block", "requests_used"):
            if type(run.get(key)) is not int or run[key] != getattr(panel, key):
                return False
        if "fault" not in run or run["fault"] is not None or panel.fault is not None:
            return False
    return True


def _evaluate_phase1_gates(
    *,
    gaps: Sequence[Mapping[str, int]],
    total_burns: int,
    campaign_state: Mapping[str, Any],
    max_runs: int,
    max_runs_source: str,
    bribe_dataset: BribeTraceDataset | None,
    forward_panels: Sequence[BurnPanel],
    forward_times: Sequence[int] | None,
    panel_evidence_complete: bool,
    trace_evidence_complete: bool,
) -> dict[str, Any]:
    gap_list = [
        {"from_block": int(gap["from_block"]), "to_block": int(gap["to_block"])} for gap in gaps
    ]
    missing_blocks = sum(gap["to_block"] - gap["from_block"] + 1 for gap in gap_list)
    zero_gaps_passed = len(gap_list) == 0 and panel_evidence_complete
    zero_gaps_gate = {
        "passed": zero_gaps_passed,
        "status": "PASS" if zero_gaps_passed else "FAIL",
        "gap_count": len(gap_list),
        "gaps": gap_list,
        "missing_blocks": missing_blocks,
        "evidence_sha256_verified": panel_evidence_complete,
    }

    burns_passed = panel_evidence_complete and total_burns >= TARGET_BURNS
    target_burns_gate = {
        "passed": burns_passed,
        "status": "PASS"
        if burns_passed
        else ("IN_PROGRESS" if panel_evidence_complete else "FAIL"),
        "current": total_burns,
        "target": TARGET_BURNS,
        "remaining": max(0, TARGET_BURNS - total_burns),
        "progress_bps": _progress_bps(total_burns, TARGET_BURNS),
    }

    if bribe_dataset is None:
        high_traces_gate: dict[str, Any] = {
            "passed": False,
            "status": "NOT_PROVIDED",
            "bribe_traces_provided": False,
            "reported_high_base_fee_traces": None,
            "threshold_base_fee_wei": str(HIGH_BASE_FEE_THRESHOLD_WEI),
            "current": 0,
            "target": TARGET_HIGH_BASE_FEE_TRACES,
            "remaining": TARGET_HIGH_BASE_FEE_TRACES,
            "progress_bps": 0,
            "inventory_like_current": 0,
            "inventory_like_target": TARGET_HIGH_BASE_FEE_INVENTORY_TRACES,
            "inventory_like_remaining": TARGET_HIGH_BASE_FEE_INVENTORY_TRACES,
            "inventory_like_progress_bps": 0,
            "total_traces_loaded": 0,
            "trace_sha256": None,
        }
    else:
        high_traces = [
            trace
            for trace in bribe_dataset.traces
            if trace.base_fee_wei >= HIGH_BASE_FEE_THRESHOLD_WEI
        ]
        high_count = len(high_traces) if trace_evidence_complete else 0
        high_inv_count = (
            sum(1 for trace in high_traces if trace.burner_class is BurnerClass.INVENTORY_LIKE)
            if trace_evidence_complete
            else 0
        )
        traces_passed = (
            trace_evidence_complete
            and high_count >= TARGET_HIGH_BASE_FEE_TRACES
            and high_inv_count >= TARGET_HIGH_BASE_FEE_INVENTORY_TRACES
        )
        high_traces_gate = {
            "passed": traces_passed,
            "status": "PASS"
            if traces_passed
            else ("IN_PROGRESS" if trace_evidence_complete else "FAIL"),
            "bribe_traces_provided": True,
            "reported_high_base_fee_traces": len(high_traces),
            "threshold_base_fee_wei": str(HIGH_BASE_FEE_THRESHOLD_WEI),
            "current": high_count,
            "target": TARGET_HIGH_BASE_FEE_TRACES,
            "remaining": max(0, TARGET_HIGH_BASE_FEE_TRACES - high_count),
            "progress_bps": _progress_bps(high_count, TARGET_HIGH_BASE_FEE_TRACES),
            "inventory_like_current": high_inv_count,
            "inventory_like_target": TARGET_HIGH_BASE_FEE_INVENTORY_TRACES,
            "inventory_like_remaining": max(
                0, TARGET_HIGH_BASE_FEE_INVENTORY_TRACES - high_inv_count
            ),
            "inventory_like_progress_bps": _progress_bps(
                high_inv_count, TARGET_HIGH_BASE_FEE_INVENTORY_TRACES
            ),
            "total_traces_loaded": len(bribe_dataset.traces),
            "trace_sha256": bribe_dataset.trace_sha256,
        }

    high_traces_gate["trace_evidence_complete"] = trace_evidence_complete

    runs_list: list[Mapping[str, Any]] = campaign_state["runs"]
    status_counts: Counter[str] = Counter(str(run.get("status", "")) for run in runs_list)
    ok_runs = status_counts["ok"]
    cumulative_requests = int(campaign_state["cumulative_requests"])
    raw_reserved = campaign_state.get("campaign_reserved")
    campaign_reserved = 0 if raw_reserved is None else int(raw_reserved)
    campaign_max_requests = int(campaign_state["campaign_max_requests"])
    raw_runs_done = campaign_state.get("runs_done")
    runs_done = len(runs_list) if raw_runs_done is None else int(raw_runs_done)
    within_budget = (
        raw_reserved is not None
        and cumulative_requests <= campaign_reserved <= campaign_max_requests
    )
    target_reached = ok_runs >= max_runs
    blockers = []
    if not within_budget:
        blockers.append("invalid_request_budget")
    if not _run_records_match(campaign_state, forward_panels):
        blockers.append("run_record_mismatch")
    if campaign_state.get("pending_resume", True) is not None:
        blockers.append("pending_or_unknown_resume")
    if ok_runs != len(runs_list):
        blockers.append("non_ok_run")
    if not panel_evidence_complete or forward_times is None:
        blockers.append("incomplete_panel_evidence")
    if any(
        type(run.get("reserved_on_campaign_ledger")) is not int
        or type(run.get("requests_used")) is not int
        or not 0 <= run["requests_used"] <= run["reserved_on_campaign_ledger"]
        for run in runs_list
    ) or (
        sum(run["requests_used"] for run in runs_list) != cumulative_requests
        or sum(run["reserved_on_campaign_ledger"] for run in runs_list) != campaign_reserved
    ):
        blockers.append("request_accounting_mismatch")
    if (
        raw_runs_done is None
        or any(
            type(run.get("attempts")) is not int or run["attempts"] not in (1, 2)
            for run in runs_list
        )
        or sum(run["attempts"] for run in runs_list) != runs_done
        or runs_done > max_runs
    ):
        blockers.append("attempt_count_mismatch")
    status = campaign_state["status"]
    if status not in ("running", "once", "completed"):
        blockers.append("campaign_stopped")
    if status == "completed" and (
        not target_reached or campaign_state.get("detail") != f"max runs {max_runs} reached"
    ):
        blockers.append("completion_mismatch")
    # Measure only matched forward events. The base panel, local wall clock and the
    # scheduler's terminal sleep must never enlarge this conservative lower bound.
    event_span = None
    if forward_times:
        if any(a >= b for a, b in pairwise(forward_times)):
            blockers.append("non_monotonic_event_clock")
        else:
            event_span = forward_times[-1] - forward_times[0]
    blocked = bool(blockers)
    if status != "completed":
        blockers.append("campaign_not_completed")
    if not target_reached:
        blockers.append("target_not_reached")
    if event_span is None or event_span < TARGET_FORWARD_SECONDS:
        blockers.append("forward_event_span_under_7d")
    runs_passed = not blockers
    runs_status = (
        "PASS" if runs_passed else ("FAIL" if blocked or status == "completed" else "IN_PROGRESS")
    )

    campaign_runs_gate = {
        "passed": runs_passed,
        "status": runs_status,
        "blockers": blockers,
        "target_reached": target_reached,
        "forward_event_span_seconds": event_span,
        "target_forward_seconds": TARGET_FORWARD_SECONDS,
        "forward_first_event_time": forward_times[0] if forward_times else None,
        "forward_last_event_time": forward_times[-1] if forward_times else None,
        "forward_time_source": "retained_tokens_burned_events",
        "forward_burns": sum(len(panel.burns) for panel in forward_panels),
        "current": ok_runs,
        "target": max_runs,
        "remaining": max(0, max_runs - ok_runs),
        "progress_bps": _progress_bps(ok_runs, max_runs),
        "ok_runs": ok_runs,
        "max_runs": max_runs,
        "max_runs_source": max_runs_source,
        "runs_done": raw_runs_done,
        "total_run_records": len(runs_list),
        "faulted_runs": status_counts["faulted"],
        "behind_head_runs": status_counts["behind_head"],
        "in_progress_runs": status_counts["in_progress"],
        "campaign_status": campaign_state["status"],
        "cumulative_requests": cumulative_requests,
        "campaign_reserved": raw_reserved,
        "budget_source": "campaign_state",
        "original_ledger_verified": False,
        "campaign_max_requests": campaign_max_requests,
        "requests_utilization_bps": (cumulative_requests * BPS_SCALE) // campaign_max_requests,
        "reserved_utilization_bps": None
        if raw_reserved is None
        else (campaign_reserved * BPS_SCALE) // campaign_max_requests,
        "within_request_budget": within_budget,
    }

    gates: dict[str, dict[str, Any]] = {
        "zero_gaps": zero_gaps_gate,
        "target_burns_1500": target_burns_gate,
        "high_base_fee_traces_30": high_traces_gate,
        "campaign_runs_completed": campaign_runs_gate,
    }
    passed_count = sum(1 for gate in gates.values() if gate["passed"] is True)
    total_count = len(gates)
    all_passed = passed_count == total_count
    if all_passed:
        overall_status = "PHASE1_COLLECTION_GATES_READY"
    elif gap_list:
        overall_status = "PHASE1_BLOCKED_GAPS"
    elif not within_budget:
        overall_status = "PHASE1_BLOCKED_BUDGET"
    elif not panel_evidence_complete or high_traces_gate["status"] == "FAIL":
        overall_status = "PHASE1_BLOCKED_EVIDENCE"
    elif runs_status == "FAIL":
        overall_status = "PHASE1_BLOCKED_CAMPAIGN"
    else:
        overall_status = "PHASE1_IN_PROGRESS"

    return {
        "scope": "collection_only",
        "promotion_evaluated": False,
        "overall_status": overall_status,
        "all_passed": all_passed,
        "passed_count": passed_count,
        "total_count": total_count,
        "gates": gates,
    }


def _summarize_bribe_model(
    bribe_model: BribeModel | None, bribe_quantile: BribeQuantile
) -> dict[str, Any] | None:
    if bribe_model is None:
        return None
    inv_global = bribe_model.find_class_marginal(BurnerClass.INVENTORY_LIKE)
    atm_global = bribe_model.find_class_marginal(BurnerClass.ATOMIC_LIKE)
    inv_by_band: dict[str, dict[str, int | None]] = {}
    for band in BASE_FEE_BAND_LABELS:
        cell = bribe_model.find_cell(BurnerClass.INVENTORY_LIKE, band)
        inv_by_band[band] = {
            "n": cell.n,
            "builder_payment_bps_p50": cell.builder_payment_bps_of_eth_redeemed.p50,
            "builder_payment_bps_selected": cell.builder_payment_bps_of_eth_redeemed.quantile(
                bribe_quantile
            ),
        }
    return {
        "trace_sha256": bribe_model.trace_sha256,
        "panel_sha256": bribe_model.panel_sha256,
        "traces_used": bribe_model.traces_used,
        "partial_dataset": bribe_model.partial_dataset,
        "bribe_quantile": bribe_quantile.value,
        "inventory_like_traces": inv_global.n,
        "inventory_like_bps_p50": inv_global.builder_payment_bps_of_eth_redeemed.p50,
        "atomic_like_traces": atm_global.n,
        "atomic_like_bps_p50": atm_global.builder_payment_bps_of_eth_redeemed.p50,
        "inventory_like_by_base_fee_band": inv_by_band,
        "venue_counts": dict(bribe_model.venue_counts),
    }


# --------------------------------------------------------------------------- pipeline


def refresh_campaign_analytics(
    *,
    campaign_dir: Path,
    out_dir: Path,
    base_panel: Path | None = None,
    bribe_traces: Path | None = None,
    allow_gaps: bool = False,
    inventory_gas: int = DEFAULT_INVENTORY_GAS,
    atomic_gas: int = DEFAULT_ATOMIC_GAS,
    bribe_quantile: str = DEFAULT_BRIBE_QUANTILE,
    max_runs: int | None = None,
) -> dict[str, Any]:
    """Run the complete offline merge -> competition -> win-model -> drift -> gates pipeline."""
    if type(allow_gaps) is not bool:
        raise RefreshRefused(f"--allow-gaps must be a bool, got {type(allow_gaps).__name__}")
    checked_inv_gas = _require_strict_int(inventory_gas, "--inventory-gas", positive=True)
    checked_atm_gas = _require_strict_int(atomic_gas, "--atomic-gas", positive=True)
    if checked_atm_gas < checked_inv_gas:
        raise RefreshRefused(
            f"--atomic-gas ({checked_atm_gas}) must be >= --inventory-gas ({checked_inv_gas})"
        )
    try:
        checked_quantile = BribeQuantile(bribe_quantile)
    except ValueError as exc:
        raise RefreshRefused(
            f"--bribe-quantile must be one of p25/p50/p75/p90, got {bribe_quantile!r}"
        ) from exc
    if max_runs is not None:
        _require_strict_int(max_runs, "--max-runs", positive=True)

    _validate_out_dir(out_dir)
    campaign_state = _load_campaign_state(campaign_dir)
    resolved_max_runs, max_runs_source = _resolve_max_runs(
        campaign_state, max_runs_override=max_runs
    )
    slice_sources = _collect_slice_sources(campaign_dir, campaign_state, base_panel)

    # Preflight-validate optional bribe traces and every input slice before touching out_dir.
    bribe_dataset: BribeTraceDataset | None = None
    bribe_model: BribeModel | None = None
    trace_evidence_complete = False
    if bribe_traces is not None:
        traces_doc = _read_document(bribe_traces, MAX_TRACES_BYTES)
        bribe_dataset = load_bribe_traces(traces_doc)
        calls = _trace_calls(bribe_traces.parent, traces_doc["evidence"])

    loaded_slices: list[tuple[str, str, BurnPanel]] = []
    any_known_base_fee = False
    event_hashes: dict[int, str] = {}
    forward_panels: list[BurnPanel] = []
    forward_times: list[int] | None = []
    panel_evidence_complete = True
    for label, kind, panel_path, expected_sha in slice_sources:
        panel_doc = _read_document(panel_path, MAX_PANEL_BYTES)
        panel = load_burn_panel(panel_doc)
        if expected_sha is not None and panel.panel_sha256 != expected_sha:
            raise RefreshRefused(
                f"{panel_path}: panel_sha256 differs from campaign_state.json record"
            )
        times = _replay_burn_times(
            panel_path.parent,
            panel_doc["evidence"],
            panel,
            event_hashes,
            merged=kind == "base_panel",
        )
        if times is None:
            panel_evidence_complete = False
        if kind == "campaign_run":
            forward_panels.append(panel)
            if times is None:
                forward_times = None
            elif forward_times is not None:
                forward_times.extend(times)
        if any(burn.base_fee_wei is not None for burn in panel.burns):
            any_known_base_fee = True
        loaded_slices.append((label, kind, panel))
    if not any_known_base_fee:
        raise RefreshRefused("input panels contain no burns with a known base fee")

    # Step 1: Merge via run_merge (100% raw evidence SHA-256 verification + zero-gap enforcement).
    merged_panel_path = out_dir / MERGED_PANEL_NAME
    merge_manifest = run_merge(
        merged_panel_path,
        panel_paths=tuple(source[2] for source in slice_sources),
        allow_gaps=allow_gaps,
    )
    if sorted(item["panel_sha256"] for item in merge_manifest["inputs"]) != sorted(
        panel.panel_sha256 for _, _, panel in loaded_slices
    ) or canonical_json(_load_campaign_state(campaign_dir)) != canonical_json(campaign_state):
        raise RefreshRefused("campaign inputs changed during refresh")

    # Step 2: Load merged panel and run full competition analytics.
    merged_panel = load_burn_panel(merged_panel_path)
    competition_doc = build_competition_output(merged_panel_path)
    if (
        merge_manifest["merged_panel_sha256"] != merged_panel.panel_sha256
        or competition_doc["panel_sha256"] != merged_panel.panel_sha256
    ):
        raise RefreshRefused("merged panel changed during refresh")
    if bribe_dataset is not None:
        trace_evidence_complete = _trace_evidence_complete(
            calls, traces_doc, bribe_dataset, merged_panel, event_hashes
        )
        if trace_evidence_complete:
            bribe_model = fit_bribe_model(bribe_dataset, allow_partial=False)

    # Step 3: Fit win model (+ empirical bribe model if supplied) and evaluate 40 bps & 136 bps.
    win_model = fit_win_model(merged_panel)
    gas_profile, gas_profile_source, gas_profile_base_source = _resolve_gas_profile(
        merged_panel,
        minipool_count=DEFAULT_MINIPOOL_COUNT,
        inventory_gas=checked_inv_gas,
        atomic_gas=checked_atm_gas,
    )
    win_40_doc = _build_win_model_grid(
        merged_panel,
        win_model,
        spread_bps=TIGHT_PEG_SPREAD_BPS,
        max_basis_stress_bps=TIGHT_PEG_MAX_BASIS_STRESS_BPS,
        gas_profile=gas_profile,
        gas_profile_source=gas_profile_source,
        gas_profile_base_source=gas_profile_base_source,
        bribe_model=None,
        bribe_quantile=checked_quantile,
    )
    win_136_doc = _build_win_model_grid(
        merged_panel,
        win_model,
        spread_bps=EMPIRICAL_EKUBO_SPREAD_BPS,
        max_basis_stress_bps=EMPIRICAL_EKUBO_MAX_BASIS_STRESS_BPS,
        gas_profile=gas_profile,
        gas_profile_source=gas_profile_source,
        gas_profile_base_source=gas_profile_base_source,
        bribe_model=bribe_model,
        bribe_quantile=checked_quantile,
    )

    # Step 4: Per-Slice Drift Table across base_panel + completed ok runs in ascending block order.
    per_slice_drift, drift_summary = _build_per_slice_drift(loaded_slices, merged_panel)

    # Step 5: Phase 1 Go/No-Go Progress Gates.
    phase1_gates = _evaluate_phase1_gates(
        gaps=merge_manifest["gaps"],
        total_burns=sum(burn.base_fee_wei is not None for burn in merged_panel.burns),
        campaign_state=campaign_state,
        max_runs=resolved_max_runs,
        max_runs_source=max_runs_source,
        bribe_dataset=bribe_dataset,
        forward_panels=forward_panels,
        forward_times=forward_times,
        panel_evidence_complete=panel_evidence_complete,
        trace_evidence_complete=trace_evidence_complete,
    )

    # Step 6: Assemble deterministic, hash-sealed dashboard and write all outputs atomically.
    competition_report = competition_doc["report"]
    dashboard_body: dict[str, Any] = {
        "schema": DASHBOARD_SCHEMA,
        "campaign_state_sha256": sha256_hex(canonical_json(campaign_state)),
        "panel_summary": {
            "merged_panel_sha256": merged_panel.panel_sha256,
            "chain_id": merged_panel.chain_id,
            "source": merged_panel.source,
            "tracked_burner": merged_panel.tracked_burner,
            "from_block": merged_panel.from_block,
            "to_block": merged_panel.to_block,
            "block_span": merged_panel.to_block - merged_panel.from_block + 1,
            "head_block": merged_panel.head_block,
            "head_block_hash": merged_panel.head_block_hash,
            "retrieved_at": merged_panel.retrieved_at,
            "burns": len(merged_panel.burns),
            "burns_missing_base_fee": competition_report["burns_missing_base_fee"],
            "receipts": len(merged_panel.receipts),
            "unique_burners": competition_report["totals"]["unique_burners"],
            "hhi_bps": competition_report["hhi_bps"],
            "requests_used": merged_panel.requests_used,
            "rpc_cost_usd": merged_panel.rpc_cost_usd,
            "evidence_records": merged_panel.evidence_count,
            "fault": competition_report["fault"],
            "partial_panel": competition_report["partial_panel"],
            "base_panel_included": base_panel is not None,
            "input_slices": len(per_slice_drift),
            "allow_gaps": allow_gaps,
            "gaps": merge_manifest["gaps"],
        },
        "artifacts": {
            "merged_panel": {
                "filename": MERGED_PANEL_NAME,
                "panel_sha256": merged_panel.panel_sha256,
            },
            "merge_manifest": {
                "filename": MANIFEST_NAME,
                "schema": merge_manifest["schema"],
            },
            "competition": {
                "filename": COMPETITION_NAME,
                "schema": competition_doc["schema"],
                "report_sha256": competition_doc["report_sha256"],
            },
            "win_model_40bps": {
                "filename": WIN_MODEL_40BPS_NAME,
                "schema": win_40_doc["schema"],
                "report_sha256": win_40_doc["report_sha256"],
            },
            "win_model_136bps": {
                "filename": WIN_MODEL_136BPS_NAME,
                "schema": win_136_doc["schema"],
                "report_sha256": win_136_doc["report_sha256"],
            },
            "bribe_traces": (
                None
                if bribe_dataset is None
                else {
                    "schema": bribe_dataset.schema,
                    "trace_sha256": bribe_dataset.trace_sha256,
                    "traces_used": len(bribe_dataset.traces) if trace_evidence_complete else 0,
                    "trace_evidence_complete": trace_evidence_complete,
                    "partial_dataset": bribe_dataset.fault is not None
                    or bribe_dataset.fetched_traces != bribe_dataset.selected_traces
                    or bribe_dataset.fetched_blocks != bribe_dataset.selected_blocks,
                }
            ),
        },
        "competition_highlights": {
            "totals": competition_report["totals"],
            "hhi_bps": competition_report["hhi_bps"],
            "class_summary": competition_report["class_summary"],
            "top_burners": competition_report["top_burners"][:5],
            "gas_gap_by_minipool": competition_report["gas_gap_by_minipool"],
            "calibrated_1d_gas_profile": competition_doc["calibrated_gas_profiles"].get("1"),
        },
        "win_model_grids": {
            "tight_peg_40bps": _summarize_win_grid(WIN_MODEL_40BPS_NAME, win_40_doc),
            "empirical_ekubo_136bps": _summarize_win_grid(WIN_MODEL_136BPS_NAME, win_136_doc),
        },
        "bribe_calibration": _summarize_bribe_model(bribe_model, checked_quantile),
        "per_slice_drift": per_slice_drift,
        "drift_summary": drift_summary,
        "phase1_gates": phase1_gates,
        "execution_eligible": False,
        "release_permitted": False,
    }
    dashboard = {**dashboard_body, "dashboard_sha256": compute_dashboard_sha256(dashboard_body)}

    for doc_name, doc in (
        (COMPETITION_NAME, competition_doc),
        (WIN_MODEL_40BPS_NAME, win_40_doc),
        (WIN_MODEL_136BPS_NAME, win_136_doc),
        (DASHBOARD_NAME, dashboard),
    ):
        _assert_no_floats(doc, doc_name)
        _write_atomic_new(out_dir / doc_name, canonical_json(doc))

    return dashboard


# --------------------------------------------------------------------------- CLI


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0] if __doc__ else None,
    )
    parser.add_argument(
        "--base-panel",
        type=Path,
        default=None,
        help="Optional retained base oasis.reth-burn-panel.v1 panel.json",
    )
    parser.add_argument(
        "--campaign-dir",
        type=Path,
        required=True,
        help="Active forward campaign directory containing campaign_state.json and runs/",
    )
    parser.add_argument(
        "--bribe-traces",
        type=Path,
        default=None,
        help="Optional oasis.reth-burn-bribe-traces.v1 JSON for empirical bribe calibration",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        required=True,
        help="New output directory (refuses overwrite of existing dashboard.json or panel.json)",
    )
    parser.add_argument(
        "--allow-gaps",
        action="store_true",
        default=False,
        help="Accept block gaps and record them in gates (default: fail closed on any gap)",
    )
    parser.add_argument(
        "--inventory-gas",
        type=int,
        default=DEFAULT_INVENTORY_GAS,
        help=f"Inventory burn gas units (default: {DEFAULT_INVENTORY_GAS}, mainnet-fork exact gas)",
    )
    parser.add_argument(
        "--atomic-gas",
        type=int,
        default=DEFAULT_ATOMIC_GAS,
        help=f"Atomic burn gas units (default: {DEFAULT_ATOMIC_GAS}, Ekubo fastest 1d atomic gas)",
    )
    parser.add_argument(
        "--bribe-quantile",
        choices=("p25", "p50", "p75", "p90"),
        default=DEFAULT_BRIBE_QUANTILE,
        help="Empirical builder-bribe quantile when --bribe-traces is supplied (default: p50)",
    )
    parser.add_argument(
        "--max-runs",
        type=int,
        default=None,
        help=(
            "Fallback when state omits both max_runs and a recorded completion target "
            f"(default fallback: {DEFAULT_CAMPAIGN_MAX_RUNS})"
        ),
    )
    return parser


def _stdout_summary(dashboard: Mapping[str, Any]) -> dict[str, Any]:
    panel = dashboard["panel_summary"]
    gates = dashboard["phase1_gates"]
    burns_gate = gates["gates"]["target_burns_1500"]
    runs_gate = gates["gates"]["campaign_runs_completed"]
    traces_gate = gates["gates"]["high_base_fee_traces_30"]
    return {
        "schema": dashboard["schema"],
        "dashboard_sha256": dashboard["dashboard_sha256"],
        "merged_panel_sha256": panel["merged_panel_sha256"],
        "from_block": panel["from_block"],
        "to_block": panel["to_block"],
        "block_span": panel["block_span"],
        "burns": panel["burns"],
        "receipts": panel["receipts"],
        "slices": len(dashboard["per_slice_drift"]),
        "gaps": len(panel["gaps"]),
        "phase1_status": gates["overall_status"],
        "phase1_scope": gates["scope"],
        "promotion_evaluated": gates["promotion_evaluated"],
        "campaign_blockers": runs_gate["blockers"],
        "forward_event_span_seconds": runs_gate["forward_event_span_seconds"],
        "gates_passed": gates["passed_count"],
        "gates_total": gates["total_count"],
        "burns_progress_bps": burns_gate["progress_bps"],
        "high_base_fee_traces": traces_gate["current"],
        "high_base_fee_inventory_traces": traces_gate["inventory_like_current"],
        "ok_runs": runs_gate["ok_runs"],
        "max_runs": runs_gate["max_runs"],
        "cumulative_requests": runs_gate["cumulative_requests"],
        "campaign_max_requests": runs_gate["campaign_max_requests"],
        "execution_eligible": False,
        "release_permitted": False,
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    try:
        dashboard = refresh_campaign_analytics(
            campaign_dir=args.campaign_dir,
            out_dir=args.out_dir,
            base_panel=args.base_panel,
            bribe_traces=args.bribe_traces,
            allow_gaps=args.allow_gaps,
            inventory_gas=args.inventory_gas,
            atomic_gas=args.atomic_gas,
            bribe_quantile=args.bribe_quantile,
            max_runs=args.max_runs,
        )
    except (FileExistsError, MergeRefused, OSError, RefreshRefused, TypeError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(_stdout_summary(dashboard), sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
