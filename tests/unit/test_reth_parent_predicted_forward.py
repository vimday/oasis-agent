"""End-to-end capture and offline replay tests for parent-block minipool-predicted quotes."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode

from oasis_agent.fastpath.burn_competition import RETH_TOKEN, TOKENS_BURNED_TOPIC0
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    encode_ekubo_pool_state_word,
)
from oasis_agent.fastpath.inventory_regime import WAD
from oasis_agent.fastpath.reth_direct_multitick import (
    multitick_ladder_plan,
    quote_pool_multitick_exact_out,
)
from oasis_agent.fastpath.reth_direct_quotes import direct_quotes_for_size
from oasis_agent.fastpath.reth_quote_ladder import (
    STANDARD_SIZES_WEI,
    ladder_plan,
    parse_ladder_sizes,
)
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import reconstruct_reth_burn_executable_quotes as reconstruction
from scripts import replay_reth_forward as replay
from scripts import run_reth_burn_live_shadow as monitor
from scripts.reth_natural_receipts import natural_filter
from tests.unit import test_reconstruct_reth_burn_executable_quotes as q
from tests.unit import test_reth_direct_replay as direct
from tests.unit import test_reth_forward_replay as fwd
from tests.unit import test_reth_shadow_monitor as live

NATURAL32_SIZES = parse_ladder_sizes("natural32")
NATURAL32_SINGLE_PIN = ladder_plan(10**17, NATURAL32_SIZES)["plan_sha256"]
NATURAL32_MULTITICK_PIN = multitick_ladder_plan(10**17, NATURAL32_SIZES, max_ticks_per_pool=8)[
    "plan_sha256"
]

# Real Wave 24 Ekubo direct-buy burn sizes (block 26,722,816 tx 0xaef55f5c... and block 26,722,832).
WAVE24_EKUBO_FILL_1_WEI = 38_413_411_535_439_835
WAVE24_EKUBO_FILL_2_WEI = 70_764_281_490_227_677
THIN_CLIFF_FILL_3_WEI = 41_234_567_890_123_456

MINIPOOL_A = "0x1111111111111111111111111111111111111111"
MINIPOOL_B = "0x2222222222222222222222222222222222222222"
MINIPOOL_C = "0x3333333333333333333333333333333333333333"
NON_MINIPOOL_EOA = "0x4444444444444444444444444444444444444444"


def _ceil_div(numerator: int, denominator: int) -> int:
    return -((-numerator) // denominator)


def _withdrawal_for_target_reth(
    *,
    target_reth_wei: int,
    exchange_rate_wad: int,
    parent_collateral_wei: int,
    minipool_addr: str,
    withdrawal_index: int = 100,
    extra_non_minipool: bool = True,
) -> tuple[list[dict[str, str]], dict[str, int]]:
    """Build withdrawals + minipool user-share so floor((C + share) * WAD / R) == target."""
    total_eth_needed = _ceil_div(target_reth_wei * exchange_rate_wad, WAD)
    user_share_wei = total_eth_needed - parent_collateral_wei
    assert user_share_wei > 0
    assert (total_eth_needed * WAD) // exchange_rate_wad == target_reth_wei
    # Node operator + user share: choose total withdrawal in Gwei strictly >= user_share_wei.
    withdrawal_gwei = _ceil_div(user_share_wei, monitor.GWEI_TO_WEI) + 5_000_000
    assert withdrawal_gwei * monitor.GWEI_TO_WEI >= user_share_wei
    entries: list[dict[str, str]] = [
        {
            "index": hex(withdrawal_index),
            "validatorIndex": hex(500_000 + withdrawal_index),
            "address": minipool_addr,
            "amount": hex(withdrawal_gwei),
        }
    ]
    if extra_non_minipool:
        # Include two entries for the same non-minipool EOA to exercise dedup + Gwei aggregation.
        entries.extend(
            [
                {
                    "index": hex(withdrawal_index + 1),
                    "validatorIndex": hex(500_001 + withdrawal_index),
                    "address": NON_MINIPOOL_EOA,
                    "amount": hex(12_000_000),
                },
                {
                    "index": hex(withdrawal_index + 2),
                    "validatorIndex": hex(500_002 + withdrawal_index),
                    "address": NON_MINIPOOL_EOA,
                    "amount": hex(8_000_000),
                },
            ]
        )
    return entries, {minipool_addr: user_share_wei}


class _ParentMinipoolLiveNode:
    """Synthetic JSON-RPC node supporting tail Rocket Pool minipool subcalls and zero extra RPCs."""

    def __init__(
        self,
        out_dir: Path,
        *,
        heads: list[dict[str, Any]],
        logs_by_block: dict[int, list[dict[str, Any]]],
        receipts_by_tx: dict[str, dict[str, Any]],
        multicall_over: dict[int, dict[str, Any]],
        minipool_shares_by_block: dict[int, dict[str, int]],
        tick_liquidity_by_venue: dict[str, dict[int, tuple[int, int]]] | None = None,
        natural_logs: dict[int, list[dict[str, Any]]] | None = None,
        max_requests: int = 60,
    ) -> None:
        self.out_dir = out_dir
        self.heads = list(heads)
        self.head_idx = 0
        self.logs_by_block = logs_by_block
        self.receipts_by_tx = receipts_by_tx
        self.multicall_over = multicall_over
        self.minipool_shares_by_block = minipool_shares_by_block
        self.natural_logs = natural_logs or {}
        self.policy = (BudgetPolicy(monitor.SOURCE_ALIAS, max_requests, 0),)
        self.calls: list[tuple[str, list[Any]]] = []
        self.eth_call_counts: int = 0
        self._tick_helper = live.FakeLiveNode(
            out_dir,
            heads=heads,
            tick_liquidity_by_venue=tick_liquidity_by_venue,
            max_requests=max_requests,
        )

    def _serve_minipool_or_tick(
        self,
        pricing_block: int,
        target: str,
        allow_failure: bool,
        calldata: bytes,
    ) -> tuple[bool, bytes]:
        addr = target.lower()
        selector = calldata[:4]
        shares = self.minipool_shares_by_block.get(pricing_block, {})
        if (
            addr == monitor.ROCKET_MINIPOOL_MANAGER
            and selector == monitor.SEL_GET_MINIPOOL_EXISTS
            and len(calldata) == 36
        ):
            assert allow_failure is False
            (queried,) = abi_decode(["address"], calldata[4:])
            exists = str(queried).lower() in shares
            return (True, abi_encode(["bool"], [exists]))
        if selector == monitor.SEL_CALCULATE_USER_SHARE and len(calldata) == 36:
            assert allow_failure is True
            if addr not in shares:
                return (False, b"")
            (w_wei,) = abi_decode(["uint256"], calldata[4:])
            share_wei = shares[addr]
            assert 0 <= share_wei <= int(w_wei)
            return (True, abi_encode(["uint256"], [share_wei]))
        assert allow_failure is True
        return self._tick_helper._serve_tick_probe_subcall(pricing_block, target, calldata)

    def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
        assert url == live.RPC_URL
        req = json.loads(body)
        call_id = req["id"]
        method = req["method"]
        params = req["params"]
        self.calls.append((method, params))

        with RpcBudget(self.out_dir / monitor.LEDGER_NAME, self.policy, read_only=True) as budget:
            assert budget.counts()[monitor.SOURCE_ALIAS] == len(self.calls)

        if method == "eth_chainId":
            result: object = "0x1"
        elif method == "eth_getBlockByNumber":
            head = self.heads[min(self.head_idx, len(self.heads) - 1)]
            self.head_idx += 1
            result = head
        elif method == "eth_call":
            self.eth_call_counts += 1
            assert params[0]["to"] == monitor.MULTICALL3
            head = self.heads[min(self.head_idx, len(self.heads)) - 1]
            assert params[1] == {"blockHash": head["hash"], "requireCanonical": True}
            pricing_block = int(head["number"], 16)
            over = self.multicall_over.get(pricing_block, {})
            raw_calldata = bytes.fromhex(params[0]["data"][2:])
            assert raw_calldata[:4] == monitor.SEL_AGGREGATE3
            (decoded_calls,) = abi_decode(["(address,bool,bytes)[]"], raw_calldata[4:])
            is_state_pass = (
                len(decoded_calls) >= monitor.TOTAL_SUBCALLS
                and bytes(decoded_calls[1][2])[:4] == monitor.SEL_GET_EXCHANGE_RATE
            )
            if is_state_pass:
                items = live._build_multicall_returns(pricing_block, **over)
                for target, allow_failure, sub_data in decoded_calls[len(items) :]:
                    items.append(
                        self._serve_minipool_or_tick(
                            pricing_block, str(target), bool(allow_failure), bytes(sub_data)
                        )
                    )
            else:
                assert str(decoded_calls[0][0]).lower() == monitor.MULTICALL3
                assert decoded_calls[0][1] is False
                assert bytes(decoded_calls[0][2]) == monitor.SEL_GET_BLOCK_NUMBER
                items = [(True, pricing_block.to_bytes(32, "big"))]
                for target, allow_failure, sub_data in decoded_calls[1:]:
                    items.append(
                        self._serve_minipool_or_tick(
                            pricing_block, str(target), bool(allow_failure), bytes(sub_data)
                        )
                    )
            result = live._encode_aggregate3_return(items)
        elif method == "eth_getLogs" and isinstance(params[0]["address"], list):
            head = self.heads[min(self.head_idx, len(self.heads)) - 1]
            assert params == [natural_filter(head["hash"])]
            result = self.natural_logs.get(int(head["number"], 16), [])
        elif method == "eth_getLogs":
            head = self.heads[min(self.head_idx, len(self.heads)) - 1]
            assert params == [
                {
                    "blockHash": head["hash"],
                    "address": RETH_TOKEN,
                    "topics": [TOKENS_BURNED_TOPIC0],
                }
            ]
            result = self.logs_by_block.get(int(head["number"], 16), [])
        elif method == "eth_getTransactionReceipt":
            result = self.receipts_by_tx[params[0]]
        else:
            raise AssertionError(f"unexpected method: {method}")

        return 200, canonical_json({"jsonrpc": "2.0", "id": call_id, "result": result})


def _build_session(
    root: Path,
    *,
    fill_specs: list[tuple[int, str, str, int]],
    withdrawals_by_idx: dict[int, list[dict[str, str]]],
    shares_by_idx: dict[int, dict[str, int]],
    num_blocks: int = 3,
    direct_quote_mode: str = "multitick",
    discovery: str = "adjacent",
    capture_natural_swaps: bool = False,
    capture_parent_minipool_quotes: bool = True,
    sizes: tuple[int, ...] = NATURAL32_SIZES,
    collateral_wei: int = 1_234_567_890_123_456,
    first: int = 0,
    last: int | None = None,
) -> tuple[Path, _ParentMinipoolLiveNode]:
    """Capture a realistic multi-block forward session with parent EIP-4895 minipool withdrawals."""
    root.mkdir(parents=True, exist_ok=True)
    out = root / "capture"
    base_state, tick_table, ticks_by_pool = fwd._multitick_state_and_ticks()
    base_state["total_collateral"] = collateral_wei
    exchange_rate = int(base_state["exchange_rate"])

    decoded_state = monitor.parse_multicall_state(
        direct.FIRST, live._build_multicall_returns(direct.FIRST, **base_state)
    )
    pools_by_id = {p["pool_id"]: p for p in decoded_state["pools"] if p.get("pool_id") is not None}

    heights = list(range(direct.FIRST, direct.FIRST + num_blocks))
    headers = [
        {
            **live._header(h, 10**8),
            "timestamp": hex(direct.T0 + 12 * idx),
            "transactions": [],
            "withdrawals": withdrawals_by_idx.get(idx, []),
        }
        for idx, h in enumerate(heights)
    ]
    states = {h: dict(base_state) for h in heights}
    log_sets: dict[int, list[dict[str, Any]]] = {}
    receipts_by_tx: dict[str, dict[str, Any]] = {}
    natural_logs: dict[int, list[dict[str, Any]]] = {}

    for spec_idx, (block_idx, pid, burner, amount) in enumerate(fill_specs):
        height = heights[block_idx]
        tx_num = 400 + spec_idx
        tx_hash = q._tx(tx_num)
        headers[block_idx]["transactions"] = [tx_hash]

        if direct_quote_mode == "multitick":
            mt = quote_pool_multitick_exact_out(pools_by_id[pid], ticks_by_pool[pid], amount)
            assert mt["status"] == "quoted"
            paid = int(mt["eth_in_wei"])
            closing_tick = mt["final_tick"]
            closing_price = mt["final_sqrt_price"]
        else:
            sq = next(
                row
                for row in direct_quotes_for_size(decoded_state["pools"], amount)
                if row["pool_id"] == pid
            )
            assert sq["status"] == "quoted"
            paid = int(sq["eth_in_wei"])
            closing_tick = None
            closing_price = None

        key = {
            EKUBO_ETH_RETH_POOL_ID: "ekubo",
            UNIV4_C1ACF514_POOL_ID: "v4",
            UNIV4_E8CD99D0_POOL_ID: "v4_2",
        }[pid]
        if capture_natural_swaps and closing_tick is not None and closing_price is not None:
            liq = base_state[key + "_liq"] - sum(
                t["liquidity_net"] for t in ticks_by_pool[pid] if t["tick"] > closing_tick
            )
            for later in heights[block_idx:]:
                states[later][key + "_tick"] = closing_tick
                states[later][key + "_liq"] = liq
                if pid == EKUBO_ETH_RETH_POOL_ID:
                    states[later]["ekubo_sqrt_raw"] = (1 << 94) | (closing_price >> 34)
                else:
                    states[later][key + "_sqrt"] = closing_price
        closing = states[height]
        if pid == EKUBO_ETH_RETH_POOL_ID:
            pool_addr = EKUBO_CORE
            swap = q._ekubo_log(burner, pid, paid, -amount, log_index=1)
            swap["data"] = (
                swap["data"][:-64]
                + encode_ekubo_pool_state_word(
                    closing["ekubo_sqrt_raw"],
                    closing["ekubo_tick"],
                    closing["ekubo_liq"],
                ).hex()
            )
        else:
            pool_addr = reconstruction.UNIV4_POOL_MANAGER
            swap = q._univ4_log(
                pid,
                burner,
                -paid,
                amount,
                log_index=1,
                sqrt_price=closing[key + "_sqrt"],
                tick=closing[key + "_tick"],
                fee_pips=base_state[key + "_lp_fee"],
                liquidity=closing[key + "_liq"],
            )
        redeemed = (amount * exchange_rate) // WAD
        burn_event = q._burn_log(burner, amount, redeemed, log_index=4)
        burn_event["data"] = burn_event["data"][:-64] + f"{direct.T0 + block_idx * 12:064x}"
        logs = [
            swap,
            q._transfer_log(RETH_TOKEN, pool_addr, burner, amount, 2),
            q._transfer_log(RETH_TOKEN, burner, direct.ZERO, amount, 3),
            burn_event,
        ]
        receipt = q._raw_receipt(height, tx_num, burner, 200_000, 10**8, logs)
        for item in [receipt, *receipt["logs"]]:
            item["blockHash"] = headers[block_idx]["hash"]
        log_sets[height] = [receipt["logs"][-1]]
        receipts_by_tx[tx_hash] = receipt
        if capture_natural_swaps:
            natural_logs[height] = [receipt["logs"][0]]

    end = num_blocks if last is None else last
    window_heights = heights[first:end]
    shares_by_block = {heights[idx]: shares for idx, shares in shares_by_idx.items()}
    clock_ms = (direct.T0 + 12 * first) * 1000
    node = _ParentMinipoolLiveNode(
        out,
        heads=headers[first:end],
        logs_by_block={h: log_sets.get(h, []) for h in window_heights},
        receipts_by_tx=receipts_by_tx,
        multicall_over={h: states[h] for h in window_heights},
        minipool_shares_by_block=shares_by_block,
        tick_liquidity_by_venue=tick_table if direct_quote_mode == "multitick" else None,
        natural_logs=natural_logs,
        max_requests=60,
    )

    def timed_transport(url: str, body: bytes) -> tuple[int, bytes]:
        nonlocal clock_ms
        status, payload = node(url, body)
        req = json.loads(body)
        if status == 200 and req["method"] == "eth_getBlockByNumber":
            head_ts = int(json.loads(payload)["result"]["timestamp"], 16)
            clock_ms = max(clock_ms, head_ts * 1000) + 100
        else:
            clock_ms += 100
        return status, payload

    def now() -> datetime:
        return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=clock_ms)

    def advance(seconds: float) -> None:
        nonlocal clock_ms
        clock_ms += round(seconds * 1000)

    use_bitmap = direct_quote_mode == "multitick" and discovery == "bitmap"
    read_adj = direct_quote_mode == "multitick" and discovery == "adjacent"
    report = monitor.run_live_shadow(
        direct._training_panel(root),
        out,
        max_blocks=end - first,
        max_requests=60,
        rpc_url=live.RPC_URL,
        http_post=timed_transport,
        clock=lambda: clock_ms,
        now=now,
        capture_direct_quotes=True,
        direct_quote_sizes_wei=sizes,
        direct_quote_mode=direct_quote_mode,
        direct_quote_max_ticks_per_pool=8,
        capture_parent_minipool_quotes=capture_parent_minipool_quotes,
        probe_size_reth_wei=10**17,
        capture_burn_receipts=True,
        capture_natural_swaps=capture_natural_swaps,
        pricing_mode="block",
        enable_split_routing=False,
        read_adjacent_ticks=read_adj,
        adjacent_tick_steps=8,
        bitmap_refresh_blocks=2 if use_bitmap else 0,
        bitmap_words_per_venue=2,
        bitmap_max_ticks_per_venue=8,
        bitmap_ekubo_steps=8,
        min_interval_ms=0,
        poll_interval_s=0,
        sleep=advance,
        emit_line=lambda _: None,
    )
    assert report["fault"] is None
    assert report["stop_reason"] == "max_blocks_reached"
    return out / monitor.REPORT_NAME, node


@pytest.mark.parametrize(
    ("mode", "discovery", "natural", "pin"),
    [
        ("single_tick", "none", False, NATURAL32_SINGLE_PIN),
        ("multitick", "adjacent", True, NATURAL32_MULTITICK_PIN),
        ("multitick", "bitmap", True, NATURAL32_MULTITICK_PIN),
    ],
)
def test_wave24_ekubo_fill_achieves_exact_0wei_parent_predicted_hit(
    tmp_path: Path,
    mode: str,
    discovery: str,
    natural: bool,
    pin: str,
) -> None:
    """Real Wave 24 Ekubo fill (missed by static natural32) hits parent-predicted quote to 0 wei."""
    base_state, _, _ = fwd._multitick_state_and_ticks()
    collateral = 1_234_567_890_123_456
    w0, shares0 = _withdrawal_for_target_reth(
        target_reth_wei=WAVE24_EKUBO_FILL_1_WEI,
        exchange_rate_wad=int(base_state["exchange_rate"]),
        parent_collateral_wei=collateral,
        minipool_addr=MINIPOOL_A,
    )
    capture, node = _build_session(
        tmp_path / "with_pred",
        fill_specs=[(1, EKUBO_ETH_RETH_POOL_ID, q.BOT_EKUBO, WAVE24_EKUBO_FILL_1_WEI)],
        withdrawals_by_idx={0: w0, 1: [], 2: []},
        shares_by_idx={0: shares0},
        num_blocks=3,
        direct_quote_mode=mode,
        discovery=discovery,
        capture_natural_swaps=natural,
        capture_parent_minipool_quotes=True,
        collateral_wei=collateral,
    )
    # Zero extra RPC calls compared to an identical capture with the flag disabled.
    baseline_capture, baseline_node = _build_session(
        tmp_path / "without_pred",
        fill_specs=[(1, EKUBO_ETH_RETH_POOL_ID, q.BOT_EKUBO, WAVE24_EKUBO_FILL_1_WEI)],
        withdrawals_by_idx={0: w0, 1: [], 2: []},
        shares_by_idx={0: shares0},
        num_blocks=3,
        direct_quote_mode=mode,
        discovery=discovery,
        capture_natural_swaps=natural,
        capture_parent_minipool_quotes=False,
        collateral_wei=collateral,
    )
    assert len(node.calls) == len(baseline_node.calls)
    assert node.eth_call_counts == baseline_node.eth_call_counts

    shadow_doc = json.loads(capture.read_bytes())
    assert shadow_doc["config"]["capture_parent_minipool_quotes"] is True
    parent_pred_capture = shadow_doc["blocks"][0]["direct_quote_capture"][
        "parent_minipool_prediction"
    ]
    assert parent_pred_capture["withdrawals_count"] == 2  # MINIPOOL_A + deduped NON_MINIPOOL_EOA
    assert len(parent_pred_capture["verified_minipools"]) == 1
    assert parent_pred_capture["verified_minipools"][0]["address"] == MINIPOOL_A
    assert str(WAVE24_EKUBO_FILL_1_WEI) in parent_pred_capture["predicted_sizes_wei"]
    assert parent_pred_capture["counts_toward_static_direct_5bps_gate"] is False
    # Block 1 had zero withdrawals -> empty predicted sizes cleanly without breaking static ladder.
    zero_pred_capture = shadow_doc["blocks"][1]["direct_quote_capture"][
        "parent_minipool_prediction"
    ]
    assert zero_pred_capture["withdrawals_count"] == 0
    assert zero_pred_capture["verified_minipools"] == []
    assert zero_pred_capture["predicted_sizes_wei"] == []
    assert zero_pred_capture["levels"] == []

    # Verify CLI replay exit code stays governed by static 5 bps gate (3 = unmet).
    out_json = tmp_path / "replay.json"
    rc = replay.main(
        [
            "--shadow",
            str(capture),
            "--expected-direct-plan-sha256",
            pin,
            "--out",
            str(out_json),
        ]
    )
    assert rc == 3
    report = json.loads(out_json.read_bytes())
    digest = report.pop("report_sha256")
    assert digest == sha256_hex(canonical_json(report))

    # Static direct_quote_validation is 100% unchanged: 0 exact pre-issued hits!
    static_gate = report["direct_quote_validation"]
    assert static_gate["matched_quotes"] == 0
    assert static_gate["status"] == "insufficient_evidence"
    assert static_gate["comparisons"][0]["status"] == "curve_paired"
    assert static_gate["comparisons"][0]["predeclared_reth_out_wei"] is None
    if natural:
        assert (
            report["natural_quote_validation"]["comparisons"][0]["fixed_quote_status"]
            == "amount_not_preissued"
        )

    # Parent-predicted validation achieves an EXACT 0-wei pre-issued hit!
    pred_gate = report["parent_predicted_quote_validation"]
    assert pred_gate["counts_toward_static_direct_5bps_gate"] is False
    assert pred_gate["counts_toward_threshold"] is False
    assert pred_gate["execution_eligible"] is False
    assert pred_gate["release_permitted"] is False
    assert pred_gate["promotion_evaluated"] is False
    assert pred_gate["threshold_bps"] == 5
    assert pred_gate["matched_quotes"] == 1
    assert pred_gate["median_absolute_error_bps"] == 0
    assert pred_gate["median_exact_bps"] == {"numerator": "0", "denominator": "1"}
    assert pred_gate["pooled_within_threshold"] is True
    assert pred_gate["by_pool"][EKUBO_ETH_RETH_POOL_ID]["matched_quotes"] == 1
    assert pred_gate["by_pool"][EKUBO_ETH_RETH_POOL_ID]["median_absolute_error_bps"] == 0
    assert pred_gate["coverage"]["exact_predicted_matches"] == 1
    assert pred_gate["coverage"]["predicted_hit_share_of_known_direct_bps"] == 10_000
    (pred_row,) = pred_gate["comparisons"]
    assert pred_row["status"] == "matched"
    assert pred_row["quote_kind"] == "preissued"
    assert pred_row["reth_out_wei"] == str(WAVE24_EKUBO_FILL_1_WEI)
    assert pred_row["predeclared_reth_out_wei"] == str(WAVE24_EKUBO_FILL_1_WEI)
    assert pred_row["difference_wei"] == "0"
    assert pred_row["absolute_error_bps"] == {"numerator": "0", "denominator": "1"}
    assert pred_row["counts_toward_static_direct_5bps_gate"] is False

    # Parent-predicted availability summarizes timeliness cleanly.
    pred_avail = report["parent_predicted_availability"]
    assert pred_avail["counts_toward_static_direct_5bps_gate"] is False
    assert pred_avail["execution_eligible"] is False
    assert pred_avail["release_permitted"] is False
    assert pred_avail["promotion_evaluated"] is False
    assert pred_avail["total_parent_child_pairs"] == 2
    assert pred_avail["pairs_with_predicted_sizes"] == 1
    assert pred_avail["pairs_without_predicted_sizes"] == 1
    assert pred_avail["quoted_before_child"] == 1
    assert pred_avail["publication_unconfirmed"] == 0
    assert pred_avail["late_quotes"] == 0
    if mode == "multitick":
        assert pred_avail["all_pools_quoted_before_child"] == 1
        assert pred_avail["timely_share_bps"] == 10_000

    # Baseline capture (flag False) omits all parent-predicted fields cleanly and produces
    # identical static 5 bps gate decisions and pricing on every transaction.
    baseline_doc = json.loads(baseline_capture.read_bytes())
    assert "capture_parent_minipool_quotes" not in baseline_doc["config"]
    assert "parent_minipool_prediction" not in baseline_doc["blocks"][0]["direct_quote_capture"]
    baseline_replay = replay.replay_forward([baseline_capture], pin)
    assert "parent_predicted_quote_validation" not in baseline_replay
    assert "parent_predicted_availability" not in baseline_replay
    baseline_static = baseline_replay["direct_quote_validation"]
    assert {k: v for k, v in baseline_static.items() if k != "comparisons"} == {
        k: v for k, v in static_gate.items() if k != "comparisons"
    }
    base_row = baseline_static["comparisons"][0]
    with_row = static_gate["comparisons"][0]
    for key in (
        "tx_hash",
        "pool_id",
        "status",
        "quote_kind",
        "reth_out_wei",
        "predeclared_reth_out_wei",
        "quoted_eth_in_wei",
        "realized_eth_in_wei",
        "difference_wei",
        "absolute_error_bps",
        "depth_status",
        "ladder_sha256",
    ):
        assert base_row[key] == with_row[key]


def test_all_three_pools_and_cross_window_boundary_parent_predicted_hits(tmp_path: Path) -> None:
    """Three non-round fills across all 3 pools (incl. cross-window boundary) hit 0 wei."""
    base_state, _, _ = fwd._multitick_state_and_ticks()
    rate = int(base_state["exchange_rate"])
    collateral = 2_000_000_000_000_000
    w0, s0 = _withdrawal_for_target_reth(
        target_reth_wei=WAVE24_EKUBO_FILL_1_WEI,
        exchange_rate_wad=rate,
        parent_collateral_wei=collateral,
        minipool_addr=MINIPOOL_A,
        withdrawal_index=10,
    )
    w1, s1 = _withdrawal_for_target_reth(
        target_reth_wei=WAVE24_EKUBO_FILL_2_WEI,
        exchange_rate_wad=rate,
        parent_collateral_wei=collateral,
        minipool_addr=MINIPOOL_B,
        withdrawal_index=20,
    )
    w2, s2 = _withdrawal_for_target_reth(
        target_reth_wei=THIN_CLIFF_FILL_3_WEI,
        exchange_rate_wad=rate,
        parent_collateral_wei=collateral,
        minipool_addr=MINIPOOL_C,
        withdrawal_index=30,
    )
    fill_specs = [
        (1, EKUBO_ETH_RETH_POOL_ID, q.BOT_EKUBO, WAVE24_EKUBO_FILL_1_WEI),
        (2, UNIV4_C1ACF514_POOL_ID, q.BOT_V4, WAVE24_EKUBO_FILL_2_WEI),
        (3, UNIV4_E8CD99D0_POOL_ID, q.TRACKED, THIN_CLIFF_FILL_3_WEI),
    ]
    withdrawals_by_idx = {0: w0, 1: w1, 2: w2, 3: []}
    shares_by_idx = {0: s0, 1: s1, 2: s2}

    left, _ = _build_session(
        tmp_path / "left",
        fill_specs=fill_specs,
        withdrawals_by_idx=withdrawals_by_idx,
        shares_by_idx=shares_by_idx,
        num_blocks=4,
        direct_quote_mode="multitick",
        discovery="adjacent",
        collateral_wei=collateral,
        first=0,
        last=2,
    )
    right, _ = _build_session(
        tmp_path / "right",
        fill_specs=fill_specs,
        withdrawals_by_idx=withdrawals_by_idx,
        shares_by_idx=shares_by_idx,
        num_blocks=4,
        direct_quote_mode="multitick",
        discovery="adjacent",
        collateral_wei=collateral,
        first=2,
        last=4,
    )
    result = replay.replay_forward([left, right], NATURAL32_MULTITICK_PIN)
    assert result["unobserved_blocks_between_windows"] == 0

    # Static ladder misses all 3 non-round quantities -> 0 exact matches.
    assert result["direct_quote_validation"]["matched_quotes"] == 0
    assert result["direct_quote_validation"]["status"] == "insufficient_evidence"

    # Parent-predicted pre-issuance hits 3/3 pools to 0 wei (including cross-window boundary!).
    pred = result["parent_predicted_quote_validation"]
    assert pred["status"] == "within_threshold"
    assert pred["within_threshold"] is True
    assert pred["matched_quotes"] == 3
    assert pred["median_absolute_error_bps"] == 0
    assert pred["counts_toward_static_direct_5bps_gate"] is False
    assert pred["counts_toward_threshold"] is False
    assert all(r["status"] == "matched" and r["difference_wei"] == "0" for r in pred["comparisons"])
    assert result["parent_predicted_availability"]["all_pools_quoted_before_child"] == 3
    assert result["parent_predicted_availability"]["timely_share_bps"] == 10_000


def test_zero_withdrawal_parent_blocks_produce_empty_predictions_cleanly(tmp_path: Path) -> None:
    """Zero-withdrawal and non-minipool parent blocks keep static ladder matches intact."""
    non_minipool_w = [
        {
            "index": "0x1",
            "validatorIndex": "0x2",
            "address": NON_MINIPOOL_EOA,
            "amount": hex(25_000_000),
        }
    ]
    capture, _ = _build_session(
        tmp_path,
        fill_specs=[(1, EKUBO_ETH_RETH_POOL_ID, q.BOT_EKUBO, 10**17)],
        withdrawals_by_idx={0: [], 1: non_minipool_w, 2: []},
        shares_by_idx={},
        num_blocks=3,
        direct_quote_mode="single_tick",
        discovery="none",
        sizes=STANDARD_SIZES_WEI,
    )
    pin = ladder_plan(10**17, STANDARD_SIZES_WEI)["plan_sha256"]
    result = replay.replay_forward([capture], pin)
    # Static ladder hits 0.1 rETH cleanly!
    assert result["direct_quote_validation"]["matched_quotes"] == 1
    assert result["direct_quote_validation"]["comparisons"][0]["status"] == "matched"
    # Parent-predicted has 0 predictions and marks the fill as no_parent_minipool_prediction.
    pred = result["parent_predicted_quote_validation"]
    assert pred["matched_quotes"] == 0
    assert pred["comparisons"][0]["status"] == "no_parent_minipool_prediction"
    assert pred["comparisons"][0]["predicted_sizes_wei"] == []
    avail = result["parent_predicted_availability"]
    assert avail["pairs_with_predicted_sizes"] == 0
    assert avail["pairs_without_predicted_sizes"] == 2
    assert avail["blocks_with_withdrawals"] == 1
    assert avail["blocks_with_verified_minipools"] == 0
    assert avail["timely_share_bps"] is None


@pytest.mark.parametrize(
    "defect",
    [
        "tampered_header_withdrawals_only",
        "tampered_header_withdrawals_and_call_request",
        "tampered_calculate_user_share_bytes",
        "tampered_calculate_user_share_exceeds_withdrawal",
        "tampered_calculate_user_share_failed",
        "tampered_get_minipool_exists_non_bool",
        "tampered_prediction_sha256",
        "tampered_prediction_body_resealed",
        "truncated_minipool_subcalls",
    ],
)
def test_tampered_withdrawals_multicall_or_prediction_fails_closed(
    tmp_path: Path, defect: str
) -> None:
    """Any tamper to raw withdrawals, Multicall3 minipool bytes, or sha256 fails closed."""
    base_state, _, _ = fwd._multitick_state_and_ticks()
    collateral = 1_234_567_890_123_456
    w0, shares0 = _withdrawal_for_target_reth(
        target_reth_wei=WAVE24_EKUBO_FILL_1_WEI,
        exchange_rate_wad=int(base_state["exchange_rate"]),
        parent_collateral_wei=collateral,
        minipool_addr=MINIPOOL_A,
    )
    capture, _ = _build_session(
        tmp_path,
        fill_specs=[(1, EKUBO_ETH_RETH_POOL_ID, q.BOT_EKUBO, WAVE24_EKUBO_FILL_1_WEI)],
        withdrawals_by_idx={0: w0, 1: []},
        shares_by_idx={0: shares0},
        num_blocks=2,
        direct_quote_mode="multitick",
        discovery="adjacent",
        collateral_wei=collateral,
    )
    root = capture.parent
    report = json.loads(capture.read_bytes())
    dc = report["blocks"][0]["direct_quote_capture"]
    header_entry = report["evidence"][dc["header_evidence_id"] - 1]
    state_entry = report["evidence"][dc["state_evidence_id"] - 1]

    def _reseal_rpc(entry: dict[str, Any], kind: str, obj: dict[str, Any]) -> None:
        path = root / entry[f"{kind}_path"]
        raw = canonical_json(obj)
        path.write_bytes(raw)
        entry[f"{kind}_sha256"] = sha256_hex(raw)

    if defect == "tampered_header_withdrawals_only":
        resp = json.loads((root / header_entry["response_path"]).read_bytes())
        resp["result"]["withdrawals"][0]["amount"] = hex(
            int(resp["result"]["withdrawals"][0]["amount"], 16) + 1
        )
        _reseal_rpc(header_entry, "response", resp)
    elif defect == "tampered_header_withdrawals_and_call_request":
        resp = json.loads((root / header_entry["response_path"]).read_bytes())
        resp["result"]["withdrawals"][0]["amount"] = hex(
            int(resp["result"]["withdrawals"][0]["amount"], 16) + 1
        )
        _reseal_rpc(header_entry, "response", resp)
        # Also update the eth_call request to match so the prediction check catches the tamper.
        req_obj = json.loads((root / state_entry["request_path"]).read_bytes())
        raw_cd = bytes.fromhex(req_obj["params"][0]["data"][2:])
        (calls,) = abi_decode(["(address,bool,bytes)[]"], raw_cd[4:])
        mutated_calls = list(calls)
        new_w_wei = int(resp["result"]["withdrawals"][0]["amount"], 16) * monitor.GWEI_TO_WEI
        mutated_calls[-3] = (
            MINIPOOL_A,
            True,
            monitor.encode_calculate_user_share_calldata(new_w_wei),
        )
        req_obj["params"][0]["data"] = monitor.encode_aggregate3(mutated_calls)
        _reseal_rpc(state_entry, "request", req_obj)
    elif defect in (
        "tampered_calculate_user_share_bytes",
        "tampered_calculate_user_share_exceeds_withdrawal",
        "tampered_calculate_user_share_failed",
        "tampered_get_minipool_exists_non_bool",
    ):
        resp = json.loads((root / state_entry["response_path"]).read_bytes())
        raw_ret = bytes.fromhex(resp["result"][2:])
        (items,) = abi_decode(["(bool,bytes)[]"], raw_ret)
        mutated = list(items)
        # Tail has 4 subcalls: [exists(MINIPOOL_A), share(MINIPOOL_A), exists(EOA), share(EOA)].
        if defect == "tampered_calculate_user_share_bytes":
            old_share = int.from_bytes(mutated[-3][1], "big")
            mutated[-3] = (True, (old_share - 1).to_bytes(32, "big"))
        elif defect == "tampered_calculate_user_share_exceeds_withdrawal":
            mutated[-3] = (True, (10**25).to_bytes(32, "big"))
        elif defect == "tampered_calculate_user_share_failed":
            mutated[-3] = (False, b"")
        else:
            mutated[-4] = (True, (2).to_bytes(32, "big"))
        resp["result"] = "0x" + abi_encode(["(bool,bytes)[]"], [mutated]).hex()
        _reseal_rpc(state_entry, "response", resp)
    elif defect == "tampered_prediction_sha256":
        dc["parent_minipool_prediction"]["prediction_sha256"] = "0" * 64
        side = root / monitor.DIRECT_QUOTES_DIR / f"{dc['tick_evidence_id']:03d}.json"
        frame_doc = json.loads(side.read_bytes())
        frame_doc["capture"]["parent_minipool_prediction"]["prediction_sha256"] = "0" * 64
        side.write_bytes(canonical_json(frame_doc))
    elif defect == "tampered_prediction_body_resealed":
        pred = dc["parent_minipool_prediction"]
        pred["predicted_sizes_wei"] = ["1"]
        body = {k: v for k, v in pred.items() if k != "prediction_sha256"}
        pred["prediction_sha256"] = sha256_hex(canonical_json(body))
        side = root / monitor.DIRECT_QUOTES_DIR / f"{dc['tick_evidence_id']:03d}.json"
        frame_doc = json.loads(side.read_bytes())
        frame_doc["capture"]["parent_minipool_prediction"] = pred
        side.write_bytes(canonical_json(frame_doc))
    elif defect == "truncated_minipool_subcalls":
        req_obj = json.loads((root / state_entry["request_path"]).read_bytes())
        raw_cd = bytes.fromhex(req_obj["params"][0]["data"][2:])
        (calls,) = abi_decode(["(address,bool,bytes)[]"], raw_cd[4:])
        req_obj["params"][0]["data"] = monitor.encode_aggregate3(list(calls[:-4]))
        _reseal_rpc(state_entry, "request", req_obj)
        resp = json.loads((root / state_entry["response_path"]).read_bytes())
        (items,) = abi_decode(["(bool,bytes)[]"], bytes.fromhex(resp["result"][2:]))
        resp["result"] = "0x" + abi_encode(["(bool,bytes)[]"], [list(items[:-4])]).hex()
        _reseal_rpc(state_entry, "response", resp)

    capture.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError):
        replay.replay_forward([capture], NATURAL32_MULTITICK_PIN)


def test_mixed_parent_predicted_windows_and_injected_prediction_rejected(tmp_path: Path) -> None:
    """Mixing enabled/disabled windows or injecting prediction without flag fails closed."""
    base_state, _, _ = fwd._multitick_state_and_ticks()
    collateral = 1_234_567_890_123_456
    w0, shares0 = _withdrawal_for_target_reth(
        target_reth_wei=WAVE24_EKUBO_FILL_1_WEI,
        exchange_rate_wad=int(base_state["exchange_rate"]),
        parent_collateral_wei=collateral,
        minipool_addr=MINIPOOL_A,
    )
    left, _ = _build_session(
        tmp_path / "left",
        fill_specs=[],
        withdrawals_by_idx={0: w0, 1: []},
        shares_by_idx={0: shares0},
        num_blocks=2,
        direct_quote_mode="multitick",
        discovery="adjacent",
        capture_parent_minipool_quotes=True,
        collateral_wei=collateral,
        first=0,
        last=1,
    )
    right, _ = _build_session(
        tmp_path / "right",
        fill_specs=[],
        withdrawals_by_idx={0: w0, 1: []},
        shares_by_idx={0: shares0},
        num_blocks=2,
        direct_quote_mode="multitick",
        discovery="adjacent",
        capture_parent_minipool_quotes=False,
        collateral_wei=collateral,
        first=1,
        last=2,
    )
    with pytest.raises(ValueError, match="mixed parent minipool"):
        replay.replay_forward([left, right], NATURAL32_MULTITICK_PIN)

    # Injecting parent_minipool_prediction into a capture without the opt-in flag fails closed.
    right_doc = json.loads(right.read_bytes())
    dc = right_doc["blocks"][0]["direct_quote_capture"]
    dc["parent_minipool_prediction"] = {"fake": True}
    side = right.parent / monitor.DIRECT_QUOTES_DIR / f"{dc['tick_evidence_id']:03d}.json"
    frame_doc = json.loads(side.read_bytes())
    frame_doc["capture"]["parent_minipool_prediction"] = {"fake": True}
    side.write_bytes(canonical_json(frame_doc))
    right.write_bytes(canonical_json(build_shadow_report(right_doc)))
    with pytest.raises(ValueError, match="unexpected parent_minipool_prediction"):
        replay.replay_forward([right], NATURAL32_MULTITICK_PIN)


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_publication_upper_bound_governs_parent_predicted_quotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offset: int
) -> None:
    """Wave 26 post-write log reservation bound blocks unconfirmed parent-predicted quotes."""
    run, retain = monitor.run_live_shadow, monitor._retain_direct_quote

    def delayed_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        first_ms = kwargs["clock"]()

        def delayed_retain(path: Path, record: dict[str, Any]) -> None:
            if "capture" in record:
                clock = kwargs["clock"]
                kwargs["sleep"]((first_ms + 12_000 + offset - clock()) / 1000)
                patch.setattr(monitor, "_retain_direct_quote", retain)
            retain(path, record)

        with monkeypatch.context() as patch:
            patch.setattr(monitor, "_retain_direct_quote", delayed_retain)
            return run(*args, **kwargs)

    monkeypatch.setattr(monitor, "run_live_shadow", delayed_run)

    base_state, _, _ = fwd._multitick_state_and_ticks()
    collateral = 1_234_567_890_123_456
    w0, shares0 = _withdrawal_for_target_reth(
        target_reth_wei=WAVE24_EKUBO_FILL_1_WEI,
        exchange_rate_wad=int(base_state["exchange_rate"]),
        parent_collateral_wei=collateral,
        minipool_addr=MINIPOOL_A,
    )
    capture, _ = _build_session(
        tmp_path,
        fill_specs=[(1, EKUBO_ETH_RETH_POOL_ID, q.BOT_EKUBO, WAVE24_EKUBO_FILL_1_WEI)],
        withdrawals_by_idx={0: w0, 1: []},
        shares_by_idx={0: shares0},
        num_blocks=2,
        direct_quote_mode="multitick",
        discovery="adjacent",
        collateral_wei=collateral,
    )
    result = replay.replay_forward([capture], NATURAL32_MULTITICK_PIN)
    pred = result["parent_predicted_quote_validation"]
    avail = result["parent_predicted_availability"]
    (row,) = pred["comparisons"]
    assert row["quoted_at_ms"] < row["child_timestamp"] * 1000
    assert row["published_by_ms"] == row["child_timestamp"] * 1000 + offset
    if offset >= 0:
        assert pred["matched_quotes"] == 0
        assert row["status"] == "publication_unconfirmed"
        assert pred["blockers"] == {"publication_unconfirmed": 1}
        assert avail["publication_unconfirmed"] == 1
        assert avail["timely_share_bps"] == 0
    else:
        assert pred["matched_quotes"] == 1
        assert row["status"] == "matched"
        assert row["difference_wei"] == "0"
        assert avail["publication_unconfirmed"] == 0
        assert avail["timely_share_bps"] == 10_000


def test_invalid_config_and_withdrawal_edge_cases_fail_closed(tmp_path: Path) -> None:
    """Invalid flag combinations and malformed withdrawals/subcalls fail closed before I/O."""
    panel = direct._training_panel(tmp_path)

    # CLI default is strictly False; flag flips to True.
    parser = monitor.build_arg_parser()
    base_args = parser.parse_args(["--panel", str(panel), "--out-dir", str(tmp_path / "cli")])
    assert base_args.capture_parent_minipool_quotes is False
    opt_args = parser.parse_args(
        [
            "--panel",
            str(panel),
            "--out-dir",
            str(tmp_path / "cli"),
            "--capture-parent-minipool-quotes",
        ]
    )
    assert opt_args.capture_parent_minipool_quotes is True

    # Without capture_direct_quotes=True -> ValueError.
    with pytest.raises(ValueError, match="capture_parent_minipool_quotes"):
        monitor.run_live_shadow(
            panel,
            tmp_path / "bad1",
            pricing_mode="block",
            v4_orientation="eth_reth",
            capture_direct_quotes=False,
            direct_quote_sizes_wei=None,
            capture_parent_minipool_quotes=True,
        )

    # Without direct_quote_sizes_wei -> ValueError.
    with pytest.raises(ValueError, match="capture_parent_minipool_quotes"):
        monitor.run_live_shadow(
            panel,
            tmp_path / "bad2",
            pricing_mode="block",
            v4_orientation="eth_reth",
            capture_direct_quotes=True,
            direct_quote_sizes_wei=None,
            capture_parent_minipool_quotes=True,
        )

    # With pricing_mode='pre_state' -> ValueError.
    with pytest.raises(ValueError, match="pricing_mode='block'"):
        monitor.run_live_shadow(
            panel,
            tmp_path / "bad3",
            pricing_mode="pre_state",
            v4_orientation="eth_reth",
            capture_direct_quotes=True,
            direct_quote_sizes_wei=STANDARD_SIZES_WEI,
            capture_parent_minipool_quotes=True,
        )

    # With v4_orientation='reth_weth' -> ValueError.
    with pytest.raises(ValueError, match="v4_orientation='eth_reth'"):
        monitor.run_live_shadow(
            panel,
            tmp_path / "bad4",
            pricing_mode="block",
            v4_orientation="reth_weth",
            capture_direct_quotes=True,
            direct_quote_sizes_wei=STANDARD_SIZES_WEI,
            capture_parent_minipool_quotes=True,
        )

    # Non-bool flag -> TypeError.
    with pytest.raises(TypeError, match="must be a bool"):
        monitor.run_live_shadow(
            panel,
            tmp_path / "bad5",
            pricing_mode="block",
            v4_orientation="eth_reth",
            capture_direct_quotes=True,
            direct_quote_sizes_wei=STANDARD_SIZES_WEI,
            capture_parent_minipool_quotes=1,  # type: ignore[arg-type]
        )

    # Direct unit checks on withdrawal extraction and decoding invariants.
    with pytest.raises(monitor.MalformedResponse, match="must be a list"):
        monitor.extract_block_withdrawals({})
    with pytest.raises(monitor.MalformedResponse, match="17 > 16"):
        monitor.extract_block_withdrawals(
            {
                "withdrawals": [
                    {"address": f"0x{i:040x}", "amount": "0x1", "index": hex(i)} for i in range(17)
                ]
            }
        )
    with pytest.raises(monitor.MalformedResponse, match=r"duplicate withdrawal\.index"):
        monitor.extract_block_withdrawals(
            {
                "withdrawals": [
                    {"address": MINIPOOL_A, "amount": "0x1", "index": "0x5"},
                    {"address": MINIPOOL_B, "amount": "0x1", "index": "0x5"},
                ]
            }
        )
    with pytest.raises(monitor.ShadowMonitorFault, match="getMinipoolExists failed"):
        monitor.decode_minipool_withdrawal_results(
            [(MINIPOOL_A, 10**18)], [(False, b""), (False, b"")]
        )
    with pytest.raises(monitor.ShadowMonitorFault, match="calculateUserShare failed"):
        monitor.decode_minipool_withdrawal_results(
            [(MINIPOOL_A, 10**18)],
            [(True, abi_encode(["bool"], [True])), (False, b"")],
        )
    with pytest.raises(monitor.MalformedResponse, match="exceeds withdrawal"):
        monitor.decode_minipool_withdrawal_results(
            [(MINIPOOL_A, 10**18)],
            [(True, abi_encode(["bool"], [True])), (True, abi_encode(["uint256"], [10**18 + 1]))],
        )


def test_amount_not_predicted_and_derived_upper_and_deposits_only_candidates(
    tmp_path: Path,
) -> None:
    """Non-matching child fill reports amount_not_predicted; deposits-only floor hits cleanly."""
    base_state, _, _ = fwd._multitick_state_and_ticks()
    rate = int(base_state["exchange_rate"])
    collateral = 2_500_000_000_000_000
    w0, shares0 = _withdrawal_for_target_reth(
        target_reth_wei=WAVE24_EKUBO_FILL_1_WEI,
        exchange_rate_wad=rate,
        parent_collateral_wei=collateral,
        minipool_addr=MINIPOOL_A,
    )
    user_share = shares0[MINIPOOL_A]
    deposits_only_size = (user_share * WAD) // rate
    assert deposits_only_size != WAVE24_EKUBO_FILL_1_WEI
    unpredicted_size = WAVE24_EKUBO_FILL_1_WEI + 777

    # Block 1 fills at deposits_only_size (exact hit!); Block 2 fills at unpredicted_size (miss!).
    capture, _ = _build_session(
        tmp_path,
        fill_specs=[
            (1, EKUBO_ETH_RETH_POOL_ID, q.BOT_EKUBO, deposits_only_size),
            (2, UNIV4_C1ACF514_POOL_ID, q.BOT_V4, unpredicted_size),
        ],
        withdrawals_by_idx={0: w0, 1: w0, 2: []},
        shares_by_idx={0: shares0, 1: shares0},
        num_blocks=3,
        direct_quote_mode="multitick",
        discovery="adjacent",
        collateral_wei=collateral,
    )
    result = replay.replay_forward([capture], NATURAL32_MULTITICK_PIN)
    pred = result["parent_predicted_quote_validation"]
    assert pred["matched_quotes"] == 1
    assert pred["comparison_counts"] == {"amount_not_predicted": 1, "matched": 1}
    assert pred["blockers"] == {"amount_not_predicted": 1}
    by_pool = {r["pool_id"]: r for r in pred["comparisons"]}
    assert by_pool[EKUBO_ETH_RETH_POOL_ID]["status"] == "matched"
    assert by_pool[EKUBO_ETH_RETH_POOL_ID]["reth_out_wei"] == str(deposits_only_size)
    assert by_pool[EKUBO_ETH_RETH_POOL_ID]["difference_wei"] == "0"
    assert by_pool[UNIV4_C1ACF514_POOL_ID]["status"] == "amount_not_predicted"
    assert by_pool[UNIV4_C1ACF514_POOL_ID]["predeclared_reth_out_wei"] is None
