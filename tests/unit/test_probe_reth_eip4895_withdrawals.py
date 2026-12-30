"""Unit tests for the bounded read-only Ethereum Mainnet EIP-4895 Rocket Pool withdrawal probe."""

import ast
import copy
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode, encode
from eth_hash.auto import keccak

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import probe_reth_eip4895_withdrawals as probe

MINIPOOL_MANAGER_ADDR = "0xe54b8c6437f78979d4b587966f0c11b08e333c9e"
HEAD_BLOCK = 26_743_846
TO_BLOCK = 26_743_834
GWEI = 10**9
ETH = 10**18


def _assert_no_floats(value: object, path: str = "$") -> None:
    assert not isinstance(value, float), f"float found at {path}"
    if isinstance(value, Mapping):
        for k, v in value.items():
            assert not isinstance(k, float), f"float key at {path}"
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _addr(n: int) -> str:
    return f"0x{n:040x}"


def _addr_word32(address: str) -> str:
    return "0x" + "0" * 24 + address.lower().removeprefix("0x")


def _word_bool(val: bool) -> bytes:
    return (b"\x00" * 31) + (b"\x01" if val else b"\x00")


def _block_hash(block_number: int) -> str:
    return "0x" + sha256_hex(f"eip4895-block-{block_number}".encode())


def _tx_hash(label: str) -> str:
    return "0x" + sha256_hex(f"eip4895-tx-{label}".encode())


def _make_withdrawal(
    *,
    w_index: int,
    validator_index: int,
    address: str,
    amount_gwei: int,
) -> dict[str, str]:
    return {
        "index": hex(w_index),
        "validatorIndex": hex(validator_index),
        "address": address,
        "amount": hex(amount_gwei),
    }


def _make_ether_deposited_log(
    *,
    block_number: int,
    tx_index: int,
    log_index: int,
    from_addr: str,
    amount_eth_wei: int,
    event_time: int = 1_795_100_000,
    block_hash: str | None = None,
    tx_hash: str | None = None,
    removed: bool = False,
) -> dict[str, Any]:
    return {
        "address": probe.RETH_TOKEN_ADDRESS,
        "topics": [probe.ETHER_DEPOSITED_TOPIC0, _addr_word32(from_addr)],
        "data": "0x" + f"{amount_eth_wei:064x}{event_time:064x}",
        "blockNumber": hex(block_number),
        "blockHash": block_hash or _block_hash(block_number),
        "transactionHash": tx_hash or _tx_hash(f"dep-{block_number}-{tx_index}-{log_index}"),
        "transactionIndex": hex(tx_index),
        "logIndex": hex(log_index),
        "removed": removed,
    }


def _make_tokens_burned_log(
    *,
    block_number: int,
    tx_index: int,
    log_index: int,
    burner: str,
    reth_wei: int,
    eth_wei: int,
    event_time: int = 1_795_100_000,
    block_hash: str | None = None,
    tx_hash: str | None = None,
    removed: bool = False,
) -> dict[str, Any]:
    return {
        "address": probe.RETH_TOKEN_ADDRESS,
        "topics": [probe.TOKENS_BURNED_TOPIC0, _addr_word32(burner)],
        "data": "0x" + f"{reth_wei:064x}{eth_wei:064x}{event_time:064x}",
        "blockNumber": hex(block_number),
        "blockHash": block_hash or _block_hash(block_number),
        "transactionHash": tx_hash or _tx_hash(f"burn-{block_number}-{tx_index}-{log_index}"),
        "transactionIndex": hex(tx_index),
        "logIndex": hex(log_index),
        "removed": removed,
    }


