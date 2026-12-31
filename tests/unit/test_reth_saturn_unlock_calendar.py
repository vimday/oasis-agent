"""Unit tests for the zero-RPC Saturn-1 Beacon + Execution Unlock Calendar & Transition Verifier."""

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
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import build_reth_saturn_unlock_calendar as cli
from scripts import probe_reth_beacon_unlock_countdown as bprobe
from scripts import probe_reth_saturn_exit_unlocks as exit_probe

ETH = 10**18
GWEI = 10**9

GENESIS_TIME = cal.MAINNET_GENESIS_TIME
GENESIS_ROOT = cal.MAINNET_GENESIS_VALIDATORS_ROOT

# Real Wave 50 Mainnet Beacon head (2026-12-31T03:33:35Z).
MAINNET_HEAD_SLOT = 15_988_666
MAINNET_HEAD_EPOCH = MAINNET_HEAD_SLOT // 32  # 499_645
MAINNET_HEAD_ROOT = "0xc610d3c4" + "ab" * 28


def _addr(n: int) -> str:
    return f"0x{n:040x}"


def _pubkey(seed: int) -> str:
    raw = keccak(f"cal-pk-{seed}".encode()) + keccak(f"cal-pk-tail-{seed}".encode())[:16]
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


def _make_exit_unlocks_report(
    megapool_specs: list[dict[str, Any]],
    *,
    block_number: int = 26_747_144,
    block_hash: str | None = None,
    block_timestamp: int = 1_798_688_000,
    baseline_block_number: int | None = None,
    max_pubkeys_per_megapool: int = 64,
) -> dict[str, Any]:
    """Construct a real self-verified Wave 49 oasis.reth-saturn-exit-unlock-probe.v1 report."""
    mp_gas = exit_probe.DEFAULT_MEGAPOOL_GAS_COST
    blk_hash = block_hash or ("0x" + sha256_hex(f"blk-{block_number}".encode()))
    base_blk_hash = (
        None
        if baseline_block_number is None
        else ("0x" + sha256_hex(f"base-blk-{baseline_block_number}".encode()))
    )
    base_scan_sha = (
        None
        if baseline_block_number is None
        else sha256_hex(f"scan-{baseline_block_number}".encode())
    )
    evidence = [
        {
            "id": i,
            "stage": "probe",
            "method": "eth_call" if i >= 3 else "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(f"ex-req-{block_number}-{i}".encode()),
            "response_sha256": sha256_hex(f"ex-resp-{block_number}-{i}".encode()),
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
        base_pend: int | None = spec.get("baseline_pending_rewards_wei")
        base_proto: int | None = spec.get("baseline_protocol_share_eth_wei")
        blocks_elapsed: int | None = None
        pend_delta: int | None = None
        proto_delta: int | None = None
        exit_delta: int | None = None
        velocity_1000: int | None = None
        unlocked_since_baseline = False

        if (
            baseline_block_number is not None
            and base_exit is not None
            and base_pend is not None
            and base_proto is not None
        ):
            blocks_elapsed = block_number - baseline_block_number
            pend_delta = dist_wei - base_pend
            proto_delta = proto_wei - base_proto
            exit_delta = exiting_cnt - base_exit
            if blocks_elapsed > 0:
                velocity_1000 = (proto_delta * exit_probe.VELOCITY_BLOCK_WINDOW) // blocks_elapsed
            unlocked_since_baseline = base_exit > 0 and exiting_cnt == 0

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
                "unlocked_since_baseline": unlocked_since_baseline,
                "baseline_exiting_validator_count": base_exit,
                "baseline_pending_rewards_wei": None if base_pend is None else str(base_pend),
                "baseline_protocol_share_eth_wei": None if base_proto is None else str(base_proto),
                "blocks_elapsed": blocks_elapsed,
                "pending_rewards_delta_wei": None if pend_delta is None else str(pend_delta),
                "protocol_share_delta_wei": None if proto_delta is None else str(proto_delta),
                "exiting_validator_count_delta": exit_delta,
                "protocol_share_per_1000_blocks_wei": (
                    None if velocity_1000 is None else str(velocity_1000)
                ),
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
    total_proto_delta = sum(
        int(r["protocol_share_delta_wei"], 10)
        for r in watched_sorted
        if r["protocol_share_delta_wei"] is not None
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
                "max_pubkeys_per_megapool": max_pubkeys_per_megapool,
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
                "total_protocol_share_delta_wei": str(total_proto_delta),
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


def _make_beacon_countdown_report(
    tmp_path: Path,
    exit_report: dict[str, Any],
    validators_by_pubkey: dict[str, dict[str, Any]],
    *,
    head_slot: int = MAINNET_HEAD_SLOT,
    head_root: str | None = None,
    tag: str = "bc",
) -> dict[str, Any]:
    """Run real Wave 50 probe_beacon_unlock_countdown against a mock Beacon transport."""
    exit_path = tmp_path / f"{tag}_exit.json"
    exit_path.write_bytes(canonical_json(exit_report) + b"\n")
    ledger_path = tmp_path / f"{tag}_ledger.sqlite3"
    resolved_head_root = head_root or ("0x" + sha256_hex(f"head-{head_slot}".encode()))

    def http_request(method: str, url: str, body: bytes | None) -> tuple[int, bytes]:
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
        if method == "POST" and url.endswith("/eth/v1/beacon/states/finalized/validators"):
            assert body is not None
            req = json.loads(body.decode("utf-8"))
            items = [
                copy.deepcopy(validators_by_pubkey[pk])
                for pk in req["ids"]
                if pk in validators_by_pubkey
            ]
            return 200, canonical_json(
                {"execution_optimistic": False, "finalized": True, "data": items}
            )
        return 404, b'{"code":404}'

    clock = _FakeClock()
    report = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=ledger_path,
        http_request=http_request,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert bprobe.verify_beacon_unlock_countdown_report(report)
    assert cal.verify_beacon_unlock_countdown_input(report)
    return report


def _exit_val(vid: int, pubkey: str | None, *, locked: bool = False) -> dict[str, Any]:
    return {
        "validator_id": vid,
        "pubkey_hex": pubkey,
        "exiting": True,
        "locked": locked,
        "exit_balance": "0",
        "withdrawable_epoch": "0",
    }


# ---------------------------------------------------------------------------
# 1. All 6 lifecycle states + unknown_far_future, urgency ranking & tie-breaks
# ---------------------------------------------------------------------------


def test_all_seven_lifecycle_states_ranking_cadence_and_tie_breakers(tmp_path: Path) -> None:
    """Cover all 6 lifecycle states + unknown_far_future, exact sort order, alerts & cadence."""
    head_epoch = 500_000
    head_slot = head_epoch * 32 + 10  # 10 slots into epoch 500_000
    head_ts = GENESIS_TIME + head_slot * 12

    mp_callable_big = _addr(0x1001)
    mp_callable_small = _addr(0x1002)
    mp_transient = _addr(0x1003)
    mp_imminent_fast = _addr(0x1004)
    mp_imminent_slow = _addr(0x1005)
    mp_sched_watch = _addr(0x1006)  # 24h..7d -> watch / 3600s
    mp_sched_info = _addr(0x1007)  # > 7d -> info / 21600s
    mp_slashed_gt7d = _addr(0x1008)  # > 7d slashed -> info / 21600s
    mp_unknown_far = _addr(0x1009)
    mp_drained = _addr(0x100A)

    pk_tr = _pubkey(1)
    pk_imm1 = _pubkey(2)
    pk_imm2 = _pubkey(3)
    pk_sw = _pubkey(4)
    pk_si = _pubkey(5)
    pk_sl = _pubkey(6)
    pk_far1 = _pubkey(7)
    pk_far2 = _pubkey(8)

    exit_report = _make_exit_unlocks_report(
        [
            {
                "address": mp_callable_small,
                "node_address": _addr(0x9002),
                "protocol_share_eth_wei": 2 * ETH,
                "exiting_validators": [],
            },
            {
                "address": mp_callable_big,
                "node_address": _addr(0x9001),
                "protocol_share_eth_wei": 5 * ETH,
                "exiting_validators": [],
            },
            {
                "address": mp_transient,
                "node_address": _addr(0x9003),
                "protocol_share_eth_wei": 4 * ETH,
                "exiting_validators": [_exit_val(0, pk_tr)],
            },
            {
                "address": mp_imminent_slow,
                "node_address": _addr(0x9005),
                "protocol_share_eth_wei": 7 * ETH,
                "exiting_validators": [_exit_val(0, pk_imm2)],
            },
            {
                "address": mp_imminent_fast,
                "node_address": _addr(0x9004),
                "protocol_share_eth_wei": 3 * ETH,
                "exiting_validators": [_exit_val(0, pk_imm1)],
            },
            {
                "address": mp_sched_watch,
                "node_address": _addr(0x9006),
                "protocol_share_eth_wei": 6 * ETH,
                "exiting_validators": [_exit_val(0, pk_sw)],
            },
            {
                "address": mp_sched_info,
                "node_address": _addr(0x9007),
                "protocol_share_eth_wei": 9 * ETH,
                "exiting_validators": [_exit_val(0, pk_si)],
            },
            {
                "address": mp_slashed_gt7d,
                "node_address": _addr(0x9008),
                "protocol_share_eth_wei": 8 * ETH,
                "exiting_validators": [_exit_val(0, pk_sl, locked=True)],
            },
            {
                "address": mp_unknown_far,
                "node_address": _addr(0x9009),
                "protocol_share_eth_wei": 1 * ETH,
                "exiting_validators": [_exit_val(0, pk_far1), _exit_val(1, pk_far2)],
            },
            {
                "address": mp_drained,
                "node_address": _addr(0x900A),
                "protocol_share_eth_wei": 0,
                "exiting_validators": [],
            },
        ]
    )

    beacon_report = _make_beacon_countdown_report(
        tmp_path,
        exit_report,
        validators_by_pubkey={
            pk_tr: _beacon_val(
                index=101,
                pubkey=pk_tr,
                withdrawal_credentials=_cred_02(mp_transient),
                status="withdrawal_possible",
                withdrawable_epoch=head_epoch,
            ),
            pk_imm1: _beacon_val(
                index=102,
                pubkey=pk_imm1,
                withdrawal_credentials=_cred_01(mp_imminent_fast),
                status="active_exiting",
                withdrawable_epoch=head_epoch + 50,
            ),
            pk_imm2: _beacon_val(
                index=103,
                pubkey=pk_imm2,
                withdrawal_credentials=_cred_01(mp_imminent_slow),
                status="active_exiting",
                withdrawable_epoch=head_epoch + 150,
            ),
            pk_sw: _beacon_val(
                index=104,
                pubkey=pk_sw,
                withdrawal_credentials=_cred_02(mp_sched_watch),
                status="active_exiting",
                withdrawable_epoch=head_epoch + 500,  # ~53h -> 24h..7d
            ),
            pk_si: _beacon_val(
                index=105,
                pubkey=pk_si,
                withdrawal_credentials=_cred_01(mp_sched_info),
                status="active_exiting",
                withdrawable_epoch=head_epoch + 2500,  # ~11.1d -> >7d
            ),
            pk_sl: _beacon_val(
                index=106,
                pubkey=pk_sl,
                withdrawal_credentials=_cred_02(mp_slashed_gt7d),
                status="active_slashed",
                withdrawable_epoch=head_epoch + 8192,  # ~36d -> slashed_long_delay
                slashed=True,
            ),
            pk_far1: _beacon_val(
                index=107,
                pubkey=pk_far1,
                withdrawal_credentials=_cred_01(mp_unknown_far),
                status="active_exiting",
                withdrawable_epoch=head_epoch + 20,
            ),
            pk_far2: _beacon_val(
                index=108,
                pubkey=pk_far2,
                withdrawal_credentials=_cred_02(mp_unknown_far),
                status="active_ongoing",
                withdrawable_epoch=cal.FAR_FUTURE_EPOCH,
                exit_epoch=cal.FAR_FUTURE_EPOCH,
            ),
        },
        head_slot=head_slot,
        tag="all7",
    )

    report = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit_report,
        beacon_countdown=beacon_report,
    )
    assert cal.verify_saturn_unlock_calendar_report(report)
    assert report["schema"] == cal.CALENDAR_SCHEMA
    assert report["rpc_cost_usd_micros"] == 0
    assert report["shadow_only"] is True
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False
    assert report["transitions"] is None
    assert report["provenance"]["snapshots_strictly_linked"] is True
    assert report["provenance"]["allow_independent_snapshots"] is False

    ordered = [
        (m["address"], m["lifecycle_state"], m["alert_level"], m["recommended_poll_interval_s"])
        for m in report["megapools"]
    ]
    assert ordered == [
        (
            mp_callable_big,
            cal.STATE_EXECUTION_UNLOCKED_CALLABLE,
            cal.ALERT_UNLOCKED_SHADOW_TRIGGER,
            12,
        ),
        (
            mp_callable_small,
            cal.STATE_EXECUTION_UNLOCKED_CALLABLE,
            cal.ALERT_UNLOCKED_SHADOW_TRIGGER,
            12,
        ),
        (
            mp_transient,
            cal.STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF,
            cal.ALERT_TRANSIENT_AWAITING_PROOF,
            12,
        ),
        (mp_imminent_fast, cal.STATE_IMMINENT_WINDOW_LT_24H, cal.ALERT_IMMINENT, 300),
        (mp_imminent_slow, cal.STATE_IMMINENT_WINDOW_LT_24H, cal.ALERT_IMMINENT, 300),
        (mp_sched_watch, cal.STATE_EXITING_SCHEDULED, cal.ALERT_WATCH, 3_600),
        (mp_sched_info, cal.STATE_EXITING_SCHEDULED, cal.ALERT_INFO, 21_600),
        (mp_slashed_gt7d, cal.STATE_SLASHED_LONG_DELAY, cal.ALERT_INFO, 21_600),
        (mp_unknown_far, cal.STATE_UNKNOWN_FAR_FUTURE, cal.ALERT_INFO, 21_600),
        (mp_drained, cal.STATE_DISTRIBUTED_OR_DRAINED, cal.ALERT_INFO, 86_400),
    ]

    # Global schedule checks.
    sched = report["schedule"]
    assert sched["global_alert_level"] == cal.ALERT_UNLOCKED_SHADOW_TRIGGER
    assert sched["recommended_next_poll_seconds"] == 12
    assert sched["recommended_next_poll_timestamp_s"] == head_ts + 12
    assert sched["recommended_next_poll_utc"] == cal.format_utc_timestamp(head_ts + 12)
    assert sched["next_unlock_window"]["address"] == mp_callable_big

    # Exact ETH conservation sums:
    # Callable = 5 + 2 = 7 ETH; Locked = 4 + 3 + 7 + 6 + 9 + 8 + 1 = 38 ETH; Pending = 45 ETH.
    s = report["summary"]
    assert s["megapools_tracked"] == 10
    assert s["active_megapools_count"] == 9
    assert s["total_callable_protocol_share_eth_wei"] == str(7 * ETH)
    assert s["total_locked_protocol_share_eth_wei"] == str(38 * ETH)
    assert s["total_pending_protocol_share_eth_wei"] == str(45 * ETH)
    assert s["total_slashed_validators"] == 1
    assert s["total_validators_ready_for_final_balance"] == 1
    assert s["total_far_future_validators"] == 1


def test_real_mainnet_wave50_jan2027_unlock_windows_and_gas_override(tmp_path: Path) -> None:
    """Reproduce exact Mainnet 2027-01-12 / 01-14 / 01-15 / 01-24 Megapool unlock calendar."""
    mp_jan12 = "0x3fe49eae00000000000000000000000000000001"
    mp_jan14 = "0x39c3911c00000000000000000000000000000002"
    mp_jan15 = "0x001026c700000000000000000000000000000003"
    mp_jan24 = "0x5061840c00000000000000000000000000000004"

    pk12, pk14, pk15, pk24 = _pubkey(12), _pubkey(14), _pubkey(15), _pubkey(24)

    exit_report = _make_exit_unlocks_report(
        [
            {
                "address": mp_jan12,
                "protocol_share_eth_wei": 4_102_327_000_000_000_000,
                "exiting_validators": [_exit_val(0, pk12)],
            },
            {
                "address": mp_jan14,
                "protocol_share_eth_wei": 6_947_336_000_000_000_000,
                "exiting_validators": [_exit_val(0, pk14)],
            },
            {
                "address": mp_jan15,
                "protocol_share_eth_wei": 542_132_000_000_000_000,
                "exiting_validators": [_exit_val(0, pk15)],
            },
            {
                "address": mp_jan24,
                "protocol_share_eth_wei": 199_857_000_000_000_000,
                "exiting_validators": [_exit_val(0, pk24, locked=True)],
            },
        ]
    )
    beacon_report = _make_beacon_countdown_report(
        tmp_path,
        exit_report,
        validators_by_pubkey={
            pk12: _beacon_val(
                index=2_400_001,
                pubkey=pk12,
                withdrawal_credentials=_cred_02(mp_jan12),
                status="active_exiting",
                withdrawable_epoch=502_535,
            ),
            pk14: _beacon_val(
                index=2_400_002,
                pubkey=pk14,
                withdrawal_credentials=_cred_02(mp_jan14),
                status="active_exiting",
                withdrawable_epoch=502_841,
            ),
            pk15: _beacon_val(
                index=2_400_003,
                pubkey=pk15,
                withdrawal_credentials=_cred_02(mp_jan15),
                status="active_exiting",
                withdrawable_epoch=503_040,
            ),
            pk24: _beacon_val(
                index=2_408_873,
                pubkey=pk24,
                withdrawal_credentials=_cred_02(mp_jan24),
                status="active_slashed",
                withdrawable_epoch=505_022,
                slashed=True,
            ),
        },
        head_slot=MAINNET_HEAD_SLOT,
        head_root=MAINNET_HEAD_ROOT,
        tag="mainnet",
    )

    report = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit_report,
        beacon_countdown=beacon_report,
    )
    assert cal.verify_saturn_unlock_calendar_report(report)
    assert report["provenance"]["beacon_head_utc"] == "2026-12-31T03:33:35Z"
    assert report["parameters"]["megapool_1d_gas"] == 301_246

    mps = report["megapools"]
    assert [(m["address"], m["lifecycle_state"], m["earliest_unlock_utc"]) for m in mps] == [
        (mp_jan12, cal.STATE_EXITING_SCHEDULED, "2027-01-12T23:44:23Z"),
        (mp_jan14, cal.STATE_EXITING_SCHEDULED, "2027-01-14T08:22:47Z"),
        (mp_jan15, cal.STATE_EXITING_SCHEDULED, "2027-01-15T05:36:23Z"),
        (mp_jan24, cal.STATE_SLASHED_LONG_DELAY, "2027-01-24T01:01:11Z"),
    ]
    assert report["schedule"]["global_alert_level"] == cal.ALERT_INFO
    assert report["schedule"]["recommended_next_poll_seconds"] == 21_600
    assert report["schedule"]["next_unlock_window"]["earliest_unlock_utc"] == "2027-01-12T23:44:23Z"

    # Verify exact breakeven gwei_x1000 with Wave 48 1d gas (301_246) and custom override.
    exp_be_jan12 = (4_102_327_000_000_000_000 * 100) // (10_000 * 301_246) // 10**6
    assert mps[0]["current_breakeven_base_fee_gwei_x1000"] == exp_be_jan12

    custom_report = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit_report,
        beacon_countdown=beacon_report,
        megapool_1d_gas=400_000,
    )
    assert cal.verify_saturn_unlock_calendar_report(custom_report)
    exp_be_400k = (4_102_327_000_000_000_000 * 100) // (10_000 * 400_000) // 10**6
    assert custom_report["megapools"][0]["current_breakeven_base_fee_gwei_x1000"] == exp_be_400k


