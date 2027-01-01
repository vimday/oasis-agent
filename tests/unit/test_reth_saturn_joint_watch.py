"""Unit tests for the Unified 6-Call (USD 0) Saturn-1 CL + EL Joint Rolling Watcher."""

import ast
import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import encode as abi_encode
from eth_hash.auto import keccak

from oasis_agent.fastpath import reth_saturn_el_balance_watch as el_watch
from oasis_agent.fastpath import reth_saturn_joint_watch as joint
from oasis_agent.fastpath import reth_saturn_unlock_calendar as cal
from oasis_agent.fastpath import reth_saturn_unlock_watcher as cl_watcher
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import probe_reth_beacon_unlock_countdown as bprobe
from scripts import probe_reth_saturn_exit_unlocks as exit_probe
from scripts import run_reth_saturn_el_balance_watch as el_cli
from scripts import run_reth_saturn_joint_watch as joint_cli

ETH = 10**18
GWEI = 10**9

GENESIS_TIME = cal.MAINNET_GENESIS_TIME
GENESIS_ROOT = cal.MAINNET_GENESIS_VALIDATORS_ROOT

# Epoch 500_000 -> slot 16_000_000 (well ahead of Jan-12 / Jan-14 / Jan-16 / slashed clusters).
HEAD_SLOT_T0 = 15_988_666
HEAD_SLOT_T1 = 15_989_376
HEAD_SLOT_T2 = 15_990_016
HEAD_SLOT_T3 = 15_990_656

EPOCH_CLUSTER_JAN12 = 502_535
EPOCH_CLUSTER_JAN14 = 502_841
EPOCH_CLUSTER_JAN16 = 503_150
EPOCH_CLUSTER_SLASHED = 505_022

# Realistic 4-Megapool Saturn-1 address set.
MP_JAN12 = "0x3fe49eae" + "0" * 32
MP_JAN14 = "0x39c3911c" + "0" * 32
MP_JAN16 = "0x4a77b210" + "0" * 32
MP_SLASHED = "0x5061840c" + "0" * 32

BASE_BLOCK = 26_747_144
BASE_TS = 1_798_688_000
BASE_FEE = 100_000_000
BASE_RATE_WAD = 1_165_000_000_000_000_000


def _addr(n: int) -> str:
    return f"0x{n:040x}"


def _hash32(tag: str) -> str:
    return "0x" + sha256_hex(tag.encode("utf-8"))


def _pubkey(seed: int) -> str:
    raw = keccak(f"joint-pk-{seed}".encode()) + keccak(f"joint-tail-{seed}".encode())[:16]
    return "0x" + raw.hex()


def _cred_02(mp_addr: str) -> str:
    return f"0x02{'0' * 22}{mp_addr[2:]}"


def _u256_word(val: int) -> bytes:
    return val.to_bytes(32, "big")


def _hash_word(h32: str) -> bytes:
    return bytes.fromhex(h32[2:])


class _FakeClock:
    def __init__(self, start_ms: int = 1_798_690_000_000) -> None:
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
    slashed: bool = False,
) -> dict[str, Any]:
    ex_ep = (
        withdrawable_epoch - 256
        if withdrawable_epoch != cal.FAR_FUTURE_EPOCH
        else cal.FAR_FUTURE_EPOCH
    )
    return {
        "index": str(index),
        "balance": str(32 * GWEI),
        "status": status,
        "validator": {
            "pubkey": pubkey,
            "withdrawal_credentials": withdrawal_credentials,
            "effective_balance": str(32 * GWEI),
            "slashed": slashed,
            "activation_eligibility_epoch": "199999",
            "activation_epoch": "200000",
            "exit_epoch": str(ex_ep),
            "withdrawable_epoch": str(withdrawable_epoch),
        },
    }


def _make_exit_unlocks_report(
    megapool_specs: list[dict[str, Any]],
    *,
    block_number: int = BASE_BLOCK,
    block_hash: str | None = None,
    block_timestamp: int = BASE_TS,
    base_fee_wei: int = BASE_FEE,
) -> dict[str, Any]:
    """Construct a real self-verified Wave 49 oasis.reth-saturn-exit-unlock-probe.v1 report."""
    mp_gas = exit_probe.DEFAULT_MEGAPOOL_GAS_COST
    blk_hash = block_hash or _hash32(f"w56-joint-base-blk-{block_number}")
    evidence = [
        {
            "id": i,
            "stage": "probe",
            "method": "eth_call" if i >= 3 else "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w56-ex-req-{block_number}-{i}".encode()),
            "response_sha256": sha256_hex(f"w56-ex-resp-{block_number}-{i}".encode()),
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
        status = exit_probe.classify_watched_status(
            current_exiting=exiting_cnt,
            reth_rewards_wei=proto_wei,
            baseline_exiting=None,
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
                "baseline_exiting_validator_count": None,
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
                "base_fee_per_gas_wei": str(base_fee_wei),
                "baseline_scan_schema": None,
                "baseline_scan_sha256": None,
                "baseline_block_number": None,
                "baseline_block_hash": None,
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
    assert cal.verify_saturn_exit_unlock_input(report)
    return report


def _default_4mp_specs() -> tuple[list[dict[str, Any]], dict[str, str]]:
    pks = {
        MP_JAN12: _pubkey(201),
        MP_JAN14: _pubkey(202),
        MP_JAN16: _pubkey(203),
        MP_SLASHED: _pubkey(204),
    }
    specs = [
        {
            "address": MP_JAN12,
            "node_address": _addr(0xB101),
            "eth_balance_wei": 4_500_000_000_000_000_000,
            "protocol_share_eth_wei": 4_102_327_000_000_000_000,
            "validator_count": 8,
            "exiting_validators": [_exit_val(0, pks[MP_JAN12])],
        },
        {
            "address": MP_JAN14,
            "node_address": _addr(0xB102),
            "eth_balance_wei": 7_200_000_000_000_000_000,
            "protocol_share_eth_wei": 6_947_336_000_000_000_000,
            "validator_count": 50,
            "exiting_validators": [_exit_val(0, pks[MP_JAN14])],
        },
        {
            "address": MP_JAN16,
            "node_address": _addr(0xB103),
            "eth_balance_wei": 3_100_000_000_000_000_000,
            "protocol_share_eth_wei": 2_900_000_000_000_000_000,
            "validator_count": 12,
            "exiting_validators": [_exit_val(0, pks[MP_JAN16])],
        },
        {
            "address": MP_SLASHED,
            "node_address": _addr(0xB104),
            "eth_balance_wei": 250_000_000_000_000_000,
            "protocol_share_eth_wei": 199_857_000_000_000_000,
            "validator_count": 1,
            "exiting_validators": [_exit_val(0, pks[MP_SLASHED])],
        },
    ]
    return specs, pks


def _default_4mp_beacon_vals(
    pks: dict[str, str],
    *,
    jan12_epoch: int = EPOCH_CLUSTER_JAN12,
    jan12_status: str = "active_exiting",
    jan14_epoch: int = EPOCH_CLUSTER_JAN14,
    jan16_epoch: int = EPOCH_CLUSTER_JAN16,
    slashed_epoch: int = EPOCH_CLUSTER_SLASHED,
) -> dict[str, dict[str, Any]]:
    return {
        pks[MP_JAN12]: _beacon_val(
            index=2_500_001,
            pubkey=pks[MP_JAN12],
            withdrawal_credentials=_cred_02(MP_JAN12),
            status=jan12_status,
            withdrawable_epoch=jan12_epoch,
        ),
        pks[MP_JAN14]: _beacon_val(
            index=2_500_002,
            pubkey=pks[MP_JAN14],
            withdrawal_credentials=_cred_02(MP_JAN14),
            status="active_exiting",
            withdrawable_epoch=jan14_epoch,
        ),
        pks[MP_JAN16]: _beacon_val(
            index=2_500_003,
            pubkey=pks[MP_JAN16],
            withdrawal_credentials=_cred_02(MP_JAN16),
            status="active_exiting",
            withdrawable_epoch=jan16_epoch,
        ),
        pks[MP_SLASHED]: _beacon_val(
            index=2_500_004,
            pubkey=pks[MP_SLASHED],
            withdrawal_credentials=_cred_02(MP_SLASHED),
            status="active_slashed",
            withdrawable_epoch=slashed_epoch,
            slashed=True,
        ),
    }


def _make_mock_beacon_http(
    validators_by_pubkey: dict[str, dict[str, Any]],
    *,
    head_slot: int,
    head_root_override: str | None = None,
    http_status_on_call: dict[int, int] | None = None,
    call_log: list[dict[str, Any]] | None = None,
) -> bprobe.HttpRequest:
    head_root = head_root_override or _hash32(f"w56-cl-head-{head_slot}")
    counter = [0]

    def http_request(method: str, url: str, body: bytes | None) -> tuple[int, bytes]:
        counter[0] += 1
        idx = counter[0]
        if call_log is not None:
            call_log.append({"call_idx": idx, "method": method, "url": url})
        if http_status_on_call and idx in http_status_on_call:
            code = http_status_on_call[idx]
            return code, f'{{"code":{code},"message":"injected"}}'.encode()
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
                        "root": head_root,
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
        if method == "POST" and "/validators" in url:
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

    return http_request


def _make_mock_el_http(
    *,
    block_number: int,
    block_hash: str,
    parent_hash: str,
    block_timestamp: int,
    base_fee_wei: int,
    deposit_pool_balance_wei: int,
    reth_exchange_rate_wad: int,
    megapool_balances_wei: dict[str, int],
    http_status_on_call: dict[int, int] | None = None,
    call_log: list[dict[str, Any]] | None = None,
) -> el_cli.HttpPost:
    sorted_addrs = sorted(megapool_balances_wei)
    counter = [0]

    def http_post(url: str, body: bytes) -> tuple[int, bytes]:
        counter[0] += 1
        idx = counter[0]
        req = json.loads(body.decode("utf-8"))
        if call_log is not None:
            call_log.append({"call_idx": idx, "url": url, "method": req["method"]})
        if http_status_on_call and idx in http_status_on_call:
            code = http_status_on_call[idx]
            return code, f'{{"error":"http-{code}"}}'.encode()

        method = req["method"]
        if method == "eth_getBlockByNumber":
            assert req["params"] == ["latest", False]
            return 200, canonical_json(
                {
                    "jsonrpc": "2.0",
                    "id": req["id"],
                    "result": {
                        "number": hex(block_number),
                        "hash": block_hash,
                        "parentHash": parent_hash,
                        "timestamp": hex(block_timestamp),
                        "baseFeePerGas": hex(base_fee_wei),
                    },
                }
            )
        if method == "eth_call":
            call_obj, block_tag = req["params"]
            assert call_obj["to"] == el_watch.MULTICALL3_ADDRESS
            assert block_tag == hex(block_number)
            results: list[tuple[bool, bytes]] = [
                (True, _u256_word(1)),
                (True, _u256_word(block_number)),
                (True, _hash_word(parent_hash)),
                (True, _u256_word(deposit_pool_balance_wei)),
                (True, _u256_word(reth_exchange_rate_wad)),
            ]
            results.extend((True, _u256_word(megapool_balances_wei[addr])) for addr in sorted_addrs)
            encoded_hex = "0x" + abi_encode(["(bool,bytes)[]"], [results]).hex()
            return 200, canonical_json({"jsonrpc": "2.0", "id": req["id"], "result": encoded_hex})
        return 400, b'{"error":"unexpected"}'

    return http_post


def _make_el_snapshot(
    exit_report: dict[str, Any],
    *,
    block_offset: int = 100,
    ts_offset: int = 1_200,
    base_fee_wei: int = BASE_FEE + 5_000_000,
    deposit_pool_balance_wei: int = 5 * 10**17,
    reth_exchange_rate_wad: int = BASE_RATE_WAD + 10**12,
    balance_deltas_wei: dict[str, int] | None = None,
    include_parent_hash: bool = False,
    block_hash_override: str | None = None,
) -> dict[str, Any]:
    prov = exit_report["provenance"]
    blk = int(prov["block_number"]) + block_offset
    ts = int(prov["block_timestamp"]) + ts_offset
    blk_hash = (
        block_hash_override
        if block_hash_override is not None
        else (str(prov["block_hash"]) if block_offset == 0 else _hash32(f"curr-blk-{blk}"))
    )
    deltas = balance_deltas_wei or {}
    balances: dict[str, str] = {}
    for row in exit_report["watched_megapools"]:
        addr = str(row["address"])
        balances[addr] = str(int(str(row["eth_balance_wei"]), 10) + deltas.get(addr, 0))
    snap: dict[str, Any] = {
        "chain_id": 1,
        "block_number": blk,
        "block_hash": blk_hash,
        "block_timestamp": ts,
        "base_fee_wei": str(base_fee_wei),
        "deposit_pool_balance_wei": str(deposit_pool_balance_wei),
        "reth_exchange_rate_wad": str(reth_exchange_rate_wad),
        "megapool_balances_wei": balances,
    }
    if include_parent_hash:
        snap["parent_hash"] = _hash32(f"parent-blk-{blk}")
    return snap


def _build_cl_el_pair(
    tmp_path: Path,
    *,
    tag: str,
    exit_report: dict[str, Any] | None = None,
    baseline_calendar: dict[str, Any] | None = None,
    pks: dict[str, str] | None = None,
    head_slot_t0: int = HEAD_SLOT_T0,
    head_slot_t1: int = HEAD_SLOT_T1,
    head_root_t1_override: str | None = None,
    vals_t0: dict[str, dict[str, Any]] | None = None,
    vals_t1: dict[str, dict[str, Any]] | None = None,
    block_offset: int = 100,
    ts_offset: int = 1_200,
    block_hash_override: str | None = None,
    deposit_pool_balance_wei: int = 5 * 10**17,
    reth_exchange_rate_wad: int = BASE_RATE_WAD + 10**12,
    balance_deltas_wei: dict[str, int] | None = None,
    prior_el_watch: dict[str, Any] | None = None,
    horizon_alert_thresholds_s: tuple[int, ...] = cl_watcher.DEFAULT_HORIZON_ALERT_THRESHOLDS_S,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, str]]:
    """Build a verified (exit_report, cal_t0, cl_watcher_report, el_watch_report, pks) bundle."""
    if exit_report is None or pks is None:
        specs, pks = _default_4mp_specs()
        exit_report = _make_exit_unlocks_report(specs)
    exit_path = tmp_path.joinpath(f"{tag}_exit.json")
    if not exit_path.exists():
        exit_path.write_bytes(canonical_json(exit_report) + b"\n")

    t0_vals = vals_t0 if vals_t0 is not None else _default_4mp_beacon_vals(pks)
    t1_vals = vals_t1 if vals_t1 is not None else t0_vals
    clock = _FakeClock()

    if baseline_calendar is None:
        b0 = bprobe.probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_path.joinpath(f"{tag}_b0.sqlite3"),
            http_request=_make_mock_beacon_http(t0_vals, head_slot=head_slot_t0),
            clock=clock,
            sleep_ms=clock.sleep,
        )
        cal_t0 = cal.build_saturn_unlock_calendar(exit_unlocks=exit_report, beacon_countdown=b0)
    else:
        cal_t0 = baseline_calendar

    b1 = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path.joinpath(f"{tag}_b1.sqlite3"),
        http_request=_make_mock_beacon_http(
            t1_vals, head_slot=head_slot_t1, head_root_override=head_root_t1_override
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    cal_t1 = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit_report,
        beacon_countdown=b1,
        previous_calendar=cal_t0,
    )
    cl_rep = cl_watcher.build_saturn_unlock_watcher_report(
        cal_t0,
        cal_t1,
        horizon_alert_thresholds_s=horizon_alert_thresholds_s,
    )
    assert cl_watcher.verify_saturn_unlock_watcher_report(cl_rep)

    el_snap = _make_el_snapshot(
        exit_report,
        block_offset=block_offset,
        ts_offset=ts_offset,
        block_hash_override=block_hash_override,
        deposit_pool_balance_wei=deposit_pool_balance_wei,
        reth_exchange_rate_wad=reth_exchange_rate_wad,
        balance_deltas_wei=balance_deltas_wei,
    )
    el_rep = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=el_snap,
        optional_unlock_watcher=cl_rep,
        optional_prior_el_watch=prior_el_watch,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(el_rep)
    return exit_report, cal_t0, cl_rep, el_rep, pks


