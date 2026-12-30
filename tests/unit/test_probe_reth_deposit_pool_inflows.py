"""Unit tests for the read-only RocketDepositPool.DepositReceived 0d shadow probe."""

import copy
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts import collect_reth_burn_panel as burn_panel_mod
from scripts import probe_reth_deposit_pool_inflows as probe_mod
from scripts.probe_reth_deposit_pool_inflows import (
    DEPOSIT_POOL_STORAGE_KEY,
    DEPOSIT_RECEIVED_TOPIC0,
    PROBE_SCHEMA,
    RETH_TOKEN_ADDRESS,
    ROCKET_STORAGE_ADDRESS,
    SEL_GET_ADDRESS,
    SEL_GET_BALANCE,
    SEL_GET_EXCESS_BALANCE,
    SEL_GET_EXCHANGE_RATE,
    SEL_GET_TOTAL_COLLATERAL,
    SOURCE_ALIAS,
    TOKENS_BURNED_TOPIC0,
    ZERO_ADDRESS,
    ProbeFault,
    analyze_deposit_burn_pairing,
    compute_max_burnable_reth_wei,
    main,
    redact_rpc_url,
    render_reth_deposit_pool_probe_markdown,
    run_deposit_pool_probe,
    seal_probe_report,
    verify_reth_deposit_pool_probe_report,
)

LIVE_DEPOSIT_POOL = "0xce15294273cfb9d9b628f4d61636623decdf4fdc"
WAD = 10**18


def _assert_no_floats(value: object, path: str = "$") -> None:
    assert not isinstance(value, float), f"float found at {path}"
    if isinstance(value, Mapping):
        for k, v in value.items():
            assert not isinstance(k, float), f"float key at {path}"
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(value, list | tuple):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _word32(value: int) -> str:
    return "0x" + f"{value:064x}"


def _addr_word32(address: str) -> str:
    return "0x" + "0" * 24 + address.lower().removeprefix("0x")


def _block_hash(block_number: int) -> str:
    return "0x" + sha256_hex(f"block-{block_number}".encode())


def _tx_hash(label: str) -> str:
    return "0x" + sha256_hex(f"tx-{label}".encode())


def _make_deposit_log(
    *,
    block_number: int,
    tx_index: int,
    log_index: int,
    from_addr: str,
    amount_eth_wei: int,
    event_time: int = 1_795_000_000,
    pool_address: str = LIVE_DEPOSIT_POOL,
    block_hash: str | None = None,
    tx_hash: str | None = None,
    removed: bool = False,
) -> dict[str, Any]:
    return {
        "address": pool_address,
        "topics": [DEPOSIT_RECEIVED_TOPIC0, _addr_word32(from_addr)],
        "data": "0x" + f"{amount_eth_wei:064x}{event_time:064x}",
        "blockNumber": hex(block_number),
        "blockHash": block_hash or _block_hash(block_number),
        "transactionHash": tx_hash or _tx_hash(f"dep-{block_number}-{tx_index}-{log_index}"),
        "transactionIndex": hex(tx_index),
        "logIndex": hex(log_index),
        "removed": removed,
    }


def _make_burn_log(
    *,
    block_number: int,
    tx_index: int,
    log_index: int,
    burner: str,
    reth_wei: int,
    eth_wei: int,
    event_time: int = 1_795_000_012,
    block_hash: str | None = None,
    tx_hash: str | None = None,
    removed: bool = False,
) -> dict[str, Any]:
    return {
        "address": RETH_TOKEN_ADDRESS,
        "topics": [TOKENS_BURNED_TOPIC0, _addr_word32(burner)],
        "data": "0x" + f"{reth_wei:064x}{eth_wei:064x}{event_time:064x}",
        "blockNumber": hex(block_number),
        "blockHash": block_hash or _block_hash(block_number),
        "transactionHash": tx_hash or _tx_hash(f"burn-{block_number}-{tx_index}-{log_index}"),
        "transactionIndex": hex(tx_index),
        "logIndex": hex(log_index),
        "removed": removed,
    }