# ---------------------------------------------------------------------------
# 2. Exact boundary conditions: cadence tiers, partial pubkeys, empty/drained
# ---------------------------------------------------------------------------


def test_cadence_and_state_exact_boundaries() -> None:
    """Verify exact 0s, 86400s, 86412s, 604800s, 604812s and slashed-near-unlock boundaries."""
    # Exact 86_400s -> imminent_window_lt_24h (300s); 86_412s -> exiting_scheduled (3600s, watch).
    assert (
        cal.classify_megapool_lifecycle_state(
            exiting_validator_count=1,
            pending_protocol_share_eth_wei=ETH,
            resolved_validator_count=1,
            all_exiting_pubkeys_resolved=True,
            far_future_validator_count=0,
            slashed_validator_count=0,
            max_withdrawable_epoch=500_225,
            head_epoch=500_000,
            seconds_until_unlock=86_400,
        )
        == cal.STATE_IMMINENT_WINDOW_LT_24H
    )
    assert (
        cal.classify_megapool_lifecycle_state(
            exiting_validator_count=1,
            pending_protocol_share_eth_wei=ETH,
            resolved_validator_count=1,
            all_exiting_pubkeys_resolved=True,
            far_future_validator_count=0,
            slashed_validator_count=0,
            max_withdrawable_epoch=500_226,
            head_epoch=500_000,
            seconds_until_unlock=86_412,
        )
        == cal.STATE_EXITING_SCHEDULED
    )
    # Slashed validator crossing below 24h escalates to imminent_window_lt_24h; at 0s -> transient.
    assert (
        cal.classify_megapool_lifecycle_state(
            exiting_validator_count=1,
            pending_protocol_share_eth_wei=ETH,
            resolved_validator_count=1,
            all_exiting_pubkeys_resolved=True,
            far_future_validator_count=0,
            slashed_validator_count=1,
            max_withdrawable_epoch=500_100,
            head_epoch=500_000,
            seconds_until_unlock=38_400,
        )
        == cal.STATE_IMMINENT_WINDOW_LT_24H
    )
    assert (
        cal.classify_megapool_lifecycle_state(
            exiting_validator_count=1,
            pending_protocol_share_eth_wei=ETH,
            resolved_validator_count=1,
            all_exiting_pubkeys_resolved=True,
            far_future_validator_count=0,
            slashed_validator_count=1,
            max_withdrawable_epoch=500_000,
            head_epoch=500_000,
            seconds_until_unlock=0,
        )
        == cal.STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF
    )
    # Incomplete pubkey resolution at 0s MUST NOT claim beacon_withdrawable_awaiting_final_proof.
    assert (
        cal.classify_megapool_lifecycle_state(
            exiting_validator_count=2,
            pending_protocol_share_eth_wei=ETH,
            resolved_validator_count=1,
            all_exiting_pubkeys_resolved=False,
            far_future_validator_count=0,
            slashed_validator_count=0,
            max_withdrawable_epoch=500_000,
            head_epoch=500_000,
            seconds_until_unlock=0,
        )
        == cal.STATE_UNKNOWN_FAR_FUTURE
    )

    # Alert & poll boundaries across 7d (604_800s).
    assert (
        cal.determine_alert_level(
            lifecycle_state=cal.STATE_EXITING_SCHEDULED, seconds_until_unlock=604_800
        )
        == cal.ALERT_WATCH
    )
    assert (
        cal.determine_recommended_poll_interval_s(
            lifecycle_state=cal.STATE_EXITING_SCHEDULED, seconds_until_unlock=604_800
        )
        == 3_600
    )
    assert (
        cal.determine_alert_level(
            lifecycle_state=cal.STATE_EXITING_SCHEDULED, seconds_until_unlock=604_812
        )
        == cal.ALERT_INFO
    )
    assert (
        cal.determine_recommended_poll_interval_s(
            lifecycle_state=cal.STATE_EXITING_SCHEDULED, seconds_until_unlock=604_812
        )
        == 21_600
    )
    # Slashed validator within 24h..7d also tightens to watch / 3_600s.
    assert (
        cal.determine_alert_level(
            lifecycle_state=cal.STATE_SLASHED_LONG_DELAY, seconds_until_unlock=400_000
        )
        == cal.ALERT_WATCH
    )
    assert (
        cal.determine_recommended_poll_interval_s(
            lifecycle_state=cal.STATE_SLASHED_LONG_DELAY, seconds_until_unlock=400_000
        )
        == 3_600
    )


