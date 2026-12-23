"""Offline unit tests for scripts/collect_reth_burn_panel.py (synthetic transports only)."""

import json
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts.collect_reth_burn_panel import (
    LEDGER_NAME,
    RETH_ADDRESS,
    TOKENS_BURNED_TOPIC0,
    TRACKED_BURNER,
    MalformedResponse,
    build_panel,
    coinbase_transfer_wei,
    collect,
    decode_tokens_burned_log,
    main,
    map_fee_history,
    plan_fee_windows,
    select_receipt_sample,
    validate_rpc_url,
)

HEAD = 10_000
HEAD_HASH = "0x" + "ab" * 32
MINER = "0x" + "c0" * 20
OTHER_A = "0x" + "a1" * 20
OTHER_B = "0x" + "b2" * 20
HOST = "example" + ".invalid"
URL = "https://" + HOST + "/rpc"


def _word(value: int) -> str:
    return f"{value:064x}"


def _tx(n: int) -> str:
    return "0x" + f"{n:064x}"


def _block_hash(block: int) -> str:
    return "0x" + f"{block:062x}ff"


def _log(block: int, tx_n: int, log_index: int, burner: str, reth: int, **extra: Any) -> dict:
    log = {
        "address": RETH_ADDRESS,
        "topics": [TOKENS_BURNED_TOPIC0, "0x" + "0" * 24 + burner[2:]],
        "data": "0x" + _word(reth) + _word(reth * 11 // 10) + _word(1_700_000_000 + block),
        "blockNumber": hex(block),
        "blockHash": _block_hash(block),
        "transactionHash": _tx(tx_n),
        "transactionIndex": hex(log_index % 7),
        "logIndex": hex(log_index),
        "removed": False,
    }
    log.update(extra)
    return log


def _burn(block: int, tx_n: int, burner: str, log_index: int = 0) -> dict:
    return {"block_number": block, "log_index": log_index, "tx_hash": _tx(tx_n), "burner": burner}


class FakeNode:
    """Synthetic JSON-RPC node; asserts each request was reserved on the ledger before I/O."""

    def __init__(
        self, out_dir: Path, logs: list[dict], *, fail: dict | None = None, cap: int = 260
    ) -> None:
        self.out_dir, self.logs, self.fail = out_dir, logs, fail or {}
        self.calls: list[str] = []
        self.policy = (BudgetPolicy("publicnode", cap, 0),)

    def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
        assert url == URL
        request = json.loads(body)
        method, params, call_id = request["method"], request["params"], request["id"]
        self.calls.append(method)
        with RpcBudget(self.out_dir / LEDGER_NAME, self.policy, read_only=True) as budget:
            assert budget.counts()["publicnode"] == len(self.calls)
        override = self.fail.get((method, self.calls.count(method)))
        if callable(override):
            return override(call_id)
        if override is not None:
            return override
        result = self.result(method, params)
        return 200, json.dumps({"jsonrpc": "2.0", "id": call_id, "result": result}).encode()

    def result(self, method: str, params: list) -> object:
        if method == "eth_getBlockByNumber":
            if params[0] == "latest":
                return {"number": hex(HEAD), "hash": HEAD_HASH, "miner": MINER}
            return {"number": params[0], "hash": _block_hash(int(params[0], 16)), "miner": MINER}
        if method == "eth_getLogs":
            lo, hi = int(params[0]["fromBlock"], 16), int(params[0]["toBlock"], 16)
            return [x for x in self.logs if lo <= int(x["blockNumber"], 16) <= hi]
        if method == "eth_feeHistory":
            count, newest = int(params[0], 16), int(params[1], 16)
            oldest = newest - count + 1
            return {
                "oldestBlock": hex(oldest),
                "baseFeePerGas": [hex(1_000_000_000 + b) for b in range(oldest, newest + 2)],
            }
        if method == "eth_getTransactionReceipt":
            log = next(x for x in self.logs if x["transactionHash"] == params[0])
            block = int(log["blockNumber"], 16)
            burner = "0x" + log["topics"][1][-40:]
            return {
                "transactionHash": params[0],
                "blockNumber": log["blockNumber"],
                "blockHash": log["blockHash"],
                "status": "0x1",
                "from": burner,
                "to": RETH_ADDRESS,
                "gasUsed": hex(90_000),
                "effectiveGasPrice": hex(1_000_000_000 + block + 7),
                "logs": [{"address": RETH_ADDRESS, "topics": log["topics"]}],
            }
        if method == "debug_traceTransaction":
            return {
                "type": "CALL",
                "to": RETH_ADDRESS,
                "value": "0x0",
                "calls": [
                    {"type": "CALL", "to": MINER, "value": hex(5)},
                    {"type": "CALL", "to": MINER, "value": hex(9), "error": "reverted"},
                    {"type": "DELEGATECALL", "to": MINER, "value": hex(100)},
                ],
            }
        raise AssertionError(method)


def _chain_logs() -> list[dict]:
    logs = [_log(9_010 + 30 * i, 100 + i, 3, TRACKED_BURNER, 10**17 + i) for i in range(25)]
    logs.append(_log(9_500, 500, 1, OTHER_A, 5 * 10**18))
    logs.append(_log(9_990, 501, 2, OTHER_B, 2 * 10**18))
    return logs


def _run(tmp_path: Path, node_factory, **kwargs: Any) -> tuple[dict, FakeNode]:
    out = tmp_path / "panel"
    node = node_factory(out)
    options = {
        "rpc_url": URL,
        "lookback_blocks": 1_000,
        "logs_chunk_blocks": 400,
        "min_interval_ms": 0,
        "http_post": node,
        "sleep": lambda _: None,
    }
    options.update(kwargs)
    return collect(out, **options), node


# --------------------------------------------------------------------------- pure helpers


def test_decode_tokens_burned_log() -> None:
    burn = decode_tokens_burned_log(_log(9_123, 7, 4, OTHER_A, 3 * 10**18))
    assert burn["burner"] == OTHER_A
    assert burn["reth_wei"] == 3 * 10**18
    assert burn["eth_wei"] == 33 * 10**17
    assert burn["time"] == 1_700_009_123
    assert (burn["block_number"], burn["log_index"], burn["tx_hash"]) == (9_123, 4, _tx(7))


@pytest.mark.parametrize(
    "extra",
    [
        {"removed": True},
        {"address": "0x" + "11" * 20},
        {"topics": ["0x" + "22" * 32, "0x" + "0" * 24 + OTHER_A[2:]]},
        {"data": "0x" + "00" * 64},
        {"topics": [TOKENS_BURNED_TOPIC0, "0x" + "ff" * 32]},
    ],
)
def test_decode_rejects_removed_and_malformed(extra: dict) -> None:
    with pytest.raises(MalformedResponse):
        decode_tokens_burned_log(_log(9_123, 7, 4, OTHER_A, 1, **extra))


def test_fee_history_mapping_and_windows() -> None:
    result = {"oldestBlock": hex(100), "baseFeePerGas": [hex(7), hex(8), hex(9), hex(99)]}
    assert map_fee_history(result, 100, 3) == {100: 7, 101: 8, 102: 9}
    with pytest.raises(MalformedResponse):
        map_fee_history(result, 101, 3)
    with pytest.raises(MalformedResponse):
        map_fee_history(result, 100, 5)
    # Only ranges containing burns are fetched; the last window is clipped to the head.
    assert plan_fee_windows([5_000, 10, 1_033, 1_034, 5_100], 5_500) == [
        (10, 1024),
        (1_034, 1024),
        (5_000, 501),
    ]


def test_select_receipt_sample_is_deterministic_and_stratified() -> None:
    burns = [_burn(1_000 + i, i, TRACKED_BURNER) for i in range(40)]
    burns += [_burn(2_000 + i, 100 + i, OTHER_A) for i in range(30)]
    burns += [_burn(3_000, 200, OTHER_B), _burn(3_000, 200, OTHER_B, log_index=1)]
    first = select_receipt_sample(burns, 24)
    assert first == select_receipt_sample(list(reversed(burns)), 24)
    assert len(first) == len(set(first)) == 24
    tracked = [h for h in first if int(h, 16) < 100]
    assert len(tracked) == 20  # tracked floor
    assert _tx(200) in first  # every burner is represented
    assert _tx(0) in first and _tx(39) in first  # spread covers both ends
    assert first == sorted(first, key=lambda h: int(h, 16))  # burn order
    small = select_receipt_sample(burns[:3] + burns[-2:], 120)
    assert small == [_tx(0), _tx(1), _tx(2), _tx(200)]


def test_coinbase_transfer_ignores_reverted_and_delegatecall() -> None:
    frame = FakeNode(Path(), []).result("debug_traceTransaction", [])
    assert coinbase_transfer_wei(frame, MINER) == 5


def test_validate_rpc_url() -> None:
    assert validate_rpc_url(URL) == URL
    for bad in (
        "http://" + HOST,
        "https://user" + ":pw@" + HOST,
        "https://" + HOST + "/?k=v",
        "https://" + HOST + "/#frag",
        "https:///nohost",
        "https://" + HOST + "/ x",
    ):
        with pytest.raises(ValueError):
            validate_rpc_url(bad)


def test_build_panel_sha256_integrity() -> None:
    panel = build_panel({"schema": "x", "burns": [], "panel_sha256": "stale"})
    body = {k: v for k, v in panel.items() if k != "panel_sha256"}
    assert panel["panel_sha256"] == sha256_hex(canonical_json(body))


# --------------------------------------------------------------------------- collector


def test_full_collection_with_trace_probe(tmp_path: Path) -> None:
    panel, node = _run(tmp_path, lambda out: FakeNode(out, _chain_logs()), probe_trace=True)
    assert panel["fault"] is None
    assert (panel["head_block"], panel["head_block_hash"]) == (HEAD, HEAD_HASH)
    assert (panel["from_block"], panel["to_block"]) == (9_001, HEAD)
    assert node.calls[:4] == ["eth_getBlockByNumber", *["eth_getLogs"] * 3]
    assert node.calls.count("eth_feeHistory") == 1
    assert node.calls[-2:] == ["eth_getBlockByNumber", "debug_traceTransaction"]
    assert len(panel["burns"]) == 27
    first = panel["burns"][0]
    assert first["base_fee_wei"] == str(1_000_000_000 + 9_010)
    assert first["reth_wei"] == str(10**17)
    assert len(panel["receipts"]) == 27
    receipt = panel["receipts"][0]
    assert receipt["priority_fee_wei"] == "7"
    assert receipt["logs"] == [{"address": RETH_ADDRESS, "topic0": TOKENS_BURNED_TOPIC0}]
    assert panel["trace_probe"]["status"] == "supported"
    assert panel["trace_probe"]["coinbase_transfer_wei"] == "5"
    assert panel["requests_used"] == len(node.calls) == len(panel["evidence"])
    out = tmp_path / "panel"
    on_disk = json.loads((out / "panel.json").read_bytes())
    assert on_disk == panel
    body = {k: v for k, v in on_disk.items() if k != "panel_sha256"}
    assert on_disk["panel_sha256"] == sha256_hex(canonical_json(body))
    for item in panel["evidence"]:
        assert sha256_hex((out / item["request_path"]).read_bytes()) == item["request_sha256"]
        assert sha256_hex((out / item["response_path"]).read_bytes()) == item["response_sha256"]
    assert panel["execution_eligible"] is False and panel["release_permitted"] is False


def test_http_429_stops_one_shot_with_partial_panel(tmp_path: Path) -> None:
    panel, node = _run(
        tmp_path,
        lambda out: FakeNode(out, _chain_logs(), fail={("eth_getLogs", 2): (429, b"slow down")}),
    )
    assert panel["fault"] == {"stage": "logs", "error_type": "RateLimited", "detail": "HTTP 429"}
    assert node.calls == ["eth_getBlockByNumber", "eth_getLogs", "eth_getLogs"]
    assert len(panel["burns"]) == 14  # first chunk retained, nothing after the refusal
    assert all(b["base_fee_wei"] is None for b in panel["burns"])
    assert panel["receipts"] == []
    assert panel["requests_used"] == 3
    out = tmp_path / "panel"
    last = panel["evidence"][-1]
    assert last["status_code"] == 429
    assert (out / last["response_path"]).read_bytes() == b"slow down"
    assert last["response_path"] == "rpc/003-eth_getLogs.response"
    assert json.loads((out / "panel.json").read_bytes())["fault"]["error_type"] == "RateLimited"


@pytest.mark.parametrize(
    ("reply", "error_type"),
    [
        ((200, b'{"jsonrpc":"2.0","id":1,"error":{"code":-32000}}'), "JsonRpcError"),
        ((200, b"not json"), "MalformedResponse"),
        ((503, b""), "HttpStatus"),
        ((200, b'{"jsonrpc":"2.0","id":1,"result":{"number":"zz"}}'), "MalformedResponse"),
    ],
)
def test_head_refusals_fault(tmp_path: Path, reply: tuple, error_type: str) -> None:
    panel, node = _run(
        tmp_path,
        lambda out: FakeNode(out, [], fail={("eth_getBlockByNumber", 1): reply}),
    )
    assert panel["fault"]["error_type"] == error_type
    assert panel["fault"]["stage"] == "head"
    assert panel["head_block"] is None and node.calls == ["eth_getBlockByNumber"]


def test_removed_log_from_provider_faults(tmp_path: Path) -> None:
    logs = [_log(9_100, 1, 0, OTHER_A, 1, removed=True)]
    panel, _ = _run(tmp_path, lambda out: FakeNode(out, logs))
    assert panel["fault"]["stage"] == "logs"
    assert panel["fault"]["error_type"] == "MalformedResponse"
    assert panel["burns"] == []


def test_ledger_cap_limits_receipts(tmp_path: Path) -> None:
    # head + 3 logs + 1 feeHistory = 5; cap 10 leaves 5 receipts.
    panel, node = _run(tmp_path, lambda out: FakeNode(out, _chain_logs(), cap=10), max_requests=10)
    assert panel["fault"] is None
    assert len(panel["receipts"]) == 5
    assert panel["requests_used"] == len(node.calls) == 10


def test_trace_probe_unsupported_is_not_a_fault(tmp_path: Path) -> None:
    def refusal(call_id: int) -> tuple[int, bytes]:
        body = {"jsonrpc": "2.0", "id": call_id, "error": {"code": -32601}}
        return 200, json.dumps(body).encode()

    panel, node = _run(
        tmp_path,
        lambda out: FakeNode(out, _chain_logs(), fail={("debug_traceTransaction", 1): refusal}),
        probe_trace=True,
    )
    assert panel["fault"] is None
    assert node.calls[-1] == "debug_traceTransaction"
    assert panel["trace_probe"]["status"] == "unsupported"
    assert panel["trace_probe"]["tx_hash"] == panel["receipts"][0]["tx_hash"]
    assert panel["trace_probe"]["coinbase_transfer_wei"] is None
    assert panel["trace_probe"]["detail"] == "JsonRpcError: code -32601"


def test_refuses_existing_panel_dir_and_ledger(tmp_path: Path) -> None:
    out = tmp_path / "panel"
    out.mkdir()
    (out / "panel.json").write_bytes(b"{}")
    with pytest.raises(FileExistsError):
        collect(out, rpc_url=URL, http_post=FakeNode(out, []))
    assert sorted(p.name for p in out.iterdir()) == ["panel.json"]
    other = tmp_path / "ledger-only"
    other.mkdir()
    (other / LEDGER_NAME).write_bytes(b"")
    assert main(["--out", str(other), "--rpc-url", URL], http_post=FakeNode(other, [])) == 2
    assert (other / LEDGER_NAME).read_bytes() == b""


def test_cli_rejects_bad_url_without_creating_output(tmp_path: Path) -> None:
    out = tmp_path / "panel"
    assert main(["--out", str(out), "--rpc-url", "http://" + HOST]) == 2
    assert not out.exists()


# --------------------------------------------------------------------------- floats and resume


class FloatFeeNode(FakeNode):
    """Provider that returns spec-standard float `gasUsedRatio` in eth_feeHistory."""

    def result(self, method: str, params: list) -> object:
        result = super().result(method, params)
        if method == "eth_feeHistory":
            assert isinstance(result, dict)
            count = int(params[0], 16)
            return {**result, "gasUsedRatio": [0.5] * count}
        return result


def test_fee_history_float_gas_used_ratio_is_accepted(tmp_path: Path) -> None:
    panel, _ = _run(tmp_path, lambda out: FloatFeeNode(out, _chain_logs()))
    assert panel["fault"] is None
    assert all(b["base_fee_wei"] is not None for b in panel["burns"])


def test_floats_outside_fee_history_still_fault(tmp_path: Path) -> None:
    reply = (200, b'{"jsonrpc":"2.0","id":1,"result":{"number":0.5}}')
    panel, _ = _run(
        tmp_path, lambda out: FakeNode(out, [], fail={("eth_getBlockByNumber", 1): reply})
    )
    assert panel["fault"]["error_type"] == "MalformedResponse"


def _faulted_at_fee_history(tmp_path: Path) -> tuple[Path, FakeNode, dict]:
    error = (200, b'{"jsonrpc":"2.0","id":5,"error":{"code":-32000}}')
    panel, node = _run(
        tmp_path,
        lambda out: FakeNode(out, _chain_logs(), fail={("eth_feeHistory", 1): error}),
    )
    assert panel["fault"]["stage"] == "fee_history"
    return tmp_path / "panel", node, panel


def test_resume_replays_retained_bytes_on_original_ledger(tmp_path: Path) -> None:
    out, first_node, first = _faulted_at_fee_history(tmp_path)
    resumed_node = FakeNode(out, _chain_logs())
    resumed_node.calls = list(first_node.calls)  # ledger already holds these reservations
    panel = collect(
        out,
        rpc_url=URL,
        lookback_blocks=1_000,
        logs_chunk_blocks=400,
        min_interval_ms=0,
        http_post=resumed_node,
        sleep=lambda _: None,
        resume=True,
    )
    new_calls = resumed_node.calls[len(first_node.calls) :]
    assert "eth_getLogs" not in new_calls and new_calls[0] == "eth_feeHistory"
    assert panel["fault"] is None
    assert len(panel["burns"]) == 27 and len(panel["receipts"]) == 27
    assert panel["requests_used"] == len(resumed_node.calls)
    ids = [item["id"] for item in panel["evidence"]]
    assert ids == list(range(1, len(ids) + 1))
    assert len(ids) == panel["requests_used"]
    archived = json.loads((out / "panel.attempt-1.json").read_bytes())
    assert archived["panel_sha256"] == first["panel_sha256"]
    resume_log = json.loads((out / "resume-1.json").read_bytes())
    assert resume_log["previous_fault"]["stage"] == "fee_history"
    assert resume_log["replayable_responses"] == 4  # head + 3 log chunks, not the error


def test_resume_refuses_tampered_or_mismatched_runs(tmp_path: Path) -> None:
    out, _, first = _faulted_at_fee_history(tmp_path)
    common = {"min_interval_ms": 0, "sleep": lambda _: None, "resume": True}
    with pytest.raises(ValueError, match="rpc-url"):
        collect(
            out, rpc_url="https://other" + ".invalid/rpc", http_post=FakeNode(out, []), **common
        )
    tampered = out / first["evidence"][1]["response_path"]
    tampered.write_bytes(tampered.read_bytes() + b" ")
    with pytest.raises(ValueError, match="do not verify"):
        collect(out, rpc_url=URL, http_post=FakeNode(out, []), **common)
    with pytest.raises(FileNotFoundError):
        collect(tmp_path / "missing", rpc_url=URL, http_post=FakeNode(out, []), **common)


def test_resume_refuses_completed_run(tmp_path: Path) -> None:
    panel, _ = _run(tmp_path, lambda out: FakeNode(out, _chain_logs()))
    assert panel["fault"] is None
    out = tmp_path / "panel"
    with pytest.raises(ValueError, match="nothing to resume"):
        collect(out, rpc_url=URL, http_post=FakeNode(out, []), resume=True, min_interval_ms=0)


# --------------------------------------------------------------------------- explicit windows


def _window_run(tmp_path: Path, **kwargs: Any) -> tuple[dict, FakeNode]:
    options = {"lookback_blocks": None, **kwargs}
    return _run(tmp_path, lambda out: FakeNode(out, _chain_logs()), **options)


def test_explicit_window_to_latest_pins_head(tmp_path: Path) -> None:
    panel, node = _window_run(tmp_path, from_block=9_400)
    assert panel["fault"] is None
    assert (panel["from_block"], panel["to_block"], panel["head_block"]) == (9_400, HEAD, HEAD)
    assert node.calls.count("eth_getLogs") == 2  # 9400-9799, 9800-10000
    assert {b["block_number"] for b in panel["burns"]} >= {9_500, 9_990}
    assert all(b["block_number"] >= 9_400 for b in panel["burns"])


def test_explicit_closed_window(tmp_path: Path) -> None:
    panel, _ = _window_run(tmp_path, from_block=9_000, to_block=9_500)
    assert panel["fault"] is None
    assert (panel["from_block"], panel["to_block"], panel["head_block"]) == (9_000, 9_500, HEAD)
    assert max(b["block_number"] for b in panel["burns"]) == 9_500
    assert all(b["base_fee_wei"] is not None for b in panel["burns"])


def test_confirmations_and_max_window_slice(tmp_path: Path) -> None:
    panel, _ = _window_run(tmp_path, from_block=9_000, confirmations=12, max_window_blocks=300)
    assert (panel["from_block"], panel["to_block"]) == (9_000, 9_299)
    other, _ = _window_run(tmp_path / "b", from_block=9_900, confirmations=12)
    assert (other["from_block"], other["to_block"], other["head_block"]) == (9_900, 9_988, HEAD)


@pytest.mark.parametrize(
    ("window", "error_type"),
    [
        ({"from_block": HEAD + 1}, "WindowAheadOfHead"),
        ({"from_block": HEAD - 5, "confirmations": 10}, "WindowAheadOfHead"),
        ({"from_block": 9_000, "to_block": HEAD + 1}, "WindowBeyondHead"),
    ],
)
def test_window_beyond_head_faults_after_one_request(
    tmp_path: Path, window: dict, error_type: str
) -> None:
    panel, node = _window_run(tmp_path, **window)
    assert panel["fault"]["stage"] == "window"
    assert panel["fault"]["error_type"] == error_type
    assert node.calls == ["eth_getBlockByNumber"] and panel["head_block"] == HEAD
    assert panel["from_block"] is None and panel["burns"] == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"lookback_blocks": 10, "from_block": 1},
        {"lookback_blocks": None, "to_block": 5},
        {"lookback_blocks": None, "from_block": 10, "to_block": 9},
        {"lookback_blocks": None, "from_block": 0, "to_block": 1_000_000},
        {"lookback_blocks": None, "from_block": -1},
        {"lookback_blocks": None, "from_block": 1, "max_window_blocks": 0},
    ],
)
def test_invalid_windows_refused_before_io(tmp_path: Path, kwargs: dict) -> None:
    out = tmp_path / "panel"
    with pytest.raises(ValueError):
        collect(out, rpc_url=URL, http_post=FakeNode(out, []), **kwargs)
    assert not out.exists()


