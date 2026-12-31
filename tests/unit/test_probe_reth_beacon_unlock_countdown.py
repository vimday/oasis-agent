"""Unit tests for the bounded read-only Beacon Chain validator exit-epoch countdown probe."""

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from eth_hash.auto import keccak

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import probe_reth_beacon_unlock_countdown as bprobe
from scripts import probe_reth_saturn_exit_unlocks as exit_probe

ETH = 10**18
GWEI = 10**9

GENESIS_TIME = bprobe.MAINNET_GENESIS_TIME
GENESIS_ROOT = bprobe.MAINNET_GENESIS_VALIDATORS_ROOT
HEAD_EPOCH = 410_000
HEAD_SLOT = HEAD_EPOCH * 32 + 12  # 12 slots into epoch 410_000
HEAD_ROOT = "0x" + "ab" * 32
HEAD_TIMESTAMP_S = GENESIS_TIME + HEAD_SLOT * 12


def _addr(n: int) -> str:
    return f"0x{n:040x}"


def _pubkey(seed: int) -> str:
    raw = keccak(f"beacon-pk-{seed}".encode()) + keccak(f"beacon-pk-tail-{seed}".encode())[:16]
    return "0x" + raw.hex()


def _cred_01(mp_addr: str) -> str:
    return f"0x01{'0' * 22}{mp_addr[2:]}"


def _cred_02(mp_addr: str) -> str:
    return f"0x02{'0' * 22}{mp_addr[2:]}"


class _FakeClock:
    def __init__(self, start_ms: int = 1_795_500_000_000) -> None:
        self.now_ms = start_ms
        self.sleeps: list[int] = []

    def __call__(self) -> int:
        return self.now_ms

    def sleep(self, wait_ms: int) -> None:
        self.sleeps.append(wait_ms)
        self.now_ms += wait_ms


def _make_exit_unlocks_report(
    megapool_rows: list[dict[str, Any]],
    *,
    max_pubkeys_per_megapool: int = 64,
) -> dict[str, Any]:
    """Build a real self-verified Wave 49 oasis.reth-saturn-exit-unlock-probe.v1 report."""
    mp_gas = exit_probe.DEFAULT_MEGAPOOL_GAS_COST
    blk = 26_748_500
    blk_hash = "0x" + "55" * 32
    evidence = [
        {
            "id": i,
            "stage": "probe",
            "method": "eth_call" if i >= 3 else "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(f"ex-req-{i}".encode()),
            "response_sha256": sha256_hex(f"ex-resp-{i}".encode()),
        }
        for i in range(1, 5)
    ]

    watched_rows: list[dict[str, Any]] = []
    for spec in megapool_rows:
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
                "block_number": blk,
                "block_hash": blk_hash,
                "block_timestamp": 1_795_450_000,
                "base_fee_per_gas_wei": "100000000",
                "baseline_scan_schema": None,
                "baseline_scan_sha256": None,
                "baseline_block_number": None,
                "baseline_block_hash": None,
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
    return report


@dataclass
class _MockBeaconServer:
    validators_by_pubkey: dict[str, dict[str, Any]]
    genesis_time: str = str(GENESIS_TIME)
    genesis_root: str = GENESIS_ROOT
    head_slot: str = str(HEAD_SLOT)
    head_root: str = HEAD_ROOT
    head_canonical: bool = True
    validators_finalized: bool = True
    execution_optimistic: bool = False
    extra_unrequested_item: dict[str, Any] | None = None
    duplicate_first_item: bool = False
    fail_on_call: int | None = None
    fail_status: int = 429
    fail_body: bytes = b'{"code":429,"message":"rate limited"}'
    raise_exc_on_call: int | None = None
    raw_override_on_call: dict[int, bytes] = field(default_factory=dict)
    calls: list[tuple[str, str, bytes | None]] = field(default_factory=list)

    def __call__(self, method: str, url: str, body: bytes | None) -> tuple[int, bytes]:
        self.calls.append((method, url, body))
        idx = len(self.calls)
        if self.raise_exc_on_call == idx:
            raise httpx.ConnectError("mock transport drop")
        if self.fail_on_call == idx:
            return self.fail_status, self.fail_body
        if idx in self.raw_override_on_call:
            return 200, self.raw_override_on_call[idx]

        if method == "GET" and url.endswith("/eth/v1/beacon/genesis"):
            payload: dict[str, Any] = {
                "data": {
                    "genesis_time": self.genesis_time,
                    "genesis_validators_root": self.genesis_root,
                    "genesis_fork_version": "0x00000000",
                }
            }
            return 200, canonical_json(payload)

        if method == "GET" and url.endswith("/eth/v1/beacon/headers/head"):
            payload = {
                "execution_optimistic": self.execution_optimistic,
                "finalized": False,
                "data": {
                    "root": self.head_root,
                    "canonical": self.head_canonical,
                    "header": {
                        "message": {
                            "slot": self.head_slot,
                            "proposer_index": "12345",
                            "parent_root": "0x" + "11" * 32,
                            "state_root": "0x" + "22" * 32,
                            "body_root": "0x" + "33" * 32,
                        },
                        "signature": "0x" + "99" * 96,
                    },
                },
            }
            return 200, canonical_json(payload)

        if method == "POST" and (
            url.endswith("/eth/v1/beacon/states/finalized/validators")
            or url.endswith("/eth/v1/beacon/states/head/validators")
        ):
            assert body is not None
            req = json.loads(body.decode("utf-8"))
            ids = req["ids"]
            items = [
                copy.deepcopy(self.validators_by_pubkey[pk])
                for pk in ids
                if pk in self.validators_by_pubkey
            ]
            if self.duplicate_first_item and items:
                items.append(copy.deepcopy(items[0]))
            if self.extra_unrequested_item is not None:
                items.append(copy.deepcopy(self.extra_unrequested_item))
            payload = {
                "execution_optimistic": self.execution_optimistic,
                "finalized": self.validators_finalized if "finalized" in url else False,
                "data": items,
            }
            return 200, canonical_json(payload)

        return 404, b'{"code":404,"message":"not found"}'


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
    effective_balance_gwei: int = 32 * GWEI,
    slashed: bool = False,
) -> dict[str, Any]:
    if exit_epoch is not None:
        ex_ep = exit_epoch
    elif withdrawable_epoch != bprobe.FAR_FUTURE_EPOCH:
        ex_ep = withdrawable_epoch - 256
    else:
        ex_ep = bprobe.FAR_FUTURE_EPOCH
    return {
        "index": str(index),
        "balance": str(balance_gwei),
        "status": status,
        "validator": {
            "pubkey": pubkey,
            "withdrawal_credentials": withdrawal_credentials,
            "effective_balance": str(effective_balance_gwei),
            "slashed": slashed,
            "activation_eligibility_epoch": str(activation_epoch - 1),
            "activation_epoch": str(activation_epoch),
            "exit_epoch": str(ex_ep),
            "withdrawable_epoch": str(withdrawable_epoch),
        },
    }


