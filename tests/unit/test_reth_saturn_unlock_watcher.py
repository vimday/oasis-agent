"""Unit tests for the Saturn-1 Exit-Queue Unlock Watcher & Multi-Snapshot Beacon Delta Diff."""

import ast
import copy
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from eth_hash.auto import keccak

from oasis_agent.fastpath import reth_saturn_unlock_calendar as cal
from oasis_agent.fastpath import reth_saturn_unlock_watcher as watcher
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import probe_reth_beacon_unlock_countdown as bprobe
from scripts import probe_reth_saturn_exit_unlocks as exit_probe
from scripts import run_reth_saturn_unlock_watcher as cli

ETH = 10**18
GWEI = 10**9

GENESIS_TIME = cal.MAINNET_GENESIS_TIME
GENESIS_ROOT = cal.MAINNET_GENESIS_VALIDATORS_ROOT

# Real Wave 50 Mainnet Beacon head (2026-12-31T03:33:35Z, slot 15_988_666 -> epoch 499_645).
MAINNET_HEAD_SLOT_T0 = 15_988_666
MAINNET_HEAD_SLOT_T1 = 15_989_376  # +710 slots (+8,520s) matching Wave 51 Proof 3
EPOCH_CLUSTER_JAN12 = 502_535  # 2027-01-12T23:44:23Z
EPOCH_CLUSTER_JAN14 = 502_841  # 2027-01-14T08:22:47Z
EPOCH_CLUSTER_SLASHED = 505_022  # 2027-01-24T01:01:11Z

# Deterministic low-entropy synthetic addresses mirroring the Saturn-1 clusters.
MP_JAN12 = "0x3fe49eae" + "0" * 32
MP_JAN14 = "0x39c3911c" + "0" * 32
MP_SLASHED = "0x5061840c" + "0" * 32
MP_EXTRA = "0x001026c7" + "0" * 32


def _addr(n: int) -> str:
    return f"0x{n:040x}"


def _pubkey(seed: int) -> str:
    raw = keccak(f"watcher-pk-{seed}".encode()) + keccak(f"watcher-pk-tail-{seed}".encode())[:16]
    return "0x" + raw.hex()


def _cred_01(mp_addr: str) -> str:
    return f"0x01{'0' * 22}{mp_addr[2:]}"


def _cred_02(mp_addr: str) -> str:
    return f"0x02{'0' * 22}{mp_addr[2:]}"


class _FakeClock:
    def __init__(self, start_ms: int = 1_798_688_000_000) -> None:
        self.now_ms = start_ms

    def __call__(self) -> int:
        return self.now_ms

    def sleep(self, wait_ms: int) -> None:
        self.now_ms += wait_ms


def _exit_val(vid: int, pubkey: str | None, *, locked: bool = False) -> dict[str, Any]:
    return {
        "validator_id": vid,
        "pubkey_hex": pubkey,
        "exiting": True,
        "locked": locked,
        "exit_balance": "0",
        "withdrawable_epoch": "0",
    }


def _beacon_val(
    *,
    index: int,
    pubkey: str,
    withdrawal_credentials: str,
    status: str,
    withdrawable_epoch: int,
    exit_epoch: int | None = None,
    activation_epoch: int = 200_000,
    balance_gwei: int = 32 * GWEI,
    slashed: bool = False,
) -> dict[str, Any]:
    if exit_epoch is not None:
        ex_ep = exit_epoch
    elif withdrawable_epoch != cal.FAR_FUTURE_EPOCH:
        ex_ep = withdrawable_epoch - 256
    else:
        ex_ep = cal.FAR_FUTURE_EPOCH
    return {
        "index": str(index),
        "balance": str(balance_gwei),
        "status": status,
        "validator": {
            "pubkey": pubkey,
            "withdrawal_credentials": withdrawal_credentials,
            "effective_balance": str(32 * GWEI),
            "slashed": slashed,
            "activation_eligibility_epoch": str(activation_epoch - 1),
            "activation_epoch": str(activation_epoch),
            "exit_epoch": str(ex_ep),
            "withdrawable_epoch": str(withdrawable_epoch),
        },
    }


def _make_exit_unlocks_report(
    megapool_specs: list[dict[str, Any]],
    *,
    block_number: int = 26_747_144,
    block_hash: str | None = None,
    block_timestamp: int = 1_798_688_000,
    baseline_block_number: int | None = None,
) -> dict[str, Any]:
    """Construct a real self-verified Wave 49 oasis.reth-saturn-exit-unlock-probe.v1 report."""
    mp_gas = exit_probe.DEFAULT_MEGAPOOL_GAS_COST
    blk_hash = block_hash or ("0x" + sha256_hex(f"w54-blk-{block_number}".encode()))
    base_blk_hash = (
        None
        if baseline_block_number is None
        else ("0x" + sha256_hex(f"w54-base-blk-{baseline_block_number}".encode()))
    )
    base_scan_sha = (
        None
        if baseline_block_number is None
        else sha256_hex(f"w54-scan-{baseline_block_number}".encode())
    )
    evidence = [
        {
            "id": i,
            "stage": "probe",
            "method": "eth_call" if i >= 3 else "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w54-ex-req-{block_number}-{i}".encode()),
            "response_sha256": sha256_hex(f"w54-ex-resp-{block_number}-{i}".encode()),
        }
        for i in range(1, 5)
    ]

    watched_rows: list[dict[str, Any]] = []
    for spec in megapool_specs:
        exiting_vals = spec.get("exiting_validators", [])
        exiting_cnt = sum(1 for v in exiting_vals if v["exiting"])
        locked_cnt = sum(1 for v in exiting_vals if v["locked"])
        proto_wei = int(spec["protocol_share_eth_wei"])
        dist_wei = int(spec.get("distributable_balance_wei", proto_wei))
        eth_wei = int(spec.get("eth_balance_wei", dist_wei))
        val_cnt = int(spec.get("validator_count", max(exiting_cnt + locked_cnt, 1)))
        base_exit: int | None = spec.get("baseline_exiting_validator_count")
        status = exit_probe.classify_watched_status(
            current_exiting=exiting_cnt,
            reth_rewards_wei=proto_wei,
            baseline_exiting=base_exit,
        )
        watched_rows.append(
            {
                "address": spec["address"],
                "node_address": spec.get("node_address"),
                "eth_balance_wei": str(eth_wei),
                "distributable_balance_wei": str(dist_wei),
                "protocol_share_eth_wei": str(proto_wei),
                "refund_value_wei": "0",
                "active_validator_count": 0,
                "validator_count": val_cnt,
                "exiting_validator_count": exiting_cnt,
                "locked_validator_count": locked_cnt,
                "debt_wei": "0",
                "gas_cost": mp_gas,
                "breakeven_base_fee_wei": str(
                    exit_probe.compute_breakeven_base_fee_wei(proto_wei, mp_gas)
                ),
                "status": status,
                "unlocked_since_baseline": False,
                "baseline_exiting_validator_count": base_exit,
                "baseline_pending_rewards_wei": None,
                "baseline_protocol_share_eth_wei": None,
                "blocks_elapsed": None,
                "pending_rewards_delta_wei": None,
                "protocol_share_delta_wei": None,
                "exiting_validator_count_delta": None,
                "protocol_share_per_1000_blocks_wei": None,
                "exiting_validators": exiting_vals,
            }
        )

    watched_sorted = exit_probe.sort_watched_megapools(watched_rows)
    still_locked = sum(1 for r in watched_sorted if r["status"] == "exit_locked")
    unlocked_callable = sum(1 for r in watched_sorted if r["status"] == "unlocked_callable")
    unlocked_swept = sum(1 for r in watched_sorted if r["status"] == "unlocked_swept")
    total_exiting = sum(r["exiting_validator_count"] for r in watched_sorted)
    total_pubkeys = sum(
        1 for r in watched_sorted for v in r["exiting_validators"] if v["pubkey_hex"] is not None
    )
    locked_dist = sum(
        int(r["distributable_balance_wei"], 10)
        for r in watched_sorted
        if r["status"] == "exit_locked"
    )
    locked_proto = sum(
        int(r["protocol_share_eth_wei"], 10) for r in watched_sorted if r["status"] == "exit_locked"
    )
    callable_proto = sum(
        int(r["protocol_share_eth_wei"], 10)
        for r in watched_sorted
        if r["status"] == "unlocked_callable"
    )

    report = exit_probe.seal_exit_unlock_report(
        {
            "schema": exit_probe.PROBE_SCHEMA,
            "provenance": {
                "chain_id": 1,
                "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
                "reth_address": exit_probe.RETH_TOKEN_ADDRESS,
                "multicall3_address": exit_probe.MULTICALL3_ADDRESS,
                "block_number": block_number,
                "block_hash": blk_hash,
                "block_timestamp": block_timestamp,
                "base_fee_per_gas_wei": "100000000",
                "baseline_scan_schema": (
                    None if baseline_block_number is None else exit_probe.SATURN_SCAN_SCHEMA
                ),
                "baseline_scan_sha256": base_scan_sha,
                "baseline_block_number": baseline_block_number,
                "baseline_block_hash": base_blk_hash,
                "log_from_block": None,
                "log_to_block": None,
                "log_scan_blocks": 0,
                "megapool_gas_cost": mp_gas,
                "validator_batch_size": 128,
                "max_pubkeys_per_megapool": 64,
                "requests_used": 4,
                "rpc_cost_usd_micros": 0,
                "evidence_count": 4,
                "evidence_digest_sha256": sha256_hex(canonical_json(evidence)),
            },
            "summary": {
                "watched_count": len(watched_sorted),
                "still_exit_locked_count": still_locked,
                "unlocked_callable_count": unlocked_callable,
                "unlocked_swept_count": unlocked_swept,
                "total_exiting_validators": total_exiting,
                "total_pubkeys_captured": total_pubkeys,
                "total_locked_distributable_eth_wei": str(locked_dist),
                "total_locked_protocol_share_eth_wei": str(locked_proto),
                "total_callable_protocol_share_eth_wei": str(callable_proto),
                "total_protocol_share_delta_wei": "0",
                "unlock_deposit_events_observed": 0,
                "unlock_same_tx_bundled_burns_observed": 0,
            },
            "watched_megapools": watched_sorted,
            "unlock_events": [],
            "evidence": evidence,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }
    )
    assert exit_probe.verify_saturn_exit_unlock_report(report)
    assert cal.verify_saturn_exit_unlock_input(report)
    return report


