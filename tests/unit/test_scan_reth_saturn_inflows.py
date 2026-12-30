"""Unit tests for the bounded read-only Ethereum Mainnet Saturn-1 inflow scanner."""

import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode, encode
from eth_hash.auto import keccak

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import scan_reth_saturn_inflows as scanner

NODE_MANAGER_ADDR = "0xcf2d76a7499d3acb5a22ce83c027651e8d76e250"
MEGAPOOL_FACTORY_ADDR = "0xd5bffeaa9f373b9c367132772faa0b88e3f0e38b"
NODE_DIST_FACTORY_ADDR = "0xe228017f77b3e0785e794e4c0a8a6b935bb4037c"
DEPOSIT_POOL_ADDR = "0xce15294273cfb9d9b628f4d61636623decdf4fdc"

BLOCK_HASH_HEAD = "0x" + "aa" * 32
BLOCK_HASH_CONFIRMED = "0x" + "bb" * 32
BLOCK_HASH_REORG = "0x" + "cc" * 32
HEAD_BLOCK = 26_744_312
CONFIRMED_BLOCK = 26_744_300
BASE_FEE_WEI = 100_000_000  # 0.1 gwei
EXCHANGE_RATE_WAD = 1_130_000_000_000_000_000
ETH = 10**18


def _addr(n: int) -> str:
    return f"0x{n:040x}"


def _word_uint(val: int) -> bytes:
    return val.to_bytes(32, "big")


def _word_addr(addr: str) -> bytes:
    return (b"\x00" * 12) + bytes.fromhex(addr[2:])


def _word_bool(val: bool) -> bytes:
    return (b"\x00" * 31) + (b"\x01" if val else b"\x00")


def _encode_addr_array(addrs: list[str]) -> bytes:
    return encode(["address[]"], [addrs])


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
    debt_wei: int = 0
    malformed_calc_bytes: bytes | None = None
    revert_state: bool = False


@dataclass
class _MockDistributor:
    address: str
    eth_balance_wei: int = 0
    user_share_wei: int = 0
    node_share_wei: int = 0
    malformed_user_bytes: bytes | None = None
    revert_shares: bool = False


@dataclass
class _MockNode:
    node_address: str
    megapool: _MockMegapool | None = None
    expected_megapool_addr: str | None = None
    distributor: _MockDistributor | None = None
    proxy_distributor_addr: str | None = None


class _FakeClock:
    def __init__(self, start_ms: int = 1_795_300_000_000) -> None:
        self.now_ms = start_ms
        self.sleeps: list[int] = []

    def __call__(self) -> int:
        return self.now_ms

    def sleep(self, wait_ms: int) -> None:
        self.sleeps.append(wait_ms)
        self.now_ms += wait_ms


