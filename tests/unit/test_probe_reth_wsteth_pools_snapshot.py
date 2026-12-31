"""Deterministic unit & integration tests for Wave 51 ``wstETH`` multi-tick pool snapshot probe."""

import copy
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode

from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_depth_quote import (
    calculate_univ4_swap_fee,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_tick_bitmap import (
    UNIV4_GET_TICK_BITMAP_SELECTOR,
    compute_tick_word_and_bit,
)
from oasis_agent.fastpath.cl_tick_probe import (
    UNIV4_GET_TICK_LIQUIDITY_SELECTOR,
    UNIV4_STATE_VIEW,
    compute_ekubo_tick_info_slot,
    encode_ekubo_tick_info_word,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_VENUE,
    EKUBO_SLOAD_SELECTOR,
    ekubo_to_fixed_x128,
    encode_ekubo_pool_state_word,
)
from oasis_agent.fastpath.reth_dual_deep_whale import (
    CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT,
    WSTETH_POOLS_SNAPSHOT_SCHEMA,
    analyze_dual_deep_whale_splits,
    parse_wsteth_pools_snapshot,
    verify_dual_deep_whale_report,
)
from oasis_agent.fastpath.reth_split_backtest import PROBE_SCHEMA, compute_probe_report_sha256
from oasis_agent.fastpath.reth_wsteth_quoter import (
    EKUBO_ETH_WSTETH_POOL_ID,
    EKUBO_ETH_WSTETH_TICK_SPACING,
    EKUBO_ETH_WSTETH_VENUE,
    UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
    UNIV4_WSTETH_RETH_PRIMARY_VENUE,
    UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
    UNIV4_WSTETH_RETH_SECONDARY_VENUE,
    select_best_wsteth_two_hop_quote,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import analyze_reth_dual_deep_whale as whale_cli
from scripts import probe_reth_wsteth_pools_snapshot as probe

WAD = 10**18
GWEI = 10**9
PINNED_BLOCK = 26_747_144
PINNED_BLOCK_HASH = "0x" + "ab" * 32
PINNED_PARENT_HASH = "0x" + "cd" * 32
PINNED_TIMESTAMP = 1_798_700_000
PINNED_BASE_FEE = 200_000_000  # 0.2 gwei
EXCHANGE_RATE_WAD = 1_178_845_000_000_000_000
EKUBO_DIRECT_POOL_ID = "0x964a1828ae0e55c939c302b3647a65d77f93f950f14723c0ddbc9e7479758116"


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            _assert_no_floats(k)
            _assert_no_floats(v)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


def _encode_u256(value: int) -> bytes:
    return value.to_bytes(32, "big")


def _encode_v4_slot0(sqrt_price_x96: int, tick: int, protocol_fee: int, lp_fee: int) -> bytes:
    return (
        sqrt_price_x96.to_bytes(32, "big")
        + tick.to_bytes(32, "big", signed=True)
        + protocol_fee.to_bytes(32, "big")
        + lp_fee.to_bytes(32, "big")
    )


def _encode_v4_tick_liq(liquidity_gross: int, liquidity_net: int) -> bytes:
    return liquidity_gross.to_bytes(32, "big") + liquidity_net.to_bytes(32, "big", signed=True)


def _encode_aggregate3_return(items: Sequence[tuple[bool, bytes]]) -> str:
    return "0x" + abi_encode(["(bool,bytes)[]"], [list(items)]).hex()


def _build_bitmap_words(ticks: Sequence[int], tick_spacing: int) -> dict[int, int]:
    words: dict[int, int] = {}
    for t_val in ticks:
        word_pos, bit_pos = compute_tick_word_and_bit(t_val, tick_spacing)
        words[word_pos] = words.get(word_pos, 0) | (1 << bit_pos)
    return words


def _make_tick_clock(start_ms: int = 1_700_000_000_000, step_ms: int = 250) -> Callable[[], int]:
    current = start_ms

    def _clock() -> int:
        nonlocal current
        val = current
        current += step_ms
        return val

    return _clock


class _MockMainnetRpc:
    """Faithful 4-call Mainnet JSON-RPC simulator decoding real Multicall3.aggregate3 calls."""

    def __init__(
        self,
        *,
        chain_id: int = 1,
        block_number: int = PINNED_BLOCK,
        block_hash: str = PINNED_BLOCK_HASH,
        parent_hash: str = PINNED_PARENT_HASH,
        timestamp: int = PINNED_TIMESTAMP,
        base_fee_wei: int = PINNED_BASE_FEE,
        exchange_rate_wad: int = EXCHANGE_RATE_WAD,
        ekubo_tick: int = -216_750,
        ekubo_liquidity: int = 250_000 * WAD,
        ekubo_tick_map: Mapping[int, tuple[int, int]] | None = None,
        primary_tick: int = 654,
        primary_liquidity: int = 120_000 * WAD,
        primary_protocol_fee: int = 102_425,
        primary_tick_map: Mapping[int, tuple[int, int]] | None = None,
        primary_extra_bitmap_ticks: Sequence[int] = (),
        primary_uninitialized: bool = False,
        secondary_tick: int = 658,
        secondary_liquidity: int = 8_000 * WAD,
        secondary_protocol_fee: int = 1_638_800,
        secondary_tick_map: Mapping[int, tuple[int, int]] | None = None,
        secondary_extra_bitmap_ticks: Sequence[int] = (),
        secondary_uninitialized: bool = False,
        ekubo_uninitialized: bool = False,
        parent_hash_by_pass: Mapping[int, str] | None = None,
        block_number_by_pass: Mapping[int, int] | None = None,
        fail_call_index: int | None = None,
        fail_status: int = 429,
        fail_body: bytes = b"rate limited",
    ) -> None:
        self.chain_id = chain_id
        self.block_number = block_number
        self.block_hash = block_hash
        self.parent_hash = parent_hash
        self.timestamp = timestamp
        self.base_fee_wei = base_fee_wei
        self.exchange_rate_wad = exchange_rate_wad

        self.ekubo_tick = ekubo_tick
        self.ekubo_raw_sqrt = _encode_ekubo_raw_mid(ekubo_tick)
        self.ekubo_liquidity = ekubo_liquidity
        self.ekubo_uninitialized = ekubo_uninitialized

        ek_lower = (ekubo_tick // EKUBO_ETH_WSTETH_TICK_SPACING) * EKUBO_ETH_WSTETH_TICK_SPACING
        if ekubo_tick_map is None:
            l1 = (ekubo_liquidity * 3) // 2
            l2 = ekubo_liquidity * 2
            l3 = ekubo_liquidity
            l4 = ekubo_liquidity // 2
            self.ekubo_tick_map: dict[int, tuple[int, int]] = {
                ek_lower: (abs(ekubo_liquidity - l1) + WAD, ekubo_liquidity - l1),
                ek_lower - 100: (abs(l1 - l2) + WAD, l1 - l2),
                ek_lower - 400: (abs(l2 - l3) + WAD, l2 - l3),
                ek_lower - 800: (abs(l3 - l4) + WAD, l3 - l4),
                ek_lower - 1_400: (l4, l4),
            }
        else:
            self.ekubo_tick_map = dict(ekubo_tick_map)

        self.primary_tick = primary_tick
        self.primary_sqrt = (
            sqrt_price_at_tick(primary_tick) + sqrt_price_at_tick(primary_tick + 1)
        ) // 2
        self.primary_liquidity = primary_liquidity
        self.primary_protocol_fee = primary_protocol_fee
        self.primary_uninitialized = primary_uninitialized
        if primary_tick_map is None:
            p_l1 = (primary_liquidity * 4) // 5
            p_l2 = (primary_liquidity * 3) // 5
            p_l3 = (primary_liquidity * 2) // 5
            p_l4 = primary_liquidity // 5
            # Include a tick ABOVE primary_tick (660) in the same word to verify downward masking,
            # plus ticks across multiple bitmap words (including word 1 & negative word -1!).
            self.primary_tick_map: dict[int, tuple[int, int]] = {
                660: (10 * WAD, -10 * WAD),
                654: (primary_liquidity - p_l1 + WAD, primary_liquidity - p_l1),
                650: (p_l1 - p_l2 + WAD, p_l1 - p_l2),
                512: (p_l2 - p_l3 + WAD, p_l2 - p_l3),
                400: (p_l3 - p_l4 + WAD, p_l3 - p_l4),
                -10: (p_l4, p_l4),
            }
        else:
            self.primary_tick_map = dict(primary_tick_map)
        self.primary_bitmap = _build_bitmap_words(
            [*self.primary_tick_map.keys(), *primary_extra_bitmap_ticks],
            UNIV4_WSTETH_RETH_PRIMARY_TICK_SPACING,
        )

        self.secondary_tick = secondary_tick
        self.secondary_sqrt = (
            sqrt_price_at_tick(secondary_tick) + sqrt_price_at_tick(secondary_tick + 1)
        ) // 2
        self.secondary_liquidity = secondary_liquidity
        self.secondary_protocol_fee = secondary_protocol_fee
        self.secondary_uninitialized = secondary_uninitialized
        if secondary_tick_map is None:
            s_l1 = secondary_liquidity // 2
            self.secondary_tick_map: dict[int, tuple[int, int]] = {
                700: (5 * WAD, -5 * WAD),
                650: (secondary_liquidity - s_l1 + WAD, secondary_liquidity - s_l1),
                600: (s_l1, s_l1),
            }
        else:
            self.secondary_tick_map = dict(secondary_tick_map)
        self.secondary_bitmap = _build_bitmap_words(
            [*self.secondary_tick_map.keys(), *secondary_extra_bitmap_ticks],
            UNIV4_WSTETH_RETH_SECONDARY_TICK_SPACING,
        )

        self.parent_hash_by_pass = dict(parent_hash_by_pass or {})
        self.block_number_by_pass = dict(block_number_by_pass or {})
        self.fail_call_index = fail_call_index
        self.fail_status = fail_status
        self.fail_body = fail_body

        self.calls: list[dict[str, Any]] = []
        self.probed_v4_bitmap_words: dict[str, list[int]] = {}
        self.probed_v4_ticks: dict[str, list[int]] = {}
        self.probed_ekubo_slots: list[int] = []

        # Build Ekubo storage slot lookup table for fast exact slot matching.
        self._ekubo_slot_to_word: dict[int, bytes] = {
            int(EKUBO_ETH_WSTETH_POOL_ID, 16): (
                b"\x00" * 32
                if self.ekubo_uninitialized
                else encode_ekubo_pool_state_word(
                    self.ekubo_raw_sqrt, self.ekubo_tick, self.ekubo_liquidity
                )
            )
        }
        for t_val, (gross, net) in self.ekubo_tick_map.items():
            slot = compute_ekubo_tick_info_slot(EKUBO_ETH_WSTETH_POOL_ID, t_val)
            self._ekubo_slot_to_word[slot] = encode_ekubo_tick_info_word(gross, net)

    def _exec_subcall(
        self, target: str, calldata: bytes, *, eth_call_pass: int
    ) -> tuple[bool, bytes]:
        target_low = target.lower()
        sel = calldata[:4]
        if target_low == probe.MULTICALL3:
            if sel == probe.SEL_GET_CHAIN_ID:
                return True, _encode_u256(self.chain_id)
            if sel == probe.SEL_GET_BLOCK_NUMBER:
                blk = self.block_number_by_pass.get(eth_call_pass, self.block_number)
                return True, _encode_u256(blk)
            if sel == probe.SEL_GET_LAST_BLOCK_HASH:
                ph = self.parent_hash_by_pass.get(eth_call_pass, self.parent_hash)
                return True, bytes.fromhex(ph[2:])
            return False, b""

        if target_low == RETH_TOKEN and sel == probe.SEL_GET_EXCHANGE_RATE:
            return True, _encode_u256(self.exchange_rate_wad)

        if target_low == EKUBO_CORE and sel == EKUBO_SLOAD_SELECTOR:
            body = calldata[4:]
            if len(body) == 0 or len(body) % 32 != 0:
                return False, b""
            words: list[bytes] = []
            for offset in range(0, len(body), 32):
                slot_int = int.from_bytes(body[offset : offset + 32], "big")
                if slot_int != int(EKUBO_ETH_WSTETH_POOL_ID, 16):
                    self.probed_ekubo_slots.append(slot_int)
                words.append(self._ekubo_slot_to_word.get(slot_int, b"\x00" * 32))
            return True, b"".join(words)

        if target_low == UNIV4_STATE_VIEW:
            pid = "0x" + calldata[4:36].hex()
            if sel == probe.SEL_V4_GET_SLOT0:
                if pid == UNIV4_WSTETH_RETH_PRIMARY_POOL_ID:
                    if self.primary_uninitialized:
                        return True, _encode_v4_slot0(0, 0, 0, 0)
                    return True, _encode_v4_slot0(
                        self.primary_sqrt,
                        self.primary_tick,
                        self.primary_protocol_fee,
                        UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
                    )
                if pid == UNIV4_WSTETH_RETH_SECONDARY_POOL_ID:
                    if self.secondary_uninitialized:
                        return True, _encode_v4_slot0(0, 0, 0, 0)
                    return True, _encode_v4_slot0(
                        self.secondary_sqrt,
                        self.secondary_tick,
                        self.secondary_protocol_fee,
                        UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
                    )
                return False, b""
            if sel == probe.SEL_V4_GET_LIQUIDITY:
                if pid == UNIV4_WSTETH_RETH_PRIMARY_POOL_ID:
                    liq = 0 if self.primary_uninitialized else self.primary_liquidity
                    return True, _encode_u256(liq)
                if pid == UNIV4_WSTETH_RETH_SECONDARY_POOL_ID:
                    liq = 0 if self.secondary_uninitialized else self.secondary_liquidity
                    return True, _encode_u256(liq)
                return False, b""
            if sel == UNIV4_GET_TICK_BITMAP_SELECTOR:
                word_pos = int.from_bytes(calldata[36:68], "big", signed=True)
                self.probed_v4_bitmap_words.setdefault(pid, []).append(word_pos)
                if pid == UNIV4_WSTETH_RETH_PRIMARY_POOL_ID:
                    return True, _encode_u256(self.primary_bitmap.get(word_pos, 0))
                if pid == UNIV4_WSTETH_RETH_SECONDARY_POOL_ID:
                    return True, _encode_u256(self.secondary_bitmap.get(word_pos, 0))
                return False, b""
            if sel == UNIV4_GET_TICK_LIQUIDITY_SELECTOR:
                tick_val = int.from_bytes(calldata[36:68], "big", signed=True)
                self.probed_v4_ticks.setdefault(pid, []).append(tick_val)
                if pid == UNIV4_WSTETH_RETH_PRIMARY_POOL_ID:
                    gross, net = self.primary_tick_map.get(tick_val, (0, 0))
                    return True, _encode_v4_tick_liq(gross, net)
                if pid == UNIV4_WSTETH_RETH_SECONDARY_POOL_ID:
                    gross, net = self.secondary_tick_map.get(tick_val, (0, 0))
                    return True, _encode_v4_tick_liq(gross, net)
                return False, b""

        return False, b""

    def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
        req = json.loads(body.decode("utf-8"))
        self.calls.append({"url": url, "req": req})
        call_idx = len(self.calls)
        if self.fail_call_index == call_idx:
            return self.fail_status, self.fail_body

        method = req["method"]
        req_id = req["id"]
        params = req["params"]

        if method == "eth_getBlockByNumber":
            result: object = {
                "number": hex(self.block_number),
                "hash": self.block_hash,
                "parentHash": self.parent_hash,
                "timestamp": hex(self.timestamp),
                "baseFeePerGas": hex(self.base_fee_wei),
            }
            return 200, canonical_json({"jsonrpc": "2.0", "id": req_id, "result": result})

        if method == "eth_call":
            eth_call_pass = sum(1 for item in self.calls if item["req"]["method"] == "eth_call")
            call_obj = params[0]
            assert call_obj["to"].lower() == probe.MULTICALL3
            raw_data = bytes.fromhex(call_obj["data"][2:])
            assert raw_data[:4] == probe.SEL_AGGREGATE3
            (subcalls,) = abi_decode(["(address,bool,bytes)[]"], raw_data[4:])
            out: list[tuple[bool, bytes]] = []
            for target, allow_failure, sub_data in subcalls:
                ok, ret = self._exec_subcall(target, sub_data, eth_call_pass=eth_call_pass)
                if not ok and not allow_failure:
                    return 200, canonical_json(
                        {"jsonrpc": "2.0", "id": req_id, "error": {"code": 3, "message": "revert"}}
                    )
                out.append((ok, ret))
            return 200, canonical_json(
                {"jsonrpc": "2.0", "id": req_id, "result": _encode_aggregate3_return(out)}
            )

        raise AssertionError(f"unexpected RPC method: {method}")


def _make_cl_probe_fixture() -> dict[str, Any]:
    """Build a sealed ``oasis.reth-cl-tick-bitmap-probe.v1`` for dual-deep integration testing."""
    ek_tick = -145_500
    ek_liq = 24_000 * WAD
    raw_sqrt = _encode_ekubo_raw_mid(ek_tick)
    fixed_sqrt = ekubo_to_fixed_x128(raw_sqrt)
    active_lower = (ek_tick // 1_000) * 1_000
    l1 = (ek_liq * 3) // 4
    l2 = ek_liq // 2
    l3 = ek_liq // 4
    l4 = ek_liq // 8
    ek_deltas = [
        {"tick": active_lower - 4_000, "liquidity_net": str(l4)},
        {"tick": active_lower - 3_000, "liquidity_net": str(l3 - l4)},
        {"tick": active_lower - 2_000, "liquidity_net": str(l2 - l3)},
        {"tick": active_lower - 1_000, "liquidity_net": str(l1 - l2)},
        {"tick": active_lower, "liquidity_net": str(ek_liq - l1)},
    ]
    doc: dict[str, Any] = {
        "schema": PROBE_SCHEMA,
        "chain_id": 1,
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
        "fault": None,
        "block": {
            "block_number": PINNED_BLOCK,
            "block_hash": PINNED_BLOCK_HASH,
            "base_fee_wei": str(PINNED_BASE_FEE),
        },
        "exchange_rate_wad": str(EXCHANGE_RATE_WAD),
        "pools": [
            {
                "address": EKUBO_CORE,
                "effective_cost_wad": "1157200000000000000",
                "fee_u64": "9223372036854775",
                "fixed_sqrt_ratio_x128": str(fixed_sqrt),
                "liquidity": str(ek_liq),
                "orientation": "eth_reth",
                "pool_id": EKUBO_DIRECT_POOL_ID,
                "spot_rate_wad": "1156600000000000000",
                "sqrt_ratio_raw": str(raw_sqrt),
                "status": "ok",
                "tick": ek_tick,
                "tick_spacing": 1000,
                "usable": True,
                "venue": EKUBO_ETH_RETH_VENUE,
            }
        ],
        "tick_deltas_by_venue": {EKUBO_ETH_RETH_VENUE: ek_deltas},
    }
    doc["report_sha256"] = compute_probe_report_sha256(doc)
    return doc


# ---------------------------------------------------------------------------
# 1. Mocked 4-call Multicall3 happy path & multi-size quote verification
# ---------------------------------------------------------------------------


def test_mocked_four_call_happy_path_and_multi_size_quotes(tmp_path: Path) -> None:
    mock_rpc = _MockMainnetRpc()
    ledger = tmp_path / "rpc_budget.sqlite3"

    report = probe.probe_wsteth_pools_snapshot(
        ledger_path=ledger,
        rpc_url="https://ethereum-rpc.publicnode.com",
        block="latest",
        words_per_pool=8,
        max_ticks_per_pool=32,
        ekubo_steps=16,
        max_requests=10,
        min_interval_ms=100,
        http_post=mock_rpc,
        clock=_make_tick_clock(),
        sleep_ms=lambda _: None,
    )

    _assert_no_floats(report)
    assert report["schema"] == WSTETH_POOLS_SNAPSHOT_SCHEMA
    assert report["chain_id"] == 1
    assert report["shadow_only"] is True
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False
    assert report["block_number"] == PINNED_BLOCK
    assert report["block_hash"] == PINNED_BLOCK_HASH
    assert report["max_ticks_per_pool"] == 32

    # Exactly 4 JSON-RPC calls executed & permanently recorded on SQLite ledger.
    assert len(mock_rpc.calls) == 4
    assert [c["req"]["method"] for c in mock_rpc.calls] == [
        "eth_getBlockByNumber",
        "eth_call",
        "eth_call",
        "eth_call",
    ]
    for eth_call in mock_rpc.calls[1:]:
        assert eth_call["req"]["params"][1] == hex(PINNED_BLOCK)

    prov = report["provenance"]
    assert prov["requests_used"] == 4
    assert prov["rpc_cost_usd_micros"] == 0
    assert prov["evidence_count"] == 4
    assert len(prov["rpc_evidence"]) == 4
    assert prov["evidence_digest_sha256"] == sha256_hex(canonical_json(prov["rpc_evidence"]))
    assert prov["exchange_rate_wad"] == str(EXCHANGE_RATE_WAD)
    assert prov["base_fee_per_gas_wei"] == str(PINNED_BASE_FEE)
    assert prov["parent_hash"] == PINNED_PARENT_HASH
    assert prov["rpc_url_redacted"] == "https://ethereum-rpc.publicnode.com"

    policy = BudgetPolicy(probe.SOURCE_ALIAS, 10, 100)
    with RpcBudget(ledger, (policy,), read_only=True) as budget:
        assert budget.counts()[probe.SOURCE_ALIAS] == 4

    # Both canonical downstream parser AND full probe verifier pass 100%.
    oracle = parse_wsteth_pools_snapshot(report, verify_report_sha256=True)
    assert probe.verify_wsteth_pools_snapshot_report(report) is True

    # Real multi-tick quotes across 1 / 10 / 24 / 48 / 72 / 100 rETH via canonical oracle!
    prev_eth = 0
    for reth_units in (1, 10, 24, 48, 72, 100):
        pt = oracle.quote_exact_out(reth_units * WAD)
        assert pt is not None, f"expected valid multi-tick quote at {reth_units} rETH"
        assert pt.eth_in_wei > prev_eth
        assert pt.wsteth_intermediate_wei is not None and pt.wsteth_intermediate_wei > 0
        prev_eth = pt.eth_in_wei

    # Summary sample ladder (1 / 10 / 20 / 50 / 80 rETH) all quoted cleanly!
    summary = report["summary"]
    assert summary["ekubo_pool_usable"] is True
    assert summary["ekubo_ticks_probed"] == 16
    assert summary["ekubo_initialized_ticks_found"] == 5
    assert summary["univ4_usable_pool_count"] == 2
    assert summary["sample_ladder_quoted_count"] == 5
    assert summary["max_sample_quoted_reth_wei"] == str(80 * WAD)
    assert [row["reth_out_wei"] for row in summary["sample_quote_ladder"]] == [
        str(x * WAD) for x in (1, 10, 20, 50, 80)
    ]
    # Confirm large 80 rETH quote genuinely crosses ticks on BOTH Leg 1 Ekubo & Leg 2 UniV4!
    row_80 = summary["sample_quote_ladder"][-1]
    assert row_80["leg1_ticks_crossed"] >= 1
    assert row_80["leg2_ticks_crossed"] >= 1
    assert row_80["total_ticks_crossed"] == (
        row_80["leg1_ticks_crossed"] + row_80["leg2_ticks_crossed"]
    )

    # Deterministic zero-float Markdown rendering works.
    md = probe.render_wsteth_pools_snapshot_markdown(report)
    assert WSTETH_POOLS_SNAPSHOT_SCHEMA in md
    assert report["report_sha256"] in md
    assert EKUBO_ETH_WSTETH_VENUE in md
    assert UNIV4_WSTETH_RETH_PRIMARY_VENUE in md
    assert UNIV4_WSTETH_RETH_SECONDARY_VENUE in md
    assert "80.000000 rETH" in md


# ---------------------------------------------------------------------------
# 2. Ekubo & UniV4 tick direction, downward masking, negative ticks & sload slots
# ---------------------------------------------------------------------------


def test_ekubo_and_univ4_tick_direction_masking_and_sload_slots(tmp_path: Path) -> None:
    mock_rpc = _MockMainnetRpc()
    ledger = tmp_path / "ledger.sqlite3"

    report = probe.probe_wsteth_pools_snapshot(
        ledger_path=ledger,
        words_per_pool=4,
        max_ticks_per_pool=32,
        ekubo_steps=10,
        http_post=mock_rpc,
        clock=_make_tick_clock(),
        sleep_ms=lambda _: None,
    )

    # UniV4 Primary (tick=654, spacing=1 -> start_word=2): probes words 2, 1, 0, -1 downward!
    assert mock_rpc.probed_v4_bitmap_words[UNIV4_WSTETH_RETH_PRIMARY_POOL_ID] == [2, 1, 0, -1]
    # Tick 660 (> 654 in word 2) MUST be masked out and NEVER fetched; ticks strictly descending!
    assert mock_rpc.probed_v4_ticks[UNIV4_WSTETH_RETH_PRIMARY_POOL_ID] == [654, 650, 512, 400, -10]
    primary_ticks = report["univ4_wsteth_reth_ticks_by_pool"][UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]
    assert [t["tick"] for t in primary_ticks] == [654, 650, 512, 400, -10]
    assert all(t["initialized"] is True for t in primary_ticks)

    # UniV4 Secondary (tick=658, spacing=25 -> compressed=26, start_word=0): words 0, -1, -2, -3!
    assert mock_rpc.probed_v4_bitmap_words[UNIV4_WSTETH_RETH_SECONDARY_POOL_ID] == [0, -1, -2, -3]
    # Tick 700 (> 650 in word 0) MUST be masked out!
    assert mock_rpc.probed_v4_ticks[UNIV4_WSTETH_RETH_SECONDARY_POOL_ID] == [650, 600]
    sec_ticks = report["univ4_wsteth_reth_ticks_by_pool"][UNIV4_WSTETH_RETH_SECONDARY_POOL_ID]
    assert [t["tick"] for t in sec_ticks] == [650, 600]

    # Ekubo ETH/wstETH (tick=-216_750, spacing=100 -> active_lower=-216_800):
    # probes -216_800, -216_900, ..., -217_700 via exact CoreStorageLayout.poolTicksSlot!
    expected_ek_ticks = [-216_800 - 100 * k for k in range(10)]
    expected_ek_slots = [
        compute_ekubo_tick_info_slot(EKUBO_ETH_WSTETH_POOL_ID, t) for t in expected_ek_ticks
    ]
    assert mock_rpc.probed_ekubo_slots == expected_ek_slots
    ek_ticks = report["ekubo_eth_wsteth_ticks"]
    assert [t["tick"] for t in ek_ticks] == expected_ek_ticks
    # Contiguous uninitialized Ekubo ticks preserved with initialized=False, liquidity_net="0".
    assert ek_ticks[0]["initialized"] is True
    assert ek_ticks[1]["initialized"] is True
    assert ek_ticks[2]["initialized"] is False and ek_ticks[2]["liquidity_net"] == "0"
    assert ek_ticks[4]["initialized"] is True


def test_negative_univ4_tick_floor_division_and_ekubo_steps_exceeding_max_ticks(
    tmp_path: Path,
) -> None:
    # Secondary tick = -13 with spacing = 25 -> compressed = -1 -> active_lower = -25 -> word = -1!
    sec_liq = 40_000 * WAD
    mock_rpc = _MockMainnetRpc(
        secondary_tick=-13,
        secondary_liquidity=sec_liq,
        secondary_tick_map={
            0: (10 * WAD, -10 * WAD),  # above active_lower (-25), must NOT be fetched!
            -25: (sec_liq // 2, sec_liq // 2),
            -50: (sec_liq // 2, sec_liq // 2),
        },
    )
    ledger = tmp_path / "ledger.sqlite3"

    # Also test ekubo_steps (16) > max_ticks_per_pool (2) so primary ticks are capped at 2 while
    # report["max_ticks_per_pool"] automatically expands to 16 for parse_wsteth_pools_snapshot!
    report = probe.probe_wsteth_pools_snapshot(
        ledger_path=ledger,
        words_per_pool=2,
        max_ticks_per_pool=2,
        ekubo_steps=16,
        http_post=mock_rpc,
        clock=_make_tick_clock(),
        sleep_ms=lambda _: None,
    )

    assert probe.verify_wsteth_pools_snapshot_report(report) is True
    assert report["max_ticks_per_pool"] == 16
    assert report["provenance"]["requested_max_ticks_per_pool"] == 2
    assert mock_rpc.probed_v4_bitmap_words[UNIV4_WSTETH_RETH_SECONDARY_POOL_ID] == [-1, -2]
    assert mock_rpc.probed_v4_ticks[UNIV4_WSTETH_RETH_SECONDARY_POOL_ID] == [-25, -50]
    # Primary pool had 5 ticks in window, capped to 2 nearest!
    bm_pri = report["summary"]["univ4_bitmap_summary"][UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]
    assert bm_pri["total_initialized_ticks_in_window"] == 4  # words 2 & 1 hold 654, 650, 512, 400
    assert bm_pri["ticks_fetched"] == 2
    assert [
        t["tick"]
        for t in report["univ4_wsteth_reth_ticks_by_pool"][UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]
    ] == [654, 650]


def test_partial_sample_ladder_boundary_honestly_recorded(tmp_path: Path) -> None:
    """Shallow liquidity quotes small sizes and marks larger sizes ``multi_tick_boundary``."""
    shallow_ek_liq = 40_000 * WAD
    ek_lower = (-216_750 // EKUBO_ETH_WSTETH_TICK_SPACING) * EKUBO_ETH_WSTETH_TICK_SPACING
    mock_rpc = _MockMainnetRpc(
        ekubo_liquidity=shallow_ek_liq,
        ekubo_tick_map={
            ek_lower: (shallow_ek_liq // 2, shallow_ek_liq // 2),
            ek_lower - 200: (shallow_ek_liq // 2, shallow_ek_liq // 2),
        },
    )
    report = probe.probe_wsteth_pools_snapshot(
        ledger_path=tmp_path / "shallow.sqlite3",
        ekubo_steps=8,
        http_post=mock_rpc,
        clock=_make_tick_clock(),
        sleep_ms=lambda _: None,
    )
    assert probe.verify_wsteth_pools_snapshot_report(report) is True
    summary = report["summary"]
    assert summary["sample_ladder_quoted_count"] < 5
    assert summary["sample_ladder_quoted_count"] >= 1
    assert summary["sample_quote_ladder"][-1]["status"] == "multi_tick_boundary"
    assert summary["sample_quote_ladder"][-1]["eth_in_wei"] is None
    md = probe.render_wsteth_pools_snapshot_markdown(report)
    assert "multi_tick_boundary" in md


def test_secondary_univ4_uninitialized_succeeds_on_primary_only(tmp_path: Path) -> None:
    mock_rpc = _MockMainnetRpc(secondary_uninitialized=True)
    ledger = tmp_path / "ledger.sqlite3"

    report = probe.probe_wsteth_pools_snapshot(
        ledger_path=ledger,
        words_per_pool=4,
        ekubo_steps=8,
        http_post=mock_rpc,
        clock=_make_tick_clock(),
        sleep_ms=lambda _: None,
    )

    assert probe.verify_wsteth_pools_snapshot_report(report) is True
    assert report["summary"]["univ4_usable_pool_count"] == 1
    assert report["univ4_wsteth_reth_ticks_by_pool"][UNIV4_WSTETH_RETH_SECONDARY_POOL_ID] == []
    assert UNIV4_WSTETH_RETH_SECONDARY_POOL_ID not in mock_rpc.probed_v4_bitmap_words


def test_ekubo_or_all_univ4_unusable_fails_closed_at_pass1(tmp_path: Path) -> None:
    mock_ek = _MockMainnetRpc(ekubo_uninitialized=True)
    with pytest.raises(probe.WstethPoolsProbeFault) as exc_ek:
        probe.probe_wsteth_pools_snapshot(
            ledger_path=tmp_path / "l1.sqlite3",
            http_post=mock_ek,
            clock=_make_tick_clock(),
            sleep_ms=lambda _: None,
        )
    assert exc_ek.value.stage == "pass1_state"
    assert exc_ek.value.error_type == "EkuboPoolUnusable"
    assert exc_ek.value.requests_used == 2

    mock_v4 = _MockMainnetRpc(primary_uninitialized=True, secondary_uninitialized=True)
    with pytest.raises(probe.WstethPoolsProbeFault) as exc_v4:
        probe.probe_wsteth_pools_snapshot(
            ledger_path=tmp_path / "l2.sqlite3",
            http_post=mock_v4,
            clock=_make_tick_clock(),
            sleep_ms=lambda _: None,
        )
    assert exc_v4.value.stage == "pass1_state"
    assert exc_v4.value.error_type == "NoUsableUniV4Pool"
    assert exc_v4.value.requests_used == 2


# ---------------------------------------------------------------------------
# 3. Block-hash drift, block-number mismatch, and chain_id != 1 fail-closed stops
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pass_num", "expected_stage", "expected_calls"),
    [
        (1, "pass1_state", 2),
        (2, "pass2_bitmap", 3),
        (3, "pass3_ticks", 4),
    ],
)
def test_block_hash_drift_fails_closed_across_every_pass(
    tmp_path: Path, pass_num: int, expected_stage: str, expected_calls: int
) -> None:
    drifted_hash = "0x" + "ef" * 32
    mock_rpc = _MockMainnetRpc(parent_hash_by_pass={pass_num: drifted_hash})
    ledger = tmp_path / f"drift_{pass_num}.sqlite3"

    with pytest.raises(probe.WstethPoolsProbeFault) as exc_info:
        probe.probe_wsteth_pools_snapshot(
            ledger_path=ledger,
            http_post=mock_rpc,
            clock=_make_tick_clock(),
            sleep_ms=lambda _: None,
        )

    assert exc_info.value.stage == expected_stage
    assert exc_info.value.error_type == "BlockHashMismatch"
    assert exc_info.value.requests_used == expected_calls
    assert len(mock_rpc.calls) == expected_calls


def test_wrong_chain_id_and_block_number_mismatch_fail_closed(tmp_path: Path) -> None:
    mock_chain = _MockMainnetRpc(chain_id=8453)
    with pytest.raises(probe.WstethPoolsProbeFault) as exc_chain:
        probe.probe_wsteth_pools_snapshot(
            ledger_path=tmp_path / "chain.sqlite3",
            http_post=mock_chain,
            clock=_make_tick_clock(),
            sleep_ms=lambda _: None,
        )
    assert exc_chain.value.stage == "pass1_state"
    assert exc_chain.value.error_type == "ChainIdMismatch"
    assert exc_chain.value.requests_used == 2

    mock_blk = _MockMainnetRpc(block_number_by_pass={2: PINNED_BLOCK + 1})
    with pytest.raises(probe.WstethPoolsProbeFault) as exc_blk:
        probe.probe_wsteth_pools_snapshot(
            ledger_path=tmp_path / "blk.sqlite3",
            http_post=mock_blk,
            clock=_make_tick_clock(),
            sleep_ms=lambda _: None,
        )
    assert exc_blk.value.stage == "pass2_bitmap"
    assert exc_blk.value.error_type == "BlockNumberMismatch"
    assert exc_blk.value.requests_used == 3

    # Requesting a pinned block that does not match returned header number fails at header.
    mock_pin = _MockMainnetRpc(block_number=PINNED_BLOCK)
    with pytest.raises(probe.WstethPoolsProbeFault) as exc_pin:
        probe.probe_wsteth_pools_snapshot(
            ledger_path=tmp_path / "pin.sqlite3",
            block=PINNED_BLOCK - 1,
            http_post=mock_pin,
            clock=_make_tick_clock(),
            sleep_ms=lambda _: None,
        )
    assert exc_pin.value.stage == "header"
    assert exc_pin.value.error_type == "MalformedResponse"
    assert exc_pin.value.requests_used == 1


# ---------------------------------------------------------------------------
# 4. HTTP 429 single-shot stop, malformed payloads, and RpcBudget accounting
# ---------------------------------------------------------------------------


def test_http_429_single_shot_stop_and_non_refunded_ledger_accounting(tmp_path: Path) -> None:
    mock_rpc = _MockMainnetRpc(fail_call_index=2, fail_status=429, fail_body=b"too many requests")
    ledger = tmp_path / "rate_limit.sqlite3"

    with pytest.raises(probe.WstethPoolsProbeFault) as exc_info:
        probe.probe_wsteth_pools_snapshot(
            ledger_path=ledger,
            max_requests=6,
            min_interval_ms=0,
            http_post=mock_rpc,
            clock=_make_tick_clock(),
            sleep_ms=lambda _: None,
        )

    assert exc_info.value.stage == "pass1_state"
    assert exc_info.value.error_type == "RateLimited"
    assert exc_info.value.requests_used == 2
    assert len(mock_rpc.calls) == 2  # ZERO retries!
    assert len(exc_info.value.evidence) == 2
    assert exc_info.value.evidence[1]["status_code"] == 429
    assert exc_info.value.evidence[1]["response_sha256"] == sha256_hex(b"too many requests")

    # Ledger permanently recorded 2 spent requests (never refunded).
    policy = BudgetPolicy(probe.SOURCE_ALIAS, 6, 0)
    with RpcBudget(ledger, (policy,), read_only=True) as budget:
        assert budget.counts()[probe.SOURCE_ALIAS] == 2

    # Second run against SAME ledger with 4 remaining (6 - 2 = 4) STILL fits preflight!
    mock_ok = _MockMainnetRpc()
    ok_report = probe.probe_wsteth_pools_snapshot(
        ledger_path=ledger,
        max_requests=6,
        min_interval_ms=0,
        http_post=mock_ok,
        clock=_make_tick_clock(start_ms=1_700_001_000_000),
        sleep_ms=lambda _: None,
    )
    assert ok_report["provenance"]["requests_used"] == 4
    with RpcBudget(ledger, (policy,), read_only=True) as budget:
        assert budget.counts()[probe.SOURCE_ALIAS] == 6

    # Third run fails closed at preflight (0 remaining < 4 required) and issues ZERO RPC calls!
    mock_third = _MockMainnetRpc()
    with pytest.raises(probe.WstethPoolsProbeFault) as exc_preflight:
        probe.probe_wsteth_pools_snapshot(
            ledger_path=ledger,
            max_requests=6,
            min_interval_ms=0,
            http_post=mock_third,
            clock=_make_tick_clock(start_ms=1_700_002_000_000),
            sleep_ms=lambda _: None,
        )
    assert exc_preflight.value.stage == "preflight"
    assert exc_preflight.value.error_type == "BudgetRefused"
    assert len(mock_third.calls) == 0


def test_http_500_jsonrpc_error_and_malformed_json_single_shot_stops(tmp_path: Path) -> None:
    # HTTP 500
    m500 = _MockMainnetRpc(fail_call_index=1, fail_status=500, fail_body=b"internal error")
    with pytest.raises(probe.WstethPoolsProbeFault) as exc500:
        probe.probe_wsteth_pools_snapshot(
            ledger_path=tmp_path / "l500.sqlite3",
            http_post=m500,
            clock=_make_tick_clock(),
            sleep_ms=lambda _: None,
        )
    assert exc500.value.error_type == "HttpStatus"
    assert len(m500.calls) == 1

    # JSON-RPC error envelope
    merr = _MockMainnetRpc(
        fail_call_index=1,
        fail_status=200,
        fail_body=b'{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"boom"}}',
    )
    with pytest.raises(probe.WstethPoolsProbeFault) as excerr:
        probe.probe_wsteth_pools_snapshot(
            ledger_path=tmp_path / "lerr.sqlite3",
            http_post=merr,
            clock=_make_tick_clock(),
            sleep_ms=lambda _: None,
        )
    assert excerr.value.error_type == "JsonRpcError"
    assert len(merr.calls) == 1

    # Floating-point number in JSON-RPC response rejected fail-closed
    mflt = _MockMainnetRpc(
        fail_call_index=1,
        fail_status=200,
        fail_body=b'{"jsonrpc":"2.0","id":1,"result":{"number":1.5}}',
    )
    with pytest.raises(probe.WstethPoolsProbeFault) as excflt:
        probe.probe_wsteth_pools_snapshot(
            ledger_path=tmp_path / "lflt.sqlite3",
            http_post=mflt,
            clock=_make_tick_clock(),
            sleep_ms=lambda _: None,
        )
    assert excflt.value.error_type == "MalformedResponse"


def test_bitmap_tick_uninitialized_and_inconsistent_liquidity_fail_closed(tmp_path: Path) -> None:
    # Bitmap bit set at tick 640, but StateView.getTickLiquidity returns (0, 0) uninitialized!
    mock_uninit = _MockMainnetRpc(primary_extra_bitmap_ticks=[640])
    with pytest.raises(probe.WstethPoolsProbeFault) as exc_uninit:
        probe.probe_wsteth_pools_snapshot(
            ledger_path=tmp_path / "uninit.sqlite3",
            http_post=mock_uninit,
            clock=_make_tick_clock(),
            sleep_ms=lambda _: None,
        )
    assert exc_uninit.value.stage == "pass3_ticks"
    assert exc_uninit.value.error_type == "BitmapTickNotInitialized"

    # Cumulative liquidity goes negative crossing primary tick 654 (liquidity_net > active liq)!
    mock_neg = _MockMainnetRpc(
        primary_liquidity=100 * WAD,
        primary_tick_map={654: (200 * WAD, 200 * WAD)},
    )
    with pytest.raises(probe.WstethPoolsProbeFault) as exc_neg:
        probe.probe_wsteth_pools_snapshot(
            ledger_path=tmp_path / "neg.sqlite3",
            http_post=mock_neg,
            clock=_make_tick_clock(),
            sleep_ms=lambda _: None,
        )
    assert exc_neg.value.stage == "pass3_ticks"
    assert exc_neg.value.error_type == "InconsistentLiquidity"


def test_rpc_url_validation_and_path_redaction(tmp_path: Path) -> None:
    userinfo_url = "https://" + "alice" + ":" + "bob" + "@ethereum-rpc.publicnode.com"
    for bad_url in (
        "http://ethereum-rpc.publicnode.com",
        userinfo_url,
        "https://ethereum-rpc.publicnode.com?param=value",
        "https://ethereum-rpc.publicnode.com#frag",
        "https://ethereum-rpc.publicnode.com/foo bar",
    ):
        with pytest.raises(ValueError):
            probe.probe_wsteth_pools_snapshot(
                ledger_path=tmp_path / "bad.sqlite3",
                rpc_url=bad_url,
                http_post=_MockMainnetRpc(),
                clock=_make_tick_clock(),
                sleep_ms=lambda _: None,
            )

    # Non-root path segment is strictly redacted in provenance and Markdown!
    path_segment = "opaque-endpoint-segment-99"
    path_url = f"https://rpc.example.com/v2/{path_segment}"
    report = probe.probe_wsteth_pools_snapshot(
        ledger_path=tmp_path / "redacted.sqlite3",
        rpc_url=path_url,
        http_post=_MockMainnetRpc(),
        clock=_make_tick_clock(),
        sleep_ms=lambda _: None,
    )
    assert report["provenance"]["rpc_url_redacted"] == "https://rpc.example.com/<redacted>"
    assert path_segment not in canonical_json(report).decode("utf-8")
    assert path_segment not in probe.render_wsteth_pools_snapshot_markdown(report)


# ---------------------------------------------------------------------------
# 5. Tamper rejection (raw digest + resealed semantic tamper)
# ---------------------------------------------------------------------------


def _reseal(doc: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in doc.items() if k != "report_sha256"}
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def test_tamper_rejection_covers_digest_authority_floats_quotes_and_ticks(tmp_path: Path) -> None:
    report = probe.probe_wsteth_pools_snapshot(
        ledger_path=tmp_path / "tamper.sqlite3",
        http_post=_MockMainnetRpc(),
        clock=_make_tick_clock(),
        sleep_ms=lambda _: None,
    )
    assert probe.verify_wsteth_pools_snapshot_report(report) is True

    # 1. Raw mutation without resealing
    raw_bad = copy.deepcopy(report)
    raw_bad["block_number"] += 1
    assert probe.verify_wsteth_pools_snapshot_report(raw_bad) is False
    with pytest.raises(ValueError, match="report_sha256 mismatch"):
        parse_wsteth_pools_snapshot(raw_bad, verify_report_sha256=True)

    # 2. Resealed unlocked authority flags
    for flag in (
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    ):
        bad = copy.deepcopy(report)
        bad[flag] = True
        assert probe.verify_wsteth_pools_snapshot_report(_reseal(bad)) is False

    # 3. Resealed shadow_only=False
    bad_shadow = copy.deepcopy(report)
    bad_shadow["shadow_only"] = False
    assert probe.verify_wsteth_pools_snapshot_report(_reseal(bad_shadow)) is False

    # 4. Resealed rpc_cost_usd_micros != 0
    bad_cost = copy.deepcopy(report)
    bad_cost["provenance"]["rpc_cost_usd_micros"] = 1
    assert probe.verify_wsteth_pools_snapshot_report(_reseal(bad_cost)) is False

    # 5. Resealed unredacted RPC URL path
    bad_url = copy.deepcopy(report)
    bad_url["provenance"]["rpc_url_redacted"] = "https://rpc.example.com/unredacted-secret"
    assert probe.verify_wsteth_pools_snapshot_report(_reseal(bad_url)) is False

    # 6. Resealed tampered sample_quote_ladder (+1 wei)
    bad_quote = copy.deepcopy(report)
    orig_in = int(bad_quote["summary"]["sample_quote_ladder"][0]["eth_in_wei"], 10)
    bad_quote["summary"]["sample_quote_ladder"][0]["eth_in_wei"] = str(orig_in + 1)
    assert probe.verify_wsteth_pools_snapshot_report(_reseal(bad_quote)) is False

    # 7. Resealed tampered evidence digest
    bad_ev = copy.deepcopy(report)
    bad_ev["provenance"]["evidence_digest_sha256"] = "0" * 64
    assert probe.verify_wsteth_pools_snapshot_report(_reseal(bad_ev)) is False

    # 8. Resealed tampered subcall_counts
    bad_sub = copy.deepcopy(report)
    bad_sub["provenance"]["subcall_counts"]["pass1_state"] = 99
    assert probe.verify_wsteth_pools_snapshot_report(_reseal(bad_sub)) is False

    # 9. Resealed out-of-order (ascending) UniV4 ticks
    bad_order = copy.deepcopy(report)
    bad_order["univ4_wsteth_reth_ticks_by_pool"][UNIV4_WSTETH_RETH_PRIMARY_POOL_ID].reverse()
    assert probe.verify_wsteth_pools_snapshot_report(_reseal(bad_order)) is False

    # 10. Resealed tampered Secondary UniV4 pool address (even while Primary still quotes)
    bad_sec_addr = copy.deepcopy(report)
    bad_sec_addr["univ4_wsteth_reth_pools"][1]["address"] = UNIV4_STATE_VIEW
    assert probe.verify_wsteth_pools_snapshot_report(_reseal(bad_sec_addr)) is False

    # 11. Float injected anywhere
    bad_float = copy.deepcopy(report)
    bad_float["provenance"]["extra_float"] = 1.25
    assert probe.verify_wsteth_pools_snapshot_report(bad_float) is False

    # 12. Markdown renderer refuses tampered report
    with pytest.raises(ValueError, match="unverified"):
        probe.render_wsteth_pools_snapshot_markdown(_reseal(bad_quote))


# ---------------------------------------------------------------------------
# 6. CLI, symlink refusal, and overwrite refusal
# ---------------------------------------------------------------------------


def test_cli_happy_path_and_symlink_overwrite_refusals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = tmp_path / "cli_ledger.sqlite3"
    out_json = tmp_path / "snapshot.json"
    out_md = tmp_path / "snapshot.md"
    mock_rpc = _MockMainnetRpc()

    rc = probe.main(
        [
            "--ledger-path",
            str(ledger),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
            "--words-per-pool",
            "4",
            "--max-ticks-per-pool",
            "16",
            "--ekubo-steps",
            "12",
            "--min-interval-ms",
            "0",
        ],
        http_post=mock_rpc,
        clock=_make_tick_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc == 0
    assert out_json.exists() and out_md.exists()
    stdout_obj = json.loads(capsys.readouterr().out)
    assert stdout_obj["schema"] == WSTETH_POOLS_SNAPSHOT_SCHEMA
    assert stdout_obj["requests_used"] == 4
    assert stdout_obj["rpc_cost_usd_micros"] == 0
    assert stdout_obj["execution_eligible"] is False
    assert stdout_obj["release_permitted"] is False

    written = json.loads(out_json.read_text(encoding="utf-8"))
    assert probe.verify_wsteth_pools_snapshot_report(written) is True

    # Overwrite refusal on existing --output-json spends ZERO RPC calls!
    mock_noop = _MockMainnetRpc()
    rc_overwrite = probe.main(
        ["--ledger-path", str(ledger), "--output-json", str(out_json)],
        http_post=mock_noop,
        clock=_make_tick_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_overwrite == 2
    assert len(mock_noop.calls) == 0

    # Symlink refusal on --output-json, --output-md, symlink parent, and --ledger-path
    link_json = tmp_path / "link.json"
    link_json.symlink_to(tmp_path / "nonexistent_target.json")
    assert (
        probe.main(
            ["--ledger-path", str(ledger), "--output-json", str(link_json)],
            http_post=mock_noop,
        )
        == 2
    )

    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    assert (
        probe.main(
            ["--ledger-path", str(ledger), "--output-json", str(link_dir / "out.json")],
            http_post=mock_noop,
        )
        == 2
    )

    link_ledger = tmp_path / "link_ledger.sqlite3"
    link_ledger.symlink_to(ledger)
    assert (
        probe.main(
            [
                "--ledger-path",
                str(link_ledger),
                "--output-json",
                str(tmp_path / "fresh.json"),
            ],
            http_post=mock_noop,
        )
        == 2
    )
    assert len(mock_noop.calls) == 0

    # Fault (HTTP 429) exits 1 and writes NO output file.
    fault_out = tmp_path / "fault_out.json"
    rc_fault = probe.main(
        [
            "--ledger-path",
            str(tmp_path / "fault_ledger.sqlite3"),
            "--output-json",
            str(fault_out),
            "--min-interval-ms",
            "0",
        ],
        http_post=_MockMainnetRpc(fail_call_index=2, fail_status=429),
        clock=_make_tick_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_fault == 1
    assert not fault_out.exists()


# ---------------------------------------------------------------------------
# 7. End-to-end integration with analyze_dual_deep_whale_splits & CLI
# ---------------------------------------------------------------------------


def test_end_to_end_integration_with_dual_deep_whale_analyzer_and_cli(tmp_path: Path) -> None:
    snapshot_path = tmp_path / "wsteth_pools_snapshot.json"
    cl_probe_path = tmp_path / "cl_probe.json"
    whale_out_path = tmp_path / "dual_deep_whale.json"
    whale_md_path = tmp_path / "dual_deep_whale.md"

    # 1. Emit sealed oasis.reth-wsteth-pools-snapshot.v1 via mocked 4-call probe CLI.
    rc_probe = probe.main(
        [
            "--ledger-path",
            str(tmp_path / "e2e_ledger.sqlite3"),
            "--output-json",
            str(snapshot_path),
            "--words-per-pool",
            "8",
            "--max-ticks-per-pool",
            "32",
            "--ekubo-steps",
            "16",
            "--min-interval-ms",
            "0",
        ],
        http_post=_MockMainnetRpc(),
        clock=_make_tick_clock(),
        sleep_ms=lambda _: None,
    )
    assert rc_probe == 0
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    cl_probe = _make_cl_probe_fixture()
    cl_probe_path.write_bytes(canonical_json(cl_probe) + b"\n")

    # 2. Direct Python API integration: analyze_dual_deep_whale_splits(..., wsteth_pools=snapshot).
    analysis = analyze_dual_deep_whale_splits(
        cl_probe=cl_probe,
        wsteth_pools=snapshot,
        surge_deposits_eth_wei=(24 * WAD, 48 * WAD, 72 * WAD, 109 * WAD),
        base_fees_wei=(50_000_000, 200_000_000, 1_000_000_000),
    )
    assert verify_dual_deep_whale_report(analysis) is True
    assert analysis["summary"]["wsteth_curve_source"] == CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT
    assert analysis["provenance"]["wsteth_curve_source"] == CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT
    assert analysis["provenance"]["wsteth_source_schema"] == WSTETH_POOLS_SNAPSHOT_SCHEMA
    assert analysis["provenance"]["wsteth_source_sha256"] == snapshot["report_sha256"]
    assert int(analysis["capacity_diagnostics"]["wsteth_two_hop_max_fillable_reth_wei"]) > 50 * WAD

    # 3. Direct CLI integration: scripts/analyze_reth_dual_deep_whale.py --wsteth-pools-json!
    rc_whale = whale_cli.main(
        [
            "--cl-probe-json",
            str(cl_probe_path),
            "--wsteth-pools-json",
            str(snapshot_path),
            "--surge-deposits-eth",
            "24,48,72,109",
            "--base-fees-gwei",
            "0.05,0.2,1.0",
            "--output-json",
            str(whale_out_path),
            "--output-md",
            str(whale_md_path),
        ]
    )
    assert rc_whale == 0
    cli_report = json.loads(whale_out_path.read_text(encoding="utf-8"))
    assert verify_dual_deep_whale_report(cli_report) is True
    assert cli_report["summary"]["wsteth_curve_source"] == CURVE_SOURCE_EXPLICIT_POOL_SNAPSHOT
    assert cli_report["provenance"]["wsteth_source_sha256"] == snapshot["report_sha256"]
    assert whale_md_path.exists()

    # Confirm direct reth_wsteth_quoter calls on deserialized pools match snapshot sample ladder.
    ek_int = probe._deserialize_pool_ints(snapshot["ekubo_eth_wsteth_pool"], is_ekubo=True)
    v4_ints = [
        probe._deserialize_pool_ints(p, is_ekubo=False) for p in snapshot["univ4_wsteth_reth_pools"]
    ]
    ek_ticks_int = probe._deserialize_ticks_ints(snapshot["ekubo_eth_wsteth_ticks"])
    v4_ticks_int = {
        pid: probe._deserialize_ticks_ints(ticks)
        for pid, ticks in snapshot["univ4_wsteth_reth_ticks_by_pool"].items()
    }
    direct_q = select_best_wsteth_two_hop_quote(
        ek_int,
        v4_ints,
        50 * WAD,
        ekubo_ticks=ek_ticks_int,
        v4_ticks_by_pool=v4_ticks_int,
        max_ticks=snapshot["max_ticks_per_pool"],
        exchange_rate_wad=EXCHANGE_RATE_WAD,
    )
    assert direct_q["status"] == "quoted"
    ladder_50 = next(
        row
        for row in snapshot["summary"]["sample_quote_ladder"]
        if row["reth_out_wei"] == str(50 * WAD)
    )
    assert str(direct_q["eth_in_wei"]) == ladder_50["eth_in_wei"]
    assert calculate_univ4_swap_fee(
        UNIV4_WSTETH_RETH_PRIMARY_LP_FEE, 102_425, zero_for_one=True
    ) == int(snapshot["univ4_wsteth_reth_pools"][0]["swap_fee_pips"])