# ---------------------------------------------------------------------------
# 1. AST static gates & strict JSON parser
# ---------------------------------------------------------------------------


def test_ast_static_gates_zero_float_zero_assert_zero_div_zero_future() -> None:
    root = Path(__file__).resolve().parents[2]
    src_path = root.joinpath("src", "oasis_agent", "fastpath", "reth_saturn_joint_watch.py")
    cli_path = root.joinpath("scripts", "run_reth_saturn_joint_watch.py")
    test_path = Path(__file__).resolve()
    banned_future_mod = "__" + "future__"
    banned_future_stmt = "from " + banned_future_mod

    for path in (src_path, cli_path, test_path):
        source = path.read_text(encoding="utf-8")
        assert banned_future_stmt not in source, f"banned future text in {path}"
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != banned_future_mod, (
                    f"future import banned in {path}:{node.lineno}"
                )

    for path in (src_path, cli_path):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            assert not isinstance(node, ast.Assert), f"assert banned in {path}:{node.lineno}"
            assert not isinstance(node, ast.Div), (
                f"true division '/' banned in pure-int module {path}:{node.lineno}"
            )
            if isinstance(node, ast.Constant):
                assert not isinstance(node.value, float), (
                    f"float literal banned in {path}:{node.lineno}"
                )
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "float", f"float() banned in {path}:{node.lineno}"


def test_strict_json_parser_rejects_floats_and_duplicate_keys() -> None:
    with pytest.raises(joint.StrictJsonError):
        joint.strict_json_loads(b'{"a": 1.5}')
    with pytest.raises(joint.StrictJsonError):
        joint.strict_json_loads(b'{"a": 1, "a": 2}')
    assert joint.strict_json_loads(b'{"a": 1, "b": "0"}') == {"a": 1, "b": "0"}


# ---------------------------------------------------------------------------
# 2. Offline composition, 4-Megapool sorting, authority locks, Markdown
# ---------------------------------------------------------------------------


def test_offline_composition_4_megapools_and_markdown(tmp_path: Path) -> None:
    _, _, cl_rep, el_rep, _ = _build_cl_el_pair(tmp_path, tag="offline_base")

    report = joint.build_saturn_joint_watch_report(cl_rep, el_rep)
    assert joint.verify_saturn_joint_watch_report(report)
    assert joint.verify_saturn_joint_watch_against_inputs(report, cl_rep, el_rep)

    assert report["schema"] == joint.JOINT_WATCH_SCHEMA
    assert report["sequence_index"] == 1
    assert report["prior_joint"] is None
    assert report["joint_verdict"] == joint.VERDICT_QUIET_COUNTDOWN
    assert report["material_activity_detected"] is False
    assert report["rpc_cost_usd_micros"] == 0
    assert report["shadow_only"] is True
    assert report["observation_only"] is True
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False

    prov = report["provenance"]
    assert prov["chain_id"] == 1
    assert prov["capture_mode"] == joint.CAPTURE_MODE_OFFLINE_COMPOSITION
    assert prov["beacon_requests_used"] == 0
    assert prov["el_requests_used"] == 0
    assert prov["total_requests_used"] == 0
    assert prov["cl_watcher_sha256"] == cl_rep["report_sha256"]
    assert prov["el_watch_sha256"] == el_rep["report_sha256"]

    # 4 Megapools sorted strictly ascending by earliest_unlock_utc_timestamp_s.
    mps = report["megapools"]
    assert len(mps) == 4
    assert [row["megapool"] for row in mps] == [MP_JAN12, MP_JAN14, MP_JAN16, MP_SLASHED]
    timestamps = [int(row["earliest_unlock_utc_timestamp_s"]) for row in mps]
    assert timestamps == sorted(timestamps)
    assert all(row["el_prior_tick_eth_balance_wei"] is None for row in mps)
    assert all(row["el_balance_delta_vs_prior_tick_wei"] is None for row in mps)

    # Tick-1 rolling history and zero cumulative deltas.
    assert len(report["rolling_history"]) == 1
    assert report["rolling_history"][0]["sequence_index"] == 1
    assert report["rolling_deltas"]["cumulative_head_slot_delta"] == 0
    assert report["rolling_deltas"]["cumulative_el_block_delta"] == 0
    assert report["rolling_deltas"]["tick_head_slot_delta"] is None
    assert report["rolling_deltas"]["tick_el_block_delta"] is None

    # Markdown renders cleanly with zero floats and key tables.
    md = joint.render_saturn_joint_watch_markdown(report)
    assert "Saturn-1 CL + EL Joint Rolling Time-Series Watcher" in md
    assert "`quiet_countdown`" in md
    assert MP_JAN12 in md
    assert MP_JAN16 in md
    assert "Rolling Time-Series History" in md


# ---------------------------------------------------------------------------
# 3. 3-tick rolling chain, monotonic progression, DepositPool trajectory & cap
# ---------------------------------------------------------------------------


def test_three_tick_rolling_chain_and_history_cap(tmp_path: Path) -> None:
    exit_rep, cal_t0, cl1, el1, pks = _build_cl_el_pair(
        tmp_path,
        tag="tick1",
        head_slot_t0=HEAD_SLOT_T0,
        head_slot_t1=HEAD_SLOT_T1,
        block_offset=100,
        ts_offset=1_200,
        deposit_pool_balance_wei=1 * ETH,
        reth_exchange_rate_wad=BASE_RATE_WAD + 10**12,
        balance_deltas_wei={},
    )
    j1 = joint.build_saturn_joint_watch_report(cl1, el1)
    assert joint.verify_saturn_joint_watch_report(j1)
    assert j1["sequence_index"] == 1

    # Tick 2: +640 slots, +300 EL blocks, +6 ETH DepositPool surge, +0.25 ETH credit on MP_JAN14.
    _, _, cl2, el2, _ = _build_cl_el_pair(
        tmp_path,
        tag="tick2",
        exit_report=exit_rep,
        baseline_calendar=cal_t0,
        pks=pks,
        head_slot_t1=HEAD_SLOT_T2,
        block_offset=400,
        ts_offset=4_800,
        deposit_pool_balance_wei=7 * ETH,
        reth_exchange_rate_wad=BASE_RATE_WAD + 3 * 10**12,
        balance_deltas_wei={MP_JAN14: 25 * 10**16},
        prior_el_watch=el1,
    )
    j2 = joint.build_saturn_joint_watch_report(cl2, el2, prior_joint_watch_report=j1)
    assert joint.verify_saturn_joint_watch_report(j2)
    assert joint.verify_saturn_joint_watch_against_inputs(j2, cl2, el2, prior_joint_watch_report=j1)
    assert j2["sequence_index"] == 2
    assert j2["joint_verdict"] == joint.VERDICT_MEGAPOOL_BALANCE_ACTIVITY
    assert len(j2["rolling_history"]) == 2
    assert j2["rolling_deltas"]["tick_head_slot_delta"] == HEAD_SLOT_T2 - HEAD_SLOT_T1
    assert j2["rolling_deltas"]["cumulative_head_slot_delta"] == HEAD_SLOT_T2 - HEAD_SLOT_T1
    assert j2["rolling_deltas"]["tick_el_block_delta"] == 300
    assert j2["rolling_deltas"]["cumulative_el_block_delta"] == 300
    assert j2["rolling_deltas"]["tick_deposit_pool_delta_wei"] == str(6 * ETH)
    assert j2["rolling_deltas"]["tick_megapool_balance_delta_wei"] == str(25 * 10**16)

    mp14_t2 = next(r for r in j2["megapools"] if r["megapool"] == MP_JAN14)
    assert mp14_t2["el_balance_delta_vs_prior_tick_wei"] == str(25 * 10**16)
    assert mp14_t2["early_pre_window_activity"] is True

    # Tick 3: +640 more slots, +250 more EL blocks, DepositPool drops -2 ETH (to 5 ETH),
    # MP_JAN14 distributes -0.5 ETH (net -0.25 ETH vs baseline, -0.5 ETH vs tick 2).
    _, _, cl3, el3, _ = _build_cl_el_pair(
        tmp_path,
        tag="tick3",
        exit_report=exit_rep,
        baseline_calendar=cal_t0,
        pks=pks,
        head_slot_t1=HEAD_SLOT_T3,
        block_offset=650,
        ts_offset=7_800,
        deposit_pool_balance_wei=5 * ETH,
        reth_exchange_rate_wad=BASE_RATE_WAD + 5 * 10**12,
        balance_deltas_wei={MP_JAN14: -(25 * 10**16)},
        prior_el_watch=el2,
    )
    j3 = joint.build_saturn_joint_watch_report(cl3, el3, prior_joint_watch_report=j2)
    assert joint.verify_saturn_joint_watch_report(j3)
    assert j3["sequence_index"] == 3
    assert len(j3["rolling_history"]) == 3
    assert [t["sequence_index"] for t in j3["rolling_history"]] == [1, 2, 3]
    assert [t["deposit_pool_balance_wei"] for t in j3["rolling_history"]] == [
        str(1 * ETH),
        str(7 * ETH),
        str(5 * ETH),
    ]
    assert j3["rolling_deltas"]["tick_head_slot_delta"] == HEAD_SLOT_T3 - HEAD_SLOT_T2
    assert j3["rolling_deltas"]["cumulative_head_slot_delta"] == HEAD_SLOT_T3 - HEAD_SLOT_T1
    assert j3["rolling_deltas"]["tick_el_block_delta"] == 250
    assert j3["rolling_deltas"]["cumulative_el_block_delta"] == 550
    assert j3["rolling_deltas"]["tick_deposit_pool_delta_wei"] == str(-2 * ETH)
    assert j3["rolling_deltas"]["cumulative_deposit_pool_delta_wei"] == str(4 * ETH)
    assert j3["rolling_deltas"]["tick_megapool_balance_delta_wei"] == str(-(50 * 10**16))
    assert j3["rolling_deltas"]["cumulative_megapool_balance_delta_wei"] == str(-(25 * 10**16))

    # History cap trimming (max_history_ticks=2 keeps ticks [2, 3] while cumulative stays exact).
    j3_capped = joint.build_saturn_joint_watch_report(
        cl3, el3, prior_joint_watch_report=j2, max_history_ticks=2
    )
    assert joint.verify_saturn_joint_watch_report(j3_capped)
    assert [t["sequence_index"] for t in j3_capped["rolling_history"]] == [2, 3]
    assert j3_capped["rolling_deltas"]["cumulative_head_slot_delta"] == HEAD_SLOT_T3 - HEAD_SLOT_T1
    assert j3_capped["rolling_deltas"]["cumulative_el_block_delta"] == 550

    # Reusing el3 (linked to prior=el2) against prior_joint=j3 (el_watch=el3) fails closed.
    with pytest.raises(ValueError, match="prior_el_watch_sha256"):
        joint.build_saturn_joint_watch_report(cl3, el3, prior_joint_watch_report=j3)

    # Same-slot + same-block idempotent tick is allowed when hashes/timestamps & prior chain match.
    el4_same = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_rep,
        current_el_snapshot=_make_el_snapshot(
            exit_rep,
            block_offset=650,
            ts_offset=7_800,
            deposit_pool_balance_wei=5 * ETH,
            reth_exchange_rate_wad=BASE_RATE_WAD + 5 * 10**12,
            balance_deltas_wei={MP_JAN14: -(25 * 10**16)},
        ),
        optional_unlock_watcher=cl3,
        optional_prior_el_watch=el3,
    )
    j4_same = joint.build_saturn_joint_watch_report(cl3, el4_same, prior_joint_watch_report=j3)
    assert joint.verify_saturn_joint_watch_report(j4_same)
    assert j4_same["sequence_index"] == 4
    assert j4_same["rolling_deltas"]["tick_head_slot_delta"] == 0
    assert j4_same["rolling_deltas"]["tick_el_block_delta"] == 0


# ---------------------------------------------------------------------------
# 4. All 7 joint_verdict precedence tiers (including pairwise dominance)
# ---------------------------------------------------------------------------


