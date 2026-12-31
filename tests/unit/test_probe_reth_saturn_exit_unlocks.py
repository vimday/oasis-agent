"""Unit tests for the bounded read-only Saturn-1 exit-unlock & validator-pubkey monitor."""

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode, encode
from eth_hash.auto import keccak

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import probe_reth_saturn_exit_unlocks as probe
from scripts import scan_reth_saturn_inflows as scanner

ETH = 10**18
BASELINE_BLOCK = 26_747_000
HEAD_BLOCK = 26_748_012
CONFIRMED_BLOCK = 26_748_000
BASE_FEE_WEI = 100_000_000  # 0.1 gwei

BLOCK_HASH_BASELINE = "0x" + "1a" * 32
BLOCK_HASH_HEAD = "0x" + "aa" * 32
BLOCK_HASH_CONFIRMED = "0x" + "bb" * 32
BLOCK_HASH_REORG = "0x" + "cc" * 32


def _addr(n: int) -> str:
    return f"0x{n:040x}"


def _pubkey(seed: int) -> bytes:
    raw = keccak(f"bls-pubkey-{seed}".encode()) + keccak(f"bls-pubkey-tail-{seed}".encode())[:16]
    assert len(raw) == 48
    return raw


def _word_uint(val: int) -> bytes:
    return val.to_bytes(32, "big")


def _word_bool(val: bool) -> bytes:
    return (b"\x00" * 31) + (b"\x01" if val else b"\x00")


def _encode_validator_info(
    *,
    deposit_value_gwei: int = 32_000,
    staked: bool = True,
    exited: bool = False,
    in_queue: bool = False,
    in_prestake: bool = False,
    express_used: bool = False,
    dissolved: bool = False,
    exiting: bool = False,
    locked: bool = False,
    exit_balance: int = 0,
    withdrawable_epoch: int = 0,
) -> bytes:
    words = [
        _word_uint(1_795_000_000),  # word[0]
        _word_uint(32_000),  # word[1]
        _word_uint(4_000),  # word[2]
        _word_uint(deposit_value_gwei),  # word[3]
        _word_bool(staked),  # word[4]
        _word_bool(exited),  # word[5]
        _word_bool(in_queue),  # word[6]
        _word_bool(in_prestake),  # word[7]
        _word_bool(express_used),  # word[8]
        _word_bool(dissolved),  # word[9]
        _word_bool(exiting),  # word[10]
        _word_bool(locked),  # word[11]
        _word_uint(exit_balance),  # word[12]
        _word_uint(withdrawable_epoch),  # word[13]
    ]
    out = b"".join(words)
    assert len(out) == 448
    return out


def _encode_validator_info_and_pubkey(
    info_bytes: bytes,
    pubkey: bytes,
    *,
    offset: int = 480,
    length: int = 48,
    right_pad: bytes = b"\x00" * 16,
) -> bytes:
    out = info_bytes + _word_uint(offset) + _word_uint(length) + pubkey + right_pad
    assert len(out) == 576
    return out


def _make_ether_deposited_log(
    *,
    block_number: int,
    block_hash: str,
    tx_hash: str,
    from_address: str,
    amount_eth_wei: int,
    log_index: int = 0,
    tx_index: int = 1,
    event_time: int = 1_795_400_000,
    removed: bool = False,
) -> dict[str, Any]:
    return {
        "address": probe.RETH_TOKEN_ADDRESS,
        "topics": [
            probe.ETHER_DEPOSITED_TOPIC0,
            "0x" + ("0" * 24) + from_address[2:],
        ],
        "data": "0x"
        + amount_eth_wei.to_bytes(32, "big").hex()
        + event_time.to_bytes(32, "big").hex(),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "logIndex": hex(log_index),
        "removed": removed,
    }


def _make_tokens_burned_log(
    *,
    block_number: int,
    block_hash: str,
    tx_hash: str,
    burner: str,
    reth_wei: int,
    eth_wei: int,
    log_index: int = 1,
    tx_index: int = 1,
    event_time: int = 1_795_400_000,
    removed: bool = False,
) -> dict[str, Any]:
    return {
        "address": probe.RETH_TOKEN_ADDRESS,
        "topics": [
            probe.TOKENS_BURNED_TOPIC0,
            "0x" + ("0" * 24) + burner[2:],
        ],
        "data": (
            "0x"
            + reth_wei.to_bytes(32, "big").hex()
            + eth_wei.to_bytes(32, "big").hex()
            + event_time.to_bytes(32, "big").hex()
        ),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "logIndex": hex(log_index),
        "removed": removed,
    }


@dataclass
class _MockValidator:
    exiting: bool = False
    locked: bool = False
    staked: bool = True
    exited: bool = False
    exit_balance: int = 0
    withdrawable_epoch: int = 0
    pubkey: bytes = field(default_factory=lambda: _pubkey(1))
    corrupt_info_in_pubkey_call: bool = False


@dataclass
class _MockMegapool:
    address: str
    eth_balance_wei: int = 0
    pending_rewards_wei: int = 0
    node_rewards_wei: int = 0
    voter_rewards_wei: int = 0
    pdao_rewards_wei: int = 0
    reth_rewards_wei: int = 0
    refund_value_wei: int = 0
    active_validator_count: int = 0
    exiting_validator_count: int = 0
    locked_validator_count: int = 0
    debt_wei: int = 0
    validators: list[_MockValidator] = field(default_factory=list)
    override_validator_count: int | None = None
    malformed_calc_bytes: bytes | None = None
    revert_state: bool = False


class _FakeClock:
    def __init__(self, start_ms: int = 1_795_400_000_000) -> None:
        self.now_ms = start_ms
        self.sleeps: list[int] = []

    def __call__(self) -> int:
        return self.now_ms

    def sleep(self, wait_ms: int) -> None:
        self.sleeps.append(wait_ms)
        self.now_ms += wait_ms