def test_empty_and_all_drained_calendars(tmp_path: Path) -> None:
    """Empty or all-drained watchlists yield next_unlock_window=None and 86_400s idle poll."""
    mp_d = _addr(0x2001)
    for tag, specs in (
        ("empty", []),
        ("drained", [{"address": mp_d, "protocol_share_eth_wei": 0, "exiting_validators": []}]),
    ):
        exit_r = _make_exit_unlocks_report(specs)
        beacon_r = _make_beacon_countdown_report(tmp_path, exit_r, {}, tag=tag)
        report = cal.build_saturn_unlock_calendar(exit_unlocks=exit_r, beacon_countdown=beacon_r)
        assert cal.verify_saturn_unlock_calendar_report(report)
        assert report["schedule"]["global_alert_level"] == cal.ALERT_INFO
        assert report["schedule"]["recommended_next_poll_seconds"] == 86_400
        assert report["schedule"]["next_unlock_window"] is None
        assert report["summary"]["active_megapools_count"] == 0


# ---------------------------------------------------------------------------
# 3. Pure-integer bounded accrual projection & clamping
# ---------------------------------------------------------------------------


def test_accrual_projection_positive_clamped_nonpositive_unknown_and_disabled(
    tmp_path: Path,
) -> None:
    """Verify exact positive accrual, clamps, non-positive=0, unknown=0, and disabled modes."""
    head_epoch = 500_000
    head_slot = head_epoch * 32
    mp_pos = _addr(0x3001)
    mp_clamp = _addr(0x3002)
    mp_neg = _addr(0x3003)
    mp_unknown = _addr(0x3004)
    pk1, pk2, pk3, pk4 = _pubkey(31), _pubkey(32), _pubkey(33), _pubkey(34)

    # baseline 1_000 blocks earlier -> velocity_per_1000_blocks == proto_delta!
    exit_report = _make_exit_unlocks_report(
        [
            {
                "address": mp_pos,
                "protocol_share_eth_wei": 3 * ETH,
                "baseline_exiting_validator_count": 1,
                "baseline_pending_rewards_wei": 2_900_000_000_000_000_000,
                "baseline_protocol_share_eth_wei": 2_900_000_000_000_000_000,  # +0.1 ETH / 1k blk
                "exiting_validators": [_exit_val(0, pk1)],
            },
            {
                "address": mp_clamp,
                "protocol_share_eth_wei": 5 * ETH,
                "baseline_exiting_validator_count": 1,
                "baseline_pending_rewards_wei": 1 * ETH,
                "baseline_protocol_share_eth_wei": 1 * ETH,  # +4.0 ETH / 1k blk -> huge!
                "exiting_validators": [_exit_val(0, pk2)],
            },
            {
                "address": mp_neg,
                "protocol_share_eth_wei": 2 * ETH,
                "baseline_exiting_validator_count": 1,
                "baseline_pending_rewards_wei": 3 * ETH,
                "baseline_protocol_share_eth_wei": 3 * ETH,  # -1.0 ETH / 1k blk -> non-positive
                "exiting_validators": [_exit_val(0, pk3)],
            },
            {
                "address": mp_unknown,
                "protocol_share_eth_wei": 4 * ETH,
                # No baseline -> velocity is None
                "exiting_validators": [_exit_val(0, pk4)],
            },
        ],
        block_number=26_748_000,
        baseline_block_number=26_747_000,
    )
    beacon_report = _make_beacon_countdown_report(
        tmp_path,
        exit_report,
        validators_by_pubkey={
            # +1000 epochs = 32_000 slots = 384_000s (~4.44d, within 30d cap).
            pk1: _beacon_val(
                index=301,
                pubkey=pk1,
                withdrawal_credentials=_cred_01(mp_pos),
                status="active_exiting",
                withdrawable_epoch=head_epoch + 1_000,
            ),
            # +10_000 epochs = 320_000 slots = 3_840_000s (~44.4d > 30d cap & > 10 ETH cap).
            pk2: _beacon_val(
                index=302,
                pubkey=pk2,
                withdrawal_credentials=_cred_01(mp_clamp),
                status="active_exiting",
                withdrawable_epoch=head_epoch + 10_000,
            ),
            pk3: _beacon_val(
                index=303,
                pubkey=pk3,
                withdrawal_credentials=_cred_01(mp_neg),
                status="active_exiting",
                withdrawable_epoch=head_epoch + 1_000,
            ),
            pk4: _beacon_val(
                index=304,
                pubkey=pk4,
                withdrawal_credentials=_cred_01(mp_unknown),
                status="active_exiting",
                withdrawable_epoch=head_epoch + 1_000,
            ),
        },
        head_slot=head_slot,
        tag="accrual",
    )

    report = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit_report,
        beacon_countdown=beacon_report,
    )
    assert cal.verify_saturn_unlock_calendar_report(report)
    by_addr = {m["address"]: m for m in report["megapools"]}

    # mp_pos: +0.1 ETH / 1000 blocks * 32_000 remaining blocks = +3.2 ETH (unclamped).
    m_pos = by_addr[mp_pos]
    assert m_pos["accrual_projection"]["projection_only"] is True
    assert m_pos["accrual_projection"]["clamped"] is False
    assert m_pos["accrual_projection"]["remaining_blocks_estimate"] == 32_000
    assert m_pos["projected_additional_protocol_share_wei"] == str(32 * ETH // 10)
    assert m_pos["projected_protocol_share_at_unlock_wei"] == str(62 * ETH // 10)

    # mp_clamp: clamped to max_projected_additional_eth_wei (10 ETH).
    m_cl = by_addr[mp_clamp]
    assert m_cl["accrual_projection"]["projection_only"] is True
    assert m_cl["accrual_projection"]["clamped"] is True
    assert (
        m_cl["accrual_projection"]["effective_blocks_used"]
        == cal.DEFAULT_MAX_PROJECTION_HORIZON_SECONDS // 12
    )
    assert m_cl["projected_additional_protocol_share_wei"] == str(10 * ETH)
    assert m_cl["projected_protocol_share_at_unlock_wei"] == str(15 * ETH)

    # mp_neg & mp_unknown -> 0 additional projection.
    assert by_addr[mp_neg]["projected_additional_protocol_share_wei"] == "0"
    assert by_addr[mp_neg]["projected_protocol_share_at_unlock_wei"] == str(2 * ETH)
    assert by_addr[mp_unknown]["projected_additional_protocol_share_wei"] == "0"
    assert by_addr[mp_unknown]["projected_protocol_share_at_unlock_wei"] == str(4 * ETH)

    # Horizon-only clamp check (large wei cap, short horizon cap).
    horizon_only = cal.compute_bounded_accrual_projection(
        pending_protocol_share_eth_wei=ETH,
        exiting_validator_count=1,
        seconds_until_unlock=200_000 * 12,
        velocity_per_1000_blocks_wei=10**15,
        accrual_projection_enabled=True,
        max_projection_horizon_seconds=100_000 * 12,
        max_projected_additional_eth_wei=100 * ETH,
    )
    assert horizon_only["clamped"] is True
    assert horizon_only["effective_blocks_used"] == 100_000
    assert horizon_only["projected_additional_protocol_share_wei"] == str(100 * 10**15)

    # Disabled accrual projection forces all additional projections to 0.
    disabled = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit_report,
        beacon_countdown=beacon_report,
        accrual_projection_enabled=False,
    )
    assert cal.verify_saturn_unlock_calendar_report(disabled)
    assert disabled["summary"]["total_projected_additional_protocol_share_wei"] == "0"
    assert all(m["accrual_projection"]["enabled"] is False for m in disabled["megapools"])


# ---------------------------------------------------------------------------
# 4. State-transition diffs: promotion, unlock, slashing, epoch drift, monotonic check
# ---------------------------------------------------------------------------


def test_transitions_promotion_unlock_slashing_drift_and_verifier(tmp_path: Path) -> None:
    """Test state promotion, newly ready, newly unlocked, newly slashed, epoch drift & delta."""
    mp_promote = _addr(0x4001)  # exiting_scheduled -> beacon_withdrawable_awaiting_final_proof
    mp_unlock = _addr(0x4002)  # imminent_window_lt_24h -> execution_unlocked_callable
    mp_slash = _addr(0x4003)  # exiting_scheduled -> slashed_long_delay (drift +8192!)
    mp_drift = _addr(0x4004)  # exiting_scheduled -> exiting_scheduled (max_withdrawable_epoch +50)
    mp_removed = _addr(0x4005)
    mp_added = _addr(0x4006)

    pk_p = _pubkey(41)
    pk_u = _pubkey(42)
    pk_s = _pubkey(43)
    pk_d = _pubkey(44)
    pk_r = _pubkey(45)
    pk_a = _pubkey(46)

    ep0 = 500_000
    slot0 = ep0 * 32

    exit0 = _make_exit_unlocks_report(
        [
            {
                "address": mp_promote,
                "protocol_share_eth_wei": 4 * ETH,
                "exiting_validators": [_exit_val(0, pk_p)],
            },
            {
                "address": mp_unlock,
                "protocol_share_eth_wei": 5 * ETH,
                "exiting_validators": [_exit_val(0, pk_u)],
            },
            {
                "address": mp_slash,
                "protocol_share_eth_wei": 2 * ETH,
                "exiting_validators": [_exit_val(0, pk_s)],
            },
            {
                "address": mp_drift,
                "protocol_share_eth_wei": 3 * ETH,
                "exiting_validators": [_exit_val(0, pk_d)],
            },
            {
                "address": mp_removed,
                "protocol_share_eth_wei": 1 * ETH,
                "exiting_validators": [_exit_val(0, pk_r)],
            },
        ],
        block_number=26_747_144,
    )
    bc0 = _make_beacon_countdown_report(
        tmp_path,
        exit0,
        validators_by_pubkey={
            pk_p: _beacon_val(
                index=401,
                pubkey=pk_p,
                withdrawal_credentials=_cred_01(mp_promote),
                status="active_exiting",
                withdrawable_epoch=ep0 + 300,
            ),
            pk_u: _beacon_val(
                index=402,
                pubkey=pk_u,
                withdrawal_credentials=_cred_01(mp_unlock),
                status="active_exiting",
                withdrawable_epoch=ep0 + 100,
            ),
            pk_s: _beacon_val(
                index=403,
                pubkey=pk_s,
                withdrawal_credentials=_cred_02(mp_slash),
                status="active_exiting",
                withdrawable_epoch=ep0 + 600,
            ),
            pk_d: _beacon_val(
                index=404,
                pubkey=pk_d,
                withdrawal_credentials=_cred_01(mp_drift),
                status="active_exiting",
                withdrawable_epoch=ep0 + 800,
            ),
            pk_r: _beacon_val(
                index=405,
                pubkey=pk_r,
                withdrawal_credentials=_cred_01(mp_removed),
                status="active_exiting",
                withdrawable_epoch=ep0 + 900,
            ),
        },
        head_slot=slot0,
        tag="t0",
    )
    cal0 = cal.build_saturn_unlock_calendar(exit_unlocks=exit0, beacon_countdown=bc0)
    assert cal.verify_saturn_unlock_calendar_report(cal0)

    # Advance 350 epochs (11_200 slots = 134_400s).
    ep1 = ep0 + 350
    slot1 = ep1 * 32
    exit1 = _make_exit_unlocks_report(
        [
            {
                "address": mp_promote,
                "protocol_share_eth_wei": 4_500_000_000_000_000_000,
                "exiting_validators": [_exit_val(0, pk_p)],
            },
            {
                "address": mp_unlock,
                "protocol_share_eth_wei": 5_200_000_000_000_000_000,
                "exiting_validators": [],
            },
            {
                "address": mp_slash,
                "protocol_share_eth_wei": 2_100_000_000_000_000_000,
                "exiting_validators": [_exit_val(0, pk_s, locked=True)],
            },
            {
                "address": mp_drift,
                "protocol_share_eth_wei": 3_000_000_000_000_000_000,
                "exiting_validators": [_exit_val(0, pk_d)],
            },
            {
                "address": mp_added,
                "protocol_share_eth_wei": 1_000_000_000_000_000_000,
                "exiting_validators": [_exit_val(0, pk_a)],
            },
        ],
        block_number=26_758_344,
    )
    bc1 = _make_beacon_countdown_report(
        tmp_path,
        exit1,
        validators_by_pubkey={
            pk_p: _beacon_val(
                index=401,
                pubkey=pk_p,
                withdrawal_credentials=_cred_01(mp_promote),
                status="withdrawal_possible",
                withdrawable_epoch=ep0 + 300,
            ),
            pk_s: _beacon_val(
                index=403,
                pubkey=pk_s,
                withdrawal_credentials=_cred_02(mp_slash),
                status="exited_slashed",
                withdrawable_epoch=ep0 + 600 + 8192,
                slashed=True,
            ),
            pk_d: _beacon_val(
                index=404,
                pubkey=pk_d,
                withdrawal_credentials=_cred_01(mp_drift),
                status="active_exiting",
                withdrawable_epoch=ep0 + 850,
            ),
            pk_a: _beacon_val(
                index=406,
                pubkey=pk_a,
                withdrawal_credentials=_cred_02(mp_added),
                status="active_exiting",
                withdrawable_epoch=ep1 + 500,
            ),
        },
        head_slot=slot1,
        tag="t1",
    )
    cal1 = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit1,
        beacon_countdown=bc1,
        previous_calendar=cal0,
    )
    assert cal.verify_saturn_unlock_calendar_report(cal1)
    assert cal.verify_saturn_unlock_calendar_transition(cal0, cal1)

    tr = cal1["transitions"]
    assert tr is not None
    assert tr["elapsed_slots"] == 11_200
    assert tr["elapsed_seconds"] == 11_200 * 12
    assert tr["elapsed_execution_blocks"] == 11_200
    assert tr["state_changes"] == [
        {
            "megapool": mp_promote,
            "from_state": cal.STATE_EXITING_SCHEDULED,
            "to_state": cal.STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF,
        },
        {
            "megapool": mp_unlock,
            "from_state": cal.STATE_IMMINENT_WINDOW_LT_24H,
            "to_state": cal.STATE_EXECUTION_UNLOCKED_CALLABLE,
        },
        {
            "megapool": mp_slash,
            "from_state": cal.STATE_EXITING_SCHEDULED,
            "to_state": cal.STATE_SLASHED_LONG_DELAY,
        },
    ]
    assert tr["newly_unlocked_megapools"] == [mp_unlock]
    assert [v["pubkey_hex"] for v in tr["newly_ready_for_final_balance_validators"]] == [pk_p]
    assert [v["pubkey_hex"] for v in tr["newly_slashed_validators"]] == [pk_s]
    assert tr["added_megapools"] == [mp_added]
    assert tr["removed_megapools"] == [mp_removed]
    # Total pending: prev = 15 ETH, curr = 15.8 ETH -> +0.8 ETH.
    assert tr["total_protocol_share_delta_wei"] == str(8 * ETH // 10)
    # Total locked: prev = 15 ETH, curr = 10.6 ETH (5.2 unlocked!) -> -4.4 ETH.
    assert tr["total_locked_protocol_share_delta_wei"] == str(-44 * ETH // 10)
    assert tr["countdown_drift_detected"] is True
    assert tr["countdown_drifts"] == [
        {
            "megapool": mp_slash,
            "previous_max_withdrawable_epoch": ep0 + 600,
            "current_max_withdrawable_epoch": ep0 + 600 + 8192,
            "epoch_delta": 8192,
        },
        {
            "megapool": mp_drift,
            "previous_max_withdrawable_epoch": ep0 + 800,
            "current_max_withdrawable_epoch": ep0 + 850,
            "epoch_delta": 50,
        },
    ]


def test_clean_unlock_does_not_trigger_false_countdown_drift(tmp_path: Path) -> None:
    """Unlocking on schedule (exiting -> 0) sets newly_unlocked without false drift alarm."""
    mp = _addr(0x4101)
    pk = _pubkey(410)
    ep0 = 500_000
    exit0 = _make_exit_unlocks_report(
        [
            {
                "address": mp,
                "protocol_share_eth_wei": 3 * ETH,
                "exiting_validators": [_exit_val(0, pk)],
            }
        ],
        block_number=26_747_144,
    )
    bc0 = _make_beacon_countdown_report(
        tmp_path,
        exit0,
        {
            pk: _beacon_val(
                index=410,
                pubkey=pk,
                withdrawal_credentials=_cred_01(mp),
                status="withdrawal_possible",
                withdrawable_epoch=ep0,
            )
        },
        head_slot=ep0 * 32,
        tag="clean0",
    )
    cal0 = cal.build_saturn_unlock_calendar(exit_unlocks=exit0, beacon_countdown=bc0)

    exit1 = _make_exit_unlocks_report(
        [{"address": mp, "protocol_share_eth_wei": 0, "exiting_validators": []}],
        block_number=26_747_150,
    )
    bc1 = _make_beacon_countdown_report(tmp_path, exit1, {}, head_slot=ep0 * 32 + 6, tag="clean1")
    cal1 = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit1, beacon_countdown=bc1, previous_calendar=cal0
    )
    assert cal.verify_saturn_unlock_calendar_transition(cal0, cal1)
    assert cal1["transitions"]["newly_unlocked_megapools"] == [mp]
    assert cal1["transitions"]["countdown_drift_detected"] is False
    assert cal1["transitions"]["countdown_drifts"] == []
    assert cal1["transitions"]["total_protocol_share_delta_wei"] == str(-3 * ETH)


def test_non_monotonic_head_and_conflicting_roots_rejected(tmp_path: Path) -> None:
    """Reject head_slot < prev.head_slot, conflicting head_root at same slot, & older EL block."""
    mp = _addr(0x4201)
    pk = _pubkey(420)
    exit_hi = _make_exit_unlocks_report(
        [
            {
                "address": mp,
                "protocol_share_eth_wei": 2 * ETH,
                "exiting_validators": [_exit_val(0, pk)],
            }
        ],
        block_number=26_748_000,
    )
    bc_hi = _make_beacon_countdown_report(
        tmp_path,
        exit_hi,
        {
            pk: _beacon_val(
                index=420,
                pubkey=pk,
                withdrawal_credentials=_cred_01(mp),
                status="active_exiting",
                withdrawable_epoch=501_000,
            )
        },
        head_slot=500_010 * 32,
        head_root="0x" + "aa" * 32,
        tag="mono_hi",
    )
    cal_prev = cal.build_saturn_unlock_calendar(exit_unlocks=exit_hi, beacon_countdown=bc_hi)

    # 1. Backward Beacon head_slot rejected.
    bc_lo = _make_beacon_countdown_report(
        tmp_path,
        exit_hi,
        {
            pk: _beacon_val(
                index=420,
                pubkey=pk,
                withdrawal_credentials=_cred_01(mp),
                status="active_exiting",
                withdrawable_epoch=501_000,
            )
        },
        head_slot=500_005 * 32,
        tag="mono_lo",
    )
    with pytest.raises(ValueError, match="non-monotonic Beacon head_slot"):
        cal.build_saturn_unlock_calendar(
            exit_unlocks=exit_hi, beacon_countdown=bc_lo, previous_calendar=cal_prev
        )

    # 2. Identical head_slot with conflicting head_root rejected.
    bc_fork = _make_beacon_countdown_report(
        tmp_path,
        exit_hi,
        {
            pk: _beacon_val(
                index=420,
                pubkey=pk,
                withdrawal_credentials=_cred_01(mp),
                status="active_exiting",
                withdrawable_epoch=501_000,
            )
        },
        head_slot=500_010 * 32,
        head_root="0x" + "bb" * 32,
        tag="mono_fork",
    )
    with pytest.raises(ValueError, match="conflicting Beacon head_root"):
        cal.build_saturn_unlock_calendar(
            exit_unlocks=exit_hi, beacon_countdown=bc_fork, previous_calendar=cal_prev
        )

    # 3. Backward execution block_number rejected.
    exit_lo = _make_exit_unlocks_report(
        [
            {
                "address": mp,
                "protocol_share_eth_wei": 2 * ETH,
                "exiting_validators": [_exit_val(0, pk)],
            }
        ],
        block_number=26_747_999,
    )
    bc_for_lo = _make_beacon_countdown_report(
        tmp_path,
        exit_lo,
        {
            pk: _beacon_val(
                index=420,
                pubkey=pk,
                withdrawal_credentials=_cred_01(mp),
                status="active_exiting",
                withdrawable_epoch=501_000,
            )
        },
        head_slot=500_012 * 32,
        tag="mono_el_lo",
    )
    with pytest.raises(ValueError, match="non-monotonic execution block_number"):
        cal.build_saturn_unlock_calendar(
            exit_unlocks=exit_lo, beacon_countdown=bc_for_lo, previous_calendar=cal_prev
        )


# ---------------------------------------------------------------------------
# 5. Cross-artifact SHA-256 strict match & independent-snapshots opt-in
# ---------------------------------------------------------------------------


def test_cross_artifact_hash_mismatch_rejected_unless_independent_flag_set(tmp_path: Path) -> None:
    """Default rejects mismatched exit_unlocks_sha256; explicit opt-in pairs fresher EL safely."""
    mp = _addr(0x5001)
    pk = _pubkey(501)
    exit_old = _make_exit_unlocks_report(
        [
            {
                "address": mp,
                "protocol_share_eth_wei": 4 * ETH,
                "exiting_validators": [_exit_val(0, pk)],
            }
        ],
        block_number=26_747_144,
    )
    beacon_old = _make_beacon_countdown_report(
        tmp_path,
        exit_old,
        {
            pk: _beacon_val(
                index=501,
                pubkey=pk,
                withdrawal_credentials=_cred_01(mp),
                status="withdrawal_possible",
                withdrawable_epoch=500_000,
            )
        },
        head_slot=500_000 * 32,
        tag="indep_old",
    )
    # Fresher execution snapshot: exiting lock just cleared!
    exit_fresh = _make_exit_unlocks_report(
        [
            {
                "address": mp,
                "protocol_share_eth_wei": 4_100_000_000_000_000_000,
                "exiting_validators": [],
            }
        ],
        block_number=26_747_155,
    )

    with pytest.raises(ValueError, match="cross-artifact hash mismatch"):
        cal.build_saturn_unlock_calendar(exit_unlocks=exit_fresh, beacon_countdown=beacon_old)

    report = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit_fresh,
        beacon_countdown=beacon_old,
        allow_independent_snapshots=True,
    )
    assert cal.verify_saturn_unlock_calendar_report(report)
    assert report["provenance"]["allow_independent_snapshots"] is True
    assert report["provenance"]["snapshots_strictly_linked"] is False
    assert report["megapools"][0]["lifecycle_state"] == cal.STATE_EXECUTION_UNLOCKED_CALLABLE
    assert report["megapools"][0]["alert_level"] == cal.ALERT_UNLOCKED_SHADOW_TRIGGER
    assert report["megapools"][0]["recommended_poll_interval_s"] == 12
    assert report["megapools"][0]["current_locked_protocol_share_eth_wei"] == "0"
    assert (
        report["megapools"][0]["current_callable_protocol_share_eth_wei"] == "4100000000000000000"
    )