def _build_full_scenario(tmp_path: Path) -> tuple[Path, _MockBeaconServer, dict[str, str]]:
    """Build 7 Megapools covering all 7 readiness states + 0x01 & 0x02 withdrawal credentials."""
    mp_ready = _addr(0x3001)
    mp_imminent = _addr(0x3002)
    mp_near = _addr(0x3003)
    mp_gt7d = _addr(0x3004)
    mp_slashed = _addr(0x3005)
    mp_far = _addr(0x3006)
    mp_already = _addr(0x3007)

    pk_ready_1 = _pubkey(1)
    pk_ready_2 = _pubkey(2)
    pk_imm = _pubkey(3)
    pk_near = _pubkey(4)
    pk_gt7d = _pubkey(5)
    pk_slashed = _pubkey(6)
    pk_far_1 = _pubkey(7)
    pk_far_2 = _pubkey(8)

    exit_report = _make_exit_unlocks_report(
        [
            {
                "address": mp_ready,
                "node_address": _addr(0x9001),
                "protocol_share_eth_wei": 6 * ETH,
                "distributable_balance_wei": 7 * ETH,
                "validator_count": 4,
                "exiting_validators": [
                    {
                        "validator_id": 0,
                        "pubkey_hex": pk_ready_1,
                        "exiting": True,
                        "locked": False,
                        "exit_balance": "0",
                        "withdrawable_epoch": "0",
                    },
                    {
                        "validator_id": 2,
                        "pubkey_hex": pk_ready_2,
                        "exiting": True,
                        "locked": False,
                        "exit_balance": "0",
                        "withdrawable_epoch": "0",
                    },
                ],
            },
            {
                "address": mp_imminent,
                "node_address": _addr(0x9002),
                "protocol_share_eth_wei": 5 * ETH,
                "distributable_balance_wei": 6 * ETH,
                "validator_count": 3,
                "exiting_validators": [
                    {
                        "validator_id": 1,
                        "pubkey_hex": pk_imm,
                        "exiting": True,
                        "locked": False,
                        "exit_balance": "0",
                        "withdrawable_epoch": "0",
                    },
                ],
            },
            {
                "address": mp_near,
                "node_address": _addr(0x9003),
                "protocol_share_eth_wei": 4 * ETH,
                "distributable_balance_wei": 5 * ETH,
                "validator_count": 2,
                "exiting_validators": [
                    {
                        "validator_id": 0,
                        "pubkey_hex": pk_near,
                        "exiting": True,
                        "locked": False,
                        "exit_balance": "0",
                        "withdrawable_epoch": "0",
                    },
                ],
            },
            {
                "address": mp_gt7d,
                "node_address": _addr(0x9004),
                "protocol_share_eth_wei": 3 * ETH,
                "distributable_balance_wei": 4 * ETH,
                "validator_count": 2,
                "exiting_validators": [
                    {
                        "validator_id": 0,
                        "pubkey_hex": pk_gt7d,
                        "exiting": True,
                        "locked": False,
                        "exit_balance": "0",
                        "withdrawable_epoch": "0",
                    },
                ],
            },
            {
                "address": mp_slashed,
                "node_address": _addr(0x9005),
                "protocol_share_eth_wei": 8 * ETH,
                "distributable_balance_wei": 9 * ETH,
                "validator_count": 2,
                "exiting_validators": [
                    {
                        "validator_id": 0,
                        "pubkey_hex": pk_slashed,
                        "exiting": True,
                        "locked": True,
                        "exit_balance": "0",
                        "withdrawable_epoch": "0",
                    },
                ],
            },
            {
                "address": mp_far,
                "node_address": _addr(0x9006),
                "protocol_share_eth_wei": 2 * ETH,
                "distributable_balance_wei": 3 * ETH,
                "validator_count": 3,
                "exiting_validators": [
                    {
                        "validator_id": 0,
                        "pubkey_hex": pk_far_1,
                        "exiting": True,
                        "locked": False,
                        "exit_balance": "0",
                        "withdrawable_epoch": "0",
                    },
                    {
                        "validator_id": 1,
                        "pubkey_hex": pk_far_2,
                        "exiting": True,
                        "locked": False,
                        "exit_balance": "0",
                        "withdrawable_epoch": "0",
                    },
                ],
            },
            {
                "address": mp_already,
                "node_address": _addr(0x9007),
                "protocol_share_eth_wei": 1 * ETH,
                "distributable_balance_wei": 2 * ETH,
                "validator_count": 2,
                "exiting_validators": [],
            },
        ]
    )
    exit_path = tmp_path / "exit_unlocks.json"
    exit_path.write_bytes(canonical_json(exit_report) + b"\n")

    server = _MockBeaconServer(
        validators_by_pubkey={
            # mp_ready: one 0x01 execution cred + one 0x02 Pectra compounding cred!
            pk_ready_1: _beacon_val(
                index=1001,
                pubkey=pk_ready_1,
                withdrawal_credentials=_cred_01(mp_ready),
                status="withdrawal_possible",
                withdrawable_epoch=HEAD_EPOCH - 5,
                balance_gwei=32 * GWEI,
            ),
            pk_ready_2: _beacon_val(
                index=1002,
                pubkey=pk_ready_2,
                withdrawal_credentials=_cred_02(mp_ready),
                status="exited_unslashed",
                withdrawable_epoch=HEAD_EPOCH,
                balance_gwei=64 * GWEI,
                effective_balance_gwei=64 * GWEI,
            ),
            # mp_imminent: +100 epochs = 38,400s - 144s = 38,256s <= 86,400s
            pk_imm: _beacon_val(
                index=1003,
                pubkey=pk_imm,
                withdrawal_credentials=_cred_02(mp_imminent),
                status="active_exiting",
                withdrawable_epoch=HEAD_EPOCH + 100,
                balance_gwei=32 * GWEI,
            ),
            # mp_near: +500 epochs = ~53.3h <= 7d
            pk_near: _beacon_val(
                index=1004,
                pubkey=pk_near,
                withdrawal_credentials=_cred_01(mp_near),
                status="active_exiting",
                withdrawable_epoch=HEAD_EPOCH + 500,
                balance_gwei=32 * GWEI,
            ),
            # mp_gt7d: +2000 epochs = ~8.89d > 7d, unslashed
            pk_gt7d: _beacon_val(
                index=1005,
                pubkey=pk_gt7d,
                withdrawal_credentials=_cred_01(mp_gt7d),
                status="active_exiting",
                withdrawable_epoch=HEAD_EPOCH + 2000,
                balance_gwei=32 * GWEI,
            ),
            # mp_slashed: +8192 epochs (~36d), slashed=True
            pk_slashed: _beacon_val(
                index=1006,
                pubkey=pk_slashed,
                withdrawal_credentials=_cred_02(mp_slashed),
                status="exited_slashed",
                withdrawable_epoch=HEAD_EPOCH + 8192,
                balance_gwei=31 * GWEI,
                slashed=True,
            ),
            # mp_far: one finite + one FAR_FUTURE_EPOCH -> bottleneck unknown_far_future
            pk_far_1: _beacon_val(
                index=1007,
                pubkey=pk_far_1,
                withdrawal_credentials=_cred_01(mp_far),
                status="active_exiting",
                withdrawable_epoch=HEAD_EPOCH + 50,
                balance_gwei=32 * GWEI,
            ),
            pk_far_2: _beacon_val(
                index=1008,
                pubkey=pk_far_2,
                withdrawal_credentials=_cred_02(mp_far),
                status="active_ongoing",
                withdrawable_epoch=bprobe.FAR_FUTURE_EPOCH,
                exit_epoch=bprobe.FAR_FUTURE_EPOCH,
                balance_gwei=32 * GWEI,
            ),
        }
    )
    addrs = {
        "ready": mp_ready,
        "imminent": mp_imminent,
        "near": mp_near,
        "gt7d": mp_gt7d,
        "slashed": mp_slashed,
        "far": mp_far,
        "already": mp_already,
    }
    return exit_path, server, addrs