class _MockRpcTransport:
    """Deterministic in-memory JSON-RPC transport for Ethereum Mainnet probe tests."""

    def __init__(
        self,
        *,
        chain_id: int = 1,
        head_block: int = 22_001_012,
        resolved_pool: str = LIVE_DEPOSIT_POOL,
        dp_balance_wei: int = 25 * WAD,
        dp_excess_wei: int = 5 * WAD,
        reth_collateral_wei: int = 12 * WAD,
        exchange_rate_wad: int = 1_125_000_000_000_000_000,
        deposit_logs: list[dict[str, Any]] | None = None,
        burn_logs: list[dict[str, Any]] | None = None,
        fail_on_call: dict[int, tuple[int, bytes]] | None = None,
    ) -> None:
        self.chain_id = chain_id
        self.head_block = head_block
        self.resolved_pool = resolved_pool
        self.dp_balance_wei = dp_balance_wei
        self.dp_excess_wei = dp_excess_wei
        self.reth_collateral_wei = reth_collateral_wei
        self.exchange_rate_wad = exchange_rate_wad
        self.deposit_logs = list(deposit_logs or [])
        self.burn_logs = list(burn_logs or [])
        self.fail_on_call = dict(fail_on_call or {})
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url: str, body: bytes) -> tuple[int, bytes]:
        req = json.loads(body.decode("utf-8"))
        self.calls.append(req)
        call_num = len(self.calls)
        req_id = req["id"]
        if call_num in self.fail_on_call:
            return self.fail_on_call[call_num]

        method = req["method"]
        params = req["params"]

        if method == "eth_chainId":
            result: object = hex(self.chain_id)
        elif method == "eth_getBlockByNumber":
            tag = params[0]
            blk = self.head_block if tag == "latest" else int(tag, 16)
            result = {
                "number": hex(blk),
                "hash": _block_hash(blk),
                "timestamp": hex(1_795_000_000 + (blk - 22_000_000) * 12),
            }
        elif method == "eth_call":
            call_obj = params[0]
            to = call_obj["to"].lower()
            data = call_obj["data"].lower()
            if (
                to == ROCKET_STORAGE_ADDRESS
                and data == SEL_GET_ADDRESS + DEPOSIT_POOL_STORAGE_KEY[2:]
            ):
                result = _addr_word32(self.resolved_pool)
            elif to == self.resolved_pool.lower() and data == SEL_GET_BALANCE:
                result = _word32(self.dp_balance_wei)
            elif to == self.resolved_pool.lower() and data == SEL_GET_EXCESS_BALANCE:
                result = _word32(self.dp_excess_wei)
            elif to == RETH_TOKEN_ADDRESS and data == SEL_GET_TOTAL_COLLATERAL:
                result = _word32(self.reth_collateral_wei)
            elif to == RETH_TOKEN_ADDRESS and data == SEL_GET_EXCHANGE_RATE:
                result = _word32(self.exchange_rate_wad)
            else:
                return 200, canonical_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": "bad call"},
                    }
                )
        elif method == "eth_getLogs":
            flt = params[0]
            lo = int(flt["fromBlock"], 16)
            hi = int(flt["toBlock"], 16)
            addr = flt["address"].lower()
            topic0 = flt["topics"][0].lower()
            if addr == self.resolved_pool.lower() and topic0 == DEPOSIT_RECEIVED_TOPIC0:
                src = self.deposit_logs
            elif addr == RETH_TOKEN_ADDRESS and topic0 == TOKENS_BURNED_TOPIC0:
                src = self.burn_logs
            else:
                src = []
            result = [item for item in src if lo <= int(item["blockNumber"], 16) <= hi]
        else:
            return 200, canonical_json(
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown"}}
            )

        return 200, canonical_json({"jsonrpc": "2.0", "id": req_id, "result": result})


def _make_clock(start_ms: int = 1_795_000_000_000, step_ms: int = 500) -> Any:
    current = [start_ms]

    def _tick() -> int:
        val = current[0]
        current[0] += step_ms
        return val

    return _tick


def _noop_sleep(_wait_ms: int) -> None:
    return None


