"""Unit tests for Rocket Pool Saturn-1 Megapool Exit-Settlement & Collateral-Buffer Forecaster."""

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
from oasis_agent.fastpath import reth_saturn_exit_settlement as forecaster
from oasis_agent.fastpath import reth_saturn_joint_watch as joint
from oasis_agent.fastpath import reth_saturn_unlock_calendar as cal
from oasis_agent.fastpath import reth_saturn_unlock_watcher as cl_watcher
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import probe_reth_beacon_unlock_countdown as bprobe
from scripts import probe_reth_saturn_exit_unlocks as exit_probe
from scripts import run_reth_saturn_exit_settlement_forecast as cli

ETH = 10**18
GWEI = 10**9

# Pinned Ethereum Mainnet block 26,759,050 Saturn-1 regression constants.
BLOCK_26759050 = 26_759_050
BLOCK_26759050_TS = 0x6B37E993  # 2027-01-01T17:59:47Z
BLOCK_26759050_BASE_FEE = 0xFA2C0AD  # 262,324,397 wei

MP_0010 = "0x001026c70491f0bfd836b8ae2d05dba2fea553b3"
MP_39C3 = "0x39c3911cad928028a40e7ae65bbcab292f56e4a5"
MP_3FE4 = "0x3fe49eae720d868e878bc227e3b5edcdedbf46f4"
MP_5061 = "0x5061840caee4439eee98dd0eca18249f2f2f52a0"

MAINNET_DP_ADDR = "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
MAINNET_MQ_ADDR = "0x9e966733e3e9bfa56af95f762921859417cf6faa"
MAINNET_MP_MGR_V14 = "0xf2ccd522ba5ffeda28fe0389963845d61f342034"
MAINNET_BSV_V14 = "0xe9a114c50f26001443b91079ab5573a90d2d8469"
MAINNET_DAO_NET_ADDR = "0x67fd03a5095197d1ad1f932bc55e022c420b1153"
MAINNET_DAO_MP_ADDR = "0x40628faac22383327b9f7bbc86cd1857050a2dce"
MAINNET_DAO_DEP_ADDR = "0x227be8dd01df8ad9bed0178e4f8cec2996c5c365"

BLOCK_26759050_RETH_TOTAL_SUPPLY = 290_145_976_192_961_495_703_192
BLOCK_26759050_RETH_SUPPLY_ETH_VAL = 342_077_674_819_764_824_773_277
BLOCK_26759050_RETH_EXCHANGE_RATE = 1_178_984_727_991_768_420
BLOCK_26759050_DP_BAL = 24_336_320_333_442_741_935
BLOCK_26759050_DP_NODE_BAL = 2_808 * ETH
BLOCK_26759050_REQUESTED_TOTAL = 22_464 * ETH
BLOCK_26759050_TARGET_RATE_WAD = 10**16  # 1%
BLOCK_26759050_EXPECTED_TARGET_COL = (
    BLOCK_26759050_RETH_SUPPLY_ETH_VAL * BLOCK_26759050_TARGET_RATE_WAD
) // ETH  # 3,420.776748197648247732 ETH
BLOCK_26759050_EXPECTED_SHORTFALL = BLOCK_26759050_EXPECTED_TARGET_COL - 1

GENESIS_TIME = cal.MAINNET_GENESIS_TIME
GENESIS_ROOT = cal.MAINNET_GENESIS_VALIDATORS_ROOT
HEAD_SLOT_T0 = 15_988_666
HEAD_SLOT_T1 = 15_989_376
EPOCH_JAN12 = 502_535
EPOCH_JAN14 = 502_841
EPOCH_JAN16 = 503_150
EPOCH_SLASHED = 505_022


def _addr(n: int) -> str:
    return f"0x{n:040x}"


def _hash32(tag: str) -> str:
    return "0x" + sha256_hex(tag.encode("utf-8"))


def _pubkey(seed: int) -> str:
    raw = (
        keccak(f"saturn-exit-pk-{seed}".encode()) + keccak(f"saturn-exit-tail-{seed}".encode())[:16]
    )
    return "0x" + raw.hex()


def _cred_02(mp_addr: str) -> str:
    return f"0x02{'0' * 22}{mp_addr[2:]}"


def _u256_word(val: int) -> bytes:
    return val.to_bytes(32, "big")


def _addr_word(addr: str) -> bytes:
    return (b"\x00" * 12) + bytes.fromhex(addr[2:])


def _hash_word(h32: str) -> bytes:
    return bytes.fromhex(h32[2:])


class _FakeClock:
    def __init__(self, start_ms: int = 1_798_820_000_000) -> None:
        self.now_ms = start_ms

    def __call__(self) -> int:
        return self.now_ms

    def sleep(self, wait_ms: int) -> None:
        self.now_ms += wait_ms


def _make_block_26759050_snapshot() -> dict[str, Any]:
    """Deterministic offline snapshot reproducing live Mainnet block 26,759,050 state."""
    return {
        "chain_id": 1,
        "block_number": BLOCK_26759050,
        "block_hash": _hash32("mainnet-block-26759050-hash"),
        "parent_hash": _hash32("mainnet-block-26759049-parent"),
        "block_timestamp": BLOCK_26759050_TS,
        "base_fee_wei": str(BLOCK_26759050_BASE_FEE),
        "rocket_storage": {
            "rocket_deposit_pool_address": MAINNET_DP_ADDR,
            "rocket_minipool_queue_address": MAINNET_MQ_ADDR,
            "rocket_megapool_manager_address": MAINNET_MP_MGR_V14,
            "beacon_state_verifier_address": MAINNET_BSV_V14,
            "rocket_dao_settings_network_address": MAINNET_DAO_NET_ADDR,
            "rocket_dao_settings_megapool_address": MAINNET_DAO_MP_ADDR,
            "rocket_dao_settings_deposit_address": MAINNET_DAO_DEP_ADDR,
        },
        "protocol_settings": {
            "target_collateral_rate_wad": str(BLOCK_26759050_TARGET_RATE_WAD),
            "reth_deposit_delay_blocks": 0,
            "user_distribute_delay_epochs": 1_575,
            "shortfall_delay_epochs": 6_750,
            "time_before_dissolve_seconds": 31_536_000,
            "deposit_enabled": True,
            "assign_deposits_enabled": True,
            "maximum_deposit_pool_size_wei": str(6_000_000 * ETH),
        },
        "collateral_state": {
            "reth_total_supply_wei": str(BLOCK_26759050_RETH_TOTAL_SUPPLY),
            "reth_total_supply_eth_value_wei": str(BLOCK_26759050_RETH_SUPPLY_ETH_VAL),
            "reth_exchange_rate_wad": str(BLOCK_26759050_RETH_EXCHANGE_RATE),
            "reth_contract_eth_balance_wei": "1",
            "reth_total_collateral_wei": "1",
            "reth_collateral_rate_wad": "0",
        },
        "deposit_pool_state": {
            "deposit_pool_balance_wei": str(BLOCK_26759050_DP_BAL),
            "deposit_pool_excess_balance_wei": "0",
            "deposit_pool_node_balance_wei": str(BLOCK_26759050_DP_NODE_BAL),
            "minipool_queue_effective_capacity_wei": "0",
            "requested_total_wei": str(BLOCK_26759050_REQUESTED_TOTAL),
        },
        "megapools": {
            MP_0010: {
                "eth_balance_wei": "855383920358884272",
                "user_capital_wei": str(1_232 * ETH),
                "node_bond_wei": str(176 * ETH),
                "debt_wei": "0",
                "active_validator_count": 44,
                "exiting_validator_count": 10,
                "locked_validator_count": 0,
            },
            MP_39C3: {
                "eth_balance_wei": "9247766586219660895",
                "user_capital_wei": str(19_544 * ETH),
                "node_bond_wei": str(2_792 * ETH),
                "debt_wei": "0",
                "active_validator_count": 698,
                "exiting_validator_count": 50,
                "locked_validator_count": 0,
            },
            MP_3FE4: {
                "eth_balance_wei": "6390231463900000000",
                "user_capital_wei": str(4_312 * ETH),
                "node_bond_wei": str(616 * ETH),
                "debt_wei": "0",
                "active_validator_count": 167,
                "exiting_validator_count": 8,
                "locked_validator_count": 0,
            },
            MP_5061: {
                "eth_balance_wei": "293185694150000000",
                "user_capital_wei": str(224 * ETH),
                "node_bond_wei": str(32 * ETH),
                "debt_wei": "0",
                "active_validator_count": 64,
                "exiting_validator_count": 1,
                "locked_validator_count": 0,
            },
        },
    }


def _encode_batch1_from_snapshot(
    snapshot: dict[str, Any],
    *,
    megapool_addrs: list[str] | None = None,
    chain_id_override: int | None = None,
    block_override: int | None = None,
    parent_override: str | None = None,
    subcall_fail_idx: int | None = None,
    dirty_addr_idx: int | None = None,
) -> str:
    sorted_mps = sorted(snapshot["megapools"]) if megapool_addrs is None else sorted(megapool_addrs)
    rs = snapshot["rocket_storage"]
    cs = snapshot["collateral_state"]
    dp = snapshot["deposit_pool_state"]
    items: list[tuple[bool, bytes]] = [
        (True, _u256_word(1 if chain_id_override is None else chain_id_override)),
        (True, _u256_word(snapshot["block_number"] if block_override is None else block_override)),
        (True, _hash_word(snapshot["parent_hash"] if parent_override is None else parent_override)),
        (True, _addr_word(rs["rocket_deposit_pool_address"])),
        (True, _addr_word(rs["rocket_minipool_queue_address"])),
        (True, _addr_word(rs["rocket_megapool_manager_address"])),
        (True, _addr_word(rs["beacon_state_verifier_address"])),
        (True, _addr_word(rs["rocket_dao_settings_network_address"])),
        (True, _addr_word(rs["rocket_dao_settings_megapool_address"])),
        (True, _addr_word(rs["rocket_dao_settings_deposit_address"])),
        (True, _u256_word(int(dp["requested_total_wei"], 10))),
        (True, _u256_word(int(cs["reth_total_supply_wei"], 10))),
        (True, _u256_word(int(cs["reth_exchange_rate_wad"], 10))),
        (True, _u256_word(int(cs["reth_total_collateral_wei"], 10))),
        (True, _u256_word(int(cs["reth_collateral_rate_wad"], 10))),
        (True, _u256_word(int(cs["reth_contract_eth_balance_wei"], 10))),
    ]
    for mp in sorted_mps:
        st = snapshot["megapools"][mp]
        items.extend(
            [
                (True, _u256_word(int(st["eth_balance_wei"], 10))),
                (True, _u256_word(int(st["user_capital_wei"], 10))),
                (True, _u256_word(int(st["node_bond_wei"], 10))),
                (True, _u256_word(int(st["debt_wei"], 10))),
                (True, _u256_word(int(st["active_validator_count"]))),
                (True, _u256_word(int(st["exiting_validator_count"]))),
                (True, _u256_word(int(st["locked_validator_count"]))),
            ]
        )
    if dirty_addr_idx is not None:
        _, word = items[dirty_addr_idx]
        items[dirty_addr_idx] = (True, b"\x01" + word[1:])
    if subcall_fail_idx is not None:
        items[subcall_fail_idx] = (False, b"")
    return "0x" + abi_encode(["(bool,bytes)[]"], [items]).hex()


