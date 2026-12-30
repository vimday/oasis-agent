"""Unit tests for offline 7-day rETH burn campaign closeout builder and verifier."""

import copy
import json
import stat
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.opportunity_lifecycle import (
    PoolBlockObservation,
    calibrate_pool_lifecycle,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.analyze_opportunity_lifecycle import (
    LIFECYCLE_REPORT_SCHEMA,
    seal_lifecycle_report,
)
from scripts.analyze_reth_campaign_attribution import (
    BASE_FEE_REGIME_BUCKETS,
    BURN_SIZE_BUCKETS,
    CAMPAIGN_ATTRIBUTION_SCHEMA,
    ROUTE_CLASSES,
    seal_campaign_attribution_report,
    verify_campaign_attribution_report,
)
from scripts.build_reth_campaign_closeout import (
    CLOSEOUT_SCHEMA,
    DASHBOARD_SCHEMA,
    PBS_DRILL_SCHEMA,
    STATIC_THREE_POOL_5BPS_GATE_STATUS,
    build_campaign_closeout,
    main,
    render_campaign_closeout_markdown,
    seal_campaign_closeout_report,
    verify_campaign_closeout_report,
)
from scripts.refresh_reth_burn_campaign_analytics import compute_dashboard_sha256

_BLOCK_HASH = "0x" + "ab" * 32
_POOL_EKUBO = "0x964a1828" + "11" * 28
_POOL_UNIV4 = "0xe8cd99d0" + "22" * 28


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.write_bytes(canonical_json(payload))
    return path


def _make_dashboard(
    *,
    runs_completed: int = 75,
    dashboard_target: int = 84,
    from_block: int = 26_690_312,
    to_block: int = 26_735_646,
    zero_gap_passed: bool = True,
    gap_count: int = 0,
    missing_blocks: int = 0,
    requests_used: int = 924,
    rpc_cost_usd: str | int = "0",
    include_sha256: bool = True,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": DASHBOARD_SCHEMA,
        "panel_summary": {
            "chain_id": 1,
            "from_block": from_block,
            "to_block": to_block,
            "block_span": to_block - from_block + 1,
            "burns": 898,
            "receipts": 898,
            "requests_used": requests_used,
            "rpc_cost_usd": rpc_cost_usd,
            "gaps": []
            if gap_count == 0
            else [{"from_block": from_block + 10, "to_block": from_block + 10}],
        },
        "phase1_gates": {
            "scope": "collection_only",
            "promotion_evaluated": False,
            "overall_status": "PHASE1_IN_PROGRESS"
            if runs_completed < dashboard_target
            else "PHASE1_COLLECTION_GATES_READY",
            "all_passed": runs_completed >= dashboard_target and zero_gap_passed,
            "passed_count": 3 if runs_completed < dashboard_target else 4,
            "total_count": 4,
            "gates": {
                "zero_gaps": {
                    "passed": zero_gap_passed,
                    "status": "PASS" if zero_gap_passed else "FAIL",
                    "gap_count": gap_count,
                    "missing_blocks": missing_blocks,
                    "evidence_sha256_verified": True,
                },
                "campaign_runs_completed": {
                    "passed": runs_completed >= dashboard_target,
                    "status": "PASS" if runs_completed >= dashboard_target else "IN_PROGRESS",
                    "current": runs_completed,
                    "ok_runs": runs_completed,
                    "target": dashboard_target,
                },
            },
        },
        "execution_eligible": False,
        "release_permitted": False,
    }
    if include_sha256:
        return {**body, "dashboard_sha256": compute_dashboard_sha256(body)}
    return body


def _make_receipt_rows() -> list[dict[str, Any]]:
    """Construct realistic Wave 35-calibrated synthetic receipt specs across regimes."""
    # < 0.1 Gwei (10 receipts: 6 inventory, 2 direct, 2 wsteth -> 60% inventory)
    rows: list[dict[str, Any]] = [
        {
            "rc": "inventory_only",
            "base_fee": 50_000_000,
            "priority_fee": 0 if idx < 3 else 2_000_000,
            "gas_used": 137_149 + idx * 40_000,
            "reth_wei": 100_000_000_000_000_000,
            "eth_wei": 112_000_000_000_000_000,
        }
        for idx in range(6)
    ]
    # direct_eth_reth in <0.1 Gwei (2 receipts, 1 whale >= 1.0 rETH)
    rows.append(
        {
            "rc": "direct_eth_reth",
            "base_fee": 60_000_000,
            "priority_fee": 0,
            "gas_used": 178_019,
            "reth_wei": 1_500_000_000_000_000_000,
            "eth_wei": 1_680_000_000_000_000_000,
        }
    )
    rows.append(
        {
            "rc": "direct_eth_reth",
            "base_fee": 70_000_000,
            "priority_fee": 400_000_000,
            "gas_used": 267_306,
            "reth_wei": 500_000_000_000_000_000,
            "eth_wei": 560_000_000_000_000_000,
        }
    )
    # wsteth_two_hop in <0.1 Gwei (2 receipts)
    rows.append(
        {
            "rc": "wsteth_two_hop",
            "base_fee": 55_000_000,
            "priority_fee": 300_000_000,
            "gas_used": 285_391,
            "reth_wei": 300_000_000_000_000_000,
            "eth_wei": 336_000_000_000_000_000,
        }
    )
    rows.append(
        {
            "rc": "wsteth_two_hop",
            "base_fee": 80_000_000,
            "priority_fee": 250_000_000,
            "gas_used": 357_640,
            "reth_wei": 400_000_000_000_000_000,
            "eth_wei": 448_000_000_000_000_000,
        }
    )
    # 0.1 - 0.3 Gwei (3 receipts: 2 inventory, 1 wsteth)
    rows.extend(
        {
            "rc": "inventory_only",
            "base_fee": 150_000_000,
            "priority_fee": 0,
            "gas_used": 269_305,
            "reth_wei": 120_000_000_000_000_000,
            "eth_wei": 134_400_000_000_000_000,
        }
        for _ in range(2)
    )
    rows.append(
        {
            "rc": "wsteth_two_hop",
            "base_fee": 200_000_000,
            "priority_fee": 350_000_000,
            "gas_used": 419_655,
            "reth_wei": 300_000_000_000_000_000,
            "eth_wei": 336_000_000_000_000_000,
        }
    )
    # 0.3 - 0.6 Gwei (5 receipts: 4 inventory -> 80%, 1 wsteth)
    rows.extend(
        {
            "rc": "inventory_only",
            "base_fee": 400_000_000,
            "priority_fee": 0 if idx < 2 else 1_000_000,
            "gas_used": 300_000 + idx * 10_000,
            "reth_wei": 150_000_000_000_000_000,
            "eth_wei": 168_000_000_000_000_000,
        }
        for idx in range(4)
    )
    rows.append(
        {
            "rc": "wsteth_two_hop",
            "base_fee": 450_000_000,
            "priority_fee": 0,
            "gas_used": 480_000,
            "reth_wei": 250_000_000_000_000_000,
            "eth_wei": 280_000_000_000_000_000,
        }
    )
    # 0.6 - 1.5 Gwei (4 receipts: 3 inventory -> 75%, 1 direct whale, 0 wsteth!)
    rows.extend(
        {
            "rc": "inventory_only",
            "base_fee": 800_000_000,
            "priority_fee": 0,
            "gas_used": 373_253,
            "reth_wei": 200_000_000_000_000_000,
            "eth_wei": 224_000_000_000_000_000,
        }
        for _ in range(3)
    )
    rows.append(
        {
            "rc": "direct_eth_reth",
            "base_fee": 900_000_000,
            "priority_fee": 500_000_000,
            "gas_used": 352_900,
            "reth_wei": 2_000_000_000_000_000_000,
            "eth_wei": 2_240_000_000_000_000_000,
        }
    )
    # Add 2 more direct receipts so direct quantiles match exact Wave 35 values cleanly:
    # direct gases = [178_019, 267_306, 352_900, 400_000, 450_000]
    # (n=5: min=178_019, p25=267_306, med=352_900)
    rows.append(
        {
            "rc": "direct_eth_reth",
            "base_fee": 950_000_000,
            "priority_fee": 462_000_000,
            "gas_used": 400_000,
            "reth_wei": 500_000_000_000_000_000,
            "eth_wei": 560_000_000_000_000_000,
        }
    )
    rows.append(
        {
            "rc": "direct_eth_reth",
            "base_fee": 950_000_000,
            "priority_fee": 600_000_000,
            "gas_used": 450_000,
            "reth_wei": 500_000_000_000_000_000,
            "eth_wei": 560_000_000_000_000_000,
        }
    )
    # Add 1 more wsteth in <0.1 Gwei so wsteth gases = [285_391, 357_640, 419_655, 480_000, 520_000]
    rows.append(
        {
            "rc": "wsteth_two_hop",
            "base_fee": 90_000_000,
            "priority_fee": 299_000_000,
            "gas_used": 520_000,
            "reth_wei": 250_000_000_000_000_000,
            "eth_wei": 280_000_000_000_000_000,
        }
    )
    return rows


def _nearest_rank(sorted_vals: list[int], pct: int) -> int:
    rank = (pct * len(sorted_vals) + 99) // 100
    return sorted_vals[max(0, min(len(sorted_vals) - 1, rank - 1))]


def _make_attribution_report(
    rows: list[dict[str, Any]],
    *,
    runs_scanned: int = 75,
    from_block: int = 26_690_312,
    to_block: int = 26_735_646,
    include_wave35: bool = True,
) -> dict[str, Any]:
    total = len(rows)
    counts = {rc: sum(1 for r in rows if r["rc"] == rc) for rc in ROUTE_CLASSES}
    share_bps = {rc: (counts[rc] * 10_000) // total if total else 0 for rc in ROUTE_CLASSES}
    shares = {}
    for rc in ROUTE_CLASSES:
        if total == 0:
            shares[rc] = {"numerator": 0, "denominator": 1, "share_bps": 0}
        else:
            frac = Fraction(counts[rc], total)
            shares[rc] = {
                "numerator": frac.numerator,
                "denominator": frac.denominator,
                "share_bps": share_bps[rc],
            }
    burned_by_rc = {
        rc: str(sum(r["reth_wei"] for r in rows if r["rc"] == rc)) for rc in ROUTE_CLASSES
    }
    total_burned = sum(r["reth_wei"] for r in rows)
    total_eth = sum(r["eth_wei"] for r in rows)

    def _bucket_matrix(
        spec: tuple[tuple[str, int, int | None], ...],
        key_fn: Any,
    ) -> dict[str, dict[str, Any]]:
        mat: dict[str, dict[str, Any]] = {}
        for name, lo, hi in spec:
            matched = [r for r in rows if key_fn(r) >= lo and (hi is None or key_fn(r) < hi)]
            b_tot = len(matched)
            b_cnts = {rc: sum(1 for r in matched if r["rc"] == rc) for rc in ROUTE_CLASSES}
            b_bps = {rc: (b_cnts[rc] * 10_000) // b_tot if b_tot else 0 for rc in ROUTE_CLASSES}
            mat[name] = {
                "min_wei": str(lo),
                "max_wei_exclusive": None if hi is None else str(hi),
                "total_receipts": b_tot,
                "route_class_counts": b_cnts,
                "route_class_share_bps": b_bps,
                "total_reth_burned_wei": str(sum(r["reth_wei"] for r in matched)),
            }
        return mat

    eff_matrix = _bucket_matrix(
        BASE_FEE_REGIME_BUCKETS, lambda r: r["base_fee"] + r["priority_fee"]
    )
    true_matrix = _bucket_matrix(BASE_FEE_REGIME_BUCKETS, lambda r: r["base_fee"])
    size_matrix = _bucket_matrix(BURN_SIZE_BUCKETS, lambda r: r["reth_wei"])

    bidding: dict[str, dict[str, Any]] = {}
    gas_quantiles: dict[str, dict[str, int | None]] = {}
    for rc in ROUTE_CLASSES:
        rc_rows = [r for r in rows if r["rc"] == rc]
        pfees = sorted(r["priority_fee"] for r in rc_rows)
        known = len(pfees)
        zero = sum(1 for f in pfees if f == 0)
        bidding[rc] = {
            "known_priority_fee_count": known,
            "unknown_priority_fee_count": 0,
            "zero_priority_fee_count": zero,
            "positive_priority_fee_count": known - zero,
            "zero_priority_share_bps": (zero * 10_000) // known if known else 0,
            "priority_fee_paid_sum_wei": str(
                sum(r["gas_used"] * r["priority_fee"] for r in rc_rows)
            ),
            "median_priority_fee_wei": None if known == 0 else pfees[(known - 1) // 2],
        }
        gases = sorted(r["gas_used"] for r in rc_rows)
        if not gases:
            gas_quantiles[rc] = {
                "n": 0,
                "min": None,
                "p25": None,
                "median": None,
                "p75": None,
                "max": None,
            }
        else:
            gas_quantiles[rc] = {
                "n": len(gases),
                "min": gases[0],
                "p25": _nearest_rank(gases, 25),
                "median": _nearest_rank(gases, 50),
                "p75": _nearest_rank(gases, 75),
                "max": gases[-1],
            }

    top_burners = (
        []
        if total == 0
        else [
            {
                "address": "0x" + "11" * 20,
                "receipt_count": total,
                "share_bps": 10_000,
                "total_reth_burned_wei": str(total_burned),
                "route_class_counts": counts,
            }
        ]
    )

    summary: dict[str, Any] = {
        "unique_receipts": total,
        "conservation_verified_count": total,
        "route_class_counts": counts,
        "route_class_share_bps": share_bps,
        "route_class_shares": shares,
        "route_class_reth_burned_wei": burned_by_rc,
        "total_reth_burned_wei": str(total_burned),
        "total_eth_redeemed_wei": str(total_eth),
        "direct_pool_counts": {_POOL_EKUBO: counts["direct_eth_reth"]}
        if counts["direct_eth_reth"]
        else {},
        "wsteth_pool_pair_counts": {"0xb89fdd4f->0xf24af07c": counts["wsteth_two_hop"]}
        if counts["wsteth_two_hop"]
        else {},
        "base_fee_regime_matrix": eff_matrix,
        "burn_size_matrix": size_matrix,
        "unknown_burn_size_count": 0,
        "top_burners": top_burners,
    }
    if include_wave35:
        summary["true_base_fee_regime_matrix"] = true_matrix
        summary["unknown_base_fee_count"] = 0
        summary["bidding_channel_matrix"] = bidding
        summary["gas_used_by_route_class"] = gas_quantiles

    digests = [
        {
            "run_id": f"run_{idx + 1:03d}",
            "panel_file_sha256": sha256_hex(f"file-{idx}".encode()),
            "panel_sha256": sha256_hex(f"panel-{idx}".encode()),
            "receipts_count": 1 if idx == 0 else 0,
            "raw_receipt_logs_available": True,
        }
        for idx in range(runs_scanned)
    ]
    report = seal_campaign_attribution_report(
        {
            "schema": CAMPAIGN_ATTRIBUTION_SCHEMA,
            "chain_id": 1,
            "requests_used": 0,
            "campaign_dir": "campaign_7d",
            "runs_scanned": runs_scanned,
            "raw_logs_verified_runs": runs_scanned,
            "from_block": from_block,
            "to_block": to_block,
            "run_digests": digests,
            "summary": summary,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }
    )
    assert verify_campaign_attribution_report(report)
    return report


def _make_pbs_drill_report(
    *,
    ekubo_gas: int | None = 195_113,
    wsteth_gas: int | None = 272_340,
    inventory_gas: int | None = None,
    include_executed_atomic_map: bool = True,
    include_wave38_summary_keys: bool = False,
    use_execution_executed_shape: bool = False,
    residuals_wei: dict[str, Any] | None = None,
    dust_sentinel_preserved: bool | None = None,
    both_natural: bool | None = False,
    lifecycle_model_sha: str | None = None,
) -> dict[str, Any]:
    flags = {
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    scenarios: dict[str, Any] = {}
    if ekubo_gas is not None:
        scenarios["regime_normal_base_fee"] = {
            "scenario": "regime_normal_base_fee",
            "pbs_selection": {"executor_mode": "atomic_ekubo"},
            "execution": {
                "executed_on_fork": True,
                "status": 1,
                "gas_used": ekubo_gas,
                "zero_wei_residuals": True,
            },
            "passed": True,
            **flags,
        }
    if wsteth_gas is not None:
        scenarios["regime_explicit_secondary_atomic"] = {
            "scenario": "regime_explicit_secondary_atomic",
            "pbs_selection": {"executor_mode": "atomic_wsteth_two_hop"},
            "execution": {
                "executed_on_fork": True,
                "status": 1,
                "gas_used": wsteth_gas,
                "zero_wei_residuals": True,
            },
            "passed": True,
            **flags,
        }
    if inventory_gas is not None:
        inv_exec: dict[str, Any] = {
            "status": 1,
            "gas_used": inventory_gas,
            "residuals_wei": (
                dict(residuals_wei)
                if residuals_wei is not None
                else {"executor_eth": 0, "executor_reth": 0, "coinbase": 0, "operator": 0}
            ),
        }
        if dust_sentinel_preserved is not None:
            inv_exec["dust_sentinel_preserved"] = dust_sentinel_preserved
        if not use_execution_executed_shape:
            inv_exec["executed_on_fork"] = True
            inv_exec["zero_wei_residuals"] = all(v == 0 for v in inv_exec["residuals_wei"].values())
        inv_scen: dict[str, Any] = {
            "scenario": "regime_high_base_fee_inventory",
            "pbs_selection": {"executor_mode": "inventory"},
            "execution_executed": True,
            "execution": inv_exec,
            "passed": True,
            **flags,
        }
        scenarios["regime_high_base_fee_inventory"] = inv_scen
    else:
        scenarios["regime_high_base_fee_inventory"] = {
            "scenario": "regime_high_base_fee_inventory",
            "pbs_selection": {"executor_mode": "inventory"},
            "execution": {
                "executed_on_fork": False,
                "inventory_envelope_validated": True,
            },
            "passed": True,
            **flags,
        }

    both_exec = ekubo_gas is not None and wsteth_gas is not None
    all_three_exec = both_exec and inventory_gas is not None
    summary: dict[str, Any] = {
        "all_scenarios_passed": True,
        "all_invariants_passed": True,
        "selected_executor_modes": [
            s["pbs_selection"]["executor_mode"] for s in scenarios.values()
        ],
        "dynamic_regime_switching_verified": True,
        "both_atomic_paths_executed_onchain": both_exec,
        "inventory_regime_validated": True,
        "all_competing_routes_blocked": True,
        "self_bid_collisions_admitted": 0,
        "self_bid_collisions_prevented": 4,
        "raw_signed_tx_redacted": True,
        "rust_dual_engine_consensus_passed": True,
        "rust_dual_engine_consensus": {
            "enabled": True,
            "scenarios_verified": len(scenarios),
            "all_sha256_matched": True,
            "median_rust_arbiter_us": 215,
        },
        **flags,
    }
    if include_executed_atomic_map:
        summary["executed_atomic_gas_used"] = {
            "atomic_ekubo": ekubo_gas,
            "atomic_wsteth_two_hop": wsteth_gas,
        }
    if include_wave38_summary_keys:
        summary["all_three_paths_executed_onchain"] = all_three_exec
        if inventory_gas is not None:
            summary["executed_inventory_gas_used"] = inventory_gas
    if both_natural is not None:
        summary["both_atomic_paths_selected_naturally"] = both_natural
    if lifecycle_model_sha is not None:
        summary["lifecycle_calibration"] = {
            "enabled": True,
            "model_sha256": lifecycle_model_sha,
            "fast_lag_blocks": 1,
            "slow_lag_blocks": 2,
            "revert_share_of_miss_bps": 2_500,
            "scenarios_calibrated": len(scenarios),
            "raw_vs_calibrated_winner_flips": 1,
            "calibrated_route_ids": ["direct_ekubo", "wsteth_two_hop"],
            "uncalibrated_route_ids": ["light_inventory"],
            "shadow_only": True,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }

    body: dict[str, Any] = {
        "schema": PBS_DRILL_SCHEMA,
        "all_scenarios_passed": True,
        "all_invariants_passed": True,
        "self_bid_collisions_admitted": 0,
        "self_bid_collisions_prevented": 4,
        "raw_signed_tx_redacted": True,
        **flags,
        "fork_provenance": {
            "hardfork": "osaka",
            "chain_id": 1,
            "fork_block_number": 26_735_502,
            "fork_block_hash": _BLOCK_HASH,
            "probe_size_reth_wei": "100000000000000000",
        },
        "scenarios": scenarios,
        "summary": summary,
    }
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _make_lifecycle_report(*, include_rust_parity: bool = True) -> dict[str, Any]:
    obs: list[PoolBlockObservation] = []
    for idx in range(12):
        blk = 26_735_000 + idx
        obs.append(
            PoolBlockObservation(
                block_number=blk,
                observed_at_ms=1_767_000_000_000 + idx * 12_000,
                pool_id=_POOL_EKUBO,
                venue="ekubo_eth_reth",
                route_family="direct_single",
                price_wad=1_100_000_000_000_000_000 + (idx % 3) * 1_000_000_000_000_000,
                liquidity=10_000_000 + (idx % 2) * 500_000,
                gross_spread_wei=500_000_000_000_000,
                net_before_bribe_wei=400_000_000_000_000 if idx % 4 != 3 else 0,
                burn_observed=idx % 5 == 0,
            )
        )
        obs.append(
            PoolBlockObservation(
                block_number=blk,
                observed_at_ms=1_767_000_000_000 + idx * 12_000,
                pool_id=_POOL_UNIV4,
                venue="uniswap_v4_eth_reth",
                route_family="direct_single",
                price_wad=1_105_000_000_000_000_000,
                liquidity=8_000_000,
                gross_spread_wei=300_000_000_000_000,
                net_before_bribe_wei=250_000_000_000_000,
                burn_observed=False,
            )
        )
    model = calibrate_pool_lifecycle(obs, lags=(1, 2, 5), min_samples=3)
    model_dict = model.to_dict()
    fields: dict[str, Any] = {
        "schema": LIFECYCLE_REPORT_SCHEMA,
        "chain_id": 1,
        "requests_used": 0,
        "config": {"probe_size_reth_wei": 100_000_000_000_000_000, "lags": [1, 2, 5]},
        "sources": {"direct_shadow": None, "wsteth_shadow": None, "joint_shadow": None},
        "merged_blocks_count": 12,
        "lifecycle_model": model_dict,
        "fast_vs_slow_ev_comparison": {
            "comparison_available": True,
            "unavailable_reason": None,
            "fast_lag_blocks": 1,
            "slow_lag_blocks": 2,
            "revert_share_of_miss_bps": 2_500,
            "blocks_evaluated": 12,
            "raw_eligible_blocks": 10,
            "calibrated_eligible_blocks": 9,
            "raw_winner_tier_counts": {"fast": 4, "slow": 6, "none": 2},
            "calibrated_winner_tier_counts": {"fast": 7, "slow": 2, "none": 3},
            "slow_to_fast_flips": 3,
            "fast_to_slow_flips": 0,
            "slow_to_none_drops": 1,
            "fast_to_none_drops": 0,
            "fast_vs_slow_head_to_head_blocks": 10,
            "head_to_head_raw_fast_wins": 4,
            "head_to_head_raw_slow_wins": 6,
            "head_to_head_calibrated_fast_wins": 7,
            "head_to_head_calibrated_slow_wins": 2,
            "total_raw_winner_ev_floor_wei": 3_000_000_000_000_000,
            "total_calibrated_winner_ev_floor_wei": 2_600_000_000_000_000,
            "block_comparisons": [],
        },
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    if include_rust_parity:
        ratio = Fraction(400, 50)
        fields["rust_lifecycle_shadow"] = {
            "mode": "shadow",
            "exact_model_sha256_matched": True,
            "exact_dict_matched": True,
            "python_model_sha256": model_dict["model_sha256"],
            "rust_model_sha256": model_dict["model_sha256"],
            "observations_count": len(obs),
            "pool_count": 2,
            "python_lifecycle_us": 400,
            "rust_lifecycle_us": 50,
            "speedup_ratio": {"numerator": ratio.numerator, "denominator": ratio.denominator},
            "mismatches_count": 0,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }
    return seal_lifecycle_report(fields)


def _assert_no_floats(obj: object) -> None:
    assert not isinstance(obj, float)
    if isinstance(obj, dict):
        for val in obj.values():
            _assert_no_floats(val)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_floats(item)


def test_full_four_input_closeout_and_markdown_roundtrip(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rows = _make_receipt_rows()
    lifecycle_doc = _make_lifecycle_report(include_rust_parity=True)
    pbs_doc = _make_pbs_drill_report(
        ekubo_gas=195_113,
        wsteth_gas=272_340,
        include_executed_atomic_map=True,
        both_natural=False,
        lifecycle_model_sha=lifecycle_doc["lifecycle_model"]["model_sha256"],
    )
    dash_path = _write_json(tmp_path / "dashboard.json", _make_dashboard(runs_completed=75))
    attr_path = _write_json(tmp_path / "attribution.json", _make_attribution_report(rows))
    pbs_path = _write_json(tmp_path / "pbs_drill.json", pbs_doc)
    life_path = _write_json(tmp_path / "lifecycle.json", lifecycle_doc)
    out_path = tmp_path / "closeout.json"
    md_path = tmp_path / "closeout.md"

    rc = main(
        [
            "--dashboard-json",
            str(dash_path),
            "--attribution-json",
            str(attr_path),
            "--pbs-drill-json",
            str(pbs_path),
            "--lifecycle-json",
            str(life_path),
            "--out",
            str(out_path),
            "--markdown-out",
            str(md_path),
        ]
    )
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["schema"] == CLOSEOUT_SCHEMA
    assert stdout_doc["runs_completed"] == 75
    assert stdout_doc["target_runs"] == 84
    assert stdout_doc["completion_bps"] == 8_928
    assert stdout_doc["campaign_complete"] is False
    assert stdout_doc["execution_eligible"] is False
    assert stdout_doc["release_permitted"] is False

    assert stat.S_IMODE(out_path.stat().st_mode) == 0o644
    assert stat.S_IMODE(md_path.stat().st_mode) == 0o644

    report = json.loads(out_path.read_text("utf-8"))
    _assert_no_floats(report)
    assert verify_campaign_closeout_report(report) is True
    assert report["report_sha256"] == stdout_doc["report_sha256"]
    assert report["requests_used"] == 0

    prog = report["campaign_progress"]
    assert prog["runs_completed"] == 75
    assert prog["target_runs"] == 84
    assert prog["completion_bps"] == 8_928
    assert prog["campaign_complete"] is False
    assert prog["from_block"] == 26_690_312
    assert prog["to_block"] == 26_735_646
    assert prog["blocks_span"] == 45_335
    assert prog["zero_gap_verified"] is True
    assert prog["unique_receipts"] == len(rows)
    assert prog["requests_used"] == 924
    assert prog["rpc_cost_usd_micros"] == 0

    reg = report["empirical_regime_validation"]
    assert reg["low_base_fee_inventory_share_bps"] == (6 * 10_000) // 11  # 5454 bps
    assert reg["mid_base_fee_inventory_share_bps"] == 8_000
    assert reg["high_base_fee_inventory_share_bps"] == 5_000  # 3 / 6
    assert reg["high_base_fee_wsteth_receipts"] == 0
    assert reg["above_0_6_gwei_total_receipts"] == 6
    assert reg["inventory_share_rises_with_base_fee"] is True  # (4+3)/(5+6) = 7/11 > 6/11
    assert reg["wsteth_eliminated_above_0_6_gwei"] is True
    assert reg["inventory_zero_priority_share_bps"] == (10 * 10_000) // 15
    assert reg["direct_zero_priority_share_bps"] == 2_000  # 1/5
    assert reg["wsteth_zero_priority_share_bps"] == 2_000  # 1/5
    assert reg["burn_size_direct_whale_share_bps"] == 10_000  # 2/2 whales are direct
    # wsteth burned = 1.5 rETH, direct burned = 5.0 rETH -> exact 3/10
    assert reg["wsteth_vs_direct_volume_ratio"] == {"numerator": 3, "denominator": 10}

    gas = report["executor_gas_benchmarks"]
    assert gas["mainnet_gas_used_by_route_class"]["direct_eth_reth"]["median"] == 352_900
    assert gas["mainnet_gas_used_by_route_class"]["wsteth_two_hop"]["min"] == 285_391
    assert gas["mainnet_gas_used_by_route_class"]["wsteth_two_hop"]["median"] == 419_655

    ekubo_cmp = gas["osaka_anvil_vs_mainnet"]["atomic_ekubo"]
    assert ekubo_cmp["executed_gas_used"] == 195_113
    assert ekubo_cmp["delta_vs_median_gas"] == -157_787
    assert ekubo_cmp["savings_vs_median_bps"] == 4_471
    assert ekubo_cmp["delta_vs_p25_gas"] == -72_193
    assert ekubo_cmp["savings_vs_p25_bps"] == 2_700
    assert ekubo_cmp["delta_vs_min_gas"] == 17_094
    assert ekubo_cmp["savings_vs_min_bps"] == -961
    assert ekubo_cmp["beats_mainnet_min"] is False

    wsteth_cmp = gas["osaka_anvil_vs_mainnet"]["atomic_wsteth_two_hop"]
    assert wsteth_cmp["executed_gas_used"] == 272_340
    assert wsteth_cmp["delta_vs_median_gas"] == -147_315
    assert wsteth_cmp["savings_vs_median_bps"] == 3_510
    assert wsteth_cmp["delta_vs_p25_gas"] == -85_300
    assert wsteth_cmp["savings_vs_p25_bps"] == 2_385
    assert wsteth_cmp["delta_vs_min_gas"] == -13_051
    assert wsteth_cmp["savings_vs_min_bps"] == 457
    assert wsteth_cmp["beats_mainnet_min"] is True

    life = report["lifecycle_summary"]
    assert life is not None
    assert life["pool_count"] == 2
    assert life["merged_blocks_count"] == 12
    assert life["ev_comparison"]["slow_to_fast_flips"] == 3
    assert life["rust_parity"]["exact_model_sha256_matched"] is True
    assert life["rust_parity"]["speedup_ratio"] == {"numerator": 8, "denominator": 1}

    digests = report["input_digests"]
    assert digests["dashboard"]["file_sha256"] == sha256_hex(dash_path.read_bytes())
    assert digests["attribution"]["file_sha256"] == sha256_hex(attr_path.read_bytes())
    assert digests["pbs_drill"]["file_sha256"] == sha256_hex(pbs_path.read_bytes())
    assert digests["pbs_drill"]["report_sha256"] == pbs_doc["report_sha256"]
    assert digests["lifecycle"]["file_sha256"] == sha256_hex(life_path.read_bytes())
    assert digests["lifecycle"]["model_sha256"] == lifecycle_doc["lifecycle_model"]["model_sha256"]

    safety = report["safety_and_gate_status"]
    assert safety == {
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
        "static_three_pool_5bps_gate_status": STATIC_THREE_POOL_5BPS_GATE_STATUS,
    }

    md_text = md_path.read_text("utf-8")
    assert md_text == render_campaign_closeout_markdown(report)
    assert "## 1. Campaign Progress" in md_text
    assert "## 2. True BaseFee Regime Validation" in md_text
    assert "## 3. Bidding Channels" in md_text
    assert "## 4. Executor Gas Benchmarks vs Mainnet" in md_text
    assert "## 5. Opportunity Lifecycle & Decay Summary" in md_text
    assert "## 7. Explicit Non-Authority & Gate Boundary" in md_text
    assert "75 / 84 (89.28%, `8928` bps)" in md_text
    assert "44.71%" in md_text
    assert "35.10%" in md_text
    assert "-13,051" in md_text
    assert STATIC_THREE_POOL_5BPS_GATE_STATUS in md_text


def test_minimal_two_input_closeout_and_dashboard_file_sha_fallback(tmp_path: Path) -> None:
    rows = _make_receipt_rows()
    dash_doc = _make_dashboard(
        runs_completed=84,
        rpc_cost_usd=0,
        include_sha256=False,
    )
    dash_path = _write_json(tmp_path / "dashboard.json", dash_doc)
    attr_path = _write_json(
        tmp_path / "attribution.json", _make_attribution_report(rows, runs_scanned=84)
    )

    report = build_campaign_closeout(
        dashboard_json=dash_path,
        attribution_json=attr_path,
    )
    assert verify_campaign_closeout_report(report) is True
    assert report["campaign_progress"]["runs_completed"] == 84
    assert report["campaign_progress"]["target_runs"] == 84
    assert report["campaign_progress"]["completion_bps"] == 10_000
    assert report["campaign_progress"]["campaign_complete"] is True
    assert report["campaign_progress"]["rpc_cost_usd_micros"] == 0

    assert report["executor_gas_benchmarks"]["pbs_drill_summary"] is None
    assert report["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"] is None
    assert report["lifecycle_summary"] is None
    assert report["input_digests"]["pbs_drill"] is None
    assert report["input_digests"]["lifecycle"] is None
    assert report["input_digests"]["dashboard"]["dashboard_sha256"] is None
    assert report["input_digests"]["dashboard"]["effective_sha256"] == sha256_hex(
        dash_path.read_bytes()
    )

    md_text = render_campaign_closeout_markdown(report)
    assert "PBS drill artifact was not provided" in md_text
    assert "Lifecycle calibration artifact was not provided" in md_text
    assert "84 / 84 (100.00%, `10000` bps)" in md_text


def test_partial_complete_overtarget_progress_and_usd_micros(tmp_path: Path) -> None:
    rows = _make_receipt_rows()
    attr_path = _write_json(tmp_path / "attribution.json", _make_attribution_report(rows))

    dash_partial = _write_json(
        tmp_path / "d_partial.json",
        _make_dashboard(runs_completed=75, rpc_cost_usd="1.25"),
    )
    rep_partial = build_campaign_closeout(
        dashboard_json=dash_partial, attribution_json=attr_path, target_runs=84
    )
    assert rep_partial["campaign_progress"]["completion_bps"] == 8_928
    assert rep_partial["campaign_progress"]["campaign_complete"] is False
    assert rep_partial["campaign_progress"]["rpc_cost_usd_micros"] == 1_250_000
    assert "$1.250000" in render_campaign_closeout_markdown(rep_partial)

    dash_over = _write_json(
        tmp_path / "d_over.json",
        _make_dashboard(runs_completed=90, rpc_cost_usd="0.00"),
    )
    rep_over = build_campaign_closeout(
        dashboard_json=dash_over, attribution_json=attr_path, target_runs=84
    )
    assert rep_over["campaign_progress"]["completion_bps"] == 10_000
    assert rep_over["campaign_progress"]["campaign_complete"] is True
    assert rep_over["campaign_progress"]["rpc_cost_usd_micros"] == 0

    dash_submicro = _write_json(
        tmp_path / "d_submicro.json",
        _make_dashboard(runs_completed=75, rpc_cost_usd="0.0000001"),
    )
    with pytest.raises(ValueError, match="sub-micro"):
        build_campaign_closeout(dashboard_json=dash_submicro, attribution_json=attr_path)


def test_single_atomic_pbs_drill_and_empty_mainnet_class_edges(tmp_path: Path) -> None:
    # Wave 31/33 style PBS drill without executed_atomic_gas_used and only atomic_ekubo executed;
    # attribution has ZERO direct_eth_reth receipts so mainnet direct quantiles are None.
    rows = [
        {
            "rc": "inventory_only",
            "base_fee": 50_000_000,
            "priority_fee": 0,
            "gas_used": 180_000,
            "reth_wei": 100_000_000_000_000_000,
            "eth_wei": 112_000_000_000_000_000,
        },
        {
            "rc": "wsteth_two_hop",
            "base_fee": 700_000_000,
            "priority_fee": 200_000_000,
            "gas_used": 320_000,
            "reth_wei": 200_000_000_000_000_000,
            "eth_wei": 224_000_000_000_000_000,
        },
    ]
    dash_path = _write_json(tmp_path / "dashboard.json", _make_dashboard(runs_completed=10))
    attr_path = _write_json(tmp_path / "attribution.json", _make_attribution_report(rows))
    pbs_path = _write_json(
        tmp_path / "pbs.json",
        _make_pbs_drill_report(
            ekubo_gas=195_113,
            wsteth_gas=None,
            include_executed_atomic_map=False,
            both_natural=None,
        ),
    )

    report = build_campaign_closeout(
        dashboard_json=dash_path,
        attribution_json=attr_path,
        pbs_drill_json=pbs_path,
    )
    assert verify_campaign_closeout_report(report) is True

    reg = report["empirical_regime_validation"]
    assert reg["low_base_fee_inventory_share_bps"] == 10_000
    assert reg["mid_base_fee_inventory_share_bps"] is None
    assert reg["high_base_fee_inventory_share_bps"] == 0
    assert reg["inventory_share_rises_with_base_fee"] is False
    assert reg["high_base_fee_wsteth_receipts"] == 1
    assert reg["wsteth_eliminated_above_0_6_gwei"] is False
    assert reg["direct_zero_priority_share_bps"] is None
    assert reg["burn_size_direct_whale_share_bps"] is None
    assert reg["wsteth_vs_direct_volume_ratio"] is None

    vs = report["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"]
    assert vs["atomic_wsteth_two_hop"] is None
    assert vs["atomic_ekubo"]["executed_gas_used"] == 195_113
    assert vs["atomic_ekubo"]["mainnet_sample_count"] == 0
    assert vs["atomic_ekubo"]["delta_vs_median_gas"] is None
    assert vs["atomic_ekubo"]["savings_vs_median_bps"] is None
    assert vs["atomic_ekubo"]["beats_mainnet_min"] is None


def test_fail_closed_tamper_authority_wave35_missing_and_floats(tmp_path: Path) -> None:
    rows = _make_receipt_rows()
    dash_good = _make_dashboard()
    attr_good = _make_attribution_report(rows)
    pbs_good = _make_pbs_drill_report()
    life_good = _make_lifecycle_report()

    dash_path = _write_json(tmp_path / "dashboard.json", dash_good)
    attr_path = _write_json(tmp_path / "attribution.json", attr_good)

    # 1. Tampered dashboard_sha256
    bad_dash = copy.deepcopy(dash_good)
    bad_dash["panel_summary"]["requests_used"] = 9999
    bad_dash_path = _write_json(tmp_path / "bad_dash.json", bad_dash)
    with pytest.raises(ValueError, match="dashboard_sha256"):
        build_campaign_closeout(dashboard_json=bad_dash_path, attribution_json=attr_path)

    # 2. Dashboard authority escalation (even re-sealed!)
    esc_dash = copy.deepcopy(dash_good)
    del esc_dash["dashboard_sha256"]
    esc_dash["execution_eligible"] = True
    esc_dash["dashboard_sha256"] = compute_dashboard_sha256(esc_dash)
    esc_dash_path = _write_json(tmp_path / "esc_dash.json", esc_dash)
    with pytest.raises(ValueError, match="execution_eligible"):
        build_campaign_closeout(dashboard_json=esc_dash_path, attribution_json=attr_path)

    # 3. Dashboard nested promotion_evaluated=True
    nested_dash = copy.deepcopy(dash_good)
    del nested_dash["dashboard_sha256"]
    nested_dash["phase1_gates"]["promotion_evaluated"] = True
    nested_dash["dashboard_sha256"] = compute_dashboard_sha256(nested_dash)
    nested_dash_path = _write_json(tmp_path / "nested_dash.json", nested_dash)
    with pytest.raises(ValueError, match="promotion_evaluated"):
        build_campaign_closeout(dashboard_json=nested_dash_path, attribution_json=attr_path)

    # 4. Dashboard zero_gaps contradiction
    gap_dash = copy.deepcopy(dash_good)
    del gap_dash["dashboard_sha256"]
    gap_dash["phase1_gates"]["gates"]["zero_gaps"]["gap_count"] = 1
    gap_dash["dashboard_sha256"] = compute_dashboard_sha256(gap_dash)
    gap_dash_path = _write_json(tmp_path / "gap_dash.json", gap_dash)
    with pytest.raises(ValueError, match="zero_gaps"):
        build_campaign_closeout(dashboard_json=gap_dash_path, attribution_json=attr_path)

    # 5. Attribution missing Wave 35 matrices (valid legacy v1 report rejected by closeout!)
    legacy_attr = _make_attribution_report(rows, include_wave35=False)
    legacy_attr_path = _write_json(tmp_path / "legacy_attr.json", legacy_attr)
    with pytest.raises(ValueError, match="Wave 35"):
        build_campaign_closeout(dashboard_json=dash_path, attribution_json=legacy_attr_path)

    # 6. Attribution tampered report_sha256
    bad_attr = copy.deepcopy(attr_good)
    bad_attr["runs_scanned"] = 74
    bad_attr_path = _write_json(tmp_path / "bad_attr.json", bad_attr)
    with pytest.raises(ValueError, match="verify_campaign_attribution_report"):
        build_campaign_closeout(dashboard_json=dash_path, attribution_json=bad_attr_path)

    # 7. PBS drill tampered hash & authority escalation & forged executed_atomic_gas_used
    bad_pbs = copy.deepcopy(pbs_good)
    bad_pbs["fork_provenance"]["fork_block_number"] = 1
    bad_pbs_path = _write_json(tmp_path / "bad_pbs.json", bad_pbs)
    with pytest.raises(ValueError, match="report_sha256"):
        build_campaign_closeout(
            dashboard_json=dash_path, attribution_json=attr_path, pbs_drill_json=bad_pbs_path
        )

    forged_pbs = copy.deepcopy(pbs_good)
    del forged_pbs["report_sha256"]
    forged_pbs["summary"]["executed_atomic_gas_used"]["atomic_ekubo"] = 123_456
    forged_pbs["report_sha256"] = sha256_hex(canonical_json(forged_pbs))
    forged_pbs_path = _write_json(tmp_path / "forged_pbs.json", forged_pbs)
    with pytest.raises(ValueError, match="executed_atomic_gas_used"):
        build_campaign_closeout(
            dashboard_json=dash_path, attribution_json=attr_path, pbs_drill_json=forged_pbs_path
        )

    esc_pbs = copy.deepcopy(pbs_good)
    del esc_pbs["report_sha256"]
    esc_pbs["shadow_only"] = False
    esc_pbs["report_sha256"] = sha256_hex(canonical_json(esc_pbs))
    esc_pbs_path = _write_json(tmp_path / "esc_pbs.json", esc_pbs)
    with pytest.raises(ValueError, match="shadow_only"):
        build_campaign_closeout(
            dashboard_json=dash_path, attribution_json=attr_path, pbs_drill_json=esc_pbs_path
        )

    # 8. Lifecycle tampered model seal (even if outer report_sha256 is re-sealed!)
    bad_life = copy.deepcopy(life_good)
    del bad_life["report_sha256"]
    bad_life["lifecycle_model"]["pool_count"] = 99
    bad_life = seal_lifecycle_report(bad_life)
    bad_life_path = _write_json(tmp_path / "bad_life.json", bad_life)
    with pytest.raises(ValueError, match="verify_lifecycle_model_seal"):
        build_campaign_closeout(
            dashboard_json=dash_path, attribution_json=attr_path, lifecycle_json=bad_life_path
        )

    # 9. Float injected into dashboard JSON
    float_dash_path = tmp_path / "float_dash.json"
    float_dash_path.write_text(
        '{"schema": "oasis.reth-burn-campaign-dashboard.v1", "x": 1.5}', "utf-8"
    )
    with pytest.raises(ValueError, match="invalid strict JSON"):
        build_campaign_closeout(dashboard_json=float_dash_path, attribution_json=attr_path)


def test_symlink_overwrite_and_transactional_output_refusal(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rows = _make_receipt_rows()
    dash_path = _write_json(tmp_path / "dashboard.json", _make_dashboard())
    attr_path = _write_json(tmp_path / "attribution.json", _make_attribution_report(rows))

    # Symlink input refused
    sym_dash = tmp_path / "sym_dashboard.json"
    sym_dash.symlink_to(dash_path)
    rc = main(
        [
            "--dashboard-json",
            str(sym_dash),
            "--attribution-json",
            str(attr_path),
            "--out",
            str(tmp_path / "out1.json"),
        ]
    )
    assert rc == 2
    assert "symlink" in capsys.readouterr().err

    # Existing --out refused
    existing_out = tmp_path / "existing.json"
    existing_out.write_text("{}", "utf-8")
    rc = main(
        [
            "--dashboard-json",
            str(dash_path),
            "--attribution-json",
            str(attr_path),
            "--out",
            str(existing_out),
        ]
    )
    assert rc == 2
    assert "overwrite" in capsys.readouterr().err

    # Symlink --out refused
    sym_out = tmp_path / "sym_out.json"
    sym_out.symlink_to(tmp_path / "dangling.json")
    rc = main(
        [
            "--dashboard-json",
            str(dash_path),
            "--attribution-json",
            str(attr_path),
            "--out",
            str(sym_out),
        ]
    )
    assert rc == 2
    assert "symlink" in capsys.readouterr().err

    # Transactional check: existing --markdown-out refuses BEFORE creating --out!
    existing_md = tmp_path / "existing.md"
    existing_md.write_text("# existing\n", "utf-8")
    fresh_out = tmp_path / "should_not_be_created.json"
    rc = main(
        [
            "--dashboard-json",
            str(dash_path),
            "--attribution-json",
            str(attr_path),
            "--out",
            str(fresh_out),
            "--markdown-out",
            str(existing_md),
        ]
    )
    assert rc == 2
    assert not fresh_out.exists()
    assert "overwrite" in capsys.readouterr().err

    # Identical --out and --markdown-out refused
    same_path = tmp_path / "same.json"
    rc = main(
        [
            "--dashboard-json",
            str(dash_path),
            "--attribution-json",
            str(attr_path),
            "--out",
            str(same_path),
            "--markdown-out",
            str(same_path),
        ]
    )
    assert rc == 2
    assert not same_path.exists()
    assert "distinct" in capsys.readouterr().err


def test_verify_campaign_closeout_report_mutations(tmp_path: Path) -> None:
    rows = _make_receipt_rows()
    life_doc = _make_lifecycle_report(include_rust_parity=True)
    pbs_doc = _make_pbs_drill_report(
        lifecycle_model_sha=life_doc["lifecycle_model"]["model_sha256"]
    )
    dash_path = _write_json(tmp_path / "dashboard.json", _make_dashboard())
    attr_path = _write_json(tmp_path / "attribution.json", _make_attribution_report(rows))
    pbs_path = _write_json(tmp_path / "pbs.json", pbs_doc)
    life_path = _write_json(tmp_path / "life.json", life_doc)

    report = build_campaign_closeout(
        dashboard_json=dash_path,
        attribution_json=attr_path,
        pbs_drill_json=pbs_path,
        lifecycle_json=life_path,
    )
    assert verify_campaign_closeout_report(report) is True

    # Unsealed mutation rejected
    tampered = copy.deepcopy(report)
    tampered["campaign_progress"]["runs_completed"] = 76
    assert verify_campaign_closeout_report(tampered) is False
    with pytest.raises(ValueError, match="unverified"):
        render_campaign_closeout_markdown(tampered)

    # Re-sealed invariant violations rejected
    def _reseal(mutator: Any) -> dict[str, Any]:
        clone = copy.deepcopy(report)
        mutator(clone)
        return seal_campaign_closeout_report(clone)

    # Wrong completion_bps
    assert (
        verify_campaign_closeout_report(
            _reseal(lambda r: r["campaign_progress"].__setitem__("completion_bps", 9_000))
        )
        is False
    )
    # Wrong beats_mainnet_min
    assert (
        verify_campaign_closeout_report(
            _reseal(
                lambda r: r["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"][
                    "atomic_wsteth_two_hop"
                ].__setitem__("beats_mainnet_min", False)
            )
        )
        is False
    )
    # Unreduced fraction ratio (6/20 instead of 3/10)
    assert (
        verify_campaign_closeout_report(
            _reseal(
                lambda r: r["empirical_regime_validation"].__setitem__(
                    "wsteth_vs_direct_volume_ratio", {"numerator": 6, "denominator": 20}
                )
            )
        )
        is False
    )
    # Authority escalation in safety_and_gate_status
    assert (
        verify_campaign_closeout_report(
            _reseal(
                lambda r: r["safety_and_gate_status"].__setitem__(
                    "static_three_pool_5bps_gate_status", "passed"
                )
            )
        )
        is False
    )
    assert (
        verify_campaign_closeout_report(
            _reseal(lambda r: r.__setitem__("execution_eligible", True))
        )
        is False
    )
    # Float injected
    float_rep = copy.deepcopy(report)
    float_rep["campaign_progress"]["completion_bps"] = 8928.0
    assert verify_campaign_closeout_report(float_rep) is False
    # Tampered lifecycle rust_parity mismatches_count
    assert (
        verify_campaign_closeout_report(
            _reseal(
                lambda r: r["lifecycle_summary"]["rust_parity"].__setitem__("mismatches_count", 1)
            )
        )
        is False
    )


def test_empty_attribution_and_invalid_target_runs_cli(tmp_path: Path) -> None:
    dash_path = _write_json(tmp_path / "dashboard.json", _make_dashboard(runs_completed=0))
    attr_path = _write_json(tmp_path / "attribution.json", _make_attribution_report([]))
    report = build_campaign_closeout(dashboard_json=dash_path, attribution_json=attr_path)
    assert verify_campaign_closeout_report(report) is True
    assert report["campaign_progress"]["completion_bps"] == 0
    assert report["campaign_progress"]["campaign_complete"] is False
    reg = report["empirical_regime_validation"]
    assert reg["low_base_fee_inventory_share_bps"] is None
    assert reg["mid_base_fee_inventory_share_bps"] is None
    assert reg["high_base_fee_inventory_share_bps"] is None
    assert reg["inventory_share_rises_with_base_fee"] is None
    assert reg["wsteth_eliminated_above_0_6_gwei"] is None
    assert reg["wsteth_vs_direct_volume_ratio"] is None

    for bad_target in ("0", "-1", "+84", "84.0", "084"):
        with pytest.raises(SystemExit) as exc_info:
            main(
                [
                    "--dashboard-json",
                    str(dash_path),
                    "--attribution-json",
                    str(attr_path),
                    "--out",
                    str(tmp_path / f"out_{bad_target}.json"),
                    "--target-runs",
                    bad_target,
                ]
            )
        assert exc_info.value.code == 2


def test_wave38_three_path_pbs_drill_closeout_and_markdown(tmp_path: Path) -> None:
    rows = _make_receipt_rows()
    lifecycle_doc = _make_lifecycle_report(include_rust_parity=True)
    pbs_doc = _make_pbs_drill_report(
        ekubo_gas=195_113,
        wsteth_gas=272_340,
        inventory_gas=105_432,
        include_executed_atomic_map=True,
        include_wave38_summary_keys=True,
        use_execution_executed_shape=True,
        dust_sentinel_preserved=True,
        both_natural=True,
        lifecycle_model_sha=lifecycle_doc["lifecycle_model"]["model_sha256"],
    )
    dash_path = _write_json(tmp_path / "dashboard.json", _make_dashboard(runs_completed=84))
    attr_path = _write_json(
        tmp_path / "attribution.json", _make_attribution_report(rows, runs_scanned=84)
    )
    pbs_path = _write_json(tmp_path / "pbs_w38.json", pbs_doc)
    life_path = _write_json(tmp_path / "life.json", lifecycle_doc)

    report = build_campaign_closeout(
        dashboard_json=dash_path,
        attribution_json=attr_path,
        pbs_drill_json=pbs_path,
        lifecycle_json=life_path,
    )
    _assert_no_floats(report)
    assert verify_campaign_closeout_report(report) is True

    gas = report["executor_gas_benchmarks"]
    pbs_sum = gas["pbs_drill_summary"]
    assert pbs_sum["both_atomic_paths_executed_onchain"] is True
    assert pbs_sum["all_three_paths_executed_onchain"] is True
    assert pbs_sum["executed_inventory_gas_used"] == 105_432

    vs = gas["osaka_anvil_vs_mainnet"]
    assert set(vs) == {"atomic_ekubo", "atomic_wsteth_two_hop", "inventory"}
    inv_cmp = vs["inventory"]
    assert inv_cmp["executor_mode"] == "inventory"
    assert inv_cmp["mainnet_route_class"] == "inventory_only"
    assert inv_cmp["executed_gas_used"] == 105_432
    assert inv_cmp["executed_scenarios"] == ["regime_high_base_fee_inventory"]
    assert inv_cmp["mainnet_sample_count"] == 15
    assert inv_cmp["mainnet_min_gas"] == 137_149
    assert inv_cmp["mainnet_p25_gas"] == 257_149
    assert inv_cmp["mainnet_median_gas"] == 300_000
    assert inv_cmp["delta_vs_median_gas"] == -194_568
    assert inv_cmp["savings_vs_median_bps"] == 6_485
    assert inv_cmp["delta_vs_p25_gas"] == -151_717
    assert inv_cmp["savings_vs_p25_bps"] == 5_899
    assert inv_cmp["delta_vs_min_gas"] == -31_717
    assert inv_cmp["savings_vs_min_bps"] == 2_312
    assert inv_cmp["beats_mainnet_min"] is True

    md_text = render_campaign_closeout_markdown(report)
    assert "All Three Paths Executed On-Chain: `true`" in md_text
    assert "`inventory` (`OasisInventoryBurnExecutor`)" in md_text
    assert "`inventory_only`" in md_text
    assert "105,432" in md_text
    assert "64.85%" in md_text
    assert "-31,717" in md_text


def test_wave38_three_path_compat_and_edge_cases(tmp_path: Path) -> None:
    rows = _make_receipt_rows()
    dash_path = _write_json(tmp_path / "dashboard.json", _make_dashboard())
    attr_path = _write_json(tmp_path / "attribution.json", _make_attribution_report(rows))

    # 1. Legacy Wave 36 PBS drill (no inventory execution) emits all_three=False, inv_gas=None,
    #    and 2 keys in osaka_anvil_vs_mainnet.
    pbs_w36 = _write_json(tmp_path / "pbs_w36.json", _make_pbs_drill_report())
    rep_from_w36 = build_campaign_closeout(
        dashboard_json=dash_path, attribution_json=attr_path, pbs_drill_json=pbs_w36
    )
    assert verify_campaign_closeout_report(rep_from_w36) is True
    assert (
        rep_from_w36["executor_gas_benchmarks"]["pbs_drill_summary"][
            "all_three_paths_executed_onchain"
        ]
        is False
    )
    assert (
        rep_from_w36["executor_gas_benchmarks"]["pbs_drill_summary"]["executed_inventory_gas_used"]
        is None
    )
    assert set(rep_from_w36["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"]) == {
        "atomic_ekubo",
        "atomic_wsteth_two_hop",
    }

    # 2. Legacy sealed Wave 36 closeout JSON (16-key pbs_drill_summary, 2-key vs_mainnet) still
    #    verifies fail-closed and renders clean Markdown!
    legacy_closeout = copy.deepcopy(rep_from_w36)
    del legacy_closeout["executor_gas_benchmarks"]["pbs_drill_summary"][
        "all_three_paths_executed_onchain"
    ]
    del legacy_closeout["executor_gas_benchmarks"]["pbs_drill_summary"][
        "executed_inventory_gas_used"
    ]
    legacy_closeout = seal_campaign_closeout_report(legacy_closeout)
    assert verify_campaign_closeout_report(legacy_closeout) is True
    assert "All Three Paths Executed On-Chain: `false`" in render_campaign_closeout_markdown(
        legacy_closeout
    )

    # 3. Scenario-only inventory execution (summary omits Wave 38 keys) still extracts gas cleanly.
    pbs_scen_only = _write_json(
        tmp_path / "pbs_scen_only.json",
        _make_pbs_drill_report(
            inventory_gas=105_432,
            include_wave38_summary_keys=False,
            use_execution_executed_shape=True,
        ),
    )
    rep_scen_only = build_campaign_closeout(
        dashboard_json=dash_path, attribution_json=attr_path, pbs_drill_json=pbs_scen_only
    )
    assert verify_campaign_closeout_report(rep_scen_only) is True
    assert (
        rep_scen_only["executor_gas_benchmarks"]["pbs_drill_summary"][
            "all_three_paths_executed_onchain"
        ]
        is True
    )
    assert (
        rep_scen_only["executor_gas_benchmarks"]["pbs_drill_summary"]["executed_inventory_gas_used"]
        == 105_432
    )
    assert (
        rep_scen_only["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"]["inventory"][
            "executed_gas_used"
        ]
        == 105_432
    )

    # 4. Inventory executed on-chain but attribution has ZERO inventory_only receipts (n=0) ->
    #    pbs_drill_summary records executed_inventory_gas_used, while osaka_anvil_vs_mainnet omits
    #    inventory (2 keys) and verifies cleanly.
    no_inv_rows = [r for r in rows if r["rc"] != "inventory_only"]
    attr_no_inv = _write_json(tmp_path / "attr_no_inv.json", _make_attribution_report(no_inv_rows))
    pbs_w38 = _write_json(
        tmp_path / "pbs_w38.json",
        _make_pbs_drill_report(
            inventory_gas=105_432,
            include_wave38_summary_keys=True,
            use_execution_executed_shape=True,
        ),
    )
    rep_no_inv_mainnet = build_campaign_closeout(
        dashboard_json=dash_path, attribution_json=attr_no_inv, pbs_drill_json=pbs_w38
    )
    assert verify_campaign_closeout_report(rep_no_inv_mainnet) is True
    assert (
        rep_no_inv_mainnet["executor_gas_benchmarks"]["pbs_drill_summary"][
            "all_three_paths_executed_onchain"
        ]
        is True
    )
    assert (
        rep_no_inv_mainnet["executor_gas_benchmarks"]["pbs_drill_summary"][
            "executed_inventory_gas_used"
        ]
        == 105_432
    )
    assert set(rep_no_inv_mainnet["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"]) == {
        "atomic_ekubo",
        "atomic_wsteth_two_hop",
    }

    # 5. Inventory + 1 atomic path only -> both_atomic=False, all_three=False, but inventory
    #    benchmark is still computed when inventory_only.n > 0.
    pbs_partial = _write_json(
        tmp_path / "pbs_partial.json",
        _make_pbs_drill_report(
            ekubo_gas=195_113,
            wsteth_gas=None,
            inventory_gas=105_432,
            include_wave38_summary_keys=True,
            use_execution_executed_shape=True,
        ),
    )
    rep_partial = build_campaign_closeout(
        dashboard_json=dash_path, attribution_json=attr_path, pbs_drill_json=pbs_partial
    )
    assert verify_campaign_closeout_report(rep_partial) is True
    pbs_partial_sum = rep_partial["executor_gas_benchmarks"]["pbs_drill_summary"]
    assert pbs_partial_sum["both_atomic_paths_executed_onchain"] is False
    assert pbs_partial_sum["all_three_paths_executed_onchain"] is False
    assert pbs_partial_sum["executed_inventory_gas_used"] == 105_432
    assert set(rep_partial["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"]) == {
        "atomic_ekubo",
        "atomic_wsteth_two_hop",
        "inventory",
    }
    assert (
        rep_partial["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"]["atomic_wsteth_two_hop"]
        is None
    )


def test_wave38_three_path_fail_closed_tamper_and_mismatch_matrix(tmp_path: Path) -> None:
    rows = _make_receipt_rows()
    dash_path = _write_json(tmp_path / "dashboard.json", _make_dashboard())
    attr_path = _write_json(tmp_path / "attribution.json", _make_attribution_report(rows))
    pbs_good = _make_pbs_drill_report(
        inventory_gas=105_432,
        include_wave38_summary_keys=True,
        use_execution_executed_shape=True,
        dust_sentinel_preserved=True,
    )

    def _reseal_pbs(mutator: Any) -> Path:
        clone = copy.deepcopy(pbs_good)
        del clone["report_sha256"]
        mutator(clone)
        clone["report_sha256"] = sha256_hex(canonical_json(clone))
        return _write_json(tmp_path / f"pbs_bad_{clone['report_sha256'][:10]}.json", clone)

    # 1. summary.executed_inventory_gas_used mismatches scenario execution.gas_used
    bad_mismatch = _reseal_pbs(
        lambda d: d["summary"].__setitem__("executed_inventory_gas_used", 105_999)
    )
    with pytest.raises(ValueError, match="executed_inventory_gas_used"):
        build_campaign_closeout(
            dashboard_json=dash_path, attribution_json=attr_path, pbs_drill_json=bad_mismatch
        )

    # 2. summary.executed_inventory_gas_used null despite verified execution
    bad_null_inv = _reseal_pbs(
        lambda d: d["summary"].__setitem__("executed_inventory_gas_used", None)
    )
    with pytest.raises(ValueError, match="executed_inventory_gas_used"):
        build_campaign_closeout(
            dashboard_json=dash_path, attribution_json=attr_path, pbs_drill_json=bad_null_inv
        )

    # 3. summary.executed_inventory_gas_used declared when inventory was NOT executed
    pbs_w36_forged = _make_pbs_drill_report(inventory_gas=None, include_wave38_summary_keys=False)
    del pbs_w36_forged["report_sha256"]
    pbs_w36_forged["summary"]["executed_inventory_gas_used"] = 105_432
    pbs_w36_forged["report_sha256"] = sha256_hex(canonical_json(pbs_w36_forged))
    bad_forged_inv = _write_json(tmp_path / "pbs_forged_inv.json", pbs_w36_forged)
    with pytest.raises(ValueError, match="executed_inventory_gas_used"):
        build_campaign_closeout(
            dashboard_json=dash_path, attribution_json=attr_path, pbs_drill_json=bad_forged_inv
        )

    # 4. all_three_paths_executed_onchain lies (False when all 3 executed)
    bad_all_three_false = _reseal_pbs(
        lambda d: d["summary"].__setitem__("all_three_paths_executed_onchain", False)
    )
    with pytest.raises(ValueError, match="all_three_paths_executed_onchain"):
        build_campaign_closeout(
            dashboard_json=dash_path,
            attribution_json=attr_path,
            pbs_drill_json=bad_all_three_false,
        )

    # 5. Non-zero residual in inventory execution rejects claimed executed_inventory_gas_used
    def _set_nonzero_residual(doc: dict[str, Any]) -> None:
        inv_exec = doc["scenarios"]["regime_high_base_fee_inventory"]["execution"]
        inv_exec["residuals_wei"]["executor_eth"] = 1

    bad_residual = _reseal_pbs(_set_nonzero_residual)
    with pytest.raises(ValueError, match="executed_inventory_gas_used"):
        build_campaign_closeout(
            dashboard_json=dash_path, attribution_json=attr_path, pbs_drill_json=bad_residual
        )

    # 6. dust_sentinel_preserved=False rejects claimed executed_inventory_gas_used
    bad_sentinel = _reseal_pbs(
        lambda d: d["scenarios"]["regime_high_base_fee_inventory"]["execution"].__setitem__(
            "dust_sentinel_preserved", False
        )
    )
    with pytest.raises(ValueError, match="executed_inventory_gas_used"):
        build_campaign_closeout(
            dashboard_json=dash_path, attribution_json=attr_path, pbs_drill_json=bad_sentinel
        )

    # 7. Conflicting execution_executed=True and execution.executed_on_fork=False
    bad_exec_conflict = _reseal_pbs(
        lambda d: d["scenarios"]["regime_high_base_fee_inventory"]["execution"].__setitem__(
            "executed_on_fork", False
        )
    )
    with pytest.raises(ValueError, match="execution_executed conflicts"):
        build_campaign_closeout(
            dashboard_json=dash_path, attribution_json=attr_path, pbs_drill_json=bad_exec_conflict
        )

    # 8. Re-sealed Wave 38 closeout mutations fail verify_campaign_closeout_report
    good_pbs_path = _write_json(tmp_path / "pbs_good_w38.json", pbs_good)
    report = build_campaign_closeout(
        dashboard_json=dash_path, attribution_json=attr_path, pbs_drill_json=good_pbs_path
    )
    assert verify_campaign_closeout_report(report) is True

    def _reseal_closeout(mutator: Any) -> dict[str, Any]:
        clone = copy.deepcopy(report)
        mutator(clone)
        return seal_campaign_closeout_report(clone)

    # Tampered inventory beats_mainnet_min
    assert (
        verify_campaign_closeout_report(
            _reseal_closeout(
                lambda r: r["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"][
                    "inventory"
                ].__setitem__("beats_mainnet_min", False)
            )
        )
        is False
    )
    # Tampered inventory savings_vs_min_bps
    assert (
        verify_campaign_closeout_report(
            _reseal_closeout(
                lambda r: r["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"][
                    "inventory"
                ].__setitem__("savings_vs_min_bps", 9_999)
            )
        )
        is False
    )
    # Missing inventory comparison when executed_inventory_gas_used is set and mainnet n > 0
    assert (
        verify_campaign_closeout_report(
            _reseal_closeout(
                lambda r: r["executor_gas_benchmarks"]["osaka_anvil_vs_mainnet"].pop("inventory")
            )
        )
        is False
    )
    # Half-migrated 17-key pbs_drill_summary
    assert (
        verify_campaign_closeout_report(
            _reseal_closeout(
                lambda r: r["executor_gas_benchmarks"]["pbs_drill_summary"].pop(
                    "all_three_paths_executed_onchain"
                )
            )
        )
        is False
    )
    # Legacy 16-key pbs_drill_summary with spurious inventory in osaka_anvil_vs_mainnet
    assert (
        verify_campaign_closeout_report(
            _reseal_closeout(
                lambda r: (
                    r["executor_gas_benchmarks"]["pbs_drill_summary"].pop(
                        "all_three_paths_executed_onchain"
                    ),
                    r["executor_gas_benchmarks"]["pbs_drill_summary"].pop(
                        "executed_inventory_gas_used"
                    ),
                )
            )
        )
        is False
    )
    # Tampered all_three_paths_executed_onchain
    assert (
        verify_campaign_closeout_report(
            _reseal_closeout(
                lambda r: r["executor_gas_benchmarks"]["pbs_drill_summary"].__setitem__(
                    "all_three_paths_executed_onchain", False
                )
            )
        )
        is False
    )
    # Bool executed_inventory_gas_used
    assert (
        verify_campaign_closeout_report(
            _reseal_closeout(
                lambda r: r["executor_gas_benchmarks"]["pbs_drill_summary"].__setitem__(
                    "executed_inventory_gas_used", True
                )
            )
        )
        is False
    )


# ---------------------------------------------------------------------------
# Wave 41: Full 7.00-Day (84/84) Window Certification & Packed PBS Drill Paths
# ---------------------------------------------------------------------------


def test_wave41_seven_day_window_certification_true_and_in_progress_and_markdown(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rows = _make_receipt_rows()
    attr_path = _write_json(tmp_path / "attr_w41.json", _make_attribution_report(rows))

    # 1. Exact 604,800s boundary + 84/84 runs + 0 gaps -> CERTIFIED YES!
    dash_cert = _make_dashboard(runs_completed=84, dashboard_target=84, zero_gap_passed=True)
    del dash_cert["dashboard_sha256"]
    dash_cert["phase1_gates"]["gates"]["campaign_runs_completed"]["forward_event_span_seconds"] = (
        604_800
    )
    dash_cert["dashboard_sha256"] = compute_dashboard_sha256(dash_cert)
    dash_cert_path = _write_json(tmp_path / "dash_cert_604800.json", dash_cert)

    out_json = tmp_path / "closeout_w41_cert.json"
    out_md = tmp_path / "closeout_w41_cert.md"
    assert (
        main(
            [
                "--dashboard-json",
                str(dash_cert_path),
                "--attribution-json",
                str(attr_path),
                "--out",
                str(out_json),
                "--markdown-out",
                str(out_md),
            ]
        )
        == 0
    )
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["forward_event_span_seconds"] == 604_800
    assert stdout_doc["seven_day_window_satisfied"] is True

    rep_cert = json.loads(out_json.read_bytes())
    assert verify_campaign_closeout_report(rep_cert) is True
    prog = rep_cert["campaign_progress"]
    assert prog["runs_completed"] == 84
    assert prog["target_runs"] == 84
    assert prog["zero_gap_verified"] is True
    assert prog["forward_event_span_seconds"] == 604_800
    assert prog["seven_day_window_satisfied"] is True

    md_cert = out_md.read_text(encoding="utf-8")
    assert "7.00-Day Window Certified: YES (604,800+ s, 84/84 runs, 0 gaps)" in md_cert
    assert "| 7.00-Day Window Certified | YES (604,800+ s, 84/84 runs, 0 gaps) |" in md_cert
    assert "| Forward Event Span | 7d 0h 0m (7.00 days, 604,800 s) |" in md_cert
    assert md_cert == render_campaign_closeout_markdown(rep_cert)

    # 2. 1 second shy (604,799s) with 84/84 runs -> IN_PROGRESS (seven_day_window_satisfied=False).
    dash_shy = _make_dashboard(runs_completed=84, dashboard_target=84, zero_gap_passed=True)
    del dash_shy["dashboard_sha256"]
    dash_shy["panel_summary"]["forward_event_span_seconds"] = 604_799
    dash_shy["dashboard_sha256"] = compute_dashboard_sha256(dash_shy)
    dash_shy_path = _write_json(tmp_path / "dash_shy_604799.json", dash_shy)
    rep_shy = build_campaign_closeout(dashboard_json=dash_shy_path, attribution_json=attr_path)
    assert verify_campaign_closeout_report(rep_shy) is True
    assert rep_shy["campaign_progress"]["forward_event_span_seconds"] == 604_799
    assert rep_shy["campaign_progress"]["seven_day_window_satisfied"] is False
    md_shy = render_campaign_closeout_markdown(rep_shy)
    assert "7.00-Day Window Certified: IN_PROGRESS" in md_shy
    assert "6d 23h 59m 59s (6.99 days, 604,799 s)" in md_shy

    # 3. 83/84 runs with 603,900s (Run 83 Wave 40 snapshot) -> IN_PROGRESS.
    dash_83 = _make_dashboard(runs_completed=83, dashboard_target=84, zero_gap_passed=True)
    del dash_83["dashboard_sha256"]
    dash_83["forward_event_span_seconds"] = 603_900
    dash_83["dashboard_sha256"] = compute_dashboard_sha256(dash_83)
    dash_83_path = _write_json(tmp_path / "dash_83.json", dash_83)
    rep_83 = build_campaign_closeout(dashboard_json=dash_83_path, attribution_json=attr_path)
    assert verify_campaign_closeout_report(rep_83) is True
    assert rep_83["campaign_progress"]["forward_event_span_seconds"] == 603_900
    assert rep_83["campaign_progress"]["seven_day_window_satisfied"] is False
    assert "6d 23h 45m (6.98 days, 603,900 s)" in render_campaign_closeout_markdown(rep_83)

    # 4. 84/84 runs + 610,000s span BUT zero_gap_verified=False -> NOT certified!
    dash_gap = _make_dashboard(
        runs_completed=84, dashboard_target=84, zero_gap_passed=False, gap_count=1
    )
    del dash_gap["dashboard_sha256"]
    dash_gap["phase1_gates"]["gates"]["campaign_runs_completed"]["forward_event_span_seconds"] = (
        610_000
    )
    dash_gap["dashboard_sha256"] = compute_dashboard_sha256(dash_gap)
    dash_gap_path = _write_json(tmp_path / "dash_gap.json", dash_gap)
    rep_gap = build_campaign_closeout(dashboard_json=dash_gap_path, attribution_json=attr_path)
    assert verify_campaign_closeout_report(rep_gap) is True
    assert rep_gap["campaign_progress"]["forward_event_span_seconds"] == 610_000
    assert rep_gap["campaign_progress"]["seven_day_window_satisfied"] is False

    # 5. Legacy synthetic dashboard omitting forward_event_span_seconds -> None & False.
    dash_legacy_path = _write_json(
        tmp_path / "dash_legacy_84.json",
        _make_dashboard(runs_completed=84, dashboard_target=84, zero_gap_passed=True),
    )
    rep_no_span = build_campaign_closeout(
        dashboard_json=dash_legacy_path, attribution_json=attr_path
    )
    assert verify_campaign_closeout_report(rep_no_span) is True
    assert rep_no_span["campaign_progress"]["forward_event_span_seconds"] is None
    assert rep_no_span["campaign_progress"]["seven_day_window_satisfied"] is False

    # 6. Legacy sealed Wave 36-40 16-key campaign_progress verifies & renders cleanly!
    legacy_16 = copy.deepcopy(rep_no_span)
    del legacy_16["campaign_progress"]["forward_event_span_seconds"]
    del legacy_16["campaign_progress"]["seven_day_window_satisfied"]
    legacy_16 = seal_campaign_closeout_report(legacy_16)
    assert verify_campaign_closeout_report(legacy_16) is True
    md_legacy = render_campaign_closeout_markdown(legacy_16)
    assert "7.00-Day Window Certified: IN_PROGRESS" in md_legacy
    assert "| Forward Event Span | N/A |" in md_legacy


def test_wave41_seven_day_window_fail_closed_tamper_and_packed_pbs_paths(tmp_path: Path) -> None:
    rows = _make_receipt_rows()
    attr_path = _write_json(tmp_path / "attr_w41_t.json", _make_attribution_report(rows))

    # 1. Conflicting forward_event_span_seconds across dashboard sections fails closed.
    dash_conflict = _make_dashboard(runs_completed=84, dashboard_target=84, zero_gap_passed=True)
    del dash_conflict["dashboard_sha256"]
    dash_conflict["phase1_gates"]["gates"]["campaign_runs_completed"][
        "forward_event_span_seconds"
    ] = 604_800
    dash_conflict["panel_summary"]["forward_event_span_seconds"] = 603_900
    dash_conflict["dashboard_sha256"] = compute_dashboard_sha256(dash_conflict)
    dash_conflict_path = _write_json(tmp_path / "dash_conflict.json", dash_conflict)
    with pytest.raises(ValueError, match="disagrees with"):
        build_campaign_closeout(dashboard_json=dash_conflict_path, attribution_json=attr_path)

    # 2. Invalid types (bool, negative) in dashboard forward_event_span_seconds fail closed.
    for bad_label, bad_val in (("bool", True), ("neg", -1)):
        dash_bad = _make_dashboard(runs_completed=84, dashboard_target=84, zero_gap_passed=True)
        del dash_bad["dashboard_sha256"]
        dash_bad["phase1_gates"]["gates"]["campaign_runs_completed"][
            "forward_event_span_seconds"
        ] = bad_val
        dash_bad["dashboard_sha256"] = compute_dashboard_sha256(dash_bad)
        bad_path = _write_json(tmp_path / f"dash_bad_{bad_label}.json", dash_bad)
        with pytest.raises(ValueError, match="forward_event_span_seconds"):
            build_campaign_closeout(dashboard_json=bad_path, attribution_json=attr_path)

    # 3. Track 1 packed atomic & inventory PBS drill paths + calldata_bytes accepted cleanly!
    dash_cert = _make_dashboard(runs_completed=84, dashboard_target=84, zero_gap_passed=True)
    del dash_cert["dashboard_sha256"]
    dash_cert["phase1_gates"]["gates"]["campaign_runs_completed"]["forward_event_span_seconds"] = (
        606_600
    )
    dash_cert["dashboard_sha256"] = compute_dashboard_sha256(dash_cert)
    dash_cert_path = _write_json(tmp_path / "dash_cert_packed.json", dash_cert)

    pbs_packed = _make_pbs_drill_report(
        ekubo_gas=191_800,
        wsteth_gas=254_100,
        inventory_gas=146_900,
        include_wave38_summary_keys=True,
        use_execution_executed_shape=True,
        dust_sentinel_preserved=True,
    )
    del pbs_packed["report_sha256"]
    pbs_packed["scenarios"]["regime_normal_base_fee"]["execution"]["path"] = (
        "executeAtomicBurnEkuboPacked"
    )
    pbs_packed["scenarios"]["regime_normal_base_fee"]["execution"]["calldata_bytes"] = 100
    pbs_packed["scenarios"]["regime_explicit_secondary_atomic"]["execution"]["path"] = (
        "executeAtomicBurnWstethTwoHopPacked"
    )
    pbs_packed["scenarios"]["regime_explicit_secondary_atomic"]["execution"]["calldata_bytes"] = 196
    pbs_packed["scenarios"]["regime_high_base_fee_inventory"]["execution"]["path"] = (
        "executeInventoryBurnPacked"
    )
    pbs_packed["scenarios"]["regime_high_base_fee_inventory"]["execution"]["calldata_bytes"] = 68
    pbs_packed["report_sha256"] = sha256_hex(canonical_json(pbs_packed))
    pbs_packed_path = _write_json(tmp_path / "pbs_packed.json", pbs_packed)

    rep_packed = build_campaign_closeout(
        dashboard_json=dash_cert_path,
        attribution_json=attr_path,
        pbs_drill_json=pbs_packed_path,
    )
    assert verify_campaign_closeout_report(rep_packed) is True
    assert rep_packed["campaign_progress"]["seven_day_window_satisfied"] is True
    assert (
        rep_packed["executor_gas_benchmarks"]["pbs_drill_summary"][
            "all_three_paths_executed_onchain"
        ]
        is True
    )
    assert (
        rep_packed["executor_gas_benchmarks"]["pbs_drill_summary"]["executed_atomic_gas_used"][
            "atomic_ekubo"
        ]
        == 191_800
    )
    assert (
        rep_packed["executor_gas_benchmarks"]["pbs_drill_summary"]["executed_atomic_gas_used"][
            "atomic_wsteth_two_hop"
        ]
        == 254_100
    )
    assert (
        rep_packed["executor_gas_benchmarks"]["pbs_drill_summary"]["executed_inventory_gas_used"]
        == 146_900
    )

    # 4. Malformed calldata_bytes (< 4) or empty path fails closed.
    bad_calldata = copy.deepcopy(pbs_packed)
    del bad_calldata["report_sha256"]
    bad_calldata["scenarios"]["regime_explicit_secondary_atomic"]["execution"]["calldata_bytes"] = 3
    bad_calldata["report_sha256"] = sha256_hex(canonical_json(bad_calldata))
    bad_calldata_path = _write_json(tmp_path / "pbs_bad_calldata.json", bad_calldata)
    with pytest.raises(ValueError, match="calldata_bytes"):
        build_campaign_closeout(
            dashboard_json=dash_cert_path,
            attribution_json=attr_path,
            pbs_drill_json=bad_calldata_path,
        )

    # 5. Re-sealed Wave 41 campaign_progress tamper matrix fails verify_campaign_closeout_report.
    def _reseal_w41(mutator: Any) -> dict[str, Any]:
        clone = copy.deepcopy(rep_packed)
        mutator(clone)
        return seal_campaign_closeout_report(clone)

    # Lie seven_day_window_satisfied=False when satisfied
    assert (
        verify_campaign_closeout_report(
            _reseal_w41(
                lambda r: r["campaign_progress"].__setitem__("seven_day_window_satisfied", False)
            )
        )
        is False
    )
    # Lie seven_day_window_satisfied=True when span < 604,800
    assert (
        verify_campaign_closeout_report(
            _reseal_w41(
                lambda r: r["campaign_progress"].__setitem__("forward_event_span_seconds", 604_799)
            )
        )
        is False
    )
    # Lie seven_day_window_satisfied=True when span is None
    assert (
        verify_campaign_closeout_report(
            _reseal_w41(
                lambda r: r["campaign_progress"].__setitem__("forward_event_span_seconds", None)
            )
        )
        is False
    )
    # Lie seven_day_window_satisfied=True when zero_gap_verified=False
    assert (
        verify_campaign_closeout_report(
            _reseal_w41(lambda r: r["campaign_progress"].__setitem__("zero_gap_verified", False))
        )
        is False
    )
    # Half-migrated 17-key campaign_progress (missing seven_day_window_satisfied)
    assert (
        verify_campaign_closeout_report(
            _reseal_w41(lambda r: r["campaign_progress"].pop("seven_day_window_satisfied"))
        )
        is False
    )
    # Bool forward_event_span_seconds
    assert (
        verify_campaign_closeout_report(
            _reseal_w41(
                lambda r: r["campaign_progress"].__setitem__("forward_event_span_seconds", True)
            )
        )
        is False
    )
    # Negative forward_event_span_seconds
    assert (
        verify_campaign_closeout_report(
            _reseal_w41(
                lambda r: (
                    r["campaign_progress"].__setitem__("forward_event_span_seconds", -10),
                    r["campaign_progress"].__setitem__("seven_day_window_satisfied", False),
                )
            )
        )
        is False
    )