class _MockSaturnMainnetRpc:
    """In-memory Ethereum Mainnet JSON-RPC + Multicall3.aggregate3 simulator."""

    def __init__(
        self,
        *,
        nodes: list[_MockNode],
        chain_id: int = 1,
        head_block: int = HEAD_BLOCK,
        confirmed_block: int = CONFIRMED_BLOCK,
        base_fee_wei: int = BASE_FEE_WEI,
        node_manager_addr: str = NODE_MANAGER_ADDR,
        megapool_factory_addr: str = MEGAPOOL_FACTORY_ADDR,
        node_dist_factory_addr: str = NODE_DIST_FACTORY_ADDR,
        deposit_pool_addr: str = DEPOSIT_POOL_ADDR,
        reth_total_collateral_wei: int = 15 * ETH,
        reth_exchange_rate_wad: int = EXCHANGE_RATE_WAD,
        deposit_pool_balance_wei: int = 20 * ETH,
        deposit_pool_excess_wei: int = 0,
        rate_limit_on_call: int | None = None,
        reorg_on_final_check: bool = False,
    ) -> None:
        self.nodes = list(nodes)
        self.node_by_addr = {n.node_address: n for n in self.nodes}
        self.megapool_by_addr = {n.megapool.address: n.megapool for n in self.nodes if n.megapool}
        self.dist_by_addr = {
            n.distributor.address: n.distributor for n in self.nodes if n.distributor
        }
        self.chain_id = chain_id
        self.head_block = head_block
        self.confirmed_block = confirmed_block
        self.base_fee_wei = base_fee_wei
        self.node_manager_addr = node_manager_addr
        self.megapool_factory_addr = megapool_factory_addr
        self.node_dist_factory_addr = node_dist_factory_addr
        self.deposit_pool_addr = deposit_pool_addr
        self.reth_total_collateral_wei = reth_total_collateral_wei
        self.reth_exchange_rate_wad = reth_exchange_rate_wad
        self.deposit_pool_balance_wei = deposit_pool_balance_wei
        self.deposit_pool_excess_wei = deposit_pool_excess_wei
        self.rate_limit_on_call = rate_limit_on_call
        self.reorg_on_final_check = reorg_on_final_check

        self.calls: list[dict[str, Any]] = []
        self.pinned_block_queries = 0
        self.node_page_queries: list[tuple[int, int]] = []
        self.dist_share_queries: list[str] = []
        self.phase3_selectors_seen: set[str] = set()

    def _dispatch_subcall(self, target: str, data: bytes) -> tuple[bool, bytes]:
        target_l = target.lower()
        sel = "0x" + data[:4].hex()

        if target_l == scanner.ROCKET_STORAGE_ADDRESS and sel == scanner.SEL_GET_ADDRESS:
            key_hex = "0x" + data[4:36].hex()
            mapping = {
                scanner.NODE_MANAGER_STORAGE_KEY: self.node_manager_addr,
                scanner.MEGAPOOL_FACTORY_STORAGE_KEY: self.megapool_factory_addr,
                scanner.NODE_DISTRIBUTOR_FACTORY_STORAGE_KEY: self.node_dist_factory_addr,
                scanner.DEPOSIT_POOL_STORAGE_KEY: self.deposit_pool_addr,
            }
            return True, _word_addr(mapping.get(key_hex, scanner.ZERO_ADDRESS))

        if target_l == self.node_manager_addr:
            if sel == scanner.SEL_GET_NODE_COUNT:
                return True, _word_uint(len(self.nodes))
            if sel == scanner.SEL_GET_NODE_ADDRESSES:
                offset = int.from_bytes(data[4:36], "big")
                limit = int.from_bytes(data[36:68], "big")
                self.node_page_queries.append((offset, limit))
                addrs = [n.node_address for n in self.nodes[offset : offset + limit]]
                return True, _encode_addr_array(addrs)
            if sel == scanner.SEL_GET_FEE_DISTRIBUTOR_INITIALISED:
                self.phase3_selectors_seen.add(sel)
                node_addr = "0x" + data[16:36].hex()
                node = self.node_by_addr[node_addr]
                return True, _word_bool(node.distributor is not None)

        if target_l == self.megapool_factory_addr:
            node_addr = "0x" + data[16:36].hex()
            node = self.node_by_addr[node_addr]
            if sel == scanner.SEL_GET_MEGAPOOL_DEPLOYED:
                self.phase3_selectors_seen.add(sel)
                return True, _word_bool(node.megapool is not None)
            if sel == scanner.SEL_GET_EXPECTED_ADDRESS:
                self.phase3_selectors_seen.add(sel)
                addr = (
                    node.megapool.address
                    if node.megapool is not None
                    else (node.expected_megapool_addr or _addr(0xEE0000 + int(node_addr, 16)))
                )
                return True, _word_addr(addr)

        if target_l == self.node_dist_factory_addr and sel == scanner.SEL_GET_PROXY_ADDRESS:
            self.phase3_selectors_seen.add(sel)
            node_addr = "0x" + data[16:36].hex()
            node = self.node_by_addr[node_addr]
            addr = (
                node.distributor.address
                if node.distributor is not None
                else (node.proxy_distributor_addr or _addr(0xDD0000 + int(node_addr, 16)))
            )
            return True, _word_addr(addr)

        if target_l == self.deposit_pool_addr:
            if sel == scanner.SEL_GET_BALANCE:
                return True, _word_uint(self.deposit_pool_balance_wei)
            if sel == scanner.SEL_GET_EXCESS_BALANCE:
                return True, _word_uint(self.deposit_pool_excess_wei)

        if target_l == scanner.RETH_TOKEN_ADDRESS:
            if sel == scanner.SEL_GET_TOTAL_COLLATERAL:
                return True, _word_uint(self.reth_total_collateral_wei)
            if sel == scanner.SEL_GET_EXCHANGE_RATE:
                return True, _word_uint(self.reth_exchange_rate_wad)

        if target_l == scanner.MULTICALL3_ADDRESS and sel == scanner.SEL_GET_ETH_BALANCE:
            addr = "0x" + data[16:36].hex()
            if addr in self.megapool_by_addr:
                return True, _word_uint(self.megapool_by_addr[addr].eth_balance_wei)
            if addr in self.dist_by_addr:
                return True, _word_uint(self.dist_by_addr[addr].eth_balance_wei)
            return True, _word_uint(0)

        if target_l in self.megapool_by_addr:
            mp = self.megapool_by_addr[target_l]
            if mp.revert_state:
                return False, b""
            if sel == scanner.SEL_GET_PENDING_REWARDS:
                return True, _word_uint(mp.pending_rewards_wei)
            if sel == scanner.SEL_CALCULATE_PENDING_REWARDS:
                if mp.malformed_calc_bytes is not None:
                    return True, mp.malformed_calc_bytes
                return True, (
                    _word_uint(mp.node_rewards_wei)
                    + _word_uint(mp.voter_rewards_wei)
                    + _word_uint(mp.pdao_rewards_wei)
                    + _word_uint(mp.reth_rewards_wei)
                )
            if sel == scanner.SEL_GET_REFUND_VALUE:
                return True, _word_uint(mp.refund_value_wei)
            if sel == scanner.SEL_GET_ACTIVE_VALIDATOR_COUNT:
                return True, _word_uint(mp.active_validator_count)
            if sel == scanner.SEL_GET_EXITING_VALIDATOR_COUNT:
                return True, _word_uint(mp.exiting_validator_count)
            if sel == scanner.SEL_GET_DEBT:
                return True, _word_uint(mp.debt_wei)

        if target_l in self.dist_by_addr:
            dist = self.dist_by_addr[target_l]
            self.dist_share_queries.append(target_l)
            if dist.revert_shares:
                return False, b""
            if sel == scanner.SEL_GET_USER_SHARE:
                if dist.malformed_user_bytes is not None:
                    return True, dist.malformed_user_bytes
                return True, _word_uint(dist.user_share_wei)
            if sel == scanner.SEL_GET_NODE_SHARE:
                return True, _word_uint(dist.node_share_wei)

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
                    "timestamp": hex(1_795_300_144),
                    "baseFeePerGas": hex(self.base_fee_wei),
                }
            else:
                self.pinned_block_queries += 1
                blk_num = int(tag, 16)
                use_reorg = self.reorg_on_final_check and self.pinned_block_queries >= 2
                result = {
                    "number": hex(blk_num),
                    "hash": BLOCK_HASH_REORG if use_reorg else BLOCK_HASH_CONFIRMED,
                    "timestamp": hex(1_795_300_000),
                    "baseFeePerGas": hex(self.base_fee_wei),
                }
        elif method == "eth_call":
            call_obj = params[0]
            assert call_obj["to"] == scanner.MULTICALL3_ADDRESS
            data_hex = call_obj["data"]
            assert data_hex.startswith(scanner.SEL_AGGREGATE3)
            raw_args = bytes.fromhex(data_hex[10:])
            (subcalls,) = decode(["(address,bool,bytes)[]"], raw_args, strict=True)
            res_tuples = [self._dispatch_subcall(t, d) for t, _, d in subcalls]
            result = "0x" + encode(["(bool,bytes)[]"], [res_tuples]).hex()
        else:
            raise AssertionError(f"unexpected method {method}")

        payload = canonical_json({"jsonrpc": "2.0", "id": req_id, "result": result})
        return 200, payload