def test_canonical_mainnet_constants_and_selectors() -> None:
    assert ROCKET_STORAGE_ADDRESS == "0x1d8f8f00cfa6758d7be78336684788fb0ee0fa46"
    assert RETH_TOKEN_ADDRESS == "0xae78736cd615f374d3085123a210448e74fc6393"
    assert (
        DEPOSIT_POOL_STORAGE_KEY
        == "0x65dd923ddfc8d8ae6088f80077201d2403cbd565f0ba25e09841e2799ec90bb2"
    )
    assert (
        DEPOSIT_RECEIVED_TOPIC0
        == "0x7aa1a8eb998c779420645fc14513bf058edb347d95c2fc2e6845bdc22f888631"
    )
    assert TOKENS_BURNED_TOPIC0 == burn_panel_mod.TOKENS_BURNED_TOPIC0
    assert SEL_GET_ADDRESS == "0x21f8a721"
    assert SEL_GET_BALANCE == "0x12065fe0"
    assert SEL_GET_EXCESS_BALANCE == "0x888b042f"
    assert SEL_GET_TOTAL_COLLATERAL == "0xd6eb5910"
    assert SEL_GET_EXCHANGE_RATE == "0xe6aa216c"


def test_end_to_end_mocked_rpc_dynamic_resolution_chunked_logs_and_pairing(
    tmp_path: Path,
) -> None:
    # head=22_001_012, confirmations=12 -> to_block=22_001_000, lookback=1000 -> from=22_000_001
    # chunk_blocks=500 -> 2 chunks: [22_000_001..22_000_500], [22_000_501..22_001_000]
    dep_user = "0x" + "11" * 20
    burner = "0x" + "22" * 20
    deposits = [
        # D1 (chunk 1, whale 2 ETH): H+0 backrun by burn at tx_index=5 > tx_index=2.
        # Note an earlier burn at tx_index=1 in same block must NOT be paired!
        _make_deposit_log(
            block_number=22_000_100,
            tx_index=2,
            log_index=4,
            from_addr=dep_user,
            amount_eth_wei=2 * WAD,
        ),
        # D2 (chunk 1, whale 3 ETH): H+0 same-tx burn at log_index=10 > log_index=7.
        _make_deposit_log(
            block_number=22_000_200,
            tx_index=3,
            log_index=7,
            from_addr=dep_user,
            amount_eth_wei=3 * WAD,
        ),
        # D3 (chunk 1, non-whale 0.5 ETH): H+1 burn at block 22_000_301.
        _make_deposit_log(
            block_number=22_000_300,
            tx_index=1,
            log_index=1,
            from_addr=dep_user,
            amount_eth_wei=5 * 10**17,
        ),
        # D4 (chunk 2, whale 1.0 ETH exact threshold): H+5 burn at block 22_000_605.
        _make_deposit_log(
            block_number=22_000_600,
            tx_index=4,
            log_index=2,
            from_addr=dep_user,
            amount_eth_wei=1 * WAD,
        ),
        # D5 (chunk 2, non-whale 0.25 ETH): H+12 burn at block 22_000_712 (within horizon 50).
        _make_deposit_log(
            block_number=22_000_700,
            tx_index=0,
            log_index=0,
            from_addr=dep_user,
            amount_eth_wei=25 * 10**16,
        ),
        # D6 (chunk 2, whale 4 ETH): UNPAIRED (next burn is at lag=51 > max_lag_blocks=50).
        _make_deposit_log(
            block_number=22_000_800,
            tx_index=2,
            log_index=0,
            from_addr=dep_user,
            amount_eth_wei=4 * WAD,
        ),
    ]
    burns = [
        # Earlier same-block burn before D1 (must NOT pair with D1).
        _make_burn_log(
            block_number=22_000_100,
            tx_index=1,
            log_index=0,
            burner=burner,
            reth_wei=5 * 10**17,
            eth_wei=55 * 10**16,
        ),
        # Pairs with D1 (lag=0).
        _make_burn_log(
            block_number=22_000_100,
            tx_index=5,
            log_index=1,
            burner=burner,
            reth_wei=1 * WAD,
            eth_wei=112 * 10**16,
        ),
        # Pairs with D2 (lag=0, same tx, higher log_index).
        _make_burn_log(
            block_number=22_000_200,
            tx_index=3,
            log_index=10,
            burner=burner,
            reth_wei=2 * WAD,
            eth_wei=225 * 10**16,
        ),
        # Pairs with D3 (lag=1).
        _make_burn_log(
            block_number=22_000_301,
            tx_index=0,
            log_index=0,
            burner=burner,
            reth_wei=4 * 10**17,
            eth_wei=45 * 10**16,
        ),
        # Pairs with D4 (lag=5).
        _make_burn_log(
            block_number=22_000_605,
            tx_index=2,
            log_index=0,
            burner=burner,
            reth_wei=8 * 10**17,
            eth_wei=90 * 10**16,
        ),
        # Pairs with D5 (lag=12).
        _make_burn_log(
            block_number=22_000_712,
            tx_index=1,
            log_index=3,
            burner=burner,
            reth_wei=2 * 10**17,
            eth_wei=22 * 10**16,
        ),
        # Beyond horizon for D6 (22_000_851 - 22_000_800 = 51 > 50).
        _make_burn_log(
            block_number=22_000_851,
            tx_index=0,
            log_index=0,
            burner=burner,
            reth_wei=3 * WAD,
            eth_wei=337 * 10**16,
        ),
    ]

    transport = _MockRpcTransport(deposit_logs=deposits, burn_logs=burns)
    out_json = tmp_path / "probe.json"
    out_md = tmp_path / "probe.md"

    rc = main(
        [
            "--rpc-url",
            "https://ethereum-rpc.publicnode.com/v2/secret-token",
            "--lookback-blocks",
            "1000",
            "--chunk-blocks",
            "500",
            "--confirmations",
            "12",
            "--max-requests",
            "20",
            "--max-lag-blocks",
            "50",
            "--whale-threshold-eth-wei",
            str(WAD),
            "--min-interval-ms",
            "150",
            "--out",
            str(out_json),
            "--markdown-out",
            str(out_md),
        ],
        http_post=transport,
        clock=_make_clock(),
        sleep_ms=_noop_sleep,
    )
    assert rc == 0
    assert out_json.is_file()
    assert out_md.is_file()

    # Verify exact request count: 1 chainId + 2 blocks + 1 getAddress + 4 state + 4 logs = 12.
    assert len(transport.calls) == 12
    # Verify RocketStorage dynamic call was pinned to confirmed to_block (22_001_000).
    resolve_call = transport.calls[3]
    assert resolve_call["method"] == "eth_call"
    assert resolve_call["params"][0]["to"] == ROCKET_STORAGE_ADDRESS
    assert resolve_call["params"][0]["data"] == SEL_GET_ADDRESS + DEPOSIT_POOL_STORAGE_KEY[2:]
    assert resolve_call["params"][1] == hex(22_001_000)

    report = json.loads(out_json.read_bytes())
    _assert_no_floats(report)
    assert verify_reth_deposit_pool_probe_report(report) is True
    assert report["schema"] == PROBE_SCHEMA
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["promotion_evaluated"] is False
    assert report["counts_toward_direct_5bps_gate"] is False

    prov = report["provenance"]
    assert prov["chain_id"] == 1
    assert prov["rpc_url_redacted"] == "https://ethereum-rpc.publicnode.com/<redacted>"
    assert "secret-token" not in out_json.read_text(encoding="utf-8")
    assert "secret-token" not in out_md.read_text(encoding="utf-8")
    assert prov["deposit_pool_address"] == LIVE_DEPOSIT_POOL
    assert prov["from_block"] == 22_000_001
    assert prov["to_block"] == 22_001_000
    assert prov["block_span"] == 1000
    assert prov["requests_used"] == 12
    assert prov["rpc_cost_usd_micros"] == 0
    assert prov["evidence_count"] == 12

    cs = report["current_state"]
    expected_burnable = compute_max_burnable_reth_wei(12 * WAD, 1_125_000_000_000_000_000)
    assert cs["max_burnable_reth_wei"] == str(expected_burnable)

    ds = report["deposit_summary"]
    assert ds["total_deposits"] == 6
    assert ds["whale_deposits_ge_threshold"] == 4
    assert ds["total_deposit_eth_wei"] == str(10_750_000_000_000_000_000)
    assert ds["median_deposit_eth_wei"] == str(1 * WAD)
    assert ds["max_deposit_eth_wei"] == str(4 * WAD)
    assert ds["total_burns_in_window"] == 7

    lag = report["capture_lag_summary"]
    assert lag["max_lag_blocks"] == 50
    assert lag["paired_deposits"] == 5
    assert lag["unpaired_beyond_horizon"] == 1
    assert lag["paired_same_block_h0"] == 2
    assert lag["paired_within_1_block"] == 3
    assert lag["paired_within_5_blocks"] == 4
    assert lag["same_block_backrun_share_bps"] == (2 * 10_000) // 6
    assert lag["within_1_block_capture_share_bps"] == (3 * 10_000) // 6
    assert lag["within_5_block_capture_share_bps"] == (4 * 10_000) // 6
    assert lag["whale_paired_same_block_h0"] == 2
    assert lag["whale_same_block_share_bps"] == 5_000
    assert lag["lag_blocks_stats"] == {
        "n": 5,
        "min": 0,
        "p25": 0,
        "median": 1,
        "p75": 5,
        "max": 12,
    }

    # Verify deterministic Markdown output.
    md_text = out_md.read_text(encoding="utf-8")
    assert md_text == render_reth_deposit_pool_probe_markdown(report)
    assert LIVE_DEPOSIT_POOL in md_text
    assert "execution_eligible=false" in md_text
    assert "rpc_cost_usd_micros=0" in md_text


