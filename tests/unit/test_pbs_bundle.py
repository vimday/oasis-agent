"""Offline unit and loopback Cancun Anvil tests for PBS bundle simulation & fork drill."""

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

from oasis_agent.fastpath.pbs_bundle import (
    ALLOWED_SIMULATION_METHODS,
    DEFAULT_PBS_BUILDER_CATALOG,
    DEFAULT_PBS_BUILDERS_BY_NAME,
    FORBIDDEN_SUBMISSION_METHODS,
    BuilderProbeResult,
    BundleSimulationResult,
    PbsBuilderEndpoint,
    PbsBundleEnvelope,
    PbsBundlePolicy,
    build_eth_call_bundle_payload,
    build_mev_sim_bundle_payload,
    parse_bundle_simulation_result,
    parse_strict_json,
    probe_builder_endpoints,
    reconcile_bundle_simulation,
    summarize_simulation_payload_redacted,
    validate_builder_rpc_url,
    validate_pbs_bundle_envelope,
)
from oasis_agent.models.common import canonical_json, sha256_hex
from oasis_agent.rpc.budget import BudgetPolicy, RpcBudget
from scripts.run_pbs_bundle_fork_drill import (
    COMPETITOR_RETH_HOLDER_ADDRESS,
    DEFAULT_RETH_DONOR_CANDIDATES,
    ROCKET_TOKEN_RETH_ADDRESS,
    TOKENS_BURNED_TOPIC0,
    assemble_drill_report,
    build_anvil_command,
    build_arg_parser,
    extract_tokens_burned_event,
    filter_optimal_access_list,
    load_executor_artifact,
    parse_minipools_arg,
    predict_next_base_fee_wei,
    resolve_anvil_backend,
    run_pbs_bundle_drill_on_w3,
    run_pbs_bundle_fork_drill,
    validate_fork_url,
)

# Deterministic synthetic low-entropy test fixtures (zero real keys or signed txs).
_SYNTHETIC_TX_1 = "0x02f8" + ("11" * 40)
_SYNTHETIC_TX_2 = "0x02f8" + ("22" * 40)
_SYNTHETIC_HASH_1 = "0x" + ("aa" * 32)
_SYNTHETIC_HASH_2 = "0x" + ("bb" * 32)


def _assert_no_floats(value: Any, path: str = "$") -> None:
    assert not isinstance(value, float), f"unexpected float at {path}: {value!r}"
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _sample_envelope(**overrides: Any) -> PbsBundleEnvelope:
    defaults: dict[str, Any] = {
        "chain_id": 1,
        "target_block": 26_676_035,
        "state_block_number": 26_676_034,
        "min_timestamp": 1_760_000_000,
        "max_timestamp": 1_760_000_024,
        "raw_txs": (_SYNTHETIC_TX_1,),
        "reverting_tx_hashes": (),
        "expected_bribe_wei": 91_675_000_000_000,
        "expected_gross_wei": 6_845_000_000_000_000,
        "max_fee_per_gas_wei": 225_000_000,
        "max_priority_fee_per_gas_wei": 0,
        "gas_limit": 1_000_000,
        "builder_targets": ("titan", "beaverbuild", "flashbots"),
        "shadow_only": True,
        "execution_eligible": False,
        "release_permitted": False,
    }
    defaults.update(overrides)
    return PbsBundleEnvelope(**defaults)


def _has_local_anvil_and_artifacts(artifacts_dir: Path = Path("contracts/out")) -> bool:
    if shutil.which("anvil") is None:
        return False
    required = (
        artifacts_dir / "OasisInventoryBurnExecutor.sol/OasisInventoryBurnExecutor.json",
        artifacts_dir / "OasisInventoryBurnExecutor.t.sol/MockRocketTokenRETH.json",
        artifacts_dir / "OasisInventoryBurnExecutor.t.sol/MockRocketMinipool.json",
    )
    if not all(path.is_file() for path in required):
        return False
    try:
        load_executor_artifact(artifacts_dir)
    except FileNotFoundError, ValueError:
        return False
    return True


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_parse_strict_json_rejects_floats_constants_and_duplicate_keys() -> None:
    parsed = parse_strict_json('{"a": 1, "b": "0x12", "c": [true, false, null]}')
    assert parsed == {"a": 1, "b": "0x12", "c": [True, False, None]}
    assert parse_strict_json(b'{"wei": 91675000000000}') == {"wei": 91_675_000_000_000}

    with pytest.raises(ValueError, match="float"):
        parse_strict_json('{"wei": 1.5}')
    with pytest.raises(ValueError, match="float"):
        parse_strict_json('{"wei": 1e5}')
    with pytest.raises(ValueError, match="non-finite"):
        parse_strict_json('{"wei": NaN}')
    with pytest.raises(ValueError, match="non-finite"):
        parse_strict_json('{"wei": Infinity}')
    with pytest.raises(ValueError, match="duplicate key"):
        parse_strict_json('{"a": 1, "a": 2}')
    with pytest.raises(ValueError, match="duplicate key"):
        parse_strict_json('{"nested": {"k": 1, "k": 2}}')
    with pytest.raises(ValueError, match="bounded limit"):
        parse_strict_json('{"a": 1}', max_bytes=4)
    with pytest.raises(TypeError, match="str or bytes"):
        parse_strict_json(123)  # type: ignore[arg-type]