def test_full_probe_all_readiness_classes_batching_and_markdown(tmp_path: Path) -> None:
    """Full end-to-end probe covers all 7 readiness states, 0x01 & 0x02 creds, batching, MD."""
    exit_path, server, addrs = _build_full_scenario(tmp_path)
    ledger_path = tmp_path / "beacon_ledger.sqlite3"
    clock = _FakeClock()

    # 8 pubkeys with batch_size=3 -> 2 + ceil(8/3) = 5 HTTP requests!
    report = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=ledger_path,
        beacon_url="https://ethereum-beacon-api.publicnode.com/secret-path-token",
        validator_batch_size=3,
        max_requests=10,
        min_interval_ms=250,
        http_request=server,
        clock=clock,
        sleep_ms=clock.sleep,
    )

    assert bprobe.verify_beacon_unlock_countdown_report(report)
    assert report["schema"] == bprobe.PROBE_SCHEMA
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False

    prov = report["provenance"]
    assert prov["chain_id"] == 1
    assert prov["beacon_url_redacted"] == "https://ethereum-beacon-api.publicnode.com/<redacted>"
    assert prov["state_id"] == "finalized"
    assert prov["genesis_time"] == GENESIS_TIME
    assert prov["genesis_validators_root"] == GENESIS_ROOT
    assert prov["head_slot"] == HEAD_SLOT
    assert prov["head_epoch"] == HEAD_EPOCH
    assert prov["head_timestamp_s"] == HEAD_TIMESTAMP_S
    assert prov["requests_used"] == 5
    assert prov["rpc_cost_usd_micros"] == 0
    assert prov["evidence_count"] == 5
    assert len(server.calls) == 5
    assert len(clock.sleeps) == 4
    assert all(w == 250 for w in clock.sleeps)

    # Original SQLite ledger reflects exact 5 reserved requests.
    policy = BudgetPolicy(bprobe.SOURCE_ALIAS, 10, 250)
    with RpcBudget(ledger_path, (policy,), read_only=True) as budget:
        assert budget.counts()[bprobe.SOURCE_ALIAS] == 5

    # Exact sort order: ready_now -> imminent_lt_24h -> near_lt_7d -> delayed_gt_7d ->
    # delayed_slashed -> rank 5 (far vs already by -protocol_share: far=2 ETH before already=1 ETH).
    ordered_addrs = [m["address"] for m in report["megapools"]]
    assert ordered_addrs == [
        addrs["ready"],
        addrs["imminent"],
        addrs["near"],
        addrs["gt7d"],
        addrs["slashed"],
        addrs["far"],
        addrs["already"],
    ]
    ordered_readiness = [m["unlock_readiness"] for m in report["megapools"]]
    assert ordered_readiness == [
        "ready_now",
        "imminent_lt_24h",
        "near_lt_7d",
        "delayed_gt_7d",
        "delayed_slashed",
        "unknown_far_future",
        "already_unlocked",
    ]

    # Check exact pure-integer countdown math on ready_now and imminent_lt_24h.
    mp0 = report["megapools"][0]
    assert mp0["all_exiting_pubkeys_resolved"] is True
    assert mp0["max_withdrawable_epoch"] == HEAD_EPOCH
    assert mp0["earliest_unlock_slot"] == HEAD_EPOCH * 32
    assert mp0["epochs_until_unlock"] == 0
    assert mp0["seconds_until_unlock"] == 0
    assert mp0["earliest_unlock_timestamp_s"] == GENESIS_TIME + HEAD_EPOCH * 32 * 12
    assert mp0["total_validator_balance_gwei"] == str(96 * GWEI)
    assert all(v["withdrawal_credentials_verified"] is True for v in mp0["validators"])

    mp1 = report["megapools"][1]
    exp_slot_imm = (HEAD_EPOCH + 100) * 32
    assert mp1["max_withdrawable_epoch"] == HEAD_EPOCH + 100
    assert mp1["earliest_unlock_slot"] == exp_slot_imm
    assert mp1["epochs_until_unlock"] == 100
    assert mp1["seconds_until_unlock"] == (exp_slot_imm - HEAD_SLOT) * 12
    assert mp1["earliest_unlock_timestamp_s"] == GENESIS_TIME + exp_slot_imm * 12

    mp_far = report["megapools"][5]
    assert mp_far["far_future_exit_count"] == 1
    assert mp_far["max_withdrawable_epoch"] is None
    assert mp_far["seconds_until_unlock"] is None
    assert mp_far["earliest_unlock_timestamp_s"] is None
    assert mp_far["unlock_readiness"] == "unknown_far_future"

    s = report["summary"]
    assert s["megapools_tracked"] == 7
    assert s["validators_requested"] == 8
    assert s["validators_resolved"] == 8
    assert s["slashed_validators_total"] == 1
    assert s["ready_for_final_balance_total"] == 2
    assert s["far_future_validators_total"] == 1
    assert s["megapools_ready_now"] == 1
    assert s["megapools_imminent_lt_24h"] == 1
    assert s["megapools_near_lt_7d"] == 1
    assert s["megapools_delayed_slashed"] == 1
    assert s["megapools_delayed_gt_7d"] == 1
    assert s["megapools_unknown_far_future"] == 1
    # Locked megapools: 6 + 5 + 4 + 3 + 8 + 2 = 28 ETH (excludes already_unlocked 1 ETH).
    assert s["total_locked_protocol_share_eth_wei"] == str(28 * ETH)
    assert s["ready_now_protocol_share_eth_wei"] == str(6 * ETH)
    assert s["imminent_24h_protocol_share_eth_wei"] == str(5 * ETH)

    md = bprobe.render_beacon_unlock_countdown_markdown(report)
    assert "oasis.reth-beacon-unlock-countdown.v1" in md
    assert report["report_sha256"] in md
    assert "ready_now" in md
    assert "FAR_FUTURE" in md