class _MockEip4895Rpc:
    """In-memory Ethereum Mainnet JSON-RPC + Multicall3 simulator for EIP-4895 probe tests."""

    def __init__(
        self,
        *,
        chain_id: int = 1,
        head_block: int = HEAD_BLOCK,
        minipool_manager_addr: str = MINIPOOL_MANAGER_ADDR,
        rp_minipools: set[str] | None = None,
        withdrawals_by_block: dict[int, list[dict[str, str]]] | None = None,
        ether_deposited_logs: list[dict[str, Any]] | None = None,
        tokens_burned_logs: list[dict[str, Any]] | None = None,
        parent_hash_override: dict[int, str] | None = None,
        block_override: dict[int, dict[str, Any]] | None = None,
        fail_on_call: dict[int, tuple[int, bytes]] | None = None,
        raw_bool_word_override: dict[str, bytes] | None = None,
        subcall_fail_addrs: set[str] | None = None,
    ) -> None:
        self.chain_id = chain_id
        self.head_block = head_block
        self.minipool_manager_addr = minipool_manager_addr
        self.rp_minipools = {a.lower() for a in (rp_minipools or set())}
        self.withdrawals_by_block = dict(withdrawals_by_block or {})
        self.ether_deposited_logs = list(ether_deposited_logs or [])
        self.tokens_burned_logs = list(tokens_burned_logs or [])
        self.parent_hash_override = dict(parent_hash_override or {})
        self.block_override = dict(block_override or {})
        self.fail_on_call = dict(fail_on_call or {})
        self.raw_bool_word_override = dict(raw_bool_word_override or {})
        self.subcall_fail_addrs = {a.lower() for a in (subcall_fail_addrs or set())}
        self.calls: list[dict[str, Any]] = []
        self.multicall_batch_sizes: list[int] = []
        self.checked_addresses: list[str] = []

    def _block_obj(self, blk: int) -> dict[str, Any]:
        if blk in self.block_override:
            return self.block_override[blk]
        parent = self.parent_hash_override.get(blk, _block_hash(blk - 1))
        return {
            "number": hex(blk),
            "hash": _block_hash(blk),
            "parentHash": parent,
            "timestamp": hex(1_795_000_000 + (blk - 26_740_000) * 12),
            "withdrawals": self.withdrawals_by_block.get(blk, []),
        }

    def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
        req = json.loads(body.decode("utf-8"))
        self.calls.append(req)
        call_num = len(self.calls)
        req_id = req["id"]
        if call_num in self.fail_on_call:
            return self.fail_on_call[call_num]

        method = req["method"]
        params = req["params"]

        if method == "eth_chainId":
            result: Any = hex(self.chain_id)
        elif method == "eth_getBlockByNumber":
            tag = params[0]
            blk = self.head_block if tag == "latest" else int(tag, 16)
            result = self._block_obj(blk)
        elif method == "eth_call":
            call_obj = params[0]
            to = call_obj["to"].lower()
            data = call_obj["data"].lower()
            if (
                to == probe.ROCKET_STORAGE_ADDRESS
                and data == probe.SEL_GET_ADDRESS + probe.MINIPOOL_MANAGER_STORAGE_KEY[2:]
            ):
                result = _addr_word32(self.minipool_manager_addr)
            elif to == probe.MULTICALL3_ADDRESS and data.startswith(probe.SEL_AGGREGATE3):
                raw_args = bytes.fromhex(data[10:])
                (calls,) = decode(["(address,bool,bytes)[]"], raw_args, strict=True)
                self.multicall_batch_sizes.append(len(calls))
                ret_items: list[tuple[bool, bytes]] = []
                for target, _allow_fail, subdata in calls:
                    assert target.lower() == self.minipool_manager_addr.lower()
                    assert "0x" + subdata[:4].hex() == probe.SEL_GET_MINIPOOL_EXISTS
                    addr = "0x" + subdata[16:36].hex()
                    self.checked_addresses.append(addr)
                    if addr in self.subcall_fail_addrs:
                        ret_items.append((False, b""))
                    elif addr in self.raw_bool_word_override:
                        ret_items.append((True, self.raw_bool_word_override[addr]))
                    else:
                        ret_items.append((True, _word_bool(addr in self.rp_minipools)))
                result = "0x" + encode(["(bool,bytes)[]"], [ret_items]).hex()
            else:
                return 200, canonical_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": "unexpected eth_call"},
                    }
                )
        elif method == "eth_getLogs":
            flt = params[0]
            lo = int(flt["fromBlock"], 16)
            hi = int(flt["toBlock"], 16)
            topic0 = flt["topics"][0]
            if topic0 == probe.ETHER_DEPOSITED_TOPIC0:
                src = self.ether_deposited_logs
            elif topic0 == probe.TOKENS_BURNED_TOPIC0:
                src = self.tokens_burned_logs
            else:
                src = []
            result = [log for log in src if lo <= int(log["blockNumber"], 16) <= hi]
        else:
            return 200, canonical_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": "method not found"},
                }
            )

        return 200, canonical_json({"jsonrpc": "2.0", "id": req_id, "result": result})


def test_verified_mainnet_selectors_topics_and_zero_asserts() -> None:
    assert probe.PROBE_SCHEMA == "oasis.reth-eip4895-withdrawal-probe.v1"
    assert probe.ROCKET_STORAGE_ADDRESS == "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46"
    assert probe.RETH_TOKEN_ADDRESS == "0xae78736cd615f374d3085123a210448e74fc6393"
    assert probe.MULTICALL3_ADDRESS == "0xca11bde05977b3631167028862be2a173976ca11"
    assert probe.SEL_AGGREGATE3 == "0x82ad56cb"
    assert probe.SEL_GET_MINIPOOL_EXISTS == "0x606bb62e"
    assert "0x" + keccak(b"getAddress(bytes32)")[:4].hex() == probe.SEL_GET_ADDRESS
    assert (
        "0x" + keccak(b"EtherDeposited(address,uint256,uint256)").hex()
        == probe.ETHER_DEPOSITED_TOPIC0
    )
    assert (
        "0x" + keccak(b"TokensBurned(address,uint256,uint256,uint256)").hex()
        == probe.TOKENS_BURNED_TOPIC0
    )
    assert probe.GWEI_TO_WEI == 1_000_000_000
    assert probe.REWARDS_SWEEP_MAX_ETH_WEI == 8 * 10**18

    # Production script must contain ZERO assert statements.
    src_path = Path(__file__).resolve().parents[2] / "scripts/probe_reth_eip4895_withdrawals.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    assert not any(isinstance(node, ast.Assert) for node in ast.walk(tree))