def test_builder_catalog_and_endpoint_validation() -> None:
    assert tuple(ep.name for ep in DEFAULT_PBS_BUILDER_CATALOG) == (
        "titan",
        "beaverbuild",
        "flashbots",
    )
    assert DEFAULT_PBS_BUILDERS_BY_NAME["titan"].rpc_url == "https://rpc.titanbuilder.xyz"
    assert DEFAULT_PBS_BUILDERS_BY_NAME["beaverbuild"].rpc_url == "https://rpc.beaverbuild.org"
    assert DEFAULT_PBS_BUILDERS_BY_NAME["flashbots"].rpc_url == "https://relay.flashbots.net"
    assert DEFAULT_PBS_BUILDERS_BY_NAME["titan"].protocol == "eth_callBundle"
    assert DEFAULT_PBS_BUILDERS_BY_NAME["flashbots"].protocol == "mev_simBundle"
    assert frozenset({"eth_callBundle", "mev_simBundle"}) == ALLOWED_SIMULATION_METHODS
    assert "eth_sendBundle" in FORBIDDEN_SUBMISSION_METHODS
    assert "mev_sendBundle" in FORBIDDEN_SUBMISSION_METHODS

    assert validate_builder_rpc_url("https://rpc.titanbuilder.xyz") == (
        "https://rpc.titanbuilder.xyz"
    )
    for bad_url in (
        "",
        "http://rpc.titanbuilder.xyz",
        "ws://rpc.titanbuilder.xyz",
        "https://user" + "@" + "rpc.titanbuilder.xyz",
        "https://rpc.titanbuilder.xyz?api_key=abc",
        "https://rpc.titanbuilder.xyz#frag",
        "https://rpc.titanbuilder.xyz ",
        "https://",
    ):
        with pytest.raises(ValueError):
            validate_builder_rpc_url(bad_url)

    with pytest.raises(ValueError, match="protocol"):
        PbsBuilderEndpoint(
            name="titan",
            rpc_url="https://rpc.titanbuilder.xyz",
            protocol="eth_sendBundle",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="protocol"):
        PbsBuilderEndpoint(
            name="flashbots",
            rpc_url="https://relay.flashbots.net",
            protocol="mev_sendBundle",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="name"):
        PbsBuilderEndpoint(
            name="BAD NAME!",
            rpc_url="https://rpc.titanbuilder.xyz",
            protocol="eth_callBundle",
        )


def test_pbs_bundle_policy_defaults_and_fail_closed_guards() -> None:
    policy = PbsBundlePolicy()
    assert policy.max_bribe_wei == 50_000_000_000_000_000
    assert policy.max_bribe_share_of_gross_bps == 9_500
    assert policy.max_priority_fee_wei == 0
    assert policy.max_base_fee_multiplier_bps == 12_500
    assert policy.max_slot_window_s == 24
    assert policy.allow_reverting_txs is False

    with pytest.raises(ValueError, match="allow_reverting_txs"):
        PbsBundlePolicy(allow_reverting_txs=True)
    with pytest.raises(TypeError, match="strict bool"):
        PbsBundlePolicy(allow_reverting_txs=0)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="strict int"):
        PbsBundlePolicy(max_bribe_wei=True)
    with pytest.raises(TypeError, match="strict int"):
        PbsBundlePolicy(max_base_fee_multiplier_bps=12_500.0)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="strict int"):
        PbsBundlePolicy(max_priority_fee_wei="0")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="10000"):
        PbsBundlePolicy(max_bribe_share_of_gross_bps=10_001)
    with pytest.raises(ValueError, match=">= 10000"):
        PbsBundlePolicy(max_base_fee_multiplier_bps=9_999)
    with pytest.raises(ValueError, match="positive"):
        PbsBundlePolicy(max_slot_window_s=0)


def test_pbs_bundle_envelope_strict_types_and_authority_invariants() -> None:
    env = _sample_envelope(raw_txs=(_SYNTHETIC_TX_1.upper().replace("0X", "0x"),))
    assert env.raw_txs == (_SYNTHETIC_TX_1,)
    assert env.shadow_only is True
    assert env.execution_eligible is False
    assert env.release_permitted is False

    with pytest.raises(ValueError, match="chain_id"):
        _sample_envelope(chain_id=8453)
    with pytest.raises(ValueError, match="shadow_only"):
        _sample_envelope(shadow_only=False)
    with pytest.raises(ValueError, match="execution_eligible"):
        _sample_envelope(execution_eligible=True)
    with pytest.raises(ValueError, match="release_permitted"):
        _sample_envelope(release_permitted=True)
    with pytest.raises(ValueError, match="reverting_tx_hashes"):
        _sample_envelope(reverting_tx_hashes=(_SYNTHETIC_HASH_1,))

    for bad_txs in (
        (),
        ("0x",),
        ("0x123",),  # odd hex
        ("1234",),  # missing 0x
        ("0x12_34",),  # underscore rejected
        [_SYNTHETIC_TX_1],  # list instead of tuple
    ):
        with pytest.raises(ValueError):
            _sample_envelope(raw_txs=bad_txs)

    # Reject string concatenation / float / bool coercion on fee fields (e.g. "gasPrice" + "1").
    with pytest.raises(TypeError, match="strict int"):
        _sample_envelope(max_fee_per_gas_wei="1000000000" + "1")
    with pytest.raises(TypeError, match="strict int"):
        _sample_envelope(expected_bribe_wei=True)
    with pytest.raises(TypeError, match="strict int"):
        _sample_envelope(gas_limit=1_000_000.0)
    with pytest.raises(ValueError, match="duplicates"):
        _sample_envelope(builder_targets=("titan", "titan"))


