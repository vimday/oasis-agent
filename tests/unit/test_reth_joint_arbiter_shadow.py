"""Offline unit and E2E tests for joint Direct + wstETH 2-hop arbiter shadow & replay.

All transports, block headers, Multicall3 responses, and minipool states are 100% synthetic:
zero network calls, zero RPC spending, zero private keys, zero floats.
"""

import json
import os
import shutil
from collections.abc import Callable, Mapping, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import encode as abi_encode

from oasis_agent.fastpath.bridge import FastpathBridge, FastpathUnavailableError
from oasis_agent.fastpath.burn_competition import RETH_TOKEN, TOKENS_BURNED_TOPIC0
from oasis_agent.fastpath.cl_depth_quote import (
    DEFAULT_PROBE_SIZE_RETH_WEI,
    ekubo_tick_to_fixed_sqrt_ratio_x128,
)
from oasis_agent.fastpath.cl_tick_probe import (
    UNIV4_C1ACF514_POOL_ID,
    UNIV4_E8CD99D0_POOL_ID,
)
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    ekubo_to_fixed_x128,
    encode_ekubo_pool_state_word,
)
from oasis_agent.fastpath.opportunity_lifecycle import (
    PoolBlockObservation,
    calibrate_pool_lifecycle,
    verify_lifecycle_model_seal,
)
from oasis_agent.fastpath.reth_burn_arbiter import (
    DEFAULT_DIRECT_EKUBO_GAS,
    DEFAULT_WSTETH_TWO_HOP_GAS,
    GWEI,
    compute_base_fee_crossover_wei,
    verify_decision_seal,
)
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI
from oasis_agent.fastpath.reth_wsteth_hop import (
    ERC20_TRANSFER_TOPIC0,
    ROUTE_CLASS_DIRECT_ETH_RETH,
    ROUTE_CLASS_INVENTORY_ONLY,
    ROUTE_CLASS_WSTETH_TWO_HOP,
    UNIV4_POOL_MANAGER,
    UNIV4_SWAP_TOPIC0,
    WSTETH_TOKEN,
    ZERO_ADDRESS,
)
from oasis_agent.fastpath.reth_wsteth_quoter import (
    CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS,
    EKUBO_ETH_WSTETH_POOL_ID,
    UNIV4_WSTETH_RETH_PRIMARY_LP_FEE,
    UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
    UNIV4_WSTETH_RETH_SECONDARY_LP_FEE,
    UNIV4_WSTETH_RETH_SECONDARY_POOL_ID,
    wsteth_two_hop_ladder_plan,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import replay_reth_joint_arbiter as replay
from scripts import run_opportunity_radar as radar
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
    direct_v4_c1_proto: int = _DIRECT_V4_C1_PROTO,
    direct_v4_c1_liq: int = _DIRECT_V4_C1_LIQ,
    direct_v4_e8_tick: int = _DIRECT_V4_E8_TICK,
    direct_v4_e8_sqrt: int = _DIRECT_V4_E8_SQRT,
    direct_v4_e8_proto: int = _DIRECT_V4_E8_PROTO,
    direct_v4_e8_liq: int = _DIRECT_V4_E8_LIQ,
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
                        _DIRECT_V4_C1_SQRT, _DIRECT_V4_C1_TICK, direct_v4_c1_proto, lp_fee
                    ),
                )
            )
            items.append((True, _u256_word(direct_v4_c1_liq)))
        else:
            assert pid == UNIV4_E8CD99D0_POOL_ID
            items.append(
                (
                    True,
                    _encode_slot0(direct_v4_e8_sqrt, direct_v4_e8_tick, direct_v4_e8_proto, lp_fee),
                )
            )
            items.append((True, _u256_word(direct_v4_e8_liq)))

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
        logs_by_hash: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        receipts_by_tx: Mapping[str, Mapping[str, Any]] | None = None,
        error_on_call: Mapping[int, tuple[int, bytes]] | None = None,
    ) -> None:
        self.head_sequence = list(head_sequence)
        self.head_idx = 0
        self.headers_by_num = {k: dict(v) for k, v in headers_by_num.items()}
        self.multicall_by_hash = dict(multicall_by_hash)
        self.logs_by_hash = (
            {}
            if logs_by_hash is None
            else {k.lower(): [dict(item) for item in v] for k, v in logs_by_hash.items()}
        )
        self.receipts_by_tx = (
            {}
            if receipts_by_tx is None
            else {k.lower(): dict(v) for k, v in receipts_by_tx.items()}
        )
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
        elif method == "eth_getLogs":
            filt = params[0]
            assert isinstance(filt, dict)
            blk_hash = str(filt["blockHash"]).lower()
            result = self.logs_by_hash.get(blk_hash, [])
        elif method == "eth_getTransactionReceipt":
            tx_hash = str(params[0]).lower()
            result = self.receipts_by_tx.get(tx_hash)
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


# ---------------------------------------------------------------------------
# 5. Wave 32 Track 3: Opt-In Lifecycle Calibrated Arbitration & Burn Receipts
# ---------------------------------------------------------------------------

_BURNER_TWO_HOP = "0x" + "44" * 20
_BURNER_DIRECT = "0x" + "55" * 20
_BURNER_INVENTORY = "0x" + "66" * 20
_TX_CALLER = "0x" + "77" * 20


def _addr_topic(addr: str) -> str:
    return "0x" + "00" * 12 + addr[2:].lower()


def _tx_hash(seed: int) -> str:
    return f"0x{seed:064x}"


def _transfer_log(
    token: str,
    src: str,
    dst: str,
    amount: int,
    *,
    log_index: int,
    tx_hash: str,
    tx_index: int,
    block_number: int,
    block_hash: str,
) -> dict[str, Any]:
    return {
        "address": token,
        "topics": [ERC20_TRANSFER_TOPIC0, _addr_topic(src), _addr_topic(dst)],
        "data": "0x" + _u256_word(amount).hex(),
        "logIndex": hex(log_index),
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "removed": False,
    }


def _burn_log(
    burner: str,
    reth_wei: int,
    eth_wei: int,
    ts: int,
    *,
    log_index: int,
    tx_hash: str,
    tx_index: int,
    block_number: int,
    block_hash: str,
) -> dict[str, Any]:
    return {
        "address": RETH_TOKEN,
        "topics": [TOKENS_BURNED_TOPIC0, _addr_topic(burner)],
        "data": "0x" + (_u256_word(reth_wei) + _u256_word(eth_wei) + _u256_word(ts)).hex(),
        "logIndex": hex(log_index),
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "removed": False,
    }


def _ekubo_swap_log(
    sender: str,
    pool_id: str,
    delta0: int,
    delta1: int,
    sqrt_raw: int,
    tick: int,
    liquidity: int,
    *,
    log_index: int,
    tx_hash: str,
    tx_index: int,
    block_number: int,
    block_hash: str,
) -> dict[str, Any]:
    raw_data = (
        bytes.fromhex(sender[2:])
        + bytes.fromhex(pool_id[2:])
        + delta0.to_bytes(16, "big", signed=True)
        + delta1.to_bytes(16, "big", signed=True)
        + sqrt_raw.to_bytes(12, "big")
        + tick.to_bytes(4, "big", signed=True)
        + liquidity.to_bytes(16, "big")
    )
    assert len(raw_data) == 116
    return {
        "address": EKUBO_CORE,
        "topics": [],
        "data": "0x" + raw_data.hex(),
        "logIndex": hex(log_index),
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "removed": False,
    }


def _univ4_swap_log(
    pool_id: str,
    sender: str,
    amount0: int,
    amount1: int,
    sqrt_price: int,
    liquidity: int,
    tick: int,
    fee_pips: int,
    *,
    log_index: int,
    tx_hash: str,
    tx_index: int,
    block_number: int,
    block_hash: str,
) -> dict[str, Any]:
    raw_data = (
        _i256_word(amount0)
        + _i256_word(amount1)
        + _u256_word(sqrt_price)
        + _u256_word(liquidity)
        + _i256_word(tick)
        + _u256_word(fee_pips)
    )
    return {
        "address": UNIV4_POOL_MANAGER,
        "topics": [UNIV4_SWAP_TOPIC0, pool_id, _addr_topic(sender)],
        "data": "0x" + raw_data.hex(),
        "logIndex": hex(log_index),
        "transactionHash": tx_hash,
        "transactionIndex": hex(tx_index),
        "blockNumber": hex(block_number),
        "blockHash": block_hash,
        "removed": False,
    }


def _build_calibrated_slow_decay_model() -> dict[str, Any]:
    """Calibrate a real sealed model where fast Ekubo is 100% stable and slow wstETH decays."""
    observations: list[PoolBlockObservation] = []
    # 24 contiguous blocks:
    # - Direct Ekubo (fast): 100% positive-net survival at lag=1 (10_000 bps), sufficient samples.
    # - wstETH primary (slow): [+, +, -, -] repeating 6 cycles -> 12 lag-1 positive-net opps
    #   (sufficient_samples=True, lag1 survival = 5000 bps) AND 0/10 lag-2 survival (0 bps)!
    # - Other pools intentionally omitted to verify conservative fallback + uncalibrated logging.
    for idx in range(24):
        blk = _BLOCK_BASE - 100 + idx
        observations.append(
            PoolBlockObservation(
                block_number=blk,
                pool_id=EKUBO_ETH_RETH_POOL_ID,
                venue=EKUBO_ETH_RETH_VENUE,
                route_family="direct_single",
                price_wad=1_163_900_000_000_000_000,
                liquidity=_DIRECT_EKUBO_LIQ,
                gross_spread_wei=600_000_000_000_000,
                net_before_bribe_wei=550_000_000_000_000,
            )
        )
        slow_net = 650_000_000_000_000 if (idx % 4) in (0, 1) else -50_000_000_000_000
        observations.append(
            PoolBlockObservation(
                block_number=blk,
                pool_id=UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                venue=f"wsteth_two_hop:{UNIV4_WSTETH_RETH_PRIMARY_POOL_ID[:10]}",
                route_family="wsteth_two_hop",
                price_wad=1_163_400_000_000_000_000 + (idx % 2) * 1_000_000_000_000_000,
                liquidity=_WSTETH_V4_PRIMARY_LIQ,
                gross_spread_wei=slow_net + 50_000_000_000_000,
                net_before_bribe_wei=slow_net,
            )
        )

    model = calibrate_pool_lifecycle(observations, lags=(1, 2, 3, 5), min_samples=10)
    payload = model.to_dict()
    assert verify_lifecycle_model_seal(payload) is True
    ekubo_prof = payload["pools"][EKUBO_ETH_RETH_POOL_ID]
    assert ekubo_prof["sufficient_samples"] is True
    assert ekubo_prof["lag_metrics"]["1"]["survival_net_rate_bps"] == 10_000
    assert payload["pools"][UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]["sufficient_samples"] is True
    assert (
        payload["pools"][UNIV4_WSTETH_RETH_PRIMARY_POOL_ID]["lag_metrics"]["2"][
            "survival_net_rate_bps"
        ]
        == 0
    )
    return payload