def test_empty_window_zero_deposits_and_zero_burns(tmp_path: Path) -> None:
    transport = _MockRpcTransport(deposit_logs=[], burn_logs=[])
    report = run_deposit_pool_probe(
        ledger_path=tmp_path / "empty.sqlite3",
        lookback_blocks=200,
        chunk_blocks=200,
        confirmations=12,
        max_requests=10,
        http_post=transport,
        clock=_make_clock(),
        sleep_ms=_noop_sleep,
    )
    assert verify_reth_deposit_pool_probe_report(report) is True
    assert report["deposit_summary"]["total_deposits"] == 0
    assert report["deposit_summary"]["median_deposit_eth_wei"] is None
    assert report["deposit_summary"]["max_deposit_eth_wei"] is None
    assert report["capture_lag_summary"]["paired_deposits"] == 0
    assert report["capture_lag_summary"]["lag_blocks_stats"] == {
        "n": 0,
        "min": None,
        "p25": None,
        "median": None,
        "p75": None,
        "max": None,
    }
    md = render_reth_deposit_pool_probe_markdown(report)
    assert "N/A (`n = 0`)" in md


def test_rejects_zero_address_from_rocket_storage(tmp_path: Path) -> None:
    transport = _MockRpcTransport(resolved_pool=ZERO_ADDRESS)
    out_json = tmp_path / "zero_pool.json"
    with pytest.raises(ProbeFault) as exc_info:
        run_deposit_pool_probe(
            ledger_path=tmp_path / "zero.sqlite3",
            lookback_blocks=100,
            chunk_blocks=100,
            confirmations=12,
            max_requests=15,
            http_post=transport,
            clock=_make_clock(),
            sleep_ms=_noop_sleep,
        )
    assert exc_info.value.error_type == "ZeroDepositPoolAddress"
    # Stopped immediately after RocketStorage.getAddress (call #4).
    assert len(transport.calls) == 4
    assert not out_json.exists()