def test_eip4895_gwei_to_wei_classification_cooccurrence_and_causal_pairing(tmp_path: Path) -> None:
    """Full happy-path probe verifying Gwei->Wei math, full-exit vs sweep, co-occurrence & lag."""
    # 10-block window: 26,743,825 .. 26,743,834
    # Blocks layout:
    #   825: 0 RP sweeps (only non-RP withdrawals)
    #   826: 1 RP sweep (mp1: 0.05 ETH -> H+0 EtherDeposited + same-tx TokensBurned!)
    #   827: 2 RP sweeps (mp2: 0.12 ETH -> H+1 EtherDeposited NO burn;
    #                     mp3: 0.25 ETH -> H+4 EtherDeposited + same-tx TokensBurned)
    #        + 1 RP full exit (mp_exit: EXACT 8.0 ETH == 8_000_000_000 gwei -> full exit!)
    #   828: 3 RP sweeps (mp4: 0.015 ETH -> unpaired beyond max_lag=5;
    #                     mp5: 0.025 ETH -> paired H+0 WITH burn;
    #                     mp6: 0.035 ETH -> unpaired, earlier dep at 826 MUST NOT pair!)
    #   829: 4 RP sweeps (mp7..mp10: 0.04, 0.06, 0.08, 0.10 ETH -> 4+ bucket!
    #                     mp7 paired H+1 WITH burn; mp8..mp10 unpaired)
    #   830..834: 0 RP sweeps (5 blocks), hosting lag deposits & decoy logs
    # Co-occurrence across 10 blocks: b0=6, b1=1, b2=1, b3=1, b4=1 (sum=10), multi_ge_2=3, max_blk=4
    mp1 = _addr(0x101)
    mp2 = _addr(0x102)
    mp3 = _addr(0x103)
    mp4 = _addr(0x104)
    mp5 = _addr(0x105)
    mp6 = _addr(0x106)
    mp7 = _addr(0x107)
    mp8 = _addr(0x108)
    mp9 = _addr(0x109)
    mp10 = _addr(0x10A)
    mp_exit = _addr(0x10E)
    mp_exit_32 = _addr(0x10F)
    non_rp1 = _addr(0x901)
    non_rp2 = _addr(0x902)
    burner = _addr(0xB01)

    rp_set = {mp1, mp2, mp3, mp4, mp5, mp6, mp7, mp8, mp9, mp10, mp_exit, mp_exit_32}

    withdrawals_by_block = {
        26_743_825: [
            _make_withdrawal(
                w_index=100, validator_index=1, address=non_rp1, amount_gwei=50_000_000
            ),
            _make_withdrawal(
                w_index=101, validator_index=2, address=non_rp2, amount_gwei=60_000_000
            ),
        ],
        26_743_826: [
            _make_withdrawal(w_index=102, validator_index=11, address=mp1, amount_gwei=50_000_000),
            _make_withdrawal(
                w_index=103, validator_index=3, address=non_rp1, amount_gwei=70_000_000
            ),
        ],
        26_743_827: [
            _make_withdrawal(w_index=104, validator_index=12, address=mp2, amount_gwei=120_000_000),
            _make_withdrawal(w_index=105, validator_index=13, address=mp3, amount_gwei=250_000_000),
            # Exact 8 ETH boundary (8_000_000_000 gwei = 8 * 10**18 wei) -> full_exit_ge_8eth!
            _make_withdrawal(
                w_index=106, validator_index=14, address=mp_exit, amount_gwei=8_000_000_000
            ),
            # 32.01 ETH full exit -> full_exit_ge_8eth!
            _make_withdrawal(
                w_index=107, validator_index=15, address=mp_exit_32, amount_gwei=32_010_000_000
            ),
        ],
        26_743_828: [
            _make_withdrawal(w_index=108, validator_index=16, address=mp4, amount_gwei=15_000_000),
            _make_withdrawal(w_index=109, validator_index=17, address=mp5, amount_gwei=25_000_000),
            _make_withdrawal(w_index=110, validator_index=18, address=mp6, amount_gwei=35_000_000),
        ],
        26_743_829: [
            _make_withdrawal(w_index=111, validator_index=19, address=mp7, amount_gwei=40_000_000),
            _make_withdrawal(w_index=112, validator_index=20, address=mp8, amount_gwei=60_000_000),
            _make_withdrawal(w_index=113, validator_index=21, address=mp9, amount_gwei=80_000_000),
            _make_withdrawal(
                w_index=114, validator_index=22, address=mp10, amount_gwei=100_000_000
            ),
        ],
    }

    tx_h0_mp1 = _tx_hash("mp1-h0-burn")
    tx_h1_mp2 = _tx_hash("mp2-h1-noburn")
    tx_h4_mp3 = _tx_hash("mp3-h4-burn")
    tx_h0_mp5 = _tx_hash("mp5-h0-burn")
    tx_h1_mp7 = _tx_hash("mp7-h1-burn")
    tx_late_mp4 = _tx_hash("mp4-too-late-lag6")
    tx_early_mp6 = _tx_hash("mp6-before-withdrawal")
    tx_exit_mp = _tx_hash("mp-exit-dist")

    dep_logs = [
        # mp6 deposit at block 826 BEFORE its withdrawal at 828 -> MUST NOT pair!
        _make_ether_deposited_log(
            block_number=26_743_826,
            tx_index=0,
            log_index=0,
            from_addr=mp6,
            amount_eth_wei=10_000_000 * GWEI,
            tx_hash=tx_early_mp6,
        ),
        # mp1 H+0 (block 826) with same-tx burn
        _make_ether_deposited_log(
            block_number=26_743_826,
            tx_index=1,
            log_index=1,
            from_addr=mp1,
            amount_eth_wei=32_250_000 * GWEI,
            tx_hash=tx_h0_mp1,
        ),
        # mp2 H+1 (block 828) without same-tx burn
        _make_ether_deposited_log(
            block_number=26_743_828,
            tx_index=0,
            log_index=0,
            from_addr=mp2,
            amount_eth_wei=77_400_000 * GWEI,
            tx_hash=tx_h1_mp2,
        ),
        # mp5 H+0 (block 828) with same-tx burn
        _make_ether_deposited_log(
            block_number=26_743_828,
            tx_index=2,
            log_index=3,
            from_addr=mp5,
            amount_eth_wei=16_125_000 * GWEI,
            tx_hash=tx_h0_mp5,
        ),
        # mp_exit full exit deposit at block 829 (lag=2), recorded on row but NOT in sweep stats!
        _make_ether_deposited_log(
            block_number=26_743_829,
            tx_index=0,
            log_index=0,
            from_addr=mp_exit,
            amount_eth_wei=4 * ETH,
            tx_hash=tx_exit_mp,
        ),
        # mp7 H+1 (block 830) with same-tx burn
        _make_ether_deposited_log(
            block_number=26_743_830,
            tx_index=0,
            log_index=0,
            from_addr=mp7,
            amount_eth_wei=25_800_000 * GWEI,
            tx_hash=tx_h1_mp7,
        ),
        # mp3 H+4 (block 831) with same-tx burn
        _make_ether_deposited_log(
            block_number=26_743_831,
            tx_index=1,
            log_index=0,
            from_addr=mp3,
            amount_eth_wei=161_250_000 * GWEI,
            tx_hash=tx_h4_mp3,
        ),
        # mp4 at block 834 (lag = 834 - 828 = 6 > max_lag_blocks=5) -> MUST remain unpaired!
        _make_ether_deposited_log(
            block_number=26_743_834,
            tx_index=0,
            log_index=0,
            from_addr=mp4,
            amount_eth_wei=9_675_000 * GWEI,
            tx_hash=tx_late_mp4,
        ),
    ]

    burn_logs = [
        _make_tokens_burned_log(
            block_number=26_743_826,
            tx_index=1,
            log_index=2,
            burner=burner,
            reth_wei=28_000_000 * GWEI,
            eth_wei=32_250_000 * GWEI,
            tx_hash=tx_h0_mp1,
        ),
        _make_tokens_burned_log(
            block_number=26_743_828,
            tx_index=2,
            log_index=4,
            burner=burner,
            reth_wei=14_000_000 * GWEI,
            eth_wei=16_125_000 * GWEI,
            tx_hash=tx_h0_mp5,
        ),
        _make_tokens_burned_log(
            block_number=26_743_830,
            tx_index=0,
            log_index=1,
            burner=burner,
            reth_wei=22_000_000 * GWEI,
            eth_wei=25_800_000 * GWEI,
            tx_hash=tx_h1_mp7,
        ),
        _make_tokens_burned_log(
            block_number=26_743_831,
            tx_index=1,
            log_index=1,
            burner=burner,
            reth_wei=140_000_000 * GWEI,
            eth_wei=161_250_000 * GWEI,
            tx_hash=tx_h4_mp3,
        ),
    ]

    rpc = _MockEip4895Rpc(
        rp_minipools=rp_set,
        withdrawals_by_block=withdrawals_by_block,
        ether_deposited_logs=dep_logs,
        tokens_burned_logs=burn_logs,
    )
    ledger_db = tmp_path / "eip4895.sqlite3"
    out_json = tmp_path / "eip4895_probe.json"
    out_md = tmp_path / "eip4895_probe.md"

    rc = probe.main(
        [
            "--rpc-url",
            "https://ethereum-rpc.publicnode.com/secret-token-path",
            "--ledger-db",
            str(ledger_db),
            "--out",
            str(out_json),
            "--markdown-out",
            str(out_md),
            "--to-block",
            str(TO_BLOCK),
            "--confirmations",
            "12",
            "--block-count",
            "10",
            "--batch-size",
            "5",  # 14 unique addresses -> 3 Multicall3 batches (5, 5, 4)!
            "--max-lag-blocks",
            "5",
            "--max-requests",
            "60",
            "--min-interval-ms",
            "0",
        ],
        http_post=rpc,
        clock=lambda: 1_795_000_000_000,
        sleep_ms=lambda _: None,
    )
    assert rc == 0
    assert out_json.exists() and out_md.exists()

    report = json.loads(out_json.read_bytes())
    _assert_no_floats(report)
    assert probe.verify_eip4895_withdrawal_probe_report(report) is True

    # Batching & deduplication check: 14 unique addresses across 15 withdrawals -> [5, 5, 4].
    assert rpc.multicall_batch_sizes == [5, 5, 4]
    assert len(rpc.checked_addresses) == 14

    prov = report["provenance"]
    assert prov["chain_id"] == 1
    assert prov["rpc_url_redacted"] == "https://ethereum-rpc.publicnode.com/<redacted>"
    assert prov["minipool_manager_address"] == MINIPOOL_MANAGER_ADDR
    assert prov["from_block"] == 26_743_825
    assert prov["to_block"] == 26_743_834
    assert prov["from_block_hash"] == _block_hash(26_743_825)
    assert prov["to_block_hash"] == _block_hash(26_743_834)
    assert prov["block_count"] == 10
    assert prov["rpc_cost_usd_micros"] == 0
    # 1 chainId + 1 latest + 10 block headers + 1 resolve + 3 multicall + 2 getLogs = 18
    assert prov["requests_used"] == 18
    assert prov["evidence_count"] == 18

    ws = report["withdrawal_summary"]
    assert ws["total_eip4895_withdrawals"] == 15
    assert ws["unique_withdrawal_addresses"] == 14
    assert ws["rp_minipool_withdrawals"] == 12
    assert ws["rp_unique_minipools_hit"] == 12
    assert ws["rp_rewards_sweep_count"] == 10
    assert ws["rp_full_exit_ge_8eth_count"] == 2
    assert ws["rp_withdrawal_share_bps"] == (12 * 10_000) // 15  # 8000 bps
    # Exact Gwei -> Wei math!
    expected_sweep_gwei = (
        50_000_000
        + 120_000_000
        + 250_000_000
        + 15_000_000
        + 25_000_000
        + 35_000_000
        + 40_000_000
        + 60_000_000
        + 80_000_000
        + 100_000_000
    )
    expected_total_gwei = expected_sweep_gwei + 8_000_000_000 + 32_010_000_000
    assert ws["rp_rewards_sweep_eth_wei"] == str(expected_sweep_gwei * GWEI)
    assert ws["total_rp_withdrawal_eth_wei"] == str(expected_total_gwei * GWEI)
    # Sorted sweep gwei: [15, 25, 35, 40, 50, 60, 80, 100, 120, 250] * 10^6 -> rank 5 = 50M gwei
    assert ws["median_rp_rewards_sweep_eth_wei"] == str(50_000_000 * GWEI)
    assert ws["max_rp_rewards_sweep_eth_wei"] == str(250_000_000 * GWEI)
    assert ws["total_ether_deposited_logs"] == 8
    assert ws["total_tokens_burned_logs"] == 4

    co = report["cooccurrence_summary"]
    assert co["blocks_with_0_rp_sweeps"] == 6
    assert co["blocks_with_1_rp_sweep"] == 1
    assert co["blocks_with_2_rp_sweeps"] == 1
    assert co["blocks_with_3_rp_sweeps"] == 1
    assert co["blocks_with_4plus_rp_sweeps"] == 1
    assert co["max_rp_sweeps_in_single_block"] == 4
    assert co["multi_sweep_blocks_ge_2"] == 3

    lag = report["capture_lag_summary"]
    assert lag["max_lag_blocks"] == 5
    # Paired rewards sweeps: mp1 (H+0, burn), mp2 (H+1, no burn), mp3 (H+4, burn),
    # mp5 (H+0, burn), mp7 (H+1, burn) => 5 paired, 5 unpaired, 4 same-tx burn!
    assert lag["paired_rewards_sweeps"] == 5
    assert lag["unpaired_rewards_sweeps"] == 5
    assert lag["same_tx_burn_paired_count"] == 4
    assert lag["paired_same_block_h0"] == 2
    assert lag["paired_within_1_block"] == 4
    assert lag["paired_within_5_blocks"] == 5
    assert lag["same_block_capture_share_bps"] == 2_000
    assert lag["within_1_block_capture_share_bps"] == 4_000
    assert lag["within_5_block_capture_share_bps"] == 5_000
    # Lags sorted: [0, 0, 1, 1, 4]
    assert lag["lag_blocks_stats"] == {
        "n": 5,
        "min": 0,
        "p25": 0,
        "median": 1,
        "p75": 1,
        "max": 4,
    }

    # Check full exit row is present with is_rewards_sweep=False & exact 8 ETH Gwei->Wei.
    by_mp = {row["minipool_address"]: row for row in report["withdrawal_events"]}
    assert by_mp[mp_exit]["is_rewards_sweep"] is False
    assert by_mp[mp_exit]["amount_gwei"] == "8000000000"
    assert by_mp[mp_exit]["amount_wei"] == str(8 * ETH)
    assert by_mp[mp_exit]["paired_deposit_block"] == 26_743_829
    assert by_mp[mp_exit]["lag_blocks"] == 2
    assert by_mp[mp4]["paired_deposit_block"] is None
    assert by_mp[mp6]["paired_deposit_block"] is None
    assert by_mp[mp2]["same_tx_burn_paired"] is False
    assert by_mp[mp1]["same_tx_burn_paired"] is True

    # Locked non-authority flags.
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False

    # Markdown output deterministic & contains key metrics.
    md = out_md.read_text(encoding="utf-8")
    assert probe.render_eip4895_withdrawal_probe_markdown(report) == md
    assert "oasis.reth-eip4895-withdrawal-probe.v1" in md
    assert "execution_eligible=false" in md
    assert "Multi-Sweep Blocks (`k >= 2`)" in md