class _MockUnlockRpc:
    """In-memory Ethereum Mainnet JSON-RPC + Multicall3 + eth_getLogs simulator."""

    def __init__(
        self,
        *,
        megapools: list[_MockMegapool],
        ether_deposited_logs: list[dict[str, Any]] | None = None,
        tokens_burned_logs: list[dict[str, Any]] | None = None,
        chain_id: int = 1,
        head_block: int = HEAD_BLOCK,
        confirmed_block: int = CONFIRMED_BLOCK,
        confirmed_hash: str = BLOCK_HASH_CONFIRMED,
        base_fee_wei: int = BASE_FEE_WEI,
        rate_limit_on_call: int | None = None,
        reorg_on_final_check: bool = False,
    ) -> None:
        self.mp_by_addr = {m.address.lower(): m for m in megapools}
        self.ether_deposited_logs = list(ether_deposited_logs or [])
        self.tokens_burned_logs = list(tokens_burned_logs or [])
        self.chain_id = chain_id
        self.head_block = head_block
        self.confirmed_block = confirmed_block
        self.confirmed_hash = confirmed_hash
        self.base_fee_wei = base_fee_wei
        self.rate_limit_on_call = rate_limit_on_call
        self.reorg_on_final_check = reorg_on_final_check

        self.calls: list[dict[str, Any]] = []
        self.pinned_block_queries = 0
        self.validator_info_calls: list[tuple[str, int]] = []
        self.validator_pubkey_calls: list[tuple[str, int]] = []
        self.log_queries: list[dict[str, Any]] = []

    def _dispatch_subcall(self, target: str, data: bytes) -> tuple[bool, bytes]:
        target_l = target.lower()
        sel = "0x" + data[:4].hex()

        if target_l == probe.MULTICALL3_ADDRESS and sel == probe.SEL_GET_ETH_BALANCE:
            addr = "0x" + data[16:36].hex()
            mp = self.mp_by_addr.get(addr)
            return True, _word_uint(0 if mp is None else mp.eth_balance_wei)

        mp = self.mp_by_addr.get(target_l)
        if mp is None:
            return False, b""
        if mp.revert_state:
            return False, b""
        if sel == probe.SEL_GET_PENDING_REWARDS:
            return True, _word_uint(mp.pending_rewards_wei)
        if sel == probe.SEL_CALCULATE_PENDING_REWARDS:
            if mp.malformed_calc_bytes is not None:
                return True, mp.malformed_calc_bytes
            return True, (
                _word_uint(mp.node_rewards_wei)
                + _word_uint(mp.voter_rewards_wei)
                + _word_uint(mp.pdao_rewards_wei)
                + _word_uint(mp.reth_rewards_wei)
            )
        if sel == probe.SEL_GET_REFUND_VALUE:
            return True, _word_uint(mp.refund_value_wei)
        if sel == probe.SEL_GET_ACTIVE_VALIDATOR_COUNT:
            return True, _word_uint(mp.active_validator_count)
        if sel == probe.SEL_GET_VALIDATOR_COUNT:
            cnt = (
                len(mp.validators)
                if mp.override_validator_count is None
                else mp.override_validator_count
            )
            return True, _word_uint(cnt)
        if sel == probe.SEL_GET_EXITING_VALIDATOR_COUNT:
            return True, _word_uint(mp.exiting_validator_count)
        if sel == probe.SEL_GET_LOCKED_VALIDATOR_COUNT:
            return True, _word_uint(mp.locked_validator_count)
        if sel == probe.SEL_GET_DEBT:
            return True, _word_uint(mp.debt_wei)
        if sel == probe.SEL_GET_VALIDATOR_INFO:
            vid = int.from_bytes(data[4:36], "big")
            self.validator_info_calls.append((target_l, vid))
            val = mp.validators[vid]
            return True, _encode_validator_info(
                staked=val.staked,
                exited=val.exited,
                exiting=val.exiting,
                locked=val.locked,
                exit_balance=val.exit_balance,
                withdrawable_epoch=val.withdrawable_epoch,
            )
        if sel == probe.SEL_GET_VALIDATOR_INFO_AND_PUBKEY:
            vid = int.from_bytes(data[4:36], "big")
            self.validator_pubkey_calls.append((target_l, vid))
            val = mp.validators[vid]
            info_b = _encode_validator_info(
                staked=val.staked,
                exited=val.exited,
                exiting=(not val.exiting if val.corrupt_info_in_pubkey_call else val.exiting),
                locked=val.locked,
                exit_balance=val.exit_balance,
                withdrawable_epoch=val.withdrawable_epoch,
            )
            return True, _encode_validator_info_and_pubkey(info_b, val.pubkey)
        return False, b""

    def __call__(self, _url: str, body: bytes) -> tuple[int, bytes]:
        req = json.loads(body.decode("utf-8"))
        self.calls.append(req)
        call_num = len(self.calls)
        if self.rate_limit_on_call is not None and call_num == self.rate_limit_on_call:
            return 429, b'{"error":"rate limited"}'

        req_id = req["id"]
        method = req["method"]
        params = req["params"]

        if method == "eth_chainId":
            result: object = hex(self.chain_id)
        elif method == "eth_getBlockByNumber":
            tag = params[0]
            if tag == "latest":
                result = {
                    "number": hex(self.head_block),
                    "hash": BLOCK_HASH_HEAD,
                    "timestamp": hex(1_795_400_144),
                    "baseFeePerGas": hex(self.base_fee_wei),
                }
            else:
                blk_num = int(tag, 16)
                self.pinned_block_queries += 1
                blk_hash = (
                    BLOCK_HASH_REORG
                    if (self.reorg_on_final_check and self.pinned_block_queries >= 2)
                    else self.confirmed_hash
                )
                result = {
                    "number": hex(blk_num),
                    "hash": blk_hash,
                    "timestamp": hex(1_795_400_000),
                    "baseFeePerGas": hex(self.base_fee_wei),
                }
        elif method == "eth_call":
            tx_obj = params[0]
            assert tx_obj["to"].lower() == probe.MULTICALL3_ADDRESS
            calldata_hex = tx_obj["data"]
            assert calldata_hex.startswith(probe.SEL_AGGREGATE3)
            raw_args = bytes.fromhex(calldata_hex[10:])
            (subcalls,) = decode(["(address,bool,bytes)[]"], raw_args, strict=True)
            out_tuples = [self._dispatch_subcall(t, d) for t, _allow, d in subcalls]
            result = "0x" + encode(["(bool,bytes)[]"], [out_tuples]).hex()
        elif method == "eth_getLogs":
            flt = params[0]
            self.log_queries.append(flt)
            from_blk = int(flt["fromBlock"], 16)
            to_blk = int(flt["toBlock"], 16)
            topic0 = flt["topics"][0]
            if topic0 == probe.ETHER_DEPOSITED_TOPIC0:
                allowed_senders = set(flt["topics"][1]) if len(flt["topics"]) > 1 else None
                matched = [
                    lg
                    for lg in self.ether_deposited_logs
                    if from_blk <= int(lg["blockNumber"], 16) <= to_blk
                    and (allowed_senders is None or lg["topics"][1] in allowed_senders)
                ]
                result = matched
            elif topic0 == probe.TOKENS_BURNED_TOPIC0:
                matched = [
                    lg
                    for lg in self.tokens_burned_logs
                    if from_blk <= int(lg["blockNumber"], 16) <= to_blk
                ]
                result = matched
            else:
                result = []
        else:
            return 200, canonical_json(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "bad method"}}
            )

        return 200, canonical_json({"jsonrpc": "2.0", "id": req_id, "result": result})


