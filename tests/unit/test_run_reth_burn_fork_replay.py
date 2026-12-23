"""Offline unit and loopback Cancun Anvil tests for scripts/run_reth_burn_fork_replay.py."""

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
from scripts.run_reth_burn_fork_replay import (
    COMPETITOR_RETH_HOLDER_ADDRESS,
    DEFAULT_RETH_DONOR_CANDIDATES,
    ROCKET_TOKEN_RETH_ADDRESS,
    TOKENS_BURNED_TOPIC0,
    assemble_replay_report,
    build_anvil_command,
    build_arg_parser,
    compute_path_accounting,
    extract_tokens_burned_event,
    filter_optimal_access_list,
    load_executor_artifact,
    parse_minipools_arg,
    resolve_anvil_backend,
    run_fork_replay_on_w3,
    validate_fork_url,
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
        root / "OasisInventoryBurnExecutor.sol/OasisInventoryBurnExecutor.json",
        root / "OasisInventoryBurnExecutor.t.sol/MockRocketTokenRETH.json",
        root / "OasisInventoryBurnExecutor.t.sol/MockRocketMinipool.json",
    )
    if not all(path.is_file() for path in required):
        return False
    try:
        load_executor_artifact(root)
    except FileNotFoundError, ValueError:
        return False
    return True


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_cli_parser_defaults_and_overrides() -> None:
    parser = build_arg_parser()
    args = parser.parse_args(["--out", "reports/fork_replay.json"])
    assert args.anvil_backend == "local"
    assert args.docker_image == "ghcr.io/foundry-rs/foundry:latest"
    assert args.fork_url == "https://eth.drpc.org"
    assert args.fork_block == 26_676_034
    assert args.minipools == "0x3c1441be074932d187f6691bc196232d11b1f764"
    assert args.reth_burn_wei == 6_026_358_438_978_224
    assert args.bribe_wei == 91_675_000_000_000
    assert args.competitor_gas == 193_686
    assert args.out == Path("reports/fork_replay.json")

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
            "--reth-burn-wei",
            "10000000000000000",
            "--bribe-wei",
            "50000000000000",
            "--competitor-gas",
            "234128",
            "--out",
            "/tmp/replay.json",
        ]
    )
    assert explicit.anvil_backend == "docker"
    assert explicit.docker_image == "custom/foundry:cancun"
    assert explicit.fork_url == "https://ethereum-rpc.publicnode.com"
    assert explicit.fork_block == 26_676_100
    assert explicit.minipools == ""
    assert explicit.reth_burn_wei == 10_000_000_000_000_000
    assert explicit.bribe_wei == 50_000_000_000_000
    assert explicit.competitor_gas == 234_128

    with pytest.raises(SystemExit):
        parser.parse_args(["--out", "reports/x.json", "--anvil-backend", "podman"])

    with pytest.raises(SystemExit):
        parser.parse_args([])


def test_validate_fork_url_enforces_safe_schemes_and_no_credentials() -> None:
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


def test_parse_minipools_arg_0d_1d_2d_and_rejections() -> None:
    assert parse_minipools_arg("") == ()
    assert parse_minipools_arg("   ") == ()
    mp1 = "0x3c1441Be074932D187f6691bC196232d11b1F764"
    mp2 = "0x1111111111111111111111111111111111111111"
    assert parse_minipools_arg(mp1) == (mp1.lower(),)
    assert parse_minipools_arg(f" {mp1} , {mp2} ") == (mp1.lower(), mp2.lower())

    with pytest.raises(ValueError, match="empty address entry"):
        parse_minipools_arg(f"{mp1},,")
    with pytest.raises(ValueError, match="zero address"):
        parse_minipools_arg("0x0000000000000000000000000000000000000000")
    with pytest.raises(ValueError, match="exceeds maximum 8"):
        parse_minipools_arg(",".join([mp2] * 9))