def test_empty_window_and_single_block_confirmations_zero(tmp_path: Path) -> None:
    """Confirmations == 0 reuses latest block header; empty withdrawals skips Multicall3."""
    rpc = _MockEip4895Rpc(head_block=TO_BLOCK, withdrawals_by_block={TO_BLOCK: []})
    report = probe.run_eip4895_withdrawal_probe(
        ledger_db=tmp_path / "empty.sqlite3",
        confirmations=0,
        block_count=1,
        max_requests=20,
        min_interval_ms=0,
        http_post=rpc,
        clock=lambda: 1_795_000_000_000,
        sleep_ms=lambda _: None,
    )
    assert probe.verify_eip4895_withdrawal_probe_report(report) is True
    assert rpc.multicall_batch_sizes == []
    # 1 chainId + 1 latest (reused as block header) + 1 resolve + 2 getLogs = 5
    assert report["provenance"]["requests_used"] == 5
    assert report["provenance"]["from_block"] == TO_BLOCK
    assert report["provenance"]["to_block"] == TO_BLOCK
    assert report["provenance"]["from_block_hash"] == report["provenance"]["to_block_hash"]
    assert report["withdrawal_summary"]["median_rp_rewards_sweep_eth_wei"] is None
    assert report["withdrawal_summary"]["max_rp_rewards_sweep_eth_wei"] == "0"
    assert report["cooccurrence_summary"]["blocks_with_0_rp_sweeps"] == 1
    assert report["withdrawal_events"] == []
    md = probe.render_eip4895_withdrawal_probe_markdown(report)
    assert "N/A (`n = 0`)" in md