def _build_rich_mock_nodes() -> list[_MockNode]:
    """Build 8 nodes covering all Megapool & NodeDistributor states and rational tie-breaks."""
    return [
        # Node 1: Distributable Megapool (high efficiency, with refund & debt) + zero-bal Dist.
        _MockNode(
            node_address=_addr(0x1001),
            megapool=_MockMegapool(
                address=_addr(0x2001),
                eth_balance_wei=1_500_000_000_000_000_000,  # 1.5 ETH
                pending_rewards_wei=800_000_000_000_000_000,  # 0.8 ETH
                node_rewards_wei=200_000_000_000_000_000,
                voter_rewards_wei=50_000_000_000_000_000,
                pdao_rewards_wei=50_000_000_000_000_000,
                reth_rewards_wei=500_000_000_000_000_000,  # 0.5 ETH (be ~32.43 gwei)
                refund_value_wei=700_000_000_000_000_000,
                active_validator_count=185,
                debt_wei=10_000_000_000_000_000,
            ),
            distributor=_MockDistributor(
                address=_addr(0x3001),
                eth_balance_wei=0,
                user_share_wei=0,
                node_share_wei=0,
            ),
        ),
        # Node 2: Distributable Megapool (tiny: below 0.1 gwei breakeven at 154,142 gas)
        # + Distributable NodeDistributor (higher raw share than Node 3 MP, lower share/gas!).
        _MockNode(
            node_address=_addr(0x1002),
            megapool=_MockMegapool(
                address=_addr(0x2002),
                eth_balance_wei=1_000_000_000_000_000,  # 0.001 ETH
                pending_rewards_wei=1_000_000_000_000_000,
                node_rewards_wei=200_000_000_000_000,
                voter_rewards_wei=0,
                pdao_rewards_wei=0,
                reth_rewards_wei=800_000_000_000_000,  # 0.0008 ETH -> be ~0.0519 gwei < 0.1 gwei
                refund_value_wei=0,
                active_validator_count=2,
                debt_wei=0,
            ),
            distributor=_MockDistributor(
                address=_addr(0x3002),
                eth_balance_wei=400_000_000_000_000_000,  # 0.4 ETH
                user_share_wei=310_000_000_000_000_000,  # 0.31 ETH / 170_405 = 1819.2 Gwei/100
                node_share_wei=90_000_000_000_000_000,
            ),
        ),
        # Node 3: Distributable Megapool with LOWER raw share (0.30 ETH) than Node 2 Dist (0.31 ETH)
        # BUT HIGHER rational share/gas (0.30 / 154_142 = 1946.3 > 0.31 / 170_405 = 1819.2)!
        _MockNode(
            node_address=_addr(0x1003),
            megapool=_MockMegapool(
                address=_addr(0x2003),
                eth_balance_wei=400_000_000_000_000_000,
                pending_rewards_wei=400_000_000_000_000_000,
                node_rewards_wei=100_000_000_000_000_000,
                voter_rewards_wei=0,
                pdao_rewards_wei=0,
                reth_rewards_wei=300_000_000_000_000_000,  # 0.30 ETH
                refund_value_wei=0,
                active_validator_count=12,
                debt_wei=0,
            ),
        ),
        # Node 4: Refund-only Megapool (eth > 0, pending == 0, refund > 0).
        _MockNode(
            node_address=_addr(0x1004),
            megapool=_MockMegapool(
                address=_addr(0x2004),
                eth_balance_wei=2 * ETH,
                pending_rewards_wei=0,
                node_rewards_wei=0,
                voter_rewards_wei=0,
                pdao_rewards_wei=0,
                reth_rewards_wei=0,
                refund_value_wei=2 * ETH,
                active_validator_count=4,
                debt_wei=0,
            ),
        ),
        # Node 5: Zero-balance Megapool + nonzero NodeDistributor with user_share == 0.
        _MockNode(
            node_address=_addr(0x1005),
            megapool=_MockMegapool(
                address=_addr(0x2005),
                eth_balance_wei=0,
                pending_rewards_wei=0,
                refund_value_wei=0,
                active_validator_count=1,
            ),
            distributor=_MockDistributor(
                address=_addr(0x3005),
                eth_balance_wei=50_000_000_000_000_000,
                user_share_wei=0,
                node_share_wei=50_000_000_000_000_000,
            ),
        ),
        # Node 6: Other non-distributable Megapool (eth > 0, pending == 0, refund == 0).
        _MockNode(
            node_address=_addr(0x1006),
            megapool=_MockMegapool(
                address=_addr(0x2006),
                eth_balance_wei=1 * ETH,
                pending_rewards_wei=0,
                refund_value_wei=0,
                active_validator_count=3,
            ),
        ),
        # Node 7: Other non-distributable Megapool (pending > 0, reth_rewards == 0).
        _MockNode(
            node_address=_addr(0x1007),
            megapool=_MockMegapool(
                address=_addr(0x2007),
                eth_balance_wei=200_000_000_000_000_000,
                pending_rewards_wei=100_000_000_000_000_000,
                node_rewards_wei=100_000_000_000_000_000,
                reth_rewards_wei=0,
                refund_value_wei=0,
                active_validator_count=1,
            ),
        ),
        # Node 8: No Megapool, no NodeDistributor.
        _MockNode(node_address=_addr(0x1008)),
        # Node 9: Exit-locked Megapool (exiting=8, active=0, 2.0 ETH rETH share) — smaller share,
        # lower address to verify desc protocol_share_eth_wei sorting in exit_locked_megapools.
        _MockNode(
            node_address=_addr(0x1009),
            megapool=_MockMegapool(
                address=_addr(0x2009),
                eth_balance_wei=2_500_000_000_000_000_000,
                pending_rewards_wei=2_500_000_000_000_000_000,
                node_rewards_wei=500_000_000_000_000_000,
                voter_rewards_wei=0,
                pdao_rewards_wei=0,
                reth_rewards_wei=2_000_000_000_000_000_000,
                refund_value_wei=0,
                active_validator_count=0,
                exiting_validator_count=8,
                debt_wei=0,
            ),
        ),
        # Node 10: Exit-locked Megapool (exiting=50, active=120, 6.0 ETH rETH share + 0.5 ETH ref).
        _MockNode(
            node_address=_addr(0x100A),
            megapool=_MockMegapool(
                address=_addr(0x200A),
                eth_balance_wei=8_500_000_000_000_000_000,
                pending_rewards_wei=8_000_000_000_000_000_000,
                node_rewards_wei=1_500_000_000_000_000_000,
                voter_rewards_wei=250_000_000_000_000_000,
                pdao_rewards_wei=250_000_000_000_000_000,
                reth_rewards_wei=6_000_000_000_000_000_000,
                refund_value_wei=500_000_000_000_000_000,
                active_validator_count=120,
                exiting_validator_count=50,
                debt_wei=20_000_000_000_000_000,
            ),
        ),
    ]


