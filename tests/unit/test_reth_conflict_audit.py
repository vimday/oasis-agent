"""A terminal competing Prague header is auditable, never a complete capture."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from eth_hash.auto import keccak

from oasis_agent.evidence.state_trie import PRAGUE_FIELDS
from oasis_agent.evm.rlp import encode
from oasis_agent.fastpath.reth_guard_journal import SAFETY_NAME
from oasis_agent.fastpath.reth_safety import seal_reth_report, validated_reth_summary
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts import run_reth_burn_live_shadow as shadow
from scripts.audit_reth_interrupted_forward import audit_interrupted
from scripts.replay_reth_forward import replay_forward
from tests.unit import test_reth_shadow_monitor as live
from tests.unit.test_reth_forward_headers import _header
from tests.unit.test_reth_forward_rollover import HEIGHT, PIN


def _rehash(header: dict[str, Any], **changes: str) -> dict[str, Any]:
    raw = header | changes
    fields = [
        int(raw[name], 16) if width < 0 else bytes.fromhex(raw[name][2:])
        for name, width in PRAGUE_FIELDS
    ]
    return raw | {"hash": "0x" + keccak(encode(fields)).hex()}


def _capture(
    root: Path, *, repeat: bool = True, later: int = 0, second_head_skew_s: int = 0
) -> Path:
    """Exercise the real monitor, including its lock, on two valid branches sharing a parent."""
    first = _header(number=HEIGHT) | {"transactions": []}
    last = _header(number=HEIGHT + 1, parent=first["hash"]) | {"transactions": []}
    if second_head_skew_s:
        last = _rehash(last, timestamp=hex(int(last["timestamp"], 16) + second_head_skew_s))
    other = _rehash(last, extraData="0xab", timestamp=hex(int(last["timestamp"], 16) + later))
    out = root / "conflict"
    heads = [first, last, *([last] if repeat else []), other]
    node = live.FakeLiveNode(
        out,
        heads=heads,
        multicall_over={n: live._block_26694373_multicall_kwargs() for n in (HEIGHT, HEIGHT + 1)},
    )
    stamp = int(first["timestamp"], 16) * 1000

    def advance(seconds: float) -> None:
        nonlocal stamp
        stamp += round(seconds * 1000)

    report = shadow.run_live_shadow(
        live._write_panel(root),
        out,
        max_blocks=4,
        rpc_url=live.RPC_URL,
        http_post=node,
        clock=lambda: stamp,
        now=lambda: datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=stamp),
        sleep=advance,
        poll_interval_s=2,
        slot_poll_offset_ms=3200,
        min_interval_ms=0,
        pricing_mode="block",
        capture_burn_receipts=True,
        capture_natural_swaps=True,
        capture_direct_quotes=True,
        direct_quote_mode="multitick",
        direct_quote_sizes_wei=(10**15, 10**17),
        direct_quote_max_ticks_per_pool=8,
        probe_size_reth_wei=10**17,
        emit_line=lambda _: None,
    )
    assert report["fault"] == {
        "stage": "poll_head",
        "error_type": "ReorgDetected",
        "detail": f"block {HEIGHT + 1} hash changed",
    }
    assert report["safety"]["status"] == "locked"
    assert "reorg_detected" in report["safety"]["reasons"]
    assert report["evidence"][-1]["status_code"] == 200
    assert report["requests_used"] == len(node.calls) == 10 + int(repeat)
    return out / shadow.REPORT_NAME


def _audit(path: Path) -> dict[str, Any]:
    return audit_interrupted(path, PIN, expected_blocks=4, verify_mainnet_headers=True)


@pytest.mark.parametrize(("repeat", "later"), [(False, 0), (True, 12)])
def test_conflict_retains_both_branches_without_choosing_one(
    tmp_path: Path, repeat: bool, later: int
) -> None:
    path = _capture(tmp_path, repeat=repeat, later=later)
    raw = json.loads(path.read_bytes())
    entry = raw["evidence"][-1]
    other = json.loads((path.parent / entry["response_path"]).read_bytes())["result"]
    last = raw["blocks"][-1]

    def snapshot() -> dict[Path, str]:
        return {p: sha256_hex(p.read_bytes()) for p in path.parent.rglob("*") if p.is_file()}

    before = snapshot()
    audit = _audit(path)
    assert audit["status"] == "interrupted"
    assert audit["observed_blocks"] == audit["scan"]["blocks"] == 2
    assert audit["missing_blocks"] == 2
    assert audit["guard_status"] == "locked"
    assert audit["capture_requests"] == raw["requests_used"]
    assert audit["requests_used"] == 0
    assert audit["head_conflict"] == {
        "block_number": HEIGHT + 1,
        "observed_hash": last["block_hash"],
        "conflicting_hash": other["hash"],
        "parent_hash": raw["blocks"][0]["block_hash"],
        "observed_timestamp": last["timestamp"],
        "conflicting_timestamp": last["timestamp"] + later,
        "observed_header_id": last["direct_quote_capture"]["header_evidence_id"],
        "conflicting_header_id": entry["id"],
        "undisputed_frames": 1,
        "canonical_hash": None,
    }
    prefix = audit["undisputed"]
    assert prefix["blocks"] == 1 and prefix["to_block"] == HEIGHT
    assert prefix["target_swaps"] == prefix["exact_quantity_hits_only"] == 0
    assert prefix["quantity_hit_rate_bps"] is None
    assert prefix["availability"]["parent_child_pairs"] == 0
    assert prefix["availability"]["timely_share_bps"] is None
    assert audit["availability"]["parent_child_pairs"] == 1
    slot = audit["slot_poll"]
    assert slot["polls"] == 3 + int(repeat)
    assert slot["repeated_polls"] == int(repeat)
    assert slot["conflicting_polls"] == 1
    assert slot["failed_polls"] == 0
    assert audit["acceptance_evaluated"] is False
    assert audit["counts_toward_5bps_gate"] is False
    assert audit["promotion_evaluated"] is False
    assert audit["execution_eligible"] is False
    assert audit["release_permitted"] is False
    assert "natural_quote_validation" not in audit
    assert "direct_quote_validation" not in audit
    digest = audit.pop("report_sha256")
    assert digest == sha256_hex(canonical_json(audit))
    with pytest.raises(ValueError):
        audit_interrupted(path, PIN, expected_blocks=4)
    with pytest.raises(ValueError):
        replay_forward([path], PIN)
    with pytest.raises(ValueError):
        replay_forward([path], PIN, verify_mainnet_headers=True, expected_contiguous_blocks=2)
    assert snapshot() == before


def test_aligned_competing_heads_cannot_hide_a_partial_slot_after_the_parent(
    tmp_path: Path,
) -> None:
    path = _capture(tmp_path, later=12, second_head_skew_s=1)
    with pytest.raises(ValueError, match="slot"):
        _audit(path)


@pytest.mark.parametrize(
    "defect",
    [
        "observed_rlp",
        "conflicting_rlp",
        "earlier_conflict",
        "repeat_transactions",
        "same_hash",
        "height",
        "parent",
        "regressed_time",
        "future_slot",
        "partial_slot",
        "duplicate_tx",
        "rpc_id",
        "missing_bytes",
    ],
)
def test_resealed_poll_must_still_prove_the_precise_terminal_conflict(
    tmp_path: Path, defect: str
) -> None:
    path = _capture(tmp_path)
    report = json.loads(path.read_bytes())
    observed_id = report["blocks"][-1]["direct_quote_capture"]["header_evidence_id"]
    entries = report["evidence"]
    index = {
        "observed_rlp": observed_id - 1,
        "earlier_conflict": -2,
        "repeat_transactions": -2,
    }.get(defect, -1)
    entry = entries[index]
    response = path.parent / entry["response_path"]
    payload = json.loads(response.read_bytes())
    header = payload["result"]
    timestamp = int(header["timestamp"], 16)
    if defect == "missing_bytes":
        response.unlink()
    else:
        if defect in ("observed_rlp", "conflicting_rlp"):
            # Keep the original block hash but corrupt an RLP field outside the projection.
            header["extraData"] = "0xde"
        elif defect == "earlier_conflict":
            payload["result"] = _rehash(header, extraData="0x22")
        elif defect == "repeat_transactions":
            header["transactions"] = ["0x" + "bb" * 32]
        elif defect == "same_hash":
            payload["result"] = _rehash(header, extraData="0x")
            assert payload["result"]["hash"] == report["blocks"][-1]["block_hash"]
        elif defect == "height":
            payload["result"] = _rehash(header, number=hex(HEIGHT + 2))
        elif defect == "parent":
            payload["result"] = _rehash(header, parentHash="0x" + "dd" * 32)
        elif defect == "regressed_time":
            payload["result"] = _rehash(header, timestamp=hex(timestamp - 12))
        elif defect == "future_slot":
            payload["result"] = _rehash(header, timestamp=hex(timestamp + 24))
        elif defect == "partial_slot":
            payload["result"] = _rehash(header, timestamp=hex(timestamp + 1))
        elif defect == "duplicate_tx":
            header["transactions"] = ["0x" + "aa" * 32, "0x" + "AA" * 32]
        else:
            payload["id"] -= 1
        response.write_bytes(canonical_json(payload))
        entry["response_sha256"] = sha256_hex(response.read_bytes())
        path.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises((OSError, ValueError)):
        _audit(path)


@pytest.mark.parametrize(
    "defect",
    ["stage", "type", "detail", "http_status", "slot_missing", "early_poll", "guard", "reason"],
)
def test_valid_fork_headers_alone_cannot_explain_a_different_stop(
    tmp_path: Path, defect: str
) -> None:
    path = _capture(tmp_path)
    report = json.loads(path.read_bytes())
    if defect == "stage":
        report["fault"]["stage"] = "block_state"
    elif defect == "type":
        report["fault"]["error_type"] = "BlockGap"
        report["stop_reason"] = "fault:BlockGap"
    elif defect == "detail":
        report["fault"]["detail"] = f"block {HEIGHT + 1} header changed"
    elif defect == "http_status":
        report["evidence"][-1]["status_code"] = 408
    elif defect == "slot_missing":
        del report["config"]["slot_poll"]
    elif defect == "early_poll":
        report["config"]["slot_poll"]["repeat_ms"] += 1
    elif defect == "reason":
        safety = report["safety"]
        del safety["report_sha256"]
        safety["reasons"] = ["observation_failure"]
        report["safety"] = validated_reth_summary(seal_reth_report(safety))
        (path.parent / SAFETY_NAME).write_bytes(canonical_json(report["safety"]))
    else:
        (path.parent / SAFETY_NAME).write_bytes(b"{}")
    path.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError):
        _audit(path)