def test_parent_hash_reorg_discontinuity_rejected_single_shot(tmp_path: Path) -> None:
    """Broken parentHash between consecutive blocks stops immediately with ReorgDetected."""
    bad_parent = "0x" + "de" * 32
    rpc = _MockEip4895Rpc(parent_hash_override={TO_BLOCK: bad_parent})
    with pytest.raises(probe.ProbeFault) as exc_info:
        probe.run_eip4895_withdrawal_probe(
            ledger_db=tmp_path / "reorg.sqlite3",
            to_block=TO_BLOCK,
            block_count=3,
            max_requests=30,
            min_interval_ms=0,
            http_post=rpc,
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )
    assert exc_info.value.stage == "block_header"
    assert exc_info.value.error_type == "ReorgDetected"
    # 1 chainId + 1 latest + 3 blocks (fails on 3rd block with ZERO retries).
    assert exc_info.value.requests_used == 5
    assert len(rpc.calls) == 5


def test_log_block_hash_mismatch_and_removed_log_rejected(tmp_path: Path) -> None:
    """Log blockHash disagreement or removed=True fails closed immediately."""
    bad_dep = _make_ether_deposited_log(
        block_number=TO_BLOCK,
        tx_index=0,
        log_index=0,
        from_addr=_addr(0x101),
        amount_eth_wei=10 * GWEI,
        block_hash="0x" + "ff" * 32,  # does not match fetched block header!
    )
    rpc1 = _MockEip4895Rpc(ether_deposited_logs=[bad_dep])
    with pytest.raises(probe.ProbeFault) as exc1:
        probe.run_eip4895_withdrawal_probe(
            ledger_db=tmp_path / "reorg_log.sqlite3",
            to_block=TO_BLOCK,
            block_count=2,
            max_requests=30,
            min_interval_ms=0,
            http_post=rpc1,
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )
    assert exc1.value.stage == "logs_ether_deposited"
    assert exc1.value.error_type == "MalformedResponse"

    removed_burn = _make_tokens_burned_log(
        block_number=TO_BLOCK,
        tx_index=0,
        log_index=0,
        burner=_addr(0xB01),
        reth_wei=10 * GWEI,
        eth_wei=11 * GWEI,
        removed=True,
    )
    rpc2 = _MockEip4895Rpc(tokens_burned_logs=[removed_burn])
    with pytest.raises(probe.ProbeFault) as exc2:
        probe.run_eip4895_withdrawal_probe(
            ledger_db=tmp_path / "removed_log.sqlite3",
            to_block=TO_BLOCK,
            block_count=2,
            max_requests=30,
            min_interval_ms=0,
            http_post=rpc2,
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )
    assert exc2.value.stage == "logs_tokens_burned"
    assert exc2.value.error_type == "MalformedResponse"