# ---------------------------------------------------------------------------
# 6. Comprehensive tamper matrix (raw & resealed)
# ---------------------------------------------------------------------------


def _build_transition_pair(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    mp = _addr(0x6001)
    pk = _pubkey(601)
    ep0 = 500_000
    exit0 = _make_exit_unlocks_report(
        [
            {
                "address": mp,
                "protocol_share_eth_wei": 4 * ETH,
                "exiting_validators": [_exit_val(0, pk)],
            }
        ],
        block_number=26_747_144,
    )
    bc0 = _make_beacon_countdown_report(
        tmp_path,
        exit0,
        {
            pk: _beacon_val(
                index=601,
                pubkey=pk,
                withdrawal_credentials=_cred_01(mp),
                status="active_exiting",
                withdrawable_epoch=ep0 + 200,
            )
        },
        head_slot=ep0 * 32,
        tag="tamper0",
    )
    c0 = cal.build_saturn_unlock_calendar(exit_unlocks=exit0, beacon_countdown=bc0)

    exit1 = _make_exit_unlocks_report(
        [
            {
                "address": mp,
                "protocol_share_eth_wei": 4_200_000_000_000_000_000,
                "exiting_validators": [_exit_val(0, pk)],
            }
        ],
        block_number=26_747_244,
    )
    bc1 = _make_beacon_countdown_report(
        tmp_path,
        exit1,
        {
            pk: _beacon_val(
                index=601,
                pubkey=pk,
                withdrawal_credentials=_cred_01(mp),
                status="withdrawal_possible",
                withdrawable_epoch=ep0 + 200,
            )
        },
        head_slot=(ep0 + 200) * 32,
        tag="tamper1",
    )
    c1 = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit1, beacon_countdown=bc1, previous_calendar=c0
    )
    return c0, c1