def test_resolve_anvil_backend_and_build_command_loopback_bound() -> None:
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
        fork_block=26_676_034,
    )
    assert local_name is None
    assert local_cmd[0] == "anvil"
    assert "--host" in local_cmd and local_cmd[local_cmd.index("--host") + 1] == "127.0.0.1"
    assert "--hardfork" in local_cmd and local_cmd[local_cmd.index("--hardfork") + 1] == "cancun"
    assert "--chain-id" in local_cmd and local_cmd[local_cmd.index("--chain-id") + 1] == "1"
    assert (
        "--fork-block-number" in local_cmd
        and local_cmd[local_cmd.index("--fork-block-number") + 1] == "26676034"
    )

    docker_cmd, docker_name = build_anvil_command(
        backend="docker",
        port=18546,
        fork_url="https://eth.drpc.org",
        fork_block=26_676_034,
        docker_image="ghcr.io/foundry-rs/foundry:latest",
        container_name="test-fork-box",
    )
    assert docker_name == "test-fork-box"
    assert docker_cmd[:4] == ["docker", "run", "--rm", "--name"]
    assert "127.0.0.1:18546:18546" in docker_cmd
    assert "--entrypoint" in docker_cmd and docker_cmd[docker_cmd.index("--entrypoint") + 1] == (
        "anvil"
    )
    assert "--hardfork" in docker_cmd and docker_cmd[docker_cmd.index("--hardfork") + 1] == "cancun"
    assert "--fork-url" in docker_cmd and docker_cmd[docker_cmd.index("--fork-url") + 1] == (
        "https://eth.drpc.org"
    )


