"""Unit tests for the bounded read-only Ethereum Mainnet Rocket Pool active minipool scanner."""

import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode, encode
from eth_hash.auto import keccak

from oasis_agent.fastpath.reth_minipool_scheduler import (
    DistributableMinipool,
    rank_distributable_minipools,
)
from oasis_agent.models.common import canonical_json
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import scan_reth_active_minipools as scanner

MINIPOOL_MANAGER_ADDR = "0x6293b8abc1f36afb22406be5f96d893072a8cf3a"
DEPOSIT_POOL_ADDR = "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
BLOCK_HASH_HEAD = "0x" + "aa" * 32
BLOCK_HASH_CONFIRMED = "0x" + "bb" * 32
HEAD_BLOCK = 26_742_112
CONFIRMED_BLOCK = 26_742_100
BASE_FEE_WEI = 200_000_000  # 0.2 gwei
EXCHANGE_RATE_WAD = 1_125_000_000_000_000_000  # 1.125 ETH/rETH
WAD = 10**18
ETH = 10**18


def _addr(n: int) -> str:
    return f"0x{n:040x}"


def _word_uint(val: int) -> bytes:
    return val.to_bytes(32, "big")


def _word_addr(addr: str) -> bytes:
    return (b"\x00" * 12) + bytes.fromhex(addr[2:])


def _word_bool(val: bool) -> bytes:
    return (b"\x00" * 31) + (b"\x01" if val else b"\x00")


@dataclass
class _MockMinipool:
    address: str
    eth_balance_wei: int = 0
    status: int = 2
    finalised: bool = False
    node_refund_wei: int = 0
    node_deposit_wei: int = 8 * ETH
    user_deposit_wei: int = 24 * ETH
    node_fee_wad: int = 140_000_000_000_000_000  # 14%
    protocol_share_override: int | None = None
    fail_metadata_revert: bool = False
    fail_metadata_empty: bool = False
    fail_user_share_revert: bool = False

    def compute_user_share(self, dist_wei: int) -> int:
        if self.protocol_share_override is not None:
            return self.protocol_share_override
        # Protocol share: 75% user deposit share minus 14% node commission on user rewards
        # = 75% * 86% = 64.5% of distributable rewards.
        return (dist_wei * 645) // 1_000


