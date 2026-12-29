"""Offline unit and E2E tests for joint Direct + wstETH 2-hop arbiter shadow & replay.

All transports, block headers, Multicall3 responses, and minipool states are 100% synthetic:
zero network calls, zero RPC spending, zero private keys, zero floats.
"""

import json
import os
from collections.abc import Callable, Mapping, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import encode as abi_encode

from oasis_agent.fastpath.bridge import FastpathBridge
from oasis_agent.fastpath.cl_depth_quote import (
    DEFAULT_PROBE_SIZE_RETH_WEI,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_tick_probe import (
    UNIV4_C1ACF514_POOL_ID,
    UNIV4_E8CD99D0_POOL_ID,
)
from oasis_agent.fastpath.ekubo_math import (
    ekubo_to_fixed_x128,
    encode_ekubo_pool_state_word,
)
from oasis_agent.fastpath.reth_burn_arbiter import (
    DEFAULT_DIRECT_EKUBO_GAS,
    DEFAULT_WSTETH_TWO_HOP_GAS,
    GWEI,
    compute_base_fee_crossover_wei,
    verify_decision_seal,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS,
    UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
    UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import replay_reth_joint_arbiter as replay
from scripts import run_reth_joint_arbiter_shadow as shadow

# Mainnet-calibrated synthetic pool states (zero high-entropy secrets).
_EXCHANGE_RATE_WAD = 1_170_000_000_000_000_000
_BLOCK_BASE = 26_730_000
_TS_BASE = 1_798_400_000  # seconds

# Two-hop wstETH pools: ~1.1634 ETH/rETH effective cost.
_WSTETH_V4_PRIMARY_SQRT = 81_864_668_802_076_715_727_670_314_381
_WSTETH_V4_PRIMARY_TICK = 654
_WSTETH_V4_PRIMARY_PROTO = 102_425  # zeroForOne = 25 pips -> swapFee = 125 pips
_WSTETH_V4_PRIMARY_LIQ = 100_665_186_451_912_562_370_620

_WSTETH_V4_SECONDARY_SQRT = 81_878_401_383_083_203_901_138_180_977
_WSTETH_V4_SECONDARY_TICK = 658
_WSTETH_V4_SECONDARY_PROTO = 1_638_800  # zeroForOne = 400 pips -> swapFee = 2899 pips
_WSTETH_V4_SECONDARY_LIQ = 6_439_470_205_406_877_788_495

# Direct UniV4 ETH/rETH pools (tick ~ -1520 => ~1.1641 ETH/rETH).
_DIRECT_V4_E8_TICK = -1_520
_DIRECT_V4_E8_SQRT = (
    sqrt_price_at_tick(_DIRECT_V4_E8_TICK) + sqrt_price_at_tick(_DIRECT_V4_E8_TICK + 1)
) // 2
_DIRECT_V4_E8_PROTO = 0
_DIRECT_V4_E8_LIQ = 60_000_000_000_000_000_000_000

_DIRECT_V4_C1_TICK = -1_525
_DIRECT_V4_C1_SQRT = (
    sqrt_price_at_tick(_DIRECT_V4_C1_TICK) + sqrt_price_at_tick(_DIRECT_V4_C1_TICK + 1)
) // 2
_DIRECT_V4_C1_PROTO = 0
_DIRECT_V4_C1_LIQ = 25_000_000_000_000_000_000_000

# Low-entropy synthetic addresses (never secret candidates).
_MINIPOOL_A = "0x" + "11" * 20
_EOA_NON_MINIPOOL = "0x" + "22" * 20


def _encode_ekubo_raw_mid(tick: int) -> int:
    lo = ekubo_tick_to_fixed_sqrt_ratio_x128(tick)
    hi = ekubo_tick_to_fixed_sqrt_ratio_x128(tick + 1)
    mid = (lo + hi) // 2
    bits = 1
    shift = 2 + 32 * bits
    return (bits << 94) | (mid >> shift)


_WSTETH_EKUBO_TICK = -216_750
_WSTETH_EKUBO_RAW = _encode_ekubo_raw_mid(_WSTETH_EKUBO_TICK)
_WSTETH_EKUBO_LIQ = 40_000_000_000_000_000_000_000

# Direct Ekubo ETH/rETH (~1.1639 ETH/rETH -> slightly costlier than 2-hop so base-fee crossover
# lands cleanly inside [0.05 gwei, 2.0 gwei]).
_DIRECT_EKUBO_TICK = -151_500
_DIRECT_EKUBO_RAW = _encode_ekubo_raw_mid(_DIRECT_EKUBO_TICK)
_DIRECT_EKUBO_FIXED = ekubo_to_fixed_x128(_DIRECT_EKUBO_RAW)
_DIRECT_EKUBO_LIQ = 50_000_000_000_000_000_000_000


def _bhash(block_num: int) -> str:
    return f"0x{block_num:064x}"


def _u256_word(value: int) -> bytes:
    return value.to_bytes(32, "big")


def _i256_word(value: int) -> bytes:
    return value.to_bytes(32, "big", signed=True)


def _encode_slot0(sqrt_price: int, tick: int, protocol_fee: int, lp_fee: int) -> bytes:
    return _u256_word(sqrt_price) + _i256_word(tick) + _u256_word(protocol_fee) + _u256_word(lp_fee)


def _assert_no_floats(obj: object) -> None:
    assert type(obj) is not float
    if isinstance(obj, Mapping):
        for val in obj.values():
            _assert_no_floats(val)
    elif isinstance(obj, list | tuple):
        for item in obj:
            _assert_no_floats(item)


def _assert_isolated(record: Mapping[str, Any]) -> None:
    assert record["counts_toward_direct_5bps_gate"] is False
    assert record["execution_eligible"] is False
    assert record["release_permitted"] is False
    assert record["promotion_evaluated"] is False


def _make_header(
    block_number: int,
    *,
    timestamp: int,
    base_fee_wei: int,
    parent_hash: str | None = None,
    block_hash: str | None = None,
    transactions: Sequence[str] = (),
    withdrawals: Sequence[Mapping[str, str]] = (),
) -> dict[str, Any]:
    return {
        "number": hex(block_number),
        "hash": _bhash(block_number) if block_hash is None else block_hash,
        "parentHash": _bhash(block_number - 1) if parent_hash is None else parent_hash,
        "timestamp": hex(timestamp),
        "baseFeePerGas": hex(base_fee_wei),
        "transactions": list(transactions),
        "withdrawals": [dict(w) for w in withdrawals],
    }


def _encode_joint_multicall_reply(
    block_number: int,
    *,
    exchange_rate_wad: int = _EXCHANGE_RATE_WAD,
    collateral_wei: int = 500_000_000_000_000_000,
    direct_ekubo_tick: int = _DIRECT_EKUBO_TICK,
    direct_ekubo_liq: int = _DIRECT_EKUBO_LIQ,
    withdrawals_wei: Sequence[tuple[str, int]] = (),
    minipool_shares: Mapping[str, tuple[bool, int | None]] | None = None,
) -> str:
    """Build canonical Multicall3.aggregate3 hex matching ``build_joint_block_subcalls``."""
    shares_map = {} if minipool_shares is None else minipool_shares
    direct_ek_raw = _encode_ekubo_raw_mid(direct_ekubo_tick)

    items: list[tuple[bool, bytes]] = [
        (True, _u256_word(block_number)),
        (True, _u256_word(exchange_rate_wad)),
        (True, _u256_word(collateral_wei)),
        (True, encode_ekubo_pool_state_word(direct_ek_raw, direct_ekubo_tick, direct_ekubo_liq)),
    ]
    # Direct UniV4 pools sorted: 0xc1acf514..., then 0xe8cd99d0...
    for pid, _, lp_fee, _ in shadow.V4_DIRECT_POOLS:
        if pid == UNIV4_C1ACF514_POOL_ID:
            items.append(
                (
                    True,
                    _encode_slot0(
                        _DIRECT_V4_C1_SQRT, _DIRECT_V4_C1_TICK, _DIRECT_V4_C1_PROTO, lp_fee
                    ),
                )
            )
            items.append((True, _u256_word(_DIRECT_V4_C1_LIQ)))
        else:
            assert pid == UNIV4_E8CD99D0_POOL_ID
            items.append(
                (
                    True,
                    _encode_slot0(
                        _DIRECT_V4_E8_SQRT, _DIRECT_V4_E8_TICK, _DIRECT_V4_E8_PROTO, lp_fee
                    ),
                )
            )
            items.append((True, _u256_word(_DIRECT_V4_E8_LIQ)))

    # Two-hop Ekubo 0xb89fdd4f...
    items.append(
        (
            True,
            encode_ekubo_pool_state_word(_WSTETH_EKUBO_RAW, _WSTETH_EKUBO_TICK, _WSTETH_EKUBO_LIQ),
        )
    )
    # Two-hop UniV4 sorted: 0x5a28ed79..., then 0xf24af07c...
    for pid in CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS:
        if pid == UNIV4_WSTETH_RETH_SECONDARY_POOL_ID:
            items.append(
                (
                    True,
                    _encode_slot0(
                        _WSTETH_V4_SECONDARY_SQRT,
                        _WSTETH_V4_SECONDARY_TICK,
                        _WSTETH_V4_SECONDARY_PROTO,
                        UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
                    ),
                )
            )
            items.append((True, _u256_word(_WSTETH_V4_SECONDARY_LIQ)))
        else:
            items.append(
                (
                    True,
                    _encode_slot0(
                        _WSTETH_V4_PRIMARY_SQRT,
                        _WSTETH_V4_PRIMARY_TICK,
                        _WSTETH_V4_PRIMARY_PROTO,
                        UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
                    ),
                )
            )
            items.append((True, _u256_word(_WSTETH_V4_PRIMARY_LIQ)))

    # EIP-4895 minipool subcalls
    for addr, _ in withdrawals_wei:
        is_mp, share = shares_map.get(addr.lower(), (False, None))
        items.append((True, _u256_word(1 if is_mp else 0)))
        if share is None:
            items.append((False, b""))
        else:
            items.append((True, _u256_word(share)))

    return "0x" + abi_encode(["(bool,bytes)[]"], [items]).hex()


class _DeterministicRpcServer:
    """Zero-network deterministic JSON-RPC transport for joint shadow E2E tests."""

    def __init__(
        self,
        *,
        head_sequence: Sequence[int],
        headers_by_num: Mapping[int, Mapping[str, Any]],
        multicall_by_hash: Mapping[str, str],
        error_on_call: Mapping[int, tuple[int, bytes]] | None = None,
    ) -> None:
        self.head_sequence = list(head_sequence)
        self.head_idx = 0
        self.headers_by_num = {k: dict(v) for k, v in headers_by_num.items()}
        self.multicall_by_hash = dict(multicall_by_hash)
        self.error_on_call = {} if error_on_call is None else dict(error_on_call)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, _url: str, body: bytes) -> tuple[int, bytes]:
        req = json.loads(body)
        call_id = int(req["id"])
        method = str(req["method"])
        params = list(req["params"])
        self.calls.append({"id": call_id, "method": method, "params": params})

        if call_id in self.error_on_call:
            return self.error_on_call[call_id]

        result: object
        if method == "eth_chainId":
            result = "0x1"
        elif method == "eth_blockNumber":
            head = self.head_sequence[min(self.head_idx, len(self.head_sequence) - 1)]
            self.head_idx += 1
            result = hex(head)
        elif method == "eth_getBlockByNumber":
            blk_num = int(str(params[0]), 16)
            result = self.headers_by_num.get(blk_num)
        elif method == "eth_call":
            pin = params[1]
            assert isinstance(pin, dict)
            assert pin.get("requireCanonical") is True
            blk_hash = str(pin["blockHash"]).lower()
            result = self.multicall_by_hash[blk_hash]
        else:
            raise AssertionError(f"unexpected RPC method: {method}")

        payload = canonical_json({"jsonrpc": "2.0", "id": call_id, "result": result})
        return 200, payload


def _make_step_clock(
    start_ms: int = (_TS_BASE + 120) * 1_000, step_ms: int = 500
) -> Callable[[], int]:
    state = [start_ms]

    def _tick() -> int:
        val = state[0]
        state[0] += step_ms
        return val

    return _tick


def _build_three_block_fixture() -> tuple[
    dict[int, dict[str, Any]],
    dict[str, str],
    list[int],
]:
    """Build 3 contiguous blocks with low/high base fees and EIP-4895 minipool withdrawal."""
    b0 = _BLOCK_BASE
    b1 = _BLOCK_BASE + 1
    b2 = _BLOCK_BASE + 2

    # Block 0: low base fee (0.05 gwei) -> wsteth_two_hop wins over direct_single!
    h0 = _make_header(b0, timestamp=_TS_BASE, base_fee_wei=50_000_000)
    # Block 1: high base fee (2.0 gwei) -> direct_single (181,900 gas) overtakes wsteth_two_hop!
    h1 = _make_header(b1, timestamp=_TS_BASE + 12, base_fee_wei=2_000_000_000)
    # Block 2: mid base fee (0.3 gwei) + EIP-4895 minipool withdrawal (2 ETH -> 1.425 ETH share)
    #          plus a non-minipool EOA withdrawal (reverts calculateUserShare).
    w_minipool_gwei = 2_000_000_000  # 2 ETH
    w_eoa_gwei = 100_000_000  # 0.1 ETH
    h2 = _make_header(
        b2,
        timestamp=_TS_BASE + 24,
        base_fee_wei=300_000_000,
        withdrawals=[
            {
                "index": "0x1",
                "validatorIndex": "0x10",
                "address": _MINIPOOL_A,
                "amount": hex(w_minipool_gwei),
            },
            {
                "index": "0x2",
                "validatorIndex": "0x11",
                "address": _EOA_NON_MINIPOOL,
                "amount": hex(w_eoa_gwei),
            },
        ],
    )
    w2_pairs = ((_MINIPOOL_A, w_minipool_gwei * GWEI), (_EOA_NON_MINIPOOL, w_eoa_gwei * GWEI))
    minipool_user_share_wei = (w_minipool_gwei * GWEI * 57) // 80  # LEB8 5% fee

    headers = {b0: h0, b1: h1, b2: h2}
    multicalls = {
        h0["hash"]: _encode_joint_multicall_reply(b0),
        h1["hash"]: _encode_joint_multicall_reply(b1),
        h2["hash"]: _encode_joint_multicall_reply(
            b2,
            withdrawals_wei=w2_pairs,
            minipool_shares={
                _MINIPOOL_A: (True, minipool_user_share_wei),
                _EOA_NON_MINIPOOL: (False, None),
            },
        ),
    }
    return headers, multicalls, [b0, b1, b2]


# ---------------------------------------------------------------------------
# 1. Multi-block Joint Capture + Offline Raw-Byte Replay E2E
# ---------------------------------------------------------------------------


def test_multiblock_joint_capture_and_raw_byte_replay_e2e(tmp_path: Path) -> None:
    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    out_dir = tmp_path / "capture"
    replay_out = tmp_path / "replay.json"

    rc_shadow = shadow.main(
        [
            "--rpc-url",
            "https://ethereum-rpc.publicnode.com",
            "--out",
            str(out_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "1.5",
            "--min-interval-ms",
            "0",
            "--confirmations",
            "0",
            "--haircut-bps",
            "10,25",
            "--stress-base-fees-gwei",
            "0.05,0.3,0.6,2.0",
        ],
        http_post=server,
        clock=_make_step_clock(),
    )
    assert rc_shadow == 0

    plan_doc = json.loads((out_dir / "plan.json").read_bytes())
    shadow_doc = json.loads((out_dir / "shadow_report.json").read_bytes())
    plan_sha = plan_doc["plan_sha256"]

    _assert_no_floats(plan_doc)
    _assert_no_floats(shadow_doc)
    _assert_isolated(plan_doc)
    _assert_isolated(shadow_doc)
    assert shadow_doc["schema"] == "oasis.reth-joint-arbiter-shadow.v1"
    assert shadow_doc["fault"] is None
    assert shadow_doc["stop_reason"] == "max_blocks_reached"
    assert shadow_doc["rpc_cost_usd"] == "0"
    assert shadow_doc["summary"]["blocks_observed"] == 3
    assert shadow_doc["summary"]["overlap_blocks_count"] == 3
    assert shadow_doc["summary"]["direct_vs_two_hop_comparable_blocks"] == 3
    assert shadow_doc["summary"]["minipool_parent_blocks_observed"] == 1
    assert shadow_doc["summary"]["total_verified_minipools"] == 1

    # Verify every block's arbitration seal and single Multicall3 eth_call per block.
    eth_calls = [c for c in server.calls if c["method"] == "eth_call"]
    assert len(eth_calls) == 3
    for blk in shadow_doc["blocks"]:
        assert verify_decision_seal(blk["arbitration"])
        assert blk["decision_sha256"] == blk["arbitration"]["decision_sha256"]
        assert len(blk["direct_pools"]) == 3
        assert len(blk["wsteth_v4_pools"]) == 2
        assert blk["wsteth_ekubo_pool"]["usable"] is True

    # Block 2 minipool prediction carried both 10 bps and 25 bps haircuts.
    pred2 = shadow_doc["blocks"][2]["minipool_prediction"]
    assert pred2["minipool_count"] == 1
    assert pred2["haircut_bps_candidates"] == [10, 25]
    assert len(pred2["haircut_candidates_wei"]) >= 2

    # Run offline zero-RPC replay CLI.
    rc_replay = replay.main(
        [
            "--shadow",
            str(out_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            plan_sha,
            "--out",
            str(replay_out),
        ]
    )
    assert rc_replay == 0
    replay_doc = json.loads(replay_out.read_bytes())

    _assert_no_floats(replay_doc)
    _assert_isolated(replay_doc)
    assert replay_doc["schema"] == "oasis.reth-joint-arbiter-replay.v1"
    assert replay_doc["requests_used"] == 0
    assert replay_doc["blocks_verified"] == 3
    assert replay_doc["overlap_blocks_count"] == replay_doc["blocks_verified"] == 3
    assert replay_doc["direct_vs_two_hop_comparable_blocks"] == 3
    assert replay_doc["zero_wei_replay_verified"] is True
    assert replay_doc["blocks_zero_wei_matched"] == 3
    assert replay_doc["minipool_parent_blocks_observed"] == 1
    assert shadow.seal_report(replay_doc) == replay_doc

    # Both route families won in their natural observed base-fee regimes!
    win_counts = replay_doc["route_win_counts"]
    assert win_counts["wsteth_two_hop"] >= 1
    assert win_counts["direct_single"] >= 1
    assert sum(win_counts.values()) == 3

    # Exact direct_single__vs__wsteth_two_hop crossover Gwei matches exact algebra.
    cross = replay_doc["family_crossovers"]["direct_single__vs__wsteth_two_hop"]
    assert cross["blocks_compared"] == 3
    assert cross["crossover_blocks"] == 3
    assert cross["dominance_counts"] == {"crossover": 3}
    assert cross["median_crossover_gwei_decimal"] is not None
    assert cross["min_crossover_gwei_decimal"] is not None
    assert cross["max_crossover_gwei_decimal"] is not None
    med_wei = cross["crossover_base_fee_wei_stats"]["median"]
    assert type(med_wei) is int
    assert 50_000_000 < med_wei < 2_000_000_000

    # Verify crossover against independent direct compute_base_fee_crossover_wei on block 0.
    blk0_cands = shadow.build_block_route_candidates(
        direct_quotes=shadow_doc["blocks"][0]["direct_quotes"],
        wsteth_ladder=shadow_doc["blocks"][0]["wsteth_ladder"],
        probe_size_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
        inventory_reth_wei=0,
        inventory_refill_cost_bps=5,
    )
    by_fam = shadow.best_candidate_by_family(blk0_cands)
    expected_xover = compute_base_fee_crossover_wei(
        by_fam["direct_single"], by_fam["wsteth_two_hop"]
    )
    assert expected_xover["dominance"] == "crossover"
    assert expected_xover["crossover_base_fee_wei"] == med_wei
    assert by_fam["direct_single"].gas_used == DEFAULT_DIRECT_EKUBO_GAS
    assert by_fam["wsteth_two_hop"].gas_used == DEFAULT_WSTETH_TWO_HOP_GAS

    # Verify bidirectional AntiSelfBidLedger exercised BOTH replacement directions (0 collisions).
    ledger = replay_doc["anti_self_bid_ledger"]
    assert ledger["self_bid_collisions_admitted"] == 0
    assert ledger["self_bid_collisions_prevented"] >= 3
    audit = ledger["bidirectional_replacement_audit"]
    assert audit["dual_tier_eligible_blocks"] == 3
    assert audit["fast_first_slow_replacements"] >= 1
    assert audit["slow_first_fast_replacements"] >= 1
    assert audit["fast_first_post_lock_blocked"] == 3
    assert audit["slow_first_post_lock_blocked"] == 3
    assert audit["strict_ev_convergence_blocks"] == 3
    assert audit["slow_first_ledger_summary"]["self_bid_collisions_admitted"] == 0

    # Verify stress sweep regime transition from low (0.05 gwei) to high (2.0 gwei).
    sweep = replay_doc["base_fee_regime_sweep"]
    assert [row["base_fee_gwei"] for row in sweep] == ["0.05", "0.3", "0.6", "2.0"]
    assert sweep[0]["route_win_counts"]["wsteth_two_hop"] == 3
    assert sweep[-1]["route_win_counts"]["direct_single"] == 3


def test_light_inventory_candidate_and_crossovers(tmp_path: Path) -> None:
    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    out_dir = tmp_path / "capture_inv"
    report = shadow.run_joint_arbiter_shadow(
        out_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        inventory_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
        inventory_refill_cost_bps=5,
        haircut_bps="",
        http_post=server,
        clock=_make_step_clock(),
    )
    assert report["fault"] is None
    assert report["config"]["plan"]["light_inventory_enabled"] is True
    assert report["config"]["haircut_bps_candidates"] == []

    # light_inventory pairwise crossovers are present and replay verifies 0-wei exactness!
    assert "direct_single__vs__light_inventory" in report["family_crossovers"]
    assert "light_inventory__vs__wsteth_two_hop" in report["family_crossovers"]

    replay_doc = replay.replay_joint_arbiter(
        out_dir / "shadow_report.json", report["config"]["plan"]["plan_sha256"]
    )
    _assert_no_floats(replay_doc)
    assert replay_doc["overlap_blocks_count"] == replay_doc["blocks_verified"] == 2
    assert "light_inventory__vs__wsteth_two_hop" in replay_doc["family_crossovers"]


# ---------------------------------------------------------------------------
# 2. --confirmations 1 Polling & Invalid Confirmations Fail-Closed
# ---------------------------------------------------------------------------


def test_confirmations_one_observes_head_minus_one_and_replays_cleanly(tmp_path: Path) -> None:
    headers, multicalls, _ = _build_three_block_fixture()
    b0 = _BLOCK_BASE
    b1 = _BLOCK_BASE + 1
    # Head announces b0+1 -> observes b0; repeats b0+1 (sleep/skip); announces b1+1 -> observes b1!
    server = _DeterministicRpcServer(
        head_sequence=[b0 + 1, b0 + 1, b1 + 1],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    sleeps: list[int] = []
    out_dir = tmp_path / "capture_conf1"

    report = shadow.run_joint_arbiter_shadow(
        out_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s="2.5",
        min_interval_ms=0,
        confirmations=1,
        http_post=server,
        clock=_make_step_clock(),
        sleep_ms=sleeps.append,
    )
    assert report["fault"] is None
    assert report["config"]["confirmations"] == 1
    assert report["polls_made"] == 3
    assert sleeps == [2_500]
    assert [b["block_number"] for b in report["blocks"]] == [b0, b1]

    # Verify eth_getBlockByNumber requested exact confirmed heights (head - 1), never head!
    blk_calls = [c["params"][0] for c in server.calls if c["method"] == "eth_getBlockByNumber"]
    assert blk_calls == [hex(b0), hex(b1)]

    replay_doc = replay.replay_joint_arbiter(
        out_dir / "shadow_report.json", report["config"]["plan"]["plan_sha256"]
    )
    assert replay_doc["confirmations"] == 1
    assert replay_doc["from_block"] == b0
    assert replay_doc["to_block"] == b1
    assert replay_doc["blocks_verified"] == 2
    assert replay_doc["overlap_blocks_count"] == 2


@pytest.mark.parametrize("bad_conf", [-1, 2, 12, True, False, "1", 1.0])
def test_invalid_confirmations_rejected_fail_closed(tmp_path: Path, bad_conf: Any) -> None:
    with pytest.raises(ValueError, match="confirmations"):
        shadow.run_joint_arbiter_shadow(
            tmp_path / "bad_conf",
            max_blocks=2,
            max_requests=20,
            confirmations=bad_conf,
        )


def test_cli_rejects_invalid_confirmations(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as excinfo:
        shadow.main(["--out", str(tmp_path / "bad"), "--confirmations", "2"])
    assert excinfo.value.code == 2


# ---------------------------------------------------------------------------
# 3. Real Compiled liboasis_core Rust Shadow Mode (0-wei exact parity!)
# ---------------------------------------------------------------------------


def test_rust_two_hop_shadow_mode_real_native_lib_zero_wei_parity(tmp_path: Path) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    bridge = FastpathBridge(lib_path=Path(lib_env))
    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    out_dir = tmp_path / "capture_rust"
    replay_out = tmp_path / "replay_rust.json"

    rc = shadow.main(
        [
            "--out",
            str(out_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "0",
            "--rust-two-hop-mode",
            "shadow",
        ],
        http_post=server,
        clock=_make_step_clock(),
        rust_bridge=bridge,
    )
    assert rc == 0

    shadow_doc = json.loads((out_dir / "shadow_report.json").read_bytes())
    rsh_shadow = shadow_doc["summary"]["rust_two_hop_shadow"]
    assert rsh_shadow["blocks_compared"] == 3
    assert rsh_shadow["blocks_exact_zero_wei"] == 3
    assert rsh_shadow["total_mismatches"] == 0
    assert rsh_shadow["max_abs_diff_wei"] == "0"
    assert rsh_shadow["all_zero_wei_matched"] is True

    rc_rep = replay.main(
        [
            "--shadow",
            str(out_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            shadow_doc["config"]["plan"]["plan_sha256"],
            "--out",
            str(replay_out),
        ]
    )
    assert rc_rep == 0
    replay_doc = json.loads(replay_out.read_bytes())
    _assert_no_floats(replay_doc)
    rsh_rep = replay_doc["rust_two_hop_shadow"]
    assert rsh_rep["blocks_exact_zero_wei"] == replay_doc["blocks_verified"] == 3
    assert rsh_rep["total_mismatches"] == 0
    assert rsh_rep["all_zero_wei_matched"] is True


# ---------------------------------------------------------------------------
# 4. Fail-Closed Replay & Faulted Session Tests
# ---------------------------------------------------------------------------


def _run_clean_two_block_capture(tmp_path: Path, name: str = "clean") -> tuple[Path, str]:
    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    out_dir = tmp_path / name
    report = shadow.run_joint_arbiter_shadow(
        out_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=server,
        clock=_make_step_clock(),
    )
    assert report["fault"] is None
    return out_dir, str(report["config"]["plan"]["plan_sha256"])


def test_faulted_session_http_429_stops_one_shot_and_replay_refuses(tmp_path: Path) -> None:
    headers, multicalls, heads = _build_three_block_fixture()
    # Call 1 = eth_chainId, Call 2 = eth_blockNumber, Call 3 = eth_getBlockByNumber,
    # Call 4 = eth_call -> inject HTTP 429 (must NOT retry!).
    server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
        error_on_call={4: (429, b'{"error":"rate limited"}')},
    )
    out_dir = tmp_path / "faulted"
    report = shadow.run_joint_arbiter_shadow(
        out_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=server,
        clock=_make_step_clock(),
    )
    assert report["fault"] is not None
    assert report["fault"]["error_type"] == "RateLimited"
    assert len(server.calls) == 4  # zero automatic retries!

    with pytest.raises(ValueError, match="without fault"):
        replay.replay_joint_arbiter(
            out_dir / "shadow_report.json", report["config"]["plan"]["plan_sha256"]
        )


def test_replay_refuses_tampered_raw_rpc_response(tmp_path: Path) -> None:
    out_dir, plan_sha = _run_clean_two_block_capture(tmp_path, "tamper_rpc")
    rpc_file = out_dir / "rpc" / "004-eth_call.response"
    rpc_file.write_bytes(rpc_file.read_bytes() + b" ")

    with pytest.raises(ValueError, match="evidence digest mismatch"):
        replay.replay_joint_arbiter(out_dir / "shadow_report.json", plan_sha)


def test_replay_refuses_tampered_decision_sha256_even_when_report_resealed(tmp_path: Path) -> None:
    out_dir, plan_sha = _run_clean_two_block_capture(tmp_path, "tamper_decision")
    report_path = out_dir / "shadow_report.json"
    doc = json.loads(report_path.read_bytes())
    doc["blocks"][0]["decision_sha256"] = "0" * 64
    doc["blocks"][0]["arbitration"]["decision_sha256"] = "0" * 64
    resealed = shadow.seal_report(doc)
    report_path.write_bytes(canonical_json(resealed))

    with pytest.raises(ValueError, match="decision seal verification failed"):
        replay.replay_joint_arbiter(report_path, plan_sha)


def test_replay_refuses_tampered_plan_sha256(tmp_path: Path) -> None:
    out_dir, _ = _run_clean_two_block_capture(tmp_path, "tamper_plan")
    wrong_sha = "f" * 64
    with pytest.raises(ValueError, match="plan_sha256 mismatch"):
        replay.replay_joint_arbiter(out_dir / "shadow_report.json", wrong_sha)


def test_live_capture_and_replay_refuse_broken_parent_hash(tmp_path: Path) -> None:
    # Part A: live capture immediately faults ReorgDetected on broken parentHash.
    headers, multicalls, heads = _build_three_block_fixture()
    headers[_BLOCK_BASE + 1]["parentHash"] = _bhash(999_999)
    server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    out_dir = tmp_path / "reorg_live"
    report = shadow.run_joint_arbiter_shadow(
        out_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=server,
        clock=_make_step_clock(),
    )
    assert report["fault"] is not None
    assert report["fault"]["error_type"] == "ReorgDetected"

    # Part B: replay refuses tampered raw header response with broken parentHash even if digests
    # and report_sha256 are re-sealed!
    clean_dir, plan_sha = _run_clean_two_block_capture(tmp_path, "reorg_replay")
    report_path = clean_dir / "shadow_report.json"
    doc = json.loads(report_path.read_bytes())
    # Call 6 is block 1's eth_getBlockByNumber response.
    hdr_entry = doc["evidence"][5]
    assert hdr_entry["method"] == "eth_getBlockByNumber"
    hdr_resp_path = clean_dir / hdr_entry["response_path"]
    hdr_env = json.loads(hdr_resp_path.read_bytes())
    hdr_env["result"]["parentHash"] = _bhash(999_999)
    new_raw = canonical_json(hdr_env)
    hdr_resp_path.write_bytes(new_raw)
    hdr_entry["response_sha256"] = sha256_hex(new_raw)
    doc["blocks"][1]["parent_hash"] = _bhash(999_999)
    report_path.write_bytes(canonical_json(shadow.seal_report(doc)))

    with pytest.raises(ValueError, match="parent-child block hash linkage"):
        replay.replay_joint_arbiter(report_path, plan_sha)


def test_replay_refuses_tampered_rust_shadow_parity_and_report_sha256(tmp_path: Path) -> None:
    out_dir, plan_sha = _run_clean_two_block_capture(tmp_path, "tamper_report_sha")
    report_path = out_dir / "shadow_report.json"

    # 1. Tampered report_sha256
    doc = json.loads(report_path.read_bytes())
    doc["polls_made"] = 999
    report_path.write_bytes(canonical_json(doc))
    with pytest.raises(ValueError, match="report_sha256 verification failed"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 2. Stray rust_shadow_parity while rust_two_hop_mode=off
    out_dir2, plan_sha2 = _run_clean_two_block_capture(tmp_path, "stray_rust")
    report_path2 = out_dir2 / "shadow_report.json"
    doc2 = json.loads(report_path2.read_bytes())
    doc2["blocks"][0]["rust_shadow_parity"] = {"mode": "shadow", "matched": True}
    report_path2.write_bytes(canonical_json(shadow.seal_report(doc2)))
    with pytest.raises(ValueError, match="rust_shadow_parity while rust_two_hop_mode=off"):
        replay.replay_joint_arbiter(report_path2, plan_sha2)


def test_replay_refuses_tampered_rust_shadow_parity_in_shadow_mode(tmp_path: Path) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    out_dir = tmp_path / "tamper_rust_shadow"
    report = shadow.run_joint_arbiter_shadow(
        out_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_two_hop_mode="shadow",
        rust_bridge=FastpathBridge(lib_path=Path(lib_env)),
        http_post=server,
        clock=_make_step_clock(),
    )
    plan_sha = str(report["config"]["plan"]["plan_sha256"])
    report_path = out_dir / "shadow_report.json"
    doc = json.loads(report_path.read_bytes())
    # Forge inconsistent matched=True with max_abs_diff_wei="1" and re-seal report_sha256.
    doc["blocks"][0]["rust_shadow_parity"]["max_abs_diff_wei"] = "1"
    report_path.write_bytes(canonical_json(shadow.seal_report(doc)))

    with pytest.raises(ValueError, match="max_abs_diff_wei"):
        replay.replay_joint_arbiter(report_path, plan_sha)


def test_replay_refuses_float_injection_and_symlink_outputs(tmp_path: Path) -> None:
    out_dir, plan_sha = _run_clean_two_block_capture(tmp_path, "float_test")
    report_path = out_dir / "shadow_report.json"
    raw = report_path.read_text(encoding="utf-8")
    report_path.write_text(raw.replace('"polls_made":2', '"polls_made":2.0'), encoding="utf-8")

    with pytest.raises(ValueError, match="floating-point"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # Symlink refusal on --out in shadow CLI
    target_dir = tmp_path / "real_dir"
    target_dir.mkdir()
    sym_dir = tmp_path / "sym_dir"
    sym_dir.symlink_to(target_dir)
    with pytest.raises(ValueError, match="symlink"):
        shadow.run_joint_arbiter_shadow(sym_dir, max_blocks=2, max_requests=20)

    # Exact Fraction parsing sanity check for stress base fees
    parsed = shadow.parse_stress_base_fees_gwei("0.05,0.3,0.6,2.0")
    assert parsed == (
        ("0.05", 50_000_000),
        ("0.3", 300_000_000),
        ("0.6", 600_000_000),
        ("2.0", 2_000_000_000),
    )
    assert shadow.format_exact_gwei_decimal(Fraction(501_250_000, 1)) == "0.50125"


def test_jsonrpc_32001_one_shot_stop_and_replay_refusals(tmp_path: Path) -> None:
    headers, multicalls, heads = _build_three_block_fixture()
    err_body = canonical_json(
        {"jsonrpc": "2.0", "id": 4, "error": {"code": -32001, "message": "state unavailable"}}
    )
    server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
        error_on_call={4: (200, err_body)},
    )
    out_dir = tmp_path / "rpc_32001"
    report = shadow.run_joint_arbiter_shadow(
        out_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=server,
        clock=_make_step_clock(),
    )
    assert report["fault"] is not None
    assert report["fault"]["error_type"] == "JsonRpcError"
    assert "-32001" in report["fault"]["detail"]
    assert len(server.calls) == 4  # zero automatic retries!

    # Replay refuses tampered plan.json on disk and unaccounted files in rpc/
    clean_dir, plan_sha = _run_clean_two_block_capture(tmp_path, "tamper_plan_file")
    (clean_dir / "plan.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match=r"plan\.json file disagrees"):
        replay.replay_joint_arbiter(clean_dir / "shadow_report.json", plan_sha)

    clean_dir2, plan_sha2 = _run_clean_two_block_capture(tmp_path, "extra_rpc_file")
    (clean_dir2 / "rpc" / "999-extra.response").write_bytes(b"{}")
    with pytest.raises(ValueError, match="unaccounted or missing files in rpc/"):
        replay.replay_joint_arbiter(clean_dir2 / "shadow_report.json", plan_sha2)


def test_multiblock_catchup_and_radar_schema_harmony(tmp_path: Path) -> None:
    headers, multicalls, heads = _build_three_block_fixture()
    # First poll announces b0; second poll jumps to b2 -> observer catches up b1 then b2 cleanly!
    server = _DeterministicRpcServer(
        head_sequence=[heads[0], heads[2]],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    out_dir = tmp_path / "catchup"
    report = shadow.run_joint_arbiter_shadow(
        out_dir,
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=server,
        clock=_make_step_clock(),
    )
    assert report["fault"] is None
    assert [b["block_number"] for b in report["blocks"]] == heads
    assert report["polls_made"] == 2

    replay_doc = replay.replay_joint_arbiter(
        out_dir / "shadow_report.json", report["config"]["plan"]["plan_sha256"]
    )
    _assert_no_floats(replay_doc)
    # Track 3 (run_opportunity_radar.py) schema harmony check: all required top-level keys present.
    required_radar_keys = {
        "schema",
        "report_sha256",
        "blocks_verified",
        "overlap_blocks_count",
        "route_win_counts",
        "family_crossovers",
        "anti_self_bid_ledger",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
    assert required_radar_keys.issubset(replay_doc.keys())
    assert replay_doc["schema"] == "oasis.reth-joint-arbiter-replay.v1"
    assert replay_doc["blocks_verified"] == 3
    assert replay_doc["overlap_blocks_count"] == 3
    assert replay_doc["anti_self_bid_ledger"]["self_bid_collisions_admitted"] == 0
    _assert_isolated(replay_doc)

    # Non-empty output dir refused on shadow; existing file refused on replay CLI.
    existing_out = tmp_path / "existing_replay.json"
    existing_out.write_text("{}", encoding="utf-8")
    rc = replay.main(
        [
            "--shadow",
            str(out_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            report["config"]["plan"]["plan_sha256"],
            "--out",
            str(existing_out),
        ]
    )
    assert rc == 2
    with pytest.raises(FileExistsError, match="new or empty"):
        shadow.run_joint_arbiter_shadow(out_dir, max_blocks=2, max_requests=20)