def test_budget_preflight_blocks_before_io_and_429_is_never_refunded(tmp_path: Path) -> None:
    """Worst-case budget checked BEFORE I/O; HTTP 429 stops with 0 retries & keeps ledger charge."""
    # Worst-case for block_count=20, batch_size=128: 1 + 1 + 20 + 1 + ceil(320/128)=3 + 2 = 28.
    assert probe.worst_case_probe_requests(block_count=20, batch_size=128) == 28
    assert probe.worst_case_probe_requests(block_count=60, batch_size=128) == 73

    rpc_never = _MockEip4895Rpc()
    with pytest.raises(probe.ProbeFault) as exc_low:
        probe.run_eip4895_withdrawal_probe(
            ledger_db=tmp_path / "low_cap.sqlite3",
            block_count=20,
            batch_size=128,
            max_requests=27,
            min_interval_ms=0,
            http_post=rpc_never,
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )
    assert exc_low.value.stage == "preflight"
    assert exc_low.value.error_type == "BudgetRefused"
    assert len(rpc_never.calls) == 0

    # Pre-exhausted original SQLite ledger must also fail BEFORE any I/O.
    ledger = tmp_path / "shared.sqlite3"
    policy = BudgetPolicy(probe.SOURCE_ALIAS, 30, 0)
    with RpcBudget(ledger, (policy,)) as budget:
        for _ in range(5):
            assert budget.reserve_now(probe.SOURCE_ALIAS, clock=lambda: 1_795_000_000_000) == 0
    with pytest.raises(probe.ProbeFault) as exc_rem:
        probe.run_eip4895_withdrawal_probe(
            ledger_db=ledger,
            block_count=20,
            batch_size=128,
            max_requests=30,
            min_interval_ms=0,
            http_post=rpc_never,
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )
    assert exc_rem.value.stage == "preflight"
    assert exc_rem.value.error_type == "BudgetRefused"
    assert len(rpc_never.calls) == 0

    # HTTP 429 on call #2 stops immediately (0 retries) and keeps both ledger charges.
    ledger_429 = tmp_path / "rate_limit.sqlite3"
    rpc_429 = _MockEip4895Rpc(fail_on_call={2: (429, b'{"error":"too many requests"}')})
    with pytest.raises(probe.ProbeFault) as exc_429:
        probe.run_eip4895_withdrawal_probe(
            ledger_db=ledger_429,
            block_count=3,
            max_requests=20,
            min_interval_ms=0,
            http_post=rpc_429,
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )
    assert exc_429.value.error_type == "RateLimited"
    assert len(rpc_429.calls) == 2
    with RpcBudget(ledger_429, (BudgetPolicy(probe.SOURCE_ALIAS, 20, 0),), read_only=True) as b:
        assert b.counts()[probe.SOURCE_ALIAS] == 2