def test_partial_pubkey_cap_prevents_false_ready_now_and_sets_flag(tmp_path: Path) -> None:
    """When input exit-unlocks capped pubkeys, all_exiting_pubkeys_resolved is False."""
    mp = _addr(0x4001)
    pk0 = _pubkey(41)
    exit_report = _make_exit_unlocks_report(
        [
            {
                "address": mp,
                "protocol_share_eth_wei": 4 * ETH,
                "validator_count": 3,
                "exiting_validators": [
                    {
                        "validator_id": 0,
                        "pubkey_hex": pk0,
                        "exiting": True,
                        "locked": False,
                        "exit_balance": "0",
                        "withdrawable_epoch": "0",
                    },
                    {
                        "validator_id": 1,
                        "pubkey_hex": None,  # capped by max_pubkeys_per_megapool=1!
                        "exiting": True,
                        "locked": False,
                        "exit_balance": "0",
                        "withdrawable_epoch": "0",
                    },
                ],
            }
        ],
        max_pubkeys_per_megapool=1,
    )
    exit_path = tmp_path / "exit_capped.json"
    exit_path.write_bytes(canonical_json(exit_report) + b"\n")

    server = _MockBeaconServer(
        validators_by_pubkey={
            pk0: _beacon_val(
                index=2001,
                pubkey=pk0,
                withdrawal_credentials=_cred_01(mp),
                status="withdrawal_possible",
                withdrawable_epoch=HEAD_EPOCH - 2,
            )
        }
    )
    clock = _FakeClock()
    report = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path / "ledger.sqlite3",
        state_id="head",
        http_request=server,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert bprobe.verify_beacon_unlock_countdown_report(report)
    row = report["megapools"][0]
    assert row["exiting_validator_count"] == 2
    assert row["exiting_pubkeys_captured"] == 1
    assert row["exiting_validators_resolved"] == 1
    assert row["all_exiting_pubkeys_resolved"] is False
    # epochs_until_unlock == 0, but NOT all pubkeys resolved -> MUST NOT claim ready_now!
    assert row["epochs_until_unlock"] == 0
    assert row["seconds_until_unlock"] == 0
    assert row["unlock_readiness"] == "imminent_lt_24h"
    assert report["summary"]["megapools_ready_now"] == 0
    assert report["summary"]["megapools_imminent_lt_24h"] == 1