def test_cli_window_flags(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "panel"
    argv = ["--out", str(out), "--rpc-url", URL, "--min-interval-ms", "0"]
    code = main([*argv, "--from-block", "9000", "--to-block", "9500"], http_post=FakeNode(out, []))
    assert code == 0
    summary = json.loads(capsys.readouterr().out)
    assert json.loads((out / "panel.json").read_bytes())["to_block"] == 9_500
    assert summary["fault"] is None
    latest = tmp_path / "latest"
    node = FakeNode(latest, [])
    args = ["--out", str(latest), "--rpc-url", URL, "--min-interval-ms", "0"]
    assert main([*args, "--from-block", "9990", "--to-block", "latest"], http_post=node) == 0
    assert json.loads((latest / "panel.json").read_bytes())["to_block"] == HEAD
    for bad in (
        ["--lookback-blocks", "5", "--from-block", "1"],
        ["--lookback-blocks", "5", "--to-block", "latest"],
        ["--to-block", "9"],
        ["--to-block", "latest"],
        ["--from-block", "1", "--to-block", "soon"],
    ):
        with pytest.raises(SystemExit):
            main(["--out", str(tmp_path / "bad"), "--rpc-url", URL, *bad])
    assert not (tmp_path / "bad").exists()


def test_latest_window_rejects_over_one_million_blocks_unless_sliced(tmp_path: Path) -> None:
    huge_head = 1_500_000

    class HugeHeadNode(FakeNode):
        def result(self, method: str, params: list) -> object:
            if method == "eth_getBlockByNumber" and params[0] == "latest":
                return {"number": hex(huge_head), "hash": HEAD_HASH, "miner": MINER}
            return super().result(method, params)

    out_big = tmp_path / "too-big"
    panel = collect(
        out_big,
        rpc_url=URL,
        from_block=0,
        to_block="latest",
        min_interval_ms=0,
        http_post=HugeHeadNode(out_big, []),
        sleep=lambda _: None,
    )
    assert panel["fault"] is not None
    assert (panel["fault"]["stage"], panel["fault"]["error_type"]) == ("window", "WindowTooLarge")

    out_sliced = tmp_path / "sliced"
    sliced = collect(
        out_sliced,
        rpc_url=URL,
        from_block=0,
        to_block="latest",
        max_window_blocks=300,
        logs_chunk_blocks=300,
        min_interval_ms=0,
        http_post=HugeHeadNode(out_sliced, []),
        sleep=lambda _: None,
    )
    assert sliced["fault"] is None
    assert (sliced["from_block"], sliced["to_block"], sliced["head_block"]) == (0, 299, huge_head)