def _write_sealed_saturn_scan(
    path: Path,
    *,
    block_number: int = BASELINE_BLOCK,
    block_hash: str = BLOCK_HASH_BASELINE,
    exit_locked: list[dict[str, Any]],
) -> dict[str, Any]:
    evidence = [
        {
            "id": 1,
            "stage": "chain_id",
            "method": "eth_chainId",
            "status_code": 200,
            "request_sha256": sha256_hex(b"req-1"),
            "response_sha256": sha256_hex(b"resp-1"),
        }
    ]
    lock_dist = sum(int(r["distributable_balance_wei"], 10) for r in exit_locked)
    lock_proto = sum(int(r["protocol_share_eth_wei"], 10) for r in exit_locked)
    active_vals = sum(int(r["active_validator_count"]) for r in exit_locked)
    refund_sum = sum(int(r["refund_value_wei"], 10) for r in exit_locked)
    body: dict[str, Any] = {
        "schema": scanner.SCAN_SCHEMA,
        "provenance": {
            "chain_id": 1,
            "rpc_url_redacted": "https://ethereum-rpc.publicnode.com",
            "rocket_storage_address": scanner.ROCKET_STORAGE_ADDRESS,
            "node_manager_address": _addr(0x101),
            "megapool_factory_address": _addr(0x102),
            "node_distributor_factory_address": _addr(0x103),
            "deposit_pool_address": _addr(0x104),
            "reth_address": scanner.RETH_TOKEN_ADDRESS,
            "multicall3_address": scanner.MULTICALL3_ADDRESS,
            "block_number": block_number,
            "block_hash": block_hash,
            "block_timestamp": 1_795_300_000,
            "base_fee_per_gas_wei": str(BASE_FEE_WEI),
            "scan_mode": "all",
            "skip_node_distributors": False,
            "megapool_gas_cost": scanner.DEFAULT_MEGAPOOL_GAS_COST,
            "node_distributor_gas_cost": scanner.DEFAULT_NODE_DISTRIBUTOR_GAS_COST,
            "requests_used": 1,
            "rpc_cost_usd_micros": 0,
            "evidence_count": 1,
            "evidence_digest_sha256": sha256_hex(canonical_json(evidence)),
        },
        "protocol_state": {
            "reth_total_collateral_wei": str(10 * ETH),
            "reth_exchange_rate_wad": str(1_130_000_000_000_000_000),
            "deposit_pool_balance_wei": str(5 * ETH),
            "deposit_pool_excess_wei": "0",
            "total_nodes_onchain": max(10, len(exit_locked)),
            "nodes_scanned": max(10, len(exit_locked)),
        },
        "summary": {
            "megapools_deployed": len(exit_locked),
            "megapools_active_validators_total": active_vals,
            "megapools_with_balance": len(exit_locked),
            "megapools_refund_only": 0,
            "megapools_distributable": 0,
            "megapool_distributable_eth_wei": "0",
            "megapool_protocol_share_eth_wei": "0",
            "megapools_exit_locked": len(exit_locked),
            "megapool_exit_locked_distributable_eth_wei": str(lock_dist),
            "megapool_exit_locked_protocol_share_eth_wei": str(lock_proto),
            "megapool_refund_balance_eth_wei": str(refund_sum),
            "node_distributors_initialised": 0,
            "node_distributors_with_balance": 0,
            "node_distributors_distributable": 0,
            "node_distributor_distributable_eth_wei": "0",
            "node_distributor_protocol_share_eth_wei": "0",
            "total_distributable_candidates": 0,
            "total_protocol_share_eth_wei": "0",
            "candidates_exceeding_100bps_breakeven": 0,
        },
        "candidates": [],
        "exit_locked_megapools": exit_locked,
        "evidence": evidence,
        "execution_eligible": False,
        "release_permitted": False,
        "promotion_evaluated": False,
        "counts_toward_direct_5bps_gate": False,
    }
    sealed = scanner.seal_scan_report(body)
    assert scanner.verify_saturn_inflow_scan_report(sealed)
    path.write_bytes(canonical_json(sealed) + b"\n")
    return sealed


def _make_baseline_locked_row(
    *,
    address: str,
    node_address: str,
    eth_balance_wei: int,
    distributable_wei: int,
    protocol_share_wei: int,
    exiting_count: int,
    active_count: int = 5,
    refund_wei: int = 0,
) -> dict[str, Any]:
    return {
        "address": address,
        "node_address": node_address,
        "source_kind": "megapool",
        "eth_balance_wei": str(eth_balance_wei),
        "distributable_balance_wei": str(distributable_wei),
        "protocol_share_eth_wei": str(protocol_share_wei),
        "refund_value_wei": str(refund_wei),
        "active_validator_count": active_count,
        "exiting_validator_count": exiting_count,
        "debt_wei": "0",
        "gas_cost": scanner.DEFAULT_MEGAPOOL_GAS_COST,
        "breakeven_base_fee_wei": str(
            scanner.compute_breakeven_base_fee_wei(
                protocol_share_wei, scanner.DEFAULT_MEGAPOOL_GAS_COST
            )
        ),
        "lock_reason": scanner.LOCK_REASON_PENDING_VALIDATOR_EXIT,
    }


def test_abi_selectors_and_event_topics_match_keccak() -> None:
    expected = {
        "SEL_AGGREGATE3": "aggregate3((address,bool,bytes)[])",
        "SEL_GET_ETH_BALANCE": "getEthBalance(address)",
        "SEL_GET_PENDING_REWARDS": "getPendingRewards()",
        "SEL_CALCULATE_PENDING_REWARDS": "calculatePendingRewards()",
        "SEL_GET_REFUND_VALUE": "getRefundValue()",
        "SEL_GET_ACTIVE_VALIDATOR_COUNT": "getActiveValidatorCount()",
        "SEL_GET_VALIDATOR_COUNT": "getValidatorCount()",
        "SEL_GET_EXITING_VALIDATOR_COUNT": "getExitingValidatorCount()",
        "SEL_GET_LOCKED_VALIDATOR_COUNT": "getLockedValidatorCount()",
        "SEL_GET_DEBT": "getDebt()",
        "SEL_GET_VALIDATOR_INFO": "getValidatorInfo(uint32)",
        "SEL_GET_VALIDATOR_INFO_AND_PUBKEY": "getValidatorInfoAndPubkey(uint32)",
    }
    for attr, sig in expected.items():
        assert getattr(probe, attr) == "0x" + keccak(sig.encode())[:4].hex()

    expected_dep_topic = "0x" + keccak(b"EtherDeposited(address,uint256,uint256)").hex()
    expected_burn_topic = "0x" + keccak(b"TokensBurned(address,uint256,uint256,uint256)").hex()
    assert expected_dep_topic == probe.ETHER_DEPOSITED_TOPIC0
    assert expected_burn_topic == probe.TOKENS_BURNED_TOPIC0