def test_zero_pubkeys_skips_validators_post_and_handles_unknown(tmp_path: Path) -> None:
    """When max_pubkeys_per_megapool=0, only genesis+head (2 requests) are issued."""
    mp = _addr(0x4002)
    exit_report = _make_exit_unlocks_report(
        [
            {
                "address": mp,
                "protocol_share_eth_wei": 3 * ETH,
                "validator_count": 1,
                "exiting_validators": [
                    {
                        "validator_id": 0,
                        "pubkey_hex": None,
                        "exiting": True,
                        "locked": False,
                        "exit_balance": "0",
                        "withdrawable_epoch": "0",
                    }
                ],
            }
        ],
        max_pubkeys_per_megapool=0,
    )
    exit_path = tmp_path / "exit_zero_pk.json"
    exit_path.write_bytes(canonical_json(exit_report) + b"\n")
    server = _MockBeaconServer(validators_by_pubkey={})
    clock = _FakeClock()

    report = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path / "ledger.sqlite3",
        http_request=server,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert bprobe.verify_beacon_unlock_countdown_report(report)
    assert report["provenance"]["requests_used"] == 2
    assert len(server.calls) == 2
    assert report["megapools"][0]["unlock_readiness"] == "unknown_far_future"
    assert report["megapools"][0]["all_exiting_pubkeys_resolved"] is False
    assert report["summary"]["validators_requested"] == 0
    assert report["summary"]["validators_resolved"] == 0


@pytest.mark.parametrize(
    ("bad_cred_fn", "desc"),
    [
        (lambda _mp: _cred_01(_addr(0xDEAD)), "wrong_megapool_0x01"),
        (lambda _mp: _cred_02(_addr(0xDEAD)), "wrong_megapool_0x02"),
        (lambda mp: f"0x00{'0' * 22}{mp[2:]}", "bls_0x00_prefix"),
        (lambda mp: f"0x01{'0' * 20}ff{mp[2:]}", "nonzero_padding_bytes"),
    ],
)
def test_withdrawal_credentials_mismatch_fails_closed(
    tmp_path: Path, bad_cred_fn: Any, desc: str
) -> None:
    """Any withdrawal_credentials mismatch against parent Megapool aborts fail-closed."""
    mp = _addr(0x5001)
    pk = _pubkey(51)
    exit_report = _make_exit_unlocks_report(
        [
            {
                "address": mp,
                "protocol_share_eth_wei": 2 * ETH,
                "validator_count": 1,
                "exiting_validators": [
                    {
                        "validator_id": 0,
                        "pubkey_hex": pk,
                        "exiting": True,
                        "locked": False,
                        "exit_balance": "0",
                        "withdrawable_epoch": "0",
                    }
                ],
            }
        ]
    )
    exit_path = tmp_path / f"exit_{desc}.json"
    exit_path.write_bytes(canonical_json(exit_report) + b"\n")

    server = _MockBeaconServer(
        validators_by_pubkey={
            pk: _beacon_val(
                index=3001,
                pubkey=pk,
                withdrawal_credentials=bad_cred_fn(mp),
                status="active_exiting",
                withdrawable_epoch=HEAD_EPOCH + 10,
            )
        }
    )
    clock = _FakeClock()
    with pytest.raises(bprobe.BeaconCountdownFault) as exc_info:
        bprobe.probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_path / f"ledger_{desc}.sqlite3",
            http_request=server,
            clock=clock,
            sleep_ms=clock.sleep,
        )
    assert exc_info.value.error_type == "WithdrawalCredentialsMismatch"
    assert exc_info.value.requests_used == 3