def _make_mock_beacon_http(
    validators_by_pubkey: dict[str, dict[str, Any]],
    *,
    head_slot: int,
    head_root: str | None = None,
    state_id: str = "finalized",
    call_log: list[tuple[str, str]] | None = None,
) -> bprobe.HttpRequest:
    resolved_head_root = head_root or ("0x" + sha256_hex(f"w54-head-{head_slot}".encode()))
    val_suffix = f"/eth/v1/beacon/states/{state_id}/validators"

    def http_request(method: str, url: str, body: bytes | None) -> tuple[int, bytes]:
        if call_log is not None:
            call_log.append((method, url))
        if method == "GET" and url.endswith("/eth/v1/beacon/genesis"):
            return 200, canonical_json(
                {
                    "data": {
                        "genesis_time": str(GENESIS_TIME),
                        "genesis_validators_root": GENESIS_ROOT,
                        "genesis_fork_version": "0x00000000",
                    }
                }
            )
        if method == "GET" and url.endswith("/eth/v1/beacon/headers/head"):
            return 200, canonical_json(
                {
                    "execution_optimistic": False,
                    "finalized": False,
                    "data": {
                        "root": resolved_head_root,
                        "canonical": True,
                        "header": {
                            "message": {
                                "slot": str(head_slot),
                                "proposer_index": "999",
                                "parent_root": "0x" + "11" * 32,
                                "state_root": "0x" + "22" * 32,
                                "body_root": "0x" + "33" * 32,
                            },
                            "signature": "0x" + "99" * 96,
                        },
                    },
                }
            )
        if method == "POST" and url.endswith(val_suffix):
            assert body is not None
            req = json.loads(body.decode("utf-8"))
            items = [
                copy.deepcopy(validators_by_pubkey[pk])
                for pk in req["ids"]
                if pk in validators_by_pubkey
            ]
            return 200, canonical_json(
                {"execution_optimistic": False, "finalized": state_id == "finalized", "data": items}
            )
        return 404, b'{"code":404}'

    return http_request


