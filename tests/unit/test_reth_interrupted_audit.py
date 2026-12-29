"""An interrupted synthetic capture preserves evidence without opening either quote gate."""

import json
from pathlib import Path

import pytest

from oasis_agent.fastpath.reth_direct_multitick import multitick_ladder_plan
from oasis_agent.fastpath.reth_guard_journal import SAFETY_NAME
from oasis_agent.fastpath.reth_quote_ladder import NATURAL_SIZES_WEI
from oasis_agent.fastpath.reth_shadow_monitor import build_shadow_report
from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.audit_reth_interrupted_forward import audit_interrupted
from scripts.replay_reth_forward import replay_forward
from scripts.run_reth_burn_live_shadow import LEDGER_NAME
from tests.unit.test_reth_forward_replay import MULTITICK_PIN, _capture_multitick
from tests.unit.test_reth_shadow_monitor import FakeLiveNode

PIN = multitick_ladder_plan(10**17, NATURAL_SIZES_WEI, max_ticks_per_pool=8)["plan_sha256"]


def _interrupt(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    poll: int = 3,
    status: int = 408,
    repeat: bool = False,
) -> Path:
    original = FakeLiveNode.__call__

    def transport(node: FakeLiveNode, url: str, body: bytes) -> tuple[int, bytes]:
        request = json.loads(body)
        if repeat and request["method"] == "eth_chainId":
            node.heads.insert(1, node.heads[0])
        if request["method"] == "eth_getBlockByNumber" and node.head_idx + 1 == poll:
            # Retain the fake node's check that even the failed request was reserved before I/O.
            node.fail_on_call[request["id"]] = (status, b"synthetic HTTP error")
        return original(node, url, body)

    monkeypatch.setattr(FakeLiveNode, "__call__", transport)
    return _capture_multitick(
        root,
        natural="swaps",
        discovery="bitmap",
        refresh_blocks=1,
        sizes=NATURAL_SIZES_WEI,
        expected_fault="RateLimited" if status == 429 else "HttpStatus",
    )


@pytest.mark.parametrize(("poll", "status", "requests"), [(2, 429, 8), (3, 408, 15)])
def test_audit_only_counts_complete_blocks_and_includes_failed_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, poll: int, status: int, requests: int
) -> None:
    capture = _interrupt(tmp_path, monkeypatch, poll=poll, status=status)
    raw = json.loads(capture.read_bytes())
    assert raw["fault"]["stage"] == "poll_head"
    assert raw["requests_used"] == len(raw["evidence"]) == requests
    assert raw["evidence"][-1]["status_code"] == status

    def snapshot() -> dict[Path, str]:
        return {p: sha256_hex(p.read_bytes()) for p in capture.parent.rglob("*") if p.is_file()}

    before = snapshot()
    audit = audit_interrupted(capture, PIN, expected_blocks=4)
    assert audit["schema"] == "oasis.reth-interrupted-forward-audit.v1"
    assert audit["observed_blocks"] == poll - 1
    assert audit["expected_blocks"] == 4
    assert audit["missing_blocks"] == 4 - (poll - 1)
    assert audit["http_status"] == status
    assert audit["failed_poll"] == raw["evidence"][-1]
    assert audit["guard_status"] == "locked"
    assert audit["capture_requests"] == requests
    assert audit["requests_used"] == 0
    assert audit["scan"]["blocks"] == poll - 1
    assert audit["scan"]["target_swaps"] == audit["scan"]["exact_quantity_hits_only"] == poll - 2
    assert audit["scan"]["quantity_hit_rate_bps"] == (10_000 if poll == 3 else None)
    assert "undisputed" not in audit
    assert audit["scan"]["fixed_quote_status_counts"] == ({"available": 1} if poll == 3 else {})
    assert audit["scan"]["pools_with_buys"] == poll - 2
    assert audit["acceptance_evaluated"] is False
    assert audit["counts_toward_5bps_gate"] is False
    assert audit["promotion_evaluated"] is False
    assert audit["execution_eligible"] is False
    assert audit["release_permitted"] is False
    assert "direct_quote_validation" not in audit
    assert "natural_quote_validation" not in audit
    digest = audit.pop("report_sha256")
    assert sha256_hex(canonical_json(audit)) == digest
    assert snapshot() == before
    with pytest.raises(ValueError):
        replay_forward([capture], PIN)
    with pytest.raises(ValueError):
        replay_forward([capture], PIN, expected_contiguous_blocks=poll - 1)


