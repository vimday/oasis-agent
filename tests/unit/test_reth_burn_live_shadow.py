"""Tests for auto same-block bitmap revalidation on minipool-triggered parent blocks."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_tick_probe import UNIV4_E8CD99D0_POOL_ID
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
from oasis_agent.fastpath.reth_quote_ladder import parse_ladder_sizes
from oasis_agent.fastpath.reth_shadow_monitor import (
    BITMAP_REFRESH_REASON_MINIPOOL_PARENT_TRIGGER,
    build_shadow_report,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import reconstruct_reth_burn_executable_quotes as reconstruction
from scripts import replay_reth_forward as replay
from scripts import run_reth_burn_live_shadow as monitor
from tests.unit import test_reconstruct_reth_burn_executable_quotes as q
from tests.unit import test_reth_direct_replay as direct
from tests.unit import test_reth_forward_replay as fwd
from tests.unit import test_reth_parent_predicted_forward as pp
from tests.unit import test_reth_shadow_monitor as live

NATURAL32_SIZES = parse_ladder_sizes("natural32")
NATURAL32_MULTITICK_PIN = multitick_ladder_plan(10**17, NATURAL32_SIZES, max_ticks_per_pool=8)[
    "plan_sha256"
]


def _capture_bitmap_minipool_session(
    root: Path,
    *,
    fill_specs: list[tuple[int, str, str, int]],
    withdrawals_by_idx: dict[int, list[dict[str, str]]],
    shares_by_idx: dict[int, dict[str, int]],
    num_blocks: int = 4,
    bitmap_refresh_blocks: int = 20,
    revalidate_bitmap_on_minipool_block: bool = True,
    capture_natural_swaps: bool = True,
    max_requests: int = 80,
    expected_fault: str | None = None,
    collateral_wei: int = 1_234_567_890_123_456,
) -> tuple[Path, pp._ParentMinipoolLiveNode, dict[str, Any]]:
    """Run live shadow capture with bitmap caching + parent minipool quotes."""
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
        tx_num = 600 + spec_idx
        tx_hash = q._tx(tx_num)
        headers[block_idx]["transactions"] = [tx_hash]

        mt = quote_pool_multitick_exact_out(pools_by_id[pid], ticks_by_pool[pid], amount)
        assert mt["status"] == "quoted"
        paid = int(mt["eth_in_wei"])
        closing_tick = mt["final_tick"]
        closing_price = mt["final_sqrt_price"]

        key = {
            EKUBO_ETH_RETH_POOL_ID: "ekubo",
            UNIV4_E8CD99D0_POOL_ID: "v4_2",
        }[pid]
        if capture_natural_swaps:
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

    shares_by_block = {heights[idx]: shares for idx, shares in shares_by_idx.items()}
    clock_ms = direct.T0 * 1000
    node = pp._ParentMinipoolLiveNode(
        out,
        heads=headers,
        logs_by_block={h: log_sets.get(h, []) for h in heights},
        receipts_by_tx=receipts_by_tx,
        multicall_over={h: states[h] for h in heights},
        minipool_shares_by_block=shares_by_block,
        tick_liquidity_by_venue=tick_table,
        natural_logs=natural_logs,
        max_requests=max_requests,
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

    report = monitor.run_live_shadow(
        direct._training_panel(root),
        out,
        max_blocks=num_blocks,
        max_requests=max_requests,
        rpc_url=live.RPC_URL,
        http_post=timed_transport,
        clock=lambda: clock_ms,
        now=now,
        capture_direct_quotes=True,
        direct_quote_sizes_wei=NATURAL32_SIZES,
        direct_quote_mode="multitick",
        direct_quote_max_ticks_per_pool=8,
        capture_parent_minipool_quotes=True,
        revalidate_bitmap_on_minipool_block=revalidate_bitmap_on_minipool_block,
        probe_size_reth_wei=10**17,
        capture_burn_receipts=True,
        capture_natural_swaps=capture_natural_swaps,
        pricing_mode="block",
        enable_split_routing=False,
        read_adjacent_ticks=False,
        adjacent_tick_steps=8,
        bitmap_refresh_blocks=bitmap_refresh_blocks,
        bitmap_words_per_venue=2,
        bitmap_max_ticks_per_venue=8,
        bitmap_ekubo_steps=8,
        min_interval_ms=0,
        poll_interval_s=0,
        sleep=advance,
        emit_line=lambda _: None,
    )
    if expected_fault is not None:
        assert report["fault"] is not None
        assert report["fault"]["error_type"] == expected_fault
    else:
        assert report["fault"] is None
        assert report["stop_reason"] == "max_blocks_reached"
    return out / monitor.REPORT_NAME, node, report


def test_cli_flag_and_fail_closed_validation(tmp_path: Path) -> None:
    parser = monitor.build_arg_parser()
    base_args = parser.parse_args(["--panel", "p.json", "--out-dir", "out"])
    assert base_args.revalidate_bitmap_on_minipool_block is False
    opt_args = parser.parse_args(
        [
            "--panel",
            "p.json",
            "--out-dir",
            "out",
            "--capture-direct-quotes",
            "--direct-quote-sizes-wei",
            "natural32",
            "--direct-quote-mode",
            "multitick",
            "--bitmap-refresh-blocks",
            "20",
            "--capture-parent-minipool-quotes",
            "--revalidate-bitmap-on-minipool-block",
        ]
    )
    assert opt_args.revalidate_bitmap_on_minipool_block is True

    panel = direct._training_panel(tmp_path)

    # Non-bool rejected with ValueError.
    for bad_flag in (1, "true", None):
        with pytest.raises(ValueError, match="revalidate_bitmap_on_minipool_block"):
            monitor.run_live_shadow(
                panel,
                tmp_path / f"bad_type_{bad_flag}",
                pricing_mode="block",
                capture_direct_quotes=True,
                direct_quote_sizes_wei=NATURAL32_SIZES,
                direct_quote_mode="multitick",
                capture_parent_minipool_quotes=True,
                bitmap_refresh_blocks=20,
                revalidate_bitmap_on_minipool_block=bad_flag,  # type: ignore[arg-type]
            )

    # Requires capture_parent_minipool_quotes=True.
    with pytest.raises(ValueError, match="revalidate_bitmap_on_minipool_block"):
        monitor.run_live_shadow(
            panel,
            tmp_path / "missing_parent_pred",
            pricing_mode="block",
            capture_direct_quotes=True,
            direct_quote_sizes_wei=NATURAL32_SIZES,
            direct_quote_mode="multitick",
            capture_parent_minipool_quotes=False,
            bitmap_refresh_blocks=20,
            revalidate_bitmap_on_minipool_block=True,
        )

    # Requires bitmap_refresh_blocks > 0.
    with pytest.raises(ValueError, match="revalidate_bitmap_on_minipool_block"):
        monitor.run_live_shadow(
            panel,
            tmp_path / "zero_bitmap_refresh",
            pricing_mode="block",
            capture_direct_quotes=True,
            direct_quote_sizes_wei=NATURAL32_SIZES,
            direct_quote_mode="multitick",
            capture_parent_minipool_quotes=True,
            bitmap_refresh_blocks=0,
            revalidate_bitmap_on_minipool_block=True,
        )

    # Rejects bool passed as bitmap_refresh_blocks.
    with pytest.raises(ValueError, match="revalidate_bitmap_on_minipool_block"):
        monitor.run_live_shadow(
            panel,
            tmp_path / "bool_bitmap_refresh",
            pricing_mode="block",
            capture_direct_quotes=True,
            direct_quote_sizes_wei=NATURAL32_SIZES,
            direct_quote_mode="multitick",
            capture_parent_minipool_quotes=True,
            bitmap_refresh_blocks=True,
            revalidate_bitmap_on_minipool_block=True,
        )


def test_minipool_block_auto_bitmap_revalidation_eliminates_e8_bitmap_not_revalidated(
    tmp_path: Path,
) -> None:
    """Reproduces Wave 28 0xe8cd99d0 bitmap_not_revalidated on cached block and proves fix."""
    base_state, _, _ = fwd._multitick_state_and_ticks()
    collateral = 1_234_567_890_123_456
    w2, shares2 = pp._withdrawal_for_target_reth(
        target_reth_wei=pp.THIN_CLIFF_FILL_3_WEI,
        exchange_rate_wad=int(base_state["exchange_rate"]),
        parent_collateral_wei=collateral,
        minipool_addr=pp.MINIPOOL_A,
        withdrawal_index=300,
    )
    non_minipool_only = [
        {
            "index": "0x10",
            "validatorIndex": "0x20",
            "address": pp.NON_MINIPOOL_EOA,
            "amount": hex(9_000_000),
        }
    ]

    # Block 0: initial bitmap refresh (no withdrawals).
    # Block 1: non-minipool EOA withdrawal only -> MUST remain a cache hit.
    # Block 2: verified minipool withdrawal targeting 0xe8cd99d0 cliff (41.23M wei > 0.0025 rETH).
    # Block 3: actual burn executes on 0xe8cd99d0 at THIN_CLIFF_FILL_3_WEI.
    common_kwargs: dict[str, Any] = {
        "fill_specs": [(3, UNIV4_E8CD99D0_POOL_ID, q.TRACKED, pp.THIN_CLIFF_FILL_3_WEI)],
        "withdrawals_by_idx": {0: [], 1: non_minipool_only, 2: w2, 3: []},
        "shares_by_idx": {2: shares2},
        "num_blocks": 4,
        "bitmap_refresh_blocks": 20,
        "capture_natural_swaps": True,
        "collateral_wei": collateral,
    }

    # 1. Baseline (flag False): 100% backward compatible, logs bitmap_not_revalidated on 0xe8cd99d0.
    base_capture, base_node, base_report = _capture_bitmap_minipool_session(
        tmp_path / "baseline",
        revalidate_bitmap_on_minipool_block=False,
        **common_kwargs,
    )
    assert "revalidate_bitmap_on_minipool_block" not in base_report["config"]
    assert "bitmap_minipool_revalidation_count" not in base_report["summary"]
    assert base_report["blocks"][0]["bitmap_refresh_reason"] == "initial"
    assert base_report["blocks"][1]["bitmap_refresh_reason"] is None
    assert base_report["blocks"][2]["bitmap_refresh_reason"] is None
    assert base_report["blocks"][2]["bitmap_cached_hit_blocks"] == 1
    assert (
        base_report["blocks"][2]["direct_quote_capture"]["state_evidence_id"]
        == base_report["blocks"][2]["direct_quote_capture"]["tick_evidence_id"]
    )

    base_replay = replay.replay_forward([base_capture], NATURAL32_MULTITICK_PIN)
    base_e8_counts = base_replay["parent_predicted_availability"]["by_pool"][
        UNIV4_E8CD99D0_POOL_ID
    ]["level_status_counts"]
    assert base_e8_counts.get("bitmap_not_revalidated", 0) > 0
    assert (
        base_replay["parent_predicted_quote_validation"]["comparisons"][0]["status"]
        == "bitmap_not_revalidated"
    )
    assert base_replay["parent_predicted_quote_validation"]["matched_quotes"] == 0

    # 2. Upgraded (flag True): triggers same-block bitmap refresh on block 2 ONLY (+2 RPC calls).
    up_capture, up_node, up_report = _capture_bitmap_minipool_session(
        tmp_path / "revalidated",
        revalidate_bitmap_on_minipool_block=True,
        **common_kwargs,
    )
    assert up_report["config"]["revalidate_bitmap_on_minipool_block"] is True
    assert up_report["summary"]["bitmap_minipool_revalidation_count"] == 1
    # Block 0 = initial, Block 1 = cache hit, Block 2 = minipool_parent_trigger,
    # Block 3 = bracket_exit after the 0xe8cd99d0 cross-tick swap moved its active tick.
    assert up_report["summary"]["bitmap_refresh_count"] == 3
    assert up_report["summary"]["bitmap_cached_hit_blocks"] == 1
    assert len(up_node.calls) == len(base_node.calls) + 2
    assert up_node.eth_call_counts == base_node.eth_call_counts + 2

    # Block 0: initial refresh; Block 1 (EOA only): cache hit; Block 2 (minipool): revalidated!
    assert up_report["blocks"][0]["bitmap_refresh_reason"] == "initial"
    assert up_report["blocks"][1]["bitmap_refresh_reason"] is None
    assert up_report["blocks"][1]["bitmap_cached_hit_blocks"] == 1
    assert (
        up_report["blocks"][2]["bitmap_refresh_reason"]
        == BITMAP_REFRESH_REASON_MINIPOOL_PARENT_TRIGGER
    )
    assert up_report["blocks"][2]["bitmap_refresh_count"] == 1
    assert up_report["blocks"][2]["bitmap_cached_hit_blocks"] == 0
    assert up_report["blocks"][2]["bitmap_extra_rpc_calls"] == 2
    b2_cap = up_report["blocks"][2]["direct_quote_capture"]
    assert b2_cap["tick_evidence_id"] == b2_cap["state_evidence_id"] + 2
    assert b2_cap["logs_evidence_id"] == b2_cap["tick_evidence_id"] + 1
    assert up_report["blocks"][3]["bitmap_refresh_reason"] == "bracket_exit"

    # Replay via replay_reth_forward.py passes cleanly with ZERO bitmap_not_revalidated!
    up_out = tmp_path / "revalidated_replay.json"
    rc = replay.main(
        [
            "--shadow",
            str(up_capture),
            "--expected-direct-plan-sha256",
            NATURAL32_MULTITICK_PIN,
            "--out",
            str(up_out),
        ]
    )
    # Exit code 3 because static direct_quote_validation is still unmet (unchanged gate!).
    assert rc == 3
    up_replay = json.loads(up_out.read_bytes())
    digest = up_replay.pop("report_sha256")
    assert digest == sha256_hex(canonical_json(up_replay))
    assert up_replay["requests_used"] == 0
    assert up_replay["execution_eligible"] is False
    assert up_replay["release_permitted"] is False
    assert up_replay["promotion_evaluated"] is False

    # Zero bitmap_not_revalidated on 0xe8cd99d0 parent-predicted levels AND exact 0-wei fill match!
    up_e8_counts = up_replay["parent_predicted_availability"]["by_pool"][UNIV4_E8CD99D0_POOL_ID][
        "level_status_counts"
    ]
    assert up_e8_counts.get("bitmap_not_revalidated", 0) == 0
    assert up_e8_counts.get("quoted", 0) == 3
    assert up_replay["parent_predicted_availability"]["all_pools_quoted_before_child"] == 1
    assert up_replay["parent_predicted_availability"]["timely_share_bps"] == 10_000

    pred_gate = up_replay["parent_predicted_quote_validation"]
    assert pred_gate["matched_quotes"] == 1
    assert pred_gate["median_absolute_error_bps"] == 0
    assert pred_gate["counts_toward_static_direct_5bps_gate"] is False
    assert pred_gate["by_pool"][UNIV4_E8CD99D0_POOL_ID]["matched_quotes"] == 1
    (pred_row,) = pred_gate["comparisons"]
    assert pred_row["status"] == "matched"
    assert pred_row["pool_id"] == UNIV4_E8CD99D0_POOL_ID
    assert pred_row["difference_wei"] == "0"
    assert pred_row["ticks_crossed"] >= 1


def test_minipool_trigger_does_not_override_scheduled_refresh(tmp_path: Path) -> None:
    """When a minipool lands on a block already refreshing (initial/periodic), no double refresh."""
    base_state, _, _ = fwd._multitick_state_and_ticks()
    collateral = 1_234_567_890_123_456
    w0, shares0 = pp._withdrawal_for_target_reth(
        target_reth_wei=pp.WAVE24_EKUBO_FILL_1_WEI,
        exchange_rate_wad=int(base_state["exchange_rate"]),
        parent_collateral_wei=collateral,
        minipool_addr=pp.MINIPOOL_A,
        withdrawal_index=100,
    )
    w2, shares2 = pp._withdrawal_for_target_reth(
        target_reth_wei=pp.THIN_CLIFF_FILL_3_WEI,
        exchange_rate_wad=int(base_state["exchange_rate"]),
        parent_collateral_wei=collateral,
        minipool_addr=pp.MINIPOOL_B,
        withdrawal_index=200,
    )
    # bitmap_refresh_blocks=2 -> block 0 is "initial", block 2 is "periodic".
    capture, _node, report = _capture_bitmap_minipool_session(
        tmp_path / "scheduled_overlap",
        fill_specs=[],
        withdrawals_by_idx={0: w0, 1: [], 2: w2},
        shares_by_idx={0: shares0, 2: shares2},
        num_blocks=3,
        bitmap_refresh_blocks=2,
        revalidate_bitmap_on_minipool_block=True,
        capture_natural_swaps=False,
        collateral_wei=collateral,
    )
    assert report["blocks"][0]["bitmap_refresh_reason"] == "initial"
    assert report["blocks"][0]["bitmap_extra_rpc_calls"] == 2
    assert report["blocks"][1]["bitmap_refresh_reason"] is None
    assert report["blocks"][2]["bitmap_refresh_reason"] == "periodic"
    assert report["blocks"][2]["bitmap_extra_rpc_calls"] == 2
    assert report["summary"]["bitmap_minipool_revalidation_count"] == 0
    assert report["summary"]["bitmap_refresh_count"] == 2

    replayed = replay.replay_forward([capture], NATURAL32_MULTITICK_PIN)
    assert replayed["parent_predicted_availability"]["blocks_with_verified_minipools"] == 2
    assert (
        replayed["parent_predicted_availability"]["by_pool"][UNIV4_E8CD99D0_POOL_ID][
            "level_status_counts"
        ].get("bitmap_not_revalidated", 0)
        == 0
    )


def test_minipool_revalidation_budget_exhaustion_fails_closed(tmp_path: Path) -> None:
    """Budget shortfall right before minipool-triggered Pass 2 stops one-shot without overrun."""
    base_state, _, _ = fwd._multitick_state_and_ticks()
    collateral = 1_234_567_890_123_456
    w1, shares1 = pp._withdrawal_for_target_reth(
        target_reth_wei=pp.THIN_CLIFF_FILL_3_WEI,
        exchange_rate_wad=int(base_state["exchange_rate"]),
        parent_collateral_wei=collateral,
        minipool_addr=pp.MINIPOOL_A,
        withdrawal_index=100,
    )
    # Calls required without natural swaps:
    # chainId (1) + block 0 (header + state + pass2 + pass3 + logs = 5) = 6
    # block 1 enters Pass 1 (min_block_calls = 1 state + 1 logs = 2 -> needs 1+2=3 -> 9 total),
    # then after Pass 1 (8 calls used), remaining = 1 < needed_for_refresh (1+1+1 = 3)!
    _capture, node, report = _capture_bitmap_minipool_session(
        tmp_path / "budget_cap",
        fill_specs=[],
        withdrawals_by_idx={0: [], 1: w1},
        shares_by_idx={1: shares1},
        num_blocks=2,
        bitmap_refresh_blocks=20,
        revalidate_bitmap_on_minipool_block=True,
        capture_natural_swaps=False,
        max_requests=9,
        expected_fault="BudgetRefused",
        collateral_wei=collateral,
    )
    assert report["requests_used"] <= 9
    assert len(node.calls) == report["requests_used"]
    assert report["stop_reason"] == "fault:BudgetRefused"
    assert report["fault"]["stage"].startswith("bitmap_words:")


def test_replay_rejects_tampered_revalidation_config(tmp_path: Path) -> None:
    """Tampering revalidate_bitmap_on_minipool_block in shadow_report.json fails closed."""
    base_state, _, _ = fwd._multitick_state_and_ticks()
    collateral = 1_234_567_890_123_456
    w1, shares1 = pp._withdrawal_for_target_reth(
        target_reth_wei=pp.THIN_CLIFF_FILL_3_WEI,
        exchange_rate_wad=int(base_state["exchange_rate"]),
        parent_collateral_wei=collateral,
        minipool_addr=pp.MINIPOOL_A,
        withdrawal_index=100,
    )
    capture, _node, _report = _capture_bitmap_minipool_session(
        tmp_path / "tamper",
        fill_specs=[],
        withdrawals_by_idx={0: [], 1: w1},
        shares_by_idx={1: shares1},
        num_blocks=2,
        bitmap_refresh_blocks=20,
        revalidate_bitmap_on_minipool_block=True,
        capture_natural_swaps=False,
        collateral_wei=collateral,
    )
    orig_bytes = capture.read_bytes()

    # 1. Stripping flag from config fails closed.
    doc1 = json.loads(orig_bytes)
    del doc1["config"]["revalidate_bitmap_on_minipool_block"]
    capture.write_bytes(canonical_json(build_shadow_report(doc1)))
    with pytest.raises(ValueError):
        replay.replay_forward([capture], NATURAL32_MULTITICK_PIN)

    # 2. Setting non-bool value fails closed.
    doc2 = json.loads(orig_bytes)
    doc2["config"]["revalidate_bitmap_on_minipool_block"] = 1
    capture.write_bytes(canonical_json(build_shadow_report(doc2)))
    with pytest.raises(ValueError, match="minipool bitmap revalidation"):
        replay.replay_forward([capture], NATURAL32_MULTITICK_PIN)

    # 3. Setting flag True with bitmap_refresh_blocks=0 fails closed.
    doc3 = json.loads(orig_bytes)
    doc3["config"]["bitmap_refresh_blocks"] = 0
    capture.write_bytes(canonical_json(build_shadow_report(doc3)))
    with pytest.raises(ValueError, match="minipool bitmap revalidation"):
        replay.replay_forward([capture], NATURAL32_MULTITICK_PIN)

    # Restore original -> replays cleanly.
    capture.write_bytes(orig_bytes)
    ok = replay.replay_forward([capture], NATURAL32_MULTITICK_PIN)
    assert ok["requests_used"] == 0


def test_cli_main_emits_minipool_revalidation_telemetry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI main() prints revalidate_bitmap_on_minipool_block & count only when enabled."""
    base_state, tick_table, _ = fwd._multitick_state_and_ticks()
    collateral = 1_234_567_890_123_456
    base_state["total_collateral"] = collateral
    w1, shares1 = pp._withdrawal_for_target_reth(
        target_reth_wei=pp.THIN_CLIFF_FILL_3_WEI,
        exchange_rate_wad=int(base_state["exchange_rate"]),
        parent_collateral_wei=collateral,
        minipool_addr=pp.MINIPOOL_A,
        withdrawal_index=100,
    )
    heights = [direct.FIRST, direct.FIRST + 1]
    headers = [
        {
            **live._header(heights[0], 10**8),
            "timestamp": hex(direct.T0),
            "transactions": [],
            "withdrawals": [],
        },
        {
            **live._header(heights[1], 10**8),
            "timestamp": hex(direct.T0 + 12),
            "transactions": [],
            "withdrawals": w1,
        },
    ]
    panel = direct._training_panel(tmp_path)

    for label, enable_flag in (("off", False), ("on", True)):
        out = tmp_path / f"cli_{label}"
        clock_state = [direct.T0 * 1000]
        node = pp._ParentMinipoolLiveNode(
            out,
            heads=headers,
            logs_by_block={heights[0]: [], heights[1]: []},
            receipts_by_tx={},
            multicall_over={heights[0]: dict(base_state), heights[1]: dict(base_state)},
            minipool_shares_by_block={heights[1]: shares1},
            tick_liquidity_by_venue=tick_table,
            max_requests=40,
        )

        def _post(
            url: str,
            body: bytes,
            _node: pp._ParentMinipoolLiveNode = node,
            _clock: list[int] = clock_state,
        ) -> tuple[int, bytes]:
            _clock[0] += 100
            return _node(url, body)

        def _clock_now(_clock: list[int] = clock_state) -> int:
            return _clock[0]

        argv = [
            "--panel",
            str(panel),
            "--out-dir",
            str(out),
            "--rpc-url",
            live.RPC_URL,
            "--max-blocks",
            "2",
            "--max-requests",
            "40",
            "--pricing-mode",
            "block",
            "--capture-direct-quotes",
            "--direct-quote-sizes-wei",
            "natural32",
            "--direct-quote-mode",
            "multitick",
            "--direct-quote-max-ticks-per-pool",
            "8",
            "--capture-parent-minipool-quotes",
            "--capture-burn-receipts",
            "--no-split-routing",
            "--no-read-adjacent-ticks",
            "--bitmap-refresh-blocks",
            "20",
            "--min-interval-ms",
            "0",
            "--poll-interval-s",
            "0",
        ]
        if enable_flag:
            argv.append("--revalidate-bitmap-on-minipool-block")
        rc = monitor.main(argv, http_post=_post, clock=_clock_now, sleep=lambda _: None)
        assert rc == 0
        lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
        summary_line = json.loads(lines[-1])
        if enable_flag:
            assert summary_line["revalidate_bitmap_on_minipool_block"] is True
            assert summary_line["bitmap_minipool_revalidation_count"] == 1
        else:
            assert "revalidate_bitmap_on_minipool_block" not in summary_line
            assert "bitmap_minipool_revalidation_count" not in summary_line
