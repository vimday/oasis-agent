"""Offline unit and loopback Cancun Anvil tests for scripts/run_atomic_reth_burn_fork_replay.py."""

import json
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from eth_abi.abi import encode
from eth_account import Account
from web3 import Web3
from web3.types import RPCEndpoint

from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.run_atomic_reth_burn_fork_replay import (
    EKUBO_CORE_ADDRESS,
    EKUBO_ETH_RETH_POOL_ID,
    EKUBO_ETH_WSTETH_POOL_ID,
    ERC20_TRANSFER_TOPIC0,
    ROCKET_TOKEN_RETH_ADDRESS,
    TOKENS_BURNED_TOPIC0,
    UNIV3_100_POOL_ADDRESS,
    UNIV3_SWAP_TOPIC0,
    UNIV4_ETH_RETH_POOL_ID,
    UNIV4_POOL_MANAGER_ADDRESS,
    UNIV4_SWAP_TOPIC0,
    UNIV4_WSTETH_RETH_POOL_ID,
    WETH_ADDRESS,
    WSTETH_ADDRESS,
    assemble_atomic_replay_report,
    build_anvil_command,
    build_arg_parser,
    compute_atomic_execution_accounting,
    derive_ekubo_pool_id,
    derive_univ4_pool_id,
    extract_all_tokens_burned_events,
    extract_ekubo_swap_event,
    extract_erc20_transfer_event,
    extract_tokens_burned_event,
    extract_univ3_swap_event,
    extract_univ4_swap_event,
    filter_optimal_access_list,
    load_atomic_executor_artifact,
    parse_minipools_arg,
    parse_pool_config,
    parse_sqrt_price_limit_x96,
    parse_sqrt_ratio_limit,
    redact_url_for_log,
    resolve_anvil_backend,
    run_atomic_fork_replay,
    run_atomic_fork_replay_on_w3,
    validate_fork_url,
    validate_replay_params,
)


def _assert_no_floats(value: Any, path: str = "$") -> None:
    assert not isinstance(value, float), f"unexpected float at {path}: {value!r}"
    if isinstance(value, dict):
        for k, v in value.items():
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _has_local_anvil_and_artifacts() -> bool:
    if shutil.which("anvil") is None:
        return False
    root = Path("contracts/out")
    required = (
        root / "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json",
        root / "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
        root / "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketMinipool.json",
        root / "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
        root / "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
        root / "OasisAtomicRethBurnExecutor.t.sol/MockWETH9.json",
        root / "OasisAtomicRethBurnExecutor.t.sol/MockWstETH.json",
        root / "OasisAtomicRethBurnExecutor.t.sol/MockUniswapV3Pool.json",
        root / "PoolManager.sol/PoolManager.json",
    )
    if not all(path.is_file() for path in required):
        return False
    try:
        load_atomic_executor_artifact(root)
    except FileNotFoundError, ValueError:
        return False
    return True


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_cli_parser_defaults_and_overrides() -> None:
    parser = build_arg_parser()
    args = parser.parse_args(["--out", "reports/atomic_fork_replay.json"])
    assert args.venue == "ekubo"
    assert args.anvil_backend == "local"
    assert args.hardfork == "osaka"
    assert args.docker_image == "ghcr.io/foundry-rs/foundry:latest"
    assert args.fork_url == "https://eth.drpc.org"
    assert args.fork_block == 26_676_074
    assert args.minipools == (
        "0xda672d8cdfca3a7ade09cf5aa525376def265b24,"
        "0x58f281001012fbfaacff977ad4f950d50c97eea2,"
        "0x7ceabf13281b1bb6a35b2b4f01c80a40c801e18f"
    )
    assert args.eth_swap_in_wei == 20_970_089_299_116_378
    assert args.sqrt_ratio_limit == "0x00000000400065a8177fae27"
    assert args.univ4_fee == 20_500
    assert args.univ4_tick_spacing == 205
    assert args.univ4_amount_specified == -871_200_000_000_000_000
    assert args.univ4_sqrt_price_limit_x96 == "4295128740"
    assert args.fund_reth_collateral_wei == 0
    assert args.bribe_wei == 100_000_000_000_000
    assert args.competitor_gas == 309_660
    assert args.out == Path("reports/atomic_fork_replay.json")

    univ4_args = parser.parse_args(
        [
            "--venue",
            "univ4",
            "--fork-block",
            "26688871",
            "--minipools",
            "",
            "--univ4-fee",
            "20500",
            "--univ4-tick-spacing",
            "205",
            "--univ4-amount-specified",
            "-871200000000000000",
            "--univ4-sqrt-price-limit-x96",
            "4295128740",
            "--fund-reth-collateral-wei",
            "882619898815903522",
            "--bribe-wei",
            "10971309276998870",
            "--competitor-gas",
            "245244",
            "--out",
            "/tmp/univ4_check.json",
        ]
    )
    assert univ4_args.venue == "univ4"
    assert univ4_args.fork_block == 26_688_871
    assert univ4_args.minipools == ""
    assert univ4_args.univ4_fee == 20_500
    assert univ4_args.univ4_tick_spacing == 205
    assert univ4_args.univ4_amount_specified == -871_200_000_000_000_000
    assert univ4_args.univ4_sqrt_price_limit_x96 == "4295128740"
    assert univ4_args.fund_reth_collateral_wei == 882_619_898_815_903_522
    assert univ4_args.bribe_wei == 10_971_309_276_998_870
    assert univ4_args.competitor_gas == 245_244

    explicit = parser.parse_args(
        [
            "--anvil-backend",
            "docker",
            "--docker-image",
            "custom/foundry:cancun",
            "--fork-url",
            "https://ethereum-rpc.publicnode.com",
            "--fork-block",
            "26676100",
            "--minipools",
            "",
            "--eth-swap-in-wei",
            "100000000000000000",
            "--sqrt-ratio-limit",
            "0x00000000400065a8177fae27",
            "--bribe-wei",
            "50000000000000",
            "--competitor-gas",
            "227000",
            "--out",
            "/tmp/atomic_replay.json",
        ]
    )
    assert explicit.anvil_backend == "docker"
    assert explicit.docker_image == "custom/foundry:cancun"
    assert explicit.fork_url == "https://ethereum-rpc.publicnode.com"
    assert explicit.fork_block == 26_676_100
    assert explicit.minipools == ""
    assert explicit.eth_swap_in_wei == 100_000_000_000_000_000
    assert explicit.bribe_wei == 50_000_000_000_000
    assert explicit.competitor_gas == 227_000

    split_args = parser.parse_args(
        [
            "--venue",
            "split_ekubo_univ4",
            "--fork-block",
            "26688871",
            "--minipools",
            "",
            "--eth-swap-in-wei",
            "200000000000000000",
            "--univ4-fee",
            "20500",
            "--univ4-tick-spacing",
            "205",
            "--univ4-amount-specified",
            "-671200000000000000",
            "--univ4-sqrt-price-limit-x96",
            "4295128740",
            "--fund-reth-collateral-wei",
            "1000000000000000000",
            "--bribe-wei",
            "100000000000000",
            "--competitor-gas",
            "245244",
            "--out",
            "/tmp/split_check.json",
        ]
    )
    assert split_args.venue == "split_ekubo_univ4"
    assert split_args.eth_swap_in_wei == 200_000_000_000_000_000
    assert split_args.univ4_amount_specified == -671_200_000_000_000_000
    assert split_args.fund_reth_collateral_wei == 1_000_000_000_000_000_000

    with pytest.raises(SystemExit):
        parser.parse_args(["--out", "reports/x.json", "--anvil-backend", "podman"])
    with pytest.raises(SystemExit):
        parser.parse_args([])