def test_validate_pbs_bundle_envelope_guards_and_10x_bid_explosion() -> None:
    policy = PbsBundlePolicy()
    next_base_fee = 200_000_000  # 0.2 Gwei
    # Exact 1.25x ceiling = 250_000_000 wei
    at_ceiling = _sample_envelope(max_fee_per_gas_wei=250_000_000)
    ok_verdict = validate_pbs_bundle_envelope(at_ceiling, next_base_fee, policy)
    assert ok_verdict.admitted is True
    assert ok_verdict.rejection_reasons == ()
    assert ok_verdict.max_allowed_fee_per_gas_wei == 250_000_000
    assert ok_verdict.execution_eligible is False
    assert ok_verdict.release_permitted is False

    # 1 wei above 1.25x ceiling must fail.
    over_by_1 = _sample_envelope(max_fee_per_gas_wei=250_000_001)
    v_over_1 = validate_pbs_bundle_envelope(over_by_1, next_base_fee, policy)
    assert v_over_1.admitted is False
    assert v_over_1.rejection_reasons == ("fee_cap_exceeds_multiplier",)

    # Negative Control A: 10x accidental bid explosion.
    exploded = _sample_envelope(max_fee_per_gas_wei=10 * next_base_fee)
    v_exploded = validate_pbs_bundle_envelope(exploded, next_base_fee, policy)
    assert v_exploded.admitted is False
    assert "fee_cap_exceeds_multiplier" in v_exploded.rejection_reasons

    # Fee cap below next baseFee.
    under_base = _sample_envelope(max_fee_per_gas_wei=next_base_fee - 1)
    v_under = validate_pbs_bundle_envelope(under_base, next_base_fee, policy)
    assert v_under.admitted is False
    assert "fee_cap_below_next_base_fee" in v_under.rejection_reasons

    # Zero-PGA guard: 1 wei priority fee rejected when max_priority_fee_wei == 0.
    nonzero_tip = _sample_envelope(max_priority_fee_per_gas_wei=1)
    v_tip = validate_pbs_bundle_envelope(nonzero_tip, next_base_fee, policy)
    assert v_tip.admitted is False
    assert "priority_fee_exceeds_cap" in v_tip.rejection_reasons

    # Bribe cap & exact integer cross-multiplied share cap (9,500 bps).
    bribe_over_cap = _sample_envelope(
        expected_bribe_wei=50_000_000_000_000_001,
        expected_gross_wei=100_000_000_000_000_000,
    )
    v_bribe_cap = validate_pbs_bundle_envelope(bribe_over_cap, next_base_fee, policy)
    assert v_bribe_cap.admitted is False
    assert "bribe_exceeds_cap" in v_bribe_cap.rejection_reasons

    bribe_share_exact = _sample_envelope(expected_gross_wei=10_000, expected_bribe_wei=9_500)
    assert validate_pbs_bundle_envelope(bribe_share_exact, next_base_fee, policy).admitted is True

    bribe_share_over = _sample_envelope(expected_gross_wei=10_000, expected_bribe_wei=9_501)
    v_share = validate_pbs_bundle_envelope(bribe_share_over, next_base_fee, policy)
    assert v_share.admitted is False
    assert "bribe_share_exceeds_cap" in v_share.rejection_reasons

    # Target block != state_block + 1 and slot window > 24s.
    bad_block = _sample_envelope(target_block=26_676_036, state_block_number=26_676_034)
    v_block = validate_pbs_bundle_envelope(bad_block, next_base_fee, policy)
    assert "target_block_not_next" in v_block.rejection_reasons

    bad_window = _sample_envelope(min_timestamp=1_760_000_000, max_timestamp=1_760_000_025)
    v_win = validate_pbs_bundle_envelope(bad_window, next_base_fee, policy)
    assert "slot_window_exceeds_cap" in v_win.rejection_reasons

    inverted_window = _sample_envelope(min_timestamp=1_760_000_025, max_timestamp=1_760_000_000)
    v_inv = validate_pbs_bundle_envelope(inverted_window, next_base_fee, policy)
    assert "invalid_timestamp_window" in v_inv.rejection_reasons

    unknown_builder = _sample_envelope(builder_targets=("unregistered_builder",))
    v_builder = validate_pbs_bundle_envelope(unknown_builder, next_base_fee, policy)
    assert "unknown_builder_target" in v_builder.rejection_reasons

    # Non-int / bool / string next_base_fee_wei fails closed immediately.
    with pytest.raises(TypeError, match="strict int"):
        validate_pbs_bundle_envelope(at_ceiling, "200000000", policy)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="strict int"):
        validate_pbs_bundle_envelope(at_ceiling, True, policy)
    with pytest.raises(ValueError, match="non-negative"):
        validate_pbs_bundle_envelope(at_ceiling, -1, policy)
    v_zero_base = validate_pbs_bundle_envelope(at_ceiling, 0, policy)
    assert "non_positive_next_base_fee" in v_zero_base.rejection_reasons