def test_selectors_storage_keys_and_defaults_match_verified_specs() -> None:
    assert scanner.DEFAULT_MEGAPOOL_GAS_COST == 154_142
    assert scanner.DEFAULT_NODE_DISTRIBUTOR_GAS_COST == 170_405
    assert (
        "0x" + keccak(b"contract.addressrocketNodeManager").hex()
        == scanner.NODE_MANAGER_STORAGE_KEY
    )
    assert (
        "0x" + keccak(b"contract.addressrocketMegapoolFactory").hex()
        == scanner.MEGAPOOL_FACTORY_STORAGE_KEY
    )
    assert (
        "0x" + keccak(b"contract.addressrocketNodeDistributorFactory").hex()
        == scanner.NODE_DISTRIBUTOR_FACTORY_STORAGE_KEY
    )
    assert (
        "0x" + keccak(b"contract.addressrocketDepositPool").hex()
        == scanner.DEPOSIT_POOL_STORAGE_KEY
    )
    assert (
        "0x" + keccak(b"getNodeAddresses(uint256,uint256)")[:4].hex()
        == scanner.SEL_GET_NODE_ADDRESSES
    )
    assert (
        "0x" + keccak(b"calculatePendingRewards()")[:4].hex()
        == scanner.SEL_CALCULATE_PENDING_REWARDS
    )
    assert (
        "0x" + keccak(b"getExitingValidatorCount()")[:4].hex()
        == scanner.SEL_GET_EXITING_VALIDATOR_COUNT
    )
    assert "0x" + keccak(b"getUserShare()")[:4].hex() == scanner.SEL_GET_USER_SHARE
    assert "0x" + keccak(b"getNodeShare()")[:4].hex() == scanner.SEL_GET_NODE_SHARE


def test_abi_decoders_and_breakeven_math_fail_closed() -> None:
    addrs = [_addr(1), _addr(2)]
    encoded = _encode_addr_array(addrs)
    assert scanner.decode_address_array(encoded, "ok") == addrs
    assert scanner.decode_address_array(_encode_addr_array([]), "empty") == []

    # Bad offset, trailing bytes, and dirty upper 12 address bytes must fail closed.
    bad_offset = (64).to_bytes(32, "big") + (0).to_bytes(32, "big")
    with pytest.raises(scanner.MalformedResponse):
        scanner.decode_address_array(bad_offset, "bad_offset")
    with pytest.raises(scanner.MalformedResponse):
        scanner.decode_address_array(encoded + (b"\x00" * 32), "trailing")
    dirty_word = (b"\x01" + b"\x00" * 11) + bytes.fromhex(_addr(1)[2:])
    dirty_arr = (32).to_bytes(32, "big") + (1).to_bytes(32, "big") + dirty_word
    with pytest.raises(scanner.MalformedResponse):
        scanner.decode_address_array(dirty_arr, "dirty_addr")

    # 4-word calculatePendingRewards tuple decoder.
    raw_tuple = b"".join(_word_uint(x) for x in (10, 20, 30, 40))
    assert scanner.decode_pending_rewards_tuple(raw_tuple, "calc") == (10, 20, 30, 40)
    with pytest.raises(scanner.MalformedResponse):
        scanner.decode_pending_rewards_tuple(raw_tuple[:96], "short")

    # Exact pure-integer breakeven formula: (proto * 100) // (10_000 * gas_cost).
    proto = 500_000_000_000_000_000
    assert scanner.compute_breakeven_base_fee_wei(proto, 154_142) == (proto * 100) // (
        10_000 * 154_142
    )


def test_full_scan_classifies_ranks_rationally_and_skips_zero_bal_distributor_shares(
    tmp_path: Path,
) -> None:
    mock = _MockSaturnMainnetRpc(nodes=_build_rich_mock_nodes())
    ledger = tmp_path / "ledger.sqlite"
    clk = _FakeClock()
    report = scanner.scan_saturn_inflows(
        ledger_path=ledger,
        rpc_url="https://ethereum-rpc.publicnode.com/secret-token-path",
        node_page_size=3,
        batch_size=4,
        http_post=mock,
        clock=clk,
        sleep_ms=clk.sleep,
    )

    assert scanner.verify_saturn_inflow_scan_report(report)
    assert report["schema"] == scanner.SCAN_SCHEMA
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False

    prov = report["provenance"]
    assert prov["chain_id"] == 1
    assert prov["rpc_url_redacted"] == "https://ethereum-rpc.publicnode.com/<redacted>"
    assert prov["node_manager_address"] == NODE_MANAGER_ADDR
    assert prov["megapool_factory_address"] == MEGAPOOL_FACTORY_ADDR
    assert prov["node_distributor_factory_address"] == NODE_DIST_FACTORY_ADDR
    assert prov["deposit_pool_address"] == DEPOSIT_POOL_ADDR
    assert prov["block_number"] == CONFIRMED_BLOCK
    assert prov["block_hash"] == BLOCK_HASH_CONFIRMED
    assert prov["base_fee_per_gas_wei"] == str(BASE_FEE_WEI)
    assert prov["scan_mode"] == "all"
    assert prov["skip_node_distributors"] is False
    assert prov["megapool_gas_cost"] == 154_142
    assert prov["node_distributor_gas_cost"] == 170_405
    assert prov["rpc_cost_usd_micros"] == 0
    assert prov["requests_used"] == len(mock.calls) == prov["evidence_count"]

    ps = report["protocol_state"]
    assert ps["total_nodes_onchain"] == 10
    assert ps["nodes_scanned"] == 10
    assert ps["reth_total_collateral_wei"] == str(15 * ETH)
    assert ps["reth_exchange_rate_wad"] == str(EXCHANGE_RATE_WAD)

    s = report["summary"]
    assert s["megapools_deployed"] == 9
    assert s["megapools_active_validators_total"] == 185 + 2 + 12 + 4 + 1 + 3 + 1 + 0 + 120
    assert s["megapools_with_balance"] == 8
    assert s["megapools_refund_only"] == 1
    assert s["megapools_distributable"] == 3
    assert s["megapool_distributable_eth_wei"] == str(
        800_000_000_000_000_000 + 1_000_000_000_000_000 + 400_000_000_000_000_000
    )
    assert s["megapool_protocol_share_eth_wei"] == str(
        500_000_000_000_000_000 + 800_000_000_000_000 + 300_000_000_000_000_000
    )
    assert s["megapools_exit_locked"] == 2
    assert s["megapool_exit_locked_distributable_eth_wei"] == str(
        8_000_000_000_000_000_000 + 2_500_000_000_000_000_000
    )
    assert s["megapool_exit_locked_protocol_share_eth_wei"] == str(
        6_000_000_000_000_000_000 + 2_000_000_000_000_000_000
    )
    assert s["megapool_refund_balance_eth_wei"] == str(
        700_000_000_000_000_000 + 2 * ETH + 500_000_000_000_000_000
    )
    assert s["node_distributors_initialised"] == 3
    assert s["node_distributors_with_balance"] == 2
    assert s["node_distributors_distributable"] == 1
    assert s["node_distributor_distributable_eth_wei"] == str(400_000_000_000_000_000)
    assert s["node_distributor_protocol_share_eth_wei"] == str(310_000_000_000_000_000)
    assert s["total_distributable_candidates"] == 4
    assert s["total_protocol_share_eth_wei"] == str(
        500_000_000_000_000_000
        + 800_000_000_000_000
        + 300_000_000_000_000_000
        + 310_000_000_000_000_000
    )
    # 3 of 4 candidates exceed 0.1 gwei breakeven; Node 2 MP (0.0008 ETH -> 0.0519 gwei) is below!
    assert s["candidates_exceeding_100bps_breakeven"] == 3

    # Rational ranking: Node 1 MP (0.50/154k) > Node 3 MP (0.30/154k) > Node 2 Dist (0.31/170k)
    # > Node 2 MP (0.0008/154k)! Notice Node 3 MP beats Node 2 Dist despite LOWER raw ETH share!
    # Exit-locked Megapools (0x2009, 0x200a) MUST NOT appear in candidates!
    cands = report["candidates"]
    assert [c["address"] for c in cands] == [
        _addr(0x2001),
        _addr(0x2003),
        _addr(0x3002),
        _addr(0x2002),
    ]
    assert [c["source_kind"] for c in cands] == [
        "megapool",
        "megapool",
        "node_distributor",
        "megapool",
    ]
    assert all(c["allowlisted"] is True for c in cands)
    assert all(c["exiting_validator_count"] == 0 for c in cands)
    assert cands[2]["gas_cost"] == 170_405
    assert cands[2]["refund_value_wei"] == "0"
    assert cands[2]["active_validator_count"] == 0
    assert cands[2]["debt_wei"] == "0"

    # Exit-locked watchlist sorted descending by protocol_share_eth_wei, then ascending address.
    locked = report["exit_locked_megapools"]
    assert [x["address"] for x in locked] == [_addr(0x200A), _addr(0x2009)]
    assert [x["exiting_validator_count"] for x in locked] == [50, 8]
    assert [x["active_validator_count"] for x in locked] == [120, 0]
    assert all(x["source_kind"] == "megapool" for x in locked)
    assert all(x["lock_reason"] == "pending_validator_exit" for x in locked)
    assert all(x["gas_cost"] == 154_142 for x in locked)

    # Zero-balance NodeDistributor (_addr(0x3001)) must NEVER query getUserShare/getNodeShare!
    assert _addr(0x3001) not in mock.dist_share_queries
    assert _addr(0x3002) in mock.dist_share_queries
    assert _addr(0x3005) in mock.dist_share_queries

    # Markdown renders cleanly without floats and includes BOTH callable & exit-locked sections.
    md = scanner.render_saturn_inflow_scan_markdown(report)
    assert "Rocket Pool Saturn-1 Megapool & NodeDistributor" in md
    assert "Immediately Callable Candidates" in md
    assert "Pending Validator Exit-Locked Unlock Watchlist" in md
    assert _addr(0x2001) in md
    assert _addr(0x3002) in md
    assert _addr(0x200A) in md
    assert _addr(0x2009) in md
    assert "pending_validator_exit" in md