def test_single_shot_faults_and_no_refund_budget(tmp_path: Path) -> None:
    """HTTP 429, 500, transport error, float JSON, bad genesis, non-canonical head stop at once."""
    exit_path, base_server, _ = _build_full_scenario(tmp_path)

    # 1. HTTP 429 on call 2 (head_header): zero retries, ledger charged 2 calls!
    ledger_429 = tmp_path / "ledger_429.sqlite3"
    srv_429 = copy.deepcopy(base_server)
    srv_429.fail_on_call = 2
    srv_429.fail_status = 429
    clock = _FakeClock()
    with pytest.raises(bprobe.BeaconCountdownFault) as e429:
        bprobe.probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=ledger_429,
            max_requests=10,
            http_request=srv_429,
            clock=clock,
            sleep_ms=clock.sleep,
        )
    assert e429.value.error_type == "RateLimited"
    assert len(srv_429.calls) == 2
    with RpcBudget(ledger_429, (BudgetPolicy(bprobe.SOURCE_ALIAS, 10, 100),), read_only=True) as b:
        assert b.counts()[bprobe.SOURCE_ALIAS] == 2

    # 2. HTTP 503 -> HttpStatus
    srv_503 = copy.deepcopy(base_server)
    srv_503.fail_on_call = 1
    srv_503.fail_status = 503
    c_503 = _FakeClock()
    with pytest.raises(bprobe.BeaconCountdownFault) as e503:
        bprobe.probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_path / "ledger_503.sqlite3",
            http_request=srv_503,
            clock=c_503,
            sleep_ms=c_503.sleep,
        )
    assert e503.value.error_type == "HttpStatus"
    assert len(srv_503.calls) == 1

    # 3. TransportError
    srv_tx = copy.deepcopy(base_server)
    srv_tx.raise_exc_on_call = 3
    c_tx = _FakeClock()
    with pytest.raises(bprobe.BeaconCountdownFault) as etx:
        bprobe.probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_path / "ledger_tx.sqlite3",
            http_request=srv_tx,
            clock=c_tx,
            sleep_ms=c_tx.sleep,
        )
    assert etx.value.error_type == "TransportError"
    assert len(srv_tx.calls) == 3

    # 4. Float in Beacon JSON response
    srv_flt = copy.deepcopy(base_server)
    srv_flt.raw_override_on_call = {
        1: b'{"data":{"genesis_time":1606824023.0,"genesis_validators_root":"'
        + GENESIS_ROOT.encode()
        + b'"}}'
    }
    c_flt = _FakeClock()
    with pytest.raises(bprobe.BeaconCountdownFault) as eflt:
        bprobe.probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_path / "ledger_flt.sqlite3",
            http_request=srv_flt,
            clock=c_flt,
            sleep_ms=c_flt.sleep,
        )
    assert eflt.value.error_type == "MalformedResponse"

    # 5. Wrong genesis_validators_root (testnet / Sepolia rejected)
    srv_gen = copy.deepcopy(base_server)
    srv_gen.genesis_root = "0x" + "de" * 32
    c_gen = _FakeClock()
    with pytest.raises(bprobe.BeaconCountdownFault) as egen:
        bprobe.probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_path / "ledger_gen.sqlite3",
            http_request=srv_gen,
            clock=c_gen,
            sleep_ms=c_gen.sleep,
        )
    assert egen.value.error_type == "GenesisMismatch"

    # 6. Non-canonical head rejected
    srv_nc = copy.deepcopy(base_server)
    srv_nc.head_canonical = False
    c_nc = _FakeClock()
    with pytest.raises(bprobe.BeaconCountdownFault) as enc:
        bprobe.probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_path / "ledger_nc.sqlite3",
            http_request=srv_nc,
            clock=c_nc,
            sleep_ms=c_nc.sleep,
        )
    assert enc.value.error_type == "MalformedResponse"

    # 7. Unfinalized response to finalized query rejected
    srv_uf = copy.deepcopy(base_server)
    srv_uf.validators_finalized = False
    c_uf = _FakeClock()
    with pytest.raises(bprobe.BeaconCountdownFault) as euf:
        bprobe.probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_path / "ledger_uf.sqlite3",
            http_request=srv_uf,
            clock=c_uf,
            sleep_ms=c_uf.sleep,
        )
    assert euf.value.error_type == "MalformedResponse"

    # 8. Unrequested pubkey and duplicate pubkey rejected
    srv_extra = copy.deepcopy(base_server)
    srv_extra.extra_unrequested_item = _beacon_val(
        index=9999,
        pubkey=_pubkey(999),
        withdrawal_credentials=_cred_01(_addr(0x3001)),
        status="active_ongoing",
        withdrawable_epoch=bprobe.FAR_FUTURE_EPOCH,
    )
    c_ex = _FakeClock()
    with pytest.raises(bprobe.BeaconCountdownFault) as eex:
        bprobe.probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_path / "ledger_extra.sqlite3",
            http_request=srv_extra,
            clock=c_ex,
            sleep_ms=c_ex.sleep,
        )
    assert eex.value.error_type == "MalformedResponse"

    srv_dup = copy.deepcopy(base_server)
    srv_dup.duplicate_first_item = True
    c_dup = _FakeClock()
    with pytest.raises(bprobe.BeaconCountdownFault) as edup:
        bprobe.probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_path / "ledger_dup.sqlite3",
            http_request=srv_dup,
            clock=c_dup,
            sleep_ms=c_dup.sleep,
        )
    assert edup.value.error_type == "MalformedResponse"