def test_validate_pbs_bundle_envelope_defense_in_depth_against_forged_envelope() -> None:
    """Even if __post_init__ is bypassed via object.__new__, validator rejects every breach."""
    policy = PbsBundlePolicy()
    forged = object.__new__(PbsBundleEnvelope)
    for attr, val in (
        ("chain_id", 8453),
        ("target_block", 26_676_035),
        ("state_block_number", 26_676_034),
        ("min_timestamp", 1_760_000_000),
        ("max_timestamp", 1_760_000_012),
        ("raw_txs", (_SYNTHETIC_TX_1,)),
        ("reverting_tx_hashes", (_SYNTHETIC_HASH_1,)),
        ("expected_bribe_wei", 91_675_000_000_000),
        ("expected_gross_wei", 6_845_000_000_000_000),
        ("max_fee_per_gas_wei", 225_000_000),
        ("max_priority_fee_per_gas_wei", 0),
        ("gas_limit", 1_000_000),
        ("builder_targets", ("titan",)),
        ("shadow_only", False),
        ("execution_eligible", True),
        ("release_permitted", True),
    ):
        object.__setattr__(forged, attr, val)

    verdict = validate_pbs_bundle_envelope(forged, 200_000_000, policy)
    assert verdict.admitted is False
    assert {
        "invalid_chain_id",
        "shadow_only_required",
        "execution_eligible_must_be_false",
        "release_permitted_must_be_false",
        "reverting_txs_forbidden",
    }.issubset(set(verdict.rejection_reasons))

    with pytest.raises(ValueError, match="non-mainnet"):
        build_eth_call_bundle_payload(forged)
    with pytest.raises(ValueError, match="non-mainnet"):
        build_mev_sim_bundle_payload(forged)


def test_simulation_payload_builders_and_redacted_summaries() -> None:
    env = _sample_envelope(raw_txs=(_SYNTHETIC_TX_1, _SYNTHETIC_TX_2))
    call_payload = build_eth_call_bundle_payload(env, request_id=7)
    sim_payload = build_mev_sim_bundle_payload(env, request_id=8)

    assert call_payload["jsonrpc"] == "2.0"
    assert call_payload["id"] == 7
    assert call_payload["method"] == "eth_callBundle"
    assert call_payload["method"] not in FORBIDDEN_SUBMISSION_METHODS
    assert call_payload["params"] == [
        {
            "txs": [_SYNTHETIC_TX_1, _SYNTHETIC_TX_2],
            "blockNumber": hex(26_676_035),
            "stateBlockNumber": hex(26_676_034),
            "timestamp": 1_760_000_000,
        }
    ]

    assert sim_payload["jsonrpc"] == "2.0"
    assert sim_payload["id"] == 8
    assert sim_payload["method"] == "mev_simBundle"
    assert sim_payload["method"] not in FORBIDDEN_SUBMISSION_METHODS
    assert sim_payload["params"][0]["version"] == "v0.1"
    assert sim_payload["params"][0]["inclusion"] == {
        "block": hex(26_676_035),
        "maxBlock": hex(26_676_035),
    }
    assert sim_payload["params"][0]["body"] == [
        {"tx": _SYNTHETIC_TX_1, "canRevert": False},
        {"tx": _SYNTHETIC_TX_2, "canRevert": False},
    ]
    assert sim_payload["params"][0]["privacy"] == {
        "hints": [],
        "builders": ["titan", "beaverbuild", "flashbots"],
    }
    assert sim_payload["params"][1] == {
        "parentBlock": hex(26_676_034),
        "timestamp": 1_760_000_000,
    }

    # Redacted summaries hash full canonical payloads and strip ALL raw signed tx hex.
    call_summary = summarize_simulation_payload_redacted(call_payload)
    sim_summary = summarize_simulation_payload_redacted(sim_payload)
    assert call_summary["payload_sha256"] == sha256_hex(canonical_json(call_payload))
    assert sim_summary["payload_sha256"] == sha256_hex(canonical_json(sim_payload))
    assert call_summary["raw_txs_redacted"] is True
    assert sim_summary["raw_txs_redacted"] is True

    serialized = canonical_json({"call": call_summary, "sim": sim_summary}).decode("utf-8")
    assert _SYNTHETIC_TX_1 not in serialized
    assert _SYNTHETIC_TX_1[2:] not in serialized
    assert _SYNTHETIC_TX_2 not in serialized
    assert _SYNTHETIC_TX_2[2:] not in serialized
    _assert_no_floats(call_summary)
    _assert_no_floats(sim_summary)

    # Summarizer refuses submission methods.
    with pytest.raises(ValueError, match="only simulation methods"):
        summarize_simulation_payload_redacted(
            {"jsonrpc": "2.0", "id": 1, "method": "eth_sendBundle", "params": [{}]}
        )