def test_all_seven_joint_verdict_precedence_tiers(tmp_path: Path) -> None:
    specs, pks = _default_4mp_specs()
    exit_rep = _make_exit_unlocks_report(specs)

    # Tier 1: quiet_countdown
    _, _, cl_quiet, el_quiet, _ = _build_cl_el_pair(
        tmp_path,
        tag="tier1",
        exit_report=exit_rep,
        pks=pks,
        head_slot_t0=HEAD_SLOT_T0,
        head_slot_t1=HEAD_SLOT_T1,
        deposit_pool_balance_wei=5 * 10**17,
    )
    r1 = joint.build_saturn_joint_watch_report(cl_quiet, el_quiet)
    assert r1["joint_verdict"] == joint.VERDICT_QUIET_COUNTDOWN
    assert r1["material_activity_detected"] is False

    # Tier 2: horizon_crossed (cross a custom horizon lying between t0 and t1 countdowns)
    # MP_JAN12 unlock epoch 502_535 -> slot 16_081_120.
    # At HEAD_SLOT_T0=15_988_666: remaining = (16_081_120 - 15_988_666) * 12 = 1_109_448 s
    # At HEAD_SLOT_T1=15_989_376: remaining = (16_081_120 - 15_989_376) * 12 = 1_100_928 s
    custom_thresholds = (1_105_000, 86_400, 0)
    _, _, cl_horiz, el_horiz, _ = _build_cl_el_pair(
        tmp_path,
        tag="tier2",
        exit_report=exit_rep,
        pks=pks,
        head_slot_t0=HEAD_SLOT_T0,
        head_slot_t1=HEAD_SLOT_T1,
        deposit_pool_balance_wei=5 * 10**17,
        horizon_alert_thresholds_s=custom_thresholds,
    )
    assert cl_horiz["watcher_status_verdict"] == cl_watcher.VERDICT_HORIZON_CROSSED
    r2 = joint.build_saturn_joint_watch_report(cl_horiz, el_horiz)
    assert r2["joint_verdict"] == joint.VERDICT_HORIZON_CROSSED
    assert r2["material_activity_detected"] is True

    # Tier 3: deposit_pool_surge_observed (beats Tier 2 horizon_crossed!)
    el_surge = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_rep,
        current_el_snapshot=_make_el_snapshot(exit_rep, deposit_pool_balance_wei=6 * ETH),
        optional_unlock_watcher=cl_horiz,
    )
    assert el_surge["el_watch_verdict"] == el_watch.VERDICT_DEPOSIT_POOL_SURGE_OBSERVED
    r3 = joint.build_saturn_joint_watch_report(cl_horiz, el_surge)
    assert r3["joint_verdict"] == joint.VERDICT_DEPOSIT_POOL_SURGE_OBSERVED

    # Tier 4: validator_state_changed (beats Tier 3 deposit_pool_surge_observed!)
    vals_t0 = _default_4mp_beacon_vals(pks, jan12_status="active_exiting")
    vals_t1_exited = _default_4mp_beacon_vals(pks, jan12_status="exited_unslashed")
    _, _, cl_val_chg, el_val_surge, _ = _build_cl_el_pair(
        tmp_path,
        tag="tier4",
        exit_report=exit_rep,
        pks=pks,
        vals_t0=vals_t0,
        vals_t1=vals_t1_exited,
        deposit_pool_balance_wei=6 * ETH,
    )
    assert cl_val_chg["watcher_status_verdict"] == cl_watcher.VERDICT_VALIDATOR_STATE_CHANGED
    r4 = joint.build_saturn_joint_watch_report(cl_val_chg, el_val_surge)
    assert r4["joint_verdict"] == joint.VERDICT_VALIDATOR_STATE_CHANGED

    # Tier 5: megapool_balance_activity (credited AND distributed both beat Tier 4!)
    el_credited = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_rep,
        current_el_snapshot=_make_el_snapshot(
            exit_rep,
            deposit_pool_balance_wei=6 * ETH,
            balance_deltas_wei={MP_JAN12: 2 * 10**17},
        ),
        optional_unlock_watcher=cl_val_chg,
    )
    assert el_credited["el_watch_verdict"] == el_watch.VERDICT_MEGAPOOL_BALANCE_CREDITED
    r5a = joint.build_saturn_joint_watch_report(cl_val_chg, el_credited)
    assert r5a["joint_verdict"] == joint.VERDICT_MEGAPOOL_BALANCE_ACTIVITY

    el_distributed = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_rep,
        current_el_snapshot=_make_el_snapshot(
            exit_rep,
            balance_deltas_wei={MP_JAN12: -(2 * 10**17)},
        ),
        optional_unlock_watcher=cl_val_chg,
    )
    assert el_distributed["el_watch_verdict"] == el_watch.VERDICT_MEGAPOOL_BALANCE_DISTRIBUTED
    r5b = joint.build_saturn_joint_watch_report(cl_val_chg, el_distributed)
    assert r5b["joint_verdict"] == joint.VERDICT_MEGAPOOL_BALANCE_ACTIVITY

    # Tier 6: imminent_unlock_window (beats Tier 5 megapool_balance_activity!)
    # Put HEAD_SLOT_T1 within <24h (e.g., 1000 slots = 12,000s) before EPOCH_CLUSTER_JAN12 * 32.
    imminent_slot = EPOCH_CLUSTER_JAN12 * 32 - 1_000
    _, _, cl_imminent, el_imm_dist, _ = _build_cl_el_pair(
        tmp_path,
        tag="tier6",
        exit_report=exit_rep,
        pks=pks,
        head_slot_t0=HEAD_SLOT_T0,
        head_slot_t1=imminent_slot,
        deposit_pool_balance_wei=5 * 10**17,  # < 1 ETH so EL doesn't fire early_unlock trigger
        balance_deltas_wei={MP_JAN12: -(2 * 10**17)},
    )
    assert cl_imminent["watcher_status_verdict"] == cl_watcher.VERDICT_IMMINENT_UNLOCK_WINDOW
    assert el_imm_dist["el_watch_verdict"] == el_watch.VERDICT_MEGAPOOL_BALANCE_DISTRIBUTED
    r6 = joint.build_saturn_joint_watch_report(cl_imminent, el_imm_dist)
    assert r6["joint_verdict"] == joint.VERDICT_IMMINENT_UNLOCK_WINDOW

    # Tier 7a: unlocked_shadow_trigger via CL unlocked_shadow_trigger
    unlocked_slot = EPOCH_CLUSTER_JAN12 * 32 + 64
    _, _, cl_unlocked, el_quiet_at_unlock, _ = _build_cl_el_pair(
        tmp_path,
        tag="tier7a",
        exit_report=exit_rep,
        pks=pks,
        head_slot_t0=HEAD_SLOT_T0,
        head_slot_t1=unlocked_slot,
        deposit_pool_balance_wei=5 * 10**17,
    )
    assert cl_unlocked["watcher_status_verdict"] == cl_watcher.VERDICT_UNLOCKED_SHADOW_TRIGGER
    r7a = joint.build_saturn_joint_watch_report(cl_unlocked, el_quiet_at_unlock)
    assert r7a["joint_verdict"] == joint.VERDICT_UNLOCKED_SHADOW_TRIGGER
    assert r7a["shadow_only"] is True
    assert r7a["execution_eligible"] is False

    # Tier 7b: unlocked_shadow_trigger via EL early_unlock_shadow_trigger (even while CL is quiet!)
    el_early_trig = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_rep,
        current_el_snapshot=_make_el_snapshot(
            exit_rep,
            balance_deltas_wei={MP_JAN12: 2 * ETH},  # >= 1 ETH early unlock trigger threshold
        ),
        optional_unlock_watcher=cl_quiet,
    )
    assert el_early_trig["el_watch_verdict"] == el_watch.VERDICT_EARLY_UNLOCK_SHADOW_TRIGGER
    r7b = joint.build_saturn_joint_watch_report(cl_quiet, el_early_trig)
    assert r7b["joint_verdict"] == joint.VERDICT_UNLOCKED_SHADOW_TRIGGER
    assert r7b["shadow_only"] is True
    assert r7b["execution_eligible"] is False


# ---------------------------------------------------------------------------
# 5. Cross-layer mismatch & monotonic rollback rejections
# ---------------------------------------------------------------------------


def test_cross_layer_mismatch_and_rollback_rejections(tmp_path: Path) -> None:
    exit_rep, cal_t0, cl_rep, el_rep, pks = _build_cl_el_pair(tmp_path, tag="link_ok")

    # 1. EL watch with NO CL join (cl_context is None) -> rejected.
    el_no_cl = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_rep,
        current_el_snapshot=_make_el_snapshot(exit_rep),
    )
    with pytest.raises(ValueError, match="cl_context is None"):
        joint.build_saturn_joint_watch_report(cl_rep, el_no_cl)

    # 2. EL watch joined to a calendar instead of CL watcher -> rejected.
    el_cal_only = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_rep,
        current_el_snapshot=_make_el_snapshot(exit_rep),
        optional_unlock_calendar=cal_t0,
    )
    with pytest.raises(ValueError, match="must join"):
        joint.build_saturn_joint_watch_report(cl_rep, el_cal_only)

    # 3. EL watch joined to a DIFFERENT CL watcher (cl_source_sha256 mismatch) -> rejected.
    _, _, cl_other, _, _ = _build_cl_el_pair(
        tmp_path,
        tag="link_other_cl",
        exit_report=exit_rep,
        baseline_calendar=cal_t0,
        pks=pks,
        head_slot_t1=HEAD_SLOT_T2,
    )
    with pytest.raises(ValueError, match="cl_source_sha256"):
        joint.build_saturn_joint_watch_report(cl_other, el_rep)

    # 4. Mismatched baseline_exit_unlocks_sha256 (even with allow_independent_cl_snapshot=True).
    alt_specs, _ = _default_4mp_specs()
    alt_exit = _make_exit_unlocks_report(alt_specs, block_number=BASE_BLOCK + 5)
    el_alt_base = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=alt_exit,
        current_el_snapshot=_make_el_snapshot(alt_exit, block_offset=100),
        optional_unlock_watcher=cl_rep,
        allow_independent_cl_snapshot=True,
    )
    with pytest.raises(ValueError, match=r"strictly linked|baseline_exit_unlocks_sha256"):
        joint.build_saturn_joint_watch_report(cl_rep, el_alt_base)

    # 5. Mismatched Megapool address set (3 megapools in EL vs 4 in CL).
    three_specs = alt_specs[:3]
    three_exit = _make_exit_unlocks_report(three_specs, block_number=BASE_BLOCK + 10)
    el_three = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=three_exit,
        current_el_snapshot=_make_el_snapshot(three_exit, block_offset=100),
        optional_unlock_watcher=cl_rep,
        allow_independent_cl_snapshot=True,
    )
    with pytest.raises(ValueError, match=r"strictly linked|Megapool"):
        joint.build_saturn_joint_watch_report(cl_rep, el_three)

    # 6. Backward CL head_slot rollback vs prior_joint_watch_report -> rejected.
    _, _, cl_t2, el_t2, _ = _build_cl_el_pair(
        tmp_path,
        tag="rollback_t2",
        exit_report=exit_rep,
        baseline_calendar=cal_t0,
        pks=pks,
        head_slot_t1=HEAD_SLOT_T2,
        block_offset=200,
        ts_offset=2_400,
    )
    j_t2 = joint.build_saturn_joint_watch_report(cl_t2, el_t2)
    with pytest.raises(ValueError, match="head_slot rollback"):
        joint.build_saturn_joint_watch_report(cl_rep, el_rep, prior_joint_watch_report=j_t2)

    # 7. Backward EL block_number rollback vs prior_joint_watch_report -> rejected.
    _, _, cl_t3, el_t3_back, _ = _build_cl_el_pair(
        tmp_path,
        tag="rollback_el",
        exit_report=exit_rep,
        baseline_calendar=cal_t0,
        pks=pks,
        head_slot_t1=HEAD_SLOT_T3,
        block_offset=150,  # < j_t2's 200!
        ts_offset=1_800,
    )
    with pytest.raises(ValueError, match="block_number rollback"):
        joint.build_saturn_joint_watch_report(cl_t3, el_t3_back, prior_joint_watch_report=j_t2)

    # 8. Same-slot conflicting head_root -> rejected.
    _, _, cl_t2_conflict, el_t2_conflict, _ = _build_cl_el_pair(
        tmp_path,
        tag="conflict_slot",
        exit_report=exit_rep,
        baseline_calendar=cal_t0,
        pks=pks,
        head_slot_t1=HEAD_SLOT_T2,
        head_root_t1_override=_hash32("conflicting-head-root"),
        block_offset=200,
        ts_offset=2_400,
    )
    with pytest.raises(ValueError, match="same-slot CL head_root"):
        joint.build_saturn_joint_watch_report(
            cl_t2_conflict, el_t2_conflict, prior_joint_watch_report=j_t2
        )

    # 9. Same-block conflicting block_hash -> rejected.
    _, _, cl_t3_blk, el_t3_blk_conflict, _ = _build_cl_el_pair(
        tmp_path,
        tag="conflict_blk",
        exit_report=exit_rep,
        baseline_calendar=cal_t0,
        pks=pks,
        head_slot_t1=HEAD_SLOT_T3,
        block_offset=200,
        ts_offset=2_400,
        block_hash_override=_hash32("conflicting-el-block-hash"),
    )
    with pytest.raises(ValueError, match="same-block EL block_hash"):
        joint.build_saturn_joint_watch_report(
            cl_t3_blk, el_t3_blk_conflict, prior_joint_watch_report=j_t2
        )


# ---------------------------------------------------------------------------
# 6. CLI offline mode & mocked --live-joint (exact 4+2=6 calls + budget/429)
# ---------------------------------------------------------------------------