def _wrap_as_lifecycle_report(model_payload: Mapping[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema": shadow.LIFECYCLE_REPORT_SCHEMA,
        "chain_id": 1,
        "requests_used": 0,
        "merged_blocks_count": 24,
        "lifecycle_model": dict(model_payload),
        **shadow.authority_flags(),
    }
    return {**body, "report_sha256": sha256_hex(canonical_json(body))}


def _build_burn_receipts_fixture() -> tuple[
    dict[int, dict[str, Any]],
    dict[str, str],
    list[int],
    dict[str, list[dict[str, Any]]],
    dict[str, dict[str, Any]],
]:
    """Build 3 contiguous blocks with wsteth_two_hop, direct_eth_reth, and inventory_only burns."""
    headers, multicalls, heads = _build_three_block_fixture()
    b0, b1, b2 = heads
    h0_hash = headers[b0]["hash"]
    h1_hash = headers[b1]["hash"]
    h2_hash = headers[b2]["hash"]
    ts0 = int(headers[b0]["timestamp"], 16)
    ts1 = int(headers[b1]["timestamp"], 16)

    tx_two_hop = _tx_hash(101)
    tx_direct = _tx_hash(201)
    tx_inventory = _tx_hash(202)

    headers[b0]["transactions"] = [tx_two_hop]
    headers[b1]["transactions"] = [tx_direct, tx_inventory]
    headers[b2]["transactions"] = []

    # Tx 1 (Block 0): verified ETH -> wstETH (Ekubo) -> rETH (UniV4) -> rETH.burn()
    reth_amt = DEFAULT_PROBE_SIZE_RETH_WEI
    wsteth_amt = 96_000_000_000_000_000
    eth_in_two_hop = 116_300_000_000_000_000
    eth_redeemed = 117_000_000_000_000_000

    b0_burn = _burn_log(
        _BURNER_TWO_HOP,
        reth_amt,
        eth_redeemed,
        ts0,
        log_index=5,
        tx_hash=tx_two_hop,
        tx_index=0,
        block_number=b0,
        block_hash=h0_hash,
    )
    rcpt_two_hop: dict[str, Any] = {
        "transactionHash": tx_two_hop,
        "blockNumber": hex(b0),
        "blockHash": h0_hash,
        "transactionIndex": "0x0",
        "status": "0x1",
        "from": _TX_CALLER,
        "to": _BURNER_TWO_HOP,
        "gasUsed": hex(420_000),
        "effectiveGasPrice": hex(60_000_000),
        "logs": [
            _ekubo_swap_log(
                _BURNER_TWO_HOP,
                EKUBO_ETH_WSTETH_POOL_ID,
                eth_in_two_hop,
                -wsteth_amt,
                _WSTETH_EKUBO_RAW,
                _WSTETH_EKUBO_TICK,
                _WSTETH_EKUBO_LIQ,
                log_index=0,
                tx_hash=tx_two_hop,
                tx_index=0,
                block_number=b0,
                block_hash=h0_hash,
            ),
            _transfer_log(
                WSTETH_TOKEN,
                EKUBO_CORE,
                UNIV4_POOL_MANAGER,
                wsteth_amt,
                log_index=1,
                tx_hash=tx_two_hop,
                tx_index=0,
                block_number=b0,
                block_hash=h0_hash,
            ),
            _univ4_swap_log(
                UNIV4_WSTETH_RETH_PRIMARY_POOL_ID,
                _BURNER_TWO_HOP,
                -wsteth_amt,
                reth_amt,
                _WSTETH_V4_PRIMARY_SQRT,
                _WSTETH_V4_PRIMARY_LIQ,
                _WSTETH_V4_PRIMARY_TICK,
                125,
                log_index=2,
                tx_hash=tx_two_hop,
                tx_index=0,
                block_number=b0,
                block_hash=h0_hash,
            ),
            _transfer_log(
                RETH_TOKEN,
                UNIV4_POOL_MANAGER,
                _BURNER_TWO_HOP,
                reth_amt,
                log_index=3,
                tx_hash=tx_two_hop,
                tx_index=0,
                block_number=b0,
                block_hash=h0_hash,
            ),
            _transfer_log(
                RETH_TOKEN,
                _BURNER_TWO_HOP,
                ZERO_ADDRESS,
                reth_amt,
                log_index=4,
                tx_hash=tx_two_hop,
                tx_index=0,
                block_number=b0,
                block_hash=h0_hash,
            ),
            b0_burn,
        ],
    }

    # Tx 2 (Block 1, tx_index 0): direct Ekubo ETH -> rETH burn
    eth_in_direct = 116_400_000_000_000_000
    b1_burn_direct = _burn_log(
        _BURNER_DIRECT,
        reth_amt,
        eth_redeemed,
        ts1,
        log_index=3,
        tx_hash=tx_direct,
        tx_index=0,
        block_number=b1,
        block_hash=h1_hash,
    )
    rcpt_direct: dict[str, Any] = {
        "transactionHash": tx_direct,
        "blockNumber": hex(b1),
        "blockHash": h1_hash,
        "transactionIndex": "0x0",
        "status": "0x1",
        "from": _TX_CALLER,
        "to": _BURNER_DIRECT,
        "gasUsed": hex(190_000),
        "effectiveGasPrice": hex(2_100_000_000),
        "logs": [
            _ekubo_swap_log(
                _BURNER_DIRECT,
                EKUBO_ETH_RETH_POOL_ID,
                eth_in_direct,
                -reth_amt,
                _DIRECT_EKUBO_RAW,
                _DIRECT_EKUBO_TICK,
                _DIRECT_EKUBO_LIQ,
                log_index=0,
                tx_hash=tx_direct,
                tx_index=0,
                block_number=b1,
                block_hash=h1_hash,
            ),
            _transfer_log(
                RETH_TOKEN,
                EKUBO_CORE,
                _BURNER_DIRECT,
                reth_amt,
                log_index=1,
                tx_hash=tx_direct,
                tx_index=0,
                block_number=b1,
                block_hash=h1_hash,
            ),
            _transfer_log(
                RETH_TOKEN,
                _BURNER_DIRECT,
                ZERO_ADDRESS,
                reth_amt,
                log_index=2,
                tx_hash=tx_direct,
                tx_index=0,
                block_number=b1,
                block_hash=h1_hash,
            ),
            b1_burn_direct,
        ],
    }

    # Tx 3 (Block 1, tx_index 1): inventory_only burn with TWO TokensBurned logs in ONE tx
    # to prove unique tx receipt deduplication (1 eth_getTransactionReceipt for 2 burn logs!).
    half_reth = reth_amt // 2
    half_eth = eth_redeemed // 2
    b1_burn_inv_a = _burn_log(
        _BURNER_INVENTORY,
        half_reth,
        half_eth,
        ts1,
        log_index=11,
        tx_hash=tx_inventory,
        tx_index=1,
        block_number=b1,
        block_hash=h1_hash,
    )
    b1_burn_inv_b = _burn_log(
        _BURNER_INVENTORY,
        half_reth,
        half_eth,
        ts1,
        log_index=13,
        tx_hash=tx_inventory,
        tx_index=1,
        block_number=b1,
        block_hash=h1_hash,
    )
    rcpt_inventory: dict[str, Any] = {
        "transactionHash": tx_inventory,
        "blockNumber": hex(b1),
        "blockHash": h1_hash,
        "transactionIndex": "0x1",
        "status": "0x1",
        "from": _TX_CALLER,
        "to": _BURNER_INVENTORY,
        "gasUsed": hex(150_000),
        "effectiveGasPrice": hex(2_050_000_000),
        "logs": [
            _transfer_log(
                RETH_TOKEN,
                _BURNER_INVENTORY,
                ZERO_ADDRESS,
                half_reth,
                log_index=10,
                tx_hash=tx_inventory,
                tx_index=1,
                block_number=b1,
                block_hash=h1_hash,
            ),
            b1_burn_inv_a,
            _transfer_log(
                RETH_TOKEN,
                _BURNER_INVENTORY,
                ZERO_ADDRESS,
                half_reth,
                log_index=12,
                tx_hash=tx_inventory,
                tx_index=1,
                block_number=b1,
                block_hash=h1_hash,
            ),
            b1_burn_inv_b,
        ],
    }

    logs_by_hash = {
        h0_hash: [b0_burn],
        # Intentionally return out-of-order logIndex to test canonical sorting!
        h1_hash: [b1_burn_inv_b, b1_burn_direct, b1_burn_inv_a],
        h2_hash: [],
    }
    receipts_by_tx = {
        tx_two_hop: rcpt_two_hop,
        tx_direct: rcpt_direct,
        tx_inventory: rcpt_inventory,
    }
    return headers, multicalls, heads, logs_by_hash, receipts_by_tx


def test_lifecycle_model_e2e_slow_to_fast_flip_and_zero_flag_replay(tmp_path: Path) -> None:
    model_payload = _build_calibrated_slow_decay_model()
    model_path = tmp_path / "lifecycle_model.json"
    model_path.write_bytes(canonical_json(model_payload))

    report_wrapper = _wrap_as_lifecycle_report(model_payload)
    report_wrapper_path = tmp_path / "lifecycle_report.json"
    report_wrapper_path.write_bytes(canonical_json(report_wrapper))

    headers, multicalls, heads = _build_three_block_fixture()

    # Run 1: standalone oasis.opportunity-lifecycle-model.v1
    server1 = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    out_dir1 = tmp_path / "cap_model"
    replay_out1 = tmp_path / "replay_model.json"
    rc1 = shadow.main(
        [
            "--out",
            str(out_dir1),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "0",
            "--lifecycle-model-json",
            str(model_path),
            "--fast-inclusion-lag-blocks",
            "1",
            "--slow-inclusion-lag-blocks",
            "2",
        ],
        http_post=server1,
        clock=_make_step_clock(),
    )
    assert rc1 == 0

    plan1 = json.loads((out_dir1 / "plan.json").read_bytes())
    shadow1 = json.loads((out_dir1 / "shadow_report.json").read_bytes())
    _assert_no_floats(plan1)
    _assert_no_floats(shadow1)
    _assert_isolated(plan1)
    _assert_isolated(shadow1)

    assert plan1["lifecycle_model_sha256"] == model_payload["model_sha256"]
    assert plan1["fast_inclusion_lag_blocks"] == 1
    assert plan1["slow_inclusion_lag_blocks"] == 2
    assert shadow1["config"]["lifecycle_model_sha256"] == model_payload["model_sha256"]
    assert verify_lifecycle_model_seal(shadow1["config"]["lifecycle_model"]) is True

    # Raw arbitration won wsteth_two_hop on low/mid base-fee blocks (blocks 0 and 2),
    # while calibrated EV flipped ALL slow wins to fast direct_single (slow_to_fast)!
    raw_wins = shadow1["summary"]["route_win_counts"]
    assert raw_wins["wsteth_two_hop"] >= 1
    assert raw_wins["direct_single"] >= 1

    lc = shadow1["summary"]["lifecycle_calibration"]
    _assert_isolated(lc)
    _assert_no_floats(lc)
    assert lc["model_sha256"] == model_payload["model_sha256"]
    assert lc["fast_lag_blocks"] == 1
    assert lc["slow_lag_blocks"] == 2
    assert lc["blocks_evaluated"] == 3
    assert lc["raw_route_win_counts"] == raw_wins
    assert lc["calibrated_route_win_counts"]["direct_single"] == 3
    assert lc["calibrated_route_win_counts"]["wsteth_two_hop"] == 0
    assert lc["slow_to_fast_flips"] == raw_wins["wsteth_two_hop"]
    assert lc["fast_to_slow_flips"] == 0
    assert lc["flip_counts"]["slow_to_fast"] == raw_wins["wsteth_two_hop"]
    assert lc["flip_counts"]["unchanged"] == raw_wins["direct_single"]
    assert sum(lc["flip_counts"].values()) == 3
    # Omitted pools were conservatively floored and explicitly recorded.
    assert UNIV4_C1ACF514_POOL_ID in lc["uncalibrated_pool_occurrences"]
    assert UNIV4_E8CD99D0_POOL_ID in lc["uncalibrated_pool_occurrences"]
    assert UNIV4_WSTETH_RETH_SECONDARY_POOL_ID in lc["uncalibrated_pool_occurrences"]

    for blk in shadow1["blocks"]:
        assert verify_decision_seal(blk["lifecycle_calibrated_decision"]) is True
        assert (
            blk["lifecycle_calibrated_decision_sha256"]
            == blk["lifecycle_calibrated_decision"]["decision_sha256"]
        )
        assert blk["lifecycle_flip_kind"] in shadow.LIFECYCLE_FLIP_KINDS
        assert UNIV4_C1ACF514_POOL_ID in blk["lifecycle_uncalibrated_pools"]

    # Offline zero-RPC replay requires ZERO extra CLI flags (auto-verifies embedded model)!
    rc_rep1 = replay.main(
        [
            "--shadow",
            str(out_dir1 / "shadow_report.json"),
            "--expected-plan-sha256",
            plan1["plan_sha256"],
            "--out",
            str(replay_out1),
        ]
    )
    assert rc_rep1 == 0
    rep1 = json.loads(replay_out1.read_bytes())
    _assert_no_floats(rep1)
    _assert_isolated(rep1)
    assert rep1["requests_used"] == 0
    assert rep1["zero_wei_replay_verified"] is True
    assert rep1["lifecycle_calibration"] == lc
    assert shadow.seal_report(rep1) == rep1

    # Optional external --expected-lifecycle-model-json cross-check ALSO passes (model & report)!
    rep1_ext_model = replay.replay_joint_arbiter(
        out_dir1 / "shadow_report.json",
        plan1["plan_sha256"],
        expected_lifecycle_model_json=model_path,
    )
    assert rep1_ext_model["report_sha256"] == rep1["report_sha256"]
    rep1_ext_report = replay.replay_joint_arbiter(
        out_dir1 / "shadow_report.json",
        plan1["plan_sha256"],
        expected_lifecycle_model_json=report_wrapper_path,
    )
    assert rep1_ext_report["report_sha256"] == rep1["report_sha256"]

    # Radar ingestion harmony check on the calibrated replay artifact!
    radar_ingested = radar._ingest_reth_route_arbiter(replay_out1)
    assert radar_ingested["available"] is True
    assert radar_ingested["blocks_evaluated"] == 3
    _assert_isolated(radar_ingested)

    # Run 2: wrapped oasis.opportunity-lifecycle-report.v1 produces IDENTICAL plan_sha256!
    server2 = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    out_dir2 = tmp_path / "cap_report_wrapper"
    shadow2 = shadow.run_joint_arbiter_shadow(
        out_dir2,
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=0,
        lifecycle_model_json=report_wrapper_path,
        http_post=server2,
        clock=_make_step_clock(),
    )
    assert shadow2["fault"] is None
    assert shadow2["config"]["plan"]["plan_sha256"] == plan1["plan_sha256"]
    assert shadow2["summary"]["lifecycle_calibration"] == lc


def test_lifecycle_model_fail_closed_pre_rpc_and_replay_tamper_rejections(
    tmp_path: Path,
) -> None:
    model_payload = _build_calibrated_slow_decay_model()
    valid_model_path = tmp_path / "valid_model.json"
    valid_model_path.write_bytes(canonical_json(model_payload))

    headers, multicalls, heads = _build_three_block_fixture()

    def _expect_pre_rpc_refusal(bad_path: Path, match: str, **kwargs: Any) -> None:
        server = _DeterministicRpcServer(
            head_sequence=heads[:2],
            headers_by_num=headers,
            multicall_by_hash=multicalls,
        )
        out_dir = tmp_path / f"refuse_{bad_path.stem}_{len(kwargs)}"
        with pytest.raises((ValueError, TypeError), match=match):
            shadow.run_joint_arbiter_shadow(
                out_dir,
                max_blocks=2,
                max_requests=30,
                poll_interval_s=0,
                min_interval_ms=0,
                lifecycle_model_json=bad_path,
                http_post=server,
                clock=_make_step_clock(),
                **kwargs,
            )
        assert server.calls == []
        assert not out_dir.exists()

    # 1. Missing file
    _expect_pre_rpc_refusal(tmp_path / "does_not_exist.json", "missing or symlinked")

    # 2. Symlink file
    sym_model = tmp_path / "symlink_model.json"
    sym_model.symlink_to(valid_model_path)
    _expect_pre_rpc_refusal(sym_model, "symlink")

    # 3. Float injection
    float_model = tmp_path / "float_model.json"
    float_text = valid_model_path.read_text(encoding="utf-8").replace(
        '"min_samples":10', '"min_samples":10.0'
    )
    float_model.write_text(float_text, encoding="utf-8")
    _expect_pre_rpc_refusal(float_model, "floating-point")

    # 4. Tampered model_sha256
    tampered_model = dict(model_payload)
    tampered_model["min_samples"] = 999
    tampered_model_path = tmp_path / "tampered_model.json"
    tampered_model_path.write_bytes(canonical_json(tampered_model))
    _expect_pre_rpc_refusal(tampered_model_path, "seal verification failed")

    # 5. Tampered report_sha256 on lifecycle report wrapper
    bad_report = _wrap_as_lifecycle_report(model_payload)
    bad_report["merged_blocks_count"] = 999
    bad_report_path = tmp_path / "tampered_report.json"
    bad_report_path.write_bytes(canonical_json(bad_report))
    _expect_pre_rpc_refusal(bad_report_path, "report_sha256 verification failed")

    # 6. Unauthorized authority flag even if re-sealed
    unauth_body = {k: v for k, v in model_payload.items() if k != "model_sha256"}
    unauth_body["execution_eligible"] = True
    unauth_body["model_sha256"] = sha256_hex(canonical_json(unauth_body))
    unauth_path = tmp_path / "unauth_model.json"
    unauth_path.write_bytes(canonical_json(unauth_body))
    _expect_pre_rpc_refusal(unauth_path, "execution_eligible must be false")

    # 7. Missing lag in model's calibrated lags (lag 7 not in [1,2,3,5])
    _expect_pre_rpc_refusal(
        valid_model_path,
        "missing slow_inclusion_lag_blocks=7",
        slow_inclusion_lag_blocks=7,
    )

    # 8. Invalid non-positive / bool lag values rejected fail-closed
    _expect_pre_rpc_refusal(valid_model_path, "positive strict int", fast_inclusion_lag_blocks=0)
    _expect_pre_rpc_refusal(valid_model_path, "positive strict int", slow_inclusion_lag_blocks=True)

    # Now produce one valid lifecycle capture and test offline replay tamper rejections!
    server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    clean_dir = tmp_path / "clean_lifecycle"
    rep = shadow.run_joint_arbiter_shadow(
        clean_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        lifecycle_model_json=valid_model_path,
        http_post=server,
        clock=_make_step_clock(),
    )
    plan_sha = str(rep["config"]["plan"]["plan_sha256"])
    report_path = clean_dir / "shadow_report.json"
    orig_bytes = report_path.read_bytes()

    # A. Tampered embedded lifecycle_model (without updating model_sha256), outer report re-sealed.
    doc_a = json.loads(orig_bytes)
    doc_a["config"]["lifecycle_model"]["min_samples"] = 777
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_a)))
    with pytest.raises(ValueError, match="seal verification failed"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # B. Tampered lifecycle_model_sha256 in config (disagrees with embedded model).
    doc_b = json.loads(orig_bytes)
    doc_b["config"]["lifecycle_model_sha256"] = "a" * 64
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_b)))
    with pytest.raises(ValueError, match=r"disagrees with verified lifecycle_model\.model_sha256"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # C. Tampered lifecycle_calibrated_decision seal, outer report re-sealed.
    doc_c = json.loads(orig_bytes)
    doc_c["blocks"][0]["lifecycle_calibrated_decision"]["decision_sha256"] = "0" * 64
    doc_c["blocks"][0]["lifecycle_calibrated_decision_sha256"] = "0" * 64
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_c)))
    with pytest.raises(ValueError, match="lifecycle_calibrated_decision seal verification failed"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # D. Swapped lifecycle_calibrated_decision with valid-seal raw decision -> raw-byte mismatch!
    doc_d = json.loads(orig_bytes)
    doc_d["blocks"][0]["lifecycle_calibrated_decision"] = doc_d["blocks"][0]["arbitration"]
    doc_d["blocks"][0]["lifecycle_calibrated_decision_sha256"] = doc_d["blocks"][0][
        "decision_sha256"
    ]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_d)))
    with pytest.raises(ValueError, match="lifecycle_calibrated_decision_sha256 disagrees"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # E. Tampered lifecycle_flip_kind -> raw-byte mismatch!
    doc_e = json.loads(orig_bytes)
    doc_e["blocks"][0]["lifecycle_flip_kind"] = "fast_to_slow"
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_e)))
    with pytest.raises(ValueError, match="recorded payload disagrees with raw-byte replay"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # F. Mismatched --expected-lifecycle-model-json rejected on clean report!
    report_path.write_bytes(orig_bytes)
    other_model = calibrate_pool_lifecycle([], lags=(1, 2), min_samples=10).to_dict()
    other_model_path = tmp_path / "other_model.json"
    other_model_path.write_bytes(canonical_json(other_model))
    with pytest.raises(ValueError, match="expected_lifecycle_model_json disagrees"):
        replay.replay_joint_arbiter(
            report_path, plan_sha, expected_lifecycle_model_json=other_model_path
        )


def test_capture_burn_receipts_e2e_replay_and_tamper_rejections(tmp_path: Path) -> None:
    headers, multicalls, heads, logs_by_hash, receipts_by_tx = _build_burn_receipts_fixture()
    model_payload = _build_calibrated_slow_decay_model()
    model_path = tmp_path / "combined_model.json"
    model_path.write_bytes(canonical_json(model_payload))

    server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
        logs_by_hash=logs_by_hash,
        receipts_by_tx=receipts_by_tx,
    )
    out_dir = tmp_path / "cap_burns"
    replay_out = tmp_path / "replay_burns.json"

    # Exercise BOTH --capture-burn-receipts AND --lifecycle-model-json together!
    rc = shadow.main(
        [
            "--out",
            str(out_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "50",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "0",
            "--capture-burn-receipts",
            "--lifecycle-model-json",
            str(model_path),
        ],
        http_post=server,
        clock=_make_step_clock(),
    )
    assert rc == 0

    plan_doc = json.loads((out_dir / "plan.json").read_bytes())
    shadow_doc = json.loads((out_dir / "shadow_report.json").read_bytes())
    _assert_no_floats(plan_doc)
    _assert_no_floats(shadow_doc)
    _assert_isolated(plan_doc)
    _assert_isolated(shadow_doc)

    assert plan_doc["capture_burn_receipts"] is True
    assert shadow_doc["config"]["capture_burn_receipts"] is True
    assert shadow_doc["config"]["tokens_burned_topic0"] == TOKENS_BURNED_TOPIC0

    # Verify exact RPC calls: 3 eth_getLogs (1/block) + 3 eth_getTransactionReceipt (1/unique tx,
    # even though tx_inventory emitted 2 TokensBurned logs!).
    logs_calls = [c for c in server.calls if c["method"] == "eth_getLogs"]
    rcpt_calls = [c for c in server.calls if c["method"] == "eth_getTransactionReceipt"]
    assert len(logs_calls) == 3
    assert len(rcpt_calls) == 3
    for idx, call in enumerate(logs_calls):
        blk_hash = headers[heads[idx]]["hash"]
        assert call["params"] == [
            {"blockHash": blk_hash, "address": RETH_TOKEN, "topics": [TOKENS_BURNED_TOPIC0]}
        ]

    # Verify per-block burn logs sorted by logIndex & exact route classifications!
    blk0, blk1, blk2 = shadow_doc["blocks"]
    assert len(blk0["observed_burns"]) == 1
    assert blk0["receipt_route_classes"] == {_tx_hash(101): ROUTE_CLASS_WSTETH_TWO_HOP}
    assert [b["log_index"] for b in blk1["observed_burns"]] == [3, 11, 13]
    assert blk1["receipt_route_classes"] == {
        _tx_hash(201): ROUTE_CLASS_DIRECT_ETH_RETH,
        _tx_hash(202): ROUTE_CLASS_INVENTORY_ONLY,
    }
    assert blk2["observed_burns"] == []
    assert blk2["receipt_route_classes"] == {}

    # Verify run-level burn summary counts
    assert shadow_doc["summary"]["burn_logs_observed"] == 4
    assert shadow_doc["summary"]["burn_receipts_captured"] == 3
    assert shadow_doc["summary"]["burn_route_class_counts"] == {
        ROUTE_CLASS_WSTETH_TWO_HOP: 1,
        ROUTE_CLASS_DIRECT_ETH_RETH: 1,
        ROUTE_CLASS_INVENTORY_ONLY: 1,
        "other_multi_venue": 0,
        "unverified_conservation": 0,
    }

    # Offline zero-RPC replay verifies all raw eth_getLogs & eth_getTransactionReceipt files!
    rc_rep = replay.main(
        [
            "--shadow",
            str(out_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            plan_doc["plan_sha256"],
            "--out",
            str(replay_out),
        ]
    )
    assert rc_rep == 0
    rep_doc = json.loads(replay_out.read_bytes())
    _assert_no_floats(rep_doc)
    _assert_isolated(rep_doc)
    assert rep_doc["requests_used"] == 0
    assert rep_doc["zero_wei_replay_verified"] is True

    brs = rep_doc["burn_receipt_summary"]
    _assert_isolated(brs)
    assert brs["blocks_with_burns"] == 2
    assert brs["burn_logs_observed"] == 4
    assert brs["burn_receipts_captured"] == 3
    assert brs["burn_route_class_counts"] == shadow_doc["summary"]["burn_route_class_counts"]
    assert brs["attributions_summary"]["counts_toward_direct_5bps_gate"] is False
    assert brs["attributions_summary"]["verified_wsteth_two_hop_count"] == 1
    assert len(brs["verified_receipts"]) == 3

    # Radar ingestion harmony check with BOTH lifecycle_calibration & burn_receipt_summary present!
    radar_ingested = radar._ingest_reth_route_arbiter(replay_out)
    assert radar_ingested["available"] is True
    assert radar_ingested["blocks_evaluated"] == 3
    _assert_isolated(radar_ingested)

    # Tamper Test 1: tampered raw eth_getTransactionReceipt response file -> digest mismatch!
    rcpt_entry = next(
        e for e in shadow_doc["evidence"] if e["method"] == "eth_getTransactionReceipt"
    )
    rcpt_resp_path = out_dir / rcpt_entry["response_path"]
    orig_rcpt_bytes = rcpt_resp_path.read_bytes()
    rcpt_resp_path.write_bytes(orig_rcpt_bytes + b" ")
    with pytest.raises(ValueError, match="evidence digest mismatch"):
        replay.replay_joint_arbiter(out_dir / "shadow_report.json", plan_doc["plan_sha256"])
    rcpt_resp_path.write_bytes(orig_rcpt_bytes)

    # Tamper Test 2: tampered receipt blockHash with re-hashed response_sha256 & re-sealed report!
    report_path = out_dir / "shadow_report.json"
    orig_report_bytes = report_path.read_bytes()
    bad_env = json.loads(orig_rcpt_bytes)
    bad_env["result"]["blockHash"] = _bhash(888_888)
    new_rcpt_bytes = canonical_json(bad_env)
    rcpt_resp_path.write_bytes(new_rcpt_bytes)
    tampered_doc = json.loads(orig_report_bytes)
    for ev in tampered_doc["evidence"]:
        if ev["id"] == rcpt_entry["id"]:
            ev["response_sha256"] = sha256_hex(new_rcpt_bytes)
    report_path.write_bytes(canonical_json(shadow.seal_report(tampered_doc)))
    with pytest.raises(ValueError, match="receipt blockHash mismatch"):
        replay.replay_joint_arbiter(report_path, plan_doc["plan_sha256"])
    rcpt_resp_path.write_bytes(orig_rcpt_bytes)
    report_path.write_bytes(orig_report_bytes)

    # Tamper Test 3: live capture faults ReorgDetected if eth_getLogs returns wrong blockHash!
    bad_logs = dict(logs_by_hash)
    bad_log0 = dict(logs_by_hash[headers[heads[0]]["hash"]][0])
    bad_log0["blockHash"] = _bhash(777_777)
    bad_logs[headers[heads[0]]["hash"]] = [bad_log0]
    reorg_server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
        logs_by_hash=bad_logs,
        receipts_by_tx=receipts_by_tx,
    )
    reorg_report = shadow.run_joint_arbiter_shadow(
        tmp_path / "reorg_logs",
        max_blocks=2,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=0,
        capture_burn_receipts=True,
        http_post=reorg_server,
        clock=_make_step_clock(),
    )
    assert reorg_report["fault"] is not None
    assert reorg_report["fault"]["error_type"] == "ReorgDetected"


def test_default_omission_wave30_byte_identical_backward_compatibility(tmp_path: Path) -> None:
    headers, multicalls, heads = _build_three_block_fixture()

    # Exact Wave 30 pre-committed plan body (zero lifecycle or burn-receipt keys).
    stress_base_fees = shadow.parse_stress_base_fees_gwei(shadow.DEFAULT_STRESS_BASE_FEES_GWEI)
    wave30_plan_body: dict[str, Any] = {
        "schema": shadow.PLAN_SCHEMA,
        "chain_id": shadow.CHAIN_ID,
        "confirmations": 0,
        "probe_size_reth_wei": str(DEFAULT_PROBE_SIZE_RETH_WEI),
        "inventory_reth_wei": "0",
        "inventory_refill_cost_bps": 5,
        "light_inventory_enabled": False,
        "haircut_bps_candidates": [10],
        "stress_base_fees": [
            {"base_fee_gwei": label, "base_fee_wei": wei} for label, wei in stress_base_fees
        ],
        "min_net_profit_wei": 1,
        "max_bribe_share_bps": 9_500,
        "max_ticks_per_pool": shadow.DEFAULT_MAX_TICKS_PER_POOL,
        "rust_two_hop_mode": "off",
        "direct_pool_ids": list(shadow.CANONICAL_DIRECT_POOL_IDS),
        "wsteth_leg1_pool_id": EKUBO_ETH_WSTETH_POOL_ID,
        "wsteth_leg2_pool_ids": list(CANONICAL_UNIV4_WSTETH_RETH_POOL_IDS),
        "wsteth_two_hop_plan": wsteth_two_hop_ladder_plan(
            DEFAULT_PROBE_SIZE_RETH_WEI,
            STANDARD_SIZES_WEI,
            max_ticks_per_pool=shadow.DEFAULT_MAX_TICKS_PER_POOL,
        ),
        "gas_defaults": {
            "light_inventory": 144_500,
            "direct_ekubo": 181_900,
            "direct_univ4": 207_000,
            "wsteth_two_hop": 271_555,
            "competitor_wsteth_median": 419_655,
        },
        **shadow.authority_flags(),
    }
    expected_wave30_plan = {
        **wave30_plan_body,
        "plan_sha256": sha256_hex(canonical_json(wave30_plan_body)),
    }
    expected_wave30_plan_bytes = canonical_json(expected_wave30_plan)

    server_a = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    dir_a = tmp_path / "default_a"
    report_a = shadow.run_joint_arbiter_shadow(
        dir_a,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=server_a,
        clock=_make_step_clock(),
    )

    # plan.json and plan_sha256 are 100% byte-identical to Wave 30!
    assert (dir_a / "plan.json").read_bytes() == expected_wave30_plan_bytes
    assert report_a["config"]["plan"]["plan_sha256"] == expected_wave30_plan["plan_sha256"]

    # Zero eth_getLogs or eth_getTransactionReceipt calls when capture_burn_receipts=False.
    methods_called = {c["method"] for c in server_a.calls}
    assert methods_called == {"eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_call"}

    # Zero opt-in keys leaked into config, summary, blocks, or replay output!
    forbidden_opt_in_keys = {
        "lifecycle_model",
        "lifecycle_model_sha256",
        "fast_inclusion_lag_blocks",
        "slow_inclusion_lag_blocks",
        "lifecycle_revert_share_of_miss_bps",
        "lifecycle_calibration",
        "lifecycle_calibrated_decision",
        "lifecycle_calibrated_decision_sha256",
        "lifecycle_flip_kind",
        "lifecycle_uncalibrated_pools",
        "capture_burn_receipts",
        "tokens_burned_topic0",
        "logs_evidence_id",
        "observed_burns",
        "receipt_evidence_ids",
        "receipt_route_classes",
        "burn_logs_observed",
        "burn_receipts_captured",
        "burn_route_class_counts",
        "burn_receipt_summary",
        "rust_direct_mode",
        "rust_direct_parity",
        "rust_direct_shadow",
        "rust_arbiter_mode",
        "rust_arbiter_parity",
        "rust_arbiter_shadow",
        "rust_joint_block_mode",
        "rust_joint_block_parity",
        "rust_joint_block_shadow",
        "rust_joint_verdict_mode",
        "rust_joint_verdict_shadow",
    }
    assert forbidden_opt_in_keys.isdisjoint(report_a["config"].keys())
    assert forbidden_opt_in_keys.isdisjoint(report_a["summary"].keys())
    for blk in report_a["blocks"]:
        assert forbidden_opt_in_keys.isdisjoint(blk.keys())

    replay_a = replay.replay_joint_arbiter(
        dir_a / "shadow_report.json", expected_wave30_plan["plan_sha256"]
    )
    assert forbidden_opt_in_keys.isdisjoint(replay_a.keys())
    assert shadow.seal_report(replay_a) == replay_a

    # Second identical default run (explicitly passing None / False) is 100% byte-identical!
    server_b = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    dir_b = tmp_path / "default_b"
    shadow.run_joint_arbiter_shadow(
        dir_b,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_direct_mode="off",
        rust_arbiter_mode="off",
        rust_joint_block_mode="off",
        rust_joint_verdict_mode="off",
        lifecycle_model_json=None,
        capture_burn_receipts=False,
        http_post=server_b,
        clock=_make_step_clock(),
    )
    assert (dir_b / "plan.json").read_bytes() == (dir_a / "plan.json").read_bytes()
    assert (dir_b / "shadow_report.json").read_bytes() == (
        dir_a / "shadow_report.json"
    ).read_bytes()
    replay_b = replay.replay_joint_arbiter(
        dir_b / "shadow_report.json", expected_wave30_plan["plan_sha256"]
    )
    assert canonical_json(replay_b) == canonical_json(replay_a)

    # Stray opt-in fields on a Wave 30 default capture are refused fail-closed by replay!
    stray_dir = tmp_path / "stray_burn_fields"
    server_c = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    shadow.run_joint_arbiter_shadow(
        stray_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=server_c,
        clock=_make_step_clock(),
    )
    stray_path = stray_dir / "shadow_report.json"
    stray_doc = json.loads(stray_path.read_bytes())
    stray_doc["blocks"][0]["observed_burns"] = []
    stray_path.write_bytes(canonical_json(shadow.seal_report(stray_doc)))
    with pytest.raises(ValueError, match="capture_burn_receipts=False"):
        replay.replay_joint_arbiter(stray_path, expected_wave30_plan["plan_sha256"])


def test_lifecycle_empty_model_conservative_eligible_to_none_and_cli_refusals(
    tmp_path: Path,
) -> None:
    empty_model = calibrate_pool_lifecycle([], lags=(1, 2), min_samples=10).to_dict()
    empty_model_path = tmp_path / "empty_model.json"
    empty_model_path.write_bytes(canonical_json(empty_model))

    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    out_dir = tmp_path / "cap_empty_model"
    report = shadow.run_joint_arbiter_shadow(
        out_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        lifecycle_model_json=empty_model_path,
        http_post=server,
        clock=_make_step_clock(),
    )
    assert report["fault"] is None
    lc = report["summary"]["lifecycle_calibration"]
    assert lc["blocks_evaluated"] == 2
    assert lc["calibrated_route_win_counts"]["none"] == 2
    assert lc["flip_counts"]["eligible_to_none"] == 2
    assert lc["slow_to_fast_flips"] == 0
    assert lc["fast_to_slow_flips"] == 0

    replay_doc = replay.replay_joint_arbiter(
        out_dir / "shadow_report.json", report["config"]["plan"]["plan_sha256"]
    )
    assert replay_doc["lifecycle_calibration"] == lc
    _assert_no_floats(replay_doc)

    # CLI refuses missing lifecycle model with exit code 2 and 0 RPCs.
    rc_missing = shadow.main(
        [
            "--out",
            str(tmp_path / "cli_missing"),
            "--lifecycle-model-json",
            str(tmp_path / "no_such_model.json"),
        ],
        http_post=server,
    )
    assert rc_missing == 2
    assert not (tmp_path / "cli_missing").exists()

    # CLI refuses invalid non-positive lag argument via argparse (SystemExit 2).
    with pytest.raises(SystemExit) as excinfo:
        shadow.main(
            [
                "--out",
                str(tmp_path / "cli_bad_lag"),
                "--fast-inclusion-lag-blocks",
                "0",
            ]
        )
    assert excinfo.value.code == 2


# ---------------------------------------------------------------------------
# 6. Dual-Rust Joint Arbiter Shadow Mode (wsteth_two_hop + reth_arbiter)
# ---------------------------------------------------------------------------


def test_dual_rust_shadow_mode_real_native_lib_zero_wei_and_sha256_parity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._arbitrate_reth_burn_fn is None:
        pytest.skip("compiled liboasis_core lacks oasis_arbitrate_reth_burn_json export")

    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    out_dir = tmp_path / "capture_dual_rust"
    replay_out = tmp_path / "replay_dual_rust.json"

    # Prove single FastpathBridge() initialization when BOTH Rust shadow modes are enabled!
    init_calls = 0
    orig_init = FastpathBridge.__init__

    def _counting_init(self: FastpathBridge, *args: Any, **kwargs: Any) -> None:
        nonlocal init_calls
        init_calls += 1
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(FastpathBridge, "__init__", _counting_init)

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
            "--inventory-reth-wei",
            str(DEFAULT_PROBE_SIZE_RETH_WEI),
            "--rust-two-hop-mode",
            "shadow",
            "--rust-arbiter-mode",
            "shadow",
        ],
        http_post=server,
        clock=_make_step_clock(),
    )
    assert rc == 0
    assert init_calls == 1

    shadow_stdout = json.loads(capsys.readouterr().out.strip())
    assert shadow_stdout["rust_blocks_exact_zero_wei"] == 3
    assert shadow_stdout["rust_total_mismatches"] == 0
    assert shadow_stdout["rust_arbiter_blocks_exact_sha256"] == 3
    assert shadow_stdout["rust_arbiter_total_mismatches"] == 0

    shadow_doc = json.loads((out_dir / "shadow_report.json").read_bytes())
    _assert_no_floats(shadow_doc)
    _assert_isolated(shadow_doc)
    assert shadow_doc["config"]["rust_two_hop_mode"] == "shadow"
    assert shadow_doc["config"]["rust_arbiter_mode"] == "shadow"
    assert shadow_doc["config"]["plan"]["rust_arbiter_mode"] == "shadow"

    expected_parity_keys = {
        "mode",
        "schema",
        "matched",
        "decision_sha256_matched",
        "stress_regimes_compared",
        "stress_regimes_matched",
        "crossovers_compared",
        "crossovers_matched",
        "mismatches",
        "python_arbiter_us",
        "rust_arbiter_us",
    }
    for blk in shadow_doc["blocks"]:
        parity = blk["rust_arbiter_parity"]
        assert set(parity.keys()) == expected_parity_keys
        assert parity["mode"] == "shadow"
        assert parity["schema"] == "oasis.rust-reth-arbiter-eval.v1"
        assert parity["matched"] is True
        assert parity["decision_sha256_matched"] is True
        assert parity["stress_regimes_compared"] == 4
        assert parity["stress_regimes_matched"] == 4
        assert parity["crossovers_compared"] == 3
        assert parity["crossovers_matched"] == 3
        assert parity["mismatches"] == []
        assert type(parity["python_arbiter_us"]) is int and parity["python_arbiter_us"] >= 0
        assert type(parity["rust_arbiter_us"]) is int and parity["rust_arbiter_us"] >= 0

    rsh_shadow = shadow_doc["summary"]["rust_two_hop_shadow"]
    assert rsh_shadow["all_zero_wei_matched"] is True
    assert rsh_shadow["total_mismatches"] == 0

    ra_shadow = shadow_doc["summary"]["rust_arbiter_shadow"]
    _assert_isolated(ra_shadow)
    assert ra_shadow["mode"] == "shadow"
    assert ra_shadow["blocks_compared"] == 3
    assert ra_shadow["blocks_exact_sha256_matched"] == 3
    assert ra_shadow["blocks_mismatched"] == 0
    assert ra_shadow["total_stress_regimes_compared"] == 12
    assert ra_shadow["total_crossovers_compared"] == 9
    assert ra_shadow["total_mismatches"] == 0
    assert ra_shadow["all_exact_sha256_matched"] is True
    assert type(ra_shadow["median_python_us"]) is int
    assert type(ra_shadow["median_rust_us"]) is int
    assert type(ra_shadow["total_python_us"]) is int
    assert type(ra_shadow["total_rust_us"]) is int
    if ra_shadow["total_rust_us"] > 0:
        sr = ra_shadow["speedup_ratio"]
        assert set(sr.keys()) == {"numerator", "denominator"}
        assert type(sr["numerator"]) is int and type(sr["denominator"]) is int
        assert sr["denominator"] > 0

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
    replay_stdout = json.loads(capsys.readouterr().out.strip())
    assert replay_stdout["rust_all_zero_wei_matched"] is True
    assert replay_stdout["rust_arbiter_blocks_exact_sha256"] == 3
    assert replay_stdout["rust_arbiter_total_mismatches"] == 0
    assert replay_stdout["rust_arbiter_all_exact_sha256_matched"] is True

    replay_doc = json.loads(replay_out.read_bytes())
    _assert_no_floats(replay_doc)
    _assert_isolated(replay_doc)
    assert replay_doc["schema"] == "oasis.reth-joint-arbiter-replay.v1"
    assert replay_doc["requests_used"] == 0
    assert replay_doc["overlap_blocks_count"] == replay_doc["blocks_verified"] == 3
    assert replay_doc["rust_two_hop_shadow"]["all_zero_wei_matched"] is True
    assert replay_doc["rust_arbiter_shadow"] == ra_shadow
    assert replay_doc["rust_arbiter_shadow"]["all_exact_sha256_matched"] is True
    for radar_key in (
        "route_win_counts",
        "median_max_bid_capacity_wei",
        "median_policy_max_bribe_wei",
        "base_fee_regime_sweep",
        "family_crossovers",
        "anti_self_bid_ledger",
    ):
        assert radar_key in replay_doc