class _MockMainnetRpc:
    """In-memory Ethereum JSON-RPC + Multicall3.aggregate3 simulator."""

    def __init__(
        self,
        *,
        minipools: list[_MockMinipool],
        chain_id: int = 1,
        head_block: int = HEAD_BLOCK,
        confirmed_block: int = CONFIRMED_BLOCK,
        base_fee_wei: int = BASE_FEE_WEI,
        minipool_manager_addr: str = MINIPOOL_MANAGER_ADDR,
        deposit_pool_addr: str = DEPOSIT_POOL_ADDR,
        staking_count: int | None = None,
        deposit_pool_balance_wei: int = 25 * ETH,
        deposit_pool_excess_wei: int = 0,
        reth_total_collateral_wei: int = 12 * ETH,
        exchange_rate_wad: int = EXCHANGE_RATE_WAD,
        rate_limit_on_call: int | None = None,
    ) -> None:
        self.minipools = list(minipools)
        self.by_addr = {mp.address: mp for mp in self.minipools}
        self.chain_id = chain_id
        self.head_block = head_block
        self.confirmed_block = confirmed_block
        self.base_fee_wei = base_fee_wei
        self.minipool_manager_addr = minipool_manager_addr
        self.deposit_pool_addr = deposit_pool_addr
        self.staking_count = (
            staking_count
            if staking_count is not None
            else sum(1 for mp in self.minipools if mp.status == 2)
        )
        self.deposit_pool_balance_wei = deposit_pool_balance_wei
        self.deposit_pool_excess_wei = deposit_pool_excess_wei
        self.reth_total_collateral_wei = reth_total_collateral_wei
        self.exchange_rate_wad = exchange_rate_wad
        self.rate_limit_on_call = rate_limit_on_call
        self.calls: list[dict[str, Any]] = []
        self.multicall_batch_sizes: list[int] = []
        self.user_share_queries: list[tuple[str, int]] = []

    def _dispatch_subcall(self, target: str, data: bytes) -> tuple[bool, bytes]:
        target_l = target.lower()
        sel = "0x" + data[:4].hex()

        if target_l == scanner.ROCKET_STORAGE_ADDRESS and sel == scanner.SEL_GET_ADDRESS:
            key_hex = "0x" + data[4:36].hex()
            if key_hex == scanner.MINIPOOL_MANAGER_STORAGE_KEY:
                return True, _word_addr(self.minipool_manager_addr)
            if key_hex == scanner.DEPOSIT_POOL_STORAGE_KEY:
                return True, _word_addr(self.deposit_pool_addr)
            return True, _word_addr(scanner.ZERO_ADDRESS)

        if target_l == self.minipool_manager_addr:
            if sel == scanner.SEL_GET_MINIPOOL_COUNT:
                return True, _word_uint(len(self.minipools))
            if sel == scanner.SEL_GET_STAKING_MINIPOOL_COUNT:
                return True, _word_uint(self.staking_count)
            if sel == scanner.SEL_GET_MINIPOOL_AT:
                idx = int.from_bytes(data[4:36], "big")
                return True, _word_addr(self.minipools[idx].address)

        if target_l == self.deposit_pool_addr:
            if sel == scanner.SEL_GET_BALANCE:
                return True, _word_uint(self.deposit_pool_balance_wei)
            if sel == scanner.SEL_GET_EXCESS_BALANCE:
                return True, _word_uint(self.deposit_pool_excess_wei)

        if target_l == scanner.RETH_TOKEN_ADDRESS:
            if sel == scanner.SEL_GET_TOTAL_COLLATERAL:
                return True, _word_uint(self.reth_total_collateral_wei)
            if sel == scanner.SEL_GET_EXCHANGE_RATE:
                return True, _word_uint(self.exchange_rate_wad)

        if target_l == scanner.MULTICALL3_ADDRESS and sel == scanner.SEL_GET_ETH_BALANCE:
            mp_addr = "0x" + data[16:36].hex()
            mp = self.by_addr[mp_addr]
            return True, _word_uint(mp.eth_balance_wei)

        if target_l in self.by_addr:
            mp = self.by_addr[target_l]
            if sel == scanner.SEL_CALCULATE_USER_SHARE:
                dist_wei = int.from_bytes(data[4:36], "big")
                self.user_share_queries.append((target_l, dist_wei))
                if mp.fail_user_share_revert:
                    return False, b""
                return True, _word_uint(mp.compute_user_share(dist_wei))
            if mp.fail_metadata_revert:
                return False, b""
            if mp.fail_metadata_empty:
                return True, b""
            if sel == scanner.SEL_GET_STATUS:
                return True, _word_uint(mp.status)
            if sel == scanner.SEL_GET_FINALISED:
                return True, _word_bool(mp.finalised)
            if sel == scanner.SEL_GET_NODE_REFUND_BALANCE:
                return True, _word_uint(mp.node_refund_wei)
            if sel == scanner.SEL_GET_NODE_DEPOSIT_BALANCE:
                return True, _word_uint(mp.node_deposit_wei)
            if sel == scanner.SEL_GET_USER_DEPOSIT_BALANCE:
                return True, _word_uint(mp.user_deposit_wei)
            if sel == scanner.SEL_GET_NODE_FEE:
                return True, _word_uint(mp.node_fee_wad)

        return False, b""

    def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
        req = json.loads(body.decode("utf-8"))
        self.calls.append(req)
        call_num = len(self.calls)
        if self.rate_limit_on_call is not None and call_num == self.rate_limit_on_call:
            return 429, b'{"error":"rate limited"}'

        req_id = req["id"]
        method = req["method"]
        params = req["params"]

        if method == "eth_chainId":
            result: Any = hex(self.chain_id)
        elif method == "eth_getBlockByNumber":
            tag = params[0]
            if tag == "latest":
                result = {
                    "number": hex(self.head_block),
                    "hash": BLOCK_HASH_HEAD,
                    "timestamp": hex(1_795_000_144),
                    "baseFeePerGas": hex(self.base_fee_wei),
                }
            else:
                blk_num = int(tag, 16)
                result = {
                    "number": hex(blk_num),
                    "hash": BLOCK_HASH_CONFIRMED,
                    "timestamp": hex(1_795_000_000),
                    "baseFeePerGas": hex(self.base_fee_wei),
                }
        elif method == "eth_call":
            tx_obj = params[0]
            assert tx_obj["to"].lower() == scanner.MULTICALL3_ADDRESS
            raw_calldata = bytes.fromhex(tx_obj["data"][2:])
            assert "0x" + raw_calldata[:4].hex() == scanner.SEL_AGGREGATE3
            (subcalls,) = decode(["(address,bool,bytes)[]"], raw_calldata[4:], strict=True)
            self.multicall_batch_sizes.append(len(subcalls))
            sub_results = [
                self._dispatch_subcall(target, sub_data)
                for target, _allow_fail, sub_data in subcalls
            ]
            result = "0x" + encode(["(bool,bytes)[]"], [sub_results]).hex()
        else:
            raise AssertionError(f"unexpected RPC method: {method}")

        payload = canonical_json({"jsonrpc": "2.0", "id": req_id, "result": result})
        return 200, payload