def _t_raw_no_reseal(r: dict[str, Any]) -> None:
    r["summary"]["megapools_tracked"] = 99


def _t_unlock_exec(r: dict[str, Any]) -> None:
    r["execution_eligible"] = True


def _t_unlock_release(r: dict[str, Any]) -> None:
    r["release_permitted"] = True


def _t_unlock_promo(r: dict[str, Any]) -> None:
    r["promotion_evaluated"] = True


def _t_unlock_5bps(r: dict[str, Any]) -> None:
    r["counts_toward_direct_5bps_gate"] = True


def _t_shadow_false(r: dict[str, Any]) -> None:
    r["shadow_only"] = False


def _t_rpc_cost(r: dict[str, Any]) -> None:
    r["rpc_cost_usd_micros"] = 1


def _t_bad_schema(r: dict[str, Any]) -> None:
    r["schema"] = "oasis.reth-saturn-unlock-calendar.v99"


def _t_extra_key(r: dict[str, Any]) -> None:
    r["rogue"] = 1


def _t_bad_lifecycle(r: dict[str, Any]) -> None:
    r["megapools"][0]["lifecycle_state"] = cal.STATE_EXITING_SCHEDULED


def _t_bad_alert(r: dict[str, Any]) -> None:
    r["megapools"][0]["alert_level"] = cal.ALERT_INFO


