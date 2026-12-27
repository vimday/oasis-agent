"""End-to-end tests for preissued, block-hash-pinned rETH quotes and raw receipt pairing."""

import json
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.fastpath.burn_competition import RETH_TOKEN, compute_panel_sha256
from oasis_agent.fastpath.ekubo_math import (
    EKUBO_CORE,
    EKUBO_ETH_RETH_POOL_ID,
    encode_ekubo_pool_state_word,
)
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import reconstruct_reth_burn_executable_quotes as reconstruction
from scripts import run_reth_burn_live_shadow as monitor
from scripts.replay_reth_direct_quotes import summarize_errors
from tests.unit import test_reconstruct_reth_burn_executable_quotes as q
from tests.unit import test_reth_shadow_monitor as live


def test_direct_replay_is_strictly_offline(tmp_path: Path) -> None:
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="offline-receipts-only"):
        reconstruction.reconstruct(
            tmp_path / "missing.json",
            out,
            direct_quote_shadow=tmp_path / "shadow.json",
        )
    assert not out.exists()


def test_measured_median_uses_exact_ratios_including_even_sample() -> None:
    assert summarize_errors([])["median_absolute_error_bps"] is None
    assert summarize_errors([Fraction(4), Fraction(6)])["within_threshold"] is True
    above = summarize_errors([Fraction(4), Fraction(60001, 10000)])
    assert above["within_threshold"] is False
    assert above["median_absolute_error_bps"] == 6
    assert above["median_exact_bps"] == {"numerator": "100001", "denominator": "20000"}


OUT = 10**15
# Frozen states from the block 26,694,373 test vector. All fills, times and headers are synthetic.
COST = (1166456434618705, 1164994122918846, 1164886368671262)
ZERO = "0x" + "00" * 20
FIRST = q.FROM_BLOCK + 100
T0 = 1700000000