def test_rejects_non_mainnet_chain_id(tmp_path: Path) -> None:
    transport = _MockRpcTransport(chain_id=8453)
    with pytest.raises(ProbeFault) as exc_info:
        run_deposit_pool_probe(
            ledger_path=tmp_path / "base.sqlite3",
            lookback_blocks=100,
            chunk_blocks=100,
            confirmations=0,
            max_requests=15,
            http_post=transport,
            clock=_make_clock(),
            sleep_ms=_noop_sleep,
        )
    assert exc_info.value.error_type == "ChainIdMismatch"
    assert len(transport.calls) == 1


def test_http_429_single_shot_stop_no_retry_and_spends_ledger(tmp_path: Path) -> None:
    transport = _MockRpcTransport(fail_on_call={3: (429, b"rate limited")})
    ledger = tmp_path / "rl.sqlite3"
    with pytest.raises(ProbeFault) as exc_info:
        run_deposit_pool_probe(
            ledger_path=ledger,
            lookback_blocks=100,
            chunk_blocks=100,
            confirmations=12,
            max_requests=15,
            http_post=transport,
            clock=_make_clock(),
            sleep_ms=_noop_sleep,
        )
    assert exc_info.value.error_type == "RateLimited"
    # Exactly 3 calls made (zero retries on 429).
    assert len(transport.calls) == 3
    assert exc_info.value.requests_used == 3
    policy = BudgetPolicy(SOURCE_ALIAS, 15, 150)
    with RpcBudget(ledger, (policy,), read_only=True) as budget:
        assert budget.counts()[SOURCE_ALIAS] == 3