def test_hostile_rpc_payloads_fail_closed(tmp_path: Path) -> None:
    """Reject wrong chainId, unconfirmed block, zero manager, >16 withdrawals, bad ABI bool."""
    # 1. Wrong chain ID.
    with pytest.raises(probe.ProbeFault) as e_chain:
        probe.run_eip4895_withdrawal_probe(
            ledger_db=tmp_path / "chain.sqlite3",
            block_count=2,
            max_requests=20,
            min_interval_ms=0,
            http_post=_MockEip4895Rpc(chain_id=8453),
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )
    assert e_chain.value.error_type == "ChainIdMismatch"

    # 2. Unconfirmed to_block > head - confirmations.
    with pytest.raises(probe.ProbeFault) as e_unconf:
        probe.run_eip4895_withdrawal_probe(
            ledger_db=tmp_path / "unconf.sqlite3",
            to_block=HEAD_BLOCK - 5,
            confirmations=12,
            block_count=2,
            max_requests=20,
            min_interval_ms=0,
            http_post=_MockEip4895Rpc(),
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )
    assert e_unconf.value.error_type == "UnconfirmedBlock"

    # 3. Zero RocketMinipoolManager address.
    with pytest.raises(probe.ProbeFault) as e_zero:
        probe.run_eip4895_withdrawal_probe(
            ledger_db=tmp_path / "zero_mgr.sqlite3",
            block_count=1,
            max_requests=20,
            min_interval_ms=0,
            http_post=_MockEip4895Rpc(minipool_manager_addr=probe.ZERO_ADDRESS),
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )
    assert e_zero.value.error_type == "ZeroMinipoolManagerAddress"

    # 4. >16 withdrawals in one block violates EIP-4895 payload cap.
    too_many = [
        _make_withdrawal(w_index=i, validator_index=i, address=_addr(i + 1), amount_gwei=1000)
        for i in range(17)
    ]
    with pytest.raises(probe.ProbeFault) as e_cap:
        probe.run_eip4895_withdrawal_probe(
            ledger_db=tmp_path / "cap17.sqlite3",
            to_block=TO_BLOCK,
            block_count=1,
            max_requests=20,
            min_interval_ms=0,
            http_post=_MockEip4895Rpc(withdrawals_by_block={TO_BLOCK: too_many}),
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )
    assert e_cap.value.error_type == "MalformedResponse"

    # 5. Non-canonical ABI bool word (value 2) from getMinipoolExists.
    mp = _addr(0x555)
    with pytest.raises(probe.ProbeFault) as e_bool:
        probe.run_eip4895_withdrawal_probe(
            ledger_db=tmp_path / "bad_bool.sqlite3",
            to_block=TO_BLOCK,
            block_count=1,
            max_requests=20,
            min_interval_ms=0,
            http_post=_MockEip4895Rpc(
                withdrawals_by_block={
                    TO_BLOCK: [
                        _make_withdrawal(w_index=1, validator_index=1, address=mp, amount_gwei=5000)
                    ]
                },
                raw_bool_word_override={mp: (b"\x00" * 31) + b"\x02"},
            ),
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )
    assert e_bool.value.stage == "minipool_exists"
    assert e_bool.value.error_type == "MalformedResponse"