def _make_calendar(
    tmp_path: Path,
    megapool_specs: list[dict[str, Any]],
    validators_by_pubkey: dict[str, dict[str, Any]],
    *,
    head_slot: int,
    tag: str,
    block_number: int = 26_747_144,
    block_hash: str | None = None,
    head_root: str | None = None,
    previous_calendar: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build real verified exit_unlocks + beacon_countdown + saturn_unlock_calendar reports."""
    exit_report = _make_exit_unlocks_report(
        megapool_specs,
        block_number=block_number,
        block_hash=block_hash,
    )
    exit_path = tmp_path / f"{tag}_exit.json"
    exit_path.write_bytes(canonical_json(exit_report) + b"\n")
    ledger_path = tmp_path / f"{tag}_ledger.sqlite3"
    clock = _FakeClock()
    beacon_report = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=ledger_path,
        http_request=_make_mock_beacon_http(
            validators_by_pubkey, head_slot=head_slot, head_root=head_root
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    calendar_report = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit_report,
        beacon_countdown=beacon_report,
        previous_calendar=previous_calendar,
    )
    assert cal.verify_saturn_unlock_calendar_report(calendar_report)
    return calendar_report, exit_report


def _build_saturn_three_cluster_pair(
    tmp_path: Path,
    *,
    slot_t0: int = MAINNET_HEAD_SLOT_T0,
    slot_t1: int = MAINNET_HEAD_SLOT_T1,
    tag: str = "saturn",
    link_previous: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, dict[str, Any]]]:
    """Build realistic t0/t1 calendars mirroring Saturn-1 Jan 12 / Jan 14 / Slashed clusters."""
    pk_jan12 = _pubkey(101)
    pk_jan14 = _pubkey(102)
    pk_slashed = _pubkey(103)

    specs = [
        {
            "address": MP_JAN12,
            "node_address": _addr(0xA101),
            "protocol_share_eth_wei": 4_102_327_000_000_000_000,
            "validator_count": 8,
            "exiting_validators": [_exit_val(0, pk_jan12)],
        },
        {
            "address": MP_JAN14,
            "node_address": _addr(0xA102),
            "protocol_share_eth_wei": 6_947_336_000_000_000_000,
            "validator_count": 50,
            "exiting_validators": [_exit_val(0, pk_jan14)],
        },
        {
            "address": MP_SLASHED,
            "node_address": _addr(0xA103),
            "protocol_share_eth_wei": 199_857_000_000_000_000,
            "validator_count": 1,
            "exiting_validators": [_exit_val(0, pk_slashed)],
        },
    ]
    vals = {
        pk_jan12: _beacon_val(
            index=2_400_001,
            pubkey=pk_jan12,
            withdrawal_credentials=_cred_02(MP_JAN12),
            status="active_exiting",
            withdrawable_epoch=EPOCH_CLUSTER_JAN12,
        ),
        pk_jan14: _beacon_val(
            index=2_400_002,
            pubkey=pk_jan14,
            withdrawal_credentials=_cred_02(MP_JAN14),
            status="active_exiting",
            withdrawable_epoch=EPOCH_CLUSTER_JAN14,
        ),
        pk_slashed: _beacon_val(
            index=2_408_873,
            pubkey=pk_slashed,
            withdrawal_credentials=_cred_01(MP_SLASHED),
            status="active_slashed",
            withdrawable_epoch=EPOCH_CLUSTER_SLASHED,
            slashed=True,
        ),
    }

    cal_t0, exit_t0 = _make_calendar(tmp_path, specs, vals, head_slot=slot_t0, tag=f"{tag}_t0")
    cal_t1, _ = _make_calendar(
        tmp_path,
        specs,
        vals,
        head_slot=slot_t1,
        tag=f"{tag}_t1",
        previous_calendar=cal_t0 if link_previous else None,
    )
    return cal_t0, cal_t1, exit_t0, vals


# ---------------------------------------------------------------------------
# 1. Static AST invariants: 0 floats, 0 asserts, 0 future imports
# ---------------------------------------------------------------------------


def test_source_modules_have_zero_floats_zero_asserts_and_zero_future_imports() -> None:
    root = Path(__file__).parents[2]
    targets = (
        root / "src/oasis_agent/fastpath/reth_saturn_unlock_watcher.py",
        root / "scripts/run_reth_saturn_unlock_watcher.py",
    )
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            assert not isinstance(node, ast.Assert), f"assert banned in {path}:{node.lineno}"
            if isinstance(node, ast.Constant):
                assert not isinstance(node.value, float), (
                    f"float literal banned in {path}:{node.lineno}"
                )
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "float", f"float() banned in {path}:{node.lineno}"
            if isinstance(node, ast.ImportFrom):
                assert node.module != "__future__", f"future import banned in {path}:{node.lineno}"
            if path.name == "reth_saturn_unlock_watcher.py":
                assert not isinstance(node, ast.Div), (
                    f"true division '/' banned in pure-int module {path}:{node.lineno}"
                )


# ---------------------------------------------------------------------------
# 2. Offline steady countdown diff (t0 -> t1) & observed wall-clock drift
# ---------------------------------------------------------------------------


def test_offline_steady_countdown_diff_and_markdown(tmp_path: Path) -> None:
    cal_t0, cal_t1, _, _ = _build_saturn_three_cluster_pair(tmp_path, tag="steady")

    report = watcher.build_saturn_unlock_watcher_report(cal_t0, cal_t1)

    assert watcher.verify_saturn_unlock_watcher_report(report)
    assert watcher.verify_saturn_unlock_watcher_against_calendars(report, cal_t0, cal_t1)
    assert report["schema"] == watcher.WATCHER_SCHEMA
    assert report["shadow_only"] is True
    assert report["observation_only"] is True
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False
    assert report["rpc_cost_usd_micros"] == 0

    delta = report["beacon_delta"]
    assert delta["head_slot_delta"] == 710
    assert delta["head_epoch_delta"] == (MAINNET_HEAD_SLOT_T1 // 32) - (MAINNET_HEAD_SLOT_T0 // 32)
    assert delta["expected_slot_seconds"] == 710 * 12
    assert delta["elapsed_wall_seconds"] == 710 * 12
    assert delta["slot_clock_drift_s"] == 0
    assert delta["wall_clock_source"] == watcher.WALL_CLOCK_SOURCE_BEACON_HEAD

    # MP_JAN14 starts at ~14d 4h 49m (>14d) at t0 and at t1 (+2.37h) is ~14d 2h 27m (still >14d),
    # while MP_JAN12 is ~12d 20h -> ~12d 17h (already <= 14d, > 7d). Zero crossings!
    assert report["horizon_crossings"] == []
    assert report["watcher_status_verdict"] == watcher.VERDICT_STEADY_COUNTDOWN
    assert report["material_change_detected"] is False
    assert report["next_recommended_check_seconds"] == cal.POLL_INTERVAL_GT_7D_S
    assert report["provenance"]["current_calendar_links_baseline"] is True

    clusters = report["imminent_unlock_clusters"]
    assert [c["megapool"] for c in clusters] == [MP_JAN12, MP_JAN14, MP_SLASHED]
    assert clusters[0]["earliest_unlock_utc"] == "2027-01-12T23:44:23Z"
    assert clusters[1]["earliest_unlock_utc"] == "2027-01-14T08:22:47Z"
    assert clusters[0]["expected_unlock_eth_wei"] == "4102327000000000000"
    assert clusters[0]["breakeven_base_fee_gwei_x1000"] > 0
    assert clusters[0]["current_alert_level"] == cal.ALERT_INFO
    assert clusters[0]["recommended_poll_interval_s"] == cal.POLL_INTERVAL_GT_7D_S

    for row in report["megapool_diffs"]:
        assert row["diff_status"] == watcher.DIFF_STATUS_RETAINED
        assert row["countdown_delta_s"] == -8_520
        assert row["withdrawable_epoch_changed"] is False
        assert row["eth_to_unlock_delta_wei"] == "0"

    md = watcher.render_saturn_unlock_watcher_markdown(report)
    assert watcher.WATCHER_SCHEMA in md
    assert "steady_countdown" in md
    assert "2027-01-12T23:44:23Z" in md
    assert "execution_eligible=False" in md

    # Caller-observed wall clock drift (+19s positive drift & -7s negative drift).
    drift_pos = watcher.build_saturn_unlock_watcher_report(
        cal_t0, cal_t1, observed_wall_elapsed_s=8_539
    )
    assert (
        drift_pos["beacon_delta"]["wall_clock_source"] == watcher.WALL_CLOCK_SOURCE_CALLER_OBSERVED
    )
    assert drift_pos["beacon_delta"]["slot_clock_drift_s"] == 19
    assert watcher.verify_saturn_unlock_watcher_report(drift_pos)
    assert watcher.verify_saturn_unlock_watcher_against_calendars(drift_pos, cal_t0, cal_t1)

    drift_neg = watcher.build_saturn_unlock_watcher_report(
        cal_t0, cal_t1, observed_wall_elapsed_s=8_513
    )
    assert drift_neg["beacon_delta"]["slot_clock_drift_s"] == -7
    assert watcher.verify_saturn_unlock_watcher_report(drift_neg)


# ---------------------------------------------------------------------------
# 3. Validator state transitions: active_exiting -> exited_unslashed ->
#    withdrawal_possible -> withdrawal_done & active_exiting -> active_slashed
# ---------------------------------------------------------------------------


def test_validator_lifecycle_state_transitions_and_slashing(tmp_path: Path) -> None:
    mp = _addr(0x2001)
    pk_progress = _pubkey(201)
    pk_anchor = _pubkey(202)
    base_epoch = 500_000
    anchor_wep = base_epoch + 3_000  # ~13.3d away, keeps megapool in exiting_scheduled

    specs = [
        {
            "address": mp,
            "node_address": _addr(0xB201),
            "protocol_share_eth_wei": 5 * ETH,
            "validator_count": 2,
            "exiting_validators": [_exit_val(0, pk_progress), _exit_val(1, pk_anchor)],
        }
    ]

    def snap(tag: str, slot: int, status: str, wep: int, slashed: bool = False) -> dict[str, Any]:
        vals = {
            pk_progress: _beacon_val(
                index=3_000_001,
                pubkey=pk_progress,
                withdrawal_credentials=_cred_02(mp),
                status=status,
                withdrawable_epoch=wep,
                slashed=slashed,
            ),
            pk_anchor: _beacon_val(
                index=3_000_002,
                pubkey=pk_anchor,
                withdrawal_credentials=_cred_02(mp),
                status="active_exiting",
                withdrawable_epoch=anchor_wep,
            ),
        }
        cal_doc, _ = _make_calendar(tmp_path, specs, vals, head_slot=slot, tag=tag)
        return cal_doc

    # Step 0 -> Step 1: active_exiting -> exited_unslashed
    c0 = snap("s0", base_epoch * 32, "active_exiting", base_epoch + 40)
    c1 = snap("s1", (base_epoch + 10) * 32, "exited_unslashed", base_epoch + 40)
    r01 = watcher.build_saturn_unlock_watcher_report(c0, c1)
    assert watcher.verify_saturn_unlock_watcher_report(r01)
    assert r01["watcher_status_verdict"] == watcher.VERDICT_VALIDATOR_STATE_CHANGED
    assert r01["material_change_detected"] is True
    assert len(r01["queue_diff"]["validator_transitions"]) == 1
    tr01 = r01["queue_diff"]["validator_transitions"][0]
    assert tr01["baseline_status"] == "active_exiting"
    assert tr01["current_status"] == "exited_unslashed"
    assert tr01["status_changed"] is True
    assert tr01["newly_ready_for_final_balance"] is False

    # Step 1 -> Step 2: exited_unslashed -> withdrawal_possible
    c2 = snap("s2", (base_epoch + 40) * 32, "withdrawal_possible", base_epoch + 40)
    r12 = watcher.build_saturn_unlock_watcher_report(c1, c2)
    assert watcher.verify_saturn_unlock_watcher_report(r12)
    assert r12["watcher_status_verdict"] == watcher.VERDICT_VALIDATOR_STATE_CHANGED
    tr12 = r12["queue_diff"]["validator_transitions"][0]
    assert tr12["baseline_status"] == "exited_unslashed"
    assert tr12["current_status"] == "withdrawal_possible"
    assert tr12["newly_ready_for_final_balance"] is True
    assert r12["queue_diff"]["newly_completed_withdrawals"] == []

    # Step 2 -> Step 3: withdrawal_possible -> withdrawal_done
    c3 = snap("s3", (base_epoch + 45) * 32, "withdrawal_done", base_epoch + 40)
    r23 = watcher.build_saturn_unlock_watcher_report(c2, c3)
    assert watcher.verify_saturn_unlock_watcher_report(r23)
    assert r23["watcher_status_verdict"] == watcher.VERDICT_VALIDATOR_STATE_CHANGED
    assert r23["material_change_detected"] is True
    assert len(r23["queue_diff"]["newly_completed_withdrawals"]) == 1
    cw = r23["queue_diff"]["newly_completed_withdrawals"][0]
    assert cw["completion_kind"] == watcher.COMPLETION_KIND_BEACON_WITHDRAWAL_DONE
    assert cw["baseline_status"] == "withdrawal_possible"
    assert cw["current_status"] == "withdrawal_done"

    # Slashing transition: active_exiting -> active_slashed + withdrawable_epoch pushed out
    c_slashed = snap("s_slash", (base_epoch + 2) * 32, "active_slashed", anchor_wep + 2_500, True)
    r_slash = watcher.build_saturn_unlock_watcher_report(c0, c_slashed)
    assert watcher.verify_saturn_unlock_watcher_report(r_slash)
    assert r_slash["watcher_status_verdict"] == watcher.VERDICT_VALIDATOR_STATE_CHANGED
    assert r_slash["summary"]["newly_slashed_validator_count"] == 1
    assert r_slash["summary"]["withdrawable_epoch_change_count"] == 1
    mp_row = r_slash["megapool_diffs"][0]
    assert mp_row["baseline_lifecycle_state"] == cal.STATE_EXITING_SCHEDULED
    assert mp_row["current_lifecycle_state"] == cal.STATE_SLASHED_LONG_DELAY
    assert mp_row["withdrawable_epoch_changed"] is True
    assert mp_row["withdrawable_epoch_delta"] == 2_500
    assert mp_row["countdown_delta_s"] > 0


# ---------------------------------------------------------------------------
# 4. Horizon crossings: >14d -> <=14d -> <=7d -> <=24h -> <=1h -> <=0s trigger
# ---------------------------------------------------------------------------


def test_horizon_crossings_cascade_through_unlocked_shadow_trigger(tmp_path: Path) -> None:
    mp = MP_JAN12
    pk = _pubkey(301)
    unlock_epoch = 505_000
    unlock_slot = unlock_epoch * 32

    def make_at_remaining(
        tag: str, remaining_s: int, status: str = "active_exiting"
    ) -> dict[str, Any]:
        assert remaining_s % 12 == 0
        slot = unlock_slot - (remaining_s // 12)
        specs = [
            {
                "address": mp,
                "node_address": _addr(0xC301),
                "protocol_share_eth_wei": 4_102_327_000_000_000_000,
                "validator_count": 1,
                "exiting_validators": [_exit_val(0, pk)],
            }
        ]
        vals = {
            pk: _beacon_val(
                index=3_100_001,
                pubkey=pk,
                withdrawal_credentials=_cred_02(mp),
                status=status,
                withdrawable_epoch=unlock_epoch,
            )
        }
        doc, _ = _make_calendar(tmp_path, specs, vals, head_slot=slot, tag=tag)
        return doc

    c_15d = make_at_remaining("h_15d", 15 * 86_400)
    c_13d = make_at_remaining("h_13d", 13 * 86_400)
    c_6d = make_at_remaining("h_6d", 6 * 86_400)
    c_20h = make_at_remaining("h_20h", 20 * 3_600)
    c_19h = make_at_remaining("h_19h", 19 * 3_600)
    c_30m = make_at_remaining("h_30m", 1_800)
    c_0s = make_at_remaining("h_0s", 0, status="withdrawal_possible")

    # >14d -> <=14d
    r_14d = watcher.build_saturn_unlock_watcher_report(c_15d, c_13d)
    assert watcher.verify_saturn_unlock_watcher_report(r_14d)
    assert r_14d["watcher_status_verdict"] == watcher.VERDICT_HORIZON_CROSSED
    assert r_14d["material_change_detected"] is True
    assert [(c["threshold_s"], c["threshold_label"]) for c in r_14d["horizon_crossings"]] == [
        (1_209_600, "le_14d")
    ]

    # <=14d -> <=7d
    r_7d = watcher.build_saturn_unlock_watcher_report(c_13d, c_6d)
    assert watcher.verify_saturn_unlock_watcher_report(r_7d)
    assert r_7d["watcher_status_verdict"] == watcher.VERDICT_HORIZON_CROSSED
    assert r_7d["summary"]["current_global_alert_level"] == cal.ALERT_WATCH
    assert r_7d["next_recommended_check_seconds"] == cal.POLL_INTERVAL_24H_TO_7D_S
    assert [(c["threshold_s"], c["threshold_label"]) for c in r_7d["horizon_crossings"]] == [
        (604_800, "le_7d")
    ]

    # <=7d -> <=24h
    r_24h = watcher.build_saturn_unlock_watcher_report(c_6d, c_20h)
    assert watcher.verify_saturn_unlock_watcher_report(r_24h)
    assert r_24h["watcher_status_verdict"] == watcher.VERDICT_IMMINENT_UNLOCK_WINDOW
    assert r_24h["material_change_detected"] is True
    assert r_24h["next_recommended_check_seconds"] == cal.POLL_INTERVAL_LT_24H_S
    assert [(c["threshold_s"], c["threshold_label"]) for c in r_24h["horizon_crossings"]] == [
        (86_400, "le_24h")
    ]

    # Already inside <=24h without crossing <=1h: imminent_unlock_window, no material change
    r_in_win = watcher.build_saturn_unlock_watcher_report(c_20h, c_19h)
    assert watcher.verify_saturn_unlock_watcher_report(r_in_win)
    assert r_in_win["watcher_status_verdict"] == watcher.VERDICT_IMMINENT_UNLOCK_WINDOW
    assert r_in_win["material_change_detected"] is False
    assert r_in_win["horizon_crossings"] == []

    # <=24h -> <=1h
    r_1h = watcher.build_saturn_unlock_watcher_report(c_20h, c_30m)
    assert watcher.verify_saturn_unlock_watcher_report(r_1h)
    assert r_1h["watcher_status_verdict"] == watcher.VERDICT_IMMINENT_UNLOCK_WINDOW
    assert r_1h["material_change_detected"] is True
    assert [(c["threshold_s"], c["threshold_label"]) for c in r_1h["horizon_crossings"]] == [
        (3_600, "le_1h")
    ]

    # <=1h -> <=0s (beacon_withdrawable_awaiting_final_proof -> unlocked_shadow_trigger!)
    r_0s = watcher.build_saturn_unlock_watcher_report(c_30m, c_0s)
    assert watcher.verify_saturn_unlock_watcher_report(r_0s)
    assert r_0s["watcher_status_verdict"] == watcher.VERDICT_UNLOCKED_SHADOW_TRIGGER
    assert r_0s["material_change_detected"] is True
    assert r_0s["next_recommended_check_seconds"] == cal.POLL_INTERVAL_TRANSIENT_OR_UNLOCKED_S
    assert r_0s["queue_diff"]["newly_beacon_withdrawable_megapools"] == [mp]
    assert r_0s["horizon_crossings"][0]["threshold_s"] == 0
    assert r_0s["horizon_crossings"][0]["triggers_unlocked_shadow"] is True

    # Direct jump <=24h -> execution_unlocked_callable (exiting=0, pending > 0)
    c_callable, _ = _make_calendar(
        tmp_path,
        [
            {
                "address": mp,
                "node_address": _addr(0xC301),
                "protocol_share_eth_wei": 4_102_327_000_000_000_000,
                "validator_count": 1,
                "exiting_validators": [],
            }
        ],
        {},
        head_slot=unlock_slot + 32,
        tag="h_callable",
        block_number=26_747_200,
    )
    r_call = watcher.build_saturn_unlock_watcher_report(c_20h, c_callable)
    assert watcher.verify_saturn_unlock_watcher_report(r_call)
    assert r_call["watcher_status_verdict"] == watcher.VERDICT_UNLOCKED_SHADOW_TRIGGER
    assert r_call["queue_diff"]["newly_unlocked_megapools"] == [mp]
    assert len(r_call["queue_diff"]["newly_completed_withdrawals"]) == 1
    assert (
        r_call["queue_diff"]["newly_completed_withdrawals"][0]["completion_kind"]
        == watcher.COMPLETION_KIND_EXECUTION_EXIT_CLEARED
    )
    assert [c["threshold_s"] for c in r_call["horizon_crossings"]] == [0, 3_600]
    assert r_call["imminent_unlock_clusters"][0]["seconds_until_unlock"] == 0
    assert (
        r_call["imminent_unlock_clusters"][0]["lifecycle_state"]
        == cal.STATE_EXECUTION_UNLOCKED_CALLABLE
    )


# ---------------------------------------------------------------------------
# 5. Queue composition changes: added/removed megapool, new exiting validator,
#    drained megapool, withdrawable_epoch shift, and empty calendars
# ---------------------------------------------------------------------------


def test_queue_composition_changes_and_withdrawable_epoch_shift(tmp_path: Path) -> None:
    pk1 = _pubkey(401)
    pk2 = _pubkey(402)
    pk3 = _pubkey(403)
    slot0 = 16_000_000
    slot1 = 16_000_100
    wep1 = (slot0 // 32) + 2_600  # ~11.5d
    wep2 = (slot0 // 32) + 2_800  # ~12.4d

    base_specs = [
        {
            "address": MP_JAN12,
            "node_address": _addr(0xD401),
            "protocol_share_eth_wei": 4 * ETH,
            "validator_count": 3,
            "exiting_validators": [_exit_val(0, pk1)],
        }
    ]
    base_vals = {
        pk1: _beacon_val(
            index=4_000_001,
            pubkey=pk1,
            withdrawal_credentials=_cred_02(MP_JAN12),
            status="active_exiting",
            withdrawable_epoch=wep1,
        )
    }
    cal0, _ = _make_calendar(tmp_path, base_specs, base_vals, head_slot=slot0, tag="qc0")

    # Add a new validator on MP_JAN12 (shifting max_withdrawable_epoch) and add MP_EXTRA.
    curr_specs = [
        {
            "address": MP_JAN12,
            "node_address": _addr(0xD401),
            "protocol_share_eth_wei": 5 * ETH,
            "validator_count": 3,
            "exiting_validators": [_exit_val(0, pk1), _exit_val(1, pk2)],
        },
        {
            "address": MP_EXTRA,
            "node_address": _addr(0xD402),
            "protocol_share_eth_wei": 2 * ETH,
            "validator_count": 1,
            "exiting_validators": [_exit_val(0, pk3)],
        },
    ]
    curr_vals = {
        pk1: _beacon_val(
            index=4_000_001,
            pubkey=pk1,
            withdrawal_credentials=_cred_02(MP_JAN12),
            status="active_exiting",
            withdrawable_epoch=wep1,
        ),
        pk2: _beacon_val(
            index=4_000_002,
            pubkey=pk2,
            withdrawal_credentials=_cred_02(MP_JAN12),
            status="active_exiting",
            withdrawable_epoch=wep2,
        ),
        pk3: _beacon_val(
            index=4_000_003,
            pubkey=pk3,
            withdrawal_credentials=_cred_02(MP_EXTRA),
            status="active_exiting",
            withdrawable_epoch=wep1 - 100,
        ),
    }
    cal1, _ = _make_calendar(
        tmp_path, curr_specs, curr_vals, head_slot=slot1, tag="qc1", block_number=26_747_200
    )

    rep_add = watcher.build_saturn_unlock_watcher_report(cal0, cal1)
    assert watcher.verify_saturn_unlock_watcher_report(rep_add)
    assert watcher.verify_saturn_unlock_watcher_against_calendars(rep_add, cal0, cal1)
    assert rep_add["watcher_status_verdict"] == watcher.VERDICT_QUEUE_COMPOSITION_CHANGED
    assert rep_add["material_change_detected"] is True
    assert rep_add["queue_diff"]["added_megapools"] == [MP_EXTRA]
    assert len(rep_add["queue_diff"]["newly_exiting_validators"]) == 2
    assert len(rep_add["queue_diff"]["withdrawable_epoch_changes"]) == 1
    assert rep_add["queue_diff"]["withdrawable_epoch_changes"][0]["epoch_delta"] == 200
    assert rep_add["summary"]["total_eth_to_unlock_delta_wei"] == str(3 * ETH)
    # MP_EXTRA unlocks earlier than MP_JAN12, so it ranks first in imminent_unlock_clusters!
    assert [c["megapool"] for c in rep_add["imminent_unlock_clusters"]] == [MP_EXTRA, MP_JAN12]

    # Remove MP_EXTRA and drain MP_JAN12 -> distributed_or_drained (0 ETH callable).
    drained_specs = [
        {
            "address": MP_JAN12,
            "node_address": _addr(0xD401),
            "protocol_share_eth_wei": 0,
            "validator_count": 3,
            "exiting_validators": [],
        }
    ]
    cal2, _ = _make_calendar(
        tmp_path, drained_specs, {}, head_slot=slot1 + 50, tag="qc2", block_number=26_747_250
    )
    rep_drain = watcher.build_saturn_unlock_watcher_report(cal1, cal2)
    assert watcher.verify_saturn_unlock_watcher_report(rep_drain)
    assert rep_drain["watcher_status_verdict"] == watcher.VERDICT_QUEUE_COMPOSITION_CHANGED
    assert rep_drain["queue_diff"]["removed_megapools"] == [MP_EXTRA]
    assert rep_drain["queue_diff"]["newly_unlocked_megapools"] == [MP_JAN12]
    assert rep_drain["imminent_unlock_clusters"] == []
    assert rep_drain["next_recommended_check_seconds"] == cal.POLL_INTERVAL_DRAINED_S

    # Empty calendars in both t0 and t1
    cal_e0, _ = _make_calendar(tmp_path, [], {}, head_slot=slot0, tag="empty0")
    cal_e1, _ = _make_calendar(tmp_path, [], {}, head_slot=slot1, tag="empty1")
    rep_empty = watcher.build_saturn_unlock_watcher_report(cal_e0, cal_e1)
    assert watcher.verify_saturn_unlock_watcher_report(rep_empty)
    assert rep_empty["watcher_status_verdict"] == watcher.VERDICT_STEADY_COUNTDOWN
    assert rep_empty["material_change_detected"] is False
    assert rep_empty["summary"]["earliest_cluster_megapool"] is None


# ---------------------------------------------------------------------------
# 6. Monotonicity, reorg, genesis, and parameter fail-closed rejections
# ---------------------------------------------------------------------------


def test_monotonicity_conflict_and_param_rejections(tmp_path: Path) -> None:
    cal_t0, cal_t1, _, vals = _build_saturn_three_cluster_pair(tmp_path, tag="mono")

    # Backward slot rollback (t1 -> t0) must fail closed!
    with pytest.raises(ValueError, match="head_slot rollback"):
        watcher.build_saturn_unlock_watcher_report(cal_t1, cal_t0)

    # Identical head_slot with conflicting head_root must fail closed!
    pk_jan12 = next(iter(vals))
    specs_one = [
        {
            "address": MP_JAN12,
            "node_address": _addr(0xA101),
            "protocol_share_eth_wei": 4_102_327_000_000_000_000,
            "validator_count": 8,
            "exiting_validators": [_exit_val(0, pk_jan12)],
        }
    ]
    c_a, _ = _make_calendar(
        tmp_path,
        specs_one,
        {pk_jan12: vals[pk_jan12]},
        head_slot=MAINNET_HEAD_SLOT_T0,
        head_root="0x" + "aa" * 32,
        tag="eq_a",
    )
    c_b, _ = _make_calendar(
        tmp_path,
        specs_one,
        {pk_jan12: vals[pk_jan12]},
        head_slot=MAINNET_HEAD_SLOT_T0,
        head_root="0x" + "bb" * 32,
        tag="eq_b",
    )
    with pytest.raises(ValueError, match="conflicting Beacon head_root"):
        watcher.build_saturn_unlock_watcher_report(c_a, c_b)

    # Execution block rollback must fail closed!
    c_blk_hi, _ = _make_calendar(
        tmp_path,
        specs_one,
        {pk_jan12: vals[pk_jan12]},
        head_slot=MAINNET_HEAD_SLOT_T0,
        block_number=26_748_000,
        tag="blk_hi",
    )
    c_blk_lo, _ = _make_calendar(
        tmp_path,
        specs_one,
        {pk_jan12: vals[pk_jan12]},
        head_slot=MAINNET_HEAD_SLOT_T1,
        block_number=26_747_000,
        tag="blk_lo",
    )
    with pytest.raises(ValueError, match="execution block rollback"):
        watcher.build_saturn_unlock_watcher_report(c_blk_hi, c_blk_lo)

    # Identical execution block with conflicting block_hash must fail closed!
    c_bh1, _ = _make_calendar(
        tmp_path,
        specs_one,
        {pk_jan12: vals[pk_jan12]},
        head_slot=MAINNET_HEAD_SLOT_T0,
        block_number=26_748_000,
        block_hash="0x" + "cc" * 32,
        tag="bh1",
    )
    c_bh2, _ = _make_calendar(
        tmp_path,
        specs_one,
        {pk_jan12: vals[pk_jan12]},
        head_slot=MAINNET_HEAD_SLOT_T1,
        block_number=26_748_000,
        block_hash="0x" + "dd" * 32,
        tag="bh2",
    )
    with pytest.raises(ValueError, match="conflicting execution block_hash"):
        watcher.build_saturn_unlock_watcher_report(c_bh1, c_bh2)

    # Tampered baseline calendar fails verification
    bad_base = copy.deepcopy(cal_t0)
    bad_base["execution_eligible"] = True
    with pytest.raises(ValueError, match="baseline_calendar failed"):
        watcher.build_saturn_unlock_watcher_report(bad_base, cal_t1)

    # Invalid horizon thresholds
    for bad_thresholds in (
        (),
        (60, 120),
        (120, 120),
        (-1,),
        (True, False),  # type: ignore[arg-type]
        (86400.0,),  # type: ignore[arg-type]
    ):
        with pytest.raises(ValueError):
            watcher.build_saturn_unlock_watcher_report(
                cal_t0, cal_t1, horizon_alert_thresholds_s=bad_thresholds
            )

    # Invalid capture_mode / request budget combinations
    with pytest.raises(ValueError, match="beacon_requests_used == 0"):
        watcher.build_saturn_unlock_watcher_report(cal_t0, cal_t1, beacon_requests_used=1)
    with pytest.raises(ValueError, match=r"1\.\.6"):
        watcher.build_saturn_unlock_watcher_report(
            cal_t0,
            cal_t1,
            capture_mode=watcher.CAPTURE_MODE_LIVE_BEACON_REFRESH,
            beacon_requests_used=7,
            beacon_url_redacted="https://ethereum-beacon-api.publicnode.com",
        )
    with pytest.raises(ValueError, match="HTTPS"):
        watcher.build_saturn_unlock_watcher_report(
            cal_t0,
            cal_t1,
            capture_mode=watcher.CAPTURE_MODE_LIVE_BEACON_REFRESH,
            beacon_requests_used=3,
            beacon_url_redacted="http://ethereum-beacon-api.publicnode.com",
        )


# ---------------------------------------------------------------------------
# 7. CLI offline mode, exclusive atomic writes, mocked --live-beacon & faults
# ---------------------------------------------------------------------------


def test_cli_offline_mode_and_exclusive_output_protections(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cal_t0, cal_t1, _, _ = _build_saturn_three_cluster_pair(tmp_path, tag="cli_off")
    t0_path = tmp_path / "t0.json"
    t1_path = tmp_path / "t1.json"
    out_json = tmp_path / "watcher.json"
    out_md = tmp_path / "watcher.md"
    t0_path.write_bytes(canonical_json(cal_t0) + b"\n")
    t1_path.write_bytes(canonical_json(cal_t1) + b"\n")

    rc = cli.main(
        [
            "--baseline-calendar-json",
            str(t0_path),
            "--current-calendar-json",
            str(t1_path),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["schema"] == watcher.WATCHER_SCHEMA
    assert stdout_doc["capture_mode"] == watcher.CAPTURE_MODE_OFFLINE_DIFF
    assert stdout_doc["beacon_requests_used"] == 0
    assert stdout_doc["watcher_status_verdict"] == watcher.VERDICT_STEADY_COUNTDOWN
    assert stdout_doc["execution_eligible"] is False
    assert stdout_doc["observation_only"] is True

    written = watcher.strict_json_loads(out_json.read_bytes())
    assert isinstance(written, dict)
    assert watcher.verify_saturn_unlock_watcher_report(written)
    assert watcher.verify_saturn_unlock_watcher_against_calendars(written, cal_t0, cal_t1)
    assert written["provenance"]["baseline_calendar_file_sha256"] == sha256_hex(
        t0_path.read_bytes()
    )
    assert written["provenance"]["current_calendar_file_sha256"] == sha256_hex(t1_path.read_bytes())
    assert out_md.exists() and "2027-01-12T23:44:23Z" in out_md.read_text(encoding="utf-8")

    # Refuse overwrite of pre-existing output JSON
    rc_dup = cli.main(
        [
            "--baseline-calendar-json",
            str(t0_path),
            "--current-calendar-json",
            str(t1_path),
            "--output-json",
            str(out_json),
        ]
    )
    assert rc_dup == 2

    # Refuse symlink output
    sym_out = tmp_path / "sym_out.json"
    os.symlink(tmp_path / "nonexistent_target.json", sym_out)
    rc_sym = cli.main(
        [
            "--baseline-calendar-json",
            str(t0_path),
            "--current-calendar-json",
            str(t1_path),
            "--output-json",
            str(sym_out),
        ]
    )
    assert rc_sym == 2

    # Refuse conflicting modes (--live-beacon + --current-calendar-json)
    rc_mix = cli.main(
        [
            "--baseline-calendar-json",
            str(t0_path),
            "--current-calendar-json",
            str(t1_path),
            "--live-beacon",
            "--output-json",
            str(tmp_path / "mix.json"),
        ]
    )
    assert rc_mix == 2


def test_cli_live_beacon_refresh_mocked_and_fail_closed_faults(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cal_t0, _, exit_t0, vals = _build_saturn_three_cluster_pair(tmp_path, tag="cli_live")
    t0_path = tmp_path / "baseline_cal.json"
    exit_path = tmp_path / "exit_unlocks.json"
    t0_path.write_bytes(canonical_json(cal_t0) + b"\n")
    exit_path.write_bytes(canonical_json(exit_t0) + b"\n")

    ledger_path = tmp_path / "beacon_ledger.sqlite3"
    evidence_dir = tmp_path / "live_evidence"
    out_json = tmp_path / "live_watcher.json"
    out_md = tmp_path / "live_watcher.md"

    calls: list[tuple[str, str]] = []
    mock_http = _make_mock_beacon_http(vals, head_slot=MAINNET_HEAD_SLOT_T1, call_log=calls)
    clock = _FakeClock()

    rc = cli.main(
        [
            "--baseline-calendar-json",
            str(t0_path),
            "--exit-unlocks-json",
            str(exit_path),
            "--live-beacon",
            "--ledger-path",
            str(ledger_path),
            "--evidence-dir",
            str(evidence_dir),
            "--max-requests",
            "6",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        http_request=mock_http,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc == 0
    # 3 validators in 1 batch + genesis + head = 3 free requests (<= 6)!
    assert len(calls) == 3
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["capture_mode"] == watcher.CAPTURE_MODE_LIVE_BEACON_REFRESH
    assert stdout_doc["beacon_requests_used"] == 3
    assert stdout_doc["rpc_cost_usd_micros"] == 0
    assert stdout_doc["head_slot_delta"] == 710

    assert (evidence_dir / "beacon_countdown.json").exists()
    assert (evidence_dir / "current_calendar.json").exists()
    written = watcher.strict_json_loads(out_json.read_bytes())
    assert isinstance(written, dict)
    assert watcher.verify_saturn_unlock_watcher_report(written)
    assert written["provenance"]["current_calendar_links_baseline"] is True
    assert written["provenance"]["beacon_url_redacted"] == bprobe.DEFAULT_BEACON_URL

    # Changing budget policy on an existing ledger (6 -> 5) is refused fail-closed before I/O (rc=2)
    calls_pol: list[tuple[str, str]] = []
    rc_pol = cli.main(
        [
            "--baseline-calendar-json",
            str(t0_path),
            "--exit-unlocks-json",
            str(exit_path),
            "--live-beacon",
            "--ledger-path",
            str(ledger_path),
            "--evidence-dir",
            str(tmp_path / "ev_pol"),
            "--max-requests",
            "5",
            "--output-json",
            str(tmp_path / "out_pol.json"),
        ],
        http_request=_make_mock_beacon_http(
            vals, head_slot=MAINNET_HEAD_SLOT_T1, call_log=calls_pol
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_pol == 2
    assert calls_pol == []
    assert not (tmp_path / "out_pol.json").exists()

    # Budget exhaustion on the SAME original ledger (cap=5: 3 spent on run 1 -> 2 remaining < 3)
    ledger_5 = tmp_path / "beacon_ledger_5.sqlite3"
    rc_5_ok = cli.main(
        [
            "--baseline-calendar-json",
            str(t0_path),
            "--exit-unlocks-json",
            str(exit_path),
            "--live-beacon",
            "--ledger-path",
            str(ledger_5),
            "--evidence-dir",
            str(tmp_path / "ev_5_run1"),
            "--max-requests",
            "5",
            "--output-json",
            str(tmp_path / "out_5_run1.json"),
        ],
        http_request=_make_mock_beacon_http(vals, head_slot=MAINNET_HEAD_SLOT_T1),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_5_ok == 0
    calls_budget: list[tuple[str, str]] = []
    rc_budget = cli.main(
        [
            "--baseline-calendar-json",
            str(t0_path),
            "--exit-unlocks-json",
            str(exit_path),
            "--live-beacon",
            "--ledger-path",
            str(ledger_5),
            "--evidence-dir",
            str(tmp_path / "ev_budget"),
            "--max-requests",
            "5",
            "--output-json",
            str(tmp_path / "out_budget.json"),
        ],
        http_request=_make_mock_beacon_http(
            vals, head_slot=MAINNET_HEAD_SLOT_T1, call_log=calls_budget
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_budget == 1
    assert calls_budget == []  # Stopped BEFORE any network I/O!
    assert not (tmp_path / "out_budget.json").exists()

    # HTTP 429 fail-closed: ZERO retries, single-shot stop, ledger +1, no output written.
    ledger_429 = tmp_path / "ledger_429.sqlite3"
    calls_429: list[tuple[str, str]] = []

    def http_429(method: str, url: str, body: bytes | None) -> tuple[int, bytes]:
        calls_429.append((method, url))
        return 429, b'{"code":429,"message":"rate limited"}'

    rc_429 = cli.main(
        [
            "--baseline-calendar-json",
            str(t0_path),
            "--exit-unlocks-json",
            str(exit_path),
            "--live-beacon",
            "--ledger-path",
            str(ledger_429),
            "--evidence-dir",
            str(tmp_path / "ev_429"),
            "--max-requests",
            "6",
            "--output-json",
            str(tmp_path / "out_429.json"),
        ],
        http_request=http_429,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_429 == 1
    assert len(calls_429) == 1  # Strictly ZERO retries!
    assert not (tmp_path / "out_429.json").exists()
    with RpcBudget(
        ledger_429,
        (BudgetPolicy(bprobe.SOURCE_ALIAS, 6, bprobe.DEFAULT_MIN_INTERVAL_MS),),
        require_existing=True,
    ) as bud:
        assert bud.counts()[bprobe.SOURCE_ALIAS] == 1

    # --max-requests > 6 refused fail-closed before I/O
    rc_cap = cli.main(
        [
            "--baseline-calendar-json",
            str(t0_path),
            "--exit-unlocks-json",
            str(exit_path),
            "--live-beacon",
            "--ledger-path",
            str(tmp_path / "ledger_cap.sqlite3"),
            "--evidence-dir",
            str(tmp_path / "ev_cap"),
            "--max-requests",
            "7",
            "--output-json",
            str(tmp_path / "out_cap.json"),
        ],
        http_request=mock_http,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_cap == 2


# ---------------------------------------------------------------------------
# 8. 35+ case fail-closed tamper matrix on verify_saturn_unlock_watcher_report
# ---------------------------------------------------------------------------


def _build_rich_report_for_tamper_matrix(
    tmp_path: Path,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build a rich report with transitions, crossings, and 2 clusters."""
    pk1 = _pubkey(801)
    pk2 = _pubkey(802)
    pk3 = _pubkey(803)
    wep1 = 505_000
    wep2 = 505_400
    # t0: mp1 at 15d (active_exiting), mp2 at 16d (active_exiting)
    slot0 = (wep1 * 32) - (15 * 86_400 // 12)
    # t1: mp1 at 13d (crosses <=14d, pk1 transitions active_exiting -> exited_unslashed),
    #     mp2 at 14d + 16h (no crossing), plus pk3 newly added on mp2? Keep same validators on mp1,
    #     transition pk1 -> withdrawal_done while pk2 keeps mp1 at 13d!
    slot1 = (wep1 * 32) - (13 * 86_400 // 12)

    specs0 = [
        {
            "address": MP_JAN12,
            "node_address": _addr(0xE801),
            "protocol_share_eth_wei": 4 * ETH,
            "validator_count": 2,
            "exiting_validators": [_exit_val(0, pk1), _exit_val(1, pk2)],
        },
        {
            "address": MP_JAN14,
            "node_address": _addr(0xE802),
            "protocol_share_eth_wei": 7 * ETH,
            "validator_count": 1,
            "exiting_validators": [_exit_val(0, pk3)],
        },
    ]
    vals0 = {
        pk1: _beacon_val(
            index=8_000_001,
            pubkey=pk1,
            withdrawal_credentials=_cred_02(MP_JAN12),
            status="withdrawal_possible",
            withdrawable_epoch=slot0 // 32,
        ),
        pk2: _beacon_val(
            index=8_000_002,
            pubkey=pk2,
            withdrawal_credentials=_cred_02(MP_JAN12),
            status="active_exiting",
            withdrawable_epoch=wep1,
        ),
        pk3: _beacon_val(
            index=8_000_003,
            pubkey=pk3,
            withdrawal_credentials=_cred_02(MP_JAN14),
            status="active_exiting",
            withdrawable_epoch=wep2,
        ),
    }
    vals1 = {
        pk1: _beacon_val(
            index=8_000_001,
            pubkey=pk1,
            withdrawal_credentials=_cred_02(MP_JAN12),
            status="withdrawal_done",
            withdrawable_epoch=slot0 // 32,
        ),
        pk2: _beacon_val(
            index=8_000_002,
            pubkey=pk2,
            withdrawal_credentials=_cred_02(MP_JAN12),
            status="exited_unslashed",
            withdrawable_epoch=wep1,
        ),
        pk3: _beacon_val(
            index=8_000_003,
            pubkey=pk3,
            withdrawal_credentials=_cred_02(MP_JAN14),
            status="active_exiting",
            withdrawable_epoch=wep2,
        ),
    }
    cal0, _ = _make_calendar(tmp_path, specs0, vals0, head_slot=slot0, tag="tm0")
    cal1, _ = _make_calendar(
        tmp_path, specs0, vals1, head_slot=slot1, tag="tm1", previous_calendar=cal0
    )
    rep = watcher.build_saturn_unlock_watcher_report(cal0, cal1)
    assert watcher.verify_saturn_unlock_watcher_report(rep)
    assert len(rep["horizon_crossings"]) == 1
    assert len(rep["queue_diff"]["validator_transitions"]) == 2
    assert len(rep["queue_diff"]["newly_completed_withdrawals"]) == 1
    assert len(rep["imminent_unlock_clusters"]) == 2
    return rep, cal0, cal1


def _reseal(doc: dict[str, Any]) -> dict[str, Any]:
    return watcher.seal_saturn_unlock_watcher_report(doc)


def _tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]]:
    def m_raw_hash(d: dict[str, Any]) -> dict[str, Any]:
        d["watcher_status_verdict"] = watcher.VERDICT_STEADY_COUNTDOWN
        return d  # deliberately NOT re-sealed

    def m_shadow_false(d: dict[str, Any]) -> dict[str, Any]:
        d["shadow_only"] = False
        return _reseal(d)

    def m_obs_false(d: dict[str, Any]) -> dict[str, Any]:
        d["observation_only"] = False
        return _reseal(d)

    def m_exec_true(d: dict[str, Any]) -> dict[str, Any]:
        d["execution_eligible"] = True
        return _reseal(d)

    def m_release_true(d: dict[str, Any]) -> dict[str, Any]:
        d["release_permitted"] = True
        return _reseal(d)

    def m_promo_true(d: dict[str, Any]) -> dict[str, Any]:
        d["promotion_evaluated"] = True
        return _reseal(d)

    def m_gate_true(d: dict[str, Any]) -> dict[str, Any]:
        d["counts_toward_direct_5bps_gate"] = True
        return _reseal(d)

    def m_rpc_cost_top(d: dict[str, Any]) -> dict[str, Any]:
        d["rpc_cost_usd_micros"] = 1
        return _reseal(d)

    def m_rpc_cost_prov(d: dict[str, Any]) -> dict[str, Any]:
        d["provenance"]["rpc_cost_usd_micros"] = 1
        return _reseal(d)

    def m_nested_auth(d: dict[str, Any]) -> dict[str, Any]:
        d["summary"]["execution_eligible"] = True
        return _reseal(d)

    def m_float_delta(d: dict[str, Any]) -> dict[str, Any]:
        d["beacon_delta"]["slot_clock_drift_s"] = 0.0
        return d

    def m_float_cluster(d: dict[str, Any]) -> dict[str, Any]:
        d["imminent_unlock_clusters"][0]["seconds_until_unlock"] = 1.5
        return d

    def m_bad_schema(d: dict[str, Any]) -> dict[str, Any]:
        d["schema"] = "oasis.reth-saturn-unlock-watcher.v99"
        return _reseal(d)

    def m_blank_disclaimer(d: dict[str, Any]) -> dict[str, Any]:
        d["disclaimer"] = "   "
        return _reseal(d)

    def m_slot_delta(d: dict[str, Any]) -> dict[str, Any]:
        d["beacon_delta"]["head_slot_delta"] += 1
        return _reseal(d)

    def m_expected_slot_s(d: dict[str, Any]) -> dict[str, Any]:
        d["beacon_delta"]["expected_slot_seconds"] += 12
        return _reseal(d)

    def m_clock_drift(d: dict[str, Any]) -> dict[str, Any]:
        d["beacon_delta"]["slot_clock_drift_s"] = 5
        return _reseal(d)

    def m_wall_elapsed_mismatch(d: dict[str, Any]) -> dict[str, Any]:
        d["beacon_delta"]["elapsed_wall_seconds"] += 10
        d["beacon_delta"]["slot_clock_drift_s"] += 10
        return _reseal(d)

    def m_base_cal_sha_mismatch(d: dict[str, Any]) -> dict[str, Any]:
        d["provenance"]["baseline_calendar_sha256"] = "0" * 64
        return _reseal(d)

    def m_curr_snap_sha_mismatch(d: dict[str, Any]) -> dict[str, Any]:
        d["calendar_snapshots"]["current"]["report_sha256"] = "f" * 64
        return _reseal(d)

    def m_pair_sha(d: dict[str, Any]) -> dict[str, Any]:
        d["provenance"]["snapshot_pair_sha256"] = "a" * 64
        return _reseal(d)

    def m_base_exit_sha(d: dict[str, Any]) -> dict[str, Any]:
        d["provenance"]["baseline_exit_unlocks_sha256"] = "b" * 64
        return _reseal(d)

    def m_offline_req_nonzero(d: dict[str, Any]) -> dict[str, Any]:
        d["provenance"]["beacon_requests_used"] = 2
        return _reseal(d)

    def m_live_req_over_cap(d: dict[str, Any]) -> dict[str, Any]:
        d["provenance"]["capture_mode"] = watcher.CAPTURE_MODE_LIVE_BEACON_REFRESH
        d["provenance"]["beacon_requests_used"] = 7
        d["provenance"]["beacon_url_redacted"] = bprobe.DEFAULT_BEACON_URL
        return _reseal(d)

    def m_live_url_query_secret(d: dict[str, Any]) -> dict[str, Any]:
        d["provenance"]["capture_mode"] = watcher.CAPTURE_MODE_LIVE_BEACON_REFRESH
        d["provenance"]["beacon_requests_used"] = 3
        d["provenance"]["beacon_url_redacted"] = "https://example.com/?token=leak"
        return _reseal(d)

    def m_transition_drop(d: dict[str, Any]) -> dict[str, Any]:
        d["queue_diff"]["validator_transitions"].pop()
        return _reseal(d)

    def m_transition_noop(d: dict[str, Any]) -> dict[str, Any]:
        tr = d["queue_diff"]["validator_transitions"][1]
        tr["current_status"] = tr["baseline_status"]
        tr["status_changed"] = False
        return _reseal(d)

    def m_completed_drop(d: dict[str, Any]) -> dict[str, Any]:
        d["queue_diff"]["newly_completed_withdrawals"] = []
        return _reseal(d)

    def m_crossing_drop(d: dict[str, Any]) -> dict[str, Any]:
        d["horizon_crossings"] = []
        return _reseal(d)

    def m_crossing_flag(d: dict[str, Any]) -> dict[str, Any]:
        d["horizon_crossings"][0]["triggers_unlocked_shadow"] = True
        return _reseal(d)

    def m_cluster_order(d: dict[str, Any]) -> dict[str, Any]:
        d["imminent_unlock_clusters"].reverse()
        return _reseal(d)

    def m_verdict_spoof(d: dict[str, Any]) -> dict[str, Any]:
        d["watcher_status_verdict"] = watcher.VERDICT_STEADY_COUNTDOWN
        d["summary"]["watcher_status_verdict"] = watcher.VERDICT_STEADY_COUNTDOWN
        return _reseal(d)

    def m_material_flip(d: dict[str, Any]) -> dict[str, Any]:
        d["material_change_detected"] = False
        d["summary"]["material_change_detected"] = False
        return _reseal(d)

    def m_next_check_spoof(d: dict[str, Any]) -> dict[str, Any]:
        d["next_recommended_check_seconds"] = 999
        d["summary"]["next_recommended_check_seconds"] = 999
        return _reseal(d)

    def m_countdown_delta_spoof(d: dict[str, Any]) -> dict[str, Any]:
        d["megapool_diffs"][0]["countdown_delta_s"] = 0
        return _reseal(d)

    def m_eth_delta_spoof(d: dict[str, Any]) -> dict[str, Any]:
        d["megapool_diffs"][0]["eth_to_unlock_delta_wei"] = "12345"
        return _reseal(d)

    def m_summary_count_spoof(d: dict[str, Any]) -> dict[str, Any]:
        d["summary"]["horizon_crossing_count"] = 99
        return _reseal(d)

    def m_extra_top_key(d: dict[str, Any]) -> dict[str, Any]:
        d["rogue_field"] = 1
        return _reseal(d)

    return [
        ("raw_unresealed_hash_mismatch", m_raw_hash),
        ("shadow_only_false", m_shadow_false),
        ("observation_only_false", m_obs_false),
        ("execution_eligible_true", m_exec_true),
        ("release_permitted_true", m_release_true),
        ("promotion_evaluated_true", m_promo_true),
        ("counts_toward_direct_5bps_gate_true", m_gate_true),
        ("rpc_cost_usd_micros_nonzero_top", m_rpc_cost_top),
        ("rpc_cost_usd_micros_nonzero_prov", m_rpc_cost_prov),
        ("nested_unlocked_authority", m_nested_auth),
        ("float_injected_beacon_delta", m_float_delta),
        ("float_injected_cluster", m_float_cluster),
        ("wrong_schema", m_bad_schema),
        ("blank_disclaimer", m_blank_disclaimer),
        ("tampered_head_slot_delta", m_slot_delta),
        ("tampered_expected_slot_seconds", m_expected_slot_s),
        ("tampered_slot_clock_drift_s", m_clock_drift),
        ("tampered_elapsed_wall_seconds", m_wall_elapsed_mismatch),
        ("tampered_baseline_calendar_sha256", m_base_cal_sha_mismatch),
        ("tampered_current_snapshot_sha256", m_curr_snap_sha_mismatch),
        ("tampered_snapshot_pair_sha256", m_pair_sha),
        ("tampered_baseline_exit_unlocks_sha256", m_base_exit_sha),
        ("offline_mode_nonzero_requests", m_offline_req_nonzero),
        ("live_mode_requests_over_cap", m_live_req_over_cap),
        ("live_mode_url_with_query_secret", m_live_url_query_secret),
        ("tampered_validator_transition_dropped", m_transition_drop),
        ("tampered_validator_transition_noop", m_transition_noop),
        ("tampered_completed_withdrawals_dropped", m_completed_drop),
        ("tampered_horizon_crossings_dropped", m_crossing_drop),
        ("tampered_horizon_crossing_trigger_flag", m_crossing_flag),
        ("tampered_imminent_clusters_order", m_cluster_order),
        ("tampered_verdict_spoof", m_verdict_spoof),
        ("tampered_material_change_flip", m_material_flip),
        ("tampered_next_recommended_check", m_next_check_spoof),
        ("tampered_countdown_delta_s", m_countdown_delta_spoof),
        ("tampered_eth_to_unlock_delta_wei", m_eth_delta_spoof),
        ("tampered_summary_crossing_count", m_summary_count_spoof),
        ("extra_top_level_key", m_extra_top_key),
    ]


@pytest.mark.parametrize(("case_name", "mutator"), _tamper_cases())
def test_tamper_matrix_fails_closed(
    tmp_path: Path,
    case_name: str,
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    report, _, _ = _build_rich_report_for_tamper_matrix(tmp_path)
    tampered = mutator(copy.deepcopy(report))
    assert not watcher.verify_saturn_unlock_watcher_report(tampered), (
        f"tamper case {case_name!r} unexpectedly passed verification"
    )


def test_cross_calendar_verifier_rejects_mismatched_calendar(tmp_path: Path) -> None:
    report, cal0, cal1 = _build_rich_report_for_tamper_matrix(tmp_path)
    assert watcher.verify_saturn_unlock_watcher_against_calendars(report, cal0, cal1)
    # Swapping calendars or passing an unrelated baseline fails cross-calendar parity!
    assert not watcher.verify_saturn_unlock_watcher_against_calendars(report, cal1, cal1)
    assert not watcher.verify_saturn_unlock_watcher_against_calendars(report, cal0, cal0)