def _encode_batch2_from_snapshot(
    snapshot: dict[str, Any],
    *,
    chain_id_override: int | None = None,
    block_override: int | None = None,
    parent_override: str | None = None,
    node_bal_ok: bool = True,
    deposit_enabled_raw: int | None = None,
    dp_excess_override: int | None = None,
    subcall_fail_idx: int | None = None,
) -> str:
    ps = snapshot["protocol_settings"]
    cs = snapshot["collateral_state"]
    dp = snapshot["deposit_pool_state"]
    dp_excess = (
        int(dp["deposit_pool_excess_balance_wei"], 10)
        if dp_excess_override is None
        else dp_excess_override
    )
    node_bal_val = (
        0
        if dp.get("deposit_pool_node_balance_wei") is None
        else int(dp["deposit_pool_node_balance_wei"], 10)
    )
    dep_enabled = (
        (1 if ps["deposit_enabled"] else 0) if deposit_enabled_raw is None else deposit_enabled_raw
    )
    items: list[tuple[bool, bytes]] = [
        (True, _u256_word(1 if chain_id_override is None else chain_id_override)),
        (True, _u256_word(snapshot["block_number"] if block_override is None else block_override)),
        (True, _hash_word(snapshot["parent_hash"] if parent_override is None else parent_override)),
        (True, _u256_word(int(dp["deposit_pool_balance_wei"], 10))),
        (True, _u256_word(dp_excess)),
        (node_bal_ok, _u256_word(node_bal_val) if node_bal_ok else b""),
        (True, _u256_word(int(dp["minipool_queue_effective_capacity_wei"], 10))),
        (True, _u256_word(int(ps["target_collateral_rate_wad"], 10))),
        (True, _u256_word(int(ps["reth_deposit_delay_blocks"]))),
        (True, _u256_word(int(ps["user_distribute_delay_epochs"]))),
        (True, _u256_word(int(ps["shortfall_delay_epochs"]))),
        (True, _u256_word(int(ps["time_before_dissolve_seconds"]))),
        (True, _u256_word(dep_enabled)),
        (True, _u256_word(1 if ps["assign_deposits_enabled"] else 0)),
        (True, _u256_word(int(ps["maximum_deposit_pool_size_wei"], 10))),
        (True, _u256_word(int(cs["reth_total_supply_eth_value_wei"], 10))),
    ]
    if subcall_fail_idx is not None:
        items[subcall_fail_idx] = (False, b"")
    return "0x" + abi_encode(["(bool,bytes)[]"], [items]).hex()


def _make_mock_rpc_post(
    snapshot: dict[str, Any],
    *,
    megapool_addrs: list[str] | None = None,
    http_status_on_call: dict[int, int] | None = None,
    rpc_error_on_call: int | None = None,
    batch2_parent_override: str | None = None,
    call_log: list[dict[str, Any]] | None = None,
) -> cli.HttpPost:
    sorted_mps = sorted(snapshot["megapools"]) if megapool_addrs is None else sorted(megapool_addrs)
    b1_hex = _encode_batch1_from_snapshot(snapshot, megapool_addrs=sorted_mps)
    b2_hex = _encode_batch2_from_snapshot(snapshot, parent_override=batch2_parent_override)
    counter = [0]

    def http_post(url: str, body: bytes) -> tuple[int, bytes]:
        counter[0] += 1
        idx = counter[0]
        req = json.loads(body.decode("utf-8"))
        if call_log is not None:
            call_log.append({"call_idx": idx, "url": url, "method": req["method"]})
        if http_status_on_call and idx in http_status_on_call:
            code = http_status_on_call[idx]
            return code, f'{{"code":{code}}}'.encode()
        if rpc_error_on_call == idx:
            return 200, canonical_json(
                {
                    "jsonrpc": "2.0",
                    "id": req["id"],
                    "error": {"code": -32000, "message": "execution reverted"},
                }
            )
        if req["method"] == "eth_getBlockByNumber":
            return 200, canonical_json(
                {
                    "jsonrpc": "2.0",
                    "id": req["id"],
                    "result": {
                        "number": hex(snapshot["block_number"]),
                        "hash": snapshot["block_hash"],
                        "parentHash": snapshot["parent_hash"],
                        "timestamp": hex(snapshot["block_timestamp"]),
                        "baseFeePerGas": hex(int(snapshot["base_fee_wei"], 10)),
                    },
                }
            )
        if req["method"] == "eth_call":
            result_hex = b1_hex if idx == 2 else b2_hex
            return 200, canonical_json({"jsonrpc": "2.0", "id": req["id"], "result": result_hex})
        return 400, b'{"error":"unexpected"}'

    return http_post