def test_rust_arbiter_shadow_captures_mock_mismatches_without_mutating_decision(
    tmp_path: Path,
) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._arbitrate_reth_burn_fn is None:
        pytest.skip("compiled liboasis_core lacks oasis_arbitrate_reth_burn_json export")

    class _DivergentArbiterBridge:
        def __init__(self, inner: FastpathBridge) -> None:
            self._inner = inner
            self._calls = 0

        def arbitrate_reth_burn(self, request: Mapping[str, Any]) -> dict[str, Any]:
            resp = self._inner.arbitrate_reth_burn(request)
            call_idx = self._calls
            self._calls += 1
            if call_idx == 0:
                # Inject 1-wei ev_floor_wei drift + forged decision_sha256 on block 0 primary.
                sel = resp["decision"]["selected"]
                assert sel is not None
                sel["ev_floor_wei"] = int(sel["ev_floor_wei"]) + 1
                resp["decision"]["decision_sha256"] = "0" * 64
            elif call_idx == 1:
                # Inject stress regime sha256 mismatch + crossover dominance mismatch on block 1.
                resp["stress_decisions"][0]["decision_sha256"] = "1" * 64
                first_pair = min(resp["family_crossovers"])
                resp["family_crossovers"][first_pair]["dominance"] = "identical"
            return resp

    headers, multicalls, heads = _build_three_block_fixture()

    # Baseline canonical run (rust_arbiter_mode="off") to verify zero mutation of Python outputs.
    ctrl_server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    ctrl_report = shadow.run_joint_arbiter_shadow(
        tmp_path / "ctrl_off",
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=ctrl_server,
        clock=_make_step_clock(),
    )

    div_server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    div_dir = tmp_path / "div_shadow"
    div_report = shadow.run_joint_arbiter_shadow(
        div_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_arbiter_mode="shadow",
        rust_arbiter_bridge=_DivergentArbiterBridge(real_bridge),
        http_post=div_server,
        clock=_make_step_clock(),
    )
    assert div_report["fault"] is None
    _assert_no_floats(div_report)

    # Canonical Python decision / crossovers / stress sweeps remain 100% unmutated!
    for ctrl_blk, div_blk in zip(ctrl_report["blocks"], div_report["blocks"], strict=True):
        assert div_blk["arbitration"] == ctrl_blk["arbitration"]
        assert div_blk["decision_sha256"] == ctrl_blk["decision_sha256"]
        assert div_blk["pair_crossovers"] == ctrl_blk["pair_crossovers"]
        assert div_blk["stress_regime_decisions"] == ctrl_blk["stress_regime_decisions"]

    # Block 0 captured primary 1-wei + decision_sha256 mismatch honestly.
    p0 = div_report["blocks"][0]["rust_arbiter_parity"]
    assert p0["matched"] is False
    assert p0["decision_sha256_matched"] is False
    assert p0["stress_regimes_matched"] == p0["stress_regimes_compared"] == 4
    assert p0["crossovers_matched"] == p0["crossovers_compared"]
    assert len(p0["mismatches"]) == 1
    assert p0["mismatches"][0]["scope"] == "primary"
    assert "decision_sha256" in p0["mismatches"][0]["fields"]
    assert "selected_ev_floor_wei" in p0["mismatches"][0]["fields"]

    # Block 1 captured stress + crossover mismatch honestly.
    p1 = div_report["blocks"][1]["rust_arbiter_parity"]
    assert p1["matched"] is False
    assert p1["decision_sha256_matched"] is True
    assert p1["stress_regimes_matched"] == 3
    assert p1["crossovers_matched"] == p1["crossovers_compared"] - 1
    assert {m["scope"] for m in p1["mismatches"]} == {"stress", "crossover"}

    ra_sum = div_report["summary"]["rust_arbiter_shadow"]
    assert ra_sum["blocks_compared"] == 2
    assert ra_sum["blocks_exact_sha256_matched"] == 0
    assert ra_sum["blocks_mismatched"] == 2
    assert ra_sum["total_mismatches"] == 3
    assert ra_sum["all_exact_sha256_matched"] is False

    # Offline replay accepts the honest un-tampered mismatch report and exits with code 3!
    replay_out = tmp_path / "div_replay.json"
    rc_rep = replay.main(
        [
            "--shadow",
            str(div_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            div_report["config"]["plan"]["plan_sha256"],
            "--out",
            str(replay_out),
        ]
    )
    assert rc_rep == 3
    rep_doc = json.loads(replay_out.read_bytes())
    assert rep_doc["rust_arbiter_shadow"] == ra_sum
    assert rep_doc["rust_arbiter_shadow"]["all_exact_sha256_matched"] is False


def test_rust_arbiter_shadow_fail_closed_validation_and_replay_tamper_rejections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Invalid rust_arbiter_mode rejected fail-closed before any I/O.
    for bad_mode in ("invalid", True, 1, None):
        with pytest.raises(ValueError, match="rust_arbiter_mode"):
            shadow.run_joint_arbiter_shadow(
                tmp_path / f"bad_mode_{bad_mode}",
                max_blocks=2,
                max_requests=20,
                rust_arbiter_mode=bad_mode,  # type: ignore[arg-type]
            )

    # 2. Missing native library or missing arbitrate_reth_burn export fails closed before RPC!
    monkeypatch.setenv("OASIS_CORE_LIB_PATH", str(tmp_path / "missing_liboasis_core.dylib"))
    monkeypatch.delenv("OASIS_FASTPATH_LIB", raising=False)
    missing_dir = tmp_path / "missing_lib_out"
    rc_missing = shadow.main(
        [
            "--out",
            str(missing_dir),
            "--max-blocks",
            "2",
            "--max-requests",
            "20",
            "--rust-arbiter-mode",
            "shadow",
        ]
    )
    assert rc_missing == 2
    assert not missing_dir.exists()

    class _NoArbiterMethod:
        def evaluate_wsteth_two_hop(self, request: Mapping[str, Any]) -> dict[str, Any]:
            raise AssertionError("should not be called")

    with pytest.raises(FastpathUnavailableError, match="arbitrate_reth_burn"):
        shadow.run_joint_arbiter_shadow(
            tmp_path / "no_method",
            max_blocks=2,
            max_requests=20,
            rust_arbiter_mode="shadow",
            rust_bridge=_NoArbiterMethod(),
        )

    # 3. Replay tamper rejections on a valid rust_arbiter_mode="shadow" capture.
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH")
    # Restore real library path from env backup if available via monkeypatch.undo().
    monkeypatch.undo()
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._arbitrate_reth_burn_fn is None:
        pytest.skip("compiled liboasis_core lacks oasis_arbitrate_reth_burn_json export")

    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    cap_dir = tmp_path / "tamper_arb_cap"
    report = shadow.run_joint_arbiter_shadow(
        cap_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_arbiter_mode="shadow",
        rust_bridge=real_bridge,  # exercises reusing rust_bridge even when two-hop is off
        http_post=server,
        clock=_make_step_clock(),
    )
    plan_sha = str(report["config"]["plan"]["plan_sha256"])
    report_path = cap_dir / "shadow_report.json"
    orig_bytes = report_path.read_bytes()

    # 3a. matched=True with non-empty mismatches -> rejected fail-closed!
    doc_a = json.loads(orig_bytes)
    doc_a["blocks"][0]["rust_arbiter_parity"]["mismatches"] = [
        {
            "scope": "primary",
            "target": "primary",
            "fields": ["decision_sha256"],
            "python": {"decision_sha256": "a" * 64},
            "rust": {"decision_sha256": "b" * 64},
        }
    ]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_a)))
    with pytest.raises(ValueError, match=r"primary mismatch count|inconsistent"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3b. matched=True with decision_sha256_matched=False + primary mismatch -> rejected!
    doc_b = json.loads(orig_bytes)
    doc_b["blocks"][0]["rust_arbiter_parity"]["decision_sha256_matched"] = False
    doc_b["blocks"][0]["rust_arbiter_parity"]["mismatches"] = [
        {
            "scope": "primary",
            "target": "primary",
            "fields": ["decision_sha256"],
            "python": {"decision_sha256": "a" * 64},
            "rust": {"decision_sha256": "b" * 64},
        }
    ]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_b)))
    with pytest.raises(ValueError, match=r"matched \(True\) inconsistent"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3c. Missing key in rust_arbiter_parity -> rejected!
    doc_c = json.loads(orig_bytes)
    del doc_c["blocks"][0]["rust_arbiter_parity"]["crossovers_matched"]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_c)))
    with pytest.raises(ValueError, match="missing or unexpected keys"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3d. Bool latency (non-strict int) -> rejected!
    doc_d = json.loads(orig_bytes)
    doc_d["blocks"][0]["rust_arbiter_parity"]["rust_arbiter_us"] = True
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_d)))
    with pytest.raises(ValueError, match="rust_arbiter_us"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3e. Float latency in raw JSON -> rejected!
    doc_e = json.loads(orig_bytes)
    py_us = doc_e["blocks"][0]["rust_arbiter_parity"]["python_arbiter_us"]
    report_path.write_text(
        orig_bytes.decode("utf-8").replace(
            f'"python_arbiter_us":{py_us}', f'"python_arbiter_us":{py_us}.5', 1
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="floating-point"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3f. Tampered summary["rust_arbiter_shadow"] disagrees with recomputation -> rejected!
    doc_f = json.loads(orig_bytes)
    doc_f["summary"]["rust_arbiter_shadow"]["total_python_us"] = (
        doc_f["summary"]["rust_arbiter_shadow"]["total_python_us"] + 1
    )
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_f)))
    with pytest.raises(ValueError, match="summary disagrees"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3g. Stripping config["rust_arbiter_mode"] while plan requires shadow -> rejected!
    doc_g = json.loads(orig_bytes)
    del doc_g["config"]["rust_arbiter_mode"]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_g)))
    with pytest.raises(ValueError, match=r"invalid config\.rust_arbiter_mode"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # Restore valid bytes and confirm clean replay still succeeds.
    report_path.write_bytes(orig_bytes)
    clean_rep = replay.replay_joint_arbiter(report_path, plan_sha)
    assert clean_rep["rust_arbiter_shadow"]["all_exact_sha256_matched"] is True

    # 3h. Native FastpathBridge missing _arbitrate_reth_burn_fn export fails closed before RPC!
    saved_fn = real_bridge._arbitrate_reth_burn_fn
    try:
        real_bridge._arbitrate_reth_burn_fn = None
        with pytest.raises(FastpathUnavailableError, match="oasis_arbitrate_reth_burn_json"):
            shadow.run_joint_arbiter_shadow(
                tmp_path / "missing_arbiter_export",
                max_blocks=2,
                max_requests=20,
                rust_arbiter_mode="shadow",
                rust_bridge=real_bridge,
            )
    finally:
        real_bridge._arbitrate_reth_burn_fn = saved_fn

    # 4. Stray rust_arbiter_parity or rust_arbiter_mode on a default (off) capture -> rejected!
    off_dir, off_plan_sha = _run_clean_two_block_capture(tmp_path, "stray_arb_off")
    off_path = off_dir / "shadow_report.json"
    off_orig = off_path.read_bytes()
    off_doc = json.loads(off_orig)
    off_doc["blocks"][0]["rust_arbiter_parity"] = {"mode": "shadow", "matched": True}
    off_path.write_bytes(canonical_json(shadow.seal_report(off_doc)))
    with pytest.raises(ValueError, match="rust_arbiter_parity while rust_arbiter_mode=off"):
        replay.replay_joint_arbiter(off_path, off_plan_sha)

    off_doc2 = json.loads(off_orig)
    off_doc2["config"]["rust_arbiter_mode"] = "off"
    off_path.write_bytes(canonical_json(shadow.seal_report(off_doc2)))
    with pytest.raises(ValueError, match=r"invalid config\.rust_arbiter_mode"):
        replay.replay_joint_arbiter(off_path, off_plan_sha)


# ---------------------------------------------------------------------------
# 7. Tri-Rust Joint Arbiter Shadow Mode (direct CL depth + wsteth_two_hop + reth_arbiter)
# ---------------------------------------------------------------------------


def _build_tri_rust_boundary_fixture() -> tuple[
    dict[int, dict[str, Any]],
    dict[str, str],
    list[int],
]:
    """3-block fixture exercising quoted + UniV4 protocol_fee + shallow tick boundary + unusable."""
    b0 = _BLOCK_BASE
    b1 = _BLOCK_BASE + 1
    b2 = _BLOCK_BASE + 2

    h0 = _make_header(b0, timestamp=_TS_BASE, base_fee_wei=50_000_000)
    h1 = _make_header(b1, timestamp=_TS_BASE + 12, base_fee_wei=2_000_000_000)
    h2 = _make_header(b2, timestamp=_TS_BASE + 24, base_fee_wei=300_000_000)

    # Real mainnet protocol_fee values: c1acf514 = 4,097,000 ((1000<<12)|1000),
    # e8cd99d0 = 512,125 ((125<<12)|125).
    c1_proto = 4_097_000
    e8_proto = 512_125
    # Real mainnet block 26,694,373 shallow e8cd99d0 state (~0.013 rETH max_in_tick < 0.1 rETH).
    e8_shallow_tick = -1_521
    e8_shallow_sqrt = 73_426_683_810_339_818_845_197_973_707
    e8_shallow_liq = 31_192_864_407_995_508_831

    headers = {b0: h0, b1: h1, b2: h2}
    multicalls = {
        # Block 0: all 3 direct pools quoted with non-zero UniV4 protocol_fee.
        h0["hash"]: _encode_joint_multicall_reply(
            b0,
            direct_v4_c1_proto=c1_proto,
            direct_v4_e8_proto=e8_proto,
        ),
        # Block 1: e8cd99d0 crosses active single-tick boundary (multi_tick_boundary),
        # while Ekubo 0x964a1828 & UniV4 0xc1acf514 quote at 0-wei exact parity!
        h1["hash"]: _encode_joint_multicall_reply(
            b1,
            direct_v4_c1_proto=c1_proto,
            direct_v4_e8_tick=e8_shallow_tick,
            direct_v4_e8_sqrt=e8_shallow_sqrt,
            direct_v4_e8_proto=e8_proto,
            direct_v4_e8_liq=e8_shallow_liq,
        ),
        # Block 2: e8cd99d0 has zero liquidity (pool_unusable on both Python & Rust).
        h2["hash"]: _encode_joint_multicall_reply(
            b2,
            direct_v4_c1_proto=c1_proto,
            direct_v4_e8_proto=e8_proto,
            direct_v4_e8_liq=0,
        ),
    }
    return headers, multicalls, [b0, b1, b2]


def test_tri_rust_shadow_mode_real_native_lib_zero_wei_parity_and_tick_boundary(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if (
        real_bridge._eval_cl_depth_fn is None
        or real_bridge._eval_wsteth_two_hop_fn is None
        or real_bridge._arbitrate_reth_burn_fn is None
    ):
        pytest.skip("compiled liboasis_core lacks full Tri-Rust exports")

    headers, multicalls, heads = _build_tri_rust_boundary_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    out_dir = tmp_path / "capture_tri_rust"
    replay_out = tmp_path / "replay_tri_rust.json"

    # Prove ONE single FastpathBridge() initialization across ALL THREE Rust shadow modes!
    init_calls = 0
    orig_init = FastpathBridge.__init__

    def _counting_init(self: FastpathBridge, *args: Any, **kwargs: Any) -> None:
        nonlocal init_calls
        init_calls += 1
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(FastpathBridge, "__init__", _counting_init)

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
            "--inventory-reth-wei",
            str(DEFAULT_PROBE_SIZE_RETH_WEI),
            "--rust-direct-mode",
            "shadow",
            "--rust-two-hop-mode",
            "shadow",
            "--rust-arbiter-mode",
            "shadow",
        ],
        http_post=server,
        clock=_make_step_clock(),
    )
    assert rc == 0
    assert init_calls == 1

    shadow_stdout = json.loads(capsys.readouterr().out.strip())
    assert shadow_stdout["rust_direct_blocks_exact_zero_wei"] == 3
    assert shadow_stdout["rust_direct_total_mismatches"] == 0
    assert shadow_stdout["rust_blocks_exact_zero_wei"] == 3
    assert shadow_stdout["rust_total_mismatches"] == 0
    assert shadow_stdout["rust_arbiter_blocks_exact_sha256"] == 3
    assert shadow_stdout["rust_arbiter_total_mismatches"] == 0

    shadow_doc = json.loads((out_dir / "shadow_report.json").read_bytes())
    _assert_no_floats(shadow_doc)
    _assert_isolated(shadow_doc)
    assert shadow_doc["config"]["rust_direct_mode"] == "shadow"
    assert shadow_doc["config"]["plan"]["rust_direct_mode"] == "shadow"
    assert shadow_doc["config"]["rust_two_hop_mode"] == "shadow"
    assert shadow_doc["config"]["rust_arbiter_mode"] == "shadow"

    # Confirm Block 0 quoted all 3, Block 1 hit multi_tick_boundary on e8cd99d0,
    # and Block 2 hit pool_unusable on e8cd99d0 — all with 0-wei exact Rust parity!
    b0_e8 = next(
        q
        for q in shadow_doc["blocks"][0]["direct_quotes"]
        if q["pool_id"] == UNIV4_E8CD99D0_POOL_ID
    )
    b1_e8 = next(
        q
        for q in shadow_doc["blocks"][1]["direct_quotes"]
        if q["pool_id"] == UNIV4_E8CD99D0_POOL_ID
    )
    b2_e8 = next(
        q
        for q in shadow_doc["blocks"][2]["direct_quotes"]
        if q["pool_id"] == UNIV4_E8CD99D0_POOL_ID
    )
    assert b0_e8["status"] == "quoted"
    assert b1_e8["status"] == "multi_tick_boundary"
    assert b2_e8["status"] == "pool_unusable"

    expected_direct_parity_keys = {
        "mode",
        "schema",
        "pools_compared",
        "pools_exact_zero_wei",
        "mismatches_count",
        "max_abs_diff_wei",
        "all_zero_wei_matched",
        "python_direct_us",
        "rust_direct_us",
        "mismatches",
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    }
    for blk in shadow_doc["blocks"]:
        parity = blk["rust_direct_parity"]
        assert set(parity.keys()) == expected_direct_parity_keys
        _assert_isolated(parity)
        assert parity["mode"] == "shadow"
        assert parity["schema"] == "oasis.rust-cl-depth-eval.v1"
        assert parity["pools_compared"] == 3
        assert parity["pools_exact_zero_wei"] == 3
        assert parity["mismatches_count"] == 0
        assert parity["max_abs_diff_wei"] == "0"
        assert parity["all_zero_wei_matched"] is True
        assert parity["mismatches"] == []
        assert type(parity["python_direct_us"]) is int and parity["python_direct_us"] >= 0
        assert type(parity["rust_direct_us"]) is int and parity["rust_direct_us"] >= 0

    rd_shadow = shadow_doc["summary"]["rust_direct_shadow"]
    _assert_isolated(rd_shadow)
    assert rd_shadow["mode"] == "shadow"
    assert rd_shadow["blocks_compared"] == 3
    assert rd_shadow["blocks_exact_zero_wei"] == 3
    assert rd_shadow["blocks_mismatched"] == 0
    assert rd_shadow["total_pools_compared"] == 9
    assert rd_shadow["total_mismatches"] == 0
    assert rd_shadow["max_abs_diff_wei"] == "0"
    assert rd_shadow["all_zero_wei_matched"] is True
    assert type(rd_shadow["median_python_us"]) is int
    assert type(rd_shadow["median_rust_us"]) is int
    assert type(rd_shadow["total_python_us"]) is int
    assert type(rd_shadow["total_rust_us"]) is int
    if rd_shadow["total_rust_us"] > 0:
        sr = rd_shadow["speedup_ratio"]
        assert set(sr.keys()) == {"numerator", "denominator"}
        assert type(sr["numerator"]) is int and type(sr["denominator"]) is int
        assert sr["denominator"] > 0

    assert shadow_doc["summary"]["rust_two_hop_shadow"]["all_zero_wei_matched"] is True
    assert shadow_doc["summary"]["rust_arbiter_shadow"]["all_exact_sha256_matched"] is True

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
    replay_stdout = json.loads(capsys.readouterr().out.strip())
    assert replay_stdout["rust_direct_all_zero_wei_matched"] is True
    assert replay_stdout["rust_direct_blocks_exact_zero_wei"] == 3
    assert replay_stdout["rust_direct_total_mismatches"] == 0
    assert replay_stdout["rust_all_zero_wei_matched"] is True
    assert replay_stdout["rust_arbiter_all_exact_sha256_matched"] is True

    replay_doc = json.loads(replay_out.read_bytes())
    _assert_no_floats(replay_doc)
    _assert_isolated(replay_doc)
    assert replay_doc["schema"] == "oasis.reth-joint-arbiter-replay.v1"
    assert replay_doc["requests_used"] == 0
    assert replay_doc["overlap_blocks_count"] == replay_doc["blocks_verified"] == 3
    assert replay_doc["rust_direct_shadow"] == rd_shadow
    assert replay_doc["rust_two_hop_shadow"]["all_zero_wei_matched"] is True
    assert replay_doc["rust_arbiter_shadow"]["all_exact_sha256_matched"] is True


