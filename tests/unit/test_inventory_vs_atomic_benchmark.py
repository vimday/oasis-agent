"""Unit tests for scripts/run_inventory_vs_atomic_benchmark.py."""

import importlib.util
import json
import math
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import encode

from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.run_inventory_vs_atomic_benchmark import (
    ROCKET_TOKEN_RETH_ADDRESS,
    TOKENS_BURNED_TOPIC0,
    TRACKED_BURNER_ADDRESS,
    UNIV3_RETH_WETH_POOL_A,
    UNIV3_RETH_WETH_POOL_B,
    PublicNodeReadOnlyClient,
    RpcBudgetExceededError,
    RpcForensicsError,
    RpcRateLimitedError,
    build_arg_parser,
    load_compiled_artifact,
    parse_live_forensics_payloads,
    parse_slot0_and_spread,
    parse_tokens_burned_logs,
    resolve_anvil_backend,
    run_anvil_gas_benchmark,
    run_benchmark,
    run_live_eth_forensics,
    run_regime_sweep,
)


def _has_inventory_regime() -> bool:
    return importlib.util.find_spec("oasis_agent.fastpath.inventory_regime") is not None


def _has_executor_artifacts() -> bool:
    root = Path("contracts/out")
    required = (
        root / "OasisInventoryBurnExecutor.sol/OasisInventoryBurnExecutor.json",
        root / "OasisInventoryBurnExecutor.t.sol/MockRocketTokenRETH.json",
        root / "OasisInventoryBurnExecutor.t.sol/MockRocketMinipool.json",
        root / "OasisInventoryBurnExecutor.t.sol/MockPureAtomicBurnComparator.json",
    )
    return all(path.is_file() for path in required)


