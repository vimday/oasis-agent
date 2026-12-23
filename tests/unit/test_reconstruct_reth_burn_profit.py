"""Offline unit tests for scripts/reconstruct_reth_burn_profit.py (synthetic transports only)."""

import json
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import decode as abi_decode
from eth_abi.abi import encode as abi_encode

from oasis_agent.fastpath.burn_competition import (
    BURN_PANEL_SCHEMA,
    RETH_TOKEN,
    TOKENS_BURNED_TOPIC0,
    WETH,
    BurnerClass,
    load_burn_panel,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts.reconstruct_reth_burn_profit import (
    COST_BASIS_BUY,
    COST_BASIS_INVENTORY,
    LEDGER_NAME,
    MULTICALL3,
    POOLS,
    PROFIT_NAME,
    SCHEMA,
    SEL_AGGREGATE3,
    SUBCALLS_PER_BLOCK,
    MalformedResponse,
    ReconstructionFault,
    block_subcalls,
    buy_cost_wei,
    compute_aggregates,
    decode_aggregate3,
    effective_cost_wad,
    encode_aggregate3,
    main,
    parse_block_state,
    reconstruct,
    select_best_pool,
    select_blocks,
    spot_rate_wad,
)

TRACKED = "0x000000003f645570b6f04a9db0f0623c96a2b081"
ATOMIC = "0x" + "a1" * 20
OTHER = "0x" + "b2" * 20
HOST = "example" + ".invalid"
URL = "https://" + HOST + "/rpc"
FROM_BLOCK, TO_BLOCK = 1_000, 2_000
Q96 = 1 << 96
WAD = 10**18
POOL_A, POOL_B = POOLS[0][0], POOLS[1][0]


def _tx(n: int) -> str:
    return "0x" + f"{n:064x}"


def _word(value: int) -> bytes:
    return value.to_bytes(32, "big")


def _int_word(value: int) -> bytes:
    return value.to_bytes(32, "big", signed=True)


def _address_word(address: str) -> bytes:
    return bytes(12) + bytes.fromhex(address[2:])


# --------------------------------------------------------------------------- synthetic panel


def _burn(block: int, tx_n: int, burner: str, reth: int, log_index: int = 0, fee: int = 10**8):
    return {
        "block_number": block,
        "tx_hash": _tx(tx_n),
        "tx_index": 0,
        "log_index": log_index,
        "burner": burner,
        "reth_wei": str(reth),
        "eth_wei": str(reth * 11 // 10),
        "base_fee_wei": str(fee),
    }


def _receipt(block: int, tx_n: int, burner: str, *, atomic: bool, gas: int, price: int) -> dict:
    logs = [{"address": RETH_TOKEN, "topic0": TOKENS_BURNED_TOPIC0}]
    if atomic:
        logs.insert(0, {"address": WETH, "topic0": "0x" + "dd" * 32})
    return {
        "tx_hash": _tx(tx_n),
        "block_number": block,
        "status": 1,
        "from": burner,
        "to": "0x" + "c0" * 20,
        "gas_used": gas,
        "effective_gas_price_wei": str(price),
        "base_fee_wei": str(10**8),
        "priority_fee_wei": str(price - 10**8),
        "logs": logs,
    }


def _panel_dict(burns: list[dict], receipts: list[dict], trace: dict | None = None) -> dict:
    body = {
        "schema": BURN_PANEL_SCHEMA,
        "chain_id": 1,
        "source": URL,
        "head_block": TO_BLOCK,
        "head_block_hash": "0x" + "ab" * 32,
        "from_block": FROM_BLOCK,
        "to_block": TO_BLOCK,
        "retrieved_at": "2026-12-23T00:00:00Z",
        "requests_used": 1,
        "rpc_cost_usd": "0",
        "fault": None,
        "tracked_burner": TRACKED,
        "burns": burns,
        "receipts": receipts,
        "trace_probe": trace
        or {"status": "skipped", "tx_hash": None, "coinbase_transfer_wei": None, "detail": "x"},
        "evidence": [],
        "execution_eligible": False,
        "release_permitted": False,
    }
    body["panel_sha256"] = sha256_hex(canonical_json(body))
    return body


def _default_panel() -> dict:
    burns = [
        _burn(1_010, 1, TRACKED, 10**16),  # inventory, receipt, traced
        _burn(1_020, 2, ATOMIC, 3 * 10**17, log_index=1),  # two burns in one atomic tx
        _burn(1_020, 2, ATOMIC, 10**17, log_index=4),
        _burn(1_030, 3, OTHER, 5 * 10**18, fee=5 * 10**8),
        _burn(1_040, 4, TRACKED, 2 * 10**16),
        _burn(1_050, 5, OTHER, 10**15, fee=10**7),
    ]
    receipts = [
        _receipt(1_010, 1, TRACKED, atomic=False, gas=200_000, price=10**8),
        _receipt(1_020, 2, ATOMIC, atomic=True, gas=300_000, price=2 * 10**8),
    ]
    trace = {
        "status": "supported",
        "tx_hash": _tx(1),
        "coinbase_transfer_wei": "7000",
        "detail": "callTracer supported",
    }
    return _panel_dict(burns, receipts, trace)


def _write_panel(tmp_path: Path, panel: dict | None = None) -> Path:
    path = tmp_path / "panel.json"
    path.write_bytes(canonical_json(panel or _default_panel()))
    return path


# --------------------------------------------------------------------------- synthetic node


def _returns(pre_block: int, **over: Any) -> list[tuple[bool, bytes]]:
    sqrt = over.get("sqrt", {POOL_A: Q96 * 105 // 100, POOL_B: Q96 * 104 // 100})
    liquidity = over.get("liquidity", {POOL_A: 10**21, POOL_B: 10**22})
    token0 = over.get("token0", RETH_TOKEN)
    reported = over.get("block_number", pre_block)
    items: list[tuple[bool, bytes]] = [
        (True, _word(reported)),
        (True, _word(0xFEED + pre_block)),
        (True, _word(over.get("rate", 1_130_000_000_000_000_000))),
    ]
    for address, fee in POOLS:
        slot0 = _word(sqrt[address]) + _int_word(-5) + _word(0) * 5
        items += [
            (True, _address_word(token0)),
            (True, _address_word(WETH)),
            (True, _word(over.get("fee", {}).get(address, fee))),
            (True, slot0),
            (True, _word(liquidity[address])),
        ]
    for index in over.get("failed_subcalls", ()):
        items[index] = (False, b"")
    return items


def _encode_returns(items: list[tuple[bool, bytes]]) -> str:
    return "0x" + abi_encode(["(bool,bytes)[]"], [items]).hex()


class FakeNode:
    """Synthetic JSON-RPC node; asserts each request was reserved on the ledger before I/O."""

    def __init__(self, out_dir: Path, *, fail: dict | None = None, cap: int = 300, **over: Any):
        self.out_dir, self.fail, self.over = out_dir, fail or {}, over
        self.calls: list[tuple[str, list]] = []
        self.policy = (BudgetPolicy("drpc", cap, 0),)
        self.reserved_before = 0

    def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
        assert url == URL
        request = json.loads(body)
        method, params, call_id = request["method"], request["params"], request["id"]
        self.calls.append((method, params))
        with RpcBudget(self.out_dir / LEDGER_NAME, self.policy, read_only=True) as budget:
            assert budget.counts()["drpc"] == self.reserved_before + len(self.calls)
        override = self.fail.get(len(self.calls))
        if override is not None:
            return override
        if method == "eth_chainId":
            result: object = self.over.get("chain", "0x1")
        else:
            assert method == "eth_call"
            call, tag = params
            assert call["to"] == MULTICALL3
            data = bytes.fromhex(call["data"][2:])
            assert data[:4] == SEL_AGGREGATE3
            (subcalls,) = abi_decode(["(address,bool,bytes)[]"], data[4:])
            assert len(subcalls) == SUBCALLS_PER_BLOCK and all(s[1] for s in subcalls)
            pre_block = int(tag, 16)
            assert int.from_bytes(subcalls[1][2][4:], "big") == pre_block - 1
            result = _encode_returns(_returns(pre_block, **self.over))
        return 200, json.dumps({"jsonrpc": "2.0", "id": call_id, "result": result}).encode()


def _run(tmp_path: Path, node: FakeNode | None = None, **kwargs: Any) -> tuple[dict, FakeNode]:
    out = tmp_path / "out"
    node = node or FakeNode(out)
    profit = reconstruct(
        _write_panel(tmp_path),
        out,
        rpc_url=URL,
        min_interval_ms=0,
        http_post=node,
        sleep=lambda _: None,
        **kwargs,
    )
    return profit, node


# --------------------------------------------------------------------------- price math


def test_spot_rate_and_effective_cost_exact_values() -> None:
    assert spot_rate_wad(Q96) == WAD
    assert effective_cost_wad(Q96, 0) == WAD
    # 1e24 / 999900 = 1000100010001000100.01... -> ceil
    assert effective_cost_wad(Q96, 100) == 1_000_100_010_001_000_101
    assert effective_cost_wad(Q96, 500) == 1_000_500_250_125_062_532
    sqrt = Q96 * 105 // 100
    exact = Fraction(sqrt * sqrt * WAD, 1 << 192)
    assert spot_rate_wad(sqrt) == exact.numerator // exact.denominator
    cost = exact * 1_000_000 / 999_500
    assert effective_cost_wad(sqrt, 500) == -(-cost.numerator // cost.denominator)
    assert effective_cost_wad(sqrt, 500) > spot_rate_wad(sqrt)
    for bad in (0, 1 << 160, -1):
        with pytest.raises(ValueError):
            spot_rate_wad(bad)
    with pytest.raises(ValueError):
        effective_cost_wad(Q96, 1_000_000)


def test_buy_cost_ceils_and_best_pool_prefers_lowest_cost_with_liquidity() -> None:
    assert buy_cost_wei(3, WAD // 3 + 1) == 2  # 3 * 333..334 / 1e18 = 1.000...002 -> 2
    assert buy_cost_wei(10**18, WAD) == WAD
    assert buy_cost_wei(0, WAD) == 0
    with pytest.raises(ValueError):
        buy_cost_wei(1, 0)
    a = {"address": "a", "liquidity": 1, "effective_cost_wad": 10}
    b = {"address": "b", "liquidity": 1, "effective_cost_wad": 9}
    dry = {"address": "c", "liquidity": 0, "effective_cost_wad": 1}
    assert select_best_pool([a, b, dry]) is b
    assert select_best_pool([a, {**b, "effective_cost_wad": 10}]) is a  # tie keeps earlier
    assert select_best_pool([dry]) is None


# --------------------------------------------------------------------------- selection


def test_block_selection_is_deterministic_and_receipt_blocks_first() -> None:
    burns = [_burn(1_000 + i, i, TRACKED if i % 3 == 0 else OTHER, 10**16) for i in range(1, 61)]
    receipts = [
        _receipt(1_000 + i, i, burns[i - 1]["burner"], atomic=False, gas=1, price=10**8)
        for i in (7, 50)
    ]
    panel = load_burn_panel(_panel_dict(burns, receipts))
    chosen = select_blocks(panel, 10)
    assert chosen == select_blocks(panel, 10) == sorted(chosen)
    assert len(chosen) == 10 and {1_007, 1_050} <= set(chosen)
    tracked_blocks = {1_000 + i for i in range(1, 61) if i % 3 == 0}
    picked_tracked = len(set(chosen) & tracked_blocks - {1_007, 1_050})
    assert picked_tracked == 4  # (10 - 2 receipt blocks) split evenly
    assert select_blocks(panel, 1) == [1_007]  # receipt blocks alone exceed the cap
    assert len(select_blocks(panel, 1_000)) == 60
    only_tracked = load_burn_panel(_panel_dict([b for b in burns if b["burner"] == TRACKED], []))
    assert len(select_blocks(only_tracked, 8)) == 8  # shortfall in one stratum refilled


# --------------------------------------------------------------------------- multicall codec


def test_multicall_encode_decode_and_state_parse() -> None:
    calls = block_subcalls(1_009)
    data = encode_aggregate3(calls)
    assert data.startswith("0x" + SEL_AGGREGATE3.hex())
    returns = decode_aggregate3(_encode_returns(_returns(1_009)), len(calls))
    state = parse_block_state(1_010, returns)
    assert state["pre_state_block"] == 1_009 and state["best_pool"] == POOL_B
    assert state["pools"][0]["tick"] == -5 and state["pools"][1]["fee_pips"] == 500
    assert state["exchange_rate_wad"] == 1_130_000_000_000_000_000


@pytest.mark.parametrize(
    ("result", "expected"),
    [("0x", MalformedResponse), ("0xzz", MalformedResponse), (123, MalformedResponse)],
)
def test_decode_rejects_malformed(result: object, expected: type) -> None:
    with pytest.raises(expected):
        decode_aggregate3(result, SUBCALLS_PER_BLOCK)


def test_decode_subcall_failure_and_count_mismatch() -> None:
    with pytest.raises(ReconstructionFault) as info:
        decode_aggregate3(_encode_returns(_returns(5, failed_subcalls=(4,))), SUBCALLS_PER_BLOCK)
    assert info.value.error_type == "SubcallFailed"
    with pytest.raises(MalformedResponse):
        decode_aggregate3(_encode_returns(_returns(5)), SUBCALLS_PER_BLOCK + 1)


@pytest.mark.parametrize(
    ("over", "error_type"),
    [
        ({"block_number": 1_010}, "BlockNumberMismatch"),
        ({"token0": WETH}, "PoolTokenMismatch"),
        ({"fee": {POOL_A: 3000}}, "PoolFeeMismatch"),
    ],
)
def test_parse_block_state_assertions(over: dict, error_type: str) -> None:
    returns = decode_aggregate3(_encode_returns(_returns(1_009, **over)), SUBCALLS_PER_BLOCK)
    with pytest.raises(ReconstructionFault) as info:
        parse_block_state(1_010, returns)
    assert info.value.error_type == error_type


def test_parse_block_state_rejects_zero_price_and_bad_widths() -> None:
    zero = _returns(9, sqrt={POOL_A: 0, POOL_B: Q96})
    with pytest.raises(MalformedResponse):
        parse_block_state(10, [d for _, d in zero])
    items = [d for _, d in _returns(9)]
    items[2] = items[2] + b"\x00"
    with pytest.raises(MalformedResponse):
        parse_block_state(10, items)


# --------------------------------------------------------------------------- end to end


def test_full_reconstruction_rows_and_aggregates(tmp_path: Path) -> None:
    profit, node = _run(tmp_path)
    assert profit["schema"] == SCHEMA and profit["fault"] is None
    assert profit["execution_eligible"] is False and profit["release_permitted"] is False
    body = {k: v for k, v in profit.items() if k != "profit_sha256"}
    assert profit["profit_sha256"] == sha256_hex(canonical_json(body))
    assert json.loads((tmp_path / "out" / PROFIT_NAME).read_bytes()) == profit
    assert [m for m, _ in node.calls] == ["eth_chainId"] + ["eth_call"] * 5
    assert [p[1] for m, p in node.calls[1:]] == [hex(b - 1) for b in profit["selected_blocks"]]
    assert profit["requests_used"] == 6 and len(profit["evidence"]) == 6
    assert profit["window"]["fetched_blocks"] == 5 and len(profit["burns"]) == 6

    cost = effective_cost_wad(Q96 * 104 // 100, 500)
    rows = {(r["tx_hash"], r["log_index"]): r for r in profit["burns"]}
    inv = rows[(_tx(1), 0)]
    buy = -(-(10**16 * cost) // WAD)
    gross = 11 * 10**15 - buy
    assert inv["class"] == BurnerClass.INVENTORY_LIKE.value
    assert inv["cost_basis"] == COST_BASIS_INVENTORY and inv["best_pool"] == POOL_B
    assert inv["buy_cost_wei"] == str(buy) and inv["gross_spread_upper_wei"] == str(gross)
    assert inv["gas_cost_wei"] == str(200_000 * 10**8) and inv["coinbase_transfer_wei"] == "7000"
    assert inv["net_before_bribe_upper_wei"] == str(gross - 200_000 * 10**8 - 7000)

    first, second = rows[(_tx(2), 1)], rows[(_tx(2), 4)]
    assert first["class"] == "atomic_like" and first["cost_basis"] == COST_BASIS_BUY
    total_gas = 300_000 * 2 * 10**8
    assert first["gas_cost_wei"] == str(-(-(total_gas * 3) // 4))
    assert second["gas_cost_wei"] == str(-(-(total_gas * 1) // 4))
    assert first["tx_burn_count"] == 2 and first["coinbase_transfer_wei"] is None
    unknown = rows[(_tx(3), 0)]
    assert unknown["class"] == "unknown" and unknown["gas_cost_wei"] is None
    assert unknown["net_before_bribe_upper_wei"] is None
    assert unknown["base_fee_band"] == "0.4-0.8gwei" and unknown["size_bucket"] == "1-10reth"

    agg = profit["aggregates"]
    assert agg["all"]["n"] == 6 and agg["all"]["net_known_n"] == 3
    assert agg["by_class"]["inventory_like"]["n"] == 2
    assert agg["by_size_bucket"]["0-0.01reth"]["n"] == 1
    assert agg["by_base_fee_band"]["0-0.05gwei"]["n"] == 1


def test_aggregates_integer_medians_and_nonpositive_share() -> None:
    def row(gross: int | None, net: int | None, cls: str = "unknown") -> dict:
        return {
            "class": cls,
            "base_fee_band": None,
            "size_bucket": "0-0.01reth",
            "gross_spread_upper_wei": None if gross is None else str(gross),
            "net_before_bribe_upper_wei": None if net is None else str(net),
        }

    agg = compute_aggregates(
        [row(-5, -9), row(0, None), row(10, 4), row(20, None), row(None, None)]
    )
    seg = agg["all"]
    assert seg["n"] == 5 and seg["n_priced"] == 4
    assert seg["gross_upper_sum_wei"] == "25" and seg["gross_upper_median_wei"] == "0"
    assert seg["gross_nonpositive"] == {"numerator": 2, "denominator": 4, "share_bps": 5000}
    assert seg["net_known_n"] == 2 and seg["net_upper_median_wei"] == "-9"
    assert agg["by_base_fee_band"]["unknown"]["n"] == 5
    assert agg["by_class"]["atomic_like"]["gross_upper_median_wei"] is None


def test_http_429_stops_one_shot_with_partial_profit(tmp_path: Path) -> None:
    out = tmp_path / "out"
    node = FakeNode(out, fail={3: (429, b"")})
    profit, _ = _run(tmp_path, node)
    assert profit["fault"] == {
        "stage": f"pre_state:{profit['selected_blocks'][1]}",
        "error_type": "RateLimited",
        "detail": "HTTP 429",
    }
    assert len(node.calls) == 3 and profit["requests_used"] == 3
    assert profit["window"]["fetched_blocks"] == 1 and profit["evidence"][-1]["status_code"] == 429


@pytest.mark.parametrize(
    ("node_kwargs", "error_type"),
    [
        ({"fail": {2: (200, b'{"jsonrpc":"2.0","id":2,"error":{"code":-32000}}')}}, "JsonRpcError"),
        ({"fail": {2: (500, b"")}}, "HttpStatus"),
        ({"fail": {2: (200, b'{"jsonrpc":"2.0","id":2,"result":1.5}')}}, "MalformedResponse"),
        ({"fail": {2: (200, b'{"jsonrpc":"2.0","id":2,"result":"0x"}')}}, "MalformedResponse"),
        ({"failed_subcalls": (6,)}, "SubcallFailed"),
        ({"block_number": 7}, "BlockNumberMismatch"),
        ({"token0": WETH}, "PoolTokenMismatch"),
        ({"chain": "0x2"}, "ChainIdMismatch"),
    ],
)
def test_faults_are_one_shot(tmp_path: Path, node_kwargs: dict, error_type: str) -> None:
    node = FakeNode(tmp_path / "out", **node_kwargs)
    profit, _ = _run(tmp_path, node)
    assert profit["fault"]["error_type"] == error_type
    assert len(node.calls) == profit["requests_used"] <= 2
    assert profit["burns"] == [] and profit["window"]["fetched_blocks"] == 0


def test_request_plan_must_fit_the_ledger_cap(tmp_path: Path) -> None:
    out = tmp_path / "out"
    node = FakeNode(out, cap=3)
    profit, _ = _run(tmp_path, node, max_requests=3, max_blocks=2)
    assert profit["fault"] is None and len(node.calls) == 3
    with pytest.raises(ValueError, match="exceeds max_requests"):
        _run(tmp_path, FakeNode(tmp_path / "x"), max_requests=3, max_blocks=3)


def test_refuses_existing_out_dir_and_faulted_panel(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "stray").write_text("x")
    with pytest.raises(FileExistsError):
        _run(tmp_path, FakeNode(out))
    bad = _default_panel()
    bad["fault"] = {"stage": "logs", "error_type": "RateLimited", "detail": "HTTP 429"}
    bad["panel_sha256"] = sha256_hex(
        canonical_json({k: v for k, v in bad.items() if k != "panel_sha256"})
    )
    with pytest.raises(ValueError, match="collector fault"):
        reconstruct(_write_panel(tmp_path, bad), tmp_path / "new", rpc_url=URL, http_post=None)
    assert not (tmp_path / "new").exists()


def test_cli_rejects_bad_url_without_creating_output(tmp_path: Path) -> None:
    out = tmp_path / "out"
    code = main(
        ["--panel", str(_write_panel(tmp_path)), "--out", str(out), "--rpc-url", "http://x.invalid"]
    )
    assert code == 2 and not out.exists()


def test_resume_replays_retained_bytes_on_original_ledger(tmp_path: Path) -> None:
    out = tmp_path / "out"
    first = FakeNode(out, fail={4: (429, b"")})
    profit, _ = _run(tmp_path, first)
    assert profit["fault"]["error_type"] == "RateLimited" and profit["requests_used"] == 4

    second = FakeNode(out)
    second.reserved_before = 4
    resumed, _ = _run(tmp_path, second, resume=True)
    assert resumed["fault"] is None and resumed["replayed_responses"] == 3
    assert [m for m, _ in second.calls] == ["eth_call"] * 3  # blocks 3..5 only
    assert resumed["requests_used"] == 7 and len(resumed["evidence"]) == 7
    assert [e["id"] for e in resumed["evidence"]] == list(range(1, 8))
    assert resumed["window"]["fetched_blocks"] == 5
    assert (out / "profit.attempt-1.json").exists() and (out / "resume-1.json").exists()
    (tmp_path / "fresh").mkdir()
    full, _ = _run(tmp_path / "fresh")
    assert full["burns"] == resumed["burns"] and full["aggregates"] == resumed["aggregates"]


def test_resume_refuses_tampered_completed_or_mismatched_runs(tmp_path: Path) -> None:
    out = tmp_path / "out"
    _run(tmp_path, FakeNode(out, fail={3: (429, b"")}))
    request = out / "rpc" / "002-eth_call.response"
    original = request.read_bytes()
    request.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="do not verify"):
        _run(tmp_path, FakeNode(out), resume=True)
    request.write_bytes(original)
    with pytest.raises(ValueError, match="rpc-url"):
        reconstruct(_write_panel(tmp_path), out, rpc_url="https://other.invalid/", resume=True)
    with pytest.raises(ValueError, match="policy changed"):
        _run(tmp_path, FakeNode(out), resume=True, max_requests=299)
    done = tmp_path / "done"
    done.mkdir()
    _run(done)
    with pytest.raises(ValueError, match="nothing to resume"):
        _run(done, FakeNode(done / "out"), resume=True)