def _build_verified_cl_artifacts(
    tmp_path: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build real self-verified unlock-calendar and joint-watch reports for the 4 Megapools."""
    pks = {
        MP_3FE4: _pubkey(101),
        MP_39C3: _pubkey(102),
        MP_0010: _pubkey(103),
        MP_5061: _pubkey(104),
    }

    def _exit_val(pk: str) -> dict[str, Any]:
        return {
            "validator_id": 0,
            "pubkey_hex": pk,
            "exiting": True,
            "locked": False,
            "exit_balance": "0",
            "withdrawable_epoch": "0",
        }

    mp_gas = exit_probe.DEFAULT_MEGAPOOL_GAS_COST
    specs = [
        (MP_3FE4, _addr(0xA1), 4_500_000_000_000_000_000, 4_102_327_000_000_000_000, 8),
        (MP_39C3, _addr(0xA2), 7_200_000_000_000_000_000, 6_947_336_000_000_000_000, 50),
        (MP_0010, _addr(0xA3), 855_383_920_358_884_272, 542_132_000_000_000_000, 10),
        (MP_5061, _addr(0xA4), 293_185_694_150_000_000, 199_857_000_000_000_000, 1),
    ]
    rows: list[dict[str, Any]] = []
    for mp_addr, node_addr, eth_wei, proto_wei, vcnt in specs:
        rows.append(
            {
                "address": mp_addr,
                "node_address": node_addr,
                "eth_balance_wei": str(eth_wei),
                "distributable_balance_wei": str(proto_wei),
                "protocol_share_eth_wei": str(proto_wei),
                "refund_value_wei": "0",
                "active_validator_count": 0,
                "validator_count": vcnt,
                "exiting_validator_count": 1,
                "locked_validator_count": 0,
                "debt_wei": "0",
                "gas_cost": mp_gas,
                "breakeven_base_fee_wei": str(
                    exit_probe.compute_breakeven_base_fee_wei(proto_wei, mp_gas)
                ),
                "status": "exit_locked",
                "unlocked_since_baseline": False,
                "baseline_exiting_validator_count": None,
                "baseline_pending_rewards_wei": None,
                "baseline_protocol_share_eth_wei": None,
                "blocks_elapsed": None,
                "pending_rewards_delta_wei": None,
                "protocol_share_delta_wei": None,
                "exiting_validator_count_delta": None,
                "protocol_share_per_1000_blocks_wei": None,
                "exiting_validators": [_exit_val(pks[mp_addr])],
            }
        )
    watched_sorted = exit_probe.sort_watched_megapools(rows)
    ev = [
        {
            "id": i,
            "stage": "probe",
            "method": "eth_call" if i >= 3 else "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w61-ex-req-{i}".encode()),
            "response_sha256": sha256_hex(f"w61-ex-resp-{i}".encode()),
        }
        for i in range(1, 5)
    ]
    base_blk = 26_747_144
    base_ts = 1_798_688_000
    exit_report = exit_probe.seal_exit_unlock_report(
        {
            "schema": exit_probe.PROBE_SCHEMA,
            "provenance": {
                "chain_id": 1,
                "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
                "reth_address": exit_probe.RETH_TOKEN_ADDRESS,
                "multicall3_address": exit_probe.MULTICALL3_ADDRESS,
                "block_number": base_blk,
                "block_hash": _hash32("w61-exit-base-blk"),
                "block_timestamp": base_ts,
                "base_fee_per_gas_wei": str(100_000_000),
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
                "evidence_digest_sha256": sha256_hex(canonical_json(ev)),
            },
            "summary": {
                "watched_count": 4,
                "still_exit_locked_count": 4,
                "unlocked_callable_count": 0,
                "unlocked_swept_count": 0,
                "total_exiting_validators": 4,
                "total_pubkeys_captured": 4,
                "total_locked_distributable_eth_wei": str(
                    sum(int(r["distributable_balance_wei"], 10) for r in watched_sorted)
                ),
                "total_locked_protocol_share_eth_wei": str(
                    sum(int(r["protocol_share_eth_wei"], 10) for r in watched_sorted)
                ),
                "total_callable_protocol_share_eth_wei": "0",
                "total_protocol_share_delta_wei": "0",
                "unlock_deposit_events_observed": 0,
                "unlock_same_tx_bundled_burns_observed": 0,
            },
            "watched_megapools": watched_sorted,
            "unlock_events": [],
            "evidence": ev,
            "execution_eligible": False,
            "release_permitted": False,
            "promotion_evaluated": False,
            "counts_toward_direct_5bps_gate": False,
        }
    )
    assert cal.verify_saturn_exit_unlock_input(exit_report)
    exit_path = tmp_path.joinpath("w61_exit.json")
    exit_path.write_bytes(canonical_json(exit_report) + b"\n")

    def _bval(idx: int, mp: str, epoch: int, *, slashed: bool = False) -> dict[str, Any]:
        return {
            "index": str(idx),
            "balance": str(32 * GWEI),
            "status": "active_slashed" if slashed else "active_exiting",
            "validator": {
                "pubkey": pks[mp],
                "withdrawal_credentials": _cred_02(mp),
                "effective_balance": str(32 * GWEI),
                "slashed": slashed,
                "activation_eligibility_epoch": "199999",
                "activation_epoch": "200000",
                "exit_epoch": str(epoch - 256),
                "withdrawable_epoch": str(epoch),
            },
        }

    bvals = {
        pks[MP_3FE4]: _bval(2_500_001, MP_3FE4, EPOCH_JAN12),
        pks[MP_39C3]: _bval(2_500_002, MP_39C3, EPOCH_JAN14),
        pks[MP_0010]: _bval(2_500_003, MP_0010, EPOCH_JAN16),
        pks[MP_5061]: _bval(2_500_004, MP_5061, EPOCH_SLASHED, slashed=True),
    }

    def _make_beacon_http(head_slot: int) -> bprobe.HttpRequest:
        head_root = _hash32(f"w61-cl-head-{head_slot}")

        def req_fn(method: str, url: str, body: bytes | None) -> tuple[int, bytes]:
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
                req_json = json.loads(body.decode("utf-8"))
                items = [copy.deepcopy(bvals[pk]) for pk in req_json["ids"] if pk in bvals]
                return 200, canonical_json(
                    {"execution_optimistic": False, "finalized": True, "data": items}
                )
            return 404, b'{"code":404}'

        return req_fn

    clock = _FakeClock()
    b0 = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path.joinpath("w61_b0.sqlite3"),
        http_request=_make_beacon_http(HEAD_SLOT_T0),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    cal_t0 = cal.build_saturn_unlock_calendar(exit_unlocks=exit_report, beacon_countdown=b0)
    assert cal.verify_saturn_unlock_calendar_report(cal_t0)

    b1 = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path.joinpath("w61_b1.sqlite3"),
        http_request=_make_beacon_http(HEAD_SLOT_T1),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    cal_t1 = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit_report,
        beacon_countdown=b1,
        previous_calendar=cal_t0,
    )
    cl_rep = cl_watcher.build_saturn_unlock_watcher_report(cal_t0, cal_t1)
    assert cl_watcher.verify_saturn_unlock_watcher_report(cl_rep)

    el_snap = {
        "chain_id": 1,
        "block_number": base_blk + 100,
        "block_hash": _hash32("w61-el-curr-blk"),
        "block_timestamp": base_ts + 1_200,
        "base_fee_wei": str(105_000_000),
        "deposit_pool_balance_wei": str(24 * ETH),
        "reth_exchange_rate_wad": str(BLOCK_26759050_RETH_EXCHANGE_RATE),
        "megapool_balances_wei": {
            str(r["address"]): str(r["eth_balance_wei"]) for r in watched_sorted
        },
    }
    el_rep = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=el_snap,
        optional_unlock_watcher=cl_rep,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(el_rep)

    joint_rep = joint.build_saturn_joint_watch_report(
        cl_watcher_report=cl_rep,
        el_balance_watch_report=el_rep,
    )
    assert joint.verify_saturn_joint_watch_report(joint_rep)
    return cal_t1, joint_rep


# ---------------------------------------------------------------------------
# 1. Static AST Hygiene & Protocol Selector Verification
# ---------------------------------------------------------------------------


def test_ast_zero_float_zero_assert_zero_div_zero_future_imports() -> None:
    root = Path(__file__).resolve().parents[2]
    src_and_cli = (
        root / "src/oasis_agent/fastpath/reth_saturn_exit_settlement.py",
        root / "scripts/run_reth_saturn_exit_settlement_forecast.py",
    )
    all_three = (*src_and_cli, Path(__file__).resolve())
    for path in all_three:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "__future__", f"forbidden __future__ import in {path}"
    for path in src_and_cli:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            assert not isinstance(node, ast.Assert), f"forbidden assert in {path}"
            assert not isinstance(node, ast.Div), f"forbidden true division in {path}"
            if isinstance(node, ast.Constant):
                assert not isinstance(node.value, float), f"forbidden float literal in {path}"
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "float"
            ):
                pytest.fail(f"forbidden float() call in {path}")


def test_canonical_rocket_storage_keys_and_selectors() -> None:
    assert keccak(b"contract.addressrocketDepositPool") == forecaster.KEY_ROCKET_DEPOSIT_POOL
    assert keccak(b"contract.addressrocketMinipoolQueue") == forecaster.KEY_ROCKET_MINIPOOL_QUEUE
    assert (
        keccak(b"contract.addressrocketMegapoolManager") == forecaster.KEY_ROCKET_MEGAPOOL_MANAGER
    )
    assert keccak(b"contract.addressbeaconStateVerifier") == forecaster.KEY_BEACON_STATE_VERIFIER
    assert (
        keccak(b"contract.addressrocketDAOProtocolSettingsNetwork")
        == forecaster.KEY_ROCKET_DAO_SETTINGS_NETWORK
    )
    assert (
        keccak(b"contract.addressrocketDAOProtocolSettingsMegapool")
        == forecaster.KEY_ROCKET_DAO_SETTINGS_MEGAPOOL
    )
    assert (
        keccak(b"contract.addressrocketDAOProtocolSettingsDeposit")
        == forecaster.KEY_ROCKET_DAO_SETTINGS_DEPOSIT
    )
    assert keccak(b"deposit.pool.requested.total") == forecaster.KEY_DEPOSIT_POOL_REQUESTED_TOTAL
    assert (
        keccak(b"getTargetRethCollateralRate()")[:4]
        == forecaster.SEL_GET_TARGET_RETH_COLLATERAL_RATE
    )
    assert keccak(b"getUserDistributeDelay()")[:4] == forecaster.SEL_GET_USER_DISTRIBUTE_DELAY
    assert (
        keccak(b"getUserDistributeDelayWithShortfall()")[:4]
        == forecaster.SEL_GET_USER_DISTRIBUTE_DELAY_WITH_SHORTFALL
    )
    assert keccak(b"getTimeBeforeDissolve()")[:4] == forecaster.SEL_GET_TIME_BEFORE_DISSOLVE
    assert keccak(b"getEffectiveCapacity()")[:4] == forecaster.SEL_GET_EFFECTIVE_CAPACITY
    assert keccak(b"getEthValue(uint256)")[:4] == forecaster.SEL_GET_ETH_VALUE


# ---------------------------------------------------------------------------
# 2. Exact Mainnet Block 26,759,050 Regression Fixture
# ---------------------------------------------------------------------------


def test_block_26759050_exact_regression_fixture() -> None:
    snap = _make_block_26759050_snapshot()
    report = forecaster.build_saturn_exit_settlement_forecast_report(snapshot=snap)

    assert forecaster.verify_saturn_exit_settlement_forecast_report(report) is True
    assert report["schema"] == "oasis.reth-saturn-exit-settlement-forecast.v1"
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False
    assert report["shadow_only"] is True
    assert report["observation_only"] is True
    assert report["rpc_cost_usd_micros"] == 0

    rs = report["rocket_storage"]
    assert rs["abi_version"] == "v1.4_6arg"
    assert rs["is_v14_6arg"] is True

    ps = report["protocol_settings"]
    assert ps["user_distribute_delay_epochs"] == 1_575
    assert ps["no_exclusive_window_epochs"] == 1_575
    assert ps["no_exclusive_window_seconds"] == 604_800  # exactly 7 days
    assert ps["shortfall_delay_epochs"] == 6_750
    assert ps["shortfall_delay_seconds"] == 2_592_000  # exactly 30 days
    assert ps["time_before_dissolve_seconds"] == 31_536_000  # 365 days

    cb = report["collateral_buffer"]
    assert cb["reth_total_collateral_conservation_verified"] is True
    assert cb["reth_total_collateral_wei"] == "1"
    assert int(cb["target_collateral_eth_wei"], 10) == BLOCK_26759050_EXPECTED_TARGET_COL
    assert int(cb["collateral_shortfall_eth_wei"], 10) == BLOCK_26759050_EXPECTED_SHORTFALL
    # 3,420.776748... ETH (~3,420.78 ETH)
    assert 3_420 * ETH < int(cb["collateral_shortfall_eth_wei"], 10) < 3_421 * ETH
    assert cb["buffer_accepts_direct_retention"] is True

    dpq = report["deposit_pool_queue"]
    assert dpq["deposit_pool_excess_identity_verified"] is True
    assert int(dpq["queue_total_demand_wei"], 10) == 22_464 * ETH
    assert dpq["deposit_pool_excess_balance_wei"] == "0"
    assert dpq["expected_dp_excess_wei"] == "0"
    assert int(dpq["queue_deficit_to_excess_wei"], 10) == 22_464 * ETH - BLOCK_26759050_DP_BAL
    assert dpq["deposit_pool_is_queue_locked"] is True

    summary = report["summary"]
    assert summary["tracked_megapool_count"] == 4
    assert summary["megapools_with_exiting_validators"] == 4
    assert summary["total_active_validator_count"] == 973
    assert summary["total_exiting_validator_count"] == 69
    assert int(summary["total_exiting_to_user_eth_wei"], 10) == 1_932 * ETH
    assert int(summary["total_exiting_to_node_eth_wei"], 10) == 276 * ETH
    assert int(summary["aggregate_retained_burnable_eth_wei"], 10) == 1_932 * ETH
    assert summary["aggregate_swept_to_deposit_pool_eth_wei"] == "0"
    assert (
        int(summary["remaining_collateral_shortfall_after_exits_wei"], 10)
        == BLOCK_26759050_EXPECTED_SHORTFALL - 1_932 * ETH
    )
    assert summary["aggregate_bypasses_deposit_pool_queue"] is True
    assert summary["dual_deep_2tx_zone_megapool_count"] == 4
    assert summary["ekubo_direct_zone_megapool_count"] == 0
    assert summary["below_min_profitable_megapool_count"] == 0

    by_mp = {row["megapool"]: row for row in report["megapools"]}
    assert int(by_mp[MP_39C3]["total_exiting_to_user_eth_wei"], 10) == 1_400 * ETH
    assert int(by_mp[MP_0010]["total_exiting_to_user_eth_wei"], 10) == 280 * ETH
    assert int(by_mp[MP_3FE4]["total_exiting_to_user_eth_wei"], 10) == 224 * ETH
    assert int(by_mp[MP_5061]["total_exiting_to_user_eth_wei"], 10) == 28 * ETH
    for row in report["megapools"]:
        assert int(row["per_validator_to_user_eth_wei"], 10) == 28 * ETH
        assert row["bypasses_deposit_pool_queue"] is True
        assert row["single_exit_regime_band"] == "dual_deep_sequential_2tx_zone"

    md = forecaster.render_saturn_exit_settlement_forecast_markdown(report)
    assert "oasis.reth-saturn-exit-settlement-forecast.v1" in md
    assert "1,932.000000 ETH" in md
    assert "22,464.000000 ETH" in md
    assert "3,420.776748 ETH" in md
    assert "v1.4_6arg" in md


def test_abi_version_upgraded_classification() -> None:
    assert (
        forecaster.classify_megapool_abi_version(MAINNET_MP_MGR_V14, MAINNET_BSV_V14) == "v1.4_6arg"
    )
    assert (
        forecaster.classify_megapool_abi_version(_addr(0x141), MAINNET_BSV_V14)
        == "upgraded_check_v141_gloas_abi"
    )
    assert (
        forecaster.classify_megapool_abi_version(MAINNET_MP_MGR_V14, _addr(0x142))
        == "upgraded_check_v141_gloas_abi"
    )
    snap = _make_block_26759050_snapshot()
    snap["rocket_storage"]["beacon_state_verifier_address"] = _addr(0x1410)
    report = forecaster.build_saturn_exit_settlement_forecast_report(snapshot=snap)
    assert forecaster.verify_saturn_exit_settlement_forecast_report(report) is True
    assert report["rocket_storage"]["abi_version"] == "upgraded_check_v141_gloas_abi"
    assert report["rocket_storage"]["is_v14_6arg"] is False
    assert report["summary"]["abi_version"] == "upgraded_check_v141_gloas_abi"


# ---------------------------------------------------------------------------
# 3. Exact Saturn-1 _calculateCapitalDispersal & Edge-Case Math
# ---------------------------------------------------------------------------


def test_capital_dispersal_standard_and_queued_validators_match_zero_wei() -> None:
    # Standard all-staked Megapool (0x39c3911c: 698 active, 2792 ETH bond).
    r_std = forecaster.calculate_saturn_capital_dispersal(
        active_validator_count=698,
        node_bond_wei=2_792 * ETH,
    )
    assert r_std.node_share_wei == 4 * ETH
    assert r_std.user_share_wei == 28 * ETH
    assert r_std.to_node_eth_wei == 4 * ETH
    assert r_std.to_user_eth_wei == 28 * ETH
    assert r_std.incurs_shortfall is False
    assert r_std.to_node_eth_wei + r_std.to_user_eth_wei == 32 * ETH

    # Mixed staked + queued Megapool (0x5061840c: 64 active, 32 ETH staked bond + 224 ETH queued).
    r_inferred = forecaster.calculate_saturn_capital_dispersal(
        active_validator_count=64,
        node_bond_wei=32 * ETH,
    )
    r_explicit = forecaster.calculate_saturn_capital_dispersal(
        active_validator_count=64,
        node_bond_wei=32 * ETH,
        node_queued_bond_wei=224 * ETH,
    )
    assert r_inferred == r_explicit
    assert r_inferred.node_share_wei == 4 * ETH
    assert r_inferred.to_user_eth_wei == 28 * ETH


def test_capital_dispersal_explicit_underbonded_depleted_and_overbonded() -> None:
    # Explicitly under-bonded (zero queued bond, nodeBond < newBondRequirement -> nodeShare = 0).
    r_under = forecaster.calculate_saturn_capital_dispersal(
        active_validator_count=10,
        node_bond_wei=20 * ETH,
        node_queued_bond_wei=0,
    )
    assert r_under.node_share_wei == 0
    assert r_under.to_node_eth_wei == 0
    assert r_under.to_user_eth_wei == 32 * ETH

    # Depleted nodeBond (2 ETH < 4 ETH -> clamped to nodeBond).
    r_depleted = forecaster.calculate_saturn_capital_dispersal(
        active_validator_count=10,
        node_bond_wei=2 * ETH,
    )
    assert r_depleted.node_share_wei == 2 * ETH
    assert r_depleted.to_node_eth_wei == 2 * ETH
    assert r_depleted.to_user_eth_wei == 30 * ETH
    assert r_depleted.new_node_bond_wei == 0

    # Zero nodeBond -> 100% to user.
    r_zero = forecaster.calculate_saturn_capital_dispersal(
        active_validator_count=5,
        node_bond_wei=0,
    )
    assert r_zero.node_share_wei == 0
    assert r_zero.to_user_eth_wei == 32 * ETH

    # Over-bonded last validator (1 active, 8 ETH bond -> nodeShare = 8 ETH, userShare = 24 ETH).
    r_over = forecaster.calculate_saturn_capital_dispersal(
        active_validator_count=1,
        node_bond_wei=8 * ETH,
    )
    assert r_over.node_share_wei == 8 * ETH
    assert r_over.to_node_eth_wei == 8 * ETH
    assert r_over.to_user_eth_wei == 24 * ETH


def test_capital_dispersal_debt_repayment_single_and_multi_exit() -> None:
    # Single exit with debt < node_share.
    r_small_debt = forecaster.calculate_saturn_capital_dispersal(
        active_validator_count=10,
        node_bond_wei=40 * ETH,
        debt_wei=15 * 10**17,  # 1.5 ETH
    )
    assert r_small_debt.debt_repaid_eth_wei == 15 * 10**17
    assert r_small_debt.to_node_eth_wei == 25 * 10**17
    assert r_small_debt.to_user_eth_wei == 295 * 10**17
    assert r_small_debt.remaining_debt_wei == 0
    assert r_small_debt.to_node_eth_wei + r_small_debt.to_user_eth_wei == 32 * ETH

    # Multi-exit sequential settlement with 10 ETH debt across 3 exits:
    # Exit 1: to_user=32, to_node=0, debt 10->6
    # Exit 2: to_user=32, to_node=0, debt 6->2
    # Exit 3: to_user=30, to_node=2, debt 2->0
    sim = forecaster.simulate_megapool_exit_settlement(
        active_validator_count=10,
        exiting_validator_count=3,
        node_bond_wei=40 * ETH,
        debt_wei=10 * ETH,
    )
    assert sim["per_validator_to_user_eth_wei"] == 32 * ETH
    assert sim["per_validator_node_share_eth_wei"] == 0
    assert sim["per_validator_debt_repaid_eth_wei"] == 4 * ETH
    assert sim["total_exiting_to_user_eth_wei"] == 94 * ETH
    assert sim["total_exiting_to_node_eth_wei"] == 2 * ETH
    assert sim["total_exiting_debt_repaid_eth_wei"] == 10 * ETH
    assert sim["remaining_debt_after_exits_wei"] == 0
    assert sim["total_exiting_to_user_eth_wei"] + sim["total_exiting_to_node_eth_wei"] == 96 * ETH


def test_capital_dispersal_slashing_shortfall_and_surplus_withdrawal() -> None:
    # Minor slashing (2 ETH < 4 ETH node_share): node absorbs 100%, user still gets 28 ETH.
    r_minor = forecaster.calculate_saturn_capital_dispersal(
        active_validator_count=64,
        node_bond_wei=32 * ETH,
        slashing_shortfall_wei=2 * ETH,
    )
    assert r_minor.shortfall_wei == 2 * ETH
    assert r_minor.to_node_eth_wei == 2 * ETH
    assert r_minor.to_user_eth_wei == 28 * ETH
    assert r_minor.incurs_shortfall is False
    assert r_minor.new_debt_incurred_eth_wei == 0
    assert r_minor.to_node_eth_wei + r_minor.to_user_eth_wei == 30 * ETH

    # Minor slashing (1.5 ETH) + pre-existing debt (5 ETH): remaining 2.5 ETH to_node repays debt.
    r_minor_debt = forecaster.calculate_saturn_capital_dispersal(
        active_validator_count=10,
        node_bond_wei=40 * ETH,
        debt_wei=5 * ETH,
        slashing_shortfall_wei=15 * 10**17,
    )
    assert r_minor_debt.to_node_eth_wei == 0
    assert r_minor_debt.to_user_eth_wei == 305 * 10**17
    assert r_minor_debt.debt_repaid_eth_wei == 25 * 10**17
    assert r_minor_debt.remaining_debt_wei == 25 * 10**17
    assert r_minor_debt.incurs_shortfall is False

    # Severe slashing (6 ETH > 4 ETH node_share): wipes node_share, reduces to_user to 26 ETH,
    # creates 2 ETH new debt, sets incurs_shortfall=True (triggers 6750-epoch shortfall delay!).
    r_severe = forecaster.calculate_saturn_capital_dispersal(
        active_validator_count=10,
        node_bond_wei=40 * ETH,
        debt_wei=1 * ETH,
        slashing_shortfall_wei=6 * ETH,
    )
    assert r_severe.shortfall_wei == 6 * ETH
    assert r_severe.to_node_eth_wei == 0
    assert r_severe.to_user_eth_wei == 26 * ETH
    assert r_severe.new_debt_incurred_eth_wei == 2 * ETH
    assert r_severe.remaining_debt_wei == 3 * ETH
    assert r_severe.incurs_shortfall is True
    assert r_severe.to_node_eth_wei + r_severe.to_user_eth_wei == 26 * ETH

    # Surplus withdrawal (32.5 ETH > 32 ETH): extra goes to user.
    r_surplus = forecaster.calculate_saturn_capital_dispersal(
        active_validator_count=10,
        node_bond_wei=40 * ETH,
        withdrawal_balance_wei=325 * 10**17,
    )
    assert r_surplus.to_node_eth_wei == 4 * ETH
    assert r_surplus.to_user_eth_wei == 285 * 10**17
    assert r_surplus.incurs_shortfall is False

    # Mutually exclusive slashing/withdrawal arguments rejected.
    with pytest.raises(ValueError, match="at most one"):
        forecaster.calculate_saturn_capital_dispersal(
            active_validator_count=10,
            node_bond_wei=40 * ETH,
            withdrawal_balance_wei=30 * ETH,
            slashing_shortfall_wei=2 * ETH,
        )


def test_zero_active_zero_exiting_and_regime_band_boundaries() -> None:
    sim_zero_active = forecaster.simulate_megapool_exit_settlement(
        active_validator_count=0,
        exiting_validator_count=0,
        node_bond_wei=0,
        debt_wei=5 * ETH,
    )
    assert sim_zero_active["per_validator_to_user_eth_wei"] == 0
    assert sim_zero_active["total_exiting_to_user_eth_wei"] == 0
    assert sim_zero_active["remaining_debt_after_exits_wei"] == 5 * ETH

    assert forecaster.classify_single_exit_regime_band(24 * ETH) == "dual_deep_sequential_2tx_zone"
    assert forecaster.classify_single_exit_regime_band(24 * ETH - 1) == "ekubo_direct_zone"
    assert forecaster.classify_single_exit_regime_band(1 * ETH) == "ekubo_direct_zone"
    assert forecaster.classify_single_exit_regime_band(1 * ETH - 1) == "below_min_profitable"
    assert forecaster.classify_single_exit_regime_band(0) == "below_min_profitable"


# ---------------------------------------------------------------------------
# 4. Collateral Buffer Scenarios (targetCollateralRate == 0, Partial, Excess)
# ---------------------------------------------------------------------------


def test_target_collateral_rate_zero_full_sweep_scenario() -> None:
    """When targetCollateralRate == 0 (RPIP-71 style), 100% of toUser sweeps to DepositPool."""
    snap = _make_block_26759050_snapshot()
    snap["protocol_settings"]["target_collateral_rate_wad"] = "0"
    report = forecaster.build_saturn_exit_settlement_forecast_report(snapshot=snap)

    assert forecaster.verify_saturn_exit_settlement_forecast_report(report) is True
    cb = report["collateral_buffer"]
    assert cb["target_collateral_eth_wei"] == "0"
    assert cb["collateral_shortfall_eth_wei"] == "0"
    assert cb["collateral_excess_above_target_eth_wei"] == "1"
    assert cb["buffer_accepts_direct_retention"] is False

    summary = report["summary"]
    assert int(summary["total_exiting_to_user_eth_wei"], 10) == 1_932 * ETH
    assert summary["aggregate_retained_burnable_eth_wei"] == "0"
    assert int(summary["aggregate_swept_to_deposit_pool_eth_wei"], 10) == 1_932 * ETH
    assert summary["remaining_collateral_shortfall_after_exits_wei"] == "0"
    assert summary["aggregate_bypasses_deposit_pool_queue"] is False
    for row in report["megapools"]:
        assert row["cumulative_retained_burnable_eth_wei"] == "0"
        assert (
            row["cumulative_swept_to_deposit_pool_eth_wei"] == row["total_exiting_to_user_eth_wei"]
        )
        assert row["bypasses_deposit_pool_queue"] is False


def test_partial_retention_partial_sweep_and_nonzero_dp_excess() -> None:
    snap = _make_block_26759050_snapshot()
    # Set target_collateral_rate_wad so target_collateral ~ 500 ETH (< 1,932 ETH aggregate,
    # > 280 ETH / 224 ETH / 28 ETH individual smaller Megapools, < 1,400 ETH whale Megapool).
    snap["collateral_state"]["reth_total_supply_eth_value_wei"] = str(50_000 * ETH)
    snap["protocol_settings"]["target_collateral_rate_wad"] = str(10**16)  # 1% => 500 ETH
    # Also test non-zero DepositPool excess (300 ETH bal - (100 ETH mq + 50 ETH req) = 150 ETH).
    snap["deposit_pool_state"]["deposit_pool_balance_wei"] = str(300 * ETH)
    snap["deposit_pool_state"]["minipool_queue_effective_capacity_wei"] = str(100 * ETH)
    snap["deposit_pool_state"]["requested_total_wei"] = str(50 * ETH)
    snap["deposit_pool_state"]["deposit_pool_excess_balance_wei"] = str(150 * ETH)
    snap["collateral_state"]["reth_contract_eth_balance_wei"] = str(10 * ETH)
    snap["collateral_state"]["reth_total_collateral_wei"] = str(160 * ETH)
    snap["collateral_state"]["reth_collateral_rate_wad"] = str((ETH * 10 * ETH) // (50_000 * ETH))

    report = forecaster.build_saturn_exit_settlement_forecast_report(snapshot=snap)
    assert forecaster.verify_saturn_exit_settlement_forecast_report(report) is True

    cb = report["collateral_buffer"]
    assert int(cb["target_collateral_eth_wei"], 10) == 500 * ETH
    assert int(cb["collateral_shortfall_eth_wei"], 10) == 490 * ETH
    assert int(cb["immediately_burnable_eth_wei"], 10) == 160 * ETH

    dpq = report["deposit_pool_queue"]
    assert int(dpq["queue_total_demand_wei"], 10) == 150 * ETH
    assert int(dpq["expected_dp_excess_wei"], 10) == 150 * ETH
    assert dpq["queue_deficit_to_excess_wei"] == "0"
    assert dpq["deposit_pool_is_queue_locked"] is False

    summary = report["summary"]
    assert int(summary["aggregate_retained_burnable_eth_wei"], 10) == 490 * ETH
    assert int(summary["aggregate_swept_to_deposit_pool_eth_wei"], 10) == (1_932 - 490) * ETH
    assert summary["remaining_collateral_shortfall_after_exits_wei"] == "0"
    assert summary["aggregate_bypasses_deposit_pool_queue"] is False

    by_mp = {r["megapool"]: r for r in report["megapools"]}
    assert by_mp[MP_39C3]["bypasses_deposit_pool_queue"] is False
    assert int(by_mp[MP_39C3]["cumulative_retained_burnable_eth_wei"], 10) == 490 * ETH
    assert int(by_mp[MP_39C3]["cumulative_swept_to_deposit_pool_eth_wei"], 10) == 910 * ETH
    assert by_mp[MP_0010]["bypasses_deposit_pool_queue"] is True
    assert by_mp[MP_3FE4]["bypasses_deposit_pool_queue"] is True
    assert by_mp[MP_5061]["bypasses_deposit_pool_queue"] is True


def test_builder_rejects_broken_conservation_and_dp_excess_identity() -> None:
    snap_bad_col = _make_block_26759050_snapshot()
    snap_bad_col["collateral_state"]["reth_total_collateral_wei"] = "2"
    with pytest.raises(ValueError, match="rETH collateral conservation failed"):
        forecaster.build_saturn_exit_settlement_forecast_report(snapshot=snap_bad_col)

    snap_bad_dp = _make_block_26759050_snapshot()
    snap_bad_dp["deposit_pool_state"]["deposit_pool_excess_balance_wei"] = "1"
    snap_bad_dp["collateral_state"]["reth_total_collateral_wei"] = "2"
    with pytest.raises(ValueError, match="DepositPool excess identity failed"):
        forecaster.build_saturn_exit_settlement_forecast_report(snapshot=snap_bad_dp)

    snap_bad_exit = _make_block_26759050_snapshot()
    snap_bad_exit["megapools"][MP_5061]["exiting_validator_count"] = 65
    with pytest.raises(ValueError, match="exiting_validator_count"):
        forecaster.build_saturn_exit_settlement_forecast_report(snapshot=snap_bad_exit)

    snap_float = _make_block_26759050_snapshot()
    snap_float["base_fee_wei"] = 1.5
    with pytest.raises(ValueError, match="float"):
        forecaster.build_saturn_exit_settlement_forecast_report(snapshot=snap_float)


# ---------------------------------------------------------------------------
# 5. Multicall3 Batch 1 & Batch 2 ABI Codec & Guard Failures
# ---------------------------------------------------------------------------


def test_multicall3_batch1_and_batch2_roundtrip_and_optional_node_balance() -> None:
    snap = _make_block_26759050_snapshot()
    mps = [MP_5061, MP_0010, MP_39C3, MP_3FE4]
    sorted_mps, b1_calls = forecaster.build_exit_settlement_batch1_calls(mps)
    assert sorted_mps == [MP_0010, MP_39C3, MP_3FE4, MP_5061]
    assert len(b1_calls) == 16 + 7 * 4

    b1_hex = _encode_batch1_from_snapshot(snap, megapool_addrs=sorted_mps)
    b1 = forecaster.decode_exit_settlement_batch1_result(
        b1_hex,
        megapool_addresses=sorted_mps,
        expected_block_number=BLOCK_26759050,
        expected_parent_hash=snap["parent_hash"],
    )
    assert b1["rocket_storage"]["rocket_deposit_pool_address"] == MAINNET_DP_ADDR
    assert b1["requested_total_wei"] == 22_464 * ETH
    assert b1["megapools"][MP_39C3]["exiting_validator_count"] == 50

    b2_calls = forecaster.build_exit_settlement_batch2_calls(
        rocket_deposit_pool_address=b1["rocket_storage"]["rocket_deposit_pool_address"],
        rocket_minipool_queue_address=b1["rocket_storage"]["rocket_minipool_queue_address"],
        rocket_dao_settings_network_address=b1["rocket_storage"][
            "rocket_dao_settings_network_address"
        ],
        rocket_dao_settings_megapool_address=b1["rocket_storage"][
            "rocket_dao_settings_megapool_address"
        ],
        rocket_dao_settings_deposit_address=b1["rocket_storage"][
            "rocket_dao_settings_deposit_address"
        ],
        reth_total_supply_wei=b1["reth_total_supply_wei"],
    )
    assert len(b2_calls) == 16

    # Verify optional getNodeBalance() allowFailure=True degrades cleanly to None.
    b2_hex_no_node = _encode_batch2_from_snapshot(snap, node_bal_ok=False)
    b2 = forecaster.decode_exit_settlement_batch2_result(
        b2_hex_no_node,
        expected_block_number=BLOCK_26759050,
        expected_parent_hash=snap["parent_hash"],
        batch1=b1,
    )
    assert b2["deposit_pool_node_balance_wei"] is None
    assert b2["reth_total_supply_eth_value_wei"] == BLOCK_26759050_RETH_SUPPLY_ETH_VAL


def test_multicall3_batch1_and_batch2_guard_and_decode_failures() -> None:
    snap = _make_block_26759050_snapshot()
    mps = sorted(snap["megapools"])
    b1_valid = forecaster.decode_exit_settlement_batch1_result(
        _encode_batch1_from_snapshot(snap, megapool_addrs=mps),
        megapool_addresses=mps,
        expected_block_number=BLOCK_26759050,
        expected_parent_hash=snap["parent_hash"],
    )

    with pytest.raises(forecaster.ElMulticallDecodeError, match="chain_id"):
        forecaster.decode_exit_settlement_batch1_result(
            _encode_batch1_from_snapshot(snap, megapool_addrs=mps, chain_id_override=10),
            megapool_addresses=mps,
            expected_block_number=BLOCK_26759050,
            expected_parent_hash=snap["parent_hash"],
        )

    with pytest.raises(forecaster.ElMulticallDecodeError, match="block_number drift"):
        forecaster.decode_exit_settlement_batch1_result(
            _encode_batch1_from_snapshot(
                snap, megapool_addrs=mps, block_override=BLOCK_26759050 + 1
            ),
            megapool_addresses=mps,
            expected_block_number=BLOCK_26759050,
            expected_parent_hash=snap["parent_hash"],
        )

    with pytest.raises(forecaster.ElMulticallDecodeError, match="reorg/parent_hash drift"):
        forecaster.decode_exit_settlement_batch1_result(
            _encode_batch1_from_snapshot(
                snap, megapool_addrs=mps, parent_override=_hash32("reorg-parent")
            ),
            megapool_addresses=mps,
            expected_block_number=BLOCK_26759050,
            expected_parent_hash=snap["parent_hash"],
        )

    with pytest.raises(forecaster.ElMulticallDecodeError, match="upper 12 padding"):
        forecaster.decode_exit_settlement_batch1_result(
            _encode_batch1_from_snapshot(snap, megapool_addrs=mps, dirty_addr_idx=3),
            megapool_addresses=mps,
            expected_block_number=BLOCK_26759050,
            expected_parent_hash=snap["parent_hash"],
        )

    with pytest.raises(forecaster.ElMulticallDecodeError, match="non-canonical ABI bool"):
        forecaster.decode_exit_settlement_batch2_result(
            _encode_batch2_from_snapshot(snap, deposit_enabled_raw=2),
            expected_block_number=BLOCK_26759050,
            expected_parent_hash=snap["parent_hash"],
            batch1=b1_valid,
        )

    with pytest.raises(forecaster.ElMulticallDecodeError, match="rETH collateral conservation"):
        forecaster.decode_exit_settlement_batch2_result(
            _encode_batch2_from_snapshot(snap, dp_excess_override=5),
            expected_block_number=BLOCK_26759050,
            expected_parent_hash=snap["parent_hash"],
            batch1=b1_valid,
        )

    with pytest.raises(forecaster.ElMulticallDecodeError, match="batch2 subcall"):
        forecaster.decode_exit_settlement_batch2_result(
            _encode_batch2_from_snapshot(snap, subcall_fail_idx=7),
            expected_block_number=BLOCK_26759050,
            expected_parent_hash=snap["parent_hash"],
            batch1=b1_valid,
        )


# ---------------------------------------------------------------------------
# 6. CL Unlock Calendar & Joint Watch Joins
# ---------------------------------------------------------------------------


def test_cl_unlock_calendar_and_joint_watch_joins(tmp_path: Path) -> None:
    snap = _make_block_26759050_snapshot()
    cal_rep, joint_rep = _build_verified_cl_artifacts(tmp_path)

    rep_cal = forecaster.build_saturn_exit_settlement_forecast_report(
        snapshot=snap,
        optional_unlock_calendar=cal_rep,
    )
    assert forecaster.verify_saturn_exit_settlement_forecast_report(rep_cal) is True
    assert rep_cal["provenance"]["cl_source_schema"] == cal.CALENDAR_SCHEMA
    assert rep_cal["provenance"]["cl_source_sha256"] == cal_rep["report_sha256"]
    # Ordered earliest unlock first: Jan12 (MP_3FE4), Jan14 (MP_39C3), Jan16 (MP_0010), Slashed.
    assert [r["megapool"] for r in rep_cal["megapools"]] == [MP_3FE4, MP_39C3, MP_0010, MP_5061]
    assert rep_cal["summary"]["earliest_cl_megapool"] == MP_3FE4
    assert rep_cal["summary"]["earliest_cl_unlock_utc"] is not None
    assert rep_cal["summary"]["earliest_cl_seconds_until_unlock"] > 0

    rep_joint = forecaster.build_saturn_exit_settlement_forecast_report(
        snapshot=snap,
        optional_joint_watch=joint_rep,
    )
    assert forecaster.verify_saturn_exit_settlement_forecast_report(rep_joint) is True
    assert rep_joint["provenance"]["cl_source_schema"] == joint.JOINT_WATCH_SCHEMA
    assert rep_joint["provenance"]["cl_source_sha256"] == joint_rep["report_sha256"]
    assert [r["megapool"] for r in rep_joint["megapools"]] == [MP_3FE4, MP_39C3, MP_0010, MP_5061]
    assert rep_joint["summary"]["earliest_cl_megapool"] == MP_3FE4

    # Reject combining both CL artifacts.
    with pytest.raises(ValueError, match="cannot combine"):
        forecaster.build_saturn_exit_settlement_forecast_report(
            snapshot=snap,
            optional_joint_watch=joint_rep,
            optional_unlock_calendar=cal_rep,
        )

    # Reject tampered CL artifact.
    bad_joint = copy.deepcopy(joint_rep)
    bad_joint["summary"]["tracked_megapool_count"] = 99
    with pytest.raises(ValueError, match="failed fail-closed verification"):
        forecaster.build_saturn_exit_settlement_forecast_report(
            snapshot=snap,
            optional_joint_watch=bad_joint,
        )


# ---------------------------------------------------------------------------
# 7. Comprehensive 36-Case Fail-Closed Tamper Matrix
# ---------------------------------------------------------------------------


def _tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]]:
    def _reseal(
        mutator: Callable[[dict[str, Any]], Any],
    ) -> Callable[[dict[str, Any]], dict[str, Any]]:
        def _apply(rep: dict[str, Any]) -> dict[str, Any]:
            d = copy.deepcopy(rep)
            mutator(d)
            return forecaster.seal_saturn_exit_settlement_forecast_report(d)

        return _apply

    def _raw(
        mutator: Callable[[dict[str, Any]], Any],
    ) -> Callable[[dict[str, Any]], dict[str, Any]]:
        def _apply(rep: dict[str, Any]) -> dict[str, Any]:
            d = copy.deepcopy(rep)
            mutator(d)
            return d

        return _apply

    return [
        ("wrong_schema", _reseal(lambda d: d.__setitem__("schema", "oasis.wrong.v1"))),
        ("wrong_disclaimer", _reseal(lambda d: d.__setitem__("disclaimer", "tampered"))),
        ("extra_root_key", _reseal(lambda d: d.__setitem__("extra", 1))),
        ("missing_root_key", _reseal(lambda d: d.pop("disclaimer"))),
        ("raw_sha256_mismatch", _raw(lambda d: d.__setitem__("report_sha256", "0" * 64))),
        ("unlock_execution_eligible", _reseal(lambda d: d.__setitem__("execution_eligible", True))),
        ("unlock_release_permitted", _reseal(lambda d: d.__setitem__("release_permitted", True))),
        (
            "unlock_promotion_evaluated",
            _reseal(lambda d: d.__setitem__("promotion_evaluated", True)),
        ),
        (
            "unlock_direct_5bps_gate",
            _reseal(lambda d: d.__setitem__("counts_toward_direct_5bps_gate", True)),
        ),
        ("unlock_shadow_only", _reseal(lambda d: d.__setitem__("shadow_only", False))),
        ("unlock_observation_only", _reseal(lambda d: d.__setitem__("observation_only", False))),
        ("nonzero_rpc_cost", _reseal(lambda d: d.__setitem__("rpc_cost_usd_micros", 1))),
        (
            "nested_float_raw",
            _raw(lambda d: d["provenance"].__setitem__("block_number", 26759050.0)),
        ),
        ("wrong_chain_id", _reseal(lambda d: d["provenance"].__setitem__("chain_id", 10))),
        (
            "offline_nonzero_requests",
            _reseal(lambda d: d["provenance"].__setitem__("el_requests_used", 1)),
        ),
        (
            "offline_with_rpc_url",
            _reseal(
                lambda d: d["provenance"].__setitem__(
                    "rpc_url_redacted", "https://ethereum-rpc.publicnode.com"
                )
            ),
        ),
        (
            "tampered_binding_sha",
            _reseal(lambda d: d["provenance"].__setitem__("forecast_binding_sha256", "a" * 64)),
        ),
        (
            "tampered_block_utc",
            _reseal(lambda d: d["provenance"].__setitem__("block_utc", "2020-01-01T00:00:00Z")),
        ),
        (
            "tampered_abi_version",
            _reseal(
                lambda d: d["rocket_storage"].__setitem__(
                    "abi_version", "upgraded_check_v141_gloas_abi"
                )
            ),
        ),
        (
            "tampered_is_v14_6arg",
            _reseal(lambda d: d["rocket_storage"].__setitem__("is_v14_6arg", False)),
        ),
        (
            "tampered_no_exclusive_seconds",
            _reseal(
                lambda d: d["protocol_settings"].__setitem__("no_exclusive_window_seconds", 604_801)
            ),
        ),
        (
            "tampered_shortfall_delay_seconds",
            _reseal(
                lambda d: d["protocol_settings"].__setitem__("shortfall_delay_seconds", 2_592_001)
            ),
        ),
        (
            "broken_reth_collateral_conservation",
            _reseal(lambda d: d["collateral_buffer"].__setitem__("reth_total_collateral_wei", "2")),
        ),
        (
            "tampered_target_collateral_wei",
            _reseal(
                lambda d: d["collateral_buffer"].__setitem__(
                    "target_collateral_eth_wei", str(BLOCK_26759050_EXPECTED_TARGET_COL + 1)
                )
            ),
        ),
        (
            "tampered_collateral_shortfall_wei",
            _reseal(
                lambda d: d["collateral_buffer"].__setitem__(
                    "collateral_shortfall_eth_wei", str(BLOCK_26759050_EXPECTED_SHORTFALL - 1)
                )
            ),
        ),
        (
            "broken_dp_excess_identity",
            _reseal(
                lambda d: (
                    d["deposit_pool_queue"].__setitem__("deposit_pool_excess_balance_wei", "1"),
                    d["collateral_buffer"].__setitem__("deposit_pool_excess_balance_wei", "1"),
                    d["collateral_buffer"].__setitem__("reth_total_collateral_wei", "2"),
                    d["collateral_buffer"].__setitem__("immediately_burnable_eth_wei", "2"),
                )
            ),
        ),
        (
            "tampered_queue_total_demand",
            _reseal(
                lambda d: d["deposit_pool_queue"].__setitem__(
                    "queue_total_demand_wei", str(22_464 * ETH + 1)
                )
            ),
        ),
        (
            "tampered_queue_deficit",
            _reseal(
                lambda d: d["deposit_pool_queue"].__setitem__("queue_deficit_to_excess_wei", "0")
            ),
        ),
        (
            "tampered_mp_total_to_user",
            _reseal(
                lambda d: d["megapools"][0].__setitem__(
                    "total_exiting_to_user_eth_wei", str(280 * ETH + 1)
                )
            ),
        ),
        (
            "tampered_mp_retained_burnable",
            _reseal(
                lambda d: d["megapools"][0].__setitem__(
                    "cumulative_retained_burnable_eth_wei", str(280 * ETH - 1)
                )
            ),
        ),
        (
            "tampered_mp_bypasses_queue_flag",
            _reseal(lambda d: d["megapools"][0].__setitem__("bypasses_deposit_pool_queue", False)),
        ),
        (
            "tampered_mp_regime_band",
            _reseal(
                lambda d: d["megapools"][0].__setitem__(
                    "single_exit_regime_band", "ekubo_direct_zone"
                )
            ),
        ),
        (
            "tampered_mp_sort_order",
            _reseal(lambda d: d["megapools"].reverse()),
        ),
        (
            "tampered_summary_exiting_count",
            _reseal(lambda d: d["summary"].__setitem__("total_exiting_validator_count", 70)),
        ),
        (
            "tampered_summary_agg_retained",
            _reseal(
                lambda d: d["summary"].__setitem__(
                    "aggregate_retained_burnable_eth_wei", str(1_932 * ETH - 1)
                )
            ),
        ),
        (
            "tampered_cl_field_when_no_cl_source",
            _reseal(
                lambda d: d["megapools"][0].__setitem__("cl_lifecycle_state", "exiting_scheduled")
            ),
        ),
    ]


@pytest.mark.parametrize(
    ("name", "mutator"), _tamper_cases(), ids=lambda x: x if isinstance(x, str) else ""
)
def test_fail_closed_tamper_matrix(
    name: str,
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    report = forecaster.build_saturn_exit_settlement_forecast_report(
        snapshot=_make_block_26759050_snapshot()
    )
    assert forecaster.verify_saturn_exit_settlement_forecast_report(report) is True
    tampered = mutator(report)
    assert forecaster.verify_saturn_exit_settlement_forecast_report(tampered) is False, (
        f"tamper case {name} was not rejected"
    )
    with pytest.raises(ValueError, match="unverified"):
        forecaster.render_saturn_exit_settlement_forecast_markdown(tampered)


def test_live_report_tamper_rejects_bad_evidence_and_unredacted_url() -> None:
    snap = _make_block_26759050_snapshot()
    ev = [
        {
            "id": i,
            "stage": stg,
            "method": meth,
            "status_code": 200,
            "request_sha256": sha256_hex(f"req-{i}".encode()),
            "response_sha256": sha256_hex(f"resp-{i}".encode()),
        }
        for i, (stg, meth) in enumerate(forecaster.LIVE_EVIDENCE_STAGE_SEQUENCE, start=1)
    ]
    live_rep = forecaster.build_saturn_exit_settlement_forecast_report(
        snapshot=snap,
        capture_mode=forecaster.CAPTURE_MODE_LIVE_EL_PROBE,
        el_requests_used=3,
        rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        rpc_evidence=ev,
    )
    assert forecaster.verify_saturn_exit_settlement_forecast_report(live_rep) is True

    bad_url = copy.deepcopy(live_rep)
    bad_url["provenance"]["rpc_url_redacted"] = "https://rpc.example.com?apiKey=secret"
    assert (
        forecaster.verify_saturn_exit_settlement_forecast_report(
            forecaster.seal_saturn_exit_settlement_forecast_report(bad_url)
        )
        is False
    )

    bad_req_cnt = copy.deepcopy(live_rep)
    bad_req_cnt["provenance"]["el_requests_used"] = 2
    assert (
        forecaster.verify_saturn_exit_settlement_forecast_report(
            forecaster.seal_saturn_exit_settlement_forecast_report(bad_req_cnt)
        )
        is False
    )


# ---------------------------------------------------------------------------
# 8. CLI End-to-End Offline, CL-Join, Mocked-RPC Live, & Security Preflight Tests
# ---------------------------------------------------------------------------


def _load_json_dict(path: Path) -> dict[str, Any]:
    doc = forecaster.strict_json_loads(path.read_bytes())
    assert isinstance(doc, dict)
    return doc


def test_cli_offline_replay_and_megapool_subset_and_cl_joins(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snap = _make_block_26759050_snapshot()
    snap_path = tmp_path.joinpath("b26759050_snap.json")
    snap_path.write_bytes(canonical_json(snap) + b"\n")

    # Full offline replay with markdown output.
    out_json = tmp_path.joinpath("out_full.json")
    out_md = tmp_path.joinpath("out_full.md")
    rc = cli.main(
        [
            "--offline-snapshot-json",
            str(snap_path),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    stdout_obj = json.loads(capsys.readouterr().out)
    assert stdout_obj["total_exiting_validator_count"] == 69
    assert int(stdout_obj["total_exiting_to_user_eth_wei"], 10) == 1_932 * ETH
    assert stdout_obj["aggregate_bypasses_deposit_pool_queue"] is True
    assert stdout_obj["el_requests_used"] == 0
    loaded = _load_json_dict(out_json)
    assert forecaster.verify_saturn_exit_settlement_forecast_report(loaded) is True
    assert "1,932.000000 ETH" in out_md.read_text(encoding="utf-8")

    # Subset --megapool filtering (mixed-case input normalized to lowercase).
    out_sub = tmp_path.joinpath("out_sub.json")
    rc_sub = cli.main(
        [
            "--offline-snapshot-json",
            str(snap_path),
            "--megapool",
            MP_39C3.upper().replace("0X", "0x"),
            "--megapool",
            MP_5061,
            "--output-json",
            str(out_sub),
        ]
    )
    assert rc_sub == 0
    sub_doc = _load_json_dict(out_sub)
    assert forecaster.verify_saturn_exit_settlement_forecast_report(sub_doc) is True
    assert sub_doc["summary"]["tracked_megapool_count"] == 2
    assert sub_doc["summary"]["total_exiting_validator_count"] == 51
    assert int(sub_doc["summary"]["total_exiting_to_user_eth_wei"], 10) == 1_428 * ETH

    # Offline replay with --from-unlock-calendar-json and --from-joint-watch-json.
    cal_rep, joint_rep = _build_verified_cl_artifacts(tmp_path)
    cal_path = tmp_path.joinpath("cal.json")
    cal_path.write_bytes(canonical_json(cal_rep) + b"\n")
    joint_path = tmp_path.joinpath("joint.json")
    joint_path.write_bytes(canonical_json(joint_rep) + b"\n")

    out_cal = tmp_path.joinpath("out_cal.json")
    assert (
        cli.main(
            [
                "--offline-snapshot-json",
                str(snap_path),
                "--from-unlock-calendar-json",
                str(cal_path),
                "--output-json",
                str(out_cal),
            ]
        )
        == 0
    )
    cal_out_doc = _load_json_dict(out_cal)
    assert forecaster.verify_saturn_exit_settlement_forecast_report(cal_out_doc) is True
    assert cal_out_doc["summary"]["earliest_cl_megapool"] == MP_3FE4

    out_joint = tmp_path.joinpath("out_joint.json")
    assert (
        cli.main(
            [
                "--offline-snapshot-json",
                str(snap_path),
                "--from-joint-watch-json",
                str(joint_path),
                "--output-json",
                str(out_joint),
            ]
        )
        == 0
    )
    joint_out_doc = _load_json_dict(out_joint)
    assert forecaster.verify_saturn_exit_settlement_forecast_report(joint_out_doc) is True
    assert joint_out_doc["summary"]["earliest_cl_megapool"] == MP_3FE4


def test_cli_live_3call_mocked_rpc_roundtrip_and_snapshot_replay(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    snap = _make_block_26759050_snapshot()
    call_log: list[dict[str, Any]] = []
    ledger_path = tmp_path.joinpath("live_ledger.sqlite3")
    saved_snap = tmp_path.joinpath("captured_snap.json")
    out_json = tmp_path.joinpath("live_out.json")
    out_md = tmp_path.joinpath("live_out.md")
    clock = _FakeClock()

    rc = cli.main(
        [
            "--live-el",
            "--block-number",
            str(BLOCK_26759050),
            "--ledger-path",
            str(ledger_path),
            "--max-requests",
            "4",
            "--megapool",
            MP_39C3,
            "--megapool",
            MP_3FE4,
            "--megapool",
            MP_0010,
            "--megapool",
            MP_5061,
            "--output-snapshot-json",
            str(saved_snap),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        http_post=_make_mock_rpc_post(snap, call_log=call_log),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc == 0
    assert len(call_log) == 3
    assert [c["method"] for c in call_log] == ["eth_getBlockByNumber", "eth_call", "eth_call"]

    # Verify original SQLite RpcBudget recorded exactly 3 requests.
    policy = BudgetPolicy(source=cli.SOURCE_ALIAS, max_requests=4, min_interval_ms=100)
    with RpcBudget(ledger_path, (policy,), read_only=True) as budget:
        assert budget.counts()[cli.SOURCE_ALIAS] == 3

    stdout_obj = json.loads(capsys.readouterr().out)
    assert stdout_obj["capture_mode"] == "live_el_probe"
    assert stdout_obj["el_requests_used"] == 3
    assert stdout_obj["total_exiting_validator_count"] == 69

    live_doc = _load_json_dict(out_json)
    assert forecaster.verify_saturn_exit_settlement_forecast_report(live_doc) is True
    assert live_doc["provenance"]["evidence_count"] == 3
    assert out_md.exists()

    # Deterministic offline replay of the captured snapshot matches binding & economics to 0 wei.
    replay_json = tmp_path.joinpath("replay_out.json")
    rc_replay = cli.main(
        [
            "--offline-snapshot-json",
            str(saved_snap),
            "--output-json",
            str(replay_json),
        ]
    )
    assert rc_replay == 0
    replay_doc = _load_json_dict(replay_json)
    assert forecaster.verify_saturn_exit_settlement_forecast_report(replay_doc) is True
    assert (
        replay_doc["provenance"]["forecast_binding_sha256"]
        == live_doc["provenance"]["forecast_binding_sha256"]
    )
    assert replay_doc["summary"] == live_doc["summary"]
    assert replay_doc["collateral_buffer"] == live_doc["collateral_buffer"]
    assert replay_doc["deposit_pool_queue"] == live_doc["deposit_pool_queue"]
    assert replay_doc["megapools"] == live_doc["megapools"]


@pytest.mark.parametrize(
    ("case", "kwargs", "expected_calls"),
    [
        ("http_429_call1", {"http_status_on_call": {1: 429}}, 1),
        ("http_500_call2", {"http_status_on_call": {2: 500}}, 2),
        ("json_rpc_error_call3", {"rpc_error_on_call": 3}, 3),
        ("reorg_parent_drift_batch2", {"batch2_parent_override": _hash32("reorg-b2")}, 3),
    ],
)
def test_cli_live_faults_zero_retries_and_no_output_written(
    tmp_path: Path,
    case: str,
    kwargs: dict[str, Any],
    expected_calls: int,
) -> None:
    snap = _make_block_26759050_snapshot()
    call_log: list[dict[str, Any]] = []
    ledger_path = tmp_path.joinpath(f"{case}.sqlite3")
    out_json = tmp_path.joinpath(f"{case}.json")
    clock = _FakeClock()

    rc = cli.main(
        [
            "--live-el",
            "--ledger-path",
            str(ledger_path),
            "--megapool",
            MP_39C3,
            "--output-json",
            str(out_json),
        ],
        http_post=_make_mock_rpc_post(snap, megapool_addrs=[MP_39C3], call_log=call_log, **kwargs),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc == 1
    assert len(call_log) == expected_calls
    assert not out_json.exists()


def test_cli_live_insufficient_ledger_quota_blocks_before_io(tmp_path: Path) -> None:
    snap = _make_block_26759050_snapshot()
    ledger_path = tmp_path.joinpath("exhausted.sqlite3")
    policy = BudgetPolicy(source=cli.SOURCE_ALIAS, max_requests=4, min_interval_ms=100)
    clock = _FakeClock()
    with RpcBudget(ledger_path, (policy,)) as budget:
        for _ in range(2):
            budget.reserve_now(cli.SOURCE_ALIAS, clock=clock)
            clock.sleep(150)

    call_log: list[dict[str, Any]] = []
    out_json = tmp_path.joinpath("blocked.json")
    rc = cli.main(
        [
            "--live-el",
            "--ledger-path",
            str(ledger_path),
            "--max-requests",
            "4",
            "--megapool",
            MP_39C3,
            "--output-json",
            str(out_json),
        ],
        http_post=_make_mock_rpc_post(snap, megapool_addrs=[MP_39C3], call_log=call_log),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc == 1
    assert len(call_log) == 0
    assert not out_json.exists()


def test_cli_preflight_security_refusals(tmp_path: Path) -> None:
    snap = _make_block_26759050_snapshot()
    snap_path = tmp_path.joinpath("snap.json")
    snap_path.write_bytes(canonical_json(snap) + b"\n")
    existing = tmp_path.joinpath("existing.json")
    existing.write_text("{}", encoding="utf-8")
    symlink_out = tmp_path.joinpath("sym.json")
    symlink_out.symlink_to(tmp_path.joinpath("target.json"))

    # Overwriting existing output refused.
    assert (
        cli.main(["--offline-snapshot-json", str(snap_path), "--output-json", str(existing)]) == 2
    )
    # Symlink output refused.
    assert (
        cli.main(["--offline-snapshot-json", str(snap_path), "--output-json", str(symlink_out)])
        == 2
    )
    # Input/output aliasing refused.
    assert (
        cli.main(["--offline-snapshot-json", str(snap_path), "--output-json", str(snap_path)]) == 2
    )
    # Combining --live-el and --offline-snapshot-json refused.
    assert (
        cli.main(
            [
                "--live-el",
                "--offline-snapshot-json",
                str(snap_path),
                "--ledger-path",
                str(tmp_path.joinpath("l.sqlite3")),
                "--megapool",
                MP_39C3,
                "--output-json",
                str(tmp_path.joinpath("o1.json")),
            ]
        )
        == 2
    )
    # Duplicate --megapool refused.
    assert (
        cli.main(
            [
                "--offline-snapshot-json",
                str(snap_path),
                "--megapool",
                MP_39C3,
                "--megapool",
                MP_39C3,
                "--output-json",
                str(tmp_path.joinpath("o2.json")),
            ]
        )
        == 2
    )
    # Credentialed RPC URL refused before any I/O.
    cred_url = "@".join(("https://" + ":".join(("acct", "tok")), "rpc.example.com"))
    assert (
        cli.main(
            [
                "--live-el",
                "--rpc-url",
                cred_url,
                "--ledger-path",
                str(tmp_path.joinpath("l2.sqlite3")),
                "--megapool",
                MP_39C3,
                "--output-json",
                str(tmp_path.joinpath("o3.json")),
            ]
        )
        == 2
    )
    # Offline mode rejects --block-number and --ledger-path.
    assert (
        cli.main(
            [
                "--offline-snapshot-json",
                str(snap_path),
                "--block-number",
                str(BLOCK_26759050),
                "--output-json",
                str(tmp_path.joinpath("o_blk.json")),
            ]
        )
        == 2
    )
    # Live mode without --ledger-path or without Megapool sources refused.
    assert (
        cli.main(
            [
                "--live-el",
                "--megapool",
                MP_39C3,
                "--output-json",
                str(tmp_path.joinpath("o_no_ledger.json")),
            ]
        )
        == 2
    )
    assert (
        cli.main(
            [
                "--live-el",
                "--ledger-path",
                str(tmp_path.joinpath("l3.sqlite3")),
                "--output-json",
                str(tmp_path.joinpath("o_no_mp.json")),
            ]
        )
        == 2
    )
    # Zero address rejected at arg-parse time.
    with pytest.raises(SystemExit):
        cli.main(
            [
                "--offline-snapshot-json",
                str(snap_path),
                "--megapool",
                "0x0000000000000000000000000000000000000000",
                "--output-json",
                str(tmp_path.joinpath("o4.json")),
            ]
        )


def test_redact_rpc_url_decode_block_header_and_empty_megapools() -> None:
    assert (
        cli.redact_rpc_url("https://ethereum-rpc.publicnode.com")
        == "https://ethereum-rpc.publicnode.com"
    )
    assert (
        cli.redact_rpc_url("https://rpc.example.com:8545/v2/some-path-token")
        == "https://rpc.example.com:8545/<redacted>"
    )
    with pytest.raises(ValueError, match="https"):
        cli.redact_rpc_url("http://ethereum-rpc.publicnode.com")

    with pytest.raises(cli.MalformedRpcResponse, match="non-zero"):
        cli.decode_block_header(
            {
                "number": "0x1",
                "hash": "0x" + "00" * 32,
                "parentHash": _hash32("p"),
                "timestamp": "0x1",
                "baseFeePerGas": "0x1",
            }
        )
    same_hash = _hash32("same")
    with pytest.raises(cli.MalformedRpcResponse, match="cannot equal"):
        cli.decode_block_header(
            {
                "number": "0x1",
                "hash": same_hash,
                "parentHash": same_hash,
                "timestamp": "0x1",
                "baseFeePerGas": "0x1",
            }
        )

    snap = _make_block_26759050_snapshot()
    snap["megapools"] = {}
    empty_rep = forecaster.build_saturn_exit_settlement_forecast_report(snapshot=snap)
    assert forecaster.verify_saturn_exit_settlement_forecast_report(empty_rep) is True
    assert empty_rep["summary"]["tracked_megapool_count"] == 0
    assert empty_rep["summary"]["aggregate_bypasses_deposit_pool_queue"] is False
    md = forecaster.render_saturn_exit_settlement_forecast_markdown(empty_rep)
    assert "_No tracked Saturn-1 Megapools._" in md