def _sqrt_price_x96_for_rate(rate_wei: int) -> int:
    # sqrt(rate_wei / 10^18) * 2^96 == isqrt((rate_wei << 192) // 10^18)
    return math.isqrt((rate_wei << 192) // 10**18)


def _encode_slot0(sqrt_price_x96: int, tick: int) -> str:
    return (
        "0x"
        + encode(
            ["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"],
            [sqrt_price_x96, tick, 0, 1, 1, 0, True],
        ).hex()
    )


def _make_burn_log(burner: str, reth_wei: int, eth_wei: int, burn_time: int) -> dict[str, Any]:
    topic_burner = "0x" + ("0" * 24) + burner.lower().removeprefix("0x")
    data = "0x" + encode(["uint256", "uint256", "uint256"], [reth_wei, eth_wei, burn_time]).hex()
    return {
        "address": ROCKET_TOKEN_RETH_ADDRESS,
        "topics": [TOKENS_BURNED_TOPIC0, topic_burner],
        "data": data,
    }


def test_cli_parser_defaults_and_validation() -> None:
    parser = build_arg_parser()
    args = parser.parse_args(["--out", "reports/bench.json"])
    assert args.out == Path("reports/bench.json")
    assert args.anvil_backend == "auto"
    assert args.docker_image == "ghcr.io/foundry-rs/foundry:latest"
    assert args.artifacts_dir == Path("contracts/out")
    assert args.live_eth_forensics is False

    explicit = parser.parse_args(
        [
            "--out",
            "/tmp/bench.json",
            "--anvil-backend",
            "none",
            "--docker-image",
            "custom/foundry:1",
            "--artifacts-dir",
            "/tmp/out",
            "--live-eth-forensics",
        ]
    )
    assert explicit.anvil_backend == "none"
    assert explicit.docker_image == "custom/foundry:1"
    assert explicit.artifacts_dir == Path("/tmp/out")
    assert explicit.live_eth_forensics is True

    with pytest.raises(SystemExit):
        parser.parse_args(["--out", "reports/bench.json", "--anvil-backend", "podman"])

    with pytest.raises(SystemExit):
        parser.parse_args([])


def test_resolve_anvil_backend_auto_explicit_and_none() -> None:
    assert resolve_anvil_backend("none", which_fn=lambda _name: None) == "none"
    assert (
        resolve_anvil_backend(
            "auto", which_fn=lambda name: f"/bin/{name}" if name in ("anvil", "docker") else None
        )
        == "native"
    )
    assert (
        resolve_anvil_backend(
            "auto", which_fn=lambda name: "/bin/docker" if name == "docker" else None
        )
        == "docker"
    )
    assert (
        resolve_anvil_backend(
            "docker", which_fn=lambda name: "/bin/docker" if name == "docker" else None
        )
        == "docker"
    )
    with pytest.raises(RuntimeError, match="neither `anvil` nor `docker`"):
        resolve_anvil_backend("auto", which_fn=lambda _name: None)
    with pytest.raises(RuntimeError, match="native"):
        resolve_anvil_backend(
            "native", which_fn=lambda name: "/bin/docker" if name == "docker" else None
        )
    with pytest.raises(RuntimeError, match="docker"):
        resolve_anvil_backend(
            "docker", which_fn=lambda name: "/bin/anvil" if name == "anvil" else None
        )
    with pytest.raises(ValueError, match="unsupported anvil backend"):
        resolve_anvil_backend("podman", which_fn=lambda _name: None)


def test_load_compiled_artifact_valid_missing_and_malformed(tmp_path: Path) -> None:
    rel = "OasisInventoryBurnExecutor.sol/OasisInventoryBurnExecutor.json"
    artifact_file = tmp_path / rel
    artifact_file.parent.mkdir(parents=True)
    artifact_file.write_text(
        json.dumps(
            {"abi": [{"type": "constructor", "inputs": []}], "bytecode": {"object": "0x6000"}}
        ),
        encoding="utf-8",
    )
    abi, bytecode = load_compiled_artifact(tmp_path, rel)
    assert len(abi) == 1
    assert bytecode == "0x6000"

    with pytest.raises(FileNotFoundError, match="forge build"):
        load_compiled_artifact(tmp_path, "Missing.sol/Missing.json")

    bad_file = tmp_path / "Bad.sol" / "Bad.json"
    bad_file.parent.mkdir(parents=True)
    bad_file.write_text(
        json.dumps({"abi": "invalid", "bytecode": {"object": "6000"}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="malformed artifact"):
        load_compiled_artifact(tmp_path, "Bad.sol/Bad.json")


def test_parse_slot0_and_spread_integer_math() -> None:
    exchange_rate = 1_125_000_000_000_000_000
    # Pool trades 0.2% (20 bps) below redemption rate.
    pool_rate = (exchange_rate * 9_980) // 10_000
    slot0_hex = _encode_slot0(_sqrt_price_x96_for_rate(pool_rate), 1177)
    parsed = parse_slot0_and_spread(slot0_hex, exchange_rate, fee_pips=100)
    assert parsed["tick"] == 1177
    assert parsed["fee_pips"] == 100
    assert parsed["burn_spread_bps"] == 20
    assert 1999 <= parsed["burn_spread_pips"] <= 2001

    with pytest.raises(ValueError, match="positive"):
        parse_slot0_and_spread(slot0_hex, 0)

    with pytest.raises(RpcForensicsError, match="short"):
        parse_slot0_and_spread("0x1234", exchange_rate)


def test_parse_tokens_burned_logs_ranks_and_tracks_burner() -> None:
    other = "0x1111111111111111111111111111111111111111"
    logs = [
        _make_burn_log(other, 100, 112, 1_700_000_001),
        _make_burn_log(TRACKED_BURNER_ADDRESS, 500, 562, 1_700_000_002),
        _make_burn_log(TRACKED_BURNER_ADDRESS, 250, 281, 1_700_000_003),
        # Unrelated event ignored.
        {
            "address": ROCKET_TOKEN_RETH_ADDRESS,
            "topics": ["0x" + "aa" * 32, "0x" + "0" * 64],
            "data": "0x" + "0" * 192,
        },
    ]
    parsed = parse_tokens_burned_logs(logs)
    assert parsed["burn_count"] == 3
    assert parsed["total_reth_burned_wei"] == "850"
    assert parsed["total_eth_redeemed_wei"] == "955"
    assert parsed["unique_burners"] == 2
    assert parsed["tracked_burner_seen"] is True
    assert parsed["tracked_burner_burns"] == 2
    assert parsed["tracked_burner_reth_wei"] == "750"
    assert parsed["top_burners"][0]["address"] == TRACKED_BURNER_ADDRESS
    assert parsed["top_burners"][0]["is_tracked_burner"] is True
    assert parsed["top_burners"][1]["address"] == other


def test_parse_live_forensics_payloads_synthetic() -> None:
    exchange_rate = 1_125_000_000_000_000_000
    slot0_a = _encode_slot0(_sqrt_price_x96_for_rate((exchange_rate * 9_990) // 10_000), 1170)
    slot0_b = _encode_slot0(_sqrt_price_x96_for_rate((exchange_rate * 9_985) // 10_000), 1165)
    block = {
        "number": hex(21_500_000),
        "hash": "0x" + "12" * 32,
        "timestamp": hex(1_735_000_000),
        "baseFeePerGas": hex(200_000_000),
    }
    logs = [
        _make_burn_log(TRACKED_BURNER_ADDRESS, 52_680_000_000_000_000, 59_265_000_000_000_000, 1)
    ]
    snapshot = parse_live_forensics_payloads(
        block=block,
        exchange_rate_hex=hex(exchange_rate),
        reth_contract_eth_hex=hex(125 * 10**18),
        pool_a_slot0_hex=slot0_a,
        pool_a_fee_hex=hex(100),
        pool_b_slot0_hex=slot0_b,
        pool_b_fee_hex=hex(500),
        logs=logs,
        tracked_reth_hex=hex(2 * 10**18),
        tracked_eth_hex=hex(10**18),
        source="https://ethereum-rpc.publicnode.com",
        requests_used=10,
        evidence_log=[],
    )
    assert snapshot["status"] == "ok"
    assert snapshot["rpc_cost_usd"] == "0"
    assert snapshot["block_number"] == 21_500_000
    assert snapshot["from_block"] == 21_499_501
    assert snapshot["base_fee_gwei"] == "0.2"
    assert snapshot["pools"][UNIV3_RETH_WETH_POOL_A]["fee_pips"] == 100
    assert snapshot["pools"][UNIV3_RETH_WETH_POOL_B]["fee_pips"] == 500
    assert snapshot["tokens_burned"]["burn_count"] == 1
    assert snapshot["tracked_burner"]["reth_balance_display"] == "2"


def test_publicnode_client_budget_and_429_stop() -> None:
    calls: list[str] = []

    def fake_429(_url: str, body: bytes) -> tuple[int, bytes]:
        calls.append(json.loads(body)["method"])
        return 429, b'{"error":"rate limited"}'

    client = PublicNodeReadOnlyClient(max_requests=2, http_post=fake_429)
    with pytest.raises(RpcRateLimitedError, match="429"):
        client.call("eth_blockNumber", [])
    assert len(calls) == 1
    assert client.requests_used == 1
    assert len(client.evidence_log) == 1

    def fake_ok(_url: str, body: bytes) -> tuple[int, bytes]:
        req_id = json.loads(body)["id"]
        return 200, json.dumps({"jsonrpc": "2.0", "id": req_id, "result": "0x1"}).encode()

    budget_client = PublicNodeReadOnlyClient(max_requests=1, http_post=fake_ok)
    assert budget_client.call("eth_blockNumber", []) == "0x1"
    with pytest.raises(RpcBudgetExceededError, match="exhausted"):
        budget_client.call("eth_blockNumber", [])

    # run_live_eth_forensics returns structured error on 429 without crashing.
    err_result = run_live_eth_forensics(http_post=fake_429)
    assert err_result["status"] == "error"
    assert err_result["error_type"] == "RpcRateLimitedError"
    assert err_result["rpc_cost_usd"] == "0"
    assert err_result["requests_used"] == 1


def test_publicnode_client_rejects_unsafe_urls() -> None:
    with pytest.raises(ValueError, match="https://"):
        PublicNodeReadOnlyClient(rpc_url="http://ethereum-rpc.publicnode.com")
    with pytest.raises(ValueError, match="userinfo"):
        userinfo_url = "https://" + "demo" + "@" + "ethereum-rpc.publicnode.com"
        PublicNodeReadOnlyClient(rpc_url=userinfo_url)
    with pytest.raises(ValueError, match="userinfo"):
        PublicNodeReadOnlyClient(rpc_url="https://ethereum-rpc.publicnode.com?key=secret")


def test_run_benchmark_offline_report_has_required_guards_and_hash(tmp_path: Path) -> None:
    out_file = tmp_path / "bench.json"
    report = run_benchmark(out_path=out_file, anvil_backend="none", live_eth_forensics=False)
    assert out_file.is_file()
    assert report["schema"] == "oasis.inventory-vs-atomic-benchmark.v1"
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["anvil_gas_benchmark"]["status"] == "skipped"
    assert report["live_eth_forensics"]["status"] == "skipped"
    body_without_hash = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body_without_hash))


@pytest.mark.skipif(
    not _has_inventory_regime(),
    reason="requires oasis_agent.fastpath.inventory_regime (Worker 1)",
)
def test_regime_sweep_with_inventory_regime_module() -> None:
    sweep = run_regime_sweep()
    assert sweep["status"] == "ok"
    assert len(sweep["base_fees_wei"]) == 8
    assert len(sweep["cases"]) == 10


@pytest.mark.skipif(
    not (_has_inventory_regime() and _has_executor_artifacts()),
    reason="requires oasis_agent.fastpath.inventory_regime and compiled executor artifacts",
)
def test_anvil_gas_benchmark_e2e() -> None:
    result = run_anvil_gas_benchmark(backend=resolve_anvil_backend("auto"))
    assert result["status"] == "ok"
    assert result["zero_wei_residual"] is True
    assert len(result["measurements"]) == 3