def test_poll_repeats_before_failure_require_identical_head_and_add_no_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = _interrupt(tmp_path, monkeypatch, repeat=True)
    audit = audit_interrupted(capture, PIN, expected_blocks=4)
    assert audit["capture_requests"] == 9
    assert audit["observed_blocks"] == audit["scan"]["blocks"] == 1
    assert audit["missing_blocks"] == 3

    report = json.loads(capture.read_bytes())
    repeated = report["evidence"][-2]
    path = capture.parent / repeated["response_path"]
    payload = json.loads(path.read_bytes())
    payload["result"]["transactions"] = ["0x" + "ab" * 32]
    path.write_bytes(canonical_json(payload))
    repeated["response_sha256"] = sha256_hex(path.read_bytes())
    capture.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError):
        audit_interrupted(capture, PIN, expected_blocks=4)


def test_interrupted_audit_requires_original_plan_and_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = _interrupt(tmp_path, monkeypatch)
    for pin in ("", "not-a-plan", MULTITICK_PIN):
        with pytest.raises(ValueError):
            audit_interrupted(capture, pin, expected_blocks=4)
    for invalid in (True, 0, 2, 3, 5):
        with pytest.raises(ValueError):
            audit_interrupted(capture, PIN, expected_blocks=invalid)
    # Synthetic headers deliberately lack full mainnet RLP fields.
    with pytest.raises(ValueError):
        audit_interrupted(capture, PIN, expected_blocks=4, verify_mainnet_headers=True)


def test_complete_capture_cannot_enter_interrupted_audit(tmp_path: Path) -> None:
    capture = _capture_multitick(
        tmp_path, natural="swaps", discovery="bitmap", refresh_blocks=1, sizes=NATURAL_SIZES_WEI
    )
    replay_forward([capture], PIN, expected_contiguous_blocks=4)
    with pytest.raises(ValueError):
        audit_interrupted(capture, PIN, expected_blocks=4)


@pytest.mark.parametrize(
    "defect",
    [
        "ledger",
        "guard",
        "failure_bytes",
        "receipt_bytes",
        "status",
        "stage",
        "poll_params",
        "block_count",
    ],
)
def test_interrupted_audit_rejects_missing_or_inconsistent_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    capture = _interrupt(tmp_path, monkeypatch)
    root = capture.parent
    report = json.loads(capture.read_bytes())
    last = report["evidence"][-1]
    ledger = root / LEDGER_NAME
    if defect == "ledger":
        ledger.unlink()
    elif defect == "guard":
        (root / SAFETY_NAME).write_bytes(b"{}")
    elif defect == "failure_bytes":
        (root / last["response_path"]).write_bytes(b"changed HTTP error")
    elif defect == "receipt_bytes":
        receipt = report["evidence"][-2]
        assert receipt["method"] == "eth_getTransactionReceipt"
        (root / receipt["response_path"]).write_bytes(b"{}")
    elif defect == "status":
        last["status_code"] = 429
    elif defect == "stage":
        report["fault"]["stage"] = "block_state"
    elif defect == "poll_params":
        path = root / last["request_path"]
        payload = json.loads(path.read_bytes())
        payload["params"] = ["pending", False]
        path.write_bytes(canonical_json(payload))
        last["request_sha256"] = sha256_hex(path.read_bytes())
    else:
        report["summary"]["blocks_observed"] += 1
    capture.write_bytes(canonical_json(build_shadow_report(report)))
    with pytest.raises(ValueError):
        audit_interrupted(capture, PIN, expected_blocks=4)
    if defect == "ledger":
        assert not ledger.exists()