def test_cli_offline_composition_and_overwrite_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, cl_rep, el_rep, _ = _build_cl_el_pair(tmp_path, tag="cli_off")
    cl_path = tmp_path.joinpath("cl_watcher.json")
    el_path = tmp_path.joinpath("el_watch.json")
    cl_path.write_bytes(canonical_json(cl_rep) + b"\n")
    el_path.write_bytes(canonical_json(el_rep) + b"\n")

    out_json = tmp_path.joinpath("joint_offline.json")
    out_md = tmp_path.joinpath("joint_offline.md")

    rc = joint_cli.main(
        [
            "--cl-watcher-json",
            str(cl_path),
            "--el-watch-json",
            str(el_path),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["schema"] == joint.JOINT_WATCH_SCHEMA
    assert stdout_doc["total_requests_used"] == 0
    assert stdout_doc["rpc_cost_usd_micros"] == 0
    assert stdout_doc["execution_eligible"] is False

    loaded = joint.strict_json_loads(out_json.read_bytes())
    assert joint.verify_saturn_joint_watch_report(loaded)
    assert out_md.read_text(encoding="utf-8").startswith("# Saturn-1 CL + EL Joint")

    # Refuses overwrite of existing output file (exit code 2).
    rc_overwrite = joint_cli.main(
        [
            "--cl-watcher-json",
            str(cl_path),
            "--el-watch-json",
            str(el_path),
            "--output-json",
            str(out_json),
        ]
    )
    assert rc_overwrite == 2
    assert "refused" in capsys.readouterr().err


def test_cli_live_joint_exact_4_plus_2_equals_6_calls_and_rolling_tick2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    specs, pks = _default_4mp_specs()
    exit_rep = _make_exit_unlocks_report(specs)
    exit_path = tmp_path.joinpath("wave49_exit_unlocks.json")
    exit_path.write_bytes(canonical_json(exit_rep) + b"\n")

    vals = _default_4mp_beacon_vals(pks)
    clock = _FakeClock()
    b0 = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path.joinpath("init_b0.sqlite3"),
        http_request=_make_mock_beacon_http(vals, head_slot=HEAD_SLOT_T0),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    cal_t0 = cal.build_saturn_unlock_calendar(exit_unlocks=exit_rep, beacon_countdown=b0)
    cal_t0_path = tmp_path.joinpath("baseline_cal_t0.json")
    cal_t0_path.write_bytes(canonical_json(cal_t0) + b"\n")

    # Tick 1 live joint: 4 pubkeys with --validator-batch-size 2 => EXACTLY 4 Beacon calls
    # (genesis + header + 2 validator POSTs) + EXACTLY 2 EL calls = 6 total free calls!
    beacon_calls_t1: list[dict[str, Any]] = []
    el_calls_t1: list[dict[str, Any]] = []
    mp_bals_t1 = {
        row["address"]: int(row["eth_balance_wei"], 10) for row in exit_rep["watched_megapools"]
    }

    beacon_ledger_t1 = tmp_path.joinpath("beacon_t1.sqlite3")
    el_ledger_t1 = tmp_path.joinpath("el_t1.sqlite3")
    ev_dir_t1 = tmp_path.joinpath("evidence_t1")
    out_json_t1 = tmp_path.joinpath("joint_t1.json")
    out_md_t1 = tmp_path.joinpath("joint_t1.md")

    rc1 = joint_cli.main(
        [
            "--live-joint",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--evidence-dir",
            str(ev_dir_t1),
            "--beacon-ledger-path",
            str(beacon_ledger_t1),
            "--el-ledger-path",
            str(el_ledger_t1),
            "--validator-batch-size",
            "2",
            "--max-beacon-requests",
            "6",
            "--max-el-requests",
            "4",
            "--output-json",
            str(out_json_t1),
            "--output-md",
            str(out_md_t1),
        ],
        beacon_http_request=_make_mock_beacon_http(
            vals, head_slot=HEAD_SLOT_T1, call_log=beacon_calls_t1
        ),
        el_http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 100,
            block_hash=_hash32("live-blk-100"),
            parent_hash=_hash32("live-parent-100"),
            block_timestamp=BASE_TS + 1_200,
            base_fee_wei=BASE_FEE,
            deposit_pool_balance_wei=2 * ETH,
            reth_exchange_rate_wad=BASE_RATE_WAD + 10**12,
            megapool_balances_wei=mp_bals_t1,
            call_log=el_calls_t1,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc1 == 0
    assert len(beacon_calls_t1) == 4
    assert len(el_calls_t1) == 2
    assert [c["method"] for c in el_calls_t1] == ["eth_getBlockByNumber", "eth_call"]

    summary1 = json.loads(capsys.readouterr().out)
    assert summary1["capture_mode"] == joint.CAPTURE_MODE_LIVE_JOINT_REFRESH
    assert summary1["beacon_requests_used"] == 4
    assert summary1["el_requests_used"] == 2
    assert summary1["total_requests_used"] == 6
    assert summary1["rpc_cost_usd_micros"] == 0
    assert summary1["sequence_index"] == 1

    # Verify all evidence artifacts were written cleanly.
    assert ev_dir_t1.joinpath("cl_evidence", "beacon_countdown.json").is_file()
    assert ev_dir_t1.joinpath("cl_evidence", "current_calendar.json").is_file()
    assert ev_dir_t1.joinpath("cl_watcher.json").is_file()
    assert ev_dir_t1.joinpath("el_snapshot.json").is_file()
    assert ev_dir_t1.joinpath("el_watch.json").is_file()

    j1_doc = joint.strict_json_loads(out_json_t1.read_bytes())
    assert joint.verify_saturn_joint_watch_report(j1_doc)
    assert j1_doc["provenance"]["total_requests_used"] == 6

    # Verify separate SQLite ledgers recorded exact counts (4 Beacon, 2 EL).
    with RpcBudget(
        beacon_ledger_t1,
        (BudgetPolicy(source=bprobe.SOURCE_ALIAS, max_requests=6, min_interval_ms=100),),
        read_only=True,
    ) as b_budget:
        assert b_budget.counts()[bprobe.SOURCE_ALIAS] == 4
    with RpcBudget(
        el_ledger_t1,
        (BudgetPolicy(source=el_cli.SOURCE_ALIAS, max_requests=4, min_interval_ms=100),),
        read_only=True,
    ) as e_budget:
        assert e_budget.counts()[el_cli.SOURCE_ALIAS] == 2

    # Tick 2 live joint chaining --prior-joint-watch-json + --prior-el-watch-json!
    beacon_calls_t2: list[dict[str, Any]] = []
    el_calls_t2: list[dict[str, Any]] = []
    mp_bals_t2 = dict(mp_bals_t1)
    mp_bals_t2[MP_JAN12] += 3 * 10**17  # +0.3 ETH credit

    ev_dir_t2 = tmp_path.joinpath("evidence_t2")
    out_json_t2 = tmp_path.joinpath("joint_t2.json")

    rc2 = joint_cli.main(
        [
            "--live-joint",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--prior-joint-watch-json",
            str(out_json_t1),
            "--prior-el-watch-json",
            str(ev_dir_t1.joinpath("el_watch.json")),
            "--evidence-dir",
            str(ev_dir_t2),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("beacon_t2.sqlite3")),
            "--el-ledger-path",
            str(tmp_path.joinpath("el_t2.sqlite3")),
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out_json_t2),
        ],
        beacon_http_request=_make_mock_beacon_http(
            vals, head_slot=HEAD_SLOT_T2, call_log=beacon_calls_t2
        ),
        el_http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 350,
            block_hash=_hash32("live-blk-350"),
            parent_hash=_hash32("live-parent-350"),
            block_timestamp=BASE_TS + 4_200,
            base_fee_wei=BASE_FEE + 1_000_000,
            deposit_pool_balance_wei=8 * ETH,
            reth_exchange_rate_wad=BASE_RATE_WAD + 2 * 10**12,
            megapool_balances_wei=mp_bals_t2,
            call_log=el_calls_t2,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc2 == 0
    assert len(beacon_calls_t2) == 4
    assert len(el_calls_t2) == 2
    j2_doc = joint.strict_json_loads(out_json_t2.read_bytes())
    assert joint.verify_saturn_joint_watch_report(j2_doc)
    assert j2_doc["sequence_index"] == 2
    assert j2_doc["joint_verdict"] == joint.VERDICT_MEGAPOOL_BALANCE_ACTIVITY
    assert j2_doc["rolling_deltas"]["tick_head_slot_delta"] == HEAD_SLOT_T2 - HEAD_SLOT_T1
    assert j2_doc["rolling_deltas"]["tick_el_block_delta"] == 250
    assert j2_doc["rolling_deltas"]["tick_deposit_pool_delta_wei"] == str(6 * ETH)
    assert j2_doc["rolling_deltas"]["tick_megapool_balance_delta_wei"] == str(3 * 10**17)


def test_cli_live_joint_fail_closed_429_and_budget_stops(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    specs, pks = _default_4mp_specs()
    exit_rep = _make_exit_unlocks_report(specs)
    exit_path = tmp_path.joinpath("exit.json")
    exit_path.write_bytes(canonical_json(exit_rep) + b"\n")

    vals = _default_4mp_beacon_vals(pks)
    clock = _FakeClock()
    b0 = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path.joinpath("b0.sqlite3"),
        http_request=_make_mock_beacon_http(vals, head_slot=HEAD_SLOT_T0),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    cal_t0 = cal.build_saturn_unlock_calendar(exit_unlocks=exit_rep, beacon_countdown=b0)
    cal_t0_path = tmp_path.joinpath("cal_t0.json")
    cal_t0_path.write_bytes(canonical_json(cal_t0) + b"\n")
    mp_bals = {
        row["address"]: int(row["eth_balance_wei"], 10) for row in exit_rep["watched_megapools"]
    }

    # Case A: HTTP 429 on Beacon call #2 stops immediately with ZERO retries and exit code 1.
    beacon_calls_429: list[dict[str, Any]] = []
    el_calls_429: list[dict[str, Any]] = []
    out_429_b = tmp_path.joinpath("out_429_b.json")
    rc_b429 = joint_cli.main(
        [
            "--live-joint",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_429_b")),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("b_429.sqlite3")),
            "--el-ledger-path",
            str(tmp_path.joinpath("e_429.sqlite3")),
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out_429_b),
        ],
        beacon_http_request=_make_mock_beacon_http(
            vals,
            head_slot=HEAD_SLOT_T1,
            http_status_on_call={2: 429},
            call_log=beacon_calls_429,
        ),
        el_http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 100,
            block_hash=_hash32("b429-blk"),
            parent_hash=_hash32("b429-parent"),
            block_timestamp=BASE_TS + 1_200,
            base_fee_wei=BASE_FEE,
            deposit_pool_balance_wei=ETH,
            reth_exchange_rate_wad=BASE_RATE_WAD,
            megapool_balances_wei=mp_bals,
            call_log=el_calls_429,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_b429 == 1
    assert len(beacon_calls_429) == 2
    assert len(el_calls_429) == 0
    assert not out_429_b.exists()
    assert "joint refresh fault" in capsys.readouterr().err

    # Case B: HTTP 429 on EL call #1 stops immediately with ZERO retries, preserving CL evidence.
    beacon_calls_e429: list[dict[str, Any]] = []
    el_calls_e429: list[dict[str, Any]] = []
    ev_e429 = tmp_path.joinpath("ev_429_e")
    out_429_e = tmp_path.joinpath("out_429_e.json")
    rc_e429 = joint_cli.main(
        [
            "--live-joint",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--evidence-dir",
            str(ev_e429),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("b_e429.sqlite3")),
            "--el-ledger-path",
            str(tmp_path.joinpath("e_e429.sqlite3")),
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out_429_e),
        ],
        beacon_http_request=_make_mock_beacon_http(
            vals, head_slot=HEAD_SLOT_T1, call_log=beacon_calls_e429
        ),
        el_http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 100,
            block_hash=_hash32("e429-blk"),
            parent_hash=_hash32("e429-parent"),
            block_timestamp=BASE_TS + 1_200,
            base_fee_wei=BASE_FEE,
            deposit_pool_balance_wei=ETH,
            reth_exchange_rate_wad=BASE_RATE_WAD,
            megapool_balances_wei=mp_bals,
            http_status_on_call={1: 429},
            call_log=el_calls_e429,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_e429 == 1
    assert len(beacon_calls_e429) == 4
    assert len(el_calls_e429) == 1
    assert ev_e429.joinpath("cl_watcher.json").is_file()
    assert not out_429_e.exists()
    assert "joint refresh fault" in capsys.readouterr().err

    # Case C: Exhausted EL ledger preflight stops BEFORE spending any Beacon calls!
    exhausted_el_ledger = tmp_path.joinpath("exhausted_el.sqlite3")
    el_policy = BudgetPolicy(
        source=el_cli.SOURCE_ALIAS,
        max_requests=2,
        min_interval_ms=joint_cli.DEFAULT_MIN_INTERVAL_MS,
    )
    with RpcBudget(exhausted_el_ledger, (el_policy,)) as budget:
        assert budget.reserve_now(el_cli.SOURCE_ALIAS, clock=clock) == 0
    beacon_calls_pre: list[dict[str, Any]] = []
    out_pre = tmp_path.joinpath("out_pre.json")
    rc_pre = joint_cli.main(
        [
            "--live-joint",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_pre")),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("b_pre.sqlite3")),
            "--el-ledger-path",
            str(exhausted_el_ledger),
            "--max-el-requests",
            "2",
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out_pre),
        ],
        beacon_http_request=_make_mock_beacon_http(
            vals, head_slot=HEAD_SLOT_T1, call_log=beacon_calls_pre
        ),
        el_http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 100,
            block_hash=_hash32("pre-blk"),
            parent_hash=_hash32("pre-parent"),
            block_timestamp=BASE_TS + 1_200,
            base_fee_wei=BASE_FEE,
            deposit_pool_balance_wei=ETH,
            reth_exchange_rate_wad=BASE_RATE_WAD,
            megapool_balances_wei=mp_bals,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_pre == 1
    assert len(beacon_calls_pre) == 0
    assert not out_pre.exists()
    assert "preflight_el_budget" in capsys.readouterr().err

    # Case D: Distinct ledgers and HTTPS URL refusals (exit code 2).
    same_ledger = tmp_path.joinpath("shared.sqlite3")
    rc_same_ledger = joint_cli.main(
        [
            "--live-joint",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_same")),
            "--beacon-ledger-path",
            str(same_ledger),
            "--el-ledger-path",
            str(same_ledger),
            "--output-json",
            str(tmp_path.joinpath("out_same.json")),
        ]
    )
    assert rc_same_ledger == 2
    assert "distinct" in capsys.readouterr().err

    rc_http = joint_cli.main(
        [
            "--live-joint",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_http")),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("b_http.sqlite3")),
            "--el-ledger-path",
            str(tmp_path.joinpath("e_http.sqlite3")),
            "--el-rpc-url",
            "http://ethereum-rpc.publicnode.com",
            "--output-json",
            str(tmp_path.joinpath("out_http.json")),
        ]
    )
    assert rc_http == 2
    assert "refused" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 7. 40+ case fail-closed tamper matrix on verify_saturn_joint_watch_report
# ---------------------------------------------------------------------------


def _build_rich_verified_tick2_live_report(tmp_path: Path) -> dict[str, Any]:
    """Build a rich tick-2 live-joint verified report (with prior_joint, surge, and credit)."""
    specs, pks = _default_4mp_specs()
    exit_rep = _make_exit_unlocks_report(specs)
    exit_path = tmp_path.joinpath("rich_exit.json")
    exit_path.write_bytes(canonical_json(exit_rep) + b"\n")

    vals = _default_4mp_beacon_vals(pks)
    clock = _FakeClock()
    b0 = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path.joinpath("rich_b0.sqlite3"),
        http_request=_make_mock_beacon_http(vals, head_slot=HEAD_SLOT_T0),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    cal_t0 = cal.build_saturn_unlock_calendar(exit_unlocks=exit_rep, beacon_countdown=b0)
    cal_t0_path = tmp_path.joinpath("rich_cal_t0.json")
    cal_t0_path.write_bytes(canonical_json(cal_t0) + b"\n")
    mp_bals_t1 = {
        row["address"]: int(row["eth_balance_wei"], 10) for row in exit_rep["watched_megapools"]
    }

    out1 = tmp_path.joinpath("rich_j1.json")
    ev1 = tmp_path.joinpath("rich_ev1")
    args1 = joint_cli.build_arg_parser().parse_args(
        [
            "--live-joint",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--evidence-dir",
            str(ev1),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("rich_b1.sqlite3")),
            "--el-ledger-path",
            str(tmp_path.joinpath("rich_e1.sqlite3")),
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out1),
        ]
    )
    joint_cli.execute_cli(
        args1,
        beacon_http_request=_make_mock_beacon_http(vals, head_slot=HEAD_SLOT_T1),
        el_http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 100,
            block_hash=_hash32("rich-blk-100"),
            parent_hash=_hash32("rich-parent-100"),
            block_timestamp=BASE_TS + 1_200,
            base_fee_wei=BASE_FEE,
            deposit_pool_balance_wei=2 * ETH,
            reth_exchange_rate_wad=BASE_RATE_WAD + 10**12,
            megapool_balances_wei=mp_bals_t1,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )

    mp_bals_t2 = dict(mp_bals_t1)
    mp_bals_t2[MP_JAN12] += 25 * 10**16  # +0.25 ETH credit (early_pre_window_activity=True)
    out2 = tmp_path.joinpath("rich_j2.json")
    ev2 = tmp_path.joinpath("rich_ev2")
    args2 = joint_cli.build_arg_parser().parse_args(
        [
            "--live-joint",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--prior-joint-watch-json",
            str(out1),
            "--prior-el-watch-json",
            str(ev1.joinpath("el_watch.json")),
            "--evidence-dir",
            str(ev2),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("rich_b2.sqlite3")),
            "--el-ledger-path",
            str(tmp_path.joinpath("rich_e2.sqlite3")),
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out2),
        ]
    )
    report = joint_cli.execute_cli(
        args2,
        beacon_http_request=_make_mock_beacon_http(vals, head_slot=HEAD_SLOT_T2),
        el_http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 300,
            block_hash=_hash32("rich-blk-300"),
            parent_hash=_hash32("rich-parent-300"),
            block_timestamp=BASE_TS + 3_600,
            base_fee_wei=BASE_FEE + 2_000_000,
            deposit_pool_balance_wei=7 * ETH,
            reth_exchange_rate_wad=BASE_RATE_WAD + 3 * 10**12,
            megapool_balances_wei=mp_bals_t2,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert joint.verify_saturn_joint_watch_report(report)
    return report


def _tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], None], bool]]:
    def _mut_flag(key: str, val: Any) -> Callable[[dict[str, Any]], None]:
        def _m(r: dict[str, Any]) -> None:
            r[key] = val

        return _m

    def _mut_nested_authority(r: dict[str, Any]) -> None:
        r["summary"]["execution_eligible"] = True

    def _mut_float_top(r: dict[str, Any]) -> None:
        r["rpc_cost_usd_micros"] = 0.0

    def _mut_float_nested(r: dict[str, Any]) -> None:
        r["rolling_history"][0]["head_slot"] = 1.0

    def _mut_wrong_schema(r: dict[str, Any]) -> None:
        r["schema"] = "oasis.reth-saturn-joint-watch.v2"

    def _mut_extra_key(r: dict[str, Any]) -> None:
        r["extra_field"] = 1

    def _mut_missing_disclaimer(r: dict[str, Any]) -> None:
        del r["disclaimer"]

    def _mut_empty_disclaimer(r: dict[str, Any]) -> None:
        r["disclaimer"] = "   "

    def _mut_stale_sha(r: dict[str, Any]) -> None:
        r["report_sha256"] = "0" * 64

    def _mut_seq_zero(r: dict[str, Any]) -> None:
        r["sequence_index"] = 0

    def _mut_chain_id(r: dict[str, Any]) -> None:
        r["provenance"]["chain_id"] = 8453

    def _mut_capture_mode(r: dict[str, Any]) -> None:
        r["provenance"]["capture_mode"] = "hybrid"

    def _mut_total_reqs_mismatch(r: dict[str, Any]) -> None:
        r["provenance"]["total_requests_used"] = 5

    def _mut_live_beacon_reqs_zero(r: dict[str, Any]) -> None:
        r["provenance"]["beacon_requests_used"] = 0
        r["provenance"]["total_requests_used"] = 2

    def _mut_live_el_reqs_one(r: dict[str, Any]) -> None:
        r["provenance"]["el_requests_used"] = 1
        r["provenance"]["total_requests_used"] = 5

    def _mut_live_beacon_http_url(r: dict[str, Any]) -> None:
        r["provenance"]["beacon_url_redacted"] = "http://ethereum-beacon-api.publicnode.com"

    def _mut_live_el_http_url(r: dict[str, Any]) -> None:
        r["provenance"]["el_rpc_url_redacted"] = "http://ethereum-rpc.publicnode.com"

    def _mut_joint_binding(r: dict[str, Any]) -> None:
        r["provenance"]["joint_binding_sha256"] = "a" * 64

    def _mut_missing_prior_sha(r: dict[str, Any]) -> None:
        r["provenance"]["prior_joint_watch_sha256"] = None

    def _mut_max_hist_zero(r: dict[str, Any]) -> None:
        r["parameters"]["max_history_ticks"] = 0

    def _mut_max_joint_reqs_param(r: dict[str, Any]) -> None:
        r["parameters"]["max_live_joint_total_requests"] = 99

    def _mut_credit_gt_trigger(r: dict[str, Any]) -> None:
        r["parameters"]["el_credit_alert_threshold_wei"] = str(5 * ETH)

    def _mut_cl_epoch_mismatch(r: dict[str, Any]) -> None:
        r["cl_snapshot"]["head_epoch"] += 1

    def _mut_cl_utc_mismatch(r: dict[str, Any]) -> None:
        r["cl_snapshot"]["head_utc"] = "2099-01-01T00:00:00Z"

    def _mut_cl_next_check_ts(r: dict[str, Any]) -> None:
        r["cl_snapshot"]["next_recommended_check_timestamp_s"] += 10

    def _mut_cl_source_reqs_mismatch(r: dict[str, Any]) -> None:
        r["cl_snapshot"]["source_beacon_requests_used"] = 3

    def _mut_el_block_delta_wrong(r: dict[str, Any]) -> None:
        r["el_snapshot"]["block_delta_vs_baseline"] += 1

    def _mut_el_live_missing_parent(r: dict[str, Any]) -> None:
        r["el_snapshot"]["parent_hash"] = None

    def _mut_el_dp_surge_flipped(r: dict[str, Any]) -> None:
        r["el_snapshot"]["deposit_pool_surge_detected"] = False
        r["summary"]["deposit_pool_surge_detected"] = False

    def _mut_el_verdict_downgraded(r: dict[str, Any]) -> None:
        r["el_snapshot"]["el_watch_verdict"] = el_watch.VERDICT_QUIET_LOCKED
        r["summary"]["el_watch_verdict"] = el_watch.VERDICT_QUIET_LOCKED

    def _mut_el_cl_approaching_flipped(r: dict[str, Any]) -> None:
        r["el_snapshot"]["cl_window_approaching_or_crossed"] = True

    def _mut_origin_seq_wrong(r: dict[str, Any]) -> None:
        r["series_origin"]["sequence_index"] = 2

    def _mut_prior_seq_gap(r: dict[str, Any]) -> None:
        r["prior_joint"]["sequence_index"] = 5

    def _mut_prior_slot_rollback(r: dict[str, Any]) -> None:
        r["prior_joint"]["head_slot"] = r["cl_snapshot"]["head_slot"] + 10

    def _mut_prior_block_rollback(r: dict[str, Any]) -> None:
        r["prior_joint"]["el_block_number"] = r["el_snapshot"]["block_number"] + 10

    def _mut_cum_slot_delta_wrong(r: dict[str, Any]) -> None:
        r["rolling_deltas"]["cumulative_head_slot_delta"] += 1
        r["summary"]["cumulative_head_slot_delta"] += 1

    def _mut_cum_blk_delta_wrong(r: dict[str, Any]) -> None:
        r["rolling_deltas"]["cumulative_el_block_delta"] += 1
        r["summary"]["cumulative_el_block_delta"] += 1

    def _mut_tick_dp_delta_wrong(r: dict[str, Any]) -> None:
        r["rolling_deltas"]["tick_deposit_pool_delta_wei"] = "0"
        r["summary"]["tick_deposit_pool_delta_wei"] = "0"

    def _mut_tick_mp_delta_wrong(r: dict[str, Any]) -> None:
        r["rolling_deltas"]["tick_megapool_balance_delta_wei"] = "0"
        r["summary"]["tick_megapool_balance_delta_wei"] = "0"

    def _mut_history_truncated(r: dict[str, Any]) -> None:
        r["rolling_history"] = r["rolling_history"][-1:]
        r["summary"]["rolling_history_count"] = 1

    def _mut_history_last_slot_tampered(r: dict[str, Any]) -> None:
        r["rolling_history"][-1]["head_slot"] += 1

    def _mut_history_prev_verdict_tampered(r: dict[str, Any]) -> None:
        r["rolling_history"][-2]["joint_verdict"] = joint.VERDICT_UNLOCKED_SHADOW_TRIGGER

    def _mut_history_slot_rollback(r: dict[str, Any]) -> None:
        r["rolling_history"][0]["head_slot"] = r["rolling_history"][1]["head_slot"] + 1

    def _mut_mp_unsorted(r: dict[str, Any]) -> None:
        r["megapools"] = list(reversed(r["megapools"]))

    def _mut_mp_base_delta_wrong(r: dict[str, Any]) -> None:
        r["megapools"][0]["el_balance_delta_vs_baseline_wei"] = "0"

    def _mut_mp_prior_delta_wrong(r: dict[str, Any]) -> None:
        r["megapools"][0]["el_balance_delta_vs_prior_tick_wei"] = "0"

    def _mut_mp_pre_window_flipped(r: dict[str, Any]) -> None:
        r["megapools"][0]["early_pre_window_activity"] = False

    def _mut_verdict_downgraded(r: dict[str, Any]) -> None:
        r["joint_verdict"] = joint.VERDICT_QUIET_COUNTDOWN
        r["summary"]["joint_verdict"] = joint.VERDICT_QUIET_COUNTDOWN
        r["rolling_history"][-1]["joint_verdict"] = joint.VERDICT_QUIET_COUNTDOWN

    def _mut_material_flipped(r: dict[str, Any]) -> None:
        r["material_activity_detected"] = False
        r["summary"]["material_activity_detected"] = False

    def _mut_summary_tracked_cnt(r: dict[str, Any]) -> None:
        r["summary"]["tracked_megapool_count"] += 1

    return [
        ("execution_eligible_true", _mut_flag("execution_eligible", True), True),
        ("release_permitted_true", _mut_flag("release_permitted", True), True),
        ("promotion_evaluated_true", _mut_flag("promotion_evaluated", True), True),
        ("counts_5bps_true", _mut_flag("counts_toward_direct_5bps_gate", True), True),
        ("shadow_only_false", _mut_flag("shadow_only", False), True),
        ("observation_only_false", _mut_flag("observation_only", False), True),
        ("rpc_cost_nonzero", _mut_flag("rpc_cost_usd_micros", 1), True),
        ("nested_authority_unlocked", _mut_nested_authority, True),
        ("float_top_level", _mut_float_top, False),
        ("float_nested", _mut_float_nested, False),
        ("wrong_schema", _mut_wrong_schema, True),
        ("extra_top_key", _mut_extra_key, True),
        ("missing_disclaimer", _mut_missing_disclaimer, True),
        ("empty_disclaimer", _mut_empty_disclaimer, True),
        ("stale_report_sha256", _mut_stale_sha, False),
        ("sequence_index_zero", _mut_seq_zero, True),
        ("wrong_chain_id", _mut_chain_id, True),
        ("invalid_capture_mode", _mut_capture_mode, True),
        ("total_requests_mismatch", _mut_total_reqs_mismatch, True),
        ("live_beacon_reqs_zero", _mut_live_beacon_reqs_zero, True),
        ("live_el_reqs_one", _mut_live_el_reqs_one, True),
        ("live_beacon_plain_http", _mut_live_beacon_http_url, True),
        ("live_el_plain_http", _mut_live_el_http_url, True),
        ("tampered_joint_binding", _mut_joint_binding, True),
        ("missing_prior_sha_on_seq2", _mut_missing_prior_sha, True),
        ("max_history_ticks_zero", _mut_max_hist_zero, True),
        ("tampered_max_joint_reqs", _mut_max_joint_reqs_param, True),
        ("credit_gt_trigger", _mut_credit_gt_trigger, True),
        ("cl_epoch_slot_mismatch", _mut_cl_epoch_mismatch, True),
        ("cl_utc_mismatch", _mut_cl_utc_mismatch, True),
        ("cl_next_check_ts_mismatch", _mut_cl_next_check_ts, True),
        ("cl_source_reqs_mismatch", _mut_cl_source_reqs_mismatch, True),
        ("el_block_delta_wrong", _mut_el_block_delta_wrong, True),
        ("el_live_missing_parent", _mut_el_live_missing_parent, True),
        ("el_dp_surge_flipped", _mut_el_dp_surge_flipped, True),
        ("el_verdict_downgraded", _mut_el_verdict_downgraded, True),
        ("el_cl_approaching_flipped", _mut_el_cl_approaching_flipped, True),
        ("origin_sequence_not_1", _mut_origin_seq_wrong, True),
        ("prior_sequence_gap", _mut_prior_seq_gap, True),
        ("prior_slot_rollback", _mut_prior_slot_rollback, True),
        ("prior_block_rollback", _mut_prior_block_rollback, True),
        ("cumulative_slot_delta_wrong", _mut_cum_slot_delta_wrong, True),
        ("cumulative_block_delta_wrong", _mut_cum_blk_delta_wrong, True),
        ("tick_dp_delta_wrong", _mut_tick_dp_delta_wrong, True),
        ("tick_mp_delta_wrong", _mut_tick_mp_delta_wrong, True),
        ("history_truncated", _mut_history_truncated, True),
        ("history_last_slot_tampered", _mut_history_last_slot_tampered, True),
        ("history_prev_verdict_tampered", _mut_history_prev_verdict_tampered, True),
        ("history_slot_rollback", _mut_history_slot_rollback, True),
        ("megapools_unsorted", _mut_mp_unsorted, True),
        ("megapool_base_delta_wrong", _mut_mp_base_delta_wrong, True),
        ("megapool_prior_delta_wrong", _mut_mp_prior_delta_wrong, True),
        ("megapool_pre_window_flipped", _mut_mp_pre_window_flipped, True),
        ("joint_verdict_downgraded", _mut_verdict_downgraded, True),
        ("material_activity_flipped", _mut_material_flipped, True),
        ("summary_tracked_count_wrong", _mut_summary_tracked_cnt, True),
    ]