def test_parse_and_reconcile_bundle_simulation_admitted_and_rejections() -> None:
    env = _sample_envelope()
    good_json = json.dumps(
        {
            "status": 1,
            "reverting": False,
            "coinbase_diff_wei": 91_675_000_000_000,
            "gas_used": 201_968,
            "eth_received_wei": 6_845_000_000_000_000,
            "bribe_wei": 91_675_000_000_000,
            "tx_gas_fee_wei": 40_393_600_000_000,
            "tx_hash": _SYNTHETIC_HASH_1,
        }
    )
    good_sim = parse_bundle_simulation_result(good_json)
    verdict = reconcile_bundle_simulation(env, good_sim)
    assert verdict.admitted is True
    assert verdict.rejection_reasons == ()
    assert verdict.coinbase_residual_wei == 0
    assert verdict.net_profit_wei == (
        6_845_000_000_000_000 - 91_675_000_000_000 - 40_393_600_000_000
    )
    assert verdict.execution_eligible is False
    assert verdict.release_permitted is False

    # Strict parser rejects unknown keys, floats, duplicate keys, bool/str coercion.
    with pytest.raises(ValueError, match="unknown"):
        parse_bundle_simulation_result(
            {
                "status": 1,
                "reverting": False,
                "coinbase_diff_wei": 0,
                "gas_used": 1,
                "eth_received_wei": 10,
                "bribe_wei": 0,
                "tx_gas_fee_wei": 1,
                "extra": 123,
            }
        )
    with pytest.raises(ValueError, match="float"):
        parse_bundle_simulation_result('{"status": 1.0}')
    with pytest.raises(ValueError, match="duplicate"):
        parse_bundle_simulation_result('{"status": 1, "status": 1}')

    # Negative Control B: reverted tx with 0 coinbase paid.
    reverted_sim = BundleSimulationResult(
        status=0,
        reverting=True,
        coinbase_diff_wei=0,
        gas_used=95_000,
        eth_received_wei=0,
        bribe_wei=0,
        tx_gas_fee_wei=19_000_000_000_000,
        tx_hash=_SYNTHETIC_HASH_2,
        revert_reason="InsufficientEthOut",
    )
    rev_verdict = reconcile_bundle_simulation(env, reverted_sim)
    assert rev_verdict.admitted is False
    assert "tx_reverted" in rev_verdict.rejection_reasons
    assert "bundle_reverting" in rev_verdict.rejection_reasons
    assert "coinbase_diff_mismatch" in rev_verdict.rejection_reasons
    assert "non_positive_net_profit" in rev_verdict.rejection_reasons
    assert rev_verdict.coinbase_residual_wei == -91_675_000_000_000
    assert rev_verdict.net_profit_wei == -19_000_000_000_000

    # 1-wei coinbase residual must fail closed.
    residual_sim = BundleSimulationResult(
        status=1,
        reverting=False,
        coinbase_diff_wei=91_675_000_000_001,
        gas_used=201_968,
        eth_received_wei=6_845_000_000_000_000,
        bribe_wei=91_675_000_000_000,
        tx_gas_fee_wei=40_393_600_000_000,
    )
    res_verdict = reconcile_bundle_simulation(env, residual_sim)
    assert res_verdict.admitted is False
    assert res_verdict.coinbase_residual_wei == 1
    assert "coinbase_diff_mismatch" in res_verdict.rejection_reasons

    # Gas used exceeds envelope gas_limit and tx gas fee exceeds envelope fee cap.
    over_gas_sim = BundleSimulationResult(
        status=1,
        reverting=False,
        coinbase_diff_wei=91_675_000_000_000,
        gas_used=1_000_001,
        eth_received_wei=6_845_000_000_000_000,
        bribe_wei=91_675_000_000_000,
        tx_gas_fee_wei=1_000_001 * env.max_fee_per_gas_wei + 1,
    )
    over_gas_verdict = reconcile_bundle_simulation(env, over_gas_sim)
    assert over_gas_verdict.admitted is False
    assert "gas_used_exceeds_limit" in over_gas_verdict.rejection_reasons
    assert "tx_gas_fee_exceeds_envelope_cap" in over_gas_verdict.rejection_reasons

    # Zero net profit must fail closed.
    breakeven_sim = BundleSimulationResult(
        status=1,
        reverting=False,
        coinbase_diff_wei=91_675_000_000_000,
        gas_used=201_968,
        eth_received_wei=91_675_000_000_000 + 40_393_600_000_000,
        bribe_wei=91_675_000_000_000,
        tx_gas_fee_wei=40_393_600_000_000,
    )
    be_verdict = reconcile_bundle_simulation(env, breakeven_sim)
    assert be_verdict.admitted is False
    assert be_verdict.net_profit_wei == 0
    assert "non_positive_net_profit" in be_verdict.rejection_reasons