def _build_mixed_mainnet_minipools() -> list[_MockMinipool]:
    """Return 10 minipools exercising every Mainnet Rocket Pool branch and edge case."""
    return [
        # 0: Non-staking (status=4 Dissolved) with nonzero balance -> ignored
        _MockMinipool(address=_addr(0x100), eth_balance_wei=2 * ETH, status=4),
        # 1: Staking but finalised=True -> ignored
        _MockMinipool(address=_addr(0x101), eth_balance_wei=2 * ETH, status=2, finalised=True),
        # 2: Active staking, 0 ETH balance -> non_finalised_staking but not nonzero
        _MockMinipool(address=_addr(0x102), eth_balance_wei=0, status=2, finalised=False),
        # 3: Active staking, refund-only (eth == refund == 8 ETH) -> excluded_refund_only_count
        _MockMinipool(
            address=_addr(0x103),
            eth_balance_wei=8 * ETH,
            node_refund_wei=8 * ETH,
            status=2,
            finalised=False,
        ),
        # 4: Active staking, refund > eth -> clamped to 0 -> excluded_refund_only_count
        _MockMinipool(
            address=_addr(0x104),
            eth_balance_wei=1 * ETH,
            node_refund_wei=2 * ETH,
            status=2,
            finalised=False,
        ),
        # 5: Active staking, exact 8 ETH distributable -> excluded_above_8eth_count
        _MockMinipool(
            address=_addr(0x105),
            eth_balance_wei=8 * ETH,
            node_refund_wei=0,
            status=2,
            finalised=False,
        ),
        # 6: Active staking, 10 ETH total - 7 ETH refund = 3 ETH distributable (<8 ETH) -> ELIGIBLE!
        _MockMinipool(
            address=_addr(0x106),
            eth_balance_wei=10 * ETH,
            node_refund_wei=7 * ETH,
            status=2,
            finalised=False,
        ),
        # 7: Active staking, tie on protocol_share with #8 (higher addr -> ranks after #8)
        _MockMinipool(
            address=_addr(0x109),
            eth_balance_wei=500_000_000_000_000_000,  # 0.5 ETH
            node_refund_wei=0,
            status=2,
            finalised=False,
            protocol_share_override=300_000_000_000_000_000,  # 0.3 ETH
        ),
        # 8: Active staking, tie on protocol_share with #7 (lower addr -> ranks before #7)
        _MockMinipool(
            address=_addr(0x107),
            eth_balance_wei=500_000_000_000_000_000,  # 0.5 ETH
            node_refund_wei=0,
            status=2,
            finalised=False,
            protocol_share_override=300_000_000_000_000_000,  # 0.3 ETH
        ),
        # 9: Active staking, dust rewards below 1st-mp gas breakeven @ 0.2 gwei (1.02962 mETH)
        _MockMinipool(
            address=_addr(0x10A),
            eth_balance_wei=500_000_000_000_000,  # 0.0005 ETH
            node_refund_wei=0,
            status=2,
            finalised=False,
        ),
        # 10: Legacy reverted metadata -> multicall_failures
        _MockMinipool(address=_addr(0x10B), eth_balance_wei=1 * ETH, fail_metadata_revert=True),
        # 11: Destroyed/empty-code metadata -> multicall_failures
        _MockMinipool(address=_addr(0x10C), eth_balance_wei=1 * ETH, fail_metadata_empty=True),
    ]


def test_verified_mainnet_constants_and_keccak_selectors() -> None:
    assert scanner.ROCKET_STORAGE_ADDRESS == "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46"
    assert scanner.RETH_TOKEN_ADDRESS == "0xae78736cd615f374d3085123a210448e74fc6393"
    assert scanner.MULTICALL3_ADDRESS == "0xca11bde05977b3631167028862be2a173976ca11"
    assert scanner.SEL_AGGREGATE3 == "0x82ad56cb"
    assert scanner.SEL_GET_ETH_BALANCE == "0x4d2301cc"
    expected_mm_key = "0x" + keccak(b"contract.addressrocketMinipoolManager").hex()
    expected_dp_key = "0x" + keccak(b"contract.addressrocketDepositPool").hex()
    expected_user_share_sel = "0x" + keccak(b"calculateUserShare(uint256)")[:4].hex()
    assert expected_mm_key == scanner.MINIPOOL_MANAGER_STORAGE_KEY
    assert expected_dp_key == scanner.DEPOSIT_POOL_STORAGE_KEY
    assert expected_user_share_sel == scanner.SEL_CALCULATE_USER_SHARE
    assert scanner.EMPIRICAL_FIRST_MINIPOOL_GAS == 51_481
    assert scanner.EMPIRICAL_ADDITIONAL_MINIPOOL_GAS == 44_932
    assert scanner.REWARDS_ONLY_MAX_ETH_WEI == 8 * ETH