def test_json_rpc_error_and_float_response_single_shot_stop(tmp_path: Path) -> None:
    rpc_err = canonical_json(
        {"jsonrpc": "2.0", "id": 1, "error": {"code": -32005, "message": "lim"}}
    )
    t_err = _MockRpcTransport(fail_on_call={1: (200, rpc_err)})
    with pytest.raises(ProbeFault) as exc_err:
        run_deposit_pool_probe(
            ledger_path=tmp_path / "rpc_err.sqlite3",
            lookback_blocks=100,
            chunk_blocks=100,
            max_requests=15,
            http_post=t_err,
            clock=_make_clock(),
            sleep_ms=_noop_sleep,
        )
    assert exc_err.value.error_type == "JsonRpcError"
    assert len(t_err.calls) == 1

    t_flt = _MockRpcTransport(fail_on_call={1: (200, b'{"jsonrpc":"2.0","id":1,"result":1.5}')})
    with pytest.raises(ProbeFault) as exc_flt:
        run_deposit_pool_probe(
            ledger_path=tmp_path / "flt.sqlite3",
            lookback_blocks=100,
            chunk_blocks=100,
            max_requests=15,
            http_post=t_flt,
            clock=_make_clock(),
            sleep_ms=_noop_sleep,
        )
    assert exc_flt.value.error_type == "MalformedResponse"


def test_removed_log_and_reorg_block_hash_conflict_rejected(tmp_path: Path) -> None:
    dep_removed = _make_deposit_log(
        block_number=22_000_950,
        tx_index=1,
        log_index=0,
        from_addr="0x" + "aa" * 20,
        amount_eth_wei=WAD,
        removed=True,
    )
    t_rem = _MockRpcTransport(deposit_logs=[dep_removed])
    with pytest.raises(ProbeFault) as exc_rem:
        run_deposit_pool_probe(
            ledger_path=tmp_path / "removed.sqlite3",
            lookback_blocks=100,
            chunk_blocks=100,
            max_requests=15,
            http_post=t_rem,
            clock=_make_clock(),
            sleep_ms=_noop_sleep,
        )
    assert exc_rem.value.error_type == "MalformedResponse"
    assert "removed" in exc_rem.value.detail

    # Same block has conflicting blockHash between DepositReceived and TokensBurned.
    dep_ok = _make_deposit_log(
        block_number=22_000_950,
        tx_index=1,
        log_index=0,
        from_addr="0x" + "aa" * 20,
        amount_eth_wei=WAD,
    )
    burn_reorg = _make_burn_log(
        block_number=22_000_950,
        tx_index=2,
        log_index=0,
        burner="0x" + "bb" * 20,
        reth_wei=WAD,
        eth_wei=WAD,
        block_hash="0x" + "ff" * 32,
    )
    t_reorg = _MockRpcTransport(deposit_logs=[dep_ok], burn_logs=[burn_reorg])
    with pytest.raises(ProbeFault) as exc_reorg:
        run_deposit_pool_probe(
            ledger_path=tmp_path / "reorg.sqlite3",
            lookback_blocks=100,
            chunk_blocks=100,
            max_requests=15,
            http_post=t_reorg,
            clock=_make_clock(),
            sleep_ms=_noop_sleep,
        )
    assert exc_reorg.value.error_type == "MalformedResponse"
    assert "conflicting blockHash" in exc_reorg.value.detail