def test_all_megapools_exit_locked_zero_callable_candidates_and_tiebreak_sort(
    tmp_path: Path,
) -> None:
    """Mirror live Mainnet block 26,744,427: 0 immediately callable, all reward-bearing MPs
    locked by Pending validator exit, verifying exact tie-break (desc share, asc address)."""
    nodes = [
        _MockNode(
            node_address=_addr(0x9002),
            megapool=_MockMegapool(
                address=_addr(0xA002),
                eth_balance_wei=3 * ETH,
                pending_rewards_wei=3 * ETH,
                node_rewards_wei=1 * ETH,
                reth_rewards_wei=2 * ETH,
                active_validator_count=10,
                exiting_validator_count=10,
            ),
        ),
        _MockNode(
            node_address=_addr(0x9001),
            megapool=_MockMegapool(
                address=_addr(0xA001),
                eth_balance_wei=3 * ETH,
                pending_rewards_wei=3 * ETH,
                node_rewards_wei=1 * ETH,
                reth_rewards_wei=2 * ETH,  # Equal share to 0xA002 -> lower address wins tie-break!
                active_validator_count=0,
                exiting_validator_count=1,
            ),
        ),
    ]
    clk = _FakeClock()
    report = scanner.scan_saturn_inflows(
        ledger_path=tmp_path / "l_all_locked.sqlite",
        http_post=_MockSaturnMainnetRpc(nodes=nodes),
        clock=clk,
        sleep_ms=clk.sleep,
    )
    assert scanner.verify_saturn_inflow_scan_report(report)
    assert report["candidates"] == []
    assert report["summary"]["megapools_distributable"] == 0
    assert report["summary"]["total_distributable_candidates"] == 0
    assert report["summary"]["total_protocol_share_eth_wei"] == "0"
    assert report["summary"]["megapools_exit_locked"] == 2
    assert report["summary"]["megapool_exit_locked_protocol_share_eth_wei"] == str(4 * ETH)
    assert [x["address"] for x in report["exit_locked_megapools"]] == [_addr(0xA001), _addr(0xA002)]
    md = scanner.render_saturn_inflow_scan_markdown(report)
    assert "_None immediately callable at pinned block._" in md
    assert _addr(0xA001) in md
    assert _addr(0xA002) in md


def test_gas_cost_override_changes_rational_ranking_and_breakeven(tmp_path: Path) -> None:
    """Overriding --node-distributor-gas-cost to 55_000 flips Node 2 Dist ahead of Node 3 MP."""
    mock = _MockSaturnMainnetRpc(nodes=_build_rich_mock_nodes())
    clk = _FakeClock()
    report = scanner.scan_saturn_inflows(
        ledger_path=tmp_path / "ledger.sqlite",
        megapool_gas_cost=154_142,
        node_distributor_gas_cost=55_000,
        http_post=mock,
        clock=clk,
        sleep_ms=clk.sleep,
    )
    assert scanner.verify_saturn_inflow_scan_report(report)
    assert report["provenance"]["node_distributor_gas_cost"] == 55_000
    # 0.31 / 55_000 > 0.50 / 154_142 > 0.30 / 154_142 > 0.0008 / 154_142!
    assert [c["address"] for c in report["candidates"]] == [
        _addr(0x3002),
        _addr(0x2001),
        _addr(0x2003),
        _addr(0x2002),
    ]
    assert report["candidates"][0]["gas_cost"] == 55_000