@pytest.mark.parametrize(
    ("case_name", "mutator", "reseal"),
    _tamper_cases(),
    ids=[case[0] for case in _tamper_cases()],
)
def test_tamper_matrix_fail_closed(
    tmp_path: Path,
    case_name: str,
    mutator: Callable[[dict[str, Any]], None],
    reseal: bool,
) -> None:
    report = _build_rich_verified_tick2_live_report(tmp_path)
    mutated = copy.deepcopy(report)
    mutator(mutated)
    if reseal:
        mutated = joint.seal_saturn_joint_watch_report(mutated)
    assert joint.verify_saturn_joint_watch_report(mutated) is False, (
        f"tamper case {case_name!r} unexpectedly passed verification"
    )
    with pytest.raises(ValueError, match="unverified"):
        joint.render_saturn_joint_watch_markdown(mutated)


def test_tamper_matrix_has_at_least_35_cases() -> None:
    assert len(_tamper_cases()) >= 35


# ---------------------------------------------------------------------------
# 8. Wave 60: Opt-in RocketStorage burnable_collateral_audit (7-call live)
# ---------------------------------------------------------------------------

SATURN1_RESOLVED_DP = "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
SATURN1_DP_BAL_WEI = 24_336_320_333_442_741_935
SATURN1_DP_NODE_WEI = 2_808 * ETH
SATURN1_RETH_ETH_WEI = 1
SATURN1_RATE_WAD = 1_178_985_000_000_000_000


def _addr_word(address: str) -> str:
    return "0x" + (b"\x00" * 12 + bytes.fromhex(address[2:])).hex()