def test_preflight_budget_refuses_before_any_io(tmp_path: Path) -> None:
    """Insufficient max_requests or depleted existing ledger stops with ZERO HTTP calls."""
    exit_path, server, _ = _build_full_scenario(tmp_path)
    # 8 pubkeys, batch_size=64 -> needs 3 requests. max_requests=2 refuses before I/O!
    with pytest.raises(bprobe.BeaconCountdownFault) as exc:
        bprobe.probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_path / "ledger_low.sqlite3",
            max_requests=2,
            http_request=server,
            clock=_FakeClock(),
            sleep_ms=lambda _w: None,
        )
    assert exc.value.error_type == "BudgetRefused"
    assert len(server.calls) == 0

    # Existing ledger with 4/6 already spent -> remaining 2 < 3 -> 0 HTTP calls!
    ledger_used = tmp_path / "ledger_used.sqlite3"
    policy = BudgetPolicy(bprobe.SOURCE_ALIAS, 6, 0)
    with RpcBudget(ledger_used, (policy,)) as budget:
        for i in range(4):
            assert budget.reserve(bprobe.SOURCE_ALIAS, now_ms=1000 + i) == 0
    with pytest.raises(bprobe.BeaconCountdownFault) as exc2:
        bprobe.probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=ledger_used,
            max_requests=6,
            min_interval_ms=0,
            http_request=server,
            clock=_FakeClock(),
            sleep_ms=lambda _w: None,
        )
    assert exc2.value.error_type == "BudgetRefused"
    assert len(server.calls) == 0


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://ethereum-beacon-api.publicnode.com",
        "https://" + "alice@" + "ethereum-beacon-api.publicnode.com",
        "https://" + "alice" + ":" + "placeholder@" + "ethereum-beacon-api.publicnode.com",
        "https://ethereum-beacon-api.publicnode.com?apikey=123",
        "https://ethereum-beacon-api.publicnode.com#frag",
        "https://ethereum-beacon-api.publicnode.com/foo bar",
    ],
)
def test_beacon_url_validation_rejects_unsafe_urls(tmp_path: Path, bad_url: str) -> None:
    exit_path, server, _ = _build_full_scenario(tmp_path)
    with pytest.raises(ValueError):
        bprobe.probe_beacon_unlock_countdown(
            exit_unlocks_json=exit_path,
            ledger_path=tmp_path / "ledger.sqlite3",
            beacon_url=bad_url,
            http_request=server,
            clock=_FakeClock(),
            sleep_ms=lambda _w: None,
        )
    assert len(server.calls) == 0


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "float_head_slot",
        "nonzero_rpc_cost",
        "bad_head_epoch",
        "bad_head_timestamp",
        "bad_evidence_digest",
        "bad_sort_order",
        "bad_readiness",
        "bad_seconds_until_unlock",
        "bad_withdrawal_credentials",
        "bad_all_resolved_flag",
        "bad_summary_locked_wei",
        "bad_requests_used",
    ],
)
def test_verify_beacon_unlock_countdown_report_rejects_tamper(
    tmp_path: Path, tamper_case: str
) -> None:
    """Verifier fails closed on every schema, authority, digest, math, and credential tamper."""
    exit_path, server, _ = _build_full_scenario(tmp_path)
    clock = _FakeClock()
    report = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path / "ledger.sqlite3",
        http_request=server,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert bprobe.verify_beacon_unlock_countdown_report(report)

    mut = copy.deepcopy(report)
    if tamper_case == "bad_sha256":
        mut["report_sha256"] = "0" * 64
        assert not bprobe.verify_beacon_unlock_countdown_report(mut)
        return

    body = {k: v for k, v in mut.items() if k != "report_sha256"}
    if tamper_case == "float_head_slot":
        body["provenance"]["head_slot"] = float(HEAD_SLOT)
        assert not bprobe.verify_beacon_unlock_countdown_report(
            {**body, "report_sha256": report["report_sha256"]}
        )
        return

    if tamper_case == "bad_schema":
        body["schema"] = "oasis.reth-beacon-unlock-countdown.v99"
    elif tamper_case == "unlock_execution_eligible":
        body["execution_eligible"] = True
    elif tamper_case == "unlock_direct_gate":
        body["counts_toward_direct_5bps_gate"] = True
    elif tamper_case == "nonzero_rpc_cost":
        body["provenance"]["rpc_cost_usd_micros"] = 1
    elif tamper_case == "bad_head_epoch":
        body["provenance"]["head_epoch"] = HEAD_EPOCH + 1
    elif tamper_case == "bad_head_timestamp":
        body["provenance"]["head_timestamp_s"] = HEAD_TIMESTAMP_S + 1
    elif tamper_case == "bad_evidence_digest":
        body["provenance"]["evidence_digest_sha256"] = "f" * 64
    elif tamper_case == "bad_sort_order":
        body["megapools"].reverse()
    elif tamper_case == "bad_readiness":
        body["megapools"][1]["unlock_readiness"] = "ready_now"
    elif tamper_case == "bad_seconds_until_unlock":
        body["megapools"][1]["seconds_until_unlock"] = 999
    elif tamper_case == "bad_withdrawal_credentials":
        body["megapools"][0]["validators"][0]["withdrawal_credentials"] = _cred_01(_addr(0xBEEF))
    elif tamper_case == "bad_all_resolved_flag":
        body["megapools"][0]["all_exiting_pubkeys_resolved"] = False
    elif tamper_case == "bad_summary_locked_wei":
        body["summary"]["total_locked_protocol_share_eth_wei"] = "0"
    elif tamper_case == "bad_requests_used":
        body["provenance"]["requests_used"] = 99
        body["provenance"]["evidence_count"] = 99

    resealed = bprobe.seal_beacon_unlock_countdown_report(body)
    assert not bprobe.verify_beacon_unlock_countdown_report(resealed)