def _training_panel(root: Path) -> Path:
    """Keep synthetic training burns and receipts strictly before the forward fixture."""
    panel = live._make_panel_dict(live._default_spec())
    shift = panel["to_block"] - (FIRST - 1)
    for key in ("from_block", "to_block", "head_block"):
        panel[key] -= shift
    for row in (*panel["burns"], *panel["receipts"]):
        row["block_number"] -= shift
    panel["retrieved_at"] = datetime.fromtimestamp(T0 - 12, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    panel["panel_sha256"] = compute_panel_sha256(panel)
    path = root / "panel.json"
    path.write_bytes(canonical_json(panel))
    return path


def _fixtures(
    root: Path,
    *,
    defect: str = "",
    adjacent: bool = False,
    sizes: tuple[int, ...] | None = None,
    probe: int = OUT,
    amounts: tuple[int, ...] = (OUT, OUT, OUT),
    costs: tuple[int, ...] = COST,
) -> tuple[Path, Path]:
    root.mkdir(exist_ok=True)
    out = root / "shadow"
    burners = [q.BOT_EKUBO, q.BOT_V4, q.TRACKED]
    ids = [EKUBO_ETH_RETH_POOL_ID, *q.DIRECT_V4_IDS]
    if defect == "fourth_off_grid":
        burners.append(q.BOT_EKUBO)
        ids.append(EKUBO_ETH_RETH_POOL_ID)
        amounts = (*amounts, OUT + 17)
        costs = (*costs, COST[0] * 2)
    heights = list(range(FIRST, FIRST + len(ids) + 1))
    states = {h: live._block_26694373_multicall_kwargs() for h in heights}
    headers = [
        {**live._header(h, 10**8), "timestamp": hex(T0 + 12 * (h - FIRST)), "transactions": []}
        for h in heights
    ]
    if defect == "unpriced":
        states[FIRST]["ekubo_liq"] = 1
    raw_receipts = []
    panel_burns = []
    log_sets = {}
    for i, (pid, burner, initial_paid) in enumerate(zip(ids, burners, costs, strict=True)):
        height = heights[i + 1]
        tx = 100 + i
        headers[i + 1]["transactions"] = [q._tx(tx)]
        amount = amounts[i] + int(i == 0 and defect == "resized")
        redeemed = 1178355175113986
        paid = initial_paid + (initial_paid // 100 if i == 2 and defect == "miss" else 0)
        if pid == EKUBO_ETH_RETH_POOL_ID:
            pool = EKUBO_CORE
            swap = q._ekubo_log(burner, pid, paid, -amount + (defect == "dust"), log_index=1)
            if defect != "zero_tail":
                state = states[height]
                swap["data"] = (
                    swap["data"][:-64]
                    + encode_ekubo_pool_state_word(
                        state["ekubo_sqrt_raw"], state["ekubo_tick"], state["ekubo_liq"]
                    ).hex()
                )
        else:
            pool = reconstruction.UNIV4_POOL_MANAGER
            key = "v4" if i == 1 else "v4_2"
            swap = q._univ4_log(
                pid,
                burner,
                -paid,
                amount,
                log_index=1,
                sqrt_price=states[height][key + "_sqrt"],
                tick=states[height][key + "_tick"],
                fee_pips=0 if defect == "bad_fee" and i == 1 else states[height][key + "_lp_fee"],
                liquidity=states[height][key + "_liq"],
            )
            if i == 1 and defect == "bad_tick":
                swap["data"] = (
                    "0x"
                    + (
                        q._int_word(-paid)
                        + q._int_word(amount)
                        + q._word(0)
                        + q._word(10)
                        + q._int_word(10**6)
                        + q._word(100)
                    ).hex()
                )
        beneficiary = q.BOT_OTHER if i == 0 and defect == "other_recipient" else burner
        burn_index = 5 if i == 0 and defect == "log_gap" else 4
        event = q._burn_log(burner, amount, redeemed, log_index=burn_index)
        event["data"] = event["data"][:-64] + f"{T0 + (i + 1) * 12:064x}"
        logs = [
            swap,
            q._transfer_log(RETH_TOKEN, pool, beneficiary, amount, 2),
            q._transfer_log(RETH_TOKEN, burner, ZERO, amount, 3),
            event,
        ]
        if i == 0 and defect == "missing_transfer":
            logs.pop(1)
            logs[0]["logIndex"] = hex(2)
        receipt = q._raw_receipt(height, tx, burner, 200000, 10**8, logs)
        for item in [receipt, *receipt["logs"]]:
            item["blockHash"] = headers[i + 1]["hash"]
        log_sets[height] = [receipt["logs"][-1]]
        if not (i == 0 and defect == "missing_receipt"):
            raw_receipts.append(receipt)
        panel_burns.append(
            q._burn_entry(height, tx, burner, amount, redeemed, log_index=burn_index)
        )
    if defect == "skipped_burn":
        panel_burns.append(q._burn_entry(FIRST + 4, 107, q.BOT_V4, OUT, 1178355175113986))
        last = FIRST + 5
        states[last] = live._block_26694373_multicall_kwargs()
        headers.append({**live._header(last, 10**8), "transactions": [], "timestamp": hex(T0 + 60)})
    if defect == "repeat":
        headers.insert(1, headers[0])
    if defect == "gap":
        headers.pop(0)
    node = live.FakeLiveNode(out, heads=headers, logs_by_block=log_sets, multicall_over=states)

    def now() -> datetime:
        current = headers[max(0, node.head_idx - 1)]
        return datetime.fromtimestamp(int(current["timestamp"], 16) + 1, tz=UTC)

    report = monitor.run_live_shadow(
        _training_panel(root),
        out,
        max_blocks=len(headers) - (defect == "repeat"),
        rpc_url=live.RPC_URL,
        http_post=node,
        pricing_mode="block",
        probe_size_reth_wei=probe,
        direct_quote_sizes_wei=sizes,
        now=now,
        capture_direct_quotes=True,
        read_adjacent_ticks=adjacent,
        enable_split_routing=False,
        min_interval_ms=0,
        poll_interval_s=0,
    )
    assert report["fault"] is None
    extra = []
    if defect.startswith("panel_header_"):
        header = {**headers[0], "miner": q.BOT_OTHER}
        field = defect.removeprefix("panel_header_")
        if field == "transactions":
            header[field] = [q._tx(300)]
        elif field == "timestamp":
            header[field] = hex(T0 - 12)
        else:
            header[field] = q._tx(300)
        method = "eth_getBlockByNumber"
        env = {"jsonrpc": "2.0", "id": 1}
        extra.append(
            (
                method,
                canonical_json({**env, "method": method, "params": [hex(FIRST), False]}),
                200,
                canonical_json({**env, "result": header}),
            )
        )
    panel = q._build_panel_on_disk(root / "panel", panel_burns, raw_receipts, extra_evidence=extra)
    return panel, out / monitor.REPORT_NAME


def _replay(root: Path, panel: Path, capture: Path) -> dict[str, Any]:
    report = reconstruction.reconstruct(
        panel,
        root / "validated",
        offline_receipts_only=True,
        direct_quote_shadow=capture,
    )
    assert report["requests_used"] == 0 and report["shadow_only"] is True
    assert not report["execution_eligible"] and not report["release_permitted"]
    assert reconstruction.build_report(report) == report
    result = report["direct_quote_validation"]
    assert isinstance(result, dict)
    assert result["promotion_evaluated"] is False
    return result


@pytest.mark.parametrize(("defect", "adjacent"), [("", False), ("repeat", True)])
def test_exact_parent_replay_binds_real_shadow_and_receipt_entrypoints(
    tmp_path: Path,
    defect: str,
    adjacent: bool,
) -> None:
    panel, capture = _fixtures(tmp_path, defect=defect, adjacent=adjacent)
    result = _replay(tmp_path, panel, capture)
    assert result["status"] == "within_threshold"
    assert result["matched_quotes"] == 3
    assert result["median_exact_bps"] == {"numerator": "0", "denominator": "1"}
    assert all(p["within_threshold"] for p in result["by_pool"].values())
    assert result["evidence_count"] == 13 + (defect == "repeat")
    assert [row["quoted_eth_in_wei"] for row in result["comparisons"]] == list(map(str, COST))
    assert all(
        row["quote_block_number"] + 1 == row["block_number"] for row in result["comparisons"]
    )
    assert not (tmp_path / "validated" / "original.sqlite3").exists()


@pytest.mark.parametrize(
    ("defect", "status"),
    [
        ("other_recipient", "unverified_reth_flow"),
        ("missing_transfer", "unverified_reth_flow"),
        ("missing_receipt", "missing_receipt"),
        ("dust", "not_exact_direct_swap"),
        ("bad_tick", "invalid_swap_state"),
        ("bad_fee", "invalid_swap_state"),
        ("zero_tail", "invalid_swap_state"),
        ("log_gap", "unverified_receipt"),
        ("gap", "missing_parent_capture"),
        ("unpriced", "unpriced"),
        ("resized", "resized_after_fill"),
    ],
)
def test_incomplete_direct_fill_cannot_pass(tmp_path: Path, defect: str, status: str) -> None:
    result = _replay(tmp_path, *_fixtures(tmp_path, defect=defect))
    assert result["status"] == "insufficient_evidence"
    assert result["within_threshold"] is None
    assert result["comparison_counts"] == {"matched": 2, status: 1}
    assert result["matched_quotes"] == 2
    assert result["retrospective_only"]["matched_quotes"] == int(defect == "resized")


def test_pooled_median_cannot_hide_a_failed_venue(tmp_path: Path) -> None:
    result = _replay(tmp_path, *_fixtures(tmp_path, defect="miss"))
    assert result["median_absolute_error_bps"] == 0
    assert result["by_pool"][q.DIRECT_V4_IDS[1]]["within_threshold"] is False
    assert result["status"] == "outside_threshold"
    assert result["within_threshold"] is False
    assert result["pooled_within_threshold"] is True


def test_skipped_burn_inside_observation_window_cannot_pass(tmp_path: Path) -> None:
    result = _replay(tmp_path, *_fixtures(tmp_path, defect="skipped_burn"))
    assert result["matched_quotes"] == 3
    assert result["status"] == "insufficient_evidence"
    assert result["panel_burns_outside_capture"] == 0
    assert result["panel_burns_in_capture_gaps"] == 1


@pytest.mark.parametrize("field", ["hash", "parentHash", "transactions", "timestamp"])
def test_retained_panel_header_conflicts_even_without_burn(tmp_path: Path, field: str) -> None:
    panel, capture = _fixtures(tmp_path, defect="panel_header_" + field)
    with pytest.raises(ValueError, match="panel and shadow header"):
        _replay(tmp_path, panel, capture)
    assert not (tmp_path / "validated").exists()


@pytest.mark.parametrize(
    "defect",
    [
        "raw",
        "symlink",
        "bad_chain",
        "bool_id",
        "parent",
        "tx_dup",
        "repeat",
        "number_tag",
        "tx_reuse",
        "tx_malformed",
        "clock",
        "quotes",
        "pools",
        "state_id",
        "late",
        "wrong_tx",
        "swap_blocks",
    ],
)
def test_replay_rechecks_resealed_shadow_evidence(tmp_path: Path, defect: str) -> None:
    panel, capture = _fixtures(tmp_path, defect="repeat" if defect == "repeat" else "")
    doc = json.loads(capture.read_bytes())
    block = doc["blocks"][0]
    direct = block["direct_quote_capture"]
    if defect == "state_id":
        direct["state_evidence_id"] = True
    elif defect == "clock":
        doc["started_at"] = "2023-11-14T22:13:21.999Z"
    elif defect == "late":
        direct["quoted_at_ms"] = (T0 + 12) * 1000
    elif defect == "pools":
        block["pools"] = []
    elif defect == "quotes":
        direct["quotes"][0]["eth_in_wei"] = "1"
    elif defect == "swap_blocks":
        doc["blocks"].reverse()
    else:
        ident = {
            "raw": 3,
            "symlink": 3,
            "bad_chain": 1,
            "bool_id": 1,
            "number_tag": 3,
            "tx_reuse": 2,
            "tx_malformed": 2,
        }.get(defect, 5)
        entry = doc["evidence"][ident - 1]
        kind = "request" if defect == "number_tag" else "response"
        file = capture.parent / entry[kind + "_path"]
        obj = json.loads(file.read_bytes())
        if defect == "raw":
            file.write_bytes(file.read_bytes() + b" ")
        elif defect == "symlink":
            file.symlink_to(file.rename(tmp_path / "original"))
        else:
            if defect == "number_tag":
                obj["params"][1] = hex(FIRST)
            elif defect == "bad_chain":
                obj["result"] = "0x2"
            elif defect == "bool_id":
                obj["id"] = True
            elif defect == "parent":
                obj["result"]["parentHash"] = q._tx(42)
            elif defect == "wrong_tx":
                obj["result"]["transactions"] = [q._tx(44)]
            elif defect == "tx_malformed":
                obj["result"]["transactions"] = ["0x1"]
            else:
                obj["result"]["transactions"].append(q._tx(100))
            file.write_bytes(canonical_json(obj))
            entry[kind + "_sha256"] = sha256_hex(file.read_bytes())
    capture.write_bytes(canonical_json(build_shadow_report(doc)))
    if defect == "late":
        result = _replay(tmp_path, panel, capture)
        assert result["comparison_counts"] == {"matched": 2, "late_quote": 1}
        assert result["status"] == "insufficient_evidence"
        return
    with pytest.raises(ValueError):
        _replay(tmp_path, panel, capture)
    assert not (tmp_path / "validated").exists()


def test_cli_replays_without_transport_or_mutating_inputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    panel, capture = _fixtures(tmp_path, adjacent=True)
    snapshots = {p: p.read_bytes() for p in (panel, capture)}
    capsys.readouterr()
    output = tmp_path / "cli"
    args = ["--panel", str(panel), "--direct-quote-shadow", str(capture), "--out", str(output)]

    def no_network(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("replay must not call a transport")

    assert reconstruction.main(args, http_post=no_network) == 2
    assert "offline-receipts-only" in capsys.readouterr().err
    assert not output.exists()
    args.append("--offline-receipts-only")
    assert reconstruction.main(args, http_post=no_network) == 0
    cli = json.loads(capsys.readouterr().out)
    assert cli["requests_used"] == 0 and cli["direct_quote_validation"]["within_threshold"] is True
    path = output / reconstruction.REPORT_NAME
    original = path.read_bytes()
    full = json.loads(original)
    assert cli["report_sha256"] == full["report_sha256"]
    assert "comparisons" not in cli["direct_quote_validation"]
    comparison = full["direct_quote_validation"]["comparisons"][0]
    shadow = json.loads(snapshots[capture])
    for key, index in (("parent_header", 2), ("state", 3), ("child_header", 5), ("child_logs", 7)):
        for digest in ("request_sha256", "response_sha256"):
            assert comparison[key][digest] == shadow["evidence"][index - 1][digest]
    receipt = json.loads(snapshots[panel])["evidence"][comparison["receipt_evidence_id"] - 1]
    assert comparison["receipt_request_sha256"] == receipt["request_sha256"]
    assert reconstruction.main(args, http_post=no_network) == 2
    assert path.read_bytes() == original
    assert {p: p.read_bytes() for p in snapshots} == snapshots


LEVELS = (OUT // 2, OUT, 2 * OUT, 5 * OUT, 10 * OUT)
# Pre-Wave-20 single-size reference vectors on the same frozen synthetic state.
INTERIOR = (OUT + 17, 2 * OUT + 11, 5 * OUT + 7)
INTERIOR_COSTS = (1166456434618725, 2329988928845447, 5825237887991780)


def test_multi_level_pairs_nonprobe_sizes_without_interpolation(tmp_path: Path) -> None:
    result = _replay(
        tmp_path,
        *_fixtures(
            tmp_path,
            sizes=LEVELS,
            probe=OUT // 2,
            amounts=(OUT, 2 * OUT, 5 * OUT),
            costs=(COST[0], 2329988928845434, 5825237887991772),
            adjacent=True,
        ),
    )
    assert result["status"] == "within_threshold" and result["matched_quotes"] == 3
    assert result["evidence_count"] == 13
    assert result["coverage"]["baseline_probe_matches"] == 0
    assert result["coverage"]["level_matches"] == 3
    assert result["coverage"]["level_hits_by_reth_wei"] == {str(k * OUT): 1 for k in (1, 2, 5)}
    assert not any(result["fixed_size_blockers"].values())
    assert result["coverage"]["paired_transactions"] == 3
    assert result["scope"] == "preissued_ladder_exact_output_single_tick"
    for row in result["comparisons"]:
        assert row["quote_kind"] == "preissued"
        assert row["predeclared_reth_out_wei"] == row["reth_out_wei"]
        assert row["difference_wei"] == "0"


def test_frozen_curve_is_measured_separately_from_exact_and_resized(tmp_path: Path) -> None:
    result = _replay(
        tmp_path, *_fixtures(tmp_path, sizes=LEVELS, amounts=INTERIOR, costs=INTERIOR_COSTS)
    )
    assert result["status"] == "insufficient_evidence"
    assert result["within_threshold"] is None
    assert result["matched_quotes"] == result["retrospective_only"]["matched_quotes"] == 0
    assert result["fixed_size_blockers"]["transactions_without_level_match"] == {"curve_paired": 3}
    assert sum(d["pairs"] for d in result["coverage"]["curve_intervals"]) == 3
    assert result["frozen_curve"]["counts_toward_threshold"] is False
    assert result["frozen_curve"]["matched_quotes"] == 3
    assert result["frozen_curve"]["median_absolute_error_bps"] == 0
    assert result["coverage"]["paired_transactions"] == 3
    assert result["coverage"]["paired_share_of_known_direct_bps"] == 10000
    assert result["coverage"]["level_matches"] == 0
    for i, row in enumerate(result["comparisons"]):
        assert row["status"] == "curve_paired"
        assert int(row["lower_reth_wei"]) < INTERIOR[i] < int(row["upper_reth_wei"])
        assert int(row["quoted_eth_in_wei"]) == INTERIOR_COSTS[i]
        assert row["predeclared_reth_out_wei"] is None
        assert result["coverage"]["by_pool"][row["pool_id"]]["curve_pairs"] == 1


@pytest.mark.parametrize("sizes", [None, LEVELS])
def test_one_off_grid_fill_cannot_hide_behind_three_exact_prices(
    tmp_path: Path, sizes: tuple[int, ...] | None
) -> None:
    result = _replay(tmp_path, *_fixtures(tmp_path, sizes=sizes, defect="fourth_off_grid"))
    assert result["matched_quotes"] == 3
    assert result["coverage"]["known_direct_transactions"] == 4
    assert result["coverage"]["level_share_of_known_direct_bps"] == 7500
    assert result["coverage"]["paired_transactions"] == (4 if sizes else 3)
    assert result["status"] == "insufficient_evidence"
    assert result["within_threshold"] is None


@pytest.mark.parametrize(
    ("defect", "session", "direct", "missing", "gaps", "pairs"),
    [
        ("skipped_burn", 4, 3, 1, 1, 3),
        ("missing_receipt", 3, 2, 1, 0, 2),
        ("missing_transfer", 3, 3, 0, 0, 2),
        ("unpriced", 3, 3, 0, 0, 2),
        ("gap", 3, 3, 0, 0, 2),
        ("dust", 3, 2, 0, 0, 2),
    ],
)
def test_coverage_keeps_missing_and_ineligible_transactions(
    tmp_path: Path, defect: str, session: int, direct: int, missing: int, gaps: int, pairs: int
) -> None:
    result = _replay(tmp_path, *_fixtures(tmp_path, sizes=LEVELS, defect=defect))
    c = result["coverage"]
    assert c["session_burn_transactions"] == session
    assert c["known_direct_transactions"] == direct
    assert c["missing_receipt_transactions"] == missing
    assert c["panel_transactions_in_capture_gaps"] == gaps
    assert c["paired_share_of_session_bps"] == pairs * 10000 // session
    assert c["paired_share_of_known_direct_bps"] == pairs * 10000 // direct
    assert c["sampled_other_transactions"] == int(defect == "dust")
    if direct == 2:
        assert c["by_pool"][EKUBO_ETH_RETH_POOL_ID]["paired_share_of_known_direct_bps"] is None


def test_no_extrapolation_or_fallback_to_receipt_resize(tmp_path: Path) -> None:
    # E8 can quote OUT but not the upper bracket at 100*OUT. The Ekubo leg is below the grid.
    result = _replay(
        tmp_path, *_fixtures(tmp_path, sizes=(OUT, 100 * OUT), amounts=(OUT - 1, OUT, 20 * OUT))
    )
    assert result["comparison_counts"] == {"matched": 1, "unpriced": 2}
    assert result["retrospective_only"]["matched_quotes"] == 0
    assert result["coverage"]["depth_refusals"] == {"outside_ladder": 1, "unquoted_endpoint": 1}
    assert result["coverage"]["level_matches"] == result["coverage"]["baseline_probe_matches"] == 1
    assert result["coverage"]["paired_share_of_session_bps"] == 3333


@pytest.mark.parametrize(
    "mode",
    [
        "manifest",
        "orphan",
        "frame",
        "missing",
        "link",
        "downgrade",
        "plan",
        "curve",
        "level",
        "extra_frame",
        "timestamp",
    ],
)
def test_ladder_rejects_resealed_inconsistent_evidence(tmp_path: Path, mode: str) -> None:
    panel, capture = _fixtures(tmp_path, sizes=LEVELS)
    report = json.loads(capture.read_bytes())
    plan = capture.parent / "direct_quote_plan.json"
    side = capture.parent / "direct-quotes" / "003.json"
    block = report["blocks"][0]
    direct = block["direct_quote_capture"]
    ladder = direct["ladder"]
    if mode == "manifest":
        plan.write_bytes(plan.read_bytes() + b" ")
    elif mode == "missing":
        side.unlink()
    elif mode == "orphan":
        del report["config"]["direct_quote_plan"]
    elif mode == "link":
        side.symlink_to(side.rename(tmp_path / "original"))
    elif mode == "extra_frame":
        (side.parent / "999.json").write_bytes(side.read_bytes())
    elif mode == "frame":
        side.write_bytes(side.read_bytes() + b" ")
    elif mode == "timestamp":
        direct["quoted_at_ms"] += 1
    elif mode == "downgrade":
        del direct["ladder"]
    elif mode == "plan":
        raw = report["config"]["direct_quote_plan"]
        raw["sizes_wei"].reverse()
        raw.pop("plan_sha256")
        raw["plan_sha256"] = sha256_hex(canonical_json(raw))
        plan.write_bytes(canonical_json(raw))
    else:
        if mode == "curve":
            ladder["curves"][EKUBO_ETH_RETH_POOL_ID]["sqrt_price"] = "1"
        else:
            # Tamper with an unselected tier, away from the original probe.
            ladder["levels"][-1]["quotes"][0]["eth_in_wei"] = "1"
        ladder.pop("ladder_sha256")
        ladder["ladder_sha256"] = sha256_hex(canonical_json(ladder))
        frame = json.loads(side.read_bytes())
        frame["capture"]["ladder"] = ladder
        side.write_bytes(canonical_json(frame))
    capture.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError):
        _replay(tmp_path, panel, capture)
    assert not (tmp_path / "validated").exists()


def test_cli_replay_can_require_an_independent_plan_pin(tmp_path: Path) -> None:
    panel, capture = _fixtures(tmp_path, sizes=LEVELS)
    expected = json.loads((capture.parent / "direct_quote_plan.json").read_bytes())["plan_sha256"]
    out = tmp_path / "out"
    args = ["--panel", str(panel), "--out", str(out), "--expected-direct-plan-sha256"]

    def no_network(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("no RPC allowed for plan validation")

    assert reconstruction.main([*args, expected], http_post=no_network) == 2
    opts = ["--offline-receipts-only", "--direct-quote-shadow", str(capture)]
    for wrong in ("0" * 64, "invalid"):
        assert reconstruction.main([*args, wrong, *opts], http_post=no_network) == 2
        assert not out.exists()
    assert reconstruction.main([*args, expected, *opts], http_post=no_network) == 0
    report = json.loads((out / reconstruction.REPORT_NAME).read_bytes())
    assert report["direct_quote_validation"]["plan_pin_matched"] is True
    assert report["direct_quote_validation"]["direct_quote_plan"]["plan_sha256"] == expected


@pytest.mark.parametrize("e8_amount", [OUT + 1, 13_056_920_320_108_661])
def test_preissued_safe_boundary_is_curve_only(tmp_path: Path, e8_amount: int) -> None:
    result = _replay(
        tmp_path, *_fixtures(tmp_path, sizes=(OUT, 100 * OUT), amounts=(OUT, OUT, e8_amount))
    )
    assert result["matched_quotes"] == 2
    assert result["status"] == "insufficient_evidence"
    assert result["frozen_curve"]["matched_quotes"] == 1
    assert result["coverage"]["paired_transactions"] == 3
    assert result["coverage"]["depth_limit_pairs"] == 1
    row = result["comparisons"][-1]
    assert row["upper_kind"] == "depth_limit"
    assert row["upper_reth_wei"] == "13056920320108661"
    assert row["lower_reth_wei"] == str(OUT)
    assert row["quote_kind"] == "frozen_curve"
    assert row["predeclared_reth_out_wei"] is None