def _make_mock_rocket_storage_el_http(
    *,
    block_number: int,
    block_hash: str,
    parent_hash: str,
    block_timestamp: int,
    base_fee_wei: int,
    resolved_deposit_pool_address: str,
    deposit_pool_balance_wei: int,
    deposit_pool_excess_balance_wei: int,
    deposit_pool_node_balance_wei: int | None,
    reth_contract_eth_balance_wei: int,
    reth_total_collateral_wei: int,
    reth_exchange_rate_wad: int,
    legacy_deposit_pool_excess_balance_wei: int | None,
    megapool_balances_wei: dict[str, int],
    http_status_on_call: dict[int, int] | None = None,
    call_log: list[dict[str, Any]] | None = None,
) -> el_cli.HttpPost:
    sorted_addrs = sorted(megapool_balances_wei)
    expected_rs_data = el_watch.encode_rocket_storage_get_address_calldata(
        el_watch.ROCKET_DEPOSIT_POOL_KEY_BYTES32
    )
    counter = [0]

    def http_post(url: str, body: bytes) -> tuple[int, bytes]:
        counter[0] += 1
        idx = counter[0]
        req = json.loads(body.decode("utf-8"))
        if call_log is not None:
            call_log.append(
                {
                    "call_idx": idx,
                    "url": url,
                    "method": req["method"],
                    "params": req["params"],
                }
            )
        if http_status_on_call and idx in http_status_on_call:
            code = http_status_on_call[idx]
            return code, f'{{"error":"http-{code}"}}'.encode()

        method = req["method"]
        if method == "eth_getBlockByNumber":
            assert req["params"] == ["latest", False]
            return 200, canonical_json(
                {
                    "jsonrpc": "2.0",
                    "id": req["id"],
                    "result": {
                        "number": hex(block_number),
                        "hash": block_hash,
                        "parentHash": parent_hash,
                        "timestamp": hex(block_timestamp),
                        "baseFeePerGas": hex(base_fee_wei),
                    },
                }
            )
        if method == "eth_call":
            call_obj, block_tag = req["params"]
            assert block_tag == hex(block_number)
            target = str(call_obj["to"]).lower()
            if target == el_watch.ROCKET_STORAGE_ADDRESS:
                assert call_obj["data"] == expected_rs_data
                return 200, canonical_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req["id"],
                        "result": _addr_word(resolved_deposit_pool_address),
                    }
                )
            if target == el_watch.MULTICALL3_ADDRESS:
                node_item: tuple[bool, bytes] = (
                    (False, b"")
                    if deposit_pool_node_balance_wei is None
                    else (True, _u256_word(deposit_pool_node_balance_wei))
                )
                legacy_item: tuple[bool, bytes] = (
                    (False, b"")
                    if legacy_deposit_pool_excess_balance_wei is None
                    else (True, _u256_word(legacy_deposit_pool_excess_balance_wei))
                )
                results: list[tuple[bool, bytes]] = [
                    (True, _u256_word(1)),
                    (True, _u256_word(block_number)),
                    (True, _hash_word(parent_hash)),
                    (True, _u256_word(deposit_pool_balance_wei)),
                    (True, _u256_word(deposit_pool_excess_balance_wei)),
                    node_item,
                    (True, _u256_word(reth_total_collateral_wei)),
                    (True, _u256_word(reth_exchange_rate_wad)),
                    (True, _u256_word(reth_contract_eth_balance_wei)),
                    legacy_item,
                ]
                results.extend(
                    (True, _u256_word(megapool_balances_wei[addr])) for addr in sorted_addrs
                )
                encoded_hex = "0x" + abi_encode(["(bool,bytes)[]"], [results]).hex()
                return 200, canonical_json(
                    {"jsonrpc": "2.0", "id": req["id"], "result": encoded_hex}
                )
        return 400, b'{"error":"unexpected"}'

    return http_post


def _setup_live_baseline_files(
    tmp_path: Path, *, tag: str
) -> tuple[dict[str, Any], Path, Path, dict[str, dict[str, Any]], dict[str, int], _FakeClock]:
    specs, pks = _default_4mp_specs()
    exit_rep = _make_exit_unlocks_report(specs)
    exit_path = tmp_path.joinpath(f"{tag}_exit.json")
    exit_path.write_bytes(canonical_json(exit_rep) + b"\n")

    vals = _default_4mp_beacon_vals(pks)
    clock = _FakeClock()
    b0 = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path.joinpath(f"{tag}_b0.sqlite3"),
        http_request=_make_mock_beacon_http(vals, head_slot=HEAD_SLOT_T0),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    cal_t0 = cal.build_saturn_unlock_calendar(exit_unlocks=exit_rep, beacon_countdown=b0)
    cal_t0_path = tmp_path.joinpath(f"{tag}_cal_t0.json")
    cal_t0_path.write_bytes(canonical_json(cal_t0) + b"\n")
    mp_bals = {
        row["address"]: int(row["eth_balance_wei"], 10) for row in exit_rep["watched_megapools"]
    }
    return exit_rep, exit_path, cal_t0_path, vals, mp_bals, clock