def test_filesystem_and_url_safety_refusals(tmp_path: Path) -> None:
    """Refuse overwrites, symlinks, identical paths, and unsafe RPC URLs before any I/O."""
    rpc = _MockEip4895Rpc()
    existing_out = tmp_path / "existing.json"
    existing_out.write_text("{}", encoding="utf-8")
    rc_overwrite = probe.main(
        [
            "--ledger-db",
            str(tmp_path / "l1.sqlite3"),
            "--out",
            str(existing_out),
            "--block-count",
            "1",
            "--max-requests",
            "20",
        ],
        http_post=rpc,
    )
    assert rc_overwrite == 2
    assert len(rpc.calls) == 0

    sym_out = tmp_path / "sym.json"
    sym_out.symlink_to(tmp_path / "target.json")
    rc_sym = probe.main(
        [
            "--ledger-db",
            str(tmp_path / "l2.sqlite3"),
            "--out",
            str(sym_out),
            "--block-count",
            "1",
            "--max-requests",
            "20",
        ],
        http_post=rpc,
    )
    assert rc_sym == 2
    assert len(rpc.calls) == 0

    same_path = tmp_path / "same.dat"
    rc_same = probe.main(
        [
            "--ledger-db",
            str(same_path),
            "--out",
            str(same_path),
            "--block-count",
            "1",
            "--max-requests",
            "20",
        ],
        http_post=rpc,
    )
    assert rc_same == 2

    for bad_url in (
        "http://ethereum-rpc.publicnode.com",
        "https://userinfo@ethereum-rpc.publicnode.com",
        "https://ethereum-rpc.publicnode.com?key=value",
    ):
        rc_url = probe.main(
            [
                "--rpc-url",
                bad_url,
                "--ledger-db",
                str(tmp_path / "l3.sqlite3"),
                "--out",
                str(tmp_path / "u.json"),
                "--block-count",
                "1",
                "--max-requests",
                "20",
            ],
            http_post=rpc,
        )
        assert rc_url == 2
    assert len(rpc.calls) == 0


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution",
        "unlock_direct_gate",
        "float_value",
        "nonzero_rpc_cost",
        "same_hash_multi_block",
        "bad_evidence_digest",
        "bad_gwei_wei_math",
        "flipped_is_rewards_sweep",
        "bad_cooccurrence_sum",
        "bad_multi_sweep_ge_2",
        "bad_share_bps",
        "bad_lag_quantiles",
        "same_tx_burn_when_no_burns",
        "misordered_events",
        "unpaired_with_nonnull_tx",
    ],
)
def test_verify_eip4895_withdrawal_probe_report_rejects_tamper(
    tmp_path: Path,
    tamper_case: str,
) -> None:
    mp1 = _addr(0x101)
    mp2 = _addr(0x102)
    tx1 = _tx_hash("t1")
    rpc = _MockEip4895Rpc(
        rp_minipools={mp1, mp2},
        withdrawals_by_block={
            TO_BLOCK - 1: [
                _make_withdrawal(w_index=1, validator_index=1, address=mp1, amount_gwei=50_000_000),
                _make_withdrawal(w_index=2, validator_index=2, address=mp2, amount_gwei=80_000_000),
            ],
            TO_BLOCK: [],
        },
        ether_deposited_logs=[
            _make_ether_deposited_log(
                block_number=TO_BLOCK - 1,
                tx_index=0,
                log_index=0,
                from_addr=mp1,
                amount_eth_wei=30_000_000 * GWEI,
                tx_hash=tx1,
            )
        ],
        tokens_burned_logs=[
            _make_tokens_burned_log(
                block_number=TO_BLOCK - 1,
                tx_index=0,
                log_index=1,
                burner=_addr(0xB01),
                reth_wei=26_000_000 * GWEI,
                eth_wei=30_000_000 * GWEI,
                tx_hash=tx1,
            )
        ],
    )
    report = probe.run_eip4895_withdrawal_probe(
        ledger_db=tmp_path / f"v_{tamper_case}.sqlite3",
        to_block=TO_BLOCK,
        block_count=2,
        max_requests=20,
        min_interval_ms=0,
        http_post=rpc,
        clock=lambda: 1_795_000_000_000,
        sleep_ms=lambda _: None,
    )
    assert probe.verify_eip4895_withdrawal_probe_report(report) is True

    mut = copy.deepcopy(report)
    if tamper_case == "bad_sha256":
        mut["report_sha256"] = "0" * 64
        assert probe.verify_eip4895_withdrawal_probe_report(mut) is False
        return
    if tamper_case == "float_value":
        mut["provenance"]["requests_used"] = 9.0
        assert probe.verify_eip4895_withdrawal_probe_report(mut) is False
        return

    if tamper_case == "bad_schema":
        mut["schema"] = "oasis.reth-eip4895-withdrawal-probe.v99"
    elif tamper_case == "unlock_execution":
        mut["execution_eligible"] = True
    elif tamper_case == "unlock_direct_gate":
        mut["counts_toward_direct_5bps_gate"] = True
    elif tamper_case == "nonzero_rpc_cost":
        mut["provenance"]["rpc_cost_usd_micros"] = 1
    elif tamper_case == "same_hash_multi_block":
        mut["provenance"]["from_block_hash"] = mut["provenance"]["to_block_hash"]
    elif tamper_case == "bad_evidence_digest":
        mut["provenance"]["evidence_digest_sha256"] = "f" * 64
    elif tamper_case == "bad_gwei_wei_math":
        mut["withdrawal_events"][0]["amount_wei"] = str(50_000_000)  # forgot * 10**9!
    elif tamper_case == "flipped_is_rewards_sweep":
        mut["withdrawal_events"][0]["is_rewards_sweep"] = False
    elif tamper_case == "bad_cooccurrence_sum":
        mut["cooccurrence_summary"]["blocks_with_0_rp_sweeps"] = 99
    elif tamper_case == "bad_multi_sweep_ge_2":
        mut["cooccurrence_summary"]["multi_sweep_blocks_ge_2"] = 0
    elif tamper_case == "bad_share_bps":
        mut["capture_lag_summary"]["same_block_capture_share_bps"] = 9999
    elif tamper_case == "bad_lag_quantiles":
        mut["capture_lag_summary"]["lag_blocks_stats"]["max"] = 2
    elif tamper_case == "same_tx_burn_when_no_burns":
        mut["withdrawal_summary"]["total_tokens_burned_logs"] = 0
    elif tamper_case == "misordered_events":
        mut["withdrawal_events"].reverse()
    elif tamper_case == "unpaired_with_nonnull_tx":
        mut["withdrawal_events"][1]["paired_deposit_tx_hash"] = "0x" + "11" * 32

    resealed = probe.seal_probe_report(mut)
    assert probe.verify_eip4895_withdrawal_probe_report(resealed) is False
    with pytest.raises(ValueError):
        probe.render_eip4895_withdrawal_probe_markdown(resealed)