def test_probe_builder_endpoints_reserves_budget_and_stops_on_429_or_error(tmp_path: Path) -> None:
    budget_db = tmp_path / "pbs_probe_budget.sqlite3"
    calls: list[tuple[str, str, int]] = []

    def fake_chain_id_transport(url: str, method: str, timeout_s: int) -> tuple[int, bytes]:
        calls.append((url, method, timeout_s))
        return 200, b'{"jsonrpc":"2.0","id":1,"result":"0x1"}'

    results = probe_builder_endpoints(
        DEFAULT_PBS_BUILDER_CATALOG,
        budget_path=budget_db,
        probe_method="eth_chainId",
        max_requests_per_builder=1,
        transport_fn=fake_chain_id_transport,
        clock_ms=lambda: 1_760_000_000_000,
    )
    assert len(results) == 3
    assert all(r.ok is True and r.chain_id == 1 and type(r.rtt_us) is int for r in results)
    assert len(calls) == 3

    # Verify original SQLite ledger recorded exactly 1 request per builder and blocks exhaustion.
    policies = tuple(
        BudgetPolicy(source=f"pbs_{ep.name}", max_requests=1, min_interval_ms=1_000)
        for ep in sorted(DEFAULT_PBS_BUILDER_CATALOG, key=lambda item: item.name)
    )
    with RpcBudget(budget_db, policies, read_only=True) as budget:
        assert budget.counts() == {"pbs_beaverbuild": 1, "pbs_flashbots": 1, "pbs_titan": 1}

    with pytest.raises(ValueError, match="exhausted"):
        probe_builder_endpoints(
            DEFAULT_PBS_BUILDER_CATALOG,
            budget_path=budget_db,
            probe_method="eth_chainId",
            require_existing_ledger=True,
            max_requests_per_builder=1,
            transport_fn=fake_chain_id_transport,
            clock_ms=lambda: 1_760_000_005_000,
        )

    # HTTP 429 on first endpoint stops probing immediately (still spending 1 budget slot).
    budget_429 = tmp_path / "pbs_429.sqlite3"
    seen_429: list[str] = []

    def rate_limited_transport(url: str, method: str, timeout_s: int) -> tuple[int, bytes]:
        seen_429.append(url)
        return 429, b""

    res_429 = probe_builder_endpoints(
        DEFAULT_PBS_BUILDER_CATALOG,
        budget_path=budget_429,
        probe_method="HEAD",
        max_requests_per_builder=1,
        transport_fn=rate_limited_transport,
        clock_ms=lambda: 1_760_000_000_000,
    )
    assert len(res_429) == 1
    assert len(seen_429) == 1
    assert res_429[0].ok is False
    assert res_429[0].http_status == 429
    assert res_429[0].error == "http_429_rate_limited"
    with RpcBudget(budget_429, policies, read_only=True) as budget:
        assert budget.counts() == {"pbs_beaverbuild": 0, "pbs_flashbots": 0, "pbs_titan": 1}

    # Transport OSError also consumes budget before I/O and halts run without retrying.
    budget_err = tmp_path / "pbs_err.sqlite3"

    def failing_transport(url: str, method: str, timeout_s: int) -> tuple[int, bytes]:
        raise OSError("connection refused")

    res_err = probe_builder_endpoints(
        DEFAULT_PBS_BUILDER_CATALOG,
        budget_path=budget_err,
        probe_method="HEAD",
        max_requests_per_builder=1,
        transport_fn=failing_transport,
        clock_ms=lambda: 1_760_000_000_000,
    )
    assert len(res_err) == 1
    assert res_err[0].ok is False
    assert res_err[0].error == "probe_failed:OSError"
    with RpcBudget(budget_err, policies, read_only=True) as budget:
        assert budget.counts() == {"pbs_beaverbuild": 0, "pbs_flashbots": 0, "pbs_titan": 1}