def test_scan_modes_latest_strided_skip_distributors_and_zero_nodes(tmp_path: Path) -> None:
    nodes = [
        _MockNode(
            node_address=_addr(0x5000 + i),
            megapool=_MockMegapool(
                address=_addr(0x6000 + i),
                eth_balance_wei=(i + 1) * 10**16,
                pending_rewards_wei=(i + 1) * 10**16,
                reth_rewards_wei=(i + 1) * 10**16,
                active_validator_count=1,
            ),
            distributor=_MockDistributor(
                address=_addr(0x7000 + i),
                eth_balance_wei=(i + 1) * 10**16,
                user_share_wei=(i + 1) * 10**16,
                node_share_wei=0,
            ),
        )
        for i in range(10)
    ]

    # 1. latest mode with max_nodes=3 scans indices [7, 8, 9] cleanly.
    mock_latest = _MockSaturnMainnetRpc(nodes=nodes)
    clk = _FakeClock()
    rep_latest = scanner.scan_saturn_inflows(
        ledger_path=tmp_path / "l_latest.sqlite",
        scan_mode="latest",
        max_nodes=3,
        node_page_size=2,
        http_post=mock_latest,
        clock=clk,
        sleep_ms=clk.sleep,
    )
    assert scanner.verify_saturn_inflow_scan_report(rep_latest)
    assert mock_latest.node_page_queries == [(7, 2), (9, 1)]
    assert rep_latest["protocol_state"]["nodes_scanned"] == 3
    assert {c["node_address"] for c in rep_latest["candidates"]} == {
        _addr(0x5007),
        _addr(0x5008),
        _addr(0x5009),
    }

    # 2. strided mode with max_nodes=4 across 10 nodes spans all pages cleanly.
    mock_strided = _MockSaturnMainnetRpc(nodes=nodes)
    rep_strided = scanner.scan_saturn_inflows(
        ledger_path=tmp_path / "l_strided.sqlite",
        scan_mode="strided",
        max_nodes=4,
        node_page_size=4,
        http_post=mock_strided,
        clock=clk,
        sleep_ms=clk.sleep,
    )
    assert scanner.verify_saturn_inflow_scan_report(rep_strided)
    assert mock_strided.node_page_queries == [(0, 4), (4, 4), (8, 2)]
    assert rep_strided["protocol_state"]["nodes_scanned"] == 4
    # Strided indices: (i * 10) // 4 for i in 0..3 -> 0, 2, 5, 7.
    assert {c["node_address"] for c in rep_strided["candidates"]} == {
        _addr(0x5000),
        _addr(0x5002),
        _addr(0x5005),
        _addr(0x5007),
    }

    # 3. --skip-node-distributors never queries distributor selectors or balances/shares.
    mock_skip = _MockSaturnMainnetRpc(nodes=nodes)
    rep_skip = scanner.scan_saturn_inflows(
        ledger_path=tmp_path / "l_skip.sqlite",
        skip_node_distributors=True,
        http_post=mock_skip,
        clock=clk,
        sleep_ms=clk.sleep,
    )
    assert scanner.verify_saturn_inflow_scan_report(rep_skip)
    assert rep_skip["provenance"]["skip_node_distributors"] is True
    assert rep_skip["summary"]["node_distributors_initialised"] == 0
    assert rep_skip["summary"]["node_distributors_distributable"] == 0
    assert scanner.SEL_GET_FEE_DISTRIBUTOR_INITIALISED not in mock_skip.phase3_selectors_seen
    assert scanner.SEL_GET_PROXY_ADDRESS not in mock_skip.phase3_selectors_seen
    assert mock_skip.dist_share_queries == []

    # 4. Zero nodes on-chain completes cleanly.
    mock_empty = _MockSaturnMainnetRpc(nodes=[])
    rep_empty = scanner.scan_saturn_inflows(
        ledger_path=tmp_path / "l_empty.sqlite",
        http_post=mock_empty,
        clock=clk,
        sleep_ms=clk.sleep,
    )
    assert scanner.verify_saturn_inflow_scan_report(rep_empty)
    assert rep_empty["protocol_state"]["total_nodes_onchain"] == 0
    assert rep_empty["protocol_state"]["nodes_scanned"] == 0
    assert rep_empty["summary"]["total_distributable_candidates"] == 0
    assert rep_empty["candidates"] == []