def test_decode_validator_info_and_pubkey_strict_validation() -> None:
    info_bytes = _encode_validator_info(
        deposit_value_gwei=32_000,
        staked=True,
        exiting=True,
        locked=False,
        exit_balance=32_000_000_000,
        withdrawable_epoch=420_000,
    )
    parsed = probe.decode_validator_info(info_bytes, "test")
    assert parsed["deposit_value_gwei"] == 32_000
    assert parsed["staked"] is True
    assert parsed["exiting"] is True
    assert parsed["locked"] is False
    assert parsed["exit_balance"] == 32_000_000_000
    assert parsed["withdrawable_epoch"] == 420_000

    pk = _pubkey(77)
    full = _encode_validator_info_and_pubkey(info_bytes, pk)
    parsed2, pk_hex = probe.decode_validator_info_and_pubkey(
        full, "test_pk", expected_info_bytes=info_bytes
    )
    assert parsed2 == parsed
    assert pk_hex == "0x" + pk.hex()
    assert len(pk_hex) == 98

    # Reject wrong lengths, non-canonical bool, wrong offset/len, non-zero padding, all-zero pubkey.
    with pytest.raises(probe.MalformedResponse):
        probe.decode_validator_info(info_bytes[:-32], "short")
    bad_bool = bytearray(info_bytes)
    bad_bool[10 * 32 + 31] = 2
    with pytest.raises(probe.MalformedResponse):
        probe.decode_validator_info(bytes(bad_bool), "bad_bool")
    with pytest.raises(probe.MalformedResponse):
        probe.decode_validator_info_and_pubkey(full[:-16], "short_pk")
    with pytest.raises(probe.MalformedResponse):
        probe.decode_validator_info_and_pubkey(
            _encode_validator_info_and_pubkey(info_bytes, pk, offset=448), "bad_offset"
        )
    with pytest.raises(probe.MalformedResponse):
        probe.decode_validator_info_and_pubkey(
            _encode_validator_info_and_pubkey(info_bytes, pk, length=32), "bad_len"
        )
    with pytest.raises(probe.MalformedResponse):
        probe.decode_validator_info_and_pubkey(
            _encode_validator_info_and_pubkey(info_bytes, pk, right_pad=b"\x00" * 15 + b"\x01"),
            "nonzero_pad",
        )
    with pytest.raises(probe.MalformedResponse):
        probe.decode_validator_info_and_pubkey(
            _encode_validator_info_and_pubkey(info_bytes, b"\x00" * 48), "zero_pk"
        )
    with pytest.raises(probe.MalformedResponse):
        probe.decode_validator_info_and_pubkey(
            full, "diverged", expected_info_bytes=_encode_validator_info(exiting=False)
        )