def test_drill_cli_parser_helpers_and_report_redaction(tmp_path: Path) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(["--out", "reports/pbs_drill.json"])
    assert args.anvil_backend == "local"
    assert args.docker_image == "ghcr.io/foundry-rs/foundry:latest"
    assert args.fork_url == "https://eth.drpc.org"
    assert args.fork_block == 26_676_034
    assert args.minipools == "0x3c1441be074932d187f6691bc196232d11b1f764"
    assert args.reth_burn_wei == 6_026_358_438_978_224
    assert args.bribe_wei == 91_675_000_000_000
    assert args.probe_builders is False
    assert args.out == Path("reports/pbs_drill.json")

    with pytest.raises(ValueError, match="rpc-budget-db"):
        run_pbs_bundle_fork_drill(
            out_path=tmp_path / "out.json",
            anvil_backend="local",
            probe_builders=True,
            rpc_budget_db=None,
        )

    assert validate_fork_url("https://eth.drpc.org") == "https://eth.drpc.org"
    assert validate_fork_url("http://127.0.0.1:8545") == "http://127.0.0.1:8545"
    with pytest.raises(ValueError, match="https://"):
        validate_fork_url("http://eth.drpc.org")
    with pytest.raises(ValueError, match="query"):
        validate_fork_url("https://eth.drpc.org?k=v")

    mp1 = "0x3c1441Be074932D187f6691bC196232d11b1F764"
    assert parse_minipools_arg(mp1) == (mp1.lower(),)
    assert parse_minipools_arg("") == ()
    with pytest.raises(ValueError, match="zero address"):
        parse_minipools_arg("0x0000000000000000000000000000000000000000")

    assert (
        resolve_anvil_backend(
            "local", which_fn=lambda name: "/usr/bin/anvil" if name == "anvil" else None
        )
        == "local"
    )
    assert (
        resolve_anvil_backend(
            "docker", which_fn=lambda name: "/usr/bin/docker" if name == "docker" else None
        )
        == "docker"
    )
    local_cmd, local_name = build_anvil_command(
        backend="local", port=18555, fork_url="https://eth.drpc.org", fork_block=26_676_034
    )
    assert local_name is None
    assert local_cmd[local_cmd.index("--host") + 1] == "127.0.0.1"
    docker_cmd, docker_name = build_anvil_command(
        backend="docker",
        port=18556,
        fork_url="https://eth.drpc.org",
        fork_block=26_676_034,
        container_name="pbs-drill-box",
    )
    assert docker_name == "pbs-drill-box"
    assert "127.0.0.1:18556:18556" in docker_cmd

    # EIP-1559 next base fee exactness.
    assert predict_next_base_fee_wei(1_000_000_000, 15_000_000, 30_000_000) == 1_000_000_000
    assert predict_next_base_fee_wei(1_000_000_000, 30_000_000, 30_000_000) == 1_125_000_000
    assert predict_next_base_fee_wei(1_000_000_000, 0, 30_000_000) == 875_000_000

    # Access list warm filtering and TokensBurned event decoding.
    sender = "0x1111111111111111111111111111111111111111"
    cold = "0x3c1441be074932d187f6691bc196232d11b1f764"
    filtered = filter_optimal_access_list(
        [
            {"address": sender, "storageKeys": ["0x" + "00" * 32]},
            {"address": cold, "storageKeys": ["0x" + "00" * 32]},
        ],
        warm_addresses={sender},
    )
    assert len(filtered) == 1 and filtered[0]["address"].lower() == cold
    assert DEFAULT_RETH_DONOR_CANDIDATES[0] == COMPETITOR_RETH_HOLDER_ADDRESS

    topic_burner = "0x" + ("0" * 24) + sender[2:]
    data = (
        "0x"
        + encode(
            ["uint256", "uint256", "uint256"],
            [6_026_358_438_978_224, 6_845_000_000_000_000, 1_760_000_000],
        ).hex()
    )
    evt = extract_tokens_burned_event(
        [
            {
                "address": ROCKET_TOKEN_RETH_ADDRESS,
                "topics": [TOKENS_BURNED_TOPIC0, topic_burner],
                "data": data,
            }
        ],
        expected_reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        expected_burner=sender,
    )
    assert evt is not None and evt["eth_amount_wei"] == 6_845_000_000_000_000

    # Report assembly enforces zero raw tx leaks, zero floats, and deterministic SHA-256.
    policy = PbsBundlePolicy()
    admitted = {
        "pre_sim_validation": {"admitted": True, "rejection_reasons": []},
        "simulation_verdict": {
            "admitted": True,
            "rejection_reasons": [],
            "coinbase_residual_wei": "0",
            "net_profit_wei": "6700000000000000",
        },
        "execution": {
            "status": 1,
            "coinbase_residual_wei": "0",
            "zero_wei_coinbase_residual": True,
            "sentinel_preserved": True,
        },
    }
    neg_a = {
        "validation": {"admitted": False, "rejection_reasons": ["fee_cap_exceeds_multiplier"]},
        "executed_on_fork": False,
        "blocked_before_simulation": True,
    }
    neg_b = {
        "execution": {
            "status": 0,
            "coinbase_diff_wei": "0",
            "executor_reth_unchanged": True,
            "executor_eth_unchanged": True,
        },
        "simulation_verdict": {"admitted": False, "rejection_reasons": ["tx_reverted"]},
    }
    probe = BuilderProbeResult(
        name="titan",
        rpc_url="https://rpc.titanbuilder.xyz",
        protocol="eth_callBundle",
        probe_method="HEAD",
        ok=True,
        http_status=200,
        rtt_us=12_345,
    )
    report = assemble_drill_report(
        anvil_backend="local",
        fork_url="https://eth.drpc.org",
        fork_block_number=26_676_034,
        fork_block_hash=_SYNTHETIC_HASH_1,
        fork_block_timestamp=1_760_000_000,
        fork_base_fee_wei=200_000_000,
        state_block_number=26_676_040,
        target_block=26_676_041,
        next_base_fee_wei=175_000_000,
        reth_address=ROCKET_TOKEN_RETH_ADDRESS,
        reth_code_sha256="ab" * 32,
        reth_donor=COMPETITOR_RETH_HOLDER_ADDRESS,
        executor_address=sender,
        minipools=(cold,),
        reth_burn_wei=6_026_358_438_978_224,
        bribe_wei=91_675_000_000_000,
        policy=policy,
        admitted_scenario=admitted,
        negative_control_a=neg_a,
        negative_control_b=neg_b,
        builder_probes=(probe,),
        redacted_raw_txs=(_SYNTHETIC_TX_1,),
        retrieved_at="2026-12-23T08:00:00+00:00",
    )
    assert report["schema"] == "oasis.pbs-bundle-fork-drill.v1"
    assert report["shadow_only"] is True
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["summary"]["all_invariants_passed"] is True
    _assert_no_floats(report)
    body_without_hash = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body_without_hash))

    # Deliberately injecting a raw tx hex triggers redaction failure.
    leaked_admitted = {**admitted, "leaked": _SYNTHETIC_TX_1}
    with pytest.raises(RuntimeError, match="redaction invariant violated"):
        assemble_drill_report(
            anvil_backend="local",
            fork_url="https://eth.drpc.org",
            fork_block_number=26_676_034,
            fork_block_hash=_SYNTHETIC_HASH_1,
            fork_block_timestamp=1_760_000_000,
            fork_base_fee_wei=200_000_000,
            state_block_number=26_676_040,
            target_block=26_676_041,
            next_base_fee_wei=175_000_000,
            reth_address=ROCKET_TOKEN_RETH_ADDRESS,
            reth_code_sha256="ab" * 32,
            reth_donor=COMPETITOR_RETH_HOLDER_ADDRESS,
            executor_address=sender,
            minipools=(cold,),
            reth_burn_wei=6_026_358_438_978_224,
            bribe_wei=91_675_000_000_000,
            policy=policy,
            admitted_scenario=leaked_admitted,
            negative_control_a=neg_a,
            negative_control_b=neg_b,
            redacted_raw_txs=(_SYNTHETIC_TX_1,),
            retrieved_at="2026-12-23T08:00:00+00:00",
        )