def test_fail_closed_reorg_429_chain_id_and_conservation_violations(tmp_path: Path) -> None:
    clk = _FakeClock()
    # 1. Reorg during multi-phase scan -> ReorgDetected.
    mock_reorg = _MockSaturnMainnetRpc(nodes=_build_rich_mock_nodes(), reorg_on_final_check=True)
    with pytest.raises(scanner.ScanFault) as exc_reorg:
        scanner.scan_saturn_inflows(
            ledger_path=tmp_path / "l_reorg.sqlite",
            http_post=mock_reorg,
            clock=clk,
            sleep_ms=clk.sleep,
        )
    assert exc_reorg.value.stage == "reorg_check"
    assert exc_reorg.value.error_type == "ReorgDetected"

    # 2. HTTP 429 single-shot stop (0 retries, reserved on original ledger).
    ledger_429 = tmp_path / "l_429.sqlite"
    mock_429 = _MockSaturnMainnetRpc(nodes=_build_rich_mock_nodes(), rate_limit_on_call=2)
    with pytest.raises(scanner.ScanFault) as exc_429:
        scanner.scan_saturn_inflows(
            ledger_path=ledger_429,
            http_post=mock_429,
            clock=clk,
            sleep_ms=clk.sleep,
        )
    assert exc_429.value.error_type == "RateLimited"
    assert len(mock_429.calls) == 2
    with RpcBudget(
        ledger_429, (BudgetPolicy(scanner.SOURCE_ALIAS, 120, 100),), read_only=True
    ) as b:
        assert b.counts()[scanner.SOURCE_ALIAS] == 2

    # 3. Wrong chain_id -> ChainIdMismatch.
    mock_chain = _MockSaturnMainnetRpc(nodes=[], chain_id=8453)
    with pytest.raises(scanner.ScanFault) as exc_chain:
        scanner.scan_saturn_inflows(
            ledger_path=tmp_path / "l_chain.sqlite",
            http_post=mock_chain,
            clock=clk,
            sleep_ms=clk.sleep,
        )
    assert exc_chain.value.error_type == "ChainIdMismatch"

    # 4. Megapool calculatePendingRewards sum != getPendingRewards -> MalformedResponse.
    bad_mp_nodes = [
        _MockNode(
            node_address=_addr(0x11),
            megapool=_MockMegapool(
                address=_addr(0x21),
                eth_balance_wei=ETH,
                pending_rewards_wei=500,
                node_rewards_wei=100,
                voter_rewards_wei=100,
                pdao_rewards_wei=100,
                reth_rewards_wei=199,  # sum 499 != 500
            ),
        )
    ]
    with pytest.raises(scanner.ScanFault) as exc_mp:
        scanner.scan_saturn_inflows(
            ledger_path=tmp_path / "l_bad_mp.sqlite",
            http_post=_MockSaturnMainnetRpc(nodes=bad_mp_nodes),
            clock=clk,
            sleep_ms=clk.sleep,
        )
    assert exc_mp.value.stage == "megapool_state"
    assert exc_mp.value.error_type == "MalformedResponse"

    # 5. NodeDistributor node_share + user_share != eth_balance_wei -> MalformedResponse.
    bad_nd_nodes = [
        _MockNode(
            node_address=_addr(0x12),
            distributor=_MockDistributor(
                address=_addr(0x32),
                eth_balance_wei=1000,
                user_share_wei=600,
                node_share_wei=399,  # 999 != 1000
            ),
        )
    ]
    with pytest.raises(scanner.ScanFault) as exc_nd:
        scanner.scan_saturn_inflows(
            ledger_path=tmp_path / "l_bad_nd.sqlite",
            http_post=_MockSaturnMainnetRpc(nodes=bad_nd_nodes),
            clock=clk,
            sleep_ms=clk.sleep,
        )
    assert exc_nd.value.stage == "distributor_shares"
    assert exc_nd.value.error_type == "MalformedResponse"

    # 6. Malformed non-32B output on getUserShare -> MalformedResponse.
    bad_nd_bytes = [
        _MockNode(
            node_address=_addr(0x13),
            distributor=_MockDistributor(
                address=_addr(0x33),
                eth_balance_wei=1000,
                user_share_wei=600,
                node_share_wei=400,
                malformed_user_bytes=b"\x00" * 16,
            ),
        )
    ]
    with pytest.raises(scanner.ScanFault) as exc_nd_len:
        scanner.scan_saturn_inflows(
            ledger_path=tmp_path / "l_bad_nd_len.sqlite",
            http_post=_MockSaturnMainnetRpc(nodes=bad_nd_bytes),
            clock=clk,
            sleep_ms=clk.sleep,
        )
    assert exc_nd_len.value.stage == "distributor_shares"
    assert exc_nd_len.value.error_type == "MalformedResponse"

    # 7. Colliding RocketStorage addresses -> MalformedResponse.
    mock_collide = _MockSaturnMainnetRpc(
        nodes=[],
        megapool_factory_addr=NODE_MANAGER_ADDR,
    )
    with pytest.raises(scanner.ScanFault) as exc_col:
        scanner.scan_saturn_inflows(
            ledger_path=tmp_path / "l_col.sqlite",
            http_post=mock_collide,
            clock=clk,
            sleep_ms=clk.sleep,
        )
    assert exc_col.value.stage == "resolve_contracts"
    assert exc_col.value.error_type == "MalformedResponse"


def test_preflight_and_per_phase_budget_refusal_never_exceeds_ledger(tmp_path: Path) -> None:
    clk = _FakeClock()
    # 1. Preflight refusal BEFORE any network I/O.
    mock_zero = _MockSaturnMainnetRpc(nodes=_build_rich_mock_nodes())
    with pytest.raises(scanner.ScanFault) as exc_pre:
        scanner.scan_saturn_inflows(
            ledger_path=tmp_path / "l_pre.sqlite",
            max_requests=4,
            http_post=mock_zero,
            clock=clk,
            sleep_ms=clk.sleep,
        )
    assert exc_pre.value.stage == "preflight"
    assert exc_pre.value.error_type == "BudgetRefused"
    assert len(mock_zero.calls) == 0

    # 2. Per-phase refusal: enough for Phase 0(3)+1(2)+2(1)+reorg(1)=7, NOT enough for Phase 3(8)!
    mock_mid = _MockSaturnMainnetRpc(nodes=_build_rich_mock_nodes())
    with pytest.raises(scanner.ScanFault) as exc_mid:
        scanner.scan_saturn_inflows(
            ledger_path=tmp_path / "l_mid.sqlite",
            max_requests=8,
            batch_size=1,
            node_page_size=10,
            http_post=mock_mid,
            clock=clk,
            sleep_ms=clk.sleep,
        )
    assert exc_mid.value.error_type == "BudgetRefused"
    assert len(mock_mid.calls) <= 8