def _t_bad_poll(r: dict[str, Any]) -> None:
    r["megapools"][0]["recommended_poll_interval_s"] = 300


def _t_bad_breakeven(r: dict[str, Any]) -> None:
    r["megapools"][0]["current_breakeven_base_fee_gwei_x1000"] += 1


def _t_projection_only_false(r: dict[str, Any]) -> None:
    r["megapools"][0]["accrual_projection"]["projection_only"] = False


def _t_conservation_break(r: dict[str, Any]) -> None:
    r["megapools"][0]["current_callable_protocol_share_eth_wei"] = "1"


def _t_strict_link_lie(r: dict[str, Any]) -> None:
    r["provenance"]["snapshots_strictly_linked"] = False


def _t_transition_elapsed_lie(r: dict[str, Any]) -> None:
    r["transitions"]["elapsed_seconds"] += 12


def _t_transition_drift_flag_lie(r: dict[str, Any]) -> None:
    r["transitions"]["countdown_drift_detected"] = True


def _t_transition_unlocked_lie(r: dict[str, Any]) -> None:
    r["transitions"]["newly_unlocked_megapools"] = [r["megapools"][0]["address"]]


def _t_schedule_poll_lie(r: dict[str, Any]) -> None:
    r["schedule"]["recommended_next_poll_seconds"] = 999


@pytest.mark.parametrize(
    ("mutator", "reseal", "label"),
    [
        (_t_raw_no_reseal, False, "raw_unresealed"),
        (_t_unlock_exec, True, "execution_eligible_true"),
        (_t_unlock_release, True, "release_permitted_true"),
        (_t_unlock_promo, True, "promotion_evaluated_true"),
        (_t_unlock_5bps, True, "5bps_gate_true"),
        (_t_shadow_false, True, "shadow_only_false"),
        (_t_rpc_cost, True, "nonzero_rpc_cost"),
        (_t_bad_schema, True, "bad_schema"),
        (_t_extra_key, True, "extra_top_key"),
        (_t_bad_lifecycle, True, "wrong_lifecycle_state"),
        (_t_bad_alert, True, "wrong_alert_level"),
        (_t_bad_poll, True, "wrong_poll_interval"),
        (_t_bad_breakeven, True, "wrong_breakeven"),
        (_t_projection_only_false, True, "projection_only_false"),
        (_t_conservation_break, True, "wei_conservation_broken"),
        (_t_strict_link_lie, True, "strict_link_without_opt_in"),
        (_t_transition_elapsed_lie, True, "transition_elapsed_mismatch"),
        (_t_transition_drift_flag_lie, True, "transition_drift_flag_mismatch"),
        (_t_transition_unlocked_lie, True, "transition_unlocked_mismatch"),
        (_t_schedule_poll_lie, True, "schedule_poll_mismatch"),
    ],
)
def test_calendar_verifier_tamper_matrix(
    tmp_path: Path,
    mutator: Callable[[dict[str, Any]], None],
    reseal: bool,
    label: str,
) -> None:
    """Every raw or resealed semantic tamper MUST fail verify_saturn_unlock_calendar_report."""
    _, c1 = _build_transition_pair(tmp_path)
    tampered = copy.deepcopy(c1)
    mutator(tampered)
    if reseal:
        tampered = cal.seal_saturn_unlock_calendar_report(tampered)
    assert cal.verify_saturn_unlock_calendar_report(tampered) is False, label
    with pytest.raises(ValueError, match="unverified"):
        cal.render_saturn_unlock_calendar_markdown(tampered)


def test_verifier_rejects_float_and_tampered_inputs(tmp_path: Path) -> None:
    """Reject floats in calendar reports and reject tampered upstream Wave 49/50 inputs."""
    c0, _ = _build_transition_pair(tmp_path)
    with_float = copy.deepcopy(c0)
    with_float["provenance"]["extra_float"] = 1.5
    assert cal.verify_saturn_unlock_calendar_report(with_float) is False

    mp = _addr(0x6101)
    pk = _pubkey(610)
    exit_r = _make_exit_unlocks_report(
        [
            {
                "address": mp,
                "protocol_share_eth_wei": 2 * ETH,
                "exiting_validators": [_exit_val(0, pk)],
            }
        ]
    )
    bc_r = _make_beacon_countdown_report(
        tmp_path,
        exit_r,
        {
            pk: _beacon_val(
                index=610,
                pubkey=pk,
                withdrawal_credentials=_cred_01(mp),
                status="active_exiting",
                withdrawable_epoch=501_000,
            )
        },
        tag="bad_in",
    )

    bad_exit = copy.deepcopy(exit_r)
    bad_exit["execution_eligible"] = True
    bad_exit = exit_probe.seal_exit_unlock_report(bad_exit)
    with pytest.raises(ValueError, match="exit_unlocks failed"):
        cal.build_saturn_unlock_calendar(exit_unlocks=bad_exit, beacon_countdown=bc_r)

    bad_bc = copy.deepcopy(bc_r)
    bad_bc["summary"]["slashed_validators_total"] = 99
    bad_bc = bprobe.seal_beacon_unlock_countdown_report(bad_bc)
    with pytest.raises(ValueError, match="beacon_countdown failed"):
        cal.build_saturn_unlock_calendar(exit_unlocks=exit_r, beacon_countdown=bad_bc)


