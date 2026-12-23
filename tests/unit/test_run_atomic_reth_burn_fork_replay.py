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

from oasis_agent.models.common import canonical_json, sha256_hex
from scripts.run_atomic_reth_burn_fork_replay import (
    EKUBO_CORE_ADDRESS,
    EKUBO_ETH_RETH_POOL_ID,
    ROCKET_TOKEN_RETH_ADDRESS,
    TOKENS_BURNED_TOPIC0,
    UNIV4_POOL_MANAGER_ADDRESS,
    assemble_atomic_replay_report,
    build_anvil_command,
    build_arg_parser,
    compute_atomic_execution_accounting,
    extract_ekubo_swap_event,
    extract_tokens_burned_event,
    filter_optimal_access_list,
    load_atomic_executor_artifact,
    parse_minipools_arg,
    parse_pool_config,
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
    assert args.bribe_wei == 100_000_000_000_000
    assert args.competitor_gas == 309_660
    assert args.out == Path("reports/atomic_fork_replay.json")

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
    # Valid parameters then reach binary resolution and raise RuntimeError cleanly.
    with pytest.raises(RuntimeError, match="anvil"):
        run_atomic_fork_replay(
            out_path=tmp_path / "out.json",
            anvil_backend="local",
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
                    {"type": "function", "name": "locked_6416899205", "inputs": []},
                    {"type": "function", "name": "unlockCallback", "inputs": []},
                ],
                "bytecode": {"object": "0x6000"},
            }
        ),
        encoding="utf-8",
    )
    abi, bytecode = load_atomic_executor_artifact(tmp_path)
    assert len(abi) == 4
    assert bytecode == "0x6000"

    with pytest.raises(FileNotFoundError, match="forge build"):
        load_atomic_executor_artifact(tmp_path / "missing")

    # Stale artifact missing `unlockCallback` raises ValueError.
    artifact.write_text(
        json.dumps(
            {
                "abi": [{"type": "function", "name": "executeAtomicBurnEkubo", "inputs": []}],
                "bytecode": {"object": "0x6000"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unlockCallback"):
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
        w3.provider.make_request("anvil_setBalance", [deployer.address, hex(100 * 10**18)])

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

        w3.provider.make_request("anvil_setBalance", [mock_reth.address, hex(50 * 10**18)])
        w3.provider.make_request("anvil_setBalance", [mock_mp.address, hex(5 * 10**18)])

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
        assert int(report["execution"]["eth_profit_wei"]) > 0
        assert report["comparison"]["invariants_passed"] is True
        _assert_no_floats(report)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)