def test_probe_end_to_end_diff_velocity_pubkeys_unlock_events_and_sorting(tmp_path: Path) -> None:
    mp_locked_big = _addr(0x2001)  # 3 exiting (cap 2 pubkeys), 5 ETH -> 6 ETH (+1 ETH over 1k blks)
    mp_locked_soon = _addr(0x2002)  # 1 exiting + 1 locked, 2 ETH -> 2.5 ETH (+0.5 ETH)
    mp_callable = _addr(0x2003)  # baseline 2 exiting -> now 0 exiting, 4 ETH callable!
    mp_swept = _addr(
        0x2004
    )  # baseline 1 exiting -> now 0 exiting, 0 ETH (swept with bundled burn!)
    mp_idle = _addr(0x2005)  # explicit --megapools only, 0 exiting, 0 ETH -> idle

    scan_path = tmp_path / "saturn_scan.json"
    baseline_rows = [
        _make_baseline_locked_row(
            address=mp_locked_big,
            node_address=_addr(0x1001),
            eth_balance_wei=7 * ETH,
            distributable_wei=7 * ETH,
            protocol_share_wei=5 * ETH,
            exiting_count=4,
        ),
        _make_baseline_locked_row(
            address=mp_callable,
            node_address=_addr(0x1003),
            eth_balance_wei=5 * ETH,
            distributable_wei=5 * ETH,
            protocol_share_wei=4 * ETH,
            exiting_count=2,
        ),
        _make_baseline_locked_row(
            address=mp_swept,
            node_address=_addr(0x1004),
            eth_balance_wei=4 * ETH,
            distributable_wei=4 * ETH,
            protocol_share_wei=3 * ETH,
            exiting_count=1,
        ),
        _make_baseline_locked_row(
            address=mp_locked_soon,
            node_address=_addr(0x1002),
            eth_balance_wei=3 * ETH,
            distributable_wei=3 * ETH,
            protocol_share_wei=2 * ETH,
            exiting_count=1,
        ),
    ]
    sealed_scan = _write_sealed_saturn_scan(scan_path, exit_locked=baseline_rows)

    mock_mps = [
        _MockMegapool(
            address=mp_locked_big,
            eth_balance_wei=9 * ETH,
            pending_rewards_wei=8 * ETH,
            node_rewards_wei=2 * ETH,
            reth_rewards_wei=6 * ETH,
            refund_value_wei=1 * ETH,
            active_validator_count=2,
            exiting_validator_count=3,
            locked_validator_count=0,
            validators=[
                _MockValidator(staked=True, exiting=False, pubkey=_pubkey(1)),
                _MockValidator(
                    staked=True,
                    exiting=True,
                    exit_balance=32_000_000_000,
                    withdrawable_epoch=410_000,
                    pubkey=_pubkey(2),
                ),
                _MockValidator(staked=True, exiting=False, pubkey=_pubkey(3)),
                _MockValidator(
                    staked=True,
                    exiting=True,
                    exit_balance=32_000_000_000,
                    withdrawable_epoch=410_050,
                    pubkey=_pubkey(4),
                ),
                _MockValidator(
                    staked=True,
                    exiting=True,
                    exit_balance=32_000_000_000,
                    withdrawable_epoch=410_100,
                    pubkey=_pubkey(5),
                ),
            ],
        ),
        _MockMegapool(
            address=mp_locked_soon,
            eth_balance_wei=35 * ETH // 10,
            pending_rewards_wei=35 * ETH // 10,
            node_rewards_wei=1 * ETH,
            reth_rewards_wei=25 * ETH // 10,
            active_validator_count=1,
            exiting_validator_count=1,
            locked_validator_count=1,
            validators=[
                _MockValidator(
                    staked=True,
                    exiting=True,
                    locked=True,
                    withdrawable_epoch=405_000,
                    pubkey=_pubkey(10),
                ),
                _MockValidator(staked=True, exiting=False, locked=False, pubkey=_pubkey(11)),
            ],
        ),
        _MockMegapool(
            address=mp_callable,
            eth_balance_wei=55 * ETH // 10,
            pending_rewards_wei=55 * ETH // 10,
            node_rewards_wei=12 * ETH // 10,
            reth_rewards_wei=43 * ETH // 10,
            active_validator_count=3,
            exiting_validator_count=0,
            locked_validator_count=0,
            validators=[_MockValidator() for _ in range(3)],
        ),
        _MockMegapool(
            address=mp_swept,
            eth_balance_wei=0,
            pending_rewards_wei=0,
            reth_rewards_wei=0,
            active_validator_count=2,
            exiting_validator_count=0,
            locked_validator_count=0,
            validators=[_MockValidator() for _ in range(2)],
        ),
        _MockMegapool(
            address=mp_idle,
            eth_balance_wei=0,
            pending_rewards_wei=0,
            reth_rewards_wei=0,
            active_validator_count=0,
            exiting_validator_count=0,
            locked_validator_count=0,
            validators=[],
        ),
    ]

    tx_bundled = "0x" + "77" * 32
    tx_unbundled = "0x" + "88" * 32
    blk_ev_hash_1 = "0x" + "41" * 32
    blk_ev_hash_2 = "0x" + "42" * 32
    dep_logs = [
        _make_ether_deposited_log(
            block_number=BASELINE_BLOCK + 250,
            block_hash=blk_ev_hash_1,
            tx_hash=tx_bundled,
            from_address=mp_swept,
            amount_eth_wei=3 * ETH,
            log_index=5,
        ),
        _make_ether_deposited_log(
            block_number=BASELINE_BLOCK + 750,
            block_hash=blk_ev_hash_2,
            tx_hash=tx_unbundled,
            from_address=mp_callable,
            amount_eth_wei=5 * ETH // 10,
            log_index=2,
        ),
    ]
    burn_logs = [
        _make_tokens_burned_log(
            block_number=BASELINE_BLOCK + 250,
            block_hash=blk_ev_hash_1,
            tx_hash=tx_bundled,
            burner=_addr(0xBEEF),
            reth_wei=25 * ETH // 10,
            eth_wei=3 * ETH,
            log_index=8,
        )
    ]

    rpc = _MockUnlockRpc(
        megapools=mock_mps,
        ether_deposited_logs=dep_logs,
        tokens_burned_logs=burn_logs,
    )
    clock = _FakeClock()
    ledger = tmp_path / "ledger.sqlite"

    report = probe.probe_saturn_exit_unlocks(
        ledger_path=ledger,
        saturn_scan_json=scan_path,
        # Deduplicate mp_locked_soon (already in scan, mixed-case checksum) + add mp_idle.
        megapools=["0x" + mp_locked_soon[2:].upper(), mp_idle],
        validator_batch_size=2,
        max_pubkeys_per_megapool=2,
        chunk_blocks=500,
        http_post=rpc,
        clock=clock,
        sleep_ms=clock.sleep,
    )

    assert probe.verify_saturn_exit_unlock_report(report)
    assert report["schema"] == probe.PROBE_SCHEMA
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False

    prov = report["provenance"]
    assert prov["block_number"] == CONFIRMED_BLOCK
    assert prov["baseline_block_number"] == BASELINE_BLOCK
    assert prov["baseline_scan_sha256"] == sealed_scan["report_sha256"]
    assert prov["log_from_block"] == BASELINE_BLOCK + 1
    assert prov["log_to_block"] == CONFIRMED_BLOCK
    assert prov["log_scan_blocks"] == 1_000
    assert prov["rpc_cost_usd_micros"] == 0
    assert prov["requests_used"] == len(report["evidence"])

    # Unlock-imminence sort order:
    # 0: mp_callable (unlocked_callable)
    # 1: mp_locked_soon (exit_locked, 1 exiting)
    # 2: mp_locked_big (exit_locked, 3 exiting)
    # 3: mp_swept (unlocked_swept, addr 0x2004)
    # 4: mp_idle (idle, addr 0x2005)
    watched = report["watched_megapools"]
    assert [r["address"] for r in watched] == [
        mp_callable,
        mp_locked_soon,
        mp_locked_big,
        mp_swept,
        mp_idle,
    ]
    assert [r["status"] for r in watched] == [
        "unlocked_callable",
        "exit_locked",
        "exit_locked",
        "unlocked_swept",
        "idle",
    ]

    # Check callable diff & velocity (+0.3 ETH over 1,000 blocks -> +0.3 ETH / 1k blocks).
    w_call = watched[0]
    assert w_call["unlocked_since_baseline"] is True
    assert w_call["blocks_elapsed"] == 1_000
    assert w_call["protocol_share_delta_wei"] == str(3 * ETH // 10)
    assert w_call["protocol_share_per_1000_blocks_wei"] == str(3 * ETH // 10)
    assert w_call["exiting_validator_count_delta"] == -2
    assert w_call["exiting_validators"] == []

    # Check mp_locked_soon (1 validator both exiting & locked -> 1 pubkey captured).
    w_soon = watched[1]
    assert len(w_soon["exiting_validators"]) == 1
    assert w_soon["exiting_validators"][0]["validator_id"] == 0
    assert w_soon["exiting_validators"][0]["exiting"] is True
    assert w_soon["exiting_validators"][0]["locked"] is True
    assert w_soon["exiting_validators"][0]["pubkey_hex"] == "0x" + _pubkey(10).hex()

    # Check mp_locked_big (3 exiting validators, max_pubkeys_per_megapool=2 -> 2 pubkeys + 1 None).
    w_big = watched[2]
    assert [v["validator_id"] for v in w_big["exiting_validators"]] == [1, 3, 4]
    assert w_big["exiting_validators"][0]["pubkey_hex"] == "0x" + _pubkey(2).hex()
    assert w_big["exiting_validators"][1]["pubkey_hex"] == "0x" + _pubkey(4).hex()
    assert w_big["exiting_validators"][2]["pubkey_hex"] is None

    # Check mp_swept negative delta (-3 ETH over 1,000 blocks).
    w_swept = watched[3]
    assert w_swept["unlocked_since_baseline"] is True
    assert w_swept["protocol_share_delta_wei"] == str(-3 * ETH)
    assert w_swept["protocol_share_per_1000_blocks_wei"] == str(-3 * ETH)

    # Check mp_idle has no baseline fields.
    w_idle = watched[4]
    assert w_idle["blocks_elapsed"] is None
    assert w_idle["protocol_share_delta_wei"] is None
    assert w_idle["protocol_share_per_1000_blocks_wei"] is None
    assert w_idle["unlocked_since_baseline"] is False

    # Check summary exact totals:
    # deltas: +0.3 (callable) + 0.5 (soon) + 1.0 (big) - 3.0 (swept) = -1.2 ETH
    s = report["summary"]
    assert s["watched_count"] == 5
    assert s["still_exit_locked_count"] == 2
    assert s["unlocked_callable_count"] == 1
    assert s["unlocked_swept_count"] == 1
    assert s["total_exiting_validators"] == 4
    assert s["total_pubkeys_captured"] == 3
    assert s["total_locked_distributable_eth_wei"] == str(115 * ETH // 10)
    assert s["total_locked_protocol_share_eth_wei"] == str(85 * ETH // 10)
    assert s["total_callable_protocol_share_eth_wei"] == str(43 * ETH // 10)
    assert s["total_protocol_share_delta_wei"] == str(-12 * ETH // 10)
    assert s["unlock_deposit_events_observed"] == 2
    assert s["unlock_same_tx_bundled_burns_observed"] == 1

    # Markdown renders cleanly with zero floats and contains key facts.
    md = probe.render_saturn_exit_unlock_markdown(report)
    assert probe.PROBE_SCHEMA in md
    assert mp_callable in md
    assert tx_bundled in md


def test_probe_explicit_megapools_only_and_same_block_zero_elapsed(tmp_path: Path) -> None:
    mp_a = _addr(0x3001)
    mp_b = _addr(0x3002)
    mock_mps = [
        _MockMegapool(
            address=mp_a,
            eth_balance_wei=2 * ETH,
            pending_rewards_wei=2 * ETH,
            node_rewards_wei=ETH,
            reth_rewards_wei=ETH,
            active_validator_count=1,
            exiting_validator_count=0,
            validators=[_MockValidator()],
        ),
        _MockMegapool(
            address=mp_b,
            eth_balance_wei=3 * ETH,
            pending_rewards_wei=3 * ETH,
            node_rewards_wei=ETH,
            reth_rewards_wei=2 * ETH,
            active_validator_count=2,
            exiting_validator_count=1,
            validators=[
                _MockValidator(exiting=True, pubkey=_pubkey(99)),
                _MockValidator(exiting=False),
            ],
        ),
    ]
    rpc = _MockUnlockRpc(megapools=mock_mps)
    clock = _FakeClock()
    report = probe.probe_saturn_exit_unlocks(
        ledger_path=tmp_path / "explicit.sqlite",
        megapools=[mp_b, mp_a],
        max_lookback_blocks=1_000,
        chunk_blocks=1_000,
        http_post=rpc,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert probe.verify_saturn_exit_unlock_report(report)
    assert report["provenance"]["baseline_block_number"] is None
    assert report["provenance"]["log_scan_blocks"] == 1_000
    assert report["summary"]["total_protocol_share_delta_wei"] == "0"
    assert [r["address"] for r in report["watched_megapools"]] == [mp_a, mp_b]

    # Baseline at identical block (blocks_elapsed == 0): skips log scan, velocity is None.
    scan_same = tmp_path / "scan_same.json"
    _write_sealed_saturn_scan(
        scan_same,
        block_number=CONFIRMED_BLOCK,
        block_hash=BLOCK_HASH_CONFIRMED,
        exit_locked=[
            _make_baseline_locked_row(
                address=mp_b,
                node_address=_addr(0x1099),
                eth_balance_wei=3 * ETH,
                distributable_wei=3 * ETH,
                protocol_share_wei=2 * ETH,
                exiting_count=1,
            )
        ],
    )
    rpc_same = _MockUnlockRpc(megapools=[mock_mps[1]])
    report_same = probe.probe_saturn_exit_unlocks(
        ledger_path=tmp_path / "same_blk.sqlite",
        saturn_scan_json=scan_same,
        http_post=rpc_same,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert probe.verify_saturn_exit_unlock_report(report_same)
    assert report_same["provenance"]["log_scan_blocks"] == 0
    assert report_same["provenance"]["log_from_block"] is None
    assert report_same["watched_megapools"][0]["blocks_elapsed"] == 0
    assert report_same["watched_megapools"][0]["protocol_share_per_1000_blocks_wei"] is None
    assert len(rpc_same.log_queries) == 0


def test_probe_single_shot_stop_on_429_reorg_and_ledger_non_refund(tmp_path: Path) -> None:
    mp = _MockMegapool(address=_addr(0x4001), eth_balance_wei=0)
    ledger = tmp_path / "budget_429.sqlite"
    rpc_429 = _MockUnlockRpc(megapools=[mp], rate_limit_on_call=2)
    clock = _FakeClock()

    with pytest.raises(probe.UnlockProbeFault) as exc_info:
        probe.probe_saturn_exit_unlocks(
            ledger_path=ledger,
            megapools=[mp.address],
            max_requests=20,
            http_post=rpc_429,
            clock=clock,
            sleep_ms=clock.sleep,
        )
    assert exc_info.value.error_type == "RateLimited"
    assert len(rpc_429.calls) == 2
    # Ledger reservation is strictly retained (never refunded on failure).
    with RpcBudget(ledger, (BudgetPolicy(probe.SOURCE_ALIAS, 20, 100),), read_only=True) as b:
        assert b.counts()[probe.SOURCE_ALIAS] == 2

    # Final reorg check stops single-shot with ReorgDetected.
    rpc_reorg = _MockUnlockRpc(megapools=[mp], reorg_on_final_check=True)
    with pytest.raises(probe.UnlockProbeFault) as reorg_exc:
        probe.probe_saturn_exit_unlocks(
            ledger_path=tmp_path / "reorg.sqlite",
            megapools=[mp.address],
            max_lookback_blocks=10,
            http_post=rpc_reorg,
            clock=clock,
            sleep_ms=clock.sleep,
        )
    assert reorg_exc.value.error_type == "ReorgDetected"

    # Chain ID mismatch stops immediately.
    rpc_bad_chain = _MockUnlockRpc(megapools=[mp], chain_id=8453)
    with pytest.raises(probe.UnlockProbeFault) as chain_exc:
        probe.probe_saturn_exit_unlocks(
            ledger_path=tmp_path / "bad_chain.sqlite",
            megapools=[mp.address],
            http_post=rpc_bad_chain,
            clock=clock,
            sleep_ms=clock.sleep,
        )
    assert chain_exc.value.error_type == "ChainIdMismatch"

    # Budget preflight refusal makes ZERO HTTP calls.
    rpc_preflight = _MockUnlockRpc(megapools=[mp])
    with pytest.raises(probe.UnlockProbeFault) as pre_exc:
        probe.probe_saturn_exit_unlocks(
            ledger_path=tmp_path / "tiny_budget.sqlite",
            megapools=[mp.address],
            max_requests=2,
            http_post=rpc_preflight,
            clock=clock,
            sleep_ms=clock.sleep,
        )
    assert pre_exc.value.error_type == "BudgetRefused"
    assert len(rpc_preflight.calls) == 0


def test_probe_rejects_validator_parity_reward_math_and_removed_log_faults(tmp_path: Path) -> None:
    clock = _FakeClock()

    # 1. getValidatorInfo exiting count mismatch vs getExitingValidatorCount.
    mp_bad_val = _MockMegapool(
        address=_addr(0x5001),
        eth_balance_wei=ETH,
        pending_rewards_wei=ETH,
        reth_rewards_wei=ETH,
        exiting_validator_count=2,
        validators=[_MockValidator(exiting=True), _MockValidator(exiting=False)],
    )
    with pytest.raises(probe.UnlockProbeFault) as exc1:
        probe.probe_saturn_exit_unlocks(
            ledger_path=tmp_path / "bad_val.sqlite",
            megapools=[mp_bad_val.address],
            max_lookback_blocks=10,
            http_post=_MockUnlockRpc(megapools=[mp_bad_val]),
            clock=clock,
            sleep_ms=clock.sleep,
        )
    assert exc1.value.stage == "validator_info"

    # 2. calculatePendingRewards sum != getPendingRewards.
    mp_bad_sum = _MockMegapool(
        address=_addr(0x5002),
        eth_balance_wei=2 * ETH,
        pending_rewards_wei=2 * ETH,
        node_rewards_wei=ETH,
        reth_rewards_wei=ETH // 2,
    )
    with pytest.raises(probe.UnlockProbeFault) as exc2:
        probe.probe_saturn_exit_unlocks(
            ledger_path=tmp_path / "bad_sum.sqlite",
            megapools=[mp_bad_sum.address],
            max_lookback_blocks=10,
            http_post=_MockUnlockRpc(megapools=[mp_bad_sum]),
            clock=clock,
            sleep_ms=clock.sleep,
        )
    assert exc2.value.stage == "megapool_state"

    # 3. Diverged ValidatorInfo inside getValidatorInfoAndPubkey.
    mp_bad_pk = _MockMegapool(
        address=_addr(0x5003),
        eth_balance_wei=ETH,
        pending_rewards_wei=ETH,
        reth_rewards_wei=ETH,
        exiting_validator_count=1,
        validators=[_MockValidator(exiting=True, corrupt_info_in_pubkey_call=True)],
    )
    with pytest.raises(probe.UnlockProbeFault) as exc3:
        probe.probe_saturn_exit_unlocks(
            ledger_path=tmp_path / "bad_pk.sqlite",
            megapools=[mp_bad_pk.address],
            max_lookback_blocks=10,
            http_post=_MockUnlockRpc(megapools=[mp_bad_pk]),
            clock=clock,
            sleep_ms=clock.sleep,
        )
    assert exc3.value.stage == "validator_pubkeys"

    # 4. Removed (reorged) EtherDeposited log rejected.
    mp_clean = _MockMegapool(address=_addr(0x5004))
    removed_log = _make_ether_deposited_log(
        block_number=CONFIRMED_BLOCK,
        block_hash=BLOCK_HASH_CONFIRMED,
        tx_hash="0x" + "99" * 32,
        from_address=mp_clean.address,
        amount_eth_wei=ETH,
        removed=True,
    )
    with pytest.raises(probe.UnlockProbeFault) as exc4:
        probe.probe_saturn_exit_unlocks(
            ledger_path=tmp_path / "removed_log.sqlite",
            megapools=[mp_clean.address],
            max_lookback_blocks=10,
            http_post=_MockUnlockRpc(megapools=[mp_clean], ether_deposited_logs=[removed_log]),
            clock=clock,
            sleep_ms=clock.sleep,
        )
    assert exc4.value.stage == "unlock_deposit_logs"

    # 5. Tampered baseline --saturn-scan-json rejected before any RPC call.
    bad_scan = tmp_path / "bad_scan.json"
    sealed = _write_sealed_saturn_scan(bad_scan, exit_locked=[])
    sealed["report_sha256"] = "0" * 64
    bad_scan.write_bytes(canonical_json(sealed))
    rpc_unused = _MockUnlockRpc(megapools=[mp_clean])
    with pytest.raises(ValueError, match="failed fail-closed"):
        probe.probe_saturn_exit_unlocks(
            ledger_path=tmp_path / "bad_scan.sqlite",
            saturn_scan_json=bad_scan,
            http_post=rpc_unused,
            clock=clock,
            sleep_ms=clock.sleep,
        )
    assert len(rpc_unused.calls) == 0


def _sample_verified_report(tmp_path: Path) -> dict[str, Any]:
    mp1 = _addr(0x6001)
    mp2 = _addr(0x6002)
    scan_path = tmp_path / "scan_for_tamper.json"
    _write_sealed_saturn_scan(
        scan_path,
        exit_locked=[
            _make_baseline_locked_row(
                address=mp1,
                node_address=_addr(0x1601),
                eth_balance_wei=5 * ETH,
                distributable_wei=5 * ETH,
                protocol_share_wei=4 * ETH,
                exiting_count=2,
            ),
            _make_baseline_locked_row(
                address=mp2,
                node_address=_addr(0x1602),
                eth_balance_wei=3 * ETH,
                distributable_wei=3 * ETH,
                protocol_share_wei=2 * ETH,
                exiting_count=1,
            ),
        ],
    )
    mock_mps = [
        _MockMegapool(
            address=mp1,
            eth_balance_wei=6 * ETH,
            pending_rewards_wei=6 * ETH,
            node_rewards_wei=ETH,
            reth_rewards_wei=5 * ETH,
            active_validator_count=2,
            exiting_validator_count=2,
            validators=[
                _MockValidator(exiting=True, pubkey=_pubkey(101)),
                _MockValidator(exiting=True, pubkey=_pubkey(102)),
            ],
        ),
        _MockMegapool(
            address=mp2,
            eth_balance_wei=3 * ETH,
            pending_rewards_wei=3 * ETH,
            node_rewards_wei=5 * ETH // 10,
            reth_rewards_wei=25 * ETH // 10,
            active_validator_count=1,
            exiting_validator_count=0,
            validators=[_MockValidator(exiting=False)],
        ),
    ]
    tx_h = "0x" + "55" * 32
    ev_hash = "0x" + "66" * 32
    rpc = _MockUnlockRpc(
        megapools=mock_mps,
        ether_deposited_logs=[
            _make_ether_deposited_log(
                block_number=BASELINE_BLOCK + 100,
                block_hash=ev_hash,
                tx_hash=tx_h,
                from_address=mp2,
                amount_eth_wei=ETH,
                log_index=3,
            )
        ],
        tokens_burned_logs=[
            _make_tokens_burned_log(
                block_number=BASELINE_BLOCK + 100,
                block_hash=ev_hash,
                tx_hash=tx_h,
                burner=_addr(0x7777),
                reth_wei=ETH // 2,
                eth_wei=ETH,
                log_index=4,
            )
        ],
    )
    clock = _FakeClock()
    report = probe.probe_saturn_exit_unlocks(
        ledger_path=tmp_path / "tamper.sqlite",
        saturn_scan_json=scan_path,
        http_post=rpc,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert probe.verify_saturn_exit_unlock_report(report)
    return report


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "float_value",
        "nonzero_rpc_cost",
        "bad_evidence_digest",
        "half_baseline_provenance",
        "bad_log_span",
        "bad_breakeven",
        "bad_velocity",
        "bad_proto_delta",
        "bad_status",
        "bad_unlocked_flag",
        "bad_sort_order",
        "missing_pubkey",
        "zero_pubkey",
        "validator_count_mismatch",
        "unlock_event_unknown_mp",
        "unlock_event_out_of_window",
        "summary_total_delta_mismatch",
        "summary_pubkeys_mismatch",
    ],
)
def test_verify_saturn_exit_unlock_report_tamper_matrix(tmp_path: Path, tamper_case: str) -> None:
    report = copy.deepcopy(_sample_verified_report(tmp_path))
    if tamper_case == "bad_sha256":
        report["report_sha256"] = "0" * 64
        assert not probe.verify_saturn_exit_unlock_report(report)
        return

    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if tamper_case == "bad_schema":
        body["schema"] = "oasis.reth-saturn-exit-unlock-probe.v99"
    elif tamper_case == "unlock_execution_eligible":
        body["execution_eligible"] = True
    elif tamper_case == "unlock_direct_gate":
        body["counts_toward_direct_5bps_gate"] = True
    elif tamper_case == "float_value":
        report["provenance"]["requests_used"] = 5.5
        assert not probe.verify_saturn_exit_unlock_report(report)
        return
    elif tamper_case == "nonzero_rpc_cost":
        body["provenance"]["rpc_cost_usd_micros"] = 1
    elif tamper_case == "bad_evidence_digest":
        body["provenance"]["evidence_digest_sha256"] = "f" * 64
    elif tamper_case == "half_baseline_provenance":
        body["provenance"]["baseline_block_hash"] = None
    elif tamper_case == "bad_log_span":
        body["provenance"]["log_scan_blocks"] = 999
    elif tamper_case == "bad_breakeven":
        body["watched_megapools"][0]["breakeven_base_fee_wei"] = "1"
    elif tamper_case == "bad_velocity":
        body["watched_megapools"][0]["protocol_share_per_1000_blocks_wei"] = "1"
    elif tamper_case == "bad_proto_delta":
        body["watched_megapools"][0]["protocol_share_delta_wei"] = "1"
    elif tamper_case == "bad_status":
        body["watched_megapools"][0]["status"] = "idle"
    elif tamper_case == "bad_unlocked_flag":
        body["watched_megapools"][0]["unlocked_since_baseline"] = False
    elif tamper_case == "bad_sort_order":
        body["watched_megapools"].reverse()
    elif tamper_case == "missing_pubkey":
        body["watched_megapools"][1]["exiting_validators"][0]["pubkey_hex"] = None
    elif tamper_case == "zero_pubkey":
        body["watched_megapools"][1]["exiting_validators"][0]["pubkey_hex"] = probe.ZERO_PUBKEY48
    elif tamper_case == "validator_count_mismatch":
        body["watched_megapools"][1]["exiting_validators"].pop()
    elif tamper_case == "unlock_event_unknown_mp":
        body["unlock_events"][0]["megapool_address"] = _addr(0x9999)
    elif tamper_case == "unlock_event_out_of_window":
        body["unlock_events"][0]["block_number"] = BASELINE_BLOCK
    elif tamper_case == "summary_total_delta_mismatch":
        body["summary"]["total_protocol_share_delta_wei"] = "0"
    elif tamper_case == "summary_pubkeys_mismatch":
        body["summary"]["total_pubkeys_captured"] = 0

    resealed = probe.seal_exit_unlock_report(body)
    assert not probe.verify_saturn_exit_unlock_report(resealed)


def test_cli_main_writes_exclusive_outputs_and_refuses_symlinks_and_overwrites(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mp = _MockMegapool(
        address=_addr(0x7001),
        eth_balance_wei=2 * ETH,
        pending_rewards_wei=2 * ETH,
        node_rewards_wei=ETH,
        reth_rewards_wei=ETH,
        active_validator_count=1,
        exiting_validator_count=1,
        validators=[_MockValidator(exiting=True, pubkey=_pubkey(701))],
    )
    rpc = _MockUnlockRpc(megapools=[mp])
    clock = _FakeClock()
    out_json = tmp_path / "unlocks.json"
    out_md = tmp_path / "unlocks.md"
    ledger = tmp_path / "cli_ledger.sqlite"

    rc = probe.main(
        [
            "--ledger-path",
            str(ledger),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
            "--megapools",
            mp.address,
            "--max-lookback-blocks",
            "100",
        ],
        http_post=rpc,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out)
    assert stdout_doc["schema"] == probe.PROBE_SCHEMA
    assert stdout_doc["total_pubkeys_captured"] == 1
    assert stdout_doc["execution_eligible"] is False

    written = json.loads(out_json.read_bytes())
    assert probe.verify_saturn_exit_unlock_report(written)
    assert out_md.read_text(encoding="utf-8").startswith("# Rocket Pool Saturn-1")

    # Refuse overwrite of existing --output-json (exit 2, zero new RPC calls).
    calls_before = len(rpc.calls)
    rc_overwrite = probe.main(
        [
            "--ledger-path",
            str(ledger),
            "--output-json",
            str(out_json),
            "--megapools",
            mp.address,
        ],
        http_post=rpc,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_overwrite == 2
    assert len(rpc.calls) == calls_before

    # Refuse symlink output path.
    sym_out = tmp_path / "sym_out.json"
    sym_out.symlink_to(tmp_path / "target.json")
    rc_sym = probe.main(
        [
            "--ledger-path",
            str(ledger),
            "--output-json",
            str(sym_out),
            "--megapools",
            mp.address,
        ],
        http_post=rpc,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_sym == 2

    # Exit 2 when neither --saturn-scan-json nor --megapools is supplied.
    rc_empty = probe.main(
        [
            "--ledger-path",
            str(ledger),
            "--output-json",
            str(tmp_path / "none.json"),
        ],
        http_post=rpc,
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_empty == 2

    # Exit 1 on RPC 429 fault.
    rc_429 = probe.main(
        [
            "--ledger-path",
            str(tmp_path / "cli_429.sqlite"),
            "--output-json",
            str(tmp_path / "out_429.json"),
            "--megapools",
            mp.address,
        ],
        http_post=_MockUnlockRpc(megapools=[mp], rate_limit_on_call=1),
        clock=clock,
        sleep_ms=clock.sleep,
    )
    assert rc_429 == 1
    assert not (tmp_path / "out_429.json").exists()