def _run_offline_local_cancun_anvil_drill_e2e(artifacts_dir: Path) -> dict[str, Any]:
    """Run full 3-scenario PBS bundle drill offline against local Cancun Anvil."""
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
            data = json.loads((artifacts_dir / rel).read_text(encoding="utf-8"))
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

        report = run_pbs_bundle_drill_on_w3(
            w3,
            anvil_backend="local",
            fork_url=rpc_url,
            artifacts_dir=artifacts_dir,
            reth_address=mock_reth.address,
            reth_donor=donor.address,
            minipools=(mock_mp.address.lower(),),
            reth_burn_wei=6_026_358_438_978_224,
            bribe_wei=91_675_000_000_000,
            executor_reth_funding_wei=1_077_280_000_000_000_000,
            executor_eth_funding_wei=652_420_000_000_000_000,
        )
        return report
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


@pytest.mark.skipif(
    not _has_local_anvil_and_artifacts(),
    reason="requires local `anvil` binary and compiled Foundry artifacts",
)
def test_run_pbs_bundle_drill_on_w3_offline_local_cancun_anvil_e2e() -> None:
    """Exercise all 3 PBS bundle scenarios end-to-end offline on loopback Cancun Anvil."""
    report = _run_offline_local_cancun_anvil_drill_e2e(Path("contracts/out"))

    assert report["schema"] == "oasis.pbs-bundle-fork-drill.v1"
    assert report["shadow_only"] is True
    assert report["execution_eligible"] is False
    assert report["release_permitted"] is False
    assert report["summary"]["all_invariants_passed"] is True

    # Scenario 1: Admitted PBS bundle with 0-wei coinbase residual and redacted payloads.
    s1 = report["scenarios"]["admitted_pbs_bundle"]
    assert s1["pre_sim_validation"]["admitted"] is True
    assert s1["simulation_verdict"]["admitted"] is True
    assert s1["execution"]["status"] == 1
    assert s1["execution"]["max_priority_fee_per_gas_wei"] == "0"
    assert s1["execution"]["coinbase_diff_wei"] == "91675000000000"
    assert s1["execution"]["coinbase_residual_wei"] == "0"
    assert s1["execution"]["zero_wei_coinbase_residual"] is True
    assert s1["execution"]["operator_residual_wei"] == "0"
    assert s1["execution"]["sentinel_preserved"] is True
    assert s1["simulation_payloads"]["eth_callBundle"]["raw_txs_redacted"] is True
    assert s1["simulation_payloads"]["mev_simBundle"]["raw_txs_redacted"] is True
    assert len(s1["simulation_payloads"]["eth_callBundle"]["payload_sha256"]) == 64
    assert len(s1["simulation_payloads"]["mev_simBundle"]["payload_sha256"]) == 64

    # Scenario 2: Negative Control A - 10x bid explosion blocked before simulation.
    s2 = report["scenarios"]["negative_control_a_bid_explosion"]
    assert s2["bid_multiplier_x"] == 10
    assert s2["validation"]["admitted"] is False
    assert "fee_cap_exceeds_multiplier" in s2["validation"]["rejection_reasons"]
    assert s2["executed_on_fork"] is False
    assert s2["blocked_before_simulation"] is True
    assert s2["state_block_unchanged"] is True

    # Scenario 3: Negative Control B - Zero-revert gate rejects reverted bundle with 0 wei coinbase.
    s3 = report["scenarios"]["negative_control_b_zero_revert"]
    assert s3["execution"]["status"] == 0
    assert s3["execution"]["coinbase_diff_wei"] == "0"
    assert s3["execution"]["executor_reth_unchanged"] is True
    assert s3["execution"]["executor_eth_unchanged"] is True
    assert s3["simulation_verdict"]["admitted"] is False
    assert "tx_reverted" in s3["simulation_verdict"]["rejection_reasons"]

    _assert_no_floats(report)
    body_without_hash = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == sha256_hex(canonical_json(body_without_hash))