# ---------------------------------------------------------------------------
# 7. CLI atomic exclusive write, Markdown rendering, symlink & overwrite refusal
# ---------------------------------------------------------------------------


def test_cli_end_to_end_json_md_transitions_and_safety_refusals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI writes atomic JSON & MD, diffs previous calendar, and refuses symlinks/overwrites."""
    mp = _addr(0x7001)
    pk = _pubkey(701)
    ep0 = 500_000

    exit0 = _make_exit_unlocks_report(
        [
            {
                "address": mp,
                "protocol_share_eth_wei": 4 * ETH,
                "exiting_validators": [_exit_val(0, pk)],
            }
        ],
        block_number=26_747_144,
    )
    bc0 = _make_beacon_countdown_report(
        tmp_path,
        exit0,
        {
            pk: _beacon_val(
                index=701,
                pubkey=pk,
                withdrawal_credentials=_cred_02(mp),
                status="active_exiting",
                withdrawable_epoch=ep0 + 500,
            )
        },
        head_slot=ep0 * 32,
        tag="cli0",
    )
    exit0_path = tmp_path / "exit0.json"
    bc0_path = tmp_path / "bc0.json"
    exit0_path.write_bytes(canonical_json(exit0) + b"\n")
    bc0_path.write_bytes(canonical_json(bc0) + b"\n")

    cal0_json = tmp_path / "out" / "cal0.json"
    cal0_md = tmp_path / "out" / "cal0.md"
    rc = cli.main(
        [
            "--exit-unlocks-json",
            str(exit0_path),
            "--beacon-countdown-json",
            str(bc0_path),
            "--output-json",
            str(cal0_json),
            "--output-md",
            str(cal0_md),
        ]
    )
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["schema"] == cal.CALENDAR_SCHEMA
    assert stdout_doc["shadow_only"] is True
    assert stdout_doc["execution_eligible"] is False
    assert stdout_doc["rpc_cost_usd_micros"] == 0
    assert stdout_doc["has_transitions"] is False

    assert cal0_json.is_file()
    assert (cal0_json.stat().st_mode & 0o777) == 0o644
    loaded0 = cal.strict_json_loads(cal0_json.read_bytes())
    assert isinstance(loaded0, dict)
    assert cal.verify_saturn_unlock_calendar_report(loaded0)
    md0 = cal0_md.read_text(encoding="utf-8")
    assert cal.CALENDAR_SCHEMA in md0
    assert loaded0["report_sha256"] in md0
    assert "shadow_only=true" in md0

    # Refuses overwrite of existing --output-json and --output-md.
    rc_ow = cli.main(
        [
            "--exit-unlocks-json",
            str(exit0_path),
            "--beacon-countdown-json",
            str(bc0_path),
            "--output-json",
            str(cal0_json),
        ]
    )
    assert rc_ow == 2
    assert "refusing to overwrite" in capsys.readouterr().err

    # Refuses symlink target and symlink ancestor directory.
    sym_out = tmp_path / "sym_out.json"
    os.symlink(tmp_path / "real_target.json", sym_out)
    rc_sym = cli.main(
        [
            "--exit-unlocks-json",
            str(exit0_path),
            "--beacon-countdown-json",
            str(bc0_path),
            "--output-json",
            str(sym_out),
        ]
    )
    assert rc_sym == 2
    assert "symlink" in capsys.readouterr().err

    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_dir"
    os.symlink(real_dir, sym_dir)
    rc_sym_anc = cli.main(
        [
            "--exit-unlocks-json",
            str(exit0_path),
            "--beacon-countdown-json",
            str(bc0_path),
            "--output-json",
            str(sym_dir / "nested.json"),
        ]
    )
    assert rc_sym_anc == 2
    assert "symlink" in capsys.readouterr().err

    # Refuses symlink input.
    sym_in = tmp_path / "sym_exit.json"
    os.symlink(exit0_path, sym_in)
    rc_sym_in = cli.main(
        [
            "--exit-unlocks-json",
            str(sym_in),
            "--beacon-countdown-json",
            str(bc0_path),
            "--output-json",
            str(tmp_path / "never.json"),
        ]
    )
    assert rc_sym_in == 2
    assert not (tmp_path / "never.json").exists()

    # Refuses float JSON input.
    bad_float_in = tmp_path / "float_in.json"
    bad_float_in.write_text('{"a": 1.25}\n', encoding="utf-8")
    rc_flt = cli.main(
        [
            "--exit-unlocks-json",
            str(bad_float_in),
            "--beacon-countdown-json",
            str(bc0_path),
            "--output-json",
            str(tmp_path / "never_flt.json"),
        ]
    )
    assert rc_flt == 2
    assert not (tmp_path / "never_flt.json").exists()

    # Second CLI run with --previous-calendar-json and --allow-independent-snapshots.
    exit1 = _make_exit_unlocks_report(
        [
            {
                "address": mp,
                "protocol_share_eth_wei": 4_500_000_000_000_000_000,
                "exiting_validators": [],
            }
        ],
        block_number=26_747_200,
    )
    exit1_path = tmp_path / "exit1.json"
    exit1_path.write_bytes(canonical_json(exit1) + b"\n")

    # Without --allow-independent-snapshots -> refused (exit 2, no file created).
    cal1_json = tmp_path / "out" / "cal1.json"
    cal1_md = tmp_path / "out" / "cal1.md"
    rc_strict = cli.main(
        [
            "--exit-unlocks-json",
            str(exit1_path),
            "--beacon-countdown-json",
            str(bc0_path),
            "--previous-calendar-json",
            str(cal0_json),
            "--output-json",
            str(cal1_json),
        ]
    )
    assert rc_strict == 2
    assert not cal1_json.exists()

    # With --allow-independent-snapshots -> succeeds and records newly unlocked transition!
    rc_indep = cli.main(
        [
            "--exit-unlocks-json",
            str(exit1_path),
            "--beacon-countdown-json",
            str(bc0_path),
            "--previous-calendar-json",
            str(cal0_json),
            "--allow-independent-snapshots",
            "--output-json",
            str(cal1_json),
            "--output-md",
            str(cal1_md),
        ]
    )
    assert rc_indep == 0
    loaded1 = cal.strict_json_loads(cal1_json.read_bytes())
    assert isinstance(loaded1, dict)
    assert cal.verify_saturn_unlock_calendar_report(loaded1)
    assert cal.verify_saturn_unlock_calendar_transition(loaded0, loaded1)
    assert loaded1["transitions"]["newly_unlocked_megapools"] == [mp]
    assert "execution_unlocked_callable" in cal1_md.read_text(encoding="utf-8")

    # Refuses aliasing --output-json == --output-md and output aliasing an input file.
    same_out = tmp_path / "out" / "same.json"
    assert (
        cli.main(
            [
                "--exit-unlocks-json",
                str(exit0_path),
                "--beacon-countdown-json",
                str(bc0_path),
                "--output-json",
                str(same_out),
                "--output-md",
                str(same_out),
            ]
        )
        == 2
    )
    assert (
        cli.main(
            [
                "--exit-unlocks-json",
                str(exit0_path),
                "--beacon-countdown-json",
                str(bc0_path),
                "--output-json",
                str(exit0_path),
            ]
        )
        == 2
    )

    # Refuses duplicate JSON keys in input file.
    dup_json = tmp_path / "dup.json"
    dup_json.write_text('{"a": 1, "a": 2}\n', encoding="utf-8")
    assert (
        cli.main(
            [
                "--exit-unlocks-json",
                str(dup_json),
                "--beacon-countdown-json",
                str(bc0_path),
                "--output-json",
                str(tmp_path / "out" / "dup_out.json"),
            ]
        )
        == 2
    )

    # CLI flags: --megapool-1d-gas and --disable-accrual-projection work end-to-end.
    custom_out = tmp_path / "out" / "custom.json"
    assert (
        cli.main(
            [
                "--exit-unlocks-json",
                str(exit0_path),
                "--beacon-countdown-json",
                str(bc0_path),
                "--megapool-1d-gas",
                "350000",
                "--disable-accrual-projection",
                "--output-json",
                str(custom_out),
            ]
        )
        == 0
    )
    custom_doc = cal.strict_json_loads(custom_out.read_bytes())
    assert isinstance(custom_doc, dict)
    assert cal.verify_saturn_unlock_calendar_report(custom_doc)
    assert custom_doc["parameters"]["megapool_1d_gas"] == 350_000
    assert custom_doc["parameters"]["accrual_projection_enabled"] is False


def test_partial_pubkey_cap_far_future_drift_and_independent_edge_cases(tmp_path: Path) -> None:
    """Cover partial pubkey cap at 0s, None->finite epoch drift, & independent snapshot edges."""
    mp_cap = _addr(0x8001)
    mp_new = _addr(0x8002)
    pk_cap_0 = _pubkey(801)
    pk_new_0 = _pubkey(802)
    ep0 = 500_000

    # Partial pubkey cap (max_pubkeys=1 on 2 exiting validators) at withdrawable <= head.
    exit_cap = _make_exit_unlocks_report(
        [
            {
                "address": mp_cap,
                "protocol_share_eth_wei": 3 * ETH,
                "validator_count": 3,
                "exiting_validators": [
                    _exit_val(0, pk_cap_0),
                    _exit_val(1, None),
                ],
            }
        ],
        max_pubkeys_per_megapool=1,
    )
    bc_cap = _make_beacon_countdown_report(
        tmp_path,
        exit_cap,
        {
            pk_cap_0: _beacon_val(
                index=801,
                pubkey=pk_cap_0,
                withdrawal_credentials=_cred_01(mp_cap),
                status="withdrawal_possible",
                withdrawable_epoch=ep0,
            )
        },
        head_slot=ep0 * 32,
        tag="cap0",
    )
    cal_cap = cal.build_saturn_unlock_calendar(exit_unlocks=exit_cap, beacon_countdown=bc_cap)
    assert cal.verify_saturn_unlock_calendar_report(cal_cap)
    assert cal_cap["megapools"][0]["all_exiting_pubkeys_resolved"] is False
    assert cal_cap["megapools"][0]["lifecycle_state"] == cal.STATE_UNKNOWN_FAR_FUTURE

    # Independent snapshot: new exiting Megapool absent from earlier Beacon -> unknown_far_future.
    exit_with_new = _make_exit_unlocks_report(
        [
            {
                "address": mp_cap,
                "protocol_share_eth_wei": 3 * ETH,
                "validator_count": 3,
                "exiting_validators": [_exit_val(0, pk_cap_0)],
            },
            {
                "address": mp_new,
                "protocol_share_eth_wei": 2 * ETH,
                "exiting_validators": [_exit_val(0, pk_new_0)],
            },
        ],
        block_number=26_747_200,
    )
    cal_indep = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit_with_new,
        beacon_countdown=bc_cap,
        previous_calendar=cal_cap,
        allow_independent_snapshots=True,
    )
    assert cal.verify_saturn_unlock_calendar_report(cal_indep)
    assert cal.verify_saturn_unlock_calendar_transition(cal_cap, cal_indep)
    by_addr = {m["address"]: m for m in cal_indep["megapools"]}
    assert by_addr[mp_cap]["lifecycle_state"] == cal.STATE_BEACON_WITHDRAWABLE_AWAITING_FINAL_PROOF
    assert by_addr[mp_new]["beacon_unlock_readiness"] is None
    assert by_addr[mp_new]["lifecycle_state"] == cal.STATE_UNKNOWN_FAR_FUTURE

    # None -> finite epoch drift detection (FAR_FUTURE_EPOCH resolves to finite epoch).
    mp_f = _addr(0x8003)
    pk_f = _pubkey(803)
    exit_f0 = _make_exit_unlocks_report(
        [
            {
                "address": mp_f,
                "protocol_share_eth_wei": 2 * ETH,
                "exiting_validators": [_exit_val(0, pk_f)],
            }
        ],
        block_number=26_747_144,
    )
    bc_f0 = _make_beacon_countdown_report(
        tmp_path,
        exit_f0,
        {
            pk_f: _beacon_val(
                index=803,
                pubkey=pk_f,
                withdrawal_credentials=_cred_02(mp_f),
                status="active_ongoing",
                withdrawable_epoch=cal.FAR_FUTURE_EPOCH,
                exit_epoch=cal.FAR_FUTURE_EPOCH,
            )
        },
        head_slot=ep0 * 32,
        tag="ff0",
    )
    c_f0 = cal.build_saturn_unlock_calendar(exit_unlocks=exit_f0, beacon_countdown=bc_f0)
    bc_f1 = _make_beacon_countdown_report(
        tmp_path,
        exit_f0,
        {
            pk_f: _beacon_val(
                index=803,
                pubkey=pk_f,
                withdrawal_credentials=_cred_02(mp_f),
                status="active_exiting",
                withdrawable_epoch=ep0 + 500,
            )
        },
        head_slot=(ep0 + 1) * 32,
        tag="ff1",
    )
    c_f1 = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit_f0, beacon_countdown=bc_f1, previous_calendar=c_f0
    )
    assert cal.verify_saturn_unlock_calendar_transition(c_f0, c_f1)
    assert c_f1["transitions"]["countdown_drift_detected"] is True
    assert c_f1["transitions"]["countdown_drifts"] == [
        {
            "megapool": mp_f,
            "previous_max_withdrawable_epoch": None,
            "current_max_withdrawable_epoch": ep0 + 500,
            "epoch_delta": None,
        }
    ]


def test_transition_verifier_and_sort_order_tamper_rejection(tmp_path: Path) -> None:
    """Verify verify_saturn_unlock_calendar_transition & reversed urgency sort tamper fail."""
    c0, c1 = _build_transition_pair(tmp_path)
    assert cal.verify_saturn_unlock_calendar_transition(c0, c1) is True
    assert cal.verify_saturn_unlock_calendar_transition(c1, c1) is False

    # Tampered transition delta (valid shape, resealed) -> transition verifier rejects.
    bad_delta = copy.deepcopy(c1)
    bad_delta["transitions"]["total_protocol_share_delta_wei"] = "999"
    bad_delta = cal.seal_saturn_unlock_calendar_report(bad_delta)
    assert cal.verify_saturn_unlock_calendar_transition(c0, bad_delta) is False

    # Reversed Megapool sort order tamper fails report verifier.
    mp_a, mp_b = _addr(0x8101), _addr(0x8102)
    ex2 = _make_exit_unlocks_report(
        [
            {"address": mp_a, "protocol_share_eth_wei": 5 * ETH, "exiting_validators": []},
            {"address": mp_b, "protocol_share_eth_wei": 1 * ETH, "exiting_validators": []},
        ]
    )
    bc2 = _make_beacon_countdown_report(tmp_path, ex2, {}, tag="sort2")
    cal2 = cal.build_saturn_unlock_calendar(exit_unlocks=ex2, beacon_countdown=bc2)
    assert cal.verify_saturn_unlock_calendar_report(cal2) is True
    swapped = copy.deepcopy(cal2)
    swapped["megapools"].reverse()
    swapped = cal.seal_saturn_unlock_calendar_report(swapped)
    assert cal.verify_saturn_unlock_calendar_report(swapped) is False


def test_next_unlock_window_prefers_soonest_slashed_over_later_unslashed(tmp_path: Path) -> None:
    """When slashed unlocks in 3d and unslashed in 10d, next_unlock_window picks 3d & watch/1h."""
    ep0 = 500_000
    mp_unslashed_10d = _addr(0x8201)
    mp_slashed_3d = _addr(0x8202)
    pk_u, pk_s = _pubkey(821), _pubkey(822)
    ex = _make_exit_unlocks_report(
        [
            {
                "address": mp_unslashed_10d,
                "protocol_share_eth_wei": 5 * ETH,
                "exiting_validators": [_exit_val(0, pk_u)],
            },
            {
                "address": mp_slashed_3d,
                "protocol_share_eth_wei": 2 * ETH,
                "exiting_validators": [_exit_val(0, pk_s, locked=True)],
            },
        ]
    )
    bc = _make_beacon_countdown_report(
        tmp_path,
        ex,
        {
            pk_u: _beacon_val(
                index=821,
                pubkey=pk_u,
                withdrawal_credentials=_cred_01(mp_unslashed_10d),
                status="active_exiting",
                withdrawable_epoch=ep0 + 2_250,
            ),
            pk_s: _beacon_val(
                index=822,
                pubkey=pk_s,
                withdrawal_credentials=_cred_02(mp_slashed_3d),
                status="exited_slashed",
                withdrawable_epoch=ep0 + 675,
                slashed=True,
            ),
        },
        head_slot=ep0 * 32,
        tag="slashed_sooner",
    )
    report = cal.build_saturn_unlock_calendar(exit_unlocks=ex, beacon_countdown=bc)
    assert cal.verify_saturn_unlock_calendar_report(report)
    # Urgency rank puts exiting_scheduled before slashed_long_delay.
    assert [m["address"] for m in report["megapools"]] == [mp_unslashed_10d, mp_slashed_3d]
    # Schedule picks the soonest unlock window (3d), escalates to watch, and sets 3_600s poll.
    assert report["schedule"]["next_unlock_window"]["address"] == mp_slashed_3d
    assert report["schedule"]["global_alert_level"] == cal.ALERT_WATCH
    assert report["schedule"]["recommended_next_poll_seconds"] == 3_600


# ---------------------------------------------------------------------------
# 8. Static hygiene invariants: zero floats, zero asserts, zero network/env
# ---------------------------------------------------------------------------


def test_source_files_have_zero_floats_asserts_network_or_future_annotations() -> None:
    """Enforce zero float literals, zero asserts, zero network imports, and Python 3.15 style."""
    repo_root = Path(__file__).resolve().parents[2]
    targets = (
        repo_root / "src" / "oasis_agent" / "fastpath" / "reth_saturn_unlock_calendar.py",
        repo_root / "scripts" / "build_reth_saturn_unlock_calendar.py",
    )
    forbidden_modules = {"httpx", "requests", "urllib", "socket", "aiohttp", "web3", "http"}
    for path in targets:
        source = path.read_text(encoding="utf-8")
        assert ".env" not in source.replace("``.env``", ""), path
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            assert not isinstance(node, ast.Assert), f"assert found in {path}"
            if isinstance(node, ast.Constant) and isinstance(node.value, float):
                pytest.fail(f"float constant {node.value!r} found in {path}")
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_modules, alias.name
            if isinstance(node, ast.ImportFrom) and node.module:
                assert node.module != "__future__", f"__future__ import found in {path}"
                assert node.module.split(".")[0] not in forbidden_modules, node.module