def test_select_minipool_indices_modes() -> None:
    assert scanner.select_minipool_indices(0, scan_mode="latest", sample_count=10) == []
    assert scanner.select_minipool_indices(100, scan_mode="latest", sample_count=4) == [
        96,
        97,
        98,
        99,
    ]
    assert scanner.select_minipool_indices(100, scan_mode="latest", sample_count=4, stride=10) == [
        69,
        79,
        89,
        99,
    ]
    assert scanner.select_minipool_indices(100, scan_mode="strided", sample_count=4) == [
        0,
        25,
        50,
        75,
    ]
    assert scanner.select_minipool_indices(
        100, scan_mode="strided", sample_count=4, start_index=10, stride=20
    ) == [10, 30, 50, 70]
    assert scanner.select_minipool_indices(3, scan_mode="strided", sample_count=10) == [0, 1, 2]
    with pytest.raises(ValueError, match="start_index"):
        scanner.select_minipool_indices(10, scan_mode="latest", sample_count=4, start_index=10)


def test_scan_end_to_end_mainnet_domain_invariants_and_extractor(tmp_path: Path) -> None:
    minipools = _build_mixed_mainnet_minipools()
    rpc = _MockMainnetRpc(minipools=minipools)
    ledger_db = tmp_path / "scan.sqlite3"

    report = scanner.run_active_minipool_scan(
        ledger_db=ledger_db,
        rpc_url="https://ethereum-rpc.publicnode.com/secret-token-path",
        sample_count=12,
        batch_size=16,
        max_requests=60,
        min_interval_ms=0,
        http_post=rpc,
        clock=lambda: 1_795_000_000_000,
        sleep_ms=lambda _: None,
    )

    assert scanner.verify_active_minipool_scan_report(report) is True
    assert report["schema"] == "oasis.reth-active-minipool-scan.v1"
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False

    prov = report["provenance"]
    assert prov["chain_id"] == 1
    assert prov["rpc_url_redacted"] == "https://ethereum-rpc.publicnode.com/<redacted>"
    assert prov["minipool_manager_address"] == MINIPOOL_MANAGER_ADDR
    assert prov["deposit_pool_address"] == DEPOSIT_POOL_ADDR
    assert prov["block_number"] == CONFIRMED_BLOCK
    assert prov["block_hash"] == BLOCK_HASH_CONFIRMED
    assert prov["base_fee_per_gas_wei"] == str(BASE_FEE_WEI)
    assert prov["rpc_cost_usd_micros"] == 0
    assert prov["requests_used"] == len(rpc.calls)
    assert prov["requests_used"] <= scanner.worst_case_scan_requests(
        sample_count=12, batch_size=16, confirmations=12
    )
    assert all(sz <= 16 for sz in rpc.multicall_batch_sizes)

    # Verify calculateUserShare was called ONLY on the 4 eligible minipools with distributable ETH!
    assert len(rpc.user_share_queries) == 4
    queried = dict(rpc.user_share_queries)
    assert queried[_addr(0x106)] == 3 * ETH  # 10 ETH total - 7 ETH refund = 3 ETH!
    assert _addr(0x103) not in queried  # refund-only excluded
    assert _addr(0x104) not in queried  # over-refund excluded
    assert _addr(0x105) not in queried  # >= 8 ETH excluded

    ns = report["network_state"]
    assert ns["total_minipools_on_chain"] == 12
    assert ns["existing_max_burnable_reth_wei"] == str((12 * ETH * WAD) // EXCHANGE_RATE_WAD)

    ss = report["scan_summary"]
    assert ss["minipools_sampled"] == 12
    assert ss["multicall_failures"] == 2
    assert ss["staking_sampled"] == 9
    assert ss["non_finalised_staking_sampled"] == 8
    assert ss["with_nonzero_eth_balance"] == 7
    assert ss["excluded_refund_only_count"] == 2
    assert ss["excluded_above_8eth_count"] == 1
    assert ss["eligible_rewards_only_count"] == 4
    assert ss["empirical_first_minipool_gas"] == 51_481
    assert ss["empirical_additional_minipool_gas"] == 44_932
    expected_be = 51_481 * BASE_FEE_WEI * 100
    assert ss["min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei"] == str(expected_be)
    assert ss["candidates_above_1st_mp_gas_breakeven_100bps"] == 3  # #6, #8, #7 pass; #9 dust fails

    top = report["top_candidates"]
    assert [row["address"] for row in top] == [
        _addr(0x106),  # 1.935 ETH protocol share
        _addr(0x107),  # 0.3 ETH tie-break ascending address
        _addr(0x109),  # 0.3 ETH tie-break ascending address
        _addr(0x10A),  # 0.0003225 ETH dust
    ]
    assert top[0]["eth_balance_wei"] == str(10 * ETH)
    assert top[0]["node_refund_balance_wei"] == str(7 * ETH)
    assert top[0]["distributable_balance_wei"] == str(3 * ETH)
    p0 = (3 * ETH * 645) // 1_000
    p1 = 300_000_000_000_000_000
    p2 = 300_000_000_000_000_000
    p3 = (500_000_000_000_000 * 645) // 1_000
    assert ss["top_1_protocol_share_eth_wei"] == str(p0)
    assert ss["top_2_protocol_share_eth_wei"] == str(p0 + p1)
    assert ss["top_8_protocol_share_eth_wei"] == str(p0 + p1 + p2 + p3)
    assert ss["total_protocol_share_eth_wei"] == str(p0 + p1 + p2 + p3)
    assert ss["top_8_max_additional_burnable_reth_wei"] == str(
        ((p0 + p1 + p2 + p3) * WAD) // EXCHANGE_RATE_WAD
    )

    # Extract DistributableMinipool candidates for reth_minipool_scheduler!
    extracted = scanner.extract_distributable_minipools(report)
    assert len(extracted) == 4
    assert all(isinstance(item, DistributableMinipool) for item in extracted)
    assert extracted[0].address == _addr(0x106)
    assert extracted[0].eth_balance_wei == 3 * ETH  # distributable balance, NOT gross 10 ETH
    assert extracted[0].protocol_share_eth_wei == p0
    assert extracted[0].gas_cost == 44_932
    assert extracted[0].allowlisted is True
    ranked = rank_distributable_minipools(extracted)
    assert [m.address for m in ranked] == [_addr(0x106), _addr(0x107), _addr(0x109), _addr(0x10A)]

    custom_gas = scanner.extract_distributable_minipools(report, marginal_gas=51_481)
    assert all(m.gas_cost == 51_481 for m in custom_gas)


def test_scan_truncates_top_candidates_at_32_and_verifies(tmp_path: Path) -> None:
    minipools = [
        _MockMinipool(
            address=_addr(0x200 + i),
            eth_balance_wei=(i + 1) * 10**16,
            node_refund_wei=0,
            status=2,
            finalised=False,
        )
        for i in range(36)
    ]
    rpc = _MockMainnetRpc(minipools=minipools)
    report = scanner.run_active_minipool_scan(
        ledger_db=tmp_path / "trunc.sqlite3",
        sample_count=36,
        batch_size=32,
        max_requests=60,
        min_interval_ms=0,
        http_post=rpc,
        clock=lambda: 1_795_000_000_000,
        sleep_ms=lambda _: None,
    )
    assert scanner.verify_active_minipool_scan_report(report) is True
    assert report["scan_summary"]["eligible_rewards_only_count"] == 36
    assert len(report["top_candidates"]) == 32
    # Highest index (35 -> 0.36 ETH) should be first
    assert report["top_candidates"][0]["address"] == _addr(0x200 + 35)


def test_scan_empty_registry_and_small_batch_size(tmp_path: Path) -> None:
    rpc = _MockMainnetRpc(minipools=[])
    report = scanner.run_active_minipool_scan(
        ledger_db=tmp_path / "empty.sqlite3",
        sample_count=4,
        batch_size=2,
        max_requests=60,
        min_interval_ms=0,
        http_post=rpc,
        clock=lambda: 1_795_000_000_000,
        sleep_ms=lambda _: None,
    )
    assert scanner.verify_active_minipool_scan_report(report) is True
    assert report["scan_summary"]["minipools_sampled"] == 0
    assert report["scan_summary"]["eligible_rewards_only_count"] == 0
    assert report["top_candidates"] == []
    assert scanner.extract_distributable_minipools(report) == ()
    assert all(sz <= 2 for sz in rpc.multicall_batch_sizes)


def test_scan_pinned_to_block_and_unconfirmed_rejection(tmp_path: Path) -> None:
    minipools = _build_mixed_mainnet_minipools()[:4]
    rpc = _MockMainnetRpc(minipools=minipools)
    report = scanner.run_active_minipool_scan(
        ledger_db=tmp_path / "pinned.sqlite3",
        to_block=CONFIRMED_BLOCK - 5,
        confirmations=12,
        sample_count=4,
        batch_size=16,
        max_requests=60,
        min_interval_ms=0,
        http_post=rpc,
        clock=lambda: 1_795_000_000_000,
        sleep_ms=lambda _: None,
    )
    assert report["provenance"]["block_number"] == CONFIRMED_BLOCK - 5
    assert scanner.verify_active_minipool_scan_report(report) is True

    with pytest.raises(scanner.ScanFault, match="UnconfirmedBlock"):
        scanner.run_active_minipool_scan(
            ledger_db=tmp_path / "unconfirmed.sqlite3",
            to_block=HEAD_BLOCK - 1,
            confirmations=12,
            sample_count=4,
            batch_size=16,
            max_requests=60,
            min_interval_ms=0,
            http_post=rpc,
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )


def test_scan_single_shot_429_and_budget_enforcement(tmp_path: Path) -> None:
    minipools = _build_mixed_mainnet_minipools()[:4]
    rpc_429 = _MockMainnetRpc(minipools=minipools, rate_limit_on_call=1)
    ledger_429 = tmp_path / "ledger429.sqlite3"

    with pytest.raises(scanner.ScanFault) as exc_info:
        scanner.run_active_minipool_scan(
            ledger_db=ledger_429,
            sample_count=4,
            batch_size=16,
            max_requests=30,
            min_interval_ms=0,
            http_post=rpc_429,
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )
    assert exc_info.value.error_type == "RateLimited"
    assert len(rpc_429.calls) == 1  # single-shot stop: 0 retries
    # Budget reservation persists on ledger and is never refunded.
    with RpcBudget(ledger_429, (BudgetPolicy(scanner.SOURCE_ALIAS, 30, 0),), read_only=True) as b:
        assert b.counts()[scanner.SOURCE_ALIAS] == 1

    # Preflight refusal when max_requests < worst_case_scan_requests (0 HTTP calls made).
    rpc_preflight = _MockMainnetRpc(minipools=minipools)
    with pytest.raises(scanner.ScanFault, match="BudgetRefused"):
        scanner.run_active_minipool_scan(
            ledger_db=tmp_path / "small.sqlite3",
            sample_count=128,
            batch_size=64,
            max_requests=10,
            min_interval_ms=0,
            http_post=rpc_preflight,
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )
    assert len(rpc_preflight.calls) == 0

    # Cumulative ledger exhaustion across runs.
    shared_ledger = tmp_path / "shared.sqlite3"
    rpc_ok = _MockMainnetRpc(minipools=minipools)
    scanner.run_active_minipool_scan(
        ledger_db=shared_ledger,
        sample_count=4,
        batch_size=64,
        max_requests=12,
        min_interval_ms=0,
        http_post=rpc_ok,
        clock=lambda: 1_795_000_000_000,
        sleep_ms=lambda _: None,
    )
    rpc_second = _MockMainnetRpc(minipools=minipools)
    with pytest.raises(scanner.ScanFault, match="BudgetRefused"):
        scanner.run_active_minipool_scan(
            ledger_db=shared_ledger,
            sample_count=4,
            batch_size=64,
            max_requests=12,
            min_interval_ms=0,
            http_post=rpc_second,
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )
    assert len(rpc_second.calls) == 0


def test_scan_rejects_bad_chain_zero_contracts_and_impossible_user_share(tmp_path: Path) -> None:
    minipools = [_MockMinipool(address=_addr(0x300), eth_balance_wei=1 * ETH)]

    with pytest.raises(scanner.ScanFault, match="ChainIdMismatch"):
        scanner.run_active_minipool_scan(
            ledger_db=tmp_path / "c1.sqlite3",
            sample_count=1,
            batch_size=16,
            max_requests=30,
            min_interval_ms=0,
            http_post=_MockMainnetRpc(minipools=minipools, chain_id=8453),
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )

    with pytest.raises(scanner.ScanFault, match="ZeroContractAddress"):
        scanner.run_active_minipool_scan(
            ledger_db=tmp_path / "c2.sqlite3",
            sample_count=1,
            batch_size=16,
            max_requests=30,
            min_interval_ms=0,
            http_post=_MockMainnetRpc(
                minipools=minipools, minipool_manager_addr=scanner.ZERO_ADDRESS
            ),
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )

    with pytest.raises(scanner.ScanFault, match="ZeroContractAddress"):
        scanner.run_active_minipool_scan(
            ledger_db=tmp_path / "c3.sqlite3",
            sample_count=1,
            batch_size=16,
            max_requests=30,
            min_interval_ms=0,
            http_post=_MockMainnetRpc(minipools=minipools, deposit_pool_addr=scanner.ZERO_ADDRESS),
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )

    # protocol_share > distributable_balance_wei must fail closed.
    bad_share_mp = [
        _MockMinipool(
            address=_addr(0x301),
            eth_balance_wei=1 * ETH,
            protocol_share_override=1 * ETH + 1,
        )
    ]
    with pytest.raises(scanner.ScanFault, match="exceeds distributable_balance_wei"):
        scanner.run_active_minipool_scan(
            ledger_db=tmp_path / "c4.sqlite3",
            sample_count=1,
            batch_size=16,
            max_requests=30,
            min_interval_ms=0,
            http_post=_MockMainnetRpc(minipools=bad_share_mp),
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )

    # Reverted calculateUserShare on eligible minipool fails closed.
    revert_share_mp = [
        _MockMinipool(
            address=_addr(0x302),
            eth_balance_wei=1 * ETH,
            fail_user_share_revert=True,
        )
    ]
    with pytest.raises(scanner.ScanFault, match="calculateUserShare reverted"):
        scanner.run_active_minipool_scan(
            ledger_db=tmp_path / "c5.sqlite3",
            sample_count=1,
            batch_size=16,
            max_requests=30,
            min_interval_ms=0,
            http_post=_MockMainnetRpc(minipools=revert_share_mp),
            clock=lambda: 1_795_000_000_000,
            sleep_ms=lambda _: None,
        )


def test_cli_writes_json_and_markdown_and_refuses_overwrites_and_symlinks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    minipools = _build_mixed_mainnet_minipools()
    rpc = _MockMainnetRpc(minipools=minipools)
    out_json = tmp_path / "scan.json"
    out_md = tmp_path / "scan.md"
    ledger_db = tmp_path / "cli_ledger.sqlite3"

    code = scanner.main(
        [
            "--ledger-db",
            str(ledger_db),
            "--out",
            str(out_json),
            "--markdown-out",
            str(out_md),
            "--sample-count",
            "12",
            "--batch-size",
            "32",
            "--min-interval-ms",
            "0",
        ],
        http_post=rpc,
        clock=lambda: 1_795_000_000_000,
        sleep_ms=lambda _: None,
    )
    assert code == 0
    stdout_summary = json.loads(capsys.readouterr().out)
    assert stdout_summary["schema"] == "oasis.reth-active-minipool-scan.v1"
    assert stdout_summary["eligible_rewards_only_count"] == 4
    assert stdout_summary["excluded_refund_only_count"] == 2
    assert stdout_summary["execution_eligible"] is False

    loaded = json.loads(out_json.read_bytes())
    assert scanner.verify_active_minipool_scan_report(loaded) is True
    md_text = out_md.read_text(encoding="utf-8")
    assert "Rocket Pool Active Minipool Distributable Rewards Scan" in md_text
    assert "`51,481` / `44,932` gas" in md_text
    assert _addr(0x106) in md_text

    # Refuses overwrite on existing --out.
    code_overwrite = scanner.main(
        [
            "--ledger-db",
            str(tmp_path / "l2.sqlite3"),
            "--out",
            str(out_json),
            "--sample-count",
            "4",
            "--min-interval-ms",
            "0",
        ],
        http_post=rpc,
    )
    assert code_overwrite == 2

    # Refuses symlink --out.
    sym_out = tmp_path / "sym.json"
    sym_out.symlink_to(tmp_path / "target.json")
    code_sym = scanner.main(
        [
            "--ledger-db",
            str(tmp_path / "l3.sqlite3"),
            "--out",
            str(sym_out),
            "--sample-count",
            "4",
            "--min-interval-ms",
            "0",
        ],
        http_post=rpc,
    )
    assert code_sym == 2

    # Refuses --ledger-db == --out.
    code_same = scanner.main(
        [
            "--ledger-db",
            str(tmp_path / "same.json"),
            "--out",
            str(tmp_path / "same.json"),
            "--sample-count",
            "4",
            "--min-interval-ms",
            "0",
        ],
        http_post=rpc,
    )
    assert code_same == 2


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_direct_gate",
        "float_requests",
        "zero_manager_addr",
        "zero_deposit_pool_addr",
        "nonzero_rpc_cost",
        "bad_evidence_digest",
        "staking_gt_total_onchain",
        "bad_existing_burnable",
        "broken_partition_sum",
        "bad_top8_additional_burnable",
        "wrong_empirical_1st_gas",
        "wrong_empirical_add_gas",
        "wrong_breakeven_threshold",
        "wrong_breakeven_count",
        "misordered_candidates",
        "bad_candidate_distributable",
        "candidate_proto_gt_dist",
        "duplicate_candidate_addr",
    ],
)
def test_verify_active_minipool_scan_report_rejects_tampering(
    tmp_path: Path, tamper_case: str
) -> None:
    rpc = _MockMainnetRpc(minipools=_build_mixed_mainnet_minipools())
    valid = scanner.run_active_minipool_scan(
        ledger_db=tmp_path / f"t_{tamper_case}.sqlite3",
        sample_count=12,
        batch_size=32,
        max_requests=60,
        min_interval_ms=0,
        http_post=rpc,
        clock=lambda: 1_795_000_000_000,
        sleep_ms=lambda _: None,
    )
    tampered = copy.deepcopy(valid)

    if tamper_case == "bad_sha256":
        tampered["report_sha256"] = "0" * 64
        assert scanner.verify_active_minipool_scan_report(tampered) is False
        return

    if tamper_case == "float_requests":
        tampered["provenance"]["requests_used"] = 6.5
        assert scanner.verify_active_minipool_scan_report(tampered) is False
        return

    if tamper_case == "bad_schema":
        tampered["schema"] = "oasis.reth-active-minipool-scan.v99"
    elif tamper_case == "unlock_execution_eligible":
        tampered["execution_eligible"] = True
    elif tamper_case == "unlock_direct_gate":
        tampered["counts_toward_direct_5bps_gate"] = True
    elif tamper_case == "zero_manager_addr":
        tampered["provenance"]["minipool_manager_address"] = scanner.ZERO_ADDRESS
    elif tamper_case == "zero_deposit_pool_addr":
        tampered["provenance"]["deposit_pool_address"] = scanner.ZERO_ADDRESS
    elif tamper_case == "nonzero_rpc_cost":
        tampered["provenance"]["rpc_cost_usd_micros"] = 1
    elif tamper_case == "bad_evidence_digest":
        tampered["provenance"]["evidence_digest_sha256"] = "1" * 64
    elif tamper_case == "staking_gt_total_onchain":
        tampered["network_state"]["staking_minipools_on_chain"] = 999
    elif tamper_case == "bad_existing_burnable":
        tampered["network_state"]["existing_max_burnable_reth_wei"] = "0"
    elif tamper_case == "broken_partition_sum":
        tampered["scan_summary"]["excluded_refund_only_count"] = 0
    elif tamper_case == "bad_top8_additional_burnable":
        tampered["scan_summary"]["top_8_max_additional_burnable_reth_wei"] = "0"
    elif tamper_case == "wrong_empirical_1st_gas":
        tampered["scan_summary"]["empirical_first_minipool_gas"] = 18_500
    elif tamper_case == "wrong_empirical_add_gas":
        tampered["scan_summary"]["empirical_additional_minipool_gas"] = 18_500
    elif tamper_case == "wrong_breakeven_threshold":
        tampered["scan_summary"]["min_protocol_share_to_cover_1st_mp_gas_at_100bps_wei"] = "1"
    elif tamper_case == "wrong_breakeven_count":
        tampered["scan_summary"]["candidates_above_1st_mp_gas_breakeven_100bps"] = 4
    elif tamper_case == "misordered_candidates":
        tampered["top_candidates"][0], tampered["top_candidates"][1] = (
            tampered["top_candidates"][1],
            tampered["top_candidates"][0],
        )
    elif tamper_case == "bad_candidate_distributable":
        tampered["top_candidates"][0]["distributable_balance_wei"] = str(2 * ETH)
    elif tamper_case == "candidate_proto_gt_dist":
        tampered["top_candidates"][0]["protocol_share_eth_wei"] = str(4 * ETH)
    elif tamper_case == "duplicate_candidate_addr":
        tampered["top_candidates"][2]["address"] = tampered["top_candidates"][1]["address"]

    resealed = scanner.seal_scan_report(tampered)
    assert scanner.verify_active_minipool_scan_report(resealed) is False
    with pytest.raises(ValueError, match="unverified"):
        scanner.extract_distributable_minipools(resealed)


def test_extract_distributable_minipools_rejects_bad_marginal_gas(tmp_path: Path) -> None:
    rpc = _MockMainnetRpc(minipools=_build_mixed_mainnet_minipools())
    report = scanner.run_active_minipool_scan(
        ledger_db=tmp_path / "gas_err.sqlite3",
        sample_count=12,
        batch_size=32,
        max_requests=60,
        min_interval_ms=0,
        http_post=rpc,
        clock=lambda: 1_795_000_000_000,
        sleep_ms=lambda _: None,
    )
    with pytest.raises(ValueError, match="marginal_gas"):
        scanner.extract_distributable_minipools(report, marginal_gas=0)
    with pytest.raises(ValueError, match="marginal_gas"):
        scanner.extract_distributable_minipools(report, marginal_gas=True)