def test_validation_runs_before_anvil_binary_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Invalid arguments must raise ValueError even when `anvil` is missing from PATH."""
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    with pytest.raises(ValueError, match="https://"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            anvil_backend="local",
            fork_url="http://eth.drpc.org",
        )
    with pytest.raises(ValueError, match="eth_swap_in_wei"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            anvil_backend="local",
            eth_swap_in_wei=0,
        )
    with pytest.raises(ValueError, match="sqrt_ratio_limit"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            anvil_backend="local",
            sqrt_ratio_limit="0x0",
        )
    with pytest.raises(ValueError, match="extension"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            anvil_backend="local",
            pool_config="0x00000000000000000000000000000000000000010020c49ba5e353f7800003e8",
        )
    with pytest.raises(ValueError, match="unsupported venue"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            venue="balancer",
            anvil_backend="local",
        )
    with pytest.raises(ValueError, match="univ4_fee"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            venue="univ4",
            anvil_backend="local",
            univ4_fee=1_000_001,
        )
    with pytest.raises(ValueError, match="univ4_tick_spacing"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            venue="univ4",
            anvil_backend="local",
            univ4_tick_spacing=0,
        )
    with pytest.raises(ValueError, match="univ4_amount_specified"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            venue="univ4",
            anvil_backend="local",
            univ4_amount_specified=0,
        )
    with pytest.raises(ValueError, match="univ4_amount_specified"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            venue="univ4",
            anvil_backend="local",
            univ4_amount_specified=-(1 << 255),
        )
    with pytest.raises(ValueError, match="univ4_sqrt_price_limit_x96"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            venue="univ4",
            anvil_backend="local",
            univ4_sqrt_price_limit_x96="4295128739",
        )
    with pytest.raises(ValueError, match="fund_reth_collateral_wei"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            venue="univ4",
            anvil_backend="local",
            fund_reth_collateral_wei=-1,
        )
    # Split venue validates BOTH Ekubo and UniV4 params BEFORE checking local `anvil`.
    with pytest.raises(ValueError, match="eth_swap_in_wei"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            venue="split_ekubo_univ4",
            anvil_backend="local",
            eth_swap_in_wei=0,
        )
    with pytest.raises(ValueError, match="extension"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            venue="split_ekubo_univ4",
            anvil_backend="local",
            pool_config="0x00000000000000000000000000000000000000010020c49ba5e353f7800003e8",
        )
    with pytest.raises(ValueError, match="univ4_fee"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            venue="split_ekubo_univ4",
            anvil_backend="local",
            univ4_fee=1_000_001,
        )
    with pytest.raises(ValueError, match="univ4_amount_specified"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            venue="split_ekubo_univ4",
            anvil_backend="local",
            univ4_amount_specified=0,
        )
    # Valid parameters then reach binary resolution and raise RuntimeError cleanly.
    with pytest.raises(RuntimeError, match="anvil"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            anvil_backend="local",
        )
    with pytest.raises(RuntimeError, match="anvil"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            venue="univ4",
            anvil_backend="local",
            minipools=(),
        )
    with pytest.raises(RuntimeError, match="anvil"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            venue="split_ekubo_univ4",
            anvil_backend="local",
            minipools=(),
        )


def test_url_validation_and_redaction() -> None:
    assert validate_fork_url("https://eth.drpc.org") == "https://eth.drpc.org"
    assert validate_fork_url("http://127.0.0.1:8545") == "http://127.0.0.1:8545"
    assert validate_fork_url("http://localhost:8545") == "http://localhost:8545"

    with pytest.raises(ValueError, match="https://"):
        validate_fork_url("http://eth.drpc.org")
    with pytest.raises(ValueError, match="userinfo"):
        cred_url = "https://" + "user" + "@" + "eth.drpc.org"
        validate_fork_url(cred_url)
    with pytest.raises(ValueError, match="query"):
        validate_fork_url("https://eth.drpc.org?key=secret")
    with pytest.raises(ValueError, match="fragment"):
        validate_fork_url("https://eth.drpc.org#frag")
    with pytest.raises(ValueError, match="non-empty"):
        validate_fork_url("   ")

    assert redact_url_for_log("https://eth.drpc.org") == "https://eth.drpc.org"
    assert redact_url_for_log("https://rpc.example.com/v2/secret-path-token") == (
        "https://rpc.example.com/<redacted>"
    )
    assert redact_url_for_log("http://127.0.0.1:18545") == "http://127.0.0.1:18545"
    assert redact_url_for_log("") == "<empty-url>"


def test_parsers_minipools_sqrt_ratio_and_pool_config() -> None:
    assert parse_minipools_arg("") == ()
    mp1 = "0xda672d8cDFca3a7Ade09cf5aa525376deF265b24"
    mp2 = "0x58f281001012fbfaacff977ad4f950d50c97eea2"
    assert parse_minipools_arg(f" {mp1} , {mp2} ") == (mp1.lower(), mp2.lower())

    with pytest.raises(ValueError, match="empty address entry"):
        parse_minipools_arg(f"{mp1},,")
    with pytest.raises(ValueError, match="zero address"):
        parse_minipools_arg("0x0000000000000000000000000000000000000000")
    with pytest.raises(ValueError, match="exceeds maximum 8"):
        parse_minipools_arg(",".join([mp2] * 9))

    assert parse_sqrt_ratio_limit("0x00000000400065a8177fae27") == 0x400065A8177FAE27
    assert parse_sqrt_ratio_limit("123456") == 123456
    assert parse_sqrt_ratio_limit(999) == 999
    with pytest.raises(ValueError, match="sqrt_ratio_limit"):
        parse_sqrt_ratio_limit(0)
    with pytest.raises(ValueError, match="sqrt_ratio_limit"):
        parse_sqrt_ratio_limit(1 << 96)
    with pytest.raises(ValueError, match="not bool"):
        parse_sqrt_ratio_limit(True)

    cfg = parse_pool_config("0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8")
    assert len(cfg) == 32
    assert cfg[:20] == b"\x00" * 20
    with pytest.raises(ValueError, match="all-zero"):
        parse_pool_config("0x" + "00" * 32)
    with pytest.raises(ValueError, match="extension"):
        parse_pool_config("0x" + "11" * 20 + "00" * 12)
    with pytest.raises(ValueError, match="32 bytes"):
        parse_pool_config("0x1234")

    validated = validate_replay_params(
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        fork_block=26_676_074,
        minipools=(mp1,),
        eth_swap_in_wei=20_970_089_299_116_378,
        sqrt_ratio_limit="0x00000000400065a8177fae27",
        pool_config="0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8",
        skip_ahead=0,
        min_reth_out_wei=1,
        bribe_wei=100_000_000_000_000,
        min_net_eth_wei=1,
        competitor_gas=309_660,
        startup_timeout_s=45,
    )
    assert validated["minipools"] == (mp1.lower(),)
    assert validated["sqrt_ratio_limit"] == 0x400065A8177FAE27


def test_resolve_anvil_backend_and_build_command_loopback() -> None:
    assert (
        resolve_anvil_backend(
            "local", which_fn=lambda n: "/usr/bin/anvil" if n == "anvil" else None
        )
        == "local"
    )
    assert (
        resolve_anvil_backend(
            "docker", which_fn=lambda n: "/usr/bin/docker" if n == "docker" else None
        )
        == "docker"
    )
    with pytest.raises(RuntimeError, match="anvil"):
        resolve_anvil_backend("local", which_fn=lambda _n: None)
    with pytest.raises(RuntimeError, match="docker"):
        resolve_anvil_backend("docker", which_fn=lambda _n: None)
    with pytest.raises(ValueError, match="unsupported anvil backend"):
        resolve_anvil_backend("auto", which_fn=lambda _n: None)

    local_cmd, local_name = build_anvil_command(
        backend="local",
        port=18545,
        fork_url="https://eth.drpc.org",
        fork_block=26_676_074,
    )
    assert local_name is None
    assert "--host" in local_cmd and local_cmd[local_cmd.index("--host") + 1] == "127.0.0.1"
    assert "--hardfork" in local_cmd and local_cmd[local_cmd.index("--hardfork") + 1] == "osaka"
    assert "--chain-id" in local_cmd and local_cmd[local_cmd.index("--chain-id") + 1] == "1"
    assert (
        "--fork-block-number" in local_cmd
        and local_cmd[local_cmd.index("--fork-block-number") + 1] == "26676074"
    )

    docker_cmd, docker_name = build_anvil_command(
        backend="docker",
        port=18546,
        fork_url="https://eth.drpc.org",
        fork_block=26_676_074,
        hardfork="cancun",
        container_name="test-atomic-box",
    )
    assert docker_name == "test-atomic-box"
    assert "127.0.0.1:18546:18546" in docker_cmd
    assert "--hardfork" in docker_cmd and docker_cmd[docker_cmd.index("--hardfork") + 1] == "cancun"


def test_load_atomic_executor_artifact_valid_missing_and_stale(tmp_path: Path) -> None:
    rel = "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json"
    artifact = tmp_path / rel
    artifact.parent.mkdir(parents=True)
    artifact.write_text(
        json.dumps(
            {
                "abi": [
                    {"type": "function", "name": "executeAtomicBurnEkubo", "inputs": []},
                    {"type": "function", "name": "executeAtomicBurnUniV4", "inputs": []},
                    {
                        "type": "function",
                        "name": "executeAtomicBurnEkuboUniV4Split",
                        "inputs": [],
                    },
                    {
                        "type": "function",
                        "name": "executeAtomicBurnUniV4UniV3Split",
                        "inputs": [],
                    },
                    {"type": "function", "name": "executeAtomicBurnTriSplit", "inputs": []},
                    {"type": "function", "name": "executeAtomicBurnWstethTwoHop", "inputs": []},
                    {"type": "function", "name": "setApprovedUniV3Pool", "inputs": []},
                    {"type": "function", "name": "setApprovedEkuboTwoHopPool", "inputs": []},
                    {"type": "function", "name": "setApprovedUniV4Pool", "inputs": []},
                    {"type": "function", "name": "locked_6416899205", "inputs": []},
                    {"type": "function", "name": "unlockCallback", "inputs": []},
                    {"type": "function", "name": "uniswapV3SwapCallback", "inputs": []},
                ],
                "bytecode": {"object": "0x6000"},
            }
        ),
        encoding="utf-8",
    )
    abi, bytecode = load_atomic_executor_artifact(tmp_path)
    assert len(abi) == 12
    assert bytecode == "0x6000"

    with pytest.raises(FileNotFoundError, match="forge build"):
        load_atomic_executor_artifact(tmp_path / "missing")

    # Stale artifact missing `executeAtomicBurnEkuboUniV4Split` / `executeAtomicBurnTriSplit`.
    artifact.write_text(
        json.dumps(
            {
                "abi": [
                    {"type": "function", "name": "executeAtomicBurnEkubo", "inputs": []},
                    {"type": "function", "name": "executeAtomicBurnUniV4", "inputs": []},
                    {"type": "function", "name": "locked_6416899205", "inputs": []},
                    {"type": "function", "name": "unlockCallback", "inputs": []},
                ],
                "bytecode": {"object": "0x6000"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="executeAtomicBurnTriSplit"):
        load_atomic_executor_artifact(tmp_path)


def test_extract_events_and_filter_access_list() -> None:
    executor_addr = "0x2222222222222222222222222222222222222222"
    topic_burner = "0x" + ("0" * 24) + executor_addr[2:]
    eth_owed = 20_970_089_299_116_378
    reth_out = 18_067_000_000_000_000
    eth_redeemed = 21_285_000_000_000_000

    burn_data = (
        "0x" + encode(["uint256", "uint256", "uint256"], [reth_out, eth_redeemed, 123]).hex()
    )
    ekubo_data = (
        bytes.fromhex(executor_addr[2:])
        + bytes.fromhex(EKUBO_ETH_RETH_POOL_ID[2:])
        + eth_owed.to_bytes(16, "big", signed=True)
        + (-reth_out).to_bytes(16, "big", signed=True)
        + b"\x00" * 32
    )
    logs = [
        {"address": EKUBO_CORE_ADDRESS, "topics": [], "data": "0x" + ekubo_data.hex()},
        {
            "address": ROCKET_TOKEN_RETH_ADDRESS,
            "topics": [TOKENS_BURNED_TOPIC0, topic_burner],
            "data": burn_data,
        },
    ]

    burn_evt = extract_tokens_burned_event(
        logs,
        expected_reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        expected_burner=executor_addr,
    )
    assert burn_evt == {
        "reth_amount_wei": reth_out,
        "eth_amount_wei": eth_redeemed,
        "burn_timestamp": 123,
    }

    ekubo_evt = extract_ekubo_swap_event(
        logs,
        expected_ekubo_address=EKUBO_CORE_ADDRESS,
        expected_sender=executor_addr,
    )
    assert ekubo_evt is not None
    assert ekubo_evt["delta0"] == eth_owed
    assert ekubo_evt["delta1"] == -reth_out
    assert ekubo_evt["is_known_eth_reth_pool"] is True

    key0 = "0x" + "00" * 32
    filtered = filter_optimal_access_list(
        [
            {"address": executor_addr, "storageKeys": [key0] * 3},
            {"address": EKUBO_CORE_ADDRESS, "storageKeys": [key0] * 4},
        ],
        warm_addresses={executor_addr},
    )
    assert len(filtered) == 1
    assert filtered[0]["address"].lower() == EKUBO_CORE_ADDRESS


def test_accounting_and_assemble_atomic_report_deterministic_hash() -> None:
    eth_owed = 20_970_089_299_116_378
    reth_out = 18_067_000_000_000_000
    eth_redeemed = 21_285_000_000_000_000
    bribe = 100_000_000_000_000
    net_profit = eth_redeemed - eth_owed - bribe
    base_fee = 200_000_000
    gas_used = 295_000
    op_start = 10 * 10**18
    cb_start = 10 * 10**18

    burn_evt = {
        "reth_amount_wei": reth_out,
        "eth_amount_wei": eth_redeemed,
        "burn_timestamp": 1_760_000_000,
    }
    ekubo_evt = {
        "sender": "0x4444444444444444444444444444444444444444",
        "pool_id": EKUBO_ETH_RETH_POOL_ID,
        "delta0": eth_owed,
        "delta1": -reth_out,
        "data_bytes": 116,
        "is_known_eth_reth_pool": True,
    }
    exec_acc = compute_atomic_execution_accounting(
        tx_hash="0x" + "aa" * 32,
        status=1,
        gas_used=gas_used,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=309_660,
        bribe_wei=bribe,
        executor_reth_before_wei=0,
        executor_reth_after_wei=0,
        executor_eth_before_wei=0,
        executor_eth_after_wei=net_profit,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - gas_used * base_fee,
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        tokens_burned_event=burn_evt,
        ekubo_swap_event=ekubo_evt,
    )
    assert exec_acc["zero_inventory_start"] is True
    assert exec_acc["zero_reth_residual"] is True
    assert exec_acc["positive_net_eth_profit"] is True
    assert exec_acc["zero_wei_residual"] is True
    assert exec_acc["eth_profit_wei"] == str(net_profit)
    assert exec_acc["delta_vs_competitor_gas"] == gas_used - 309_660

    report = assemble_atomic_replay_report(
        anvil_backend="local",
        fork_url="https://eth.drpc.org/secret-path",
        fork_block_number=26_676_074,
        fork_block_hash="0x" + "12" * 32,
        fork_block_timestamp=1_760_000_000,
        fork_base_fee_wei=base_fee,
        ekubo_core_address=EKUBO_CORE_ADDRESS,
        ekubo_code_sha256="ab" * 32,
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        reth_code_sha256="cd" * 32,
        univ4_pool_manager_address=UNIV4_POOL_MANAGER_ADDRESS,
        executor_address="0x4444444444444444444444444444444444444444",
        minipools=("0xda672d8cdfca3a7ade09cf5aa525376def265b24",),
        pool_config_hex="0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8",
        sqrt_ratio_limit=0x400065A8177FAE27,
        eth_swap_in_wei=eth_owed,
        skip_ahead=0,
        min_reth_out_wei=1,
        bribe_wei=bribe,
        min_net_eth_wei=1,
        competitor_gas=309_660,
        execution=exec_acc,
        retrieved_at="2026-12-23T14:00:00+00:00",
    )
    assert report["schema"] == "oasis.atomic-reth-burn-fork-replay.v1"
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["fork_provenance"]["fork_url"] == "https://eth.drpc.org/<redacted>"
    assert report["comparison"]["invariants_passed"] is True
    assert report["comparison"]["matches_or_beats_competitor"] is True
    _assert_no_floats(report)
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body))


@pytest.mark.skipif(
    not _has_local_anvil_and_artifacts(),
    reason="requires local `anvil` binary and compiled Foundry artifacts",
)
def test_run_atomic_fork_replay_on_w3_offline_local_cancun_anvil_e2e() -> None:
    """Exercise zero-inventory pure-atomic Ekubo deploy + EIP-2930 execute offline on Anvil."""
    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--hardfork",
            "cancun",
            "--chain-id",
            "1",
            "--silent",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not w3.is_connected():
            time.sleep(0.05)
        assert w3.is_connected()

        deployer = Account.create()
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [deployer.address, hex(100 * 10**18)]
        )

        def _deploy_mock(rel: str, *ctor_args: Any) -> Any:
            data = json.loads((Path("contracts/out") / rel).read_text(encoding="utf-8"))
            factory = w3.eth.contract(abi=data["abi"], bytecode=data["bytecode"]["object"])
            tx = factory.constructor(*ctor_args).build_transaction(
                {
                    "chainId": 1,
                    "nonce": w3.eth.get_transaction_count(deployer.address),
                    "gas": 4_000_000,
                    "gasPrice": w3.eth.gas_price or 1_000_000_000,
                }
            )
            signed = deployer.sign_transaction(tx)
            rcpt = w3.eth.wait_for_transaction_receipt(
                w3.eth.send_raw_transaction(signed.raw_transaction), timeout=15
            )
            assert rcpt["status"] == 1
            return w3.eth.contract(address=rcpt["contractAddress"], abi=data["abi"])

        mock_reth = _deploy_mock(
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            1_178_000_000_000_000_000,
        )
        mock_ekubo = _deploy_mock(
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            mock_reth.address,
            1_160_000_000_000_000_000,
        )
        mock_mp = _deploy_mock(
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketMinipool.json",
            mock_reth.address,
        )

        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_reth.address, hex(50 * 10**18)]
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_mp.address, hex(5 * 10**18)]
        )

        for fn_call in (
            mock_reth.functions.mint(mock_ekubo.address, 50 * 10**18),
            mock_mp.functions.setRewardBalance(10**16),
        ):
            tx = fn_call.build_transaction(
                {
                    "chainId": 1,
                    "nonce": w3.eth.get_transaction_count(deployer.address),
                    "gas": 500_000,
                    "gasPrice": w3.eth.gas_price or 1_000_000_000,
                }
            )
            signed = deployer.sign_transaction(tx)
            rcpt = w3.eth.wait_for_transaction_receipt(
                w3.eth.send_raw_transaction(signed.raw_transaction), timeout=15
            )
            assert rcpt["status"] == 1

        report = run_atomic_fork_replay_on_w3(
            w3,
            anvil_backend="local",
            hardfork="cancun",
            fork_url=rpc_url,
            reth_address=mock_reth.address,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=UNIV4_POOL_MANAGER_ADDRESS,
            minipools=(mock_mp.address.lower(),),
            eth_swap_in_wei=20_970_089_299_116_378,
            bribe_wei=100_000_000_000_000,
            competitor_gas=309_660,
        )
        assert report["schema"] == "oasis.atomic-reth-burn-fork-replay.v1"
        assert report["execution_eligible"] is False
        assert report["release_permitted"] is False
        assert report["execution"]["status"] == 1
        assert report["execution"]["zero_inventory_start"] is True
        assert report["execution"]["zero_reth_residual"] is True
        assert report["execution"]["positive_net_eth_profit"] is True
        assert report["execution"]["zero_wei_residual"] is True
        assert report["execution"]["tokens_burned_event_verified"] is True
        assert report["execution"]["ekubo_swap_event_verified"] is True
        assert report["real_state_only"] is True
        assert report["synthetic_backrun_collateral_wei"] == "0"
        assert int(report["execution"]["eth_profit_wei"]) > 0
        assert report["comparison"]["invariants_passed"] is True
        _assert_no_floats(report)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


def test_univ4_pool_id_event_extraction_and_honest_provenance() -> None:
    derived_id = derive_univ4_pool_id(
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        fee=20_500,
        tick_spacing=205,
    )
    assert derived_id == UNIV4_ETH_RETH_POOL_ID
    assert parse_sqrt_price_limit_x96("4295128740") == 4_295_128_740
    assert parse_sqrt_price_limit_x96("0x1000276a4") == 4_295_128_740
    with pytest.raises(ValueError, match="not bool"):
        parse_sqrt_price_limit_x96(True)

    executor_addr = "0x3333333333333333333333333333333333333333"
    topic_sender = "0x" + ("0" * 24) + executor_addr[2:]
    eth_in = 871_200_000_000_000_000
    reth_out = 749_069_653_071_770_071
    eth_redeemed = 882_619_898_815_903_522
    bribe = 10_971_309_276_998_870
    net_profit = eth_redeemed - eth_in - bribe

    swap_data = (
        "0x"
        + encode(
            ["int128", "int128", "uint160", "uint128", "int24", "uint24"],
            [
                -eth_in,
                reth_out,
                74_401_412_061_116_157_733_357_855_518,
                500 * 10**18,
                -1258,
                20_500,
            ],
        ).hex()
    )
    logs = [
        {
            "address": UNIV4_POOL_MANAGER_ADDRESS,
            "topics": [UNIV4_SWAP_TOPIC0, UNIV4_ETH_RETH_POOL_ID, topic_sender],
            "data": swap_data,
        },
    ]
    evt = extract_univ4_swap_event(
        logs,
        expected_pool_manager_address=UNIV4_POOL_MANAGER_ADDRESS,
        expected_pool_id=UNIV4_ETH_RETH_POOL_ID,
        expected_sender=executor_addr,
    )
    assert evt is not None
    assert evt["amount0"] == -eth_in
    assert evt["amount1"] == reth_out
    assert evt["fee"] == 20_500
    assert evt["tick"] == -1258
    assert evt["pool_id_matches"] is True

    # Non-matching poolId returns None.
    assert (
        extract_univ4_swap_event(
            logs,
            expected_pool_manager_address=UNIV4_POOL_MANAGER_ADDRESS,
            expected_pool_id="0x" + "ff" * 32,
            expected_sender=executor_addr,
        )
        is None
    )

    # Non-canonical sender padding raises ValueError.
    bad_sender_logs = [
        {
            "address": UNIV4_POOL_MANAGER_ADDRESS,
            "topics": [
                UNIV4_SWAP_TOPIC0,
                UNIV4_ETH_RETH_POOL_ID,
                "0x000000000000000000000001" + executor_addr[2:],
            ],
            "data": swap_data,
        }
    ]
    with pytest.raises(ValueError, match="sender"):
        extract_univ4_swap_event(
            bad_sender_logs,
            expected_pool_manager_address=UNIV4_POOL_MANAGER_ADDRESS,
            expected_pool_id=UNIV4_ETH_RETH_POOL_ID,
            expected_sender=executor_addr,
        )

    # Non-canonical ABI word padding raises ValueError.
    raw_bytes = bytearray.fromhex(swap_data[2:])
    raw_bytes[64] = 0x01  # dirty high byte of uint160 sqrtPriceX96
    bad_word_logs = [
        {
            "address": UNIV4_POOL_MANAGER_ADDRESS,
            "topics": [UNIV4_SWAP_TOPIC0, UNIV4_ETH_RETH_POOL_ID, topic_sender],
            "data": "0x" + raw_bytes.hex(),
        }
    ]
    with pytest.raises(ValueError, match="sqrtPriceX96"):
        extract_univ4_swap_event(
            bad_word_logs,
            expected_pool_manager_address=UNIV4_POOL_MANAGER_ADDRESS,
            expected_pool_id=UNIV4_ETH_RETH_POOL_ID,
            expected_sender=executor_addr,
        )

    base_fee = 436_939_465
    gas_used = 212_000
    op_start = 10 * 10**18
    cb_start = 10 * 10**18
    burn_evt = {
        "reth_amount_wei": reth_out,
        "eth_amount_wei": eth_redeemed,
        "burn_timestamp": 1_760_000_000,
    }
    exec_acc = compute_atomic_execution_accounting(
        venue="univ4",
        tx_hash="0x" + "bb" * 32,
        status=1,
        gas_used=gas_used,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=245_244,
        bribe_wei=bribe,
        executor_reth_before_wei=0,
        executor_reth_after_wei=0,
        executor_eth_before_wei=0,
        executor_eth_after_wei=net_profit,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - gas_used * base_fee,
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        tokens_burned_event=burn_evt,
        univ4_swap_event=evt,
    )
    assert exec_acc["venue"] == "univ4"
    assert exec_acc["path"] == "executeAtomicBurnUniV4"
    assert exec_acc["univ4_swap_event_verified"] is True
    assert exec_acc["zero_inventory_start"] is True
    assert exec_acc["zero_wei_residual"] is True
    assert exec_acc["eth_profit_wei"] == str(net_profit)
    assert exec_acc["delta_vs_competitor_gas"] == gas_used - 245_244

    # Synthetic backrun collateral explicitly marks `real_state_only: False`.
    synthetic_report = assemble_atomic_replay_report(
        venue="univ4",
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        fork_block_number=26_688_871,
        fork_block_hash="0x" + "34" * 32,
        fork_block_timestamp=1_760_000_000,
        fork_base_fee_wei=base_fee,
        ekubo_core_address=EKUBO_CORE_ADDRESS,
        ekubo_code_sha256="aa" * 32,
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        reth_code_sha256="bb" * 32,
        univ4_pool_manager_address=UNIV4_POOL_MANAGER_ADDRESS,
        univ4_code_sha256="cc" * 32,
        executor_address=executor_addr,
        minipools=(),
        univ4_fee=20_500,
        univ4_tick_spacing=205,
        univ4_amount_specified=-eth_in,
        univ4_sqrt_price_limit_x96=4_295_128_740,
        univ4_pool_id=UNIV4_ETH_RETH_POOL_ID,
        synthetic_backrun_collateral_wei=eth_redeemed,
        min_reth_out_wei=1,
        bribe_wei=bribe,
        min_net_eth_wei=1,
        competitor_gas=245_244,
        execution=exec_acc,
        retrieved_at="2026-12-23T17:00:00+00:00",
    )
    assert synthetic_report["venue"] == "univ4"
    assert synthetic_report["execution_eligible"] is False
    assert synthetic_report["release_permitted"] is False
    assert synthetic_report["real_state_only"] is False
    assert synthetic_report["synthetic_backrun_collateral_wei"] == str(eth_redeemed)
    assert synthetic_report["fork_provenance"]["real_state_only"] is False
    assert synthetic_report["fork_provenance"]["synthetic_backrun_collateral_wei"] == str(
        eth_redeemed
    )
    assert synthetic_report["comparison"]["matches_or_beats_competitor"] is True
    assert synthetic_report["comparison"]["invariants_passed"] is True
    _assert_no_floats(synthetic_report)
    body = {k: v for k, v in synthetic_report.items() if k != "report_sha256"}
    assert synthetic_report["report_sha256"] == sha256_hex(canonical_json(body))


@pytest.mark.skipif(
    not _has_local_anvil_and_artifacts(),
    reason="requires local `anvil` binary and compiled Foundry artifacts",
)
def test_run_atomic_fork_replay_on_w3_offline_local_cancun_anvil_univ4_e2e() -> None:
    """Exercise zero-inventory pure-atomic UniV4 against real canonical PoolManager on Anvil."""
    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--hardfork",
            "cancun",
            "--chain-id",
            "1",
            "--silent",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not w3.is_connected():
            time.sleep(0.05)
        assert w3.is_connected()

        deployer = Account.create()
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [deployer.address, hex(500 * 10**18)]
        )

        def _deploy(rel: str, *ctor_args: Any) -> Any:
            data = json.loads((Path("contracts/out") / rel).read_text(encoding="utf-8"))
            factory = w3.eth.contract(abi=data["abi"], bytecode=data["bytecode"]["object"])
            tx = factory.constructor(*ctor_args).build_transaction(
                {
                    "chainId": 1,
                    "nonce": w3.eth.get_transaction_count(deployer.address),
                    "gas": 8_000_000,
                    "gasPrice": w3.eth.gas_price or 1_000_000_000,
                }
            )
            signed = deployer.sign_transaction(tx)
            rcpt = w3.eth.wait_for_transaction_receipt(
                w3.eth.send_raw_transaction(signed.raw_transaction), timeout=15
            )
            assert rcpt["status"] == 1
            return w3.eth.contract(address=rcpt["contractAddress"], abi=data["abi"])

        def _send(fn_call: Any, *, value: int = 0) -> None:
            tx = fn_call.build_transaction(
                {
                    "chainId": 1,
                    "nonce": w3.eth.get_transaction_count(deployer.address),
                    "gas": 3_000_000,
                    "gasPrice": w3.eth.gas_price or 1_000_000_000,
                    "value": value,
                }
            )
            signed = deployer.sign_transaction(tx)
            rcpt = w3.eth.wait_for_transaction_receipt(
                w3.eth.send_raw_transaction(signed.raw_transaction), timeout=15
            )
            assert rcpt["status"] == 1

        mock_reth = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            1_178_000_000_000_000_000,
        )
        v4_manager = _deploy("PoolManager.sol/PoolManager.json", deployer.address)
        v4_helper = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            mock_reth.address,
        )

        # Initialize real Uniswap v4 20500/205 ETH/rETH pool & seed deep liquidity.
        pool_key = (
            "0x0000000000000000000000000000000000000000",
            mock_reth.address,
            20_500,
            205,
            "0x0000000000000000000000000000000000000000",
        )
        _send(v4_manager.functions.initialize(pool_key, 74_538_537_141_627_642_670_272_000_000))
        _send(mock_reth.functions.mint(v4_helper.address, 200 * 10**18))
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [v4_helper.address, hex(200 * 10**18)]
        )
        _send(
            v4_helper.functions.addLiquidity(
                pool_key,
                (-2050, 2050, 500 * 10**18, b"\x00" * 32),
            )
        )

        # Scenario 1: Exact parent-block backrun mirror (1 wei pre-existing collateral + synthetic).
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [mock_reth.address, hex(1)])
        synthetic_deposit = 1_000_000_000_000_000_000
        report_synthetic = run_atomic_fork_replay_on_w3(
            w3,
            venue="univ4",
            anvil_backend="local",
            hardfork="cancun",
            fork_url=rpc_url,
            reth_address=mock_reth.address,
            ekubo_core_address=EKUBO_CORE_ADDRESS,
            univ4_pool_manager_address=v4_manager.address,
            minipools=(),
            univ4_fee=20_500,
            univ4_tick_spacing=205,
            univ4_amount_specified=-871_200_000_000_000_000,
            univ4_sqrt_price_limit_x96="4295128740",
            fund_reth_collateral_wei=synthetic_deposit,
            bribe_wei=1_000_000_000_000_000,
            competitor_gas=245_244,
        )
        assert report_synthetic["schema"] == "oasis.atomic-reth-burn-fork-replay.v1"
        assert report_synthetic["venue"] == "univ4"
        assert report_synthetic["execution_eligible"] is False
        assert report_synthetic["release_permitted"] is False
        assert report_synthetic["real_state_only"] is False
        assert report_synthetic["synthetic_backrun_collateral_wei"] == str(synthetic_deposit)
        assert report_synthetic["execution"]["path"] == "executeAtomicBurnUniV4"
        assert report_synthetic["execution"]["status"] == 1
        assert report_synthetic["execution"]["zero_inventory_start"] is True
        assert report_synthetic["execution"]["zero_reth_residual"] is True
        assert report_synthetic["execution"]["positive_net_eth_profit"] is True
        assert report_synthetic["execution"]["zero_wei_residual"] is True
        assert report_synthetic["execution"]["tokens_burned_event_verified"] is True
        assert report_synthetic["execution"]["univ4_swap_event_verified"] is True
        assert report_synthetic["execution"]["univ4_pool_id"] == derive_univ4_pool_id(
            reth_address=mock_reth.address,
            fee=20_500,
            tick_spacing=205,
        )
        assert report_synthetic["comparison"]["invariants_passed"] is True
        _assert_no_floats(report_synthetic)

        # Scenario 2: Pure real-state (no synthetic funding) + exact-output UniV4 swap.
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_reth.address, hex(50 * 10**18)]
        )
        report_real = run_atomic_fork_replay_on_w3(
            w3,
            venue="univ4",
            anvil_backend="local",
            hardfork="cancun",
            fork_url=rpc_url,
            reth_address=mock_reth.address,
            ekubo_core_address=EKUBO_CORE_ADDRESS,
            univ4_pool_manager_address=v4_manager.address,
            minipools=(),
            univ4_fee=20_500,
            univ4_tick_spacing=205,
            univ4_amount_specified=250_000_000_000_000_000,
            univ4_sqrt_price_limit_x96="4295128740",
            fund_reth_collateral_wei=0,
            bribe_wei=0,
            competitor_gas=245_244,
        )
        assert report_real["real_state_only"] is True
        assert report_real["synthetic_backrun_collateral_wei"] == "0"
        assert report_real["execution"]["reth_burned_wei"] == "250000000000000000"
        assert report_real["execution"]["zero_wei_residual"] is True
        assert report_real["comparison"]["invariants_passed"] is True
        _assert_no_floats(report_real)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


def test_split_ekubo_univ4_accounting_single_burn_and_report() -> None:
    executor_addr = "0x5555555555555555555555555555555555555555"
    topic_burner = "0x" + ("0" * 24) + executor_addr[2:]
    ekubo_eth = 200_000_000_000_000_000
    ekubo_reth = 172_413_793_103_448_275
    univ4_eth = 671_200_000_000_000_000
    univ4_reth = 577_000_000_000_000_000
    total_eth_owed = ekubo_eth + univ4_eth
    total_reth = ekubo_reth + univ4_reth
    eth_redeemed = 882_809_448_275_862_067
    bribe = 100_000_000_000_000
    net_profit = eth_redeemed - total_eth_owed - bribe
    base_fee = 200_000_000
    gas_used = 290_000
    op_start = 10 * 10**18
    cb_start = 10 * 10**18

    burn_log = {
        "address": ROCKET_TOKEN_RETH_ADDRESS,
        "topics": [TOKENS_BURNED_TOPIC0, topic_burner],
        "data": "0x"
        + encode(
            ["uint256", "uint256", "uint256"], [total_reth, eth_redeemed, 1_760_000_000]
        ).hex(),
    }
    # Verify extract_all_tokens_burned_events vs duplicate burn detection.
    assert (
        len(
            extract_all_tokens_burned_events(
                [burn_log],
                expected_reth_address=ROCKET_TOKEN_RETH_ADDRESS,
                expected_burner=executor_addr,
            )
        )
        == 1
    )
    with pytest.raises(ValueError, match="at most 1"):
        extract_tokens_burned_event(
            [burn_log, burn_log],
            expected_reth_address=ROCKET_TOKEN_RETH_ADDRESS,
            expected_burner=executor_addr,
        )

    burn_evt = {
        "reth_amount_wei": total_reth,
        "eth_amount_wei": eth_redeemed,
        "burn_timestamp": 1_760_000_000,
    }
    ekubo_evt = {
        "sender": executor_addr,
        "pool_id": EKUBO_ETH_RETH_POOL_ID,
        "delta0": ekubo_eth,
        "delta1": -ekubo_reth,
        "data_bytes": 116,
        "is_known_eth_reth_pool": True,
    }
    univ4_evt = {
        "pool_id": UNIV4_ETH_RETH_POOL_ID,
        "sender": executor_addr,
        "amount0": -univ4_eth,
        "amount1": univ4_reth,
        "sqrt_price_x96": 74_401_412_061_116_157_733_357_855_518,
        "liquidity": 500 * 10**18,
        "tick": -1258,
        "fee": 20_500,
        "pool_id_matches": True,
    }

    exec_acc = compute_atomic_execution_accounting(
        venue="split_ekubo_univ4",
        tx_hash="0x" + "cc" * 32,
        status=1,
        gas_used=gas_used,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=309_660,
        bribe_wei=bribe,
        executor_reth_before_wei=0,
        executor_reth_after_wei=0,
        executor_eth_before_wei=0,
        executor_eth_after_wei=net_profit,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - gas_used * base_fee,
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        tokens_burned_event=burn_evt,
        tokens_burned_event_count=1,
        ekubo_swap_event=ekubo_evt,
        univ4_swap_event=univ4_evt,
    )
    assert exec_acc["venue"] == "split_ekubo_univ4"
    assert exec_acc["path"] == "executeAtomicBurnEkuboUniV4Split"
    assert exec_acc["ekubo_swap_event_verified"] is True
    assert exec_acc["univ4_swap_event_verified"] is True
    assert exec_acc["single_burn_verified"] is True
    assert exec_acc["tokens_burned_event_count"] == 1
    assert exec_acc["eth_owed_wei"] == str(total_eth_owed)
    assert exec_acc["reth_swapped_wei"] == str(total_reth)
    assert exec_acc["ekubo_eth_owed_wei"] == str(ekubo_eth)
    assert exec_acc["ekubo_reth_swapped_wei"] == str(ekubo_reth)
    assert exec_acc["univ4_eth_owed_wei"] == str(univ4_eth)
    assert exec_acc["univ4_reth_swapped_wei"] == str(univ4_reth)
    assert exec_acc["zero_inventory_start"] is True
    assert exec_acc["zero_wei_residual"] is True
    assert exec_acc["eth_profit_wei"] == str(net_profit)

    # Duplicate burn count fails single-burn & zero-wei-residual invariants.
    dup_burn_acc = compute_atomic_execution_accounting(
        venue="split_ekubo_univ4",
        tx_hash="0x" + "dd" * 32,
        status=1,
        gas_used=gas_used,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=309_660,
        bribe_wei=bribe,
        executor_reth_before_wei=0,
        executor_reth_after_wei=0,
        executor_eth_before_wei=0,
        executor_eth_after_wei=net_profit,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - gas_used * base_fee,
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        tokens_burned_event=burn_evt,
        tokens_burned_event_count=2,
        ekubo_swap_event=ekubo_evt,
        univ4_swap_event=univ4_evt,
    )
    assert dup_burn_acc["single_burn_verified"] is False
    assert dup_burn_acc["tokens_burned_event_verified"] is False
    assert dup_burn_acc["zero_wei_residual"] is False

    # Missing either leg fails swap verification & invariants.
    missing_leg_acc = compute_atomic_execution_accounting(
        venue="split_ekubo_univ4",
        tx_hash="0x" + "ee" * 32,
        status=1,
        gas_used=gas_used,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=309_660,
        bribe_wei=bribe,
        executor_reth_before_wei=0,
        executor_reth_after_wei=0,
        executor_eth_before_wei=0,
        executor_eth_after_wei=net_profit,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - gas_used * base_fee,
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        tokens_burned_event=burn_evt,
        tokens_burned_event_count=1,
        ekubo_swap_event=ekubo_evt,
        univ4_swap_event=None,
    )
    assert missing_leg_acc["swap_event_verified"] is False
    assert missing_leg_acc["zero_wei_residual"] is False

    report = assemble_atomic_replay_report(
        venue="split_ekubo_univ4",
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        fork_block_number=26_688_871,
        fork_block_hash="0x" + "56" * 32,
        fork_block_timestamp=1_760_000_000,
        fork_base_fee_wei=base_fee,
        ekubo_core_address=EKUBO_CORE_ADDRESS,
        ekubo_code_sha256="aa" * 32,
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        reth_code_sha256="bb" * 32,
        univ4_pool_manager_address=UNIV4_POOL_MANAGER_ADDRESS,
        univ4_code_sha256="cc" * 32,
        executor_address=executor_addr,
        minipools=(),
        pool_config_hex="0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8",
        sqrt_ratio_limit=0x400065A8177FAE27,
        eth_swap_in_wei=ekubo_eth,
        skip_ahead=0,
        univ4_fee=20_500,
        univ4_tick_spacing=205,
        univ4_amount_specified=-univ4_eth,
        univ4_sqrt_price_limit_x96=4_295_128_740,
        univ4_pool_id=UNIV4_ETH_RETH_POOL_ID,
        synthetic_backrun_collateral_wei=eth_redeemed,
        min_reth_out_wei=1,
        bribe_wei=bribe,
        min_net_eth_wei=1,
        competitor_gas=309_660,
        execution=exec_acc,
        retrieved_at="2026-12-24T12:00:00+00:00",
    )
    assert report["venue"] == "split_ekubo_univ4"
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["real_state_only"] is False
    assert report["synthetic_backrun_collateral_wei"] == str(eth_redeemed)
    assert report["replay_inputs"]["venue"] == "split_ekubo_univ4"
    assert report["replay_inputs"]["eth_swap_in_wei"] == str(ekubo_eth)
    assert report["replay_inputs"]["univ4_amount_specified"] == str(-univ4_eth)
    assert report["comparison"]["invariants_passed"] is True
    _assert_no_floats(report)
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body))


@pytest.mark.skipif(
    not _has_local_anvil_and_artifacts(),
    reason="requires local `anvil` binary and compiled Foundry artifacts",
)
def test_run_atomic_fork_replay_on_w3_offline_local_cancun_anvil_split_e2e() -> None:
    """Exercise nested Ekubo + UniV4 single-burn split offline on loopback Cancun Anvil."""
    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--hardfork",
            "cancun",
            "--chain-id",
            "1",
            "--silent",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not w3.is_connected():
            time.sleep(0.05)
        assert w3.is_connected()

        deployer = Account.create()
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [deployer.address, hex(500 * 10**18)]
        )

        def _deploy(rel: str, *ctor_args: Any) -> Any:
            data = json.loads((Path("contracts/out") / rel).read_text(encoding="utf-8"))
            factory = w3.eth.contract(abi=data["abi"], bytecode=data["bytecode"]["object"])
            tx = factory.constructor(*ctor_args).build_transaction(
                {
                    "chainId": 1,
                    "nonce": w3.eth.get_transaction_count(deployer.address),
                    "gas": 8_000_000,
                    "gasPrice": w3.eth.gas_price or 1_000_000_000,
                }
            )
            signed = deployer.sign_transaction(tx)
            rcpt = w3.eth.wait_for_transaction_receipt(
                w3.eth.send_raw_transaction(signed.raw_transaction), timeout=15
            )
            assert rcpt["status"] == 1
            return w3.eth.contract(address=rcpt["contractAddress"], abi=data["abi"])

        def _send(fn_call: Any, *, value: int = 0) -> None:
            tx = fn_call.build_transaction(
                {
                    "chainId": 1,
                    "nonce": w3.eth.get_transaction_count(deployer.address),
                    "gas": 3_000_000,
                    "gasPrice": w3.eth.gas_price or 1_000_000_000,
                    "value": value,
                }
            )
            signed = deployer.sign_transaction(tx)
            rcpt = w3.eth.wait_for_transaction_receipt(
                w3.eth.send_raw_transaction(signed.raw_transaction), timeout=15
            )
            assert rcpt["status"] == 1

        mock_reth = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            1_178_000_000_000_000_000,
        )
        mock_ekubo = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            mock_reth.address,
            1_160_000_000_000_000_000,
        )
        mock_mp = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketMinipool.json",
            mock_reth.address,
        )
        v4_manager = _deploy("PoolManager.sol/PoolManager.json", deployer.address)
        v4_helper = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            mock_reth.address,
        )

        # Initialize real Uniswap v4 20500/205 pool & seed both venues + Rocket Pool collateral.
        pool_key = (
            "0x0000000000000000000000000000000000000000",
            mock_reth.address,
            20_500,
            205,
            "0x0000000000000000000000000000000000000000",
        )
        _send(v4_manager.functions.initialize(pool_key, 74_538_537_141_627_642_670_272_000_000))
        _send(mock_reth.functions.mint(v4_helper.address, 200 * 10**18))
        _send(mock_reth.functions.mint(mock_ekubo.address, 100 * 10**18))
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [v4_helper.address, hex(200 * 10**18)]
        )
        _send(
            v4_helper.functions.addLiquidity(
                pool_key,
                (-2050, 2050, 500 * 10**18, b"\x00" * 32),
            )
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_reth.address, hex(100 * 10**18)]
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_mp.address, hex(5 * 10**18)]
        )
        _send(mock_mp.functions.setRewardBalance(10**16))

        # Scenario 1: Real state (no synthetic funding), 1 minipool, exact-in BOTH legs.
        report_real = run_atomic_fork_replay_on_w3(
            w3,
            venue="split_ekubo_univ4",
            anvil_backend="local",
            hardfork="cancun",
            fork_url=rpc_url,
            reth_address=mock_reth.address,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            minipools=(mock_mp.address.lower(),),
            eth_swap_in_wei=500_000_000_000_000_000,
            univ4_fee=20_500,
            univ4_tick_spacing=205,
            univ4_amount_specified=-1_000_000_000_000_000_000,
            univ4_sqrt_price_limit_x96="4295128740",
            fund_reth_collateral_wei=0,
            bribe_wei=100_000_000_000_000,
            competitor_gas=309_660,
        )
        assert report_real["schema"] == "oasis.atomic-reth-burn-fork-replay.v1"
        assert report_real["venue"] == "split_ekubo_univ4"
        assert report_real["execution_eligible"] is False
        assert report_real["release_permitted"] is False
        assert report_real["real_state_only"] is True
        assert report_real["synthetic_backrun_collateral_wei"] == "0"
        ex = report_real["execution"]
        assert ex["path"] == "executeAtomicBurnEkuboUniV4Split"
        assert ex["status"] == 1
        assert ex["zero_inventory_start"] is True
        assert ex["zero_reth_residual"] is True
        assert ex["positive_net_eth_profit"] is True
        assert ex["zero_wei_residual"] is True
        assert ex["tokens_burned_event_count"] == 1
        assert ex["single_burn_verified"] is True
        assert ex["tokens_burned_event_verified"] is True
        assert ex["ekubo_swap_event_verified"] is True
        assert ex["univ4_swap_event_verified"] is True
        assert int(ex["reth_burned_wei"]) == (
            int(ex["ekubo_reth_swapped_wei"]) + int(ex["univ4_reth_swapped_wei"])
        )
        assert int(ex["eth_owed_wei"]) == (
            int(ex["ekubo_eth_owed_wei"]) + int(ex["univ4_eth_owed_wei"])
        )
        assert ex["eth_owed_wei"] == "1500000000000000000"
        assert ex["univ4_pool_id"] == derive_univ4_pool_id(
            reth_address=mock_reth.address,
            fee=20_500,
            tick_spacing=205,
        )
        assert report_real["comparison"]["invariants_passed"] is True
        _assert_no_floats(report_real)

        # Scenario 2: Synthetic backrun collateral + exact-out UniV4 leg + 0 minipools.
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [mock_reth.address, hex(1)])
        synthetic_deposit = 2_000_000_000_000_000_000
        report_synth = run_atomic_fork_replay_on_w3(
            w3,
            venue="split_ekubo_univ4",
            anvil_backend="local",
            hardfork="cancun",
            fork_url=rpc_url,
            reth_address=mock_reth.address,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            minipools=(),
            eth_swap_in_wei=300_000_000_000_000_000,
            univ4_fee=20_500,
            univ4_tick_spacing=205,
            univ4_amount_specified=500_000_000_000_000_000,
            univ4_sqrt_price_limit_x96="4295128740",
            fund_reth_collateral_wei=synthetic_deposit,
            bribe_wei=50_000_000_000_000,
            competitor_gas=309_660,
        )
        assert report_synth["real_state_only"] is False
        assert report_synth["synthetic_backrun_collateral_wei"] == str(synthetic_deposit)
        assert report_synth["execution"]["single_burn_verified"] is True
        assert report_synth["execution"]["tokens_burned_event_count"] == 1
        assert report_synth["execution"]["ekubo_swap_event_verified"] is True
        assert report_synth["execution"]["univ4_swap_event_verified"] is True
        assert report_synth["execution"]["univ4_reth_swapped_wei"] == "500000000000000000"
        assert report_synth["execution"]["zero_wei_residual"] is True
        assert report_synth["comparison"]["invariants_passed"] is True
        _assert_no_floats(report_synth)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


def test_tri_split_cli_validation_and_abi_encoding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(
        [
            "--venue",
            "tri_split_ekubo_univ4_univ3",
            "--out",
            "reports/tri_split.json",
        ]
    )
    assert args.venue == "tri_split_ekubo_univ4_univ3"
    assert args.univ3_pool.lower() == UNIV3_100_POOL_ADDRESS.lower()
    assert args.weth_address.lower() == WETH_ADDRESS.lower()
    assert args.univ3_reth_out_wei == 1_000_000_000_000_000_000
    assert args.max_univ3_weth_in_wei == 2_000_000_000_000_000_000

    custom_pool = "0x3333333333333333333333333333333333333333"
    custom_weth = "0x4444444444444444444444444444444444444444"
    args2 = parser.parse_args(
        [
            "--venue",
            "tri_split_ekubo_univ4_univ3",
            "--univ3-pool",
            custom_pool,
            "--weth-address",
            custom_weth,
            "--univ3-reth-out-wei",
            "5000000000000000000",
            "--univ3-sqrt-price-limit-x96",
            "100000000000000000000000000000",
            "--max-univ3-weth-in-wei",
            "6000000000000000000",
            "--out",
            "reports/tri_split_custom.json",
        ]
    )
    assert args2.univ3_pool == custom_pool
    assert args2.weth_address == custom_weth
    assert args2.univ3_reth_out_wei == 5_000_000_000_000_000_000
    assert args2.max_univ3_weth_in_wei == 6_000_000_000_000_000_000

    # Fail-closed validation runs BEFORE checking anvil binary.
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    base_kwargs: dict[str, Any] = {
        "out_path": tmp_path / "out.json",
        "venue": "tri_split_ekubo_univ4_univ3",
        "anvil_backend": "local",
        "fork_url": "https://eth.drpc.org",
        "fork_block": 26_688_871,
        "minipools": (),
    }
    with pytest.raises(ValueError, match="univ3_pool"):
        run_atomic_fork_replay(
            **base_kwargs, univ3_pool="0x0000000000000000000000000000000000000000"
        )
    with pytest.raises(ValueError, match="weth_address"):
        run_atomic_fork_replay(
            **base_kwargs, weth_address="0x0000000000000000000000000000000000000000"
        )
    with pytest.raises(ValueError, match="univ3_reth_out_wei"):
        run_atomic_fork_replay(**base_kwargs, univ3_reth_out_wei=0)
    with pytest.raises(ValueError, match="univ3_reth_out_wei"):
        run_atomic_fork_replay(**base_kwargs, univ3_reth_out_wei=(1 << 128))
    with pytest.raises(ValueError, match="max_univ3_weth_in_wei"):
        run_atomic_fork_replay(**base_kwargs, max_univ3_weth_in_wei=0)
    with pytest.raises(ValueError, match="max_univ3_weth_in_wei"):
        run_atomic_fork_replay(**base_kwargs, max_univ3_weth_in_wei=(1 << 128))
    with pytest.raises(ValueError, match="univ3_sqrt_price_limit_x96"):
        run_atomic_fork_replay(**base_kwargs, univ3_sqrt_price_limit_x96="4295128739")

    # Verify ABI encoding against compiled Foundry artifact when present.
    artifacts_dir = Path("contracts/out")
    if (
        artifacts_dir / "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json"
    ).is_file():
        abi, _bytecode = load_atomic_executor_artifact(artifacts_dir)
        w3 = Web3()
        contract = w3.eth.contract(
            address=Web3.to_checksum_address("0x5555555555555555555555555555555555555555"),
            abi=abi,
        )
        pool_key = (
            Web3.to_checksum_address("0x0000000000000000000000000000000000000000"),
            Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
            20_500,
            205,
            Web3.to_checksum_address("0x0000000000000000000000000000000000000000"),
        )
        tri_params: tuple[Any, ...] = (
            1_800_000_000,
            bytes.fromhex("00000000000000000000000000000000000000000020c49ba5e353f7800003e8"),
            0x400065A8177FAE27,
            500_000_000_000_000_000,
            0,
            pool_key,
            -500_000_000_000_000_000,
            4_295_128_740,
            Web3.to_checksum_address(UNIV3_100_POOL_ADDRESS),
            1_000_000_000_000_000_000,
            1_461_446_703_485_210_103_287_273_052_203_988_822_378_723_970_341,
            2_000_000_000_000_000_000,
            1,
            100_000_000_000_000,
            1,
            [],
        )
        calldata = contract.functions.executeAtomicBurnTriSplit(
            tri_params
        )._encode_transaction_data()
        assert isinstance(calldata, str) and calldata.startswith("0x") and len(calldata) > 10
        approve_data = contract.functions.setApprovedUniV3Pool(
            Web3.to_checksum_address(UNIV3_100_POOL_ADDRESS),
            Web3.to_checksum_address(WETH_ADDRESS),
        )._encode_transaction_data()
        assert (
            isinstance(approve_data, str)
            and approve_data.startswith("0x")
            and len(approve_data) == 138
        )


def test_tri_split_univ3_event_extraction_accounting_and_report() -> None:
    assert UNIV3_SWAP_TOPIC0 == (
        "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
    )
    executor_addr = "0x5555555555555555555555555555555555555555"
    topic_exec = "0x" + ("0" * 24) + executor_addr[2:]
    ekubo_eth = 200_000_000_000_000_000
    ekubo_reth = 172_413_793_103_448_275
    univ4_eth = 500_000_000_000_000_000
    univ4_reth = 431_034_482_758_620_689
    univ3_reth = 1_000_000_000_000_000_000
    univ3_weth = 1_160_000_000_000_000_000
    total_eth_owed = ekubo_eth + univ4_eth + univ3_weth
    total_reth = ekubo_reth + univ4_reth + univ3_reth
    eth_redeemed = (total_reth * 1_178_000_000_000_000_000) // 10**18
    bribe = 100_000_000_000_000
    net_profit = eth_redeemed - total_eth_owed - bribe
    base_fee = 200_000_000
    gas_used = 365_000
    op_start = 10 * 10**18
    cb_start = 10 * 10**18

    v3_log = {
        "address": UNIV3_100_POOL_ADDRESS,
        "topics": [UNIV3_SWAP_TOPIC0, topic_exec, topic_exec],
        "data": "0x"
        + encode(
            ["int256", "int256", "uint160", "uint128", "int24"],
            [-univ3_reth, univ3_weth, 86_000_000_000_000_000_000_000_000_000, 500 * 10**18, 1480],
        ).hex(),
    }
    decoded_v3 = extract_univ3_swap_event(
        [v3_log],
        expected_pool_address=UNIV3_100_POOL_ADDRESS,
        expected_sender=executor_addr,
    )
    assert decoded_v3 is not None
    assert decoded_v3["pool"] == UNIV3_100_POOL_ADDRESS.lower()
    assert decoded_v3["amount0"] == -univ3_reth
    assert decoded_v3["amount1"] == univ3_weth
    assert decoded_v3["tick"] == 1480

    # Fail-closed malformed UniV3 logs.
    bad_len_log = {**v3_log, "data": "0x" + "00" * 128}
    with pytest.raises(ValueError, match="unexpected UniV3 Swap data length"):
        extract_univ3_swap_event(
            [bad_len_log],
            expected_pool_address=UNIV3_100_POOL_ADDRESS,
            expected_sender=executor_addr,
        )
    bad_sqrt_log = {
        **v3_log,
        "data": "0x"
        + encode(
            ["int256", "int256", "uint160", "uint128", "int24"],
            [-univ3_reth, univ3_weth, 1, 500 * 10**18, 1480],
        ).hex(),
    }
    with pytest.raises(ValueError, match="sqrtPriceX96 out of bounds"):
        extract_univ3_swap_event(
            [bad_sqrt_log],
            expected_pool_address=UNIV3_100_POOL_ADDRESS,
            expected_sender=executor_addr,
        )

    burn_evt = {
        "reth_amount_wei": total_reth,
        "eth_amount_wei": eth_redeemed,
        "burn_timestamp": 1_760_000_000,
    }
    ekubo_evt = {
        "sender": executor_addr,
        "pool_id": EKUBO_ETH_RETH_POOL_ID,
        "delta0": ekubo_eth,
        "delta1": -ekubo_reth,
        "data_bytes": 116,
        "is_known_eth_reth_pool": True,
    }
    univ4_evt = {
        "pool_id": UNIV4_ETH_RETH_POOL_ID,
        "sender": executor_addr,
        "amount0": -univ4_eth,
        "amount1": univ4_reth,
        "sqrt_price_x96": 74_401_412_061_116_157_733_357_855_518,
        "liquidity": 500 * 10**18,
        "tick": -1258,
        "fee": 20_500,
        "pool_id_matches": True,
    }

    exec_acc = compute_atomic_execution_accounting(
        venue="tri_split_ekubo_univ4_univ3",
        tx_hash="0x" + "ab" * 32,
        status=1,
        gas_used=gas_used,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=309_660,
        bribe_wei=bribe,
        executor_reth_before_wei=0,
        executor_reth_after_wei=0,
        executor_eth_before_wei=0,
        executor_eth_after_wei=net_profit,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - gas_used * base_fee,
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        tokens_burned_event=burn_evt,
        tokens_burned_event_count=1,
        ekubo_swap_event=ekubo_evt,
        univ4_swap_event=univ4_evt,
        univ3_swap_event=decoded_v3,
    )
    assert exec_acc["venue"] == "tri_split_ekubo_univ4_univ3"
    assert exec_acc["path"] == "executeAtomicBurnTriSplit"
    assert exec_acc["tokens_burned_event_count"] == 1
    assert exec_acc["single_burn_verified"] is True
    assert exec_acc["ekubo_swap_event_verified"] is True
    assert exec_acc["univ4_swap_event_verified"] is True
    assert exec_acc["univ3_swap_event_verified"] is True
    assert exec_acc["tri_venue_swap_events_verified"] is True
    assert exec_acc["zero_inventory_start"] is True
    assert exec_acc["zero_reth_residual"] is True
    assert exec_acc["zero_wei_residual"] is True
    assert exec_acc["eth_owed_wei"] == str(total_eth_owed)
    assert exec_acc["reth_swapped_wei"] == str(total_reth)
    assert exec_acc["univ3_weth_owed_wei"] == str(univ3_weth)
    assert exec_acc["univ3_reth_swapped_wei"] == str(univ3_reth)

    # Missing UniV3 leg fails tri-venue verification & zero-wei residual.
    missing_v3 = compute_atomic_execution_accounting(
        venue="tri_split_ekubo_univ4_univ3",
        tx_hash="0x" + "ac" * 32,
        status=1,
        gas_used=gas_used,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=309_660,
        bribe_wei=bribe,
        executor_reth_before_wei=0,
        executor_reth_after_wei=0,
        executor_eth_before_wei=0,
        executor_eth_after_wei=net_profit,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - gas_used * base_fee,
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        tokens_burned_event=burn_evt,
        tokens_burned_event_count=1,
        ekubo_swap_event=ekubo_evt,
        univ4_swap_event=univ4_evt,
        univ3_swap_event=None,
    )
    assert missing_v3["univ3_swap_event_verified"] is False
    assert missing_v3["tri_venue_swap_events_verified"] is False
    assert missing_v3["zero_wei_residual"] is False

    report = assemble_atomic_replay_report(
        venue="tri_split_ekubo_univ4_univ3",
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        fork_block_number=26_688_871,
        fork_block_hash="0x" + "78" * 32,
        fork_block_timestamp=1_760_000_000,
        fork_base_fee_wei=base_fee,
        ekubo_core_address=EKUBO_CORE_ADDRESS,
        ekubo_code_sha256="aa" * 32,
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        reth_code_sha256="bb" * 32,
        univ4_pool_manager_address=UNIV4_POOL_MANAGER_ADDRESS,
        univ4_code_sha256="cc" * 32,
        univ3_pool_address=UNIV3_100_POOL_ADDRESS,
        univ3_pool_code_sha256="dd" * 32,
        weth_address=WETH_ADDRESS,
        weth_code_sha256="ee" * 32,
        executor_address=executor_addr,
        minipools=(),
        pool_config_hex="0x00000000000000000000000000000000000000000020c49ba5e353f7800003e8",
        sqrt_ratio_limit=0x400065A8177FAE27,
        eth_swap_in_wei=ekubo_eth,
        skip_ahead=0,
        univ4_fee=20_500,
        univ4_tick_spacing=205,
        univ4_amount_specified=-univ4_eth,
        univ4_sqrt_price_limit_x96=4_295_128_740,
        univ4_pool_id=UNIV4_ETH_RETH_POOL_ID,
        univ3_reth_out_wei=univ3_reth,
        max_univ3_weth_in_wei=2_000_000_000_000_000_000,
        min_reth_out_wei=1,
        bribe_wei=bribe,
        min_net_eth_wei=1,
        competitor_gas=309_660,
        execution=exec_acc,
        retrieved_at="2026-12-24T17:45:00+00:00",
    )
    assert report["venue"] == "tri_split_ekubo_univ4_univ3"
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["fork_provenance"]["univ3_pool_address"] == UNIV3_100_POOL_ADDRESS.lower()
    assert report["fork_provenance"]["weth_address"] == WETH_ADDRESS.lower()
    assert report["replay_inputs"]["univ3_reth_out_wei"] == str(univ3_reth)
    assert report["comparison"]["invariants_passed"] is True
    _assert_no_floats(report)
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body))


@pytest.mark.skipif(
    not _has_local_anvil_and_artifacts(),
    reason="requires local `anvil` binary and compiled Foundry artifacts",
)
def test_run_atomic_fork_replay_on_w3_offline_local_cancun_anvil_tri_split_e2e() -> None:
    """Exercise 3-venue Ekubo + UniV4 + UniV3 single-burn split offline on Cancun Anvil."""
    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--hardfork",
            "cancun",
            "--chain-id",
            "1",
            "--silent",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not w3.is_connected():
            time.sleep(0.05)
        assert w3.is_connected()

        deployer = Account.create()
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [deployer.address, hex(500 * 10**18)]
        )

        def _deploy(rel: str, *ctor_args: Any) -> Any:
            data = json.loads((Path("contracts/out") / rel).read_text(encoding="utf-8"))
            factory = w3.eth.contract(abi=data["abi"], bytecode=data["bytecode"]["object"])
            tx = factory.constructor(*ctor_args).build_transaction(
                {
                    "chainId": 1,
                    "nonce": w3.eth.get_transaction_count(deployer.address),
                    "gas": 8_000_000,
                    "gasPrice": w3.eth.gas_price or 1_000_000_000,
                }
            )
            signed = deployer.sign_transaction(tx)
            rcpt = w3.eth.wait_for_transaction_receipt(
                w3.eth.send_raw_transaction(signed.raw_transaction), timeout=15
            )
            assert rcpt["status"] == 1
            return w3.eth.contract(address=rcpt["contractAddress"], abi=data["abi"])

        def _send(fn_call: Any, *, value: int = 0) -> None:
            tx = fn_call.build_transaction(
                {
                    "chainId": 1,
                    "nonce": w3.eth.get_transaction_count(deployer.address),
                    "gas": 3_000_000,
                    "gasPrice": w3.eth.gas_price or 1_000_000_000,
                    "value": value,
                }
            )
            signed = deployer.sign_transaction(tx)
            rcpt = w3.eth.wait_for_transaction_receipt(
                w3.eth.send_raw_transaction(signed.raw_transaction), timeout=15
            )
            assert rcpt["status"] == 1

        mock_reth = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            1_178_000_000_000_000_000,
        )
        mock_ekubo = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            mock_reth.address,
            1_160_000_000_000_000_000,
        )
        mock_mp = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketMinipool.json",
            mock_reth.address,
        )
        v4_manager = _deploy("PoolManager.sol/PoolManager.json", deployer.address)
        v4_helper = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            mock_reth.address,
        )
        mock_weth = _deploy("OasisAtomicRethBurnExecutor.t.sol/MockWETH9.json")
        mock_v3_pool = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockUniswapV3Pool.json",
            mock_reth.address,
            mock_weth.address,
            1_160_000_000_000_000_000,
        )

        pool_key = (
            "0x0000000000000000000000000000000000000000",
            mock_reth.address,
            20_500,
            205,
            "0x0000000000000000000000000000000000000000",
        )
        _send(v4_manager.functions.initialize(pool_key, 74_538_537_141_627_642_670_272_000_000))
        _send(mock_reth.functions.mint(v4_helper.address, 200 * 10**18))
        _send(mock_reth.functions.mint(mock_ekubo.address, 100 * 10**18))
        _send(mock_reth.functions.mint(mock_v3_pool.address, 100 * 10**18))
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [v4_helper.address, hex(200 * 10**18)]
        )
        _send(
            v4_helper.functions.addLiquidity(
                pool_key,
                (-2050, 2050, 500 * 10**18, b"\x00" * 32),
            )
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_reth.address, hex(100 * 10**18)]
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_mp.address, hex(5 * 10**18)]
        )
        _send(mock_mp.functions.setRewardBalance(10**16))

        report = run_atomic_fork_replay_on_w3(
            w3,
            venue="tri_split_ekubo_univ4_univ3",
            anvil_backend="local",
            hardfork="cancun",
            fork_url=rpc_url,
            reth_address=mock_reth.address,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            univ3_pool=mock_v3_pool.address,
            weth_address=mock_weth.address,
            minipools=(mock_mp.address.lower(),),
            eth_swap_in_wei=500_000_000_000_000_000,
            univ4_fee=20_500,
            univ4_tick_spacing=205,
            univ4_amount_specified=-1_000_000_000_000_000_000,
            univ4_sqrt_price_limit_x96="4295128740",
            univ3_reth_out_wei=2_000_000_000_000_000_000,
            max_univ3_weth_in_wei=3_000_000_000_000_000_000,
            fund_reth_collateral_wei=0,
            bribe_wei=100_000_000_000_000,
            competitor_gas=309_660,
        )
        assert report["schema"] == "oasis.atomic-reth-burn-fork-replay.v1"
        assert report["venue"] == "tri_split_ekubo_univ4_univ3"
        assert report["execution_eligible"] is False
        assert report["release_permitted"] is False
        assert report["real_state_only"] is True
        ex = report["execution"]
        assert ex["path"] == "executeAtomicBurnTriSplit"
        assert ex["status"] == 1
        assert ex["tokens_burned_event_count"] == 1
        assert ex["single_burn_verified"] is True
        assert ex["ekubo_swap_event_verified"] is True
        assert ex["univ4_swap_event_verified"] is True
        assert ex["univ3_swap_event_verified"] is True
        assert ex["tri_venue_swap_events_verified"] is True
        assert ex["zero_inventory_start"] is True
        assert ex["zero_reth_residual"] is True
        assert ex["zero_wei_residual"] is True
        assert ex["positive_net_eth_profit"] is True
        assert int(ex["reth_burned_wei"]) == (
            int(ex["ekubo_reth_swapped_wei"])
            + int(ex["univ4_reth_swapped_wei"])
            + int(ex["univ3_reth_swapped_wei"])
        )
        assert int(ex["eth_owed_wei"]) == (
            int(ex["ekubo_eth_owed_wei"])
            + int(ex["univ4_eth_owed_wei"])
            + int(ex["univ3_weth_owed_wei"])
        )
        assert ex["univ3_reth_swapped_wei"] == "2000000000000000000"
        assert report["comparison"]["invariants_passed"] is True
        _assert_no_floats(report)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


def test_split_univ4_univ3_cli_validation_and_abi_encoding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(
        [
            "--venue",
            "split_univ4_univ3",
            "--out",
            "reports/split_v4v3.json",
        ]
    )
    assert args.venue == "split_univ4_univ3"
    assert args.univ3_pool.lower() == UNIV3_100_POOL_ADDRESS.lower()
    assert args.weth_address.lower() == WETH_ADDRESS.lower()
    assert args.univ3_reth_out_wei == 1_000_000_000_000_000_000
    assert args.max_univ3_weth_in_wei == 2_000_000_000_000_000_000

    # Fail-closed validation runs BEFORE checking anvil binary.
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    base_kwargs: dict[str, Any] = {
        "out_path": tmp_path / "out.json",
        "venue": "split_univ4_univ3",
        "anvil_backend": "local",
        "fork_url": "https://eth.drpc.org",
        "fork_block": 26_701_700,
        "minipools": (),
    }
    with pytest.raises(ValueError, match="univ3_pool"):
        run_atomic_fork_replay(
            **base_kwargs, univ3_pool="0x0000000000000000000000000000000000000000"
        )
    with pytest.raises(ValueError, match="weth_address"):
        run_atomic_fork_replay(
            **base_kwargs, weth_address="0x0000000000000000000000000000000000000000"
        )
    with pytest.raises(ValueError, match="univ3_reth_out_wei"):
        run_atomic_fork_replay(**base_kwargs, univ3_reth_out_wei=0)
    with pytest.raises(ValueError, match="max_univ3_weth_in_wei"):
        run_atomic_fork_replay(**base_kwargs, max_univ3_weth_in_wei=0)
    with pytest.raises(ValueError, match="univ4_amount_specified"):
        run_atomic_fork_replay(**base_kwargs, univ4_amount_specified=0)

    # Ekubo-only fields are ignored for split_univ4_univ3 validation.
    validated = validate_replay_params(
        venue="split_univ4_univ3",
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        fork_block=26_701_700,
        minipools=(),
        eth_swap_in_wei=0,
        min_reth_out_wei=1,
        bribe_wei=0,
        min_net_eth_wei=1,
        competitor_gas=300_000,
        startup_timeout_s=10,
    )
    assert validated["venue"] == "split_univ4_univ3"

    artifacts_dir = Path("contracts/out")
    if (
        artifacts_dir / "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json"
    ).is_file():
        abi, _bytecode = load_atomic_executor_artifact(artifacts_dir)
        w3 = Web3()
        contract = w3.eth.contract(
            address=Web3.to_checksum_address("0x5555555555555555555555555555555555555555"),
            abi=abi,
        )
        pool_key = (
            Web3.to_checksum_address("0x0000000000000000000000000000000000000000"),
            Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
            20_500,
            205,
            Web3.to_checksum_address("0x0000000000000000000000000000000000000000"),
        )
        v4v3_params: tuple[Any, ...] = (
            1_800_000_000,
            pool_key,
            -500_000_000_000_000_000,
            4_295_128_740,
            Web3.to_checksum_address(UNIV3_100_POOL_ADDRESS),
            1_000_000_000_000_000_000,
            1_461_446_703_485_210_103_287_273_052_203_988_822_378_723_970_341,
            2_000_000_000_000_000_000,
            1,
            100_000_000_000_000,
            1,
            [],
        )
        calldata = contract.functions.executeAtomicBurnUniV4UniV3Split(
            v4v3_params
        )._encode_transaction_data()
        assert isinstance(calldata, str) and calldata.startswith("0x") and len(calldata) > 10


def test_split_univ4_univ3_accounting_and_report() -> None:
    executor_addr = "0x5555555555555555555555555555555555555555"
    univ4_eth = 500_000_000_000_000_000
    univ4_reth = 431_034_482_758_620_689
    univ3_reth = 1_000_000_000_000_000_000
    univ3_weth = 1_160_000_000_000_000_000
    total_eth_owed = univ4_eth + univ3_weth
    total_reth = univ4_reth + univ3_reth
    eth_redeemed = (total_reth * 1_178_000_000_000_000_000) // 10**18
    bribe = 100_000_000_000_000
    net_profit = eth_redeemed - total_eth_owed - bribe
    base_fee = 200_000_000
    gas_used = 305_000
    op_start = 10 * 10**18
    cb_start = 10 * 10**18

    burn_evt = {
        "reth_amount_wei": total_reth,
        "eth_amount_wei": eth_redeemed,
        "burn_timestamp": 1_760_000_000,
    }
    univ4_evt = {
        "pool_id": UNIV4_ETH_RETH_POOL_ID,
        "pool_id_matches": True,
        "sender": executor_addr,
        "amount0": -univ4_eth,
        "amount1": univ4_reth,
        "sqrt_price_x96": 74_538_537_141_627_642_670_272_000_000,
        "liquidity": 500 * 10**18,
        "tick": -1200,
        "fee": 20_500,
    }
    univ3_evt = {
        "pool": UNIV3_100_POOL_ADDRESS.lower(),
        "sender": executor_addr,
        "recipient": executor_addr,
        "amount0": -univ3_reth,
        "amount1": univ3_weth,
        "sqrt_price_x96": 86_000_000_000_000_000_000_000_000_000,
        "liquidity": 500 * 10**18,
        "tick": 1480,
    }

    execution = compute_atomic_execution_accounting(
        venue="split_univ4_univ3",
        tx_hash="0x" + "cc" * 32,
        status=1,
        gas_used=gas_used,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=309_660,
        bribe_wei=bribe,
        executor_reth_before_wei=0,
        executor_reth_after_wei=0,
        executor_eth_before_wei=0,
        executor_eth_after_wei=net_profit,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - (gas_used * base_fee),
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        tokens_burned_event=burn_evt,
        tokens_burned_event_count=1,
        univ4_swap_event=univ4_evt,
        univ3_swap_event=univ3_evt,
    )
    assert execution["venue"] == "split_univ4_univ3"
    assert execution["path"] == "executeAtomicBurnUniV4UniV3Split"
    assert execution["single_burn_verified"] is True
    assert execution["univ4_swap_event_verified"] is True
    assert execution["univ3_swap_event_verified"] is True
    assert execution["dual_venue_swap_events_verified"] is True
    assert "ekubo_swap_event_verified" not in execution
    assert "ekubo_reth_swapped_wei" not in execution
    assert "tri_venue_swap_events_verified" not in execution
    assert execution["zero_wei_residual"] is True
    assert execution["eth_owed_wei"] == str(total_eth_owed)
    assert execution["reth_swapped_wei"] == str(total_reth)

    report = assemble_atomic_replay_report(
        venue="split_univ4_univ3",
        anvil_backend="local",
        hardfork="osaka",
        fork_url="https://eth.drpc.org",
        fork_block_number=26_701_700,
        fork_block_hash="0x" + "11" * 32,
        fork_block_timestamp=1_760_000_000,
        fork_base_fee_wei=base_fee,
        ekubo_core_address=EKUBO_CORE_ADDRESS,
        ekubo_code_sha256="",
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        reth_code_sha256="aa" * 32,
        univ4_pool_manager_address=UNIV4_POOL_MANAGER_ADDRESS,
        univ4_code_sha256="bb" * 32,
        univ3_pool_address=UNIV3_100_POOL_ADDRESS,
        univ3_pool_code_sha256="cc" * 32,
        weth_address=WETH_ADDRESS,
        weth_code_sha256="dd" * 32,
        executor_address=executor_addr,
        minipools=(),
        univ4_amount_specified=-univ4_eth,
        univ4_pool_id=UNIV4_ETH_RETH_POOL_ID,
        univ3_reth_out_wei=univ3_reth,
        max_univ3_weth_in_wei=2 * 10**18,
        min_reth_out_wei=1,
        bribe_wei=bribe,
        min_net_eth_wei=1,
        competitor_gas=309_660,
        execution=execution,
        retrieved_at="2026-12-26T00:00:00+00:00",
    )
    assert report["venue"] == "split_univ4_univ3"
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["comparison"]["invariants_passed"] is True
    assert report["fork_provenance"]["univ3_pool_address"] == UNIV3_100_POOL_ADDRESS.lower()
    assert report["fork_provenance"]["weth_address"] == WETH_ADDRESS.lower()
    assert "pool_config" not in report["replay_inputs"]
    assert report["replay_inputs"]["univ3_pool"] == UNIV3_100_POOL_ADDRESS.lower()
    _assert_no_floats(report)
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body))

    # Missing UniV3 swap fails closed.
    missing_v3 = compute_atomic_execution_accounting(
        venue="split_univ4_univ3",
        tx_hash="0x" + "dd" * 32,
        status=1,
        gas_used=gas_used,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=309_660,
        bribe_wei=bribe,
        executor_reth_before_wei=0,
        executor_reth_after_wei=0,
        executor_eth_before_wei=0,
        executor_eth_after_wei=net_profit,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - (gas_used * base_fee),
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        tokens_burned_event=burn_evt,
        tokens_burned_event_count=1,
        univ4_swap_event=univ4_evt,
        univ3_swap_event=None,
    )
    assert missing_v3["dual_venue_swap_events_verified"] is False
    assert missing_v3["zero_wei_residual"] is False


@pytest.mark.skipif(
    not _has_local_anvil_and_artifacts(),
    reason="requires local `anvil` binary and compiled Foundry artifacts",
)
def test_run_atomic_fork_replay_on_w3_offline_local_cancun_anvil_split_univ4_univ3_e2e() -> None:
    """Exercise 2-venue UniV4 + UniV3 single-burn split offline on Cancun Anvil (zero Ekubo)."""
    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--hardfork",
            "cancun",
            "--chain-id",
            "1",
            "--silent",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not w3.is_connected():
            time.sleep(0.05)
        assert w3.is_connected()

        deployer = Account.create()
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [deployer.address, hex(500 * 10**18)]
        )

        def _deploy(rel: str, *ctor_args: Any) -> Any:
            data = json.loads((Path("contracts/out") / rel).read_text(encoding="utf-8"))
            factory = w3.eth.contract(abi=data["abi"], bytecode=data["bytecode"]["object"])
            tx = factory.constructor(*ctor_args).build_transaction(
                {
                    "chainId": 1,
                    "nonce": w3.eth.get_transaction_count(deployer.address),
                    "gas": 8_000_000,
                    "gasPrice": w3.eth.gas_price or 1_000_000_000,
                }
            )
            signed = deployer.sign_transaction(tx)
            rcpt = w3.eth.wait_for_transaction_receipt(
                w3.eth.send_raw_transaction(signed.raw_transaction), timeout=15
            )
            assert rcpt["status"] == 1
            return w3.eth.contract(address=rcpt["contractAddress"], abi=data["abi"])

        def _send(fn_call: Any, *, value: int = 0) -> None:
            tx = fn_call.build_transaction(
                {
                    "chainId": 1,
                    "nonce": w3.eth.get_transaction_count(deployer.address),
                    "gas": 3_000_000,
                    "gasPrice": w3.eth.gas_price or 1_000_000_000,
                    "value": value,
                }
            )
            signed = deployer.sign_transaction(tx)
            rcpt = w3.eth.wait_for_transaction_receipt(
                w3.eth.send_raw_transaction(signed.raw_transaction), timeout=15
            )
            assert rcpt["status"] == 1

        mock_reth = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            1_178_000_000_000_000_000,
        )
        mock_ekubo = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            mock_reth.address,
            1_160_000_000_000_000_000,
        )
        mock_mp = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketMinipool.json",
            mock_reth.address,
        )
        v4_manager = _deploy("PoolManager.sol/PoolManager.json", deployer.address)
        v4_helper = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            mock_reth.address,
        )
        mock_weth = _deploy("OasisAtomicRethBurnExecutor.t.sol/MockWETH9.json")
        mock_v3_pool = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockUniswapV3Pool.json",
            mock_reth.address,
            mock_weth.address,
            1_160_000_000_000_000_000,
        )

        pool_key = (
            "0x0000000000000000000000000000000000000000",
            mock_reth.address,
            20_500,
            205,
            "0x0000000000000000000000000000000000000000",
        )
        _send(v4_manager.functions.initialize(pool_key, 74_538_537_141_627_642_670_272_000_000))
        _send(mock_reth.functions.mint(v4_helper.address, 200 * 10**18))
        _send(mock_reth.functions.mint(mock_v3_pool.address, 100 * 10**18))
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [v4_helper.address, hex(200 * 10**18)]
        )
        _send(
            v4_helper.functions.addLiquidity(
                pool_key,
                (-2050, 2050, 500 * 10**18, b"\x00" * 32),
            )
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_reth.address, hex(100 * 10**18)]
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_mp.address, hex(5 * 10**18)]
        )
        _send(mock_mp.functions.setRewardBalance(10**16))

        report = run_atomic_fork_replay_on_w3(
            w3,
            venue="split_univ4_univ3",
            anvil_backend="local",
            hardfork="cancun",
            fork_url=rpc_url,
            reth_address=mock_reth.address,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            univ3_pool=mock_v3_pool.address,
            weth_address=mock_weth.address,
            minipools=(mock_mp.address.lower(),),
            univ4_fee=20_500,
            univ4_tick_spacing=205,
            univ4_amount_specified=-1_000_000_000_000_000_000,
            univ4_sqrt_price_limit_x96="4295128740",
            univ3_reth_out_wei=2_000_000_000_000_000_000,
            max_univ3_weth_in_wei=3_000_000_000_000_000_000,
            fund_reth_collateral_wei=0,
            bribe_wei=100_000_000_000_000,
            competitor_gas=309_660,
        )
        assert report["schema"] == "oasis.atomic-reth-burn-fork-replay.v1"
        assert report["venue"] == "split_univ4_univ3"
        assert report["execution_eligible"] is False
        assert report["release_permitted"] is False
        assert report["real_state_only"] is True
        assert int(mock_ekubo.functions.lockCallCount().call()) == 0
        ex = report["execution"]
        assert ex["path"] == "executeAtomicBurnUniV4UniV3Split"
        assert ex["status"] == 1
        assert ex["tokens_burned_event_count"] == 1
        assert ex["single_burn_verified"] is True
        assert ex["univ4_swap_event_verified"] is True
        assert ex["univ3_swap_event_verified"] is True
        assert ex["dual_venue_swap_events_verified"] is True
        assert "ekubo_swap_event_verified" not in ex
        assert "tri_venue_swap_events_verified" not in ex
        assert ex["zero_inventory_start"] is True
        assert ex["zero_reth_residual"] is True
        assert ex["zero_wei_residual"] is True
        assert ex["positive_net_eth_profit"] is True
        assert int(ex["reth_burned_wei"]) == (
            int(ex["univ4_reth_swapped_wei"]) + int(ex["univ3_reth_swapped_wei"])
        )
        assert int(ex["eth_owed_wei"]) == (
            int(ex["univ4_eth_owed_wei"]) + int(ex["univ3_weth_owed_wei"])
        )
        assert ex["univ3_reth_swapped_wei"] == "2000000000000000000"
        assert report["comparison"]["invariants_passed"] is True
        _assert_no_floats(report)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


def test_wsteth_two_hop_cli_validation_pool_ids_and_abi_encoding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    twohop_ekubo_cfg = "0x0000000000000000000000000000000000000000000346dc5d63886680000064"
    # Verify cryptographic keccak256 mainnet pool IDs match canonical constants.
    derived_ekubo_id = derive_ekubo_pool_id(
        token1=WSTETH_ADDRESS,
        pool_config=twohop_ekubo_cfg,
    )
    assert derived_ekubo_id == EKUBO_ETH_WSTETH_POOL_ID
    assert derived_ekubo_id.startswith("0xb89fdd4f")
    assert derived_ekubo_id.endswith("441f31a1")

    derived_v4_id = derive_univ4_pool_id(
        currency0=WSTETH_ADDRESS,
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        fee=100,
        tick_spacing=1,
    )
    assert derived_v4_id == UNIV4_WSTETH_RETH_POOL_ID
    assert derived_v4_id.startswith("0xf24af07c")
    assert derived_v4_id.endswith("095b4f4d")

    # Reject out-of-order currency0 >= reth_address.
    with pytest.raises(ValueError, match="currency0 < currency1"):
        derive_univ4_pool_id(
            currency0=ROCKET_TOKEN_RETH_ADDRESS,
            reth_address=ROCKET_TOKEN_RETH_ADDRESS,
            fee=100,
            tick_spacing=1,
        )

    parser = build_arg_parser()
    args = parser.parse_args(
        [
            "--venue",
            "wsteth_two_hop",
            "--out",
            "reports/wsteth_two_hop.json",
        ]
    )
    assert args.venue == "wsteth_two_hop"
    assert args.wsteth_address.lower() == WSTETH_ADDRESS.lower()
    assert args.twohop_ekubo_pool_config == twohop_ekubo_cfg
    assert args.twohop_univ4_fee == 100
    assert args.twohop_univ4_tick_spacing == 1
    assert args.twohop_reth_out_wei == 1_000_000_000_000_000_000
    assert args.twohop_max_eth_owed_wei == 2_000_000_000_000_000_000

    # Fail-closed validation runs BEFORE checking anvil binary.
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    base_kwargs: dict[str, Any] = {
        "out_path": tmp_path / "out.json",
        "venue": "wsteth_two_hop",
        "anvil_backend": "local",
        "fork_url": "https://eth.drpc.org",
        "fork_block": 26_701_700,
        "minipools": (),
    }
    with pytest.raises(ValueError, match="wsteth_address"):
        run_atomic_fork_replay(
            **base_kwargs,
            wsteth_address="0x0000000000000000000000000000000000000000",
        )
    with pytest.raises(ValueError, match="extension"):
        run_atomic_fork_replay(
            **base_kwargs,
            twohop_ekubo_pool_config=(
                "0x0000000000000000000000000000000000000001000346dc5d63886680000064"
            ),
        )
    with pytest.raises(ValueError, match="skip_ahead"):
        run_atomic_fork_replay(**base_kwargs, skip_ahead=(1 << 31))
    with pytest.raises(ValueError, match="twohop_univ4_fee"):
        run_atomic_fork_replay(**base_kwargs, twohop_univ4_fee=1_000_001)
    with pytest.raises(ValueError, match="twohop_univ4_tick_spacing"):
        run_atomic_fork_replay(**base_kwargs, twohop_univ4_tick_spacing=0)
    with pytest.raises(ValueError, match="twohop_reth_out_wei"):
        run_atomic_fork_replay(**base_kwargs, twohop_reth_out_wei=0)
    with pytest.raises(ValueError, match="twohop_reth_out_wei"):
        run_atomic_fork_replay(**base_kwargs, twohop_reth_out_wei=(1 << 127))
    with pytest.raises(ValueError, match="twohop_max_eth_owed_wei"):
        run_atomic_fork_replay(**base_kwargs, twohop_max_eth_owed_wei=0)
    with pytest.raises(ValueError, match="univ4_sqrt_price_limit_x96"):
        run_atomic_fork_replay(**base_kwargs, univ4_sqrt_price_limit_x96="4295128739")

    # Direct-only fields are ignored for wsteth_two_hop validation.
    validated = validate_replay_params(
        venue="wsteth_two_hop",
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        fork_block=26_701_700,
        minipools=(),
        eth_swap_in_wei=0,
        univ4_amount_specified=0,
        min_reth_out_wei=1,
        bribe_wei=0,
        min_net_eth_wei=1,
        competitor_gas=455_000,
        startup_timeout_s=10,
    )
    assert validated["venue"] == "wsteth_two_hop"
    assert validated["twohop_univ4_fee"] == 100
    assert validated["twohop_univ4_tick_spacing"] == 1

    # Verify ABI encoding against compiled Foundry artifact when present.
    artifacts_dir = Path("contracts/out")
    if (
        artifacts_dir / "OasisAtomicRethBurnExecutor.sol/OasisAtomicRethBurnExecutor.json"
    ).is_file():
        abi, _bytecode = load_atomic_executor_artifact(artifacts_dir)
        w3 = Web3()
        contract = w3.eth.contract(
            address=Web3.to_checksum_address("0x5555555555555555555555555555555555555555"),
            abi=abi,
        )
        twohop_pool_key = (
            Web3.to_checksum_address(WSTETH_ADDRESS),
            Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS),
            100,
            1,
            Web3.to_checksum_address("0x0000000000000000000000000000000000000000"),
        )
        twohop_params: tuple[Any, ...] = (
            1_800_000_000,
            bytes.fromhex(twohop_ekubo_cfg[2:]),
            0x400065A8177FAE27,
            0,
            twohop_pool_key,
            1_000_000_000_000_000_000,
            4_295_128_740,
            2_000_000_000_000_000_000,
            1,
            100_000_000_000_000,
            1,
            [],
        )
        calldata = contract.functions.executeAtomicBurnWstethTwoHop(
            twohop_params
        )._encode_transaction_data()
        assert isinstance(calldata, str) and calldata.startswith("0x") and len(calldata) > 10
        ekubo_approve = contract.functions.setApprovedEkuboTwoHopPool(
            Web3.to_checksum_address(WSTETH_ADDRESS),
            bytes.fromhex(twohop_ekubo_cfg[2:]),
            True,
        )._encode_transaction_data()
        assert isinstance(ekubo_approve, str) and ekubo_approve.startswith("0x")
        v4_approve = contract.functions.setApprovedUniV4Pool(
            twohop_pool_key,
            True,
        )._encode_transaction_data()
        assert isinstance(v4_approve, str) and v4_approve.startswith("0x")


def test_wsteth_two_hop_event_extraction_conservation_accounting_and_report() -> None:
    executor_addr = "0x5555555555555555555555555555555555555555"
    topic_ekubo = "0x" + ("0" * 24) + EKUBO_CORE_ADDRESS[2:]
    topic_v4 = "0x" + ("0" * 24) + UNIV4_POOL_MANAGER_ADDRESS[2:]
    topic_exec = "0x" + ("0" * 24) + executor_addr[2:]

    eth_owed = 1_160_343_308_147_836_843
    wsteth_amt = 951_101_072_252_325_281
    reth_out = 1_000_000_000_000_000_000
    eth_redeemed = 1_178_000_000_000_000_000
    bribe = 100_000_000_000_000
    net_profit = eth_redeemed - eth_owed - bribe
    base_fee = 200_000_000
    gas_used = 250_000
    op_start = 10 * 10**18
    cb_start = 10 * 10**18

    ekubo_data = (
        bytes.fromhex(executor_addr[2:])
        + bytes.fromhex(EKUBO_ETH_WSTETH_POOL_ID[2:])
        + eth_owed.to_bytes(16, "big", signed=True)
        + (-wsteth_amt).to_bytes(16, "big", signed=True)
        + b"\x00" * 32
    )
    transfer_log = {
        "address": WSTETH_ADDRESS,
        "topics": [ERC20_TRANSFER_TOPIC0, topic_ekubo, topic_v4],
        "data": "0x" + encode(["uint256"], [wsteth_amt]).hex(),
    }
    v4_swap_log = {
        "address": UNIV4_POOL_MANAGER_ADDRESS,
        "topics": [UNIV4_SWAP_TOPIC0, UNIV4_WSTETH_RETH_POOL_ID, topic_exec],
        "data": "0x"
        + encode(
            ["int128", "int128", "uint160", "uint128", "int24", "uint24"],
            [
                -wsteth_amt,
                reth_out,
                81_251_299_587_635_446_393_474_000_000,
                5_000 * 10**18,
                504,
                100,
            ],
        ).hex(),
    }
    logs = [
        {"address": EKUBO_CORE_ADDRESS, "topics": [], "data": "0x" + ekubo_data.hex()},
        transfer_log,
        v4_swap_log,
    ]

    ekubo_evt = extract_ekubo_swap_event(
        logs,
        expected_ekubo_address=EKUBO_CORE_ADDRESS,
        expected_sender=executor_addr,
        expected_pool_id=EKUBO_ETH_WSTETH_POOL_ID,
    )
    assert ekubo_evt is not None
    assert ekubo_evt["pool_id"] == EKUBO_ETH_WSTETH_POOL_ID
    assert ekubo_evt["pool_id_matches"] is True
    assert ekubo_evt["is_known_eth_wsteth_pool"] is True
    assert ekubo_evt["delta0"] == eth_owed
    assert ekubo_evt["delta1"] == -wsteth_amt

    # Wrong expected_pool_id returns None.
    assert (
        extract_ekubo_swap_event(
            logs,
            expected_ekubo_address=EKUBO_CORE_ADDRESS,
            expected_sender=executor_addr,
            expected_pool_id=EKUBO_ETH_RETH_POOL_ID,
        )
        is None
    )

    transfer_evt = extract_erc20_transfer_event(
        logs,
        expected_token_address=WSTETH_ADDRESS,
        expected_from=EKUBO_CORE_ADDRESS,
        expected_to=UNIV4_POOL_MANAGER_ADDRESS,
    )
    assert transfer_evt == {
        "token": WSTETH_ADDRESS.lower(),
        "from": EKUBO_CORE_ADDRESS.lower(),
        "to": UNIV4_POOL_MANAGER_ADDRESS.lower(),
        "amount_wei": wsteth_amt,
    }

    # Malformed Transfer topics/data fail closed.
    bad_from_log = {
        **transfer_log,
        "topics": [
            ERC20_TRANSFER_TOPIC0,
            "0x000000000000000000000001" + EKUBO_CORE_ADDRESS[2:],
            topic_v4,
        ],
    }
    with pytest.raises(ValueError, match="from topic"):
        extract_erc20_transfer_event(
            [bad_from_log],
            expected_token_address=WSTETH_ADDRESS,
            expected_from=EKUBO_CORE_ADDRESS,
            expected_to=UNIV4_POOL_MANAGER_ADDRESS,
        )
    bad_data_log = {**transfer_log, "data": "0x" + "00" * 64}
    with pytest.raises(ValueError, match="Transfer data length"):
        extract_erc20_transfer_event(
            [bad_data_log],
            expected_token_address=WSTETH_ADDRESS,
            expected_from=EKUBO_CORE_ADDRESS,
            expected_to=UNIV4_POOL_MANAGER_ADDRESS,
        )

    univ4_evt = extract_univ4_swap_event(
        logs,
        expected_pool_manager_address=UNIV4_POOL_MANAGER_ADDRESS,
        expected_pool_id=UNIV4_WSTETH_RETH_POOL_ID,
        expected_sender=executor_addr,
    )
    assert univ4_evt is not None
    assert univ4_evt["amount0"] == -wsteth_amt
    assert univ4_evt["amount1"] == reth_out

    burn_evt = {
        "reth_amount_wei": reth_out,
        "eth_amount_wei": eth_redeemed,
        "burn_timestamp": 1_760_000_000,
    }

    execution = compute_atomic_execution_accounting(
        venue="wsteth_two_hop",
        tx_hash="0x" + "de" * 32,
        status=1,
        gas_used=gas_used,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=455_000,
        bribe_wei=bribe,
        executor_reth_before_wei=0,
        executor_reth_after_wei=0,
        executor_eth_before_wei=0,
        executor_eth_after_wei=net_profit,
        executor_wsteth_before_wei=0,
        executor_wsteth_after_wei=0,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - (gas_used * base_fee),
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        tokens_burned_event=burn_evt,
        tokens_burned_event_count=1,
        ekubo_swap_event=ekubo_evt,
        univ4_swap_event=univ4_evt,
        wsteth_transfer_event=transfer_evt,
    )
    assert execution["venue"] == "wsteth_two_hop"
    assert execution["path"] == "executeAtomicBurnWstethTwoHop"
    assert execution["wsteth_amount_unit"] == "wstETH_wei"
    assert execution["ekubo_eth_owed_wei"] == str(eth_owed)
    assert execution["eth_owed_wei"] == str(eth_owed)
    assert execution["ekubo_wsteth_out_wei"] == str(wsteth_amt)
    assert execution["wsteth_transfer_wei"] == str(wsteth_amt)
    assert execution["univ4_wsteth_in_wei"] == str(wsteth_amt)
    assert execution["univ4_reth_swapped_wei"] == str(reth_out)
    assert execution["wsteth_transfer_event_verified"] is True
    assert execution["wsteth_conservation_verified"] is True
    assert execution["single_burn_verified"] is True
    assert execution["zero_inventory_start"] is True
    assert execution["zero_reth_residual"] is True
    assert execution["zero_wsteth_residual"] is True
    assert execution["zero_wei_residual"] is True
    assert execution["positive_net_eth_profit"] is True

    report = assemble_atomic_replay_report(
        venue="wsteth_two_hop",
        anvil_backend="local",
        hardfork="osaka",
        fork_url="https://eth.drpc.org",
        fork_block_number=26_701_700,
        fork_block_hash="0x" + "22" * 32,
        fork_block_timestamp=1_760_000_000,
        fork_base_fee_wei=base_fee,
        ekubo_core_address=EKUBO_CORE_ADDRESS,
        ekubo_code_sha256="aa" * 32,
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        reth_code_sha256="bb" * 32,
        univ4_pool_manager_address=UNIV4_POOL_MANAGER_ADDRESS,
        univ4_code_sha256="cc" * 32,
        wsteth_address=WSTETH_ADDRESS,
        wsteth_code_sha256="dd" * 32,
        executor_address=executor_addr,
        minipools=(),
        pool_config_hex="0x0000000000000000000000000000000000000000000346dc5d63886680000064",
        ekubo_pool_id=EKUBO_ETH_WSTETH_POOL_ID,
        sqrt_ratio_limit=0x400065A8177FAE27,
        skip_ahead=0,
        univ4_fee=100,
        univ4_tick_spacing=1,
        univ4_pool_id=UNIV4_WSTETH_RETH_POOL_ID,
        twohop_reth_out_wei=reth_out,
        twohop_max_eth_owed_wei=2 * 10**18,
        min_reth_out_wei=1,
        bribe_wei=bribe,
        min_net_eth_wei=1,
        competitor_gas=455_000,
        execution=execution,
        retrieved_at="2026-12-26T14:00:00+00:00",
    )
    assert report["venue"] == "wsteth_two_hop"
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["fork_provenance"]["wsteth_address"] == WSTETH_ADDRESS.lower()
    assert report["replay_inputs"]["ekubo_pool_id"] == EKUBO_ETH_WSTETH_POOL_ID
    assert report["replay_inputs"]["univ4_pool_id"] == UNIV4_WSTETH_RETH_POOL_ID
    assert report["comparison"]["invariants_passed"] is True
    assert report["comparison"]["matches_or_beats_competitor"] is True
    _assert_no_floats(report)
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body))

    # 1-wei wstETH conservation mismatch fails closed.
    bad_transfer = {**transfer_evt, "amount_wei": wsteth_amt - 1}
    mismatch_exec = compute_atomic_execution_accounting(
        venue="wsteth_two_hop",
        tx_hash="0x" + "df" * 32,
        status=1,
        gas_used=gas_used,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=455_000,
        bribe_wei=bribe,
        executor_reth_before_wei=0,
        executor_reth_after_wei=0,
        executor_eth_before_wei=0,
        executor_eth_after_wei=net_profit,
        executor_wsteth_before_wei=0,
        executor_wsteth_after_wei=0,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - (gas_used * base_fee),
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        tokens_burned_event=burn_evt,
        tokens_burned_event_count=1,
        ekubo_swap_event=ekubo_evt,
        univ4_swap_event=univ4_evt,
        wsteth_transfer_event=bad_transfer,
    )
    assert mismatch_exec["wsteth_conservation_verified"] is False
    assert mismatch_exec["zero_wei_residual"] is False

    # Non-zero wstETH residual on executor fails closed.
    residual_exec = compute_atomic_execution_accounting(
        venue="wsteth_two_hop",
        tx_hash="0x" + "e0" * 32,
        status=1,
        gas_used=gas_used,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=455_000,
        bribe_wei=bribe,
        executor_reth_before_wei=0,
        executor_reth_after_wei=0,
        executor_eth_before_wei=0,
        executor_eth_after_wei=net_profit,
        executor_wsteth_before_wei=0,
        executor_wsteth_after_wei=1,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - (gas_used * base_fee),
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        tokens_burned_event=burn_evt,
        tokens_burned_event_count=1,
        ekubo_swap_event=ekubo_evt,
        univ4_swap_event=univ4_evt,
        wsteth_transfer_event=transfer_evt,
    )
    assert residual_exec["zero_wsteth_residual"] is False
    assert residual_exec["zero_wei_residual"] is False


@pytest.mark.skipif(
    not _has_local_anvil_and_artifacts(),
    reason="requires local `anvil` binary and compiled Foundry artifacts",
)
def test_run_atomic_fork_replay_on_w3_offline_local_cancun_anvil_wsteth_two_hop_e2e() -> None:
    """Exercise zero-inventory ETH->wstETH->rETH 2-hop burn offline on Cancun Anvil."""
    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            "anvil",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--hardfork",
            "cancun",
            "--chain-id",
            "1",
            "--silent",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 5}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not w3.is_connected():
            time.sleep(0.05)
        assert w3.is_connected()

        deployer = Account.create()
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [deployer.address, hex(500 * 10**18)]
        )

        def _deploy(rel: str, *ctor_args: Any) -> Any:
            data = json.loads((Path("contracts/out") / rel).read_text(encoding="utf-8"))
            factory = w3.eth.contract(abi=data["abi"], bytecode=data["bytecode"]["object"])
            tx = factory.constructor(*ctor_args).build_transaction(
                {
                    "chainId": 1,
                    "nonce": w3.eth.get_transaction_count(deployer.address),
                    "gas": 8_000_000,
                    "gasPrice": w3.eth.gas_price or 1_000_000_000,
                }
            )
            signed = deployer.sign_transaction(tx)
            rcpt = w3.eth.wait_for_transaction_receipt(
                w3.eth.send_raw_transaction(signed.raw_transaction), timeout=15
            )
            assert rcpt["status"] == 1
            return w3.eth.contract(address=rcpt["contractAddress"], abi=data["abi"])

        def _send(fn_call: Any, *, value: int = 0) -> None:
            tx = fn_call.build_transaction(
                {
                    "chainId": 1,
                    "nonce": w3.eth.get_transaction_count(deployer.address),
                    "gas": 3_000_000,
                    "gasPrice": w3.eth.gas_price or 1_000_000_000,
                    "value": value,
                }
            )
            signed = deployer.sign_transaction(tx)
            rcpt = w3.eth.wait_for_transaction_receipt(
                w3.eth.send_raw_transaction(signed.raw_transaction), timeout=15
            )
            assert rcpt["status"] == 1

        # Etch MockAtomicRocketTokenRETH and MockWstETH onto canonical Ethereum Mainnet
        # addresses so pool IDs match `0xb89fdd4f...31a1` and `0xf24af07c...4f4d` bit-for-bit!
        reth_impl = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketTokenRETH.json",
            1_178_000_000_000_000_000,
        )
        wsteth_impl = _deploy("OasisAtomicRethBurnExecutor.t.sol/MockWstETH.json")

        reth_cs = Web3.to_checksum_address(ROCKET_TOKEN_RETH_ADDRESS)
        wsteth_cs = Web3.to_checksum_address(WSTETH_ADDRESS)
        w3.provider.make_request(
            RPCEndpoint("anvil_setCode"),
            [reth_cs, "0x" + bytes(w3.eth.get_code(reth_impl.address)).hex()],
        )
        w3.provider.make_request(
            RPCEndpoint("anvil_setCode"),
            [wsteth_cs, "0x" + bytes(w3.eth.get_code(wsteth_impl.address)).hex()],
        )
        mock_reth = w3.eth.contract(address=reth_cs, abi=reth_impl.abi)
        mock_wsteth = w3.eth.contract(address=wsteth_cs, abi=wsteth_impl.abi)
        _send(mock_reth.functions.setExchangeRateWad(1_178_000_000_000_000_000))

        mock_ekubo = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockEkuboCore.json",
            reth_cs,
            1_160_000_000_000_000_000,
        )
        _send(mock_ekubo.functions.setTwoHopToken(wsteth_cs, 1_220_000_000_000_000_000))
        mock_mp = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/MockAtomicRocketMinipool.json",
            reth_cs,
        )
        v4_manager = _deploy("PoolManager.sol/PoolManager.json", deployer.address)
        v4_helper = _deploy(
            "OasisAtomicRethBurnExecutor.t.sol/TestV4LiquidityHelper.json",
            v4_manager.address,
            reth_cs,
        )

        # Initialize real canonical UniV4 wstETH/rETH pool (fee=100, tickSpacing=1, hooks=0x0).
        twohop_pool_key = (
            wsteth_cs,
            reth_cs,
            100,
            1,
            "0x0000000000000000000000000000000000000000",
        )
        _send(
            v4_manager.functions.initialize(
                twohop_pool_key,
                81_251_299_587_635_446_393_474_000_000,
            )
        )
        _send(mock_wsteth.functions.mint(v4_helper.address, 400 * 10**18))
        _send(mock_reth.functions.mint(v4_helper.address, 400 * 10**18))
        _send(mock_wsteth.functions.mint(mock_ekubo.address, 200 * 10**18))
        _send(
            v4_helper.functions.addLiquidity(
                twohop_pool_key,
                (0, 1000, 5_000 * 10**18, b"\x00" * 32),
            )
        )
        w3.provider.make_request(RPCEndpoint("anvil_setBalance"), [reth_cs, hex(100 * 10**18)])
        w3.provider.make_request(
            RPCEndpoint("anvil_setBalance"), [mock_mp.address, hex(5 * 10**18)]
        )
        _send(mock_mp.functions.setRewardBalance(10**16))

        report = run_atomic_fork_replay_on_w3(
            w3,
            venue="wsteth_two_hop",
            anvil_backend="local",
            hardfork="cancun",
            fork_url=rpc_url,
            reth_address=reth_cs,
            ekubo_core_address=mock_ekubo.address,
            univ4_pool_manager_address=v4_manager.address,
            wsteth_address=wsteth_cs,
            minipools=(mock_mp.address.lower(),),
            twohop_reth_out_wei=1_000_000_000_000_000_000,
            twohop_max_eth_owed_wei=2_000_000_000_000_000_000,
            bribe_wei=100_000_000_000_000,
            competitor_gas=455_000,
        )
        assert report["schema"] == "oasis.atomic-reth-burn-fork-replay.v1"
        assert report["venue"] == "wsteth_two_hop"
        assert report["execution_eligible"] is False
        assert report["release_permitted"] is False
        assert report["real_state_only"] is True
        ex = report["execution"]
        assert ex["path"] == "executeAtomicBurnWstethTwoHop"
        assert ex["status"] == 1
        assert ex["tokens_burned_event_count"] == 1
        assert ex["single_burn_verified"] is True
        assert ex["ekubo_swap_event_verified"] is True
        assert ex["ekubo_pool_id"] == EKUBO_ETH_WSTETH_POOL_ID
        assert ex["univ4_swap_event_verified"] is True
        assert ex["univ4_pool_id"] == UNIV4_WSTETH_RETH_POOL_ID
        assert ex["wsteth_transfer_event_verified"] is True
        assert ex["wsteth_transfer_from"] == mock_ekubo.address.lower()
        assert ex["wsteth_transfer_to"] == v4_manager.address.lower()
        assert ex["wsteth_conservation_verified"] is True
        assert ex["ekubo_wsteth_out_wei"] == ex["wsteth_transfer_wei"] == ex["univ4_wsteth_in_wei"]
        assert ex["reth_burned_wei"] == "1000000000000000000"
        assert ex["univ4_reth_swapped_wei"] == "1000000000000000000"
        assert ex["eth_owed_wei"] == ex["ekubo_eth_owed_wei"]
        assert ex["zero_inventory_start"] is True
        assert ex["zero_reth_residual"] is True
        assert ex["zero_wsteth_residual"] is True
        assert ex["zero_wei_residual"] is True
        assert ex["positive_net_eth_profit"] is True
        assert report["comparison"]["invariants_passed"] is True
        _assert_no_floats(report)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)
