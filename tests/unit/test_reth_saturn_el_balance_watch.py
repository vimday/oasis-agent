"""Unit tests for the Saturn-1 EL Megapool Balance & DepositPool Surge Joint Watcher."""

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
from oasis_agent.fastpath import reth_saturn_unlock_calendar as cal
from oasis_agent.fastpath import reth_saturn_unlock_watcher as cl_watcher
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import probe_reth_beacon_unlock_countdown as bprobe
from scripts import probe_reth_saturn_exit_unlocks as exit_probe
from scripts import run_reth_saturn_el_balance_watch as cli

ETH = 10**18
GWEI = 10**9

GENESIS_TIME = cal.MAINNET_GENESIS_TIME
GENESIS_ROOT = cal.MAINNET_GENESIS_VALIDATORS_ROOT

MAINNET_HEAD_SLOT_T0 = 15_988_666
MAINNET_HEAD_SLOT_T1 = 15_989_376
EPOCH_CLUSTER_JAN12 = 502_535
EPOCH_CLUSTER_JAN14 = 502_841
EPOCH_CLUSTER_SLASHED = 505_022

MP_JAN12 = "0x3fe49eae" + "0" * 32
MP_JAN14 = "0x39c3911c" + "0" * 32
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
    raw = keccak(f"el-watch-pk-{seed}".encode()) + keccak(f"el-watch-tail-{seed}".encode())[:16]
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
    blk_hash = block_hash or _hash32(f"w55-el-base-blk-{block_number}")
    evidence = [
        {
            "id": i,
            "stage": "probe",
            "method": "eth_call" if i >= 3 else "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(f"w55-ex-req-{block_number}-{i}".encode()),
            "response_sha256": sha256_hex(f"w55-ex-resp-{block_number}-{i}".encode()),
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


def _make_mock_beacon_http(
    validators_by_pubkey: dict[str, dict[str, Any]],
    *,
    head_slot: int,
) -> bprobe.HttpRequest:
    head_root = _hash32(f"w55-cl-head-{head_slot}")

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


def _build_baseline_and_cl_artifacts(
    tmp_path: Path,
    *,
    head_slot_t0: int = MAINNET_HEAD_SLOT_T0,
    head_slot_t1: int = MAINNET_HEAD_SLOT_T1,
    jan12_withdrawable_epoch: int = EPOCH_CLUSTER_JAN12,
    tag: str = "base",
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build verified baseline exit_unlocks + CL calendar (t1) + CL watcher (t0 -> t1)."""
    pk_jan12 = _pubkey(101)
    pk_jan14 = _pubkey(102)
    pk_slashed = _pubkey(103)

    specs = [
        {
            "address": MP_JAN12,
            "node_address": _addr(0xA101),
            "eth_balance_wei": 4_500_000_000_000_000_000,
            "protocol_share_eth_wei": 4_102_327_000_000_000_000,
            "validator_count": 8,
            "exiting_validators": [_exit_val(0, pk_jan12)],
        },
        {
            "address": MP_JAN14,
            "node_address": _addr(0xA102),
            "eth_balance_wei": 7_200_000_000_000_000_000,
            "protocol_share_eth_wei": 6_947_336_000_000_000_000,
            "validator_count": 50,
            "exiting_validators": [_exit_val(0, pk_jan14)],
        },
        {
            "address": MP_SLASHED,
            "node_address": _addr(0xA103),
            "eth_balance_wei": 250_000_000_000_000_000,
            "protocol_share_eth_wei": 199_857_000_000_000_000,
            "validator_count": 1,
            "exiting_validators": [_exit_val(0, pk_slashed)],
        },
    ]
    exit_report = _make_exit_unlocks_report(specs)
    exit_path = tmp_path.joinpath(f"{tag}_exit.json")
    exit_path.write_bytes(canonical_json(exit_report) + b"\n")

    vals = {
        pk_jan12: _beacon_val(
            index=2_400_001,
            pubkey=pk_jan12,
            withdrawal_credentials=_cred_02(MP_JAN12),
            status="active_exiting",
            withdrawable_epoch=jan12_withdrawable_epoch,
        ),
        pk_jan14: _beacon_val(
            index=2_400_002,
            pubkey=pk_jan14,
            withdrawal_credentials=_cred_02(MP_JAN14),
            status="active_exiting",
            withdrawable_epoch=EPOCH_CLUSTER_JAN14,
        ),
        pk_slashed: _beacon_val(
            index=2_400_003,
            pubkey=pk_slashed,
            withdrawal_credentials=_cred_02(MP_SLASHED),
            status="active_slashed",
            withdrawable_epoch=EPOCH_CLUSTER_SLASHED,
            slashed=True,
        ),
    }

    clock = _FakeClock()
    b0 = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path.joinpath(f"{tag}_b0.sqlite3"),
        http_request=_make_mock_beacon_http(vals, head_slot=head_slot_t0),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    cal_t0 = cal.build_saturn_unlock_calendar(exit_unlocks=exit_report, beacon_countdown=b0)

    b1 = bprobe.probe_beacon_unlock_countdown(
        exit_unlocks_json=exit_path,
        ledger_path=tmp_path.joinpath(f"{tag}_b1.sqlite3"),
        http_request=_make_mock_beacon_http(vals, head_slot=head_slot_t1),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    cal_t1 = cal.build_saturn_unlock_calendar(
        exit_unlocks=exit_report,
        beacon_countdown=b1,
        previous_calendar=cal_t0,
    )
    watcher_report = cl_watcher.build_saturn_unlock_watcher_report(cal_t0, cal_t1)
    assert cl_watcher.verify_saturn_unlock_watcher_report(watcher_report)
    return exit_report, cal_t1, watcher_report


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
) -> dict[str, Any]:
    prov = exit_report["provenance"]
    blk = int(prov["block_number"]) + block_offset
    ts = int(prov["block_timestamp"]) + ts_offset
    blk_hash = str(prov["block_hash"]) if block_offset == 0 else _hash32(f"curr-blk-{blk}")
    deltas = balance_deltas_wei or {}
    balances: dict[str, str] = {}
    for row in exit_report["watched_megapools"]:
        addr = str(row["address"])
        new_bal = int(str(row["eth_balance_wei"]), 10) + deltas.get(addr, 0)
        balances[addr] = str(new_bal)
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
    chain_id_override: int = 1,
    mc_block_override: int | None = None,
    mc_parent_override: str | None = None,
    http_status_on_call: dict[int, int] | None = None,
    call_log: list[dict[str, Any]] | None = None,
) -> cli.HttpPost:
    sorted_addrs = sorted(megapool_balances_wei)
    call_counter = [0]

    def http_post(url: str, body: bytes) -> tuple[int, bytes]:
        call_counter[0] += 1
        idx = call_counter[0]
        req = json.loads(body.decode("utf-8"))
        if call_log is not None:
            call_log.append({"call_idx": idx, "url": url, "request": req})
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
                (True, _u256_word(chain_id_override)),
                (
                    True,
                    _u256_word(block_number if mc_block_override is None else mc_block_override),
                ),
                (
                    True,
                    _hash_word(parent_hash if mc_parent_override is None else mc_parent_override),
                ),
                (True, _u256_word(deposit_pool_balance_wei)),
                (True, _u256_word(reth_exchange_rate_wad)),
            ]
            results.extend((True, _u256_word(megapool_balances_wei[addr])) for addr in sorted_addrs)
            encoded_hex = "0x" + abi_encode(["(bool,bytes)[]"], [results]).hex()
            return 200, canonical_json({"jsonrpc": "2.0", "id": req["id"], "result": encoded_hex})
        return 400, b'{"error":"unexpected"}'

    return http_post


# ---------------------------------------------------------------------------
# 1. AST static gates (0 floats, 0 assert, 0 '/', 0 future imports)
# ---------------------------------------------------------------------------


def test_ast_static_gates_zero_float_zero_assert_zero_div_zero_future() -> None:
    root = Path(__file__).resolve().parents[2]
    src_path = root.joinpath("src", "oasis_agent", "fastpath", "reth_saturn_el_balance_watch.py")
    cli_path = root.joinpath("scripts", "run_reth_saturn_el_balance_watch.py")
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


# ---------------------------------------------------------------------------
# 2. Exact Multicall3 aggregate3 encode/decode round-trip & guard verification
# ---------------------------------------------------------------------------


def test_multicall3_selectors_addresses_and_aggregate3_round_trip() -> None:
    assert el_watch.MULTICALL3_ADDRESS == "0xca11bde05977b3631167028862be2a173976ca11"
    assert el_watch.ROCKET_DEPOSIT_POOL_ADDRESS == "0xdd3f50f8a6cafbe9b31a427582963f465e745af8"
    assert el_watch.RETH_TOKEN_ADDRESS == "0xae78736cd615f374d3085123a210448e74fc6393"

    assert el_watch.SEL_AGGREGATE3.hex() == "82ad56cb"
    assert el_watch.SEL_GET_ETH_BALANCE.hex() == "4d2301cc"
    assert el_watch.SEL_GET_BALANCE.hex() == "12065fe0"
    assert el_watch.SEL_GET_EXCHANGE_RATE.hex() == "e6aa216c"
    assert el_watch.SEL_GET_CHAIN_ID.hex() == "3408e470"
    assert el_watch.SEL_GET_BLOCK_NUMBER.hex() == "42cbb15c"
    assert el_watch.SEL_GET_LAST_BLOCK_HASH.hex() == "27e86d6e"

    # Unsorted input is canonicalized deterministically.
    sorted_addrs, calls = el_watch.build_el_watch_multicall3_calls([MP_SLASHED, MP_JAN12, MP_JAN14])
    assert sorted_addrs == [MP_JAN14, MP_JAN12, MP_SLASHED]
    assert len(calls) == 8
    assert calls[0] == (el_watch.MULTICALL3_ADDRESS, False, el_watch.SEL_GET_CHAIN_ID)
    assert calls[1] == (el_watch.MULTICALL3_ADDRESS, False, el_watch.SEL_GET_BLOCK_NUMBER)
    assert calls[2] == (el_watch.MULTICALL3_ADDRESS, False, el_watch.SEL_GET_LAST_BLOCK_HASH)
    assert calls[3] == (el_watch.ROCKET_DEPOSIT_POOL_ADDRESS, False, el_watch.SEL_GET_BALANCE)
    assert calls[4] == (el_watch.RETH_TOKEN_ADDRESS, False, el_watch.SEL_GET_EXCHANGE_RATE)
    assert calls[5][2].startswith(el_watch.SEL_GET_ETH_BALANCE)
    assert len(calls[5][2]) == 36

    calldata_hex = el_watch.encode_aggregate3_calldata(calls)
    assert calldata_hex.startswith("0x82ad56cb")

    parent_hash = _hash32("roundtrip-parent")
    raw_items: list[tuple[bool, bytes]] = [
        (True, _u256_word(1)),
        (True, _u256_word(BASE_BLOCK + 5)),
        (True, _hash_word(parent_hash)),
        (True, _u256_word(2 * ETH)),
        (True, _u256_word(BASE_RATE_WAD)),
        (True, _u256_word(7 * ETH)),
        (True, _u256_word(4 * ETH)),
        (True, _u256_word(25 * 10**16)),
    ]
    ret_hex = "0x" + abi_encode(["(bool,bytes)[]"], [raw_items]).hex()
    decoded_items = el_watch.decode_aggregate3_return(ret_hex, len(calls))
    assert decoded_items == raw_items

    decoded = el_watch.decode_el_watch_multicall3_results(
        decoded_items,
        megapool_addresses=sorted_addrs,
        expected_block_number=BASE_BLOCK + 5,
        expected_parent_hash=parent_hash,
    )
    assert decoded["chain_id"] == 1
    assert decoded["deposit_pool_balance_wei"] == 2 * ETH
    assert decoded["reth_exchange_rate_wad"] == BASE_RATE_WAD
    assert decoded["megapool_balances_wei"] == {
        MP_JAN14: 7 * ETH,
        MP_JAN12: 4 * ETH,
        MP_SLASHED: 25 * 10**16,
    }

    # Fail closed on non-canonical ABI (extra trailing zero byte), bad chain_id, reorg, zero rate.
    with pytest.raises(el_watch.ElMulticallDecodeError, match=r"undecodable|canonically"):
        el_watch.decode_aggregate3_return(ret_hex + "00", len(calls))
    with pytest.raises(el_watch.ElMulticallDecodeError, match="expected"):
        el_watch.decode_aggregate3_return(ret_hex, len(calls) + 1)

    bad_chain = [(True, _u256_word(8453)), *raw_items[1:]]
    with pytest.raises(el_watch.ElMulticallDecodeError, match="chain_id mismatch"):
        el_watch.decode_el_watch_multicall3_results(
            bad_chain,
            megapool_addresses=sorted_addrs,
            expected_block_number=BASE_BLOCK + 5,
            expected_parent_hash=parent_hash,
        )

    bad_reorg = [*raw_items[:2], (True, _hash_word(_hash32("reorged-parent"))), *raw_items[3:]]
    with pytest.raises(el_watch.ElMulticallDecodeError, match="reorg/parent_hash"):
        el_watch.decode_el_watch_multicall3_results(
            bad_reorg,
            megapool_addresses=sorted_addrs,
            expected_block_number=BASE_BLOCK + 5,
            expected_parent_hash=parent_hash,
        )

    zero_rate = [*raw_items[:4], (True, _u256_word(0)), *raw_items[5:]]
    with pytest.raises(el_watch.ElMulticallDecodeError, match="returned 0"):
        el_watch.decode_el_watch_multicall3_results(
            zero_rate,
            megapool_addresses=sorted_addrs,
            expected_block_number=BASE_BLOCK + 5,
            expected_parent_hash=parent_hash,
        )


# ---------------------------------------------------------------------------
# 3. Quiet locked, DepositPool surge, early credit, early distribution, CL+EL trigger
# ---------------------------------------------------------------------------


def test_quiet_locked_with_cl_calendar_and_watcher(tmp_path: Path) -> None:
    exit_report, cal_t1, watcher_t1 = _build_baseline_and_cl_artifacts(tmp_path, tag="quiet")
    snap = _make_el_snapshot(exit_report, deposit_pool_balance_wei=4 * 10**17)

    # Joined with CL watcher
    rep_w = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap,
        optional_unlock_watcher=watcher_t1,
        baseline_deposit_pool_balance_wei=3 * 10**17,
        baseline_reth_exchange_rate_wad=BASE_RATE_WAD,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(rep_w)
    assert rep_w["schema"] == el_watch.EL_BALANCE_WATCH_SCHEMA
    assert rep_w["el_watch_verdict"] == el_watch.VERDICT_QUIET_LOCKED
    assert rep_w["material_activity_detected"] is False
    assert rep_w["shadow_only"] is True
    assert rep_w["observation_only"] is True
    assert rep_w["execution_eligible"] is False
    assert rep_w["release_permitted"] is False
    assert rep_w["promotion_evaluated"] is False
    assert rep_w["counts_toward_direct_5bps_gate"] is False
    assert rep_w["rpc_cost_usd_micros"] == 0
    assert rep_w["el_delta"]["block_delta"] == 100
    assert rep_w["el_delta"]["elapsed_block_timestamp_s"] == 1_200
    assert rep_w["el_delta"]["deposit_pool_delta_wei"] == str(10**17)
    assert rep_w["el_delta"]["reth_exchange_rate_delta_wad"] == str(10**12)
    assert rep_w["summary"]["cl_joined"] is True
    assert rep_w["summary"]["cl_window_approaching_or_crossed"] is False
    assert rep_w["summary"]["earliest_cl_megapool"] == MP_JAN12
    assert [row["megapool"] for row in rep_w["megapools"]] == [MP_JAN12, MP_JAN14, MP_SLASHED]

    # Joined with CL calendar
    rep_c = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap,
        optional_unlock_calendar=cal_t1,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(rep_c)
    assert rep_c["cl_context"]["source_schema"] == cal.CALENDAR_SCHEMA
    assert rep_c["cl_context"]["watcher_status_verdict"] is None
    assert rep_c["el_watch_verdict"] == el_watch.VERDICT_QUIET_LOCKED

    # Markdown renders cleanly with zero floats
    md = el_watch.render_saturn_el_balance_watch_markdown(rep_w)
    assert "quiet_locked" in md
    assert MP_JAN12 in md
    assert "Consensus-Layer Joint Context" in md


def test_deposit_pool_surge_scenario_without_imminent_cl(tmp_path: Path) -> None:
    exit_report, _, watcher_t1 = _build_baseline_and_cl_artifacts(tmp_path, tag="surge")
    # 6 ETH in DepositPool while CL unlock is still > 12 days away -> deposit_pool_surge_observed.
    snap = _make_el_snapshot(exit_report, deposit_pool_balance_wei=6 * ETH)
    report = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap,
        optional_unlock_watcher=watcher_t1,
        baseline_deposit_pool_balance_wei=5 * 10**17,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(report)
    assert report["el_watch_verdict"] == el_watch.VERDICT_DEPOSIT_POOL_SURGE_OBSERVED
    assert report["material_activity_detected"] is True
    assert report["summary"]["deposit_pool_surge_detected"] is True
    assert report["el_delta"]["deposit_pool_delta_wei"] == str(55 * 10**17)


def test_early_megapool_credit_and_pre_window_activity(tmp_path: Path) -> None:
    exit_report, _, watcher_t1 = _build_baseline_and_cl_artifacts(tmp_path, tag="credit")
    # +0.25 ETH credit (>= 0.1 ETH, < 1 ETH) while CL countdown > 0 -> megapool_balance_credited.
    snap = _make_el_snapshot(
        exit_report,
        deposit_pool_balance_wei=6 * ETH,  # surge also present; credit tier takes precedence!
        balance_deltas_wei={MP_JAN12: 25 * 10**16},
    )
    report = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap,
        optional_unlock_watcher=watcher_t1,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(report)
    assert report["el_watch_verdict"] == el_watch.VERDICT_MEGAPOOL_BALANCE_CREDITED
    assert report["summary"]["credited_megapool_count"] == 1
    assert report["summary"]["early_pre_window_activity_count"] == 1
    row_jan12 = next(r for r in report["megapools"] if r["megapool"] == MP_JAN12)
    assert row_jan12["early_credit_detected"] is True
    assert row_jan12["early_distribution_detected"] is False
    assert row_jan12["early_unlock_credit_trigger"] is False
    assert row_jan12["early_pre_window_activity"] is True


def test_early_distribution_drop_dominates_credit_and_surge(tmp_path: Path) -> None:
    exit_report, _, watcher_t1 = _build_baseline_and_cl_artifacts(tmp_path, tag="dist")
    # MP_JAN14 drops -0.5 ETH (distributeBalance() occurred!) while MP_JAN12 gets +0.2 ETH.
    snap = _make_el_snapshot(
        exit_report,
        deposit_pool_balance_wei=8 * ETH,
        balance_deltas_wei={MP_JAN12: 2 * 10**17, MP_JAN14: -5 * 10**17},
    )
    report = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap,
        optional_unlock_watcher=watcher_t1,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(report)
    assert report["el_watch_verdict"] == el_watch.VERDICT_MEGAPOOL_BALANCE_DISTRIBUTED
    assert report["summary"]["credited_megapool_count"] == 1
    assert report["summary"]["distributed_megapool_count"] == 1
    assert report["summary"]["early_pre_window_activity_count"] == 2
    row_jan14 = next(r for r in report["megapools"] if r["megapool"] == MP_JAN14)
    assert row_jan14["balance_delta_wei"] == str(-5 * 10**17)
    assert row_jan14["early_distribution_detected"] is True
    assert row_jan14["early_pre_window_activity"] is True


def test_early_unlock_shadow_trigger_el_credit_and_cl_approaching_joint_cascade(
    tmp_path: Path,
) -> None:
    # Case A: EL Megapool credit >= 1 ETH triggers early_unlock_shadow_trigger even with far CL.
    exit_report, _, watcher_far = _build_baseline_and_cl_artifacts(tmp_path, tag="trig_el")
    snap_credit_trigger = _make_el_snapshot(
        exit_report,
        deposit_pool_balance_wei=0,
        balance_deltas_wei={MP_JAN12: 32 * ETH, MP_JAN14: -2 * 10**17},
    )
    rep_a = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap_credit_trigger,
        optional_unlock_watcher=watcher_far,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(rep_a)
    assert rep_a["el_watch_verdict"] == el_watch.VERDICT_EARLY_UNLOCK_SHADOW_TRIGGER
    assert rep_a["summary"]["early_unlock_credit_trigger_count"] == 1
    assert rep_a["shadow_only"] is True
    assert rep_a["execution_eligible"] is False

    # Case B: DepositPool >= 1 ETH while CL countdown is within 24h (approaching/crossed).
    # head_slot_t1=15_989_376 (epoch 499_668); withdrawable_epoch=499_768 (+100 ep = 38_400s <= 24h)
    exit_near, cal_near, watcher_near = _build_baseline_and_cl_artifacts(
        tmp_path,
        jan12_withdrawable_epoch=499_768,
        tag="trig_cl",
    )
    snap_dp_near = _make_el_snapshot(exit_near, deposit_pool_balance_wei=15 * 10**17)
    rep_b = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_near,
        current_el_snapshot=snap_dp_near,
        optional_unlock_watcher=watcher_near,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(rep_b)
    assert rep_b["summary"]["cl_window_approaching_or_crossed"] is True
    assert rep_b["el_watch_verdict"] == el_watch.VERDICT_EARLY_UNLOCK_SHADOW_TRIGGER
    assert rep_b["shadow_only"] is True
    assert rep_b["execution_eligible"] is False

    # Same CL near window with DepositPool < 1 ETH stays quiet_locked!
    snap_dp_low = _make_el_snapshot(exit_near, deposit_pool_balance_wei=5 * 10**17)
    rep_quiet_near = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_near,
        current_el_snapshot=snap_dp_low,
        optional_unlock_calendar=cal_near,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(rep_quiet_near)
    assert rep_quiet_near["summary"]["cl_window_approaching_or_crossed"] is True
    assert rep_quiet_near["el_watch_verdict"] == el_watch.VERDICT_QUIET_LOCKED


# ---------------------------------------------------------------------------
# 4. Prior EL watch multi-tick delta & monotonicity / rollback rejection
# ---------------------------------------------------------------------------


def test_prior_el_watch_multitick_deltas_and_rollback_rejections(tmp_path: Path) -> None:
    exit_report, _, watcher_t1 = _build_baseline_and_cl_artifacts(tmp_path, tag="multi")
    snap_t1 = _make_el_snapshot(
        exit_report,
        block_offset=50,
        ts_offset=600,
        deposit_pool_balance_wei=1 * ETH,
        reth_exchange_rate_wad=BASE_RATE_WAD + 5 * 10**11,
        balance_deltas_wei={MP_JAN12: 5 * 10**16},
    )
    tick1 = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap_t1,
        optional_unlock_watcher=watcher_t1,
        baseline_deposit_pool_balance_wei=2 * 10**17,
        baseline_reth_exchange_rate_wad=BASE_RATE_WAD,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(tick1)

    snap_t2 = _make_el_snapshot(
        exit_report,
        block_offset=120,
        ts_offset=1_440,
        deposit_pool_balance_wei=6 * ETH,
        reth_exchange_rate_wad=BASE_RATE_WAD + 2 * 10**12,
        balance_deltas_wei={MP_JAN12: 2 * 10**17},
    )
    tick2 = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap_t2,
        optional_unlock_watcher=watcher_t1,
        optional_prior_el_watch=tick1,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(tick2)
    assert tick2["el_delta"]["prior_block_delta"] == 70
    assert tick2["el_delta"]["prior_elapsed_block_timestamp_s"] == 840
    assert tick2["el_delta"]["prior_deposit_pool_delta_wei"] == str(5 * ETH)
    assert tick2["el_delta"]["prior_reth_exchange_rate_delta_wad"] == str(15 * 10**11)
    # Inherited baseline DepositPool from tick1 cleanly!
    assert tick2["baseline_el"]["deposit_pool_balance_wei"] == str(2 * 10**17)
    assert tick2["el_delta"]["deposit_pool_delta_wei"] == str(58 * 10**17)
    row_jan12 = next(r for r in tick2["megapools"] if r["megapool"] == MP_JAN12)
    assert row_jan12["prior_balance_delta_wei"] == str(15 * 10**16)
    assert tick2["summary"]["total_prior_megapool_balance_delta_wei"] == str(15 * 10**16)

    md = el_watch.render_saturn_el_balance_watch_markdown(tick2)
    assert "Prior EL Watch Multi-Tick Delta" in md

    # Reject rollback vs baseline
    snap_rollback = _make_el_snapshot(exit_report, block_offset=-1, ts_offset=-12)
    with pytest.raises(ValueError, match="non-monotonic EL block rollback"):
        el_watch.build_saturn_el_balance_watch_report(
            baseline_exit_unlocks=exit_report,
            current_el_snapshot=snap_rollback,
        )

    # Reject rollback vs prior EL watch
    snap_prior_rollback = _make_el_snapshot(exit_report, block_offset=40, ts_offset=480)
    with pytest.raises(ValueError, match="rollback vs prior EL watch"):
        el_watch.build_saturn_el_balance_watch_report(
            baseline_exit_unlocks=exit_report,
            current_el_snapshot=snap_prior_rollback,
            optional_prior_el_watch=tick1,
        )

    # Reject conflicting hash at identical block as baseline
    snap_same_bad_hash = _make_el_snapshot(exit_report, block_offset=0, ts_offset=0)
    snap_same_bad_hash["block_hash"] = _hash32("conflicting-hash")
    with pytest.raises(ValueError, match="conflicting EL block_hash"):
        el_watch.build_saturn_el_balance_watch_report(
            baseline_exit_unlocks=exit_report,
            current_el_snapshot=snap_same_bad_hash,
        )

    # Reject conflicting balance at identical block as baseline
    snap_same_bad_bal = _make_el_snapshot(
        exit_report,
        block_offset=0,
        ts_offset=0,
        base_fee_wei=BASE_FEE,
        balance_deltas_wei={MP_JAN12: 1},
    )
    with pytest.raises(ValueError, match="conflicting Megapool balance"):
        el_watch.build_saturn_el_balance_watch_report(
            baseline_exit_unlocks=exit_report,
            current_el_snapshot=snap_same_bad_bal,
        )

    # Reject passing both watcher and calendar
    _, cal_t1, _ = _build_baseline_and_cl_artifacts(tmp_path, tag="both_cl")
    with pytest.raises(ValueError, match="cannot supply both"):
        el_watch.build_saturn_el_balance_watch_report(
            baseline_exit_unlocks=exit_report,
            current_el_snapshot=snap_t1,
            optional_unlock_watcher=watcher_t1,
            optional_unlock_calendar=cal_t1,
        )

    # Reject unlinked CL snapshot unless allow_independent_cl_snapshot=True
    other_exit = _make_exit_unlocks_report(
        [
            {
                "address": MP_JAN12,
                "node_address": _addr(0xA101),
                "eth_balance_wei": 4_500_000_000_000_000_000,
                "protocol_share_eth_wei": 4_102_327_000_000_000_000,
                "validator_count": 8,
                "exiting_validators": [_exit_val(0, _pubkey(101))],
            }
        ],
        block_number=BASE_BLOCK + 1,
    )
    with pytest.raises(ValueError, match="does not match baseline_exit_unlocks"):
        el_watch.build_saturn_el_balance_watch_report(
            baseline_exit_unlocks=other_exit,
            current_el_snapshot=_make_el_snapshot(other_exit),
            optional_unlock_watcher=watcher_t1,
        )


# ---------------------------------------------------------------------------
# 5. CLI offline + mocked live 2-call + budget exhaustion + HTTP 429 zero-retry
# ---------------------------------------------------------------------------


def test_cli_offline_mode_with_cl_and_markdown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_report, _, watcher_t1 = _build_baseline_and_cl_artifacts(tmp_path, tag="cli_off")
    snap = _make_el_snapshot(
        exit_report,
        deposit_pool_balance_wei=7 * ETH,
    )
    exit_path = tmp_path.joinpath("baseline_exit.json")
    snap_path = tmp_path.joinpath("curr_snap.json")
    watcher_path = tmp_path.joinpath("cl_watcher.json")
    out_json = tmp_path.joinpath("el_watch_out.json")
    out_md = tmp_path.joinpath("el_watch_out.md")

    exit_path.write_bytes(canonical_json(exit_report) + b"\n")
    snap_path.write_bytes(canonical_json(snap) + b"\n")
    watcher_path.write_bytes(canonical_json(watcher_t1) + b"\n")

    rc = cli.main(
        [
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--current-el-snapshot-json",
            str(snap_path),
            "--unlock-watcher-json",
            str(watcher_path),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ]
    )
    assert rc == 0
    stdout_doc = el_watch.strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(stdout_doc, dict)
    assert stdout_doc["capture_mode"] == el_watch.CAPTURE_MODE_OFFLINE_SNAPSHOT
    assert stdout_doc["el_requests_used"] == 0
    assert stdout_doc["el_watch_verdict"] == el_watch.VERDICT_DEPOSIT_POOL_SURGE_OBSERVED
    assert stdout_doc["rpc_cost_usd_micros"] == 0
    assert stdout_doc["execution_eligible"] is False

    written = el_watch.strict_json_loads(out_json.read_bytes())
    assert el_watch.verify_saturn_el_balance_watch_report(written)
    assert out_md.exists()
    assert "deposit_pool_surge_observed" in out_md.read_text(encoding="utf-8")

    # Refuses overwrite of existing --output-json
    rc_overwrite = cli.main(
        [
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--current-el-snapshot-json",
            str(snap_path),
            "--output-json",
            str(out_json),
        ]
    )
    assert rc_overwrite == 2


def test_cli_live_2_call_mode_end_to_end_and_budget_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_report, _, watcher_t1 = _build_baseline_and_cl_artifacts(tmp_path, tag="cli_live")
    exit_path = tmp_path.joinpath("baseline_exit.json")
    watcher_path = tmp_path.joinpath("cl_watcher.json")
    ledger_path = tmp_path.joinpath("el_ledger.sqlite3")
    out_json = tmp_path.joinpath("live_watch.json")
    out_snap = tmp_path.joinpath("live_snap.json")
    out_md = tmp_path.joinpath("live_watch.md")

    exit_path.write_bytes(canonical_json(exit_report) + b"\n")
    watcher_path.write_bytes(canonical_json(watcher_t1) + b"\n")

    live_blk = BASE_BLOCK + 250
    live_hash = _hash32("live-blk-250")
    live_parent = _hash32("live-parent-250")
    live_balances = {
        MP_JAN12: 4_500_000_000_000_000_000 + 3 * 10**17,  # +0.3 ETH credit!
        MP_JAN14: 7_200_000_000_000_000_000,
        MP_SLASHED: 250_000_000_000_000_000,
    }
    call_log: list[dict[str, Any]] = []
    clock = _FakeClock()

    rc = cli.main(
        [
            "--live-el",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--unlock-watcher-json",
            str(watcher_path),
            "--rpc-url",
            "https://ethereum-rpc.publicnode.com/secret-token-path",
            "--ledger-path",
            str(ledger_path),
            "--max-requests",
            "4",
            "--output-snapshot-json",
            str(out_snap),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        http_post=_make_mock_el_http(
            block_number=live_blk,
            block_hash=live_hash,
            parent_hash=live_parent,
            block_timestamp=BASE_TS + 3_000,
            base_fee_wei=120_000_000,
            deposit_pool_balance_wei=2 * ETH,
            reth_exchange_rate_wad=BASE_RATE_WAD + 5 * 10**12,
            megapool_balances_wei=live_balances,
            call_log=call_log,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc == 0
    assert len(call_log) == 2
    assert call_log[0]["request"]["method"] == "eth_getBlockByNumber"
    assert call_log[1]["request"]["method"] == "eth_call"

    # Ledger permanently records exact 2 reservations.
    policy = BudgetPolicy(source=cli.SOURCE_ALIAS, max_requests=4, min_interval_ms=100)
    with RpcBudget(ledger_path, (policy,), read_only=True) as budget:
        assert budget.counts()[cli.SOURCE_ALIAS] == 2

    stdout_doc = el_watch.strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(stdout_doc, dict)
    assert stdout_doc["capture_mode"] == el_watch.CAPTURE_MODE_LIVE_EL_PROBE
    assert stdout_doc["el_requests_used"] == 2
    assert stdout_doc["el_watch_verdict"] == el_watch.VERDICT_MEGAPOOL_BALANCE_CREDITED

    written = el_watch.strict_json_loads(out_json.read_bytes())
    assert isinstance(written, dict)
    assert el_watch.verify_saturn_el_balance_watch_report(written)
    assert written["provenance"]["rpc_url_redacted"] == (
        "https://ethereum-rpc.publicnode.com/<redacted>"
    )
    assert "secret-token-path" not in out_json.read_text(encoding="utf-8")
    assert out_snap.exists()
    assert out_md.exists()


def test_cli_live_budget_exhaustion_preflight_and_http_429_zero_retry(tmp_path: Path) -> None:
    exit_report, _, _ = _build_baseline_and_cl_artifacts(tmp_path, tag="cli_fail")
    exit_path = tmp_path.joinpath("baseline_exit.json")
    exit_path.write_bytes(canonical_json(exit_report) + b"\n")

    # 1. Budget preflight: ledger already has 3 of 4 used (< 2 remaining) -> 0 HTTP calls!
    exhausted_ledger = tmp_path.joinpath("exhausted.sqlite3")
    policy = BudgetPolicy(
        source=cli.SOURCE_ALIAS,
        max_requests=4,
        min_interval_ms=cli.DEFAULT_MIN_INTERVAL_MS,
    )
    clock = _FakeClock()
    with RpcBudget(exhausted_ledger, (policy,)) as budget:
        for _ in range(3):
            wait = budget.reserve_now(cli.SOURCE_ALIAS, clock=clock)
            if wait:
                clock.sleep(wait)
                assert budget.reserve_now(cli.SOURCE_ALIAS, clock=clock) == 0

    call_log_exhausted: list[dict[str, Any]] = []
    out_exhausted = tmp_path.joinpath("out_exhausted.json")
    rc_budget = cli.main(
        [
            "--live-el",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--ledger-path",
            str(exhausted_ledger),
            "--max-requests",
            "4",
            "--output-json",
            str(out_exhausted),
        ],
        http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 10,
            block_hash=_hash32("b10"),
            parent_hash=_hash32("p10"),
            block_timestamp=BASE_TS + 120,
            base_fee_wei=BASE_FEE,
            deposit_pool_balance_wei=0,
            reth_exchange_rate_wad=BASE_RATE_WAD,
            megapool_balances_wei={MP_JAN12: 0, MP_JAN14: 0, MP_SLASHED: 0},
            call_log=call_log_exhausted,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_budget == 1
    assert len(call_log_exhausted) == 0
    assert not out_exhausted.exists()

    # 2. HTTP 429 zero-retry fail-closed: stops after 1st HTTP call, ledger keeps the 1 reservation!
    ledger_429 = tmp_path.joinpath("ledger_429.sqlite3")
    call_log_429: list[dict[str, Any]] = []
    out_429 = tmp_path.joinpath("out_429.json")
    rc_429 = cli.main(
        [
            "--live-el",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--ledger-path",
            str(ledger_429),
            "--max-requests",
            "4",
            "--output-json",
            str(out_429),
        ],
        http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 10,
            block_hash=_hash32("b10"),
            parent_hash=_hash32("p10"),
            block_timestamp=BASE_TS + 120,
            base_fee_wei=BASE_FEE,
            deposit_pool_balance_wei=0,
            reth_exchange_rate_wad=BASE_RATE_WAD,
            megapool_balances_wei={MP_JAN12: 0, MP_JAN14: 0, MP_SLASHED: 0},
            http_status_on_call={1: 429},
            call_log=call_log_429,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_429 == 1
    assert len(call_log_429) == 1
    assert not out_429.exists()
    with RpcBudget(ledger_429, (policy,), read_only=True) as budget:
        assert budget.counts()[cli.SOURCE_ALIAS] == 1

    # 3. Live reorg (getLastBlockHash != parentHash) -> fail-closed exit code 1.
    ledger_reorg = tmp_path.joinpath("ledger_reorg.sqlite3")
    out_reorg = tmp_path.joinpath("out_reorg.json")
    rc_reorg = cli.main(
        [
            "--live-el",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--ledger-path",
            str(ledger_reorg),
            "--max-requests",
            "4",
            "--output-json",
            str(out_reorg),
        ],
        http_post=_make_mock_el_http(
            block_number=BASE_BLOCK + 10,
            block_hash=_hash32("b10"),
            parent_hash=_hash32("p10"),
            mc_parent_override=_hash32("reorg-parent"),
            block_timestamp=BASE_TS + 120,
            base_fee_wei=BASE_FEE,
            deposit_pool_balance_wei=0,
            reth_exchange_rate_wad=BASE_RATE_WAD,
            megapool_balances_wei={MP_JAN12: 0, MP_JAN14: 0, MP_SLASHED: 0},
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_reorg == 1
    assert not out_reorg.exists()

    # 4. Reject symlink output, invalid --max-requests, and non-HTTPS URL.
    sym_out = tmp_path.joinpath("sym_out.json")
    sym_out.symlink_to(tmp_path.joinpath("nonexistent_target.json"))
    snap_path = tmp_path.joinpath("snap_s.json")
    snap_path.write_bytes(canonical_json(_make_el_snapshot(exit_report)) + b"\n")
    assert (
        cli.main(
            [
                "--baseline-exit-unlocks-json",
                str(exit_path),
                "--current-el-snapshot-json",
                str(snap_path),
                "--output-json",
                str(sym_out),
            ]
        )
        == 2
    )
    assert (
        cli.main(
            [
                "--live-el",
                "--baseline-exit-unlocks-json",
                str(exit_path),
                "--ledger-path",
                str(tmp_path.joinpath("cap.sqlite3")),
                "--max-requests",
                "7",
                "--output-json",
                str(tmp_path.joinpath("cap_out.json")),
            ]
        )
        == 2
    )
    assert (
        cli.main(
            [
                "--live-el",
                "--baseline-exit-unlocks-json",
                str(exit_path),
                "--ledger-path",
                str(tmp_path.joinpath("http.sqlite3")),
                "--rpc-url",
                "http://ethereum-rpc.publicnode.com",
                "--output-json",
                str(tmp_path.joinpath("http_out.json")),
            ]
        )
        == 2
    )


# ---------------------------------------------------------------------------
# 6. 42-case fail-closed tamper matrix on verify_saturn_el_balance_watch_report
# ---------------------------------------------------------------------------


def _build_rich_verified_report(tmp_path: Path) -> dict[str, Any]:
    """Build a rich live-mode report with CL watcher join + prior EL watch + baseline DP/rate."""
    exit_report, _, watcher_t1 = _build_baseline_and_cl_artifacts(tmp_path, tag="tamper")
    snap_t1 = _make_el_snapshot(
        exit_report,
        block_offset=50,
        ts_offset=600,
        deposit_pool_balance_wei=1 * ETH,
        reth_exchange_rate_wad=BASE_RATE_WAD + 5 * 10**11,
        include_parent_hash=True,
    )
    prior_watch = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap_t1,
        optional_unlock_watcher=watcher_t1,
        baseline_deposit_pool_balance_wei=5 * 10**17,
        baseline_reth_exchange_rate_wad=BASE_RATE_WAD,
    )
    snap_t2 = _make_el_snapshot(
        exit_report,
        block_offset=120,
        ts_offset=1_440,
        deposit_pool_balance_wei=6 * ETH,
        reth_exchange_rate_wad=BASE_RATE_WAD + 2 * 10**12,
        balance_deltas_wei={MP_JAN12: 2 * 10**17},
        include_parent_hash=True,
    )
    evidence = [
        {
            "id": 1,
            "stage": "header",
            "method": "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(b"req-1"),
            "response_sha256": sha256_hex(b"resp-1"),
        },
        {
            "id": 2,
            "stage": "multicall3_el_state",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(b"req-2"),
            "response_sha256": sha256_hex(b"resp-2"),
        },
    ]
    report = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap_t2,
        optional_unlock_watcher=watcher_t1,
        optional_prior_el_watch=prior_watch,
        capture_mode=el_watch.CAPTURE_MODE_LIVE_EL_PROBE,
        el_requests_used=2,
        rpc_url_redacted="https://ethereum-rpc.publicnode.com",
        rpc_evidence=evidence,
    )
    assert el_watch.verify_saturn_el_balance_watch_report(report)
    return report


def _tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], None], bool]]:
    """Return 42 distinct (name, mutator, reseal_sha) tamper cases."""

    def _mut_flag(key: str, val: Any) -> Callable[[dict[str, Any]], None]:
        def _fn(r: dict[str, Any]) -> None:
            r[key] = val

        return _fn

    def _mut_nested_flag(r: dict[str, Any]) -> None:
        r["summary"]["execution_eligible"] = True

    def _mut_float_top(r: dict[str, Any]) -> None:
        r["rpc_cost_usd_micros"] = 0.0

    def _mut_float_nested(r: dict[str, Any]) -> None:
        r["el_delta"]["block_delta"] = 120.0

    def _mut_wrong_schema(r: dict[str, Any]) -> None:
        r["schema"] = "oasis.reth-saturn-el-balance-watch.v2"

    def _mut_extra_key(r: dict[str, Any]) -> None:
        r["extra_field"] = 1

    def _mut_missing_key(r: dict[str, Any]) -> None:
        del r["disclaimer"]

    def _mut_empty_disclaimer(r: dict[str, Any]) -> None:
        r["disclaimer"] = "   "

    def _mut_stale_sha(r: dict[str, Any]) -> None:
        r["report_sha256"] = "0" * 64

    def _mut_chain_id(r: dict[str, Any]) -> None:
        r["provenance"]["chain_id"] = 8453

    def _mut_multicall_addr(r: dict[str, Any]) -> None:
        r["provenance"]["multicall3_address"] = _addr(0x1234)

    def _mut_deposit_pool_addr(r: dict[str, Any]) -> None:
        r["provenance"]["deposit_pool_address"] = _addr(0x5678)

    def _mut_reth_addr(r: dict[str, Any]) -> None:
        r["provenance"]["reth_token_address"] = _addr(0x9ABC)

    def _mut_capture_mode_bad(r: dict[str, Any]) -> None:
        r["provenance"]["capture_mode"] = "hybrid"

    def _mut_live_reqs_too_low(r: dict[str, Any]) -> None:
        r["provenance"]["el_requests_used"] = 1
        r["provenance"]["evidence_count"] = 1
        r["provenance"]["rpc_evidence"] = r["provenance"]["rpc_evidence"][:1]
        r["provenance"]["evidence_digest_sha256"] = sha256_hex(
            canonical_json(r["provenance"]["rpc_evidence"])
        )

    def _mut_live_url_http(r: dict[str, Any]) -> None:
        r["provenance"]["rpc_url_redacted"] = "http://ethereum-rpc.publicnode.com"

    def _mut_evidence_digest(r: dict[str, Any]) -> None:
        r["provenance"]["evidence_digest_sha256"] = "f" * 64

    def _mut_evidence_method(r: dict[str, Any]) -> None:
        r["provenance"]["rpc_evidence"][0]["method"] = "eth_sendRawTransaction"
        r["provenance"]["evidence_digest_sha256"] = sha256_hex(
            canonical_json(r["provenance"]["rpc_evidence"])
        )

    def _mut_watch_binding(r: dict[str, Any]) -> None:
        r["provenance"]["watch_binding_sha256"] = "a" * 64

    def _mut_credit_gt_trigger(r: dict[str, Any]) -> None:
        r["parameters"]["credit_alert_threshold_wei"] = str(2 * ETH)

    def _mut_zero_surge_thresh(r: dict[str, Any]) -> None:
        r["parameters"]["deposit_pool_surge_threshold_wei"] = "0"

    def _mut_max_live_reqs_param(r: dict[str, Any]) -> None:
        r["parameters"]["max_live_el_requests"] = 10

    def _mut_block_rollback(r: dict[str, Any]) -> None:
        r["current_el"]["block_number"] = r["baseline_el"]["block_number"] - 1

    def _mut_live_missing_parent(r: dict[str, Any]) -> None:
        r["current_el"]["parent_hash"] = None

    def _mut_zero_reth_rate(r: dict[str, Any]) -> None:
        r["current_el"]["reth_exchange_rate_wad"] = "0"

    def _mut_block_delta_wrong(r: dict[str, Any]) -> None:
        r["el_delta"]["block_delta"] += 1

    def _mut_ts_delta_wrong(r: dict[str, Any]) -> None:
        r["el_delta"]["elapsed_block_timestamp_s"] += 1

    def _mut_dp_delta_wrong(r: dict[str, Any]) -> None:
        r["el_delta"]["deposit_pool_delta_wei"] = "0"

    def _mut_prior_block_delta_wrong(r: dict[str, Any]) -> None:
        r["el_delta"]["prior_block_delta"] += 1

    def _mut_cl_epoch_mismatch(r: dict[str, Any]) -> None:
        r["cl_context"]["beacon_head_epoch"] += 1

    def _mut_mp_delta_wrong(r: dict[str, Any]) -> None:
        r["megapools"][0]["balance_delta_wei"] = "0"

    def _mut_mp_prior_delta_wrong(r: dict[str, Any]) -> None:
        r["megapools"][0]["prior_balance_delta_wei"] = "0"

    def _mut_mp_early_credit_flipped(r: dict[str, Any]) -> None:
        r["megapools"][0]["early_credit_detected"] = False

    def _mut_mp_pre_window_flipped(r: dict[str, Any]) -> None:
        r["megapools"][0]["early_pre_window_activity"] = False

    def _mut_mp_unsorted(r: dict[str, Any]) -> None:
        r["megapools"] = list(reversed(r["megapools"]))

    def _mut_mp_cl_utc_mismatch(r: dict[str, Any]) -> None:
        r["megapools"][0]["cl_earliest_unlock_utc"] = "2099-01-01T00:00:00Z"

    def _mut_verdict_downgrade(r: dict[str, Any]) -> None:
        r["el_watch_verdict"] = el_watch.VERDICT_QUIET_LOCKED
        r["summary"]["el_watch_verdict"] = el_watch.VERDICT_QUIET_LOCKED

    def _mut_material_flipped(r: dict[str, Any]) -> None:
        r["material_activity_detected"] = False
        r["summary"]["material_activity_detected"] = False

    def _mut_summary_tracked_cnt(r: dict[str, Any]) -> None:
        r["summary"]["tracked_megapool_count"] += 1

    def _mut_summary_total_curr(r: dict[str, Any]) -> None:
        r["summary"]["total_current_megapool_balance_wei"] = "0"

    def _mut_summary_credited_cnt(r: dict[str, Any]) -> None:
        r["summary"]["credited_megapool_count"] = 0

    def _mut_summary_dp_surge_flipped(r: dict[str, Any]) -> None:
        r["summary"]["deposit_pool_surge_detected"] = False

    return [
        ("execution_eligible_true", _mut_flag("execution_eligible", True), True),
        ("release_permitted_true", _mut_flag("release_permitted", True), True),
        ("promotion_evaluated_true", _mut_flag("promotion_evaluated", True), True),
        ("counts_5bps_true", _mut_flag("counts_toward_direct_5bps_gate", True), True),
        ("shadow_only_false", _mut_flag("shadow_only", False), True),
        ("observation_only_false", _mut_flag("observation_only", False), True),
        ("rpc_cost_nonzero", _mut_flag("rpc_cost_usd_micros", 1), True),
        ("nested_authority_unlocked", _mut_nested_flag, True),
        ("float_top_level", _mut_float_top, False),
        ("float_nested", _mut_float_nested, False),
        ("wrong_schema", _mut_wrong_schema, True),
        ("extra_top_key", _mut_extra_key, True),
        ("missing_disclaimer", _mut_missing_key, True),
        ("empty_disclaimer", _mut_empty_disclaimer, True),
        ("stale_report_sha256", _mut_stale_sha, False),
        ("wrong_chain_id", _mut_chain_id, True),
        ("wrong_multicall3_addr", _mut_multicall_addr, True),
        ("wrong_deposit_pool_addr", _mut_deposit_pool_addr, True),
        ("wrong_reth_addr", _mut_reth_addr, True),
        ("invalid_capture_mode", _mut_capture_mode_bad, True),
        ("live_reqs_below_min", _mut_live_reqs_too_low, True),
        ("live_url_plain_http", _mut_live_url_http, True),
        ("tampered_evidence_digest", _mut_evidence_digest, True),
        ("disallowed_rpc_method", _mut_evidence_method, True),
        ("tampered_watch_binding", _mut_watch_binding, True),
        ("credit_gt_trigger", _mut_credit_gt_trigger, True),
        ("zero_surge_threshold", _mut_zero_surge_thresh, True),
        ("tampered_max_live_reqs", _mut_max_live_reqs_param, True),
        ("current_block_rollback", _mut_block_rollback, True),
        ("live_missing_parent_hash", _mut_live_missing_parent, True),
        ("zero_reth_exchange_rate", _mut_zero_reth_rate, True),
        ("wrong_block_delta", _mut_block_delta_wrong, True),
        ("wrong_elapsed_timestamp", _mut_ts_delta_wrong, True),
        ("wrong_deposit_pool_delta", _mut_dp_delta_wrong, True),
        ("wrong_prior_block_delta", _mut_prior_block_delta_wrong, True),
        ("cl_epoch_slot_mismatch", _mut_cl_epoch_mismatch, True),
        ("mp_balance_delta_wrong", _mut_mp_delta_wrong, True),
        ("mp_prior_delta_wrong", _mut_mp_prior_delta_wrong, True),
        ("mp_early_credit_flipped", _mut_mp_early_credit_flipped, True),
        ("mp_pre_window_flipped", _mut_mp_pre_window_flipped, True),
        ("mp_unsorted_rows", _mut_mp_unsorted, True),
        ("mp_cl_utc_mismatch", _mut_mp_cl_utc_mismatch, True),
        ("verdict_downgraded", _mut_verdict_downgrade, True),
        ("material_activity_flipped", _mut_material_flipped, True),
        ("summary_tracked_count_wrong", _mut_summary_tracked_cnt, True),
        ("summary_total_curr_wrong", _mut_summary_total_curr, True),
        ("summary_credited_cnt_wrong", _mut_summary_credited_cnt, True),
        ("summary_dp_surge_flipped", _mut_summary_dp_surge_flipped, True),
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
    report = _build_rich_verified_report(tmp_path)
    mutated = copy.deepcopy(report)
    mutator(mutated)
    if reseal:
        mutated = el_watch.seal_saturn_el_balance_watch_report(mutated)
    assert el_watch.verify_saturn_el_balance_watch_report(mutated) is False, (
        f"tamper case {case_name!r} unexpectedly passed verification"
    )
    with pytest.raises(ValueError, match="unverified"):
        el_watch.render_saturn_el_balance_watch_markdown(mutated)


def test_tamper_matrix_has_at_least_35_cases() -> None:
    assert len(_tamper_cases()) >= 35


# ---------------------------------------------------------------------------
# 7. Wave 59: Dynamic RocketStorage resolution & burnable collateral audit
# ---------------------------------------------------------------------------

SATURN1_RESOLVED_DP = "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
BLOCK_26758123 = 26_758_123
BLOCK_26758123_TS = BASE_TS + 131_748
BLOCK_26758123_BASE_FEE = 68_979_057
BLOCK_26758123_RATE_WAD = 1_178_985_000_000_000_000
BLOCK_26758123_DP_BAL_WEI = 24_336_320_000_000_000_000
BLOCK_26758123_DP_NODE_WEI = 2_808_000_000_000_000_000_000
BLOCK_26758123_RETH_ETH_WEI = 730_182_629_195


def _addr_word(address: str, *, upper_prefix: bytes = b"\x00" * 12) -> str:
    return "0x" + (upper_prefix + bytes.fromhex(address[2:])).hex()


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
    rocket_storage_return_override: str | None = None,
    chain_id_override: int = 1,
    mc_block_override: int | None = None,
    mc_parent_override: str | None = None,
    http_status_on_call: dict[int, int] | None = None,
    call_log: list[dict[str, Any]] | None = None,
) -> cli.HttpPost:
    sorted_addrs = sorted(megapool_balances_wei)
    expected_rs_data = el_watch.encode_rocket_storage_get_address_calldata(
        el_watch.ROCKET_DEPOSIT_POOL_KEY_BYTES32
    )
    call_counter = [0]

    def http_post(url: str, body: bytes) -> tuple[int, bytes]:
        call_counter[0] += 1
        idx = call_counter[0]
        req = json.loads(body.decode("utf-8"))
        if call_log is not None:
            call_log.append({"call_idx": idx, "url": url, "request": req})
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
                ret = (
                    rocket_storage_return_override
                    if rocket_storage_return_override is not None
                    else _addr_word(resolved_deposit_pool_address)
                )
                return 200, canonical_json({"jsonrpc": "2.0", "id": req["id"], "result": ret})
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
                    (True, _u256_word(chain_id_override)),
                    (
                        True,
                        _u256_word(
                            block_number if mc_block_override is None else mc_block_override
                        ),
                    ),
                    (
                        True,
                        _hash_word(
                            parent_hash if mc_parent_override is None else mc_parent_override
                        ),
                    ),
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


def test_rocket_storage_selectors_and_multicall3_burnable_roundtrip_and_rejections() -> None:
    assert el_watch.ROCKET_STORAGE_ADDRESS == "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46"
    assert el_watch.ROCKET_DEPOSIT_POOL_ADDRESS == "0xdd3f50f8a6cafbe9b31a427582963f465e745af8"
    expected_key = keccak(b"contract.addressrocketDepositPool")
    assert expected_key == el_watch.ROCKET_DEPOSIT_POOL_KEY_BYTES32
    assert "0x" + expected_key.hex() == el_watch.ROCKET_DEPOSIT_POOL_KEY_HEX
    assert keccak(b"getAddress(bytes32)")[:4] == el_watch.SEL_GET_ADDRESS
    assert keccak(b"getExcessBalance()")[:4] == el_watch.SEL_GET_EXCESS_BALANCE
    assert keccak(b"getNodeBalance()")[:4] == el_watch.SEL_GET_NODE_BALANCE
    assert keccak(b"getTotalCollateral()")[:4] == el_watch.SEL_GET_TOTAL_COLLATERAL
    assert el_watch.LIVE_EL_EXPECTED_REQUESTS == 2
    assert el_watch.LIVE_EL_ROCKET_STORAGE_EXPECTED_REQUESTS == 3

    rs_calldata = el_watch.encode_rocket_storage_get_address_calldata()
    assert rs_calldata == "0x" + (el_watch.SEL_GET_ADDRESS + expected_key).hex()
    assert len(rs_calldata) == 74
    with pytest.raises(ValueError, match="32 bytes"):
        el_watch.encode_rocket_storage_get_address_calldata(b"\x01" * 31)

    # decode_address_word: valid, non-32B, dirty upper 12 bytes, zero address.
    valid_word = (b"\x00" * 12) + bytes.fromhex(SATURN1_RESOLVED_DP[2:])
    assert el_watch.decode_address_word(valid_word, "dp") == SATURN1_RESOLVED_DP
    assert (
        el_watch.decode_rocket_storage_get_address_return("0x" + valid_word.hex(), "dp")
        == SATURN1_RESOLVED_DP
    )
    with pytest.raises(el_watch.ElMulticallDecodeError, match="32 bytes"):
        el_watch.decode_address_word(b"\x00" * 20, "dp")
    with pytest.raises(el_watch.ElMulticallDecodeError, match="32 bytes"):
        el_watch.decode_address_word(b"\x00" * 33, "dp")
    with pytest.raises(el_watch.ElMulticallDecodeError, match="upper 12"):
        dirty_word = (b"\x00" * 11) + b"\x01" + bytes.fromhex(SATURN1_RESOLVED_DP[2:])
        el_watch.decode_address_word(dirty_word, "dp")
    with pytest.raises(el_watch.ElMulticallDecodeError, match="zero address"):
        el_watch.decode_address_word(b"\x00" * 32, "dp")
    with pytest.raises(el_watch.ElMulticallDecodeError, match="0x-prefixed"):
        el_watch.decode_rocket_storage_get_address_return("0x123", "dp")

    # Multicall3 burnable collateral subcall layout & allowFailure flags.
    sorted_addrs, calls = el_watch.build_el_watch_multicall3_with_burnable_collateral_calls(
        [MP_SLASHED, MP_JAN12, MP_JAN14],
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
    )
    assert sorted_addrs == [MP_JAN14, MP_JAN12, MP_SLASHED]
    assert len(calls) == 13
    assert calls[0] == (el_watch.MULTICALL3_ADDRESS, False, el_watch.SEL_GET_CHAIN_ID)
    assert calls[1] == (el_watch.MULTICALL3_ADDRESS, False, el_watch.SEL_GET_BLOCK_NUMBER)
    assert calls[2] == (el_watch.MULTICALL3_ADDRESS, False, el_watch.SEL_GET_LAST_BLOCK_HASH)
    assert calls[3] == (SATURN1_RESOLVED_DP, False, el_watch.SEL_GET_BALANCE)
    assert calls[4] == (SATURN1_RESOLVED_DP, False, el_watch.SEL_GET_EXCESS_BALANCE)
    assert calls[5] == (SATURN1_RESOLVED_DP, True, el_watch.SEL_GET_NODE_BALANCE)
    assert calls[6] == (el_watch.RETH_TOKEN_ADDRESS, False, el_watch.SEL_GET_TOTAL_COLLATERAL)
    assert calls[7] == (el_watch.RETH_TOKEN_ADDRESS, False, el_watch.SEL_GET_EXCHANGE_RATE)
    assert calls[8] == (
        el_watch.MULTICALL3_ADDRESS,
        False,
        el_watch.encode_get_eth_balance_calldata(el_watch.RETH_TOKEN_ADDRESS),
    )
    assert calls[9] == (el_watch.ROCKET_DEPOSIT_POOL_ADDRESS, True, el_watch.SEL_GET_EXCESS_BALANCE)
    assert calls[10] == (
        el_watch.MULTICALL3_ADDRESS,
        False,
        el_watch.encode_get_eth_balance_calldata(MP_JAN14),
    )

    encoded_mc = el_watch.encode_live_el_watch_multicall3_with_burnable_collateral(
        [MP_SLASHED, MP_JAN12, MP_JAN14],
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
    )
    assert encoded_mc == el_watch.encode_aggregate3_calldata(calls)

    parent_hash = _hash32("burnable-roundtrip-parent")
    full_items: list[tuple[bool, bytes]] = [
        (True, _u256_word(1)),
        (True, _u256_word(BLOCK_26758123)),
        (True, _hash_word(parent_hash)),
        (True, _u256_word(BLOCK_26758123_DP_BAL_WEI)),
        (True, _u256_word(0)),
        (True, _u256_word(BLOCK_26758123_DP_NODE_WEI)),
        (True, _u256_word(BLOCK_26758123_RETH_ETH_WEI)),
        (True, _u256_word(BLOCK_26758123_RATE_WAD)),
        (True, _u256_word(BLOCK_26758123_RETH_ETH_WEI)),
        (True, _u256_word(BLOCK_26758123_DP_BAL_WEI)),
        (True, _u256_word(7 * ETH)),
        (True, _u256_word(4 * ETH)),
        (True, _u256_word(25 * 10**16)),
    ]
    full_hex = "0x" + abi_encode(["(bool,bytes)[]"], [full_items]).hex()
    decoded = el_watch.decode_live_el_watch_multicall3_with_burnable_collateral(
        full_hex,
        megapool_addresses=[MP_SLASHED, MP_JAN12, MP_JAN14],
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        expected_block_number=BLOCK_26758123,
        expected_parent_hash=parent_hash,
    )
    assert decoded["deposit_pool_balance_wei"] == BLOCK_26758123_DP_BAL_WEI
    assert decoded["deposit_pool_excess_balance_wei"] == 0
    assert decoded["deposit_pool_node_balance_wei"] == BLOCK_26758123_DP_NODE_WEI
    assert decoded["reth_contract_eth_balance_wei"] == BLOCK_26758123_RETH_ETH_WEI
    assert decoded["reth_total_collateral_wei"] == BLOCK_26758123_RETH_ETH_WEI
    assert decoded["legacy_deposit_pool_excess_balance_wei"] == BLOCK_26758123_DP_BAL_WEI
    assert decoded["megapool_balances_wei"] == {
        MP_JAN14: 7 * ETH,
        MP_JAN12: 4 * ETH,
        MP_SLASHED: 25 * 10**16,
    }

    # Optional allowFailure subcalls ([5] getNodeBalance, [9] legacy getExcessBalance) may revert.
    optional_revert_items = list(full_items)
    optional_revert_items[5] = (False, b"")
    optional_revert_items[9] = (False, b"")
    decoded_opt = el_watch.decode_live_el_watch_multicall3_with_burnable_collateral(
        "0x" + abi_encode(["(bool,bytes)[]"], [optional_revert_items]).hex(),
        megapool_addresses=sorted_addrs,
        resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
        expected_block_number=BLOCK_26758123,
        expected_parent_hash=parent_hash,
    )
    assert decoded_opt["deposit_pool_node_balance_wei"] is None
    assert decoded_opt["legacy_deposit_pool_excess_balance_wei"] is None

    # Conservation violation (totalCollateral != rethEth + excess) MUST fail closed.
    bad_conservation = list(full_items)
    bad_conservation[6] = (True, _u256_word(BLOCK_26758123_RETH_ETH_WEI + 1))
    with pytest.raises(el_watch.ElMulticallDecodeError, match="conservation"):
        el_watch.decode_live_el_watch_multicall3_with_burnable_collateral(
            "0x" + abi_encode(["(bool,bytes)[]"], [bad_conservation]).hex(),
            megapool_addresses=sorted_addrs,
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            expected_block_number=BLOCK_26758123,
            expected_parent_hash=parent_hash,
        )

    # Excess > balance MUST fail closed.
    bad_excess_gt_bal = list(full_items)
    bad_excess_gt_bal[4] = (True, _u256_word(BLOCK_26758123_DP_BAL_WEI + 1))
    bad_excess_gt_bal[6] = (
        True,
        _u256_word(BLOCK_26758123_RETH_ETH_WEI + BLOCK_26758123_DP_BAL_WEI + 1),
    )
    with pytest.raises(el_watch.ElMulticallDecodeError, match="conservation"):
        el_watch.decode_live_el_watch_multicall3_with_burnable_collateral(
            "0x" + abi_encode(["(bool,bytes)[]"], [bad_excess_gt_bal]).hex(),
            megapool_addresses=sorted_addrs,
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            expected_block_number=BLOCK_26758123,
            expected_parent_hash=parent_hash,
        )

    # Non-upgraded (resolved == legacy) where legacy_excess disagrees with excess MUST fail closed.
    with pytest.raises(el_watch.ElMulticallDecodeError, match="disagrees"):
        el_watch.decode_live_el_watch_multicall3_with_burnable_collateral(
            full_hex,
            megapool_addresses=sorted_addrs,
            resolved_deposit_pool_address=el_watch.ROCKET_DEPOSIT_POOL_ADDRESS,
            expected_block_number=BLOCK_26758123,
            expected_parent_hash=parent_hash,
        )


def test_legacy_2_call_bit_exact_backward_compatibility(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_report, _, watcher_t1 = _build_baseline_and_cl_artifacts(tmp_path, tag="legacy_compat")
    exit_path = tmp_path.joinpath("baseline_exit.json")
    watcher_path = tmp_path.joinpath("cl_watcher.json")
    ledger_path = tmp_path.joinpath("legacy_2call.sqlite3")
    out_json = tmp_path.joinpath("legacy_report.json")
    out_snap = tmp_path.joinpath("legacy_snap.json")
    out_md = tmp_path.joinpath("legacy_report.md")

    exit_path.write_bytes(canonical_json(exit_report) + b"\n")
    watcher_path.write_bytes(canonical_json(watcher_t1) + b"\n")

    live_blk = BASE_BLOCK + 300
    live_hash = _hash32("legacy-compat-blk-300")
    live_parent = _hash32("legacy-compat-parent-300")
    live_balances = {
        MP_JAN12: 4_500_000_000_000_000_000,
        MP_JAN14: 7_200_000_000_000_000_000,
        MP_SLASHED: 250_000_000_000_000_000,
    }
    call_log: list[dict[str, Any]] = []
    clock = _FakeClock()

    rc = cli.main(
        [
            "--live-el",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--unlock-watcher-json",
            str(watcher_path),
            "--ledger-path",
            str(ledger_path),
            "--output-snapshot-json",
            str(out_snap),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        http_post=_make_mock_el_http(
            block_number=live_blk,
            block_hash=live_hash,
            parent_hash=live_parent,
            block_timestamp=BASE_TS + 3_600,
            base_fee_wei=100_000_000,
            deposit_pool_balance_wei=BLOCK_26758123_DP_BAL_WEI,
            reth_exchange_rate_wad=BLOCK_26758123_RATE_WAD,
            megapool_balances_wei=live_balances,
            call_log=call_log,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc == 0
    assert len(call_log) == 2
    assert call_log[0]["request"]["method"] == "eth_getBlockByNumber"
    assert call_log[1]["request"]["method"] == "eth_call"
    assert call_log[1]["request"]["params"][0]["to"] == el_watch.MULTICALL3_ADDRESS

    stdout_doc = el_watch.strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(stdout_doc, dict)
    assert "resolved_deposit_pool_address" not in stdout_doc
    assert "immediately_burnable_eth_wei" not in stdout_doc
    assert stdout_doc["el_requests_used"] == 2

    written = el_watch.strict_json_loads(out_json.read_bytes())
    assert isinstance(written, dict)
    assert set(written) == el_watch._REPORT_KEYS
    assert "burnable_collateral_audit" not in written
    assert written["provenance"]["deposit_pool_address"] == el_watch.ROCKET_DEPOSIT_POOL_ADDRESS
    assert written["current_el"]["deposit_pool_excess_wei"] is None
    assert el_watch.verify_saturn_el_balance_watch_report(written)

    # Bit-exact match against direct offline-style builder call with same inputs & evidence.
    rebuilt = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=el_watch.strict_json_loads(out_snap.read_bytes()),
        optional_unlock_watcher=watcher_t1,
        capture_mode=el_watch.CAPTURE_MODE_LIVE_EL_PROBE,
        el_requests_used=2,
        rpc_url_redacted=cli.DEFAULT_RPC_URL,
        rpc_evidence=written["provenance"]["rpc_evidence"],
        baseline_exit_unlocks_file_sha256=sha256_hex(exit_path.read_bytes()),
        current_el_snapshot_file_sha256=sha256_hex(out_snap.read_bytes()),
        cl_source_file_sha256=sha256_hex(watcher_path.read_bytes()),
    )
    assert canonical_json(written) == canonical_json(rebuilt)
    assert written["report_sha256"] == rebuilt["report_sha256"]
    assert "Burnable Collateral" not in out_md.read_text(encoding="utf-8")


def test_cli_live_3_call_rocket_storage_block_26758123_saturn1_queue_locked_trap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_report, _, watcher_t1 = _build_baseline_and_cl_artifacts(tmp_path, tag="b26758123")
    exit_path = tmp_path.joinpath("baseline_exit.json")
    watcher_path = tmp_path.joinpath("cl_watcher.json")
    ledger_path = tmp_path.joinpath("b26758123_3call.sqlite3")
    out_json = tmp_path.joinpath("b26758123_watch.json")
    out_snap = tmp_path.joinpath("b26758123_snap.json")
    out_md = tmp_path.joinpath("b26758123_watch.md")

    exit_path.write_bytes(canonical_json(exit_report) + b"\n")
    watcher_path.write_bytes(canonical_json(watcher_t1) + b"\n")

    blk_hash = _hash32("mainnet-26758123")
    parent_hash = _hash32("mainnet-26758122")
    live_balances = {
        MP_JAN12: 4_500_000_000_000_000_000,
        MP_JAN14: 7_200_000_000_000_000_000,
        MP_SLASHED: 250_000_000_000_000_000,
    }
    call_log: list[dict[str, Any]] = []
    clock = _FakeClock()

    rc = cli.main(
        [
            "--live-el",
            "--resolve-rocket-storage",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--unlock-watcher-json",
            str(watcher_path),
            "--ledger-path",
            str(ledger_path),
            "--max-requests",
            "4",
            "--output-snapshot-json",
            str(out_snap),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        http_post=_make_mock_rocket_storage_el_http(
            block_number=BLOCK_26758123,
            block_hash=blk_hash,
            parent_hash=parent_hash,
            block_timestamp=BLOCK_26758123_TS,
            base_fee_wei=BLOCK_26758123_BASE_FEE,
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            deposit_pool_balance_wei=BLOCK_26758123_DP_BAL_WEI,
            deposit_pool_excess_balance_wei=0,
            deposit_pool_node_balance_wei=BLOCK_26758123_DP_NODE_WEI,
            reth_contract_eth_balance_wei=BLOCK_26758123_RETH_ETH_WEI,
            reth_total_collateral_wei=BLOCK_26758123_RETH_ETH_WEI,
            reth_exchange_rate_wad=BLOCK_26758123_RATE_WAD,
            legacy_deposit_pool_excess_balance_wei=BLOCK_26758123_DP_BAL_WEI,
            megapool_balances_wei=live_balances,
            call_log=call_log,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc == 0
    assert len(call_log) == 3
    assert call_log[0]["request"]["method"] == "eth_getBlockByNumber"
    assert call_log[1]["request"]["method"] == "eth_call"
    assert call_log[1]["request"]["params"][0]["to"] == el_watch.ROCKET_STORAGE_ADDRESS
    assert call_log[1]["request"]["params"][1] == hex(BLOCK_26758123)
    assert call_log[2]["request"]["method"] == "eth_call"
    assert call_log[2]["request"]["params"][0]["to"] == el_watch.MULTICALL3_ADDRESS
    assert call_log[2]["request"]["params"][1] == hex(BLOCK_26758123)

    policy = BudgetPolicy(source=cli.SOURCE_ALIAS, max_requests=4, min_interval_ms=100)
    with RpcBudget(ledger_path, (policy,), read_only=True) as budget:
        assert budget.counts()[cli.SOURCE_ALIAS] == 3

    stdout_doc = el_watch.strict_json_loads(capsys.readouterr().out.encode("utf-8"))
    assert isinstance(stdout_doc, dict)
    assert stdout_doc["el_requests_used"] == 3
    assert stdout_doc["rpc_cost_usd_micros"] == 0
    assert stdout_doc["resolved_deposit_pool_address"] == SATURN1_RESOLVED_DP
    assert stdout_doc["immediately_burnable_eth_wei"] == str(BLOCK_26758123_RETH_ETH_WEI)
    assert stdout_doc["deposit_pool_surge_is_queue_locked"] is True
    assert stdout_doc["immediate_burnable_surge_detected"] is False
    assert stdout_doc["legacy_stale_address_phantom_detected"] is True

    written = el_watch.strict_json_loads(out_json.read_bytes())
    assert isinstance(written, dict)
    assert el_watch.verify_saturn_el_balance_watch_report(written)
    assert set(written) == el_watch._REPORT_KEYS | {"burnable_collateral_audit"}
    assert written["provenance"]["deposit_pool_address"] == SATURN1_RESOLVED_DP
    assert written["provenance"]["el_requests_used"] == 3
    assert written["current_el"]["deposit_pool_balance_wei"] == str(BLOCK_26758123_DP_BAL_WEI)
    assert written["current_el"]["deposit_pool_excess_wei"] == "0"
    assert written["summary"]["deposit_pool_surge_detected"] is True
    assert written["el_watch_verdict"] == el_watch.VERDICT_DEPOSIT_POOL_SURGE_OBSERVED

    audit = written["burnable_collateral_audit"]
    assert audit["rocket_storage_address"] == el_watch.ROCKET_STORAGE_ADDRESS
    assert audit["rocket_deposit_pool_key_bytes32"] == el_watch.ROCKET_DEPOSIT_POOL_KEY_HEX
    assert audit["resolved_deposit_pool_address"] == SATURN1_RESOLVED_DP
    assert audit["legacy_deposit_pool_address"] == el_watch.ROCKET_DEPOSIT_POOL_ADDRESS
    assert audit["deposit_pool_upgraded_from_legacy"] is True
    assert audit["reth_token_address"] == el_watch.RETH_TOKEN_ADDRESS
    assert audit["deposit_pool_balance_wei"] == str(BLOCK_26758123_DP_BAL_WEI)
    assert audit["deposit_pool_excess_balance_wei"] == "0"
    assert audit["deposit_pool_node_balance_wei"] == str(BLOCK_26758123_DP_NODE_WEI)
    assert audit["queue_locked_deposit_pool_wei"] == str(BLOCK_26758123_DP_BAL_WEI)
    assert audit["reth_contract_eth_balance_wei"] == str(BLOCK_26758123_RETH_ETH_WEI)
    assert audit["reth_total_collateral_wei"] == str(BLOCK_26758123_RETH_ETH_WEI)
    assert audit["immediately_burnable_eth_wei"] == str(BLOCK_26758123_RETH_ETH_WEI)
    assert audit["conservation_verified"] is True
    assert audit["legacy_deposit_pool_excess_balance_wei"] == str(BLOCK_26758123_DP_BAL_WEI)
    assert audit["legacy_excess_phantom_wei"] == str(BLOCK_26758123_DP_BAL_WEI)
    assert audit["legacy_stale_address_phantom_detected"] is True
    assert audit["deposit_pool_surge_is_queue_locked"] is True
    assert audit["immediate_burnable_surge_detected"] is False

    md_text = out_md.read_text(encoding="utf-8")
    assert "## Burnable Collateral & Queue-Lock Audit" in md_text
    assert SATURN1_RESOLVED_DP in md_text
    assert "2,808.000000 ETH" in md_text
    assert str(BLOCK_26758123_RETH_ETH_WEI) in md_text
    assert "DepositPool Surge Is Queue-Locked | **`True`**" in md_text
    assert "Immediate Burnable Surge Detected | **`False`**" in md_text

    # Offline round-trip (0 RPC!) from the saved --output-snapshot-json preserves the full audit!
    offline_out = tmp_path.joinpath("b26758123_offline.json")
    rc_off = cli.main(
        [
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--current-el-snapshot-json",
            str(out_snap),
            "--unlock-watcher-json",
            str(watcher_path),
            "--output-json",
            str(offline_out),
        ]
    )
    assert rc_off == 0
    offline_doc = el_watch.strict_json_loads(offline_out.read_bytes())
    assert isinstance(offline_doc, dict)
    assert el_watch.verify_saturn_el_balance_watch_report(offline_doc)
    assert offline_doc["provenance"]["capture_mode"] == el_watch.CAPTURE_MODE_OFFLINE_SNAPSHOT
    assert offline_doc["provenance"]["el_requests_used"] == 0
    assert offline_doc["provenance"]["deposit_pool_address"] == SATURN1_RESOLVED_DP
    assert offline_doc["burnable_collateral_audit"] == audit

    # --resolve-rocket-storage without --live-el is refused (exit code 2).
    rc_bad_flag = cli.main(
        [
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--current-el-snapshot-json",
            str(out_snap),
            "--resolve-rocket-storage",
            "--output-json",
            str(tmp_path.joinpath("bad_flag.json")),
        ]
    )
    assert rc_bad_flag == 2


def test_real_burnable_surge_and_rocket_storage_live_faults(tmp_path: Path) -> None:
    exit_report, _, watcher_t1 = _build_baseline_and_cl_artifacts(tmp_path, tag="real_surge")
    exit_path = tmp_path.joinpath("baseline_exit.json")
    exit_path.write_bytes(canonical_json(exit_report) + b"\n")
    clock = _FakeClock()

    # 1. Real burnable surge: 8 ETH immediately burnable (>= 5 ETH surge threshold).
    out_surge = tmp_path.joinpath("real_burnable_surge.json")
    ledger_surge = tmp_path.joinpath("real_burnable_surge.sqlite3")
    rc_surge = cli.main(
        [
            "--live-el",
            "--resolve-rocket-storage",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--ledger-path",
            str(ledger_surge),
            "--output-json",
            str(out_surge),
        ],
        http_post=_make_mock_rocket_storage_el_http(
            block_number=BLOCK_26758123 + 10,
            block_hash=_hash32("surge-blk-8eth"),
            parent_hash=_hash32("surge-parent-8eth"),
            block_timestamp=BLOCK_26758123_TS + 120,
            base_fee_wei=BLOCK_26758123_BASE_FEE,
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            deposit_pool_balance_wei=8 * ETH,
            deposit_pool_excess_balance_wei=8 * ETH,
            deposit_pool_node_balance_wei=0,
            reth_contract_eth_balance_wei=0,
            reth_total_collateral_wei=8 * ETH,
            reth_exchange_rate_wad=BLOCK_26758123_RATE_WAD,
            legacy_deposit_pool_excess_balance_wei=0,
            megapool_balances_wei={
                MP_JAN12: 4_500_000_000_000_000_000,
                MP_JAN14: 7_200_000_000_000_000_000,
                MP_SLASHED: 250_000_000_000_000_000,
            },
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_surge == 0
    surge_doc = el_watch.strict_json_loads(out_surge.read_bytes())
    assert isinstance(surge_doc, dict)
    assert el_watch.verify_saturn_el_balance_watch_report(surge_doc)
    surge_audit = surge_doc["burnable_collateral_audit"]
    assert surge_audit["immediately_burnable_eth_wei"] == str(8 * ETH)
    assert surge_audit["queue_locked_deposit_pool_wei"] == "0"
    assert surge_audit["immediate_burnable_surge_detected"] is True
    assert surge_audit["deposit_pool_surge_is_queue_locked"] is False
    assert surge_audit["legacy_stale_address_phantom_detected"] is False
    assert surge_audit["conservation_verified"] is True

    # 2. Direct Megapool inflow to rETH (0 DepositPool balance, 8 ETH on RocketTokenRETH).
    direct_snap = _make_el_snapshot(
        exit_report,
        block_offset=400,
        ts_offset=4_800,
        deposit_pool_balance_wei=0,
    )
    direct_rep = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=direct_snap,
        optional_unlock_watcher=watcher_t1,
        burnable_collateral_audit={
            "resolved_deposit_pool_address": SATURN1_RESOLVED_DP,
            "deposit_pool_excess_balance_wei": 0,
            "reth_contract_eth_balance_wei": 8 * ETH,
            "reth_total_collateral_wei": 8 * ETH,
        },
    )
    assert el_watch.verify_saturn_el_balance_watch_report(direct_rep)
    assert direct_rep["burnable_collateral_audit"]["immediate_burnable_surge_detected"] is True
    assert direct_rep["burnable_collateral_audit"]["deposit_pool_surge_is_queue_locked"] is False
    assert direct_rep["burnable_collateral_audit"]["deposit_pool_node_balance_wei"] is None
    assert direct_rep["burnable_collateral_audit"]["legacy_deposit_pool_excess_balance_wei"] is None
    assert direct_rep["burnable_collateral_audit"]["legacy_excess_phantom_wei"] is None
    assert direct_rep["burnable_collateral_audit"]["legacy_stale_address_phantom_detected"] is False

    # 3. Preflight rejects 3-call RocketStorage probe when only 2 calls remain on ledger (0 HTTP!).
    low_ledger = tmp_path.joinpath("low_2_remaining.sqlite3")
    policy = BudgetPolicy(
        source=cli.SOURCE_ALIAS,
        max_requests=4,
        min_interval_ms=cli.DEFAULT_MIN_INTERVAL_MS,
    )
    with RpcBudget(low_ledger, (policy,)) as budget:
        for _ in range(2):
            wait = budget.reserve_now(cli.SOURCE_ALIAS, clock=clock)
            if wait:
                clock.sleep(wait)
                assert budget.reserve_now(cli.SOURCE_ALIAS, clock=clock) == 0
    low_calls: list[dict[str, Any]] = []
    rc_low = cli.main(
        [
            "--live-el",
            "--resolve-rocket-storage",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--ledger-path",
            str(low_ledger),
            "--max-requests",
            "4",
            "--output-json",
            str(tmp_path.joinpath("low_out.json")),
        ],
        http_post=_make_mock_rocket_storage_el_http(
            block_number=BLOCK_26758123 + 11,
            block_hash=_hash32("low-blk"),
            parent_hash=_hash32("low-parent"),
            block_timestamp=BLOCK_26758123_TS + 132,
            base_fee_wei=BLOCK_26758123_BASE_FEE,
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            deposit_pool_balance_wei=0,
            deposit_pool_excess_balance_wei=0,
            deposit_pool_node_balance_wei=0,
            reth_contract_eth_balance_wei=0,
            reth_total_collateral_wei=0,
            reth_exchange_rate_wad=BLOCK_26758123_RATE_WAD,
            legacy_deposit_pool_excess_balance_wei=0,
            megapool_balances_wei={MP_JAN12: 0, MP_JAN14: 0, MP_SLASHED: 0},
            call_log=low_calls,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_low == 1
    assert len(low_calls) == 0

    # 4. RocketStorage returning zero address or dirty upper bytes stops at call 2 (no call 3!).
    for tag, bad_word in (
        ("zero_addr", "0x" + "00" * 32),
        ("dirty_word", _addr_word(SATURN1_RESOLVED_DP, upper_prefix=b"\x00" * 11 + b"\xff")),
    ):
        rs_calls: list[dict[str, Any]] = []
        rs_ledger = tmp_path.joinpath(f"rs_{tag}.sqlite3")
        rs_out = tmp_path.joinpath(f"rs_{tag}.json")
        rc_rs = cli.main(
            [
                "--live-el",
                "--resolve-rocket-storage",
                "--baseline-exit-unlocks-json",
                str(exit_path),
                "--ledger-path",
                str(rs_ledger),
                "--output-json",
                str(rs_out),
            ],
            http_post=_make_mock_rocket_storage_el_http(
                block_number=BLOCK_26758123 + 12,
                block_hash=_hash32(f"rs-{tag}"),
                parent_hash=_hash32(f"rs-p-{tag}"),
                block_timestamp=BLOCK_26758123_TS + 144,
                base_fee_wei=BLOCK_26758123_BASE_FEE,
                resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
                deposit_pool_balance_wei=0,
                deposit_pool_excess_balance_wei=0,
                deposit_pool_node_balance_wei=0,
                reth_contract_eth_balance_wei=0,
                reth_total_collateral_wei=0,
                reth_exchange_rate_wad=BLOCK_26758123_RATE_WAD,
                legacy_deposit_pool_excess_balance_wei=0,
                megapool_balances_wei={MP_JAN12: 0, MP_JAN14: 0, MP_SLASHED: 0},
                rocket_storage_return_override=bad_word,
                call_log=rs_calls,
            ),
            clock=clock,
            sleep_ms=clock.sleep,
        )
        assert rc_rs == 1
        assert len(rs_calls) == 2
        assert not rs_out.exists()
        with RpcBudget(rs_ledger, (policy,), read_only=True) as budget:
            assert budget.counts()[cli.SOURCE_ALIAS] == 2

    # 5. Live Multicall3 conservation violation fails closed with exit code 1 and writes no file.
    cons_out = tmp_path.joinpath("cons_fail.json")
    rc_cons = cli.main(
        [
            "--live-el",
            "--resolve-rocket-storage",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--ledger-path",
            str(tmp_path.joinpath("cons_fail.sqlite3")),
            "--output-json",
            str(cons_out),
        ],
        http_post=_make_mock_rocket_storage_el_http(
            block_number=BLOCK_26758123 + 13,
            block_hash=_hash32("cons-blk"),
            parent_hash=_hash32("cons-parent"),
            block_timestamp=BLOCK_26758123_TS + 156,
            base_fee_wei=BLOCK_26758123_BASE_FEE,
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            deposit_pool_balance_wei=BLOCK_26758123_DP_BAL_WEI,
            deposit_pool_excess_balance_wei=0,
            deposit_pool_node_balance_wei=BLOCK_26758123_DP_NODE_WEI,
            reth_contract_eth_balance_wei=BLOCK_26758123_RETH_ETH_WEI,
            reth_total_collateral_wei=BLOCK_26758123_RETH_ETH_WEI + 123,
            reth_exchange_rate_wad=BLOCK_26758123_RATE_WAD,
            legacy_deposit_pool_excess_balance_wei=BLOCK_26758123_DP_BAL_WEI,
            megapool_balances_wei={MP_JAN12: 0, MP_JAN14: 0, MP_SLASHED: 0},
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_cons == 1
    assert not cons_out.exists()

    # 6. HTTP 429 on RocketStorage call 2 stops immediately with zero retry.
    calls_429: list[dict[str, Any]] = []
    ledger_429 = tmp_path.joinpath("rs_429.sqlite3")
    rc_429 = cli.main(
        [
            "--live-el",
            "--resolve-rocket-storage",
            "--baseline-exit-unlocks-json",
            str(exit_path),
            "--ledger-path",
            str(ledger_429),
            "--output-json",
            str(tmp_path.joinpath("rs_429.json")),
        ],
        http_post=_make_mock_rocket_storage_el_http(
            block_number=BLOCK_26758123 + 14,
            block_hash=_hash32("rs-429"),
            parent_hash=_hash32("rs-p-429"),
            block_timestamp=BLOCK_26758123_TS + 168,
            base_fee_wei=BLOCK_26758123_BASE_FEE,
            resolved_deposit_pool_address=SATURN1_RESOLVED_DP,
            deposit_pool_balance_wei=0,
            deposit_pool_excess_balance_wei=0,
            deposit_pool_node_balance_wei=0,
            reth_contract_eth_balance_wei=0,
            reth_total_collateral_wei=0,
            reth_exchange_rate_wad=BLOCK_26758123_RATE_WAD,
            legacy_deposit_pool_excess_balance_wei=0,
            megapool_balances_wei={MP_JAN12: 0, MP_JAN14: 0, MP_SLASHED: 0},
            http_status_on_call={2: 429},
            call_log=calls_429,
        ),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_429 == 1
    assert len(calls_429) == 2
    with RpcBudget(ledger_429, (policy,), read_only=True) as budget:
        assert budget.counts()[cli.SOURCE_ALIAS] == 2


# ---------------------------------------------------------------------------
# 8. >=25-case fail-closed tamper matrix on burnable_collateral_audit
# ---------------------------------------------------------------------------


def _build_verified_burnable_audit_report(tmp_path: Path) -> dict[str, Any]:
    exit_report, _, watcher_t1 = _build_baseline_and_cl_artifacts(tmp_path, tag="audit_tamper")
    snap = _make_el_snapshot(
        exit_report,
        block_offset=10_979,
        ts_offset=131_748,
        base_fee_wei=BLOCK_26758123_BASE_FEE,
        deposit_pool_balance_wei=BLOCK_26758123_DP_BAL_WEI,
        reth_exchange_rate_wad=BLOCK_26758123_RATE_WAD,
        include_parent_hash=True,
    )
    snap["deposit_pool_address"] = SATURN1_RESOLVED_DP
    snap["deposit_pool_excess_wei"] = "0"
    evidence = [
        {
            "id": 1,
            "stage": "header",
            "method": "eth_getBlockByNumber",
            "status_code": 200,
            "request_sha256": sha256_hex(b"rs-req-1"),
            "response_sha256": sha256_hex(b"rs-resp-1"),
        },
        {
            "id": 2,
            "stage": "rocket_storage_deposit_pool",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(b"rs-req-2"),
            "response_sha256": sha256_hex(b"rs-resp-2"),
        },
        {
            "id": 3,
            "stage": "multicall3_el_state",
            "method": "eth_call",
            "status_code": 200,
            "request_sha256": sha256_hex(b"rs-req-3"),
            "response_sha256": sha256_hex(b"rs-resp-3"),
        },
    ]
    report = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=snap,
        optional_unlock_watcher=watcher_t1,
        capture_mode=el_watch.CAPTURE_MODE_LIVE_EL_PROBE,
        el_requests_used=3,
        rpc_url_redacted=cli.DEFAULT_RPC_URL,
        rpc_evidence=evidence,
        burnable_collateral_audit={
            "resolved_deposit_pool_address": SATURN1_RESOLVED_DP,
            "deposit_pool_balance_wei": BLOCK_26758123_DP_BAL_WEI,
            "deposit_pool_excess_balance_wei": 0,
            "deposit_pool_node_balance_wei": BLOCK_26758123_DP_NODE_WEI,
            "reth_contract_eth_balance_wei": BLOCK_26758123_RETH_ETH_WEI,
            "reth_total_collateral_wei": BLOCK_26758123_RETH_ETH_WEI,
            "legacy_deposit_pool_excess_balance_wei": BLOCK_26758123_DP_BAL_WEI,
        },
    )
    assert el_watch.verify_saturn_el_balance_watch_report(report)
    return report


def _burnable_audit_tamper_cases() -> list[tuple[str, Callable[[dict[str, Any]], None], bool]]:
    """Return 32 distinct fail-closed tamper cases on burnable_collateral_audit."""

    def _mut_audit_none(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"] = None

    def _mut_audit_extra_key(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["extra_audit_field"] = "x"

    def _mut_audit_missing_key(r: dict[str, Any]) -> None:
        del r["burnable_collateral_audit"]["conservation_verified"]

    def _mut_audit_float(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["deposit_pool_excess_balance_wei"] = 0.0

    def _mut_audit_nested_auth(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["execution_eligible"] = True

    def _mut_wrong_rocket_storage(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["rocket_storage_address"] = _addr(0x1111)

    def _mut_wrong_storage_key(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["rocket_deposit_pool_key_bytes32"] = "0x" + "aa" * 32

    def _mut_zero_resolved_dp(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["resolved_deposit_pool_address"] = el_watch.ZERO_ADDRESS
        r["provenance"]["deposit_pool_address"] = el_watch.ZERO_ADDRESS

    def _mut_upper_resolved_dp(r: dict[str, Any]) -> None:
        upper_dp = "0x" + SATURN1_RESOLVED_DP[2:].upper()
        r["burnable_collateral_audit"]["resolved_deposit_pool_address"] = upper_dp
        r["provenance"]["deposit_pool_address"] = upper_dp

    def _mut_wrong_legacy_dp(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["legacy_deposit_pool_address"] = SATURN1_RESOLVED_DP

    def _mut_upgraded_flipped(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["deposit_pool_upgraded_from_legacy"] = False

    def _mut_wrong_reth_addr(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["reth_token_address"] = _addr(0x2222)

    def _mut_provenance_dp_mismatch(r: dict[str, Any]) -> None:
        r["provenance"]["deposit_pool_address"] = el_watch.ROCKET_DEPOSIT_POOL_ADDRESS

    def _mut_dp_bal_mismatch_current_el(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["deposit_pool_balance_wei"] = str(
            BLOCK_26758123_DP_BAL_WEI + 1
        )
        r["burnable_collateral_audit"]["queue_locked_deposit_pool_wei"] = str(
            BLOCK_26758123_DP_BAL_WEI + 1
        )

    def _mut_current_el_excess_mismatch(r: dict[str, Any]) -> None:
        r["current_el"]["deposit_pool_excess_wei"] = "1"

    def _mut_current_el_excess_none(r: dict[str, Any]) -> None:
        r["current_el"]["deposit_pool_excess_wei"] = None

    def _mut_excess_gt_balance(r: dict[str, Any]) -> None:
        too_big = BLOCK_26758123_DP_BAL_WEI + 1
        r["burnable_collateral_audit"]["deposit_pool_excess_balance_wei"] = str(too_big)
        r["current_el"]["deposit_pool_excess_wei"] = str(too_big)
        r["burnable_collateral_audit"]["queue_locked_deposit_pool_wei"] = "0"
        r["burnable_collateral_audit"]["reth_total_collateral_wei"] = str(
            BLOCK_26758123_RETH_ETH_WEI + too_big
        )
        r["burnable_collateral_audit"]["immediately_burnable_eth_wei"] = str(
            BLOCK_26758123_RETH_ETH_WEI + too_big
        )

    def _mut_queue_locked_wrong(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["queue_locked_deposit_pool_wei"] = "0"

    def _mut_conservation_broken(r: dict[str, Any]) -> None:
        broken = str(BLOCK_26758123_RETH_ETH_WEI + 1)
        r["burnable_collateral_audit"]["reth_total_collateral_wei"] = broken
        r["burnable_collateral_audit"]["immediately_burnable_eth_wei"] = broken

    def _mut_conservation_verified_false(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["conservation_verified"] = False

    def _mut_conservation_verified_int(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["conservation_verified"] = 1

    def _mut_immediately_burnable_mismatch(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["immediately_burnable_eth_wei"] = str(
            BLOCK_26758123_RETH_ETH_WEI + 1
        )

    def _mut_reth_contract_eth_tampered(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["reth_contract_eth_balance_wei"] = "0"

    def _mut_node_bal_leading_zero(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["deposit_pool_node_balance_wei"] = "01"

    def _mut_node_bal_uint256_overflow(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["deposit_pool_node_balance_wei"] = str(
            el_watch.UINT256_MAX + 1
        )

    def _mut_legacy_none_but_phantom_set(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["legacy_deposit_pool_excess_balance_wei"] = None

    def _mut_legacy_set_but_phantom_none(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["legacy_excess_phantom_wei"] = None

    def _mut_legacy_phantom_wrong(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["legacy_excess_phantom_wei"] = "1"

    def _mut_legacy_stale_flag_flipped(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["legacy_stale_address_phantom_detected"] = False

    def _mut_surge_queue_locked_flipped(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["deposit_pool_surge_is_queue_locked"] = False

    def _mut_immediate_surge_flipped(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["immediate_burnable_surge_detected"] = True

    def _mut_live_reqs_dropped_to_2(r: dict[str, Any]) -> None:
        r["provenance"]["el_requests_used"] = 2
        r["provenance"]["evidence_count"] = 2
        r["provenance"]["rpc_evidence"] = r["provenance"]["rpc_evidence"][:2]
        r["provenance"]["evidence_digest_sha256"] = sha256_hex(
            canonical_json(r["provenance"]["rpc_evidence"])
        )

    def _mut_non_upgraded_legacy_disagrees(r: dict[str, Any]) -> None:
        r["burnable_collateral_audit"]["resolved_deposit_pool_address"] = (
            el_watch.ROCKET_DEPOSIT_POOL_ADDRESS
        )
        r["provenance"]["deposit_pool_address"] = el_watch.ROCKET_DEPOSIT_POOL_ADDRESS
        r["burnable_collateral_audit"]["deposit_pool_upgraded_from_legacy"] = False
        r["burnable_collateral_audit"]["legacy_stale_address_phantom_detected"] = False

    return [
        ("audit_is_none", _mut_audit_none, True),
        ("audit_extra_key", _mut_audit_extra_key, True),
        ("audit_missing_key", _mut_audit_missing_key, True),
        ("audit_float_value", _mut_audit_float, False),
        ("audit_nested_authority", _mut_audit_nested_auth, True),
        ("wrong_rocket_storage_addr", _mut_wrong_rocket_storage, True),
        ("wrong_storage_key_bytes32", _mut_wrong_storage_key, True),
        ("zero_resolved_dp_addr", _mut_zero_resolved_dp, True),
        ("upper_resolved_dp_addr", _mut_upper_resolved_dp, True),
        ("wrong_legacy_dp_addr", _mut_wrong_legacy_dp, True),
        ("upgraded_flag_flipped", _mut_upgraded_flipped, True),
        ("wrong_reth_token_addr", _mut_wrong_reth_addr, True),
        ("provenance_dp_mismatch", _mut_provenance_dp_mismatch, True),
        ("dp_balance_mismatch_current_el", _mut_dp_bal_mismatch_current_el, True),
        ("current_el_excess_mismatch", _mut_current_el_excess_mismatch, True),
        ("current_el_excess_none", _mut_current_el_excess_none, True),
        ("excess_gt_balance", _mut_excess_gt_balance, True),
        ("queue_locked_wrong", _mut_queue_locked_wrong, True),
        ("conservation_broken", _mut_conservation_broken, True),
        ("conservation_verified_false", _mut_conservation_verified_false, True),
        ("conservation_verified_int", _mut_conservation_verified_int, True),
        ("immediately_burnable_mismatch", _mut_immediately_burnable_mismatch, True),
        ("reth_contract_eth_tampered", _mut_reth_contract_eth_tampered, True),
        ("node_balance_leading_zero", _mut_node_bal_leading_zero, True),
        ("node_balance_uint256_overflow", _mut_node_bal_uint256_overflow, True),
        ("legacy_none_but_phantom_set", _mut_legacy_none_but_phantom_set, True),
        ("legacy_set_but_phantom_none", _mut_legacy_set_but_phantom_none, True),
        ("legacy_phantom_arithmetic_wrong", _mut_legacy_phantom_wrong, True),
        ("legacy_stale_flag_flipped", _mut_legacy_stale_flag_flipped, True),
        ("surge_queue_locked_flipped", _mut_surge_queue_locked_flipped, True),
        ("immediate_burnable_surge_flipped", _mut_immediate_surge_flipped, True),
        ("live_audit_reqs_dropped_to_2", _mut_live_reqs_dropped_to_2, True),
        ("non_upgraded_legacy_disagrees", _mut_non_upgraded_legacy_disagrees, True),
    ]


@pytest.mark.parametrize(
    ("case_name", "mutator", "reseal"),
    _burnable_audit_tamper_cases(),
    ids=[case[0] for case in _burnable_audit_tamper_cases()],
)
def test_burnable_collateral_audit_tamper_matrix_fail_closed(
    tmp_path: Path,
    case_name: str,
    mutator: Callable[[dict[str, Any]], None],
    reseal: bool,
) -> None:
    report = _build_verified_burnable_audit_report(tmp_path)
    mutated = copy.deepcopy(report)
    mutator(mutated)
    if reseal:
        mutated = el_watch.seal_saturn_el_balance_watch_report(mutated)
    assert el_watch.verify_saturn_el_balance_watch_report(mutated) is False, (
        f"burnable_collateral_audit tamper case {case_name!r} unexpectedly passed verification"
    )
    with pytest.raises(ValueError, match="unverified"):
        el_watch.render_saturn_el_balance_watch_markdown(mutated)


def test_burnable_audit_tamper_matrix_has_at_least_25_cases() -> None:
    assert len(_burnable_audit_tamper_cases()) >= 25


def test_burnable_collateral_audit_builder_input_rejections(tmp_path: Path) -> None:
    exit_report, _, watcher_t1 = _build_baseline_and_cl_artifacts(tmp_path, tag="audit_rej")
    base_snap = _make_el_snapshot(
        exit_report,
        block_offset=500,
        ts_offset=6_000,
        deposit_pool_balance_wei=BLOCK_26758123_DP_BAL_WEI,
    )
    valid_audit = {
        "resolved_deposit_pool_address": SATURN1_RESOLVED_DP,
        "deposit_pool_balance_wei": BLOCK_26758123_DP_BAL_WEI,
        "deposit_pool_excess_balance_wei": 0,
        "deposit_pool_node_balance_wei": BLOCK_26758123_DP_NODE_WEI,
        "reth_contract_eth_balance_wei": BLOCK_26758123_RETH_ETH_WEI,
        "reth_total_collateral_wei": BLOCK_26758123_RETH_ETH_WEI,
        "legacy_deposit_pool_excess_balance_wei": BLOCK_26758123_DP_BAL_WEI,
    }

    # 1. Legacy snapshot (no burnable audit) rejects upgraded deposit_pool_address.
    legacy_bad_dp = {**base_snap, "deposit_pool_address": SATURN1_RESOLVED_DP}
    with pytest.raises(ValueError, match="canonical RocketDepositPool"):
        el_watch.build_saturn_el_balance_watch_report(
            baseline_exit_unlocks=exit_report,
            current_el_snapshot=legacy_bad_dp,
        )

    # 2. Snapshot deposit_pool_address conflict with burnable_collateral_audit.
    snap_dp_conflict = {**base_snap, "deposit_pool_address": el_watch.ROCKET_DEPOSIT_POOL_ADDRESS}
    with pytest.raises(ValueError, match="conflicts with burnable_collateral_audit"):
        el_watch.build_saturn_el_balance_watch_report(
            baseline_exit_unlocks=exit_report,
            current_el_snapshot=snap_dp_conflict,
            burnable_collateral_audit=valid_audit,
        )

    # 3. Snapshot deposit_pool_excess_wei conflict with burnable_collateral_audit.
    snap_exc_conflict = {**base_snap, "deposit_pool_excess_wei": "1"}
    with pytest.raises(ValueError, match="deposit_pool_excess_wei"):
        el_watch.build_saturn_el_balance_watch_report(
            baseline_exit_unlocks=exit_report,
            current_el_snapshot=snap_exc_conflict,
            burnable_collateral_audit=valid_audit,
        )

    # 4. Conservation violation in burnable_collateral_audit rejected fail-closed.
    bad_cons = {**valid_audit, "reth_total_collateral_wei": BLOCK_26758123_RETH_ETH_WEI + 1}
    with pytest.raises(ValueError, match="conservation"):
        el_watch.build_saturn_el_balance_watch_report(
            baseline_exit_unlocks=exit_report,
            current_el_snapshot=base_snap,
            burnable_collateral_audit=bad_cons,
        )

    # 5. Conflicting pre-derived boolean in burnable_collateral_audit rejected fail-closed.
    bad_derived = {**valid_audit, "deposit_pool_surge_is_queue_locked": False}
    with pytest.raises(ValueError, match="deposit_pool_surge_is_queue_locked"):
        el_watch.build_saturn_el_balance_watch_report(
            baseline_exit_unlocks=exit_report,
            current_el_snapshot=base_snap,
            burnable_collateral_audit=bad_derived,
        )

    # 6. Conflicting snapshot audit vs kwarg audit rejected fail-closed.
    snap_with_audit = {**base_snap, "burnable_collateral_audit": valid_audit}
    alt_audit = {**valid_audit, "deposit_pool_node_balance_wei": 0}
    with pytest.raises(ValueError, match="conflicts"):
        el_watch.build_saturn_el_balance_watch_report(
            baseline_exit_unlocks=exit_report,
            current_el_snapshot=snap_with_audit,
            burnable_collateral_audit=alt_audit,
        )

    # 7. Same-block prior EL watch with conflicting burnable_collateral_audit rejected fail-closed.
    prior_rep = el_watch.build_saturn_el_balance_watch_report(
        baseline_exit_unlocks=exit_report,
        current_el_snapshot=base_snap,
        optional_unlock_watcher=watcher_t1,
        burnable_collateral_audit=valid_audit,
    )
    different_same_block_audit = {
        **valid_audit,
        "reth_contract_eth_balance_wei": BLOCK_26758123_RETH_ETH_WEI + 100,
        "reth_total_collateral_wei": BLOCK_26758123_RETH_ETH_WEI + 100,
    }
    with pytest.raises(ValueError, match="conflicting burnable_collateral_audit"):
        el_watch.build_saturn_el_balance_watch_report(
            baseline_exit_unlocks=exit_report,
            current_el_snapshot=base_snap,
            optional_unlock_watcher=watcher_t1,
            optional_prior_el_watch=prior_rep,
            burnable_collateral_audit=different_same_block_audit,
        )
