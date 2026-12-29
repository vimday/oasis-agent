"""The live loop, original ledger and offline verifier share one ordered synthetic stream."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode

from oasis_agent.fastpath.burn_competition import RETH_TOKEN
from oasis_agent.fastpath.cl_tick_probe import UNIV4_C1ACF514_POOL_ID, UNIV4_E8CD99D0_POOL_ID
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_RETH_VENUE,
    encode_ekubo_pool_state_word,
)
from oasis_agent.fastpath.reth_direct_multitick import (
    MULTITICK_LADDER_SCHEMA,
    MULTITICK_PLAN_SCHEMA,
    evaluate_frozen_multitick_curve,
    multitick_ladder_plan,
    quote_pool_multitick_exact_out,
)
from oasis_agent.fastpath.reth_quote_ladder import STANDARD_SIZES_WEI, ladder_plan
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.uniswap_v4.liquidity_math import sqrt_price_at_tick
from scripts import reconstruct_reth_burn_executable_quotes as reconstruction
from scripts import replay_reth_forward as replay
from scripts import run_reth_burn_live_shadow as monitor
from scripts.run_opportunity_radar import _ingest_reth_direct_replay
from tests.unit import test_reconstruct_reth_burn_executable_quotes as q
from tests.unit import test_reth_direct_replay as direct
from tests.unit import test_reth_shadow_monitor as live

PIN = ladder_plan(10**17, STANDARD_SIZES_WEI)["plan_sha256"]
MULTITICK_PIN = multitick_ladder_plan(10**17, STANDARD_SIZES_WEI, max_ticks_per_pool=8)[
    "plan_sha256"
]

# Wave 21 mainnet 0xe8cd99d0 active-tick cliff (~0.0025158 rETH single-tick capacity).
_E8_THIN_LIQ = 12_664_809_691_715_895_223
_E8_THIN_TICK = -1_526
_E8_THIN_SQRT = sqrt_price_at_tick(-1_530) + (-((-(2_515_809_146_609_446 << 96)) // _E8_THIN_LIQ))


def _capture(root: Path, defect: str = "", *, first: int = 0, last: int = 4) -> Path:
    root.mkdir(exist_ok=True)
    panel, original = direct._fixtures(root / "source", defect=defect)
    out = root / "forward"

    def results(path: Path, method: str) -> list[Any]:
        files = sorted((path.parent / "rpc").glob(f"*-{method}.response"))
        return [json.loads(p.read_bytes())["result"] for p in files]

    headers = iter(results(original, "eth_getBlockByNumber")[first:last])
    states = iter(results(original, "eth_call")[first:last])
    logs = iter(results(original, "eth_getLogs")[first:last])
    receipts = {r["transactionHash"]: r for r in results(panel, "eth_getTransactionReceipt")}
    second = direct.T0 + 12 * first

    def transport(url: str, raw: bytes) -> tuple[int, bytes]:
        nonlocal second
        assert url == live.RPC_URL
        call = json.loads(raw)
        method, params = call["method"], call["params"]
        if method == "eth_getBlockByNumber":
            result = next(headers)
            second = int(result["timestamp"], 16) + 1
        elif method == "eth_call":
            result = next(states)
        elif method == "eth_getLogs":
            assert "blockHash" in params[0] and "fromBlock" not in params[0]
            result = next(logs)
        elif method == "eth_getTransactionReceipt":
            result = receipts[params[0]]
        else:
            assert method == "eth_chainId"
            result = "0x1"
        return 200, canonical_json({"jsonrpc": "2.0", "id": call["id"], "result": result})

    result = monitor.run_live_shadow(
        direct._training_panel(root),
        out,
        max_blocks=last - first,
        rpc_url=live.RPC_URL,
        http_post=transport,
        clock=lambda: second * 1000,
        now=lambda: datetime.fromtimestamp(second, UTC),
        capture_direct_quotes=True,
        direct_quote_sizes_wei=STANDARD_SIZES_WEI,
        probe_size_reth_wei=10**17,
        capture_burn_receipts=True,
        pricing_mode="block",
        enable_split_routing=False,
        read_adjacent_ticks=False,
        min_interval_ms=0,
        poll_interval_s=0,
    )
    assert result["fault"] is None
    return out / monitor.REPORT_NAME


def test_forward_replay_from_original_receipts(tmp_path: Path) -> None:
    capture = _capture(tmp_path)
    output = tmp_path / "forward.json"
    assert (
        replay.main(
            ["--shadow", str(capture), "--expected-direct-plan-sha256", PIN, "--out", str(output)]
        )
        == 0
    )
    report = json.loads(output.read_bytes())
    digest = report.pop("report_sha256")
    assert digest == sha256_hex(canonical_json(report))
    radar = _ingest_reth_direct_replay(output)
    assert radar["paired_share_of_known_direct_bps"] == 10000
    assert radar["pooled_median_abs_error_bps"] == 0
    assert radar["status"] == "within_threshold" and not radar["fixed_size_blockers"]
    assert report["requests_used"] == 0
    assert report["capture_requests"] == 16
    assert not report["execution_eligible"] and not report["release_permitted"]
    assert report["direct_quote_validation"]["status"] == "within_threshold"
    assert report["direct_quote_validation"]["matched_quotes"] == 3
    assert report["windows"][0]["receipt_count"] == 3
    assert [
        row["receipt_evidence_id"] for row in report["direct_quote_validation"]["comparisons"]
    ] == [8, 12, 16]
    assert (
        replay.main(
            ["--shadow", str(capture), "--expected-direct-plan-sha256", PIN, "--out", str(output)]
        )
        == 2
    )
    assert json.loads(output.read_bytes())["report_sha256"] == digest


def test_window_boundary_uses_only_the_verified_parent(tmp_path: Path) -> None:
    left = _capture(tmp_path / "left", last=2)
    right = _capture(tmp_path / "right", first=2)
    report = replay.replay_forward([left, right], PIN)
    assert report["direct_quote_validation"]["matched_quotes"] == 3
    assert report["direct_quote_validation"]["status"] == "within_threshold"
    boundary = report["direct_quote_validation"]["comparisons"][1]
    assert boundary["quote_shadow_report_sha256"] == report["windows"][0]["shadow_report_sha256"]
    assert boundary["shadow_report_sha256"] == report["windows"][1]["shadow_report_sha256"]
    assert boundary["state_evidence_id"] == 6 and boundary["receipt_evidence_id"] == 5
    assert (
        boundary["state"]["response_sha256"]
        == json.loads(left.read_bytes())["evidence"][5]["response_sha256"]
    )
    assert report["unobserved_blocks_between_windows"] == 0
    assert (
        replay.replay_forward([right], PIN)["direct_quote_validation"]["comparisons"][0]["status"]
        == "missing_parent_capture"
    )
    with pytest.raises(ValueError):
        replay.replay_forward([right, left], PIN)
    with pytest.raises(ValueError):
        replay.replay_forward([left, left], PIN)
    gap = _capture(tmp_path / "gap", first=3)
    report = replay.replay_forward([left, gap], PIN)
    assert report["unobserved_blocks_between_windows"] == 1
    assert (
        report["direct_quote_validation"]["comparisons"][-1]["status"] == "missing_parent_capture"
    )
    assert report["direct_quote_validation"]["within_threshold"] is None


@pytest.mark.parametrize("defect", ["no_burn", "miss", "resized", "missing_transfer"])
def test_unmet_threshold_is_visible_and_nonzero(tmp_path: Path, defect: str) -> None:
    capture = _capture(tmp_path, defect, last=1 if defect == "no_burn" else 4)
    out = tmp_path / "unmet.json"
    assert (
        replay.main(
            ["--shadow", str(capture), "--expected-direct-plan-sha256", PIN, "--out", str(out)]
        )
        == 3
    )
    result = json.loads(out.read_bytes())
    gate = result["direct_quote_validation"]
    radar = _ingest_reth_direct_replay(out)
    assert radar["status"] == gate["status"]
    assert radar["pooled_median_abs_error_bps"] == gate["median_absolute_error_bps"]
    assert gate["status"] == ("outside_threshold" if defect == "miss" else "insufficient_evidence")
    if defect == "no_burn":
        assert gate["median_exact_bps"] is gate["within_threshold"] is None
        assert gate["missing_pool_samples"] == 3
        assert result["windows"][0]["availability"]["minimum_lead_ms"] is None
    elif defect == "resized":
        assert gate["comparison_counts"] == {"matched": 2, "curve_paired": 1}
        assert gate["combined_diagnostic"]["matched_quotes"] == 3
    elif defect == "missing_transfer":
        assert gate["blockers"] == {"unverified_reth_flow": 1}
    else:
        assert gate["pooled_within_threshold"] is True
        assert gate["within_threshold"] is False


@pytest.mark.parametrize(
    "defect",
    [
        "unexpected_file",
        "missing_ledger",
        "corrupt_ledger",
        "receipt_bytes",
        "receipt_hash",
        "receipt_order",
        "burn_label",
        "burn_count",
        "authority",
        "missing_flag",
        "wrong_plan",
        "misdated",
        "truncated",
    ],
)
def test_replay_rejects_incomplete_or_resealed_evidence(tmp_path: Path, defect: str) -> None:
    capture = _capture(tmp_path)
    root = capture.parent
    report = json.loads(capture.read_bytes())
    entry = report["evidence"][7]
    ledger = root / monitor.LEDGER_NAME
    pin = PIN
    if defect == "unexpected_file":
        (root / "rpc" / "999-eth_getTransactionReceipt.response").write_bytes(b"{}")
    elif defect == "missing_ledger":
        ledger.unlink()
    elif defect == "corrupt_ledger":
        ledger.write_bytes(b"not a sqlite file")
    elif defect == "receipt_bytes":
        (root / entry["response_path"]).write_bytes(b"{}")
    elif defect == "receipt_hash":
        path = root / entry["response_path"]
        data = json.loads(path.read_bytes())
        data["result"]["logs"][0]["transactionIndex"] = "0x1"
        path.write_bytes(canonical_json(data))
        entry["response_sha256"] = sha256_hex(path.read_bytes())
    elif defect == "receipt_order":
        entry["method"] = "eth_getBlockByNumber"
    elif defect == "burn_label":
        report["blocks"][1]["burn_comparisons"][0]["reth_wei"] = "100"
    elif defect == "burn_count":
        report["summary"]["burns_observed"] = 2
    elif defect == "authority":
        report["blocks"][0]["execution_eligible"] = True
    elif defect == "missing_flag":
        del report["config"]["capture_burn_receipts"]
    elif defect == "wrong_plan":
        pin = "1" * 64
    elif defect == "misdated":
        report["blocks"][0]["direct_quote_capture"]["quoted_at_ms"] += 1
        path = root / monitor.DIRECT_QUOTES_DIR / "003.json"
        data = json.loads(path.read_bytes())
        data["capture"]["quoted_at_ms"] += 1
        path.write_bytes(canonical_json(data))
    else:
        report["stop_reason"] = "budget_exhausted"
    capture.write_bytes(canonical_json(build_shadow_report(report)))
    out = root / "result.json"
    assert (
        replay.main(
            ["--shadow", str(capture), "--expected-direct-plan-sha256", pin, "--out", str(out)]
        )
        == 2
    )
    assert not out.exists()


def _multitick_state_and_ticks() -> tuple[
    dict[str, Any],
    dict[str, dict[int, tuple[int, int]]],
    dict[str, list[dict[str, Any]]],
]:
    """Thin-tick 0xe8cd99d0 (~0.0025 rETH cliff) + deep adjacent/bitmap ticks on all 3 pools."""
    base = live._block_26694373_multicall_kwargs()
    base.update(v4_2_liq=_E8_THIN_LIQ, v4_2_tick=_E8_THIN_TICK, v4_2_sqrt=_E8_THIN_SQRT)

    e8_l0 = _E8_THIN_LIQ
    e8_l1 = 260_000_000_000_000_000_000
    e8_l2 = 1_400_000_000_000_000_000_000
    e8_l3 = 2_400_000_000_000_000_000_000
    c1_l0 = int(base["v4_liq"])
    c1_l1 = 1_500_000_000_000_000_000_000
    ek_l0 = int(base["ekubo_liq"])
    ek_l1 = ek_l0 + 1_200_000_000_000_000_000_000
    ek_l2 = 2_500_000_000_000_000_000_000

    tick_table: dict[str, dict[int, tuple[int, int]]] = {
        "univ3_100": {},
        "univ3_500": {},
        "univ4_eth_reth_e8cd99d0": {
            -1_530: (abs(e8_l0 - e8_l1), e8_l0 - e8_l1),
            -1_540: (abs(e8_l1 - e8_l2), e8_l1 - e8_l2),
            -1_560: (abs(e8_l2 - e8_l3), e8_l2 - e8_l3),
            -1_600: (e8_l3, e8_l3),
        },
        "univ4_eth_reth_c1acf514": {
            -1_435: (c1_l0, c1_l0),
            -1_640: (c1_l1, -c1_l1),
            -1_845: (c1_l1, c1_l1),
        },
        EKUBO_ETH_RETH_VENUE: {
            -154_000: (abs(ek_l0 - ek_l1), ek_l0 - ek_l1),
            # -155_000 omitted (uninitialized contiguous slot -> gross=0, net=0)
            -156_000: (abs(ek_l1 - ek_l2), ek_l1 - ek_l2),
            -157_000: (ek_l2, ek_l2),
        },
    }
    ticks_by_pool: dict[str, list[dict[str, Any]]] = {
        UNIV4_E8CD99D0_POOL_ID: [
            {"tick": -1_530, "liquidity_net": e8_l0 - e8_l1, "initialized": True},
            {"tick": -1_540, "liquidity_net": e8_l1 - e8_l2, "initialized": True},
            {"tick": -1_560, "liquidity_net": e8_l2 - e8_l3, "initialized": True},
            {"tick": -1_600, "liquidity_net": e8_l3, "initialized": True},
        ],
        UNIV4_C1ACF514_POOL_ID: [
            {"tick": -1_435, "liquidity_net": c1_l0, "initialized": True},
            {"tick": -1_640, "liquidity_net": -c1_l1, "initialized": True},
            {"tick": -1_845, "liquidity_net": c1_l1, "initialized": True},
        ],
        EKUBO_ETH_RETH_POOL_ID: [
            {"tick": -154_000, "liquidity_net": ek_l0 - ek_l1, "initialized": True},
            {"tick": -155_000, "liquidity_net": 0, "initialized": False},
            {"tick": -156_000, "liquidity_net": ek_l1 - ek_l2, "initialized": True},
            {"tick": -157_000, "liquidity_net": ek_l2, "initialized": True},
        ],
    }
    return base, tick_table, ticks_by_pool


def _capture_multitick(
    root: Path,
    *,
    discovery: str = "adjacent",
    e8_amount_wei: int = 5 * 10**16,
    natural: Literal["swaps", "overlap"] | None = None,
    sizes: tuple[int, ...] = STANDARD_SIZES_WEI,
    refresh_blocks: int = 2,
    expected_fault: str | None = None,
    slot_poll_offset_ms: int | None = None,
    first: int = 0,
    last: int = 4,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    out = root / "forward_multitick"
    base_state, tick_table, ticks_by_pool = _multitick_state_and_ticks()

    # Decode canonical pools once to compute exact 0-wei realized swap costs across ticks.
    decoded_state = monitor.parse_multicall_state(
        direct.FIRST, live._build_multicall_returns(direct.FIRST, **base_state)
    )
    pools_by_id = {p["pool_id"]: p for p in decoded_state["pools"] if p.get("pool_id") is not None}

    fill_specs = (
        (EKUBO_ETH_RETH_POOL_ID, q.BOT_EKUBO, 10**18),  # Crosses Ekubo active tick -154000
        (UNIV4_C1ACF514_POOL_ID, q.BOT_V4, 10**17),
        (UNIV4_E8CD99D0_POOL_ID, q.TRACKED, e8_amount_wei),  # Unlocks 0xe8cd99d0 0.0025 cliff
    )
    heights = list(range(direct.FIRST, direct.FIRST + 4))
    headers = [
        {
            **live._header(h, 10**8),
            "timestamp": hex(direct.T0 + 12 * (h - direct.FIRST)),
            "transactions": [],
        }
        for h in heights
    ]
    log_sets: dict[int, list[dict[str, Any]]] = {}
    receipts_by_tx: dict[str, dict[str, Any]] = {}
    exchange_rate = int(base_state["exchange_rate"])
    states = {height: dict(base_state) for height in heights}

    for idx, (pid, burner, amount) in enumerate(fill_specs):
        height = heights[idx + 1]
        tx_num = 200 + idx
        tx_hash = q._tx(tx_num)
        headers[idx + 1]["transactions"] = [tx_hash]
        mt_quote = quote_pool_multitick_exact_out(
            pools_by_id[pid], ticks_by_pool[pid], amount, max_ticks=8
        )
        assert mt_quote["status"] == "quoted"
        paid = int(mt_quote["eth_in_wei"])
        redeemed = (amount * exchange_rate) // 10**18
        # A natural scan must agree with each swap and every later closing state.
        # Each fixture pool trades exactly once, in the decreasing price direction.
        key = {
            EKUBO_ETH_RETH_POOL_ID: "ekubo",
            UNIV4_C1ACF514_POOL_ID: "v4",
            UNIV4_E8CD99D0_POOL_ID: "v4_2",
        }[pid]
        if natural is not None:
            closing_tick = mt_quote["final_tick"]
            price = mt_quote["final_sqrt_price"]
            liquidity = base_state[key + "_liq"] - sum(
                t["liquidity_net"] for t in ticks_by_pool[pid] if t["tick"] > closing_tick
            )
            for later in heights[idx + 1 :]:
                states[later][key + "_tick"] = closing_tick
                states[later][key + "_liq"] = liquidity
                if pid == EKUBO_ETH_RETH_POOL_ID:
                    states[later]["ekubo_sqrt_raw"] = (1 << 94) | (price >> 34)
                else:
                    states[later][key + "_sqrt"] = price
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
        burn_event = q._burn_log(burner, amount, redeemed, log_index=4)
        burn_event["data"] = burn_event["data"][:-64] + f"{direct.T0 + (idx + 1) * 12:064x}"
        logs = [
            swap,
            q._transfer_log(RETH_TOKEN, pool_addr, burner, amount, 2),
            q._transfer_log(RETH_TOKEN, burner, direct.ZERO, amount, 3),
            burn_event,
        ]
        receipt = q._raw_receipt(height, tx_num, burner, 200_000, 10**8, logs)
        for item in [receipt, *receipt["logs"]]:
            item["blockHash"] = headers[idx + 1]["hash"]
        if natural == "swaps":
            receipt["logs"] = receipt["logs"][:2]
        else:
            log_sets[height] = [receipt["logs"][-1]]
        receipts_by_tx[tx_hash] = receipt

    window_headers = headers[first:last]
    window_heights = heights[first:last]
    clock_ms = (direct.T0 + 12 * first) * 1000
    max_requests = 40
    node = live.FakeLiveNode(
        out,
        heads=window_headers,
        logs_by_block={h: log_sets.get(h, []) for h in window_heights},
        receipts_by_tx=receipts_by_tx,
        multicall_over={h: states[h] for h in window_heights},
        tick_liquidity_by_venue=tick_table,
        max_requests=max_requests,
    )
    if natural is not None:
        for receipt in receipts_by_tx.values():
            node.natural_logs[int(receipt["blockNumber"], 16)] = [receipt["logs"][0]]

    def timed_transport(url: str, body: bytes) -> tuple[int, bytes]:
        nonlocal clock_ms
        status, payload = node(url, body)
        req = json.loads(body)
        if status == 200 and req["method"] == "eth_getBlockByNumber":
            head_ts = int(json.loads(payload)["result"]["timestamp"], 16)
            # A successful duplicate poll must not rewind the synthetic reservation clock.
            clock_ms = max(clock_ms, head_ts * 1000) + 100
        else:
            clock_ms += 100
        return status, payload

    def now() -> datetime:
        return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=clock_ms)

    def advance(seconds: float) -> None:
        nonlocal clock_ms
        clock_ms += round(seconds * 1000)

    use_bitmap = discovery == "bitmap"
    result = monitor.run_live_shadow(
        direct._training_panel(root),
        out,
        max_blocks=last - first,
        max_requests=max_requests,
        rpc_url=live.RPC_URL,
        http_post=timed_transport,
        clock=lambda: clock_ms,
        now=now,
        capture_direct_quotes=True,
        direct_quote_sizes_wei=sizes,
        direct_quote_mode="multitick",
        direct_quote_max_ticks_per_pool=8,
        probe_size_reth_wei=10**17,
        capture_burn_receipts=True,
        capture_natural_swaps=natural is not None,
        pricing_mode="block",
        enable_split_routing=False,
        read_adjacent_ticks=not use_bitmap,
        adjacent_tick_steps=8,
        bitmap_refresh_blocks=refresh_blocks if use_bitmap else 0,
        bitmap_words_per_venue=2,
        bitmap_max_ticks_per_venue=8,
        bitmap_ekubo_steps=8,
        min_interval_ms=0,
        poll_interval_s=2 if slot_poll_offset_ms is not None else 0,
        slot_poll_offset_ms=slot_poll_offset_ms,
        sleep=advance,
        emit_line=lambda _: None,
    )
    if expected_fault is not None:
        assert result["fault"]["error_type"] == expected_fault
        return out / monitor.REPORT_NAME
    assert result["fault"] is None
    assert result["stop_reason"] == "max_blocks_reached"
    return out / monitor.REPORT_NAME


@pytest.mark.parametrize("discovery", ["adjacent", "bitmap"])
def test_multitick_forward_replay_unlocks_e8_thin_tick_cliff(
    tmp_path: Path, discovery: str
) -> None:
    capture = _capture_multitick(tmp_path, discovery=discovery, e8_amount_wei=5 * 10**16)
    shadow_doc = json.loads(capture.read_bytes())
    assert shadow_doc["config"]["direct_quote_mode"] == "multitick"
    assert shadow_doc["config"]["direct_quote_max_ticks_per_pool"] == 8
    assert shadow_doc["config"]["direct_quote_plan"]["schema"] == MULTITICK_PLAN_SCHEMA

    # Verify 0xe8cd99d0 single-tick probe at 0.1 rETH failed while multitick ladder succeeded.
    first_capture = shadow_doc["blocks"][0]["direct_quote_capture"]
    assert first_capture["direct_quote_mode"] == "multitick"
    assert first_capture["ladder"]["schema"] == MULTITICK_LADDER_SCHEMA
    e8_single = next(
        q_row for q_row in first_capture["quotes"] if q_row["pool_id"] == UNIV4_E8CD99D0_POOL_ID
    )
    assert e8_single["status"] == "active_tick_boundary"
    if discovery == "bitmap":
        # Block 0 refreshes bitmap (Pass 1=3, Pass 2=4, Pass 3=5); Block 1 is a cache hit (8==8).
        assert first_capture["state_evidence_id"] == 3
        assert first_capture["tick_evidence_id"] == 5
        assert first_capture["logs_evidence_id"] == 6
        second_capture = shadow_doc["blocks"][1]["direct_quote_capture"]
        assert second_capture["state_evidence_id"] == second_capture["tick_evidence_id"] == 8
        assert second_capture["logs_evidence_id"] == 9
    else:
        assert first_capture["state_evidence_id"] == first_capture["tick_evidence_id"] == 3
        assert first_capture["logs_evidence_id"] == 4

    output = tmp_path / "forward_multitick.json"
    rc = replay.main(
        [
            "--shadow",
            str(capture),
            "--expected-direct-plan-sha256",
            MULTITICK_PIN,
            "--out",
            str(output),
        ]
    )
    assert rc == 0
    report = json.loads(output.read_bytes())
    digest = report.pop("report_sha256")
    assert digest == sha256_hex(canonical_json(report))
    assert report["requests_used"] == 0
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False

    dqv = report["direct_quote_validation"]
    assert dqv["scope"] == "preissued_ladder_exact_output_multitick"
    assert dqv["status"] == "within_threshold"
    assert dqv["within_threshold"] is True
    assert dqv["matched_quotes"] == 3
    assert dqv["median_absolute_error_bps"] == 0
    assert dqv["median_exact_bps"] == {"numerator": "0", "denominator": "1"}
    assert dqv["execution_eligible"] is False
    assert dqv["release_permitted"] is False
    assert dqv["promotion_evaluated"] is False

    e8_row = next(r for r in dqv["comparisons"] if r["pool_id"] == UNIV4_E8CD99D0_POOL_ID)
    assert e8_row["status"] == "matched"
    assert e8_row["quote_kind"] == "preissued"
    assert e8_row["counts_toward_threshold"] is True
    assert e8_row["reth_out_wei"] == str(5 * 10**16)
    assert e8_row["difference_wei"] == "0"
    assert e8_row["ticks_crossed"] >= 1

    ek_row = next(r for r in dqv["comparisons"] if r["pool_id"] == EKUBO_ETH_RETH_POOL_ID)
    assert ek_row["status"] == "matched"
    assert ek_row["counts_toward_threshold"] is True
    assert ek_row["difference_wei"] == "0"
    assert ek_row["ticks_crossed"] >= 1

    radar = _ingest_reth_direct_replay(output)
    assert radar["status"] == "within_threshold"
    assert radar["paired_share_of_known_direct_bps"] == 10000
    assert radar["pooled_median_abs_error_bps"] == 0
    assert not radar["fixed_size_blockers"]


@pytest.mark.parametrize("discovery", ["adjacent", "bitmap"])
def test_multitick_intermediate_size_is_curve_paired_and_excluded_from_5bps_gate(
    tmp_path: Path, discovery: str
) -> None:
    intermediate = 3 * 10**16  # 0.03 rETH: strictly between 0.02 and 0.05 rETH rungs!
    capture = _capture_multitick(tmp_path, discovery=discovery, e8_amount_wei=intermediate)
    out = tmp_path / "curve_only.json"
    rc = replay.main(
        [
            "--shadow",
            str(capture),
            "--expected-direct-plan-sha256",
            MULTITICK_PIN,
            "--out",
            str(out),
        ]
    )
    assert rc == 3
    report = json.loads(out.read_bytes())
    dqv = report["direct_quote_validation"]
    assert dqv["scope"] == "preissued_ladder_exact_output_multitick"
    assert dqv["status"] == "insufficient_evidence"
    assert dqv["within_threshold"] is None
    assert dqv["matched_quotes"] == 2
    assert dqv["comparison_counts"] == {"curve_paired": 1, "matched": 2}
    assert dqv["blockers"] == {"curve_paired": 1}
    assert dqv["combined_diagnostic"]["matched_quotes"] == 3
    assert dqv["combined_diagnostic"]["counts_toward_threshold"] is False
    assert dqv["execution_eligible"] is False
    assert dqv["release_permitted"] is False
    assert dqv["promotion_evaluated"] is False

    e8_row = next(r for r in dqv["comparisons"] if r["pool_id"] == UNIV4_E8CD99D0_POOL_ID)
    assert e8_row["status"] == "curve_paired"
    assert e8_row["quote_kind"] == "frozen_curve"
    assert e8_row["counts_toward_threshold"] is False
    assert e8_row["predeclared_reth_out_wei"] is None
    assert e8_row["lower_reth_wei"] == str(2 * 10**16)
    assert e8_row["upper_reth_wei"] == str(5 * 10**16)
    assert e8_row["upper_kind"] == "level"
    assert e8_row["difference_wei"] == "0"

    # Cross-check directly against evaluate_frozen_multitick_curve on the captured frozen curve.
    shadow_doc = json.loads(capture.read_bytes())
    parent_curve = shadow_doc["blocks"][2]["direct_quote_capture"]["ladder"]["curves"][
        UNIV4_E8CD99D0_POOL_ID
    ]
    assert int(e8_row["quoted_eth_in_wei"]) == evaluate_frozen_multitick_curve(
        UNIV4_E8CD99D0_POOL_ID, parent_curve, intermediate
    )


@pytest.mark.parametrize(
    ("discovery", "defect"),
    [
        ("adjacent", "tampered_raw_tick_rpc"),
        ("bitmap", "tampered_raw_tick_rpc"),
        ("adjacent", "tampered_ladder_sha256"),
        ("adjacent", "tampered_ticks_projection"),
        ("adjacent", "wrong_plan_pin_single_tick"),
        ("bitmap", "misdated_before_tick_fetch"),
        ("adjacent", "missing_multitick_mode"),
    ],
)
def test_multitick_replay_fails_closed_on_tampered_ticks_ladder_or_clock(
    tmp_path: Path, discovery: str, defect: str
) -> None:
    capture = _capture_multitick(tmp_path, discovery=discovery, e8_amount_wei=5 * 10**16)
    root = capture.parent
    report = json.loads(capture.read_bytes())
    pin = MULTITICK_PIN

    if defect == "tampered_raw_tick_rpc":
        # Flip the raw tick eth_call response bytes and reseal response_sha256 & report_sha256.
        tick_id = report["blocks"][0]["direct_quote_capture"]["tick_evidence_id"]
        entry = report["evidence"][tick_id - 1]
        resp_path = root / entry["response_path"]
        resp_obj = json.loads(resp_path.read_bytes())
        raw_bytes = bytes.fromhex(resp_obj["result"][2:])
        (items,) = abi_decode(["(bool,bytes)[]"], raw_bytes)
        mutated = list(items)
        # Flip the last subcall (Ekubo multi-sload or UniV4 tick) to zeroed/failed return.
        mutated[-1] = (False, b"")
        resp_obj["result"] = "0x" + abi_encode(["(bool,bytes)[]"], [mutated]).hex()
        resp_path.write_bytes(canonical_json(resp_obj))
        entry["response_sha256"] = sha256_hex(resp_path.read_bytes())
    elif defect == "tampered_ladder_sha256":
        dc = report["blocks"][0]["direct_quote_capture"]
        dc["ladder"]["ladder_sha256"] = "0" * 64
        side = root / monitor.DIRECT_QUOTES_DIR / f"{dc['tick_evidence_id']:03d}.json"
        frame_doc = json.loads(side.read_bytes())
        frame_doc["capture"]["ladder"]["ladder_sha256"] = "0" * 64
        side.write_bytes(canonical_json(frame_doc))
    elif defect == "tampered_ticks_projection":
        dc = report["blocks"][0]["direct_quote_capture"]
        dc["initialized_ticks_by_pool"][UNIV4_E8CD99D0_POOL_ID] = []
        side = root / monitor.DIRECT_QUOTES_DIR / f"{dc['tick_evidence_id']:03d}.json"
        frame_doc = json.loads(side.read_bytes())
        frame_doc["capture"]["initialized_ticks_by_pool"][UNIV4_E8CD99D0_POOL_ID] = []
        side.write_bytes(canonical_json(frame_doc))
    elif defect == "wrong_plan_pin_single_tick":
        pin = PIN
    elif defect == "misdated_before_tick_fetch":
        # Set quoted_at_ms between Pass 1 (state_id=3) and Pass 3 (tick_id=5): MUST fail closed!
        dc = report["blocks"][0]["direct_quote_capture"]
        dc["quoted_at_ms"] -= 250
        side = root / monitor.DIRECT_QUOTES_DIR / f"{dc['tick_evidence_id']:03d}.json"
        frame_doc = json.loads(side.read_bytes())
        frame_doc["capture"]["quoted_at_ms"] = dc["quoted_at_ms"]
        side.write_bytes(canonical_json(frame_doc))
    elif defect == "missing_multitick_mode":
        del report["config"]["direct_quote_mode"]

    capture.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError):
        replay.replay_forward([capture], pin)


@pytest.mark.parametrize("discovery", ["adjacent", "bitmap"])
def test_multitick_cross_window_replay_preserves_parent_quote_integrity(
    tmp_path: Path, discovery: str
) -> None:
    left = _capture_multitick(tmp_path / "left", discovery=discovery, first=0, last=2)
    right = _capture_multitick(tmp_path / "right", discovery=discovery, first=2, last=4)
    result = replay.replay_forward([left, right], MULTITICK_PIN)
    dqv = result["direct_quote_validation"]
    assert dqv["scope"] == "preissued_ladder_exact_output_multitick"
    assert dqv["status"] == "within_threshold"
    assert dqv["within_threshold"] is True
    assert dqv["matched_quotes"] == 3
    assert dqv["median_absolute_error_bps"] == 0
    assert result["unobserved_blocks_between_windows"] == 0


def test_multitick_depth_limit_is_curve_paired_and_beyond_boundary_is_unpriced(
    tmp_path: Path,
) -> None:
    """Fills at exact multi_tick_depth_limit pair on curve; +1 wei past boundary is unpriced."""
    # Probe the captured multi-tick depth limit for 0xe8cd99d0 first.
    probe_capture = _capture_multitick(tmp_path / "probe", discovery="adjacent")
    probe_doc = json.loads(probe_capture.read_bytes())
    e8_curve = probe_doc["blocks"][2]["direct_quote_capture"]["ladder"]["curves"][
        UNIV4_E8CD99D0_POOL_ID
    ]
    limit_wei = int(e8_curve["multi_tick_depth_limit"]["reth_out_wei"])

    # Exact depth-limit fill -> curve_paired ('depth_limit'), excluded from the 5 bps gate.
    at_limit = _capture_multitick(
        tmp_path / "at_limit", discovery="adjacent", e8_amount_wei=limit_wei
    )
    res_limit = replay.replay_forward([at_limit], MULTITICK_PIN)
    dqv_limit = res_limit["direct_quote_validation"]
    assert dqv_limit["status"] == "insufficient_evidence"
    assert dqv_limit["within_threshold"] is None
    e8_limit = next(r for r in dqv_limit["comparisons"] if r["pool_id"] == UNIV4_E8CD99D0_POOL_ID)
    assert e8_limit["status"] == "curve_paired"
    assert e8_limit["counts_toward_threshold"] is False
    assert e8_limit["upper_kind"] == "depth_limit"
    assert e8_limit["upper_reth_wei"] == str(limit_wei)
    assert e8_limit["difference_wei"] == "0"
    assert dqv_limit["coverage"]["depth_limit_pairs"] == 1

    # Exceeding verified ticks (10 rETH > limit_wei on 0xe8cd99d0) MUST refuse as unpriced!
    # Build a synthetic fill at limit_wei + 1 with arbitrary paid ETH; replay must mark unpriced.
    over_wei = limit_wei + 1
    out_over = tmp_path / "over_limit"
    base_state, tick_table, _ = _multitick_state_and_ticks()
    heights = list(range(direct.FIRST, direct.FIRST + 2))
    headers = [
        {
            **live._header(h, 10**8),
            "timestamp": hex(direct.T0 + 12 * (h - direct.FIRST)),
            "transactions": [],
        }
        for h in heights
    ]
    tx_hash = q._tx(301)
    headers[1]["transactions"] = [tx_hash]
    paid_over = (over_wei * 12) // 10
    redeemed_over = (over_wei * int(base_state["exchange_rate"])) // 10**18
    swap = q._univ4_log(
        UNIV4_E8CD99D0_POOL_ID,
        q.TRACKED,
        -paid_over,
        over_wei,
        log_index=1,
        sqrt_price=base_state["v4_2_sqrt"],
        tick=base_state["v4_2_tick"],
        fee_pips=base_state["v4_2_lp_fee"],
        liquidity=base_state["v4_2_liq"],
    )
    burn_event = q._burn_log(q.TRACKED, over_wei, redeemed_over, log_index=4)
    burn_event["data"] = burn_event["data"][:-64] + f"{direct.T0 + 12:064x}"
    logs = [
        swap,
        q._transfer_log(RETH_TOKEN, reconstruction.UNIV4_POOL_MANAGER, q.TRACKED, over_wei, 2),
        q._transfer_log(RETH_TOKEN, q.TRACKED, direct.ZERO, over_wei, 3),
        burn_event,
    ]
    receipt = q._raw_receipt(heights[1], 301, q.TRACKED, 200_000, 10**8, logs)
    for item in [receipt, *receipt["logs"]]:
        item["blockHash"] = headers[1]["hash"]
    clock_ms = direct.T0 * 1000
    node = live.FakeLiveNode(
        out_over,
        heads=headers,
        logs_by_block={heights[0]: [], heights[1]: [receipt["logs"][-1]]},
        receipts_by_tx={tx_hash: receipt},
        multicall_over={h: dict(base_state) for h in heights},
        tick_liquidity_by_venue=tick_table,
        max_requests=20,
    )

    def transport(url: str, body: bytes) -> tuple[int, bytes]:
        nonlocal clock_ms
        st, payload = node(url, body)
        req = json.loads(body)
        if req["method"] == "eth_getBlockByNumber":
            clock_ms = int(json.loads(payload)["result"]["timestamp"], 16) * 1000 + 100
        else:
            clock_ms += 100
        return st, payload

    report = monitor.run_live_shadow(
        direct._training_panel(tmp_path),
        out_over,
        max_blocks=2,
        max_requests=20,
        rpc_url=live.RPC_URL,
        http_post=transport,
        clock=lambda: clock_ms,
        now=lambda: datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=clock_ms),
        capture_direct_quotes=True,
        direct_quote_sizes_wei=STANDARD_SIZES_WEI,
        direct_quote_mode="multitick",
        direct_quote_max_ticks_per_pool=8,
        probe_size_reth_wei=10**17,
        capture_burn_receipts=True,
        pricing_mode="block",
        enable_split_routing=False,
        read_adjacent_ticks=True,
        adjacent_tick_steps=8,
        min_interval_ms=0,
        poll_interval_s=0,
        emit_line=lambda _: None,
    )
    assert report["fault"] is None
    res_over = replay.replay_forward([out_over / monitor.REPORT_NAME], MULTITICK_PIN)
    dqv_over = res_over["direct_quote_validation"]
    assert dqv_over["status"] == "insufficient_evidence"
    assert dqv_over["comparisons"][0]["status"] == "unpriced"
    assert dqv_over["comparisons"][0]["depth_status"] == "multi_tick_boundary"
    assert dqv_over["comparisons"][0]["counts_toward_threshold"] is False
    assert dqv_over["coverage"]["depth_refusals"] == {"multi_tick_boundary": 1}