def test_cli_writes_exclusive_json_and_md_and_refuses_overwrite_or_symlink(tmp_path: Path) -> None:
    clk = _FakeClock()
    mock = _MockSaturnMainnetRpc(nodes=_build_rich_mock_nodes())
    ledger = tmp_path / "cli_ledger.sqlite"
    out_json = tmp_path / "saturn_scan.json"
    out_md = tmp_path / "saturn_scan.md"

    rc = scanner.main(
        [
            "--ledger-path",
            str(ledger),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
            "--max-requests",
            "50",
            "--min-interval-ms",
            "0",
        ],
        http_post=mock,
        clock=clk,
        sleep_ms=clk.sleep,
    )
    assert rc == 0
    payload = json.loads(out_json.read_bytes())
    assert scanner.verify_saturn_inflow_scan_report(payload)
    assert out_md.exists() and "Saturn-1 Megapool" in out_md.read_text(encoding="utf-8")

    # Refuses overwrite of existing output JSON without touching RPC.
    mock2 = _MockSaturnMainnetRpc(nodes=_build_rich_mock_nodes())
    rc_overwrite = scanner.main(
        [
            "--ledger-path",
            str(ledger),
            "--output-json",
            str(out_json),
        ],
        http_post=mock2,
        clock=clk,
        sleep_ms=clk.sleep,
    )
    assert rc_overwrite == 2
    assert len(mock2.calls) == 0

    # Refuses symlink output path.
    sym_out = tmp_path / "sym_out.json"
    sym_out.symlink_to(tmp_path / "nonexistent_target.json")
    rc_sym = scanner.main(
        [
            "--ledger-path",
            str(ledger),
            "--output-json",
            str(sym_out),
        ],
        http_post=mock2,
        clock=clk,
        sleep_ms=clk.sleep,
    )
    assert rc_sym == 2


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_direct_gate",
        "float_value",
        "nonzero_rpc_cost",
        "zero_megapool_factory",
        "colliding_registry_addrs",
        "bad_evidence_digest",
        "nodes_scanned_gt_total",
        "bad_total_candidates",
        "bad_total_protocol_share",
        "bad_breakeven_count",
        "bad_candidate_breakeven",
        "bad_candidate_gas_cost",
        "bad_candidate_sort_order",
        "candidate_not_allowlisted",
        "nd_nonzero_refund",
        "nd_nonzero_validators",
        "skip_nd_with_nd_count",
        "refund_balance_too_low",
        "candidate_nonzero_exiting",
        "exit_locked_count_mismatch",
        "exit_locked_zero_exiting",
        "exit_locked_bad_reason",
        "exit_locked_bad_source_kind",
        "exit_locked_bad_sort_order",
        "exit_locked_bad_proto_sum",
        "exit_locked_bad_dist_sum",
        "exit_locked_bad_gas_cost",
        "exit_locked_bad_breakeven",
        "exit_locked_addr_collides_with_candidate",
    ],
)
def test_verifier_rejects_all_tamper_mutations(tmp_path: Path, tamper_case: str) -> None:
    clk = _FakeClock()
    mock = _MockSaturnMainnetRpc(nodes=_build_rich_mock_nodes())
    valid = scanner.scan_saturn_inflows(
        ledger_path=tmp_path / f"l_{tamper_case}.sqlite",
        http_post=mock,
        clock=clk,
        sleep_ms=clk.sleep,
    )
    assert scanner.verify_saturn_inflow_scan_report(valid)

    mutated = copy.deepcopy(valid)
    if tamper_case == "bad_sha256":
        mutated["report_sha256"] = "0" * 64
        assert not scanner.verify_saturn_inflow_scan_report(mutated)
        return

    body = {k: v for k, v in mutated.items() if k != "report_sha256"}
    if tamper_case == "bad_schema":
        body["schema"] = "oasis.reth-saturn-inflow-scan.v99"
    elif tamper_case == "unlock_execution_eligible":
        body["execution_eligible"] = True
    elif tamper_case == "unlock_release_permitted":
        body["release_permitted"] = True
    elif tamper_case == "unlock_direct_gate":
        body["counts_toward_direct_5bps_gate"] = True
    elif tamper_case == "float_value":
        body["provenance"]["requests_used"] = 12.5
        mutated = {**body, "report_sha256": sha256_hex(b"float")}
        assert not scanner.verify_saturn_inflow_scan_report(mutated)
        return
    elif tamper_case == "nonzero_rpc_cost":
        body["provenance"]["rpc_cost_usd_micros"] = 1
    elif tamper_case == "zero_megapool_factory":
        body["provenance"]["megapool_factory_address"] = scanner.ZERO_ADDRESS
    elif tamper_case == "colliding_registry_addrs":
        body["provenance"]["deposit_pool_address"] = body["provenance"]["node_manager_address"]
    elif tamper_case == "bad_evidence_digest":
        body["provenance"]["evidence_digest_sha256"] = "f" * 64
    elif tamper_case == "nodes_scanned_gt_total":
        body["protocol_state"]["nodes_scanned"] = body["protocol_state"]["total_nodes_onchain"] + 1
    elif tamper_case == "bad_total_candidates":
        body["summary"]["total_distributable_candidates"] += 1
    elif tamper_case == "bad_total_protocol_share":
        body["summary"]["total_protocol_share_eth_wei"] = "1"
    elif tamper_case == "bad_breakeven_count":
        body["summary"]["candidates_exceeding_100bps_breakeven"] = 4
    elif tamper_case == "bad_candidate_breakeven":
        body["candidates"][0]["breakeven_base_fee_wei"] = "1"
    elif tamper_case == "bad_candidate_gas_cost":
        body["candidates"][0]["gas_cost"] = 55_000
    elif tamper_case == "bad_candidate_sort_order":
        body["candidates"][0], body["candidates"][1] = (
            body["candidates"][1],
            body["candidates"][0],
        )
    elif tamper_case == "candidate_not_allowlisted":
        body["candidates"][0]["allowlisted"] = False
    elif tamper_case == "nd_nonzero_refund":
        body["candidates"][2]["refund_value_wei"] = "1"
    elif tamper_case == "nd_nonzero_validators":
        body["candidates"][2]["active_validator_count"] = 1
    elif tamper_case == "skip_nd_with_nd_count":
        body["provenance"]["skip_node_distributors"] = True
    elif tamper_case == "refund_balance_too_low":
        body["summary"]["megapool_refund_balance_eth_wei"] = "0"
    elif tamper_case == "candidate_nonzero_exiting":
        body["candidates"][0]["exiting_validator_count"] = 1
    elif tamper_case == "exit_locked_count_mismatch":
        body["summary"]["megapools_exit_locked"] = 1
    elif tamper_case == "exit_locked_zero_exiting":
        body["exit_locked_megapools"][0]["exiting_validator_count"] = 0
    elif tamper_case == "exit_locked_bad_reason":
        body["exit_locked_megapools"][0]["lock_reason"] = "other_reason"
    elif tamper_case == "exit_locked_bad_source_kind":
        body["exit_locked_megapools"][0]["source_kind"] = "node_distributor"
    elif tamper_case == "exit_locked_bad_sort_order":
        body["exit_locked_megapools"][0], body["exit_locked_megapools"][1] = (
            body["exit_locked_megapools"][1],
            body["exit_locked_megapools"][0],
        )
    elif tamper_case == "exit_locked_bad_proto_sum":
        body["summary"]["megapool_exit_locked_protocol_share_eth_wei"] = "1"
    elif tamper_case == "exit_locked_bad_dist_sum":
        body["summary"]["megapool_exit_locked_distributable_eth_wei"] = str(
            int(body["summary"]["megapool_exit_locked_distributable_eth_wei"], 10) + 1
        )
    elif tamper_case == "exit_locked_bad_gas_cost":
        body["exit_locked_megapools"][0]["gas_cost"] = 55_000
    elif tamper_case == "exit_locked_bad_breakeven":
        body["exit_locked_megapools"][0]["breakeven_base_fee_wei"] = "1"
    elif tamper_case == "exit_locked_addr_collides_with_candidate":
        body["exit_locked_megapools"][0]["address"] = body["candidates"][0]["address"]

    resealed = scanner.seal_scan_report(body)
    assert not scanner.verify_saturn_inflow_scan_report(resealed)