def test_budget_exhaustion_preflight_and_shared_ledger_refusal(tmp_path: Path) -> None:
    # 1. Preflight worst-case refusal: 4 chunks require 16 requests, cap is 10 -> 0 HTTP calls.
    transport = _MockRpcTransport()
    out_json = tmp_path / "preflight_budget.json"
    rc = main(
        [
            "--lookback-blocks",
            "2000",
            "--chunk-blocks",
            "500",
            "--confirmations",
            "12",
            "--max-requests",
            "10",
            "--out",
            str(out_json),
        ],
        http_post=transport,
        clock=_make_clock(),
        sleep_ms=_noop_sleep,
    )
    assert rc == 1
    assert len(transport.calls) == 0
    assert not out_json.exists()

    # 2. Shared original ledger: first run spends 10 of 15; second run needs 10 -> refused!
    shared_ledger = tmp_path / "shared.sqlite3"
    clk = _make_clock()
    rc1 = main(
        [
            "--lookback-blocks",
            "100",
            "--chunk-blocks",
            "100",
            "--confirmations",
            "12",
            "--max-requests",
            "15",
            "--ledger",
            str(shared_ledger),
            "--out",
            str(tmp_path / "run1.json"),
        ],
        http_post=transport,
        clock=clk,
        sleep_ms=_noop_sleep,
    )
    assert rc1 == 0
    assert len(transport.calls) == 10

    rc2 = main(
        [
            "--lookback-blocks",
            "100",
            "--chunk-blocks",
            "100",
            "--confirmations",
            "12",
            "--max-requests",
            "15",
            "--ledger",
            str(shared_ledger),
            "--out",
            str(tmp_path / "run2.json"),
        ],
        http_post=transport,
        clock=clk,
        sleep_ms=_noop_sleep,
    )
    assert rc2 == 1
    assert len(transport.calls) == 10
    assert not (tmp_path / "run2.json").exists()


def test_url_redaction_and_output_overwrite_symlink_refusals(tmp_path: Path) -> None:
    assert (
        redact_rpc_url("https://ethereum-rpc.publicnode.com")
        == "https://ethereum-rpc.publicnode.com"
    )
    assert (
        redact_rpc_url("https://eth.example.com/v2/api-key-123")
        == "https://eth.example.com/<redacted>"
    )
    for bad_url in (
        "http://ethereum-rpc.publicnode.com",
        "https://userinfo@ethereum-rpc.publicnode.com",
        "https://ethereum-rpc.publicnode.com?key=abc",
        "https://ethereum-rpc.publicnode.com#frag",
    ):
        with pytest.raises(ValueError):
            redact_rpc_url(bad_url)

    transport = _MockRpcTransport()
    existing = tmp_path / "existing.json"
    existing.write_text("{}", encoding="utf-8")
    assert main(["--out", str(existing)], http_post=transport, clock=_make_clock()) == 2
    assert len(transport.calls) == 0

    real_dir = tmp_path / "real"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym"
    sym_dir.symlink_to(real_dir)
    assert (
        main(["--out", str(sym_dir / "probe.json")], http_post=transport, clock=_make_clock()) == 2
    )
    assert len(transport.calls) == 0


def test_analyze_deposit_burn_pairing_strict_tie_breaking() -> None:
    dep = {
        "block_number": 100,
        "block_hash": _block_hash(100),
        "tx_hash": _tx_hash("d"),
        "tx_index": 5,
        "log_index": 10,
        "from_address": "0x" + "11" * 20,
        "amount_eth_wei": 2 * WAD,
        "event_time": 1_795_000_000,
    }
    earlier_same_tx = {
        "block_number": 100,
        "block_hash": _block_hash(100),
        "tx_hash": _tx_hash("d"),
        "tx_index": 5,
        "log_index": 9,
        "burner": "0x" + "22" * 20,
        "reth_wei": WAD,
        "eth_wei": WAD,
        "event_time": 1_795_000_000,
    }
    equal_pos = {**earlier_same_tx, "log_index": 10}
    later_same_tx = {**earlier_same_tx, "log_index": 11, "tx_hash": _tx_hash("b-ok")}
    _, lag, rows = analyze_deposit_burn_pairing(
        [dep],
        [earlier_same_tx, equal_pos, later_same_tx],
        max_lag_blocks=10,
        whale_threshold_eth_wei=WAD,
    )
    assert lag["paired_same_block_h0"] == 1
    assert rows[0]["paired_burn_tx_hash"] == _tx_hash("b-ok")
    assert rows[0]["paired_burn_log_index"] == 11