def test_legacy_6_call_bit_exact_backward_compatibility(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Legacy 6-call mode omits burnable_collateral_audit and preserves bit-exact hashes."""
    _, exit_path, cal_t0_path, vals, mp_bals, clock = _setup_live_baseline_files(
        tmp_path, tag="legacy_compat"
    )
    beacon_calls: list[dict[str, Any]] = []
    el_calls: list[dict[str, Any]] = []
    ev_dir = tmp_path.joinpath("ev_legacy")
    out_json = tmp_path.joinpath("legacy_joint.json")
    out_md = tmp_path.joinpath("legacy_joint.md")

    rc = joint_cli.main(
        [
            "--live-joint",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--evidence-dir",
            str(ev_dir),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("legacy_b.sqlite3")),
            "--el-ledger-path",
            str(tmp_path.joinpath("legacy_e.sqlite3")),
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        beacon_http_request=_make_mock_beacon_http(
            vals, head_slot=HEAD_SLOT_T1, call_log=beacon_calls
        ),
        el_http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 120,
            block_hash=_hash32("legacy-blk-120"),
            parent_hash=_hash32("legacy-parent-120"),
            block_timestamp=BASE_TS + 1_440,
            base_fee_wei=BASE_FEE,
            deposit_pool_balance_wei=SATURN1_DP_BAL_WEI,
            reth_exchange_rate_wad=SATURN1_RATE_WAD,
            megapool_balances_wei=mp_bals,
            call_log=el_calls,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc == 0
    assert len(beacon_calls) == 4
    assert len(el_calls) == 2

    stdout_doc = joint.strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(stdout_doc, dict)
    assert stdout_doc["beacon_requests_used"] == 4
    assert stdout_doc["el_requests_used"] == 2
    assert stdout_doc["total_requests_used"] == 6
    for audit_stdout_key in (
        "resolved_deposit_pool_address",
        "immediately_burnable_eth_wei",
        "deposit_pool_surge_is_queue_locked",
        "immediate_burnable_surge_detected",
        "legacy_stale_address_phantom_detected",
    ):
        assert audit_stdout_key not in stdout_doc

    written = joint.strict_json_loads(out_json.read_bytes())
    assert isinstance(written, dict)
    assert set(written.keys()) == joint._REPORT_KEYS
    assert "burnable_collateral_audit" not in written
    assert joint.verify_saturn_joint_watch_report(written)

    # Prove 100% bit-exact legacy 6-field joint_binding_sha256 preimage and report_sha256.
    prov = written["provenance"]
    expected_legacy_binding = sha256_hex(
        canonical_json(
            {
                "chain_id": 1,
                "baseline_exit_unlocks_sha256": prov["baseline_exit_unlocks_sha256"],
                "cl_watcher_sha256": prov["cl_watcher_sha256"],
                "el_watch_sha256": prov["el_watch_sha256"],
                "prior_joint_watch_sha256": None,
                "sequence_index": 1,
            }
        )
    )
    assert prov["joint_binding_sha256"] == expected_legacy_binding
    stripped = {k: v for k, v in written.items() if k != "report_sha256"}
    assert written["report_sha256"] == sha256_hex(canonical_json(stripped))

    cl_doc = joint.strict_json_loads(ev_dir.joinpath("cl_watcher.json").read_bytes())
    el_doc = joint.strict_json_loads(ev_dir.joinpath("el_watch.json").read_bytes())
    assert isinstance(cl_doc, dict)
    assert isinstance(el_doc, dict)
    assert joint.verify_saturn_joint_watch_against_inputs(written, cl_doc, el_doc)
    assert "Burnable Collateral" not in out_md.read_text(encoding="utf-8")


def test_offline_composition_with_burnable_collateral_audit_and_markdown(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline composition propagates verified 19-key burnable_collateral_audit cleanly."""
    exit_rep, _, cl_rep, _, _ = _build_cl_el_pair(
        tmp_path,
        tag="offline_audit",
        deposit_pool_balance_wei=SATURN1_DP_BAL_WEI,
        reth_exchange_rate_wad=SATURN1_RATE_WAD,
    )
    el_snap = _make_el_snapshot(
        exit_rep,
        block_offset=100,
        ts_offset=1_200,
        deposit_pool_balance_wei=SATURN1_DP_BAL_WEI,
        reth_exchange_rate_wad=SATURN1_RATE_WAD,
    )
    el_snap["deposit_pool_excess_wei"] = "0"
    audit = el_watch.build_burnable_collateral_audit(
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        deposit_pool_balance_wei=SATURN1_DP_BAL_WEI,
        deposit_pool_excess_balance_wei=0,
        reth_contract_eth_balance_wei=SATURN1_RETH_ETH_WEI,
        reth_total_collateral_wei=SATURN1_RETH_ETH_WEI,
        deposit_pool_surge_detected=True,
        deposit_pool_surge_threshold_wei=el_watch.DEFAULT_DEPOSIT_POOL_SURGE_THRESHOLD_WEI,
        deposit_pool_node_balance_wei=SATURN1_DP_NODE_WEI,
        legacy_deposit_pool_excess_balance_wei=SATURN1_DP_BAL_WEI,
    )
    el_rep = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_rep,
        current_el_snapshot=el_snap,
        optional_unlock_watcher=cl_rep,
        burnable_collateral_audit=audit,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(el_rep)

    report = joint.build_saturn_joint_watch_report(cl_rep, el_rep)
    assert set(report.keys()) == joint._REPORT_KEYS_WITH_AUDIT
    assert joint.verify_saturn_joint_watch_report(report)
    assert joint.verify_saturn_joint_watch_against_inputs(report, cl_rep, el_rep)
    assert report["burnable_collateral_audit"] == el_rep["burnable_collateral_audit"]
    assert report["burnable_collateral_audit"] is not el_rep["burnable_collateral_audit"]

    # Confirm joint_binding_sha256 includes burnable_collateral_audit and differs from legacy.
    legacy_binding = joint.compute_joint_binding_sha256(
        chain_id=1,
        baseline_exit_unlocks_sha256=report["provenance"]["baseline_exit_unlocks_sha256"],
        cl_watcher_sha256=cl_rep["report_sha256"],
        el_watch_sha256=el_rep["report_sha256"],
        prior_joint_watch_sha256=None,
        sequence_index=1,
    )
    audit_binding = joint.compute_joint_binding_sha256(
        chain_id=1,
        baseline_exit_unlocks_sha256=report["provenance"]["baseline_exit_unlocks_sha256"],
        cl_watcher_sha256=cl_rep["report_sha256"],
        el_watch_sha256=el_rep["report_sha256"],
        prior_joint_watch_sha256=None,
        sequence_index=1,
        burnable_collateral_audit=report["burnable_collateral_audit"],
    )
    assert report["provenance"]["joint_binding_sha256"] == audit_binding
    assert audit_binding != legacy_binding

    # Offline CLI composition writes report, renders Markdown table, and prints 5 audit keys.
    cl_path = tmp_path.joinpath("off_cl.json")
    el_path = tmp_path.joinpath("off_el.json")
    out_json = tmp_path.joinpath("off_joint_audit.json")
    out_md = tmp_path.joinpath("off_joint_audit.md")
    cl_path.write_bytes(canonical_json(cl_rep) + b"\n")
    el_path.write_bytes(canonical_json(el_rep) + b"\n")
    rc = joint_cli.main(
        [
            "--cl-watcher-json",
            str(cl_path),
            "--el-watch-json",
            str(el_path),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    stdout_doc = joint.strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(stdout_doc, dict)
    assert stdout_doc["capture_mode"] == joint.CAPTURE_MODE_OFFLINE_COMPOSITION
    assert stdout_doc["el_requests_used"] == 0
    assert stdout_doc["total_requests_used"] == 0
    assert stdout_doc["resolved_deposit_pool_address"] == SATURN1_RESOLVED_DP
    assert stdout_doc["immediately_burnable_eth_wei"] == "1"
    assert stdout_doc["deposit_pool_surge_is_queue_locked"] is True
    assert stdout_doc["immediate_burnable_surge_detected"] is False
    assert stdout_doc["legacy_stale_address_phantom_detected"] is True

    md_text = out_md.read_text(encoding="utf-8")
    assert "## Burnable Collateral & Queue-Lock Audit (RocketStorage)" in md_text
    assert SATURN1_RESOLVED_DP in md_text
    assert "2,808.000000 ETH" in md_text
    assert "DepositPool Surge Is Queue-Locked | **`True`**" in md_text
    assert "Immediate Burnable Surge Detected | **`False`**" in md_text
    assert "Legacy Stale-Address Phantom Detected | **`True`**" in md_text

    # Conflicting burnable_collateral_audit at identical EL block vs prior joint report fails.
    alt_el_snap = copy.deepcopy(el_snap)
    alt_el_snap["deposit_pool_excess_wei"] = str(5 * ETH)
    alt_audit = el_watch.build_burnable_collateral_audit(
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        deposit_pool_balance_wei=SATURN1_DP_BAL_WEI,
        deposit_pool_excess_balance_wei=5 * ETH,
        reth_contract_eth_balance_wei=1,
        reth_total_collateral_wei=5 * ETH + 1,
        deposit_pool_surge_detected=True,
        deposit_pool_surge_threshold_wei=el_watch.DEFAULT_DEPOSIT_POOL_SURGE_THRESHOLD_WEI,
        deposit_pool_node_balance_wei=SATURN1_DP_NODE_WEI,
        legacy_deposit_pool_excess_balance_wei=SATURN1_DP_BAL_WEI,
    )
    alt_el_rep = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_rep,
        current_el_snapshot=alt_el_snap,
        optional_unlock_watcher=cl_rep,
        burnable_collateral_audit=alt_audit,
    )
    with pytest.raises(ValueError, match="conflicting burnable_collateral_audit"):
        joint.build_saturn_joint_watch_report(cl_rep, alt_el_rep, prior_joint_watch_report=report)


def test_cli_live_7_call_rocket_storage_chained_onto_legacy_tick1_and_real_burnable_surge(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Live 7-call RocketStorage Tick 2 chains onto legacy 6-call Tick 1, then Tick 3 real surge."""
    _, exit_path, cal_t0_path, vals, mp_bals, clock = _setup_live_baseline_files(
        tmp_path, tag="live7"
    )
    assert joint.LIVE_JOINT_ROCKET_STORAGE_EXPECTED_EL_REQUESTS == 3
    assert joint.LIVE_JOINT_ROCKET_STORAGE_EXPECTED_TOTAL_REQUESTS == 7

    # Tick 1: Legacy 6-call (4 Beacon + 2 EL, no burnable_collateral_audit).
    ev1 = tmp_path.joinpath("ev_t1")
    out1 = tmp_path.joinpath("joint_t1_legacy.json")
    rc1 = joint_cli.main(
        [
            "--live-joint",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--evidence-dir",
            str(ev1),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("b_t1.sqlite3")),
            "--el-ledger-path",
            str(tmp_path.joinpath("e_t1.sqlite3")),
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out1),
        ],
        beacon_http_request=_make_mock_beacon_http(vals, head_slot=HEAD_SLOT_T1),
        el_http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 100,
            block_hash=_hash32("live7-blk-100"),
            parent_hash=_hash32("live7-parent-100"),
            block_timestamp=BASE_TS + 1_200,
            base_fee_wei=BASE_FEE,
            deposit_pool_balance_wei=16 * ETH,
            reth_exchange_rate_wad=BASE_RATE_WAD + 10**12,
            megapool_balances_wei=mp_bals,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc1 == 0
    _ = capsys.readouterr()
    t1_doc = joint.strict_json_loads(out1.read_bytes())
    assert isinstance(t1_doc, dict)
    assert set(t1_doc.keys()) == joint._REPORT_KEYS
    assert "burnable_collateral_audit" not in t1_doc

    # Tick 2: Opt-in 7-call (4 Beacon + 3 EL) RocketStorage chained onto legacy Tick 1!
    # Queue-locked surge trap: 24.336 ETH DepositPool, 0 excess, 1 wei immediately burnable.
    b_calls_t2: list[dict[str, Any]] = []
    el_calls_t2: list[dict[str, Any]] = []
    b_ledger_t2 = tmp_path.joinpath("b_t2.sqlite3")
    e_ledger_t2 = tmp_path.joinpath("e_t2.sqlite3")
    ev2 = tmp_path.joinpath("ev_t2")
    out2 = tmp_path.joinpath("joint_t2_rs.json")
    out2_md = tmp_path.joinpath("joint_t2_rs.md")
    rc2 = joint_cli.main(
        [
            "--live-joint",
            "--resolve-rocket-storage",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--prior-joint-watch-json",
            str(out1),
            "--prior-el-watch-json",
            str(ev1.joinpath("el_watch.json")),
            "--evidence-dir",
            str(ev2),
            "--beacon-ledger-path",
            str(b_ledger_t2),
            "--el-ledger-path",
            str(e_ledger_t2),
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out2),
            "--output-md",
            str(out2_md),
        ],
        beacon_http_request=_make_mock_beacon_http(
            vals, head_slot=HEAD_SLOT_T2, call_log=b_calls_t2
        ),
        el_http_post=_make_mock_rocket_storage_el_http(
            block_number=BASE_BLOCK + 350,
            block_hash=_hash32("live7-blk-350"),
            parent_hash=_hash32("live7-parent-350"),
            block_timestamp=BASE_TS + 4_200,
            base_fee_wei=BASE_FEE + 5_000_000,
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            deposit_pool_balance_wei=SATURN1_DP_BAL_WEI,
            deposit_pool_excess_balance_wei=0,
            deposit_pool_node_balance_wei=SATURN1_DP_NODE_WEI,
            reth_contract_eth_balance_wei=SATURN1_RETH_ETH_WEI,
            reth_total_collateral_wei=SATURN1_RETH_ETH_WEI,
            reth_exchange_rate_wad=SATURN1_RATE_WAD,
            legacy_deposit_pool_excess_balance_wei=SATURN1_DP_BAL_WEI,
            megapool_balances_wei=mp_bals,
            call_log=el_calls_t2,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc2 == 0
    assert len(b_calls_t2) == 4
    assert len(el_calls_t2) == 3
    assert el_calls_t2[0]["method"] == "eth_getBlockByNumber"
    assert el_calls_t2[1]["method"] == "eth_call"
    assert el_calls_t2[1]["params"][0]["to"] == el_watch.ROCKET_STORAGE_ADDRESS
    assert el_calls_t2[2]["method"] == "eth_call"
    assert el_calls_t2[2]["params"][0]["to"] == el_watch.MULTICALL3_ADDRESS

    el_policy = BudgetPolicy(
        source=el_cli.SOURCE_ALIAS,
        max_requests=joint_cli.DEFAULT_MAX_EL_REQUESTS,
        min_interval_ms=joint_cli.DEFAULT_MIN_INTERVAL_MS,
    )
    with RpcBudget(e_ledger_t2, (el_policy,), read_only=True) as budget:
        assert budget.counts()[el_cli.SOURCE_ALIAS] == 3

    stdout_t2 = joint.strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(stdout_t2, dict)
    assert stdout_t2["sequence_index"] == 2
    assert stdout_t2["beacon_requests_used"] == 4
    assert stdout_t2["el_requests_used"] == 3
    assert stdout_t2["total_requests_used"] == 7
    assert stdout_t2["rpc_cost_usd_micros"] == 0
    assert stdout_t2["resolved_deposit_pool_address"] == SATURN1_RESOLVED_DP
    assert stdout_t2["immediately_burnable_eth_wei"] == "1"
    assert stdout_t2["deposit_pool_surge_is_queue_locked"] is True
    assert stdout_t2["immediate_burnable_surge_detected"] is False
    assert stdout_t2["legacy_stale_address_phantom_detected"] is True

    t2_doc = joint.strict_json_loads(out2.read_bytes())
    assert isinstance(t2_doc, dict)
    assert set(t2_doc.keys()) == joint._REPORT_KEYS_WITH_AUDIT
    assert joint.verify_saturn_joint_watch_report(t2_doc)
    assert t2_doc["sequence_index"] == 2
    assert t2_doc["prior_joint"]["report_sha256"] == t1_doc["report_sha256"]
    assert t2_doc["provenance"]["beacon_requests_used"] == 4
    assert t2_doc["provenance"]["el_requests_used"] == 3
    assert t2_doc["provenance"]["total_requests_used"] == 7
    assert len(t2_doc["rolling_history"]) == 2
    t2_audit = t2_doc["burnable_collateral_audit"]
    assert t2_audit["resolved_deposit_pool_address"] == SATURN1_RESOLVED_DP
    assert t2_audit["deposit_pool_upgraded_from_legacy"] is True
    assert t2_audit["deposit_pool_balance_wei"] == str(SATURN1_DP_BAL_WEI)
    assert t2_audit["deposit_pool_excess_balance_wei"] == "0"
    assert t2_audit["queue_locked_deposit_pool_wei"] == str(SATURN1_DP_BAL_WEI)
    assert t2_audit["immediately_burnable_eth_wei"] == "1"
    assert t2_audit["conservation_verified"] is True
    assert t2_audit["deposit_pool_surge_is_queue_locked"] is True
    assert t2_audit["immediate_burnable_surge_detected"] is False
    assert t2_audit["legacy_stale_address_phantom_detected"] is True
    assert "## Burnable Collateral & Queue-Lock Audit (RocketStorage)" in out2_md.read_text(
        encoding="utf-8"
    )

    cl2_doc = joint.strict_json_loads(ev2.joinpath("cl_watcher.json").read_bytes())
    el2_doc = joint.strict_json_loads(ev2.joinpath("el_watch.json").read_bytes())
    assert isinstance(cl2_doc, dict)
    assert isinstance(el2_doc, dict)
    assert joint.verify_saturn_joint_watch_against_inputs(
        t2_doc, cl2_doc, el2_doc, prior_joint_watch_report=t1_doc
    )

    # Tick 3: Real burnable surge chained onto Tick 2 (10 ETH excess + 1 ETH rETH direct = 11 ETH).
    ev3 = tmp_path.joinpath("ev_t3")
    out3 = tmp_path.joinpath("joint_t3_real_surge.json")
    rc3 = joint_cli.main(
        [
            "--live-joint",
            "--resolve-rocket-storage",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--prior-joint-watch-json",
            str(out2),
            "--prior-el-watch-json",
            str(ev2.joinpath("el_watch.json")),
            "--evidence-dir",
            str(ev3),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("b_t3.sqlite3")),
            "--el-ledger-path",
            str(tmp_path.joinpath("e_t3.sqlite3")),
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out3),
        ],
        beacon_http_request=_make_mock_beacon_http(vals, head_slot=HEAD_SLOT_T3),
        el_http_post=_make_mock_rocket_storage_el_http(
            block_number=BASE_BLOCK + 600,
            block_hash=_hash32("live7-blk-600"),
            parent_hash=_hash32("live7-parent-600"),
            block_timestamp=BASE_TS + 7_200,
            base_fee_wei=BASE_FEE + 10_000_000,
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            deposit_pool_balance_wei=12 * ETH,
            deposit_pool_excess_balance_wei=10 * ETH,
            deposit_pool_node_balance_wei=2 * ETH,
            reth_contract_eth_balance_wei=1 * ETH,
            reth_total_collateral_wei=11 * ETH,
            reth_exchange_rate_wad=SATURN1_RATE_WAD + 10**12,
            legacy_deposit_pool_excess_balance_wei=None,
            megapool_balances_wei=mp_bals,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc3 == 0
    stdout_t3 = joint.strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(stdout_t3, dict)
    assert stdout_t3["sequence_index"] == 3
    assert stdout_t3["el_requests_used"] == 3
    assert stdout_t3["total_requests_used"] == 7
    assert stdout_t3["immediately_burnable_eth_wei"] == str(11 * ETH)
    assert stdout_t3["deposit_pool_surge_is_queue_locked"] is False
    assert stdout_t3["immediate_burnable_surge_detected"] is True
    assert stdout_t3["legacy_stale_address_phantom_detected"] is False

    t3_doc = joint.strict_json_loads(out3.read_bytes())
    assert isinstance(t3_doc, dict)
    assert joint.verify_saturn_joint_watch_report(t3_doc)
    assert len(t3_doc["rolling_history"]) == 3
    t3_audit = t3_doc["burnable_collateral_audit"]
    assert t3_audit["immediately_burnable_eth_wei"] == str(11 * ETH)
    assert t3_audit["queue_locked_deposit_pool_wei"] == str(2 * ETH)
    assert t3_audit["deposit_pool_surge_is_queue_locked"] is False
    assert t3_audit["immediate_burnable_surge_detected"] is True
    assert t3_audit["legacy_deposit_pool_excess_balance_wei"] is None
    assert t3_audit["legacy_excess_phantom_wei"] is None
    assert t3_audit["legacy_stale_address_phantom_detected"] is False


def test_cli_resolve_rocket_storage_offline_refusal_and_el_budget_preflight_2_remaining(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reject --resolve-rocket-storage offline & fail-fast when EL ledger has only 2 calls left."""
    # Case 1: Offline mode refuses --resolve-rocket-storage with exit code 2.
    _, _, cl_rep, el_rep, _ = _build_cl_el_pair(tmp_path, tag="rs_offline_refusal")
    cl_path = tmp_path.joinpath("ref_cl.json")
    el_path = tmp_path.joinpath("ref_el.json")
    out_bad_offline = tmp_path.joinpath("bad_offline_rs.json")
    cl_path.write_bytes(canonical_json(cl_rep) + b"\n")
    el_path.write_bytes(canonical_json(el_rep) + b"\n")

    rc_off = joint_cli.main(
        [
            "--cl-watcher-json",
            str(cl_path),
            "--el-watch-json",
            str(el_path),
            "--resolve-rocket-storage",
            "--output-json",
            str(out_bad_offline),
        ]
    )
    assert rc_off == 2
    assert not out_bad_offline.exists()
    assert "--resolve-rocket-storage" in capsys.readouterr().err

    # Setup live baseline for EL budget preflight checks.
    _, exit_path, cal_t0_path, vals, mp_bals, clock = _setup_live_baseline_files(
        tmp_path, tag="rs_preflight"
    )

    # Case 2: Existing EL ledger with max_requests=4 and 2 already spent (only 2 remaining < 3!).
    el_ledger_2rem = tmp_path.joinpath("el_2remaining.sqlite3")
    el_policy = BudgetPolicy(
        source=el_cli.SOURCE_ALIAS,
        max_requests=4,
        min_interval_ms=joint_cli.DEFAULT_MIN_INTERVAL_MS,
    )
    with RpcBudget(el_ledger_2rem, (el_policy,)) as budget:
        assert budget.reserve_now(el_cli.SOURCE_ALIAS, clock=clock) == 0
        clock.sleep(joint_cli.DEFAULT_MIN_INTERVAL_MS)
        assert budget.reserve_now(el_cli.SOURCE_ALIAS, clock=clock) == 0

    beacon_calls_2rem: list[dict[str, Any]] = []
    el_calls_2rem: list[dict[str, Any]] = []
    out_2rem = tmp_path.joinpath("out_2rem.json")
    rc_2rem = joint_cli.main(
        [
            "--live-joint",
            "--resolve-rocket-storage",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_2rem")),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("b_2rem.sqlite3")),
            "--el-ledger-path",
            str(el_ledger_2rem),
            "--max-el-requests",
            "4",
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out_2rem),
        ],
        beacon_http_request=_make_mock_beacon_http(
            vals, head_slot=HEAD_SLOT_T1, call_log=beacon_calls_2rem
        ),
        el_http_post=_make_mock_rocket_storage_el_http(
            block_number=BASE_BLOCK + 100,
            block_hash=_hash32("rs-2rem-blk"),
            parent_hash=_hash32("rs-2rem-parent"),
            block_timestamp=BASE_TS + 1_200,
            base_fee_wei=BASE_FEE,
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            deposit_pool_balance_wei=SATURN1_DP_BAL_WEI,
            deposit_pool_excess_balance_wei=0,
            deposit_pool_node_balance_wei=SATURN1_DP_NODE_WEI,
            reth_contract_eth_balance_wei=SATURN1_RETH_ETH_WEI,
            reth_total_collateral_wei=SATURN1_RETH_ETH_WEI,
            reth_exchange_rate_wad=SATURN1_RATE_WAD,
            legacy_deposit_pool_excess_balance_wei=SATURN1_DP_BAL_WEI,
            megapool_balances_wei=mp_bals,
            call_log=el_calls_2rem,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_2rem == 1
    assert len(beacon_calls_2rem) == 0
    assert len(el_calls_2rem) == 0
    assert not out_2rem.exists()
    err_2rem = capsys.readouterr().err
    assert "preflight_el_budget" in err_2rem
    assert "(2)" in err_2rem
    assert "(3)" in err_2rem

    # Case 3: --max-el-requests 2 with --resolve-rocket-storage fails preflight before any I/O.
    beacon_calls_cap2: list[dict[str, Any]] = []
    out_cap2 = tmp_path.joinpath("out_cap2.json")
    rc_cap2 = joint_cli.main(
        [
            "--live-joint",
            "--resolve-rocket-storage",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_cap2")),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("b_cap2.sqlite3")),
            "--el-ledger-path",
            str(tmp_path.joinpath("e_cap2.sqlite3")),
            "--max-el-requests",
            "2",
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out_cap2),
        ],
        beacon_http_request=_make_mock_beacon_http(
            vals, head_slot=HEAD_SLOT_T1, call_log=beacon_calls_cap2
        ),
        el_http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 100,
            block_hash=_hash32("rs-cap2-blk"),
            parent_hash=_hash32("rs-cap2-parent"),
            block_timestamp=BASE_TS + 1_200,
            base_fee_wei=BASE_FEE,
            deposit_pool_balance_wei=ETH,
            reth_exchange_rate_wad=BASE_RATE_WAD,
            megapool_balances_wei=mp_bals,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_cap2 == 1
    assert len(beacon_calls_cap2) == 0
    assert not out_cap2.exists()
    assert "preflight_el_budget" in capsys.readouterr().err

    # Case 4: Same 2-remaining EL ledger SUCCEEDS in legacy 6-call mode (only needs 2 EL calls).
    out_legacy_ok = tmp_path.joinpath("out_legacy_2rem_ok.json")
    rc_ok = joint_cli.main(
        [
            "--live-joint",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--evidence-dir",
            str(tmp_path.joinpath("ev_legacy_2rem_ok")),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("b_legacy_2rem_ok.sqlite3")),
            "--el-ledger-path",
            str(el_ledger_2rem),
            "--max-el-requests",
            "4",
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out_legacy_ok),
        ],
        beacon_http_request=_make_mock_beacon_http(vals, head_slot=HEAD_SLOT_T1),
        el_http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 100,
            block_hash=_hash32("rs-2rem-ok-blk"),
            parent_hash=_hash32("rs-2rem-ok-parent"),
            block_timestamp=BASE_TS + 1_200,
            base_fee_wei=BASE_FEE,
            deposit_pool_balance_wei=ETH,
            reth_exchange_rate_wad=BASE_RATE_WAD,
            megapool_balances_wei=mp_bals,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_ok == 0
    assert out_legacy_ok.is_file()


def _build_rich_verified_live_rocket_storage_report(tmp_path: Path) -> dict[str, Any]:
    """Build a verified tick-2 live 7-call RocketStorage joint watch report for tamper testing."""
    _, exit_path, cal_t0_path, vals, mp_bals, clock = _setup_live_baseline_files(
        tmp_path, tag="rich_rs"
    )
    out1 = tmp_path.joinpath("rich_rs_t1.json")
    ev1 = tmp_path.joinpath("rich_rs_ev1")
    args1 = joint_cli.build_arg_parser().parse_args(
        [
            "--live-joint",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--evidence-dir",
            str(ev1),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("rich_rs_b1.sqlite3")),
            "--el-ledger-path",
            str(tmp_path.joinpath("rich_rs_e1.sqlite3")),
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out1),
        ]
    )
    joint_cli.execute_cli(
        args1,
        beacon_http_request=_make_mock_beacon_http(vals, head_slot=HEAD_SLOT_T1),
        el_http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 100,
            block_hash=_hash32("rich-rs-blk-100"),
            parent_hash=_hash32("rich-rs-parent-100"),
            block_timestamp=BASE_TS + 1_200,
            base_fee_wei=BASE_FEE,
            deposit_pool_balance_wei=2 * ETH,
            reth_exchange_rate_wad=BASE_RATE_WAD + 10**12,
            megapool_balances_wei=mp_bals,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )

    out2 = tmp_path.joinpath("rich_rs_t2.json")
    ev2 = tmp_path.joinpath("rich_rs_ev2")
    args2 = joint_cli.build_arg_parser().parse_args(
        [
            "--live-joint",
            "--resolve-rocket-storage",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--baseline-calendar-json",
            str(cal_t0_path),
            "--prior-joint-watch-json",
            str(out1),
            "--prior-el-watch-json",
            str(ev1.joinpath("el_watch.json")),
            "--evidence-dir",
            str(ev2),
            "--beacon-ledger-path",
            str(tmp_path.joinpath("rich_rs_b2.sqlite3")),
            "--el-ledger-path",
            str(tmp_path.joinpath("rich_rs_e2.sqlite3")),
            "--validator-batch-size",
            "2",
            "--output-json",
            str(out2),
        ]
    )
    report = joint_cli.execute_cli(
        args2,
        beacon_http_request=_make_mock_beacon_http(vals, head_slot=HEAD_SLOT_T2),
        el_http_post=_make_mock_rocket_storage_el_http(
            block_number=BASE_BLOCK + 350,
            block_hash=_hash32("rich-rs-blk-350"),
            parent_hash=_hash32("rich-rs-parent-350"),
            block_timestamp=BASE_TS + 4_200,
            base_fee_wei=BASE_FEE + 5_000_000,
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            deposit_pool_balance_wei=SATURN1_DP_BAL_WEI,
            deposit_pool_excess_balance_wei=0,
            deposit_pool_node_balance_wei=SATURN1_DP_NODE_WEI,
            reth_contract_eth_balance_wei=SATURN1_RETH_ETH_WEI,
            reth_total_collateral_wei=SATURN1_RETH_ETH_WEI,
            reth_exchange_rate_wad=SATURN1_RATE_WAD,
            legacy_deposit_pool_excess_balance_wei=SATURN1_DP_BAL_WEI,
            megapool_balances_wei=mp_bals,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert joint.verify_saturn_joint_watch_report(report)
    return report


def _rebind_and_reseal_audit_report(report: dict[str, Any]) -> dict[str, Any]:
    prov = report["provenance"]
    audit = report.get("burnable_collateral_audit")
    prov["joint_binding_sha256"] = joint.compute_joint_binding_sha256(
        chain_id=int(prov["chain_id"]),
        baseline_exit_unlocks_sha256=str(prov["baseline_exit_unlocks_sha256"]),
        cl_watcher_sha256=str(prov["cl_watcher_sha256"]),
        el_watch_sha256=str(prov["el_watch_sha256"]),
        prior_joint_watch_sha256=prov["prior_joint_watch_sha256"],
        sequence_index=int(report["sequence_index"]),
        burnable_collateral_audit=audit if isinstance(audit, dict) else None,
    )
    return joint.seal_saturn_joint_watch_report(report)


def _burnable_audit_tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], None], str]]:
    """Return >=20 fail-closed tamper cases on burnable_collateral_audit inside joint watch."""

    def _mut_none(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"] = None

    def _mut_missing_key(r: dict[str, Any]) -> None:
        del r["burnable_collateral_audit"]["conservation_verified"]

    def _mut_extra_key(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["unexpected_key"] = "1"

    def _mut_wrong_rocket_storage(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["rocket_storage_address"] = _addr(0x1111)

    def _mut_wrong_key_bytes32(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["rocket_deposit_pool_key_bytes32"] = "0x" + "11" * 32

    def _mut_zero_resolved_addr(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["resolved_deposit_pool_address"] = cal.ZERO_ADDRESS

    def _mut_uppercase_resolved_addr(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["resolved_deposit_pool_address"] = (
            "0x" + SATURN1_RESOLVED_DP[2:].upper()
        )

    def _mut_wrong_legacy_dp_addr(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["legacy_deposit_pool_address"] = _addr(0x2222)

    def _mut_upgraded_flag_flipped(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["deposit_pool_upgraded_from_legacy"] = False

    def _mut_wrong_reth_addr(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["reth_token_address"] = _addr(0x3333)

    def _mut_dp_balance_mismatch_vs_el_snapshot(r: dict[str, Any]) -> None:
        bumped = str(SATURN1_DP_BAL_WEI + 1)
        r["burnable_collateral_audit"]["deposit_pool_balance_wei"] = bumped
        r["burnable_collateral_audit"]["queue_locked_deposit_pool_wei"] = bumped

    def _mut_excess_exceeds_balance(r: dict[str, Any]) -> None:
        too_big = str(SATURN1_DP_BAL_WEI + 1)
        r["burnable_collateral_audit"]["deposit_pool_excess_balance_wei"] = too_big
        r["burnable_collateral_audit"]["queue_locked_deposit_pool_wei"] = "0"

    def _mut_queue_locked_conservation_break(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["queue_locked_deposit_pool_wei"] = str(
            SATURN1_DP_BAL_WEI - 1
        )

    def _mut_total_collateral_conservation_break(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["reth_total_collateral_wei"] = "2"
        r["burnable_collateral_audit"]["immediately_burnable_eth_wei"] = "2"

    def _mut_imm_burnable_mismatch(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["immediately_burnable_eth_wei"] = "0"

    def _mut_conservation_verified_false(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["conservation_verified"] = False

    def _mut_queue_locked_surge_flag_flipped(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["deposit_pool_surge_is_queue_locked"] = False

    def _mut_imm_burnable_surge_flag_flipped(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["immediate_burnable_surge_detected"] = True

    def _mut_legacy_phantom_wei_wrong(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["legacy_excess_phantom_wei"] = str(SATURN1_DP_BAL_WEI - 1)

    def _mut_legacy_stale_flag_flipped(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["legacy_stale_address_phantom_detected"] = False

    def _mut_legacy_null_pairing_broken(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["legacy_deposit_pool_excess_balance_wei"] = None

    def _mut_uint256_overflow_node_balance(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["deposit_pool_node_balance_wei"] = str(1 << 256)

    def _mut_float_injection(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["reth_total_collateral_wei"] = 1.0

    def _mut_joint_binding_omits_audit(r: dict[str, Any]) -> None:
        prov = r["provenance"]
        prov["joint_binding_sha256"] = joint.compute_joint_binding_sha256(
            chain_id=int(prov["chain_id"]),
            baseline_exit_unlocks_sha256=str(prov["baseline_exit_unlocks_sha256"]),
            cl_watcher_sha256=str(prov["cl_watcher_sha256"]),
            el_watch_sha256=str(prov["el_watch_sha256"]),
            prior_joint_watch_sha256=prov["prior_joint_watch_sha256"],
            sequence_index=int(r["sequence_index"]),
        )

    def _mut_strip_audit_keep_audit_binding(r: dict[str, Any]) -> None:
        del r["burnable_collateral_audit"]

    def _mut_live_el_requests_downgraded_to_2(r: dict[str, Any]) -> None:
        r["provenance"]["el_requests_used"] = 2
        r["provenance"]["total_requests_used"] = 6
        r["el_snapshot"]["source_el_requests_used"] = 2

    def _mut_nested_authority_in_audit(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["execution_eligible"] = True

    # mode: "rebind_reseal" | "reseal_only" | "raw"
    return [
        ("audit_is_none", _mut_none, "reseal_only"),
        ("audit_missing_key", _mut_missing_key, "rebind_reseal"),
        ("audit_extra_key", _mut_extra_key, "rebind_reseal"),
        ("audit_wrong_rocket_storage_addr", _mut_wrong_rocket_storage, "rebind_reseal"),
        ("audit_wrong_deposit_pool_key", _mut_wrong_key_bytes32, "rebind_reseal"),
        ("audit_zero_resolved_dp_addr", _mut_zero_resolved_addr, "rebind_reseal"),
        ("audit_uppercase_resolved_dp_addr", _mut_uppercase_resolved_addr, "rebind_reseal"),
        ("audit_wrong_legacy_dp_addr", _mut_wrong_legacy_dp_addr, "rebind_reseal"),
        ("audit_upgraded_flag_flipped", _mut_upgraded_flag_flipped, "rebind_reseal"),
        ("audit_wrong_reth_addr", _mut_wrong_reth_addr, "rebind_reseal"),
        (
            "audit_dp_balance_mismatch_vs_el_snapshot",
            _mut_dp_balance_mismatch_vs_el_snapshot,
            "rebind_reseal",
        ),
        ("audit_excess_exceeds_balance", _mut_excess_exceeds_balance, "rebind_reseal"),
        (
            "audit_queue_locked_conservation_break",
            _mut_queue_locked_conservation_break,
            "rebind_reseal",
        ),
        (
            "audit_total_collateral_conservation_break",
            _mut_total_collateral_conservation_break,
            "rebind_reseal",
        ),
        ("audit_immediately_burnable_mismatch", _mut_imm_burnable_mismatch, "rebind_reseal"),
        ("audit_conservation_verified_false", _mut_conservation_verified_false, "rebind_reseal"),
        (
            "audit_queue_locked_surge_flag_flipped",
            _mut_queue_locked_surge_flag_flipped,
            "rebind_reseal",
        ),
        (
            "audit_imm_burnable_surge_flag_flipped",
            _mut_imm_burnable_surge_flag_flipped,
            "rebind_reseal",
        ),
        ("audit_legacy_phantom_wei_wrong", _mut_legacy_phantom_wei_wrong, "rebind_reseal"),
        ("audit_legacy_stale_flag_flipped", _mut_legacy_stale_flag_flipped, "rebind_reseal"),
        ("audit_legacy_null_pairing_broken", _mut_legacy_null_pairing_broken, "rebind_reseal"),
        (
            "audit_uint256_overflow_node_balance",
            _mut_uint256_overflow_node_balance,
            "rebind_reseal",
        ),
        ("audit_float_injection", _mut_float_injection, "raw"),
        ("audit_joint_binding_omits_audit", _mut_joint_binding_omits_audit, "reseal_only"),
        ("audit_stripped_keep_audit_binding", _mut_strip_audit_keep_audit_binding, "reseal_only"),
        (
            "audit_live_el_requests_downgraded_to_2",
            _mut_live_el_requests_downgraded_to_2,
            "rebind_reseal",
        ),
        ("audit_nested_authority_unlocked", _mut_nested_authority_in_audit, "rebind_reseal"),
    ]


@pytest.mark.parametrize(
    ("case_name", "mutator", "seal_mode"),
    _burnable_audit_tamper_cases(),
    ids=[case[0] for case in _burnable_audit_tamper_cases()],
)
def test_burnable_collateral_audit_tamper_matrix_fail_closed(
    tmp_path: Path,
    case_name: str,
    mutator: Callable[[dict[str, Any]], None],
    seal_mode: str,
) -> None:
    report = _build_rich_verified_live_rocket_storage_report(tmp_path)
    mutated = copy.deepcopy(report)
    mutator(mutated)
    if seal_mode == "rebind_reseal":
        mutated = _rebind_and_reseal_audit_report(mutated)
    elif seal_mode == "reseal_only":
        mutated = joint.seal_saturn_joint_watch_report(mutated)
    assert joint.verify_saturn_joint_watch_report(mutated) is False, (
        f"burnable_collateral_audit tamper case {case_name!r} unexpectedly passed verification"
    )
    with pytest.raises(ValueError, match="unverified"):
        joint.render_saturn_joint_watch_markdown(mutated)


def test_burnable_audit_tamper_matrix_has_at_least_20_cases() -> None:
    assert len(_burnable_audit_tamper_cases()) >= 20