def test_rust_direct_shadow_captures_mock_mismatches_without_mutating_quotes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._eval_cl_depth_fn is None:
        pytest.skip("compiled liboasis_core lacks oasis_evaluate_cl_depth_json export")

    class _DivergentDirectBridge:
        def __init__(self, inner: FastpathBridge) -> None:
            self._inner = inner
            self._calls = 0

        def evaluate_cl_depth(self, request: Mapping[str, Any]) -> dict[str, Any]:
            resp = self._inner.evaluate_cl_depth(request)
            call_idx = self._calls
            self._calls += 1
            quotes = resp["ladder"][0]["quotes"]
            if call_idx == 0:
                # Inject 1-wei drift on Ekubo direct pool on block 0.
                for q in quotes:
                    if q["venue"] == EKUBO_ETH_RETH_VENUE:
                        assert q["eth_in_wei"] is not None
                        q["eth_in_wei"] = int(q["eth_in_wei"]) + 1
            elif call_idx == 1:
                # Flip UniV4 c1acf514 to crossing boundary AND drop e8cd99d0 on block 1.
                filtered: list[dict[str, Any]] = []
                for q in quotes:
                    if q["venue"] == shadow.UNIV4_DIRECT_C1ACF514_VENUE:
                        q["executable_in_active_tick"] = False
                        q["crosses_active_tick"] = True
                        q["eth_in_wei"] = None
                        q["eth_in_no_fee_wei"] = None
                        q["effective_cost_wad"] = None
                        q["price_impact_bps"] = None
                        q["spread_bps"] = None
                        q["sqrt_price_next"] = None
                        filtered.append(q)
                    elif q["venue"] != shadow.UNIV4_DIRECT_E8CD99D0_VENUE:
                        filtered.append(q)
                resp["ladder"][0]["quotes"] = filtered
            return resp

    headers, multicalls, heads = _build_three_block_fixture()

    # Baseline canonical run (rust_direct_mode="off") to verify zero mutation of Python outputs.
    ctrl_server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    ctrl_report = shadow.run_joint_arbiter_shadow(
        tmp_path / "direct_ctrl_off",
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=ctrl_server,
        clock=_make_step_clock(),
    )

    div_server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    div_dir = tmp_path / "direct_div_shadow"
    div_report = shadow.run_joint_arbiter_shadow(
        div_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_direct_mode="shadow",
        rust_direct_bridge=_DivergentDirectBridge(real_bridge),
        http_post=div_server,
        clock=_make_step_clock(),
    )
    assert div_report["fault"] is None
    _assert_no_floats(div_report)

    # Canonical Python direct_quotes, arbitration, and decision_sha256 remain 100% unmutated!
    for ctrl_blk, div_blk in zip(ctrl_report["blocks"], div_report["blocks"], strict=True):
        assert div_blk["direct_quotes"] == ctrl_blk["direct_quotes"]
        assert div_blk["arbitration"] == ctrl_blk["arbitration"]
        assert div_blk["decision_sha256"] == ctrl_blk["decision_sha256"]

    # Block 0 captured exact 1-wei drift on Ekubo direct pool.
    p0 = div_report["blocks"][0]["rust_direct_parity"]
    assert p0["pools_compared"] == 3
    assert p0["pools_exact_zero_wei"] == 2
    assert p0["mismatches_count"] == 1
    assert p0["max_abs_diff_wei"] == "1"
    assert p0["all_zero_wei_matched"] is False
    assert p0["mismatches"][0]["pool_id"] == EKUBO_ETH_RETH_POOL_ID
    assert p0["mismatches"][0]["fields"] == ["eth_in_wei"]
    assert p0["mismatches"][0]["max_abs_diff_wei"] == "1"

    # Block 1 captured c1acf514 boundary status flip + dropped e8cd99d0 pool.
    p1 = div_report["blocks"][1]["rust_direct_parity"]
    assert p1["pools_compared"] == 3
    assert p1["pools_exact_zero_wei"] == 1
    assert p1["mismatches_count"] == 2
    assert p1["max_abs_diff_wei"] == "0"
    assert p1["all_zero_wei_matched"] is False
    assert {m["pool_id"] for m in p1["mismatches"]} == {
        UNIV4_C1ACF514_POOL_ID,
        UNIV4_E8CD99D0_POOL_ID,
    }
    by_pid = {m["pool_id"]: m for m in p1["mismatches"]}
    assert by_pid[UNIV4_C1ACF514_POOL_ID]["rust"]["status"] == "multi_tick_boundary"
    assert by_pid[UNIV4_E8CD99D0_POOL_ID]["rust"]["status"] == "pool_unusable"

    rd_sum = div_report["summary"]["rust_direct_shadow"]
    assert rd_sum["blocks_compared"] == 2
    assert rd_sum["blocks_exact_zero_wei"] == 0
    assert rd_sum["blocks_mismatched"] == 2
    assert rd_sum["total_pools_compared"] == 6
    assert rd_sum["total_mismatches"] == 3
    assert rd_sum["max_abs_diff_wei"] == "1"
    assert rd_sum["all_zero_wei_matched"] is False

    # Offline replay accepts honest un-tampered mismatch report and exits with code 3!
    replay_out = tmp_path / "direct_div_replay.json"
    rc_rep = replay.main(
        [
            "--shadow",
            str(div_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            div_report["config"]["plan"]["plan_sha256"],
            "--out",
            str(replay_out),
        ]
    )
    assert rc_rep == 3
    rep_stdout = json.loads(capsys.readouterr().out.strip())
    assert rep_stdout["rust_direct_all_zero_wei_matched"] is False
    assert rep_stdout["rust_direct_blocks_exact_zero_wei"] == 0
    assert rep_stdout["rust_direct_total_mismatches"] == 3
    rep_doc = json.loads(replay_out.read_bytes())
    assert rep_doc["rust_direct_shadow"] == rd_sum
    assert rep_doc["rust_direct_shadow"]["all_zero_wei_matched"] is False


def test_rust_direct_shadow_fail_closed_validation_and_replay_tamper_rejections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Invalid rust_direct_mode rejected fail-closed before any I/O.
    for bad_mode in ("invalid", True, 1, None):
        with pytest.raises(ValueError, match="rust_direct_mode"):
            shadow.run_joint_arbiter_shadow(
                tmp_path / f"bad_direct_mode_{bad_mode}",
                max_blocks=2,
                max_requests=20,
                rust_direct_mode=bad_mode,  # type: ignore[arg-type]
            )

    # 2. Missing native library fails closed BEFORE creating out_dir or issuing any RPC!
    monkeypatch.setenv("OASIS_CORE_LIB_PATH", str(tmp_path / "missing_liboasis_core.dylib"))
    monkeypatch.delenv("OASIS_FASTPATH_LIB", raising=False)
    missing_dir = tmp_path / "missing_direct_lib_out"
    rc_missing = shadow.main(
        [
            "--out",
            str(missing_dir),
            "--max-blocks",
            "2",
            "--max-requests",
            "20",
            "--rust-direct-mode",
            "shadow",
        ]
    )
    assert rc_missing == 2
    assert not missing_dir.exists()

    class _NoDirectMethod:
        def evaluate_wsteth_two_hop(self, request: Mapping[str, Any]) -> dict[str, Any]:
            raise AssertionError("should not be called")

    with pytest.raises(FastpathUnavailableError, match="evaluate_cl_depth"):
        shadow.run_joint_arbiter_shadow(
            tmp_path / "no_direct_method",
            max_blocks=2,
            max_requests=20,
            rust_direct_mode="shadow",
            rust_bridge=_NoDirectMethod(),
        )

    # 3. Replay tamper rejections on a valid rust_direct_mode="shadow" capture.
    monkeypatch.undo()
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._eval_cl_depth_fn is None:
        pytest.skip("compiled liboasis_core lacks oasis_evaluate_cl_depth_json export")

    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    cap_dir = tmp_path / "tamper_direct_cap"
    report = shadow.run_joint_arbiter_shadow(
        cap_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_direct_mode="shadow",
        rust_bridge=real_bridge,  # exercises reusing rust_bridge even when two-hop/arbiter off
        http_post=server,
        clock=_make_step_clock(),
    )
    plan_sha = str(report["config"]["plan"]["plan_sha256"])
    report_path = cap_dir / "shadow_report.json"
    orig_bytes = report_path.read_bytes()

    # 3a. all_zero_wei_matched=True with non-empty mismatches -> rejected fail-closed!
    doc_a = json.loads(orig_bytes)
    doc_a["blocks"][0]["rust_direct_parity"]["mismatches_count"] = 1
    doc_a["blocks"][0]["rust_direct_parity"]["pools_exact_zero_wei"] = 2
    doc_a["blocks"][0]["rust_direct_parity"]["max_abs_diff_wei"] = "1"
    ek_quote = next(
        q for q in doc_a["blocks"][0]["direct_quotes"] if q["pool_id"] == EKUBO_ETH_RETH_POOL_ID
    )
    ek_eth_str = str(ek_quote["eth_in_wei"])
    doc_a["blocks"][0]["rust_direct_parity"]["mismatches"] = [
        {
            "pool_id": EKUBO_ETH_RETH_POOL_ID,
            "venue": EKUBO_ETH_RETH_VENUE,
            "fields": ["eth_in_wei"],
            "max_abs_diff_wei": "1",
            "python": {"eth_in_wei": ek_eth_str},
            "rust": {"eth_in_wei": str(int(ek_eth_str, 10) + 1)},
        }
    ]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_a)))
    with pytest.raises(ValueError, match=r"all_zero_wei_matched \(True\) inconsistent"):
        replay.replay_joint_arbiter(report_path, plan_sha)
    # CLI exits 2 on tampered report!
    assert (
        replay.main(
            [
                "--shadow",
                str(report_path),
                "--expected-plan-sha256",
                plan_sha,
                "--out",
                str(tmp_path / "tamper_cli_out.json"),
            ]
        )
        == 2
    )

    # 3b. Counter mismatch (pools_exact_zero_wei + mismatches_count != pools_compared) -> rejected!
    doc_b = json.loads(orig_bytes)
    doc_b["blocks"][0]["rust_direct_parity"]["pools_exact_zero_wei"] = 2
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_b)))
    with pytest.raises(ValueError, match="pools_exact_zero_wei"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3c. Forged python side in mismatch disagreeing with raw-byte direct_quotes -> rejected!
    doc_c = json.loads(orig_bytes)
    doc_c["blocks"][0]["rust_direct_parity"]["all_zero_wei_matched"] = False
    doc_c["blocks"][0]["rust_direct_parity"]["mismatches_count"] = 1
    doc_c["blocks"][0]["rust_direct_parity"]["pools_exact_zero_wei"] = 2
    doc_c["blocks"][0]["rust_direct_parity"]["max_abs_diff_wei"] = "1"
    doc_c["blocks"][0]["rust_direct_parity"]["mismatches"] = [
        {
            "pool_id": EKUBO_ETH_RETH_POOL_ID,
            "venue": EKUBO_ETH_RETH_VENUE,
            "fields": ["eth_in_wei"],
            "max_abs_diff_wei": "1",
            "python": {"eth_in_wei": "100"},
            "rust": {"eth_in_wei": "101"},
        }
    ]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_c)))
    with pytest.raises(ValueError, match="disagrees with raw-byte recomputed eth_in_wei"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3d. Missing key in rust_direct_parity -> rejected!
    doc_d = json.loads(orig_bytes)
    del doc_d["blocks"][0]["rust_direct_parity"]["pools_exact_zero_wei"]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_d)))
    with pytest.raises(ValueError, match="missing or unexpected keys"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3e. Bool latency (non-strict int) -> rejected!
    doc_e = json.loads(orig_bytes)
    doc_e["blocks"][0]["rust_direct_parity"]["rust_direct_us"] = True
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_e)))
    with pytest.raises(ValueError, match="rust_direct_us"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3f. Float latency in raw JSON -> rejected!
    doc_f = json.loads(orig_bytes)
    py_us = doc_f["blocks"][0]["rust_direct_parity"]["python_direct_us"]
    report_path.write_text(
        orig_bytes.decode("utf-8").replace(
            f'"python_direct_us":{py_us}', f'"python_direct_us":{py_us}.5', 1
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="floating-point"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3g. Tampered authority flag inside rust_direct_parity -> rejected!
    doc_g = json.loads(orig_bytes)
    doc_g["blocks"][0]["rust_direct_parity"]["execution_eligible"] = True
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_g)))
    with pytest.raises(ValueError, match="execution_eligible"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3h. Tampered summary["rust_direct_shadow"] disagrees with recomputation -> rejected!
    doc_h = json.loads(orig_bytes)
    doc_h["summary"]["rust_direct_shadow"]["total_python_us"] = (
        doc_h["summary"]["rust_direct_shadow"]["total_python_us"] + 1
    )
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_h)))
    with pytest.raises(ValueError, match="summary disagrees"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3i. Stripping config["rust_direct_mode"] while plan requires shadow -> rejected!
    doc_i = json.loads(orig_bytes)
    del doc_i["config"]["rust_direct_mode"]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_i)))
    with pytest.raises(ValueError, match=r"invalid config\.rust_direct_mode"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # Restore valid bytes and confirm clean replay still succeeds.
    report_path.write_bytes(orig_bytes)
    clean_rep = replay.replay_joint_arbiter(report_path, plan_sha)
    assert clean_rep["rust_direct_shadow"]["all_zero_wei_matched"] is True

    # 3j. Native FastpathBridge missing _eval_cl_depth_fn export fails closed before RPC!
    saved_fn = real_bridge._eval_cl_depth_fn
    try:
        real_bridge._eval_cl_depth_fn = None
        with pytest.raises(FastpathUnavailableError, match="oasis_evaluate_cl_depth_json"):
            shadow.run_joint_arbiter_shadow(
                tmp_path / "missing_direct_export",
                max_blocks=2,
                max_requests=20,
                rust_direct_mode="shadow",
                rust_bridge=real_bridge,
            )
    finally:
        real_bridge._eval_cl_depth_fn = saved_fn

    # 4. Stray rust_direct_parity / rust_direct_shadow / rust_direct_mode="off" on default capture!
    off_dir, off_plan_sha = _run_clean_two_block_capture(tmp_path, "stray_direct_off")
    off_path = off_dir / "shadow_report.json"
    off_orig = off_path.read_bytes()

    off_doc = json.loads(off_orig)
    off_doc["blocks"][0]["rust_direct_parity"] = {"mode": "shadow", "all_zero_wei_matched": True}
    off_path.write_bytes(canonical_json(shadow.seal_report(off_doc)))
    with pytest.raises(ValueError, match="rust_direct_parity while rust_direct_mode=off"):
        replay.replay_joint_arbiter(off_path, off_plan_sha)

    off_doc2 = json.loads(off_orig)
    off_doc2["summary"]["rust_direct_shadow"] = {
        "mode": "shadow",
        "all_zero_wei_matched": True,
        **shadow.authority_flags(),
    }
    off_path.write_bytes(canonical_json(shadow.seal_report(off_doc2)))
    with pytest.raises(ValueError, match="rust_direct_shadow while rust_direct_mode=off"):
        replay.replay_joint_arbiter(off_path, off_plan_sha)

    off_doc3 = json.loads(off_orig)
    off_doc3["config"]["rust_direct_mode"] = "off"
    off_path.write_bytes(canonical_json(shadow.seal_report(off_doc3)))
    with pytest.raises(ValueError, match=r"invalid config\.rust_direct_mode"):
        replay.replay_joint_arbiter(off_path, off_plan_sha)


# ---------------------------------------------------------------------------
# Wave 37 Track 1: Single-FFI Unified Joint-Block Shadow Parity & Replay
# ---------------------------------------------------------------------------


def test_rust_joint_block_shadow_solo_and_quad_rust_real_native_lib_e2e(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if (
        real_bridge._eval_cl_depth_fn is None
        or real_bridge._eval_wsteth_two_hop_fn is None
        or real_bridge._arbitrate_reth_burn_fn is None
        or real_bridge._eval_reth_joint_block_fn is None
    ):
        pytest.skip("compiled liboasis_core lacks full Quad-Rust exports")

    headers, multicalls, heads = _build_tri_rust_boundary_fixture()

    init_calls = 0
    orig_init = FastpathBridge.__init__

    def _counting_init(self: FastpathBridge, *args: Any, **kwargs: Any) -> None:
        nonlocal init_calls
        init_calls += 1
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(FastpathBridge, "__init__", _counting_init)

    # 1. Solo --rust-joint-block-mode shadow E2E (1 unified FFI call per block).
    solo_server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    solo_dir = tmp_path / "capture_joint_block_solo"
    solo_replay_out = tmp_path / "replay_joint_block_solo.json"

    rc_solo = shadow.main(
        [
            "--out",
            str(solo_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "0",
            "--inventory-reth-wei",
            str(DEFAULT_PROBE_SIZE_RETH_WEI),
            "--rust-joint-block-mode",
            "shadow",
        ],
        http_post=solo_server,
        clock=_make_step_clock(),
    )
    assert rc_solo == 0
    assert init_calls == 1

    solo_stdout = json.loads(capsys.readouterr().out.strip())
    assert solo_stdout["rust_joint_block_blocks_all_exact"] == 3
    assert solo_stdout["rust_joint_block_total_mismatches"] == 0
    assert "rust_direct_blocks_exact_zero_wei" not in solo_stdout
    assert "rust_blocks_exact_zero_wei" not in solo_stdout
    assert "rust_arbiter_blocks_exact_sha256" not in solo_stdout

    solo_doc = json.loads((solo_dir / "shadow_report.json").read_bytes())
    _assert_no_floats(solo_doc)
    _assert_isolated(solo_doc)
    assert solo_doc["config"]["rust_joint_block_mode"] == "shadow"
    assert solo_doc["config"]["plan"]["rust_joint_block_mode"] == "shadow"
    assert "rust_direct_mode" not in solo_doc["config"]
    assert "rust_arbiter_mode" not in solo_doc["config"]
    assert solo_doc["config"]["rust_two_hop_mode"] == "off"

    expected_parity_keys = {
        "mode",
        "schema",
        "all_exact_matched",
        "lifecycle_calibrated",
        "direct_pools_compared",
        "direct_pools_exact_zero_wei",
        "direct_max_abs_diff_wei",
        "two_hop_rungs_compared",
        "two_hop_rungs_exact_zero_wei",
        "two_hop_max_abs_diff_wei",
        "decision_sha256_matched",
        "stress_regimes_compared",
        "stress_regimes_matched",
        "crossovers_compared",
        "crossovers_matched",
        "mismatches_count",
        "python_joint_block_us",
        "rust_joint_block_us",
        "mismatches",
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    }
    for blk in solo_doc["blocks"]:
        parity = blk["rust_joint_block_parity"]
        assert set(parity.keys()) == expected_parity_keys
        _assert_isolated(parity)
        assert parity["mode"] == "shadow"
        assert parity["schema"] == "oasis.rust-reth-joint-block.v1"
        assert parity["all_exact_matched"] is True
        assert parity["lifecycle_calibrated"] is False
        assert parity["direct_pools_compared"] == 3
        assert parity["direct_pools_exact_zero_wei"] == 3
        assert parity["direct_max_abs_diff_wei"] == "0"
        assert parity["two_hop_rungs_compared"] == 19
        assert parity["two_hop_rungs_exact_zero_wei"] == 19
        assert parity["two_hop_max_abs_diff_wei"] == "0"
        assert parity["decision_sha256_matched"] is True
        assert parity["stress_regimes_compared"] == 4
        assert parity["stress_regimes_matched"] == 4
        assert parity["crossovers_compared"] == 3
        assert parity["crossovers_matched"] == 3
        assert parity["mismatches_count"] == 0
        assert parity["mismatches"] == []
        assert type(parity["python_joint_block_us"]) is int and parity["python_joint_block_us"] >= 0
        assert type(parity["rust_joint_block_us"]) is int and parity["rust_joint_block_us"] >= 0

    expected_summary_keys = {
        "mode",
        "blocks_compared",
        "blocks_all_exact",
        "blocks_mismatched",
        "total_direct_pools_compared",
        "total_two_hop_rungs_compared",
        "total_stress_regimes_compared",
        "total_crossovers_compared",
        "total_mismatches",
        "all_exact_matched",
        "median_python_us",
        "median_rust_us",
        "total_python_us",
        "total_rust_us",
        "speedup_ratio",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
    rjb_solo = solo_doc["summary"]["rust_joint_block_shadow"]
    assert set(rjb_solo.keys()) == expected_summary_keys
    _assert_isolated(rjb_solo)
    assert rjb_solo["mode"] == "shadow"
    assert rjb_solo["blocks_compared"] == 3
    assert rjb_solo["blocks_all_exact"] == 3
    assert rjb_solo["blocks_mismatched"] == 0
    assert rjb_solo["total_direct_pools_compared"] == 9
    assert rjb_solo["total_two_hop_rungs_compared"] == 57
    assert rjb_solo["total_stress_regimes_compared"] == 12
    assert rjb_solo["total_crossovers_compared"] == 9
    assert rjb_solo["total_mismatches"] == 0
    assert rjb_solo["all_exact_matched"] is True
    assert type(rjb_solo["median_python_us"]) is int
    assert type(rjb_solo["median_rust_us"]) is int
    assert type(rjb_solo["total_python_us"]) is int
    assert type(rjb_solo["total_rust_us"]) is int
    if rjb_solo["total_rust_us"] > 0:
        sr = rjb_solo["speedup_ratio"]
        assert set(sr.keys()) == {"numerator", "denominator"}
        assert type(sr["numerator"]) is int and type(sr["denominator"]) is int
        assert sr["denominator"] > 0

    rc_solo_rep = replay.main(
        [
            "--shadow",
            str(solo_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            solo_doc["config"]["plan"]["plan_sha256"],
            "--out",
            str(solo_replay_out),
        ]
    )
    assert rc_solo_rep == 0
    solo_rep_stdout = json.loads(capsys.readouterr().out.strip())
    assert solo_rep_stdout["rust_joint_block_all_exact_matched"] is True
    assert solo_rep_stdout["rust_joint_block_blocks_all_exact"] == 3
    assert solo_rep_stdout["rust_joint_block_total_mismatches"] == 0
    solo_rep_doc = json.loads(solo_replay_out.read_bytes())
    _assert_no_floats(solo_rep_doc)
    _assert_isolated(solo_rep_doc)
    assert solo_rep_doc["requests_used"] == 0
    assert solo_rep_doc["rust_joint_block_shadow"] == rjb_solo

    # 2. Quad-Rust combined E2E: ALL FOUR Rust shadow modes share ONE FastpathBridge()!
    init_calls = 0
    quad_server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    quad_dir = tmp_path / "capture_quad_rust"
    quad_replay_out = tmp_path / "replay_quad_rust.json"

    rc_quad = shadow.main(
        [
            "--out",
            str(quad_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "0",
            "--inventory-reth-wei",
            str(DEFAULT_PROBE_SIZE_RETH_WEI),
            "--rust-direct-mode",
            "shadow",
            "--rust-two-hop-mode",
            "shadow",
            "--rust-arbiter-mode",
            "shadow",
            "--rust-joint-block-mode",
            "shadow",
        ],
        http_post=quad_server,
        clock=_make_step_clock(),
    )
    assert rc_quad == 0
    assert init_calls == 1

    quad_stdout = json.loads(capsys.readouterr().out.strip())
    assert quad_stdout["rust_direct_blocks_exact_zero_wei"] == 3
    assert quad_stdout["rust_blocks_exact_zero_wei"] == 3
    assert quad_stdout["rust_arbiter_blocks_exact_sha256"] == 3
    assert quad_stdout["rust_joint_block_blocks_all_exact"] == 3
    assert quad_stdout["rust_joint_block_total_mismatches"] == 0

    quad_doc = json.loads((quad_dir / "shadow_report.json").read_bytes())
    _assert_no_floats(quad_doc)
    _assert_isolated(quad_doc)
    for blk in quad_doc["blocks"]:
        assert blk["rust_joint_block_parity"]["python_joint_block_us"] == (
            blk["rust_direct_parity"]["python_direct_us"]
            + blk["rust_shadow_parity"]["python_quote_us"]
            + blk["rust_arbiter_parity"]["python_arbiter_us"]
        )
    assert quad_doc["summary"]["rust_direct_shadow"]["all_zero_wei_matched"] is True
    assert quad_doc["summary"]["rust_two_hop_shadow"]["all_zero_wei_matched"] is True
    assert quad_doc["summary"]["rust_arbiter_shadow"]["all_exact_sha256_matched"] is True
    assert quad_doc["summary"]["rust_joint_block_shadow"]["all_exact_matched"] is True

    rc_quad_rep = replay.main(
        [
            "--shadow",
            str(quad_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            quad_doc["config"]["plan"]["plan_sha256"],
            "--out",
            str(quad_replay_out),
        ]
    )
    assert rc_quad_rep == 0
    quad_rep_stdout = json.loads(capsys.readouterr().out.strip())
    assert quad_rep_stdout["rust_direct_all_zero_wei_matched"] is True
    assert quad_rep_stdout["rust_all_zero_wei_matched"] is True
    assert quad_rep_stdout["rust_arbiter_all_exact_sha256_matched"] is True
    assert quad_rep_stdout["rust_joint_block_all_exact_matched"] is True
    quad_rep_doc = json.loads(quad_replay_out.read_bytes())
    assert quad_rep_doc["rust_joint_block_shadow"] == quad_doc["summary"]["rust_joint_block_shadow"]


def test_rust_joint_block_shadow_with_lifecycle_model_real_native_lib_e2e(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._eval_reth_joint_block_fn is None:
        pytest.skip("compiled liboasis_core lacks oasis_evaluate_reth_joint_block_json export")

    model_payload = _build_calibrated_slow_decay_model()
    model_path = tmp_path / "lifecycle_model.json"
    model_path.write_bytes(canonical_json(model_payload))

    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    cap_dir = tmp_path / "capture_joint_block_lifecycle"
    replay_out = tmp_path / "replay_joint_block_lifecycle.json"

    rc = shadow.main(
        [
            "--out",
            str(cap_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "0",
            "--inventory-reth-wei",
            str(DEFAULT_PROBE_SIZE_RETH_WEI),
            "--lifecycle-model-json",
            str(model_path),
            "--fast-inclusion-lag-blocks",
            "1",
            "--slow-inclusion-lag-blocks",
            "2",
            "--rust-joint-block-mode",
            "shadow",
        ],
        http_post=server,
        clock=_make_step_clock(),
        rust_joint_block_bridge=real_bridge,
    )
    assert rc == 0

    stdout_doc = json.loads(capsys.readouterr().out.strip())
    assert stdout_doc["rust_joint_block_blocks_all_exact"] == 3
    assert stdout_doc["rust_joint_block_total_mismatches"] == 0
    assert stdout_doc["lifecycle_model_sha256"] == model_payload["model_sha256"]
    assert stdout_doc["slow_to_fast_flips"] >= 1

    shadow_doc = json.loads((cap_dir / "shadow_report.json").read_bytes())
    _assert_no_floats(shadow_doc)
    _assert_isolated(shadow_doc)
    for blk in shadow_doc["blocks"]:
        parity = blk["rust_joint_block_parity"]
        assert parity["all_exact_matched"] is True
        assert parity["lifecycle_calibrated"] is True
        assert parity["decision_sha256_matched"] is True
        assert parity["stress_regimes_matched"] == 4
        assert parity["crossovers_matched"] == 3
        assert parity["mismatches_count"] == 0

    rjb = shadow_doc["summary"]["rust_joint_block_shadow"]
    assert rjb["all_exact_matched"] is True
    assert rjb["blocks_all_exact"] == 3
    assert rjb["total_mismatches"] == 0

    rc_rep = replay.main(
        [
            "--shadow",
            str(cap_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            shadow_doc["config"]["plan"]["plan_sha256"],
            "--expected-lifecycle-model-json",
            str(model_path),
            "--out",
            str(replay_out),
        ]
    )
    assert rc_rep == 0
    rep_stdout = json.loads(capsys.readouterr().out.strip())
    assert rep_stdout["rust_joint_block_all_exact_matched"] is True
    assert rep_stdout["rust_joint_block_blocks_all_exact"] == 3
    assert rep_stdout["rust_joint_block_total_mismatches"] == 0
    rep_doc = json.loads(replay_out.read_bytes())
    assert rep_doc["rust_joint_block_shadow"] == rjb
    assert rep_doc["lifecycle_calibration"] == shadow_doc["summary"]["lifecycle_calibration"]


def test_rust_joint_block_shadow_captures_mock_mismatches_across_all_three_stages(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._eval_reth_joint_block_fn is None:
        pytest.skip("compiled liboasis_core lacks oasis_evaluate_reth_joint_block_json export")

    class _DivergentJointBlockBridge:
        def __init__(self, inner: FastpathBridge) -> None:
            self._inner = inner
            self._calls = 0

        def evaluate_reth_joint_block(self, request: Mapping[str, Any]) -> dict[str, Any]:
            resp = self._inner.evaluate_reth_joint_block(request)
            call_idx = self._calls
            self._calls += 1
            if call_idx == 0:
                # Stage 1: Inject 1-wei drift on Ekubo direct pool.
                for dq in resp["direct_quotes"]:
                    if dq["pool_id"] == EKUBO_ETH_RETH_POOL_ID:
                        assert dq["eth_in_wei"] is not None
                        dq["eth_in_wei"] = int(dq["eth_in_wei"]) + 1
            elif call_idx == 1:
                # Stage 2: Inject 1-wei drift on first quoted wstETH 2-hop ladder rung.
                first_rung = resp["wsteth_two_hop"]["results"][0]
                assert first_rung["eth_in_wei"] is not None
                first_rung["eth_in_wei"] = int(first_rung["eth_in_wei"]) + 1
            elif call_idx == 2:
                # Stage 3: Corrupt primary decision_sha256, stress_regimes[0], and crossover!
                resp["decision"]["decision_sha256"] = "0" * 64
                resp["stress_regimes"][0]["decision_sha256"] = "f" * 64
                xover_key = next(iter(sorted(resp["family_crossovers"])))
                resp["family_crossovers"][xover_key]["dominance"] = "always_a"
            return resp

    headers, multicalls, heads = _build_three_block_fixture()

    # Baseline canonical run (rust_joint_block_mode="off") to verify zero Python mutation.
    ctrl_server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    ctrl_report = shadow.run_joint_arbiter_shadow(
        tmp_path / "jb_ctrl_off",
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=ctrl_server,
        clock=_make_step_clock(),
    )

    div_server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    div_dir = tmp_path / "jb_div_shadow"
    div_report = shadow.run_joint_arbiter_shadow(
        div_dir,
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_joint_block_mode="shadow",
        rust_joint_block_bridge=_DivergentJointBlockBridge(real_bridge),
        http_post=div_server,
        clock=_make_step_clock(),
    )
    assert div_report["fault"] is None
    _assert_no_floats(div_report)

    # Canonical Python outputs across ALL 3 stages remain 100% unmutated!
    for ctrl_blk, div_blk in zip(ctrl_report["blocks"], div_report["blocks"], strict=True):
        assert div_blk["direct_quotes"] == ctrl_blk["direct_quotes"]
        assert div_blk["wsteth_ladder"] == ctrl_blk["wsteth_ladder"]
        assert div_blk["arbitration"] == ctrl_blk["arbitration"]
        assert div_blk["decision_sha256"] == ctrl_blk["decision_sha256"]
        assert div_blk["pair_crossovers"] == ctrl_blk["pair_crossovers"]
        assert div_blk["stress_regime_decisions"] == ctrl_blk["stress_regime_decisions"]

    # Block 0 captured direct 1-wei drift.
    p0 = div_report["blocks"][0]["rust_joint_block_parity"]
    assert p0["all_exact_matched"] is False
    assert p0["direct_pools_exact_zero_wei"] == 2
    assert p0["direct_max_abs_diff_wei"] == "1"
    assert p0["two_hop_rungs_exact_zero_wei"] == 19
    assert p0["decision_sha256_matched"] is True
    assert p0["mismatches_count"] == 1
    assert p0["mismatches"][0]["stage"] == "direct"
    assert p0["mismatches"][0]["target"] == EKUBO_ETH_RETH_POOL_ID
    assert p0["mismatches"][0]["max_abs_diff_wei"] == "1"

    # Block 1 captured 2-hop 1-wei drift.
    p1 = div_report["blocks"][1]["rust_joint_block_parity"]
    assert p1["all_exact_matched"] is False
    assert p1["direct_pools_exact_zero_wei"] == 3
    assert p1["two_hop_rungs_exact_zero_wei"] == 18
    assert p1["two_hop_max_abs_diff_wei"] == "1"
    assert p1["decision_sha256_matched"] is True
    assert p1["mismatches_count"] == 1
    assert p1["mismatches"][0]["stage"] == "two_hop"
    assert p1["mismatches"][0]["max_abs_diff_wei"] == "1"

    # Block 2 captured primary decision_sha256, stress[0], and crossover mismatches.
    p2 = div_report["blocks"][2]["rust_joint_block_parity"]
    assert p2["all_exact_matched"] is False
    assert p2["direct_pools_exact_zero_wei"] == 3
    assert p2["two_hop_rungs_exact_zero_wei"] == 19
    assert p2["decision_sha256_matched"] is False
    assert p2["stress_regimes_matched"] == 3
    assert p2["crossovers_matched"] == 0
    assert p2["mismatches_count"] == 3
    assert {m["stage"] for m in p2["mismatches"]} == {"primary", "stress", "crossover"}

    rjb_sum = div_report["summary"]["rust_joint_block_shadow"]
    assert rjb_sum["blocks_compared"] == 3
    assert rjb_sum["blocks_all_exact"] == 0
    assert rjb_sum["blocks_mismatched"] == 3
    assert rjb_sum["total_direct_pools_compared"] == 9
    assert rjb_sum["total_two_hop_rungs_compared"] == 57
    assert rjb_sum["total_stress_regimes_compared"] == 12
    assert rjb_sum["total_crossovers_compared"] == 3
    assert rjb_sum["total_mismatches"] == 5
    assert rjb_sum["all_exact_matched"] is False

    # Offline replay accepts honest un-tampered mismatch report and exits with code 3!
    replay_out = tmp_path / "jb_div_replay.json"
    rc_rep = replay.main(
        [
            "--shadow",
            str(div_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            div_report["config"]["plan"]["plan_sha256"],
            "--out",
            str(replay_out),
        ]
    )
    assert rc_rep == 3
    rep_stdout = json.loads(capsys.readouterr().out.strip())
    assert rep_stdout["rust_joint_block_all_exact_matched"] is False
    assert rep_stdout["rust_joint_block_blocks_all_exact"] == 0
    assert rep_stdout["rust_joint_block_total_mismatches"] == 5
    rep_doc = json.loads(replay_out.read_bytes())
    assert rep_doc["rust_joint_block_shadow"] == rjb_sum
    assert rep_doc["rust_joint_block_shadow"]["all_exact_matched"] is False


def test_rust_joint_block_shadow_fail_closed_validation_and_replay_tamper_rejections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Invalid rust_joint_block_mode rejected fail-closed before any I/O.
    for bad_mode in ("invalid", True, 1, None):
        with pytest.raises(ValueError, match="rust_joint_block_mode"):
            shadow.run_joint_arbiter_shadow(
                tmp_path / f"bad_jb_mode_{bad_mode}",
                max_blocks=2,
                max_requests=20,
                rust_joint_block_mode=bad_mode,  # type: ignore[arg-type]
            )

    # 2. Missing native library fails closed BEFORE creating out_dir or issuing any RPC!
    monkeypatch.setenv("OASIS_CORE_LIB_PATH", str(tmp_path / "missing_liboasis_core.dylib"))
    monkeypatch.delenv("OASIS_FASTPATH_LIB", raising=False)
    missing_dir = tmp_path / "missing_jb_lib_out"
    rc_missing = shadow.main(
        [
            "--out",
            str(missing_dir),
            "--max-blocks",
            "2",
            "--max-requests",
            "20",
            "--rust-joint-block-mode",
            "shadow",
        ]
    )
    assert rc_missing == 2
    assert not missing_dir.exists()

    class _NoJointBlockMethod:
        def evaluate_wsteth_two_hop(self, request: Mapping[str, Any]) -> dict[str, Any]:
            raise AssertionError("should not be called")

    with pytest.raises(FastpathUnavailableError, match="evaluate_reth_joint_block"):
        shadow.run_joint_arbiter_shadow(
            tmp_path / "no_jb_method",
            max_blocks=2,
            max_requests=20,
            rust_joint_block_mode="shadow",
            rust_bridge=_NoJointBlockMethod(),
        )

    # 3. Replay tamper rejections on a valid rust_joint_block_mode="shadow" capture.
    monkeypatch.undo()
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._eval_reth_joint_block_fn is None:
        pytest.skip("compiled liboasis_core lacks oasis_evaluate_reth_joint_block_json export")

    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    cap_dir = tmp_path / "tamper_jb_cap"
    report = shadow.run_joint_arbiter_shadow(
        cap_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_joint_block_mode="shadow",
        rust_bridge=real_bridge,  # verifies reusing rust_bridge even when other modes off
        http_post=server,
        clock=_make_step_clock(),
    )
    plan_sha = str(report["config"]["plan"]["plan_sha256"])
    report_path = cap_dir / "shadow_report.json"
    orig_bytes = report_path.read_bytes()

    # 3a. all_exact_matched=True with non-empty mismatches -> rejected fail-closed (exit 2)!
    doc_a = json.loads(orig_bytes)
    doc_a["blocks"][0]["rust_joint_block_parity"]["mismatches_count"] = 1
    doc_a["blocks"][0]["rust_joint_block_parity"]["direct_pools_exact_zero_wei"] = 2
    doc_a["blocks"][0]["rust_joint_block_parity"]["direct_max_abs_diff_wei"] = "1"
    ek_quote = next(
        q for q in doc_a["blocks"][0]["direct_quotes"] if q["pool_id"] == EKUBO_ETH_RETH_POOL_ID
    )
    ek_eth_str = str(ek_quote["eth_in_wei"])
    doc_a["blocks"][0]["rust_joint_block_parity"]["mismatches"] = [
        {
            "stage": "direct",
            "target": EKUBO_ETH_RETH_POOL_ID,
            "fields": ["eth_in_wei"],
            "max_abs_diff_wei": "1",
            "python": {"eth_in_wei": ek_eth_str},
            "rust": {"eth_in_wei": str(int(ek_eth_str, 10) + 1)},
        }
    ]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_a)))
    with pytest.raises(ValueError, match=r"all_exact_matched \(True\) inconsistent"):
        replay.replay_joint_arbiter(report_path, plan_sha)
    assert (
        replay.main(
            [
                "--shadow",
                str(report_path),
                "--expected-plan-sha256",
                plan_sha,
                "--out",
                str(tmp_path / "tamper_jb_cli_out.json"),
            ]
        )
        == 2
    )

    # 3b. Counter mismatch (direct_pools_exact_zero_wei inconsistent with mismatches) -> rejected!
    doc_b = json.loads(orig_bytes)
    doc_b["blocks"][0]["rust_joint_block_parity"]["direct_pools_exact_zero_wei"] = 2
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_b)))
    with pytest.raises(ValueError, match="direct mismatch count"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3c. Forged python side in direct mismatch disagreeing with raw-byte direct_quotes -> rejected!
    doc_c = json.loads(orig_bytes)
    doc_c["blocks"][0]["rust_joint_block_parity"]["all_exact_matched"] = False
    doc_c["blocks"][0]["rust_joint_block_parity"]["mismatches_count"] = 1
    doc_c["blocks"][0]["rust_joint_block_parity"]["direct_pools_exact_zero_wei"] = 2
    doc_c["blocks"][0]["rust_joint_block_parity"]["direct_max_abs_diff_wei"] = "1"
    doc_c["blocks"][0]["rust_joint_block_parity"]["mismatches"] = [
        {
            "stage": "direct",
            "target": EKUBO_ETH_RETH_POOL_ID,
            "fields": ["eth_in_wei"],
            "max_abs_diff_wei": "1",
            "python": {"eth_in_wei": "100"},
            "rust": {"eth_in_wei": "101"},
        }
    ]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_c)))
    with pytest.raises(ValueError, match="disagrees with raw-byte recomputed eth_in_wei"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3d. lifecycle_calibrated=True on a non-lifecycle capture -> rejected!
    doc_lc = json.loads(orig_bytes)
    doc_lc["blocks"][0]["rust_joint_block_parity"]["lifecycle_calibrated"] = True
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_lc)))
    with pytest.raises(ValueError, match="lifecycle_calibrated"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3e. Missing key in rust_joint_block_parity -> rejected!
    doc_d = json.loads(orig_bytes)
    del doc_d["blocks"][0]["rust_joint_block_parity"]["two_hop_rungs_exact_zero_wei"]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_d)))
    with pytest.raises(ValueError, match="missing or unexpected keys"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3f. Bool latency (non-strict int) -> rejected!
    doc_e = json.loads(orig_bytes)
    doc_e["blocks"][0]["rust_joint_block_parity"]["rust_joint_block_us"] = True
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_e)))
    with pytest.raises(ValueError, match="rust_joint_block_us"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3g. Float latency in raw JSON -> rejected!
    doc_f = json.loads(orig_bytes)
    py_us = doc_f["blocks"][0]["rust_joint_block_parity"]["python_joint_block_us"]
    report_path.write_text(
        orig_bytes.decode("utf-8").replace(
            f'"python_joint_block_us":{py_us}', f'"python_joint_block_us":{py_us}.5', 1
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="floating-point"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3h. Tampered authority flag inside rust_joint_block_parity -> rejected!
    doc_g = json.loads(orig_bytes)
    doc_g["blocks"][0]["rust_joint_block_parity"]["execution_eligible"] = True
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_g)))
    with pytest.raises(ValueError, match="execution_eligible"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3i. Tampered summary["rust_joint_block_shadow"] disagrees with recomputation -> rejected!
    doc_h = json.loads(orig_bytes)
    doc_h["summary"]["rust_joint_block_shadow"]["total_python_us"] = (
        doc_h["summary"]["rust_joint_block_shadow"]["total_python_us"] + 1
    )
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_h)))
    with pytest.raises(ValueError, match="summary disagrees"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3j. Stripping config["rust_joint_block_mode"] while plan requires shadow -> rejected!
    doc_i = json.loads(orig_bytes)
    del doc_i["config"]["rust_joint_block_mode"]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_i)))
    with pytest.raises(ValueError, match=r"invalid config\.rust_joint_block_mode"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # Restore valid bytes and confirm clean replay still succeeds.
    report_path.write_bytes(orig_bytes)
    clean_rep = replay.replay_joint_arbiter(report_path, plan_sha)
    assert clean_rep["rust_joint_block_shadow"]["all_exact_matched"] is True

    # 3k. Native FastpathBridge missing _eval_reth_joint_block_fn fails closed BEFORE RPC!
    saved_fn = real_bridge._eval_reth_joint_block_fn
    try:
        real_bridge._eval_reth_joint_block_fn = None
        missing_export_dir = tmp_path / "missing_jb_export"
        with pytest.raises(FastpathUnavailableError, match="oasis_evaluate_reth_joint_block_json"):
            shadow.run_joint_arbiter_shadow(
                missing_export_dir,
                max_blocks=2,
                max_requests=20,
                rust_joint_block_mode="shadow",
                rust_bridge=real_bridge,
            )
        assert not missing_export_dir.exists()
    finally:
        real_bridge._eval_reth_joint_block_fn = saved_fn

    # 4. Stray rust_joint_block_parity / rust_joint_block_shadow / mode="off" on default capture!
    off_dir, off_plan_sha = _run_clean_two_block_capture(tmp_path, "stray_jb_off")
    off_path = off_dir / "shadow_report.json"
    off_orig = off_path.read_bytes()

    off_doc = json.loads(off_orig)
    off_doc["blocks"][0]["rust_joint_block_parity"] = {
        "mode": "shadow",
        "all_exact_matched": True,
    }
    off_path.write_bytes(canonical_json(shadow.seal_report(off_doc)))
    with pytest.raises(ValueError, match="rust_joint_block_parity while rust_joint_block_mode=off"):
        replay.replay_joint_arbiter(off_path, off_plan_sha)

    off_doc2 = json.loads(off_orig)
    off_doc2["summary"]["rust_joint_block_shadow"] = {
        "mode": "shadow",
        "all_exact_matched": True,
        **shadow.authority_flags(),
    }
    off_path.write_bytes(canonical_json(shadow.seal_report(off_doc2)))
    with pytest.raises(ValueError, match="rust_joint_block_shadow while rust_joint_block_mode=off"):
        replay.replay_joint_arbiter(off_path, off_plan_sha)

    off_doc3 = json.loads(off_orig)
    off_doc3["config"]["rust_joint_block_mode"] = "off"
    off_path.write_bytes(canonical_json(shadow.seal_report(off_doc3)))
    with pytest.raises(ValueError, match=r"invalid config\.rust_joint_block_mode"):
        replay.replay_joint_arbiter(off_path, off_plan_sha)


def test_rust_joint_verdict_solo_and_penta_rust_real_native_lib_e2e(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if (
        real_bridge._eval_cl_depth_fn is None
        or real_bridge._eval_wsteth_two_hop_fn is None
        or real_bridge._arbitrate_reth_burn_fn is None
        or real_bridge._eval_reth_joint_block_fn is None
        or real_bridge._eval_reth_joint_block_verdict_fn is None
    ):
        pytest.skip("compiled liboasis_core lacks full Penta-Rust exports")

    headers, multicalls, heads = _build_tri_rust_boundary_fixture()

    init_calls = 0
    orig_init = FastpathBridge.__init__

    def _counting_init(self: FastpathBridge, *args: Any, **kwargs: Any) -> None:
        nonlocal init_calls
        init_calls += 1
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(FastpathBridge, "__init__", _counting_init)

    # 1. Solo --rust-joint-verdict-mode shadow E2E (sub-100us slim verdict 1-FFI).
    solo_server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    solo_dir = tmp_path / "capture_joint_verdict_solo"
    solo_replay_out = tmp_path / "replay_joint_verdict_solo.json"
    solo_replay_live_out = tmp_path / "replay_joint_verdict_solo_live.json"

    rc_solo = shadow.main(
        [
            "--out",
            str(solo_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "0",
            "--inventory-reth-wei",
            str(DEFAULT_PROBE_SIZE_RETH_WEI),
            "--rust-joint-verdict-mode",
            "shadow",
        ],
        http_post=solo_server,
        clock=_make_step_clock(),
    )
    assert rc_solo == 0
    assert init_calls == 1

    solo_stdout = json.loads(capsys.readouterr().out.strip())
    assert solo_stdout["rust_joint_verdict_blocks_all_exact"] == 3
    assert solo_stdout["rust_joint_verdict_total_mismatches"] == 0
    assert "rust_direct_blocks_exact_zero_wei" not in solo_stdout
    assert "rust_blocks_exact_zero_wei" not in solo_stdout
    assert "rust_arbiter_blocks_exact_sha256" not in solo_stdout
    assert "rust_joint_block_blocks_all_exact" not in solo_stdout

    solo_doc = json.loads((solo_dir / "shadow_report.json").read_bytes())
    _assert_no_floats(solo_doc)
    _assert_isolated(solo_doc)
    assert solo_doc["config"]["rust_joint_verdict_mode"] == "shadow"
    assert solo_doc["config"]["plan"]["rust_joint_verdict_mode"] == "shadow"
    assert "rust_direct_mode" not in solo_doc["config"]
    assert "rust_arbiter_mode" not in solo_doc["config"]
    assert "rust_joint_block_mode" not in solo_doc["config"]
    assert solo_doc["config"]["rust_two_hop_mode"] == "off"

    expected_verdict_block_keys = {
        "mode",
        "schema",
        "all_exact_matched",
        "lifecycle_calibrated",
        "decision_sha256",
        "decision_sha256_matched",
        "has_winner_matched",
        "winner_matched",
        "winning_quote_matched",
        "stress_verdicts_compared",
        "stress_verdicts_matched",
        "crossovers_compared",
        "crossovers_matched",
        "mismatches_count",
        "python_us",
        "rust_us",
        "mismatches",
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    }
    for blk in solo_doc["blocks"]:
        v_blk = blk["rust_joint_verdict_shadow"]
        assert set(v_blk.keys()) == expected_verdict_block_keys
        _assert_isolated(v_blk)
        assert v_blk["mode"] == "shadow"
        assert v_blk["schema"] == "oasis.rust-reth-joint-block-verdict.v1"
        assert v_blk["all_exact_matched"] is True
        assert v_blk["lifecycle_calibrated"] is False
        assert v_blk["decision_sha256"] == blk["decision_sha256"]
        assert v_blk["decision_sha256_matched"] is True
        assert v_blk["has_winner_matched"] is True
        assert v_blk["winner_matched"] is True
        assert v_blk["winning_quote_matched"] is True
        assert v_blk["stress_verdicts_compared"] == 4
        assert v_blk["stress_verdicts_matched"] == 4
        assert v_blk["crossovers_compared"] == 3
        assert v_blk["crossovers_matched"] == 3
        assert v_blk["mismatches_count"] == 0
        assert v_blk["mismatches"] == []
        assert type(v_blk["python_us"]) is int and v_blk["python_us"] >= 0
        assert type(v_blk["rust_us"]) is int and v_blk["rust_us"] >= 0

    expected_verdict_summary_keys = {
        "mode",
        "blocks_compared",
        "blocks_all_exact",
        "blocks_mismatched",
        "total_mismatches",
        "all_exact_matched",
        "total_stress_verdicts_compared",
        "total_crossovers_compared",
        "median_rust_us",
        "median_python_us",
        "total_rust_us",
        "total_python_us",
        "speedup_ratio",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
        "counts_toward_direct_5bps_gate",
    }
    rjv_solo = solo_doc["summary"]["rust_joint_verdict_shadow"]
    assert set(rjv_solo.keys()) == expected_verdict_summary_keys
    _assert_isolated(rjv_solo)
    assert rjv_solo["mode"] == "shadow"
    assert rjv_solo["blocks_compared"] == 3
    assert rjv_solo["blocks_all_exact"] == 3
    assert rjv_solo["blocks_mismatched"] == 0
    assert rjv_solo["total_mismatches"] == 0
    assert rjv_solo["all_exact_matched"] is True
    assert rjv_solo["total_stress_verdicts_compared"] == 12
    assert rjv_solo["total_crossovers_compared"] == 9
    assert type(rjv_solo["median_rust_us"]) is int and rjv_solo["median_rust_us"] >= 0
    assert type(rjv_solo["median_python_us"]) is int and rjv_solo["median_python_us"] >= 0
    assert type(rjv_solo["total_rust_us"]) is int and rjv_solo["total_rust_us"] >= 0
    assert type(rjv_solo["total_python_us"]) is int and rjv_solo["total_python_us"] >= 0
    if rjv_solo["total_rust_us"] > 0:
        sr = rjv_solo["speedup_ratio"]
        assert set(sr.keys()) == {"numerator", "denominator"}
        assert type(sr["numerator"]) is int and type(sr["denominator"]) is int
        assert sr["denominator"] > 0
    else:
        assert rjv_solo["speedup_ratio"] is None

    # Default offline replay (--rust-joint-verdict-mode off) verifies recorded verdict parity
    # with ZERO native FFI bridge loads!
    init_calls = 0
    rc_solo_rep = replay.main(
        [
            "--shadow",
            str(solo_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            solo_doc["config"]["plan"]["plan_sha256"],
            "--out",
            str(solo_replay_out),
        ]
    )
    assert rc_solo_rep == 0
    assert init_calls == 0
    solo_rep_stdout = json.loads(capsys.readouterr().out.strip())
    assert solo_rep_stdout["rust_joint_verdict_all_exact_matched"] is True
    assert solo_rep_stdout["rust_joint_verdict_blocks_all_exact"] == 3
    assert solo_rep_stdout["rust_joint_verdict_total_mismatches"] == 0
    solo_rep_doc = json.loads(solo_replay_out.read_bytes())
    _assert_no_floats(solo_rep_doc)
    _assert_isolated(solo_rep_doc)
    assert solo_rep_doc["requests_used"] == 0
    assert solo_rep_doc["rust_joint_verdict_shadow"] == rjv_solo

    # Live offline replay (--rust-joint-verdict-mode shadow) ALSO re-executes Rust verdict live!
    init_calls = 0
    rc_solo_rep_live = replay.main(
        [
            "--shadow",
            str(solo_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            solo_doc["config"]["plan"]["plan_sha256"],
            "--rust-joint-verdict-mode",
            "shadow",
            "--out",
            str(solo_replay_live_out),
        ]
    )
    assert rc_solo_rep_live == 0
    assert init_calls == 1
    solo_rep_live_stdout = json.loads(capsys.readouterr().out.strip())
    assert solo_rep_live_stdout["rust_joint_verdict_all_exact_matched"] is True
    assert solo_rep_live_stdout["rust_joint_verdict_blocks_all_exact"] == 3
    solo_rep_live_doc = json.loads(solo_replay_live_out.read_bytes())
    _assert_no_floats(solo_rep_live_doc)
    _assert_isolated(solo_rep_live_doc)
    assert set(solo_rep_live_doc["rust_joint_verdict_shadow"].keys()) == (
        expected_verdict_summary_keys
    )
    assert solo_rep_live_doc["rust_joint_verdict_shadow"]["all_exact_matched"] is True
    assert solo_rep_live_doc["rust_joint_verdict_shadow"]["blocks_all_exact"] == 3

    # 2. Offline --rust-joint-verdict-mode shadow on a legacy Wave 30-37 off capture!
    off_cap_dir, off_plan_sha = _run_clean_two_block_capture(tmp_path, "legacy_off_for_verdict")
    init_calls = 0
    off_replay_verdict_out = tmp_path / "legacy_off_replay_verdict.json"
    rc_off_verdict = replay.main(
        [
            "--shadow",
            str(off_cap_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            off_plan_sha,
            "--rust-joint-verdict-mode",
            "shadow",
            "--out",
            str(off_replay_verdict_out),
        ]
    )
    assert rc_off_verdict == 0
    assert init_calls == 1
    off_rep_stdout = json.loads(capsys.readouterr().out.strip())
    assert off_rep_stdout["rust_joint_verdict_all_exact_matched"] is True
    assert off_rep_stdout["rust_joint_verdict_blocks_all_exact"] == 2
    assert off_rep_stdout["rust_joint_verdict_total_mismatches"] == 0
    off_rep_doc = json.loads(off_replay_verdict_out.read_bytes())
    assert set(off_rep_doc["rust_joint_verdict_shadow"].keys()) == expected_verdict_summary_keys
    assert off_rep_doc["rust_joint_verdict_shadow"]["all_exact_matched"] is True
    assert off_rep_doc["rust_joint_verdict_shadow"]["blocks_compared"] == 2

    # 3. Penta-Rust combined E2E: ALL FIVE Rust shadow modes share ONE FastpathBridge()!
    init_calls = 0
    penta_server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    penta_dir = tmp_path / "capture_penta_rust"
    penta_replay_out = tmp_path / "replay_penta_rust.json"

    rc_penta = shadow.main(
        [
            "--out",
            str(penta_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "0",
            "--inventory-reth-wei",
            str(DEFAULT_PROBE_SIZE_RETH_WEI),
            "--rust-direct-mode",
            "shadow",
            "--rust-two-hop-mode",
            "shadow",
            "--rust-arbiter-mode",
            "shadow",
            "--rust-joint-block-mode",
            "shadow",
            "--rust-joint-verdict-mode",
            "shadow",
        ],
        http_post=penta_server,
        clock=_make_step_clock(),
    )
    assert rc_penta == 0
    assert init_calls == 1

    penta_stdout = json.loads(capsys.readouterr().out.strip())
    assert penta_stdout["rust_direct_blocks_exact_zero_wei"] == 3
    assert penta_stdout["rust_blocks_exact_zero_wei"] == 3
    assert penta_stdout["rust_arbiter_blocks_exact_sha256"] == 3
    assert penta_stdout["rust_joint_block_blocks_all_exact"] == 3
    assert penta_stdout["rust_joint_block_total_mismatches"] == 0
    assert penta_stdout["rust_joint_verdict_blocks_all_exact"] == 3
    assert penta_stdout["rust_joint_verdict_total_mismatches"] == 0

    penta_doc = json.loads((penta_dir / "shadow_report.json").read_bytes())
    _assert_no_floats(penta_doc)
    _assert_isolated(penta_doc)
    for blk in penta_doc["blocks"]:
        full_py_us = (
            blk["rust_direct_parity"]["python_direct_us"]
            + blk["rust_shadow_parity"]["python_quote_us"]
            + blk["rust_arbiter_parity"]["python_arbiter_us"]
        )
        assert blk["rust_joint_block_parity"]["python_joint_block_us"] == full_py_us
        assert blk["rust_joint_verdict_shadow"]["python_us"] == full_py_us
        assert blk["rust_joint_verdict_shadow"]["all_exact_matched"] is True

    assert penta_doc["summary"]["rust_direct_shadow"]["all_zero_wei_matched"] is True
    assert penta_doc["summary"]["rust_two_hop_shadow"]["all_zero_wei_matched"] is True
    assert penta_doc["summary"]["rust_arbiter_shadow"]["all_exact_sha256_matched"] is True
    assert penta_doc["summary"]["rust_joint_block_shadow"]["all_exact_matched"] is True
    assert penta_doc["summary"]["rust_joint_verdict_shadow"]["all_exact_matched"] is True
    assert (
        penta_doc["summary"]["rust_joint_verdict_shadow"]["total_python_us"]
        == penta_doc["summary"]["rust_joint_block_shadow"]["total_python_us"]
    )

    rc_penta_rep = replay.main(
        [
            "--shadow",
            str(penta_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            penta_doc["config"]["plan"]["plan_sha256"],
            "--out",
            str(penta_replay_out),
        ]
    )
    assert rc_penta_rep == 0
    penta_rep_stdout = json.loads(capsys.readouterr().out.strip())
    assert penta_rep_stdout["rust_direct_all_zero_wei_matched"] is True
    assert penta_rep_stdout["rust_all_zero_wei_matched"] is True
    assert penta_rep_stdout["rust_arbiter_all_exact_sha256_matched"] is True
    assert penta_rep_stdout["rust_joint_block_all_exact_matched"] is True
    assert penta_rep_stdout["rust_joint_verdict_all_exact_matched"] is True
    penta_rep_doc = json.loads(penta_replay_out.read_bytes())
    assert (
        penta_rep_doc["rust_joint_verdict_shadow"]
        == penta_doc["summary"]["rust_joint_verdict_shadow"]
    )


def test_rust_joint_verdict_shadow_with_lifecycle_model_real_native_lib_e2e(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._eval_reth_joint_block_verdict_fn is None:
        pytest.skip(
            "compiled liboasis_core lacks oasis_evaluate_reth_joint_block_verdict_json export"
        )

    model_payload = _build_calibrated_slow_decay_model()
    model_path = tmp_path / "lifecycle_model_verdict.json"
    model_path.write_bytes(canonical_json(model_payload))

    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    cap_dir = tmp_path / "capture_joint_verdict_lifecycle"
    replay_out = tmp_path / "replay_joint_verdict_lifecycle.json"
    replay_live_out = tmp_path / "replay_joint_verdict_lifecycle_live.json"

    rc = shadow.main(
        [
            "--out",
            str(cap_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "0",
            "--inventory-reth-wei",
            str(DEFAULT_PROBE_SIZE_RETH_WEI),
            "--lifecycle-model-json",
            str(model_path),
            "--fast-inclusion-lag-blocks",
            "1",
            "--slow-inclusion-lag-blocks",
            "2",
            "--rust-joint-verdict-mode",
            "shadow",
        ],
        http_post=server,
        clock=_make_step_clock(),
        rust_joint_verdict_bridge=real_bridge,
    )
    assert rc == 0

    stdout_doc = json.loads(capsys.readouterr().out.strip())
    assert stdout_doc["rust_joint_verdict_blocks_all_exact"] == 3
    assert stdout_doc["rust_joint_verdict_total_mismatches"] == 0
    assert stdout_doc["lifecycle_model_sha256"] == model_payload["model_sha256"]
    assert stdout_doc["slow_to_fast_flips"] >= 1

    shadow_doc = json.loads((cap_dir / "shadow_report.json").read_bytes())
    _assert_no_floats(shadow_doc)
    _assert_isolated(shadow_doc)
    for blk in shadow_doc["blocks"]:
        v_blk = blk["rust_joint_verdict_shadow"]
        assert v_blk["all_exact_matched"] is True
        assert v_blk["lifecycle_calibrated"] is True
        assert v_blk["decision_sha256"] == blk["lifecycle_calibrated_decision_sha256"]
        assert v_blk["decision_sha256_matched"] is True
        assert v_blk["winner_matched"] is True
        assert v_blk["winning_quote_matched"] is True
        assert v_blk["stress_verdicts_matched"] == 4
        assert v_blk["crossovers_matched"] == 3
        assert v_blk["mismatches_count"] == 0

    rjv = shadow_doc["summary"]["rust_joint_verdict_shadow"]
    assert rjv["all_exact_matched"] is True
    assert rjv["blocks_all_exact"] == 3
    assert rjv["total_mismatches"] == 0

    rc_rep = replay.main(
        [
            "--shadow",
            str(cap_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            shadow_doc["config"]["plan"]["plan_sha256"],
            "--expected-lifecycle-model-json",
            str(model_path),
            "--out",
            str(replay_out),
        ]
    )
    assert rc_rep == 0
    rep_stdout = json.loads(capsys.readouterr().out.strip())
    assert rep_stdout["rust_joint_verdict_all_exact_matched"] is True
    assert rep_stdout["rust_joint_verdict_blocks_all_exact"] == 3
    assert rep_stdout["rust_joint_verdict_total_mismatches"] == 0
    rep_doc = json.loads(replay_out.read_bytes())
    assert rep_doc["rust_joint_verdict_shadow"] == rjv
    assert rep_doc["lifecycle_calibration"] == shadow_doc["summary"]["lifecycle_calibration"]

    # Also verify live --rust-joint-verdict-mode shadow replay with lifecycle adjustments!
    rc_rep_live = replay.main(
        [
            "--shadow",
            str(cap_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            shadow_doc["config"]["plan"]["plan_sha256"],
            "--expected-lifecycle-model-json",
            str(model_path),
            "--rust-joint-verdict-mode",
            "shadow",
            "--out",
            str(replay_live_out),
        ],
        rust_joint_verdict_bridge=real_bridge,
    )
    assert rc_rep_live == 0
    rep_live_doc = json.loads(replay_live_out.read_bytes())
    assert rep_live_doc["rust_joint_verdict_shadow"]["all_exact_matched"] is True
    assert rep_live_doc["rust_joint_verdict_shadow"]["blocks_all_exact"] == 3


def test_rust_joint_verdict_shadow_captures_mock_mismatches_across_all_scopes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._eval_reth_joint_block_verdict_fn is None:
        pytest.skip(
            "compiled liboasis_core lacks oasis_evaluate_reth_joint_block_verdict_json export"
        )

    class _DivergentJointVerdictBridge:
        def __init__(self, inner: FastpathBridge) -> None:
            self._inner = inner
            self._calls = 0

        def evaluate_reth_joint_block_verdict(self, request: Mapping[str, Any]) -> dict[str, Any]:
            resp = json.loads(
                canonical_json(self._inner.evaluate_reth_joint_block_verdict(request))
            )
            call_idx = self._calls
            self._calls += 1
            if call_idx == 0:
                # Scope 1 & 2: Corrupt primary decision_sha256 and winner fields.
                resp["decision_sha256"] = "0" * 64
                assert resp["winner"] is not None
                resp["winner"]["gross_profit_wei"] = int(resp["winner"]["gross_profit_wei"]) + 1
                resp["winner"]["lifecycle_calibrated"] = not resp["winner"]["lifecycle_calibrated"]
            elif call_idx == 1:
                # Scope 3 & 4: Corrupt winning_quote and stress_verdicts[0].
                wq = resp["winning_quote"]
                assert wq["direct_best_eth_in_wei"] is not None
                wq["direct_best_eth_in_wei"] = int(wq["direct_best_eth_in_wei"]) + 1
                wq["eth_redeemed_wei"] = int(wq["eth_redeemed_wei"]) + 1
                resp["stress_verdicts"][0]["decision_sha256"] = "f" * 64
            elif call_idx == 2:
                # Scope 5 + has_winner: Corrupt crossover exact rational and flip has_winner=False.
                assert resp["crossovers"]
                cb = resp["crossovers"][0]["crossover_base_fee_wei"]
                if cb is None:
                    resp["crossovers"][0]["crossover_base_fee_wei"] = {
                        "numerator": 1,
                        "denominator": 1,
                    }
                else:
                    resp["crossovers"][0]["crossover_base_fee_wei"] = {
                        "numerator": int(cb["numerator"]) + 1,
                        "denominator": int(cb["denominator"]),
                    }
                resp["has_winner"] = False
                resp["winner"] = None
            return resp

    headers, multicalls, heads = _build_three_block_fixture()

    ctrl_server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    ctrl_dir = tmp_path / "jv_ctrl_off"
    ctrl_report = shadow.run_joint_arbiter_shadow(
        ctrl_dir,
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=ctrl_server,
        clock=_make_step_clock(),
    )

    div_server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    div_dir = tmp_path / "jv_div_shadow"
    div_report = shadow.run_joint_arbiter_shadow(
        div_dir,
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_joint_verdict_mode="shadow",
        rust_joint_verdict_bridge=_DivergentJointVerdictBridge(real_bridge),
        http_post=div_server,
        clock=_make_step_clock(),
    )
    assert div_report["fault"] is None
    _assert_no_floats(div_report)

    # Canonical Python outputs remain 100% unmutated!
    for ctrl_blk, div_blk in zip(ctrl_report["blocks"], div_report["blocks"], strict=True):
        assert div_blk["direct_quotes"] == ctrl_blk["direct_quotes"]
        assert div_blk["wsteth_ladder"] == ctrl_blk["wsteth_ladder"]
        assert div_blk["arbitration"] == ctrl_blk["arbitration"]
        assert div_blk["decision_sha256"] == ctrl_blk["decision_sha256"]
        assert div_blk["pair_crossovers"] == ctrl_blk["pair_crossovers"]
        assert div_blk["stress_regime_decisions"] == ctrl_blk["stress_regime_decisions"]

    # Block 0: primary decision_sha256 + winner mismatches.
    v0 = div_report["blocks"][0]["rust_joint_verdict_shadow"]
    assert v0["all_exact_matched"] is False
    assert v0["decision_sha256"] == "0" * 64
    assert v0["decision_sha256_matched"] is False
    assert v0["has_winner_matched"] is True
    assert v0["winner_matched"] is False
    assert v0["winning_quote_matched"] is True
    assert v0["stress_verdicts_matched"] == 4
    assert v0["mismatches_count"] == 2
    assert {m["stage"] for m in v0["mismatches"]} == {"primary", "winner"}

    # Block 1: winning_quote + stress_verdicts[0] mismatches.
    v1 = div_report["blocks"][1]["rust_joint_verdict_shadow"]
    assert v1["all_exact_matched"] is False
    assert v1["decision_sha256_matched"] is True
    assert v1["winner_matched"] is True
    assert v1["winning_quote_matched"] is False
    assert v1["stress_verdicts_matched"] == 3
    assert v1["mismatches_count"] == 2
    assert {m["stage"] for m in v1["mismatches"]} == {"winning_quote", "stress"}

    # Block 2: has_winner + winner(present) + crossover mismatches.
    v2 = div_report["blocks"][2]["rust_joint_verdict_shadow"]
    assert v2["all_exact_matched"] is False
    assert v2["decision_sha256_matched"] is True
    assert v2["has_winner_matched"] is False
    assert v2["winner_matched"] is False
    assert v2["winning_quote_matched"] is True
    assert v2["crossovers_matched"] == 0
    assert v2["mismatches_count"] == 3
    assert {m["stage"] for m in v2["mismatches"]} == {"primary", "winner", "crossover"}

    rjv_sum = div_report["summary"]["rust_joint_verdict_shadow"]
    assert rjv_sum["blocks_compared"] == 3
    assert rjv_sum["blocks_all_exact"] == 0
    assert rjv_sum["blocks_mismatched"] == 3
    assert rjv_sum["total_stress_verdicts_compared"] == 12
    assert rjv_sum["total_crossovers_compared"] == 3
    assert rjv_sum["total_mismatches"] == 7
    assert rjv_sum["all_exact_matched"] is False

    # Offline replay accepts honest un-tampered mismatch report and exits with code 3!
    replay_out = tmp_path / "jv_div_replay.json"
    rc_rep = replay.main(
        [
            "--shadow",
            str(div_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            div_report["config"]["plan"]["plan_sha256"],
            "--out",
            str(replay_out),
        ]
    )
    assert rc_rep == 3
    rep_stdout = json.loads(capsys.readouterr().out.strip())
    assert rep_stdout["rust_joint_verdict_all_exact_matched"] is False
    assert rep_stdout["rust_joint_verdict_blocks_all_exact"] == 0
    assert rep_stdout["rust_joint_verdict_total_mismatches"] == 7
    rep_doc = json.loads(replay_out.read_bytes())
    assert rep_doc["rust_joint_verdict_shadow"] == rjv_sum
    assert rep_doc["rust_joint_verdict_shadow"]["all_exact_matched"] is False

    # Offline replay with --rust-joint-verdict-mode shadow & divergent bridge on an off capture
    # also records mismatches cleanly and exits with code 3!
    live_div_replay_out = tmp_path / "jv_div_replay_live.json"
    rc_live_div = replay.main(
        [
            "--shadow",
            str(ctrl_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            ctrl_report["config"]["plan"]["plan_sha256"],
            "--rust-joint-verdict-mode",
            "shadow",
            "--out",
            str(live_div_replay_out),
        ],
        rust_joint_verdict_bridge=_DivergentJointVerdictBridge(real_bridge),
    )
    assert rc_live_div == 3
    live_div_doc = json.loads(live_div_replay_out.read_bytes())
    assert live_div_doc["rust_joint_verdict_shadow"]["all_exact_matched"] is False
    assert live_div_doc["rust_joint_verdict_shadow"]["total_mismatches"] == 7


def test_rust_joint_verdict_shadow_fail_closed_validation_and_replay_tamper_rejections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Invalid rust_joint_verdict_mode rejected fail-closed before any I/O.
    for bad_mode in ("invalid", True, 1, None):
        with pytest.raises(ValueError, match="rust_joint_verdict_mode"):
            shadow.run_joint_arbiter_shadow(
                tmp_path / f"bad_jv_mode_{bad_mode}",
                max_blocks=2,
                max_requests=20,
                rust_joint_verdict_mode=bad_mode,  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="rust_joint_verdict_mode"):
            replay.replay_joint_arbiter(
                tmp_path / "nonexistent_shadow.json",
                "a" * 64,
                rust_joint_verdict_mode=bad_mode,  # type: ignore[arg-type]
            )

    # 2. Missing native library fails closed BEFORE creating out_dir or writing replay --out!
    monkeypatch.setenv("OASIS_CORE_LIB_PATH", str(tmp_path / "missing_liboasis_core.dylib"))
    monkeypatch.delenv("OASIS_FASTPATH_LIB", raising=False)
    missing_dir = tmp_path / "missing_jv_lib_out"
    rc_missing = shadow.main(
        [
            "--out",
            str(missing_dir),
            "--max-blocks",
            "2",
            "--max-requests",
            "20",
            "--rust-joint-verdict-mode",
            "shadow",
        ]
    )
    assert rc_missing == 2
    assert not missing_dir.exists()

    missing_rep_out = tmp_path / "missing_jv_rep_out.json"
    rc_missing_rep = replay.main(
        [
            "--shadow",
            str(tmp_path / "nonexistent_shadow.json"),
            "--expected-plan-sha256",
            "a" * 64,
            "--rust-joint-verdict-mode",
            "shadow",
            "--out",
            str(missing_rep_out),
        ]
    )
    assert rc_missing_rep == 2
    assert not missing_rep_out.exists()

    class _NoJointVerdictMethod:
        def evaluate_reth_joint_block(self, request: Mapping[str, Any]) -> dict[str, Any]:
            raise AssertionError("should not be called")

    with pytest.raises(FastpathUnavailableError, match="evaluate_reth_joint_block_verdict"):
        shadow.run_joint_arbiter_shadow(
            tmp_path / "no_jv_method",
            max_blocks=2,
            max_requests=20,
            rust_joint_verdict_mode="shadow",
            rust_bridge=_NoJointVerdictMethod(),
        )

    # 3. Replay tamper rejections on a valid rust_joint_verdict_mode="shadow" capture.
    monkeypatch.undo()
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._eval_reth_joint_block_verdict_fn is None:
        pytest.skip(
            "compiled liboasis_core lacks oasis_evaluate_reth_joint_block_verdict_json export"
        )

    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    cap_dir = tmp_path / "tamper_jv_cap"
    report = shadow.run_joint_arbiter_shadow(
        cap_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_joint_verdict_mode="shadow",
        rust_bridge=real_bridge,
        http_post=server,
        clock=_make_step_clock(),
    )
    plan_sha = str(report["config"]["plan"]["plan_sha256"])
    report_path = cap_dir / "shadow_report.json"
    orig_bytes = report_path.read_bytes()

    # 3a. all_exact_matched=True with non-empty mismatches -> rejected fail-closed (exit 2)!
    doc_a = json.loads(orig_bytes)
    doc_a["blocks"][0]["rust_joint_verdict_shadow"]["mismatches_count"] = 1
    doc_a["blocks"][0]["rust_joint_verdict_shadow"]["winner_matched"] = False
    doc_a["blocks"][0]["rust_joint_verdict_shadow"]["mismatches"] = [
        {
            "stage": "winner",
            "target": "winner",
            "fields": ["estimated_gas"],
            "python": {"estimated_gas": 181_900},
            "rust": {"estimated_gas": 181_901},
        }
    ]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_a)))
    with pytest.raises(ValueError, match=r"all_exact_matched \(True\) inconsistent"):
        replay.replay_joint_arbiter(report_path, plan_sha)
    assert (
        replay.main(
            [
                "--shadow",
                str(report_path),
                "--expected-plan-sha256",
                plan_sha,
                "--out",
                str(tmp_path / "tamper_jv_cli_out.json"),
            ]
        )
        == 2
    )

    # 3b. Forged decision_sha256 while decision_sha256_matched=True -> rejected!
    doc_b = json.loads(orig_bytes)
    doc_b["blocks"][0]["rust_joint_verdict_shadow"]["decision_sha256"] = "0" * 64
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_b)))
    with pytest.raises(ValueError, match="disagrees with raw-byte recomputed decision_sha256"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3c. Forged python side in primary mismatch -> rejected!
    doc_c = json.loads(orig_bytes)
    doc_c["blocks"][0]["rust_joint_verdict_shadow"]["all_exact_matched"] = False
    doc_c["blocks"][0]["rust_joint_verdict_shadow"]["decision_sha256"] = "0" * 64
    doc_c["blocks"][0]["rust_joint_verdict_shadow"]["decision_sha256_matched"] = False
    doc_c["blocks"][0]["rust_joint_verdict_shadow"]["mismatches_count"] = 1
    doc_c["blocks"][0]["rust_joint_verdict_shadow"]["mismatches"] = [
        {
            "stage": "primary",
            "target": "primary",
            "fields": ["decision_sha256"],
            "python": {"decision_sha256": "1" * 64},
            "rust": {"decision_sha256": "0" * 64},
        }
    ]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_c)))
    with pytest.raises(ValueError, match=r"python\.decision_sha256 disagrees"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3d. Counter mismatch (stress_verdicts_matched inconsistent with mismatches) -> rejected!
    doc_d = json.loads(orig_bytes)
    doc_d["blocks"][0]["rust_joint_verdict_shadow"]["stress_verdicts_matched"] = 3
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_d)))
    with pytest.raises(ValueError, match="stress mismatch count"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3e. lifecycle_calibrated=True on a non-lifecycle capture -> rejected!
    doc_e = json.loads(orig_bytes)
    doc_e["blocks"][0]["rust_joint_verdict_shadow"]["lifecycle_calibrated"] = True
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_e)))
    with pytest.raises(ValueError, match="lifecycle_calibrated"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3f. Missing key in rust_joint_verdict_shadow -> rejected!
    doc_f = json.loads(orig_bytes)
    del doc_f["blocks"][0]["rust_joint_verdict_shadow"]["winning_quote_matched"]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_f)))
    with pytest.raises(ValueError, match="missing or unexpected keys"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3g. Bool latency (non-strict int) -> rejected!
    doc_g = json.loads(orig_bytes)
    doc_g["blocks"][0]["rust_joint_verdict_shadow"]["rust_us"] = True
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_g)))
    with pytest.raises(ValueError, match="rust_us"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3h. Float latency in raw JSON -> rejected!
    doc_h = json.loads(orig_bytes)
    py_us = doc_h["blocks"][0]["rust_joint_verdict_shadow"]["python_us"]
    report_path.write_text(
        orig_bytes.decode("utf-8").replace(f'"python_us":{py_us}', f'"python_us":{py_us}.5', 1),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="floating-point"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3i. Tampered authority flag inside rust_joint_verdict_shadow -> rejected!
    doc_i = json.loads(orig_bytes)
    doc_i["blocks"][0]["rust_joint_verdict_shadow"]["execution_eligible"] = True
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_i)))
    with pytest.raises(ValueError, match="execution_eligible"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3j. Tampered summary["rust_joint_verdict_shadow"] disagrees with recomputation -> rejected!
    doc_j = json.loads(orig_bytes)
    doc_j["summary"]["rust_joint_verdict_shadow"]["total_python_us"] = (
        doc_j["summary"]["rust_joint_verdict_shadow"]["total_python_us"] + 1
    )
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_j)))
    with pytest.raises(ValueError, match="summary disagrees"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3k. Stripping config["rust_joint_verdict_mode"] while plan requires shadow -> rejected!
    doc_k = json.loads(orig_bytes)
    del doc_k["config"]["rust_joint_verdict_mode"]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_k)))
    with pytest.raises(ValueError, match=r"invalid config\.rust_joint_verdict_mode"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3l. Tampered raw RPC evidence file SHA-256 fails closed with exit 2 even in shadow replay!
    report_path.write_bytes(orig_bytes)
    rpc_file = cap_dir / report["evidence"][0]["response_path"]
    orig_rpc_bytes = rpc_file.read_bytes()
    try:
        rpc_file.write_bytes(orig_rpc_bytes + b" ")
        assert (
            replay.main(
                [
                    "--shadow",
                    str(report_path),
                    "--expected-plan-sha256",
                    plan_sha,
                    "--rust-joint-verdict-mode",
                    "shadow",
                    "--out",
                    str(tmp_path / "tamper_rpc_jv_out.json"),
                ],
                rust_joint_verdict_bridge=real_bridge,
            )
            == 2
        )
    finally:
        rpc_file.write_bytes(orig_rpc_bytes)

    # Restore valid bytes and confirm clean replay succeeds.
    clean_rep = replay.replay_joint_arbiter(report_path, plan_sha)
    assert clean_rep["rust_joint_verdict_shadow"]["all_exact_matched"] is True

    # 3m. Native FastpathBridge missing _eval_reth_joint_block_verdict_fn fails closed BEFORE I/O!
    saved_fn = real_bridge._eval_reth_joint_block_verdict_fn
    try:
        real_bridge._eval_reth_joint_block_verdict_fn = None
        missing_export_dir = tmp_path / "missing_jv_export"
        with pytest.raises(
            FastpathUnavailableError, match="oasis_evaluate_reth_joint_block_verdict_json"
        ):
            shadow.run_joint_arbiter_shadow(
                missing_export_dir,
                max_blocks=2,
                max_requests=20,
                rust_joint_verdict_mode="shadow",
                rust_bridge=real_bridge,
            )
        assert not missing_export_dir.exists()
    finally:
        real_bridge._eval_reth_joint_block_verdict_fn = saved_fn

    # 4. Stray rust_joint_verdict_shadow / mode="off" on default Wave 30-37 capture!
    off_dir, off_plan_sha = _run_clean_two_block_capture(tmp_path, "stray_jv_off")
    off_path = off_dir / "shadow_report.json"
    off_orig = off_path.read_bytes()

    off_doc = json.loads(off_orig)
    off_doc["blocks"][0]["rust_joint_verdict_shadow"] = {
        "mode": "shadow",
        "all_exact_matched": True,
    }
    off_path.write_bytes(canonical_json(shadow.seal_report(off_doc)))
    with pytest.raises(
        ValueError, match="rust_joint_verdict_shadow while rust_joint_verdict_mode=off"
    ):
        replay.replay_joint_arbiter(off_path, off_plan_sha)

    off_doc2 = json.loads(off_orig)
    off_doc2["summary"]["rust_joint_verdict_shadow"] = {
        "mode": "shadow",
        "all_exact_matched": True,
        **shadow.authority_flags(),
    }
    off_path.write_bytes(canonical_json(shadow.seal_report(off_doc2)))
    with pytest.raises(
        ValueError, match="rust_joint_verdict_shadow while rust_joint_verdict_mode=off"
    ):
        replay.replay_joint_arbiter(off_path, off_plan_sha)

    off_doc3 = json.loads(off_orig)
    off_doc3["config"]["rust_joint_verdict_mode"] = "off"
    off_path.write_bytes(canonical_json(shadow.seal_report(off_doc3)))
    with pytest.raises(ValueError, match=r"invalid config\.rust_joint_verdict_mode"):
        replay.replay_joint_arbiter(off_path, off_plan_sha)


# ---------------------------------------------------------------------------
# 16. Hexa-Rust Single-FFI Multi-Size Optimal Burn-Size Sweep Shadow Mode
#     (--rust-size-sweep-mode {off,shadow}, --sweep-sizes-reth)
# ---------------------------------------------------------------------------


def test_rust_size_sweep_default_off_compatibility_and_decimal_parser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Exact pure-integer decimal parsing of --sweep-sizes-reth (zero floats!).
    assert shadow.parse_sweep_sizes_reth(shadow.DEFAULT_SWEEP_SIZES_RETH) == (
        50_000_000_000_000_000,
        100_000_000_000_000_000,
        250_000_000_000_000_000,
        500_000_000_000_000_000,
        1_000_000_000_000_000_000,
        2_000_000_000_000_000_000,
        5_000_000_000_000_000_000,
    )
    assert shadow.parse_sweep_sizes_reth("2, 0.000000000000000001, 0.5") == (
        1,
        500_000_000_000_000_000,
        2_000_000_000_000_000_000,
    )
    assert len(shadow.parse_sweep_sizes_reth(",".join(str(i) for i in range(1, 32)))) == 31

    for bad_raw in (
        "",
        "   ",
        "0",
        "0.0",
        "-1",
        "01",
        "1e-1",
        "0.0000000000000000001",  # 19 decimal places
        "1,1.0",  # duplicate
        ",".join(str(i) for i in range(1, 33)),  # 32 > max 31
        str(1 << 127),  # >= 2**127 wei
    ):
        with pytest.raises(ValueError):
            shadow.parse_sweep_sizes_reth(bad_raw)

    # 2. Per-block sweep grid builder: ensures probe_size_reth_wei + causal EIP-4895 injection
    #    while strictly keeping total len <= 32.
    base_3 = (50_000_000_000_000_000, 250_000_000_000_000_000, 1_000_000_000_000_000_000)
    pred_ok = {
        "minipool_count": 1,
        "total_minipool_user_share_wei": 1_425_000_000_000_000_000,
        "predicted_reth_floor_wei": 1_645_299_145_299_145_299,
    }
    sizes_with_probe_and_mp, inj_wei, inj_flag = shadow.build_block_sweep_sizes_reth_wei(
        base_3,
        probe_size_reth_wei=100_000_000_000_000_000,
        minipool_prediction=pred_ok,
    )
    assert sizes_with_probe_and_mp == (
        50_000_000_000_000_000,
        100_000_000_000_000_000,
        250_000_000_000_000_000,
        1_000_000_000_000_000_000,
        1_645_299_145_299_145_299,
    )
    assert inj_wei == 1_645_299_145_299_145_299
    assert inj_flag is True

    # Zero minipools -> no EIP-4895 injection even if parent_collateral_wei gave floor > 0.
    sizes_no_mp, inj_wei_0, inj_flag_0 = shadow.build_block_sweep_sizes_reth_wei(
        base_3,
        probe_size_reth_wei=100_000_000_000_000_000,
        minipool_prediction={
            "minipool_count": 0,
            "total_minipool_user_share_wei": 0,
            "predicted_reth_floor_wei": 427_350_427_350_427_350,
        },
    )
    assert len(sizes_no_mp) == 4
    assert inj_wei_0 is None
    assert inj_flag_0 is False

    # 31 custom sizes excluding probe -> adding probe hits 32, so EIP-4895 does not exceed 32!
    sizes_31 = tuple(i * 10**18 for i in range(1, 32))
    sizes_capped, inj_wei_cap, inj_flag_cap = shadow.build_block_sweep_sizes_reth_wei(
        sizes_31,
        probe_size_reth_wei=100_000_000_000_000_000,
        minipool_prediction=pred_ok,
    )
    assert len(sizes_capped) == 32
    assert 100_000_000_000_000_000 in sizes_capped
    assert inj_wei_cap is None
    assert inj_flag_cap is False

    # 3. Default off mode preserves 100% Wave 30-39 plan_sha256 & zero FastpathBridge loading!
    plan_default = shadow.build_joint_arbiter_plan(
        probe_size_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
        inventory_reth_wei=0,
        inventory_refill_cost_bps=5,
        haircut_bps_candidates=(10,),
        stress_base_fees=shadow.parse_stress_base_fees_gwei(shadow.DEFAULT_STRESS_BASE_FEES_GWEI),
        confirmations=0,
    )
    plan_explicit_off = shadow.build_joint_arbiter_plan(
        probe_size_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
        inventory_reth_wei=0,
        inventory_refill_cost_bps=5,
        haircut_bps_candidates=(10,),
        stress_base_fees=shadow.parse_stress_base_fees_gwei(shadow.DEFAULT_STRESS_BASE_FEES_GWEI),
        confirmations=0,
        rust_size_sweep_mode="off",
    )
    assert plan_default == plan_explicit_off
    assert "rust_size_sweep_mode" not in plan_default
    assert "sweep_sizes_reth_wei" not in plan_default

    def _forbid_bridge_load(*_args: object, **_kwargs: object) -> FastpathBridge:
        raise AssertionError("FastpathBridge must not be constructed when size sweep mode is off")

    monkeypatch.setattr(shadow, "_load_default_fastpath_bridge", _forbid_bridge_load)
    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads[:2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    out_dir = tmp_path / "size_sweep_off"
    report = shadow.run_joint_arbiter_shadow(
        out_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_size_sweep_mode="off",
        http_post=server,
        clock=_make_step_clock(),
    )
    assert "rust_size_sweep_mode" not in report["config"]
    assert "sweep_sizes_reth_wei" not in report["config"]
    assert "rust_size_sweep_shadow" not in report["summary"]
    for blk in report["blocks"]:
        assert "rust_size_sweep_shadow" not in blk

    rep = replay.replay_joint_arbiter(
        out_dir / "shadow_report.json",
        report["config"]["plan"]["plan_sha256"],
    )
    assert "rust_size_sweep_shadow" not in rep


def test_rust_size_sweep_shadow_hexa_rust_real_native_lib_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._eval_reth_joint_block_size_sweep_fn is None:
        pytest.skip(
            "compiled liboasis_core lacks oasis_evaluate_reth_joint_block_size_sweep_json export"
        )

    init_calls = 0

    def _counting_default_bridge() -> FastpathBridge:
        nonlocal init_calls
        init_calls += 1
        return real_bridge

    monkeypatch.setattr(shadow, "_load_default_fastpath_bridge", _counting_default_bridge)

    headers, multicalls, heads = _build_three_block_fixture()
    expected_sweep_summary_keys = {
        "mode",
        "blocks_compared",
        "blocks_all_exact",
        "blocks_mismatched",
        "total_sizes_compared",
        "total_mismatches",
        "all_exact_matched",
        "optimal_route_win_counts",
        "optimal_size_beats_fixed_probe_blocks",
        "eip4895_predicted_sizes_injected",
        "median_rust_us",
        "median_python_us",
        "total_rust_us",
        "total_python_us",
        "speedup_ratio",
        "counts_toward_direct_5bps_gate",
        "execution_eligible",
        "release_permitted",
        "promotion_evaluated",
    }

    # 1. Standalone --rust-size-sweep-mode shadow with inventory straddling sweep sizes.
    solo_server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    solo_dir = tmp_path / "capture_size_sweep_solo"
    solo_replay_out = tmp_path / "replay_size_sweep_solo.json"
    solo_replay_live_out = tmp_path / "replay_size_sweep_solo_live.json"

    rc_solo = shadow.main(
        [
            "--out",
            str(solo_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "0",
            "--inventory-reth-wei",
            str(DEFAULT_PROBE_SIZE_RETH_WEI),
            "--rust-size-sweep-mode",
            "shadow",
        ],
        http_post=solo_server,
        clock=_make_step_clock(),
    )
    assert rc_solo == 0
    assert init_calls == 1

    solo_stdout = json.loads(capsys.readouterr().out.strip())
    assert solo_stdout["rust_size_sweep_blocks_all_exact"] == 3
    assert solo_stdout["rust_size_sweep_total_sizes_compared"] == 22
    assert solo_stdout["rust_size_sweep_total_mismatches"] == 0
    assert solo_stdout["rust_size_sweep_optimal_beats_fixed_blocks"] == 3

    solo_doc = json.loads((solo_dir / "shadow_report.json").read_bytes())
    _assert_no_floats(solo_doc)
    _assert_isolated(solo_doc)
    assert solo_doc["config"]["rust_size_sweep_mode"] == "shadow"
    assert solo_doc["config"]["plan"]["rust_size_sweep_mode"] == "shadow"
    assert solo_doc["config"]["sweep_sizes_reth_wei"] == [
        str(s) for s in shadow.DEFAULT_SWEEP_SIZES_RETH_WEI
    ]
    assert (
        solo_doc["config"]["plan"]["sweep_sizes_reth_wei"]
        == solo_doc["config"]["sweep_sizes_reth_wei"]
    )
    for absent in (
        "rust_direct_shadow",
        "rust_two_hop_shadow",
        "rust_arbiter_shadow",
        "rust_joint_block_shadow",
        "rust_joint_verdict_shadow",
    ):
        assert absent not in solo_doc["summary"]

    # Block 0 & 1: 7 canonical sizes; Block 2: 8 sizes (7 canonical + EIP-4895 predicted burn!).
    for idx, blk in enumerate(solo_doc["blocks"]):
        sw = blk["rust_size_sweep_shadow"]
        assert sw["mode"] == "shadow"
        assert sw["schema"] == shadow.RUST_SIZE_SWEEP_SCHEMA
        assert sw["all_exact_matched"] is True
        assert sw["lifecycle_calibrated"] is False
        assert sw["optimal_matched"] is True
        assert sw["mismatches_count"] == 0
        assert sw["mismatches"] == []
        assert sw["has_optimal"] is True
        assert sw["optimal_beats_fixed_probe"] is True
        assert type(sw["optimal_net_gain_over_fixed_wei"]) is int
        assert sw["optimal_net_gain_over_fixed_wei"] > 0
        _assert_isolated(sw)
        if idx < 2:
            assert sw["sizes_compared"] == 7
            assert sw["sizes_exact_matched"] == 7
            assert sw["eip4895_predicted_size_injected"] is False
            assert sw["eip4895_predicted_size_wei"] is None
        else:
            expected_pred_str = str(blk["minipool_prediction"]["predicted_reth_floor_wei"])
            assert sw["sizes_compared"] == 8
            assert sw["sizes_exact_matched"] == 8
            assert sw["eip4895_predicted_size_injected"] is True
            assert sw["eip4895_predicted_size_wei"] == expected_pred_str
            assert expected_pred_str in sw["sweep_sizes_reth_wei"]

    rss_solo = solo_doc["summary"]["rust_size_sweep_shadow"]
    assert set(rss_solo.keys()) == expected_sweep_summary_keys
    assert rss_solo["mode"] == "shadow"
    assert rss_solo["blocks_compared"] == 3
    assert rss_solo["blocks_all_exact"] == 3
    assert rss_solo["blocks_mismatched"] == 0
    assert rss_solo["total_sizes_compared"] == 22
    assert rss_solo["total_mismatches"] == 0
    assert rss_solo["all_exact_matched"] is True
    assert set(rss_solo["optimal_route_win_counts"].keys()) == {
        "direct_single",
        "direct_split",
        "light_inventory",
        "none",
        "wsteth_two_hop",
    }
    assert sum(rss_solo["optimal_route_win_counts"].values()) == 3
    assert rss_solo["optimal_size_beats_fixed_probe_blocks"] == 3
    assert rss_solo["eip4895_predicted_sizes_injected"] == 1
    _assert_isolated(rss_solo)

    # Recorded offline replay (0 RPC, 0 Rust calls) verifies every sweep block & mirrors summary!
    init_calls = 0
    rc_solo_rep = replay.main(
        [
            "--shadow",
            str(solo_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            solo_doc["config"]["plan"]["plan_sha256"],
            "--out",
            str(solo_replay_out),
        ]
    )
    assert rc_solo_rep == 0
    assert init_calls == 0
    solo_rep_stdout = json.loads(capsys.readouterr().out.strip())
    assert solo_rep_stdout["rust_size_sweep_all_exact_matched"] is True
    assert solo_rep_stdout["rust_size_sweep_blocks_all_exact"] == 3
    assert solo_rep_stdout["rust_size_sweep_total_sizes_compared"] == 22
    assert solo_rep_stdout["rust_size_sweep_total_mismatches"] == 0
    solo_rep_doc = json.loads(solo_replay_out.read_bytes())
    _assert_no_floats(solo_rep_doc)
    _assert_isolated(solo_rep_doc)
    assert solo_rep_doc["requests_used"] == 0
    assert solo_rep_doc["rust_size_sweep_shadow"] == rss_solo

    # Live offline replay with BOTH --rust-joint-verdict-mode shadow AND --rust-size-sweep-mode
    # shadow shares ONE FastpathBridge() (init_calls == 1)!
    init_calls = 0
    rc_solo_rep_live = replay.main(
        [
            "--shadow",
            str(solo_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            solo_doc["config"]["plan"]["plan_sha256"],
            "--rust-joint-verdict-mode",
            "shadow",
            "--rust-size-sweep-mode",
            "shadow",
            "--out",
            str(solo_replay_live_out),
        ]
    )
    assert rc_solo_rep_live == 0
    assert init_calls == 1
    _ = capsys.readouterr()
    solo_rep_live_doc = json.loads(solo_replay_live_out.read_bytes())
    assert set(solo_rep_live_doc["rust_size_sweep_shadow"].keys()) == expected_sweep_summary_keys
    assert solo_rep_live_doc["rust_size_sweep_shadow"]["all_exact_matched"] is True
    assert solo_rep_live_doc["rust_size_sweep_shadow"]["total_sizes_compared"] == 22
    assert solo_rep_live_doc["rust_size_sweep_shadow"]["eip4895_predicted_sizes_injected"] == 1
    assert solo_rep_live_doc["rust_joint_verdict_shadow"]["all_exact_matched"] is True

    # 2. Offline --rust-size-sweep-mode shadow with custom --sweep-sizes-reth on legacy off capture.
    off_cap_dir, off_plan_sha = _run_clean_two_block_capture(tmp_path, "legacy_off_for_sweep")
    init_calls = 0
    off_replay_sweep_out = tmp_path / "legacy_off_replay_sweep.json"
    rc_off_sweep = replay.main(
        [
            "--shadow",
            str(off_cap_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            off_plan_sha,
            "--rust-size-sweep-mode",
            "shadow",
            "--sweep-sizes-reth",
            "0.05,0.25,1,3",
            "--out",
            str(off_replay_sweep_out),
        ]
    )
    assert rc_off_sweep == 0
    assert init_calls == 1
    _ = capsys.readouterr()
    off_rep_doc = json.loads(off_replay_sweep_out.read_bytes())
    assert set(off_rep_doc["rust_size_sweep_shadow"].keys()) == expected_sweep_summary_keys
    assert off_rep_doc["rust_size_sweep_shadow"]["all_exact_matched"] is True
    assert off_rep_doc["rust_size_sweep_shadow"]["blocks_compared"] == 2
    # 4 custom sizes + probe (0.1 rETH auto-included) = 5 sizes * 2 blocks = 10 sizes compared!
    assert off_rep_doc["rust_size_sweep_shadow"]["total_sizes_compared"] == 10

    # 3. Hexa-Rust combined E2E: ALL SIX Rust shadow modes share ONE FastpathBridge()!
    init_calls = 0
    hexa_server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    hexa_dir = tmp_path / "capture_hexa_rust"
    hexa_replay_out = tmp_path / "replay_hexa_rust.json"

    rc_hexa = shadow.main(
        [
            "--out",
            str(hexa_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "0",
            "--inventory-reth-wei",
            str(DEFAULT_PROBE_SIZE_RETH_WEI),
            "--rust-direct-mode",
            "shadow",
            "--rust-two-hop-mode",
            "shadow",
            "--rust-arbiter-mode",
            "shadow",
            "--rust-joint-block-mode",
            "shadow",
            "--rust-joint-verdict-mode",
            "shadow",
            "--rust-size-sweep-mode",
            "shadow",
        ],
        http_post=hexa_server,
        clock=_make_step_clock(),
    )
    assert rc_hexa == 0
    assert init_calls == 1

    hexa_stdout = json.loads(capsys.readouterr().out.strip())
    assert hexa_stdout["rust_direct_blocks_exact_zero_wei"] == 3
    assert hexa_stdout["rust_blocks_exact_zero_wei"] == 3
    assert hexa_stdout["rust_arbiter_blocks_exact_sha256"] == 3
    assert hexa_stdout["rust_joint_block_blocks_all_exact"] == 3
    assert hexa_stdout["rust_joint_verdict_blocks_all_exact"] == 3
    assert hexa_stdout["rust_size_sweep_blocks_all_exact"] == 3
    assert hexa_stdout["rust_size_sweep_total_sizes_compared"] == 22
    assert hexa_stdout["rust_size_sweep_total_mismatches"] == 0

    hexa_doc = json.loads((hexa_dir / "shadow_report.json").read_bytes())
    _assert_no_floats(hexa_doc)
    _assert_isolated(hexa_doc)
    assert hexa_doc["summary"]["rust_direct_shadow"]["all_zero_wei_matched"] is True
    assert hexa_doc["summary"]["rust_two_hop_shadow"]["all_zero_wei_matched"] is True
    assert hexa_doc["summary"]["rust_arbiter_shadow"]["all_exact_sha256_matched"] is True
    assert hexa_doc["summary"]["rust_joint_block_shadow"]["all_exact_matched"] is True
    assert hexa_doc["summary"]["rust_joint_verdict_shadow"]["all_exact_matched"] is True
    assert hexa_doc["summary"]["rust_size_sweep_shadow"]["all_exact_matched"] is True

    rc_hexa_rep = replay.main(
        [
            "--shadow",
            str(hexa_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            hexa_doc["config"]["plan"]["plan_sha256"],
            "--out",
            str(hexa_replay_out),
        ]
    )
    assert rc_hexa_rep == 0
    hexa_rep_stdout = json.loads(capsys.readouterr().out.strip())
    assert hexa_rep_stdout["rust_direct_all_zero_wei_matched"] is True
    assert hexa_rep_stdout["rust_all_zero_wei_matched"] is True
    assert hexa_rep_stdout["rust_arbiter_all_exact_sha256_matched"] is True
    assert hexa_rep_stdout["rust_joint_block_all_exact_matched"] is True
    assert hexa_rep_stdout["rust_joint_verdict_all_exact_matched"] is True
    assert hexa_rep_stdout["rust_size_sweep_all_exact_matched"] is True
    hexa_rep_doc = json.loads(hexa_replay_out.read_bytes())
    assert hexa_rep_doc["rust_size_sweep_shadow"] == hexa_doc["summary"]["rust_size_sweep_shadow"]


def test_rust_size_sweep_shadow_with_lifecycle_model_real_native_lib_e2e(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._eval_reth_joint_block_size_sweep_fn is None:
        pytest.skip(
            "compiled liboasis_core lacks oasis_evaluate_reth_joint_block_size_sweep_json export"
        )

    model_payload = _build_calibrated_slow_decay_model()
    model_path = tmp_path / "lifecycle_model_sweep.json"
    model_path.write_bytes(canonical_json(model_payload))

    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    cap_dir = tmp_path / "capture_size_sweep_lifecycle"
    replay_out = tmp_path / "replay_size_sweep_lifecycle.json"
    replay_live_out = tmp_path / "replay_size_sweep_lifecycle_live.json"

    # Inventory 0.25 rETH straddles sweep sizes (0.05, 0.1, 0.5, 2) + EIP-4895 on block 2!
    rc = shadow.main(
        [
            "--out",
            str(cap_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "0",
            "--inventory-reth-wei",
            "250000000000000000",
            "--lifecycle-model-json",
            str(model_path),
            "--fast-inclusion-lag-blocks",
            "1",
            "--slow-inclusion-lag-blocks",
            "2",
            "--rust-size-sweep-mode",
            "shadow",
            "--sweep-sizes-reth",
            "0.05,0.1,0.5,2",
        ],
        http_post=server,
        clock=_make_step_clock(),
        rust_size_sweep_bridge=real_bridge,
    )
    assert rc == 0

    stdout_doc = json.loads(capsys.readouterr().out.strip())
    assert stdout_doc["rust_size_sweep_blocks_all_exact"] == 3
    assert stdout_doc["rust_size_sweep_total_sizes_compared"] == 13  # 4 + 4 + 5 (EIP-4895)
    assert stdout_doc["rust_size_sweep_total_mismatches"] == 0

    shadow_doc = json.loads((cap_dir / "shadow_report.json").read_bytes())
    _assert_no_floats(shadow_doc)
    _assert_isolated(shadow_doc)
    for blk in shadow_doc["blocks"]:
        sw = blk["rust_size_sweep_shadow"]
        assert sw["all_exact_matched"] is True
        assert sw["lifecycle_calibrated"] is True
        assert sw["mismatches_count"] == 0

    rss = shadow_doc["summary"]["rust_size_sweep_shadow"]
    assert rss["all_exact_matched"] is True
    assert rss["blocks_all_exact"] == 3
    assert rss["total_sizes_compared"] == 13
    assert rss["eip4895_predicted_sizes_injected"] == 1

    rc_rep = replay.main(
        [
            "--shadow",
            str(cap_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            shadow_doc["config"]["plan"]["plan_sha256"],
            "--expected-lifecycle-model-json",
            str(model_path),
            "--out",
            str(replay_out),
        ]
    )
    assert rc_rep == 0
    _ = capsys.readouterr()
    rep_doc = json.loads(replay_out.read_bytes())
    assert rep_doc["rust_size_sweep_shadow"] == rss

    # Live offline replay with --rust-size-sweep-mode shadow & lifecycle model!
    rc_rep_live = replay.main(
        [
            "--shadow",
            str(cap_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            shadow_doc["config"]["plan"]["plan_sha256"],
            "--expected-lifecycle-model-json",
            str(model_path),
            "--rust-size-sweep-mode",
            "shadow",
            "--out",
            str(replay_live_out),
        ],
        rust_size_sweep_bridge=real_bridge,
    )
    assert rc_rep_live == 0
    _ = capsys.readouterr()
    rep_live_doc = json.loads(replay_live_out.read_bytes())
    assert rep_live_doc["rust_size_sweep_shadow"]["all_exact_matched"] is True
    assert rep_live_doc["rust_size_sweep_shadow"]["total_sizes_compared"] == 13
    assert rep_live_doc["rust_size_sweep_shadow"]["eip4895_predicted_sizes_injected"] == 1


def test_rust_size_sweep_shadow_captures_mock_mismatches_and_exits_3(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._eval_reth_joint_block_size_sweep_fn is None:
        pytest.skip(
            "compiled liboasis_core lacks oasis_evaluate_reth_joint_block_size_sweep_json export"
        )

    class _DivergentSizeSweepBridge:
        def __init__(self, inner: FastpathBridge) -> None:
            self._inner = inner
            self._calls = 0

        def evaluate_reth_joint_block_size_sweep(
            self, request: Mapping[str, Any]
        ) -> dict[str, Any]:
            resp = json.loads(
                canonical_json(self._inner.evaluate_reth_joint_block_size_sweep(request))
            )
            call_idx = self._calls
            self._calls += 1
            if call_idx == 0:
                # Block 0: corrupt first size entry (decision_sha256 + direct_best_eth_in_wei).
                row0 = resp["results"][0]
                row0["decision_sha256"] = "0" * 64
                if row0["direct_best_eth_in_wei"] is not None:
                    row0["direct_best_eth_in_wei"] = int(row0["direct_best_eth_in_wei"]) + 1
            elif call_idx == 1:
                # Block 1: corrupt global optimal fields only.
                resp["best_decision_sha256"] = "f" * 64
                if resp["best_expected_net_profit_wei"] is not None:
                    resp["best_expected_net_profit_wei"] = (
                        int(resp["best_expected_net_profit_wei"]) + 7
                    )
            elif call_idx == 2:
                # Block 2: corrupt BOTH a size entry (winner_expected_net_profit_wei) AND optimal.
                last_row = resp["results"][-1]
                assert last_row["winner_expected_net_profit_wei"] is not None
                last_row["winner_expected_net_profit_wei"] = (
                    int(last_row["winner_expected_net_profit_wei"]) - 1
                )
                resp["has_optimal"] = False
                resp["eligible_sizes_count"] = 0
                resp["best_size_reth_wei"] = None
                resp["best_decision_sha256"] = None
                resp["best_route_family"] = None
                resp["best_route_id"] = None
                resp["best_expected_net_profit_wei"] = None
                resp["best_policy_max_bribe_wei"] = None
            return resp

    headers, multicalls, heads = _build_three_block_fixture()

    ctrl_server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    ctrl_dir = tmp_path / "sw_ctrl_off"
    ctrl_report = shadow.run_joint_arbiter_shadow(
        ctrl_dir,
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=0,
        http_post=ctrl_server,
        clock=_make_step_clock(),
    )

    div_server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    div_dir = tmp_path / "sw_div_shadow"
    div_report = shadow.run_joint_arbiter_shadow(
        div_dir,
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_size_sweep_mode="shadow",
        rust_size_sweep_bridge=_DivergentSizeSweepBridge(real_bridge),
        http_post=div_server,
        clock=_make_step_clock(),
    )
    assert div_report["fault"] is None
    _assert_no_floats(div_report)

    # Canonical Python outputs remain 100% unmutated!
    for ctrl_blk, div_blk in zip(ctrl_report["blocks"], div_report["blocks"], strict=True):
        assert div_blk["direct_quotes"] == ctrl_blk["direct_quotes"]
        assert div_blk["wsteth_ladder"] == ctrl_blk["wsteth_ladder"]
        assert div_blk["arbitration"] == ctrl_blk["arbitration"]
        assert div_blk["decision_sha256"] == ctrl_blk["decision_sha256"]

    sw0 = div_report["blocks"][0]["rust_size_sweep_shadow"]
    assert sw0["all_exact_matched"] is False
    assert sw0["sizes_exact_matched"] == 6
    assert sw0["optimal_matched"] is True
    assert sw0["mismatches_count"] == 1
    assert sw0["mismatches"][0]["stage"] == "size_entry"

    sw1 = div_report["blocks"][1]["rust_size_sweep_shadow"]
    assert sw1["all_exact_matched"] is False
    assert sw1["sizes_exact_matched"] == 7
    assert sw1["optimal_matched"] is False
    assert sw1["mismatches_count"] == 1
    assert sw1["mismatches"][0]["stage"] == "optimal"

    sw2 = div_report["blocks"][2]["rust_size_sweep_shadow"]
    assert sw2["all_exact_matched"] is False
    assert sw2["sizes_compared"] == 8
    assert sw2["sizes_exact_matched"] == 7
    assert sw2["optimal_matched"] is False
    assert sw2["mismatches_count"] == 2
    assert {m["stage"] for m in sw2["mismatches"]} == {"size_entry", "optimal"}

    rss_sum = div_report["summary"]["rust_size_sweep_shadow"]
    assert rss_sum["blocks_compared"] == 3
    assert rss_sum["blocks_all_exact"] == 0
    assert rss_sum["blocks_mismatched"] == 3
    assert rss_sum["total_sizes_compared"] == 22
    assert rss_sum["total_mismatches"] == 4
    assert rss_sum["all_exact_matched"] is False

    # Offline replay accepts honest un-tampered mismatch report and exits with code 3!
    replay_out = tmp_path / "sw_div_replay.json"
    rc_rep = replay.main(
        [
            "--shadow",
            str(div_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            div_report["config"]["plan"]["plan_sha256"],
            "--out",
            str(replay_out),
        ]
    )
    assert rc_rep == 3
    rep_stdout = json.loads(capsys.readouterr().out.strip())
    assert rep_stdout["rust_size_sweep_all_exact_matched"] is False
    assert rep_stdout["rust_size_sweep_blocks_all_exact"] == 0
    assert rep_stdout["rust_size_sweep_total_mismatches"] == 4
    rep_doc = json.loads(replay_out.read_bytes())
    assert rep_doc["rust_size_sweep_shadow"] == rss_sum

    # Live offline replay with --rust-size-sweep-mode shadow & divergent bridge exits with code 3!
    live_div_out = tmp_path / "sw_div_replay_live.json"
    rc_live_div = replay.main(
        [
            "--shadow",
            str(ctrl_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            ctrl_report["config"]["plan"]["plan_sha256"],
            "--rust-size-sweep-mode",
            "shadow",
            "--out",
            str(live_div_out),
        ],
        rust_size_sweep_bridge=_DivergentSizeSweepBridge(real_bridge),
    )
    assert rc_live_div == 3
    _ = capsys.readouterr()
    live_div_doc = json.loads(live_div_out.read_bytes())
    assert live_div_doc["rust_size_sweep_shadow"]["all_exact_matched"] is False
    assert live_div_doc["rust_size_sweep_shadow"]["total_mismatches"] == 4


def test_rust_size_sweep_shadow_fail_closed_validation_and_replay_tamper_rejections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Invalid rust_size_sweep_mode or invalid sweep_sizes_reth rejected BEFORE any I/O.
    for bad_mode in ("invalid", True, 1, None):
        with pytest.raises(ValueError, match="rust_size_sweep_mode"):
            shadow.run_joint_arbiter_shadow(
                tmp_path / f"bad_sw_mode_{bad_mode}",
                max_blocks=2,
                max_requests=20,
                rust_size_sweep_mode=bad_mode,  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="rust_size_sweep_mode"):
            replay.replay_joint_arbiter(
                tmp_path / "nonexistent_shadow.json",
                "a" * 64,
                rust_size_sweep_mode=bad_mode,  # type: ignore[arg-type]
            )

    bad_sizes_dir = tmp_path / "bad_sweep_sizes_out"
    rc_bad_sizes = shadow.main(
        [
            "--out",
            str(bad_sizes_dir),
            "--max-blocks",
            "2",
            "--max-requests",
            "20",
            "--rust-size-sweep-mode",
            "shadow",
            "--sweep-sizes-reth",
            "0,1",
        ]
    )
    assert rc_bad_sizes == 2
    assert not bad_sizes_dir.exists()

    bad_rep_sizes_out = tmp_path / "bad_rep_sweep_sizes.json"
    rc_bad_rep_sizes = replay.main(
        [
            "--shadow",
            str(tmp_path / "nonexistent_shadow.json"),
            "--expected-plan-sha256",
            "a" * 64,
            "--rust-size-sweep-mode",
            "shadow",
            "--sweep-sizes-reth",
            "1,1.0",
            "--out",
            str(bad_rep_sizes_out),
        ]
    )
    assert rc_bad_rep_sizes == 2
    assert not bad_rep_sizes_out.exists()

    # 2. Missing native library fails closed BEFORE creating out_dir or replay --out!
    monkeypatch.setenv("OASIS_CORE_LIB_PATH", str(tmp_path / "missing_liboasis_core.dylib"))
    monkeypatch.delenv("OASIS_FASTPATH_LIB", raising=False)
    missing_dir = tmp_path / "missing_sw_lib_out"
    rc_missing = shadow.main(
        [
            "--out",
            str(missing_dir),
            "--max-blocks",
            "2",
            "--max-requests",
            "20",
            "--rust-size-sweep-mode",
            "shadow",
        ]
    )
    assert rc_missing == 2
    assert not missing_dir.exists()

    missing_rep_out = tmp_path / "missing_sw_rep_out.json"
    rc_missing_rep = replay.main(
        [
            "--shadow",
            str(tmp_path / "nonexistent_shadow.json"),
            "--expected-plan-sha256",
            "a" * 64,
            "--rust-size-sweep-mode",
            "shadow",
            "--out",
            str(missing_rep_out),
        ]
    )
    assert rc_missing_rep == 2
    assert not missing_rep_out.exists()

    class _NoSizeSweepMethod:
        def evaluate_reth_joint_block_verdict(self, request: Mapping[str, Any]) -> dict[str, Any]:
            raise AssertionError("should not be called")

    with pytest.raises(FastpathUnavailableError, match="evaluate_reth_joint_block_size_sweep"):
        shadow.run_joint_arbiter_shadow(
            tmp_path / "no_sw_method",
            max_blocks=2,
            max_requests=20,
            rust_size_sweep_mode="shadow",
            rust_bridge=_NoSizeSweepMethod(),
        )

    # 3. Replay tamper rejections on a valid rust_size_sweep_mode="shadow" capture.
    monkeypatch.undo()
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._eval_reth_joint_block_size_sweep_fn is None:
        pytest.skip(
            "compiled liboasis_core lacks oasis_evaluate_reth_joint_block_size_sweep_json export"
        )

    headers, multicalls, heads = _build_three_block_fixture()
    server = _DeterministicRpcServer(
        head_sequence=heads,
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    cap_dir = tmp_path / "tamper_sw_cap"
    report = shadow.run_joint_arbiter_shadow(
        cap_dir,
        max_blocks=3,
        max_requests=40,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_size_sweep_mode="shadow",
        rust_bridge=real_bridge,
        http_post=server,
        clock=_make_step_clock(),
    )
    plan_sha = str(report["config"]["plan"]["plan_sha256"])
    report_path = cap_dir / "shadow_report.json"
    orig_bytes = report_path.read_bytes()

    # 3a. all_exact_matched=True with non-empty mismatches -> rejected fail-closed (exit 2)!
    doc_a = json.loads(orig_bytes)
    doc_a["blocks"][0]["rust_size_sweep_shadow"]["mismatches_count"] = 1
    doc_a["blocks"][0]["rust_size_sweep_shadow"]["optimal_matched"] = False
    doc_a["blocks"][0]["rust_size_sweep_shadow"]["mismatches"] = [
        {
            "stage": "optimal",
            "target": "optimal",
            "fields": ["best_decision_sha256"],
            "python": {
                "best_decision_sha256": doc_a["blocks"][0]["rust_size_sweep_shadow"][
                    "best_decision_sha256"
                ]
            },
            "rust": {"best_decision_sha256": "0" * 64},
        }
    ]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_a)))
    with pytest.raises(ValueError, match=r"all_exact_matched \(True\) inconsistent"):
        replay.replay_joint_arbiter(report_path, plan_sha)
    assert (
        replay.main(
            [
                "--shadow",
                str(report_path),
                "--expected-plan-sha256",
                plan_sha,
                "--out",
                str(tmp_path / "tamper_sw_cli_out.json"),
            ]
        )
        == 2
    )

    # 3b. Forged best_route_family / optimal_beats_fixed_probe -> rejected!
    doc_b = json.loads(orig_bytes)
    doc_b["blocks"][0]["rust_size_sweep_shadow"]["optimal_beats_fixed_probe"] = False
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_b)))
    with pytest.raises(ValueError, match="optimal_beats_fixed_probe"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3c. Forged eip4895_predicted_size_injected on block 2 -> rejected!
    doc_c = json.loads(orig_bytes)
    doc_c["blocks"][2]["rust_size_sweep_shadow"]["eip4895_predicted_size_injected"] = False
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_c)))
    with pytest.raises(ValueError, match="eip4895_predicted_size_injected"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3d. Forged python side in size_entry mismatch AND optimal mismatch -> rejected!
    doc_d = json.loads(orig_bytes)
    size0_str = doc_d["blocks"][0]["rust_size_sweep_shadow"]["sweep_sizes_reth_wei"][0]
    doc_d["blocks"][0]["rust_size_sweep_shadow"]["all_exact_matched"] = False
    doc_d["blocks"][0]["rust_size_sweep_shadow"]["sizes_exact_matched"] = 6
    doc_d["blocks"][0]["rust_size_sweep_shadow"]["mismatches_count"] = 1
    doc_d["blocks"][0]["rust_size_sweep_shadow"]["mismatches"] = [
        {
            "stage": "size_entry",
            "target": size0_str,
            "fields": ["decision_sha256"],
            "python": {"decision_sha256": "1" * 64},
            "rust": {"decision_sha256": "0" * 64},
        }
    ]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_d)))
    with pytest.raises(ValueError, match=r"python\.decision_sha256 disagrees"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    doc_d2 = json.loads(orig_bytes)
    doc_d2["blocks"][0]["rust_size_sweep_shadow"]["all_exact_matched"] = False
    doc_d2["blocks"][0]["rust_size_sweep_shadow"]["optimal_matched"] = False
    doc_d2["blocks"][0]["rust_size_sweep_shadow"]["mismatches_count"] = 1
    doc_d2["blocks"][0]["rust_size_sweep_shadow"]["mismatches"] = [
        {
            "stage": "optimal",
            "target": "optimal",
            "fields": ["best_decision_sha256"],
            "python": {"best_decision_sha256": "1" * 64},
            "rust": {"best_decision_sha256": "0" * 64},
        }
    ]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_d2)))
    with pytest.raises(ValueError, match=r"python\.best_decision_sha256 disagrees"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3e. Counter mismatch (sizes_exact_matched inconsistent with mismatches) -> rejected!
    doc_e = json.loads(orig_bytes)
    doc_e["blocks"][0]["rust_size_sweep_shadow"]["sizes_exact_matched"] = 6
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_e)))
    with pytest.raises(ValueError, match="size_entry mismatch count"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3f. lifecycle_calibrated=True on non-lifecycle capture -> rejected!
    doc_f = json.loads(orig_bytes)
    doc_f["blocks"][0]["rust_size_sweep_shadow"]["lifecycle_calibrated"] = True
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_f)))
    with pytest.raises(ValueError, match="lifecycle_calibrated"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3g. Missing key in rust_size_sweep_shadow -> rejected!
    doc_g = json.loads(orig_bytes)
    del doc_g["blocks"][0]["rust_size_sweep_shadow"]["optimal_matched"]
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_g)))
    with pytest.raises(ValueError, match="missing or unexpected keys"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3h. Bool latency & float latency -> rejected!
    doc_h1 = json.loads(orig_bytes)
    doc_h1["blocks"][0]["rust_size_sweep_shadow"]["rust_us"] = True
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_h1)))
    with pytest.raises(ValueError, match="rust_us"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    doc_h2 = json.loads(orig_bytes)
    py_us = doc_h2["blocks"][0]["rust_size_sweep_shadow"]["python_us"]
    report_path.write_text(
        orig_bytes.decode("utf-8").replace(f'"python_us":{py_us}', f'"python_us":{py_us}.5', 1),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="floating-point"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3i. Unlocked authority flag inside rust_size_sweep_shadow -> rejected!
    doc_i = json.loads(orig_bytes)
    doc_i["blocks"][0]["rust_size_sweep_shadow"]["release_permitted"] = True
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_i)))
    with pytest.raises(ValueError, match="release_permitted"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3j. Tampered summary["rust_size_sweep_shadow"] -> rejected!
    doc_j = json.loads(orig_bytes)
    doc_j["summary"]["rust_size_sweep_shadow"]["total_rust_us"] = (
        doc_j["summary"]["rust_size_sweep_shadow"]["total_rust_us"] + 1
    )
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_j)))
    with pytest.raises(ValueError, match="summary disagrees"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3k. Unsorted or stripped config.sweep_sizes_reth_wei -> rejected!
    doc_k = json.loads(orig_bytes)
    doc_k["config"]["sweep_sizes_reth_wei"] = list(
        reversed(doc_k["config"]["sweep_sizes_reth_wei"])
    )
    report_path.write_bytes(canonical_json(shadow.seal_report(doc_k)))
    with pytest.raises(ValueError, match="strictly ascending canonical"):
        replay.replay_joint_arbiter(report_path, plan_sha)

    # 3l. Tampered raw RPC evidence fails closed with exit 2 even in live size sweep replay!
    report_path.write_bytes(orig_bytes)
    rpc_file = cap_dir / report["evidence"][0]["response_path"]
    orig_rpc_bytes = rpc_file.read_bytes()
    try:
        rpc_file.write_bytes(orig_rpc_bytes + b" ")
        assert (
            replay.main(
                [
                    "--shadow",
                    str(report_path),
                    "--expected-plan-sha256",
                    plan_sha,
                    "--rust-size-sweep-mode",
                    "shadow",
                    "--out",
                    str(tmp_path / "tamper_rpc_sw_out.json"),
                ],
                rust_size_sweep_bridge=real_bridge,
            )
            == 2
        )
    finally:
        rpc_file.write_bytes(orig_rpc_bytes)

    # Restore valid bytes and confirm clean replay succeeds.
    clean_rep = replay.replay_joint_arbiter(report_path, plan_sha)
    assert clean_rep["rust_size_sweep_shadow"]["all_exact_matched"] is True

    # 3m. Native FastpathBridge missing _eval_reth_joint_block_size_sweep_fn fails BEFORE I/O!
    saved_fn = real_bridge._eval_reth_joint_block_size_sweep_fn
    try:
        real_bridge._eval_reth_joint_block_size_sweep_fn = None
        missing_export_dir = tmp_path / "missing_sw_export"
        with pytest.raises(
            FastpathUnavailableError, match="oasis_evaluate_reth_joint_block_size_sweep_json"
        ):
            shadow.run_joint_arbiter_shadow(
                missing_export_dir,
                max_blocks=2,
                max_requests=20,
                rust_size_sweep_mode="shadow",
                rust_bridge=real_bridge,
            )
        assert not missing_export_dir.exists()
    finally:
        real_bridge._eval_reth_joint_block_size_sweep_fn = saved_fn

    # 4. Stray rust_size_sweep_shadow / mode="off" on default Wave 30-39 capture!
    off_dir, off_plan_sha = _run_clean_two_block_capture(tmp_path, "stray_sw_off")
    off_path = off_dir / "shadow_report.json"
    off_orig = off_path.read_bytes()

    off_doc = json.loads(off_orig)
    off_doc["blocks"][0]["rust_size_sweep_shadow"] = {
        "mode": "shadow",
        "all_exact_matched": True,
    }
    off_path.write_bytes(canonical_json(shadow.seal_report(off_doc)))
    with pytest.raises(ValueError, match="rust_size_sweep_shadow while rust_size_sweep_mode=off"):
        replay.replay_joint_arbiter(off_path, off_plan_sha)

    off_doc2 = json.loads(off_orig)
    off_doc2["summary"]["rust_size_sweep_shadow"] = {
        "mode": "shadow",
        "all_exact_matched": True,
        **shadow.authority_flags(),
    }
    off_path.write_bytes(canonical_json(shadow.seal_report(off_doc2)))
    with pytest.raises(ValueError, match="rust_size_sweep_shadow while rust_size_sweep_mode=off"):
        replay.replay_joint_arbiter(off_path, off_plan_sha)

    off_doc3 = json.loads(off_orig)
    off_doc3["config"]["rust_size_sweep_mode"] = "off"
    off_path.write_bytes(canonical_json(shadow.seal_report(off_doc3)))
    with pytest.raises(ValueError, match=r"invalid config\.rust_size_sweep_mode"):
        replay.replay_joint_arbiter(off_path, off_plan_sha)


def test_rust_size_sweep_single_size_and_zero_optimal_blocks_real_native_lib_e2e(
    tmp_path: Path,
) -> None:
    lib_env = os.environ.get("OASIS_CORE_LIB_PATH") or os.environ.get("OASIS_FASTPATH_LIB")
    if not lib_env or not Path(lib_env).is_file():
        pytest.skip("compiled native liboasis_core library not configured in environment")

    real_bridge = FastpathBridge(lib_path=Path(lib_env))
    if real_bridge._eval_reth_joint_block_size_sweep_fn is None:
        pytest.skip(
            "compiled liboasis_core lacks oasis_evaluate_reth_joint_block_size_sweep_json export"
        )

    b0 = _BLOCK_BASE + 100
    b1 = b0 + 1
    # Block 0: normal low base fee with 1-size sweep == probe -> has_optimal=True, beats_probe=False
    # Block 1: extreme 500 Gwei base fee -> zero eligible sizes (has_optimal=False, route="none")!
    h0 = _make_header(b0, timestamp=_TS_BASE, base_fee_wei=50_000_000)
    h1 = _make_header(b1, timestamp=_TS_BASE + 12, base_fee_wei=500_000_000_000)
    headers = {b0: h0, b1: h1}
    multicalls = {
        h0["hash"]: _encode_joint_multicall_reply(b0),
        h1["hash"]: _encode_joint_multicall_reply(b1),
    }
    server = _DeterministicRpcServer(
        head_sequence=[b0, b1],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    cap_dir = tmp_path / "size_sweep_single_and_zero_opt"
    report = shadow.run_joint_arbiter_shadow(
        cap_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_size_sweep_mode="shadow",
        sweep_sizes_reth="0.1",
        rust_size_sweep_bridge=real_bridge,
        http_post=server,
        clock=_make_step_clock(),
    )
    assert report["fault"] is None
    _assert_no_floats(report)

    sw0 = report["blocks"][0]["rust_size_sweep_shadow"]
    assert sw0["all_exact_matched"] is True
    assert sw0["sizes_compared"] == 1
    assert sw0["has_optimal"] is True
    assert sw0["best_size_reth_wei"] == str(DEFAULT_PROBE_SIZE_RETH_WEI)
    assert sw0["optimal_beats_fixed_probe"] is False
    assert sw0["optimal_net_gain_over_fixed_wei"] == 0

    sw1 = report["blocks"][1]["rust_size_sweep_shadow"]
    assert sw1["all_exact_matched"] is True
    assert sw1["sizes_compared"] == 1
    assert sw1["has_optimal"] is False
    assert sw1["eligible_sizes_count"] == 0
    assert sw1["best_size_reth_wei"] is None
    assert sw1["best_route_family"] is None
    assert sw1["optimal_beats_fixed_probe"] is False
    assert sw1["optimal_net_gain_over_fixed_wei"] == 0

    rss = report["summary"]["rust_size_sweep_shadow"]
    assert rss["all_exact_matched"] is True
    assert rss["blocks_compared"] == 2
    assert rss["total_sizes_compared"] == 2
    assert rss["optimal_route_win_counts"]["none"] == 1
    assert sum(rss["optimal_route_win_counts"].values()) == 2
    assert rss["optimal_size_beats_fixed_probe_blocks"] == 0
    assert rss["eip4895_predicted_sizes_injected"] == 0

    rep = replay.replay_joint_arbiter(
        cap_dir / "shadow_report.json",
        report["config"]["plan"]["plan_sha256"],
    )
    assert rep["rust_size_sweep_shadow"] == rss


# ---------------------------------------------------------------------------
# Wave 42: Capacity-Bounded Size Sweep + Boundary q_cap Injection + Replay
# ---------------------------------------------------------------------------


class _MockTrack1CapacitySizeSweepBridge:
    """Deterministic mock implementing Track 1's exact Wave 42 wire contract."""

    def __init__(
        self,
        *,
        multicall_by_hash: Mapping[str, str],
        headers_by_num: Mapping[int, Mapping[str, Any]],
        probe_size_reth_wei: int = DEFAULT_PROBE_SIZE_RETH_WEI,
        legacy_wave40_omit_capacity: bool = False,
        tamper_fn: Callable[[int, dict[str, Any]], None] | None = None,
    ) -> None:
        self._multicall_by_hash = dict(multicall_by_hash)
        self._headers_by_num = {k: dict(v) for k, v in headers_by_num.items()}
        self._probe_size_reth_wei = probe_size_reth_wei
        self._legacy_wave40_omit_capacity = legacy_wave40_omit_capacity
        self._tamper_fn = tamper_fn
        self.requests: list[dict[str, Any]] = []

    def evaluate_reth_joint_block_size_sweep(self, request: Mapping[str, Any]) -> dict[str, Any]:
        call_idx = len(self.requests)
        self.requests.append(dict(request))
        block_number = int(request["block_number"])
        block_hash = str(request["block_hash"])
        header = self._headers_by_num[block_number]
        withdrawals_wei = tuple(
            (str(w["address"]).lower(), int(str(w["amount"]), 16) * GWEI)
            for w in header.get("withdrawals", [])
        )
        subcalls = shadow.build_joint_block_subcalls(withdrawals_wei)
        decoded = shadow.decode_aggregate3_raw(self._multicall_by_hash[block_hash], len(subcalls))
        state = shadow.parse_joint_multicall_state(block_number, decoded, withdrawals_wei)
        sweep_sizes = tuple(sorted(int(s) for s in request["sweep_sizes_reth_wei"]))
        max_col = request.get("max_collateral_eth_wei")
        if max_col is not None:
            assert type(max_col) is int and max_col >= 0
        py_ref = shadow.evaluate_python_size_sweep_reference(
            block_number=block_number,
            block_hash=block_hash,
            target_epoch_id=str(request["collateral_epoch_id"]),
            sweep_sizes_reth_wei=sweep_sizes,
            probe_size_reth_wei=self._probe_size_reth_wei,
            exchange_rate_wad=int(request["exchange_rate_wad"]),
            base_fee_wei=int(request["base_fee_wei"]),
            inventory_reth_wei=int(request["inventory_reth_wei"]),
            inventory_refill_cost_bps=int(request["inventory_refill_cost_bps"]),
            min_net_profit_wei=int(request["min_net_profit_wei"]),
            max_bribe_share_bps=int(request["max_bribe_share_bps"]),
            direct_pools=state["direct_pools"],
            wsteth_ekubo=state["wsteth_ekubo_state"],
            wsteth_v4=state["wsteth_v4_states"],
            our_executor_gas=int(request["wsteth_two_hop"]["gas_used"]),
            max_ticks_per_pool=int(request["wsteth_two_hop"]["max_ticks"]),
            pool_lifecycle_adjustments=request.get("pool_lifecycle_adjustments"),
            max_collateral_eth_wei=max_col,
        )
        results_wire: list[dict[str, Any]] = []
        for row in py_ref["results"]:
            wire_row = dict(row)
            if self._legacy_wave40_omit_capacity:
                wire_row.pop("capacity_eligible", None)
            results_wire.append(wire_row)
        resp: dict[str, Any] = {
            "schema": shadow.RUST_SIZE_SWEEP_SCHEMA,
            "chain_id": shadow.CHAIN_ID,
            "block_number": block_number,
            "base_fee_wei": int(request["base_fee_wei"]),
            "sizes_evaluated": py_ref["sizes_evaluated"],
            "eligible_sizes_count": py_ref["eligible_sizes_count"],
            "has_optimal": py_ref["has_optimal"],
            "best_size_reth_wei": py_ref["best_size_reth_wei"],
            "best_decision_sha256": py_ref["best_decision_sha256"],
            "best_route_family": py_ref["best_route_family"],
            "best_route_id": py_ref["best_route_id"],
            "best_expected_net_profit_wei": py_ref["best_expected_net_profit_wei"],
            "best_policy_max_bribe_wei": py_ref["best_policy_max_bribe_wei"],
            "results": results_wire,
            **shadow.authority_flags(),
        }
        if not self._legacy_wave40_omit_capacity:
            resp["capacity_bounded"] = py_ref["capacity_bounded"]
            resp["max_collateral_eth_wei"] = py_ref["max_collateral_eth_wei"]
            resp["max_burnable_reth_wei"] = py_ref["max_burnable_reth_wei"]
            resp["sizes_filtered_by_capacity"] = py_ref["sizes_filtered_by_capacity"]
            resp["unbounded_best_size_reth_wei"] = py_ref["unbounded_best_size_reth_wei"]
            resp["unbounded_best_expected_net_profit_wei"] = py_ref[
                "unbounded_best_expected_net_profit_wei"
            ]
            resp["unbounded_would_exceed_capacity"] = py_ref["unbounded_would_exceed_capacity"]
        if self._tamper_fn is not None:
            self._tamper_fn(call_idx, resp)
        return resp


def test_wave42_capacity_bounded_unbounded_compat_and_qcap_injection_edge_cases(
    tmp_path: Path,
) -> None:
    # 1. Plan backward compatibility: unbounded omits size_sweep_capacity_mode & keeps Wave 41 sha.
    stress = shadow.parse_stress_base_fees_gwei(shadow.DEFAULT_STRESS_BASE_FEES_GWEI)
    plan_default = shadow.build_joint_arbiter_plan(
        probe_size_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
        inventory_reth_wei=0,
        inventory_refill_cost_bps=5,
        haircut_bps_candidates=(10,),
        stress_base_fees=stress,
        confirmations=0,
        rust_size_sweep_mode="shadow",
    )
    plan_unbounded = shadow.build_joint_arbiter_plan(
        probe_size_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
        inventory_reth_wei=0,
        inventory_refill_cost_bps=5,
        haircut_bps_candidates=(10,),
        stress_base_fees=stress,
        confirmations=0,
        rust_size_sweep_mode="shadow",
        size_sweep_capacity_mode="unbounded",
    )
    assert plan_default == plan_unbounded
    assert "size_sweep_capacity_mode" not in plan_default

    plan_col = shadow.build_joint_arbiter_plan(
        probe_size_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
        inventory_reth_wei=0,
        inventory_refill_cost_bps=5,
        haircut_bps_candidates=(10,),
        stress_base_fees=stress,
        confirmations=0,
        rust_size_sweep_mode="shadow",
        size_sweep_capacity_mode="collateral",
    )
    assert plan_col["size_sweep_capacity_mode"] == "collateral"
    assert plan_col["plan_sha256"] != plan_default["plan_sha256"]

    with pytest.raises(ValueError, match="requires rust_size_sweep_mode='shadow'"):
        shadow.build_joint_arbiter_plan(
            probe_size_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
            inventory_reth_wei=0,
            inventory_refill_cost_bps=5,
            haircut_bps_candidates=(10,),
            stress_base_fees=stress,
            confirmations=0,
            rust_size_sweep_mode="off",
            size_sweep_capacity_mode="collateral",
        )

    # 2. Pure-integer capacity & q_cap boundary injection edge cases (zero floats).
    assert shadow.compute_max_burnable_reth_wei(1, _EXCHANGE_RATE_WAD) == 0
    cap_1_5_eth = 1_500_000_000_000_000_000
    expected_q_cap = (cap_1_5_eth * shadow.WAD) // _EXCHANGE_RATE_WAD
    assert shadow.compute_max_burnable_reth_wei(cap_1_5_eth, _EXCHANGE_RATE_WAD) == expected_q_cap
    assert (expected_q_cap * _EXCHANGE_RATE_WAD) // shadow.WAD <= cap_1_5_eth

    # 1-wei dust -> q_cap=0 -> not injected.
    sizes_dust, _, _, cap_wei_dust, cap_inj_dust = shadow.apply_capacity_cap_size_injection(
        shadow.DEFAULT_SWEEP_SIZES_RETH_WEI,
        probe_size_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
        max_burnable_reth_wei=0,
    )
    assert sizes_dust == shadow.DEFAULT_SWEEP_SIZES_RETH_WEI
    assert cap_wei_dust is None
    assert cap_inj_dust is False

    # Funded 1.5 ETH -> q_cap injected cleanly between 1 rETH and 2 rETH.
    sizes_1_5, _, _, cap_wei_1_5, cap_inj_1_5 = shadow.apply_capacity_cap_size_injection(
        shadow.DEFAULT_SWEEP_SIZES_RETH_WEI,
        probe_size_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
        max_burnable_reth_wei=expected_q_cap,
    )
    assert cap_inj_1_5 is True
    assert cap_wei_1_5 == expected_q_cap
    assert len(sizes_1_5) == len(shadow.DEFAULT_SWEEP_SIZES_RETH_WEI) + 1
    assert expected_q_cap in sizes_1_5

    # Huge 100 ETH -> q_cap clamps to max(base) == 5 rETH, already in grid -> not injected.
    cap_100_eth = 100 * shadow.WAD
    max_burn_100 = shadow.compute_max_burnable_reth_wei(cap_100_eth, _EXCHANGE_RATE_WAD)
    sizes_100, _, _, cap_wei_100, cap_inj_100 = shadow.apply_capacity_cap_size_injection(
        shadow.DEFAULT_SWEEP_SIZES_RETH_WEI,
        probe_size_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
        max_burnable_reth_wei=max_burn_100,
    )
    assert sizes_100 == shadow.DEFAULT_SWEEP_SIZES_RETH_WEI
    assert cap_wei_100 is None
    assert cap_inj_100 is False

    # Full 32-size grid -> evicts largest size > q_cap so q_cap fits (<= 32) & keeps probe!
    full_32 = tuple(sorted([DEFAULT_PROBE_SIZE_RETH_WEI, *(i * shadow.WAD for i in range(1, 32))]))
    assert len(full_32) == 32
    sizes_evict, _, _, cap_wei_evict, cap_inj_evict = shadow.apply_capacity_cap_size_injection(
        full_32,
        probe_size_reth_wei=DEFAULT_PROBE_SIZE_RETH_WEI,
        max_burnable_reth_wei=expected_q_cap,
    )
    assert len(sizes_evict) == 32
    assert cap_inj_evict is True
    assert cap_wei_evict == expected_q_cap
    assert expected_q_cap in sizes_evict
    assert DEFAULT_PROBE_SIZE_RETH_WEI in sizes_evict
    assert 31 * shadow.WAD not in sizes_evict

    # 3. Unbounded mode works identically against BOTH legacy Wave 40 responses & Track 1 responses!
    headers, multicalls, heads = _build_three_block_fixture()
    for tag, omit_cap in (("legacy_wave40", True), ("wave42_track1", False)):
        bridge = _MockTrack1CapacitySizeSweepBridge(
            multicall_by_hash=multicalls,
            headers_by_num=headers,
            legacy_wave40_omit_capacity=omit_cap,
        )
        server = _DeterministicRpcServer(
            head_sequence=heads[:2],
            headers_by_num=headers,
            multicall_by_hash=multicalls,
        )
        out_dir = tmp_path / f"unbounded_{tag}"
        report = shadow.run_joint_arbiter_shadow(
            out_dir,
            max_blocks=2,
            max_requests=30,
            poll_interval_s=0,
            min_interval_ms=0,
            rust_size_sweep_mode="shadow",
            size_sweep_capacity_mode="unbounded",
            rust_size_sweep_bridge=bridge,
            http_post=server,
            clock=_make_step_clock(),
        )
        assert report["fault"] is None
        assert "size_sweep_capacity_mode" not in report["config"]
        assert "size_sweep_capacity_mode" not in report["config"]["plan"]
        rss = report["summary"]["rust_size_sweep_shadow"]
        assert rss["all_exact_matched"] is True
        assert "capacity_mode" not in rss
        assert "blocks_capacity_exhausted" not in rss
        for req in bridge.requests:
            assert "max_collateral_eth_wei" not in req
        for blk in report["blocks"]:
            assert "capacity_mode" not in blk["rust_size_sweep_shadow"]
        rep = replay.replay_joint_arbiter(
            out_dir / "shadow_report.json",
            report["config"]["plan"]["plan_sha256"],
        )
        assert rep["rust_size_sweep_shadow"] == rss

    # CLI refuses --size-sweep-capacity-mode collateral when --rust-size-sweep-mode off.
    rc_bad = shadow.main(
        [
            "--out",
            str(tmp_path / "bad_cli_cap_off"),
            "--max-blocks",
            "2",
            "--size-sweep-capacity-mode",
            "collateral",
        ]
    )
    assert rc_bad == 2


def test_wave42_capacity_bounded_collateral_dust_and_funded_e2e_and_replay(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    b0 = _BLOCK_BASE + 200
    b1 = b0 + 1
    b2 = b0 + 2
    h0 = _make_header(b0, timestamp=_TS_BASE, base_fee_wei=50_000_000)
    h1 = _make_header(b1, timestamp=_TS_BASE + 12, base_fee_wei=50_000_000)
    h2 = _make_header(b2, timestamp=_TS_BASE + 24, base_fee_wei=50_000_000)
    cap_dust = 1
    cap_1_5_eth = 1_500_000_000_000_000_000
    cap_100_eth = 100 * shadow.WAD
    expected_q_cap = (cap_1_5_eth * shadow.WAD) // _EXCHANGE_RATE_WAD

    headers = {b0: h0, b1: h1, b2: h2}
    multicalls = {
        h0["hash"]: _encode_joint_multicall_reply(b0, collateral_wei=cap_dust),
        h1["hash"]: _encode_joint_multicall_reply(b1, collateral_wei=cap_1_5_eth),
        h2["hash"]: _encode_joint_multicall_reply(b2, collateral_wei=cap_100_eth),
    }
    bridge = _MockTrack1CapacitySizeSweepBridge(
        multicall_by_hash=multicalls,
        headers_by_num=headers,
    )
    server = _DeterministicRpcServer(
        head_sequence=[b0, b1, b2],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    cap_dir = tmp_path / "cap_collateral_e2e"
    rc = shadow.main(
        [
            "--out",
            str(cap_dir),
            "--max-blocks",
            "3",
            "--max-requests",
            "40",
            "--poll-interval-s",
            "0",
            "--min-interval-ms",
            "0",
            "--rust-size-sweep-mode",
            "shadow",
            "--size-sweep-capacity-mode",
            "collateral",
        ],
        http_post=server,
        clock=_make_step_clock(),
        rust_size_sweep_bridge=bridge,
    )
    assert rc == 0
    stdout_doc = json.loads(capsys.readouterr().out.strip())
    assert stdout_doc["rust_size_sweep_capacity_mode"] == "collateral"
    assert stdout_doc["rust_size_sweep_blocks_capacity_exhausted"] == 1
    assert stdout_doc["rust_size_sweep_blocks_unbounded_would_revert"] == 2
    assert stdout_doc["rust_size_sweep_capacity_cap_sizes_injected"] == 1
    assert stdout_doc["rust_size_sweep_total_sizes_filtered_by_capacity"] == 9

    assert [req["max_collateral_eth_wei"] for req in bridge.requests] == [
        cap_dust,
        cap_1_5_eth,
        cap_100_eth,
    ]
    assert expected_q_cap in bridge.requests[1]["sweep_sizes_reth_wei"]

    report_doc = json.loads((cap_dir / "shadow_report.json").read_bytes())
    _assert_no_floats(report_doc)
    _assert_isolated(report_doc)
    assert report_doc["config"]["size_sweep_capacity_mode"] == "collateral"
    assert report_doc["config"]["plan"]["size_sweep_capacity_mode"] == "collateral"

    # Block 0: 1-wei dust block -> 100% filtered (7/7), capacity_exhausted=True, reverts prevented!
    sw0 = report_doc["blocks"][0]["rust_size_sweep_shadow"]
    assert sw0["all_exact_matched"] is True
    assert sw0["capacity_mode"] == "collateral"
    assert sw0["effective_collateral_eth_wei"] == "1"
    assert sw0["max_burnable_reth_wei"] == "0"
    assert sw0["capacity_cap_size_injected"] is False
    assert sw0["capacity_cap_size_reth_wei"] is None
    assert sw0["sizes_filtered_by_capacity"] == 7
    assert sw0["eligible_sizes_count"] == 0
    assert sw0["has_optimal"] is False
    assert sw0["best_size_reth_wei"] is None
    assert sw0["capacity_exhausted"] is True
    assert sw0["unbounded_would_exceed_capacity"] is True
    assert sw0["unbounded_best_size_reth_wei"] == str(5 * shadow.WAD)
    assert type(sw0["unbounded_best_expected_net_profit_wei"]) is int
    assert sw0["unbounded_best_expected_net_profit_wei"] > 0

    # Block 1: 1.5 ETH funded -> q_cap injected, 2 & 5 rETH filtered, non-reverting q* selected!
    sw1 = report_doc["blocks"][1]["rust_size_sweep_shadow"]
    assert sw1["all_exact_matched"] is True
    assert sw1["effective_collateral_eth_wei"] == str(cap_1_5_eth)
    assert sw1["max_burnable_reth_wei"] == str(expected_q_cap)
    assert sw1["capacity_cap_size_injected"] is True
    assert sw1["capacity_cap_size_reth_wei"] == str(expected_q_cap)
    assert sw1["sizes_compared"] == 8
    assert sw1["sizes_filtered_by_capacity"] == 2
    assert sw1["has_optimal"] is True
    assert sw1["capacity_exhausted"] is False
    assert sw1["unbounded_would_exceed_capacity"] is True
    best_q1 = int(sw1["best_size_reth_wei"])
    assert best_q1 <= expected_q_cap
    assert (best_q1 * _EXCHANGE_RATE_WAD) // shadow.WAD <= cap_1_5_eth

    # Block 2: 100 ETH deep block -> 0 filtered, matches unbounded winner bit-for-bit!
    sw2 = report_doc["blocks"][2]["rust_size_sweep_shadow"]
    assert sw2["all_exact_matched"] is True
    assert sw2["capacity_cap_size_injected"] is False
    assert sw2["sizes_filtered_by_capacity"] == 0
    assert sw2["has_optimal"] is True
    assert sw2["capacity_exhausted"] is False
    assert sw2["unbounded_would_exceed_capacity"] is False
    assert sw2["best_size_reth_wei"] == sw2["unbounded_best_size_reth_wei"]

    rss = report_doc["summary"]["rust_size_sweep_shadow"]
    assert rss["capacity_mode"] == "collateral"
    assert rss["blocks_compared"] == 3
    assert rss["blocks_all_exact"] == 3
    assert rss["total_sizes_compared"] == 22
    assert rss["total_mismatches"] == 0
    assert rss["all_exact_matched"] is True
    assert rss["blocks_capacity_exhausted"] == 1
    assert rss["blocks_unbounded_would_revert"] == 2
    assert rss["capacity_cap_sizes_injected"] == 1
    assert rss["total_sizes_filtered_by_capacity"] == 9
    assert rss["optimal_route_win_counts"]["none"] == 1

    # Offline zero-RPC replay verifies Wave 42 bounded capture cleanly!
    rep_out = tmp_path / "cap_collateral_replay.json"
    rc_rep = replay.main(
        [
            "--shadow",
            str(cap_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            report_doc["config"]["plan"]["plan_sha256"],
            "--out",
            str(rep_out),
        ]
    )
    assert rc_rep == 0
    rep_stdout = json.loads(capsys.readouterr().out.strip())
    assert rep_stdout["rust_size_sweep_capacity_mode"] == "collateral"
    assert rep_stdout["rust_size_sweep_blocks_capacity_exhausted"] == 1
    assert rep_stdout["rust_size_sweep_blocks_unbounded_would_revert"] == 2
    rep_doc = json.loads(rep_out.read_bytes())
    assert rep_doc["rust_size_sweep_shadow"] == rss

    # Fail-closed replay tamper rejections on Wave 42 capacity summary & per-block fields!
    for tamper_name, mutator in (
        (
            "tamper_exhausted_exceeds_blocks",
            lambda d: d["summary"]["rust_size_sweep_shadow"].update(
                {"blocks_capacity_exhausted": 4}
            ),
        ),
        (
            "tamper_reverts_exceeds_blocks",
            lambda d: d["summary"]["rust_size_sweep_shadow"].update(
                {"blocks_unbounded_would_revert": 4}
            ),
        ),
        (
            "tamper_filtered_exceeds_sizes",
            lambda d: d["summary"]["rust_size_sweep_shadow"].update(
                {"total_sizes_filtered_by_capacity": 99}
            ),
        ),
        (
            "tamper_bad_capacity_mode",
            lambda d: d["summary"]["rust_size_sweep_shadow"].update({"capacity_mode": "unbounded"}),
        ),
        (
            "tamper_block_capacity_exhausted",
            lambda d: d["blocks"][0]["rust_size_sweep_shadow"].update(
                {"capacity_exhausted": False}
            ),
        ),
        (
            "tamper_block_missing_cap_key",
            lambda d: d["blocks"][0]["rust_size_sweep_shadow"].pop("sizes_filtered_by_capacity"),
        ),
    ):
        t_dir = tmp_path / f"tamper_{tamper_name}"
        shutil.copytree(cap_dir, t_dir)
        t_doc = json.loads((t_dir / "shadow_report.json").read_bytes())
        mutator(t_doc)
        t_doc.pop("report_sha256", None)
        (t_dir / "shadow_report.json").write_bytes(canonical_json(shadow.seal_report(t_doc)))
        with pytest.raises(ValueError):
            replay.replay_joint_arbiter(
                t_dir / "shadow_report.json",
                report_doc["config"]["plan"]["plan_sha256"],
            )

    # Parity mismatch on Track 1 capacity_eligible or sizes_filtered_by_capacity exits 3!
    def _corrupt_capacity(call_idx: int, resp: dict[str, Any]) -> None:
        if call_idx == 0:
            resp["results"][0]["capacity_eligible"] = True
            resp["sizes_filtered_by_capacity"] = 6

    div_bridge = _MockTrack1CapacitySizeSweepBridge(
        multicall_by_hash=multicalls,
        headers_by_num=headers,
        tamper_fn=_corrupt_capacity,
    )
    div_rep_out = tmp_path / "cap_div_replay.json"
    rc_div = replay.main(
        [
            "--shadow",
            str(cap_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            report_doc["config"]["plan"]["plan_sha256"],
            "--rust-size-sweep-mode",
            "shadow",
            "--size-sweep-capacity-mode",
            "collateral",
            "--out",
            str(div_rep_out),
        ],
        rust_size_sweep_bridge=div_bridge,
    )
    assert rc_div == 3
    _ = capsys.readouterr()
    div_doc = json.loads(div_rep_out.read_bytes())
    assert div_doc["rust_size_sweep_shadow"]["all_exact_matched"] is False
    assert div_doc["rust_size_sweep_shadow"]["blocks_mismatched"] == 1
    assert div_doc["rust_size_sweep_shadow"]["total_mismatches"] == 2


def test_wave42_collateral_plus_eip4895_and_offline_replay_upgrade_of_wave41_capture(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    b0 = _BLOCK_BASE + 300
    b1 = b0 + 1
    # Both blocks have 1-wei on-chain collateral dust; Block 1 has 2 ETH minipool withdrawal
    # -> 1.425 ETH causal EIP-4895 user share inflow!
    w_minipool_gwei = 2_000_000_000
    minipool_user_share_wei = (w_minipool_gwei * GWEI * 57) // 80  # 1.425 ETH
    h0 = _make_header(b0, timestamp=_TS_BASE, base_fee_wei=50_000_000)
    h1 = _make_header(
        b1,
        timestamp=_TS_BASE + 12,
        base_fee_wei=50_000_000,
        withdrawals=[
            {
                "index": "0x1",
                "validatorIndex": "0x10",
                "address": _MINIPOOL_A,
                "amount": hex(w_minipool_gwei),
            }
        ],
    )
    headers = {b0: h0, b1: h1}
    multicalls = {
        h0["hash"]: _encode_joint_multicall_reply(b0, collateral_wei=1),
        h1["hash"]: _encode_joint_multicall_reply(
            b1,
            collateral_wei=1,
            withdrawals_wei=((_MINIPOOL_A, w_minipool_gwei * GWEI),),
            minipool_shares={_MINIPOOL_A: (True, minipool_user_share_wei)},
        ),
    }

    # 1. Capture as Wave 41 unbounded shadow (NO --size-sweep-capacity-mode).
    w41_dir = tmp_path / "wave41_unbounded_capture"
    w41_bridge = _MockTrack1CapacitySizeSweepBridge(
        multicall_by_hash=multicalls,
        headers_by_num=headers,
        legacy_wave40_omit_capacity=True,
    )
    w41_server = _DeterministicRpcServer(
        head_sequence=[b0, b1],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    w41_report = shadow.run_joint_arbiter_shadow(
        w41_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_size_sweep_mode="shadow",
        rust_size_sweep_bridge=w41_bridge,
        http_post=w41_server,
        clock=_make_step_clock(),
    )
    assert w41_report["fault"] is None
    assert "size_sweep_capacity_mode" not in w41_report["config"]
    assert "capacity_mode" not in w41_report["summary"]["rust_size_sweep_shadow"]
    plan_sha = w41_report["config"]["plan"]["plan_sha256"]

    # 2. Offline replay upgrading Wave 41 capture at 0 RPC to --size-sweep-capacity-mode collateral!
    col_upgrade_out = tmp_path / "upgrade_collateral.json"
    col_bridge = _MockTrack1CapacitySizeSweepBridge(
        multicall_by_hash=multicalls,
        headers_by_num=headers,
    )
    rc_col = replay.main(
        [
            "--shadow",
            str(w41_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            plan_sha,
            "--rust-size-sweep-mode",
            "shadow",
            "--size-sweep-capacity-mode",
            "collateral",
            "--out",
            str(col_upgrade_out),
        ],
        rust_size_sweep_bridge=col_bridge,
    )
    assert rc_col == 0
    _ = capsys.readouterr()
    col_doc = json.loads(col_upgrade_out.read_bytes())
    col_ss = col_doc["rust_size_sweep_shadow"]
    assert col_doc["requests_used"] == 0
    assert col_ss["all_exact_matched"] is True
    assert col_ss["capacity_mode"] == "collateral"
    assert col_ss["blocks_compared"] == 2
    assert col_ss["blocks_capacity_exhausted"] == 2
    assert col_ss["blocks_unbounded_would_revert"] == 2
    assert col_ss["total_sizes_filtered_by_capacity"] == col_ss["total_sizes_compared"]
    assert col_ss["optimal_route_win_counts"]["none"] == 2

    # 3. Offline replay upgrading Wave 41 capture to collateral_plus_eip4895:
    #    Block 0 stays dust (exhausted); Block 1 gains 1.425 ETH minipool inflow & unlocks burn!
    eip_upgrade_out = tmp_path / "upgrade_collateral_plus_eip4895.json"
    eip_bridge = _MockTrack1CapacitySizeSweepBridge(
        multicall_by_hash=multicalls,
        headers_by_num=headers,
    )
    rc_eip = replay.main(
        [
            "--shadow",
            str(w41_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            plan_sha,
            "--rust-size-sweep-mode",
            "shadow",
            "--size-sweep-capacity-mode",
            "collateral_plus_eip4895",
            "--out",
            str(eip_upgrade_out),
        ],
        rust_size_sweep_bridge=eip_bridge,
    )
    assert rc_eip == 0
    _ = capsys.readouterr()
    assert [req["max_collateral_eth_wei"] for req in eip_bridge.requests] == [
        1,
        1 + minipool_user_share_wei,
    ]
    eip_doc = json.loads(eip_upgrade_out.read_bytes())
    eip_ss = eip_doc["rust_size_sweep_shadow"]
    assert eip_ss["all_exact_matched"] is True
    assert eip_ss["capacity_mode"] == "collateral_plus_eip4895"
    assert eip_ss["blocks_compared"] == 2
    assert eip_ss["blocks_capacity_exhausted"] == 1
    assert eip_ss["blocks_unbounded_would_revert"] == 2
    assert eip_ss["optimal_route_win_counts"]["none"] == 1
    assert eip_ss["total_sizes_filtered_by_capacity"] < eip_ss["total_sizes_compared"]

    # 4. Direct live shadow in collateral_plus_eip4895 mode + offline replay verification!
    eip_live_dir = tmp_path / "live_collateral_plus_eip4895"
    eip_live_bridge = _MockTrack1CapacitySizeSweepBridge(
        multicall_by_hash=multicalls,
        headers_by_num=headers,
    )
    eip_live_server = _DeterministicRpcServer(
        head_sequence=[b0, b1],
        headers_by_num=headers,
        multicall_by_hash=multicalls,
    )
    eip_live_report = shadow.run_joint_arbiter_shadow(
        eip_live_dir,
        max_blocks=2,
        max_requests=30,
        poll_interval_s=0,
        min_interval_ms=0,
        rust_size_sweep_mode="shadow",
        size_sweep_capacity_mode="collateral_plus_eip4895",
        rust_size_sweep_bridge=eip_live_bridge,
        http_post=eip_live_server,
        clock=_make_step_clock(),
    )
    assert eip_live_report["fault"] is None
    assert eip_live_report["config"]["size_sweep_capacity_mode"] == "collateral_plus_eip4895"
    assert eip_live_report["blocks"][0]["rust_size_sweep_shadow"]["capacity_exhausted"] is True
    sw_b1 = eip_live_report["blocks"][1]["rust_size_sweep_shadow"]
    assert sw_b1["effective_collateral_eth_wei"] == str(1 + minipool_user_share_wei)
    assert sw_b1["capacity_exhausted"] is False
    assert sw_b1["has_optimal"] is True

    eip_live_rep = replay.replay_joint_arbiter(
        eip_live_dir / "shadow_report.json",
        eip_live_report["config"]["plan"]["plan_sha256"],
    )
    assert (
        eip_live_rep["rust_size_sweep_shadow"]
        == eip_live_report["summary"]["rust_size_sweep_shadow"]
    )

    # Replay refuses --size-sweep-capacity-mode override when --rust-size-sweep-mode is off.
    rc_bad_rep = replay.main(
        [
            "--shadow",
            str(w41_dir / "shadow_report.json"),
            "--expected-plan-sha256",
            plan_sha,
            "--size-sweep-capacity-mode",
            "collateral",
            "--out",
            str(tmp_path / "bad_rep_override.json"),
        ]
    )
    assert rc_bad_rep == 2