def _sample_verified_report(tmp_path: Path) -> dict[str, Any]:
    dep = _make_deposit_log(
        block_number=22_000_950,
        tx_index=1,
        log_index=0,
        from_addr="0x" + "11" * 20,
        amount_eth_wei=2 * WAD,
    )
    burn = _make_burn_log(
        block_number=22_000_950,
        tx_index=2,
        log_index=0,
        burner="0x" + "22" * 20,
        reth_wei=WAD,
        eth_wei=112 * 10**16,
    )
    transport = _MockRpcTransport(deposit_logs=[dep], burn_logs=[burn])
    return run_deposit_pool_probe(
        ledger_path=tmp_path / "base.sqlite3",
        lookback_blocks=100,
        chunk_blocks=100,
        confirmations=12,
        max_requests=15,
        http_post=transport,
        clock=_make_clock(),
        sleep_ms=_noop_sleep,
    )


@pytest.mark.parametrize(
    "tamper_case",
    [
        "bad_report_sha256",
        "bad_schema",
        "unlock_execution_eligible",
        "unlock_release_permitted",
        "unlock_promotion_evaluated",
        "unlock_direct_gate",
        "nested_authority_unlock",
        "float_value",
        "zero_deposit_pool_address",
        "nonzero_rpc_cost",
        "bad_evidence_digest",
        "bad_max_burnable_reth",
        "h0_gt_w1",
        "paired_plus_unpaired_ne_total",
        "whale_gt_total",
        "bad_share_bps",
        "bad_lag_stats_n",
        "tampered_deposit_row_amount",
    ],
)
def test_verify_reth_deposit_pool_probe_report_rejects_tamper(
    tmp_path: Path, tamper_case: str
) -> None:
    report = copy.deepcopy(_sample_verified_report(tmp_path))
    assert verify_reth_deposit_pool_probe_report(report) is True

    if tamper_case == "bad_report_sha256":
        report["report_sha256"] = "0" * 64
        assert verify_reth_deposit_pool_probe_report(report) is False
        return

    if tamper_case == "float_value":
        report["provenance"]["requests_used"] = 10.0
        assert verify_reth_deposit_pool_probe_report(report) is False
        return

    if tamper_case == "bad_schema":
        report["schema"] = "oasis.reth-deposit-pool-inflow-probe.v99"
    elif tamper_case == "unlock_execution_eligible":
        report["execution_eligible"] = True
    elif tamper_case == "unlock_release_permitted":
        report["release_permitted"] = True
    elif tamper_case == "unlock_promotion_evaluated":
        report["promotion_evaluated"] = True
    elif tamper_case == "unlock_direct_gate":
        report["counts_toward_direct_5bps_gate"] = True
    elif tamper_case == "nested_authority_unlock":
        report["provenance"]["execution_eligible"] = True
    elif tamper_case == "zero_deposit_pool_address":
        report["provenance"]["deposit_pool_address"] = ZERO_ADDRESS
    elif tamper_case == "nonzero_rpc_cost":
        report["provenance"]["rpc_cost_usd_micros"] = 1
    elif tamper_case == "bad_evidence_digest":
        report["provenance"]["evidence_digest_sha256"] = "a" * 64
    elif tamper_case == "bad_max_burnable_reth":
        report["current_state"]["max_burnable_reth_wei"] = "0"
    elif tamper_case == "h0_gt_w1":
        report["capture_lag_summary"]["paired_within_1_block"] = 0
    elif tamper_case == "paired_plus_unpaired_ne_total":
        report["capture_lag_summary"]["unpaired_beyond_horizon"] = 1
    elif tamper_case == "whale_gt_total":
        report["deposit_summary"]["whale_deposits_ge_threshold"] = 2
    elif tamper_case == "bad_share_bps":
        report["capture_lag_summary"]["same_block_backrun_share_bps"] = 9_999
    elif tamper_case == "bad_lag_stats_n":
        report["capture_lag_summary"]["lag_blocks_stats"]["n"] = 2
    elif tamper_case == "tampered_deposit_row_amount":
        report["deposits"][0]["amount_eth_wei"] = str(3 * WAD)

    resealed = seal_probe_report(report)
    assert verify_reth_deposit_pool_probe_report(resealed) is False
    with pytest.raises(ValueError):
        render_reth_deposit_pool_probe_markdown(resealed)


def test_probe_module_has_zero_asserts() -> None:
    source = Path(probe_mod.__file__).read_text(encoding="utf-8")
    for line in source.splitlines():
        stripped = line.lstrip()
        assert not stripped.startswith("assert "), f"forbidden assert in probe script: {stripped}"