def test_load_executor_artifact_valid_missing_and_stale(tmp_path: Path) -> None:
    rel = "OasisInventoryBurnExecutor.sol/OasisInventoryBurnExecutor.json"
    artifact = tmp_path / rel
    artifact.parent.mkdir(parents=True)
    artifact.write_text(
        json.dumps(
            {
                "abi": [
                    {"type": "function", "name": "executeInventoryBurn", "inputs": []},
                    {"type": "function", "name": "executeInventoryBurnExact", "inputs": []},
                ],
                "bytecode": {"object": "0x6000"},
            }
        ),
        encoding="utf-8",
    )
    abi, bytecode = load_executor_artifact(tmp_path)
    assert len(abi) == 2
    assert bytecode == "0x6000"

    with pytest.raises(FileNotFoundError, match="forge build"):
        load_executor_artifact(tmp_path / "missing")

    # Missing executeInventoryBurnExact triggers explicit stale-artifact error.
    artifact.write_text(
        json.dumps(
            {
                "abi": [{"type": "function", "name": "executeInventoryBurn", "inputs": []}],
                "bytecode": {"object": "0x6000"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="executeInventoryBurnExact"):
        load_executor_artifact(tmp_path)


def test_extract_tokens_burned_event_decodes_and_filters() -> None:
    executor_addr = "0x2222222222222222222222222222222222222222"
    other_addr = "0x3333333333333333333333333333333333333333"
    topic_burner = "0x" + ("0" * 24) + executor_addr[2:]
    topic_other = "0x" + ("0" * 24) + other_addr[2:]
    data = (
        "0x"
        + encode(
            ["uint256", "uint256", "uint256"],
            [6_026_358_438_978_224, 6_845_000_000_000_000, 1_760_000_000],
        ).hex()
    )
    logs = [
        {
            "address": ROCKET_TOKEN_RETH_ADDRESS,
            "topics": [TOKENS_BURNED_TOPIC0, topic_other],
            "data": data,
        },
        {
            "address": ROCKET_TOKEN_RETH_ADDRESS,
            "topics": [TOKENS_BURNED_TOPIC0, topic_burner],
            "data": data,
        },
    ]
    evt = extract_tokens_burned_event(
        logs,
        expected_reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        expected_burner=executor_addr,
    )
    assert evt == {
        "reth_amount_wei": 6_026_358_438_978_224,
        "eth_amount_wei": 6_845_000_000_000_000,
        "burn_timestamp": 1_760_000_000,
    }
    assert (
        extract_tokens_burned_event(
            logs[:1],
            expected_reth_address=ROCKET_TOKEN_RETH_ADDRESS,
            expected_burner=executor_addr,
        )
        is None
    )


def test_filter_optimal_access_list_strips_warm_accounts_below_breakeven() -> None:
    sender = "0x1111111111111111111111111111111111111111"
    target = "0x2222222222222222222222222222222222222222"
    coinbase = "0x3333333333333333333333333333333333333333"
    cold_mp = "0x3c1441be074932d187f6691bc196232d11b1f764"
    key0 = "0x" + "00" * 32

    raw = [
        {"address": sender, "storageKeys": []},
        {"address": target, "storageKeys": [key0] * 3},
        {"address": coinbase, "storageKeys": []},
        {"address": cold_mp, "storageKeys": [key0] * 2},
    ]
    filtered = filter_optimal_access_list(raw, warm_addresses={sender, target, coinbase})
    assert len(filtered) == 1
    assert filtered[0]["address"].lower() == cold_mp
    assert len(filtered[0]["storageKeys"]) == 2

    # Warm target with > 24 keys breaks even and is preserved.
    heavy_raw = [{"address": target, "storageKeys": [key0] * 25}]
    heavy_filtered = filter_optimal_access_list(heavy_raw, warm_addresses={target})
    assert len(heavy_filtered) == 1
    assert len(DEFAULT_RETH_DONOR_CANDIDATES) >= 2
    assert DEFAULT_RETH_DONOR_CANDIDATES[0] == COMPETITOR_RETH_HOLDER_ADDRESS


def test_accounting_and_assemble_replay_report_deterministic_hash() -> None:
    reth_burn = 6_026_358_438_978_224
    eth_out = 6_845_000_000_000_000
    bribe = 91_675_000_000_000
    base_fee = 200_000_000
    reth_start = 1_077_280_000_000_000_000
    eth_start = 652_420_000_000_000_000
    op_start = 10 * 10**18
    cb_start = 10 * 10**18
    evt = {"reth_amount_wei": reth_burn, "eth_amount_wei": eth_out, "burn_timestamp": 1_760_000_000}

    path_a = compute_path_accounting(
        path_name="executeInventoryBurn",
        tx_hash="0x" + "aa" * 32,
        gas_used=238_500,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=193_686,
        expected_reth_burn_wei=reth_burn,
        bribe_wei=bribe,
        min_dust_sentinel_wei=1,
        executor_reth_before_wei=reth_start,
        executor_reth_after_wei=reth_start - reth_burn,
        executor_eth_before_wei=eth_start,
        executor_eth_after_wei=eth_start + eth_out - bribe,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - 238_500 * base_fee,
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        last_nonce_before=0,
        last_nonce_after=1,
        tokens_burned_event=evt,
    )
    path_b = compute_path_accounting(
        path_name="executeInventoryBurnExact",
        tx_hash="0x" + "bb" * 32,
        gas_used=191_200,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=193_686,
        expected_reth_burn_wei=reth_burn,
        bribe_wei=bribe,
        min_dust_sentinel_wei=1,
        executor_reth_before_wei=reth_start,
        executor_reth_after_wei=reth_start - reth_burn,
        executor_eth_before_wei=eth_start,
        executor_eth_after_wei=eth_start + eth_out - bribe,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - 191_200 * base_fee,
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        last_nonce_before=0,
        last_nonce_after=0,
        tokens_burned_event=evt,
    )
    assert path_a["zero_wei_residual"] is True
    assert path_b["zero_wei_residual"] is True
    assert path_b["delta_vs_competitor_gas"] == 191_200 - 193_686

    # Verify non-zero residual & sentinel failure detection.
    bad_path = compute_path_accounting(
        path_name="executeInventoryBurnExact",
        tx_hash="0x" + "cc" * 32,
        gas_used=191_200,
        effective_gas_price_wei=base_fee,
        block_base_fee_wei=base_fee,
        competitor_gas=193_686,
        expected_reth_burn_wei=reth_burn,
        bribe_wei=bribe,
        min_dust_sentinel_wei=1,
        executor_reth_before_wei=reth_burn,
        executor_reth_after_wei=0,
        executor_eth_before_wei=eth_start,
        executor_eth_after_wei=eth_start + eth_out - bribe,
        operator_eth_before_wei=op_start,
        operator_eth_after_wei=op_start - 191_200 * base_fee - 1,
        coinbase_eth_before_wei=cb_start,
        coinbase_eth_after_wei=cb_start + bribe,
        last_nonce_before=0,
        last_nonce_after=0,
        tokens_burned_event=evt,
    )
    assert bad_path["zero_wei_residual"] is False
    assert bad_path["native_residual_wei"] == "1"
    assert bad_path["sentinel_preserved"] is False

    report = assemble_replay_report(
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        fork_block_number=26_676_034,
        fork_block_hash="0x" + "12" * 32,
        fork_block_timestamp=1_760_000_000,
        fork_base_fee_wei=base_fee,
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        reth_code_sha256="ab" * 32,
        reth_donor=COMPETITOR_RETH_HOLDER_ADDRESS,
        executor_address="0x4444444444444444444444444444444444444444",
        minipools=("0x3c1441be074932d187f6691bc196232d11b1f764",),
        reth_burn_wei=reth_burn,
        bribe_wei=bribe,
        competitor_gas=193_686,
        executor_reth_funding_wei=reth_start,
        executor_eth_funding_wei=eth_start,
        path_a=path_a,
        path_b=path_b,
        retrieved_at="2026-12-23T07:00:00+00:00",
    )
    assert report["schema"] == "oasis.reth-burn-fork-replay.v1"
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["path_b_exact"]["savings_vs_guarded_gas"] == 47_300
    assert report["comparison"]["exact_matches_or_beats_competitor"] is True
    assert report["comparison"]["invariants_passed"] is True
    _assert_no_floats(report)
    body_without_hash = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body_without_hash))


@pytest.mark.skipif(
    not _has_local_anvil_and_artifacts(),
    reason="requires local `anvil` binary and compiled Foundry artifacts",
)
def test_run_fork_replay_on_w3_offline_local_cancun_anvil_e2e() -> None:
    """Exercise full deploy + impersonation + evm_snapshot/revert + Path A/B offline on Anvil."""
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
        donor = Account.create()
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
            "OasisInventoryBurnExecutor.t.sol/MockRocketTokenRETH.json",
            1_135_000_000_000_000_000,
        )
        mock_mp = _deploy_mock(
            "OasisInventoryBurnExecutor.t.sol/MockRocketMinipool.json",
            mock_reth.address,
        )
        w3.provider.make_request("anvil_setBalance", [mock_reth.address, hex(50 * 10**18)])
        w3.provider.make_request("anvil_setBalance", [mock_mp.address, hex(5 * 10**18)])

        # Mint donor rETH and reward balance on mock minipool.
        for fn_call in (
            mock_reth.functions.mint(donor.address, 2 * 10**18),
            mock_mp.functions.setRewardBalance(10**17),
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

        report = run_fork_replay_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            reth_address=mock_reth.address,
            reth_donor=donor.address,
            minipools=(mock_mp.address.lower(),),
            reth_burn_wei=6_026_358_438_978_224,
            bribe_wei=91_675_000_000_000,
            competitor_gas=193_686,
            executor_reth_funding_wei=1_077_280_000_000_000_000,
            executor_eth_funding_wei=652_420_000_000_000_000,
        )
        assert report["schema"] == "oasis.reth-burn-fork-replay.v1"
        assert report["execution_eligible"] is False
        assert report["release_permitted"] is False
        assert report["path_a_guarded"]["zero_wei_residual"] is True
        assert report["path_b_exact"]["zero_wei_residual"] is True
        assert report["path_a_guarded"]["sentinel_preserved"] is True
        assert report["path_b_exact"]["sentinel_preserved"] is True
        assert report["path_a_guarded"]["last_nonce_after"] == 1
        assert report["path_b_exact"]["last_nonce_after"] == 0
        assert (
            report["path_a_guarded"]["eth_received_wei"]
            == report["path_b_exact"]["eth_received_wei"]
        )
        assert report["path_b_exact"]["savings_vs_guarded_gas"] > 8_000
        assert report["comparison"]["invariants_passed"] is True
        _assert_no_floats(report)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)