def test_cli_main_writes_exclusive_json_and_md_and_refuses_overwrite_and_symlinks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI writes sealed JSON + MD exclusively and refuses overwrites, symlinks, and bad input."""
    exit_path, server, _ = _build_full_scenario(tmp_path)
    ledger = tmp_path / "cli_ledger.sqlite3"
    out_json = tmp_path / "countdown.json"
    out_md = tmp_path / "countdown.md"
    clock = _FakeClock()

    rc = bprobe.main(
        [
            "--exit-unlocks-json",
            str(exit_path),
            "--ledger-path",
            str(ledger),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
            "--validator-batch-size",
            "4",
        ],
        http_request=server,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["schema"] == bprobe.PROBE_SCHEMA
    assert stdout_doc["megapools_tracked"] == 7
    assert stdout_doc["validators_resolved"] == 8
    assert stdout_doc["megapools_ready_now"] == 1
    assert stdout_doc["execution_eligible"] is False
    assert out_json.exists() and out_md.exists()
    loaded = json.loads(out_json.read_bytes())
    assert bprobe.verify_beacon_unlock_countdown_report(loaded)

    # Refuses overwrite on existing output path (exit 2) without calling network.
    prev_calls = len(server.calls)
    rc_ow = bprobe.main(
        [
            "--exit-unlocks-json",
            str(exit_path),
            "--ledger-path",
            str(ledger),
            "--output-json",
            str(out_json),
        ],
        http_request=server,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_ow == 2
    assert len(server.calls) == prev_calls

    # Refuses symlink output path (exit 2).
    sym_out = tmp_path / "sym_countdown.json"
    sym_out.symlink_to(tmp_path / "nonexistent_target.json")
    rc_sym = bprobe.main(
        [
            "--exit-unlocks-json",
            str(exit_path),
            "--ledger-path",
            str(ledger),
            "--output-json",
            str(sym_out),
        ],
        http_request=server,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_sym == 2

    # Tampered exit-unlocks JSON input -> exit 2 before any HTTP I/O.
    bad_exit = tmp_path / "bad_exit.json"
    raw_exit = json.loads(exit_path.read_bytes())
    raw_exit["report_sha256"] = "0" * 64
    bad_exit.write_bytes(canonical_json(raw_exit))
    rc_bad = bprobe.main(
        [
            "--exit-unlocks-json",
            str(bad_exit),
            "--ledger-path",
            str(tmp_path / "ledger2.sqlite3"),
            "--output-json",
            str(tmp_path / "never.json"),
        ],
        http_request=server,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_bad == 2
    assert not (tmp_path / "never.json").exists()
    assert len(server.calls) == prev_calls

    # Fault during HTTP (429) -> exit 1 and writes no output file.
    srv_fault = copy.deepcopy(server)
    srv_fault.calls.clear()
    srv_fault.fail_on_call = 1
    srv_fault.fail_status = 429
    c_fault = _FakeClock()
    rc_fault = bprobe.main(
        [
            "--exit-unlocks-json",
            str(exit_path),
            "--ledger-path",
            str(tmp_path / "ledger3.sqlite3"),
            "--output-json",
            str(tmp_path / "fault.json"),
        ],
        http_request=srv_fault,
        clock=c_fault,
        sleep_ms=c_fault.sleep,
    )
    assert rc_fault == 1
    assert not (tmp_path / "fault.json").exists()
